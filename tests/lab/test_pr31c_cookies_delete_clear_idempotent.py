from __future__ import annotations

import http.cookiejar
import typing

import pytest

import httpx


def _make_default_cookies() -> httpx.Cookies:
    return httpx.Cookies()


def _make_stdlib_jar_cookies() -> httpx.Cookies:
    return httpx.Cookies(http.cookiejar.CookieJar())


_JAR_FACTORIES: list[typing.Callable[[], httpx.Cookies]] = [
    _make_default_cookies,
    _make_stdlib_jar_cookies,
]


@pytest.mark.parametrize(
    "make_cookies",
    _JAR_FACTORIES,
    ids=["strict_jar", "stdlib_jar"],
)
def test_cookies_delete_idempotent_all_combinations(
    make_cookies: typing.Callable[[], httpx.Cookies],
) -> None:
    cookies = make_cookies()

    # Empty jar: all 4 (domain, path) combinations are idempotent no-ops
    cookies.delete("missing")
    cookies.delete("missing", domain="example.com")
    cookies.delete("missing", path="/app")
    cookies.delete("missing", domain="example.com", path="/app")
    assert len(cookies) == 0

    cookies.set("a", "1", domain="example.com", path="/app")
    cookies.set("b", "2", domain="example.com", path="/app")
    cookies.set("a", "3", domain="example.com", path="/other")
    cookies.set("a", "4", domain="other.test", path="/app")

    # Missing name / path / domain across all combinations leave siblings untouched
    cookies.delete("nope")
    cookies.delete("nope", domain="example.com")
    cookies.delete("nope", path="/app")
    cookies.delete("nope", domain="example.com", path="/app")
    cookies.delete("a", domain="example.com", path="/missing")
    cookies.delete("a", domain="missing.test", path="/app")
    cookies.delete("a", domain="missing.test")
    cookies.delete("a", path="/missing")
    assert len(cookies) == 4

    # Delete exact (domain, path) target twice: first removes, second is no-op
    cookies.delete("a", domain="example.com", path="/app")
    cookies.delete("a", domain="example.com", path="/app")
    assert cookies.get("a", domain="example.com", path="/app") is None
    assert cookies.get("b", domain="example.com", path="/app") == "2"
    assert cookies.get("a", domain="example.com", path="/other") == "3"
    assert cookies.get("a", domain="other.test", path="/app") == "4"

    # Delete by domain only (and repeat)
    cookies.delete("a", domain="example.com")
    cookies.delete("a", domain="example.com")
    assert cookies.get("a", domain="example.com", path="/other") is None
    assert cookies.get("b", domain="example.com", path="/app") == "2"
    assert cookies.get("a", domain="other.test", path="/app") == "4"

    # Delete by path only (and repeat)
    cookies.delete("a", path="/app")
    cookies.delete("a", path="/app")
    assert cookies.get("a", domain="other.test", path="/app") is None
    assert cookies.get("b", domain="example.com", path="/app") == "2"

    # Delete by name only (and repeat)
    cookies.delete("b")
    cookies.delete("b")
    assert len(cookies) == 0


@pytest.mark.parametrize(
    "make_cookies",
    _JAR_FACTORIES,
    ids=["strict_jar", "stdlib_jar"],
)
def test_cookies_delete_normalized_domains_idempotent(
    make_cookies: typing.Callable[[], httpx.Cookies],
) -> None:
    cookies = make_cookies()
    cookies.set("idn", "1", domain="müller.de", path="/shop")
    cookies.set("idn_keep", "2", domain="müller.de", path="/other")
    cookies.set("v6", "3", domain="[2001:db8::1]", path="/api")
    cookies.set("v6_keep", "4", domain="[2001:db8::1]", path="/other")
    cookies.set("local", "5", domain="localhost", path="/dev")
    cookies.set("plain", "6", domain="example.com", path="/v1")
    cookies.set("dot", "7", domain="example.com.", path="/v1")

    # Trailing-dot domain is distinct from non-trailing-dot and idempotent when absent
    cookies.delete("plain", domain="EXAMPLE.COM.", path="/v1")
    assert cookies.get("plain", domain="example.com", path="/v1") == "6"
    assert cookies.get("dot", domain="example.com.", path="/v1") == "7"

    # IDN normalization + repeated delete
    cookies.delete("idn", domain="MÜLLER.DE", path="/shop")
    cookies.delete("idn", domain="xn--mller-kva.de", path="/shop")
    assert cookies.get("idn", domain="müller.de", path="/shop") is None
    assert cookies.get("idn_keep", domain="müller.de", path="/other") == "2"

    # IPv6 normalization + repeated delete
    cookies.delete("v6", domain="[2001:0db8::1]", path="/api")
    cookies.delete("v6", domain="2001:0db8:0000:0000::1", path="/api")
    assert cookies.get("v6", domain="[2001:db8::1]", path="/api") is None
    assert cookies.get("v6_keep", domain="[2001:db8::1]", path="/other") == "4"

    # localhost + trailing-dot normalization + repeated delete
    cookies.delete("local", domain="LOCALHOST", path="/dev")
    cookies.delete("local", domain="LOCALHOST", path="/dev")
    assert cookies.get("local", domain="localhost", path="/dev") is None

    cookies.delete("dot", domain="EXAMPLE.COM.", path="/v1")
    cookies.delete("dot", domain="EXAMPLE.COM.", path="/v1")
    assert cookies.get("dot", domain="example.com.", path="/v1") is None
    assert cookies.get("plain", domain="example.com", path="/v1") == "6"


