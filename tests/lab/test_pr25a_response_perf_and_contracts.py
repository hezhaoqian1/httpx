from __future__ import annotations

import contextlib
import gzip
import typing

import pytest

import httpx
from httpx._content import ByteStream
from httpx._decoders import ContentDecoder, IdentityDecoder, LineDecoder


class _TrackingHeaders(httpx.Headers):
    def __init__(
        self,
        headers: httpx._types.HeaderTypes | None = None,
        encoding: str | None = None,
    ) -> None:
        super().__init__(headers, encoding=encoding)
        self.setdefault_calls: list[tuple[str, str]] = []

    def setdefault(self, key: str, default: str = "") -> str:
        self.setdefault_calls.append((key, default))
        return super().setdefault(key, default)


class _CustomByteStream(ByteStream):
    def __init__(self, stream: bytes) -> None:
        super().__init__(stream)
        self.iter_called = False
        self.close_called = False

    def __iter__(self) -> typing.Iterator[bytes]:
        self.iter_called = True
        yield self._stream

    def close(self) -> None:
        self.close_called = True


class _UpperDecoder(ContentDecoder):
    def decode(self, data: bytes) -> bytes:
        return data.upper()

    def flush(self) -> bytes:
        return b""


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
# 1. Response.__init__() Buffered Fast Path & State Parity
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr25a_buffered_init_state_parity_and_immutability() -> None:
    src = bytearray(b"hello")
    resp_bytes = httpx.Response(
        200, headers={"X-A": "1"}, content=typing.cast(bytes, src)
    )
    src[:] = b"XXXXX"
    assert resp_bytes.content == b"hello"
    assert type(resp_bytes.content) is bytes
    assert resp_bytes.is_closed is True
    assert resp_bytes.is_stream_consumed is True
    assert resp_bytes.num_bytes_downloaded == 0
    assert resp_bytes.headers["x-a"] == "1"
    assert resp_bytes.headers["content-length"] == "5"
    assert not hasattr(resp_bytes, "_decoder")
    assert isinstance(resp_bytes._get_content_decoder(), IdentityDecoder)
    assert list(resp_bytes.iter_bytes()) == [b"hello"]
    assert [c async for c in resp_bytes.aiter_bytes()] == [b"hello"]
    with pytest.raises(httpx.StreamConsumed):
        list(resp_bytes.iter_raw())
    with pytest.raises(httpx.StreamConsumed):
        _ = [c async for c in resp_bytes.aiter_raw()]
    with pytest.raises(RuntimeError):
        _ = resp_bytes.elapsed

    resp_json = httpx.Response(200, json={"ok": True, "id": 42})
    assert resp_json.json() == {"ok": True, "id": 42}
    assert resp_json.headers["content-type"] == "application/json"
    assert resp_json.headers["content-length"] == str(len(resp_json.content))
    assert resp_json.is_closed is True
    assert resp_json.is_stream_consumed is True
    assert resp_json.num_bytes_downloaded == 0

    resp_text = httpx.Response(200, text="hello world")
    assert resp_text.text == "hello world"
    assert resp_text.headers["content-type"] == "text/plain; charset=utf-8"
    assert resp_text.headers["content-length"] == "11"

    resp_html = httpx.Response(200, html="<p>hi</p>")
    assert resp_html.text == "<p>hi</p>"
    assert resp_html.headers["content-type"] == "text/html; charset=utf-8"

    resp_empty = httpx.Response(200)
    assert resp_empty.content == b""
    assert resp_empty.is_closed is True
    assert resp_empty.is_stream_consumed is True
    assert "content-length" not in resp_empty.headers

    # Plain ByteStream instance uses fast path cleanly
    direct_bs = httpx.Response(200, content=ByteStream(b"direct"))
    assert direct_bs.content == b"direct"
    assert direct_bs.is_closed is True
    assert direct_bs.is_stream_consumed is True

    # ByteStream subclass remains streaming (PR-42A / PR-44H) until explicitly read()
    custom_bs = _CustomByteStream(b"custom-bs")
    resp_custom_bs = httpx.Response(200, content=custom_bs)
    assert resp_custom_bs.is_stream_consumed is False
    assert resp_custom_bs.is_closed is False
    assert resp_custom_bs.read() == b"custom-bs"
    assert resp_custom_bs.content == b"custom-bs"
    assert custom_bs.iter_called is True
    assert custom_bs.close_called is True

    # ByteStream with non-bytes _stream MUST fall back to self.read() for immutability
    mut_bs = ByteStream(b"")
    backing = bytearray(b"mutable")
    mut_bs._stream = backing  # type: ignore[assignment]
    resp_mut_bs = httpx.Response(200, content=mut_bs)
    backing[:] = b"CHANGED"
    assert resp_mut_bs.content == b"mutable"
    assert type(resp_mut_bs.content) is bytes

    # Streaming content remains unread
    resp_stream = httpx.Response(200, content=iter([b"a", b"b"]))
    assert resp_stream.is_closed is False
    assert resp_stream.is_stream_consumed is False
    assert resp_stream.read() == b"ab"


