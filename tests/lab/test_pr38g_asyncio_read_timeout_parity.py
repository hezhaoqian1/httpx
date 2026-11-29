from __future__ import annotations

import asyncio
import math
import socket
import threading
import time
import typing

import anyio
import httpcore
import pytest

import httpx
from httpx._transports._asyncio_backend import (
    _AsyncIONetworkBackend,
    _AsyncIOProtocol,
    _AsyncIOStream,
)


class _DummyTransport(asyncio.Transport):
    """Minimal asyncio.Transport for deterministic unit tests."""

    def __init__(self) -> None:
        super().__init__()
        self.closing = False

    def is_closing(self) -> bool:
        return self.closing

    def close(self) -> None:
        self.closing = True

    def abort(self) -> None:
        self.closing = True


class _EarlyResponseHTTPServer:
    """Ephemeral 127.0.0.1:0 server sending an early HTTP response during upload."""

    def __init__(self) -> None:
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self.port: int = self._sock.getsockname()[1]
        self._sock.listen(64)
        self._sock.settimeout(0.05)
        self._stop = threading.Event()
        self._conns: list[socket.socket] = []
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    @property
    def keepalive_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/early-keepalive"

    @property
    def eof_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/early-eof"

    def __enter__(self) -> _EarlyResponseHTTPServer:
        self._thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self._stop.set()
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
            received = bytearray()
            while b"\r\n\r\n" not in received:
                chunk = conn.recv(4096)
                if not chunk:  # pragma: no cover
                    return
                received.extend(chunk)

            # Wait for the first body chunk before replying early.
            while b"part1" not in received:
                chunk = conn.recv(4096)
                if not chunk:  # pragma: no cover
                    return
                received.extend(chunk)

            if received.startswith(b"POST /early-eof "):
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Length: 5\r\n"
                    b"Connection: close\r\n"
                    b"\r\n"
                    b"early"
                )
                # Half-close write side so client buffers both body & FIN
                # while keeping the read side open for chunk 2 (no RST).
                conn.shutdown(socket.SHUT_WR)
            else:
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Length: 5\r\n"
                    b"Connection: keep-alive\r\n"
                    b"\r\n"
                    b"early"
                )

            # Drain remaining request chunks cleanly until client closes or stops.
            while b"0\r\n\r\n" not in received and not self._stop.is_set():
                chunk = conn.recv(4096)
                if not chunk:  # pragma: no cover
                    break
                received.extend(chunk)
        except OSError:  # pragma: no cover
            pass
        finally:
            conn.close()


class _ImmediatePayloadServer:
    """Ephemeral 127.0.0.1:0 raw TCP server sending payload + half-close FIN."""

    def __init__(self, payload: bytes) -> None:
        self._payload = payload
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self.port: int = self._sock.getsockname()[1]
        self._sock.listen(32)
        self._sock.settimeout(0.05)
        self._stop = threading.Event()
        self._conns: list[socket.socket] = []
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def __enter__(self) -> _ImmediatePayloadServer:
        self._thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self._stop.set()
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
            conn.sendall(self._payload)
            conn.shutdown(socket.SHUT_WR)
            self._stop.wait(timeout=2.0)
        except OSError:  # pragma: no cover
            pass
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# 1. Unit tests on _AsyncIOStream.read() with buffered chunks, EOF, & errors
# ---------------------------------------------------------------------------


