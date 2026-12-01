from __future__ import annotations

import gzip
import io
import struct
import tracemalloc
import typing
import zlib

import brotli
import chardet
import pytest
import zstandard as zstd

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


def test_deflate():
    """
    Deflate encoding may use either 'zlib' or 'deflate' in the wild.

    https://stackoverflow.com/questions/1838699/how-can-i-decompress-a-gzip-stream-with-zlib#answer-22311297
    """
    body = b"test 123"
    compressor = zlib.compressobj(9, zlib.DEFLATED, -zlib.MAX_WBITS)
    compressed_body = compressor.compress(body) + compressor.flush()

    headers = [(b"Content-Encoding", b"deflate")]
    response = httpx.Response(
        200,
        headers=headers,
        content=compressed_body,
    )
    assert response.content == body


def test_zlib():
    """
    Deflate encoding may use either 'zlib' or 'deflate' in the wild.

    https://stackoverflow.com/questions/1838699/how-can-i-decompress-a-gzip-stream-with-zlib#answer-22311297
    """
    body = b"test 123"
    compressed_body = zlib.compress(body)

    headers = [(b"Content-Encoding", b"deflate")]
    response = httpx.Response(
        200,
        headers=headers,
        content=compressed_body,
    )
    assert response.content == body


def test_gzip():
    body = b"test 123"
    compressor = zlib.compressobj(9, zlib.DEFLATED, zlib.MAX_WBITS | 16)
    compressed_body = compressor.compress(body) + compressor.flush()

    headers = [(b"Content-Encoding", b"gzip")]
    response = httpx.Response(
        200,
        headers=headers,
        content=compressed_body,
    )
    assert response.content == body


def test_brotli():
    body = b"test 123"
    compressed_body = b"\x8b\x03\x80test 123\x03"

    headers = [(b"Content-Encoding", b"br")]
    response = httpx.Response(
        200,
        headers=headers,
        content=compressed_body,
    )
    assert response.content == body


def test_zstd():
    body = b"test 123"
    compressed_body = zstd.compress(body)

    headers = [(b"Content-Encoding", b"zstd")]
    response = httpx.Response(
        200,
        headers=headers,
        content=compressed_body,
    )
    assert response.content == body


def test_zstd_decoding_error():
    compressed_body = "this_is_not_zstd_compressed_data"

    headers = [(b"Content-Encoding", b"zstd")]
    with pytest.raises(httpx.DecodingError):
        httpx.Response(
            200,
            headers=headers,
            content=compressed_body,
        )


def test_zstd_empty():
    headers = [(b"Content-Encoding", b"zstd")]
    response = httpx.Response(200, headers=headers, content=b"")
    assert response.content == b""


def test_zstd_truncated():
    body = b"test 123"
    compressed_body = zstd.compress(body)

    headers = [(b"Content-Encoding", b"zstd")]
    with pytest.raises(httpx.DecodingError):
        httpx.Response(
            200,
            headers=headers,
            content=compressed_body[1:3],
        )


def test_zstd_multiframe():
    # test inspired by urllib3 test suite
    data = (
        # Zstandard frame
        zstd.compress(b"foo")
        # skippable frame (must be ignored)
        + bytes.fromhex(
            "50 2A 4D 18"  # Magic_Number (little-endian)
            "07 00 00 00"  # Frame_Size (little-endian)
            "00 00 00 00 00 00 00"  # User_Data
        )
        # Zstandard frame
        + zstd.compress(b"bar")
    )
    compressed_body = io.BytesIO(data)

    headers = [(b"Content-Encoding", b"zstd")]
    response = httpx.Response(200, headers=headers, content=compressed_body)
    response.read()
    assert response.content == b"foobar"


def test_multi():
    body = b"test 123"

    deflate_compressor = zlib.compressobj(9, zlib.DEFLATED, -zlib.MAX_WBITS)
    compressed_body = deflate_compressor.compress(body) + deflate_compressor.flush()

    gzip_compressor = zlib.compressobj(9, zlib.DEFLATED, zlib.MAX_WBITS | 16)
    compressed_body = (
        gzip_compressor.compress(compressed_body) + gzip_compressor.flush()
    )

    headers = [(b"Content-Encoding", b"deflate, gzip")]
    response = httpx.Response(
        200,
        headers=headers,
        content=compressed_body,
    )
    assert response.content == body


