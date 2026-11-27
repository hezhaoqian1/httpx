from __future__ import annotations

import gzip
import typing
from http.cookiejar import CookieJar

import pytest

import httpx
from httpx._decoders import ByteChunker, LineDecoder, TextChunker

# ---------------------------------------------------------------------------
# Helpers (minimal, 100% exercised, zero # pragma: no cover)
# ---------------------------------------------------------------------------


class _SyncChunks(httpx.SyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    def __iter__(self) -> typing.Iterator[bytes]:
        yield from self._chunks


class _AsyncChunks(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk


# ---------------------------------------------------------------------------
# 1. Custom Response Subclass Override Preservation (Sync & Async)
# ---------------------------------------------------------------------------


class _OverrideIterBytesResponse(httpx.Response):
    def __init__(self, *args: typing.Any, **kwargs: typing.Any) -> None:
        super().__init__(*args, **kwargs)
        self.override_calls = 0

    def iter_bytes(self, chunk_size: int | None = None) -> typing.Iterator[bytes]:
        self.override_calls += 1
        for chunk in super().iter_bytes(chunk_size=chunk_size):
            yield chunk.upper()

    async def aiter_bytes(
        self, chunk_size: int | None = None
    ) -> typing.AsyncIterator[bytes]:
        self.override_calls += 1
        async for chunk in super().aiter_bytes(chunk_size=chunk_size):
            yield chunk.upper()


class _OverrideIterRawResponse(httpx.Response):
    def __init__(self, *args: typing.Any, **kwargs: typing.Any) -> None:
        super().__init__(*args, **kwargs)
        self.override_calls = 0

    def iter_raw(self, chunk_size: int | None = None) -> typing.Iterator[bytes]:
        self.override_calls += 1
        for chunk in super().iter_raw(chunk_size=chunk_size):
            yield chunk + b"!"

    async def aiter_raw(
        self, chunk_size: int | None = None
    ) -> typing.AsyncIterator[bytes]:
        self.override_calls += 1
        async for chunk in super().aiter_raw(chunk_size=chunk_size):
            yield chunk + b"!"


@pytest.mark.anyio
async def test_contract_response_subclass_overrides_iter_bytes_and_iter_raw() -> None:
    # Subclass overriding iter_bytes / aiter_bytes
    r_sync_bytes = _OverrideIterBytesResponse(
        200, stream=_SyncChunks([b"hello ", b"world"])
    )
    assert r_sync_bytes.read() == b"HELLO WORLD"
    assert r_sync_bytes.override_calls == 1
    assert r_sync_bytes.is_closed is True

    r_async_bytes = _OverrideIterBytesResponse(
        200, stream=_AsyncChunks([b"hello ", b"world"])
    )
    assert await r_async_bytes.aread() == b"HELLO WORLD"
    assert r_async_bytes.override_calls == 1
    assert r_async_bytes.is_closed is True

    # Subclass overriding iter_raw / aiter_raw
    r_sync_raw = _OverrideIterRawResponse(200, stream=_SyncChunks([b"hello", b"world"]))
    assert r_sync_raw.read() == b"hello!world!"
    assert r_sync_raw.override_calls == 1
    assert r_sync_raw.is_closed is True

    r_async_raw = _OverrideIterRawResponse(
        200, stream=_AsyncChunks([b"hello", b"world"])
    )
    assert await r_async_raw.aread() == b"hello!world!"
    assert r_async_raw.override_calls == 1
    assert r_async_raw.is_closed is True


# ---------------------------------------------------------------------------
# 2. Custom CookieJar Subclass Hook Preservation & Duck-Typed Response
# ---------------------------------------------------------------------------


class _RecordingCookieJar(CookieJar):
    def __init__(self) -> None:
        super().__init__()
        self.extract_calls = 0
        self.add_calls = 0

    def extract_cookies(self, response: typing.Any, request: typing.Any) -> None:
        self.extract_calls += 1
        super().extract_cookies(response, request)

    def add_cookie_header(self, request: typing.Any) -> None:
        self.add_calls += 1
        super().add_cookie_header(request)


class _DuckMultiItemsHeaders:
    """Minimal non-Headers duck type exposing multi_items()."""

    def __init__(self, pairs: list[tuple[str, str]]) -> None:
        self._pairs = pairs

    def multi_items(self) -> list[tuple[str, str]]:
        return list(self._pairs)


@pytest.mark.anyio
async def test_contract_custom_cookiejar_hooks_duck_response_and_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # (a) Direct Cookies(custom_jar) invokes hooks even with empty jar & no Set-Cookie
    direct_jar = _RecordingCookieJar()
    cookies = httpx.Cookies(direct_jar)
    assert len(cookies) == 0

    req = httpx.Request("GET", "https://jar.test/empty")
    cookies.set_cookie_header(req)
    assert direct_jar.add_calls == 1

    resp_no_cookie = httpx.Response(200, text="ok", request=req)
    cookies.extract_cookies(resp_no_cookie)
    assert direct_jar.extract_calls == 1

    # (b) End-to-end Sync Client & AsyncClient with empty custom CookieJar
    def plain_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"Content-Type": "text/plain"}, text="ok")

    sync_jar = _RecordingCookieJar()
    with httpx.Client(
        cookies=sync_jar, transport=httpx.MockTransport(plain_handler)
    ) as sc:
        sr = sc.get("https://jar.test/sync")
    assert sr.status_code == 200
    assert sync_jar.extract_calls == 1

    async_jar = _RecordingCookieJar()
    async with httpx.AsyncClient(
        cookies=async_jar, transport=httpx.MockTransport(plain_handler)
    ) as ac:
        ar = await ac.get("https://jar.test/async")
    assert ar.status_code == 200
    assert async_jar.extract_calls == 1

    # (c) Duck-typed non-Headers response headers exposing multi_items()
    duck_cookies = httpx.Cookies()
    duck_req = httpx.Request("GET", "https://duck.test/home")
    duck_resp = httpx.Response(200, text="ok", request=duck_req)
    monkeypatch.setattr(
        duck_resp,
        "headers",
        _DuckMultiItemsHeaders([("Set-Cookie", "duck=quack; Path=/")]),
    )
    duck_cookies.extract_cookies(duck_resp)
    assert duck_cookies.get("duck") == "quack"

    # (d) Caller Cookies mutation isolation across Request and Client
    caller = httpx.Cookies({"sid": "v1"})
    built_req = httpx.Request("GET", "https://iso.test/a", cookies=caller)
    with httpx.Client(
        cookies=caller, transport=httpx.MockTransport(plain_handler)
    ) as iso_client:
        caller.set("sid", "v2")
        caller.set("later", "yes")
        assert built_req.headers["cookie"] == "sid=v1"
        assert iso_client.cookies.get("sid") == "v1"
        assert iso_client.cookies.get("later") is None


