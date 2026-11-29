from __future__ import annotations

import ipaddress
import typing
import urllib.request
from http.cookiejar import Cookie, CookieJar, DefaultCookiePolicy

import pytest

import httpx
from httpx._models import (
    Cookies,
    _cookie_jar_is_empty,
    _parse_cookie_ip,
    _raw_request_cookie_host,
)

# ---------------------------------------------------------------------------
# 1. _parse_cookie_ip Fast Pre-Filter Exactness
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "host,expected",
    [
        ("", None),
        ("api.example.com", None),
        ("localhost", None),
        ("example.com.", None),
        ("xn--fiqs8s.icom.museum", None),
        ("host\u00b2", None),  # superscript 2: isdigit() True, isascii() False
        ("node1", None),
        ("host.com1", None),
        ("999.999.999.999", None),
        ("1.2.3", None),
        (":::", None),
        ("bad:host", None),
        ("fe80::1%eth0", ipaddress.IPv6Address("fe80::1%eth0")),
        ("127.0.0.1", ipaddress.IPv4Address("127.0.0.1")),
        ("10.0.0.1", ipaddress.IPv4Address("10.0.0.1")),
        ("::1", ipaddress.IPv6Address("::1")),
        ("2001:db8::1", ipaddress.IPv6Address("2001:db8::1")),
        ("::ffff:127.0.0.1", ipaddress.IPv6Address("::ffff:127.0.0.1")),
        ("::ffff:7f00:1", ipaddress.IPv6Address("::ffff:127.0.0.1")),
    ],
)
def test_pr24c_parse_cookie_ip_exact_matches_ipaddress(
    host: str,
    expected: ipaddress.IPv4Address | ipaddress.IPv6Address | None,
) -> None:
    assert _parse_cookie_ip(host) == expected


# ---------------------------------------------------------------------------
# 2. _cookie_jar_is_empty, Cookies.__bool__, and Custom CookieJar Subclasses
# ---------------------------------------------------------------------------


def test_pr24c_cookie_jar_emptiness_and_bool_contracts() -> None:
    # Fresh empty Cookies
    c = httpx.Cookies()
    assert _cookie_jar_is_empty(c.jar) is True
    assert bool(c) is False
    req_empty = httpx.Request("GET", "https://api.example.com/v1")
    c.set_cookie_header(req_empty)
    assert "cookie" not in req_empty.headers

    # Populated Cookies
    c.set("a", "1", domain="api.example.com", path="/")
    assert _cookie_jar_is_empty(c.jar) is False
    assert bool(c) is True
    req_pop = httpx.Request("GET", "https://api.example.com/v1")
    c.set_cookie_header(req_pop)
    assert req_pop.headers["cookie"] == "a=1"

    # Deleting last cookie leaves nested empty dict {"api.example.com": {"/": {}}}
    c.delete("a", domain="api.example.com", path="/")
    assert _cookie_jar_is_empty(c.jar) is True
    assert bool(c) is False
    req_after_del = httpx.Request("GET", "https://api.example.com/v1")
    c.set_cookie_header(req_after_del)
    assert "cookie" not in req_after_del.headers

    # Clearing path leaves empty domain dict {"api.example.com": {}}
    c.set("a", "1", domain="api.example.com", path="/")
    c.jar.clear("api.example.com", "/")
    assert _cookie_jar_is_empty(c.jar) is True
    assert bool(c) is False

    # Mixed empty domain dict + populated domain dict
    c.set("a", "1", domain="a.example.com", path="/")
    c.set("b", "2", domain="b.example.com", path="/")
    c.delete("a", domain="a.example.com", path="/")
    assert _cookie_jar_is_empty(c.jar) is False
    assert bool(c) is True
    req_b = httpx.Request("GET", "https://b.example.com/v1")
    c.set_cookie_header(req_b)
    assert req_b.headers["cookie"] == "b=2"

    # Plain stdlib CookieJar works identically
    plain_jar = CookieJar()
    c_plain = httpx.Cookies(plain_jar)
    assert bool(c_plain) is False
    c_plain.set("k", "v", domain="plain.test", path="/")
    assert bool(c_plain) is True

    # Custom CookieJar subclass MUST bypass fast path and invoke subclass hooks
    class _CustomJar(CookieJar):
        def __init__(self) -> None:
            super().__init__()
            self.add_calls = 0

        def add_cookie_header(self, request: urllib.request.Request) -> None:
            self.add_calls += 1
            super().add_cookie_header(request)

    custom_jar = _CustomJar()
    c_custom = httpx.Cookies(custom_jar)
    assert bool(c_custom) is False
    c_custom.set_cookie_header(httpx.Request("GET", "https://custom.test/"))
    assert custom_jar.add_calls == 1

    c_custom.set("x", "9", domain="custom.test", path="/")
    assert bool(c_custom) is True


