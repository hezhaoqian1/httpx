from __future__ import annotations

import pytest

import httpx
from httpx._utils import URLPattern, get_environment_proxies, is_ipv4_hostname

# ---------------------------------------------------------------------------
# Deep Audit #1 (P1): _scope_cookies_for_url for IPv4-mapped IPv6 URLs
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr22a1_scope_cookies_for_ipv4_mapped_ipv6_urls() -> None:
    seen: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url), request.headers.get("cookie")))
        if request.url.path == "/to-hex":
            return httpx.Response(
                302, headers={"Location": "http://[::ffff:7f00:1]/check"}
            )
        if request.url.path == "/to-v4":
            return httpx.Response(302, headers={"Location": "http://127.0.0.1/steal"})
        if request.url.path == "/to-v6-loopback":
            return httpx.Response(302, headers={"Location": "http://[::1]/steal"})
        return httpx.Response(200, text="ok")

    for start_url in (
        "http://[::ffff:127.0.0.1]/to-hex",
        "http://[::ffff:7f00:1]/to-hex",
    ):
        # Sync
        seen.clear()
        scoped = httpx._models._scope_cookies_for_url({"sid": "SECRET"}, start_url)
        with httpx.Client(
            transport=httpx.MockTransport(handler),
            cookies=scoped,
            follow_redirects=True,
            trust_env=False,
        ) as client:
            assert client.get(start_url).status_code == 200
            assert client.get("http://[::ffff:127.0.0.1]/to-v4").status_code == 200
            assert (
                client.get("http://[::ffff:127.0.0.1]/to-v6-loopback").status_code
                == 200
            )
        assert seen == [
            (start_url, "sid=SECRET"),
            ("http://[::ffff:7f00:1]/check", "sid=SECRET"),
            ("http://[::ffff:127.0.0.1]/to-v4", "sid=SECRET"),
            ("http://127.0.0.1/steal", None),
            ("http://[::ffff:127.0.0.1]/to-v6-loopback", "sid=SECRET"),
            ("http://[::1]/steal", None),
        ]

        # Async parity
        seen.clear()
        scoped_async = httpx._models._scope_cookies_for_url(
            {"sid": "SECRET"}, start_url
        )
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            cookies=scoped_async,
            follow_redirects=True,
            trust_env=False,
        ) as aclient:
            assert (await aclient.get(start_url)).status_code == 200
            assert (
                await aclient.get("http://[::ffff:127.0.0.1]/to-v4")
            ).status_code == 200
            assert (
                await aclient.get("http://[::ffff:127.0.0.1]/to-v6-loopback")
            ).status_code == 200
        assert seen == [
            (start_url, "sid=SECRET"),
            ("http://[::ffff:7f00:1]/check", "sid=SECRET"),
            ("http://[::ffff:127.0.0.1]/to-v4", "sid=SECRET"),
            ("http://127.0.0.1/steal", None),
            ("http://[::ffff:127.0.0.1]/to-v6-loopback", "sid=SECRET"),
            ("http://[::1]/steal", None),
        ]