def test_multi_with_identity():
    body = b"test 123"
    compressed_body = b"\x8b\x03\x80test 123\x03"

    headers = [(b"Content-Encoding", b"br, identity")]
    response = httpx.Response(
        200,
        headers=headers,
        content=compressed_body,
    )
    assert response.content == body

    headers = [(b"Content-Encoding", b"identity, br")]
    response = httpx.Response(
        200,
        headers=headers,
        content=compressed_body,
    )
    assert response.content == body


@pytest.mark.anyio
async def test_streaming():
    body = b"test 123"
    compressor = zlib.compressobj(9, zlib.DEFLATED, zlib.MAX_WBITS | 16)

    async def compress(body: bytes) -> typing.AsyncIterator[bytes]:
        yield compressor.compress(body)
        yield compressor.flush()

    headers = [(b"Content-Encoding", b"gzip")]
    response = httpx.Response(
        200,
        headers=headers,
        content=compress(body),
    )
    assert not hasattr(response, "body")
    assert await response.aread() == body


@pytest.mark.parametrize("header_value", (b"deflate", b"gzip", b"br", b"identity"))
def test_empty_content(header_value):
    headers = [(b"Content-Encoding", header_value)]
    response = httpx.Response(
        200,
        headers=headers,
        content=b"",
    )
    assert response.content == b""


@pytest.mark.parametrize("header_value", (b"deflate", b"gzip", b"br", b"identity"))
def test_decoders_empty_cases(header_value):
    headers = [(b"Content-Encoding", header_value)]
    response = httpx.Response(content=b"", status_code=200, headers=headers)
    assert response.read() == b""


@pytest.mark.parametrize("header_value", (b"deflate", b"gzip", b"br"))
def test_decoding_errors(header_value):
    headers = [(b"Content-Encoding", header_value)]
    compressed_body = b"invalid"
    with pytest.raises(httpx.DecodingError):
        request = httpx.Request("GET", "https://example.org")
        httpx.Response(200, headers=headers, content=compressed_body, request=request)

    with pytest.raises(httpx.DecodingError):
        httpx.Response(200, headers=headers, content=compressed_body)


@pytest.mark.parametrize(
    ["data", "encoding"],
    [
        ((b"Hello,", b" world!"), "ascii"),
        ((b"\xe3\x83", b"\x88\xe3\x83\xa9", b"\xe3", b"\x83\x99\xe3\x83\xab"), "utf-8"),
        ((b"Euro character: \x88! abcdefghijklmnopqrstuvwxyz", b""), "cp1252"),
        ((b"Accented: \xd6sterreich abcdefghijklmnopqrstuvwxyz", b""), "iso-8859-1"),
    ],
)
@pytest.mark.anyio
async def test_text_decoder_with_autodetect(data, encoding):
    async def iterator() -> typing.AsyncIterator[bytes]:
        nonlocal data
        for chunk in data:
            yield chunk

    def autodetect(content):
        return chardet.detect(content).get("encoding")

    # Accessing `.text` on a read response.
    response = httpx.Response(200, content=iterator(), default_encoding=autodetect)
    await response.aread()
    assert response.text == (b"".join(data)).decode(encoding)

    # Streaming `.aiter_text` iteratively.
    # Note that if we streamed the text *without* having read it first, then
    # we won't get a `charset_normalizer` guess, and will instead always rely
    # on utf-8 if no charset is specified.
    text = "".join([part async for part in response.aiter_text()])
    assert text == (b"".join(data)).decode(encoding)


@pytest.mark.anyio
async def test_text_decoder_known_encoding():
    async def iterator() -> typing.AsyncIterator[bytes]:
        yield b"\x83g"
        yield b"\x83"
        yield b"\x89\x83x\x83\x8b"

    response = httpx.Response(
        200,
        headers=[(b"Content-Type", b"text/html; charset=shift-jis")],
        content=iterator(),
    )

    await response.aread()
    assert "".join(response.text) == "トラベル"


def test_text_decoder_empty_cases():
    response = httpx.Response(200, content=b"")
    assert response.text == ""

    response = httpx.Response(200, content=[b""])
    response.read()
    assert response.text == ""


@pytest.mark.parametrize(
    ["data", "expected"],
    [((b"Hello,", b" world!"), ["Hello,", " world!"])],
)
def test_streaming_text_decoder(
    data: typing.Iterable[bytes], expected: list[str]
) -> None:
    response = httpx.Response(200, content=iter(data))
    assert list(response.iter_text()) == expected


