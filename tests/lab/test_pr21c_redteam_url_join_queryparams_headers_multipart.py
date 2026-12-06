from __future__ import annotations

import pytest

import httpx
from httpx._multipart import get_multipart_boundary_from_content_type


def _unreachable_handler(_request: httpx.Request) -> httpx.Response:
    raise AssertionError("transport should not be invoked")  # pragma: no cover


# ---------------------------------------------------------------------------
# 1. Finding #3 (P1): URL.join() RFC 3986 §5.2.2 Resolution & '?' Query Clear
# ---------------------------------------------------------------------------


def test_pr21c_url_join_prevents_base_authority_and_scheme_hijacks() -> None:
    # Base with scheme + authority-less '//' path MUST NOT hijack host
    base_hostless = httpx.URL(scheme="http", path="//evil.com/a/b")

    joined_rel = base_hostless.join("c")
    assert joined_rel.scheme == "http"
    assert joined_rel.host == ""
    assert joined_rel.path == "//evil.com/a/c"

    joined_empty = base_hostless.join("")
    assert joined_empty.scheme == "http"
    assert joined_empty.host == ""
    assert joined_empty.path == "//evil.com/a/b"

    joined_query = base_hostless.join("?k=v")
    assert joined_query.scheme == "http"
    assert joined_query.host == ""
    assert joined_query.path == "//evil.com/a/b"
    assert joined_query.query == b"k=v"

    joined_abs = base_hostless.join("/abs")
    assert joined_abs.scheme == "http"
    assert joined_abs.host == ""
    assert joined_abs.path == "/abs"

    joined_dotdot = base_hostless.join("../d")
    assert joined_dotdot.scheme == "http"
    assert joined_dotdot.host == ""
    assert joined_dotdot.path == "//evil.com/d"

    # Relative base with colon in first segment MUST NOT hijack scheme or drop prefix;
    # RFC 3986 §4.2 (PR-43K) canonicalizes the scheme-like first segment with './'.
    base_colon = httpx.URL(path="foo:bar/a")

    colon_empty = base_colon.join("")
    assert colon_empty.scheme == ""
    assert colon_empty.host == ""
    assert colon_empty.path == "./foo:bar/a"

    colon_rel = base_colon.join("b")
    assert colon_rel.scheme == ""
    assert colon_rel.host == ""
    assert colon_rel.path == "./foo:bar/b"

    colon_query = base_colon.join("?q=1")
    assert colon_query.scheme == ""
    assert colon_query.host == ""
    assert colon_query.path == "./foo:bar/a"
    assert colon_query.query == b"q=1"

    colon_parent = base_colon.join("../c")
    assert colon_parent.scheme == ""
    assert colon_parent.host == ""
    assert colon_parent.path == "/c"

    # Relative base cannot smuggle raw '//' or leading ':' path; dot-segment
    # removal leading to '//' or ':' is disambiguated via '/.' (WHATWG §4.5)
    # and './' (RFC 3986 §4.2) prefixes respectively.
    joined_double_slash = httpx.URL("/a/b").join("..//evil")
    assert joined_double_slash == httpx.URL("/.//evil")
    assert joined_double_slash.scheme == ""
    assert joined_double_slash.host == ""
    with pytest.raises(httpx.InvalidURL):
        httpx.URL(path="//evil")
    with pytest.raises(httpx.InvalidURL):
        httpx.URL("page").join(":foo")
    assert httpx.URL("page").join("../:foo") == httpx.URL("./:foo")
    assert httpx.URL("a/b").join("../:foo") == httpx.URL("/:foo")

    # Relative single-segment base + dot segments per RFC 3986 §5.2.4
    base_single = httpx.URL("page")
    assert base_single.join("other") == httpx.URL("other")
    assert base_single.join(".") == httpx.URL("")
    assert base_single.join("..") == httpx.URL("")
    assert base_single.join("./") == httpx.URL("")
    assert base_single.join("../") == httpx.URL("")
    assert base_single.join("./sub") == httpx.URL("sub")
    assert base_single.join("../sub") == httpx.URL("sub")

    # Scheme-relative authority target inherits base scheme & normalizes default port
    j_https_default = httpx.URL("https://example.com:8443/a/b").join(
        "//other.com:443/x"
    )
    assert j_https_default.scheme == "https"
    assert j_https_default.host == "other.com"
    assert j_https_default.port is None
    assert j_https_default.path == "/x"

    j_http_nondefault = httpx.URL("http://example.com/a/b").join("//other.com:443/x")
    assert j_http_nondefault.scheme == "http"
    assert j_http_nondefault.host == "other.com"
    assert j_http_nondefault.port == 443
    assert j_http_nondefault.path == "/x"

    # Authority base with empty path merges with leading '/'
    bare_base = httpx.URL("https://example.com")
    assert bare_base.join("x") == "https://example.com/x"
    assert bare_base.join(".") == "https://example.com/"
    assert bare_base.join("..") == "https://example.com/"

    # RFC 3986 §5.2.2 strips base fragment unless target provides one
    base_frag = httpx.URL("https://example.com/a?x=1#frag")
    assert base_frag.join("") == "https://example.com/a?x=1"
    assert base_frag.join("#new") == "https://example.com/a?x=1#new"

    # Root dot-segment normalization & explicit scheme target edge cases
    root_base = httpx.URL("https://example.com/")
    assert root_base.join("/..") == "https://example.com/"
    assert root_base.join("/.") == "https://example.com/"
    assert root_base.join("/./..") == "https://example.com/"
    assert root_base.join("/../.") == "https://example.com/"
    assert httpx.URL("https://example.com/a/b/c").join("..") == "https://example.com/a/"
    assert root_base.join("http://other.example.test/x") == (
        "http://other.example.test/x"
    )
    joined_hostless_target = root_base.join(
        httpx.URL(scheme="http", path="//evil.com/p")
    )
    assert joined_hostless_target.scheme == "http"
    assert joined_hostless_target.host == ""
    assert joined_hostless_target.path == "//evil.com/p"


