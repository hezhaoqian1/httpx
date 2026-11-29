from __future__ import annotations

import codecs
import random
import struct
import typing

import pytest
import zstandard

import httpx
from httpx._decoders import (
    ByteChunker,
    LineDecoder,
    TextChunker,
    TextDecoder,
    ZStandardDecoder,
)

# ---------------------------------------------------------------------------
# 1. ByteChunker: exact-size, accumulation, multi-emit, flush, immutable bytes
# ---------------------------------------------------------------------------


def test_pr27c_byte_chunker_all_paths_and_immutable_coercion() -> None:
    # (a) chunk_size=None passthrough + empty + immutable bytes coercion
    bc_none = ByteChunker(chunk_size=None)
    assert bc_none.decode(b"") == []
    assert bc_none.decode(b"abc") == [b"abc"]
    ba = bytearray(b"mut")
    out_ba = bc_none.decode(typing.cast(bytes, ba))
    ba[:] = b"XXX"
    assert out_ba == [b"mut"]
    assert type(out_ba[0]) is bytes
    mv = memoryview(b"view")
    out_mv = bc_none.decode(typing.cast(bytes, mv))
    assert out_mv == [b"view"]
    assert type(out_mv[0]) is bytes
    assert bc_none.flush() == []

    # (b) Empty buffer fast paths: <, ==, exact multiple, and with tail
    bc = ByteChunker(chunk_size=4)
    assert bc.decode(b"1234") == [b"1234"]
    assert bc.flush() == []
    assert bc.decode(b"12345678") == [b"1234", b"5678"]
    assert bc.flush() == []
    assert bc.decode(b"abcdefghij") == [b"abcd", b"efgh"]
    assert bc.flush() == [b"ij"]
    assert bc.flush() == []

    # (c) Buffered paths: < chunk_size, == chunk_size, < 2*chunk_size, >= 2*chunk_size
    bc_acc = ByteChunker(chunk_size=4)
    assert bc_acc.decode(b"a") == []
    assert bc_acc.decode(b"b") == []
    assert bc_acc.decode(b"cd") == [b"abcd"]  # total == chunk_size
    assert bc_acc.flush() == []

    assert bc_acc.decode(b"ab") == []
    assert bc_acc.decode(b"cde") == [b"abcd"]  # chunk_size < total < 2*chunk_size
    assert bc_acc.flush() == [b"e"]

    assert bc_acc.decode(b"a") == []
    assert bc_acc.decode(b"bcdefgh") == [b"abcd", b"efgh"]  # total == 2*chunk_size
    assert bc_acc.flush() == []

    assert bc_acc.decode(b"a") == []
    assert bc_acc.decode(b"bcdefghi") == [
        b"abcd",
        b"efgh",
    ]  # total > 2*chunk_size + tail
    assert bc_acc.flush() == [b"i"]

    # Multi-item buffer flush()
    assert bc_acc.decode(b"x") == []
    assert bc_acc.decode(b"y") == []
    assert bc_acc.flush() == [b"xy"]

    # Mutable bytearray input stays isolated across buffered emits & flush
    bc_mut = ByteChunker(chunk_size=4)
    src1 = bytearray(b"12")
    src2 = bytearray(b"345")
    assert bc_mut.decode(typing.cast(bytes, src1)) == []
    out = bc_mut.decode(typing.cast(bytes, src2))
    src1[:] = b"!!"
    src2[:] = b"???"
    assert out == [b"1234"]
    assert type(out[0]) is bytes
    flushed = bc_mut.flush()
    assert flushed == [b"5"]
    assert type(flushed[0]) is bytes

    # Invalid chunk_size rejected
    with pytest.raises(ValueError, match="positive integer"):
        ByteChunker(chunk_size=0)


# ---------------------------------------------------------------------------
# 2. TextChunker: exact-size, accumulation, multi-emit, Unicode code points
# ---------------------------------------------------------------------------


