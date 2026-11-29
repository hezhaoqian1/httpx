from __future__ import annotations

import contextlib
import typing

import pytest

import httpx


class _ChunkedSyncStream(httpx.SyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    def __iter__(self) -> typing.Iterator[bytes]:
        yield from self._chunks


class _ChunkedAsyncStream(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk


# ---------------------------------------------------------------------------
# 1. Differential parity: buffered vs streaming iter_text / aiter_text
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr31d_buffered_iter_text_differential_parity_all_codecs() -> None:
    samples: list[tuple[bytes, str | None]] = [
        (b"", None),
        (b"hello world", None),
        ("h\u00e9llo \U0001f30d \u4e16\u754c \u2014 caf\u00e9\nline2".encode(), None),
        (b"bad-\xff-\xfe-bytes", None),
        (b"trailing-\xe2\x82", None),
        (b"\xef\xbb\xbf", "utf-8-sig"),
        (b"\xef\xbb\xbf" + "hello \U0001f680".encode(), "utf-8-sig"),
        ("bomless-u16-\u4e16\u754c".encode("utf-16-le"), "utf-16"),
        ("bomless-u32-\U0001f30d!".encode("utf-32-le"), "utf-32"),
        ("caf\u00e9\xe0\xe8".encode("latin-1"), "latin-1"),
        ("\u65e5\u672c\u8a9e\u30c6\u30b9\u30c8".encode("shift_jis"), "shift_jis"),
        ("\u20ac100\u2014ok".encode("cp1252"), "cp1252"),
    ]
    chunk_sizes: tuple[int | None, ...] = (None, 1, 3, 7, 128, 10000)

    for raw, enc in samples:
        headers = (
            {"Content-Type": f"text/plain; charset={enc}"} if enc is not None else None
        )
        buffered = httpx.Response(200, headers=headers, content=raw)
        assert hasattr(buffered, "_content")
        assert not hasattr(buffered, "_text")

        for chunk_size in chunk_sizes:
            # Split raw across 2 stream chunks to compare against streaming oracle
            mid = len(raw) // 2
            stream_chunks = [raw[:mid], raw[mid:]] if raw else [b""]

            stream_sync = httpx.Response(
                200, headers=headers, stream=_ChunkedSyncStream(stream_chunks)
            )
            stream_async = httpx.Response(
                200, headers=headers, stream=_ChunkedAsyncStream(stream_chunks)
            )

            expected_sync = list(stream_sync.iter_text(chunk_size=chunk_size))
            expected_async = [
                part async for part in stream_async.aiter_text(chunk_size=chunk_size)
            ]

            sync_gen = buffered.iter_text(chunk_size=chunk_size)
            assert isinstance(sync_gen, typing.Generator)
            with contextlib.closing(sync_gen) as it:
                actual_sync = list(it)

            async_gen = buffered.aiter_text(chunk_size=chunk_size)
            assert isinstance(async_gen, typing.AsyncGenerator)
            async with contextlib.aclosing(async_gen) as ait:
                actual_async = [part async for part in ait]

            assert actual_sync == actual_async
            if chunk_size is None:
                # For chunk_size=None, non-empty chunks join to exact decoded text
                assert all(actual_sync)
                assert "".join(actual_sync) == "".join(expected_sync)
                assert "".join(actual_async) == "".join(expected_async)
            else:
                assert actual_sync == expected_sync
                assert actual_async == expected_async

            # Buffered iter_text/aiter_text MUST NOT populate _text
            assert not hasattr(buffered, "_text")

    # Exact boundary chunk_size == len(text)
    r_exact = httpx.Response(200, content=b"1234567")
    assert list(r_exact.iter_text(chunk_size=7)) == ["1234567"]
    assert [c async for c in r_exact.aiter_text(chunk_size=7)] == ["1234567"]


# ---------------------------------------------------------------------------
# 2. Encoding mutability, callable default_encoding, codecs, request_context
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr31d_encoding_mutability_codecs_and_request_context() -> None:
    # (a) Mutating .encoding between calls works because _text is NOT cached
    r_mut = httpx.Response(200, content=b"caf\xe9")
    assert list(r_mut.iter_text()) == ["caf\ufffd"]
    assert [c async for c in r_mut.aiter_text()] == ["caf\ufffd"]
    assert not hasattr(r_mut, "_text")

    r_mut.encoding = "latin-1"
    assert list(r_mut.iter_text(chunk_size=2)) == ["ca", "f\u00e9"]
    assert [c async for c in r_mut.aiter_text(chunk_size=2)] == ["ca", "f\u00e9"]
    assert not hasattr(r_mut, "_text")

    # Accessing .text caches _text, which subsequent iter_text/aiter_text reuse
    assert r_mut.text == "caf\u00e9"
    assert hasattr(r_mut, "_text")
    assert list(r_mut.iter_text()) == ["caf\u00e9"]
    assert [c async for c in r_mut.aiter_text()] == ["caf\u00e9"]

    # (b) Callable default_encoding works for buffered iter_text & aiter_text
    r_det = httpx.Response(
        200, content=b"caf\xe9", default_encoding=lambda _b: "latin-1"
    )
    assert list(r_det.iter_text()) == ["caf\u00e9"]
    assert [c async for c in r_det.aiter_text()] == ["caf\u00e9"]

    # (c) Non-text codec raises LookupError on both empty & non-empty content
    for raw in (b"", b"hello"):
        r_bad = httpx.Response(200, content=raw)
        r_bad.encoding = "hex"
        with pytest.raises(LookupError):
            list(r_bad.iter_text())
        with pytest.raises(LookupError):
            _ = [c async for c in r_bad.aiter_text()]

    # (d) request_context attaches request on DecodingError (and None leaves unset)
    req = httpx.Request("GET", "https://example.test/text")

    def _boom(_data: bytes) -> str:
        raise httpx.DecodingError("detect failed")

    r_with_req = httpx.Response(
        200, content=b"abc", request=req, default_encoding=_boom
    )
    with pytest.raises(httpx.DecodingError) as sync_exc:
        list(r_with_req.iter_text())
    assert sync_exc.value.request is req

    with pytest.raises(httpx.DecodingError) as async_exc:
        _ = [c async for c in r_with_req.aiter_text()]
    assert async_exc.value.request is req

    r_no_req = httpx.Response(200, content=b"abc", default_encoding=_boom)
    with pytest.raises(httpx.DecodingError) as no_req_sync:
        list(r_no_req.iter_text())
    assert no_req_sync.value._request is None

    with pytest.raises(httpx.DecodingError) as no_req_async:
        _ = [c async for c in r_no_req.aiter_text()]
    assert no_req_async.value._request is None


# ---------------------------------------------------------------------------
# 3. chunk_size <= 0 validation, streaming StreamConsumed, & subclass guards
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr31d_chunk_size_validation_streaming_and_subclass_fallbacks() -> None:
    # (a) chunk_size <= 0 raises ValueError eagerly (even before bad codec lookup)
    for bad_size in (0, -1, -100):
        r_buf_bad_codec = httpx.Response(200, content=b"hello")
        r_buf_bad_codec.encoding = "hex"
        with pytest.raises(ValueError, match="chunk_size must be a positive integer"):
            list(r_buf_bad_codec.iter_text(chunk_size=bad_size))
        with pytest.raises(ValueError, match="chunk_size must be a positive integer"):
            _ = [c async for c in r_buf_bad_codec.aiter_text(chunk_size=bad_size)]

        r_unbuf_s = httpx.Response(200, stream=_ChunkedSyncStream([b"hello"]))
        with pytest.raises(ValueError, match="chunk_size must be a positive integer"):
            list(r_unbuf_s.iter_text(chunk_size=bad_size))

        r_unbuf_a = httpx.Response(200, stream=_ChunkedAsyncStream([b"hello"]))
        with pytest.raises(ValueError, match="chunk_size must be a positive integer"):
            _ = [c async for c in r_unbuf_a.aiter_text(chunk_size=bad_size)]

    # (b) Unread streaming responses still use streaming path & raise StreamConsumed
    r_stream_s = httpx.Response(200, stream=_ChunkedSyncStream([b"a", b"b"]))
    assert not hasattr(r_stream_s, "_content")
    assert list(r_stream_s.iter_text()) == ["a", "b"]
    with pytest.raises(httpx.StreamConsumed):
        list(r_stream_s.iter_text())

    r_stream_a = httpx.Response(200, stream=_ChunkedAsyncStream([b"x", b"y"]))
    assert not hasattr(r_stream_a, "_content")
    assert [c async for c in r_stream_a.aiter_text()] == ["x", "y"]
    with pytest.raises(httpx.StreamConsumed):
        _ = [c async for c in r_stream_a.aiter_text()]

    # (c) Sync class-level overrides & instance-dict shadowing bypass fast path
    class _IterBytesSub(httpx.Response):
        def iter_bytes(self, chunk_size: int | None = None) -> typing.Iterator[bytes]:
            yield b"sub-bytes"

    assert list(_IterBytesSub(200, content=b"orig").iter_text()) == ["sub-bytes"]

    class _IterRawSub(httpx.Response):
        def __init__(self) -> None:
            self.iter_raw_calls = 0
            super().__init__(200, content=b"sub-raw")

        def iter_raw(self, chunk_size: int | None = None) -> typing.Iterator[bytes]:
            self.iter_raw_calls += 1
            return super().iter_raw(chunk_size=chunk_size)

    raw_sub = _IterRawSub()
    assert raw_sub.iter_raw_calls == 1
    assert list(raw_sub.iter_text(chunk_size=3)) == ["sub", "-ra", "w"]

    r_shadow_b = httpx.Response(200, content=b"orig")
    r_shadow_b.iter_bytes = lambda chunk_size=None: iter([b"inst-bytes"])  # type: ignore[method-assign]
    assert list(r_shadow_b.iter_text()) == ["inst-bytes"]

    r_shadow_r = httpx.Response(200, content=b"inst-raw")
    r_shadow_r.iter_raw = r_shadow_r.iter_raw  # type: ignore[method-assign]
    assert list(r_shadow_r.iter_text()) == ["inst-raw"]

    # (d) Async class-level overrides & instance-dict shadowing bypass fast path
    class _AIterBytesSub(httpx.Response):
        async def aiter_bytes(
            self, chunk_size: int | None = None
        ) -> typing.AsyncIterator[bytes]:
            yield b"asub-bytes"

    assert [c async for c in _AIterBytesSub(200, content=b"orig").aiter_text()] == [
        "asub-bytes"
    ]

    class _AIterRawSub(httpx.Response):
        async def aiter_raw(
            self, chunk_size: int | None = None
        ) -> typing.AsyncIterator[bytes]:
            yield b"asub-raw"

    assert [c async for c in _AIterRawSub(200, content=b"araw").aiter_text(2)] == [
        "ar",
        "aw",
    ]
    assert [
        c
        async for c in _AIterRawSub(
            200, stream=_ChunkedAsyncStream([b"unused"])
        ).aiter_text()
    ] == ["asub-raw"]

    async def _aiter_bytes_inst(
        chunk_size: int | None = None,
    ) -> typing.AsyncIterator[bytes]:
        yield b"ainst-bytes"

    ar_shadow_b = httpx.Response(200, content=b"orig")
    ar_shadow_b.aiter_bytes = _aiter_bytes_inst  # type: ignore[method-assign]
    assert [c async for c in ar_shadow_b.aiter_text()] == ["ainst-bytes"]

    ar_shadow_r = httpx.Response(200, content=b"ainst-raw")
    ar_shadow_r.aiter_raw = ar_shadow_r.aiter_raw  # type: ignore[method-assign]
    assert [c async for c in ar_shadow_r.aiter_text()] == ["ainst-raw"]


@pytest.mark.anyio
async def test_pr31d_empty_content_disallowed_codecs_raise_lookup_error() -> None:
    """
    Buffered text / iter_text() / aiter_text() / iter_lines() / aiter_lines()
    must reject disallowed codecs ('undefined', 'idna', 'punycode') with
    LookupError on both empty and non-empty content.
    """
    for codec in ("undefined", "idna", "punycode"):
        for payload in (b"", b"hello"):
            r = httpx.Response(200, content=payload)
            r.encoding = codec
            with pytest.raises(LookupError):
                _ = r.text
            with pytest.raises(LookupError):
                list(r.iter_text())
            with pytest.raises(LookupError):
                [c async for c in r.aiter_text()]
            with pytest.raises(LookupError):
                list(r.iter_lines())
            with pytest.raises(LookupError):
                [line async for line in r.aiter_lines()]