# ---------------------------------------------------------------------------
# 3. _CookieCompatRequest Delegation, _httpx_raw_host, and Custom Policy
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url,headers,expected_raw_host,expected_origin",
    [
        ("https://example.com/a", {}, "example.com", "example.com"),
        ("https://EXAMPLE.COM:8443/a", {}, "example.com", "example.com"),
        ("https://example.com./a", {}, "example.com.", "example.com."),
        ("https://127.0.0.1:8080/a", {}, "127.0.0.1", "127.0.0.1"),
        ("https://[::1]:8080/a", {}, "::1", "[::1]"),
        ("https://[0:0:0:0:0:0:0:1]:8080/a", {}, "::1", "[::1]"),
        (
            "https://[::ffff:7f00:1]:8080/a",
            {},
            "::ffff:127.0.0.1",
            "[::ffff:127.0.0.1]",
        ),
        (
            "https://user:secret@example.com/a",
            {},
            "example.com",
            "example.com",
        ),
        (
            "https://中国.icom.museum/a",
            {},
            "xn--fiqs8s.icom.museum",
            "xn--fiqs8s.icom.museum",
        ),
        ("http://localhost/a", {}, "localhost", "localhost"),
        ("http:///path", {"Host": "fallback.test:8080"}, "", "fallback.test"),
    ],
)
def test_pr24c_cookie_compat_request_host_and_origin_parity(
    url: str,
    headers: dict[str, str],
    expected_raw_host: str,
    expected_origin: str,
) -> None:
    req = httpx.Request("GET", url, headers=headers)
    compat = Cookies._CookieCompatRequest(req)
    assert _raw_request_cookie_host(compat) == expected_raw_host
    assert compat.origin_req_host == expected_origin
    assert "secret" not in compat.get_full_url()