# ---------------------------------------------------------------------------
# Deep Audit #2 (P1): _StrictCookieJar.clear expires IPv6 Domain=[...] cookies
# while blocking cross-origin IPv6 / IPv4 deletion attempts
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr22a1_ipv6_domain_cookie_max_age_zero_logout_and_isolation() -> None:
    seen: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url), request.headers.get("cookie")))
        host = request.url.host
        path = request.url.path
        if host == "::1" and path == "/login":
            return httpx.Response(
                200,
                headers={"Set-Cookie": "sid=V6_SECRET; Domain=[::1]; Path=/"},
            )
        if host == "::1" and path == "/logout":
            return httpx.Response(
                200,
                headers={"Set-Cookie": "sid=; Domain=[::1]; Max-Age=0; Path=/"},
            )
        if host == "::2" and path == "/evil-logout":
            return httpx.Response(
                200,
                headers={"Set-Cookie": "sid=; Domain=[::1]; Max-Age=0; Path=/"},
            )
        if host == "evil.example" and path == "/evil-logout-v6":
            return httpx.Response(
                200,
                headers={"Set-Cookie": "sid=; Domain=[::1]; Max-Age=0; Path=/"},
            )
        if host == "::ffff:127.0.0.1" and path == "/login":
            return httpx.Response(
                200,
                headers={
                    "Set-Cookie": (
                        "msid=MAPPED_SECRET; Domain=[::ffff:127.0.0.1]; Path=/"
                    )
                },
            )
        if host == "::ffff:127.0.0.1" and path == "/logout":
            return httpx.Response(
                200,
                headers={
                    "Set-Cookie": (
                        "msid=; Domain=[::ffff:127.0.0.1]; Max-Age=0; Path=/"
                    )
                },
            )
        if host == "127.0.0.1" and path == "/evil-logout-mapped":
            return httpx.Response(
                200,
                headers={
                    "Set-Cookie": (
                        "msid=; Domain=[::ffff:127.0.0.1]; Max-Age=0; Path=/"
                    )
                },
            )
        return httpx.Response(200, text="ok")

    # Sync
    with httpx.Client(
        transport=httpx.MockTransport(handler), trust_env=False
    ) as client:
        client.get("http://[::1]/login")
        client.get("http://[::1]/check")
        assert seen[-1] == ("http://[::1]/check", "sid=V6_SECRET")

        # Cross-origin IPv6 & hostname attempts MUST NOT delete [::1] cookie
        client.get("http://[::2]/evil-logout")
        client.get("http://evil.example/evil-logout-v6")
        client.get("http://[::1]/still-logged-in")
        assert seen[-1] == ("http://[::1]/still-logged-in", "sid=V6_SECRET")

        # Same-origin logout via Max-Age=0 MUST clear [::1] cookie
        client.get("http://[::1]/logout")
        client.get("http://[::1]/after-logout")
        assert seen[-1] == ("http://[::1]/after-logout", None)
        assert list(client.cookies.jar) == []

        # IPv4-mapped IPv6 Domain=[::ffff:127.0.0.1] login, cross-origin block & logout
        client.get("http://[::ffff:127.0.0.1]/login")
        client.get("http://[::ffff:7f00:1]/check")
        assert seen[-1] == ("http://[::ffff:7f00:1]/check", "msid=MAPPED_SECRET")

        client.get("http://127.0.0.1/evil-logout-mapped")
        client.get("http://[::ffff:127.0.0.1]/still-logged-in")
        assert seen[-1] == (
            "http://[::ffff:127.0.0.1]/still-logged-in",
            "msid=MAPPED_SECRET",
        )

        client.get("http://[::ffff:127.0.0.1]/logout")
        client.get("http://[::ffff:127.0.0.1]/after-logout")
        assert seen[-1] == ("http://[::ffff:127.0.0.1]/after-logout", None)
        assert list(client.cookies.jar) == []

    # Async parity
    seen.clear()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), trust_env=False
    ) as aclient:
        await aclient.get("http://[::1]/login")
        await aclient.get("http://[::2]/evil-logout")
        await aclient.get("http://[::1]/still-logged-in")
        assert seen[-1] == ("http://[::1]/still-logged-in", "sid=V6_SECRET")
        await aclient.get("http://[::1]/logout")
        await aclient.get("http://[::1]/after-logout")
        assert seen[-1] == ("http://[::1]/after-logout", None)

        await aclient.get("http://[::ffff:127.0.0.1]/login")
        await aclient.get("http://127.0.0.1/evil-logout-mapped")
        await aclient.get("http://[::ffff:127.0.0.1]/still-logged-in")
        assert seen[-1] == (
            "http://[::ffff:127.0.0.1]/still-logged-in",
            "msid=MAPPED_SECRET",
        )
        await aclient.get("http://[::ffff:127.0.0.1]/logout")
        await aclient.get("http://[::ffff:127.0.0.1]/after-logout")
        assert seen[-1] == ("http://[::ffff:127.0.0.1]/after-logout", None)


