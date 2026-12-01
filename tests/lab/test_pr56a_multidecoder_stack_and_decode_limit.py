from __future__ import annotations

import gzip
import tracemalloc
import typing
import zlib

import brotli
import pytest
import zstandard

import httpx
from httpx._decoders import (
    BrotliDecoder,
    ContentDecoder,
    DeflateDecoder,
    GZipDecoder,
    IdentityDecoder,
    MultiDecoder,
    ZStandardDecoder,
)


async def _aiter_chunks(chunks: typing.Iterable[bytes]) -> typing.AsyncIterator[bytes]:
    for chunk in chunks:
        yield chunk


def _compress_small(encoding: str, data: bytes) -> bytes:
    if encoding == "gzip":
        return gzip.compress(data)
    if encoding == "deflate":
        return zlib.compress(data)
    if encoding == "br":
        return bytes(brotli.compress(data))
    if encoding == "zstd":
        return bytes(zstandard.ZstdCompressor().compress(data))
    raise AssertionError(encoding)  # pragma: no cover


@pytest.mark.anyio
async def test_pr56a_deep_content_encoding_header_no_recursion_error() -> None:
    # 1. Deep identity chain collapses cleanly (Sync, Async, redirect)
    identity_header = ", ".join(["identity"] * 1500)
    r_sync = httpx.Response(
        200,
        headers={"Content-Encoding": identity_header},
        stream=httpx.ByteStream(b"hello"),
    )
    assert type(r_sync._get_content_decoder()) is IdentityDecoder
    assert list(r_sync.iter_bytes()) == [b"hello"]

    r_async = httpx.Response(
        200,
        headers={"Content-Encoding": identity_header},
        content=_aiter_chunks([b"hello"]),
    )
    assert [c async for c in r_async.aiter_bytes()] == [b"hello"]

    # Mixed identity + single gzip collapses; unknown still falls back to Identity
    r_id_gz = httpx.Response(
        200,
        headers={"Content-Encoding": "identity, gzip, identity"},
        stream=httpx.ByteStream(gzip.compress(b"mixed")),
    )
    assert type(r_id_gz._get_content_decoder()) is GZipDecoder
    assert list(r_id_gz.iter_bytes()) == [b"mixed"]

    r_id_unknown = httpx.Response(
        200,
        headers={"Content-Encoding": "identity, gzip, unknown-enc"},
        stream=httpx.ByteStream(b"raw-bytes"),
    )
    assert type(r_id_unknown._get_content_decoder()) is IdentityDecoder
    assert list(r_id_unknown.iter_bytes()) == [b"raw-bytes"]

    # 2. Deep compressed chain fails with DecodingError, never RecursionError
    gzip_header = ", ".join(["gzip"] * 1500)
    r_gz_sync = httpx.Response(
        200,
        headers={"Content-Encoding": gzip_header},
        stream=httpx.ByteStream(b"not-gzip"),
    )
    with pytest.raises(httpx.DecodingError):
        list(r_gz_sync.iter_bytes())

    r_gz_async = httpx.Response(
        200,
        headers={"Content-Encoding": gzip_header},
        content=_aiter_chunks([b"not-gzip"]),
    )
    with pytest.raises(httpx.DecodingError):
        [c async for c in r_gz_async.aiter_bytes()]

    # 3. Redirect 302 with deep Content-Encoding drains safely without RecursionError
    def _redirect_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/start":
            return httpx.Response(
                302,
                headers={
                    "Location": "/final",
                    "Content-Encoding": identity_header,
                },
                stream=httpx.ByteStream(b"redirect-body"),
            )
        return httpx.Response(200, text="done")

    with httpx.Client(
        transport=httpx.MockTransport(_redirect_handler),
        follow_redirects=True,
        trust_env=False,
    ) as client:
        resp = client.get("https://example.test/start")
        assert resp.status_code == 200
        assert resp.text == "done"

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_redirect_handler),
        follow_redirects=True,
        trust_env=False,
    ) as aclient:
        aresp = await aclient.get("https://example.test/start")
        assert aresp.status_code == 200
        assert aresp.text == "done"


