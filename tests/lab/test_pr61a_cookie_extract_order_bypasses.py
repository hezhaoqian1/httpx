from __future__ import annotations

import typing
from http.cookiejar import CookieJar, LWPCookieJar, MozillaCookieJar

import pytest

import httpx
from httpx._models import _StrictCookieJar


@pytest.mark.anyio
async def test_pr61a_case_a_ignored_set_cookie2_cannot_bypass_wire_order() -> None:
    headers = [
        ("Set-Cookie", "sid=alive; Path=/"),
        ("Set-Cookie", "sid=; Max-Age=0; Path=/"),
        ("Set-Cookie2", "ignored=1; Version=1; Path=/"),
    ]
    transport = httpx.MockTransport(lambda _r: httpx.Response(200, headers=headers))

    # Sync Client (PR-58A fast path on hostname)
    with httpx.Client(transport=transport) as sc:
        sc.get("https://example.com/")
        assert dict(sc.cookies) == {}
        assert sc.cookies.jar.__dict__["_cookies"] == {}

    # Async Client (PR-58A fast path on hostname)
    async with httpx.AsyncClient(transport=transport) as ac:
        await ac.get("https://example.com/")
        assert dict(ac.cookies) == {}
        assert ac.cookies.jar.__dict__["_cookies"] == {}

    # Stdlib fallback path on _StrictCookieJar (IPv6 host + ignored Set-Cookie2)
    c_ipv6 = httpx.Cookies()
    req_ipv6 = httpx.Request("GET", "https://[::1]/")
    c_ipv6.extract_cookies(httpx.Response(200, headers=headers, request=req_ipv6))
    assert dict(c_ipv6) == {}
    assert c_ipv6.jar.__dict__["_cookies"] == {}

    # Single Set-Cookie + Set-Cookie2(Max-Age=0) with rfc2965=False must NOT revoke
    c_single = httpx.Cookies()
    c_single.set("keep", "1", domain="[::1]", path="/")
    c_single.extract_cookies(
        httpx.Response(
            200,
            headers=[
                ("Set-Cookie", "a=1; Path=/"),
                ("Set-Cookie2", "keep=; Max-Age=0; Path=/"),
            ],
            request=req_ipv6,
        )
    )
    assert dict(c_single) == {"keep": "1", "a": "1"}

    # Only Set-Cookie2 with rfc2965=False on IPv6 fallback is cleanly ignored
    c_sc2_only = httpx.Cookies()
    c_sc2_only.set("keep", "1", domain="[::1]", path="/")
    c_sc2_only.extract_cookies(
        httpx.Response(
            200,
            headers=[("Set-Cookie2", "keep=; Max-Age=0; Path=/")],
            request=req_ipv6,
        )
    )
    assert dict(c_sc2_only) == {"keep": "1"}


def test_pr61a_case_b_rfc2965_enabled_preserves_wire_order_and_precedence() -> None:
    req = httpx.Request("GET", "https://example.com/")

    # 1. rfc2965=True with Set-Cookie only (no Set-Cookie2)
    c1 = httpx.Cookies()
    assert isinstance(c1.jar, _StrictCookieJar)
    c1.jar.__dict__["_policy"].rfc2965 = True
    c1.extract_cookies(
        httpx.Response(
            200,
            headers=[
                ("Set-Cookie", "sid=alive; Path=/"),
                ("Set-Cookie", "sid=; Max-Age=0; Path=/"),
            ],
            request=req,
        )
    )
    assert dict(c1) == {}

    # 2. rfc2965=True with Set-Cookie2 set-then-revoke + RFC 2965 §9.1 precedence
    c2 = httpx.Cookies()
    assert isinstance(c2.jar, _StrictCookieJar)
    c2.jar.__dict__["_policy"].rfc2965 = True
    c2.extract_cookies(
        httpx.Response(
            200,
            headers=[
                ("Set-Cookie", "a=from_sc; Path=/"),
                ("Set-Cookie", "b=alive; Path=/"),
                ("Set-Cookie", "b=; Max-Age=0; Path=/"),
                ("Set-Cookie2", "a=from_sc2; Version=1; Path=/"),
                ("Set-Cookie2", "temp=1; Version=1; Path=/"),
                ("Set-Cookie2", "temp=; Version=1; Max-Age=0; Path=/"),
            ],
            request=req,
        )
    )
    assert dict(c2) == {"a": "from_sc2"}

    # 3. Folded comma-separated Set-Cookie2 (RFC 2965 §3.2.2) preserves wire order,
    #    while quoted commas like Port="80,443" stay intact in a single cookie.
    c3 = httpx.Cookies()
    assert isinstance(c3.jar, _StrictCookieJar)
    c3.jar.__dict__["_policy"].rfc2965 = True
    c3.extract_cookies(
        httpx.Response(
            200,
            headers=[
                (
                    "Set-Cookie2",
                    "sid=alive; Version=1; Path=/, sid=; Version=1; Max-Age=0; Path=/",
                ),
                (
                    "Set-Cookie2",
                    'keep=1; Version=1; Port="80,443"; Comment="a, b"; Path=/',
                ),
            ],
            request=req,
        )
    )
    assert dict(c3) == {"keep": "1"}


