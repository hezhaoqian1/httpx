from __future__ import annotations

import codecs
import gzip
import struct
import typing
import zlib

import pytest
import zstandard

import httpx
from httpx._decoders import DeflateDecoder, TextDecoder, ZStandardDecoder


async def _aiter_chunks(chunks: typing.Sequence[bytes]) -> typing.AsyncIterator[bytes]:
    for chunk in chunks:
        yield chunk


def _build_adler32_corrupt_zlib_payload() -> tuple[bytes, bytes]:
    """Craft a corrupt-Adler-32 zlib stream that falsely parses as raw deflate."""
    payload = bytearray(b"A" * 0xFEFE)
    rem_len = 65289 - 262 - 5
    payload[255] = 0x01
    payload[256:260] = struct.pack("<HH", rem_len, (~rem_len) & 0xFFFF)
    raw_plain = bytes(payload)
    corrupt = bytearray(zlib.compress(raw_plain, level=0))
    corrupt[-1] ^= 0xFF
    return raw_plain, bytes(corrupt)


# ---------------------------------------------------------------------------
# D1: ZStandardDecoder multi-frame & skippable-frame chunk-boundary integrity
# ---------------------------------------------------------------------------


def test_pr15a_d1_sync_zstd_multiframe_and_skippable_chunk_boundaries() -> None:
    f1 = zstandard.compress(b"frame-1 ")
    f2 = zstandard.compress(b"frame-2")
    skippable = struct.pack("<II", 0x184D2A50, 4) + b"META"

    # Exact frame-boundary chunking (Sync read & iter_bytes)
    resp = httpx.Response(
        200,
        headers={"Content-Encoding": "zstd"},
        content=iter([f1, f2]),
    )
    assert resp.read() == b"frame-1 frame-2"

    # Skippable frame split on boundaries + 1-byte streaming
    resp_skip = httpx.Response(
        200,
        headers={"Content-Encoding": "zstd"},
        content=iter([f1, skippable, f2]),
    )
    assert b"".join(resp_skip.iter_bytes()) == b"frame-1 frame-2"

    wire_1b = f1 + skippable + f2
    resp_1b = httpx.Response(
        200,
        headers={"Content-Encoding": "zstd"},
        content=(bytes([b]) for b in wire_1b),
    )
    assert resp_1b.read() == b"frame-1 frame-2"

    # MultiDecoder ("zstd, gzip") 1-byte streaming across zstd frame boundaries
    nested_wire = gzip.compress(f1 + f2)
    resp_multi = httpx.Response(
        200,
        headers={"Content-Encoding": "zstd, gzip"},
        content=(bytes([b]) for b in nested_wire),
    )
    assert resp_multi.read() == b"frame-1 frame-2"

    # Trailing garbage and truncated second frame must still raise DecodingError
    zd_bad = ZStandardDecoder()
    assert zd_bad.decode(f1) == b"frame-1 "
    with pytest.raises(httpx.DecodingError):
        zd_bad.decode(b"GARBAGE")

    zd_trunc = ZStandardDecoder()
    assert zd_trunc.decode(f1) == b"frame-1 "
    zd_trunc.decode(f2[:4])
    with pytest.raises(httpx.DecodingError):
        zd_trunc.flush()


@pytest.mark.anyio
async def test_pr15a_d1_async_zstd_multiframe_chunk_boundaries() -> None:
    f1 = zstandard.compress(b"async-1 ")
    f2 = zstandard.compress(b"async-2")
    skippable = struct.pack("<II", 0x184D2A50, 4) + b"META"

    resp = httpx.Response(
        200,
        headers={"Content-Encoding": "zstd"},
        content=_aiter_chunks([f1, skippable, f2]),
    )
    assert await resp.aread() == b"async-1 async-2"

    nested_wire = gzip.compress(f1 + f2)
    resp_multi = httpx.Response(
        200,
        headers={"Content-Encoding": "zstd, gzip"},
        content=_aiter_chunks([bytes([b]) for b in nested_wire]),
    )
    assert await resp_multi.aread() == b"async-1 async-2"


# ---------------------------------------------------------------------------
# D2 & D5: DeflateDecoder trailing data, Adler-32 bypass, raw-deflate fallback
#          buffer, and idempotent flush()
# ---------------------------------------------------------------------------