def test_pr21c_url_join_empty_query_clears_base_query() -> None:
    base = httpx.URL("https://example.com/a?token=SECRET")

    for target in ("?", httpx.URL("?")):
        joined = base.join(target)
        assert str(joined) == "https://example.com/a?"
        assert joined.query == b""
        assert joined.raw_path == b"/a?"
        assert joined.params == httpx.QueryParams()
        assert "token" not in joined.params

    joined_frag = base.join("?#done")
    assert str(joined_frag) == "https://example.com/a?#done"
    assert joined_frag.query == b""
    assert joined_frag.fragment == "done"

    base_with_frag = httpx.URL("https://example.com/a?token=SECRET#old")
    assert str(base_with_frag.join("?")) == "https://example.com/a?"


@pytest.mark.anyio
async def test_pr21c_redirect_location_question_mark_clears_query_no_loop() -> None:
    def make_handler() -> tuple[
        list[tuple[str, bytes, bytes]],
        httpx.MockTransport,
    ]:
        seen: list[tuple[str, bytes, bytes]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append((str(request.url), request.url.raw_path, request.url.query))
            if request.url.query:
                return httpx.Response(302, headers={"Location": "?"})
            return httpx.Response(200, text="clean")

        return seen, httpx.MockTransport(handler)

    sync_seen, sync_transport = make_handler()
    with httpx.Client(transport=sync_transport, follow_redirects=True) as sc:
        sr = sc.get("https://auth.example.test/callback?token=SECRET")

    async_seen, async_transport = make_handler()
    async with httpx.AsyncClient(
        transport=async_transport, follow_redirects=True
    ) as ac:
        ar = await ac.get("https://auth.example.test/callback?token=SECRET")

    assert sr.status_code == ar.status_code == 200
    assert sr.text == ar.text == "clean"
    assert len(sr.history) == len(ar.history) == 1
    assert str(sr.url) == str(ar.url) == "https://auth.example.test/callback?"
    assert sr.url.query == ar.url.query == b""
    assert (
        sync_seen
        == async_seen
        == [
            (
                "https://auth.example.test/callback?token=SECRET",
                b"/callback?token=SECRET",
                b"token=SECRET",
            ),
            ("https://auth.example.test/callback?", b"/callback?", b""),
        ]
    )


# ---------------------------------------------------------------------------
# 2. Finding #6 (P2): QueryParams Empty-List Filtering & Trailing '?' Guard
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "source",
    [
        {"a": []},
        {"a": ()},
        {"a": [], "b": ()},
    ],
    ids=["empty-list", "empty-tuple", "multiple-empty-sequences"],
)
def test_pr21c_queryparams_empty_sequence_values_filtered(
    source: dict[str, list[str] | tuple[str, ...]],
) -> None:
    q = httpx.QueryParams(source)
    assert len(q) == 0
    assert not q
    assert "a" not in q
    assert q.get("a") is None
    assert q.get("a", "fallback") == "fallback"
    assert q.get_list("a") == []
    assert list(q.keys()) == []
    assert list(q.values()) == []
    assert list(q.items()) == []
    assert q.multi_items() == []
    assert str(q) == ""
    assert q == httpx.QueryParams()
    assert hash(q) == hash(httpx.QueryParams())
    with pytest.raises(KeyError):
        _ = q["a"]


