from __future__ import annotations

import asyncio
import contextlib
import json
import pathlib
import socket
import socketserver
import ssl
import sys
import threading
import time
import typing

import h2.config
import h2.connection
import h2.errors
import h2.events
import h2.exceptions
import h2.settings
import httpcore
import pytest
import trustme
from httpcore._async.interfaces import AsyncConnectionInterface
from httpcore._models import Origin, Request, Response

import httpx
from httpx._transports._asyncio_backend import _AutoAsyncNetworkBackend

sys.path.insert(
    0, str(pathlib.Path(__file__).resolve().parents[2] / "benchmarks" / "lab")
)
from bench_e2e_loopback import _LoopbackBenchServer  # noqa: E402
from proto_httpcore_pool import (  # noqa: E402
    FastLockOptimizedAsyncConnectionPool,
    OptimizedAsyncConnectionPool,
)

PoolClass = typing.Union[
    type[OptimizedAsyncConnectionPool],
    type[FastLockOptimizedAsyncConnectionPool],
]
POOL_CLASSES: tuple[PoolClass, ...] = (
    OptimizedAsyncConnectionPool,
    FastLockOptimizedAsyncConnectionPool,
)


def _make_client_with_pool(
    pool_cls: PoolClass,
    *,
    max_connections: int = 10,
    max_keepalive_connections: int = 10,
    keepalive_expiry: float | None = 30.0,
    http2: bool = False,
    verify: ssl.SSLContext | bool = True,
    timeout: httpx.Timeout | None = None,
) -> tuple[httpx.AsyncClient, OptimizedAsyncConnectionPool]:
    backend = _AutoAsyncNetworkBackend()
    limits = httpx.Limits(
        max_connections=max_connections,
        max_keepalive_connections=max_keepalive_connections,
        keepalive_expiry=keepalive_expiry,
    )
    transport = httpx.AsyncHTTPTransport(
        verify=verify,
        http2=http2,
        limits=limits,
        trust_env=False,
        network_backend=backend,
    )
    ssl_ctx = verify if isinstance(verify, ssl.SSLContext) else None
    pool = pool_cls(
        ssl_context=ssl_ctx,
        max_connections=max_connections,
        max_keepalive_connections=max_keepalive_connections,
        keepalive_expiry=keepalive_expiry,
        http1=True,
        http2=http2,
        network_backend=backend,
    )
    transport._pool = pool
    client = httpx.AsyncClient(
        transport=transport,
        trust_env=False,
        timeout=timeout if timeout is not None else httpx.Timeout(5.0),
    )
    return client, pool


