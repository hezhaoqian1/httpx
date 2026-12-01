from __future__ import annotations

import gzip
import random
import struct
import tracemalloc
import typing
import zlib

import brotli
import pytest
import zstandard

import httpx
from httpx._decoders import (
    BrotliDecoder,
    ByteChunker,
    ContentDecoder,
    DeflateDecoder,
    GZipDecoder,
    MultiDecoder,
    ZStandardDecoder,
)

# 16 MiB highly-compressible payload: wire size is only ~50 B - 16 KiB,
# exposing any unbounded single-shot decompression expansion in streaming APIs.
_PAYLOAD_16MIB = b"A" * (16 * 1024 * 1024)
_CHUNK_64K = 65_536
# Strict upper bound for streaming peak memory (before PR-48A this spikes to 32-48 MiB).
_MAX_STREAM_PEAK_BYTES = 2 * 1024 * 1024


async def _aiter_chunks(chunks: typing.Sequence[bytes]) -> typing.AsyncIterator[bytes]:
    for chunk in chunks:
        yield chunk


def _compress_for(encoding: str, raw: bytes) -> bytes:
    if encoding == "gzip":
        return gzip.compress(raw)
    if encoding == "deflate":
        return zlib.compress(raw)
    if encoding == "deflate_raw":
        comp = zlib.compressobj(wbits=-zlib.MAX_WBITS)
        return comp.compress(raw) + comp.flush()
    if encoding == "br":
        return bytes(brotli.compress(raw))
    if encoding == "zstd":
        return zstandard.ZstdCompressor(write_checksum=True).compress(raw)
    if encoding == "gzip, gzip":
        return gzip.compress(gzip.compress(raw))
    assert encoding == "zstd, gzip"
    return gzip.compress(zstandard.ZstdCompressor().compress(raw))


def _header_for(encoding: str) -> str:
    return "deflate" if encoding == "deflate_raw" else encoding


# ---------------------------------------------------------------------------
# 1. Bounded peak memory on streaming iter_bytes / aiter_bytes (early-break & full)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "encoding",
    ["gzip", "deflate", "deflate_raw", "br", "zstd", "gzip, gzip", "zstd, gzip"],
)
def test_pr48a_sync_streaming_decompression_memory_is_bounded(encoding: str) -> None:
    wire = _compress_for(encoding, _PAYLOAD_16MIB)
    header = _header_for(encoding)

    # (a) Early break after reading only the first 64 KiB must NOT expand all 16 MiB.
    tracemalloc.start()
    try:
        resp_early = httpx.Response(
            200,
            headers={"Content-Encoding": header},
            content=iter([wire]),
        )
        tracemalloc.reset_peak()
        it = resp_early.iter_bytes(chunk_size=_CHUNK_64K)
        first = next(it)
        _, peak_early = tracemalloc.get_traced_memory()
        resp_early.close()
    finally:
        tracemalloc.stop()

    assert first == b"A" * _CHUNK_64K
    assert peak_early < _MAX_STREAM_PEAK_BYTES, (
        f"{encoding} early-break peak {peak_early / 1048576:.2f} MiB exceeded 2 MiB"
    )

    # (b) Full streaming pass with chunk_size=64 KiB stays bounded throughout.
    tracemalloc.start()
    try:
        resp_full = httpx.Response(
            200,
            headers={"Content-Encoding": header},
            content=iter([wire]),
        )
        tracemalloc.reset_peak()
        total = 0
        for chunk in resp_full.iter_bytes(chunk_size=_CHUNK_64K):
            assert len(chunk) <= _CHUNK_64K
            total += len(chunk)
        _, peak_full = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert total == len(_PAYLOAD_16MIB)
    assert peak_full < _MAX_STREAM_PEAK_BYTES, (
        f"{encoding} full-stream peak {peak_full / 1048576:.2f} MiB exceeded 2 MiB"
    )

    # (c) Full streaming pass with chunk_size=None also stays bounded.
    tracemalloc.start()
    try:
        resp_none = httpx.Response(
            200,
            headers={"Content-Encoding": header},
            content=iter([wire]),
        )
        tracemalloc.reset_peak()
        total_none = 0
        for chunk in resp_none.iter_bytes():
            total_none += len(chunk)
        _, peak_none = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert total_none == len(_PAYLOAD_16MIB)
    assert peak_none < _MAX_STREAM_PEAK_BYTES, (
        f"{encoding} chunk_size=None peak {peak_none / 1048576:.2f} MiB exceeded 2 MiB"
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "encoding",
    ["gzip", "deflate", "deflate_raw", "br", "zstd", "gzip, gzip", "zstd, gzip"],
)
async def test_pr48a_async_streaming_decompression_memory_is_bounded(
    encoding: str,
) -> None:
    wire = _compress_for(encoding, _PAYLOAD_16MIB)
    header = _header_for(encoding)

    # (a) Early break after first 64 KiB
    tracemalloc.start()
    try:
        resp_early = httpx.Response(
            200,
            headers={"Content-Encoding": header},
            content=_aiter_chunks([wire]),
        )
        tracemalloc.reset_peak()
        ait = resp_early.aiter_bytes(chunk_size=_CHUNK_64K)
        first = await anext(ait)
        _, peak_early = tracemalloc.get_traced_memory()
        await resp_early.aclose()
    finally:
        tracemalloc.stop()

    assert first == b"A" * _CHUNK_64K
    assert peak_early < _MAX_STREAM_PEAK_BYTES, (
        f"async {encoding} early-break peak "
        f"{peak_early / 1048576:.2f} MiB exceeded 2 MiB"
    )

    # (b) Full streaming pass with chunk_size=64 KiB and chunk_size=None
    for csize in (_CHUNK_64K, None):
        tracemalloc.start()
        try:
            resp = httpx.Response(
                200,
                headers={"Content-Encoding": header},
                content=_aiter_chunks([wire]),
            )
            tracemalloc.reset_peak()
            total = 0
            async for chunk in resp.aiter_bytes(chunk_size=csize):
                total += len(chunk)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        assert total == len(_PAYLOAD_16MIB)
        assert peak < _MAX_STREAM_PEAK_BYTES, (
            f"async {encoding} (chunk_size={csize}) peak {peak / 1048576:.2f} MiB"
        )


