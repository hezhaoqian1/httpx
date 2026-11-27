from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import socket
import ssl
import subprocess
import sys
import time
import typing

import anyio
import httpcore
import pytest
import trustme

import httpx
from httpx._transports._asyncio_backend import (
    _READ_HIGH_WATER,
    _apply_socket_options,
    _AsyncIONetworkBackend,
    _AsyncIOProtocol,
    _AsyncIOStream,
    _AutoAsyncNetworkBackend,
    _await_with_timeout,
    _socket_is_readable,
    _wake_waiter,
)
from tests.lab.test_pr10b_async_transport_edges import (
    HTTP10_PAYLOAD_BYTES,
    _run_edge_server,
)
from tests.lab.test_pr10b_h2_and_proxy_connect import (
    H2_STREAM_128K_BYTES,
    TUNNEL_STREAM_64K_BYTES,
    _run_connect_proxy,
    _run_tls_origin,
)
from tests.lab.test_pr10b_tls_and_socket_edges import (
    STREAM_128K_BYTES,
    _run_server,
)

# ---------------------------------------------------------------------------
# 1. Opt-In Default Contract & Lazy-Import Guard (Fresh Subprocess)
# ---------------------------------------------------------------------------


def test_pr10b_default_transport_unchanged_and_lazy_import_preserved() -> None:
    # Default AsyncHTTPTransport MUST NOT opt into _AsyncIONetworkBackend
    default_transport = httpx.AsyncHTTPTransport(trust_env=False)
    assert isinstance(default_transport._pool, httpcore.AsyncConnectionPool)
    assert not isinstance(
        default_transport._pool._network_backend,
        (_AsyncIONetworkBackend, _AutoAsyncNetworkBackend),
    )

    # Explicit opt-in wires network_backend across direct pool & HTTP proxy pool
    opt_in_backend = _AutoAsyncNetworkBackend()
    direct_t = httpx.AsyncHTTPTransport(trust_env=False, network_backend=opt_in_backend)
    assert isinstance(direct_t._pool, httpcore.AsyncConnectionPool)
    assert direct_t._pool._network_backend is opt_in_backend

    proxy_t = httpx.AsyncHTTPTransport(
        proxy="http://127.0.0.1:8080",
        trust_env=False,
        network_backend=opt_in_backend,
    )
    assert isinstance(proxy_t._pool, httpcore.AsyncHTTPProxy)
    assert proxy_t._pool._network_backend is opt_in_backend

    # Fresh subprocess: `import httpx` MUST NOT eagerly import _asyncio_backend,
    # httpcore, or anyio
    probe = (
        "import sys\n"
        "import httpx\n"
        "forbidden = (\n"
        "    'httpcore',\n"
        "    'anyio',\n"
        "    'httpx._transports._asyncio_backend',\n"
        ")\n"
        "loaded = [m for m in forbidden if m in sys.modules]\n"
        "assert loaded == [], f'Eagerly imported: {loaded}'\n"
        "print('OPT_IN_LAZY_OK')\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        check=False,
        capture_output=True,
        text=True,
        timeout=15.0,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"
    assert proc.stdout.strip() == "OPT_IN_LAZY_OK"


# ---------------------------------------------------------------------------
# 2. Real-Socket Loopback Parity Across asyncio AND trio (_AutoAsyncNetworkBackend)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr10b_auto_backend_routing_keepalive_eof_stale_timeouts_and_cancel() -> (
    None
):
    backend = _AutoAsyncNetworkBackend()
    # Confirm sleep() routes cleanly and resolves backend for current async runtime
    await backend.sleep(0.001)
    resolved = backend._resolve_backend()
    # Second call hits cached _backend fast path
    assert backend._resolve_backend() is resolved

    is_trio = "trio" in sys.modules and isinstance(resolved, httpcore.TrioBackend)
    if is_trio:
        assert isinstance(resolved, httpcore.TrioBackend)
    else:
        assert isinstance(resolved, _AsyncIONetworkBackend)

    limits = httpx.Limits(max_connections=1, max_keepalive_connections=1)

    with _run_edge_server() as server:
        # (a) HTTP/1.0 close-delimited EOF
        expected_http10_sha = hashlib.sha256(server.http10_body).hexdigest()
        t_eof = httpx.AsyncHTTPTransport(
            limits=limits,
            trust_env=False,
            network_backend=_AutoAsyncNetworkBackend(),
        )
        async with httpx.AsyncClient(
            transport=t_eof, base_url=server.base_url, trust_env=False
        ) as c_eof:
            r_eof = await c_eof.get("/http10-eof")
            assert r_eof.status_code == 200
            assert r_eof.http_version == "HTTP/1.0"
            assert len(r_eof.content) == HTTP10_PAYLOAD_BYTES
            assert hashlib.sha256(r_eof.content).hexdigest() == expected_http10_sha
        assert await anyio.to_thread.run_sync(server.wait_zero_sockets) is True

        # (b) Keep-alive reuse + stale keep-alive peer-close recovery (is_readable)
        t_ka = httpx.AsyncHTTPTransport(
            limits=limits,
            trust_env=False,
            network_backend=_AutoAsyncNetworkBackend(),
        )
        async with httpx.AsyncClient(
            transport=t_ka, base_url=server.base_url, trust_env=False
        ) as c_ka:
            r_ok1 = await c_ka.get("/ok")
            r_ok2 = await c_ka.get("/ok")
            assert r_ok1.text == r_ok2.text == "ok"
            accepted_ka = server.total_accepted

            r_first = await c_ka.get("/keepalive-then-close")
            assert r_first.text == "first"
            assert server.total_accepted == accepted_ka  # Reused keep-alive socket

            server.peer_close_gate.set()
            assert await anyio.to_thread.run_sync(server.wait_zero_sockets) is True
            await anyio.sleep(0.01)

            r_reconn = await c_ka.get("/ok")
            assert r_reconn.status_code == 200 and r_reconn.text == "ok"
            assert server.total_accepted == accepted_ka + 1
        assert await anyio.to_thread.run_sync(server.wait_zero_sockets) is True

        # (c) ReadTimeout + dirty socket cleanup
        t_rt = httpx.AsyncHTTPTransport(
            limits=limits,
            trust_env=False,
            network_backend=_AutoAsyncNetworkBackend(),
        )
        async with httpx.AsyncClient(
            transport=t_rt,
            base_url=server.base_url,
            timeout=httpx.Timeout(5.0, read=0.12),
            trust_env=False,
        ) as c_rt:
            t0 = time.monotonic()
            with pytest.raises(httpx.ReadTimeout):
                await c_rt.get("/hang-headers")
            assert (time.monotonic() - t0) < 1.0
            assert await anyio.to_thread.run_sync(server.wait_zero_sockets) is True

        # (d) Mid-stream CancelScope cancellation + follow-up recovery
        t_cancel = httpx.AsyncHTTPTransport(
            limits=limits,
            trust_env=False,
            network_backend=_AutoAsyncNetworkBackend(),
        )
        async with httpx.AsyncClient(
            transport=t_cancel,
            base_url=server.base_url,
            timeout=httpx.Timeout(5.0, read=5.0, pool=1.0),
            trust_env=False,
        ) as c_cancel:
            with anyio.CancelScope() as scope:
                async with c_cancel.stream("GET", "/slow-stream") as resp:
                    ait = resp.aiter_bytes()
                    assert isinstance(ait, typing.AsyncGenerator)
                    async with contextlib.aclosing(ait) as gen:
                        assert await gen.__anext__() == b"chunk-one\n"

                        async def _cancel_soon() -> None:
                            await anyio.sleep(0.01)
                            scope.cancel()

                        async with anyio.create_task_group() as tg:
                            tg.start_soon(_cancel_soon)
                            await gen.__anext__()
            assert scope.cancelled_caught is True
            assert await anyio.to_thread.run_sync(server.wait_zero_sockets) is True

            r_after = await c_cancel.get("/ok")
            assert r_after.status_code == 200 and r_after.text == "ok"
        assert await anyio.to_thread.run_sync(server.wait_zero_sockets) is True
        assert server.active_sockets == 0

    # (e) ConnectError on unbound port
    probe_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe_sock.bind(("127.0.0.1", 0))
    unused_port = probe_sock.getsockname()[1]
    probe_sock.close()

    t_err = httpx.AsyncHTTPTransport(
        trust_env=False, network_backend=_AutoAsyncNetworkBackend()
    )
    async with httpx.AsyncClient(
        transport=t_err, timeout=httpx.Timeout(5.0, connect=5.0), trust_env=False
    ) as c_err:
        with pytest.raises(httpx.ConnectError):
            await c_err.get(f"http://127.0.0.1:{unused_port}/nope")