def test_pr27c_text_chunker_all_paths_and_unicode_boundaries() -> None:
    tc_none = TextChunker(chunk_size=None)
    assert tc_none.decode("") == []
    assert tc_none.decode("héllo") == ["héllo"]
    assert tc_none.flush() == []

    # Empty buffer fast paths: == chunk_size, exact multiple, with tail
    tc = TextChunker(chunk_size=4)
    assert tc.decode("") == []
    assert tc.decode("1234") == ["1234"]
    assert tc.flush() == []
    assert tc.decode("12345678") == ["1234", "5678"]
    assert tc.flush() == []
    assert tc.decode("日本語テスト") == ["日本語テ"]
    assert tc.flush() == ["スト"]
    assert tc.flush() == []

    # Buffered paths: < chunk_size, == chunk_size, < 2*chunk_size, >= 2*chunk_size
    tc_acc = TextChunker(chunk_size=4)
    assert tc_acc.decode("a") == []
    assert tc_acc.decode("b") == []
    assert tc_acc.decode("cd") == ["abcd"]  # total == chunk_size
    assert tc_acc.flush() == []

    assert tc_acc.decode("ab") == []
    assert tc_acc.decode("cde") == ["abcd"]  # chunk_size < total < 2*chunk_size
    assert tc_acc.flush() == ["e"]

    assert tc_acc.decode("a") == []
    assert tc_acc.decode("bcdefgh") == ["abcd", "efgh"]  # total == 2*chunk_size
    assert tc_acc.flush() == []

    assert tc_acc.decode("a") == []
    assert tc_acc.decode("bcdefghi") == ["abcd", "efgh"]  # total > 2*chunk_size + tail
    assert tc_acc.flush() == ["i"]

    # Multi-item buffer flush()
    assert tc_acc.decode("x") == []
    assert tc_acc.decode("y") == []
    assert tc_acc.flush() == ["xy"]

    with pytest.raises(ValueError, match="positive integer"):
        TextChunker(chunk_size=-1)


# ---------------------------------------------------------------------------
# 3. LineDecoder: all 10 Unicode line breaks, split \r\n, \r\r, empty, fuzz
# ---------------------------------------------------------------------------


def test_pr27c_line_decoder_unicode_split_crlf_and_fuzz_parity() -> None:
    # (a) Empty input with and without trailing_cr
    ld_empty = LineDecoder()
    assert ld_empty.decode("") == []
    assert ld_empty.flush() == []

    ld_cr_empty = LineDecoder()
    assert ld_cr_empty.decode("line1\r") == []
    assert ld_cr_empty.decode("") == []
    assert ld_cr_empty.decode("\nline2") == ["line1"]
    assert ld_cr_empty.flush() == ["line2"]

    # (b) Standalone "\r" chunk, consecutive "\r" + "\r", and "\r" + "\n"
    ld_cr = LineDecoder()
    assert ld_cr.decode("\r") == []
    assert ld_cr.decode("\n") == [""]
    assert ld_cr.flush() == []

    ld_crcr = LineDecoder()
    assert ld_crcr.decode("a\r") == []
    assert ld_crcr.decode("\r") == ["a"]
    assert ld_crcr.flush() == [""]

    ld_cr_other = LineDecoder()
    assert ld_cr_other.decode("a\r") == []
    assert ld_cr_other.decode("b\nc") == ["a", "b"]
    assert ld_cr_other.flush() == ["c"]

    # Multi-chunk buffered line without newlines before flush() & before newline
    ld_multi = LineDecoder()
    assert ld_multi.decode("p1") == []
    assert ld_multi.decode("p2") == []
    assert ld_multi.decode("p3\nend") == ["p1p2p3"]
    assert ld_multi.decode("-tail") == []
    assert ld_multi.flush() == ["end-tail"]

    # (c) All 10 Unicode line-break chars + randomized split-chunk fuzz vs splitlines()
    all_breaks = (
        "\n",
        "\r",
        "\r\n",
        "\x0b",
        "\x0c",
        "\x1c",
        "\x1d",
        "\x1e",
        "\x85",
        "\u2028",
        "\u2029",
    )
    joined_breaks = "start" + "mid".join(all_breaks) + "end"
    ld_all = LineDecoder()
    out_all: list[str] = []
    for ch in joined_breaks:
        out_all.extend(ld_all.decode(ch))
    out_all.extend(ld_all.flush())
    assert out_all == joined_breaks.splitlines()

    alphabet = ("a", "bb", "", *all_breaks)
    rng = random.Random(27003)
    for _ in range(300):
        chunks = [
            rng.choice(alphabet) + rng.choice(alphabet)
            for _ in range(rng.randint(1, 8))
        ]
        ld = LineDecoder()
        got: list[str] = []
        for chunk in chunks:
            got.extend(ld.decode(chunk))
        got.extend(ld.flush())
        assert got == "".join(chunks).splitlines()


