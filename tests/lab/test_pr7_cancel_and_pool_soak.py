from __future__ import annotations

import contextlib
import dataclasses
import selectors
import socket
import threading
import time
import typing

import anyio
import h11
import httpcore
import pytest

import httpx

# ---------------------------------------------------------------------------
# Minimal local 127.0.0.1:0 h11 loopback HTTP/1.1 server (single thread, zero leak)
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class _ClientConn:
    sock: socket.socket
    h11_conn: h11.Connection
    out_buf: bytearray = dataclasses.field(default_factory=bytearray)
    pending_target: str = ""


class _LoopbackH11Server:
    """Single-threaded non-blocking h11 HTTP/1.1 loopback server on 127.0.0.1:0."""

    def __init__(self) -> None:
        self._selector = selectors.DefaultSelector()
        self._listen_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listen_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._listen_sock.bind(("127.0.0.1", 0))
        self._listen_sock.listen(64)
        self._listen_sock.setblocking(False)
        self.port: int = self._listen_sock.getsockname()[1]
        self.base_url: str = f"http://127.0.0.1:{self.port}"

        self._selector.register(self._listen_sock, selectors.EVENT_READ, data=None)
        self._clients: dict[int, _ClientConn] = {}
        self._lock = threading.Lock()
        self._active_sockets = 0
        self._total_accepted = 0
        self._total_requests = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._serve_loop, name="httpx-lab-h11-loopback", daemon=True
        )

    @property
    def active_sockets(self) -> int:
        with self._lock:
            return self._active_sockets

    @property
    def total_accepted(self) -> int:
        with self._lock:
            return self._total_accepted

    @property
    def total_requests(self) -> int:
        with self._lock:
            return self._total_requests

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5.0)
        for conn in list(self._clients.values()):  # pragma: no cover
            self._close_client(conn)
        self._selector.unregister(self._listen_sock)
        self._listen_sock.close()
        self._selector.close()

    def wait_for_zero_open_sockets(self, timeout: float = 2.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.active_sockets == 0:
                return True
            time.sleep(0.005)  # pragma: no cover
        return self.active_sockets == 0  # pragma: no cover

    async def await_zero_open_sockets(self, timeout: float = 2.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.active_sockets == 0:
                return True
            await anyio.sleep(0.005)  # pragma: no cover
        return self.active_sockets == 0  # pragma: no cover

    async def wait_for_request_count(self, target: int, timeout: float = 2.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.total_requests >= target:
                return True
            await anyio.sleep(0.005)  # pragma: no cover
        return self.total_requests >= target  # pragma: no cover

    def _close_client(self, conn: _ClientConn) -> None:
        fd = conn.sock.fileno()
        if fd in self._clients:
            del self._clients[fd]
            with self._lock:
                self._active_sockets -= 1
            try:
                self._selector.unregister(conn.sock)
            except (KeyError, ValueError):  # pragma: no cover
                pass
            conn.sock.close()

    def _enqueue_and_flush(self, conn: _ClientConn, data: bytes) -> None:
        conn.out_buf.extend(data)
        self._flush_out(conn)

    def _flush_out(self, conn: _ClientConn) -> None:
        if not conn.out_buf:  # pragma: no cover
            return
        try:
            sent = conn.sock.send(conn.out_buf)
            del conn.out_buf[:sent]
        except BlockingIOError:  # pragma: no cover
            pass
        except OSError:  # pragma: no cover
            self._close_client(conn)
            return
        events = selectors.EVENT_READ | (selectors.EVENT_WRITE if conn.out_buf else 0)
        self._selector.modify(conn.sock, events, data=conn)

    def _handle_request_complete(self, conn: _ClientConn) -> None:
        target = conn.pending_target
        h = conn.h11_conn
        if target == "/fast":
            raw = b"".join(
                [
                    h.send(
                        h11.Response(
                            status_code=200, headers=[(b"content-length", b"2")]
                        )
                    ),
                    h.send(h11.Data(data=b"ok")),
                    h.send(h11.EndOfMessage()),
                ]
            )
            h.start_next_cycle()
            self._enqueue_and_flush(conn, raw)
        elif target == "/chunked-ok":
            raw = b"".join(
                [
                    h.send(
                        h11.Response(
                            status_code=200,
                            headers=[(b"transfer-encoding", b"chunked")],
                        )
                    ),
                    h.send(h11.Data(data=b"aaa")),
                    h.send(h11.Data(data=b"bbb")),
                    h.send(h11.Data(data=b"ccc")),
                    h.send(h11.EndOfMessage()),
                ]
            )
            h.start_next_cycle()
            self._enqueue_and_flush(conn, raw)
        elif target == "/hang-body":
            raw = b"".join(
                [
                    h.send(
                        h11.Response(
                            status_code=200,
                            headers=[(b"transfer-encoding", b"chunked")],
                        )
                    ),
                    h.send(h11.Data(data=b"first-chunk\n")),
                ]
            )
            self._enqueue_and_flush(conn, raw)
        # "/hang-headers" intentionally sends nothing until client aborts/closes.

    def _on_readable(self, conn: _ClientConn) -> None:
        try:
            chunk = conn.sock.recv(16384)
        except OSError:  # pragma: no cover
            self._close_client(conn)
            return
        if not chunk:
            self._close_client(conn)
            return

        conn.h11_conn.receive_data(chunk)
        while True:
            try:
                event = conn.h11_conn.next_event()
            except h11.RemoteProtocolError:  # pragma: no cover
                self._close_client(conn)
                return
            if isinstance(event, h11.Request):
                conn.pending_target = event.target.decode("ascii")
                with self._lock:
                    self._total_requests += 1
            elif isinstance(event, h11.EndOfMessage):
                self._handle_request_complete(conn)
            elif event is h11.NEED_DATA or event is h11.PAUSED:
                break

    def _serve_loop(self) -> None:
        while not self._stop.is_set():
            ready = self._selector.select(timeout=0.01)
            for key, mask in ready:
                if key.data is None:
                    try:
                        client_sock, _addr = self._listen_sock.accept()
                    except OSError:  # pragma: no cover
                        continue
                    client_sock.setblocking(False)
                    client_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    conn = _ClientConn(
                        sock=client_sock, h11_conn=h11.Connection(h11.SERVER)
                    )
                    self._clients[client_sock.fileno()] = conn
                    with self._lock:
                        self._active_sockets += 1
                        self._total_accepted += 1
                    self._selector.register(
                        client_sock, selectors.EVENT_READ, data=conn
                    )
                else:
                    conn = key.data
                    if mask & selectors.EVENT_WRITE:  # pragma: no cover
                        self._flush_out(conn)
                    if (
                        mask & selectors.EVENT_READ
                        and conn.sock.fileno() in self._clients
                    ):
                        self._on_readable(conn)


@contextlib.contextmanager
def _run_loopback_server() -> typing.Iterator[_LoopbackH11Server]:
    server = _LoopbackH11Server()
    server.start()
    try:
        yield server
    finally:
        server.stop()


def _sync_pool_connections(transport: httpx.HTTPTransport) -> int:
    assert isinstance(transport._pool, httpcore.ConnectionPool)
    return len(transport._pool.connections)


def _async_pool_connections(transport: httpx.AsyncHTTPTransport) -> int:
    assert isinstance(transport._pool, httpcore.AsyncConnectionPool)
    return len(transport._pool.connections)


def _closing_bytes(
    resp: httpx.Response,
) -> contextlib.closing[typing.Generator[bytes, None, None]]:
    it = resp.iter_bytes()
    assert isinstance(it, typing.Generator)
    return contextlib.closing(it)


def _aclosing_bytes(
    resp: httpx.Response,
) -> contextlib.aclosing[typing.AsyncGenerator[bytes, None]]:
    ait = resp.aiter_bytes()
    assert isinstance(ait, typing.AsyncGenerator)
    return contextlib.aclosing(ait)


# ---------------------------------------------------------------------------
# 1. Async Mid-Send & Mid-Stream Cancellation + Early Close (asyncio & trio)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr7_async_cancellation_and_early_close_zero_pool_leaks() -> None:
    limits = httpx.Limits(max_connections=2, max_keepalive_connections=2)
    timeout = httpx.Timeout(5.0, read=2.0, pool=1.0)

    with _run_loopback_server() as server:
        transport = httpx.AsyncHTTPTransport(limits=limits, trust_env=False)
        async with httpx.AsyncClient(
            transport=transport,
            base_url=server.base_url,
            timeout=timeout,
            trust_env=False,
        ) as client:
            # (a) 4x deterministic mid-send cancellations (> max_connections=2)
            for _ in range(4):
                expected_req = server.total_requests + 1
                with anyio.CancelScope() as scope:

                    async def _cancel_after_arrival(
                        target_count: int = expected_req,
                        cancel_scope: anyio.CancelScope = scope,
                    ) -> None:
                        assert await server.wait_for_request_count(target_count)
                        cancel_scope.cancel()

                    async with anyio.create_task_group() as tg:
                        tg.start_soon(_cancel_after_arrival)
                        await client.get("/hang-headers")
                assert scope.cancelled_caught is True

            # (b) 4x deterministic mid-stream cancellations after reading chunk 1
            for _ in range(4):
                with anyio.CancelScope() as stream_scope:
                    async with client.stream("GET", "/hang-body") as resp:
                        async with _aclosing_bytes(resp) as ait:
                            first = await ait.__anext__()
                            assert first == b"first-chunk\n"

                            async def _cancel_mid_body(
                                cancel_scope: anyio.CancelScope = stream_scope,
                            ) -> None:
                                await anyio.sleep(0.01)
                                cancel_scope.cancel()

                            async with anyio.create_task_group() as tg:
                                tg.start_soon(_cancel_mid_body)
                                await ait.__anext__()
                assert stream_scope.cancelled_caught is True

            # (c) 4x early response close after reading chunk 1
            for _ in range(4):
                async with client.stream("GET", "/hang-body") as resp:
                    async with _aclosing_bytes(resp) as ait:
                        async for chunk in ait:
                            assert chunk == b"first-chunk\n"
                            break

            # (d) Pool MUST be healthy with zero leaked slots (no PoolTimeout!)
            results: list[str] = []

            async def _fetch_fast() -> None:
                r = await client.get("/fast")
                assert r.status_code == 200
                results.append(r.text)

            async with anyio.create_task_group() as tg:
                for _ in range(4):
                    tg.start_soon(_fetch_fast)

            assert results == ["ok"] * 4
            assert _async_pool_connections(transport) <= 2

        # After client exit: pool empty AND server open sockets strictly 0
        assert _async_pool_connections(transport) == 0
        assert await server.await_zero_open_sockets() is True
        assert server.active_sockets == 0

        # (e) Early client aclose() while a streaming response is open
        transport_early = httpx.AsyncHTTPTransport(limits=limits, trust_env=False)
        early_client = httpx.AsyncClient(
            transport=transport_early,
            base_url=server.base_url,
            timeout=timeout,
            trust_env=False,
        )
        req = early_client.build_request("GET", "/hang-body")
        open_resp = await early_client.send(req, stream=True)
        it_early = open_resp.aiter_bytes()
        assert isinstance(it_early, typing.AsyncGenerator)
        assert await it_early.__anext__() == b"first-chunk\n"
        await early_client.aclose()
        await it_early.aclose()
        assert _async_pool_connections(transport_early) == 0
        assert await server.await_zero_open_sockets() is True
        assert server.active_sockets == 0


# ---------------------------------------------------------------------------
# 1b. Stuck-Server Cancel: Bounded Return + Dirty Connection Discarded
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr7_stuck_server_cancel_discards_dirty_connection() -> None:
    """Mid-header & mid-body cancel MUST return fast and discard dirty sockets."""
    limits = httpx.Limits(max_connections=2, max_keepalive_connections=2)
    timeout = httpx.Timeout(5.0, read=5.0, pool=1.0)

    with _run_loopback_server() as server:
        transport = httpx.AsyncHTTPTransport(limits=limits, trust_env=False)
        async with httpx.AsyncClient(
            transport=transport,
            base_url=server.base_url,
            timeout=timeout,
            trust_env=False,
        ) as client:
            # (a) Stuck before response headers (/hang-headers)
            accepted_before_a = server.total_accepted
            expected_req = server.total_requests + 1
            t0 = time.monotonic()
            with anyio.CancelScope() as header_scope:

                async def _cancel_hang_headers() -> None:
                    assert await server.wait_for_request_count(expected_req)
                    header_scope.cancel()

                async with anyio.create_task_group() as tg:
                    tg.start_soon(_cancel_hang_headers)
                    await client.get("/hang-headers")
            elapsed_a = time.monotonic() - t0
            assert header_scope.cancelled_caught is True
            assert elapsed_a < 0.5
            assert server.total_accepted == accepted_before_a + 1

            # Dirty connection MUST be discarded BEFORE client.aclose()
            assert _async_pool_connections(transport) == 0
            assert await server.await_zero_open_sockets() is True
            assert server.active_sockets == 0

            # Subsequent /fast MUST open a fresh socket and return 200 OK
            accepted_before_fast_a = server.total_accepted
            r_a = await client.get("/fast")
            assert r_a.status_code == 200 and r_a.text == "ok"
            assert server.total_accepted == accepted_before_fast_a + 1
            assert _async_pool_connections(transport) == 1

            # (b) Stuck mid-body after partial chunk (/hang-body) reusing keep-alive
            t1 = time.monotonic()
            with anyio.CancelScope() as body_scope:
                async with client.stream("GET", "/hang-body") as resp:
                    async with _aclosing_bytes(resp) as ait:
                        assert await ait.__anext__() == b"first-chunk\n"

                        async def _cancel_hang_body() -> None:
                            await anyio.sleep(0.01)
                            body_scope.cancel()

                        async with anyio.create_task_group() as tg:
                            tg.start_soon(_cancel_hang_body)
                            await ait.__anext__()
            elapsed_b = time.monotonic() - t1
            assert body_scope.cancelled_caught is True
            assert elapsed_b < 0.5

            # Dirty reused connection MUST be discarded BEFORE client.aclose()
            assert _async_pool_connections(transport) == 0
            assert await server.await_zero_open_sockets() is True
            assert server.active_sockets == 0

            # Subsequent /fast MUST open a brand-new connection
            accepted_before_fast_b = server.total_accepted
            r_b = await client.get("/fast")
            assert r_b.status_code == 200 and r_b.text == "ok"
            assert server.total_accepted == accepted_before_fast_b + 1

        assert _async_pool_connections(transport) == 0
        assert await server.await_zero_open_sockets() is True
        assert server.active_sockets == 0


# ---------------------------------------------------------------------------
# 2. Sync & Async ReadTimeout (Headers & Body) + Early Client Close Recovery
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr7_timeouts_and_early_close_zero_pool_leaks_sync_and_async() -> None:
    limits = httpx.Limits(max_connections=2, max_keepalive_connections=2)
    timeout = httpx.Timeout(5.0, read=2.0, pool=1.0)
    short_read_timeout = httpx.Timeout(2.0, read=0.04, pool=1.0)

    with _run_loopback_server() as server:
        # Sync client: header & mid-stream ReadTimeouts (> max_connections=2)
        sync_transport = httpx.HTTPTransport(limits=limits, trust_env=False)
        with httpx.Client(
            transport=sync_transport,
            base_url=server.base_url,
            timeout=timeout,
            trust_env=False,
        ) as sync_client:
            for _ in range(3):
                with pytest.raises(httpx.ReadTimeout):
                    sync_client.get("/hang-headers", timeout=short_read_timeout)
            for _ in range(3):
                with pytest.raises(httpx.ReadTimeout):
                    with sync_client.stream(
                        "GET", "/hang-body", timeout=short_read_timeout
                    ) as resp:
                        with _closing_bytes(resp) as it:
                            assert next(it) == b"first-chunk\n"
                            next(it)
            for _ in range(4):
                r = sync_client.get("/fast")
                assert r.status_code == 200 and r.text == "ok"
            assert _sync_pool_connections(sync_transport) <= 2

        assert _sync_pool_connections(sync_transport) == 0
        assert await server.await_zero_open_sockets() is True

        # Sync early client.close() with open streaming response
        sync_early_t = httpx.HTTPTransport(limits=limits, trust_env=False)
        sync_early_c = httpx.Client(
            transport=sync_early_t,
            base_url=server.base_url,
            timeout=timeout,
            trust_env=False,
        )
        s_resp = sync_early_c.send(
            sync_early_c.build_request("GET", "/hang-body"), stream=True
        )
        s_it = s_resp.iter_bytes()
        assert isinstance(s_it, typing.Generator)
        assert next(s_it) == b"first-chunk\n"
        sync_early_c.close()
        s_it.close()
        assert _sync_pool_connections(sync_early_t) == 0
        assert await server.await_zero_open_sockets() is True

        # Async client: header & mid-stream ReadTimeouts (> max_connections=2)
        async_transport = httpx.AsyncHTTPTransport(limits=limits, trust_env=False)
        async with httpx.AsyncClient(
            transport=async_transport,
            base_url=server.base_url,
            timeout=timeout,
            trust_env=False,
        ) as async_client:
            for _ in range(3):
                with pytest.raises(httpx.ReadTimeout):
                    await async_client.get("/hang-headers", timeout=short_read_timeout)
            for _ in range(3):
                with pytest.raises(httpx.ReadTimeout):
                    async with async_client.stream(
                        "GET", "/hang-body", timeout=short_read_timeout
                    ) as resp:
                        async with _aclosing_bytes(resp) as ait:
                            assert await ait.__anext__() == b"first-chunk\n"
                            await ait.__anext__()
            for _ in range(4):
                ar = await async_client.get("/fast")
                assert ar.status_code == 200 and ar.text == "ok"
            assert _async_pool_connections(async_transport) <= 2

        assert _async_pool_connections(async_transport) == 0
        assert await server.await_zero_open_sockets() is True
        assert server.active_sockets == 0


# ---------------------------------------------------------------------------
# 3. 2,000-Iteration Pool Soak (Sync + Async asyncio & trio)
# ---------------------------------------------------------------------------


def test_pr7_sync_pool_soak_2000_iterations() -> None:
    limits = httpx.Limits(max_connections=2, max_keepalive_connections=2)
    timeout = httpx.Timeout(5.0, read=2.0, pool=1.0)
    short_read_timeout = httpx.Timeout(2.0, read=0.04, pool=1.0)

    with _run_loopback_server() as server:
        transport = httpx.HTTPTransport(limits=limits, trust_env=False)
        with httpx.Client(
            transport=transport,
            base_url=server.base_url,
            timeout=timeout,
            trust_env=False,
        ) as client:
            for i in range(2000):
                if i % 500 == 499:
                    # 4x ReadTimeout on headers
                    with pytest.raises(httpx.ReadTimeout):
                        client.get("/hang-headers", timeout=short_read_timeout)
                elif i % 250 == 125:
                    # 8x mid-stream early break on hanging body
                    with client.stream("GET", "/hang-body") as resp:
                        with _closing_bytes(resp) as it:
                            for chunk in it:
                                assert chunk == b"first-chunk\n"
                                break
                elif i % 100 == 50:
                    # 20x chunked full read
                    with client.stream("GET", "/chunked-ok") as resp:
                        assert b"".join(resp.iter_bytes()) == b"aaabbbccc"
                else:
                    resp = client.get("/fast")
                    assert resp.status_code == 200
                    assert resp.text == "ok"

                assert _sync_pool_connections(transport) <= 2

        assert _sync_pool_connections(transport) == 0
        assert server.wait_for_zero_open_sockets() is True
        assert server.active_sockets == 0


@pytest.mark.anyio
async def test_pr7_async_pool_soak_2000_iterations() -> None:
    limits = httpx.Limits(max_connections=2, max_keepalive_connections=2)
    timeout = httpx.Timeout(5.0, read=2.0, pool=1.0)
    short_read_timeout = httpx.Timeout(2.0, read=0.04, pool=1.0)

    with _run_loopback_server() as server:
        transport = httpx.AsyncHTTPTransport(limits=limits, trust_env=False)
        async with httpx.AsyncClient(
            transport=transport,
            base_url=server.base_url,
            timeout=timeout,
            trust_env=False,
        ) as client:
            for i in range(2000):
                if i % 500 == 499:
                    # 4x ReadTimeout on headers
                    with pytest.raises(httpx.ReadTimeout):
                        await client.get("/hang-headers", timeout=short_read_timeout)
                elif i % 400 == 200:
                    # 5x mid-stream cancellation via CancelScope
                    with anyio.CancelScope() as scope:
                        async with client.stream("GET", "/hang-body") as resp:
                            async with _aclosing_bytes(resp) as ait:
                                assert await ait.__anext__() == b"first-chunk\n"

                                async def _cancel_soon(
                                    cs: anyio.CancelScope = scope,
                                ) -> None:
                                    await anyio.sleep(0.005)
                                    cs.cancel()

                                async with anyio.create_task_group() as tg:
                                    tg.start_soon(_cancel_soon)
                                    await ait.__anext__()
                    assert scope.cancelled_caught is True
                elif i % 250 == 125:
                    # 8x mid-stream early break on hanging body
                    async with client.stream("GET", "/hang-body") as resp:
                        async with _aclosing_bytes(resp) as ait:
                            async for chunk in ait:
                                assert chunk == b"first-chunk\n"
                                break
                elif i % 100 == 50:
                    # 20x chunked full read
                    async with client.stream("GET", "/chunked-ok") as resp:
                        assert (
                            b"".join([c async for c in resp.aiter_bytes()])
                            == b"aaabbbccc"
                        )
                else:
                    resp = await client.get("/fast")
                    assert resp.status_code == 200
                    assert resp.text == "ok"

                assert _async_pool_connections(transport) <= 2

        assert _async_pool_connections(transport) == 0
        assert await server.await_zero_open_sockets() is True
        assert server.active_sockets == 0