async def _wait_zero_active(server: _LoopbackBenchServer, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while server.active_sockets > 0 and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    assert server.active_sockets == 0


# ---------------------------------------------------------------------------
# Local Peer-Close Stale Keep-Alive Server (Scenario 2b)
# ---------------------------------------------------------------------------


class _PeerCloseHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        server = self.server
        assert isinstance(server, _PeerCloseServer)
        sock = self.request
        assert isinstance(sock, socket.socket)
        server.on_open()
        try:
            with contextlib.suppress(OSError):
                sock.settimeout(1.0)
                buf = b""
                while b"\r\n\r\n" not in buf:
                    chunk = sock.recv(4096)
                    assert chunk
                    buf += chunk
                body = b'{"stale_test":true}'
                resp = (
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: application/json\r\n"
                    b"Content-Length: " + str(len(body)).encode("ascii") + b"\r\n"
                    b"Connection: keep-alive\r\n"
                    b"\r\n" + body
                )
                sock.sendall(resp)
        finally:
            server.on_close()


class _PeerCloseServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._active = 0
        self._total = 0
        super().__init__(("127.0.0.1", 0), _PeerCloseHandler)
        self.base_url = f"http://127.0.0.1:{self.server_address[1]}"
        self._thread = threading.Thread(
            target=self.serve_forever,
            kwargs={"poll_interval": 0.01},
            name="httpx-lab-peer-close",
            daemon=True,
        )

    @property
    def total_accepted(self) -> int:
        with self._cond:
            return self._total

    def on_open(self) -> None:
        with self._cond:
            self._active += 1
            self._total += 1

    def on_close(self) -> None:
        with self._cond:
            self._active -= 1
            self._cond.notify_all()

    def wait_zero_sockets(self, timeout: float = 2.0) -> bool:
        with self._cond:
            return self._cond.wait_for(lambda: self._active == 0, timeout=timeout)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self.wait_zero_sockets(timeout=2.0)
        self.shutdown()
        self.server_close()
        self._thread.join(timeout=5.0)


@contextlib.contextmanager
def _peer_close_server() -> typing.Iterator[_PeerCloseServer]:
    srv = _PeerCloseServer()
    srv.start()
    try:
        yield srv
    finally:
        srv.stop()


# ---------------------------------------------------------------------------
# Local TLS 1.3 + HTTP/2 Server (Configurable MAX_CONCURRENT_STREAMS + GOAWAY)
# ---------------------------------------------------------------------------


def _serve_h2_conn(conn_sock: ssl.SSLSocket, server: _LocalH2Server) -> None:
    h2_conn = h2.connection.H2Connection(
        config=h2.config.H2Configuration(client_side=False, header_encoding="utf-8")
    )
    h2_conn.initiate_connection()
    h2_conn.update_settings(
        {h2.settings.SettingCodes.MAX_CONCURRENT_STREAMS: server.max_concurrent_streams}
    )
    conn_sock.sendall(h2_conn.data_to_send())

    while not server.stopping:
        out = h2_conn.data_to_send()
        if out:
            conn_sock.sendall(out)

        raw = conn_sock.recv(65536)
        if not raw:
            return

        for event in h2_conn.receive_data(raw):
            if isinstance(event, h2.events.RequestReceived):
                hdr_map = {str(k).lower(): str(v) for k, v in event.headers}
                path = hdr_map[":path"]
                sid = event.stream_id
                body = json.dumps({"path": path, "stream_id": sid}).encode("utf-8")
                h2_conn.send_headers(
                    sid,
                    [
                        (":status", "200"),
                        ("content-type", "application/json"),
                        ("content-length", str(len(body))),
                    ],
                )
                h2_conn.send_data(sid, body, end_stream=True)
                if path == "/goaway-drain":
                    h2_conn.close_connection(
                        error_code=h2.errors.ErrorCodes.NO_ERROR,
                        last_stream_id=sid,
                    )


class _LocalH2Handler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        server = self.server
        assert isinstance(server, _LocalH2Server)
        raw_sock = self.request
        assert isinstance(raw_sock, socket.socket)
        raw_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        server.on_open()
        try:
            with contextlib.suppress(OSError, h2.exceptions.ProtocolError):
                with server.ssl_context.wrap_socket(
                    raw_sock, server_side=True
                ) as conn_sock:
                    assert conn_sock.selected_alpn_protocol() == "h2"
                    _serve_h2_conn(conn_sock, server)
        finally:
            server.on_close()


class _LocalH2Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        *,
        ssl_context: ssl.SSLContext,
        max_concurrent_streams: int,
    ) -> None:
        self.ssl_context = ssl_context
        self.max_concurrent_streams = max_concurrent_streams
        self.stopping = False
        self._cond = threading.Condition()
        self._active = 0
        self._total = 0
        super().__init__(("127.0.0.1", 0), _LocalH2Handler)
        self.base_url = f"https://127.0.0.1:{self.server_address[1]}"
        self._thread = threading.Thread(
            target=self.serve_forever,
            kwargs={"poll_interval": 0.01},
            name="httpx-lab-proto-h2",
            daemon=True,
        )

    @property
    def total_accepted(self) -> int:
        with self._cond:
            return self._total

    def on_open(self) -> None:
        with self._cond:
            self._active += 1
            self._total += 1

    def on_close(self) -> None:
        with self._cond:
            self._active -= 1
            self._cond.notify_all()

    def wait_zero_sockets(self, timeout: float = 2.0) -> bool:
        with self._cond:
            return self._cond.wait_for(lambda: self._active == 0, timeout=timeout)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self.stopping = True
        self.wait_zero_sockets(timeout=2.0)
        self.shutdown()
        self.server_close()
        self._thread.join(timeout=5.0)