# ---------------------------------------------------------------------------
# 4. TextDecoder: UTF-8 fast path, split multi-byte, invalid, BOM, non-text
# ---------------------------------------------------------------------------


def test_pr27c_text_decoder_utf8_fast_path_and_integrity_contracts() -> None:
    # (a) UTF-8 fast path (valid, empty, invalid byte, split multi-byte, recovery)
    td = TextDecoder("UTF-8")
    assert td.decode(b"") == ""
    assert td.decode(b"hello ") == "hello "
    assert td.decode(b"caf\xc3\xa9") == "café"
    # Invalid byte in middle -> replacement char without losing fast path
    assert td.decode(b"bad\xffbyte") == "bad\ufffdbyte"
    # Split 3-byte UTF-8 char across 3 chunks + empty chunk while buffered
    assert td.decode(b"\xe3") == ""
    assert td.decode(b"") == ""
    assert td.decode(b"\x83") == ""
    assert td.decode(b"\x88") == "ト"
    # Fast path restored after buffered sequence completes
    assert td.decode(b"-ok") == "-ok"
    assert td.flush() == ""

    # Truncated UTF-8 at EOF -> flush() emits replacement char and resets fast path
    td_trunc = TextDecoder("utf-8")
    assert td_trunc.decode(b"hi\xe3\x83") == "hi"
    assert td_trunc.flush() == "\ufffd"
    assert td_trunc.flush() == ""

    # (b) utf-8-sig MUST NOT bypass BOM stripping
    td_sig = TextDecoder("utf-8-sig")
    assert td_sig.decode(b"") == ""
    assert td_sig.decode(codecs.BOM_UTF8 + b"bom-stripped") == "bom-stripped"
    assert td_sig.flush() == ""

    # (c) Non-UTF-8 codecs (latin-1, shift_jis) + empty decode + flush
    td_latin = TextDecoder("latin-1")
    assert td_latin.decode(b"") == ""
    assert td_latin.decode(b"\xd6sterreich") == "Österreich"
    assert td_latin.flush() == ""

    # (d) UTF-16 & UTF-32 BOM-present AND BOM-less fallback (decode & flush)
    td_u16_bom = TextDecoder("utf-16")
    assert td_u16_bom.decode(codecs.BOM_UTF16_BE + "ok".encode("utf-16-be")) == "ok"
    assert td_u16_bom.flush() == ""

    td_u16_nobom = TextDecoder("utf-16")
    assert td_u16_nobom.decode("hi".encode("utf-16-le")) == "hi"
    assert td_u16_nobom.flush() == ""

    td_u32_nobom = TextDecoder("utf-32")
    assert td_u32_nobom.decode("xy".encode("utf-32-le")) == "xy"
    assert td_u32_nobom.flush() == ""

    td_u16_flush_fallback = TextDecoder("utf-16")
    assert td_u16_flush_fallback.decode(b"\x3d\xd8") == ""
    assert td_u16_flush_fallback.flush() == "\ufffd"

    # (e) Disallowed non-text codec raises LookupError; "undefined" raises UnicodeError
    with pytest.raises(LookupError):
        TextDecoder("base64")
    td_undef = TextDecoder("undefined")
    with pytest.raises(UnicodeError):
        td_undef.decode(b"")
    with pytest.raises(UnicodeError):
        td_undef.decode(b"abc")

    # (f) memoryview / bytearray inputs + truncated multi-byte state transitions
    emoji = "🌍".encode("utf-8")
    td_mv = TextDecoder("utf-8")
    assert td_mv.decode(typing.cast(bytes, memoryview(b""))) == ""
    assert td_mv.decode(typing.cast(bytes, memoryview(b"hello "))) == "hello "
    assert td_mv.decode(typing.cast(bytes, memoryview(emoji[:2]))) == ""
    assert td_mv.decode(b"A") == "\ufffdA"
    assert td_mv.decode(typing.cast(bytes, memoryview(emoji[:2]))) == ""
    assert td_mv.decode(typing.cast(bytes, memoryview(emoji[2:]))) == "🌍"
    assert td_mv.decode(typing.cast(bytes, bytearray(emoji[:2]))) == ""
    assert td_mv.flush() == "\ufffd"

    # Public Response.iter_text() & aiter_text() over memoryview-yielding streams
    class _SyncMemStream(httpx.SyncByteStream):
        def __iter__(self) -> typing.Iterator[bytes]:
            yield typing.cast(bytes, memoryview(b"hi "))
            yield typing.cast(bytes, memoryview(emoji[:2]))
            yield typing.cast(bytes, memoryview(emoji[2:]))

    class _AsyncMemStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> typing.AsyncIterator[bytes]:
            yield typing.cast(bytes, memoryview(b"hi "))
            yield typing.cast(bytes, memoryview(emoji[:2]))
            yield typing.cast(bytes, memoryview(emoji[2:]))

    resp_sync = httpx.Response(200, stream=_SyncMemStream())
    assert "".join(resp_sync.iter_text()) == "hi 🌍"

    import asyncio

    async def _read_async_mem() -> str:
        resp_async = httpx.Response(200, stream=_AsyncMemStream())
        return "".join([chunk async for chunk in resp_async.aiter_text()])

    assert asyncio.run(_read_async_mem()) == "hi 🌍"


