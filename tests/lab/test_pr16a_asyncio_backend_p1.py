from __future__ import annotations

import asyncio
import socket
import ssl
import warnings

import httpcore
import pytest

from httpx._transports._asyncio_backend import (
    _AsyncIONetworkBackend,
    _AsyncIOProtocol,
    _AsyncIOStream,
)


class _MinimalTransport(asyncio.Transport):
    """Minimal asyncio.Transport omitting get_write_buffer_size() and abort()."""

    def __init__(self) -> None:
        super().__init__()
        self.closing = False

    def is_closing(self) -> bool:
        return self.closing

    def close(self) -> None:
        self.closing = True


class _SyncFailWriteTransport(asyncio.Transport):
    """Transport that synchronously flips closing or sets protocol error on write()."""

    def __init__(
        self,
        proto: _AsyncIOProtocol,
        *,
        set_error: BaseException | None = None,
        flip_closing: bool = False,
    ) -> None:
        super().__init__()
        self._proto = proto
        self._set_error = set_error
        self._flip_closing = flip_closing
        self.closing = False
        self.aborted = False

    def is_closing(self) -> bool:
        return self.closing

    def close(self) -> None:
        self.closing = True

    def abort(self) -> None:
        self.aborted = True
        self.closing = True

    def get_write_buffer_size(self) -> int:
        return 0

    def write(self, data: bytes | bytearray | memoryview) -> None:
        if self._set_error is not None:
            self._proto.error = self._set_error
        if self._flip_closing:
            self.closing = True


def test_pr16a_aclose_aborts_after_write_timeout_and_releases_fd() -> None:
    async def _run() -> None:
        accepted: list[socket.socket] = []
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(4)
        srv.setblocking(False)
        port = srv.getsockname()[1]

        loop = asyncio.get_running_loop()

        async def _accept_stall() -> None:
            conn, _ = await loop.sock_accept(srv)
            conn.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
            accepted.append(conn)

        accept_task = loop.create_task(_accept_stall())
        backend = _AsyncIONetworkBackend()
        stream = await backend.connect_tcp("127.0.0.1", port, timeout=2.0)
        assert isinstance(stream, _AsyncIOStream)
        await accept_task

        try:
            raw_sock = stream._transport.get_extra_info("socket")
            assert raw_sock is not None
            raw_sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
            stream._transport.set_write_buffer_limits(high=4096, low=1024)

            chunk = b"X" * (256 * 1024)
            timed_out = False
            for _ in range(64):
                try:
                    await stream.write(chunk, timeout=0.05)
                except httpcore.WriteTimeout:
                    timed_out = True
                    break
            assert timed_out is True
            assert stream._transport.get_write_buffer_size() > 0

            await stream.aclose()
            await asyncio.sleep(0.05)

            assert stream._transport.get_write_buffer_size() == 0
            assert raw_sock.fileno() == -1
        finally:
            await stream.aclose()
            for conn in accepted:
                conn.close()
            srv.close()

        # Fallback when custom transport raises NotImplementedError on abort/buf-size
        proto_min = _AsyncIOProtocol()
        tr_min = _MinimalTransport()
        proto_min.connection_made(tr_min)
        proto_min.writing_paused = True
        stream_min = _AsyncIOStream(loop=loop, transport=tr_min, protocol=proto_min)
        await stream_min.aclose()
        assert tr_min.closing is True

        # Custom transport without abort() that is already closing
        proto_min2 = _AsyncIOProtocol()
        tr_min2 = _MinimalTransport()
        tr_min2.closing = True
        proto_min2.connection_made(tr_min2)
        proto_min2.writing_paused = True
        stream_min2 = _AsyncIOStream(loop=loop, transport=tr_min2, protocol=proto_min2)
        await stream_min2.aclose()
        assert tr_min2.closing is True

        # _SSLProtocolTransport-like cleared _ssl_protocol raising AttributeError
        class _ClearedSslLikeTransport(_MinimalTransport):
            def get_write_buffer_size(self) -> int:
                raise AttributeError(
                    "'NoneType' object has no attribute '_get_write_buffer_size'"
                )

        proto_ssl_gone = _AsyncIOProtocol()
        tr_ssl_gone = _ClearedSslLikeTransport()
        proto_ssl_gone.connection_made(tr_ssl_gone)
        stream_ssl_gone = _AsyncIOStream(
            loop=loop, transport=tr_ssl_gone, protocol=proto_ssl_gone
        )
        await stream_ssl_gone.aclose()
        assert tr_ssl_gone.closing is True
        # Second aclose() is a safe no-op without re-probing transport
        await stream_ssl_gone.aclose()

    asyncio.run(_run())