# ---------------------------------------------------------------------------
# 3. Headers Explicit Encoding & Request Caller Immutability
# ---------------------------------------------------------------------------


def test_contract_headers_explicit_encoding_and_request_prepare_immutability() -> None:
    # (a) Explicit UTF-16 encoding across lookup, get_list, update, delitem
    h16 = httpx.Headers(
        [("Host", "example.com"), ("X-Tag", "one"), ("x-tag", "two")],
        encoding="utf-16",
    )
    assert h16.encoding == "utf-16"
    assert "host" in h16
    assert "X-TAG" in h16
    assert h16["host"] == "example.com"
    assert h16.get_list("x-tag") == ["one", "two"]
    h16.update(httpx.Headers([("X-New", "added")], encoding="utf-16"))
    assert h16["x-new"] == "added"
    del h16["x-tag"]
    assert "x-tag" not in h16
    assert h16["host"] == "example.com"

    # (b) Explicit Latin-1 encoding across non-ASCII lookup, get_list, update, delitem
    h_latin = httpx.Headers(
        [("X-Name", "café"), ("x-name", "naïve")], encoding="latin-1"
    )
    assert h_latin.encoding == "latin-1"
    assert "x-name" in h_latin
    assert h_latin["X-Name"] == "café, naïve"
    assert h_latin.get_list("x-name") == ["café", "naïve"]
    h_latin.update(httpx.Headers([("X-Extra", "über")], encoding="latin-1"))
    assert h_latin["x-extra"] == "über"
    del h_latin["X-Name"]
    assert "x-name" not in h_latin

    # (c) Request._prepare does NOT mutate caller Headers, prepends Host first,
    #     and does NOT add Transfer-Encoding when Content-Length is already set
    caller_post = httpx.Headers([("X-User", "1"), ("Content-Length", "5")])
    before_post_raw = list(caller_post.raw)
    post_req = httpx.Request(
        "POST",
        "https://example.com/upload",
        headers=caller_post,
        content=iter([b"hello"]),
    )
    assert caller_post.raw == before_post_raw
    assert post_req.headers.raw[0][0].lower() == b"host"
    assert post_req.headers.raw[0][1] == b"example.com"
    assert post_req.headers["content-length"] == "5"
    assert "transfer-encoding" not in post_req.headers
    assert post_req.headers["x-user"] == "1"

    caller_get = httpx.Headers([("X-Trace", "abc")])
    before_get_raw = list(caller_get.raw)
    get_req = httpx.Request("GET", "https://example.com/ping", headers=caller_get)
    assert caller_get.raw == before_get_raw
    assert get_req.headers.raw[0][0].lower() == b"host"
    assert get_req.headers.raw[0][1] == b"example.com"
    assert get_req.headers.raw[1] == (b"X-Trace", b"abc")


