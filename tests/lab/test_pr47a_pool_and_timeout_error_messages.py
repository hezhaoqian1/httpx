from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import socket
import threading
import typing

import httpcore
import pytest

import httpx
from httpx._transports._asyncio_backend import _AsyncIONetworkBackend
from httpx._transports.default import map_httpcore_exceptions


class _SlowLoopbackServer:
    def __init__(self, delay_s: float = 0.15) -> None:
        self.delay_s = delay_s
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(128)
        self.port = self._sock.getsockname()[1]
        self._stop = threading.Event()
        self._conns: list[socket.socket] = []
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with contextlib.suppress(OSError):
            self._sock.close()
        with self._lock:
            conns = list(self._conns)
        for conn in conns:
            with contextlib.suppress(OSError):
                conn.close()
        self._thread.join(timeout=5.0)

    def _accept_loop(self) -> None:
        while not self._stop.is_set():  # pragma: no branch
            try:
                conn, _ = self._sock.accept()
            except OSError:
                break
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            with self._lock:
                self._conns.append(conn)
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn: socket.socket) -> None:
        conn.settimeout(5.0)
        buf = bytearray()
        try:
            while not self._stop.is_set():  # pragma: no branch
                while b"\r\n\r\n" not in buf:
                    chunk = conn.recv(4096)
                    if not chunk:
                        return
                    buf.extend(chunk)
                end = buf.index(b"\r\n\r\n") + 4
                head = bytes(buf[:end])
                del buf[:end]
                if b"/slow" in head.split(b"\r\n", 1)[0]:
                    if self._stop.wait(self.delay_s):  # pragma: no cover
                        return
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n"
                    b"Connection: keep-alive\r\n\r\nok"
                )
        except OSError:  # pragma: no cover
            pass
        finally:
            with contextlib.suppress(OSError):
                conn.close()


@pytest.mark.parametrize(
    ("core_exc", "expected_cls", "expected_substr"),
    [
        (httpcore.PoolTimeout(), httpx.PoolTimeout, "pool"),
        (httpcore.ConnectTimeout(), httpx.ConnectTimeout, "connecting"),
        (httpcore.ReadTimeout(), httpx.ReadTimeout, "receiving"),
        (httpcore.WriteTimeout(), httpx.WriteTimeout, "sending"),
        (httpcore.TimeoutException(), httpx.TimeoutException, "timed out"),
    ],
)
def test_pr47a_map_httpcore_exceptions_populates_empty_timeout_messages(
    core_exc: Exception,
    expected_cls: type[httpx.TimeoutException],
    expected_substr: str,
) -> None:
    with pytest.raises(expected_cls) as exc_info:
        with map_httpcore_exceptions():
            raise core_exc
    msg = str(exc_info.value)
    assert msg != ""
    assert expected_substr in msg.lower()


def test_pr47a_map_httpcore_exceptions_preserves_non_empty_messages() -> None:
    with pytest.raises(httpx.PoolTimeout) as exc_info:
        with map_httpcore_exceptions():
            raise httpcore.PoolTimeout("explicit upstream pool detail")
    assert str(exc_info.value) == "explicit upstream pool detail"


class _FakeSyncPoolTimeout:
    def __init__(self, exc: Exception) -> None:
        self._exc = exc

    def handle_request(self, request: typing.Any) -> typing.Any:
        raise self._exc


class _FakeAsyncPoolTimeout:
    def __init__(self, exc: Exception) -> None:
        self._exc = exc

    async def handle_async_request(self, request: typing.Any) -> typing.Any:
        raise self._exc


