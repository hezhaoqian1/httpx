from __future__ import annotations

from urllib.parse import urlencode

import pytest

import httpx
from httpx._types import QueryParamTypes
from httpx._urlparse import (
    HOST_SAFE,
    MAX_URL_LENGTH,
    PATH_SAFE,
    encode_host,
    normalize_path,
    percent_encoded,
    quote,
    urlparse,
)


class _SubQueryParams(httpx.QueryParams):
    pass


class _SubURL(httpx.URL):
    pass


def test_pr25b_urlparse_relative_and_http_fastpaths() -> None:
    # Clean relative path (ultra-fast path: no ?, #, control chars, or unsafe chars)
    rel = urlparse("/v1/users/42")
    assert (rel.scheme, rel.userinfo, rel.host, rel.port) == ("", "", "", None)
    assert (rel.path, rel.query, rel.fragment) == ("/v1/users/42", None, None)

    # Relative paths with ?, #, empty ?, empty #, and unsafe characters
    rel_q = urlparse("/b/c?x=1")
    assert (rel_q.path, rel_q.query, rel_q.fragment) == ("/b/c", "x=1", None)

    rel_qf = urlparse("/a b/c?x=hello world#sec 1")
    assert rel_qf.path == "/a%20b/c"
    assert rel_qf.query == "x=hello%20world"
    assert rel_qf.fragment == "sec%201"

    rel_hash_before_q = urlparse("/#a?b")
    assert (
        rel_hash_before_q.path,
        rel_hash_before_q.query,
        rel_hash_before_q.fragment,
    ) == (
        "/",
        None,
        "a?b",
    )

    rel_empty_q = urlparse("/a?")
    assert (rel_empty_q.path, rel_empty_q.query, rel_empty_q.fragment) == (
        "/a",
        "",
        None,
    )

    rel_empty_f = urlparse("/a#")
    assert (rel_empty_f.path, rel_empty_f.query, rel_empty_f.fragment) == (
        "/a",
        None,
        "",
    )

    # http:// and https:// fast paths (with and without slash, query, fragment, port)
    http_no_slash = urlparse("http://example.com")
    assert (http_no_slash.scheme, http_no_slash.host, http_no_slash.path) == (
        "http",
        "example.com",
        "",
    )
    http_q_no_slash = urlparse("http://example.com?a=1#frag")
    assert (
        http_q_no_slash.host,
        http_q_no_slash.path,
        http_q_no_slash.query,
        http_q_no_slash.fragment,
    ) == ("example.com", "", "a=1", "frag")

    https_abs = urlparse("https://api.example.com/v1/users/42?a=1&b=2")
    assert (
        https_abs.scheme,
        https_abs.host,
        https_abs.port,
        https_abs.path,
        https_abs.query,
    ) == ("https", "api.example.com", None, "/v1/users/42", "a=1&b=2")

    # Non-http/https and uppercase schemes fall through to URL_REGEX
    upper = urlparse("HTTPS://API.EXAMPLE.COM/v1/./users/../items?q=1#top")
    assert str(upper) == "https://api.example.com/v1/items?q=1#top"

    ftp = urlparse("ftp://user:pass@files.example.com:2121/pub")
    assert (ftp.scheme, ftp.userinfo, ftp.host, ftp.port, ftp.path) == (
        "ftp",
        "user:pass",
        "files.example.com",
        2121,
        "/pub",
    )