# ---------------------------------------------------------------------------
# 2. Integrity & edge contracts for all streaming decoders
# ---------------------------------------------------------------------------


def test_pr48a_gzip_streaming_multimember_corrupt_and_truncated() -> None:
    part1 = gzip.compress(b"X" * (200_000))
    part2 = gzip.compress(b"Y" * (200_000))
    resp = httpx.Response(
        200,
        headers={"Content-Encoding": "gzip"},
        content=iter([part1 + part2]),
    )
    assert b"".join(resp.iter_bytes(chunk_size=16_384)) == (
        b"X" * 200_000 + b"Y" * 200_000
    )

    # Corrupt second member raises DecodingError during streaming
    bad_resp = httpx.Response(
        200,
        headers={"Content-Encoding": "gzip"},
        content=iter([part1 + b"\x1f\x8b\x08corrupt"]),
    )
    with pytest.raises(httpx.DecodingError):
        list(bad_resp.iter_bytes(chunk_size=16_384))

    # Truncated gzip raises DecodingError on flush
    trunc_resp = httpx.Response(
        200,
        headers={"Content-Encoding": "gzip"},
        content=iter([part1[:-4]]),
    )
    with pytest.raises(httpx.DecodingError):
        list(trunc_resp.iter_bytes(chunk_size=16_384))

    # Empty chunk inside stream is a no-op
    gz = GZipDecoder()
    assert list(gz._iter_decode(b"", 65_536)) == []
    assert list(gz._iter_flush(65_536)) == []


