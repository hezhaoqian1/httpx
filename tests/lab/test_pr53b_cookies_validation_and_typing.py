from __future__ import annotations

import typing
from types import MappingProxyType

import pytest

import httpx
from httpx._models import _scope_cookies_for_url


def test_pr53b_cookie_types_accepts_mapping_without_type_ignore() -> None:
    ro = MappingProxyType({"sid": "abc", "theme": "dark"})
    cookies = httpx.Cookies(ro)
    assert dict(cookies) == {"sid": "abc", "theme": "dark"}

    scoped = _scope_cookies_for_url(ro, "https://example.com/")
    assert isinstance(scoped, httpx.Cookies)
    assert dict(scoped) == {"sid": "abc", "theme": "dark"}

    with httpx.Client(
        base_url="https://example.com", cookies=ro, trust_env=False
    ) as client:
        assert dict(client.cookies) == {"sid": "abc", "theme": "dark"}


def test_pr53b_cookies_and_scope_reject_bad_list_item_unpacking() -> None:
    bad_items: list[typing.Any] = [
        ["ab"],
        [b"ab"],
        [bytearray(b"ab")],
        [memoryview(b"ab")],
        [{"a": "1", "b": "2"}],
        [123],
    ]
    for bad in bad_items:
        with pytest.raises(TypeError, match="Invalid cookie item"):
            httpx.Cookies(bad)
        with pytest.raises(TypeError, match="Invalid cookie item"):
            _scope_cookies_for_url(bad, "https://example.com/")

    bad_lengths: list[typing.Any] = [
        [("only-one",)],
        [("a", "1", "extra")],
    ]
    for bad in bad_lengths:
        with pytest.raises(ValueError, match="Expected a 2-tuple"):
            httpx.Cookies(bad)
        with pytest.raises(ValueError, match="Expected a 2-tuple"):
            _scope_cookies_for_url(bad, "https://example.com/")

    # Valid list of 2-element list/tuple pairs still works
    valid_pairs: typing.Any = [["a", "1"], ("b", "2")]
    c = httpx.Cookies(valid_pairs)
    assert dict(c) == {"a": "1", "b": "2"}
    scoped = _scope_cookies_for_url(valid_pairs, "https://example.com/")
    assert isinstance(scoped, httpx.Cookies)
    assert dict(scoped) == {"a": "1", "b": "2"}


def test_pr53b_cookies_domain_and_path_type_validation() -> None:
    c = httpx.Cookies({"a": "1"})
    bad_domains: list[typing.Any] = [123, b"example.com", ["example.com"]]
    for bad_domain in bad_domains:
        with pytest.raises(TypeError, match="Cookie domain must be str"):
            c.set("x", "1", domain=bad_domain)
        with pytest.raises(TypeError, match="Cookie domain must be str"):
            c.get("a", domain=bad_domain)
        with pytest.raises(TypeError, match="Cookie domain must be str"):
            c.delete("a", domain=bad_domain)
        with pytest.raises(TypeError, match="Cookie domain must be str"):
            c.clear(domain=bad_domain)

    bad_paths: list[typing.Any] = [123, None, b"/"]
    for bad_path in bad_paths:
        with pytest.raises(TypeError, match="Cookie path must be str"):
            c.set("x", "1", domain="example.com", path=bad_path)
