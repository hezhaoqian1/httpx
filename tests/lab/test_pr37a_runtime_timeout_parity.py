from __future__ import annotations

import math
import os
import socket
import ssl
import subprocess
import sys
import threading
import typing

import anyio
import httpcore
import pytest

import httpx
from httpx._transports._asyncio_backend import _AsyncIONetworkBackend
from httpx._transports.default import (
    _normalize_timeout_extension,
    _TimeoutGuardedSyncBackend,
    _TimeoutGuardedSyncStream,
)


class _LoopbackHTTPServer:
    """Minimal ephemeral 127.0.0.1:0 HTTP/1.1 test server (never uses port 8000)."""

    def __init__(self) -> None:
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self.port: int = self._sock.getsockname()[1]
        self._sock.listen(64)
        self._sock.settimeout(0.05)
        self._release = threading.Event()
        self._conns: list[socket.socket] = []
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    @property
    def ok_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/ok"

    @property
    def slow_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/slow"

    @property
    def hold_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/hold"

    def __enter__(self) -> _LoopbackHTTPServer:
        self._thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self._release.set()
        self._sock.close()
        with self._lock:
            for conn in self._conns:
                try:
                    conn.close()
                except OSError:  # pragma: no cover
                    pass
        self._thread.join(timeout=2.0)

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            with self._lock:
                self._conns.append(conn)
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(2.0)
            req = conn.recv(4096)
            if req.startswith(b"GET /hold "):
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\nConnection: close\r\n\r\n"
                )
                self._release.wait(timeout=2.0)
                conn.sendall(b"held")
            elif req.startswith(b"GET /slow "):
                self._release.wait(timeout=0.5)
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Length: 4\r\n"
                    b"Connection: close\r\n\r\n"
                    b"slow"
                )
            else:
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Length: 2\r\n"
                    b"Connection: close\r\n\r\n"
                    b"ok"
                )
        except OSError:  # pragma: no cover
            pass
        finally:
            conn.close()


def _run_sync_matrix(server: _LoopbackHTTPServer) -> None:
    # 1. math.inf -> 200 OK across all timeout slots
    for timeout in (
        httpx.Timeout(math.inf),
        httpx.Timeout(5.0, read=math.inf),
        httpx.Timeout(5.0, write=math.inf),
        httpx.Timeout(5.0, pool=math.inf),
    ):
        with httpx.Client(timeout=timeout, trust_env=False) as client:
            resp = client.get(server.ok_url)
            assert resp.status_code == 200
            assert resp.content == b"ok"

    # 2. Negative & zero connect/read/write -> exact httpx.*Timeout
    timeout_cases: tuple[
        tuple[httpx.Timeout, str, type[httpx.TimeoutException]], ...
    ] = (
        (httpx.Timeout(-1.0), server.ok_url, httpx.ConnectTimeout),
        (httpx.Timeout(-math.inf), server.ok_url, httpx.ConnectTimeout),
        (httpx.Timeout(5.0, connect=-1.0), server.ok_url, httpx.ConnectTimeout),
        (httpx.Timeout(5.0, read=-1.0), server.slow_url, httpx.ReadTimeout),
        (httpx.Timeout(5.0, write=-1.0), server.ok_url, httpx.WriteTimeout),
        (httpx.Timeout(0.0), server.ok_url, httpx.ConnectTimeout),
        (httpx.Timeout(5.0, connect=0.0), server.ok_url, httpx.ConnectTimeout),
        (httpx.Timeout(5.0, read=0.0), server.slow_url, httpx.ReadTimeout),
        (httpx.Timeout(5.0, write=0.0), server.ok_url, httpx.WriteTimeout),
    )
    for timeout, target_url, expected_exc in timeout_cases:
        with httpx.Client(timeout=timeout, trust_env=False) as client:
            with pytest.raises(expected_exc):
                client.get(target_url)

    # 3. Pool timeout (pool=-1.0 & pool=0.0 on saturated max_connections=1 pool)
    for pool_val in (-1.0, 0.0):
        with httpx.Client(
            limits=httpx.Limits(max_connections=1),
            timeout=httpx.Timeout(5.0, pool=pool_val),
            trust_env=False,
        ) as client:
            with client.stream("GET", server.hold_url):
                with pytest.raises(httpx.PoolTimeout):
                    client.get(server.ok_url)


