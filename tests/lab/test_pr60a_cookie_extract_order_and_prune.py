from __future__ import annotations

import typing

import pytest

import httpx
from httpx._models import _StrictCookieJar


def _run_set_then_revoke_scenario(
    headers: list[tuple[str, str]] | list[tuple[bytes, bytes]],
    url: str = "https://example.com/account/logout",
) -> tuple[httpx.Cookies, _StrictCookieJar]:
    cookies = httpx.Cookies()
    req = httpx.Request("POST", url)
    resp = httpx.Response(200, headers=headers, request=req)
    cookies.extract_cookies(resp)
    assert isinstance(cookies.jar, _StrictCookieJar)
    return cookies, cookies.jar


@pytest.mark.parametrize(
    "headers",
    [
        # Fast path (PR-58A): Max-Age=0 after set
        [
            ("Set-Cookie", "sid=alive; Path=/"),
            ("Set-Cookie", "sid=; Max-Age=0; Path=/"),
        ],
        # Fast path (PR-58A): Expires in past after set
        [
            ("Set-Cookie", "sid=alive; Path=/; Max-Age=3600"),
            ("Set-Cookie", "sid=; Expires=Thu, 01 Jan 1970 00:00:00 GMT; Path=/"),
        ],
        # Fast path (PR-58A): Domain= cookie set then revoked
        [
            ("Set-Cookie", "sid=alive; Domain=example.com; Path=/"),
            ("Set-Cookie", "sid=; Max-Age=0; Domain=example.com; Path=/"),
        ],
        # Fast path (PR-58A): __Host- cookie set then revoked over HTTPS
        [
            ("Set-Cookie", "__Host-sid=alive; Secure; Path=/"),
            ("Set-Cookie", "__Host-sid=; Secure; Max-Age=0; Path=/"),
        ],
        # Stdlib fallback path: non-ASCII raw bytes cookie value set then revoked
        [
            (b"Set-Cookie", "sid=café; Path=/".encode()),
            (b"Set-Cookie", b"sid=; Max-Age=0; Path=/"),
        ],
        # Stdlib fallback path: Version=1 attribute forces fallback
        [
            ("Set-Cookie", "sid=alive; Path=/; Version=1"),
            ("Set-Cookie", "sid=; Max-Age=0; Path=/"),
        ],
        # Multiple transitions: set -> revoke -> set -> revoke
        [
            ("Set-Cookie", "sid=v1; Path=/"),
            ("Set-Cookie", "sid=; Max-Age=0; Path=/"),
            ("Set-Cookie", "sid=v2; Path=/"),
            ("Set-Cookie", "sid=; Max-Age=0; Path=/"),
        ],
    ],
    ids=[
        "fastpath-max-age-0",
        "fastpath-expires-1970",
        "fastpath-domain-cookie",
        "fastpath-host-prefix",
        "stdlib-non-ascii",
        "stdlib-version-attr",
        "multi-transition-ends-revoked",
    ],
)
def test_pr60a_same_response_set_then_revoke_does_not_resurrect_cookie(
    headers: list[tuple[str, str]] | list[tuple[bytes, bytes]],
) -> None:
    cookies, jar = _run_set_then_revoke_scenario(headers)
    assert dict(cookies) == {}
    assert len(cookies) == 0
    assert jar.__dict__["_cookies"] == {}
    assert jar._next_expiry is None


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/logout",
        "https://[::1]/logout",  # IPv6 forces stdlib fallback
    ],
    ids=["hostname-fastpath", "ipv6-stdlib-fallback"],
)
def test_pr60a_same_response_revoke_then_set_keeps_new_cookie(url: str) -> None:
    cookies, jar = _run_set_then_revoke_scenario(
        [
            ("Set-Cookie", "sid=; Max-Age=0; Path=/"),
            ("Set-Cookie", "sid=fresh; Path=/; Max-Age=600"),
        ],
        url=url,
    )
    assert dict(cookies) == {"sid": "fresh"}
    assert jar._next_expiry is not None