# ---------------------------------------------------------------------------
# 2. Compression & Content-Encoding Preservation in Response.__init__()
# ---------------------------------------------------------------------------


def test_pr25a_compressed_response_decompresses_across_header_variants() -> None:
    plain = b"compressed payload line 1\nline 2"
    gz = gzip.compress(plain)

    # Standard ASCII headers with Content-Encoding
    r1 = httpx.Response(200, headers={"Content-Encoding": "gzip"}, content=gz)
    assert r1.content == plain

    # Case-insensitive & non-first header entry
    r2 = httpx.Response(
        200,
        headers=[("X-First", "1"), ("CONTENT-ENCODING", "gzip")],
        content=gz,
    )
    assert r2.content == plain

    # Explicit ASCII-compatible encoding (iso-8859-1) with Content-Encoding
    r3 = httpx.Response(
        200,
        headers=httpx.Headers({"Content-Encoding": "gzip"}, encoding="iso-8859-1"),
        content=gz,
    )
    assert r3.content == plain

    # Non-ASCII explicit encoding (utf-16) WITH Content-Encoding
    r4 = httpx.Response(
        200,
        headers=httpx.Headers({"Content-Encoding": "gzip"}, encoding="utf-16"),
        content=gz,
    )
    assert r4.content == plain

    # Non-ASCII explicit encoding (utf-16) WITHOUT Content-Encoding
    r5 = httpx.Response(
        200,
        headers=httpx.Headers({"X-A": "1"}, encoding="utf-16"),
        content=b"plain-utf16-headers",
    )
    assert r5.content == b"plain-utf16-headers"
    assert r5.headers.encoding == "utf-16"
    assert r5.headers["content-length"] == str(len(b"plain-utf16-headers"))

    # Subclass injecting Content-Encoding in _prepare() even when headers=None
    class _InjectGzipResponse(httpx.Response):
        def _prepare(self, default_headers: dict[str, str]) -> None:
            self.headers["Content-Encoding"] = "gzip"
            super()._prepare(default_headers)

    r6 = _InjectGzipResponse(200, content=gz)
    assert r6.content == plain

    # Subclass replacing self.headers with a custom Headers subclass
    class _CustomHeadersResponse(httpx.Response):
        def _prepare(self, default_headers: dict[str, str]) -> None:
            self.headers = _TrackingHeaders(self.headers)
            super()._prepare(default_headers)

    r7 = _CustomHeadersResponse(200, headers={"Content-Encoding": "gzip"}, content=gz)
    assert r7.content == plain
    assert isinstance(r7.headers, _TrackingHeaders)

    r8 = _CustomHeadersResponse(200, headers={"X-A": "1"}, content=b"ok")
    assert r8.content == b"ok"
    assert isinstance(r8.headers, _TrackingHeaders)
    assert ("Content-Length", "2") in r8.headers.setdefault_calls


# ---------------------------------------------------------------------------
# 3. Response Subclass & Instance-Dict Shadowing Contracts in __init__()
# ---------------------------------------------------------------------------