def test_line_decoder_nl():
    response = httpx.Response(200, content=[b""])
    assert list(response.iter_lines()) == []

    response = httpx.Response(200, content=[b"", b"a\n\nb\nc"])
    assert list(response.iter_lines()) == ["a", "", "b", "c"]

    # Issue #1033
    response = httpx.Response(
        200, content=[b"", b"12345\n", b"foo ", b"bar ", b"baz\n"]
    )
    assert list(response.iter_lines()) == ["12345", "foo bar baz"]


def test_line_decoder_cr():
    response = httpx.Response(200, content=[b"", b"a\r\rb\rc"])
    assert list(response.iter_lines()) == ["a", "", "b", "c"]

    response = httpx.Response(200, content=[b"", b"a\r\rb\rc\r"])
    assert list(response.iter_lines()) == ["a", "", "b", "c"]

    # Issue #1033
    response = httpx.Response(
        200, content=[b"", b"12345\r", b"foo ", b"bar ", b"baz\r"]
    )
    assert list(response.iter_lines()) == ["12345", "foo bar baz"]


def test_line_decoder_crnl():
    response = httpx.Response(200, content=[b"", b"a\r\n\r\nb\r\nc"])
    assert list(response.iter_lines()) == ["a", "", "b", "c"]

    response = httpx.Response(200, content=[b"", b"a\r\n\r\nb\r\nc\r\n"])
    assert list(response.iter_lines()) == ["a", "", "b", "c"]

    response = httpx.Response(200, content=[b"", b"a\r", b"\n\r\nb\r\nc"])
    assert list(response.iter_lines()) == ["a", "", "b", "c"]

    # Issue #1033
    response = httpx.Response(200, content=[b"", b"12345\r\n", b"foo bar baz\r\n"])
    assert list(response.iter_lines()) == ["12345", "foo bar baz"]


def test_invalid_content_encoding_header():
    headers = [(b"Content-Encoding", b"invalid-header")]
    body = b"test 123"

    response = httpx.Response(
        200,
        headers=headers,
        content=body,
    )
    assert response.content == body


def _compress_payload(encoding: str, data: bytes) -> bytes:
    if encoding == "gzip":
        return gzip.compress(data)
    if encoding == "deflate-zlib":
        return zlib.compress(data)
    if encoding == "deflate-raw":
        comp = zlib.compressobj(9, zlib.DEFLATED, -zlib.MAX_WBITS)
        return comp.compress(data) + comp.flush()
    if encoding == "br":
        return bytes(brotli.compress(data))
    if encoding == "zstd":
        return bytes(zstd.compress(data))
    if encoding == "gzip, br":
        return bytes(brotli.compress(gzip.compress(data)))
    raise AssertionError(encoding)  # pragma: no cover


def _encoding_header(encoding: str) -> str:
    return "deflate" if encoding.startswith("deflate-") else encoding


async def _aiter_chunks(chunks: typing.Iterable[bytes]) -> typing.AsyncIterator[bytes]:
    for chunk in chunks:
        yield chunk


@pytest.mark.parametrize(
    "encoding",
    ["gzip", "deflate-zlib", "deflate-raw", "br", "zstd", "gzip, br"],
)
def test_sync_streaming_decompression_bounded_memory(encoding: str) -> None:
    payload_size = 16 * 1024 * 1024
    compressed = _compress_payload(encoding, b"a" * payload_size)
    headers = {"Content-Encoding": _encoding_header(encoding)}

    # Full streaming consumption stays well below full uncompressed payload size.
    tracemalloc.start()
    try:
        response = httpx.Response(200, headers=headers, content=iter([compressed]))
        total = 0
        for chunk in response.iter_bytes(chunk_size=65_536):
            assert len(chunk) == 65_536
            assert chunk[0:1] == b"a"
            total += len(chunk)
        _, peak_full = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert total == payload_size
    assert peak_full < 2 * 1024 * 1024

    # Early break after the first chunk also stays bounded.
    tracemalloc.start()
    try:
        response = httpx.Response(200, headers=headers, content=iter([compressed]))
        first = next(response.iter_bytes(chunk_size=65_536))
        _, peak_early = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert first == b"a" * 65_536
    assert peak_early < 2 * 1024 * 1024


