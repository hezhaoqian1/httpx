from __future__ import annotations

from http.cookiejar import Cookie, CookieJar, DefaultCookiePolicy

import pytest

import httpx
from httpx._models import _scope_cookies_for_url


@pytest.mark.anyio
async def test_pr40b_ipv6_host_only_cookie_storage_lookup_and_no_conflict() -> None:
    seen: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url), request.headers.get("cookie")))
        if request.url.path == "/set":
            return httpx.Response(200, headers={"Set-Cookie": "sid=v6; Path=/"})
        if request.url.path == "/rotate":
            return httpx.Response(200, headers={"Set-Cookie": "sid=rotated; Path=/"})
        if request.url.path == "/logout":
            return httpx.Response(
                200, headers={"Set-Cookie": "sid=; Max-Age=0; Path=/"}
            )
        return httpx.Response(200, text="ok")

    # Sync
    with httpx.Client(
        transport=httpx.MockTransport(handler), trust_env=False
    ) as client:
        client.get("http://[::1]/set")
        stored = list(client.cookies.jar)
        assert len(stored) == 1
        assert stored[0].domain == "[::1]"
        assert client.cookies.get("sid", domain="::1") == "v6"
        assert client.cookies.get("sid", domain="[::1]") == "v6"
        assert client.cookies.get("sid", domain="0:0:0:0:0:0:0:1") == "v6"

        client.get("http://[0:0:0:0:0:0:0:1]/check")
        assert seen[-1] == ("http://[0:0:0:0:0:0:0:1]/check", "sid=v6")

        client.get("http://[::2]/steal")
        assert seen[-1] == ("http://[::2]/steal", None)
        client.get("http://127.0.0.1/steal")
        assert seen[-1] == ("http://127.0.0.1/steal", None)

        # Client-set cookie + server host-only rotation must not duplicate / conflict
        client.cookies.delete("sid", domain="::1")
        assert list(client.cookies.jar) == []
        client.cookies.set("sid", "client_old", domain="::1")
        client.get("http://[::1]/rotate")
        assert len(client.cookies) == 1
        assert client.cookies.get("sid") == "rotated"
        assert client.cookies.get("sid", domain="::1") == "rotated"

        # Server host-only Max-Age=0 revokes client-set/server-set [::1] cookie
        client.get("http://[::2]/logout")
        assert client.cookies.get("sid", domain="::1") == "rotated"

        client.get("http://[::1]/logout")
        assert client.cookies.get("sid", domain="::1") is None
        assert list(client.cookies.jar) == []
        client.get("http://[::1]/after-logout")
        assert seen[-1] == ("http://[::1]/after-logout", None)

        # Client-set [::1] cookie revoked directly by server host-only Max-Age=0
        client.cookies.set("sid", "seed", domain="::1")
        client.get("http://[::1]/logout")
        assert list(client.cookies.jar) == []

        # clear(domain="::1") works cleanly on server-set host-only cookie
        client.get("http://[::1]/set")
        client.cookies.clear(domain="::1")
        assert list(client.cookies.jar) == []

    # Async parity
    seen.clear()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), trust_env=False
    ) as aclient:
        aclient.cookies.set("sid", "client_old", domain="::1")
        await aclient.get("http://[::1]/rotate")
        assert len(aclient.cookies) == 1
        assert aclient.cookies.get("sid", domain="::1") == "rotated"
        await aclient.get("http://[::1]/check")
        assert seen[-1] == ("http://[::1]/check", "sid=rotated")
        await aclient.get("http://[::1]/logout")
        assert list(aclient.cookies.jar) == []
        await aclient.get("http://[::1]/after-logout")
        assert seen[-1] == ("http://[::1]/after-logout", None)


