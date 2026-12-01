from __future__ import annotations

import asyncio
import sys
import typing

import pytest

import httpx
from httpx._transports._asyncio_backend import _AsyncIOProtocol, _AsyncIOStream


@pytest.mark.parametrize("bad_limits", [None, 10, "10", {"max_connections": 10}])
def test_pr47b_transport_and_client_validate_limits_type(
    bad_limits: typing.Any,
) -> None:
    with pytest.raises(TypeError, match="limits"):
        httpx.HTTPTransport(limits=bad_limits, trust_env=False)
    with pytest.raises(TypeError, match="limits"):
        httpx.AsyncHTTPTransport(limits=bad_limits, trust_env=False)
    with pytest.raises(TypeError, match="limits"):
        httpx.Client(limits=bad_limits, trust_env=False)
    with pytest.raises(TypeError, match="limits"):
        httpx.AsyncClient(limits=bad_limits, trust_env=False)


def test_pr47b_transport_http2_eager_import_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "h2", None)
    with pytest.raises(ImportError, match="pip install httpx\\[http2\\]"):
        httpx.HTTPTransport(http2=True, trust_env=False)
    with pytest.raises(ImportError, match="pip install httpx\\[http2\\]"):
        httpx.AsyncHTTPTransport(http2=True, trust_env=False)


def test_pr47b_asyncio_stream_rejects_concurrent_read_and_write_waiters() -> None:
    class _DummyTransport(asyncio.Transport):
        def __init__(self) -> None:
            super().__init__()
            self._closing = False

        def is_closing(self) -> bool:
            return self._closing

        def write(self, data: bytes | bytearray | memoryview) -> None:
            pass

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        proto = _AsyncIOProtocol()
        tr = _DummyTransport()
        proto.connection_made(tr)
        stream = _AsyncIOStream(loop, tr, proto)

        # 1. Concurrent read() calls on the same stream must fail fast instead of
        # overwriting proto.read_waiter and hanging the first caller permanently.
        first_read = asyncio.create_task(stream.read(1024, timeout=1.0))
        await asyncio.sleep(0)
        assert proto.read_waiter is not None

        with pytest.raises(RuntimeError, match="Concurrent read"):
            await stream.read(1024, timeout=1.0)

        # First reader's waiter must remain intact and wake cleanly when data arrives.
        proto.data_received(b"hello")
        assert await first_read == b"hello"

        # 2. Concurrent write() calls while backpressure paused must fail fast
        # instead of overwriting proto.write_waiter and hanging the first writer.
        proto.pause_writing()
        first_write = asyncio.create_task(stream.write(b"abc", timeout=1.0))
        await asyncio.sleep(0)
        assert proto.write_waiter is not None

        with pytest.raises(RuntimeError, match="Concurrent write"):
            await stream.write(b"def", timeout=1.0)

        # First writer's waiter must remain intact and finish cleanly on resume_writing.
        proto.resume_writing()
        await first_write

    asyncio.run(_run())
