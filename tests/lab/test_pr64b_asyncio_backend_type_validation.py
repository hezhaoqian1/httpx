from __future__ import annotations

import asyncio
import contextlib

import pytest

from httpx._transports._asyncio_backend import _AsyncIONetworkBackend, _AsyncIOStream


async def _connect_echo_stream() -> tuple[asyncio.Server, _AsyncIOStream]:
    async def handle_client(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            writer.write(b"hello")
            await writer.drain()
            with contextlib.suppress(TimeoutError, OSError):
                await asyncio.wait_for(reader.read(32), timeout=0.5)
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


@pytest.mark.parametrize("bad_port", [True, False, "80", 80.5, None])
def test_pr64b_connect_tcp_rejects_bool_and_non_int_port(bad_port: object) -> None:
    async def _run() -> None:
        backend = _AsyncIONetworkBackend()
        with pytest.raises(TypeError, match="port must be int"):
            await backend.connect_tcp(
                "127.0.0.1",
                port=bad_port,  # type: ignore[arg-type]
                timeout=0.1,
            )

    asyncio.run(_run())


@pytest.mark.parametrize("bad_max_bytes", [True, False, 1.5, "4", None])
def test_pr64b_stream_read_rejects_bool_and_non_int_max_bytes(
    bad_max_bytes: object,
) -> None:
    async def _run() -> None:
        server, stream = await _connect_echo_stream()
        try:
            with pytest.raises(TypeError, match="max_bytes must be int"):
                await stream.read(
                    max_bytes=bad_max_bytes,  # type: ignore[arg-type]
                    timeout=0.5,
                )
            # Valid int read still works after rejection.
            data = await stream.read(max_bytes=5, timeout=1.0)
            assert data == b"hello"
        finally:
            await stream.aclose()
            server.close()
            await server.wait_closed()

    asyncio.run(_run())


@pytest.mark.parametrize("bad_buffer", ["", "abc", [], [1], 0, None])
def test_pr64b_stream_write_rejects_non_bytes_like_including_falsy(
    bad_buffer: object,
) -> None:
    async def _run() -> None:
        server, stream = await _connect_echo_stream()
        try:
            with pytest.raises(TypeError, match="buffer must be bytes"):
                await stream.write(
                    buffer=bad_buffer,  # type: ignore[arg-type]
                    timeout=0.5,
                )
            # Valid empty & non-empty bytes/bytearray/memoryview still work.
            await stream.write(b"", timeout=0.5)
            await stream.write(bytearray(), timeout=0.5)
            await stream.write(memoryview(b""), timeout=0.5)
            await stream.write(bytearray(b"ok"), timeout=0.5)
            await stream.write(memoryview(b"!"), timeout=0.5)
        finally:
            await stream.aclose()
            server.close()
            await server.wait_closed()

    asyncio.run(_run())
