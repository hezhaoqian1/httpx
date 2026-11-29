from __future__ import annotations

import array
import typing

import pytest

import httpx
from httpx._decoders import ContentDecoder


class _MultiByteMVSyncStream(httpx.SyncByteStream):
    def __init__(self, arr: array.array[int]) -> None:
        self._arr = arr

    def __iter__(self) -> typing.Iterator[bytes]:
        mv = memoryview(self._arr)
        assert len(mv) == 2
        yield typing.cast(bytes, mv)
        self._arr[0] = 0
        self._arr[1] = 0


class _MultiByteMVAsyncStream(httpx.AsyncByteStream):
    def __init__(self, arr: array.array[int]) -> None:
        self._arr = arr

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        mv = memoryview(self._arr)
        assert len(mv) == 2
        yield typing.cast(bytes, mv)
        self._arr[0] = 0
        self._arr[1] = 0


class _MutableFlushDecoder(ContentDecoder):
    def __init__(self) -> None:
        self.decode_buf = bytearray(b"AAAA")
        self.flush_buf = bytearray(b"TAIL")

    def decode(self, data: bytes) -> bytes:
        self.decode_buf[:] = data
        return typing.cast(bytes, self.decode_buf)

    def flush(self) -> bytes:
        return typing.cast(bytes, self.flush_buf)


class _CustomDecoderResponse(httpx.Response):
    def __init__(
        self,
        decoder: ContentDecoder,
        stream: httpx.SyncByteStream | httpx.AsyncByteStream,
    ) -> None:
        self._custom_decoder = decoder
        super().__init__(200, stream=stream)

    def _get_content_decoder(self) -> ContentDecoder:
        return self._custom_decoder


class _TwoChunkSyncStream(httpx.SyncByteStream):
    def __iter__(self) -> typing.Iterator[bytes]:
        yield b"1111"
        yield b"2222"


class _TwoChunkAsyncStream(httpx.AsyncByteStream):
    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        yield b"1111"
        yield b"2222"


def test_pr39a_sync_multibyte_memoryview_byte_length_and_snapshot() -> None:
    expected = array.array("I", [0x41424344, 0x45464748]).tobytes()
    assert len(expected) == 8

    # 1. Response.read() (IdentityDecoder fast path)
    r_read = httpx.Response(
        200, stream=_MultiByteMVSyncStream(array.array("I", [0x41424344, 0x45464748]))
    )
    assert r_read.read() == expected
    assert r_read.num_bytes_downloaded == 8

    # 2. Response.iter_bytes(None) (IdentityDecoder fast path)
    r_iter = httpx.Response(
        200, stream=_MultiByteMVSyncStream(array.array("I", [0x41424344, 0x45464748]))
    )
    chunks = list(r_iter.iter_bytes())
    assert chunks == [expected]
    assert type(chunks[0]) is bytes
    assert r_iter.num_bytes_downloaded == 8

    # 3. Response.iter_raw(None) & iter_raw(chunk_size=4)
    r_raw = httpx.Response(
        200, stream=_MultiByteMVSyncStream(array.array("I", [0x41424344, 0x45464748]))
    )
    assert list(r_raw.iter_raw()) == [expected]
    assert r_raw.num_bytes_downloaded == 8

    r_raw_chunked = httpx.Response(
        200, stream=_MultiByteMVSyncStream(array.array("I", [0x41424344, 0x45464748]))
    )
    assert list(r_raw_chunked.iter_raw(chunk_size=4)) == [expected[:4], expected[4:]]
    assert r_raw_chunked.num_bytes_downloaded == 8


@pytest.mark.anyio
async def test_pr39a_async_multibyte_memoryview_byte_length_and_snapshot() -> None:
    expected = array.array("I", [0x41424344, 0x45464748]).tobytes()
    assert len(expected) == 8

    # 1. Response.aread()
    r_read = httpx.Response(
        200, stream=_MultiByteMVAsyncStream(array.array("I", [0x41424344, 0x45464748]))
    )
    assert await r_read.aread() == expected
    assert r_read.num_bytes_downloaded == 8

    # 2. Response.aiter_bytes(None)
    r_iter = httpx.Response(
        200, stream=_MultiByteMVAsyncStream(array.array("I", [0x41424344, 0x45464748]))
    )
    chunks = [c async for c in r_iter.aiter_bytes()]
    assert chunks == [expected]
    assert type(chunks[0]) is bytes
    assert r_iter.num_bytes_downloaded == 8

    # 3. Response.aiter_raw(None) & aiter_raw(chunk_size=4)
    r_raw = httpx.Response(
        200, stream=_MultiByteMVAsyncStream(array.array("I", [0x41424344, 0x45464748]))
    )
    assert [c async for c in r_raw.aiter_raw()] == [expected]
    assert r_raw.num_bytes_downloaded == 8

    r_raw_chunked = httpx.Response(
        200, stream=_MultiByteMVAsyncStream(array.array("I", [0x41424344, 0x45464748]))
    )
    assert [c async for c in r_raw_chunked.aiter_raw(chunk_size=4)] == [
        expected[:4],
        expected[4:],
    ]
    assert r_raw_chunked.num_bytes_downloaded == 8


