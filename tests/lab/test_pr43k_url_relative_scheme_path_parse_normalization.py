from __future__ import annotations

import pytest

import httpx


@pytest.mark.parametrize(
    ("url", "expected_str"),
    [
        (httpx.URL("", path="http://evil.com"), "./http://evil.com"),
        (httpx.URL(path="http://evil.com/steal"), "./http://evil.com/steal"),
        (
            httpx.URL(path="https://evil.com/p", query=b"a=1", fragment="f"),
            "./https://evil.com/p?a=1#f",
        ),
        (
            httpx.URL("urn:http://evil.com").copy_with(scheme=""),
            "./http://evil.com",
        ),
        (
            httpx.URL("", raw_path=b"http://evil.com/x?k=v"),
            "./http://evil.com/x?k=v",
        ),
        (
            httpx.URL("foo").copy_with(raw_path=b"https://evil.com/y?z=2"),
            "./https://evil.com/y?z=2",
        ),
        (httpx.URL(path="foo+bar-1.0:baz"), "./foo+bar-1.0:baz"),
    ],
)
def test_pr43k_relative_scheme_like_path_is_canonical_at_parse_time(
    url: httpx.URL,
    expected_str: str,
) -> None:
    assert url.scheme == ""
    assert url.host == ""
    assert url.path.startswith("./")
    assert str(url) == expected_str

    # Canonical round-trip & equality invariants hold immediately
    reparsed = httpx.URL(str(url))
    assert url == reparsed
    assert url == expected_str
    assert hash(url) == hash(reparsed)
    assert url != httpx.URL("http://evil.com")

    # Joining onto empty base or relative single-segment base stays disambiguated
    joined_empty = httpx.URL("").join(url)
    assert joined_empty == url
    assert joined_empty.scheme == ""
    assert joined_empty.host == ""
    assert joined_empty.path.startswith("./")

    joined_single = httpx.URL("page").join(url)
    assert joined_single == url
    assert joined_single.scheme == ""
    assert joined_single.host == ""

    # Joining onto trusted absolute base resolves safely under trusted origin
    base = httpx.URL("https://trusted.example/dir/")
    joined_abs = base.join(url)
    assert joined_abs.scheme == "https"
    assert joined_abs.host == "trusted.example"
    assert joined_abs == base.join(str(url))


def test_pr43k_non_scheme_colon_paths_and_dot_segments_remain_intact() -> None:
    # Leading digit cannot parse as a scheme (RFC 3986 §3.1) -> no './' added
    u_digit = httpx.URL(path="123:bar")
    assert u_digit.path == "123:bar"
    assert str(u_digit) == "123:bar"
    assert u_digit == httpx.URL(str(u_digit))
    assert u_digit == "123:bar"

    # Relative path with ':' only after '/' -> no './' added
    u_later = httpx.URL(path="dir/http:bar")
    assert u_later.path == "dir/http:bar"
    assert str(u_later) == "dir/http:bar"
    assert u_later == httpx.URL(str(u_later))

    # Already disambiguated './http://evil.com' -> never double-prefixed
    u_already = httpx.URL("./http://evil.com")
    assert u_already.path == "./http://evil.com"
    assert str(u_already) == "./http://evil.com"

    # Relative join off disambiguated single-segment path resolves sibling cleanly
    assert httpx.URL(path="a:b").join("c") == httpx.URL("c")
    assert httpx.URL(path="a:b").join("d:e") == httpx.URL("d:e")
    assert httpx.URL(path="a:b").join(httpx.URL(path="d:e")) == httpx.URL("./d:e")
