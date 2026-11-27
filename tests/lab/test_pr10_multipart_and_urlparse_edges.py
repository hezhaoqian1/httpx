from __future__ import annotations

import contextlib
import gzip
import io
import typing
import zlib

import pytest

import httpx
from httpx._multipart import MultipartStream
from httpx._urlparse import FRAG_SAFE, PATH_SAFE, QUERY_SAFE, USERINFO_SAFE, quote

# ---------------------------------------------------------------------------
# Minimal helpers (100% exercised, zero # pragma: no cover)
# ---------------------------------------------------------------------------


class _AlternatingNonSeekableFile(io.BytesIO):
    """Non-seekable IO[bytes] yielding pre-split chunks without supporting seek/tell."""

    def __init__(self, chunks: list[bytes]) -> None:
        super().__init__(b"")
        self._chunk_iter = iter(chunks)

    def seekable(self) -> bool:
        return False

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        raise io.UnsupportedOperation("non-seekable stream")

    def tell(self) -> int:
        raise io.UnsupportedOperation("non-seekable stream")

    def read(self, size: int | None = -1) -> bytes:
        return next(self._chunk_iter, b"")


class _TrackedSyncStream(httpx.SyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks
        self.closed = False

    def __iter__(self) -> typing.Iterator[bytes]:
        yield from self._chunks

    def close(self) -> None:
        self.closed = True


class _TrackedAsyncStream(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks
        self.closed = False

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk

    async def aclose(self) -> None:
        self.closed = True


# ---------------------------------------------------------------------------
# 1. MultipartStream Coalescing, Re-Iteration & Non-Seekable Edges
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr10_multipart_reiteration_mixed_sizes_and_non_seekable() -> None:
    boundary = b"pr10-edge-boundary-abcdef012345"

    # (a) Re-iterating a seekable MultipartStream twice (Sync & Async)
    re_data = {f"k_{i:02d}": f"café-{i:02d}" for i in range(12)}
    re_blob = b"reiterable-payload-" * 500
    re_stream = MultipartStream(
        data=re_data,
        files={"doc": ("doc.bin", io.BytesIO(re_blob), "application/octet-stream")},
        boundary=boundary,
    )
    re_expected_len = re_stream.get_content_length()
    assert re_expected_len is not None

    sync_pass1 = b"".join(list(re_stream))
    sync_pass2 = b"".join(list(re_stream))
    async_pass1 = b"".join([c async for c in re_stream])
    async_pass2 = b"".join([c async for c in re_stream])
    assert sync_pass1 == sync_pass2 == async_pass1 == async_pass2
    assert len(sync_pass1) == re_expected_len

    # (b) 50 Unicode DataFields + 0B + 1B + 64KiB + 192KiB FileFields
    fifty_fields = {f"f_{i:02d}": f"café-日本語-{i:02d}" for i in range(50)}
    exact_64k = bytes(i % 256 for i in range(65536))
    large_192k = bytes((i * 17) % 256 for i in range(192 * 1024))

    def _build_mixed() -> MultipartStream:
        return MultipartStream(
            data=fifty_fields,
            files=[
                ("zero", ("empty.bin", io.BytesIO(b""), "application/octet-stream")),
                ("one", ("one.bin", io.BytesIO(b"X"), "application/octet-stream")),
                (
                    "exact64k",
                    ("64k.bin", io.BytesIO(exact_64k), "application/octet-stream"),
                ),
                (
                    "large192k",
                    ("192k.bin", io.BytesIO(large_192k), "application/octet-stream"),
                ),
            ],
            boundary=boundary,
        )

    ms_sync = _build_mixed()
    ms_async = _build_mixed()
    mixed_len = ms_sync.get_content_length()
    assert mixed_len is not None
    assert int(ms_sync.get_headers()["Content-Length"]) == mixed_len

    sync_chunks = list(ms_sync)
    async_chunks = [c async for c in ms_async]
    assert all(len(c) > 0 for c in sync_chunks)
    assert all(len(c) > 0 for c in async_chunks)
    assert len(sync_chunks) > 2
    assert len(async_chunks) > 2
    assert max(len(c) for c in sync_chunks) < len(large_192k)
    assert max(len(c) for c in async_chunks) < len(large_192k)

    sync_mixed_body = b"".join(sync_chunks)
    async_mixed_body = b"".join(async_chunks)
    assert sync_mixed_body == async_mixed_body
    assert len(sync_mixed_body) == mixed_len

    # (c) Non-seekable stream yielding alternating 1-byte and 32 KiB chunks
    ns_parts = [b"A", b"B" * (32 * 1024), b"C", b"D" * (32 * 1024), b"E"]
    ns_expected = b"".join(ns_parts)
    ns_file_sync = _AlternatingNonSeekableFile(ns_parts)
    assert ns_file_sync.seekable() is False
    ns_stream_sync = MultipartStream(
        data={"tag": "chunked"},
        files=[
            ("empty", ("zero.bin", io.BytesIO(b""), "application/octet-stream")),
            ("live", ("live.bin", ns_file_sync, "application/octet-stream")),
        ],
        boundary=boundary,
    )
    ns_stream_async = MultipartStream(
        data={"tag": "chunked"},
        files=[
            ("empty", ("zero.bin", io.BytesIO(b""), "application/octet-stream")),
            (
                "live",
                (
                    "live.bin",
                    _AlternatingNonSeekableFile(ns_parts),
                    "application/octet-stream",
                ),
            ),
        ],
        boundary=boundary,
    )
    assert ns_stream_sync.get_content_length() is None
    ns_headers = ns_stream_sync.get_headers()
    assert ns_headers["Transfer-Encoding"] == "chunked"
    assert "Content-Length" not in ns_headers

    ns_sync_chunks = list(ns_stream_sync)
    ns_async_chunks = [c async for c in ns_stream_async]
    assert all(len(c) > 0 for c in ns_sync_chunks)
    assert all(len(c) > 0 for c in ns_async_chunks)
    ns_sync_body = b"".join(ns_sync_chunks)
    assert ns_sync_body == b"".join(ns_async_chunks)
    assert ns_expected in ns_sync_body


# ---------------------------------------------------------------------------
# 2. urlparse / ParseResult.copy_with / quote / percent_encoded Edges
# ---------------------------------------------------------------------------


def test_pr10_urlparse_controls_whatwg_quote_and_copy_with_edges() -> None:
    # (a) Control-char error message fidelity (repr + position)
    for ch in ("\x00", "\x09", "\x0a", "\x0d", "\x1f", "\x7f"):
        bad = f"http://example.com/a{ch}b"
        with pytest.raises(httpx.InvalidURL) as exc_info:
            httpx.URL(bad)
        msg = str(exc_info.value)
        assert repr(ch) in msg
        assert f"position {bad.find(ch)}" in msg

    # WHATWG non-ASCII percent-encoding preserved cleanly
    non_ascii = httpx.URL("https://example.com/\x80/\u00a0/\u2028/中")
    assert non_ascii.raw_path == b"/%C2%80/%C2%A0/%E2%80%A8/%E4%B8%AD"
    assert non_ascii.path == "/\x80/\u00a0/\u2028/中"

    # (b) quote() across all safe sets
    for safe_set in (USERINFO_SAFE, PATH_SAFE, QUERY_SAFE, FRAG_SAFE):
        assert quote("", safe=safe_set) == ""
        assert quote("abc-123_.", safe=safe_set) == "abc-123_."
        assert quote("café中", safe=safe_set) == "caf%C3%A9%E4%B8%AD"
        assert quote("%2F/%2f", safe=safe_set).startswith("%2F")
        assert quote("%/%2/%ZZ", safe=safe_set).endswith("%ZZ")

    for strict_safe in ("", "/"):
        assert quote("", safe=strict_safe) == ""
        assert quote("abc-123_.", safe=strict_safe) == "abc-123_."
        assert quote("café中", safe=strict_safe) == "caf%C3%A9%E4%B8%AD"
        assert quote("%2F%2f", safe=strict_safe) == "%2F%2f"
        assert quote("%", safe=strict_safe) == "%25"
        assert quote("%2", safe=strict_safe) == "%252"
        assert quote("%ZZ", safe=strict_safe) == "%25ZZ"

    # (c) URL(existing_url), params override, copy_with(raw_path/query/fragment)
    base = httpx.URL("https://user:pw@example.com:8443/v1/items?a=1#frag")
    copied = httpx.URL(base)
    assert copied == base
    assert copied is not base
    assert str(copied) == str(base)

    with_params = httpx.URL(base, params={"b": "2", "c": "café"})
    assert (
        str(with_params)
        == "https://user:pw@example.com:8443/v1/items?b=2&c=caf%C3%A9#frag"
    )

    rp_plain = base.copy_with(raw_path=b"/v2/plain")
    assert str(rp_plain) == "https://user:pw@example.com:8443/v2/plain#frag"
    assert rp_plain.query == b""

    rp_query = base.copy_with(raw_path=b"/v2/search?q=hello%20world")
    assert (
        str(rp_query)
        == "https://user:pw@example.com:8443/v2/search?q=hello%20world#frag"
    )
    assert rp_query.query == b"q=hello%20world"

    with pytest.raises(httpx.InvalidURL):
        base.copy_with(raw_path=b"/bad\r\npath")

    with_q = base.copy_with(query=b"x=9&y=10")
    assert str(with_q) == "https://user:pw@example.com:8443/v1/items?x=9&y=10#frag"

    with_f = base.copy_with(fragment="sec2")
    assert str(with_f) == "https://user:pw@example.com:8443/v1/items?a=1#sec2"


# ---------------------------------------------------------------------------
# 3. Streaming Empty-Chunk Filtering, Early Break & MultiDecoder Parity
# ---------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("chunk_size", [None, 1, 17, 65536])
async def test_pr10_streaming_empty_chunk_filter_and_early_break(
    chunk_size: int | None,
) -> None:
    text_body = ("alpha-café-日本語-0123456789\n" * 160).encode("utf-8")
    raw_chunks = [
        b"",
        text_body[:1],
        b"",
        text_body[1:2],
        text_body[2:15],
        b"",
        text_body[15:2048],
        b"",
        text_body[2048:],
        b"",
    ]

    # Full reads: iter_raw / iter_bytes / iter_text (Sync vs Async)
    s_raw_stream = _TrackedSyncStream(raw_chunks)
    a_raw_stream = _TrackedAsyncStream(raw_chunks)
    sr_raw = httpx.Response(200, stream=s_raw_stream)
    ar_raw = httpx.Response(200, stream=a_raw_stream)
    s_raw_out = list(sr_raw.iter_raw(chunk_size=chunk_size))
    a_raw_out = [c async for c in ar_raw.aiter_raw(chunk_size=chunk_size)]
    assert s_raw_out == a_raw_out
    assert all(len(c) > 0 for c in s_raw_out)
    assert b"".join(s_raw_out) == text_body
    assert sr_raw.num_bytes_downloaded == ar_raw.num_bytes_downloaded == len(text_body)
    assert s_raw_stream.closed is True and a_raw_stream.closed is True

    s_bytes_stream = _TrackedSyncStream(raw_chunks)
    a_bytes_stream = _TrackedAsyncStream(raw_chunks)
    sr_bytes = httpx.Response(200, stream=s_bytes_stream)
    ar_bytes = httpx.Response(200, stream=a_bytes_stream)
    s_bytes_out = list(sr_bytes.iter_bytes(chunk_size=chunk_size))
    a_bytes_out = [c async for c in ar_bytes.aiter_bytes(chunk_size=chunk_size)]
    assert s_bytes_out == a_bytes_out
    assert all(len(c) > 0 for c in s_bytes_out)
    assert b"".join(s_bytes_out) == text_body
    assert s_bytes_stream.closed is True and a_bytes_stream.closed is True

    s_text_stream = _TrackedSyncStream(raw_chunks)
    a_text_stream = _TrackedAsyncStream(raw_chunks)
    sr_text = httpx.Response(
        200,
        headers={"Content-Type": "text/plain; charset=utf-8"},
        stream=s_text_stream,
    )
    ar_text = httpx.Response(
        200,
        headers={"Content-Type": "text/plain; charset=utf-8"},
        stream=a_text_stream,
    )
    s_text_out = list(sr_text.iter_text(chunk_size=chunk_size))
    a_text_out = [c async for c in ar_text.aiter_text(chunk_size=chunk_size)]
    assert s_text_out == a_text_out
    assert all(len(c) > 0 for c in s_text_out)
    assert "".join(s_text_out) == text_body.decode("utf-8")
    assert s_text_stream.closed is True and a_text_stream.closed is True

    # Deterministic stream close on early break
    s_early_stream = _TrackedSyncStream(raw_chunks)
    sr_early = httpx.Response(200, stream=s_early_stream)
    s_it = sr_early.iter_bytes(chunk_size=chunk_size)
    assert isinstance(s_it, typing.Generator)
    with contextlib.closing(s_it) as it:
        first_s = next(it)
        assert len(first_s) > 0
    assert s_early_stream.closed is True and sr_early.is_closed is True

    a_early_stream = _TrackedAsyncStream(raw_chunks)
    ar_early = httpx.Response(200, stream=a_early_stream)
    a_it = ar_early.aiter_bytes(chunk_size=chunk_size)
    assert isinstance(a_it, typing.AsyncGenerator)
    async with contextlib.aclosing(a_it) as ait:
        first_a = await ait.__anext__()
        assert len(first_a) > 0
    assert a_early_stream.closed is True and ar_early.is_closed is True


@pytest.mark.anyio
@pytest.mark.parametrize("chunk_size", [None, 31])
async def test_pr10_multidecoder_gzip_deflate_streaming_parity(
    chunk_size: int | None,
) -> None:
    plain = ("multi-layer-café-日本語-0123456789abcdef\r\n" * 300).encode("utf-8")
    # Server encodes gzip first, then deflate outer layer -> "gzip, deflate"
    gzipped = gzip.compress(plain, compresslevel=6)
    wire = zlib.compress(gzipped, level=6)
    wire_chunks = [b"", wire[:5], wire[5:19], b"", wire[19:256], wire[256:], b""]

    s_stream = _TrackedSyncStream(wire_chunks)
    a_stream = _TrackedAsyncStream(wire_chunks)
    s_resp = httpx.Response(
        200,
        headers={"Content-Encoding": "gzip, deflate"},
        stream=s_stream,
    )
    a_resp = httpx.Response(
        200,
        headers={"Content-Encoding": "gzip, deflate"},
        stream=a_stream,
    )

    s_chunks = list(s_resp.iter_bytes(chunk_size=chunk_size))
    a_chunks = [c async for c in a_resp.aiter_bytes(chunk_size=chunk_size)]

    assert s_chunks == a_chunks
    assert all(len(c) > 0 for c in s_chunks)
    assert b"".join(s_chunks) == plain
    assert s_resp.num_bytes_downloaded == a_resp.num_bytes_downloaded == len(wire)
    assert s_stream.closed is True and a_stream.closed is True