# ---------------------------------------------------------------------------
# 4. URL / ParseResult.copy_with & Hash-Equality Invariants
# ---------------------------------------------------------------------------


def test_contract_url_hash_equality_and_copy_with_invariants() -> None:
    # a == b => hash(a) == hash(b) between URL and str
    u = httpx.URL("https://example.com/")
    s = "https://example.com/"
    assert u == s
    assert hash(u) == hash(s)
    url_map: dict[object, int] = {u: 1}
    str_map: dict[object, int] = {s: 2}
    assert url_map[s] == 1
    assert str_map[u] == 2

    # Scheme change strips new scheme's default port
    assert (
        str(httpx.URL("https://example.com:80/a").copy_with(scheme="http"))
        == "http://example.com/a"
    )
    assert (
        str(httpx.URL("http://example.com:443/a").copy_with(scheme="https"))
        == "https://example.com/a"
    )

    # Adding host to non-leading-slash relative path MUST enforce leading '/'
    with pytest.raises(httpx.InvalidURL):
        httpx.URL("relative/path").copy_with(host="other.test")
    assert (
        str(httpx.URL("/ok/path").copy_with(scheme="https", host="other.test"))
        == "https://other.test/ok/path"
    )

    # copy_with(query=...) and copy_with(fragment=...) preserve all other components
    full = httpx.URL("https://user:pass@example.com:8443/v1/items?old=0#sec1")
    with_query = full.copy_with(query=b"a=1")
    assert str(with_query) == "https://user:pass@example.com:8443/v1/items?a=1#sec1"
    with_frag = full.copy_with(fragment="top")
    assert str(with_frag) == "https://user:pass@example.com:8443/v1/items?old=0#top"


# ---------------------------------------------------------------------------
# 5. ByteChunker, TextChunker, and LineDecoder Exact Contracts
# ---------------------------------------------------------------------------


def test_contract_chunkers_and_line_decoder_exact_edges() -> None:
    # (a) ByteChunker exact bytes type, empty input, idempotent double flush()
    bc = ByteChunker(chunk_size=4)
    assert bc.decode(b"") == []
    out_chunks = bc.decode(b"abcdefghi")
    assert out_chunks == [b"abcd", b"efgh"]
    assert all(type(c) is bytes for c in out_chunks)
    flushed = bc.flush()
    assert flushed == [b"i"]
    assert type(flushed[0]) is bytes
    assert bc.flush() == []

    bc_none = ByteChunker(chunk_size=None)
    assert bc_none.decode(b"") == []
    raw_out = bc_none.decode(b"xyz")
    assert raw_out == [b"xyz"]
    assert type(raw_out[0]) is bytes
    assert bc_none.flush() == []

    # (b) TextChunker slices by Unicode code points, idempotent double flush()
    tc = TextChunker(chunk_size=3)
    assert tc.decode("") == []
    assert tc.decode("🚀日本aé中b") == ["🚀日本", "aé中"]
    assert tc.flush() == ["b"]
    assert tc.flush() == []

    # (c) LineDecoder handles all 10 Unicode line-break chars + cross-chunk \r\n + \r
    all_breaks = (
        "\n",
        "\r",
        "\x0b",
        "\x0c",
        "\x1c",
        "\x1d",
        "\x1e",
        "\x85",
        "\u2028",
        "\u2029",
    )
    for br in all_breaks:
        sample = f"left{br}right"
        ld = LineDecoder()
        lines = ld.decode(sample) + ld.flush()
        assert lines == ["left", "right"] == sample.splitlines()

    ld_cross = LineDecoder()
    assert ld_cross.decode("a\r") == []
    assert ld_cross.decode("\nb\r") == ["a"]
    assert ld_cross.decode("\nc") == ["b"]
    assert ld_cross.flush() == ["c"]
    assert ld_cross.flush() == []

    ld_trail_cr = LineDecoder()
    assert ld_trail_cr.decode("tail\r") == []
    assert ld_trail_cr.flush() == ["tail"]
    assert ld_trail_cr.flush() == []

    ld_lone_cr = LineDecoder()
    assert ld_lone_cr.decode("\r") == []
    assert ld_lone_cr.flush() == [""]
    assert ld_lone_cr.flush() == []