def test_pr21c_queryparams_empty_list_mixed_merge_and_url_no_trailing_qmark() -> None:
    q_kw = httpx.QueryParams(a=[], b=())
    assert q_kw == httpx.QueryParams()
    assert len(q_kw) == 0

    q_mixed = httpx.QueryParams({"a": [], "b": ["1", "2"], "c": (), "d": ""})
    assert "a" not in q_mixed
    assert "c" not in q_mixed
    assert q_mixed["b"] == "1"
    assert q_mixed.get_list("b") == ["1", "2"]
    assert q_mixed["d"] == ""
    assert list(q_mixed.items()) == [("b", "1"), ("d", "")]
    assert list(q_mixed.values()) == ["1", ""]
    assert len(q_mixed) == 2
    assert str(q_mixed) == "b=1&b=2&d="

    merged = httpx.QueryParams({"a": "1"}).merge({"a": [], "b": ()})
    assert merged == httpx.QueryParams({"a": "1"})

    u_empty = httpx.URL("https://example.com", params={"a": []})
    assert str(u_empty) == "https://example.com"
    assert u_empty.raw_path == b"/"

    u_cleared = httpx.URL("https://example.com/path?old=1", params={"a": []})
    assert str(u_cleared) == "https://example.com/path"
    assert u_cleared.raw_path == b"/path"

    u_empty_dict = httpx.URL("https://example.com/path?old=1", params={})
    assert str(u_empty_dict) == "https://example.com/path"

    u_mixed = httpx.URL("https://example.com", params={"a": [], "b": "1"})
    assert str(u_mixed) == "https://example.com?b=1"

    req = httpx.Request("GET", "https://example.com/items", params={"a": []})
    assert str(req.url) == "https://example.com/items"


# ---------------------------------------------------------------------------
# 3. Finding #8 (P2): Explicit Empty Multipart boundary="" / boundary= Reject
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "header",
    [
        b'multipart/form-data; boundary=""',
        b"multipart/form-data; boundary=",
        b'multipart/form-data; boundary=""; charset=utf-8',
        b"multipart/form-data; charset=utf-8; boundary=",
        b'multipart/form-data; boundary=""; boundary=',
    ],
    ids=[
        "quoted-empty",
        "unquoted-empty",
        "quoted-empty-before-charset",
        "unquoted-empty-after-charset",
        "duplicate-empty",
    ],
)
def test_pr21c_get_multipart_boundary_explicit_empty_returns_empty_bytes(
    header: bytes,
) -> None:
    assert get_multipart_boundary_from_content_type(header) == b""