def test_pr56a_deep_multidecoder_iterative_decode_and_flush() -> None:
    # Deep flat MultiDecoder of non-streaming IdentityDecoders (1,500 stages)
    md_id = MultiDecoder([IdentityDecoder() for _ in range(1500)])
    assert list(md_id._iter_decode(b"hello", 65_536)) == [b"hello"]
    assert list(md_id._iter_flush(65_536)) == []

    # Deep flat MultiDecoder of streaming GZipDecoders (1,500 stages)
    md_gz = MultiDecoder([GZipDecoder() for _ in range(1500)])
    assert list(md_gz._iter_decode(b"", 65_536)) == []
    assert list(md_gz._iter_flush(65_536)) == []

    # Deeply nested MultiDecoder chain (1,500 levels deep) — O(1) call stack
    nested: ContentDecoder = IdentityDecoder()
    for _ in range(1500):
        nested = MultiDecoder([nested])
    assert isinstance(nested, MultiDecoder)
    assert list(nested._iter_decode(b"nested-ok", 65_536)) == [b"nested-ok"]
    assert list(nested._iter_flush(65_536)) == []

    # MultiDecoder subclass is NOT flattened; custom decode()/flush() is preserved
    sub_events: list[str] = []

    class _CustomMulti(MultiDecoder):
        def decode(self, data: bytes) -> bytes:
            sub_events.append("sub_decode")
            return super().decode(data)

        def flush(self) -> bytes:
            sub_events.append("sub_flush")
            return super().flush() + b"!"

    outer = MultiDecoder([_CustomMulti([GZipDecoder()])])
    wire = gzip.compress(b"abc")
    out = b"".join(outer._iter_decode(wire, 65_536)) + b"".join(
        outer._iter_flush(65_536)
    )
    assert out == b"abc!"
    assert sub_events == ["sub_decode", "sub_flush"]

    # Deep flush propagation across custom + streaming children (exact stage ordering)
    class _AppendOnFlush(ContentDecoder):
        def __init__(self, tag: bytes) -> None:
            self._tag = tag

        def decode(self, data: bytes) -> bytes:
            return data

        def flush(self) -> bytes:
            return self._tag

    md_order = MultiDecoder(
        [_AppendOnFlush(b"3"), _AppendOnFlush(b"2"), _AppendOnFlush(b"1")]
    )
    assert b"".join(md_order._iter_flush(65_536)) == b"123"


@pytest.mark.anyio
@pytest.mark.parametrize("encoding", ["gzip", "deflate", "br", "zstd"])
async def test_pr56a_huge_chunk_size_bounded_memory_and_no_overflow(
    encoding: str,
) -> None:
    payload = b"hello world"
    compressed = _compress_small(encoding, payload)
    headers = {"Content-Encoding": encoding}

    # Huge chunk_size (100 MB) must not pre-allocate 95 MB for an 11-byte payload.
    tracemalloc.start()
    try:
        r_big = httpx.Response(
            200, headers=headers, stream=httpx.ByteStream(compressed)
        )
        chunks = list(r_big.iter_bytes(chunk_size=100_000_000))
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert chunks == [payload]
    assert peak < 2 * 1024 * 1024

    # Huge chunk_size > C ssize_t (10**20) must not raise OverflowError (Sync & Async).
    r_huge_sync = httpx.Response(
        200, headers=headers, stream=httpx.ByteStream(compressed)
    )
    assert list(r_huge_sync.iter_bytes(chunk_size=10**20)) == [payload]

    r_huge_async = httpx.Response(
        200, headers=headers, content=_aiter_chunks([compressed])
    )
    assert [c async for c in r_huge_async.aiter_bytes(chunk_size=10**20)] == [payload]


def test_pr56a_direct_decoder_iter_decode_bounds_max_length() -> None:
    # Direct _iter_decode callers with max_length > cap or <= 0 stay safe & bounded.
    gz_wire = gzip.compress(b"g" * 1024)
    df_wire = zlib.compress(b"d" * 1024)
    br_wire = bytes(brotli.compress(b"b" * 1024))
    zs_wire = bytes(zstandard.ZstdCompressor().compress(b"z" * 1024))

    for bad_limit in (0, -5, 10**20):
        assert b"".join(GZipDecoder()._iter_decode(gz_wire, bad_limit)) == b"g" * 1024
        assert b"".join(DeflateDecoder()._iter_decode(df_wire, bad_limit)) == (
            b"d" * 1024
        )
        assert b"".join(BrotliDecoder()._iter_decode(br_wire, bad_limit)) == b"b" * 1024
        assert b"".join(ZStandardDecoder()._iter_decode(zs_wire, bad_limit)) == (
            b"z" * 1024
        )
        md = MultiDecoder([GZipDecoder()])
        assert b"".join(md._iter_decode(gz_wire, bad_limit)) == b"g" * 1024
        assert list(md._iter_flush(bad_limit)) == []