# ---------------------------------------------------------------------------
# 6. PR-9 v2 Red-Team Regressions: ASCII update, UTF-16 gzip/cookie & empty jar
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_contract_pr9_v2_utf16_headers_ascii_update_and_empty_jar() -> None:
    # 1. Default non-explicit Headers enforces strict ASCII on update(dict)
    with pytest.raises(UnicodeEncodeError):
        httpx.Headers().update({"X-Foo": "café"})

    # 2. UTF-16 Content-Encoding: gzip decompresses cleanly on read() & aread()
    plain = b"utf16-gzip-payload-0123456789"
    gz_body = gzip.compress(plain)
    gz_headers = httpx.Headers([("Content-Encoding", "gzip")], encoding="utf-16")

    r_sync = httpx.Response(
        200, headers=gz_headers, stream=_SyncChunks([gz_body[:10], gz_body[10:]])
    )
    assert r_sync.read() == plain

    r_async = httpx.Response(
        200, headers=gz_headers, stream=_AsyncChunks([gz_body[:10], gz_body[10:]])
    )
    assert await r_async.aread() == plain

    # 3. UTF-16 Set-Cookie extraction & Response(200).cookies without request
    cookie_headers = httpx.Headers(
        [("Set-Cookie", "sid=abc; Path=/")], encoding="utf-16"
    )
    req = httpx.Request("GET", "https://utf16.test/login")
    resp_cookie = httpx.Response(200, headers=cookie_headers, request=req)
    jar = httpx.Cookies()
    jar.extract_cookies(resp_cookie)
    assert jar.get("sid") == "abc"

    with pytest.raises(RuntimeError):
        _ = httpx.Response(200).cookies

    # 4. Empty default CookieJar set_cookie_header fast-path
    empty_req = httpx.Request("GET", "https://example.com/")
    httpx.Cookies().set_cookie_header(empty_req)
    assert "cookie" not in empty_req.headers


def test_contract_pr9_v3_request_prepare_with_explicit_utf16_headers() -> None:
    """Request._prepare MUST encode auto-headers with explicit UTF-16 Headers."""
    h16 = httpx.Headers([("X-Tag", "val")], encoding="utf-16")

    # 1. GET with UTF-16 headers
    req_get = httpx.Request("GET", "https://example.com/", headers=h16)
    assert req_get.headers["host"] == "example.com"
    assert req_get.headers["x-tag"] == "val"
    assert dict(req_get.headers)["host"] == "example.com"
    assert "example.com" in repr(req_get.headers)

    # 2. Empty POST with UTF-16 headers
    req_post_empty = httpx.Request("POST", "https://example.com/", headers=h16)
    assert req_post_empty.headers["content-length"] == "0"
    assert req_post_empty.headers["host"] == "example.com"

    # 3. Streaming POST with UTF-16 headers (with and without explicit Content-Length)
    req_post_stream = httpx.Request(
        "POST",
        "https://example.com/",
        headers=h16,
        content=iter([b"hello"]),
    )
    assert req_post_stream.headers["transfer-encoding"] == "chunked"

    req_post_cl = httpx.Request(
        "POST",
        "https://example.com/",
        headers=httpx.Headers([("Content-Length", "5")], encoding="utf-16"),
        content=iter([b"hello"]),
    )
    assert "transfer-encoding" not in req_post_cl.headers
    assert req_post_cl.headers["content-length"] == "5"

    # 4. Caller UTF-16 Headers MUST remain unmutated
    assert "host" not in h16
    assert h16["x-tag"] == "val"
