"""PR-74B.1: Inherited '//' path disambiguation on scheme/authority removal.

Specification grounding:
- RFC 3986 §3.3 (Path): If a URI does not contain an authority component, then
  the path cannot begin with two slash characters ("//"). Direct construction
  of a relative URL with an explicit '//' path (e.g. ``URL(path="//evil")``)
  or a scheme-less/authority-less ``"////evil"`` must therefore be rejected
  with ``InvalidURL``.
- WHATWG URL Standard §4.5 (URL serializing) & RFC 3986 §4.2 (Relative
  Reference): When a URL with a scheme and empty authority has a path beginning
  with "//" (e.g. ``http:/.//evil``), serializing inserts ``/.`` so re-parsing
  cannot smuggle an authority component. Likewise, when ``copy_with()`` or
  ``URL(raw, **kwargs)`` strips scheme/authority from a URL whose inherited
  path already starts with "//" (without caller-supplied ``path=`` /
  ``raw_path=``), the path must be disambiguated to ``/.//...`` — matching
  ``URL(str(u), **kwargs)`` and mirroring RFC 3986 §4.2's ``./`` prefix for
  colon-bearing first segments (``URL("urn:http://evil").copy_with(scheme=None)
  == URL("./http://evil")``).
- Conversely, retaining ANY authority component (``host``, ``userinfo``, or
  ``port``) keeps ``//...`` unchanged without ``/.`` disambiguation.
"""

from __future__ import annotations

import pytest

import httpx
from httpx._urlparse import urlparse


@pytest.mark.parametrize(
    "base_url, kwargs, expected_str, expected_path",
    [
        ("http:/.//evil", {"scheme": None}, "/.//evil", "/.//evil"),
        ("http:/.///evil", {"scheme": None}, "/.///evil", "/.///evil"),
        (
            "http:/.//evil?a=1#frag",
            {"scheme": None},
            "/.//evil?a=1#frag",
            "/.//evil",
        ),
        (
            "http:/.//evil",
            {"scheme": None, "query": b"x=1"},
            "/.//evil?x=1",
            "/.//evil",
        ),
        (
            "http://example.com//evil",
            {"scheme": None, "host": ""},
            "/.//evil",
            "/.//evil",
        ),
        (
            "http://example.com//evil",
            {"scheme": None, "host": None},
            "/.//evil",
            "/.//evil",
        ),
        (
            "http://example.com//evil",
            {"scheme": None, "netloc": b""},
            "/.//evil",
            "/.//evil",
        ),
        (
            "//example.com//evil",
            {"host": ""},
            "/.//evil",
            "/.//evil",
        ),
        (
            "//example.com//evil",
            {"netloc": b""},
            "/.//evil",
            "/.//evil",
        ),
        (
            "http://u:p@example.com:8080//evil",
            {"scheme": None, "userinfo": None, "netloc": b""},
            "/.//evil",
            "/.//evil",
        ),
        (
            "http://u:p@example.com:8080//evil",
            {
                "scheme": None,
                "username": None,
                "password": None,
                "host": "",
                "port": None,
            },
            "/.//evil",
            "/.//evil",
        ),
        (
            "//u@//evil",
            {"username": None},
            "/.//evil",
            "/.//evil",
        ),
    ],
    ids=[
        "hostless-http-strip-scheme",
        "hostless-http-triple-slash-strip-scheme",
        "hostless-http-preserve-query-fragment",
        "hostless-http-strip-scheme-and-set-query",
        "http-strip-scheme-empty-host",
        "http-strip-scheme-none-host",
        "http-strip-scheme-empty-netloc",
        "scheme-relative-empty-host",
        "scheme-relative-empty-netloc",
        "full-authority-strip-scheme-userinfo-netloc",
        "full-authority-strip-all-parts",
        "userinfo-only-strip-username",
    ],
)
def test_pr74b1_copy_with_and_url_str_disambiguate_inherited_double_slash_path(
    base_url: str,
    kwargs: dict[str, object],
    expected_str: str,
    expected_path: str,
) -> None:
    """WHATWG §4.5 / RFC 3986 §3.3: inherited '//' path becomes '/.//...' when
    both scheme and authority are stripped, with 1:1 parity across URL.copy_with,
    URL(raw, **kwargs), and URL(str(u), **kwargs).
    """
    u = httpx.URL(base_url)
    copied = u.copy_with(**kwargs)
    from_str = httpx.URL(base_url, **kwargs)
    from_str_of_u = httpx.URL(str(u), **kwargs)

    assert copied == from_str == from_str_of_u
    assert str(copied) == expected_str
    assert copied.scheme == ""
    assert copied.host == ""
    assert copied.path == expected_path

    # Round-trip invariant: serialized relative URL must never smuggle authority.
    reparsed = httpx.URL(str(copied))
    assert reparsed == copied
    assert reparsed.host == ""