def test_pr25a_response_subclass_and_instance_shadowing_init() -> None:
    # Plain subclass without overrides still works cleanly (uses fast path)
    class _PlainSub(httpx.Response):
        tag = "plain"

    plain_sub = _PlainSub(200, content=b"plain-sub")
    assert plain_sub.content == b"plain-sub"
    assert plain_sub.is_closed is True
    assert plain_sub.is_stream_consumed is True
    assert plain_sub.tag == "plain"

    # Class-level read() override
    read_calls = 0

    class _ReadSub(httpx.Response):
        def read(self) -> bytes:
            nonlocal read_calls
            read_calls += 1
            return super().read()

    assert _ReadSub(200, content=b"abc").content == b"abc"
    assert read_calls == 1

    # Class-level close() override
    close_calls = 0

    class _CloseSub(httpx.Response):
        def close(self) -> None:
            nonlocal close_calls
            close_calls += 1
            super().close()

    assert _CloseSub(200, content=b"abc").content == b"abc"
    assert close_calls == 1

    # Class-level iter_bytes() override
    iter_bytes_calls = 0

    class _IterBytesSub(httpx.Response):
        def iter_bytes(self, chunk_size: int | None = None) -> typing.Iterator[bytes]:
            nonlocal iter_bytes_calls
            iter_bytes_calls += 1
            yield b"from-iter-bytes"

    assert _IterBytesSub(200, content=b"ignored").content == b"from-iter-bytes"
    assert iter_bytes_calls == 1

    # Class-level iter_raw() override
    iter_raw_calls = 0

    class _IterRawSub(httpx.Response):
        def iter_raw(self, chunk_size: int | None = None) -> typing.Iterator[bytes]:
            nonlocal iter_raw_calls
            iter_raw_calls += 1
            yield b"from-iter-raw"

    assert _IterRawSub(200, content=b"ignored").content == b"from-iter-raw"
    assert iter_raw_calls == 1

    # Class-level _get_content_decoder() override
    class _DecoderSub(httpx.Response):
        def _get_content_decoder(self) -> ContentDecoder:
            return _UpperDecoder()

    assert _DecoderSub(200, content=b"hello").content == b"HELLO"

    # Instance-level shadowing before super().__init__()
    inst_read_calls = 0

    class _InstanceShadowReadSub(httpx.Response):
        def __init__(self) -> None:
            def _custom_read() -> bytes:
                nonlocal inst_read_calls
                inst_read_calls += 1
                self._content = b"shadow-read"
                self.is_stream_consumed = True
                self.is_closed = True
                return self._content

            self.read = _custom_read  # type: ignore[method-assign]
            super().__init__(200, content=b"original")

    assert _InstanceShadowReadSub().content == b"shadow-read"
    assert inst_read_calls == 1

    class _PresetContentSub(httpx.Response):
        def __init__(self) -> None:
            self._content = b"preset"
            super().__init__(200, content=b"ignored")

    assert _PresetContentSub().content == b"preset"

    class _PresetDecoderSub(httpx.Response):
        def __init__(self) -> None:
            self._decoder: ContentDecoder = _UpperDecoder()
            super().__init__(200, content=b"hello")

    assert _PresetDecoderSub().content == b"HELLO"


# ---------------------------------------------------------------------------
# 4. Response._prepare() ASCII Fast Path, Fallback & RFC 9112 §6.3 Mutual Exclusion
# ---------------------------------------------------------------------------