def test_pr16a_nan_timeout_raises_value_error_across_all_backend_ops() -> None:
    async def _run() -> None:
        loop = asyncio.get_running_loop()
        backend = _AsyncIONetworkBackend()

        with warnings.catch_warnings():
            warnings.simplefilter("error", RuntimeWarning)
            with pytest.raises(ValueError, match="NaN"):
                await asyncio.wait_for(
                    backend.connect_tcp("127.0.0.1", 80, timeout=float("nan")),
                    timeout=0.3,
                )

            with pytest.raises(ValueError, match="NaN"):
                await asyncio.wait_for(backend.sleep(float("nan")), timeout=0.3)

            proto = _AsyncIOProtocol()
            tr = _MinimalTransport()
            proto.connection_made(tr)
            stream = _AsyncIOStream(loop=loop, transport=tr, protocol=proto)

            with pytest.raises(ValueError, match="NaN"):
                await asyncio.wait_for(
                    stream.read(16, timeout=float("nan")), timeout=0.3
                )

            with pytest.raises(ValueError, match="NaN"):
                await asyncio.wait_for(
                    stream.write(b"hi", timeout=float("nan")), timeout=0.3
                )

            with pytest.raises(ValueError, match="NaN"):
                await asyncio.wait_for(
                    stream.start_tls(
                        ssl.create_default_context(),
                        server_hostname="example.com",
                        timeout=float("nan"),
                    ),
                    timeout=0.3,
                )
            assert tr.closing is True

    asyncio.run(_run())


def test_pr16a_start_tls_wraps_unicode_error_as_connect_error_and_closes() -> None:
    async def _run() -> None:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(4)
        srv.setblocking(False)
        port = srv.getsockname()[1]

        loop = asyncio.get_running_loop()
        accepted: list[socket.socket] = []

        async def _accept_one() -> None:
            conn, _ = await loop.sock_accept(srv)
            accepted.append(conn)

        accept_task = loop.create_task(_accept_one())
        backend = _AsyncIONetworkBackend()
        stream = await backend.connect_tcp("127.0.0.1", port, timeout=2.0)
        assert isinstance(stream, _AsyncIOStream)
        await accept_task
        try:
            with pytest.raises(httpcore.ConnectError):
                await stream.start_tls(
                    ssl.create_default_context(),
                    server_hostname="a" * 64 + ".example",
                    timeout=1.0,
                )
            assert stream._protocol.closed is True
        finally:
            await stream.aclose()
            for conn in accepted:
                conn.close()
            srv.close()

    asyncio.run(_run())


def test_pr16a_write_raises_immediately_on_sync_transport_error_or_closing() -> None:
    async def _run() -> None:
        loop = asyncio.get_running_loop()

        # Case 1: transport.write() synchronously flips is_closing()
        proto1 = _AsyncIOProtocol()
        tr1 = _SyncFailWriteTransport(proto1, flip_closing=True)
        proto1.connection_made(tr1)
        stream1 = _AsyncIOStream(loop=loop, transport=tr1, protocol=proto1)
        with pytest.raises(httpcore.WriteError):
            await stream1.write(b"hello", timeout=1.0)
        await stream1.aclose()
        assert tr1.aborted is False

        # Case 2: transport.write() synchronously populates proto.error
        proto2 = _AsyncIOProtocol()
        tr2 = _SyncFailWriteTransport(
            proto2, set_error=ConnectionResetError("sync-reset")
        )
        proto2.connection_made(tr2)
        stream2 = _AsyncIOStream(loop=loop, transport=tr2, protocol=proto2)
        with pytest.raises(httpcore.WriteError, match="sync-reset"):
            await stream2.write(b"hello", timeout=1.0)
        await stream2.aclose()
        assert tr2.aborted is True

        # Case 3: healthy write + graceful aclose() calls close() (not abort())
        proto3 = _AsyncIOProtocol()
        tr3 = _SyncFailWriteTransport(proto3)
        proto3.connection_made(tr3)
        stream3 = _AsyncIOStream(loop=loop, transport=tr3, protocol=proto3)
        await stream3.write(b"ok", timeout=1.0)
        await stream3.aclose()
        assert tr3.closing is True
        assert tr3.aborted is False

    asyncio.run(_run())