# ---------------------------------------------------------------------------
# 5. ZStandardDecoder: single-frame fast path, multi-frame, integrity errors
# ---------------------------------------------------------------------------


def test_pr27c_zstd_decoder_single_and_multiframe_integrity() -> None:
    f1 = zstandard.compress(b"alpha-")
    f2 = zstandard.compress(b"beta")
    skippable = struct.pack("<II", 0x184D2A50, 4) + b"SKIP"

    # Single-frame fast path
    zd_single = ZStandardDecoder()
    assert zd_single.decode(b"") == b""
    assert zd_single.decode(f1) == b"alpha-"
    assert zd_single.flush() == b""
    assert zd_single.flush() == b""
    with pytest.raises(httpx.DecodingError):
        zd_single.decode(f2)

    # Multi-frame in single chunk (eof + unused_data loop) AND across separate chunks
    zd_multi_one = ZStandardDecoder()
    assert zd_multi_one.decode(f1 + skippable + f2) + zd_multi_one.flush() == (
        b"alpha-beta"
    )

    zd_multi_split = ZStandardDecoder()
    assert zd_multi_split.decode(f1) == b"alpha-"
    assert zd_multi_split.decode(f2) == b"beta"
    assert zd_multi_split.flush() == b""

    # Corrupt data raises DecodingError
    zd_bad = ZStandardDecoder()
    with pytest.raises(httpx.DecodingError):
        zd_bad.decode(b"not-valid-zstd")