@pytest.mark.anyio
async def test_pr40b_ipv6_secure_cookie_protection_and_localhost_revocation() -> None:
    seen: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url), request.headers.get("cookie")))
        if request.url.path == "/set-secure":
            return httpx.Response(
                200, headers={"Set-Cookie": "sec=TOPSECRET; Secure; Path=/"}
            )
        if request.url.path == "/logout-sec":
            return httpx.Response(
                200, headers={"Set-Cookie": "sec=; Max-Age=0; Path=/"}
            )
        if request.url.path == "/logout-loc":
            return httpx.Response(
                200, headers={"Set-Cookie": "loc=; Max-Age=0; Path=/"}
            )
        return httpx.Response(200, text="ok")

    with httpx.Client(
        transport=httpx.MockTransport(handler), trust_env=False
    ) as client:
        client.get("https://[::1]/set-secure")
        assert list(client.cookies.jar)[0].domain == "[::1]"
        assert client.cookies.get("sec", domain="::1") == "TOPSECRET"

        # Plaintext HTTP on [::1] MUST NOT evict Secure cookie
        client.get("http://[::1]/logout-sec")
        assert client.cookies.get("sec", domain="::1") == "TOPSECRET"
        client.get("https://[::1]/verify")
        assert seen[-1] == ("https://[::1]/verify", "sec=TOPSECRET")

        # HTTPS on [::1] revokes Secure cookie cleanly
        client.get("https://[::1]/logout-sec")
        assert client.cookies.get("sec", domain="::1") is None
        client.get("https://[::1]/verify-gone")
        assert seen[-1] == ("https://[::1]/verify-gone", None)

        # Single-label localhost client-set cookie revoked by server Max-Age=0
        client.cookies.set("loc", "1", domain="localhost")
        client.get("http://localhost/logout-loc")
        assert client.cookies.get("loc", domain="localhost") is None

    # Async parity for IPv6 Secure cookie protection & revocation
    seen.clear()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), trust_env=False
    ) as aclient:
        await aclient.get("https://[::1]/set-secure")
        assert aclient.cookies.get("sec", domain="::1") == "TOPSECRET"
        await aclient.get("http://[::1]/logout-sec")
        assert aclient.cookies.get("sec", domain="::1") == "TOPSECRET"
        await aclient.get("https://[::1]/logout-sec")
        assert aclient.cookies.get("sec", domain="::1") is None


def test_pr40b_scope_cookies_for_ipv6_strict_and_custom_policy() -> None:
    # Default strict policy uses clean "[::1]" without ".local"
    scoped_dict = _scope_cookies_for_url({"k": "v"}, "https://[::1]/")
    assert isinstance(scoped_dict, httpx.Cookies)
    assert list(scoped_dict.jar)[0].domain == "[::1]"
    assert scoped_dict.get("k", domain="::1") == "v"

    scoped_cookies = _scope_cookies_for_url(httpx.Cookies({"k": "v"}), "https://[::1]/")
    assert isinstance(scoped_cookies, httpx.Cookies)
    assert list(scoped_cookies.jar)[0].domain == "[::1]"

    # Custom non-strict DefaultCookiePolicy subclass retains ".local" so stdlib
    # eff_request_host() still matches https://[::1]/ and blocks https://[::2]/
    class _CustomPolicy(DefaultCookiePolicy):
        pass

    custom_jar = CookieJar(policy=_CustomPolicy())
    custom_jar.set_cookie(
        Cookie(
            version=0,
            name="ck",
            value="val",
            port=None,
            port_specified=False,
            domain="",
            domain_specified=False,
            domain_initial_dot=False,
            path="/",
            path_specified=True,
            secure=False,
            expires=None,
            discard=True,
            comment=None,
            comment_url=None,
            rest={},
            rfc2109=False,
        )
    )
    scoped_custom = _scope_cookies_for_url(custom_jar, "https://[::1]/")
    assert isinstance(scoped_custom, httpx.Cookies)
    assert list(scoped_custom.jar)[0].domain == "[::1].local"

    seen: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url), request.headers.get("cookie")))
        return httpx.Response(200, text="ok")

    with httpx.Client(
        transport=httpx.MockTransport(handler),
        cookies=scoped_custom,
        trust_env=False,
    ) as client:
        client.get("https://[::1]/ok")
        client.get("https://[::2]/nope")
    assert seen == [
        ("https://[::1]/ok", "ck=val"),
        ("https://[::2]/nope", None),
    ]