@pytest.mark.anyio
async def test_pr61a_case_c_plain_stdlib_cookiejar_preserves_wire_order() -> None:
    headers = [
        ("Set-Cookie", "sid=alive; Path=/"),
        ("Set-Cookie", "sid=; Max-Age=0; Path=/"),
    ]
    transport = httpx.MockTransport(lambda _r: httpx.Response(200, headers=headers))

    # Direct Cookies(CookieJar())
    plain = httpx.Cookies(CookieJar())
    req = httpx.Request("GET", "https://example.com/")
    plain.extract_cookies(httpx.Response(200, headers=headers, request=req))
    assert dict(plain) == {}

    # Sync Client(cookies=CookieJar())
    with httpx.Client(transport=transport, cookies=CookieJar()) as sc:
        sc.get("https://example.com/")
        assert dict(sc.cookies) == {}

    # AsyncClient(cookies=CookieJar())
    async with httpx.AsyncClient(transport=transport, cookies=CookieJar()) as ac:
        await ac.get("https://example.com/")
        assert dict(ac.cookies) == {}

    # Plain CookieJar with single Set-Cookie + monkeypatched make_cookies guard
    jar_single = CookieJar()
    c_single = httpx.Cookies(jar_single)
    c_single.extract_cookies(
        httpx.Response(
            200,
            headers=[("Set-Cookie", "only=1; Path=/")],
            request=req,
        )
    )
    assert dict(c_single) == {"only": "1"}

    jar_spy = CookieJar()
    calls = 0
    orig_make = jar_spy.make_cookies

    def _spy_make(
        response: typing.Any, request: typing.Any
    ) -> typing.Sequence[typing.Any]:
        nonlocal calls
        calls += 1
        return orig_make(response, request)

    jar_spy.make_cookies = _spy_make  # type: ignore[method-assign]
    c_spy = httpx.Cookies(jar_spy)
    c_spy.extract_cookies(
        httpx.Response(
            200,
            headers=[("Set-Cookie", "x=1; Path=/"), ("Set-Cookie", "y=2; Path=/")],
            request=req,
        )
    )
    assert calls == 1
    assert dict(c_spy) == {"x": "1", "y": "2"}

    # Stdlib CookieJar subclasses (MozillaCookieJar / LWPCookieJar) inherit
    # wire-order extraction, while custom subclasses overriding extract_cookies
    # remain single-call.
    for jar_cls in (MozillaCookieJar, LWPCookieJar):
        sub_cookies = httpx.Cookies(jar_cls())
        sub_cookies.extract_cookies(httpx.Response(200, headers=headers, request=req))
        assert dict(sub_cookies) == {}

    sub_calls = 0

    class _CustomExtractJar(CookieJar):
        def extract_cookies(self, response: typing.Any, request: typing.Any) -> None:
            nonlocal sub_calls
            sub_calls += 1
            super().extract_cookies(response, request)

    c_custom = httpx.Cookies(_CustomExtractJar())
    c_custom.extract_cookies(
        httpx.Response(
            200,
            headers=[("Set-Cookie", "k1=1; Path=/"), ("Set-Cookie", "k2=2; Path=/")],
            request=req,
        )
    )
    assert sub_calls == 1
    assert dict(c_custom) == {"k1": "1", "k2": "2"}
