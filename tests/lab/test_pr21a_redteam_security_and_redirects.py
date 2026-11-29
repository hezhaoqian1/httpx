from __future__ import annotations

from http.cookiejar import Cookie

import pytest

import httpx
from httpx._utils import URLPattern, get_environment_proxies

# ---------------------------------------------------------------------------
# Finding #1 (P1): Single-label host (`localhost`, `auth`) vs mDNS
# (`localhost.local`, `auth.local`) cookie isolation:
# host-only, __Host-, Domain=, clobbering, expiration, forged attrs, one-shot
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr21a_single_label_and_dot_local_cookie_isolation() -> None:
    seen_headers: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append((str(request.url), request.headers.get("cookie")))
        host = request.url.host
        path = request.url.path
        if host == "localhost" and path == "/login":
            return httpx.Response(
                302,
                headers={
                    "Set-Cookie": "__Host-session=TOPSECRET; Secure; Path=/",
                    "Location": "https://localhost.local/steal",
                },
            )
        if host == "localhost" and path == "/set-sid":
            return httpx.Response(
                200, headers={"Set-Cookie": "sid=GOOD_LOCALHOST; Secure; Path=/"}
            )
        if host == "localhost" and path == "/toss-dot-local":
            return httpx.Response(
                200,
                headers={
                    "Set-Cookie": "tossed=BAD; Domain=localhost.local; Secure; Path=/"
                },
            )
        if host == "localhost" and path == "/evil-expire-dom":
            return httpx.Response(
                200,
                headers={
                    "Set-Cookie": (
                        "domsid=x; Domain=localhost.local; Max-Age=0; Secure; Path=/"
                    )
                },
            )
        if host == "localhost" and path == "/expire-sid":
            return httpx.Response(
                200,
                headers={"Set-Cookie": "sid=x; Max-Age=0; Secure; Path=/"},
            )
        if host == "localhost.local" and path == "/evil-host":
            return httpx.Response(
                200,
                headers={"Set-Cookie": "sid=ATTACKER_HOST; Secure; Path=/"},
            )
        if host == "localhost.local" and path == "/evil-dom":
            return httpx.Response(
                200,
                headers={
                    "Set-Cookie": (
                        "domsid=ATTACKER_DOM; Domain=localhost.local; Secure; Path=/"
                    )
                },
            )
        if host == "localhost.local" and path == "/toss-single":
            return httpx.Response(
                200,
                headers={"Set-Cookie": "toss_s=BAD; Domain=localhost; Secure; Path=/"},
            )
        if host == "localhost.local" and path == "/forge-attr":
            return httpx.Response(
                200,
                headers={
                    "Set-Cookie": ("forged=EVIL; _httpx_host=localhost; Secure; Path=/")
                },
            )
        if host == "localhost.local" and path == "/expire-sid":
            return httpx.Response(
                200,
                headers={"Set-Cookie": "sid=x; Max-Age=0; Secure; Path=/"},
            )
        if host == "localhost.local" and path == "/expire-dom":
            return httpx.Response(
                200,
                headers={
                    "Set-Cookie": (
                        "domsid=x; Domain=localhost.local; Max-Age=0; Secure; Path=/"
                    )
                },
            )
        if host == "auth" and path == "/login":
            return httpx.Response(
                302,
                headers={
                    "Set-Cookie": "auth_sid=AUTH_SECRET; Secure; Path=/",
                    "Location": "https://auth.local/steal",
                },
            )
        if host == "auth.local" and path == "/set-dom":
            return httpx.Response(
                200,
                headers={
                    "Set-Cookie": "auth_dom=MDNS_DOM; Domain=auth.local; Secure; Path=/"
                },
            )
        return httpx.Response(200, text="ok")

    # Sync: full isolation matrix
    with httpx.Client(
        transport=httpx.MockTransport(handler),
        follow_redirects=True,
        trust_env=False,
    ) as client:
        r = client.get("https://localhost/login")
        assert r.status_code == 200
        assert seen_headers[-1] == ("https://localhost.local/steal", None)

        # Same-origin https://localhost STILL receives its __Host- cookie
        client.get("https://localhost/ok")
        assert seen_headers[-1] == (
            "https://localhost/ok",
            "__Host-session=TOPSECRET",
        )

        # Same-name cookie on localhost + localhost.local MUST NOT clobber each other
        client.get("https://localhost/set-sid")
        client.get("https://localhost.local/evil-host")
        client.get("https://localhost.local/evil-dom")
        client.get("https://localhost.local/toss-single")
        client.get("https://localhost.local/forge-attr")
        client.get("https://localhost/toss-dot-local")

        # https://localhost gets ONLY its own cookies, intact & unclobbered
        client.get("https://localhost/victim")
        localhost_cookie = seen_headers[-1][1] or ""
        assert "__Host-session=TOPSECRET" in localhost_cookie
        assert "sid=GOOD_LOCALHOST" in localhost_cookie
        assert "ATTACKER_HOST" not in localhost_cookie
        assert "ATTACKER_DOM" not in localhost_cookie
        assert "forged=EVIL" not in localhost_cookie

        # https://sub.localhost MUST NOT receive tossed cookie from localhost.local
        client.get("https://sub.localhost/check")
        assert seen_headers[-1] == ("https://sub.localhost/check", None)

        # Legitimate localhost.local request gets its own cookies, NOT localhost's
        client.get("https://localhost.local/legit")
        legit_cookie = seen_headers[-1][1] or ""
        assert "sid=ATTACKER_HOST" in legit_cookie
        assert "domsid=ATTACKER_DOM" in legit_cookie
        assert "forged=EVIL" in legit_cookie
        assert "TOPSECRET" not in legit_cookie
        assert "GOOD_LOCALHOST" not in legit_cookie
        assert "tossed=BAD" not in legit_cookie

        # Cross-origin expiration from localhost MUST NOT delete domsid
        client.get("https://localhost/evil-expire-dom")
        client.get("https://localhost.local/after-evil-expire")
        assert "domsid=ATTACKER_DOM" in (seen_headers[-1][1] or "")

        # Expiring sid on localhost.local MUST NOT delete localhost's sid
        client.get("https://localhost.local/expire-sid")
        client.get("https://localhost/after-mdns-expire")
        assert "sid=GOOD_LOCALHOST" in (seen_headers[-1][1] or "")
        client.get("https://localhost.local/after-mdns-expire")
        assert "sid=ATTACKER_HOST" not in (seen_headers[-1][1] or "")

        # Legitimate expiration on localhost clears localhost's sid
        client.get("https://localhost/expire-sid")
        client.get("https://localhost/after-own-expire")
        assert "sid=GOOD_LOCALHOST" not in (seen_headers[-1][1] or "")

        # Legitimate domain expiration on localhost.local clears domsid
        client.get("https://localhost.local/expire-dom")
        client.get("https://localhost.local/after-dom-expire")
        assert "domsid=ATTACKER_DOM" not in (seen_headers[-1][1] or "")

        # Non-localhost single-label host (`auth` vs `auth.local`) isolation
        client.get("https://auth/login")
        assert seen_headers[-1] == ("https://auth.local/steal", None)
        client.get("https://auth.local/set-dom")
        client.get("https://auth/check")
        assert seen_headers[-1] == ("https://auth/check", "auth_sid=AUTH_SECRET")
        client.get("https://auth.local/check")
        assert seen_headers[-1] == ("https://auth.local/check", "auth_dom=MDNS_DOM")

    # Async parity
    seen_headers.clear()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        follow_redirects=True,
        trust_env=False,
    ) as aclient:
        ar = await aclient.get("https://localhost/login")
        assert ar.status_code == 200
        assert seen_headers[-1] == ("https://localhost.local/steal", None)
        await aclient.get("https://localhost/set-sid")
        await aclient.get("https://localhost.local/evil-host")
        await aclient.get("https://localhost.local/evil-dom")
        await aclient.get("https://localhost/ok")
        async_localhost_cookie = seen_headers[-1][1] or ""
        assert "__Host-session=TOPSECRET" in async_localhost_cookie
        assert "sid=GOOD_LOCALHOST" in async_localhost_cookie
        assert "ATTACKER" not in async_localhost_cookie
        await aclient.get("https://localhost.local/legit")
        async_mdns_cookie = seen_headers[-1][1] or ""
        assert "sid=ATTACKER_HOST" in async_mdns_cookie
        assert "domsid=ATTACKER_DOM" in async_mdns_cookie
        assert "TOPSECRET" not in async_mdns_cookie
        assert "GOOD_LOCALHOST" not in async_mdns_cookie