def test_pr25a_response_prepare_fastpath_fallback_and_cl_te_exclusion() -> None:
    # Fast path: existing headers are NOT overwritten (setdefault semantics)
    r_existing = httpx.Response(
        200,
        headers={"Content-Type": "application/vnd.custom+json", "Content-Length": "99"},
        json={"ok": True},
    )
    assert r_existing.headers["content-type"] == "application/vnd.custom+json"
    assert r_existing.headers["content-length"] == "99"

    # Fast path: Transfer-Encoding suppresses Content-Length (RFC 9112 §6.3)
    r_te_fast = httpx.Response(
        200,
        headers={"Transfer-Encoding": "chunked"},
        text="hello",
    )
    assert r_te_fast.headers["transfer-encoding"] == "chunked"
    assert "content-length" not in r_te_fast.headers
    assert r_te_fast.headers["content-type"] == "text/plain; charset=utf-8"

    # Fast path: Content-Length suppresses Transfer-Encoding (RFC 9112 §6.3)
    r_cl_fast = httpx.Response(
        200,
        headers={"Content-Length": "5"},
        content=iter([b"hello"]),
    )
    assert r_cl_fast.headers["content-length"] == "5"
    assert "transfer-encoding" not in r_cl_fast.headers

    # Fallback (explicit UTF-16): Transfer-Encoding suppresses Content-Length
    r_te_utf16 = httpx.Response(
        200,
        headers=httpx.Headers({"Transfer-Encoding": "chunked"}, encoding="utf-16"),
        text="hello",
    )
    assert r_te_utf16.headers.encoding == "utf-16"
    assert r_te_utf16.headers["transfer-encoding"] == "chunked"
    assert "content-length" not in r_te_utf16.headers
    assert r_te_utf16.headers["content-type"] == "text/plain; charset=utf-8"

    # Fallback (explicit UTF-16): Content-Length suppresses Transfer-Encoding
    r_cl_utf16 = httpx.Response(
        200,
        headers=httpx.Headers({"Content-Length": "5"}, encoding="utf-16"),
        content=iter([b"hello"]),
    )
    assert r_cl_utf16.headers.encoding == "utf-16"
    assert r_cl_utf16.headers["content-length"] == "5"
    assert "transfer-encoding" not in r_cl_utf16.headers

    # Fallback (custom Headers subclass): CL->TE, TE->CL suppression + setdefault
    r_sub = httpx.Response(200)
    tracked = _TrackingHeaders({"Transfer-Encoding": "chunked"})
    r_sub.headers = tracked
    r_sub._prepare({"Content-Length": "5", "Content-Type": "application/json"})
    assert "content-length" not in tracked
    assert tracked["content-type"] == "application/json"
    assert tracked.setdefault_calls == [("Content-Type", "application/json")]

    tracked2 = _TrackingHeaders({"Content-Length": "5"})
    r_sub.headers = tracked2
    r_sub._prepare({"Transfer-Encoding": "chunked"})
    assert "transfer-encoding" not in tracked2
    assert tracked2.setdefault_calls == []


# ---------------------------------------------------------------------------
# 5. Buffered iter_lines() & aiter_lines() Parity & Contracts
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr25a_iter_lines_and_aiter_lines_linedecoder_parity() -> None:
    samples: list[bytes] = [
        b"",
        b"\n",
        b"\r",
        b"\r\n",
        b"single",
        b"a\nb\nc",
        b"a\nb\nc\n",
        b"a\rb\rc\r",
        b"a\r\nb\r\nc\r\n",
        b"a\r\rb\n\rc\r\n\r",
        b"mixed\nline2\r\nline3\rline4",
        b"invalid\n\xff\xfe\nend",
        # All 10 Unicode line-break characters handled by LineDecoder / str.splitlines()
        "a\nb\rc\x0bd\x0ce\x1cf\x1dg\x1eh\x85i\u2028j\u2029k".encode(),
        "\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029".encode(),
    ]

    for raw in samples:
        # Reference: streaming LineDecoder via chunked stream
        expected_stream = list(
            httpx.Response(200, stream=_ChunkedSyncStream([raw])).iter_lines()
        )
        ld = LineDecoder()
        decoded_str = raw.decode("utf-8", errors="replace")
        expected_ld = (ld.decode(decoded_str) if decoded_str else []) + ld.flush()
        assert expected_stream == expected_ld == decoded_str.splitlines()

        resp = httpx.Response(200, content=raw)
        sync_gen = resp.iter_lines()
        assert isinstance(sync_gen, typing.Generator)
        with contextlib.closing(sync_gen) as it:
            assert list(it) == expected_ld

        async_gen = resp.aiter_lines()
        assert isinstance(async_gen, typing.AsyncGenerator)
        async with contextlib.aclosing(async_gen) as ait:
            assert [line async for line in ait] == expected_ld

    # Unread streaming responses use the streaming LineDecoder path
    s_resp = httpx.Response(200, stream=_ChunkedSyncStream([b"a\r", b"\nb"]))
    assert list(s_resp.iter_lines()) == ["a", "b"]

    a_resp = httpx.Response(200, stream=_ChunkedAsyncStream([b"x\r", b"\ny"]))
    assert [line async for line in a_resp.aiter_lines()] == ["x", "y"]