def test_pr21c_get_multipart_boundary_absent_still_returns_none() -> None:
    assert get_multipart_boundary_from_content_type(b"multipart/form-data") is None
    assert (
        get_multipart_boundary_from_content_type(b"multipart/form-data; charset=utf-8")
        is None
    )
    assert (
        get_multipart_boundary_from_content_type(b"multipart/form-data; boundary")
        is None
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "empty_ct_header",
    [
        'multipart/form-data; boundary=""',
        "multipart/form-data; boundary=",
        'multipart/form-data; boundary=""; charset=utf-8',
    ],
    ids=["quoted-empty", "unquoted-empty", "quoted-empty-with-charset"],
)
async def test_pr21c_multipart_request_rejects_explicit_empty_boundary(
    empty_ct_header: str,
) -> None:
    with pytest.raises(ValueError, match="Invalid multipart boundary"):
        httpx.Request(
            "POST",
            "https://upload.test/empty-boundary",
            headers={"Content-Type": empty_ct_header},
            files={"f": ("a.txt", b"payload")},
        )

    with httpx.Client(transport=httpx.MockTransport(_unreachable_handler)) as sc:
        with pytest.raises(ValueError, match="Invalid multipart boundary"):
            sc.post(
                "https://upload.test/empty-boundary",
                headers={"Content-Type": empty_ct_header},
                files={"f": ("a.txt", b"payload")},
            )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_unreachable_handler)
    ) as ac:
        with pytest.raises(ValueError, match="Invalid multipart boundary"):
            await ac.post(
                "https://upload.test/empty-boundary",
                headers={"Content-Type": empty_ct_header},
                files={"f": ("a.txt", b"payload")},
            )


# ---------------------------------------------------------------------------
# 4. Finding #9 (P2): Headers.__setitem__ ISO-8859-1 -> UTF-8 Transcoding
# ---------------------------------------------------------------------------


def test_pr21c_headers_setitem_transcodes_iso8859_1_no_mojibake_or_duplicates() -> None:
    # Auto-detected ISO-8859-1 + non-ASCII value transcodes existing entries cleanly
    h = httpx.Headers([(b"X-Bin", b"\xff")])
    assert h.encoding == "iso-8859-1"
    h["X-Text"] = "café"
    assert h.encoding == "utf-8"
    assert h["X-Bin"] == "\xff"
    assert h["X-Text"] == "café"
    assert dict(h) == {"x-bin": "\xff", "x-text": "café"}

    # Non-ASCII ISO-8859-1 key replaced cleanly without creating duplicates
    h_key = httpx.Headers([(b"X-\xe9", b"1")])
    assert h_key.encoding == "iso-8859-1"
    h_key["X-é"] = "2"
    assert len(h_key) == 1
    assert h_key.encoding == "utf-8"
    assert h_key["X-é"] == "2"
    assert h_key.multi_items() == [("x-é", "2")]

    # Case-insensitive non-ASCII key replacement & duplicate collapse retains order
    h_dup = httpx.Headers([(b"X-\xc9", b"1"), (b"X-Keep", b"\xff"), (b"X-\xe9", b"2")])
    h_dup["X-é"] = "3"
    assert len(h_dup) == 2
    assert list(h_dup.keys()) == ["x-é", "x-keep"]
    assert h_dup["X-é"] == "3"
    assert h_dup["X-É"] == "3"
    assert h_dup["X-Keep"] == "\xff"

    # Non-Latin-1 UTF-8 characters (e.g. snowman) also coexist losslessly with \xff
    h_snow = httpx.Headers([(b"X-Bin", b"\xff")])
    h_snow["X-Snow"] = "☃"
    assert h_snow.encoding == "utf-8"
    assert h_snow["X-Bin"] == "\xff"
    assert h_snow["X-Snow"] == "☃"

    # ASCII-only __setitem__ preserves original auto-detected ISO-8859-1 raw bytes
    h_ascii_add = httpx.Headers([(b"X-Bin", b"\xff")])
    h_ascii_add["X-Ascii"] = "plain"
    assert h_ascii_add.encoding == "iso-8859-1"
    assert h_ascii_add.raw == [(b"X-Bin", b"\xff"), (b"X-Ascii", b"plain")]

    # Explicit encoding='iso-8859-1' stays ISO-8859-1 (not silently switched)
    h_explicit = httpx.Headers([(b"X-Bin", b"\xff")], encoding="iso-8859-1")
    h_explicit["X-Text"] = "café"
    assert h_explicit.encoding == "iso-8859-1"
    assert h_explicit["X-Bin"] == "\xff"
    assert h_explicit["X-Text"] == "café"
    assert h_explicit.raw == [(b"X-Bin", b"\xff"), (b"X-Text", b"caf\xe9")]

    # Auto-detected UTF-8 headers + non-ASCII __setitem__ works cleanly
    h_u8 = httpx.Headers([(b"X-U8", "☃".encode("utf-8"))])
    h_u8["X-Text"] = "café"
    assert h_u8.encoding == "utf-8"
    assert h_u8["X-U8"] == "☃"
    assert h_u8["X-Text"] == "café"

    # Unencodable value leaves auto-detected ISO-8859-1 Headers unchanged (atomic)
    h_atomic = httpx.Headers([(b"X-Bin", b"\xff")])
    with pytest.raises(UnicodeEncodeError):
        h_atomic["X-Bad"] = "\ud800"
    assert h_atomic.raw == [(b"X-Bin", b"\xff")]
    assert h_atomic.encoding == "iso-8859-1"

    # Works identically even when encoding has not been accessed/cached beforehand
    h_uncached = httpx.Headers([(b"X-Bin", b"\xff")])
    h_uncached["X-Text"] = "café"
    assert h_uncached.encoding == "utf-8"
    assert h_uncached["X-Bin"] == "\xff"
    assert h_uncached["X-Text"] == "café"