@pytest.mark.anyio
async def test_pr47a_direct_transport_pool_timeout_context_and_redaction() -> None:
    limits = httpx.Limits(max_connections=4, max_keepalive_connections=2)
    req_secret = httpx.Request(
        "GET",
        "https://alice:topsecret@api.example.com:8443/private?token=leakme",
        extensions={"timeout": {"pool": 0.25}},
    )

    # Sync direct transport: includes origin, max_connections, pool_timeout; no secrets
    sync_t = httpx.HTTPTransport(limits=limits, trust_env=False)
    sync_t._pool = typing.cast(typing.Any, _FakeSyncPoolTimeout(httpcore.PoolTimeout()))
    with pytest.raises(httpx.PoolTimeout) as sync_exc:
        sync_t.handle_request(req_secret)
    sync_msg = str(sync_exc.value)
    assert "https://api.example.com:8443" in sync_msg
    assert "max_connections=4" in sync_msg
    assert "pool_timeout=0.25s" in sync_msg
    assert "alice" not in sync_msg
    assert "topsecret" not in sync_msg
    assert "leakme" not in sync_msg
    assert sync_exc.value.request is req_secret

    # Async direct transport: exact 1:1 parity
    async_t = httpx.AsyncHTTPTransport(limits=limits, trust_env=False)
    async_t._pool = typing.cast(
        typing.Any, _FakeAsyncPoolTimeout(httpcore.PoolTimeout())
    )
    with pytest.raises(httpx.PoolTimeout) as async_exc:
        await async_t.handle_async_request(req_secret)
    assert str(async_exc.value) == sync_msg
    assert async_exc.value.request is req_secret

    # Non-empty upstream PoolTimeout message is preserved verbatim
    sync_t._pool = typing.cast(
        typing.Any, _FakeSyncPoolTimeout(httpcore.PoolTimeout("custom reason"))
    )
    with pytest.raises(httpx.PoolTimeout, match="^custom reason$"):
        sync_t.handle_request(req_secret)
    async_t._pool = typing.cast(
        typing.Any, _FakeAsyncPoolTimeout(httpcore.PoolTimeout("custom reason"))
    )
    with pytest.raises(httpx.PoolTimeout, match="^custom reason$"):
        await async_t.handle_async_request(req_secret)

    # Unbounded max_connections=None and missing pool_timeout / non-mapping timeout
    unbounded = httpx.Limits(max_connections=None, max_keepalive_connections=None)
    sync_unbounded = httpx.HTTPTransport(limits=unbounded, trust_env=False)
    sync_unbounded._pool = typing.cast(
        typing.Any, _FakeSyncPoolTimeout(httpcore.PoolTimeout())
    )
    req_no_timeout = httpx.Request("GET", "http://[::1]:9000/test")
    with pytest.raises(httpx.PoolTimeout) as exc_unb:
        sync_unbounded.handle_request(req_no_timeout)
    assert str(exc_unb.value) == (
        "Timed out waiting to acquire a connection from the pool for 'http://[::1]:9000'."
    )

    # Hostless relative URL (no origin) with pool_timeout=None
    req_rel = httpx.Request(
        "GET",
        "/only-path",
        headers={"Host": "example.com"},
        extensions={"timeout": {"pool": None}},
    )
    with pytest.raises(httpx.PoolTimeout) as exc_rel:
        sync_unbounded.handle_request(req_rel)
    assert str(exc_rel.value) == (
        "Timed out waiting to acquire a connection from the pool."
    )


def test_pr47a_100_concurrency_h1_pool_saturation_clear_error_and_recovery() -> None:
    server = _SlowLoopbackServer(delay_s=0.15)
    server.start()
    try:
        limits = httpx.Limits(max_connections=4, max_keepalive_connections=4)
        timeout = httpx.Timeout(5.0, pool=0.05)
        url = f"http://127.0.0.1:{server.port}/slow"
        fast_url = f"http://127.0.0.1:{server.port}/fast"

        # 1. Sync 100-thread saturation
        with httpx.Client(
            limits=limits, timeout=timeout, trust_env=False
        ) as sync_client:
            pool_errors: list[httpx.PoolTimeout] = []

            def _sync_one() -> int:
                try:
                    return sync_client.get(url).status_code
                except httpx.PoolTimeout as exc:
                    pool_errors.append(exc)
                    return 0

            with concurrent.futures.ThreadPoolExecutor(max_workers=100) as ex:
                codes = list(ex.map(lambda _: _sync_one(), range(100)))
            assert any(code == 200 for code in codes)
            assert len(pool_errors) > 50
            sample_msg = str(pool_errors[0])
            assert f"http://127.0.0.1:{server.port}" in sample_msg
            assert "max_connections=4" in sample_msg
            assert "pool_timeout=0.05s" in sample_msg
            assert pool_errors[0].request.url == httpx.URL(url)
            # Clean recovery after saturation storm
            for _ in range(5):
                assert sync_client.get(fast_url, timeout=5.0).status_code == 200

        # 2. Async 100-task saturation (default AnyIO & opt-in _AsyncIONetworkBackend)
        async def _run_async(use_native: bool) -> None:
            backend = _AsyncIONetworkBackend() if use_native else None
            transport = httpx.AsyncHTTPTransport(
                limits=limits, trust_env=False, network_backend=backend
            )
            async with httpx.AsyncClient(
                transport=transport, timeout=timeout, trust_env=False
            ) as async_client:
                async_errors: list[httpx.PoolTimeout] = []

                async def _async_one() -> int:
                    try:
                        return (await async_client.get(url)).status_code
                    except httpx.PoolTimeout as exc:
                        async_errors.append(exc)
                        return 0

                codes_a = await asyncio.gather(*(_async_one() for _ in range(100)))
                assert any(code == 200 for code in codes_a)
                assert len(async_errors) > 50
                msg_a = str(async_errors[0])
                assert f"http://127.0.0.1:{server.port}" in msg_a
                assert "max_connections=4" in msg_a
                assert "pool_timeout=0.05s" in msg_a
                assert async_errors[0].request.url == httpx.URL(url)
                for _ in range(5):
                    assert (
                        await async_client.get(fast_url, timeout=5.0)
                    ).status_code == 200

        asyncio.run(_run_async(False))
        asyncio.run(_run_async(True))
    finally:
        server.stop()