def test_pr15a_d2_d5_sync_deflate_trailing_adler32_fallback_and_flush() -> None:
    z = zlib.compress(b"hello deflate")
    raw_comp = zlib.compressobj(wbits=-zlib.MAX_WBITS)
    raw = raw_comp.compress(b"raw deflate") + raw_comp.flush()

    # D2(a): Same-chunk and next-chunk trailing garbage rejected for zlib & raw deflate
    for wire in (z + b"GARBAGE", z + z, raw + b"GARBAGE"):
        with pytest.raises(httpx.DecodingError):
            httpx.Response(
                200,
                headers={"Content-Encoding": "deflate"},
                content=wire,
            )

    for chunks in ([z, b"GARBAGE"], [raw, b"GARBAGE"]):
        r_trail = httpx.Response(
            200,
            headers={"Content-Encoding": "deflate"},
            content=iter(chunks),
        )
        with pytest.raises(httpx.DecodingError):
            r_trail.read()

    # Decode after flush must also reject unexpected trailing bytes
    dd_post_flush = DeflateDecoder()
    assert dd_post_flush.decode(z) + dd_post_flush.flush() == b"hello deflate"
    with pytest.raises(httpx.DecodingError):
        dd_post_flush.decode(b"x")

    # D2(b): Corrupt Adler-32 rejected identically in 1-chunk and 2-chunk streaming
    _, corrupt_z = _build_adler32_corrupt_zlib_payload()
    with pytest.raises(httpx.DecodingError):
        httpx.Response(
            200,
            headers={"Content-Encoding": "deflate"},
            content=corrupt_z,
        )
    r_corrupt_2c = httpx.Response(
        200,
        headers={"Content-Encoding": "deflate"},
        content=iter([corrupt_z[:2], corrupt_z[2:]]),
    )
    with pytest.raises(httpx.DecodingError):
        r_corrupt_2c.read()

    # D5(a): Valid RFC 1951 raw-deflate stored block starting with 0x08 0x1d
    lookalike_raw = (
        bytes([0x08, 0x1D, 0x00, 0xE2, 0xFF]) + b"A" * 29 + bytes([0x03, 0x00])
    )
    for split_chunks in (
        [lookalike_raw],
        [lookalike_raw[:2], lookalike_raw[2:]],
        [bytes([b]) for b in lookalike_raw],
    ):
        r_raw = httpx.Response(
            200,
            headers={"Content-Encoding": "deflate"},
            content=iter(split_chunks),
        )
        assert r_raw.read() == b"A" * 29

    # Valid multi-chunk zlib (including empty payload & large zero-output header chunks)
    # must NOT double-feed initial bytes
    for payload in (b"", b"hello deflate", b"Z" * 16384):
        z_wire = zlib.compress(payload)
        for split in (
            [z_wire[:1], z_wire[1:2], z_wire[2:]],
            [z_wire[:2], z_wire[2:]],
            [bytes([b]) for b in z_wire[:16]] + [z_wire[16:]],
        ):
            r_ok = httpx.Response(
                200,
                headers={"Content-Encoding": "deflate"},
                content=iter(split),
            )
            assert r_ok.read() == payload

    # Fallback buffer limit branch (> 64 bytes of zero-output zlib empty stored blocks)
    empty_blocks_zlib = (
        b"\x78\x9c"
        + b"\x00\x00\x00\xff\xff" * 15
        + b"\x01\x02\x00\xfd\xffok"
        + zlib.adler32(b"ok").to_bytes(4, "big")
    )
    dd_lim = DeflateDecoder()
    assert dd_lim.decode(empty_blocks_zlib[:70]) == b""
    assert dd_lim.first_attempt is False
    assert dd_lim._fallback_buffer == b""
    assert dd_lim.decode(empty_blocks_zlib[70:]) + dd_lim.flush() == b"ok"

    # D5(b): Repeated flush() is idempotent on complete/empty streams,
    # and keeps raising DecodingError on truncated streams
    dd_idemp = DeflateDecoder()
    assert dd_idemp.flush() == b""
    assert dd_idemp.decode(z) + dd_idemp.flush() == b"hello deflate"
    assert dd_idemp.flush() == b""

    dd_trunc = DeflateDecoder()
    assert dd_trunc.decode(b"\x78\x9c") == b""
    with pytest.raises(httpx.DecodingError):
        dd_trunc.flush()
    with pytest.raises(httpx.DecodingError):
        dd_trunc.flush()


@pytest.mark.anyio
async def test_pr15a_d2_d5_async_deflate_parity() -> None:
    z = zlib.compress(b"async deflate")
    _, corrupt_z = _build_adler32_corrupt_zlib_payload()
    lookalike_raw = (
        bytes([0x08, 0x1D, 0x00, 0xE2, 0xFF]) + b"A" * 29 + bytes([0x03, 0x00])
    )

    r_trail = httpx.Response(
        200,
        headers={"Content-Encoding": "deflate"},
        content=_aiter_chunks([z, b"GARBAGE"]),
    )
    with pytest.raises(httpx.DecodingError):
        await r_trail.aread()

    r_corrupt = httpx.Response(
        200,
        headers={"Content-Encoding": "deflate"},
        content=_aiter_chunks([corrupt_z]),
    )
    with pytest.raises(httpx.DecodingError):
        await r_corrupt.aread()

    r_lookalike = httpx.Response(
        200,
        headers={"Content-Encoding": "deflate"},
        content=_aiter_chunks([lookalike_raw[:2], lookalike_raw[2:]]),
    )
    assert await r_lookalike.aread() == b"A" * 29