@pytest.mark.parametrize(
    "make_cookies",
    _JAR_FACTORIES,
    ids=["strict_jar", "stdlib_jar"],
)
def test_cookies_clear_idempotent_and_value_error_preserved(
    make_cookies: typing.Callable[[], httpx.Cookies],
) -> None:
    cookies = make_cookies()

    # Empty jar: clear(), clear(domain=...), clear(domain=..., path=...) are no-ops
    cookies.clear()
    cookies.clear(domain="missing.com")
    cookies.clear(domain="missing.com", path="/app")
    assert len(cookies) == 0

    # path without domain MUST still raise ValueError (PR-29B contract)
    with pytest.raises(ValueError, match="Cannot specify 'path' without 'domain'."):
        cookies.clear(path="/app")

    cookies.set("trap", "keep-trap", domain="/app", path="/")
    cookies.set("a", "1", domain="example.com", path="/app")
    cookies.set("b", "2", domain="example.com", path="/other")
    cookies.set("dot", "3", domain="example.com.", path="/app")
    cookies.set("idn", "4", domain="müller.de", path="/sub")
    cookies.set("v6", "5", domain="[2001:db8::1]", path="/api")
    cookies.set("local", "6", domain="localhost", path="/")
    cookies.set("sib", "7", domain="other.test", path="/app")

    # ValueError leaves every cookie (including domain="/app") untouched
    with pytest.raises(ValueError, match="Cannot specify 'path' without 'domain'."):
        cookies.clear(path="/app")
    assert len(cookies) == 8
    assert cookies.get("trap", domain="/app") == "keep-trap"

    # Missing domain or missing path is a clean no-op
    cookies.clear(domain="missing.com")
    cookies.clear(domain="example.com", path="/missing")
    cookies.clear(domain="MÜLLER.DE", path="/missing")
    cookies.clear(domain="[2001:0db8::1]", path="/missing")
    assert len(cookies) == 8

    # Repeated clear(domain=..., path=...) with case/IDN/IPv6/trailing-dot normalization
    cookies.clear(domain="EXAMPLE.COM", path="/app")
    cookies.clear(domain="EXAMPLE.COM", path="/app")
    assert cookies.get("a", domain="example.com", path="/app") is None
    assert cookies.get("b", domain="example.com", path="/other") == "2"
    assert cookies.get("dot", domain="example.com.", path="/app") == "3"

    cookies.clear(domain="MÜLLER.DE", path="/sub")
    cookies.clear(domain="xn--mller-kva.de", path="/sub")
    assert cookies.get("idn", domain="müller.de", path="/sub") is None

    cookies.clear(domain="[2001:0db8::1]")
    cookies.clear(domain="2001:0db8:0000:0000::1")
    assert cookies.get("v6", domain="[2001:db8::1]", path="/api") is None

    cookies.clear(domain="LOCALHOST")
    cookies.clear(domain="LOCALHOST")
    assert cookies.get("local", domain="localhost", path="/") is None

    cookies.clear(domain="EXAMPLE.COM.")
    cookies.clear(domain="EXAMPLE.COM.")
    assert cookies.get("dot", domain="example.com.", path="/app") is None
    assert cookies.get("b", domain="example.com", path="/other") == "2"

    cookies.clear(domain="example.com")
    cookies.clear(domain="example.com")
    assert cookies.get("b", domain="example.com", path="/other") is None
    assert cookies.get("sib", domain="other.test", path="/app") == "7"
    assert cookies.get("trap", domain="/app") == "keep-trap"

    # Full clear twice is idempotent
    cookies.clear()
    cookies.clear()
    assert len(cookies) == 0


@pytest.mark.parametrize(
    "make_cookies",
    _JAR_FACTORIES,
    ids=["strict_jar", "stdlib_jar"],
)
def test_cookies_getitem_still_raises_key_error_and_delitem_idempotent(
    make_cookies: typing.Callable[[], httpx.Cookies],
) -> None:
    cookies = make_cookies()
    with pytest.raises(KeyError):
        _ = cookies["missing"]

    del cookies["missing"]
    cookies["k"] = "v"
    assert cookies["k"] == "v"
    del cookies["k"]
    del cookies["k"]
    with pytest.raises(KeyError):
        _ = cookies["k"]