@pytest.mark.anyio
@pytest.mark.parametrize("encoding", ["gzip", "zstd", "gzip, br"])
@pytest.mark.parametrize("chunk_size", [None, 65_536])
async def test_async_streaming_decompression_bounded_memory(
    encoding: str, chunk_size: int | None
) -> None:
    payload_size = 16 * 1024 * 1024
    compressed = _compress_payload(encoding, b"a" * payload_size)
    headers = {"Content-Encoding": _encoding_header(encoding)}

    tracemalloc.start()
    try:
        response = httpx.Response(
            200,
            headers=headers,
            content=_aiter_chunks([compressed]),
        )
        total = 0
        async for chunk in response.aiter_bytes(chunk_size=chunk_size):
            assert chunk[0:1] == b"a"
            total += len(chunk)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert total == payload_size
    assert peak < 2 * 1024 * 1024


def test_streaming_decompression_decoder_edges() -> None:
    # Direct decode() / flush() compatibility across all built-in decoders.
    assert DeflateDecoder().decode(zlib.compress(b"ok")) == b"ok"
    raw_c = zlib.compressobj(9, zlib.DEFLATED, -zlib.MAX_WBITS)
    raw_wire = raw_c.compress(b"raw") + raw_c.flush()
    assert DeflateDecoder().decode(raw_wire) == b"raw"
    with pytest.raises(httpx.DecodingError):
        DeflateDecoder().decode(b"not-deflate")
    assert GZipDecoder().decode(gzip.compress(b"gz")) == b"gz"
    with pytest.raises(httpx.DecodingError):
        GZipDecoder().decode(b"not-gzip")
    assert BrotliDecoder().decode(b"") == b""
    assert BrotliDecoder().decode(bytes(brotli.compress(b"br"))) == b"br"
    with pytest.raises(httpx.DecodingError):
        BrotliDecoder().decode(b"not-brotli")
    zd_direct = ZStandardDecoder()
    assert zd_direct.decode(b"") == b""
    assert zd_direct.decode(bytes(zstd.compress(b"zs"))) == b"zs"
    assert zd_direct.decode(bytes(zstd.compress(b"x" * 200_000))) == b"x" * 200_000
    assert zd_direct.flush() == b""
    md_direct = MultiDecoder([GZipDecoder()])
    assert md_direct.decode(gzip.compress(b"md")) == b"md"
    assert md_direct.flush() == b""

    # Deflate / GZip / Brotli streaming empty chunks and error paths.
    dd = DeflateDecoder()
    assert list(dd._iter_decode(b"", 65_536)) == []
    assert b"".join(dd._iter_decode(raw_wire, 65_536)) == b"raw"
    dd_hdr = DeflateDecoder()
    z_wire = zlib.compress(b"hello zlib")
    assert list(dd_hdr._iter_decode(z_wire[:2], 65_536)) == []
    assert b"".join(dd_hdr._iter_decode(z_wire[2:], 65_536)) == b"hello zlib"
    dd_err = DeflateDecoder()
    with pytest.raises(httpx.DecodingError):
        list(dd_err._iter_decode(b"not-deflate", 65_536))

    gd = GZipDecoder()
    assert list(gd._iter_decode(b"", 65_536)) == []
    # Chunk containing only the gzip header yields no output until payload arrives.
    gz_wire = gzip.compress(b"hello gzip")
    assert list(gd._iter_decode(gz_wire[:10], 65_536)) == []
    assert b"".join(gd._iter_decode(gz_wire[10:], 65_536)) == b"hello gzip"
    gd_err = GZipDecoder()
    with pytest.raises(httpx.DecodingError):
        list(gd_err._iter_decode(b"not-gzip", 65_536))

    bd = BrotliDecoder()
    assert list(bd._iter_decode(b"", 65_536)) == []
    br_wire = bytes(brotli.compress(b"B" * 200_000))
    # Feeding a partial chunk drains and exits the loop while unfinished.
    part_out = b"".join(bd._iter_decode(br_wire[: len(br_wire) // 2], 16_384))
    rest_out = b"".join(bd._iter_decode(br_wire[len(br_wire) // 2 :], 16_384))
    assert part_out + rest_out == b"B" * 200_000
    assert list(bd._iter_flush(65_536)) == []
    bd_err = BrotliDecoder()
    with pytest.raises(httpx.DecodingError):
        list(bd_err._iter_decode(b"\xff\xff\xff\xff", 65_536))

    # Brotli stalling while can_accept_more_data() is False keeps draining.
    class _StallingBrotli:
        def __init__(self) -> None:
            self._step = 0

        def process(self, data: bytes, output_buffer_limit: int = 0) -> bytes:
            self._step += 1
            return b"" if self._step == 1 else b"done"

        def can_accept_more_data(self) -> bool:
            return self._step >= 2

        def is_finished(self) -> bool:
            return self._step >= 2

    bd_stall = BrotliDecoder()
    bd_stall.decompressor = _StallingBrotli()
    assert list(bd_stall._iter_decode(b"x", 65_536)) == [b"done"]

    # Fallback path for brotlicffi-style decompressors lacking can_accept_more_data.
    class _CffiLike:
        def __init__(self) -> None:
            self._inner = brotli.Decompressor()

        def decompress(self, data: bytes) -> bytes:
            if data == b"empty":
                return b""
            return bytes(self._inner.process(data))

    bd_cffi = BrotliDecoder()
    bd_cffi.decompressor = _CffiLike()
    bd_cffi._decompress = bd_cffi.decompressor.decompress
    assert list(bd_cffi._iter_decode(b"empty", 65_536)) == []
    assert (
        b"".join(bd_cffi._iter_decode(bytes(brotli.compress(b"cffi-ok")), 65_536))
        == b"cffi-ok"
    )


def test_zstd_streaming_frame_tracker_and_truncations() -> None:
    c_ck = zstd.ZstdCompressor(write_checksum=True)
    c_nock = zstd.ZstdCompressor(write_checksum=False)
    c_nosz = zstd.ZstdCompressor(write_content_size=False, write_checksum=True)

    skip_nonempty = struct.pack("<II", 0x184D2A50, 4) + b"META"
    skip_empty = struct.pack("<II", 0x184D2A5F, 0)

    combined = (
        c_ck.compress(b"hello checksum " * 5000)
        + skip_nonempty
        + c_nock.compress(b"no checksum " * 5000)
        + skip_empty
        + c_nock.compress(b"")
        + c_ck.compress(b"")
        + c_nosz.compress(b"no size " * 5000)
    )
    expected = b"hello checksum " * 5000 + b"no checksum " * 5000 + b"no size " * 5000
    resp = httpx.Response(
        200, headers={"Content-Encoding": "zstd"}, content=iter([combined])
    )
    assert b"".join(resp.iter_bytes(chunk_size=16_384)) == expected

    # Byte-by-byte streaming exercises every header/block/checksum state transition
    # (including multi-byte frame content size in HDR_REM).
    small_combined = (
        c_ck.compress(b"abc" * 100)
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
    assert b"".join(resp_1b.iter_bytes(chunk_size=2)) == b"abc" * 100 + b"def"

    # Multi-block frame (both non-last and last blocks).
    big_frame = c_nock.compress(bytes(i % 251 for i in range(300_000)))
    resp_big = httpx.Response(
        200, headers={"Content-Encoding": "zstd"}, content=iter([big_frame])
    )
    assert b"".join(resp_big.iter_bytes(chunk_size=65_536)) == bytes(
        i % 251 for i in range(300_000)
    )

    # Truncation at every cut point raises DecodingError on flush.
    sample = c_ck.compress(b"truncate-me" * 20)
    for cut in range(1, len(sample)):
        zd = ZStandardDecoder()
        list(zd._iter_decode(sample[:cut], 65_536))
        with pytest.raises(httpx.DecodingError):
            list(zd._iter_flush(65_536))

    # Reserved FHD bit (0x08), reserved block type (3), and trailing invalid state.
    from httpx._decoders import _ZstdFrameTracker, _ZstdInputBuffer

    tracker_fhd = _ZstdFrameTracker()
    tracker_fhd.feed(b"\x28\xb5\x2f\xfd\x08\x00\x00")
    assert not tracker_fhd.at_frame_boundary

    tracker_btype = _ZstdFrameTracker()
    # Magic + FHD=0x20 (single_segment, fcs_len=1) + FCS=0 + block hdr with btype=3
    tracker_btype.feed(b"\x28\xb5\x2f\xfd\x20\x00\x06\x00\x00\x00")
    assert not tracker_btype.at_frame_boundary

    tracker_bad = _ZstdFrameTracker()
    tracker_bad.feed(b"BAD!")
    tracker_bad.feed(b"more")
    assert not tracker_bad.at_frame_boundary

    buf = _ZstdInputBuffer()
    buf.feed(b"abcdef")
    assert buf.read(2) == b"ab"
    assert buf.read() == b"cdef"
    with pytest.raises(BlockingIOError):
        buf.read(4)
    buf.eof = True
    assert buf.read(4) == b""


@pytest.mark.anyio
async def test_multidecoder_custom_subclass_and_byte_chunker() -> None:
    # Empty MultiDecoder passthrough.
    md_empty = MultiDecoder([])
    assert list(md_empty._iter_decode(b"", 65_536)) == []
    assert list(md_empty._iter_decode(b"abc", 65_536)) == [b"abc"]
    assert list(md_empty._iter_flush(65_536)) == []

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

    class _GZipSub(GZipDecoder):
        def decode(self, data: bytes) -> bytes:
            calls.append("gzip_sub_decode")
            return super().decode(data)

    wire = gzip.compress(b"hello")
    md = MultiDecoder([_CustomFlushDecoder(), _GZipSub()])
    out = b"".join(md._iter_decode(wire, 65_536)) + b"".join(md._iter_flush(65_536))
    assert out == b"HELLO!"
    assert "gzip_sub_decode" in calls
    assert "custom_decode" in calls
    assert "custom_flush" in calls

    # Outer buffered decoder flushes into inner streaming or custom decoder.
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

    class _CustomDecoderResponse(httpx.Response):
        def __init__(self, dec: ContentDecoder, content: typing.Any) -> None:
            self._dec = dec
            super().__init__(200, content=content)

        def _get_content_decoder(self) -> ContentDecoder:
            return self._dec

    for csize in (None, 2):
        r_sync = _CustomDecoderResponse(
            MultiDecoder([_CustomFlushDecoder(), GZipDecoder()]),
            iter([wire]),
        )
        assert b"".join(r_sync.iter_bytes(chunk_size=csize)) == b"HELLO!"

        r_async = _CustomDecoderResponse(
            MultiDecoder([_CustomFlushDecoder(), GZipDecoder()]),
            _aiter_chunks([wire]),
        )
        assert b"".join([c async for c in r_async.aiter_bytes(chunk_size=csize)]) == (
            b"HELLO!"
        )

    # Custom ContentDecoder subclasses returned by Response use decode()/flush().
    assert list(_CustomFlushDecoder()._iter_flush(65_536)) == [b"!"]
    r_sub_s = _CustomDecoderResponse(_GZipSub(), iter([wire]))
    assert b"".join(r_sub_s.iter_bytes(chunk_size=2)) == b"hello"
    r_sub_a = _CustomDecoderResponse(_GZipSub(), _aiter_chunks([wire]))
    assert b"".join([c async for c in r_sub_a.aiter_bytes(chunk_size=2)]) == b"hello"
    r_buf_s = _CustomDecoderResponse(_BufferUntilFlushDecoder(), iter([b"ok"]))
    assert list(r_buf_s.iter_bytes()) == [b"ok"]
    r_buf_a = _CustomDecoderResponse(_BufferUntilFlushDecoder(), _aiter_chunks([b"ok"]))
    assert [c async for c in r_buf_a.aiter_bytes()] == [b"ok"]

    # ByteChunker._iter_decode across all buffering & exact-multiple transitions.
    bc_none = ByteChunker(chunk_size=None)
    assert list(bc_none._iter_decode(b"")) == []
    assert list(bc_none._iter_decode(b"abc")) == [b"abc"]
    assert bc_none.flush() == []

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


@pytest.mark.anyio
async def test_deep_content_encoding_and_huge_chunk_size_limits() -> None:
    from httpx._decoders import IdentityDecoder

    # Deep identity and compressed chains run in O(1) Python stack depth.
    identity_hdr = ", ".join(["identity"] * 1500)
    r_id = httpx.Response(
        200,
        headers={"Content-Encoding": identity_hdr},
        stream=httpx.ByteStream(b"hello"),
    )
    assert type(r_id._get_content_decoder()) is IdentityDecoder
    assert list(r_id.iter_bytes()) == [b"hello"]

    gzip_hdr = ", ".join(["gzip"] * 1500)
    r_gz = httpx.Response(
        200,
        headers={"Content-Encoding": gzip_hdr},
        stream=httpx.ByteStream(b"not-gzip"),
    )
    with pytest.raises(httpx.DecodingError):
        list(r_gz.iter_bytes())

    # Deep nested MultiDecoder chain (1,500 levels) avoids RecursionError.
    nested: ContentDecoder = IdentityDecoder()
    for _ in range(1500):
        nested = MultiDecoder([nested])
    assert isinstance(nested, MultiDecoder)
    assert list(nested._iter_decode(b"nested", 65_536)) == [b"nested"]
    assert list(nested._iter_flush(65_536)) == []

    # Huge chunk_size neither pre-allocates huge zstd buffers nor overflows C ssize_t.
    small_zstd = bytes(zstd.compress(b"hello world"))
    tracemalloc.start()
    try:
        r_big = httpx.Response(
            200,
            headers={"Content-Encoding": "zstd"},
            stream=httpx.ByteStream(small_zstd),
        )
        assert list(r_big.iter_bytes(chunk_size=100_000_000)) == [b"hello world"]
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 2 * 1024 * 1024

    for enc, wire in (
        ("gzip", gzip.compress(b"ok")),
        ("deflate", zlib.compress(b"ok")),
        ("br", bytes(brotli.compress(b"ok"))),
        ("zstd", bytes(zstd.compress(b"ok"))),
    ):
        r_s = httpx.Response(
            200, headers={"Content-Encoding": enc}, stream=httpx.ByteStream(wire)
        )
        assert list(r_s.iter_bytes(chunk_size=10**20)) == [b"ok"]
        r_a = httpx.Response(
            200, headers={"Content-Encoding": enc}, content=_aiter_chunks([wire])
        )
        assert [c async for c in r_a.aiter_bytes(chunk_size=10**20)] == [b"ok"]

    # Direct _iter_decode with non-positive or oversized max_length stays bounded.
    assert b"".join(GZipDecoder()._iter_decode(gzip.compress(b"x"), 0)) == b"x"
    assert b"".join(DeflateDecoder()._iter_decode(zlib.compress(b"x"), -1)) == b"x"
    assert b"".join(BrotliDecoder()._iter_decode(bytes(brotli.compress(b"x")), 0)) == (
        b"x"
    )
    assert b"".join(ZStandardDecoder()._iter_decode(bytes(zstd.compress(b"x")), 0)) == (
        b"x"
    )


def test_multidecoder_iterative_decode_flush_cycles_and_dag() -> None:
    inner: httpx._decoders.ContentDecoder = GZipDecoder()
    for _ in range(1500):
        inner = MultiDecoder([inner])
    payload = gzip.compress(b"deep-nested-decode")
    assert inner.decode(payload) + inner.flush() == b"deep-nested-decode"

    # Direct and indirect cycles raise ValueError rather than looping forever.
    direct = MultiDecoder([])
    direct.children.append(direct)
    for fn in (
        lambda: direct.decode(b"x"),
        lambda: direct.flush(),
        lambda: list(direct._iter_decode(b"x", 1024)),
        lambda: list(direct._iter_flush(1024)),
    ):
        with pytest.raises(ValueError, match="Cyclic MultiDecoder"):
            fn()

    node_a = MultiDecoder([])
    node_b = MultiDecoder([node_a])
    node_a.children.append(node_b)
    with pytest.raises(ValueError, match="Cyclic MultiDecoder"):
        node_a.decode(b"x")

    # Shared non-cyclic DAG reuse and subclass overrides still work.
    shared = MultiDecoder([httpx._decoders.IdentityDecoder()])
    dag = MultiDecoder([shared, shared])
    assert dag.decode(b"dag") + dag.flush() == b"dag"

    calls: list[str] = []

    class _CustomMulti(MultiDecoder):
        def decode(self, data: bytes) -> bytes:
            calls.append("decode")
            return super().decode(data)

        def flush(self) -> bytes:
            calls.append("flush")
            return super().flush()

    wrapped = MultiDecoder([_CustomMulti([httpx._decoders.IdentityDecoder()])])
    assert wrapped.decode(b"ok") == b"ok"
    assert wrapped.flush() == b""
    assert calls == ["decode", "decode", "flush"]