@pytest.mark.anyio
async def test_pr10b_auto_backend_tls_local_addr_socket_opts_and_write_timeout() -> (
    None
):
    ca = trustme.CA()
    cert = ca.issue_cert("127.0.0.1")

    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    cert.configure_cert(server_ctx)
    server_ctx.set_alpn_protocols(["http/1.1"])

    trusted_ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH)
    ca.configure_trust(trusted_ctx)
    trusted_ctx.set_alpn_protocols(["http/1.1"])

    untrusted_ca = trustme.CA()
    untrusted_ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH)
    untrusted_ca.configure_trust(untrusted_ctx)

    limits = httpx.Limits(max_connections=1, max_keepalive_connections=1)

    # (a) TLS + ALPN http/1.1 + 128 KiB stream + untrusted CA ConnectError
    with _run_server(ssl_context=server_ctx) as tls_server:
        expected_128k_sha = hashlib.sha256(tls_server.stream_128k).hexdigest()
        t_tls = httpx.AsyncHTTPTransport(
            verify=trusted_ctx,
            limits=limits,
            trust_env=False,
            network_backend=_AutoAsyncNetworkBackend(),
        )
        async with httpx.AsyncClient(
            transport=t_tls, base_url=tls_server.base_url, trust_env=False
        ) as c_tls:
            r1 = await c_tls.get("/ping")
            assert r1.status_code == 200 and r1.text == "peer=127.0.0.1"
            ssl_obj = r1.extensions["network_stream"].get_extra_info("ssl_object")
            assert ssl_obj is not None
            assert ssl_obj.selected_alpn_protocol() == "http/1.1"

            async with c_tls.stream("GET", "/stream-128k") as r2:
                hasher = hashlib.sha256()
                total_128k = 0
                async for chunk in r2.aiter_bytes():
                    hasher.update(chunk)
                    total_128k += len(chunk)
                assert total_128k == STREAM_128K_BYTES
                assert hasher.hexdigest() == expected_128k_sha
            assert tls_server.total_accepted == 1
        assert await anyio.to_thread.run_sync(tls_server.wait_zero_sockets) is True

        t_bad_tls = httpx.AsyncHTTPTransport(
            verify=untrusted_ctx,
            trust_env=False,
            network_backend=_AutoAsyncNetworkBackend(),
        )
        async with httpx.AsyncClient(
            transport=t_bad_tls, base_url=tls_server.base_url, trust_env=False
        ) as c_bad:
            with pytest.raises(httpx.ConnectError):
                await c_bad.get("/ping")
        assert await anyio.to_thread.run_sync(tls_server.wait_zero_sockets) is True

    # (b) local_address="127.0.0.1" + socket_options + invalid local_address
    with _run_server() as plain_server:
        t_local = httpx.AsyncHTTPTransport(
            local_address="127.0.0.1",
            socket_options=[(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)],
            trust_env=False,
            network_backend=_AutoAsyncNetworkBackend(),
        )
        async with httpx.AsyncClient(
            transport=t_local, base_url=plain_server.base_url, trust_env=False
        ) as c_local:
            r_local = await c_local.get("/ping")
            assert r_local.status_code == 200 and r_local.text == "peer=127.0.0.1"
        assert await anyio.to_thread.run_sync(plain_server.wait_zero_sockets) is True

        t_bad_local = httpx.AsyncHTTPTransport(
            local_address="not-a-valid-ip",
            trust_env=False,
            network_backend=_AutoAsyncNetworkBackend(),
        )
        async with httpx.AsyncClient(
            transport=t_bad_local, base_url=plain_server.base_url, trust_env=False
        ) as c_bad_local:
            with pytest.raises(httpx.ConnectError):
                await c_bad_local.get("/ping")

    # (c) Stalled-peer WriteTimeout
    async def _bounded_chunks() -> typing.AsyncIterator[bytes]:
        chunk = b"W" * 65536
        for _ in range(64):
            yield chunk

    with _run_server(stall_reads=True) as stall_server:
        t_wt = httpx.AsyncHTTPTransport(
            socket_options=[(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)],
            trust_env=False,
            network_backend=_AutoAsyncNetworkBackend(),
        )
        async with httpx.AsyncClient(
            transport=t_wt,
            base_url=stall_server.base_url,
            timeout=httpx.Timeout(5.0, write=0.1),
            trust_env=False,
        ) as c_wt:
            t0 = time.monotonic()
            with pytest.raises(httpx.WriteTimeout):
                await c_wt.post(
                    "/stalled",
                    content=_bounded_chunks(),
                    headers={"Content-Length": str(64 * 65536)},
                )
            assert (time.monotonic() - t0) < 2.0
        stall_server.release_event.set()
        assert await anyio.to_thread.run_sync(stall_server.wait_zero_sockets) is True