@contextlib.contextmanager
def _local_h2_env(
    *, max_concurrent_streams: int = 64
) -> typing.Iterator[tuple[_LocalH2Server, ssl.SSLContext]]:
    ca = trustme.CA()
    cert = ca.issue_cert("127.0.0.1", "localhost")

    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    cert.configure_cert(server_ctx)
    server_ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    server_ctx.set_alpn_protocols(["h2"])

    client_ctx = ssl.create_default_context()
    ca.configure_trust(client_ctx)
    client_ctx.minimum_version = ssl.TLSVersion.TLSv1_3

    server = _LocalH2Server(
        ssl_context=server_ctx,
        max_concurrent_streams=max_concurrent_streams,
    )
    server.start()
    try:
        yield server, client_ctx
    finally:
        server.stop()


# ---------------------------------------------------------------------------
# Deterministic Mock Connections for Surgical Edge-Case Tests
# ---------------------------------------------------------------------------


class _SimpleAsyncStream:
    def __init__(
        self,
        *,
        body: bytes = b"ok",
        on_close: typing.Callable[[], None] | None = None,
        close_error: BaseException | None = None,
    ) -> None:
        self._body = body
        self._on_close = on_close
        self._close_error = close_error
        self._closed = False

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        yield self._body

    async def aclose(self) -> None:
        if not self._closed:
            self._closed = True
            if self._on_close is not None:
                self._on_close()
            if self._close_error is not None:
                raise self._close_error


class _MockConnection(AsyncConnectionInterface):
    def __init__(
        self,
        origin: Origin,
        *,
        max_streams: int = 1,
        connect_fail: bool = False,
        errored_idle: bool = False,
        block_event: asyncio.Event | None = None,
        close_error: BaseException | None = None,
        on_acquire: typing.Callable[[Request], None] | None = None,
    ) -> None:
        self._origin = origin
        self._max_streams = max_streams
        self._connect_fail = connect_fail
        self._errored_idle = errored_idle
        self._block_event = block_event
        self._close_error = close_error
        self._on_acquire = on_acquire
        self._in_flight = 0
        self._closed = False
        self._unavailable = False
        self.close_calls = 0

    def can_handle_request(self, origin: Origin) -> bool:
        return origin == self._origin

    def is_available(self) -> bool:
        return (
            not self._closed
            and not self._unavailable
            and self._in_flight < self._max_streams
        )

    def has_expired(self) -> bool:
        return False

    def is_idle(self) -> bool:
        if self._connect_fail and self._closed:
            return True
        return not self._closed and self._in_flight == 0

    def is_closed(self) -> bool:
        return self._closed

    async def handle_async_request(self, request: Request) -> Response:
        if self._connect_fail:
            self._closed = True
            raise httpcore.ConnectError("simulated connect failure")
        if self._errored_idle:
            self._unavailable = True
            raise httpcore.ReadTimeout("simulated H2 errored-idle timeout")
        if self._on_acquire is not None:
            self._on_acquire(request)
        self._in_flight += 1
        if self._block_event is not None:
            try:
                await self._block_event.wait()
            except BaseException:
                self._in_flight -= 1
                self._closed = True
                raise

        def _done() -> None:
            self._in_flight -= 1

        return Response(
            status=200,
            content=_SimpleAsyncStream(
                body=b"ok",
                on_close=_done,
                close_error=self._close_error,
            ),
        )

    async def aclose(self) -> None:
        self._closed = True
        self.close_calls += 1