# ---------------------------------------------------------------------------
# D4: TextDecoder BOM-less utf-16 / utf-32 fallback (Sync & Async parity)
# ---------------------------------------------------------------------------


def test_pr15a_d4_sync_text_decoder_bomless_utf16_utf32_and_non_utf_reraise() -> None:
    utf16_le = "hello utf16".encode("utf-16-le")
    utf32_le = "hello utf32".encode("utf-32-le")

    # 1-chunk .text
    assert (
        httpx.Response(
            200,
            headers={"Content-Type": "text/plain; charset=utf-16"},
            content=utf16_le,
        ).text
        == "hello utf16"
    )
    assert (
        httpx.Response(
            200,
            headers={"Content-Type": "text/plain; charset=utf-32"},
            content=utf32_le,
        ).text
        == "hello utf32"
    )

    # 1-byte streaming iter_text & iter_lines (verifies lossless getstate()[0] replay)
    r16 = httpx.Response(
        200,
        headers={"Content-Type": "text/plain; charset=utf-16"},
        content=(bytes([b]) for b in "a\nb".encode("utf-16-le")),
    )
    assert list(r16.iter_lines()) == ["a", "b"]

    r32 = httpx.Response(
        200,
        headers={"Content-Type": "text/plain; charset=utf-32"},
        content=(bytes([b]) for b in "x\ny".encode("utf-32-le")),
    )
    assert list(r32.iter_lines()) == ["x", "y"]

    # BOM-less UTF-16 truncated high-surrogate triggers fallback in flush()
    for surrogate_bytes in (b"\x3d\xd8", b"\x3d\xd8\x00"):
        assert (
            httpx.Response(
                200,
                headers={"Content-Type": "text/plain; charset=utf-16"},
                content=surrogate_bytes,
            ).text
            == "\ufffd"
        )
        r_sur = httpx.Response(
            200,
            headers={"Content-Type": "text/plain; charset=utf-16"},
            content=iter([surrogate_bytes]),
        )
        assert "".join(r_sur.iter_text()) == "\ufffd"

    # BOM-present UTF-16BE / UTF-32BE streams remain unaffected
    assert (
        httpx.Response(
            200,
            headers={"Content-Type": "text/plain; charset=utf-16"},
            content=codecs.BOM_UTF16_BE + "bom-be".encode("utf-16-be"),
        ).text
        == "bom-be"
    )
    assert (
        httpx.Response(
            200,
            headers={"Content-Type": "text/plain; charset=utf-32"},
            content=codecs.BOM_UTF32_BE + "bom-32".encode("utf-32-be"),
        ).text
        == "bom-32"
    )

    # Disallowed 'undefined' codec raises LookupError eagerly in __init__(),
    # and a non-utf-16/utf-32 decoder UnicodeError is NOT swallowed
    with pytest.raises(LookupError):
        TextDecoder("undefined")

    class _RaisingIncrementalDecoder(codecs.IncrementalDecoder):
        def decode(self, input: typing.Any, final: bool = False) -> str:
            raise UnicodeError("custom codec failure")

    td_custom = TextDecoder("latin-1")
    td_custom.decoder = _RaisingIncrementalDecoder()
    with pytest.raises(UnicodeError, match="custom codec failure"):
        td_custom.decode(b"abc")


@pytest.mark.anyio
async def test_pr15a_d4_async_text_decoder_bomless_utf16_utf32_parity() -> None:
    r16 = httpx.Response(
        200,
        headers={"Content-Type": "text/plain; charset=utf-16"},
        content=_aiter_chunks([bytes([b]) for b in "a\nb".encode("utf-16-le")]),
    )
    assert [line async for line in r16.aiter_lines()] == ["a", "b"]

    r32 = httpx.Response(
        200,
        headers={"Content-Type": "text/plain; charset=utf-32"},
        content=_aiter_chunks([bytes([b]) for b in "x\ny".encode("utf-32-le")]),
    )
    assert [line async for line in r32.aiter_lines()] == ["x", "y"]

    r_sur = httpx.Response(
        200,
        headers={"Content-Type": "text/plain; charset=utf-16"},
        content=_aiter_chunks([b"\x3d\xd8", b"\x00"]),
    )
    assert "".join([part async for part in r_sur.aiter_text()]) == "\ufffd"