async def _run_async_matrix(
    server: _LoopbackHTTPServer,
    *,
    network_backend: httpcore.AsyncNetworkBackend | None = None,
) -> None:
    def _make_transport(limits: httpx.Limits | None = None) -> httpx.AsyncHTTPTransport:
        kwargs: dict[str, typing.Any] = {
            "trust_env": False,
            "network_backend": network_backend,
        }
        if limits is not None:
            kwargs["limits"] = limits
        return httpx.AsyncHTTPTransport(**kwargs)

    # 1. math.inf -> 200 OK across all timeout slots
    for timeout in (
        httpx.Timeout(math.inf),
        httpx.Timeout(5.0, read=math.inf),
        httpx.Timeout(5.0, write=math.inf),
        httpx.Timeout(5.0, pool=math.inf),
    ):
        async with httpx.AsyncClient(
            transport=_make_transport(), timeout=timeout, trust_env=False
        ) as client:
            resp = await client.get(server.ok_url)
            assert resp.status_code == 200
            assert resp.content == b"ok"

    # 2. Negative & zero connect/read/write -> exact httpx.*Timeout
    timeout_cases: tuple[
        tuple[httpx.Timeout, str, type[httpx.TimeoutException]], ...
    ] = (
        (httpx.Timeout(-1.0), server.ok_url, httpx.ConnectTimeout),
        (httpx.Timeout(-math.inf), server.ok_url, httpx.ConnectTimeout),
        (httpx.Timeout(5.0, connect=-1.0), server.ok_url, httpx.ConnectTimeout),
        (httpx.Timeout(5.0, read=-1.0), server.slow_url, httpx.ReadTimeout),
        (httpx.Timeout(5.0, write=-1.0), server.ok_url, httpx.WriteTimeout),
        (httpx.Timeout(0.0), server.ok_url, httpx.ConnectTimeout),
        (httpx.Timeout(5.0, connect=0.0), server.ok_url, httpx.ConnectTimeout),
        (httpx.Timeout(5.0, read=0.0), server.slow_url, httpx.ReadTimeout),
        (httpx.Timeout(5.0, write=0.0), server.ok_url, httpx.WriteTimeout),
    )
    for timeout, target_url, expected_exc in timeout_cases:
        async with httpx.AsyncClient(
            transport=_make_transport(), timeout=timeout, trust_env=False
        ) as client:
            with pytest.raises(expected_exc):
                await client.get(target_url)

    # 3. Pool timeout (pool=-1.0 & pool=0.0 on saturated max_connections=1 pool)
    for pool_val in (-1.0, 0.0):
        async with httpx.AsyncClient(
            transport=_make_transport(limits=httpx.Limits(max_connections=1)),
            timeout=httpx.Timeout(5.0, pool=pool_val),
            trust_env=False,
        ) as client:
            async with client.stream("GET", server.hold_url):
                with pytest.raises(httpx.PoolTimeout):
                    await client.get(server.ok_url)


def test_pr37a_four_way_runtime_timeout_inf_neg_zero_parity() -> None:
    with _LoopbackHTTPServer() as server:
        # Backend 1: Sync HTTPTransport
        _run_sync_matrix(server)

        # Backend 2: Async default (AnyIOBackend under asyncio)
        anyio.run(_run_async_matrix, server, backend="asyncio")

        # Backend 3: Async opt-in (_AsyncIONetworkBackend under asyncio)
        async def _run_opt_in() -> None:
            await _run_async_matrix(server, network_backend=_AsyncIONetworkBackend())

        anyio.run(_run_opt_in, backend="asyncio")

        # Backend 4: Trio (TrioBackend under trio)
        anyio.run(_run_async_matrix, server, backend="trio")