def test_pr74b1_chained_strip_host_then_scheme_and_parse_result_authority() -> None:
    """Chained host->scheme stripping and ParseResult.copy_with(authority=...)
    must both disambiguate inherited '//' paths safely.
    """
    step1 = httpx.URL("http://example.com//evil").copy_with(host="")
    assert str(step1) == "http:/.//evil"
    step2 = step1.copy_with(scheme=None)
    assert str(step2) == "/.//evil"
    assert step2.host == ""
    assert step2.scheme == ""
    assert step2.path == "/.//evil"
    assert httpx.URL(str(step2)) == step2

    # Direct ParseResult.copy_with parity (including authority= kwarg).
    parsed = urlparse("http:/.//evil").copy_with(scheme=None)
    assert str(parsed) == "/.//evil"
    assert parsed.path == "/.//evil"

    parsed_auth_empty = urlparse("http://example.com//evil").copy_with(
        scheme=None, authority=""
    )
    assert str(parsed_auth_empty) == "/.//evil"
    assert parsed_auth_empty.path == "/.//evil"

    parsed_rel_auth_none = urlparse("//example.com//evil").copy_with(authority=None)
    assert str(parsed_rel_auth_none) == "/.//evil"
    assert parsed_rel_auth_none.path == "/.//evil"

    parsed_full_auth_none = urlparse("http://u:p@example.com:8080//evil").copy_with(
        scheme=None, authority=None
    )
    assert str(parsed_full_auth_none) == "/.//evil"
    assert parsed_full_auth_none.path == "/.//evil"


def test_pr74b1_retains_double_slash_when_authority_remains_and_normal_paths() -> None:
    """RFC 3986 §3.3: retaining host, userinfo, or port keeps an authority
    component, so '//...' paths remain valid without '/.' disambiguation.
    """
    with_host = httpx.URL("http://example.com//evil").copy_with(scheme=None)
    assert str(with_host) == "//example.com//evil"
    assert with_host.host == "example.com"
    assert with_host.path == "//evil"

    with_userinfo = httpx.URL("http://u:p@example.com//evil").copy_with(
        scheme=None, host=""
    )
    assert str(with_userinfo) == "//u:p@//evil"
    assert with_userinfo.userinfo == b"u:p"
    assert with_userinfo.path == "//evil"

    with_port = httpx.URL("http://example.com:8080//evil").copy_with(
        scheme=None, host=""
    )
    assert str(with_port) == "//:8080//evil"
    assert with_port.port == 8080
    assert with_port.path == "//evil"

    normal = httpx.URL("http://example.com/a/b").copy_with(scheme=None, host="")
    assert str(normal) == "/a/b"
    assert normal.path == "/a/b"


@pytest.mark.parametrize(
    "base, kwargs",
    [
        ("", {"path": "//evil"}),
        ("", {"raw_path": b"//evil"}),
        (
            httpx.URL("http://example.com"),
            {"scheme": None, "host": "", "path": "//evil"},
        ),
        (
            httpx.URL("http://example.com"),
            {"scheme": None, "host": "", "raw_path": b"//evil"},
        ),
        (
            httpx.URL("http:/.//evil"),
            {"scheme": None, "path": "//evil"},
        ),
        (
            "http://example.com//evil",
            {"scheme": None, "host": "", "path": "//evil"},
        ),
        ("////evil", {}),
        ("////evil", {"query": b"x=1"}),
    ],
    ids=[
        "empty-url-explicit-path",
        "empty-url-explicit-raw-path",
        "copy-with-explicit-path",
        "copy-with-explicit-raw-path",
        "hostless-copy-with-explicit-path",
        "str-url-explicit-path",
        "four-slash-relative-no-kwargs",
        "four-slash-relative-with-query",
    ],
)
def test_pr74b1_explicit_or_unschemed_double_slash_path_still_rejected(
    base: str | httpx.URL, kwargs: dict[str, object]
) -> None:
    """RFC 3986 §3.3: caller-supplied '//' path on a relative URL and raw
    '////evil' without original scheme/authority must still raise InvalidURL.
    """
    with pytest.raises(
        httpx.InvalidURL, match="Relative URLs cannot have a path starting with '//'"
    ):
        if isinstance(base, httpx.URL):
            base.copy_with(**kwargs)
        else:
            httpx.URL(base, **kwargs)