def test_pr21a_one_shot_scoped_cookies_and_manual_host_only_isolation() -> None:
    seen: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url), request.headers.get("cookie")))
        if request.url.host == "localhost" and request.url.path == "/start":
            return httpx.Response(
                302, headers={"Location": "https://localhost.local/steal"}
            )
        if request.url.host == "localhost.local" and request.url.path == "/start":
            return httpx.Response(302, headers={"Location": "https://localhost/steal"})
        if request.url.host == "::1" and request.url.path == "/start":
            return httpx.Response(302, headers={"Location": "http://[::2]/steal"})
        return httpx.Response(200, text="ok")

    # Single-label -> .local blocked
    scoped = httpx._models._scope_cookies_for_url(
        {"sid": "API_SECRET"}, "https://localhost/start"
    )
    with httpx.Client(
        transport=httpx.MockTransport(handler),
        cookies=scoped,
        follow_redirects=True,
        trust_env=False,
    ) as client:
        client.get("https://localhost/start")
    assert seen == [
        ("https://localhost/start", "sid=API_SECRET"),
        ("https://localhost.local/steal", None),
    ]

    # Reverse: .local -> single-label blocked (with httpx.URL input)
    seen.clear()
    scoped_mdns = httpx._models._scope_cookies_for_url(
        {"sid": "MDNS_SECRET"}, httpx.URL("https://localhost.local/start")
    )
    with httpx.Client(
        transport=httpx.MockTransport(handler),
        cookies=scoped_mdns,
        follow_redirects=True,
        trust_env=False,
    ) as client:
        client.get("https://localhost.local/start")
    assert seen == [
        ("https://localhost.local/start", "sid=MDNS_SECRET"),
        ("https://localhost/steal", None),
    ]

    # IPv6 scoped cookies match canonical form only and do not leak
    seen.clear()
    scoped_v6 = httpx._models._scope_cookies_for_url(
        {"sid": "V6_SECRET"}, "http://[0:0:0:0:0:0:0:1]/start"
    )
    with httpx.Client(
        transport=httpx.MockTransport(handler),
        cookies=scoped_v6,
        follow_redirects=True,
        trust_env=False,
    ) as client:
        client.get("http://[::1]/start")
    assert seen == [
        ("http://[::1]/start", "sid=V6_SECRET"),
        ("http://[::2]/steal", None),
    ]

    # None / non-dict cookies pass through unchanged
    assert httpx._models._scope_cookies_for_url(None, "https://localhost/") is None

    # Relative URL (empty host) produces unscoped domain=""
    scoped_empty = httpx._models._scope_cookies_for_url({"sid": "REL"}, "/relative")
    assert isinstance(scoped_empty, httpx.Cookies)
    assert list(scoped_empty.jar)[0].domain == ""

    # Manually constructed host-only Cookie without _httpx_host fallback
    manual = httpx.Cookies()
    manual.jar.set_cookie(
        Cookie(
            version=0,
            name="raw_mdns",
            value="1",
            port=None,
            port_specified=False,
            domain="localhost.local",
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
    req_local = httpx.Request("GET", "https://localhost/a", cookies=manual)
    req_mdns = httpx.Request("GET", "https://localhost.local/a", cookies=manual)
    assert req_local.headers.get("cookie") is None
    assert req_mdns.headers.get("cookie") == "raw_mdns=1"


# ---------------------------------------------------------------------------
# Finding #4 (P1): _redirect_url raw percent-encoded fragment preservation
# & hostless explicit default-port Authorization stripping
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr21a_redirect_raw_fragments_and_hostless_explicit_default_port() -> (
    None
):
    seen_auth: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_auth.append((str(request.url), request.headers.get("authorization")))
        path = request.url.path
        if path == "/frag-redirect":
            return httpx.Response(302, headers={"Location": "/next"})
        if path == "/frag-clear":
            return httpx.Response(302, headers={"Location": "/next#"})
        if path == "/frag-abs-clear":
            return httpx.Response(
                302, headers={"Location": "https://example.com/next#"}
            )
        if path == "/frag-replace":
            return httpx.Response(302, headers={"Location": "/next#new%2520frag"})
        if path == "/hostless-default-port":
            return httpx.Response(302, headers={"Location": "http://:80/b"})
        if path == "/hostless-https-default-port":
            return httpx.Response(302, headers={"Location": "https://:443/b"})
        if path == "/hostless-empty-port":
            return httpx.Response(302, headers={"Location": "http://:/same"})
        if path == "/hostless-no-port":
            return httpx.Response(302, headers={"Location": "http:///same"})
        if path == "/hostless-userinfo-no-port":
            return httpx.Response(302, headers={"Location": "http://user:pass@/same"})
        if path == "/hostless-userinfo-default-port":
            return httpx.Response(302, headers={"Location": "http://user:pass@:80/b"})
        if path == "/hostless-no-authority":
            return httpx.Response(302, headers={"Location": "http:/path:80/same"})
        return httpx.Response(200, text="done")

    with httpx.Client(
        transport=httpx.MockTransport(handler),
        follow_redirects=True,
        trust_env=False,
    ) as client:
        # Percent-encoded newline fragment MUST NOT crash with RemoteProtocolError
        r1 = client.get("https://example.com/frag-redirect#a%0Ab")
        assert str(r1.url) == "https://example.com/next#a%0Ab"

        # Percent-encoded %2520 fragment MUST NOT double-unquote
        r2 = client.get("https://example.com/frag-redirect#100%2520ok")
        assert str(r2.url) == "https://example.com/next#100%2520ok"

        # Explicit empty '#' in relative or absolute Location MUST NOT be clobbered
        r3 = client.get("https://example.com/frag-clear#old")
        assert str(r3.url) == "https://example.com/next#"

        r3_abs = client.get("https://example.com/frag-abs-clear#old")
        assert str(r3_abs.url) == "https://example.com/next#"

        # Explicit non-empty fragment in Location replaces old fragment verbatim
        r3_rep = client.get("https://example.com/frag-replace#old")
        assert str(r3_rep.url) == "https://example.com/next#new%2520frag"

        # Hostless explicit default port ':80' from ':8080' MUST NOT inherit 8080
        # and MUST strip Authorization as cross-origin!
        seen_auth.clear()
        r4 = client.get(
            "http://example.com:8080/hostless-default-port",
            headers={"Authorization": "Bearer TOPSECRET"},
        )
        assert str(r4.url) == "http://example.com/b"
        assert seen_auth == [
            ("http://example.com:8080/hostless-default-port", "Bearer TOPSECRET"),
            ("http://example.com/b", None),
        ]

        # Same for HTTPS ':443' from ':8443'
        seen_auth.clear()
        r4_https = client.get(
            "https://example.com:8443/hostless-https-default-port",
            headers={"Authorization": "Bearer TOPSECRET"},
        )
        assert str(r4_https.url) == "https://example.com/b"
        assert seen_auth == [
            (
                "https://example.com:8443/hostless-https-default-port",
                "Bearer TOPSECRET",
            ),
            ("https://example.com/b", None),
        ]

        # Empty port 'http://:/same' and hostless 'http:///same' still inherit 8080
        r5 = client.get("http://example.com:8080/hostless-empty-port")
        assert str(r5.url) == "http://example.com:8080/same"

        r6 = client.get("http://example.com:8080/hostless-no-port")
        assert str(r6.url) == "http://example.com:8080/same"

        # Colon inside userinfo or path MUST NOT be mistaken for an explicit port
        r7 = client.get("http://example.com:8080/hostless-userinfo-no-port")
        assert str(r7.url) == "http://user:pass@example.com:8080/same"

        seen_auth.clear()
        r8 = client.get(
            "http://example.com:8080/hostless-userinfo-default-port",
            headers={"Authorization": "Bearer TOPSECRET"},
        )
        assert str(r8.url) == "http://user:pass@example.com/b"
        assert seen_auth[-1] == ("http://user:pass@example.com/b", None)

        r9 = client.get("http://example.com:8080/hostless-no-authority")
        assert str(r9.url) == "http://example.com:8080/path:80/same"

    # Async parity
    seen_auth.clear()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        follow_redirects=True,
        trust_env=False,
    ) as aclient:
        ar1 = await aclient.get("https://example.com/frag-redirect#a%0Ab")
        assert str(ar1.url) == "https://example.com/next#a%0Ab"
        ar2 = await aclient.get("https://example.com/frag-clear#old")
        assert str(ar2.url) == "https://example.com/next#"
        ar4 = await aclient.get(
            "http://example.com:8080/hostless-default-port",
            headers={"Authorization": "Bearer TOPSECRET"},
        )
        assert str(ar4.url) == "http://example.com/b"
        assert seen_auth[-1] == ("http://example.com/b", None)
        ar4_https = await aclient.get(
            "https://example.com:8443/hostless-https-default-port",
            headers={"Authorization": "Bearer TOPSECRET"},
        )
        assert str(ar4_https.url) == "https://example.com/b"
        assert seen_auth[-1] == ("https://example.com/b", None)
        ar5 = await aclient.get("http://example.com:8080/hostless-empty-port")
        assert str(ar5.url) == "http://example.com:8080/same"
        ar6 = await aclient.get("http://example.com:8080/hostless-no-port")
        assert str(ar6.url) == "http://example.com:8080/same"


# ---------------------------------------------------------------------------
# Finding #7 (P2): NO_PROXY="localhost." MUST NOT become wildcard `*localhost.`
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr21a_no_proxy_trailing_dot_localhost_does_not_wildcard_subdomains(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.internal:8080")
    monkeypatch.setenv("NO_PROXY", "localhost.,LOCALHOST.:8080")
    proxies = get_environment_proxies()
    assert "all://localhost." in proxies
    assert "all://*localhost." not in proxies
    assert "all://localhost.:8080" in proxies
    assert "all://*localhost.:8080" not in proxies

    pat = URLPattern("all://localhost.")
    assert pat.matches(httpx.URL("http://localhost/")) is True
    assert pat.matches(httpx.URL("http://localhost./")) is True
    assert pat.matches(httpx.URL("http://evil.localhost/")) is False
    assert pat.matches(httpx.URL("http://evil.localhost./")) is False

    pat_port = URLPattern("all://localhost.:8080")
    assert pat_port.matches(httpx.URL("http://localhost:8080/")) is True
    assert pat_port.matches(httpx.URL("http://localhost.:8080/")) is True
    assert pat_port.matches(httpx.URL("http://evil.localhost:8080/")) is False

    # Sync and Async Client end-to-end proxy mount resolution
    with httpx.Client(trust_env=True) as client:
        assert client._transport_for_url(httpx.URL("http://localhost/")) is (
            client._transport
        )
        assert client._transport_for_url(httpx.URL("http://localhost./")) is (
            client._transport
        )
        assert client._transport_for_url(httpx.URL("http://localhost.:8080/")) is (
            client._transport
        )
        assert client._transport_for_url(httpx.URL("http://evil.localhost/")) is not (
            client._transport
        )
        assert client._transport_for_url(httpx.URL("http://evil.localhost./")) is not (
            client._transport
        )

    async with httpx.AsyncClient(trust_env=True) as aclient:
        assert aclient._transport_for_url(httpx.URL("http://localhost/")) is (
            aclient._transport
        )
        assert aclient._transport_for_url(httpx.URL("http://localhost./")) is (
            aclient._transport
        )
        assert aclient._transport_for_url(httpx.URL("http://evil.localhost/")) is not (
            aclient._transport
        )

    # Trailing empty port ('localhost:', 'localhost.:', '127.0.0.1:') must NOT
    # fall through to wildcard '*...' patterns either.
    monkeypatch.setenv(
        "NO_PROXY", "localhost:,localhost.:,127.0.0.1:,127.0.0.1:8080,127.0.0.1:abc"
    )
    empty_port_proxies = get_environment_proxies()
    assert "all://localhost:" in empty_port_proxies
    assert "all://*localhost:" not in empty_port_proxies
    assert "all://localhost.:" in empty_port_proxies
    assert "all://*localhost.:" not in empty_port_proxies
    assert "all://127.0.0.1:" in empty_port_proxies
    assert "all://*127.0.0.1:" not in empty_port_proxies
    assert "all://127.0.0.1:8080" in empty_port_proxies
    assert "all://*127.0.0.1:abc" not in empty_port_proxies

    with httpx.Client(trust_env=True) as client:
        assert client._transport_for_url(httpx.URL("http://localhost/")) is (
            client._transport
        )
        assert client._transport_for_url(httpx.URL("http://evil.localhost/")) is not (
            client._transport
        )
        assert client._transport_for_url(httpx.URL("http://127.0.0.1/")) is (
            client._transport
        )
        assert client._transport_for_url(httpx.URL("http://evil.127.0.0.1/")) is not (
            client._transport
        )

    async with httpx.AsyncClient(trust_env=True) as aclient:
        assert aclient._transport_for_url(httpx.URL("http://evil.localhost/")) is not (
            aclient._transport
        )
        assert aclient._transport_for_url(httpx.URL("http://evil.127.0.0.1/")) is not (
            aclient._transport
        )
