from __future__ import annotations

import typing

import anyio
import pytest

import httpx


class _TrackedByteStream(httpx.ByteStream):
    def __init__(self, stream: bytes) -> None:
        super().__init__(stream)
        self.close_count = 0
        self.aclose_count = 0

    def close(self) -> None:
        self.close_count += 1

    async def aclose(self) -> None:
        self.aclose_count += 1


class _FailingByteStream(httpx.ByteStream):
    def __init__(self, stream: bytes) -> None:
        super().__init__(stream)
        self.close_count = 0
        self.aclose_count = 0

    def __iter__(self) -> typing.Iterator[bytes]:
        yield self._stream
        raise RuntimeError("bytestream-sync-boom")

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        yield self._stream
        raise RuntimeError("bytestream-async-boom")

    def close(self) -> None:
        self.close_count += 1

    async def aclose(self) -> None:
        self.aclose_count += 1


class _CancelableByteStream(httpx.ByteStream):
    def __init__(self, stream: bytes, started: anyio.Event) -> None:
        super().__init__(stream)
        self._started = started
        self.aclose_count = 0
        self.aclose_completed = False

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        yield self._stream
        self._started.set()
        await anyio.sleep(10.0)  # pragma: no cover

    async def aclose(self) -> None:
        self.aclose_count += 1
        await anyio.lowlevel.checkpoint()
        self.aclose_completed = True


@pytest.mark.anyio
async def test_request_read_and_aread_bytestream_subclass_cleanup_parity() -> None:
    # 1. Normal completion + repeat call caching (no double-close) + stream identity
    s_sync = _TrackedByteStream(b"hello-sync")
    req_sync = httpx.Request("POST", "https://example.com/", stream=s_sync)
    assert req_sync.read() == b"hello-sync"
    assert s_sync.close_count == 1
    assert type(req_sync.stream) is httpx.ByteStream
    assert req_sync.read() == b"hello-sync"
    assert s_sync.close_count == 1

    s_async = _TrackedByteStream(b"hello-async")
    req_async = httpx.Request("POST", "https://example.com/", stream=s_async)
    assert await req_async.aread() == b"hello-async"
    assert s_async.aclose_count == 1
    assert type(req_async.stream) is httpx.ByteStream
    assert await req_async.aread() == b"hello-async"
    assert s_async.aclose_count == 1

    # 2. Mid-stream exception triggers close() / aclose() in finally
    fail_sync = _FailingByteStream(b"part")
    req_fail_sync = httpx.Request("POST", "https://example.com/", stream=fail_sync)
    with pytest.raises(RuntimeError, match="bytestream-sync-boom"):
        req_fail_sync.read()
    assert fail_sync.close_count == 1
    assert not hasattr(req_fail_sync, "_content")

    fail_async = _FailingByteStream(b"part")
    req_fail_async = httpx.Request("POST", "https://example.com/", stream=fail_async)
    with pytest.raises(RuntimeError, match="bytestream-async-boom"):
        await req_fail_async.aread()
    assert fail_async.aclose_count == 1
    assert not hasattr(req_fail_async, "_content")

    # 3. Mid-stream cancellation runs shielded aclose() to completion
    started = anyio.Event()
    cancel_stream = _CancelableByteStream(b"chunk", started)
    req_cancel = httpx.Request("POST", "https://example.com/", stream=cancel_stream)
    with anyio.CancelScope() as scope:

        async def _cancel_when_started() -> None:
            await started.wait()
            scope.cancel()

        async with anyio.create_task_group() as tg:
            tg.start_soon(_cancel_when_started)
            await req_cancel.aread()

    assert scope.cancelled_caught is True
    assert cancel_stream.aclose_count == 1
    assert cancel_stream.aclose_completed is True
    assert not hasattr(req_cancel, "_content")


@pytest.mark.anyio
async def test_request_read_and_aread_exact_base_bytestream_replayable() -> None:
    base_sync = httpx.ByteStream(b"exact-sync")
    req_sync = httpx.Request("POST", "https://example.com/", stream=base_sync)
    assert req_sync.read() == b"exact-sync"
    assert req_sync.stream is base_sync
    assert req_sync.read() == b"exact-sync"
    assert isinstance(req_sync.stream, httpx.ByteStream)
    assert b"".join(req_sync.stream) == b"exact-sync"

    base_async = httpx.ByteStream(b"exact-async")
    req_async = httpx.Request("POST", "https://example.com/", stream=base_async)
    assert await req_async.aread() == b"exact-async"
    assert req_async.stream is base_async
    assert await req_async.aread() == b"exact-async"
    assert isinstance(req_async.stream, httpx.ByteStream)
    assert b"".join([chunk async for chunk in req_async.stream]) == b"exact-async"