def test_pr38g_unit_read_timeout_le_zero_with_buffered_chunks_and_eof() -> None:
    async def _run() -> None:
        loop = asyncio.get_running_loop()

        # (a) Open stream with buffered chunks: timeout <= 0 raises ReadTimeout
        # without consuming chunks; subsequent read receives intact bytes.
        proto = _AsyncIOProtocol()
        tr = _DummyTransport()
        proto.connection_made(tr)
        proto.data_received(b"hello")
        proto.data_received(b"world")
        stream = _AsyncIOStream(loop=loop, transport=tr, protocol=proto)

        for bad_timeout in (0.0, -1.0, -math.inf):
            with pytest.raises(httpcore.ReadTimeout):
                await stream.read(1024, timeout=bad_timeout)
            assert proto.buffered_bytes == 10
            assert list(proto.chunks) == [b"hello", b"world"]

        assert await stream.read(1024, timeout=5.0) == b"helloworld"
        assert proto.buffered_bytes == 0

        # (b) Buffered chunks + clean peer close (eof=True, closed=True):
        # timeout <= 0 still raises ReadTimeout (not ReadError) & preserves data.
        proto_cc = _AsyncIOProtocol()
        tr_cc = _DummyTransport()
        proto_cc.connection_made(tr_cc)
        proto_cc.data_received(b"closed")
        proto_cc.connection_lost(None)
        stream_cc = _AsyncIOStream(loop=loop, transport=tr_cc, protocol=proto_cc)

        for bad_timeout in (0.0, -1.0):
            with pytest.raises(httpcore.ReadTimeout):
                await stream_cc.read(1024, timeout=bad_timeout)
            assert proto_cc.buffered_bytes == 6
            assert list(proto_cc.chunks) == [b"closed"]

        assert await stream_cc.read(1024, timeout=5.0) == b"closed"

        # (c) Empty buffer + eof=True (both clean-closed and half-closed):
        # timeout <= 0 raises ReadTimeout; subsequent read returns b"".
        for bad_timeout in (0.0, -1.0):
            with pytest.raises(httpcore.ReadTimeout):
                await stream_cc.read(1024, timeout=bad_timeout)
        assert await stream_cc.read(1024, timeout=5.0) == b""

        proto_half = _AsyncIOProtocol()
        tr_half = _DummyTransport()
        proto_half.connection_made(tr_half)
        assert proto_half.eof_received() is True
        stream_half = _AsyncIOStream(loop=loop, transport=tr_half, protocol=proto_half)
        for bad_timeout in (0.0, -1.0):
            with pytest.raises(httpcore.ReadTimeout):
                await stream_half.read(1024, timeout=bad_timeout)
        assert await stream_half.read(1024, timeout=5.0) == b""

        # (d) Buffered chunks + proto.error (data arrived before peer RST):
        # timeout <= 0 raises ReadTimeout while chunks remain; after draining
        # chunks, proto.error raises ReadError even when timeout <= 0.
        proto_rst = _AsyncIOProtocol()
        tr_rst = _DummyTransport()
        proto_rst.connection_made(tr_rst)
        proto_rst.data_received(b"before-rst")
        proto_rst.connection_lost(ConnectionResetError("peer reset"))
        stream_rst = _AsyncIOStream(loop=loop, transport=tr_rst, protocol=proto_rst)

        with pytest.raises(httpcore.ReadTimeout):
            await stream_rst.read(1024, timeout=0.0)
        assert await stream_rst.read(1024, timeout=5.0) == b"before-rst"
        with pytest.raises(httpcore.ReadError, match="peer reset"):
            await stream_rst.read(1024, timeout=0.0)

    asyncio.run(_run())


def test_pr38g_unit_validation_and_closed_error_precedence_preserved() -> None:
    async def _run() -> None:
        loop = asyncio.get_running_loop()

        # 1. NaN timeout & max_bytes <= 0 take precedence over closed/timeout<=0
        proto = _AsyncIOProtocol()
        tr = _DummyTransport()
        proto.connection_made(tr)
        proto.data_received(b"abc")
        stream = _AsyncIOStream(loop=loop, transport=tr, protocol=proto)

        with pytest.raises(ValueError, match="NaN"):
            await stream.read(0, timeout=float("nan"))
        with pytest.raises(ValueError, match="max_bytes must be a positive integer"):
            await stream.read(0, timeout=0.0)
        with pytest.raises(ValueError, match="max_bytes must be a positive integer"):
            await stream.read(-1, timeout=-1.0)

        # 2. Locally closed stream raises ReadError even when timeout <= 0
        await stream.aclose()
        assert tr.closing is True
        for bad_timeout in (0.0, -1.0):
            with pytest.raises(httpcore.ReadError, match="Stream is closed"):
                await stream.read(1024, timeout=bad_timeout)

        # 3. Closed stream without EOF raises ReadError even when timeout <= 0
        proto_cl = _AsyncIOProtocol()
        tr_cl = _DummyTransport()
        proto_cl.connection_made(tr_cl)
        proto_cl.closed = True
        stream_cl = _AsyncIOStream(loop=loop, transport=tr_cl, protocol=proto_cl)
        with pytest.raises(httpcore.ReadError, match="Stream is closed"):
            await stream_cl.read(1024, timeout=0.0)

        # 4. Idle open stream raises ReadTimeout for timeout <= 0
        proto_idle = _AsyncIOProtocol()
        tr_idle = _DummyTransport()
        proto_idle.connection_made(tr_idle)
        stream_idle = _AsyncIOStream(loop=loop, transport=tr_idle, protocol=proto_idle)
        for bad_timeout in (0.0, -1.0):
            with pytest.raises(httpcore.ReadTimeout):
                await stream_idle.read(1024, timeout=bad_timeout)
        tr_idle.abort()
        assert tr_idle.is_closing() is True

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 2. Live loopback stream-level parity (AnyIO, _AsyncIONetworkBackend, Trio)
# ---------------------------------------------------------------------------