# ---------------------------------------------------------------------------
# Scenario 1: max_connections, max_keepalive (L294 fix), keepalive=0, Multi-Origin
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("pool_cls", POOL_CLASSES)
def test_pool_caps_l294_fix_zero_keepalive_and_multi_origin(
    pool_cls: PoolClass,
) -> None:
    async def _run() -> None:
        srv_a = _LoopbackBenchServer()
        srv_b = _LoopbackBenchServer()
        srv_a.start()
        srv_b.start()
        try:
            # (a) L294 fix: 2 active + 2 idle == 4 total > max_keepalive(2) MUST keep
            # BOTH idle connections instead of wrongly evicting them!
            client, pool = _make_client_with_pool(
                pool_cls, max_connections=4, max_keepalive_connections=2
            )
            async with client:
                async with client.stream("GET", f"{srv_a.base_url}/small") as s1:
                    async with client.stream("GET", f"{srv_a.base_url}/small") as s2:
                        r3, r4 = await asyncio.gather(
                            client.get(f"{srv_a.base_url}/small"),
                            client.get(f"{srv_a.base_url}/small"),
                        )
                        assert r3.status_code == 200
                        assert r4.status_code == 200
                        assert len(pool.connections) == 4
                        assert len(pool._idle_order) == 2
                        await s2.aread()
                    await s1.aread()
                # Once s1 & s2 finish, idle would be 4 -> evicted down to 2!
                assert len(pool._idle_order) == 2
                assert len(pool.connections) == 2
            await _wait_zero_active(srv_a)

            # (b) Multi-origin eviction at max_connections=2
            client2, pool2 = _make_client_with_pool(
                pool_cls, max_connections=2, max_keepalive_connections=2
            )
            async with client2:
                async with client2.stream("GET", f"{srv_a.base_url}/small") as a1:
                    async with client2.stream("GET", f"{srv_a.base_url}/small") as a2:
                        await a2.aread()
                    await a1.aread()
                assert len(pool2._idle_order) == 2
                rb = await client2.get(f"{srv_b.base_url}/small")
                assert rb.status_code == 200
                assert len(pool2.connections) == 2
                assert len(pool2._idle_order) == 2
            await _wait_zero_active(srv_a)
            await _wait_zero_active(srv_b)

            # (c) max_keepalive_connections == 0: never caches idle or direct-handoffs!
            client3, pool3 = _make_client_with_pool(
                pool_cls, max_connections=2, max_keepalive_connections=0
            )
            async with client3:
                r_first = await client3.get(f"{srv_a.base_url}/small")
                assert r_first.status_code == 200
                assert len(pool3._idle_order) == 0
                assert len(pool3.connections) == 0

                # Even under saturation with a queued waiter, idle conn MUST close
                # rather than direct-handoff when max_keepalive_connections == 0!
                async with client3.stream("GET", f"{srv_a.base_url}/small") as z1:
                    async with client3.stream("GET", f"{srv_a.base_url}/small") as z2:
                        queued = asyncio.create_task(
                            client3.get(f"{srv_a.base_url}/small")
                        )
                        await asyncio.sleep(0.01)
                        assert len(pool3._waiters) == 1
                        await z2.aread()
                    r_queued = await queued
                    assert r_queued.status_code == 200
                    await z1.aread()
                assert len(pool3._idle_order) == 0
                assert len(pool3.connections) == 0
            await _wait_zero_active(srv_a)
        finally:
            srv_a.stop()
            srv_b.stop()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# Scenario 2: keepalive_expiry TTL, Stale Peer-Close Reclamation, _connect_failed
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("pool_cls", POOL_CLASSES)
def test_pool_keepalive_expiry_stale_peer_close_and_connect_failed(
    pool_cls: PoolClass,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run() -> None:
        # (a) keepalive_expiry TTL expiration
        srv = _LoopbackBenchServer()
        srv.start()
        try:
            client, pool = _make_client_with_pool(
                pool_cls,
                max_connections=2,
                max_keepalive_connections=2,
                keepalive_expiry=0.05,
            )
            async with client:
                r1 = await client.get(f"{srv.base_url}/small")
                assert r1.status_code == 200
                first_conn = next(iter(pool._idle_order))
                await asyncio.sleep(0.08)
                r2 = await client.get(f"{srv.base_url}/small")
                assert r2.status_code == 200
                second_conn = next(iter(pool._idle_order))
                assert second_conn is not first_conn
                assert first_conn.is_closed()
            await _wait_zero_active(srv)
        finally:
            srv.stop()

        # (b) Peer-closed stale keep-alive socket reclamation (no RemoteProtocolError!)
        with _peer_close_server() as peer_srv:
            client_s, _ = _make_client_with_pool(
                pool_cls,
                max_connections=2,
                max_keepalive_connections=2,
                keepalive_expiry=30.0,
            )
            async with client_s:
                rs1 = await client_s.get(f"{peer_srv.base_url}/one")
                assert rs1.status_code == 200
                await asyncio.sleep(0.03)
                rs2 = await client_s.get(f"{peer_srv.base_url}/two")
                assert rs2.status_code == 200
                assert peer_srv.total_accepted == 2
            assert peer_srv.wait_zero_sockets()

        # (c) Invariant #4: _connect_failed reports is_closed() and is_idle() True
        created: list[_MockConnection] = []

        def _create_fail_once(origin: Origin) -> AsyncConnectionInterface:
            fail_first = len(created) == 0
            conn = _MockConnection(origin, connect_fail=fail_first)
            created.append(conn)
            return conn

        mock_pool = pool_cls(max_connections=1, max_keepalive_connections=1)
        monkeypatch.setattr(mock_pool, "create_connection", _create_fail_once)
        async with mock_pool:
            req = Request("GET", "http://example.com/")
            with pytest.raises(httpcore.ConnectError):
                await mock_pool.handle_async_request(req)
            assert created[0].can_handle_request(req.url.origin) is True
            assert created[0].is_closed() is True
            assert created[0].is_idle() is True
            assert len(mock_pool.connections) == 0
            assert len(mock_pool._idle_order) == 0

            # Follow-up request creates a healthy 2nd connection cleanly!
            resp = await mock_pool.handle_async_request(req)
            await resp.aread()
            await resp.aclose()
            assert resp.status == 200
            assert len(created) == 2
            assert len(mock_pool._idle_order) == 1

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# Scenario 3: PoolTimeout Under Saturation & Clean Zero-Leak Recovery
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("pool_cls", POOL_CLASSES)
def test_pool_timeout_under_saturation_and_clean_recovery(
    pool_cls: PoolClass,
) -> None:
    async def _run() -> None:
        srv = _LoopbackBenchServer()
        srv.start()
        try:
            client, pool = _make_client_with_pool(
                pool_cls, max_connections=1, max_keepalive_connections=1
            )
            async with client:
                async with client.stream("GET", f"{srv.base_url}/small") as held:
                    assert held.status_code == 200

                    # Non-positive timeout raises PoolTimeout immediately
                    with pytest.raises(httpx.PoolTimeout):
                        await client.get(
                            f"{srv.base_url}/small",
                            timeout=httpx.Timeout(
                                connect=2.0, read=2.0, write=2.0, pool=0.0
                            ),
                        )

                    # 3 concurrent saturated requests all hit PoolTimeout cleanly
                    async def _expect_timeout() -> None:
                        with pytest.raises(httpx.PoolTimeout):
                            await client.get(
                                f"{srv.base_url}/small",
                                timeout=httpx.Timeout(
                                    connect=2.0, read=2.0, write=2.0, pool=0.05
                                ),
                            )

                    t0 = time.monotonic()
                    await asyncio.gather(*(_expect_timeout() for _ in range(3)))
                    assert time.monotonic() - t0 < 1.0
                    # O(1) timeout cleanup leaves zero zombie waiters!
                    assert len(pool._waiters) == 0
                    await held.aread()

                after = await client.get(f"{srv.base_url}/small")
                assert after.status_code == 200
                assert len(pool.connections) == 1
            await _wait_zero_active(srv)
        finally:
            srv.stop()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# Scenario 4: Mid-Request & Mid-Stream Cancellation + stream.aclose() Error
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("pool_cls", POOL_CLASSES)
def test_pool_cancellation_and_stream_aclose_error_no_leaks(
    pool_cls: PoolClass,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run() -> None:
        srv = _LoopbackBenchServer()
        srv.start()
        try:
            # (a) Cancel mid-response stream on real 2 MiB loopback download
            client, pool = _make_client_with_pool(
                pool_cls, max_connections=1, max_keepalive_connections=1
            )
            async with client:

                async def _stream_then_cancel() -> None:
                    async with client.stream(
                        "GET", f"{srv.base_url}/large-plain"
                    ) as resp:
                        assert resp.status_code == 200
                        async for chunk in resp.aiter_bytes():
                            assert len(chunk) > 0
                            raise asyncio.CancelledError()

                task = asyncio.create_task(_stream_then_cancel())
                with pytest.raises(asyncio.CancelledError):
                    await task

                # Slot is NOT leaked: follow-up request succeeds immediately!
                ok = await client.get(f"{srv.base_url}/small")
                assert ok.status_code == 200
                assert len(pool.connections) == 1
            await _wait_zero_active(srv)
        finally:
            srv.stop()

        # (b) Cancel during in-flight request + non-cancellation stream.aclose() error
        block = asyncio.Event()
        mode = {"step": 0}
        conns: list[_MockConnection] = []

        def _create_edge(origin: Origin) -> AsyncConnectionInterface:
            step = mode["step"]
            if step == 0:
                c = _MockConnection(origin, block_event=block)
            elif step == 1:
                c = _MockConnection(origin, close_error=RuntimeError("close-boom"))
            else:
                c = _MockConnection(origin)
            conns.append(c)
            return c

        edge_pool = pool_cls(max_connections=1, max_keepalive_connections=1)
        monkeypatch.setattr(edge_pool, "create_connection", _create_edge)
        async with edge_pool:
            req = Request("GET", "http://example.com/")

            # Cancel while blocked in-flight inside handle_async_request
            inflight = asyncio.create_task(edge_pool.handle_async_request(req))
            await asyncio.sleep(0.01)
            inflight.cancel()
            with pytest.raises(asyncio.CancelledError):
                await inflight
            assert len(edge_pool.connections) == 0

            # Non-cancellation RuntimeError during stream.aclose() MUST STILL release!
            mode["step"] = 1
            resp = await edge_pool.handle_async_request(req)
            await resp.aread()
            with pytest.raises(RuntimeError, match="close-boom"):
                await resp.aclose()
            # Connection was released cleanly (idle & reusable, zero slot leak!)
            assert len(edge_pool.connections) == 1
            assert len(edge_pool._idle_order) == 1

            # Replace with normal connection check to verify slot wasn't leaked
            mode["step"] = 2
            await edge_pool.aclose()
            resp2 = await edge_pool.handle_async_request(req)
            await resp2.aread()
            await resp2.aclose()
            assert resp2.status == 200

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# Scenario 5: HTTP/2 Shared Multiplexing, GOAWAY Draining, and Overflow Caps
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("pool_cls", POOL_CLASSES)
def test_pool_http2_multiplexing_goaway_draining_and_overflow(
    pool_cls: PoolClass,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run() -> None:
        # (a) Cold-pool 16 concurrent H2 requests share 1 single TCP+TLS socket!
        with _local_h2_env(max_concurrent_streams=64) as (h2_srv, client_ctx):
            client, pool = _make_client_with_pool(
                pool_cls,
                max_connections=4,
                max_keepalive_connections=4,
                http2=True,
                verify=client_ctx,
            )
            async with client:
                responses = await asyncio.gather(
                    *(client.get(f"{h2_srv.base_url}/m/{i}") for i in range(16))
                )
                assert len(responses) == 16
                assert all(r.status_code == 200 for r in responses)
                assert all(r.http_version == "HTTP/2" for r in responses)
                assert h2_srv.total_accepted == 1
                assert len(pool.connections) == 1
            assert h2_srv.wait_zero_sockets()

        # (b) Small MAX_CONCURRENT_STREAMS=2 with 6 concurrent real H2 requests
        with _local_h2_env(max_concurrent_streams=2) as (h2_small, ctx_small):
            client_s, _ = _make_client_with_pool(
                pool_cls,
                max_connections=3,
                max_keepalive_connections=3,
                http2=True,
                verify=ctx_small,
            )
            async with client_s:
                warm_s = await client_s.get(f"{h2_small.base_url}/s/warm")
                assert warm_s.status_code == 200
                assert warm_s.http_version == "HTTP/2"
                resps = await asyncio.gather(
                    *(client_s.get(f"{h2_small.base_url}/s/{i}") for i in range(6))
                )
                assert len(resps) == 6
                assert all(r.status_code == 200 for r in resps)
                assert all(r.http_version == "HTTP/2" for r in resps)
            assert h2_small.wait_zero_sockets()

        # (c) Invariant #2: Real H2 GOAWAY draining state keeps slot until closed,
        # while concurrent request opens a 2nd H2 socket cleanly!
        with _local_h2_env(max_concurrent_streams=64) as (h2_go, ctx_go):
            client_g, pool_g = _make_client_with_pool(
                pool_cls,
                max_connections=2,
                max_keepalive_connections=2,
                http2=True,
                verify=ctx_go,
            )
            async with client_g:
                async with client_g.stream(
                    "GET", f"{h2_go.base_url}/goaway-drain"
                ) as r1:
                    assert r1.status_code == 200
                    assert r1.http_version == "HTTP/2"
                    assert len(pool_g.connections) == 1
                    draining = pool_g.connections[0]
                    assert draining.is_available() is False
                    assert draining.is_idle() is False
                    assert draining.is_closed() is False

                    # Concurrent request opens a 2nd H2 connection while conn 1 drains!
                    r2 = await client_g.get(f"{h2_go.base_url}/after-goaway")
                    assert r2.status_code == 200
                    assert r2.http_version == "HTTP/2"
                    assert h2_go.total_accepted == 2
                    assert len(pool_g.connections) == 2

                    await r1.aread()
                    assert r1.json()["path"] == "/goaway-drain"

                # Drained conn 1 closed; healthy conn 2 remains reusable!
                assert len(pool_g.connections) == 1
            assert h2_go.wait_zero_sockets()

        # (d) Deterministic H2 overflow when is_available() flips False at max_streams=2
        gate = asyncio.Event()
        created_h2: list[_MockConnection] = []
        active_now = 0
        peak_active = 0

        def _create_h2_overflow(origin: Origin) -> AsyncConnectionInterface:
            def _on_acq(_req: Request) -> None:
                nonlocal active_now, peak_active
                active_now += 1
                peak_active = max(peak_active, active_now)

            conn = _MockConnection(
                origin,
                max_streams=2,
                block_event=gate,
                on_acquire=_on_acq,
            )
            created_h2.append(conn)
            return conn

        ov_pool = pool_cls(
            max_connections=3,
            max_keepalive_connections=3,
            http2=True,
        )
        monkeypatch.setattr(ov_pool, "create_connection", _create_h2_overflow)
        async with ov_pool:
            req = Request("GET", "https://example.com/h2")

            async def _call() -> int:
                resp = await ov_pool.handle_async_request(req)
                await resp.aread()
                await resp.aclose()
                return int(resp.status)

            tasks = [asyncio.create_task(_call()) for _ in range(6)]
            await asyncio.sleep(0.02)
            assert len(created_h2) == 3
            assert len(ov_pool.connections) == 3
            assert peak_active == 6
            gate.set()
            statuses = await asyncio.gather(*tasks)
            assert statuses == [200] * 6

            # Second wave of 6 reuses the 3 existing H2 connections (no 4th opened!)
            statuses2 = await asyncio.gather(*(_call() for _ in range(6)))
            assert statuses2 == [200] * 6
            assert len(created_h2) == 3

        # (e) Errored-idle H2 connection (is_closed=False, is_idle=True,
        # is_available=False — matching AsyncHTTP2Connection after ReadTimeout)
        # on max_connections=1 MUST be evicted & closed so next request recovers!
        err_conns: list[_MockConnection] = []

        def _create_errored_idle(origin: Origin) -> AsyncConnectionInterface:
            c = _MockConnection(
                origin,
                max_streams=4,
                errored_idle=(len(err_conns) == 0),
            )
            err_conns.append(c)
            return c

        err_pool = pool_cls(
            max_connections=1,
            max_keepalive_connections=1,
            http2=True,
        )
        monkeypatch.setattr(err_pool, "create_connection", _create_errored_idle)
        async with err_pool:
            req_err = Request("GET", "https://example.com/h2-err")
            with pytest.raises(httpcore.ReadTimeout, match="errored-idle"):
                await err_pool.handle_async_request(req_err)
            assert err_conns[0].close_calls == 1
            assert len(err_pool.connections) == 0
            assert len(err_pool._idle_order) == 0

            # Follow-up request opens a fresh H2 connection cleanly!
            ok_resp = await err_pool.handle_async_request(req_err)
            await ok_resp.aread()
            await ok_resp.aclose()
            assert ok_resp.status == 200
            assert len(err_conns) == 2
            assert len(err_pool.connections) == 1

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# Scenario 6: Strict Global FIFO Fairness & Zero Cross-Origin Starvation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("pool_cls", POOL_CLASSES)
def test_pool_strict_global_fifo_and_zero_multi_origin_starvation(
    pool_cls: PoolClass,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run() -> None:
        # (a) Exact same-origin FIFO acquisition order with max_connections=1
        order: list[int] = []
        hold = asyncio.Event()

        def _create_fifo(origin: Origin) -> AsyncConnectionInterface:
            def _on_acq(req: Request) -> None:
                idx = int(req.headers[0][1].decode("ascii"))
                order.append(idx)

            return _MockConnection(origin, max_streams=1, on_acquire=_on_acq)

        fifo_pool = pool_cls(max_connections=1, max_keepalive_connections=1)
        monkeypatch.setattr(fifo_pool, "create_connection", _create_fifo)
        async with fifo_pool:
            # Request 0 acquires and holds the single connection open via stream
            r0 = await fifo_pool.handle_async_request(
                Request("GET", "http://example.com/", headers=[(b"x-id", b"0")])
            )

            async def _waiter(idx: int) -> None:
                resp = await fifo_pool.handle_async_request(
                    Request(
                        "GET",
                        "http://example.com/",
                        headers=[(b"x-id", str(idx).encode("ascii"))],
                    )
                )
                await hold.wait()
                await resp.aread()
                await resp.aclose()

            tasks: list[asyncio.Task[None]] = []
            for idx in range(1, 9):
                tasks.append(asyncio.create_task(_waiter(idx)))
                await asyncio.sleep(0)
            assert len(fifo_pool._waiters) == 8

            hold.set()
            await r0.aread()
            await r0.aclose()
            await asyncio.gather(*tasks)
            assert order == [0, 1, 2, 3, 4, 5, 6, 7, 8]

        # (b) Adversarial multi-origin flood: Origin A floods 48 reqs on max_conns=2
        # while 10 Origin B requests arrive interleaved -> ZERO starvation!
        srv_a = _LoopbackBenchServer()
        srv_b = _LoopbackBenchServer()
        srv_a.start()
        srv_b.start()
        try:
            client, _ = _make_client_with_pool(
                pool_cls,
                max_connections=2,
                max_keepalive_connections=2,
                timeout=httpx.Timeout(connect=2.0, read=2.0, write=2.0, pool=3.0),
            )
            async with client:
                completion_seq: list[str] = []
                sem_a = asyncio.Semaphore(12)

                async def _flood_a() -> None:
                    async with sem_a:
                        resp = await client.get(f"{srv_a.base_url}/small")
                        assert resp.status_code == 200
                        completion_seq.append("A")

                async def _probe_b(delay_s: float) -> None:
                    await asyncio.sleep(delay_s)
                    resp = await client.get(f"{srv_b.base_url}/small")
                    assert resp.status_code == 200
                    completion_seq.append("B")

                a_tasks = [asyncio.create_task(_flood_a()) for _ in range(48)]
                b_tasks = [asyncio.create_task(_probe_b(i * 0.002)) for i in range(10)]
                await asyncio.gather(*a_tasks, *b_tasks)

                assert completion_seq.count("A") == 48
                assert completion_seq.count("B") == 10
                # Origin B requests were served interleaved (not starved to the end!)
                first_b_idx = completion_seq.index("B")
                assert first_b_idx < 40
            await _wait_zero_active(srv_a)
            await _wait_zero_active(srv_b)
        finally:
            srv_a.stop()
            srv_b.stop()

    asyncio.run(_run())