def test_pr39a_sync_decoder_decode_and_flush_mutable_buffers_snapshotted() -> None:
    # 1. iter_bytes(chunk_size=None) snapshots both decoder.decode() and decoder.flush()
    dec1 = _MutableFlushDecoder()
    resp1 = _CustomDecoderResponse(dec1, _TwoChunkSyncStream())
    out1: list[bytes] = []
    for chunk in resp1.iter_bytes():
        out1.append(chunk)
    dec1.decode_buf[:] = b"XXXX"
    dec1.flush_buf[:] = b"YYYY"
    assert out1 == [b"1111", b"2222", b"TAIL"]
    assert all(type(c) is bytes for c in out1)

    # 2. Subclass read() via iter_bytes() with multi-byte memoryview + mutable flush
    dec3 = _MutableFlushDecoder()
    r_mv_dec = _CustomDecoderResponse(
        dec3,
        _MultiByteMVSyncStream(array.array("I", [0x41424344, 0x45464748])),
    )
    body_sub = r_mv_dec.read()
    dec3.decode_buf[:] = b"ZZZZ"
    dec3.flush_buf[:] = b"WWWW"
    expected_mv = array.array("I", [0x41424344, 0x45464748]).tobytes()
    assert body_sub == expected_mv + b"TAIL"
    assert r_mv_dec.num_bytes_downloaded == 8

    # 3. Base-class read() non-identity fast path + multi-byte memoryview
    dec4 = _MutableFlushDecoder()
    r_fast = httpx.Response(
        200,
        headers={"Content-Encoding": "gzip"},
        stream=_MultiByteMVSyncStream(array.array("I", [0x41424344, 0x45464748])),
    )
    r_fast._decoder = dec4
    body_fast = r_fast.read()
    dec4.decode_buf[:] = b"ZZZZ"
    dec4.flush_buf[:] = b"WWWW"
    assert body_fast == expected_mv + b"TAIL"
    assert type(body_fast) is bytes
    assert r_fast.num_bytes_downloaded == 8

    # 4. Single-chunk flush-only response on base-class read() fast path
    class _EmptySyncStream(httpx.SyncByteStream):
        def __iter__(self) -> typing.Iterator[bytes]:
            yield b""

    dec5 = _MutableFlushDecoder()
    r_flush_only = httpx.Response(
        200, headers={"Content-Encoding": "gzip"}, stream=_EmptySyncStream()
    )
    r_flush_only._decoder = dec5
    body_flush_only = r_flush_only.read()
    dec5.flush_buf[:] = b"XXXX"
    assert body_flush_only == b"TAIL"
    assert type(body_flush_only) is bytes


@pytest.mark.anyio
async def test_pr39a_async_decoder_decode_and_flush_mutable_buffers_snapshotted() -> (
    None
):
    # 1. aiter_bytes(chunk_size=None) snapshots decoder.decode() and decoder.flush()
    dec1 = _MutableFlushDecoder()
    resp1 = _CustomDecoderResponse(dec1, _TwoChunkAsyncStream())
    out1 = [chunk async for chunk in resp1.aiter_bytes()]
    dec1.decode_buf[:] = b"XXXX"
    dec1.flush_buf[:] = b"YYYY"
    assert out1 == [b"1111", b"2222", b"TAIL"]
    assert all(type(c) is bytes for c in out1)

    # 2. Base-class aread() non-identity fast path + multi-byte memoryview
    expected_mv = array.array("I", [0x41424344, 0x45464748]).tobytes()
    dec2 = _MutableFlushDecoder()
    r_fast = httpx.Response(
        200,
        headers={"Content-Encoding": "gzip"},
        stream=_MultiByteMVAsyncStream(array.array("I", [0x41424344, 0x45464748])),
    )
    r_fast._decoder = dec2
    body_fast = await r_fast.aread()
    dec2.decode_buf[:] = b"ZZZZ"
    dec2.flush_buf[:] = b"WWWW"
    assert body_fast == expected_mv + b"TAIL"
    assert type(body_fast) is bytes
    assert r_fast.num_bytes_downloaded == 8

    # 3. Single-chunk flush-only response on base-class aread() fast path
    class _EmptyAsyncStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> typing.AsyncIterator[bytes]:
            yield b""

    dec3 = _MutableFlushDecoder()
    r_flush_only = httpx.Response(
        200, headers={"Content-Encoding": "gzip"}, stream=_EmptyAsyncStream()
    )
    r_flush_only._decoder = dec3
    body_flush_only = await r_flush_only.aread()
    dec3.flush_buf[:] = b"XXXX"
    assert body_flush_only == b"TAIL"
    assert type(body_flush_only) is bytes