def test_pr60a_same_response_set_then_revoke_over_ipv6_stdlib_fallback() -> None:
    cookies, jar = _run_set_then_revoke_scenario(
        [
            ("Set-Cookie", "sid=alive; Path=/"),
            ("Set-Cookie", "sid=; Max-Age=0; Path=/"),
        ],
        url="https://[::1]/logout",
    )
    assert dict(cookies) == {}
    assert jar.__dict__["_cookies"] == {}
    assert jar._next_expiry is None


def test_pr60a_http_cannot_evict_or_resurrect_secure_cookie_same_response() -> None:
    cookies = httpx.Cookies()
    https_req = httpx.Request("GET", "https://example.com/")
    cookies.extract_cookies(
        httpx.Response(
            200,
            headers=[("Set-Cookie", "sid=secret; Path=/; Secure")],
            request=https_req,
        )
    )
    # Insecure HTTP response attempts revoke + overwrite in same response
    http_req = httpx.Request("GET", "http://example.com/")
    cookies.extract_cookies(
        httpx.Response(
            200,
            headers=[
                ("Set-Cookie", "sid=; Max-Age=0; Path=/"),
                ("Set-Cookie", "sid=hijacked; Path=/"),
            ],
            request=http_req,
        )
    )
    assert dict(cookies) == {"sid": "secret"}


def test_pr60a_revocation_prunes_empty_nested_dicts_and_keeps_siblings() -> None:
    cookies = httpx.Cookies()
    assert isinstance(cookies.jar, _StrictCookieJar)
    req = httpx.Request("GET", "https://example.com/")

    # 1. Single cookie set then revoked in separate response -> fully pruned
    cookies.extract_cookies(
        httpx.Response(
            200,
            headers=[("Set-Cookie", "s=1; Path=/; Max-Age=60")],
            request=req,
        )
    )
    assert cookies.jar._next_expiry is not None
    cookies.extract_cookies(
        httpx.Response(
            200,
            headers=[("Set-Cookie", "s=; Max-Age=0; Path=/")],
            request=req,
        )
    )
    assert dict(cookies) == {}
    assert cookies.jar.__dict__["_cookies"] == {}
    assert cookies.jar._next_expiry is None

    # 2. Sibling cookie on same path / sibling path on same domain remain intact
    cookies.extract_cookies(
        httpx.Response(
            200,
            headers=[
                ("Set-Cookie", "a=1; Path=/p1"),
                ("Set-Cookie", "b=2; Path=/p1"),
                ("Set-Cookie", "c=3; Path=/p2"),
            ],
            request=req,
        )
    )
    cookies.extract_cookies(
        httpx.Response(
            200,
            headers=[("Set-Cookie", "a=; Max-Age=0; Path=/p1")],
            request=req,
        )
    )
    raw = cookies.jar.__dict__["_cookies"]
    assert set(raw["example.com"]["/p1"].keys()) == {"b"}
    assert set(raw["example.com"]["/p2"].keys()) == {"c"}

    # Revoking last cookie in /p1 prunes /p1 but preserves /p2
    cookies.extract_cookies(
        httpx.Response(
            200,
            headers=[("Set-Cookie", "b=; Max-Age=0; Path=/p1")],
            request=req,
        )
    )
    assert "/p1" not in raw["example.com"]
    assert set(raw["example.com"]["/p2"].keys()) == {"c"}

    # Revoking via jar.clear(domain, path, name) prunes buckets & resets _next_expiry
    cookies.jar.clear("example.com", "/p2", "c")
    assert raw == {}
    assert cookies.jar._next_expiry is None


