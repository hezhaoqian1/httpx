from __future__ import annotations

import typing

import pytest

import httpx
from httpx._decoders import IdentityDecoder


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


class _UpperIdentityDecoder(IdentityDecoder):
    def decode(self, data: bytes) -> bytes:
        return data.upper()


class _UpperDecoderResponse(httpx.Response):
    def _get_content_decoder(self) -> IdentityDecoder:
        return _UpperIdentityDecoder()


def test_pr17a_rfc8288_links_case_insensitive_first_wins_and_header_isolation() -> None:
    # Case-insensitive param names (REL -> rel) and URL= hijacking guard
    r_case = httpx.Response(
        200,
        headers={
            "Link": '<https://example.com/p2>; REL="next"; URL="https://evil.example"'
        },
    )
    assert r_case.links == {
        "next": {"url": "https://example.com/p2", "rel": "next"},
    }

    # First occurrence wins for single-occurrence RFC 8288 params
    r_dup = httpx.Response(
        200,
        headers={
            "Link": (
                '<https://example.com/p2>; rel="first"; rel="second"; '
                'TITLE="Keep"; title="Drop"; '
                "TITLE*=UTF-8''KeepStar; title*=UTF-8''DropStar; "
                'TYPE="text/html"; type="text/plain"; '
                'MEDIA="screen"; media="print"'
            )
        },
    )
    assert r_dup.links == {
        "first": {
            "url": "https://example.com/p2",
            "rel": "first",
            "title": "Keep",
            "title*": "UTF-8''KeepStar",
            "type": "text/html",
            "media": "screen",
        }
    }

    # Unclosed '<' or '"' in Link header #1 must NOT bleed into Link header #2
    r_unclosed_angle = httpx.Response(
        200,
        headers=[
            ("Link", "<https://example.com/bad"),
            ("Link", '<https://example.com/good>; rel="next"'),
        ],
    )
    assert r_unclosed_angle.links["next"] == {
        "url": "https://example.com/good",
        "rel": "next",
    }

    r_unclosed_quote = httpx.Response(
        200,
        headers=[
            ("Link", '<https://example.com/bad>; title="unclosed'),
            ("Link", '<https://example.com/good>; rel="prev"'),
        ],
    )
    assert r_unclosed_quote.links["prev"] == {
        "url": "https://example.com/good",
        "rel": "prev",
    }


def test_pr17a_sync_response_fastpath_bytes_and_subclasses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Single bytearray / memoryview chunk must coerce to immutable bytes
    for raw_chunk in (bytearray(b"hello world"), memoryview(b"hello world")):
        r = httpx.Response(200, stream=_OneChunkSyncStream(raw_chunk))
        data = r.read()
        assert type(data) is bytes
        assert data.decode() == "hello world"
        assert data.startswith(b"hello")
        assert data.split() == [b"hello", b"world"]

    # IdentityDecoder subclass must NOT be bypassed by read() or iter_bytes()
    r_dec_read = _UpperDecoderResponse(200, stream=_OneChunkSyncStream(b"hello"))
    assert r_dec_read.read() == b"HELLO"

    r_dec_iter = _UpperDecoderResponse(200, stream=_OneChunkSyncStream(b"hello"))
    assert b"".join(r_dec_iter.iter_bytes()) == b"HELLO"

    # Instance-shadowed iter_raw & iter_bytes must NOT be bypassed
    r_shadow_raw = httpx.Response(200, stream=_OneChunkSyncStream(b"original"))
    monkeypatch.setattr(
        r_shadow_raw, "iter_raw", lambda chunk_size=None: iter([b"SHADOW_RAW"])
    )
    assert r_shadow_raw.read() == b"SHADOW_RAW"

    r_shadow_bytes = httpx.Response(200, stream=_OneChunkSyncStream(b"original"))
    monkeypatch.setattr(
        r_shadow_bytes, "iter_bytes", lambda chunk_size=None: iter([b"SHADOW_BYTES"])
    )
    assert r_shadow_bytes.read() == b"SHADOW_BYTES"

    r_shadow_iter = httpx.Response(200, stream=_OneChunkSyncStream(b"original"))
    monkeypatch.setattr(
        r_shadow_iter, "iter_raw", lambda chunk_size=None: iter([b"SHADOW_ITER"])
    )
    assert b"".join(r_shadow_iter.iter_bytes()) == b"SHADOW_ITER"

    # Headers subclass & instance-shadowed multi_items() must NOT be bypassed by Cookies
    class _InjectedHeaders(httpx.Headers):
        def multi_items(self) -> list[tuple[str, str]]:
            return [("set-cookie", "injected=1; Path=/")]

    resp = httpx.Response(200, request=httpx.Request("GET", "https://example.com/"))
    resp.headers = _InjectedHeaders()
    cookies = httpx.Cookies()
    cookies.extract_cookies(resp)
    assert dict(cookies) == {"injected": "1"}

    resp2 = httpx.Response(200, request=httpx.Request("GET", "https://example.com/"))
    monkeypatch.setattr(
        resp2.headers, "multi_items", lambda: [("set-cookie", "shadow=2; Path=/")]
    )
    cookies2 = httpx.Cookies()
    cookies2.extract_cookies(resp2)
    assert dict(cookies2) == {"shadow": "2"}


