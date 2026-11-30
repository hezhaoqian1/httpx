from __future__ import annotations

import pytest

import httpx


@pytest.mark.parametrize(
    "raw_url",
    [
        ":",
        ":abc",
        ":abc?q=1#frag",
        ":/foo/bar",
        ":https://evil.com/steal",
        ":http://evil.com/steal",
    ],
)
def test_pr42d_leading_colon_without_authority_raises_invalid_url(
    raw_url: str,
) -> None:
    with pytest.raises(
        httpx.InvalidURL,
        match="Relative URLs cannot have a path starting with ':'",
    ):
        httpx.URL(raw_url)

    with pytest.raises(
        httpx.InvalidURL,
        match="Relative URLs cannot have a path starting with ':'",
    ):
        httpx.URL("https://trusted.example/dir/").join(raw_url)


def test_pr42d_upstream_schemeless_authority_preserved() -> None:
    # Upstream tests/models/test_url.py::test_url_no_scheme explicitly requires
    # URL("://example.com") to parse as scheme="", host="example.com", path="/".
    url = httpx.URL("://example.com")
    assert url.scheme == ""
    assert url.host == "example.com"
    assert url.path == "/"
    assert str(url) == "//example.com"
    assert httpx.URL(str(url)) == url


@pytest.mark.parametrize(
    ("url", "expected_str", "expected_joined"),
    [
        (
            httpx.URL("urn:http://evil.com").copy_with(scheme=""),
            "./http://evil.com",
            "https://trusted.example/dir/http://evil.com",
        ),
        (
            httpx.URL("", path="http://evil.com"),
            "./http://evil.com",
            "https://trusted.example/dir/http://evil.com",
        ),
        (
            httpx.URL(path="https://evil.com/steal", query=b"a=1", fragment="frag"),
            "./https://evil.com/steal?a=1#frag",
            "https://trusted.example/dir/https://evil.com/steal?a=1#frag",
        ),
        (
            httpx.URL(path="foo+bar-1.0:baz"),
            "./foo+bar-1.0:baz",
            "https://trusted.example/dir/foo+bar-1.0:baz",
        ),
    ],
)
def test_pr42d_relative_colon_path_serialization_prevents_scheme_smuggling(
    url: httpx.URL, expected_str: str, expected_joined: str
) -> None:
    serialized = str(url)
    assert serialized == expected_str

    # Re-parsing serialized form MUST stay relative with empty scheme and host
    reparsed = httpx.URL(serialized)
    assert reparsed.scheme == ""
    assert reparsed.host == ""
    assert str(reparsed) == serialized
    assert httpx.URL(str(reparsed)) == reparsed

    # Joining object vs serialized string MUST stay on trusted origin identically
    base = httpx.URL("https://trusted.example/dir/")
    joined_obj = base.join(url)
    joined_str = base.join(serialized)
    assert joined_obj == joined_str
    assert str(joined_obj) == expected_joined
    assert joined_obj.host == "trusted.example"


def test_pr42d_unambiguous_relative_colon_paths_unchanged() -> None:
    # Leading digit cannot parse as a scheme per RFC 3986 §3.1
    u_digit = httpx.URL(path="123:bar")
    assert str(u_digit) == "123:bar"
    assert httpx.URL(str(u_digit)) == u_digit
    assert u_digit == "123:bar"

    # Colon after '/' is not in the first segment
    u_later = httpx.URL(path="foo/bar:baz")
    assert str(u_later) == "foo/bar:baz"
    assert httpx.URL(str(u_later)) == u_later
    assert u_later == "foo/bar:baz"

    # Already prefixed with './' must NOT double-prefix
    u_prefixed = httpx.URL("./http://evil.com")
    assert str(u_prefixed) == "./http://evil.com"
    assert httpx.URL(str(u_prefixed)) == u_prefixed
