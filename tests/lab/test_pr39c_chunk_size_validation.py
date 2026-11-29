from __future__ import annotations

import math
import typing

import pytest

import httpx
from httpx._decoders import ByteChunker, TextChunker


class _LiveSyncStream(httpx.SyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks
        self.iterated = False
        self.closed = False

    def __iter__(self) -> typing.Iterator[bytes]:
        self.iterated = True
        yield from self._chunks

    def close(self) -> None:
        self.closed = True


class _LiveAsyncStream(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks
        self.iterated = False
        self.closed = False

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        self.iterated = True
        for chunk in self._chunks:
            yield chunk

    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.parametrize(
    "bad_size",
    [1.5, 0.0, -1.5, float("nan"), math.inf, -math.inf, True, False, "4"],
)
def test_pr39c_chunkers_reject_non_int_and_bool_chunk_size(
    bad_size: typing.Any,
) -> None:
    with pytest.raises(TypeError, match="chunk_size"):
        ByteChunker(chunk_size=bad_size)
    with pytest.raises(TypeError, match="chunk_size"):
        TextChunker(chunk_size=bad_size)


@pytest.mark.parametrize("bad_size", [0, -1, -100])
def test_pr39c_chunkers_reject_non_positive_int_chunk_size(bad_size: int) -> None:
    with pytest.raises(ValueError, match="positive integer"):
        ByteChunker(chunk_size=bad_size)
    with pytest.raises(ValueError, match="positive integer"):
        TextChunker(chunk_size=bad_size)


@pytest.mark.parametrize(
    "bad_size",
    [1.5, float("nan"), math.inf, -math.inf, True, False, "4"],
)
def test_pr39c_sync_response_iterators_validate_before_consuming_stream(
    bad_size: typing.Any,
) -> None:
    # 1. Buffered Response raises TypeError across iter_bytes & iter_text
    buffered = httpx.Response(200, content=b"hello world")
    with pytest.raises(TypeError, match="chunk_size"):
        list(buffered.iter_bytes(chunk_size=bad_size))
    with pytest.raises(TypeError, match="chunk_size"):
        list(buffered.iter_text(chunk_size=bad_size))

    # 2. Streaming Response rejects bad_size across iter_raw / iter_bytes / iter_text
    #    WITHOUT consuming or closing the underlying stream!
    stream = _LiveSyncStream([b"hello ", b"world"])
    resp = httpx.Response(200, stream=stream)
    for method in (resp.iter_raw, resp.iter_bytes, resp.iter_text):
        with pytest.raises(TypeError, match="chunk_size"):
            list(method(chunk_size=bad_size))
        assert resp.is_stream_consumed is False
        assert resp.is_closed is False
        assert stream.iterated is False
        assert stream.closed is False

    # Subsequent valid read still receives the intact payload
    assert resp.read() == b"hello world"
    assert stream.iterated is True
    assert stream.closed is True


@pytest.mark.anyio
@pytest.mark.parametrize(
    "bad_size",
    [1.5, float("nan"), math.inf, -math.inf, True, False, "4"],
)
async def test_pr39c_async_response_iterators_validate_before_consuming_stream(
    bad_size: typing.Any,
) -> None:
    # 1. Buffered Response raises TypeError across aiter_bytes & aiter_text
    buffered = httpx.Response(200, content=b"hello world")
    with pytest.raises(TypeError, match="chunk_size"):
        [c async for c in buffered.aiter_bytes(chunk_size=bad_size)]
    with pytest.raises(TypeError, match="chunk_size"):
        [c async for c in buffered.aiter_text(chunk_size=bad_size)]

    # 2. Streaming Response rejects bad_size across aiter_raw/aiter_bytes/aiter_text
    #    WITHOUT consuming or closing the underlying stream!
    stream = _LiveAsyncStream([b"hello ", b"world"])
    resp = httpx.Response(200, stream=stream)
    for method in (resp.aiter_raw, resp.aiter_bytes, resp.aiter_text):
        with pytest.raises(TypeError, match="chunk_size"):
            [c async for c in method(chunk_size=bad_size)]
        assert resp.is_stream_consumed is False
        assert resp.is_closed is False
        assert stream.iterated is False
        assert stream.closed is False

    # Subsequent valid aread still receives the intact payload
    assert await resp.aread() == b"hello world"
    assert stream.iterated is True
    assert stream.closed is True


@pytest.mark.anyio
async def test_pr39c_valid_int_and_none_chunk_size_still_work() -> None:
    r_sync = httpx.Response(200, stream=_LiveSyncStream([b"abcdef"]))
    assert list(r_sync.iter_bytes(chunk_size=2)) == [b"ab", b"cd", b"ef"]

    r_async = httpx.Response(200, stream=_LiveAsyncStream([b"abcdef"]))
    assert [c async for c in r_async.aiter_text(chunk_size=3)] == ["abc", "def"]