def test_pr21c_url_join_enforces_max_url_length() -> None:
    base = httpx.URL("https://origin.test/" + ("a" * 40000) + "/page")
    with pytest.raises(httpx.InvalidURL, match="URL too long"):
        base.join("rel/" + ("b" * 30000))
    with pytest.raises(httpx.InvalidURL, match="URL too long"):
        base.join("?" + ("q" * 30000))
    with pytest.raises(httpx.InvalidURL, match="URL too long"):
        base.join("#" + ("f" * 30000))


def test_pr21c_headers_init_unicode_casefold_consistent_with_setitem_and_del() -> None:
    for h in (
        httpx.Headers({"X-É": "1"}, encoding="utf-8"),
        httpx.Headers({"X-É": "1"}, encoding="iso-8859-1"),
        httpx.Headers({"X-É": "1"}, encoding="utf-16"),
        httpx.Headers([("X-É".encode("utf-8"), b"1")]),
    ):
        assert "X-É" in h
        assert "X-é" in h
        assert h["X-É"] == "1"
        assert h["X-é"] == "1"
        h["X-É"] = "2"
        assert len(h) == 1
        assert h["X-É"] == "2"
        assert h["X-é"] == "2"
        del h["X-É"]
        assert len(h) == 0
        assert "X-É" not in h

    # Mixed ASCII + non-ASCII keys preserve ASCII lookup while case-folding Unicode
    h_mixed = httpx.Headers({"X-Ascii": "a", "X-É": "1"}, encoding="utf-8")
    assert h_mixed["x-ascii"] == "a"
    assert h_mixed["x-é"] == "1"
    h_mixed["X-é"] = "2"
    assert len(h_mixed) == 2
    assert h_mixed["X-É"] == "2"

    # Malformed raw bytes under explicit encoding fall back safely on construction
    h_malformed = httpx.Headers([(b"X-\xff", b"1")], encoding="utf-8")
    assert len(h_malformed) == 1
    assert h_malformed.raw == [(b"X-\xff", b"1")]