@pytest.mark.anyio
async def test_pr17a_async_response_fastpath_bytes_and_subclasses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for raw_chunk in (bytearray(b"async world"), memoryview(b"async world")):
        r = httpx.Response(200, stream=_OneChunkAsyncStream(raw_chunk))
        data = await r.aread()
        assert type(data) is bytes
        assert data.decode() == "async world"
        assert data.startswith(b"async")

    r_dec_read = _UpperDecoderResponse(200, stream=_OneChunkAsyncStream(b"hello"))
    assert await r_dec_read.aread() == b"HELLO"

    r_dec_iter = _UpperDecoderResponse(200, stream=_OneChunkAsyncStream(b"hello"))
    assert b"".join([c async for c in r_dec_iter.aiter_bytes()]) == b"HELLO"

    async def _shadow_aiter(
        chunk_size: int | None = None,
    ) -> typing.AsyncIterator[bytes]:
        yield b"SHADOW_ASYNC"

    r_shadow_read = httpx.Response(200, stream=_OneChunkAsyncStream(b"original"))
    monkeypatch.setattr(r_shadow_read, "aiter_raw", _shadow_aiter)
    assert await r_shadow_read.aread() == b"SHADOW_ASYNC"

    r_shadow_ab = httpx.Response(200, stream=_OneChunkAsyncStream(b"original"))
    monkeypatch.setattr(r_shadow_ab, "aiter_bytes", _shadow_aiter)
    assert await r_shadow_ab.aread() == b"SHADOW_ASYNC"

    r_shadow_iter = httpx.Response(200, stream=_OneChunkAsyncStream(b"original"))
    monkeypatch.setattr(r_shadow_iter, "aiter_raw", _shadow_aiter)
    assert b"".join([c async for c in r_shadow_iter.aiter_bytes()]) == b"SHADOW_ASYNC"


def test_pr17a_headers_update_cross_encoding_replaces_matching_keys() -> None:
    # 1. Explicit UTF-8 updated with UTF-16 transcodes cleanly without corrupting self
    h1 = httpx.Headers(
        {"Content-Type": "text/plain", "X-Keep": "1"},
        encoding="utf-8",
    )
    h2 = httpx.Headers({"Content-Type": "application/json"}, encoding="utf-16")
    h1.update(h2)
    assert h1["Content-Type"] == "application/json"
    assert dict(h1) == {"x-keep": "1", "content-type": "application/json"}
    assert "Content-Type" in h1

    # 2. Non-ASCII key replacement across UTF-8 and ISO-8859-1
    h_u8 = httpx.Headers({"X-Café": "1", "X-Keep": "ok"}, encoding="utf-8")
    h_l1 = httpx.Headers({"X-Café": "2"}, encoding="iso-8859-1")
    h_u8.update(h_l1)
    assert h_u8["X-Café"] == "2"
    assert dict(h_u8) == {"x-keep": "ok", "x-café": "2"}

    # 3. Empty auto-detected Headers updated with UTF-16 Headers
    empty = httpx.Headers()
    empty.update(h2)
    assert empty["Content-Type"] == "application/json"
    assert dict(empty) == {"content-type": "application/json"}

    # 4. Auto-detected ISO-8859-1 updated with UTF-8 re-encodes existing entries cleanly
    h_auto_l1 = httpx.Headers([(b"X-Old", b"caf\xe9"), (b"X-Drop", b"old")])
    h_auto_l1.update(httpx.Headers({"X-Drop": "new", "X-Snow": "☃"}, encoding="utf-8"))
    assert dict(h_auto_l1) == {"x-old": "café", "x-drop": "new", "x-snow": "☃"}

    # 5. Same-encoding ASCII fast path still replaces keys cleanly
    h_ascii = httpx.Headers({"A": "1", "B": "2"})
    h_ascii.update({"a": "3"})
    assert dict(h_ascii) == {"b": "2", "a": "3"}

    # 6. Failed cross-encoding transcode leaves target Headers unchanged (atomic)
    h_strict_ascii = httpx.Headers({"X-A": "1", "X-Keep": "ok"}, encoding="ascii")
    with pytest.raises(UnicodeEncodeError):
        h_strict_ascii.update(httpx.Headers({"X-A": "☃"}, encoding="utf-8"))
    assert dict(h_strict_ascii) == {"x-a": "1", "x-keep": "ok"}
