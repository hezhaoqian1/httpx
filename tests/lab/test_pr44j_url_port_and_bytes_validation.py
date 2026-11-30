from __future__ import annotations

import typing

import pytest

import httpx
from httpx._urlparse import normalize_port, urlparse


@pytest.mark.parametrize(
    "bad_port",
    [
        10**5000,
        -(10**5000),
    ],
    ids=["positive-huge-int", "negative-huge-int"],
)
def test_pr44j_huge_port_int_raises_invalid_url(bad_port: int) -> None:
    with pytest.raises(httpx.InvalidURL, match="Invalid port"):
        httpx.URL("http://example.com", port=bad_port)

    with pytest.raises(httpx.InvalidURL, match="Invalid port"):
        httpx.URL("http://example.com").copy_with(port=bad_port)

    urlparse_any: typing.Any = urlparse
    with pytest.raises(httpx.InvalidURL, match="Invalid port"):
        urlparse_any("http://example.com", port=bad_port)

    with pytest.raises(httpx.InvalidURL, match="Invalid port"):
        normalize_port(bad_port, "http")


def test_pr44j_port_bool_negative_and_pr14_over_65535_compatibility() -> None:
    for bad_port in (True, False, -1):
        with pytest.raises(httpx.InvalidURL, match="Invalid port"):
            httpx.URL("http://example.com", port=bad_port)
        with pytest.raises(httpx.InvalidURL, match="Invalid port"):
            normalize_port(bad_port, "http")

    # Preserve PR-14 compatibility: ports > 65535 still parse as URLs and are
    # rejected at the transport layer rather than URL construction.
    url_kw = httpx.URL("http://example.com", port=70000)
    assert url_kw.port == 70000
    assert str(url_kw) == "http://example.com:70000"

    url_str = httpx.URL("http://example.com:70000")
    assert url_str.port == 70000
    assert str(url_str) == "http://example.com:70000"

    assert normalize_port(70000, "http") == 70000
    assert normalize_port(80, "http") is None
    assert normalize_port(8080, "http") == 8080
    assert urlparse("http://example.com", port="8080").port == 8080
    assert httpx.URL("http://example.com:8080").copy_with(port=None).port is None


@pytest.mark.parametrize(
    "kwarg_name,bad_bytes",
    [
        ("raw_path", b"/\xff"),
        ("query", b"\xff"),
        ("userinfo", b"\xff"),
        ("netloc", b"ex\xff.com"),
    ],
    ids=["raw_path", "query", "userinfo", "netloc"],
)
def test_pr44j_non_ascii_bytes_kwargs_raise_invalid_url(
    kwarg_name: str, bad_bytes: bytes
) -> None:
    expected = f"Invalid non-ASCII bytes for URL component {kwarg_name!r}"

    with pytest.raises(httpx.InvalidURL, match=expected) as exc_init:
        httpx.URL("http://example.com", **{kwarg_name: bad_bytes})
    assert isinstance(exc_init.value.__cause__, UnicodeDecodeError)

    base = httpx.URL("http://example.com")
    with pytest.raises(httpx.InvalidURL, match=expected) as exc_copy:
        base.copy_with(**{kwarg_name: bad_bytes})
    assert isinstance(exc_copy.value.__cause__, UnicodeDecodeError)


def test_pr44j_copy_with_raw_path_multi_kwarg_and_valid_ascii_bytes() -> None:
    base = httpx.URL("http://example.com/old")

    # Multi-kwarg copy_with exercises URL.__init__ bytes decode path for raw_path.
    with pytest.raises(
        httpx.InvalidURL,
        match="Invalid non-ASCII bytes for URL component 'raw_path'",
    ) as exc_multi:
        base.copy_with(raw_path=b"/\xff", fragment="top")
    assert isinstance(exc_multi.value.__cause__, UnicodeDecodeError)

    # Valid ASCII bytes continue working cleanly across all bytes kwargs.
    updated = base.copy_with(
        userinfo=b"alice:pw",
        netloc=b"api.example.com:8080",
        raw_path=b"/v2/items?limit=10",
    )
    assert str(updated) == "http://alice:pw@api.example.com:8080/v2/items?limit=10"
    assert base.copy_with(raw_path=b"/v3?a=1").raw_path == b"/v3?a=1"
    assert base.copy_with(query=b"x=1").query == b"x=1"
