from __future__ import annotations

import asyncio
import logging
import socket
import ssl
import typing
import warnings

import httpcore
import pytest
import trustme

from httpx._transports._asyncio_backend import (
    _AsyncIONetworkBackend,
    _AsyncIOProtocol,
    _AsyncIOStream,
)


class _TrackedTransport(asyncio.Transport):
    """Minimal asyncio.Transport tracking close() vs abort() calls."""

    def __init__(
        self,
        *,
        extra: dict[str, typing.Any] | None = None,
        support_abort: bool = True,
    ) -> None:
        super().__init__(extra=extra)
        self.closing = False
        self.close_calls = 0
        self.abort_calls = 0
        self._support_abort = support_abort

    def is_closing(self) -> bool:
        return self.closing

    def close(self) -> None:
        self.close_calls += 1
        self.closing = True

    def abort(self) -> None:
        if not self._support_abort:
            raise NotImplementedError
        self.abort_calls += 1
        self.closing = True


# ---------------------------------------------------------------------------
# 1. [P1] _AsyncIOStream.read(max_bytes <= 0) raises ValueError & preserves buffer
# ---------------------------------------------------------------------------


def test_pr24b_read_non_positive_max_bytes_raises_and_preserves_buffer() -> None:
    async def _run() -> None:
        loop = asyncio.get_running_loop()

        # (a) Unit check on _AsyncIOStream: buffered_bytes & chunks stay untouched
        proto = _AsyncIOProtocol()
        tr = _TrackedTransport()
        proto.connection_made(tr)
        proto.data_received(b"123456")
        assert proto.buffered_bytes == 6
        stream = _AsyncIOStream(loop=loop, transport=tr, protocol=proto)

        for bad_size in (0, -1, -2):
            with pytest.raises(
                ValueError, match="max_bytes must be a positive integer"
            ):
                await stream.read(bad_size)
            assert proto.buffered_bytes == 6
            assert list(proto.chunks) == [b"123456"]

        # Timeout=NaN is still validated first; timeout=0.0 still rejects max_bytes<=0
        with pytest.raises(ValueError, match="NaN"):
            await stream.read(0, timeout=float("nan"))
        with pytest.raises(ValueError, match="max_bytes must be a positive integer"):
            await stream.read(0, timeout=0.0)

        # Subsequent valid read returns intact buffered payload
        assert await stream.read(6) == b"123456"
        assert proto.buffered_bytes == 0

        # On a locally closed stream, max_bytes <= 0 still raises ValueError
        await stream.aclose()
        for bad_size in (0, -5):
            with pytest.raises(
                ValueError, match="max_bytes must be a positive integer"
            ):
                await stream.read(bad_size)

        # (b) Live loopback parity: httpcore.AnyIOBackend vs _AsyncIONetworkBackend
        async def _handle(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            writer.write(b"abcdef")
            await writer.drain()
            await reader.read(16)
            writer.close()
            await writer.wait_closed()

        srv = await asyncio.start_server(_handle, "127.0.0.1", 0)
        port = srv.sockets[0].getsockname()[1]
        async with srv:
            backends: list[httpcore.AsyncNetworkBackend] = [
                httpcore.AnyIOBackend(),
                _AsyncIONetworkBackend(),
            ]
            for backend in backends:
                live = await backend.connect_tcp("127.0.0.1", port, timeout=2.0)
                try:
                    await asyncio.sleep(0.05)
                    for bad_size in (0, -2):
                        with pytest.raises(
                            ValueError, match="max_bytes must be a positive integer"
                        ):
                            await live.read(bad_size, timeout=2.0)
                    with pytest.raises(ValueError, match="NaN"):
                        await live.read(0, timeout=float("nan"))
                    with pytest.raises(
                        ValueError, match="max_bytes must be a positive integer"
                    ):
                        await live.read(0, timeout=0.0)
                    assert await live.read(6, timeout=2.0) == b"abcdef"
                finally:
                    await live.aclose()
                for bad_size in (0, -1):
                    with pytest.raises(
                        ValueError, match="max_bytes must be a positive integer"
                    ):
                        await live.read(bad_size)

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 2. [P1] TCP half-close on peer FIN & TLS zero-warning peer EOF
# ---------------------------------------------------------------------------


def test_pr24b_tcp_half_close_peer_fin_allows_subsequent_write_parity() -> None:
    async def _run() -> None:
        # (a) Unit check covering all branches of _AsyncIOProtocol.eof_received()
        proto_none = _AsyncIOProtocol()
        assert proto_none.eof_received() is False
        assert proto_none.eof is True

        proto_plain = _AsyncIOProtocol()
        tr_plain = _TrackedTransport(extra={"ssl_object": None})
        proto_plain.connection_made(tr_plain)
        assert proto_plain.eof_received() is True
        assert proto_plain.eof is True

        proto_tls = _AsyncIOProtocol()
        tr_tls = _TrackedTransport(extra={"ssl_object": object()})
        proto_tls.connection_made(tr_tls)
        assert proto_tls.eof_received() is False
        assert proto_tls.eof is True

        proto_upgrading = _AsyncIOProtocol()
        tr_upgrading = _TrackedTransport(extra={"ssl_object": None})
        proto_upgrading.connection_made(tr_upgrading)
        proto_upgrading.is_tls = True
        assert proto_upgrading.eof_received() is False
        assert proto_upgrading.eof is True

        # (b) Live loopback half-close comparison vs httpcore.AnyIOBackend
        received_bodies: list[bytes] = []
        done = asyncio.Event()

        async def _half_close_handler(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            writer.write(b"EARLY-RESP")
            await writer.drain()
            writer.write_eof()
            body = await reader.read(4096)
            received_bodies.append(body)
            writer.close()
            await writer.wait_closed()
            done.set()

        srv = await asyncio.start_server(_half_close_handler, "127.0.0.1", 0)
        port = srv.sockets[0].getsockname()[1]
        async with srv:
            backends: list[httpcore.AsyncNetworkBackend] = [
                httpcore.AnyIOBackend(),
                _AsyncIONetworkBackend(),
            ]
            for backend in backends:
                received_bodies.clear()
                done.clear()
                stream = await backend.connect_tcp("127.0.0.1", port, timeout=2.0)
                try:
                    chunks: list[bytes] = []
                    while True:
                        chunk = await stream.read(1024, timeout=2.0)
                        if not chunk:
                            break
                        chunks.append(chunk)
                    assert b"".join(chunks) == b"EARLY-RESP"

                    # Peer half-closed (FIN), but write half MUST remain writable
                    await stream.write(b"CLIENT-POST-EOF-UPLOAD", timeout=2.0)
                finally:
                    await stream.aclose()

                await asyncio.wait_for(done.wait(), timeout=2.0)
                assert received_bodies == [b"CLIENT-POST-EOF-UPLOAD"]

    asyncio.run(_run())


def test_pr24b_tls_peer_eof_emits_zero_asyncio_warnings(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def _run() -> None:
        ca = trustme.CA()
        cert = ca.issue_cert("127.0.0.1")

        server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        cert.configure_cert(server_ctx)

        server_ctx_12 = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_ctx_12.maximum_version = ssl.TLSVersion.TLSv1_2
        cert.configure_cert(server_ctx_12)

        client_ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH)
        ca.configure_trust(client_ctx)

        async def _tls_handler(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            data = await reader.read(64)
            assert data == b"PING"
            writer.write(b"TLS-REPLY")
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        async def _tls12_immediate_close_handler(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            writer.close()
            await writer.wait_closed()

        srv = await asyncio.start_server(_tls_handler, "127.0.0.1", 0, ssl=server_ctx)
        port = srv.sockets[0].getsockname()[1]

        srv_12 = await asyncio.start_server(
            _tls12_immediate_close_handler, "127.0.0.1", 0, ssl=server_ctx_12
        )
        port_12 = srv_12.sockets[0].getsockname()[1]

        with (
            caplog.at_level(logging.WARNING, logger="asyncio"),
            warnings.catch_warnings(),
        ):
            warnings.simplefilter("error")
            async with srv, srv_12:
                backend = _AsyncIONetworkBackend()
                raw_stream = await backend.connect_tcp("127.0.0.1", port, timeout=2.0)
                tls_stream = await raw_stream.start_tls(
                    client_ctx, server_hostname="127.0.0.1", timeout=2.0
                )
                assert isinstance(tls_stream, _AsyncIOStream)
                try:
                    await tls_stream.write(b"PING", timeout=2.0)
                    chunks: list[bytes] = []
                    while True:
                        chunk = await tls_stream.read(1024, timeout=2.0)
                        if not chunk:
                            break
                        chunks.append(chunk)
                    assert b"".join(chunks) == b"TLS-REPLY"
                    assert tls_stream._protocol.eof is True
                finally:
                    await tls_stream.aclose()

                # TLS 1.2 immediate close_notify right after handshake
                raw_12 = await backend.connect_tcp("127.0.0.1", port_12, timeout=2.0)
                tls_12 = await raw_12.start_tls(
                    client_ctx, server_hostname="127.0.0.1", timeout=2.0
                )
                try:
                    assert await tls_12.read(1024, timeout=2.0) == b""
                finally:
                    await tls_12.aclose()
                await asyncio.sleep(0.05)

        assert caplog.records == []

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 3. [P2] Bracketed IPv6 local_address & start_tls cancel abort
# ---------------------------------------------------------------------------


def test_pr24b_connect_tcp_bracketed_ipv6_local_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run() -> None:
        loop = asyncio.get_running_loop()
        backend = _AsyncIONetworkBackend()

        captured: list[dict[str, typing.Any]] = []
        orig_create_connection = loop.create_connection

        async def _fake_create_connection(
            protocol_factory: typing.Callable[[], asyncio.BaseProtocol],
            host: str | None = None,
            port: int | None = None,
            **kwargs: typing.Any,
        ) -> tuple[asyncio.Transport, asyncio.BaseProtocol]:
            captured.append({"host": host, "port": port, **kwargs})
            tr = _TrackedTransport(extra={"socket": None})
            proto = protocol_factory()
            proto.connection_made(tr)
            return tr, proto

        monkeypatch.setattr(loop, "create_connection", _fake_create_connection)
        try:
            cases: list[tuple[str, int, tuple[str, int]]] = [
                ("[::1]", socket.AF_INET6, ("::1", 0)),
                ("[2001:db8::1]", socket.AF_INET6, ("2001:db8::1", 0)),
                ("[::1%0]", socket.AF_INET6, ("::1%0", 0)),
                ("[fe80::1%lo0]", socket.AF_INET6, ("fe80::1%lo0", 0)),
                ("::1", socket.AF_INET6, ("::1", 0)),
                ("127.0.0.1", socket.AF_INET, ("127.0.0.1", 0)),
                ("[::1", 0, ("[::1", 0)),
                ("[127.0.0.1]", 0, ("[127.0.0.1]", 0)),
                ("[localhost]", 0, ("[localhost]", 0)),
                ("[]", 0, ("[]", 0)),
                ("localhost", 0, ("localhost", 0)),
            ]
            for local_address, expected_family, expected_local_addr in cases:
                captured.clear()
                stream = await backend.connect_tcp(
                    "example.com",
                    443,
                    timeout=2.0,
                    local_address=local_address,
                )
                await stream.aclose()
                assert len(captured) == 1
                assert captured[0]["family"] == expected_family
                assert captured[0]["local_addr"] == expected_local_addr
                assert captured[0]["happy_eyeballs_delay"] is None
        finally:
            monkeypatch.setattr(loop, "create_connection", orig_create_connection)

        # Live IPv6 loopback parity: AnyIOBackend vs _AsyncIONetworkBackend with "[::1]"
        async def _echo_v6(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            data = await reader.read(64)
            writer.write(data)
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        srv = await asyncio.start_server(_echo_v6, "::1", 0)
        port = srv.sockets[0].getsockname()[1]
        async with srv:
            backends: list[httpcore.AsyncNetworkBackend] = [
                httpcore.AnyIOBackend(),
                _AsyncIONetworkBackend(),
            ]
            for live_backend in backends:
                stream = await live_backend.connect_tcp(
                    "::1", port, timeout=2.0, local_address="[::1]"
                )
                try:
                    client_addr = stream.get_extra_info("client_addr")
                    assert client_addr[0] == "::1"
                    await stream.write(b"v6-ok", timeout=2.0)
                    assert await stream.read(64, timeout=2.0) == b"v6-ok"
                finally:
                    await stream.aclose()

        # Live rejection parity: invalid bracketed non-IPv6 local_address
        srv4 = await asyncio.start_server(_echo_v6, "127.0.0.1", 0)
        port4 = srv4.sockets[0].getsockname()[1]
        async with srv4:
            for invalid_local in ("[127.0.0.1]", "[localhost]", "[]"):
                for live_backend in (httpcore.AnyIOBackend(), _AsyncIONetworkBackend()):
                    with pytest.raises(httpcore.ConnectError):
                        await live_backend.connect_tcp(
                            "127.0.0.1",
                            port4,
                            timeout=2.0,
                            local_address=invalid_local,
                        )

    asyncio.run(_run())


def test_pr24b_start_tls_cancel_cleanup_aborts_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run() -> None:
        loop = asyncio.get_running_loop()
        ssl_ctx = ssl.create_default_context()

        # Case 1: Completed new TLS transport on cancel race -> abort() (not close())
        proto1 = _AsyncIOProtocol()
        old_tr1 = _TrackedTransport()
        proto1.connection_made(old_tr1)
        stream1 = _AsyncIOStream(loop=loop, transport=old_tr1, protocol=proto1)
        new_tr1 = _TrackedTransport(support_abort=True)

        outer1: asyncio.Task[httpcore.AsyncNetworkStream] | None = None

        async def _start_tls_return_abortable(
            *args: typing.Any, **kwargs: typing.Any
        ) -> asyncio.Transport | None:
            assert outer1 is not None
            loop.call_soon(outer1.cancel)
            return new_tr1

        monkeypatch.setattr(loop, "start_tls", _start_tls_return_abortable)
        outer1 = loop.create_task(
            stream1.start_tls(ssl_ctx, server_hostname="example.com", timeout=5.0)
        )
        with pytest.raises(asyncio.CancelledError):
            await outer1

        assert new_tr1.abort_calls == 1
        assert new_tr1.close_calls == 0
        assert new_tr1.closing is True
        assert old_tr1.closing is True
        assert proto1.closed is True

        # Case 2: Transport omitting abort() falls back cleanly via _abort_transport()
        proto2 = _AsyncIOProtocol()
        old_tr2 = _TrackedTransport()
        proto2.connection_made(old_tr2)
        stream2 = _AsyncIOStream(loop=loop, transport=old_tr2, protocol=proto2)
        new_tr2 = _TrackedTransport(support_abort=False)

        outer2: asyncio.Task[httpcore.AsyncNetworkStream] | None = None

        async def _start_tls_return_minimal(
            *args: typing.Any, **kwargs: typing.Any
        ) -> asyncio.Transport | None:
            assert outer2 is not None
            loop.call_soon(outer2.cancel)
            return new_tr2

        monkeypatch.setattr(loop, "start_tls", _start_tls_return_minimal)
        outer2 = loop.create_task(
            stream2.start_tls(ssl_ctx, server_hostname="example.com", timeout=5.0)
        )
        with pytest.raises(asyncio.CancelledError):
            await outer2

        assert new_tr2.abort_calls == 0
        assert new_tr2.close_calls == 1
        assert new_tr2.closing is True
        assert old_tr2.closing is True
        assert proto2.closed is True

        # Case 3: start_tls returning None on cancel race -> no-op cleanup, clean cancel
        proto3 = _AsyncIOProtocol()
        old_tr3 = _TrackedTransport()
        proto3.connection_made(old_tr3)
        stream3 = _AsyncIOStream(loop=loop, transport=old_tr3, protocol=proto3)

        outer3: asyncio.Task[httpcore.AsyncNetworkStream] | None = None

        async def _start_tls_return_none(
            *args: typing.Any, **kwargs: typing.Any
        ) -> asyncio.Transport | None:
            assert outer3 is not None
            loop.call_soon(outer3.cancel)
            return None

        monkeypatch.setattr(loop, "start_tls", _start_tls_return_none)
        outer3 = loop.create_task(
            stream3.start_tls(ssl_ctx, server_hostname="example.com", timeout=5.0)
        )
        with pytest.raises(asyncio.CancelledError):
            await outer3

        assert old_tr3.closing is True
        assert proto3.closed is True

    asyncio.run(_run())
