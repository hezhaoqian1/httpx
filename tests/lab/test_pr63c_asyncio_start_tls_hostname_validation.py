from __future__ import annotations

import asyncio
import contextlib
import ssl

import pytest

from httpx._transports._asyncio_backend import _AsyncIONetworkBackend, _AsyncIOStream


def _make_ssl_context(check_hostname: bool) -> ssl.SSLContext:
    if check_hostname:
        ctx = ssl.create_default_context()
        assert ctx.check_hostname is True
        return ctx
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


async def _connect_loopback_stream() -> tuple[asyncio.Server, _AsyncIOStream]:
    async def handle_client(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            with contextlib.suppress(TimeoutError, OSError):
                await asyncio.wait_for(reader.read(16), timeout=0.5)
        finally:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()

    server = await asyncio.start_server(handle_client, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    backend = _AsyncIONetworkBackend()
    stream = await backend.connect_tcp("127.0.0.1", port, timeout=2.0)
    assert isinstance(stream, _AsyncIOStream)
    return server, stream


@pytest.mark.parametrize(
    "bad_hostname",
    [".example.com", ".", b".example.com", b"."],
)
@pytest.mark.parametrize("check_hostname", [True, False])
def test_pr63c_start_tls_rejects_leading_dot_str_and_bytes(
    bad_hostname: str | bytes, check_hostname: bool
) -> None:
    async def _run() -> None:
        server, stream = await _connect_loopback_stream()
        try:
            ctx = _make_ssl_context(check_hostname)
            with pytest.raises(
                ValueError,
                match="cannot be an empty string or start with a leading dot",
            ):
                await stream.start_tls(
                    ctx,
                    server_hostname=bad_hostname,  # type: ignore[arg-type]
                    timeout=0.5,
                )
            assert stream._protocol.closed is True
            assert stream._transport.is_closing() is True
            assert stream._protocol.is_tls is False
        finally:
            await stream.aclose()
            server.close()
            await server.wait_closed()

    asyncio.run(_run())


@pytest.mark.parametrize(
    "nul_hostname",
    ["a\x00b", "\x00", "example.com\x00", b"a\x00b", b"\x00", b"example.com\x00"],
)
@pytest.mark.parametrize("check_hostname", [True, False])
def test_pr63c_start_tls_rejects_nul_bytes_str_and_bytes(
    nul_hostname: str | bytes, check_hostname: bool
) -> None:
    async def _run() -> None:
        server, stream = await _connect_loopback_stream()
        try:
            ctx = _make_ssl_context(check_hostname)
            with pytest.raises(ValueError, match="must not contain NUL bytes"):
                await stream.start_tls(
                    ctx,
                    server_hostname=nul_hostname,  # type: ignore[arg-type]
                    timeout=0.5,
                )
            assert stream._protocol.closed is True
            assert stream._transport.is_closing() is True
            assert stream._protocol.is_tls is False
        finally:
            await stream.aclose()
            server.close()
            await server.wait_closed()

    asyncio.run(_run())


@pytest.mark.parametrize("empty_hostname", ["", b""])
def test_pr63c_start_tls_empty_hostname_contract_preserved(
    empty_hostname: str | bytes,
) -> None:
    async def _run() -> None:
        server1, stream1 = await _connect_loopback_stream()
        try:
            ctx1 = _make_ssl_context(True)
            with pytest.raises(ValueError, match="check_hostname requires"):
                await stream1.start_tls(
                    ctx1,
                    server_hostname=empty_hostname,  # type: ignore[arg-type]
                    timeout=0.5,
                )
            assert stream1._protocol.closed is True
            assert stream1._transport.is_closing() is True
            assert stream1._protocol.is_tls is False
        finally:
            await stream1.aclose()
            server1.close()
            await server1.wait_closed()

        server2, stream2 = await _connect_loopback_stream()
        try:
            ctx2 = _make_ssl_context(False)
            with pytest.raises(
                ValueError,
                match="cannot be an empty string or start with a leading dot",
            ):
                await stream2.start_tls(
                    ctx2,
                    server_hostname=empty_hostname,  # type: ignore[arg-type]
                    timeout=0.5,
                )
            assert stream2._protocol.closed is True
            assert stream2._transport.is_closing() is True
            assert stream2._protocol.is_tls is False
        finally:
            await stream2.aclose()
            server2.close()
            await server2.wait_closed()

    asyncio.run(_run())