class _InvalidOutputDecoder(ContentDecoder):
    def __init__(self, decode_out: typing.Any, flush_out: typing.Any) -> None:
        self._decode_out = decode_out
        self._flush_out = flush_out

    def decode(self, data: bytes) -> bytes:
        return typing.cast(bytes, self._decode_out)

    def flush(self) -> bytes:
        return typing.cast(bytes, self._flush_out)


def test_pr39a_sync_chunked_iter_bytes_and_invalid_decoder_outputs() -> None:
    # 1. iter_bytes(chunk_size=4) snapshots both decode() and flush() mutable buffers
    dec = _MutableFlushDecoder()
    resp = _CustomDecoderResponse(dec, _TwoChunkSyncStream())
    out = list(resp.iter_bytes(chunk_size=4))
    dec.decode_buf[:] = b"XXXX"
    dec.flush_buf[:] = b"YYYY"
    assert out == [b"1111", b"2222", b"TAIL"]
    assert all(type(c) is bytes for c in out)

    # 2. Non-bytes (int 5, falsy 0 / "") decoder outputs raise TypeError across
    #    chunk_size=None, chunk_size=4, and read() fast path (decode and flush).
    for bad in (5, 0, ""):
        for cs in (None, 4):
            r_dec = _CustomDecoderResponse(
                _InvalidOutputDecoder(bad, b""), _TwoChunkSyncStream()
            )
            with pytest.raises(TypeError):
                list(r_dec.iter_bytes(chunk_size=cs))

            r_flush = _CustomDecoderResponse(
                _InvalidOutputDecoder(b"ok", bad), _TwoChunkSyncStream()
            )
            with pytest.raises(TypeError):
                list(r_flush.iter_bytes(chunk_size=cs))

        r_read_dec = httpx.Response(
            200, headers={"Content-Encoding": "gzip"}, stream=_TwoChunkSyncStream()
        )
        r_read_dec._decoder = _InvalidOutputDecoder(bad, b"")
        with pytest.raises(TypeError):
            r_read_dec.read()

        r_read_flush = httpx.Response(
            200, headers={"Content-Encoding": "gzip"}, stream=_TwoChunkSyncStream()
        )
        r_read_flush._decoder = _InvalidOutputDecoder(b"ok", bad)
        with pytest.raises(TypeError):
            r_read_flush.read()


@pytest.mark.anyio
async def test_pr39a_async_chunked_aiter_bytes_and_invalid_decoder_outputs() -> None:
    # 1. aiter_bytes(chunk_size=4) snapshots both decode() and flush() mutable buffers
    dec = _MutableFlushDecoder()
    resp = _CustomDecoderResponse(dec, _TwoChunkAsyncStream())
    out = [c async for c in resp.aiter_bytes(chunk_size=4)]
    dec.decode_buf[:] = b"XXXX"
    dec.flush_buf[:] = b"YYYY"
    assert out == [b"1111", b"2222", b"TAIL"]
    assert all(type(c) is bytes for c in out)

    # 2. Non-bytes (int 5, falsy 0 / "") decoder outputs raise TypeError across
    #    chunk_size=None, chunk_size=4, and aread() fast path (decode and flush).
    for bad in (5, 0, ""):
        for cs in (None, 4):
            r_dec = _CustomDecoderResponse(
                _InvalidOutputDecoder(bad, b""), _TwoChunkAsyncStream()
            )
            with pytest.raises(TypeError):
                [c async for c in r_dec.aiter_bytes(chunk_size=cs)]

            r_flush = _CustomDecoderResponse(
                _InvalidOutputDecoder(b"ok", bad), _TwoChunkAsyncStream()
            )
            with pytest.raises(TypeError):
                [c async for c in r_flush.aiter_bytes(chunk_size=cs)]

        r_read_dec = httpx.Response(
            200, headers={"Content-Encoding": "gzip"}, stream=_TwoChunkAsyncStream()
        )
        r_read_dec._decoder = _InvalidOutputDecoder(bad, b"")
        with pytest.raises(TypeError):
            await r_read_dec.aread()

        r_read_flush = httpx.Response(
            200, headers={"Content-Encoding": "gzip"}, stream=_TwoChunkAsyncStream()
        )
        r_read_flush._decoder = _InvalidOutputDecoder(b"ok", bad)
        with pytest.raises(TypeError):
            await r_read_flush.aread()