# ---------------------------------------------------------------------------
# Deep Audit #3 (P1): NO_PROXY="127.0.0.1." / "127.0.0.1.:8080" trailing-dot
# IPv4 wildcard bypass & URLPattern("all://127.0.0.1.") self-match
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr22a1_no_proxy_trailing_dot_ipv4_and_urlpattern_match(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert is_ipv4_hostname("127.0.0.1.") is True
    assert is_ipv4_hostname("127.0.0.1.:8080") is True
    assert is_ipv4_hostname("127.0.0.1.:") is True
    assert is_ipv4_hostname("127.0.0.1./8") is True
    assert is_ipv4_hostname("127.0.0.1..") is False

    monkeypatch.setenv("HTTP_PROXY", "http://proxy.internal:8080")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1.,127.0.0.1.:8080")
    proxies = get_environment_proxies()
    assert "all://127.0.0.1." in proxies
    assert "all://*127.0.0.1." not in proxies
    assert "all://127.0.0.1.:8080" in proxies
    assert "all://*127.0.0.1.:8080" not in proxies

    pat = URLPattern("all://127.0.0.1.")
    assert pat.matches(httpx.URL("http://127.0.0.1./")) is True
    assert pat.matches(httpx.URL("http://127.0.0.1/")) is True
    assert pat.matches(httpx.URL("http://[::ffff:127.0.0.1]/")) is True
    assert pat.matches(httpx.URL("http://evil.127.0.0.1/")) is False
    assert pat.matches(httpx.URL("http://127.0.0.1../")) is False

    pat_port = URLPattern("all://127.0.0.1.:8080")
    assert pat_port.matches(httpx.URL("http://127.0.0.1:8080/")) is True
    assert pat_port.matches(httpx.URL("http://127.0.0.1.:8080/")) is True
    assert pat_port.matches(httpx.URL("http://evil.127.0.0.1:8080/")) is False

    # Sync and Async Client end-to-end proxy mount resolution
    with httpx.Client(trust_env=True) as client:
        assert client._transport_for_url(httpx.URL("http://127.0.0.1/")) is (
            client._transport
        )
        assert client._transport_for_url(httpx.URL("http://127.0.0.1./")) is (
            client._transport
        )
        assert client._transport_for_url(httpx.URL("http://127.0.0.1.:8080/")) is (
            client._transport
        )
        assert client._transport_for_url(httpx.URL("http://evil.127.0.0.1/")) is not (
            client._transport
        )
        assert client._transport_for_url(httpx.URL("http://evil.127.0.0.1./")) is not (
            client._transport
        )

    async with httpx.AsyncClient(trust_env=True) as aclient:
        assert aclient._transport_for_url(httpx.URL("http://127.0.0.1/")) is (
            aclient._transport
        )
        assert aclient._transport_for_url(httpx.URL("http://127.0.0.1./")) is (
            aclient._transport
        )
        assert aclient._transport_for_url(httpx.URL("http://evil.127.0.0.1/")) is not (
            aclient._transport
        )


# ---------------------------------------------------------------------------
# Deep Audit #9 (P2): Cookies.set(domain=...) for IDNA, unbracketed IPv6, and
# "localhost", plus Set-Cookie Domain=localhost round-trip
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr22a1_cookies_set_idna_ipv6_localhost_and_domain_localhost() -> None:
    # 1. Cookies.set with Unicode IDNA (with and without leading dot), plus get/delete
    idna_cookies = httpx.Cookies()
    idna_cookies.set("k", "v", domain="müller.de")
    idna_cookies.set("sub", "s", domain=".müller.de")
    assert idna_cookies.get("k", domain="müller.de") == "v"
    assert idna_cookies.get("k", domain="xn--mller-kva.de") == "v"
    assert idna_cookies.get("k", domain="other.de") is None
    assert idna_cookies.get("sub", domain=".müller.de") == "s"

    req_idna = httpx.Request("GET", "https://müller.de/", cookies=idna_cookies)
    req_sub_idna = httpx.Request("GET", "https://sub.müller.de/", cookies=idna_cookies)
    req_evil = httpx.Request("GET", "https://evil.com/", cookies=idna_cookies)
    assert "k=v" in (req_idna.headers.get("cookie") or "")
    assert "sub=s" in (req_idna.headers.get("cookie") or "")
    assert "k=v" in (req_sub_idna.headers.get("cookie") or "")
    assert "sub=s" in (req_sub_idna.headers.get("cookie") or "")
    assert req_evil.headers.get("cookie") is None

    idna_cookies.delete("k", domain="müller.de", path="/")
    assert idna_cookies.get("k", domain="müller.de") is None
    idna_cookies.clear(domain=".müller.de")
    assert len(idna_cookies) == 0

    # Invalid IDNA domain falls back safely without raising
    bad_idna = httpx.Cookies()
    bad_idna.set("bad", "1", domain="bad..müller.de")
    assert bad_idna.get("bad", domain="bad..müller.de") == "1"

    # 2. Cookies.set with unbracketed/bracketed/expanded/IPv4-mapped IPv6
    v6_cookies = httpx.Cookies()
    v6_cookies.set("a", "1", domain="::1")
    v6_cookies.set("b", "2", domain="[::1]", path="/b")
    v6_cookies.set("m", "3", domain="::ffff:127.0.0.1")
    assert v6_cookies.get("a", domain="::1") == "1"
    assert v6_cookies.get("a", domain="[::1]") == "1"
    assert v6_cookies.get("a", domain="0:0:0:0:0:0:0:1") == "1"
    assert v6_cookies.get("a", domain="::2") is None
    assert v6_cookies.get("m", domain="::ffff:7f00:1") == "3"

    req_v6 = httpx.Request("GET", "http://[::1]/", cookies=v6_cookies)
    req_v6_exp = httpx.Request("GET", "http://[0:0:0:0:0:0:0:1]/b", cookies=v6_cookies)
    req_v6_other = httpx.Request("GET", "http://[::2]/", cookies=v6_cookies)
    req_mapped = httpx.Request("GET", "http://[::ffff:127.0.0.1]/", cookies=v6_cookies)
    req_mapped_hex = httpx.Request("GET", "http://[::ffff:7f00:1]/", cookies=v6_cookies)
    req_v4 = httpx.Request("GET", "http://127.0.0.1/", cookies=v6_cookies)
    assert req_v6.headers.get("cookie") == "a=1"
    assert "a=1" in (req_v6_exp.headers.get("cookie") or "")
    assert "b=2" in (req_v6_exp.headers.get("cookie") or "")
    assert req_v6_other.headers.get("cookie") is None
    assert req_mapped.headers.get("cookie") == "m=3"
    assert req_mapped_hex.headers.get("cookie") == "m=3"
    assert req_v4.headers.get("cookie") is None

    v6_cookies.delete("a", domain="::1")
    assert v6_cookies.get("a", domain="::1") is None
    v6_cookies.clear()
    assert len(v6_cookies) == 0

    # 3. Cookies.set(domain="localhost") matches localhost & sub.localhost, NOT .local
    local_cookies = httpx.Cookies()
    local_cookies.set("loc", "1", domain="localhost")
    assert (
        httpx.Request("GET", "http://localhost/", cookies=local_cookies).headers.get(
            "cookie"
        )
        == "loc=1"
    )
    assert (
        httpx.Request(
            "GET", "http://sub.localhost/", cookies=local_cookies
        ).headers.get("cookie")
        == "loc=1"
    )
    assert (
        httpx.Request(
            "GET", "http://localhost.local/", cookies=local_cookies
        ).headers.get("cookie")
        is None
    )

    # 4. Set-Cookie: a=1; Domain=localhost round-trip (sync + async parity)
    seen: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url), request.headers.get("cookie")))
        if request.url.host == "localhost" and request.url.path == "/set":
            return httpx.Response(
                200, headers={"Set-Cookie": "a=1; Domain=localhost; Path=/"}
            )
        if request.url.host == "localhost" and request.url.path == "/logout":
            return httpx.Response(
                200, headers={"Set-Cookie": "a=; Domain=localhost; Max-Age=0; Path=/"}
            )
        return httpx.Response(200, text="ok")

    with httpx.Client(
        transport=httpx.MockTransport(handler), trust_env=False
    ) as client:
        client.get("http://localhost/set")
        client.get("http://localhost/check")
        assert seen[-1] == ("http://localhost/check", "a=1")
        client.get("http://sub.localhost/check")
        assert seen[-1] == ("http://sub.localhost/check", "a=1")
        client.get("http://localhost.local/check")
        assert seen[-1] == ("http://localhost.local/check", None)
        client.get("http://localhost/logout")
        client.get("http://localhost/after-logout")
        assert seen[-1] == ("http://localhost/after-logout", None)

    seen.clear()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), trust_env=False
    ) as aclient:
        await aclient.get("http://localhost/set")
        await aclient.get("http://localhost/check")
        assert seen[-1] == ("http://localhost/check", "a=1")
        await aclient.get("http://sub.localhost/check")
        assert seen[-1] == ("http://sub.localhost/check", "a=1")
        await aclient.get("http://localhost.local/check")
        assert seen[-1] == ("http://localhost.local/check", None)
        await aclient.get("http://localhost/logout")
        await aclient.get("http://localhost/after-logout")
        assert seen[-1] == ("http://localhost/after-logout", None)

    # 5. Case-insensitive ASCII & Punycode parity across Cookies.set/get/delete/clear
    upper_idna = httpx.Cookies()
    upper_idna.set("k", "v", domain="MÜLLER.DE")
    assert upper_idna.get("k", domain="MÜLLER.DE") == "v"
    assert upper_idna.get("k", domain="XN--MLLER-KVA.DE") == "v"
    upper_idna.delete("k", domain="XN--MLLER-KVA.DE", path="/")
    assert upper_idna.get("k", domain="müller.de") is None

    upper_ascii = httpx.Cookies()
    upper_ascii.set("k", "v", domain="EXAMPLE.COM")
    assert upper_ascii.get("k", domain="EXAMPLE.COM") == "v"
    assert upper_ascii.get("k", domain="example.com") == "v"
    upper_ascii.delete("k", domain="EXAMPLE.COM", path="/")
    assert len(upper_ascii) == 0

    upper_clear = httpx.Cookies()
    upper_clear.set("k", "v", domain="LOCALHOST")
    assert upper_clear.get("k", domain="LOCALHOST") == "v"
    upper_clear.clear(domain="LOCALHOST")
    assert len(upper_clear) == 0

    # 6. Dot-only cookie domain "." / ".." MUST NOT match arbitrary trailing-dot hosts
    for dot_dom in (".", ".."):
        dot_cj = httpx.Cookies()
        dot_cj.set("k", "SECRET", domain=dot_dom)
        for target_url in (
            "http://example.com/",
            "http://example.com./",
            "http://evil.org./",
            "http://localhost./",
        ):
            req = httpx.Request("GET", target_url, cookies=dot_cj)
            assert req.headers.get("cookie") is None