def test_pr48a_deflate_streaming_fallback_trailing_and_corrupt_adler() -> None:
    # 1-byte split raw-deflate fallback streaming
    comp_raw = zlib.compressobj(wbits=-zlib.MAX_WBITS)
    raw_wire = comp_raw.compress(b"Z" * 150_000) + comp_raw.flush()
    resp_raw = httpx.Response(
        200,
        headers={"Content-Encoding": "deflate"},
        content=iter([raw_wire[:1], raw_wire[1:]]),
    )
    assert b"".join(resp_raw.iter_bytes(chunk_size=32_768)) == b"Z" * 150_000

    # Trailing garbage after large zlib stream (detected mid-unconsumed_tail loop!)
    zlib_wire = zlib.compress(b"Q" * 200_000)
    resp_trail = httpx.Response(
        200,
        headers={"Content-Encoding": "deflate"},
        content=iter([zlib_wire + b"TRAIL"]),
    )
    with pytest.raises(httpx.DecodingError):
        list(resp_trail.iter_bytes(chunk_size=16_384))

    # Corrupt Adler-32 checksum at end of large zlib stream (caught in unconsumed_tail)
    corrupt_zlib = zlib_wire[:-1] + bytes([zlib_wire[-1] ^ 0xFF])
    resp_corrupt = httpx.Response(
        200,
        headers={"Content-Encoding": "deflate"},
        content=iter([corrupt_zlib]),
    )
    with pytest.raises(httpx.DecodingError):
        list(resp_corrupt.iter_bytes(chunk_size=16_384))

    # Immediate trailing garbage on tiny stream + post-flush / post-eof guard
    small_zlib = zlib.compress(b"hi")
    resp_small_trail = httpx.Response(
        200,
        headers={"Content-Encoding": "deflate"},
        content=iter([small_zlib + b"X"]),
    )
    with pytest.raises(httpx.DecodingError):
        list(resp_small_trail.iter_bytes())

    dd = DeflateDecoder()
    assert list(dd._iter_decode(b"", 65_536)) == []
    assert b"".join(dd._iter_decode(small_zlib, 65_536)) == b"hi"
    with pytest.raises(httpx.DecodingError):
        list(dd._iter_decode(b"extra", 65_536))
    assert list(dd._iter_flush(65_536)) == []

    # Fallback buffer accumulation across tiny non-output header chunks
    dd_fb = DeflateDecoder()
    assert list(dd_fb._iter_decode(b"\x78", 65_536)) == []
    assert list(dd_fb._iter_decode(b"\x9c", 65_536)) == []
    assert b"".join(dd_fb._iter_decode(small_zlib[2:], 65_536)) == b"hi"
    assert list(dd_fb._iter_flush(65_536)) == []

    # Exact multiple of max_length followed by a partial stored-block header
    c_zero_tail = zlib.compressobj(level=0)
    zt_p1 = c_zero_tail.compress(b"E" * 100) + c_zero_tail.flush(zlib.Z_SYNC_FLUSH)
    zt_p2 = c_zero_tail.compress(b"FGHI") + c_zero_tail.flush(zlib.Z_FINISH)
    dd_exact = DeflateDecoder()
    assert b"".join(dd_exact._iter_decode(zt_p1 + zt_p2[:3], 50)) == b"E" * 100
    assert b"".join(dd_exact._iter_decode(zt_p2[3:], 50)) == b"FGHI"
    assert list(dd_exact._iter_flush(50)) == []

    # Non-first-attempt zlib error
    dd_bad_after = DeflateDecoder()
    c_stream = zlib.compressobj()
    chunk1 = c_stream.compress(b"hello world " * 50) + c_stream.flush(zlib.Z_SYNC_FLUSH)
    assert b"".join(dd_bad_after._iter_decode(chunk1, 65_536)) == b"hello world " * 50
    with pytest.raises(httpx.DecodingError):
        list(dd_bad_after._iter_decode(b"\xff\xff\xff\xff\xff", 65_536))


def test_pr48a_brotli_streaming_edges_and_fallback() -> None:
    br_wire = brotli.compress(b"B" * 200_000)
    resp = httpx.Response(
        200,
        headers={"Content-Encoding": "br"},
        content=iter([br_wire]),
    )
    assert b"".join(resp.iter_bytes(chunk_size=16_384)) == b"B" * 200_000

    # Trailing data after finished brotli stream
    bd = BrotliDecoder()
    assert list(bd._iter_decode(b"", 65_536)) == []
    assert b"".join(bd._iter_decode(br_wire, 65_536)) == b"B" * 200_000
    with pytest.raises(httpx.DecodingError):
        list(bd._iter_decode(b"trailing", 65_536))
    assert list(bd._iter_flush(65_536)) == []

    # Corrupt brotli raises DecodingError
    bd_bad = BrotliDecoder()
    with pytest.raises(httpx.DecodingError):
        list(bd_bad._iter_decode(b"\xff\xff\xff\xff", 65_536))

    # Truncated brotli raises DecodingError on flush
    bd_trunc = BrotliDecoder()
    list(bd_trunc._iter_decode(br_wire[:-2], 65_536))
    with pytest.raises(httpx.DecodingError):
        list(bd_trunc._iter_flush(65_536))

    # Empty chunk returned while can_accept_more_data() is False keeps draining cleanly
    class _StallingBrotli:
        def __init__(self) -> None:
            self._step = 0

        def process(self, data: bytes, output_buffer_limit: int = 0) -> bytes:
            self._step += 1
            if self._step == 1:
                return b""
            return b"done"

        def can_accept_more_data(self) -> bool:
            return self._step >= 2

        def is_finished(self) -> bool:
            return self._step >= 2

    bd_stall = BrotliDecoder()
    bd_stall.decompressor = _StallingBrotli()
    assert list(bd_stall._iter_decode(b"x", 65_536)) == [b"done"]

    # Fallback when decompressor lacks can_accept_more_data (e.g. brotlicffi / mock)
    class _CffiLike:
        def __init__(self) -> None:
            self._inner = brotli.Decompressor()

        def decompress(self, data: bytes) -> bytes:
            if data == b"empty":
                return b""
            return bytes(self._inner.process(data))

        def finish(self) -> bytes:
            return b"-tail"

    bd_cffi = BrotliDecoder()
    bd_cffi.decompressor = _CffiLike()
    bd_cffi._decompress = bd_cffi.decompressor.decompress
    assert list(bd_cffi._iter_decode(b"empty", 65_536)) == []
    assert b"".join(bd_cffi._iter_decode(brotli.compress(b"cffi-ok"), 65_536)) == (
        b"cffi-ok"
    )
    assert list(bd_cffi._iter_flush(65_536)) == [b"-tail"]