def test_pr25b_urlparse_length_and_control_char_invariants() -> None:
    # Control chars must still be rejected with exact position even on leading '/'
    with pytest.raises(
        httpx.InvalidURL, match=r"Invalid non-printable ASCII.*position 3"
    ):
        urlparse("/ab\nc")
    with pytest.raises(
        httpx.InvalidURL, match=r"Invalid non-printable ASCII.*position 1"
    ):
        urlparse("/\x7f")

    # Long relative URL (> 5000 chars) exercises _check_url_length in relative fast path
    long_ok_rel = urlparse("/" + "a" * 5500 + "?k=1")
    assert len(long_ok_rel.path) == 5501
    assert long_ok_rel.query == "k=1"

    # Percent-encoding expansion past MAX_URL_LENGTH must still raise InvalidURL
    with pytest.raises(httpx.InvalidURL, match="URL too long"):
        urlparse("/" + " " * 25000)

    # Long absolute URL (> 5000 chars) valid vs overflow after percent-encoding
    long_ok_abs = urlparse("https://example.com/" + "a" * 5500)
    assert len(long_ok_abs.path) == 5501
    with pytest.raises(httpx.InvalidURL, match="URL too long"):
        urlparse("https://example.com/" + " " * 25000)

    # Kwargs popped (username/password) must STILL enforce _check_url_length
    with pytest.raises(httpx.InvalidURL, match="URL too long"):
        urlparse("https://example.com", username="a" * (MAX_URL_LENGTH - 5))

    # Port boundaries: normal (< 100000), large (>= 100000), and huge overflow
    normal_port = urlparse("https://example.com:8443/path")
    assert normal_port.port == 8443

    large_port = urlparse("https://example.com:123456/path")
    assert large_port.port == 123456

    with pytest.raises(httpx.InvalidURL, match="URL too long"):
        urlparse("https://example.com:" + "9" * (MAX_URL_LENGTH - 10))


def test_pr25b_encode_host_normalize_path_and_quote_edges() -> None:
    # Direct helper calls covering empty/no-dot/non-IP/punycode edge branches
    assert encode_host("") == ""
    assert encode_host("123example.com") == "123example.com"
    assert encode_host("[invalid") == "%5binvalid"
    assert encode_host("myxn--host.com") == "myxn--host.com"
    assert encode_host("xn--fiqs8s.icom.museum") == "xn--fiqs8s.icom.museum"
    assert encode_host("sub.xn--fiqs8s.icom.museum") == "sub.xn--fiqs8s.icom.museum"
    assert encode_host("中国.icom.museum") == "xn--fiqs8s.icom.museum"
    assert encode_host("127.0.0.1") == "127.0.0.1"
    assert encode_host("[::1]") == "::1"
    assert encode_host("bad host.com") == "bad%20host.com"

    assert normalize_path("/no/dots/here") == "/no/dots/here"
    assert normalize_path("/a/./b/../c") == "/a/c"

    # URL.host punycode guard edge cases
    assert httpx.URL("https://myxn--host.com").host == "myxn--host.com"
    assert httpx.URL("https://xn--fiqs8s.icom.museum").host == "中国.icom.museum"

    # quote() and percent_encoded() branches (cached/uncached, with/without '%')
    assert quote("", safe=PATH_SAFE) == ""
    assert quote("/pa%20th", safe=PATH_SAFE) == "/pa%20th"
    assert quote("/pa th", safe=PATH_SAFE) == "/pa%20th"
    assert quote("/pa%20 th", safe=PATH_SAFE) == "/pa%20%20th"
    assert quote("a%20b", safe="") == "a%20b"
    assert quote("a%ZZb", safe="") == "a%25ZZb"
    assert quote("a b", safe=HOST_SAFE) == "a%20b"
    assert percent_encoded("abc", safe="") == "abc"
    assert percent_encoded("a b", safe="") == "a%20b"