def test_pr60a_clear_expired_cookies_prunes_empty_nested_dicts() -> None:
    cookies = httpx.Cookies()
    assert isinstance(cookies.jar, _StrictCookieJar)
    cookies.set("s", "1", domain="example.com", path="/a")
    cookies.set("keep_same_path", "2", domain="example.com", path="/a")
    cookies.set("exp_path", "3", domain="example.com", path="/b")
    cookies.set("keep_other_path", "4", domain="example.com", path="/c")
    for c in cookies.jar:
        if c.name in ("s", "exp_path"):
            c.expires = 1
    cookies.jar._next_expiry = 1
    cookies.jar.clear_expired_cookies()
    raw = cookies.jar.__dict__["_cookies"]
    assert set(raw["example.com"]["/a"].keys()) == {"keep_same_path"}
    assert "/b" not in raw["example.com"]
    assert set(raw["example.com"]["/c"].keys()) == {"keep_other_path"}

    # Expire remaining cookies -> entire domain bucket pruned & _next_expiry cleared
    for c in cookies.jar:
        c.expires = 1
    cookies.jar._next_expiry = 1
    cookies.jar.clear_expired_cookies()
    assert cookies.jar.__dict__["_cookies"] == {}
    assert cookies.jar._next_expiry is None

    # Path-level clear(domain, path) also prunes empty domain bucket cleanly
    cookies.set("k1", "v1", domain="example.com", path="/p1")
    cookies.set("k2", "v2", domain="example.com", path="/p2")
    cookies.jar.clear("example.com", "/p1")
    assert list(cookies.jar.__dict__["_cookies"]["example.com"].keys()) == ["/p2"]
    cookies.jar.clear("example.com", "/p2")
    assert cookies.jar.__dict__["_cookies"] == {}
    assert cookies.jar._next_expiry is None


@pytest.mark.anyio
async def test_pr60a_sync_and_async_client_e2e_set_then_revoke_parity() -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/logout":
            return httpx.Response(
                200,
                headers=[
                    ("Set-Cookie", "sid=temp; Path=/"),
                    ("Set-Cookie", "sid=; Max-Age=0; Path=/"),
                ],
            )
        return httpx.Response(200, text=request.headers.get("cookie", ""))

    transport = httpx.MockTransport(_handler)
    with httpx.Client(transport=transport) as sc:
        sc.get("https://example.com/logout")
        follow_sync = sc.get("https://example.com/check")
        assert follow_sync.text == ""
        assert dict(sc.cookies) == {}
        assert sc.cookies.jar.__dict__["_cookies"] == {}

    async with httpx.AsyncClient(transport=transport) as ac:
        await ac.get("https://example.com/logout")
        follow_async = await ac.get("https://example.com/check")
        assert follow_async.text == ""
        assert dict(ac.cookies) == {}
        assert ac.cookies.jar.__dict__["_cookies"] == {}


def test_pr60a_stdlib_fallback_respects_set_cookie2_and_monkeypatched_make_cookies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Monkeypatched jar.make_cookies must still be called once (not N times)
    cookies = httpx.Cookies()
    assert isinstance(cookies.jar, _StrictCookieJar)
    calls = 0
    orig_make = cookies.jar.make_cookies

    def _spy_make(
        response: typing.Any, request: typing.Any
    ) -> typing.Sequence[typing.Any]:
        nonlocal calls
        calls += 1
        return orig_make(response, request)

    monkeypatch.setattr(cookies.jar, "make_cookies", _spy_make)
    req = httpx.Request("GET", "https://example.com/")
    resp = httpx.Response(
        200,
        headers=[
            ("Set-Cookie", "a=1; Path=/"),
            ("Set-Cookie", "b=2; Path=/"),
        ],
        request=req,
    )
    cookies.extract_cookies(resp)
    assert calls == 1
    assert dict(cookies) == {"a": "1", "b": "2"}

    # Set-Cookie2 present bypasses multi-Set-Cookie split cleanly
    c2 = httpx.Cookies()
    req2 = httpx.Request("GET", "https://example.com/")
    resp2 = httpx.Response(
        200,
        headers=[
            ("Set-Cookie", "x=1; Path=/"),
            ("Set-Cookie", "y=2; Path=/"),
            ("Set-Cookie2", 'z=3; Version="1"; Path="/"'),
        ],
        request=req2,
    )
    c2.extract_cookies(resp2)
    assert dict(c2) == {"x": "1", "y": "2"}