def test_pr37a_normalize_timeout_extension_fast_path_and_non_mutation() -> None:
    # Missing timeout returns original dict; timeout=None is stripped cleanly
    ext_empty: dict[str, typing.Any] = {}
    assert _normalize_timeout_extension(ext_empty, clamp_negative=False) is ext_empty
    ext_none: dict[str, typing.Any] = {"timeout": None}
    assert _normalize_timeout_extension(ext_none, clamp_negative=True) == {}
    assert ext_none == {"timeout": None}

    # Normal positive finite / None values return exact original object
    ext_fast: dict[str, typing.Any] = {
        "timeout": {"connect": 5.0, "read": None, "write": 1, "pool": 2.0}
    }
    assert _normalize_timeout_extension(ext_fast, clamp_negative=False) is ext_fast
    assert _normalize_timeout_extension(ext_fast, clamp_negative=True) is ext_fast

    # math.inf -> None without mutating input dict
    orig_inf_timeout = {
        "connect": math.inf,
        "read": math.inf,
        "write": 5.0,
        "pool": None,
    }
    ext_inf: dict[str, typing.Any] = {"timeout": orig_inf_timeout, "extra": 1}
    norm_inf = _normalize_timeout_extension(ext_inf, clamp_negative=False)
    assert norm_inf is not ext_inf
    assert norm_inf["extra"] == 1
    assert norm_inf["timeout"] == {
        "connect": None,
        "read": None,
        "write": 5.0,
        "pool": None,
    }
    assert orig_inf_timeout["connect"] == math.inf

    # clamp_negative=False leaves negatives untouched (returns original object)
    ext_neg: dict[str, typing.Any] = {
        "timeout": {"connect": -1.0, "read": -math.inf, "write": 5.0, "pool": 0.0}
    }
    assert _normalize_timeout_extension(ext_neg, clamp_negative=False) is ext_neg

    # clamp_negative=True clamps negatives to 0.0 without mutating original
    norm_neg = _normalize_timeout_extension(ext_neg, clamp_negative=True)
    assert norm_neg is not ext_neg
    assert norm_neg["timeout"] == {
        "connect": 0.0,
        "read": 0.0,
        "write": 5.0,
        "pool": 0.0,
    }
    assert ext_neg["timeout"]["connect"] == -1.0

    # Mixed math.inf + negative clamps both in one normalized copy
    ext_mix: dict[str, typing.Any] = {
        "timeout": {"connect": math.inf, "read": -2.0, "write": 1.0, "pool": None}
    }
    norm_mix = _normalize_timeout_extension(ext_mix, clamp_negative=True)
    assert norm_mix["timeout"] == {
        "connect": None,
        "read": 0.0,
        "write": 1.0,
        "pool": None,
    }