def test_pr24c_raw_request_cookie_host_fallback_and_header_delegation() -> None:
    # Plain urllib.request.Request (without _httpx_raw_host) uses urlsplit fallback
    plain_req = urllib.request.Request("https://EXAMPLE.COM:8443/a")
    assert _raw_request_cookie_host(plain_req) == "example.com"
    plain_v6 = urllib.request.Request("https://[::1]:8443/a")
    assert _raw_request_cookie_host(plain_v6) == "::1"

    # Header delegation: has_header, get_header, header_items, add_unredirected_header
    req = httpx.Request(
        "GET",
        "https://api.example.com/v1",
        headers={"X-Token": "abc", "cookie": "pre=1"},
    )
    compat = Cookies._CookieCompatRequest(req)
    assert compat.has_header("X-Token") is True
    assert compat.has_header("x-token") is True
    assert compat.has_header("Cookie") is True
    assert compat.has_header("X-Missing") is False
    assert compat.get_header("X-Token") == "abc"
    assert compat.get_header("X-Missing") is None
    assert compat.get_header("X-Missing", "fallback") == "fallback"

    # add_header on compat wrapper stays visible case-insensitively and overrides
    # self.request.headers consistently across get_header and header_items
    compat.add_header("X-Extra", "extra-val")
    assert compat.has_header("X-extra") is True
    assert compat.has_header("X-Extra") is True
    assert compat.get_header("X-extra") == "extra-val"
    assert compat.get_header("X-Extra") == "extra-val"
    assert compat.get_header("X-Still-Missing", "dflt") == "dflt"

    compat.add_header("X-Token", "override-val")
    assert compat.get_header("X-Token") == "override-val"
    assert compat.get_header("X-token") == "override-val"
    assert dict(compat.header_items())["X-token"] == "override-val"

    # Manual non-capitalized key in compat.headers is also found cleanly
    compat.headers["X-RawKey"] = "raw-val"
    assert compat.has_header("X-RawKey") is True
    assert compat.get_header("X-RawKey") == "raw-val"

    items = dict(compat.header_items())
    assert items["Host"] == "api.example.com"
    assert items["X-token"] == "override-val"
    assert items["Cookie"] == "pre=1"
    assert items["X-extra"] == "extra-val"

    # remove_header hides headers present on self.request.headers too,
    # and subsequent add_header / add_unredirected_header un-hides them
    compat.remove_header("X-Token")
    assert compat.has_header("X-Token") is False
    assert compat.get_header("X-Token") is None
    assert compat.get_header("X-Token", "gone") == "gone"
    assert compat.has_header("Cookie") is True
    assert compat.get_header("Cookie") == "pre=1"
    assert "X-token" not in dict(compat.header_items())

    compat.remove_header("X-Extra")
    assert compat.has_header("X-Extra") is False
    compat.add_header("X-Extra", "restored")
    assert compat.get_header("X-Extra") == "restored"

    compat.add_unredirected_header("X-Token", "unredir-val")
    assert compat.has_header("X-Token") is True
    assert compat.get_header("X-Token") == "unredir-val"
    assert req.headers["X-Token"] == "unredir-val"

    # Restore original X-Token on req before cookie test below
    req.headers["X-Token"] = "abc"

    # Explicit pre-existing lowercase Cookie header is NOT overwritten by Cookies
    c = httpx.Cookies()
    c.set("jar_ck", "2", domain="api.example.com", path="/")
    c.set_cookie_header(req)
    assert req.headers["cookie"] == "pre=1"

    # Custom CookiePolicy sees request headers cleanly during set & return checks
    observed: list[tuple[bool, str | None, str]] = []

    class _InspectingPolicy(DefaultCookiePolicy):
        def return_ok(self, cookie: Cookie, request: urllib.request.Request) -> bool:
            observed.append(
                (
                    request.has_header("X-Trace"),
                    request.get_header("X-Trace"),
                    request.origin_req_host,
                )
            )
            return super().return_ok(cookie, request)

    jar = CookieJar(policy=_InspectingPolicy())
    c_pol = httpx.Cookies(jar)
    c_pol.set("sid", "42", domain="policy.test", path="/")
    pol_req = httpx.Request(
        "GET", "https://policy.test/check", headers={"X-Trace": "t-1"}
    )
    c_pol.set_cookie_header(pol_req)
    assert pol_req.headers["cookie"] == "sid=42"
    assert observed == [(True, "t-1", "policy.test")]


# ---------------------------------------------------------------------------
# 4. Sync Client & AsyncClient End-to-End Cookie Lifecycle Parity
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr24c_sync_and_async_client_multi_cookie_and_revocation_parity() -> None:
    def make_handler(
        seen: list[str | None],
    ) -> typing.Callable[[httpx.Request], httpx.Response]:
        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request.headers.get("Cookie"))
            if request.url.path == "/revoke":
                return httpx.Response(
                    200,
                    headers={"Set-Cookie": "ck0=dead; Path=/; Max-Age=0"},
                    text="revoked",
                )
            return httpx.Response(200, text="ok")

        return handler

    hdrs = {f"X-Hdr-{i}": f"v{i}" for i in range(8)}

    sync_seen: list[str | None] = []
    with httpx.Client(
        transport=httpx.MockTransport(make_handler(sync_seen)), headers=hdrs
    ) as sc:
        for i in range(10):
            sc.cookies.set(f"ck{i}", f"val{i}", domain="api.example.com", path="/")
        assert bool(sc.cookies) is True
        sc.get("https://api.example.com/items")
        sc.get("https://api.example.com/revoke")
        sc.get("https://api.example.com/after")

    async_seen: list[str | None] = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(make_handler(async_seen)), headers=hdrs
    ) as ac:
        for i in range(10):
            ac.cookies.set(f"ck{i}", f"val{i}", domain="api.example.com", path="/")
        assert bool(ac.cookies) is True
        await ac.get("https://api.example.com/items")
        await ac.get("https://api.example.com/revoke")
        await ac.get("https://api.example.com/after")

    assert sync_seen == async_seen
    assert sync_seen[0] is not None and "ck0=val0" in sync_seen[0]
    assert "ck9=val9" in sync_seen[0]
    assert sync_seen[2] is not None and "ck0=" not in sync_seen[2]
    assert "ck1=val1" in sync_seen[2]
