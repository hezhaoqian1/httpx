from __future__ import annotations

import gzip
import typing

import brotli
import pytest
import zstandard

import httpx
from httpx._decoders import (
    BrotliDecoder,
    ByteChunker,
    GZipDecoder,
    IdentityDecoder,
    TextDecoder,
    ZStandardDecoder,
)


class _OneChunkSyncStream(httpx.SyncByteStream):
    def __init__(self, chunk: typing.Any) -> None:
        self._chunk = chunk

    def __iter__(self) -> typing.Iterator[bytes]:
        yield self._chunk


class _OneChunkAsyncStream(httpx.AsyncByteStream):
    def __init__(self, chunk: typing.Any) -> None:
        self._chunk = chunk

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        yield self._chunk


def test_pr17b_byte_chunker_coerces_bytearray_and_memoryview_sync() -> None:
    raw_inputs: tuple[typing.Any, ...] = (
        bytearray(b"abcdefgh"),
        memoryview(b"abcdefgh"),
    )
    for raw in raw_inputs:
        c_none = ByteChunker(chunk_size=None)
        out_none = c_none.decode(raw)
        assert out_none == [b"abcdefgh"]
        assert all(type(part) is bytes for part in out_none)

        c_four = ByteChunker(chunk_size=4)
        out_four = c_four.decode(raw)
        assert out_four == [b"abcd", b"efgh"]
        assert all(type(part) is bytes for part in out_four)

        r_raw = httpx.Response(200, stream=_OneChunkSyncStream(raw))
        raw_chunks = list(r_raw.iter_raw(chunk_size=4))
        assert raw_chunks == [b"abcd", b"efgh"]
        assert all(type(part) is bytes for part in raw_chunks)

        r_bytes = httpx.Response(200, stream=_OneChunkSyncStream(raw))
        byte_chunks = list(r_bytes.iter_bytes(chunk_size=4))
        assert byte_chunks == [b"abcd", b"efgh"]
        assert all(type(part) is bytes for part in byte_chunks)


@pytest.mark.anyio
async def test_pr17b_byte_chunker_coerces_bytearray_and_memoryview_async() -> None:
    for raw in (bytearray(b"abcdefgh"), memoryview(b"abcdefgh")):
        r_raw = httpx.Response(200, stream=_OneChunkAsyncStream(raw))
        raw_chunks = [part async for part in r_raw.aiter_raw(chunk_size=4)]
        assert raw_chunks == [b"abcd", b"efgh"]
        assert all(type(part) is bytes for part in raw_chunks)

        r_bytes = httpx.Response(200, stream=_OneChunkAsyncStream(raw))
        byte_chunks = [part async for part in r_bytes.aiter_bytes(chunk_size=4)]
        assert byte_chunks == [b"abcd", b"efgh"]
        assert all(type(part) is bytes for part in byte_chunks)


def test_pr17b_content_encoding_strips_strict_rfc9110_ows_only() -> None:
    gz = gzip.compress(b"secret")

    # Non-HTTP whitespace must NOT be stripped as OWS -> fallback to IdentityDecoder
    for bad_hdr in (
        b"\xa0gzip\xa0",
        b"\x0bgzip",
        b"\x0cgzip",
        b"\x85gzip",
        b"gzip\r\n",
    ):
        r = httpx.Response(
            200,
            headers=[(b"Content-Encoding", bad_hdr)],
            content=gz,
        )
        assert type(r._get_content_decoder()) is IdentityDecoder, bad_hdr
        assert r.content == gz

    # Unknown token in header #1 aborts across multiple Content-Encoding headers
    r_multi_bad = httpx.Response(
        200,
        headers=[("Content-Encoding", "unknown"), ("Content-Encoding", "gzip")],
        content=gz,
    )
    assert type(r_multi_bad._get_content_decoder()) is IdentityDecoder
    assert r_multi_bad.content == gz

    # Valid RFC 9110 OWS (SP / HTAB) and empty comma items still decode cleanly
    r_ows = httpx.Response(
        200,
        headers=[("Content-Encoding", " \t , \tgzip\t , ")],
        content=gz,
    )
    assert type(r_ows._get_content_decoder()) is GZipDecoder
    assert r_ows.content == b"secret"


def test_pr17b_brotli_and_zstd_post_flush_and_brotlicffi_idempotency() -> None:
    # BrotliDecoder: post-flush decode raises; repeated flush on complete is idempotent;
    # repeated flush on truncated stream keeps raising
    br_wire = brotli.compress(b"hello brotli")
    bd = BrotliDecoder()
    assert bd.decode(br_wire) + bd.flush() == b"hello brotli"
    assert bd.flush() == b""
    with pytest.raises(httpx.DecodingError):
        bd.decode(b"x")

    bd_trunc = BrotliDecoder()
    bd_trunc.decode(br_wire[:-1])
    with pytest.raises(httpx.DecodingError):
        bd_trunc.flush()
    with pytest.raises(httpx.DecodingError):
        bd_trunc.flush()

    # Defense-in-depth for brotli < 1.2.1 (silently returns b"" after is_finished=True)
    class _LegacyBrotliDecompressor:
        def __init__(self) -> None:
            self._finished = False

        def process(self, data: bytes) -> bytes:
            self._finished = True
            return b"ok"

        def is_finished(self) -> bool:
            return self._finished

    bd_legacy = BrotliDecoder()
    legacy_dec = _LegacyBrotliDecompressor()
    bd_legacy.decompressor = legacy_dec
    bd_legacy._decompress = legacy_dec.process
    assert bd_legacy.decode(b"frame") == b"ok"
    with pytest.raises(httpx.DecodingError):
        bd_legacy.decode(b"trailing")

    # Defense-in-depth for brotlicffi: finish() called once and output returned
    class _FakeBrotlicffiDecompressor:
        def __init__(self) -> None:
            self.finish_calls = 0

        def decompress(self, data: bytes) -> bytes:
            return b"part-"

        def finish(self) -> bytes:
            self.finish_calls += 1
            return b"tail"

    bd_cffi = BrotliDecoder()
    cffi_dec = _FakeBrotlicffiDecompressor()
    bd_cffi.decompressor = cffi_dec
    bd_cffi._decompress = cffi_dec.decompress
    assert bd_cffi.decode(b"frame") == b"part-"
    assert bd_cffi.flush() == b"tail"
    assert bd_cffi.flush() == b""
    assert cffi_dec.finish_calls == 1
    with pytest.raises(httpx.DecodingError):
        bd_cffi.decode(b"after-flush")

    # ZStandardDecoder: post-flush non-empty decode raises DecodingError
    zstd_wire = zstandard.compress(b"hello zstd")
    zd = ZStandardDecoder()
    assert zd.decode(zstd_wire) + zd.flush() == b"hello zstd"
    assert zd.flush() == b""
    with pytest.raises(httpx.DecodingError):
        zd.decode(zstd_wire)


def test_pr17b_text_decoder_rejects_non_text_codecs_up_front() -> None:
    for non_text in ("base64", "hex", "zlib", "bz2", "uu", "quopri", "rot_13"):
        with pytest.raises(LookupError):
            TextDecoder(non_text)

        st = _OneChunkSyncStream(b"hello")
        resp = httpx.Response(200, stream=st, default_encoding=non_text)
        with pytest.raises(LookupError):
            list(resp.iter_text())