def test_pr48a_zstd_streaming_all_frame_types_and_truncations() -> None:
    c_ck = zstandard.ZstdCompressor(write_checksum=True)
    c_nock = zstandard.ZstdCompressor(write_checksum=False)
    c_nosz = zstandard.ZstdCompressor(write_content_size=False, write_checksum=True)

    f_ck = c_ck.compress(b"hello checksum " * 5000)
    f_nock = c_nock.compress(b"no checksum " * 5000)
    f_nosz = c_nosz.compress(b"no size " * 5000)
    f_empty = c_nock.compress(b"")
    f_empty_ck = c_ck.compress(b"")
    skip_nonempty = struct.pack("<II", 0x184D2A50, 4) + b"META"
    skip_empty = struct.pack("<II", 0x184D2A5F, 0)

    combined = (
        f_ck + skip_nonempty + f_nock + skip_empty + f_empty + f_empty_ck + f_nosz
    )
    expected = b"hello checksum " * 5000 + b"no checksum " * 5000 + b"no size " * 5000

    # Single-chunk streaming
    resp1 = httpx.Response(
        200,
        headers={"Content-Encoding": "zstd"},
        content=iter([combined]),
    )
    assert b"".join(resp1.iter_bytes(chunk_size=16_384)) == expected

    # Byte-by-byte streaming across every frame/header/block/checksum boundary
    small_combined = (
        c_ck.compress(b"abc")
        + skip_nonempty
        + skip_empty
        + c_nock.compress(b"")
        + c_ck.compress(b"")
        + c_nosz.compress(b"def")
    )
    resp_1b = httpx.Response(
        200,
        headers={"Content-Encoding": "zstd"},
        content=(bytes([b]) for b in small_combined),
    )
    assert b"".join(resp_1b.iter_bytes(chunk_size=2)) == b"abcdef"

    # Every single truncation cut point on a checksummed frame raises DecodingError
    sample = c_ck.compress(b"truncate-me" * 20)
    for cut in range(1, len(sample)):
        zd = ZStandardDecoder()
        list(zd._iter_decode(sample[:cut], 65_536))
        with pytest.raises(httpx.DecodingError):
            list(zd._iter_flush(65_536))

    # Truncated skippable header & skippable payload raise DecodingError
    for bad_skip in (skip_nonempty[:2], skip_nonempty[:6], skip_nonempty[:-1]):
        zd_sk = ZStandardDecoder()
        list(zd_sk._iter_decode(bad_skip, 65_536))
        with pytest.raises(httpx.DecodingError):
            list(zd_sk._iter_flush(65_536))

    # Corrupt checksum raises DecodingError
    bad_ck = f_ck[:-1] + bytes([f_ck[-1] ^ 0x01])
    zd_ck = ZStandardDecoder()
    with pytest.raises(httpx.DecodingError):
        list(zd_ck._iter_decode(bad_ck, 65_536))

    # Reserved block type (3) / invalid magic raises DecodingError
    bad_blk = bytearray(c_nock.compress(b"abcd"))
    # Set block_type bits (bits 1..2) of block header to 3
    hdr_sz = zstandard.frame_header_size(bytes(bad_blk))
    bad_blk[hdr_sz] |= 0x06
    zd_blk = ZStandardDecoder()
    with pytest.raises(httpx.DecodingError):
        list(zd_blk._iter_decode(bytes(bad_blk), 65_536))

    # Reserved FHD bit (bit 3) raises DecodingError
    bad_fhd = bytearray(c_nock.compress(b"abcd"))
    bad_fhd[4] |= 0x08
    zd_fhd = ZStandardDecoder()
    with pytest.raises(httpx.DecodingError):
        list(zd_fhd._iter_decode(bytes(bad_fhd), 65_536))

    # Empty, idempotent flush, post-flush decode guard
    zd_empty = ZStandardDecoder()
    assert list(zd_empty._iter_decode(b"", 65_536)) == []
    assert list(zd_empty._iter_flush(65_536)) == []

    zd_post = ZStandardDecoder()
    assert b"".join(zd_post._iter_decode(f_empty, 65_536)) == b""
    assert list(zd_post._iter_flush(65_536)) == []
    assert list(zd_post._iter_flush(65_536)) == []  # idempotent
    with pytest.raises(httpx.DecodingError):
        list(zd_post._iter_decode(f_empty, 65_536))

    # Non-empty flush on single-block stream + direct decode()/flush() parity
    zd_dir = ZStandardDecoder()
    assert zd_dir.decode(b"") == b""
    assert zd_dir.decode(f_ck) == b"hello checksum " * 5000
    assert zd_dir.flush() == b""

    # Large incompressible zstd chunk (> 64 KiB) exercises _ZstdInputBuffer slicing
    incompressible = random.Random(42).randbytes(80_000)
    big_zstd = c_ck.compress(incompressible)
    assert len(big_zstd) > 65_536
    zd_big = ZStandardDecoder()
    assert b"".join(zd_big._iter_decode(big_zstd, 65_536)) == incompressible
    assert zd_big.flush() == b""

    # Multi-byte frame header split (4-byte FCS) + subsequent feed after invalid state
    hdr_split = c_ck.compress(b"H" * 70_000)
    zd_hdr = ZStandardDecoder()
    # Feed 1 byte at a time across the header, then rest
    for idx in range(12):
        list(zd_hdr._iter_decode(hdr_split[idx : idx + 1], 65_536))
    assert b"".join(zd_hdr._iter_decode(hdr_split[12:], 65_536)) == b"H" * 70_000
    assert zd_hdr.flush() == b""

    zd_inv = ZStandardDecoder()
    zd_inv._tracker.feed(b"BAD!")
    zd_inv._tracker.feed(b"MORE")
    assert not zd_inv._tracker.at_frame_boundary