@pytest.mark.anyio
async def test_pr25a_iter_lines_preserves_encoding_mutability_and_codecs() -> None:
    # MUST NOT populate _text so resp.encoding can still be set afterward (sync)
    r_sync = httpx.Response(200, content=b"caf\xe9\nline2")
    assert list(r_sync.iter_lines()) == ["caf\ufffd", "line2"]
    assert not hasattr(r_sync, "_text")
    r_sync.encoding = "latin-1"
    assert list(r_sync.iter_lines()) == ["café", "line2"]
    assert not hasattr(r_sync, "_text")

    # Once .text IS accessed, buffered iter_lines() reuses cached _text
    assert r_sync.text == "café\nline2"
    assert hasattr(r_sync, "_text")
    assert list(r_sync.iter_lines()) == ["café", "line2"]

    # MUST NOT populate _text (async)
    r_async = httpx.Response(200, content=b"caf\xe9\nline2")
    assert [line async for line in r_async.aiter_lines()] == ["caf\ufffd", "line2"]
    assert not hasattr(r_async, "_text")
    r_async.encoding = "latin-1"
    assert [line async for line in r_async.aiter_lines()] == ["café", "line2"]
    assert r_async.text == "café\nline2"
    assert [line async for line in r_async.aiter_lines()] == ["café", "line2"]

    # Non-ASCII-compatible encoding: BOM-less UTF-16 fallback via TextDecoder
    r_u16 = httpx.Response(200, content="line1\nline2\r\nline3".encode("utf-16-le"))
    r_u16.encoding = "utf-16"
    assert list(r_u16.iter_lines()) == ["line1", "line2", "line3"]
    assert [line async for line in r_u16.aiter_lines()] == ["line1", "line2", "line3"]

    # Empty body with non-ASCII-compatible valid encoding
    r_u16_empty = httpx.Response(200, content=b"")
    r_u16_empty.encoding = "utf-16"
    assert list(r_u16_empty.iter_lines()) == []
    assert [line async for line in r_u16_empty.aiter_lines()] == []

    # Invalid non-text codec MUST still raise LookupError (even on empty body)
    r_bad_codec = httpx.Response(200, content=b"")
    r_bad_codec.encoding = "base64"
    with pytest.raises(LookupError):
        list(r_bad_codec.iter_lines())
    with pytest.raises(LookupError):
        _ = [line async for line in r_bad_codec.aiter_lines()]

    # request_context attaches request to RequestError raised during encoding detection
    req = httpx.Request("GET", "https://example.com/lines")

    def _boom(_data: bytes) -> str:
        raise httpx.DecodingError("detect failed")

    r_err = httpx.Response(200, content=b"abc", request=req, default_encoding=_boom)
    with pytest.raises(httpx.DecodingError) as sync_exc:
        list(r_err.iter_lines())
    assert sync_exc.value.request is req

    with pytest.raises(httpx.DecodingError) as async_exc:
        _ = [line async for line in r_err.aiter_lines()]
    assert async_exc.value.request is req


