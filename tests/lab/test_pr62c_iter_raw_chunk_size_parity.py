from __future__ import annotations

import typing

import pytest

import httpx


class _SyncOnlyStream(httpx.SyncByteStream):
    def __iter__(self) -> typing.Iterator[bytes]:
        yield b"abc"  # pragma: no cover


class _AsyncOnlyStream(httpx.AsyncByteStream):
    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        yield b"abc"  # pragma: no cover


@pytest.mark.parametrize(
    ("bad_chunk_size", "expected_exc"),
    [
        (-1, ValueError),
        (0, ValueError),
        (True, TypeError),
        (1.5, TypeError),
    ],
)
def test_pr62c_iter_raw_validates_chunk_size_before_stream_state_and_polarity(
    bad_chunk_size: typing.Any, expected_exc: type[Exception]
) -> None:
    # Buffered / already-consumed response (matches iter_bytes)
    buffered = httpx.Response(200, content=b"abc")
    with pytest.raises(expected_exc):
        list(buffered.iter_raw(chunk_size=bad_chunk_size))
    with pytest.raises(expected_exc):
        list(buffered.iter_bytes(chunk_size=bad_chunk_size))

    # Closed streaming response
    closed = httpx.Response(200, stream=httpx.ByteStream(b"abc"))
    closed.close()
    with pytest.raises(expected_exc):
        list(closed.iter_raw(chunk_size=bad_chunk_size))

    # Mismatched async-only stream
    mismatched = httpx.Response(200, stream=_AsyncOnlyStream())
    with pytest.raises(expected_exc):
        list(mismatched.iter_raw(chunk_size=bad_chunk_size))


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("bad_chunk_size", "expected_exc"),
    [
        (-1, ValueError),
        (0, ValueError),
        (True, TypeError),
        (1.5, TypeError),
    ],
)
async def test_pr62c_aiter_raw_validates_chunk_size_before_stream_state_and_polarity(
    bad_chunk_size: typing.Any, expected_exc: type[Exception]
) -> None:
    # Buffered / already-consumed response (matches aiter_bytes)
    buffered = httpx.Response(200, content=b"abc")
    with pytest.raises(expected_exc):
        [chunk async for chunk in buffered.aiter_raw(chunk_size=bad_chunk_size)]
    with pytest.raises(expected_exc):
        [chunk async for chunk in buffered.aiter_bytes(chunk_size=bad_chunk_size)]

    # Closed streaming response
    closed = httpx.Response(200, stream=httpx.ByteStream(b"abc"))
    await closed.aclose()
    with pytest.raises(expected_exc):
        [chunk async for chunk in closed.aiter_raw(chunk_size=bad_chunk_size)]

    # Mismatched sync-only stream
    mismatched = httpx.Response(200, stream=_SyncOnlyStream())
    with pytest.raises(expected_exc):
        [chunk async for chunk in mismatched.aiter_raw(chunk_size=bad_chunk_size)]
