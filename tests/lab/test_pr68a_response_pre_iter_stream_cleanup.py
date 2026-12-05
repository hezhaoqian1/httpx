from __future__ import annotations

import typing

import pytest

import httpx


class _TrackSyncStream(httpx.SyncByteStream):
    def __init__(self) -> None:
        self.closed = 0

    def __iter__(self) -> typing.Iterator[bytes]:  # pragma: no cover
        yield b"hello"

    def close(self) -> None:
        self.closed += 1


class _TrackAsyncStream(httpx.AsyncByteStream):
    def __init__(self) -> None:
        self.closed = 0

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:  # pragma: no cover
        yield b"hello"

    async def aclose(self) -> None:
        self.closed += 1


class _OverrideIterRawResponse(httpx.Response):
    def iter_raw(
        self, chunk_size: int | None = None
    ) -> typing.Iterator[bytes]:  # pragma: no cover
        return super().iter_raw(chunk_size=chunk_size)

    def aiter_raw(
        self, chunk_size: int | None = None
    ) -> typing.AsyncIterator[bytes]:  # pragma: no cover
        return super().aiter_raw(chunk_size=chunk_size)


@pytest.mark.anyio
async def test_read_and_aread_close_stream_on_content_encoding_decode_error() -> None:
    bad_ce = httpx.Headers([(b"Content-Encoding", b"\xff")], encoding="utf-8")

    # Fast path (plain Response)
    ts = _TrackSyncStream()
    rs = httpx.Response(200, headers=bad_ce, stream=ts)
    with pytest.raises(UnicodeDecodeError):
        rs.read()
    assert rs.is_closed
    assert ts.closed == 1

    ta = _TrackAsyncStream()
    ra = httpx.Response(200, headers=bad_ce, stream=ta)
    with pytest.raises(UnicodeDecodeError):
        await ra.aread()
    assert ra.is_closed
    assert ta.closed == 1

    # Slow path (subclassed iter_raw / aiter_raw -> iter_bytes / aiter_bytes)
    ts2 = _TrackSyncStream()
    rs2 = _OverrideIterRawResponse(200, headers=bad_ce, stream=ts2)
    with pytest.raises(UnicodeDecodeError):
        rs2.read()
    assert rs2.is_closed
    assert ts2.closed == 1

    ta2 = _TrackAsyncStream()
    ra2 = _OverrideIterRawResponse(200, headers=bad_ce, stream=ta2)
    with pytest.raises(UnicodeDecodeError):
        await ra2.aread()
    assert ra2.is_closed
    assert ta2.closed == 1


@pytest.mark.anyio
async def test_bounded_read_closes_stream_on_content_length_error() -> None:
    bad_cl = httpx.Headers([(b"Content-Length", b"\xff")], encoding="utf-8")

    ts = _TrackSyncStream()
    rs = httpx.Response(200, headers=bad_cl, stream=ts)
    with pytest.raises(UnicodeDecodeError):
        rs._read_bounded(1024)
    assert rs.is_closed
    assert ts.closed == 1

    ta = _TrackAsyncStream()
    ra = httpx.Response(200, headers=bad_cl, stream=ta)
    with pytest.raises(UnicodeDecodeError):
        await ra._aread_bounded(1024)
    assert ra.is_closed
    assert ta.closed == 1

    # Normal under-limit and over-limit Content-Length paths remain intact.
    ok_sync = httpx.Response(
        200, headers={"Content-Length": "5"}, stream=httpx.ByteStream(b"hello")
    )
    ok_sync._read_bounded(1024)
    assert ok_sync.is_closed
    assert ok_sync.content == b"hello"

    big_ts = _TrackSyncStream()
    big_sync = httpx.Response(200, headers={"Content-Length": "9999"}, stream=big_ts)
    big_sync._read_bounded(16)
    assert big_sync.is_closed
    assert big_ts.closed == 1

    ok_async = httpx.Response(
        200, headers={"Content-Length": "5"}, stream=httpx.ByteStream(b"hello")
    )
    await ok_async._aread_bounded(1024)
    assert ok_async.is_closed
    assert ok_async.content == b"hello"

    big_ta = _TrackAsyncStream()
    big_async = httpx.Response(200, headers={"Content-Length": "9999"}, stream=big_ta)
    await big_async._aread_bounded(16)
    assert big_async.is_closed
    assert big_ta.closed == 1


@pytest.mark.anyio
async def test_iter_bytes_and_aiter_bytes_close_stream_on_decoder_setup_error() -> None:
    bad_ce = httpx.Headers([(b"Content-Encoding", b"\xff")], encoding="utf-8")

    ts = _TrackSyncStream()
    rs = httpx.Response(200, headers=bad_ce, stream=ts)
    with pytest.raises(UnicodeDecodeError):
        list(rs.iter_bytes())
    assert rs.is_closed
    assert ts.closed == 1

    # Already-closed response raises the same error without double-closing.
    with pytest.raises(UnicodeDecodeError):
        list(rs.iter_bytes())
    assert ts.closed == 1

    ta = _TrackAsyncStream()
    ra = httpx.Response(200, headers=bad_ce, stream=ta)
    with pytest.raises(UnicodeDecodeError):
        _ = [chunk async for chunk in ra.aiter_bytes()]
    assert ra.is_closed
    assert ta.closed == 1

    with pytest.raises(UnicodeDecodeError):
        _ = [chunk async for chunk in ra.aiter_bytes()]
    assert ta.closed == 1


@pytest.mark.anyio
async def test_iter_text_and_aiter_text_close_stream_on_encoding_setup_error() -> None:
    bad_ct = httpx.Headers(
        [(b"Content-Type", b"text/plain; charset=\xff")], encoding="utf-8"
    )

    ts = _TrackSyncStream()
    rs = httpx.Response(200, headers=bad_ct, stream=ts)
    with pytest.raises(UnicodeDecodeError):
        list(rs.iter_text())
    assert rs.is_closed
    assert ts.closed == 1

    # Already-closed response does not double-close.
    with pytest.raises(UnicodeDecodeError):
        list(rs.iter_text())
    assert ts.closed == 1

    ta = _TrackAsyncStream()
    ra = httpx.Response(200, headers=bad_ct, stream=ta)
    with pytest.raises(UnicodeDecodeError):
        _ = [chunk async for chunk in ra.aiter_text()]
    assert ra.is_closed
    assert ta.closed == 1

    with pytest.raises(UnicodeDecodeError):
        _ = [chunk async for chunk in ra.aiter_text()]
    assert ta.closed == 1

    # Disallowed/invalid codec in iter_text / aiter_text also closes stream cleanly.
    ts2 = _TrackSyncStream()
    rs2 = httpx.Response(200, stream=ts2, default_encoding="bz2_codec")
    with pytest.raises(LookupError):
        list(rs2.iter_text())
    assert rs2.is_closed
    assert ts2.closed == 1

    ta2 = _TrackAsyncStream()
    ra2 = httpx.Response(200, stream=ta2, default_encoding="bz2_codec")
    with pytest.raises(LookupError):
        _ = [chunk async for chunk in ra2.aiter_text()]
    assert ra2.is_closed
    assert ta2.closed == 1