@pytest.mark.anyio
async def test_pr48a_multidecoder_and_custom_subclass_compatibility() -> None:
    # Empty MultiDecoder
    empty_md = MultiDecoder([])
    assert list(empty_md._iter_decode(b"abc", 65_536)) == [b"abc"]
    assert list(empty_md._iter_decode(b"", 65_536)) == []
    assert list(empty_md._iter_flush(65_536)) == []

    # Custom ContentDecoder and GZipDecoder subclass inside MultiDecoder & Response
    calls: list[str] = []

    class _CustomFlushDecoder(ContentDecoder):
        def decode(self, data: bytes) -> bytes:
            calls.append("custom_decode")
            return data.upper()

        def flush(self) -> bytes:
            calls.append("custom_flush")
            return b"!"

    class _BufferUntilFlushDecoder(ContentDecoder):
        def __init__(self) -> None:
            self._buf = bytearray()

        def decode(self, data: bytes) -> bytes:
            self._buf.extend(data)
            return b""

        def flush(self) -> bytes:
            return bytes(self._buf)

    class _EmptyViewDecoder(ContentDecoder):
        def decode(self, data: bytes) -> bytes:
            return typing.cast(bytes, memoryview(b""))

        def flush(self) -> bytes:
            return typing.cast(bytes, memoryview(b""))

    class _GZipSub(GZipDecoder):
        def decode(self, data: bytes) -> bytes:
            calls.append("gzip_sub_decode")
            return super().decode(data)

    md = MultiDecoder([_CustomFlushDecoder(), _GZipSub()])
    wire = gzip.compress(b"hello")
    out = b"".join(md._iter_decode(wire, 65_536)) + b"".join(md._iter_flush(65_536))
    assert out == b"HELLO!"
    assert "gzip_sub_decode" in calls
    assert "custom_decode" in calls
    assert "custom_flush" in calls

    # Outer buffered decoder flushes into inner GZipDecoder AND inner custom decoder
    md_buf_gz = MultiDecoder([GZipDecoder(), _BufferUntilFlushDecoder()])
    assert list(md_buf_gz._iter_decode(wire, 65_536)) == []
    assert b"".join(md_buf_gz._iter_flush(65_536)) == b"hello"

    md_buf_custom = MultiDecoder([_CustomFlushDecoder(), _BufferUntilFlushDecoder()])
    assert list(md_buf_custom._iter_decode(b"hi", 65_536)) == []
    assert b"".join(md_buf_custom._iter_flush(65_536)) == b"HI!"

    md_buf_empty = MultiDecoder(
        [_BufferUntilFlushDecoder(), _BufferUntilFlushDecoder()]
    )
    assert list(md_buf_empty._iter_decode(b"hi", 65_536)) == []
    assert b"".join(md_buf_empty._iter_flush(65_536)) == b"hi"

    # Response with streaming MultiDecoder that yields on _iter_flush & empty memoryview
    class _StreamingFlushResp(httpx.Response):
        def __init__(self, dec: ContentDecoder, content: typing.Any) -> None:
            self._dec = dec
            super().__init__(200, content=content)

        def _get_content_decoder(self) -> ContentDecoder:
            return self._dec

    for csize in (None, 2):
        r_sync = _StreamingFlushResp(
            MultiDecoder([_CustomFlushDecoder(), GZipDecoder()]),
            iter([wire]),
        )
        assert b"".join(r_sync.iter_bytes(chunk_size=csize)) == b"HELLO!"

        r_async = _StreamingFlushResp(
            MultiDecoder([_CustomFlushDecoder(), GZipDecoder()]),
            _aiter_chunks([wire]),
        )
        got = [ch async for ch in r_async.aiter_bytes(chunk_size=csize)]
        assert b"".join(got) == b"HELLO!"

    # Empty memoryview inside streaming MultiDecoder (falsy after _snapshot_bytes)
    r_mv_s = _StreamingFlushResp(MultiDecoder([_EmptyViewDecoder()]), iter([b"x"]))
    assert list(r_mv_s.iter_bytes()) == []
    r_mv_a = _StreamingFlushResp(
        MultiDecoder([_EmptyViewDecoder()]), _aiter_chunks([b"x"])
    )
    assert [ch async for ch in r_mv_a.aiter_bytes()] == []

    # Non-streaming custom decoder returning b"" from decode() on Sync & Async
    r_buf_s = _StreamingFlushResp(_BufferUntilFlushDecoder(), iter([b"ok"]))
    assert list(r_buf_s.iter_bytes()) == [b"ok"]
    r_buf_a = _StreamingFlushResp(_BufferUntilFlushDecoder(), _aiter_chunks([b"ok"]))
    assert [ch async for ch in r_buf_a.aiter_bytes()] == [b"ok"]

    # Custom subclass returned by Response._get_content_decoder still calls .decode()
    sub_calls = 0

    class _TrackedGZip(GZipDecoder):
        def decode(self, data: bytes) -> bytes:
            nonlocal sub_calls
            sub_calls += 1
            return super().decode(data)

    r = _StreamingFlushResp(_TrackedGZip(), iter([gzip.compress(b"subclass-ok")]))
    assert b"".join(r.iter_bytes(chunk_size=4)) == b"subclass-ok"
    assert sub_calls >= 1