@pytest.mark.anyio
async def test_pr25a_iter_lines_subclass_and_instance_shadowing_fallbacks() -> None:
    # Sync class-level overrides: iter_text, iter_bytes, iter_raw
    class _IterTextSub(httpx.Response):
        def iter_text(self, chunk_size: int | None = None) -> typing.Iterator[str]:
            yield "sub-text-1\nsub-text-2"

    assert list(_IterTextSub(200, content=b"orig").iter_lines()) == [
        "sub-text-1",
        "sub-text-2",
    ]

    class _IterBytesLineSub(httpx.Response):
        def iter_bytes(self, chunk_size: int | None = None) -> typing.Iterator[bytes]:
            yield b"sub-bytes-1\nsub-bytes-2"

    assert list(_IterBytesLineSub(200, content=b"orig").iter_lines()) == [
        "sub-bytes-1",
        "sub-bytes-2",
    ]

    class _IterRawLineSub(httpx.Response):
        def __init__(self) -> None:
            self.iter_raw_calls = 0
            super().__init__(200, content=b"raw-sub-1\nraw-sub-2")

        def iter_raw(self, chunk_size: int | None = None) -> typing.Iterator[bytes]:
            self.iter_raw_calls += 1
            return super().iter_raw(chunk_size=chunk_size)

    raw_sub = _IterRawLineSub()
    assert raw_sub.iter_raw_calls == 1
    assert list(raw_sub.iter_lines()) == ["raw-sub-1", "raw-sub-2"]

    # Sync instance-dict shadowing: iter_text, iter_bytes, iter_raw
    r_shadow_t = httpx.Response(200, content=b"orig")
    r_shadow_t.iter_text = lambda chunk_size=None: iter(["inst-text\nl2"])  # type: ignore[method-assign]
    assert list(r_shadow_t.iter_lines()) == ["inst-text", "l2"]

    r_shadow_b = httpx.Response(200, content=b"orig")
    r_shadow_b.iter_bytes = lambda chunk_size=None: iter([b"inst-bytes\nl2"])  # type: ignore[method-assign]
    assert list(r_shadow_b.iter_lines()) == ["inst-bytes", "l2"]

    r_shadow_r = httpx.Response(200, content=b"inst-raw\nl2")
    r_shadow_r.iter_raw = r_shadow_r.iter_raw  # type: ignore[method-assign]
    assert "iter_raw" in r_shadow_r.__dict__
    assert list(r_shadow_r.iter_lines()) == ["inst-raw", "l2"]

    # Async class-level overrides: aiter_text, aiter_bytes, aiter_raw
    class _AIterTextSub(httpx.Response):
        async def aiter_text(
            self, chunk_size: int | None = None
        ) -> typing.AsyncIterator[str]:
            yield "asub-text-1\nasub-text-2"

    assert [
        line async for line in _AIterTextSub(200, content=b"orig").aiter_lines()
    ] == [
        "asub-text-1",
        "asub-text-2",
    ]

    class _AIterBytesLineSub(httpx.Response):
        async def aiter_bytes(
            self, chunk_size: int | None = None
        ) -> typing.AsyncIterator[bytes]:
            yield b"asub-bytes-1\nasub-bytes-2"

    assert [
        line async for line in _AIterBytesLineSub(200, content=b"orig").aiter_lines()
    ] == ["asub-bytes-1", "asub-bytes-2"]

    class _AIterRawLineSub(httpx.Response):
        async def aiter_raw(
            self, chunk_size: int | None = None
        ) -> typing.AsyncIterator[bytes]:
            yield b"araw-stream\nl2"

    assert [
        line async for line in _AIterRawLineSub(200, content=b"araw\nl2").aiter_lines()
    ] == ["araw", "l2"]
    assert [
        line
        async for line in _AIterRawLineSub(
            200, stream=_ChunkedAsyncStream([b"unused"])
        ).aiter_lines()
    ] == ["araw-stream", "l2"]

    # Async instance-dict shadowing: aiter_text, aiter_bytes, aiter_raw
    async def _aiter_text_inst(
        chunk_size: int | None = None,
    ) -> typing.AsyncIterator[str]:
        yield "ainst-text\nl2"

    async def _aiter_bytes_inst(
        chunk_size: int | None = None,
    ) -> typing.AsyncIterator[bytes]:
        yield b"ainst-bytes\nl2"

    ar_shadow_t = httpx.Response(200, content=b"orig")
    ar_shadow_t.aiter_text = _aiter_text_inst  # type: ignore[method-assign]
    assert [line async for line in ar_shadow_t.aiter_lines()] == ["ainst-text", "l2"]

    ar_shadow_b = httpx.Response(200, content=b"orig")
    ar_shadow_b.aiter_bytes = _aiter_bytes_inst  # type: ignore[method-assign]
    assert [line async for line in ar_shadow_b.aiter_lines()] == ["ainst-bytes", "l2"]

    ar_shadow_r = httpx.Response(200, content=b"ainst-raw\nl2")
    ar_shadow_r.aiter_raw = ar_shadow_r.aiter_raw  # type: ignore[method-assign]
    assert "aiter_raw" in ar_shadow_r.__dict__
    assert [line async for line in ar_shadow_r.aiter_lines()] == ["ainst-raw", "l2"]