def test_pr37a_timeout_guarded_sync_stream_and_backend_units() -> None:
    class _DummyStream(httpcore.NetworkStream):
        def __init__(self) -> None:
            self.writes: list[bytes] = []
            self.closed = False
            self.tls_calls = 0

        def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
            return b"data"

        def write(self, buffer: bytes, timeout: float | None = None) -> None:
            self.writes.append(buffer)

        def close(self) -> None:
            self.closed = True

        def start_tls(
            self,
            ssl_context: ssl.SSLContext,
            server_hostname: str | None = None,
            timeout: float | None = None,
        ) -> httpcore.NetworkStream:
            self.tls_calls += 1
            return _DummyStream()

        def get_extra_info(self, info: str) -> typing.Any:
            return f"info:{info}"

    class _DummyBackend(httpcore.NetworkBackend):
        def __init__(self) -> None:
            self.sleeps: list[float] = []
            self.unix_paths: list[str] = []

        def connect_tcp(
            self,
            host: str,
            port: int,
            timeout: float | None = None,
            local_address: str | None = None,
            socket_options: typing.Iterable[typing.Any] | None = None,
        ) -> httpcore.NetworkStream:
            return _DummyStream()

        def connect_unix_socket(
            self,
            path: str,
            timeout: float | None = None,
            socket_options: typing.Iterable[typing.Any] | None = None,
        ) -> httpcore.NetworkStream:
            self.unix_paths.append(path)
            return _DummyStream()

        def sleep(self, seconds: float) -> None:
            self.sleeps.append(seconds)

    inner = _DummyStream()
    guarded = _TimeoutGuardedSyncStream(inner)

    # write(b"") is a no-op even when timeout <= 0 (matches AnyIO/Trio/SyncStream)
    guarded.write(b"", timeout=0.0)
    guarded.write(b"", timeout=-1.0)
    assert inner.writes == []

    # write/read/start_tls with timeout <= 0 raise matching httpcore timeout;
    # start_tls also closes the underlying stream on timeout to avoid leaking sockets.
    for non_pos in (0.0, -1.0):
        with pytest.raises(httpcore.WriteTimeout):
            guarded.write(b"abc", timeout=non_pos)
        with pytest.raises(httpcore.ReadTimeout):
            guarded.read(16, timeout=non_pos)

        inner_tls = _DummyStream()
        guarded_tls = _TimeoutGuardedSyncStream(inner_tls)
        with pytest.raises(httpcore.ConnectTimeout):
            guarded_tls.start_tls(
                ssl.create_default_context(), server_hostname="a", timeout=non_pos
            )
        assert inner_tls.closed is True
        assert inner_tls.tls_calls == 0
    assert inner.writes == []
    assert inner.closed is False

    # Positive/None timeouts delegate cleanly and start_tls wraps the new stream
    guarded.write(b"ok", timeout=5.0)
    assert inner.writes == [b"ok"]
    assert guarded.read(16, timeout=5.0) == b"data"
    assert guarded.get_extra_info("socket") == "info:socket"
    tls_wrapped = guarded.start_tls(
        ssl.create_default_context(), server_hostname="example.com", timeout=5.0
    )
    assert isinstance(tls_wrapped, _TimeoutGuardedSyncStream)
    with pytest.raises(httpcore.ReadTimeout):
        tls_wrapped.read(8, timeout=0.0)
    guarded.close()
    assert inner.closed is True

    # _TimeoutGuardedSyncBackend: connect_tcp, connect_unix_socket, sleep
    dummy_backend = _DummyBackend()
    guarded_backend = _TimeoutGuardedSyncBackend(dummy_backend)
    with pytest.raises(httpcore.ConnectTimeout):
        guarded_backend.connect_tcp("127.0.0.1", 80, timeout=0.0)
    assert isinstance(
        guarded_backend.connect_tcp("127.0.0.1", 80, timeout=5.0),
        _TimeoutGuardedSyncStream,
    )
    with pytest.raises(httpcore.ConnectTimeout):
        guarded_backend.connect_unix_socket("/tmp/test.sock", timeout=0.0)
    assert isinstance(
        guarded_backend.connect_unix_socket("/tmp/test.sock", timeout=5.0),
        _TimeoutGuardedSyncStream,
    )
    assert dummy_backend.unix_paths == ["/tmp/test.sock"]
    guarded_backend.sleep(0.0)
    assert dummy_backend.sleeps == [0.0]

    # HTTPTransport wires _TimeoutGuardedSyncBackend into pool, HTTPProxy, & SOCKSProxy
    with httpx.HTTPTransport(trust_env=False) as t_direct:
        assert isinstance(t_direct._pool._network_backend, _TimeoutGuardedSyncBackend)
    with httpx.HTTPTransport(proxy="http://127.0.0.1:8080", trust_env=False) as t_http:
        assert isinstance(t_http._pool._network_backend, _TimeoutGuardedSyncBackend)
    with httpx.HTTPTransport(
        proxy="socks5://127.0.0.1:1080", trust_env=False
    ) as t_socks:
        assert isinstance(t_socks._pool._network_backend, _TimeoutGuardedSyncBackend)


def test_pr37a_lazy_httpcore_import_preserved() -> None:
    env = os.environ.copy()
    env["PYTHONPATH"] = os.path.dirname(
        os.path.dirname(os.path.abspath(httpx.__file__))
    )
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, httpx; assert 'httpcore' not in sys.modules; print('LAZY_OK')",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r}\nstdout={proc.stdout!r}"
    assert proc.stdout.strip() == "LAZY_OK"