@pytest.mark.anyio
async def test_pr10b_auto_backend_h2_multiplexing_and_proxy_connect_start_tls() -> None:
    limits = httpx.Limits(max_connections=1, max_keepalive_connections=1)

    # (a) HTTP/2 over TLS (ALPN h2) 8-way multiplexing + 128 KiB flow-controlled stream
    with _run_tls_origin(alpn_protocols=["h2", "http/1.1"]) as (origin, client_ctx):
        expected_sha = hashlib.sha256(origin.stream_128k).hexdigest()
        t_h2 = httpx.AsyncHTTPTransport(
            verify=client_ctx,
            http2=True,
            limits=limits,
            trust_env=False,
            network_backend=_AutoAsyncNetworkBackend(),
        )
        async with httpx.AsyncClient(
            transport=t_h2, base_url=origin.base_url, trust_env=False
        ) as c_h2:
            seen: dict[int, tuple[str, str]] = {}

            async def _fetch(idx: int) -> None:
                resp = await c_h2.get(f"/h2-echo?id={idx}")
                assert resp.status_code == 200
                seen[idx] = (resp.http_version, str(resp.json()["path"]))

            async with anyio.create_task_group() as tg:
                for i in range(8):
                    tg.start_soon(_fetch, i)
            assert len(seen) == 8
            for i in range(8):
                assert seen[i] == ("HTTP/2", f"/h2-echo?id={i}")
            assert origin.total_accepted == 1

            async with c_h2.stream("GET", "/h2-stream-128k") as s_resp:
                assert s_resp.http_version == "HTTP/2"
                h = hashlib.sha256()
                total = 0
                async for chunk in s_resp.aiter_bytes():
                    h.update(chunk)
                    total += len(chunk)
                assert total == H2_STREAM_128K_BYTES
                assert h.hexdigest() == expected_sha
            assert origin.total_accepted == 1
        assert await anyio.to_thread.run_sync(origin.wait_zero_sockets) is True

    # (b) HTTP Proxy CONNECT + start_tls + 64 KiB stream + 407 ProxyError
    expected_basic = "Basic " + base64.b64encode(b"puser:ppass").decode("ascii")
    with (
        _run_tls_origin(alpn_protocols=["http/1.1"]) as (origin2, client_ctx2),
        _run_connect_proxy(expected_auth=expected_basic) as proxy,
    ):
        expected_64k_sha = hashlib.sha256(origin2.stream_64k).hexdigest()
        t_proxy = httpx.AsyncHTTPTransport(
            verify=client_ctx2,
            limits=limits,
            proxy=f"http://puser:ppass@127.0.0.1:{proxy.port}",
            trust_env=False,
            network_backend=_AutoAsyncNetworkBackend(),
        )
        async with httpx.AsyncClient(
            transport=t_proxy, base_url=origin2.base_url, trust_env=False
        ) as c_proxy:
            r1 = await c_proxy.get("/tunnel-ping")
            assert r1.status_code == 200 and r1.json() == {"via": "tls-origin"}
            async with c_proxy.stream("GET", "/tunnel-64k") as r2:
                h2_sha = hashlib.sha256()
                n_bytes = 0
                async for chunk in r2.aiter_bytes():
                    h2_sha.update(chunk)
                    n_bytes += len(chunk)
                assert n_bytes == TUNNEL_STREAM_64K_BYTES
                assert h2_sha.hexdigest() == expected_64k_sha
            assert proxy.connect_count == 1
            assert origin2.total_accepted == 1
            assert "proxy-authorization" not in origin2.header_names
        assert await anyio.to_thread.run_sync(proxy.wait_zero_sockets) is True
        assert await anyio.to_thread.run_sync(origin2.wait_zero_sockets) is True

        t_proxy_407 = httpx.AsyncHTTPTransport(
            verify=client_ctx2,
            limits=limits,
            proxy=f"http://bad:creds@127.0.0.1:{proxy.port}",
            trust_env=False,
            network_backend=_AutoAsyncNetworkBackend(),
        )
        async with httpx.AsyncClient(
            transport=t_proxy_407, base_url=origin2.base_url, trust_env=False
        ) as c_407:
            with pytest.raises(httpx.ProxyError):
                await c_407.get("/tunnel-ping")
        assert await anyio.to_thread.run_sync(proxy.wait_zero_sockets) is True