def test_pr25b_parse_result_and_url_copy_with_fastpaths() -> None:
    base = httpx.URL("https://api.example.com/v1/users")

    # Empty copy_with()
    cloned = base.copy_with()
    assert cloned == base
    assert cloned is not base

    # raw_path fast path: clean, with dot segments, with spaces, with query, with None
    assert (
        base.copy_with(raw_path=b"/v1/items?x=1")
        == "https://api.example.com/v1/items?x=1"
    )
    assert (
        base.copy_with(raw_path=b"/v1/./a/../items?x=1")
        == "https://api.example.com/v1/items?x=1"
    )
    assert base.copy_with(raw_path=b"/v1/my items?q=hello world") == (
        "https://api.example.com/v1/my%20items?q=hello%20world"
    )
    assert base.copy_with(raw_path=b"/v1/my items/./../clean") == (
        "https://api.example.com/v1/clean"
    )
    assert base.copy_with(raw_path=b"/v1/items") == "https://api.example.com/v1/items"
    assert base.copy_with(raw_path=b"") == "https://api.example.com"
    assert (
        httpx.URL("https://api.example.com/a?b=1").copy_with(raw_path=None)
        == "https://api.example.com"
    )

    # raw_path validation errors (type, relative path, #, control chars, length)
    with pytest.raises(
        TypeError, match="Argument 'raw_path' must be bytes but got str"
    ):
        base.copy_with(raw_path="/v1/items")
    with pytest.raises(httpx.InvalidURL, match="path must be empty or begin with '/'"):
        base.copy_with(raw_path=b"relative/path")
    with pytest.raises(httpx.InvalidURL, match="Invalid URL component 'path'"):
        base.copy_with(raw_path=b"/v1/a#frag")
    with pytest.raises(httpx.InvalidURL, match="Invalid URL component 'query'"):
        base.copy_with(raw_path=b"/v1/items?a=1#frag")
    with pytest.raises(httpx.InvalidURL, match="Invalid non-printable ASCII"):
        base.copy_with(raw_path=b"/v1/items\n?a=1")
    with pytest.raises(httpx.InvalidURL, match="Invalid non-printable ASCII"):
        base.copy_with(raw_path=b"/v1/items?a=\r1")
    with pytest.raises(httpx.InvalidURL, match="URL component 'query' too long"):
        base.copy_with(raw_path=b"/v1?" + b"a" * (MAX_URL_LENGTH + 1))

    # Direct ParseResult.copy_with(raw_path=...) and copy_with(path=...)
    pr = urlparse("https://api.example.com/v1/users?k=1#f")
    assert (
        str(pr.copy_with(raw_path="/v2/items?z=2"))
        == "https://api.example.com/v2/items?z=2#f"
    )
    assert (
        str(pr.copy_with(path="/v2/items")) == "https://api.example.com/v2/items?k=1#f"
    )
    assert (
        str(pr.copy_with(path="/v2/./a/../items"))
        == "https://api.example.com/v2/items?k=1#f"
    )
    assert (
        str(pr.copy_with(path="/v2/my items"))
        == "https://api.example.com/v2/my%20items?k=1#f"
    )
    assert str(pr.copy_with(path=None)) == "https://api.example.com?k=1#f"

    with pytest.raises(httpx.InvalidURL, match="Invalid URL component 'path'"):
        pr.copy_with(path="/a?b")
    with pytest.raises(httpx.InvalidURL, match="Invalid URL component 'path'"):
        pr.copy_with(path="/a#b")
    with pytest.raises(httpx.InvalidURL, match="path must be empty or begin with '/'"):
        pr.copy_with(path="relative")

    # Relative ParseResult raw_path/path falls back cleanly to urlparse
    rel_pr = urlparse("/a")
    assert str(rel_pr.copy_with(raw_path="/b?x=1")) == "/b?x=1"
    assert str(rel_pr.copy_with(path="/c")) == "/c"


