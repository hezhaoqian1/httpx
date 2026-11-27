from __future__ import annotations

import gzip
import io
import typing
from http.cookiejar import CookieJar, DefaultCookiePolicy

import pytest

import httpx
from httpx._decoders import ByteChunker, LineDecoder, TextChunker
from httpx._multipart import MultipartStream
from httpx._urlparse import quote

# ---------------------------------------------------------------------------
# Helpers (minimal, 100% exercised)
# ---------------------------------------------------------------------------


class _SyncChunksStream(httpx.SyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    def __iter__(self) -> typing.Iterator[bytes]:
        yield from self._chunks


class _AsyncChunksStream(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk


class _NonSeekableBinaryFile(io.BytesIO):
    """Non-seekable IO[bytes] stream whose length cannot be determined upfront."""

    def seekable(self) -> bool:
        return False

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        raise io.UnsupportedOperation("non-seekable stream")

    def tell(self) -> int:
        raise io.UnsupportedOperation("non-seekable stream")


# ---------------------------------------------------------------------------
# 1. Cookies.extract_cookies & Request cookies parity (Sync & Async)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_perf_parity_cookies_extract_and_redirects() -> None:
    # (a) Responses with NO Set-Cookie / Set-Cookie2 leave jar completely untouched
    jar_no_cookie = httpx.Cookies({"pre": "keep"})
    req_plain = httpx.Request("GET", "https://cookie.test/plain")
    resp_plain = httpx.Response(
        200,
        headers=[("Content-Type", "application/json"), ("X-Other", "val")],
        content=b"{}",
        request=req_plain,
    )
    jar_no_cookie.extract_cookies(resp_plain)
    assert dict(jar_no_cookie.items()) == {"pre": "keep"}

    # (b) Set-Cookie2 extraction with RFC 2965 policy enabled (guards fast path!)
    rfc2965_jar = CookieJar(policy=DefaultCookiePolicy(rfc2965=True))
    cookies_v2 = httpx.Cookies(rfc2965_jar)
    req_v2 = httpx.Request("GET", "https://cookie.test/rfc2965")
    resp_v2 = httpx.Response(
        200,
        headers=[("Set-Cookie2", 'legacy_v2="ok2965"; Version="1"; Path="/"')],
        content=b"ok",
        request=req_v2,
    )
    cookies_v2.extract_cookies(resp_v2)
    assert cookies_v2.get("legacy_v2") == "ok2965"

    # (c) Mixed-case SET-COOKIE, multiple Set-Cookie headers with domain/path,
    #     and cookies propagated across 302 -> 200 redirects (Sync & Async parity)
    seen_sync_cookies: list[str] = []
    seen_async_cookies: list[str] = []

    def make_handler(
        seen: list[str],
    ) -> typing.Callable[[httpx.Request], httpx.Response]:
        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request.headers.get("cookie", ""))
            if request.url.path == "/start":
                return httpx.Response(
                    302,
                    headers=[
                        ("Location", "/app/final"),
                        ("SET-COOKIE", "hop1=upper; Path=/app; Domain=cookie.test"),
                        ("Set-Cookie", "shared=one; Path=/"),
                    ],
                )
            if request.url.path == "/app/final":
                return httpx.Response(
                    200,
                    headers=[
                        ("set-cookie", "hop2=lower; Path=/app"),
                        ("Set-Cookie", "other=two; Path=/other"),
                    ],
                    text="done",
                )
            return httpx.Response(200, text="plain")

        return handler

    with httpx.Client(
        transport=httpx.MockTransport(make_handler(seen_sync_cookies)),
        follow_redirects=True,
    ) as sc:
        sr1 = sc.get("https://cookie.test/start")
        sr2 = sc.get("https://cookie.test/app/next")
        sync_jar_snapshot = sorted(
            (c.name, c.value, c.domain, c.path) for c in sc.cookies.jar
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(make_handler(seen_async_cookies)),
        follow_redirects=True,
    ) as ac:
        ar1 = await ac.get("https://cookie.test/start")
        ar2 = await ac.get("https://cookie.test/app/next")
        async_jar_snapshot = sorted(
            (c.name, c.value, c.domain, c.path) for c in ac.cookies.jar
        )

    assert sr1.status_code == ar1.status_code == 200
    assert sr2.status_code == ar2.status_code == 200
    assert seen_sync_cookies == seen_async_cookies
    assert seen_sync_cookies[0] == ""
    assert "hop1=upper" in seen_sync_cookies[1]
    assert "shared=one" in seen_sync_cookies[1]
    assert "hop2=lower" in seen_sync_cookies[2]
    assert "other=two" not in seen_sync_cookies[2]
    assert sync_jar_snapshot == async_jar_snapshot
    assert len(sync_jar_snapshot) == 4


def test_perf_parity_request_cookies_mutation_isolation() -> None:
    caller_cookies = httpx.Cookies({"sid": "initial", "theme": "light"})
    req = httpx.Request("GET", "https://isolation.test/profile", cookies=caller_cookies)
    original_header = req.headers["cookie"]
    assert "sid=initial" in original_header
    assert "theme=light" in original_header

    # Mutating caller Cookies after Request creation does not alter req.headers
    caller_cookies.set("sid", "mutated")
    caller_cookies.set("extra", "added")
    assert req.headers["cookie"] == original_header

    # Mutating req.headers does not alter caller Cookies
    req.headers["cookie"] = "sid=tampered"
    assert caller_cookies.get("sid") == "mutated"
    assert caller_cookies.get("extra") == "added"
    assert caller_cookies.get("theme") == "light"


# ---------------------------------------------------------------------------
# 2. Headers hot-path invariants
# ---------------------------------------------------------------------------


def test_perf_parity_headers_case_insensitive_lookup_get_list_and_delitem() -> None:
    headers = httpx.Headers(
        [
            ("X-Tag", "alpha, beta"),
            ("Content-Type", "application/json"),
            ("x-tag", "gamma"),
            ("X-TAG", "delta , epsilon"),
        ]
    )

    assert "x-tag" in headers
    assert "X-TAG" in headers
    assert "content-type" in headers
    assert "x-missing" not in headers

    assert headers["x-tag"] == "alpha, beta, gamma, delta , epsilon"
    assert headers["X-Tag"] == "alpha, beta, gamma, delta , epsilon"
    with pytest.raises(KeyError):
        _ = headers["x-missing"]

    assert headers.get_list("X-Tag", split_commas=False) == [
        "alpha, beta",
        "gamma",
        "delta , epsilon",
    ]
    assert headers.get_list("x-tag", split_commas=True) == [
        "alpha",
        "beta",
        "gamma",
        "delta",
        "epsilon",
    ]
    assert headers.get_list("x-missing", split_commas=True) == []

    # __delitem__ removes ALL case-variant duplicates
    del headers["X-Tag"]
    assert "x-tag" not in headers
    assert headers.get_list("x-tag") == []
    assert headers["Content-Type"] == "application/json"
    with pytest.raises(KeyError):
        del headers["x-tag"]


def test_perf_parity_headers_update_encoding_and_raw_fidelity() -> None:
    base = httpx.Headers(
        [
            ("X-Replace", "old1"),
            ("x-replace", "old2"),
            ("X-Keep", "stay"),
        ]
    )
    updating = httpx.Headers([("X-Replace", "new1"), ("x-replace", "new2")])
    base.update(updating)
    base.update([("X-Tuple", "t1"), ("x-tuple", "t2")])

    assert base.get_list("x-replace") == ["new1", "new2"]
    assert base.get_list("x-tuple") == ["t1", "t2"]
    assert base["x-keep"] == "stay"
    assert base.raw == [
        (b"X-Keep", b"stay"),
        (b"X-Replace", b"new1"),
        (b"x-replace", b"new2"),
        (b"X-Tuple", b"t1"),
        (b"x-tuple", b"t2"),
    ]

    # Auto-detected utf-8 vs iso-8859-1 and explicit encoding preservation
    utf8_headers = httpx.Headers([(b"X-Utf8", "café".encode("utf-8"))])
    assert utf8_headers.encoding == "utf-8"
    assert utf8_headers["x-utf8"] == "café"

    latin1_auto = httpx.Headers([(b"X-Latin1", b"caf\xe9")])
    assert latin1_auto.encoding == "iso-8859-1"
    assert latin1_auto["x-latin1"] == "café"

    explicit_latin1 = httpx.Headers({"X-Name": "café"}, encoding="latin-1")
    assert explicit_latin1.encoding == "latin-1"
    assert explicit_latin1.raw == [(b"X-Name", b"caf\xe9")]
    copied = explicit_latin1.copy()
    assert copied.encoding == "latin-1"
    assert copied.raw == [(b"X-Name", b"caf\xe9")]


def test_perf_parity_request_prepare_preserves_user_headers_case_and_duplicates() -> (
    None
):
    req = httpx.Request(
        "POST",
        "https://headers.test/submit",
        headers=[
            ("X-Custom", "first"),
            ("x-custom", "second"),
            ("X-MixedCase", "KeepMe"),
        ],
        content=b"payload",
    )
    assert req.headers.get_list("x-custom") == ["first", "second"]
    assert (b"X-Custom", b"first") in req.headers.raw
    assert (b"x-custom", b"second") in req.headers.raw
    assert (b"X-MixedCase", b"KeepMe") in req.headers.raw
    assert req.headers["host"] == "headers.test"
    assert req.headers["content-length"] == "7"


# ---------------------------------------------------------------------------
# 3. MultipartStream chunk coalescing & streaming parity (Sync & Async)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_perf_parity_multipart_sync_async_identity_and_streaming_bound() -> None:
    boundary = b"perf-parity-boundary-0123456789"

    # (a) 24 small DataFields including Unicode names/values
    many_fields: dict[str, str] = {
        f"field_{i:02d}": f"value-{i:02d}-café-日本語" for i in range(24)
    }
    many_fields["clé_über"] = "naïve-value"

    s_many = MultipartStream(data=many_fields, files={}, boundary=boundary)
    sync_many = list(s_many)
    async_many = [c async for c in s_many]
    sync_many_body = b"".join(sync_many)
    async_many_body = b"".join(async_many)
    assert sync_many_body == async_many_body
    assert len(sync_many_body) == s_many.get_content_length()
    assert int(s_many.get_headers()["Content-Length"]) == len(sync_many_body)

    # (b) Mixed DataFields + small file + 160 KiB file + empty file + custom headers
    large_blob = bytes((i * 29) % 256 for i in range(160 * 1024))
    mixed_data = {f"meta_{i:02d}": f"v{i}" for i in range(20)}

    def _make_mixed_stream() -> MultipartStream:
        return MultipartStream(
            data=mixed_data,
            files=[
                ("small", ("tiny.txt", io.BytesIO(b"tiny"), "text/plain")),
                (
                    "big",
                    (
                        "big.bin",
                        io.BytesIO(large_blob),
                        "application/octet-stream",
                        {"X-Part-Id": "big-160k"},
                    ),
                ),
                ("empty", ("empty.bin", io.BytesIO(b""), "application/octet-stream")),
            ],
            boundary=boundary,
        )

    s_mixed_sync = _make_mixed_stream()
    s_mixed_async = _make_mixed_stream()
    expected_len = s_mixed_sync.get_content_length()
    assert expected_len is not None
    assert int(s_mixed_sync.get_headers()["Content-Length"]) == expected_len

    sync_mixed_chunks = list(s_mixed_sync)
    async_mixed_chunks = [c async for c in s_mixed_async]
    sync_mixed_body = b"".join(sync_mixed_chunks)
    async_mixed_body = b"".join(async_mixed_chunks)

    assert sync_mixed_body == async_mixed_body
    assert len(sync_mixed_body) == expected_len
    assert b"X-Part-Id: big-160k\r\n" in sync_mixed_body

    # Streaming invariant: 160 KiB file MUST emit incrementally, not 1 giant chunk
    assert len(sync_mixed_chunks) > 1
    assert len(async_mixed_chunks) > 1
    assert max(len(c) for c in sync_mixed_chunks) < len(large_blob)
    assert max(len(c) for c in async_mixed_chunks) < len(large_blob)

    # (c) Non-seekable stream file (unknown length -> Transfer-Encoding: chunked)
    ns_payload = b"non-seekable-chunk-" * 4000
    ns_sync_file = _NonSeekableBinaryFile(ns_payload)
    assert ns_sync_file.readable() is True
    assert ns_sync_file.seekable() is False
    s_ns_sync = MultipartStream(
        data={"note": "streaming"},
        files={"stream": ("live.bin", ns_sync_file)},
        boundary=boundary,
    )
    s_ns_async = MultipartStream(
        data={"note": "streaming"},
        files={"stream": ("live.bin", _NonSeekableBinaryFile(ns_payload))},
        boundary=boundary,
    )
    assert s_ns_sync.get_content_length() is None
    assert s_ns_sync.get_headers()["Transfer-Encoding"] == "chunked"
    assert "Content-Length" not in s_ns_sync.get_headers()
    assert b"".join(list(s_ns_sync)) == b"".join([c async for c in s_ns_async])
    assert ns_payload in b"".join(
        list(
            MultipartStream(
                data={"note": "streaming"},
                files={"stream": ("live.bin", _NonSeekableBinaryFile(ns_payload))},
                boundary=boundary,
            )
        )
    )


# ---------------------------------------------------------------------------
# 4. urlparse / URL fast-path invariants
# ---------------------------------------------------------------------------


def test_perf_parity_urlparse_rejects_all_c0_and_del_controls() -> None:
    controls = [chr(code) for code in (*range(0x20), 0x7F)]
    templates = (
        "http://example.com/path{ch}end",
        "http://example.com/?q=a{ch}b",
        "http://example.com/#frag{ch}x",
        "http://user{ch}name@example.com/",
        "http://exa{ch}mple.com/",
    )
    for ch in controls:
        for template in templates:
            with pytest.raises(httpx.InvalidURL):
                httpx.URL(template.format(ch=ch))


def test_perf_parity_urlparse_quote_and_percent_encoding_edges() -> None:
    # Direct quote() fast-path & edge cases
    assert quote("plain/path-1_2.3~", safe="/") == "plain/path-1_2.3~"
    assert quote("a b<c>", safe="/") == "a%20b%3Cc%3E"
    assert quote("keep/%2f/%2F/%c3%a9/%C3%A9", safe="/") == (
        "keep/%2f/%2F/%c3%a9/%C3%A9"
    )
    assert quote("%", safe="/") == "%25"
    assert quote("%2", safe="/") == "%252"
    assert quote("%ZZ", safe="/") == "%25ZZ"
    assert quote("%2G/ok%20end%", safe="/") == "%252G/ok%20end%25"
    assert quote("/café/日本語", safe="/") == "/caf%C3%A9/%E6%97%A5%E6%9C%AC%E8%AA%9E"

    # End-to-end URL with non-ASCII UTF-8 in userinfo, path, query, fragment
    # (WHATWG QUERY_SAFE retains literal '%', while UTF-8 bytes are percent-encoded)
    u = httpx.URL("https://üser:päss@example.com/café/日本語?k=über&p=%2f&bad=%ZZ#séc")
    assert u.username == "üser"
    assert u.password == "päss"
    assert u.path == "/café/日本語"
    assert (
        u.raw_path
        == b"/caf%C3%A9/%E6%97%A5%E6%9C%AC%E8%AA%9E?k=%C3%BCber&p=%2f&bad=%ZZ"
    )
    assert u.fragment == "séc"


def test_perf_parity_url_eq_and_hash_valid_and_non_string_types() -> None:
    u1 = httpx.URL("https://EXAMPLE.COM:443/api/v1?a=1")
    u2 = httpx.URL("https://example.com/api/v1?a=1")
    u3 = httpx.URL("https://example.com/api/v2")

    assert u1 == u2
    assert hash(u1) == hash(u2)
    assert len({u1, u2, u3}) == 2
    assert u1 == "https://example.com/api/v1?a=1"
    assert u1 == "HTTPS://EXAMPLE.COM:443/api/v1?a=1"
    assert (u1 == u3) is False
    assert (u1 == "https://example.com/other") is False

    non_url_values: list[object] = [None, 123, b"https://example.com/api/v1?a=1"]
    for other in non_url_values:
        assert (u1 == other) is False


@pytest.mark.parametrize("bad_url", ["http://[::1", "http://exa\nmple.com"])
def test_pr9_url_eq_invalid_string_returns_false(bad_url: str) -> None:
    """URL == invalid_url_str MUST return False rather than raising InvalidURL."""
    url = httpx.URL("https://example.com/")
    assert (url == bad_url) is False


@pytest.mark.anyio
async def test_perf_parity_client_merge_url_str_and_url_sync_and_async() -> None:
    cases: list[
        tuple[
            str,
            dict[str, str] | None,
            str | httpx.URL,
            dict[str, str] | None,
            str,
        ]
    ] = [
        (
            "https://api.example.test/v1/",
            None,
            "users?role=admin",
            None,
            "https://api.example.test/v1/users?role=admin",
        ),
        (
            "https://api.example.test/v1/",
            None,
            httpx.URL("users?role=admin"),
            None,
            "https://api.example.test/v1/users?role=admin",
        ),
        (
            "https://api.example.test/v1/",
            {"role": "admin"},
            "users",
            {"active": "1"},
            "https://api.example.test/v1/users?role=admin&active=1",
        ),
        (
            "https://api.example.test/v1/",
            None,
            "/root/status",
            None,
            "https://api.example.test/v1/root/status",
        ),
        (
            "https://api.example.test/v1",
            None,
            "items",
            {"page": "2"},
            "https://api.example.test/v1/items?page=2",
        ),
        (
            "https://api.example.test/v1/",
            None,
            httpx.URL("https://other.example.test/abs?k=v"),
            None,
            "https://other.example.test/abs?k=v",
        ),
    ]

    for base_url, client_params, target, req_params, expected in cases:
        with httpx.Client(base_url=base_url, params=client_params) as sc:
            s_req = sc.build_request("GET", target, params=req_params)
        async with httpx.AsyncClient(base_url=base_url, params=client_params) as ac:
            a_req = ac.build_request("GET", target, params=req_params)
        assert str(s_req.url) == str(a_req.url) == expected


# ---------------------------------------------------------------------------
# 5. ByteChunker / TextChunker / LineDecoder & Response streaming parity
# ---------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("chunk_size", [None, 1, 7, 64, 65536])
async def test_perf_parity_chunkers_and_response_iter_raw_bytes(
    chunk_size: int | None,
) -> None:
    raw_chunks = [
        b"",
        b"a",
        b"bc",
        b"",
        b"0123456789abcdef" * 256,  # 4 KiB
        b"xyz",
        b"Z" * 8192,  # 8 KiB
        b"",
    ]
    expected_full = b"".join(raw_chunks)

    # Direct ByteChunker check
    chunker = ByteChunker(chunk_size=chunk_size)
    direct: list[bytes] = []
    for part in raw_chunks:
        direct.extend(chunker.decode(part))
    direct.extend(chunker.flush())
    assert b"".join(direct) == expected_full

    # Sync vs Async iter_raw & iter_bytes parity
    s_raw_resp = httpx.Response(200, stream=_SyncChunksStream(raw_chunks))
    a_raw_resp = httpx.Response(200, stream=_AsyncChunksStream(raw_chunks))
    s_raw_out = list(s_raw_resp.iter_raw(chunk_size=chunk_size))
    a_raw_out = [c async for c in a_raw_resp.aiter_raw(chunk_size=chunk_size)]
    assert s_raw_out == a_raw_out == direct

    s_bytes_resp = httpx.Response(200, stream=_SyncChunksStream(raw_chunks))
    a_bytes_resp = httpx.Response(200, stream=_AsyncChunksStream(raw_chunks))
    s_bytes_out = list(s_bytes_resp.iter_bytes(chunk_size=chunk_size))
    a_bytes_out = [c async for c in a_bytes_resp.aiter_bytes(chunk_size=chunk_size)]
    assert s_bytes_out == a_bytes_out == direct


@pytest.mark.anyio
async def test_perf_parity_text_multibyte_utf8_and_line_decoder_split_crlf() -> None:
    # (a) Multi-byte UTF-8 (2-byte, 3-byte, 4-byte) split across chunk boundaries
    text = "café-日本語-🚀-naïve-über"
    encoded = text.encode("utf-8")
    # Split every single byte (maximally splits every multi-byte codepoint)
    split_chunks = [b""] + [encoded[i : i + 1] for i in range(len(encoded))] + [b""]

    for chunk_size in (None, 1, 5, 64):
        tc = TextChunker(chunk_size=chunk_size)
        direct_text = tc.decode(text) + tc.flush()
        assert "".join(direct_text) == text

        s_resp = httpx.Response(
            200,
            headers={"Content-Type": "text/plain; charset=utf-8"},
            stream=_SyncChunksStream(split_chunks),
        )
        a_resp = httpx.Response(
            200,
            headers={"Content-Type": "text/plain; charset=utf-8"},
            stream=_AsyncChunksStream(split_chunks),
        )
        s_out = list(s_resp.iter_text(chunk_size=chunk_size))
        a_out = [c async for c in a_resp.aiter_text(chunk_size=chunk_size)]
        assert s_out == a_out
        assert "".join(s_out) == text

    # (b) \r\n split across chunk boundaries + trailing partial line without newline
    crlf_cases: list[tuple[list[bytes], list[str]]] = [
        ([b"abc\r", b"\ndef\r", b"ghi"], ["abc", "def", "ghi"]),
        (
            [b"one\r", b"\n", b"\r", b"\ntwo\r", b"\r\nthree"],
            ["one", "", "two", "", "three"],
        ),
    ]
    for raw_parts, expected_lines in crlf_cases:
        ld = LineDecoder()
        direct_lines: list[str] = []
        for part in raw_parts:
            direct_lines.extend(ld.decode(part.decode("utf-8")))
        direct_lines.extend(ld.flush())
        assert direct_lines == expected_lines

        s_line_resp = httpx.Response(200, stream=_SyncChunksStream(raw_parts))
        a_line_resp = httpx.Response(200, stream=_AsyncChunksStream(raw_parts))
        assert list(s_line_resp.iter_lines()) == expected_lines
        assert [line async for line in a_line_resp.aiter_lines()] == expected_lines


@pytest.mark.anyio
@pytest.mark.parametrize("chunk_size", [None, 7, 1024, 65536])
async def test_perf_parity_gzip_streaming_chunk_sizes_sync_and_async(
    chunk_size: int | None,
) -> None:
    plain = ("line-café-日本語-0123456789abcdef\r\n" * 600).encode("utf-8")
    compressed = gzip.compress(plain, compresslevel=6)
    # Irregular wire splits including leading empty chunk and tiny 3-byte slices
    wire_chunks = [
        b"",
        compressed[:3],
        compressed[3:10],
        compressed[10:256],
        b"",
        compressed[256:1024],
        compressed[1024:],
    ]

    s_resp = httpx.Response(
        200,
        headers={"Content-Encoding": "gzip"},
        stream=_SyncChunksStream(wire_chunks),
    )
    a_resp = httpx.Response(
        200,
        headers={"Content-Encoding": "gzip"},
        stream=_AsyncChunksStream(wire_chunks),
    )
    s_chunks = list(s_resp.iter_bytes(chunk_size=chunk_size))
    a_chunks = [c async for c in a_resp.aiter_bytes(chunk_size=chunk_size)]

    assert s_chunks == a_chunks
    assert b"".join(s_chunks) == plain