def test_pr38g_live_loopback_buffered_data_and_eof_stream_parity() -> None:
    async def _exercise(
        backend: httpcore.AsyncNetworkBackend,
        port: int,
        *,
        include_negative: bool,
    ) -> None:
        stream = await backend.connect_tcp("127.0.0.1", port, timeout=2.0)
        try:
            # Allow server payload + FIN to arrive in kernel & protocol buffer.
            await anyio.sleep(0.05)

            timeouts = (0.0, -1.0) if include_negative else (0.0,)
            for to in timeouts:
                with pytest.raises(httpcore.ReadTimeout):
                    await stream.read(1024, timeout=to)

            # Buffered bytes must still be intact on the subsequent read.
            received = bytearray()
            while len(received) < 8:
                chunk = await stream.read(1024, timeout=2.0)
                received.extend(chunk)
            assert bytes(received) == b"BUFFERED"

            # Peer EOF is now buffered: timeout <= 0 raises ReadTimeout, then
            # positive timeout returns b"".
            for to in timeouts:
                with pytest.raises(httpcore.ReadTimeout):
                    await stream.read(1024, timeout=to)
            assert await stream.read(1024, timeout=2.0) == b""
        finally:
            await stream.aclose()

    with _ImmediatePayloadServer(b"BUFFERED") as srv:
        anyio.run(
            lambda: _exercise(httpcore.AnyIOBackend(), srv.port, include_negative=True),
            backend="asyncio",
        )
        anyio.run(
            lambda: _exercise(
                _AsyncIONetworkBackend(), srv.port, include_negative=True
            ),
            backend="asyncio",
        )
        anyio.run(
            lambda: _exercise(httpcore.TrioBackend(), srv.port, include_negative=False),
            backend="trio",
        )


# ---------------------------------------------------------------------------
# 3. 4-Way high-level Client/AsyncClient early-response ReadTimeout parity
# ---------------------------------------------------------------------------


def _sync_delayed_body() -> typing.Iterator[bytes]:
    yield b"part1"
    time.sleep(0.05)
    yield b"part2"


async def _async_delayed_body() -> typing.AsyncIterator[bytes]:
    yield b"part1"
    await anyio.sleep(0.05)
    yield b"part2"


def _run_sync_early_response(server: _EarlyResponseHTTPServer) -> None:
    for url in (server.keepalive_url, server.eof_url):
        for read_timeout in (0.0, -1.0):
            timeout = httpx.Timeout(connect=5.0, write=5.0, pool=5.0, read=read_timeout)
            with httpx.Client(timeout=timeout, trust_env=False) as client:
                with pytest.raises(httpx.ReadTimeout):
                    client.post(url, content=_sync_delayed_body())

        # Positive read timeout succeeds cleanly with early response body.
        with httpx.Client(timeout=httpx.Timeout(5.0), trust_env=False) as client:
            resp = client.post(url, content=_sync_delayed_body())
            assert resp.status_code == 200
            assert resp.content == b"early"


async def _run_async_early_response(
    server: _EarlyResponseHTTPServer,
    *,
    network_backend: httpcore.AsyncNetworkBackend | None = None,
) -> None:
    for url in (server.keepalive_url, server.eof_url):
        for read_timeout in (0.0, -1.0):
            timeout = httpx.Timeout(connect=5.0, write=5.0, pool=5.0, read=read_timeout)
            transport = httpx.AsyncHTTPTransport(
                trust_env=False, network_backend=network_backend
            )
            async with httpx.AsyncClient(
                transport=transport, timeout=timeout, trust_env=False
            ) as client:
                with pytest.raises(httpx.ReadTimeout):
                    await client.post(url, content=_async_delayed_body())

        # Positive read timeout succeeds cleanly with early response body.
        ok_transport = httpx.AsyncHTTPTransport(
            trust_env=False, network_backend=network_backend
        )
        async with httpx.AsyncClient(
            transport=ok_transport, timeout=httpx.Timeout(5.0), trust_env=False
        ) as client:
            resp = await client.post(url, content=_async_delayed_body())
            assert resp.status_code == 200
            assert resp.content == b"early"


def test_pr38g_four_way_early_response_read_timeout_parity() -> None:
    with _EarlyResponseHTTPServer() as server:
        # Backend 1: Sync HTTPTransport
        _run_sync_early_response(server)

        # Backend 2: Async default (AnyIOBackend under asyncio)
        anyio.run(_run_async_early_response, server, backend="asyncio")

        # Backend 3: Async opt-in (_AsyncIONetworkBackend under asyncio)
        async def _run_opt_in() -> None:
            await _run_async_early_response(
                server, network_backend=_AsyncIONetworkBackend()
            )

        anyio.run(_run_opt_in, backend="asyncio")

        # Backend 4: Trio (TrioBackend under trio)
        anyio.run(_run_async_early_response, server, backend="trio")