# ---------------------------------------------------------------------------
# 3. Direct Unit Tests Driving 100.0% Branch Coverage on _asyncio_backend.py
# ---------------------------------------------------------------------------


class _FakeTransport(asyncio.Transport):
    def __init__(
        self,
        *,
        extra: dict[str, typing.Any] | None = None,
        write_error: OSError | None = None,
        pause_on_write_proto: _AsyncIOProtocol | None = None,
    ) -> None:
        super().__init__(extra=extra)
        self.closing = False
        self.paused_reads = 0
        self.resumed_reads = 0
        self.written: list[bytes] = []
        self.write_error = write_error
        self.pause_on_write_proto = pause_on_write_proto

    def is_closing(self) -> bool:
        return self.closing

    def close(self) -> None:
        self.closing = True

    def pause_reading(self) -> None:
        self.paused_reads += 1

    def resume_reading(self) -> None:
        self.resumed_reads += 1

    def write(self, data: bytes | bytearray | memoryview) -> None:
        if self.write_error is not None:
            raise self.write_error
        self.written.append(bytes(data))
        if self.pause_on_write_proto is not None:
            self.pause_on_write_proto.pause_writing()


def test_pr10b_unit_protocol_drain_buffer_helpers_and_socket_options(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run() -> None:
        loop = asyncio.get_running_loop()

        # (a) _wake_waiter on None, active Future, and already-done Future
        _wake_waiter(None, True)
        fut: asyncio.Future[bool] = loop.create_future()
        _wake_waiter(fut, True)
        assert fut.result() is True
        _wake_waiter(fut, False)

        # (b) _await_with_timeout: timeout=None, timeout<=0, timeout expiry, cancel
        async def _instant() -> int:
            return 42

        assert await _await_with_timeout(_instant(), None, loop) == 42
        with pytest.raises(TimeoutError):
            await _await_with_timeout(_instant(), 0.0, loop)

        async def _slow() -> None:
            await asyncio.sleep(5.0)

        with pytest.raises(TimeoutError):
            await _await_with_timeout(_slow(), 0.01, loop)

        # External task cancellation while inner coroutine is suspended
        outer = loop.create_task(_await_with_timeout(_slow(), 5.0, loop))
        await asyncio.sleep(0.01)
        outer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await outer

        # Defensive path: outer CancelledError arrives while inner task is still running
        class _PendingInnerTaskWrapper:
            def __init__(self, inner: asyncio.Task[typing.Any]) -> None:
                self._inner = inner
                self._first = True

            def done(self) -> bool:
                return self._inner.done()

            def cancel(self) -> bool:
                return self._inner.cancel()

            def __await__(self) -> typing.Generator[typing.Any, None, typing.Any]:
                if self._first:
                    self._first = False
                    raise asyncio.CancelledError()
                return self._inner.__await__()

        inner_holder: list[asyncio.Task[typing.Any]] = []
        orig_create_task = loop.create_task

        def _wrapped_create_task(
            coro: typing.Coroutine[typing.Any, typing.Any, typing.Any],
        ) -> typing.Any:
            t = orig_create_task(coro)
            inner_holder.append(t)
            return _PendingInnerTaskWrapper(t)

        monkeypatch.setattr(loop, "create_task", _wrapped_create_task)
        try:
            with pytest.raises(asyncio.CancelledError):
                await _await_with_timeout(_slow(), 5.0, loop)
        finally:
            monkeypatch.setattr(loop, "create_task", orig_create_task)
        assert len(inner_holder) == 1
        assert inner_holder[0].cancelled()

        # (c) _socket_is_readable: None, readable/non-readable pair, closed fd
        assert _socket_is_readable(None) is False
        s_a, s_b = socket.socketpair()
        try:
            assert _socket_is_readable(s_a) is False
            s_b.sendall(b"x")
            assert _socket_is_readable(s_a) is True
        finally:
            s_a.close()
            s_b.close()
        assert _socket_is_readable(s_a) is True

        # (d) _apply_socket_options: sock is None fast return
        tr_no_sock = _FakeTransport(extra={})
        _apply_socket_options(tr_no_sock, None, set_nodelay=True)

        # (e) _AsyncIOProtocol + _drain_buffer all branches + high/low watermarks
        proto = _AsyncIOProtocol()
        tr = _FakeTransport(
            extra={
                "ssl_object": "fake-ssl",
                "sockname": ("127.0.0.1", 1111),
                "peername": ("127.0.0.1", 2222),
                "socket": None,
                "custom_key": "custom-val",
            }
        )
        proto.connection_made(tr)
        stream = _AsyncIOStream(loop=loop, transport=tr, protocol=proto)

        # Empty data ignored
        proto.data_received(b"")
        assert proto.buffered_bytes == 0

        # Oversized head slice (head_len > max_bytes)
        proto.data_received(b"abcdef")
        assert await stream.read(2) == b"ab"
        # Single-chunk popleft (len(chunks) == 1)
        assert await stream.read(10) == b"cdef"

        # Multi-chunk coalesce: exact fit (total == max_bytes)
        proto.data_received(b"12")
        proto.data_received(b"34")
        proto.data_received(b"56")
        assert await stream.read(4) == b"1234"
        assert await stream.read(4) == b"56"

        # Multi-chunk coalesce: partial split on 2nd chunk
        proto.data_received(b"aa")
        proto.data_received(b"bbbb")
        assert await stream.read(4) == b"aabb"
        assert await stream.read(4) == b"bb"

        # Multi-chunk coalesce: all chunks fit (< max_bytes)
        proto.data_received(b"x")
        proto.data_received(b"y")
        assert await stream.read(10) == b"xy"

        # High-water pause_reading & low-water resume_reading
        big = b"Z" * _READ_HIGH_WATER
        proto.data_received(big)
        assert proto.reading_paused is True
        assert tr.paused_reads == 1
        got = await stream.read(_READ_HIGH_WATER)
        assert len(got) == _READ_HIGH_WATER
        assert proto.reading_paused is False
        assert tr.resumed_reads == 1

        # get_extra_info: all 5 known keys + unknown key + buffered is_readable
        assert stream.get_extra_info("ssl_object") == "fake-ssl"
        assert stream.get_extra_info("client_addr") == ("127.0.0.1", 1111)
        assert stream.get_extra_info("server_addr") == ("127.0.0.1", 2222)
        assert stream.get_extra_info("socket") is None
        assert stream.get_extra_info("custom_key") == "custom-val"
        assert stream.get_extra_info("is_readable") is False
        proto.data_received(b"q")
        assert stream.get_extra_info("is_readable") is True
        assert await stream.read(1) == b"q"

        # read() with timeout <= 0, timeout=None woken by data, and eof
        with pytest.raises(httpcore.ReadTimeout):
            await stream.read(8, timeout=0.0)
        loop.call_soon(proto.data_received, b"late")
        assert await stream.read(8, timeout=None) == b"late"

        # Idempotent double aclose()
        await stream.aclose()
        await stream.aclose()
        assert proto.closed is True
        assert tr.closing is True

        # read() on closed stream (without eof) -> ReadError
        with pytest.raises(httpcore.ReadError):
            await stream.read(8)

        # read() when proto.error is set -> ReadError
        proto_err = _AsyncIOProtocol()
        tr_err = _FakeTransport()
        proto_err.connection_made(tr_err)
        proto_err.connection_lost(ConnectionResetError("boom"))
        stream_err = _AsyncIOStream(loop=loop, transport=tr_err, protocol=proto_err)
        with pytest.raises(httpcore.ReadError, match="boom"):
            await stream_err.read(8)
        with pytest.raises(httpcore.WriteError, match="boom"):
            await stream_err.write(b"hi")

    asyncio.run(_run())


def test_pr10b_unit_write_backpressure_start_tls_and_connect_error_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run() -> None:
        loop = asyncio.get_running_loop()

        # (a) write() empty buffer, closed stream, transport.write OSError
        proto_w = _AsyncIOProtocol()
        tr_w = _FakeTransport()
        proto_w.connection_made(tr_w)
        s_w = _AsyncIOStream(loop=loop, transport=tr_w, protocol=proto_w)
        await s_w.write(b"")
        assert tr_w.written == []

        # pause_writing BEFORE write -> timeout <= 0 -> WriteTimeout
        proto_w.pause_writing()
        with pytest.raises(httpcore.WriteTimeout):
            await s_w.write(b"abc", timeout=0.0)

        # pause_writing BEFORE write -> resume_writing wakes waiter -> succeeds
        loop.call_soon(proto_w.resume_writing)
        await s_w.write(b"abc", timeout=1.0)
        assert tr_w.written == [b"abc"]

        # pause_writing BEFORE write -> connection_lost(error) -> WriteError
        proto_w.pause_writing()
        proto_w.error = OSError("broken-pipe")
        with pytest.raises(httpcore.WriteError, match="broken-pipe"):
            await s_w._wait_write_ready(deadline=loop.time() + 1.0)

        # pause_writing BEFORE write -> closed without error -> WriteError
        proto_w2 = _AsyncIOProtocol()
        tr_w2 = _FakeTransport()
        proto_w2.connection_made(tr_w2)
        s_w2 = _AsyncIOStream(loop=loop, transport=tr_w2, protocol=proto_w2)
        proto_w2.pause_writing()
        tr_w2.close()
        with pytest.raises(httpcore.WriteError, match="Connection closed"):
            await s_w2._wait_write_ready(deadline=loop.time() + 1.0)
        with pytest.raises(httpcore.WriteError, match="Stream is closed"):
            await s_w2.write(b"x")

        # transport.write raises OSError -> WriteError
        proto_w3 = _AsyncIOProtocol()
        tr_w3 = _FakeTransport(write_error=OSError("send-fail"))
        proto_w3.connection_made(tr_w3)
        s_w3 = _AsyncIOStream(loop=loop, transport=tr_w3, protocol=proto_w3)
        with pytest.raises(httpcore.WriteError, match="send-fail"):
            await s_w3.write(b"x")

        # transport.write triggers pause_writing AFTER write -> _wait_write_ready
        proto_w4 = _AsyncIOProtocol()
        tr_w4 = _FakeTransport(pause_on_write_proto=proto_w4)
        proto_w4.connection_made(tr_w4)
        s_w4 = _AsyncIOStream(loop=loop, transport=tr_w4, protocol=proto_w4)
        loop.call_soon(proto_w4.resume_writing)
        await s_w4.write(b"big", timeout=None)
        assert tr_w4.written == [b"big"]

        # (b) start_tls: paused reading resume, timeout<=0 -> ConnectTimeout, cancel
        proto_tls = _AsyncIOProtocol()
        tr_tls = _FakeTransport()
        proto_tls.connection_made(tr_tls)
        proto_tls.reading_paused = True
        s_tls = _AsyncIOStream(loop=loop, transport=tr_tls, protocol=proto_tls)
        ssl_ctx = ssl.create_default_context()

        async def _fake_start_tls(*args: typing.Any, **kwargs: typing.Any) -> None:
            await asyncio.sleep(5.0)

        monkeypatch.setattr(loop, "start_tls", _fake_start_tls)
        with pytest.raises(httpcore.ConnectTimeout):
            await s_tls.start_tls(ssl_ctx, server_hostname="example.com", timeout=0.0)
        assert tr_tls.resumed_reads == 1
        assert proto_tls.closed is True

        # start_tls cancellation cleans up and re-raises CancelledError
        proto_tls2 = _AsyncIOProtocol()
        tr_tls2 = _FakeTransport()
        proto_tls2.connection_made(tr_tls2)
        s_tls2 = _AsyncIOStream(loop=loop, transport=tr_tls2, protocol=proto_tls2)
        tls_task = loop.create_task(
            s_tls2.start_tls(ssl_ctx, server_hostname="example.com", timeout=5.0)
        )
        await asyncio.sleep(0.01)
        tls_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await tls_task
        assert proto_tls2.closed is True

        # (c) connect_tcp: timeout<=0 -> ConnectTimeout & invalid socket option OSError
        backend = _AsyncIONetworkBackend()
        with pytest.raises(httpcore.ConnectTimeout):
            await backend.connect_tcp("127.0.0.1", 80, timeout=0.0)

        with _run_server() as srv:
            with pytest.raises(httpcore.ConnectError):
                await backend.connect_tcp(
                    "127.0.0.1",
                    srv.port,
                    timeout=2.0,
                    socket_options=[(99999, 99999, 1)],
                )

    asyncio.run(_run())


def test_pr10b_v2_red_team_security_and_lifecycle_regressions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run() -> None:
        loop = asyncio.get_running_loop()
        ssl_ctx = ssl.create_default_context()

        # 1a. CVE-2011-0411: Pre-TLS buffered plaintext MUST close & raise ConnectError
        proto_inj = _AsyncIOProtocol()
        tr_inj = _FakeTransport()
        proto_inj.connection_made(tr_inj)
        proto_inj.data_received(b"INJECTED-PLAINTEXT")
        s_inj = _AsyncIOStream(loop=loop, transport=tr_inj, protocol=proto_inj)
        with pytest.raises(httpcore.ConnectError):
            await s_inj.start_tls(ssl_ctx, server_hostname="example.com", timeout=1.0)
        assert proto_inj.closed is True
        assert tr_inj.closing is True

        # 1b. loop.start_tls returning None transport MUST close & raise ConnectError
        proto_none = _AsyncIOProtocol()
        tr_none = _FakeTransport()
        proto_none.connection_made(tr_none)
        s_none = _AsyncIOStream(loop=loop, transport=tr_none, protocol=proto_none)

        async def _return_none(*args: typing.Any, **kwargs: typing.Any) -> None:
            return None

        monkeypatch.setattr(loop, "start_tls", _return_none)
        with pytest.raises(httpcore.ConnectError):
            await s_none.start_tls(ssl_ctx, server_hostname="example.com", timeout=1.0)
        assert proto_none.closed is True
        assert tr_none.closing is True

        # 2a. connection_lost(err) while suspended in pause_writing -> WriteError
        proto_lost = _AsyncIOProtocol()
        tr_lost = _FakeTransport()
        proto_lost.connection_made(tr_lost)
        proto_lost.pause_writing()
        s_lost = _AsyncIOStream(loop=loop, transport=tr_lost, protocol=proto_lost)
        write_task = loop.create_task(s_lost.write(b"payload", timeout=1.0))
        await asyncio.sleep(0)
        proto_lost.connection_lost(ConnectionResetError("boom"))
        with pytest.raises(httpcore.WriteError, match="boom"):
            await write_task

        # 2a-ii. connection_lost(None) while suspended in pause_writing -> WriteError
        proto_lost_eof = _AsyncIOProtocol()
        tr_lost_eof = _FakeTransport()
        proto_lost_eof.connection_made(tr_lost_eof)
        proto_lost_eof.pause_writing()
        s_lost_eof = _AsyncIOStream(
            loop=loop, transport=tr_lost_eof, protocol=proto_lost_eof
        )
        write_task_eof = loop.create_task(s_lost_eof.write(b"payload", timeout=1.0))
        await asyncio.sleep(0)
        proto_lost_eof.connection_lost(None)
        with pytest.raises(httpcore.WriteError, match="Connection closed"):
            await write_task_eof

        # 2b. Monotonic write deadline across BOTH pre-write and post-write pauses
        proto_mono = _AsyncIOProtocol()
        tr_mono = _FakeTransport(pause_on_write_proto=proto_mono)
        proto_mono.connection_made(tr_mono)
        proto_mono.pause_writing()
        s_mono = _AsyncIOStream(loop=loop, transport=tr_mono, protocol=proto_mono)
        loop.call_later(0.10, proto_mono.resume_writing)
        t0 = time.monotonic()
        with pytest.raises(httpcore.WriteTimeout):
            await s_mono.write(b"payload", timeout=0.18)
        elapsed = time.monotonic() - t0
        assert elapsed < 0.25

        # 3. Local aclose() + next-tick connection_lost(None) -> read() STILL ReadError
        proto_cl = _AsyncIOProtocol()
        tr_cl = _FakeTransport()
        proto_cl.connection_made(tr_cl)
        s_cl = _AsyncIOStream(loop=loop, transport=tr_cl, protocol=proto_cl)
        await s_cl.aclose()
        proto_cl.connection_lost(None)
        with pytest.raises(httpcore.ReadError):
            await s_cl.read(16)

        # 3b. Closed stream without eof/closed_locally also raises ReadError
        proto_closed_only = _AsyncIOProtocol()
        tr_closed_only = _FakeTransport()
        proto_closed_only.connection_made(tr_closed_only)
        proto_closed_only.closed = True
        s_closed_only = _AsyncIOStream(
            loop=loop, transport=tr_closed_only, protocol=proto_closed_only
        )
        with pytest.raises(httpcore.ReadError, match="Stream is closed"):
            await s_closed_only.read(16)

        # 4. Out-of-range port (negative and > 65535) -> mapped to ConnectError
        backend = _AsyncIONetworkBackend()
        assert backend._is_httpx_asyncio_backend is True
        with pytest.raises(httpcore.ConnectError, match="Invalid port"):
            await backend.connect_tcp("127.0.0.1", 123456, timeout=2.0)
        with pytest.raises(httpcore.ConnectError, match="Invalid port"):
            await backend.connect_tcp("127.0.0.1", -1, timeout=2.0)

        # 5. Windows connect_unix_socket raises ConnectError cleanly (direct + auto)
        monkeypatch.setattr(sys, "platform", "win32")
        with pytest.raises(httpcore.ConnectError, match="Windows"):
            await backend.connect_unix_socket("/tmp/x.sock")
        auto_backend = _AutoAsyncNetworkBackend()
        assert auto_backend._is_httpx_asyncio_backend is True
        with pytest.raises(httpcore.ConnectError, match="Windows"):
            await auto_backend.connect_unix_socket("/tmp/x.sock")

    asyncio.run(_run())