def test_pr25b_url_init_params_join_eq_and_subclasses() -> None:
    qp = httpx.QueryParams({"a": "1", "b": "2"})
    empty_qp = httpx.QueryParams()

    # Exact QueryParams in URL(...) init and copy_with(...)
    u1 = httpx.URL("https://api.example.com/v1", params=qp)
    assert str(u1) == "https://api.example.com/v1?a=1&b=2"
    u2 = httpx.URL("https://api.example.com/v1?old=1", params=empty_qp)
    assert str(u2) == "https://api.example.com/v1"

    base = httpx.URL("https://api.example.com/v1?old=1")
    assert str(base.copy_with(params=qp)) == "https://api.example.com/v1?a=1&b=2"
    assert str(base.copy_with(params=empty_qp)) == "https://api.example.com/v1"
    assert str(base.copy_with(params={"a": []})) == "https://api.example.com/v1"

    # Oversized QueryParams query component and total URL limit
    with pytest.raises(httpx.InvalidURL, match="URL component 'query' too long"):
        base.copy_with(params=httpx.QueryParams({"a": "x" * MAX_URL_LENGTH}))
    with pytest.raises(httpx.InvalidURL, match="URL too long"):
        base.copy_with(params=httpx.QueryParams({"a": "x" * (MAX_URL_LENGTH - 10)}))

    # Subclass contracts for QueryParams and URL
    sub_qp = _SubQueryParams({"k": "v"})
    assert str(base.copy_with(params=sub_qp)) == "https://api.example.com/v1?k=v"
    assert str(httpx.URL("https://api.example.com/v1", params=sub_qp)) == (
        "https://api.example.com/v1?k=v"
    )

    sub_url = _SubURL("https://api.example.com/a")
    assert str(sub_url.copy_with(params=qp)) == "https://api.example.com/a?a=1&b=2"
    assert str(sub_url.join("/b/c?x=1")) == "https://api.example.com/b/c?x=1"

    # Invalid URL types with kwargs and in join()
    with pytest.raises(TypeError, match="Expected str or httpx.URL"):
        httpx.URL(123, scheme="https")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="Expected str or httpx.URL"):
        base.join(123)  # type: ignore[arg-type]

    # URL.join() with URL instance and length overflow
    assert base.join(httpx.URL("/b/c?x=1")) == "https://api.example.com/b/c?x=1"
    long_base = httpx.URL(
        "https://api.example.com/" + "a" * (MAX_URL_LENGTH - 40) + "/"
    )
    with pytest.raises(httpx.InvalidURL, match="URL too long"):
        long_base.join("b" * 100)

    # URL.__eq__ edge cases (invalid URL string and non-string/non-URL)
    assert (base == "http://[::invalid") is False
    assert (base == 12345) is False


@pytest.mark.parametrize(
    "raw",
    [
        {},
        {"": ""},
        {"a": "1", "b": "2"},
        {"unreserved": "AZaz09-._~"},
        {"space key": "hello world+plus/slash?q=1&b=2#h"},
        {"symbols": "!$'()*,;:@[]\"<>\\^`{|}~%100"},
        {"unicode": "café 中国 🚀"},
        (("dup", "1"), ("dup", "two words"), ("empty", "")),
    ],
)
def test_pr25b_queryparams_str_matches_urlencode_byte_for_byte(
    raw: QueryParamTypes,
) -> None:
    qp = httpx.QueryParams(raw)
    assert str(qp) == urlencode(qp.multi_items())


def test_pr25b_queryparams_init_and_mutation_immutability() -> None:
    assert dict(httpx.QueryParams(None)) == {}
    assert dict(httpx.QueryParams("")) == {}
    assert dict(httpx.QueryParams(b"")) == {}
    assert httpx.QueryParams(b"a=1&b=2").multi_items() == [("a", "1"), ("b", "2")]

    q0 = httpx.QueryParams("a=1&b=2")
    q_set = q0.set("a", "9")
    q_add = q0.add("a", "3")
    q_rem = q0.remove("b")
    q_merge_qp = q0.merge(httpx.QueryParams("b=20&c=30"))
    q_merge_sub = q0.merge(_SubQueryParams("c=40"))
    q_merge_dict = q0.merge({"d": "50"})

    # Original q0 must remain completely untouched
    assert q0.multi_items() == [("a", "1"), ("b", "2")]
    assert q_set.multi_items() == [("a", "9"), ("b", "2")]
    assert q_add.multi_items() == [("a", "1"), ("a", "3"), ("b", "2")]
    assert q_rem.multi_items() == [("a", "1")]
    assert q_merge_qp.multi_items() == [("a", "1"), ("b", "20"), ("c", "30")]
    assert q_merge_sub.multi_items() == [("a", "1"), ("b", "2"), ("c", "40")]
    assert q_merge_dict.multi_items() == [("a", "1"), ("b", "2"), ("d", "50")]