def test_pr48a_byte_chunker_iter_decode_contracts() -> None:
    # chunk_size=None
    bc_none = ByteChunker(chunk_size=None)
    assert list(bc_none._iter_decode(b"")) == []
    assert list(bc_none._iter_decode(typing.cast(bytes, bytearray(b"abc")))) == [b"abc"]
    assert bc_none.flush() == []

    # Fixed chunk_size: empty, <, ==, >, buffered <, ==, > exact, > remainder
    bc = ByteChunker(chunk_size=4)
    assert list(bc._iter_decode(b"")) == []
    assert list(bc._iter_decode(b"ab")) == []
    assert list(bc._iter_decode(b"c")) == []
    assert list(bc._iter_decode(b"d")) == [b"abcd"]
    assert list(bc._iter_decode(b"efgh")) == [b"efgh"]
    assert list(bc._iter_decode(b"ijklmnopqr")) == [b"ijkl", b"mnop"]
    assert list(bc._iter_decode(b"stuvwx")) == [b"qrst", b"uvwx"]
    assert list(bc._iter_decode(b"123")) == []
    assert list(bc._iter_decode(b"456789")) == [b"1234", b"5678"]
    assert bc.flush() == [b"9"]
    assert list(bc._iter_decode(b"abcdefgh")) == [b"abcd", b"efgh"]
    assert bc.flush() == []
