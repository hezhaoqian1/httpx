from __future__ import annotations

import pytest

import httpx


def _parse_cookie_header(header: str | None) -> dict[str, str]:
    if not header:
        return {}
    result: dict[str, str] = {}
    for pair in header.split(";"):
        k, _, v = pair.strip().partition("=")
        result[k] = v
    return result


@pytest.mark.anyio
async def test_pr35a_c1_1_trailing_dot_and_single_label_supercookies_blocked() -> None:
    seen: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url), request.headers.get("cookie")))
        host = request.url.host
        path = request.url.path
        if host == "evil.com." and path == "/set":
            return httpx.Response(
                200,
                headers={"Set-Cookie": "session=pwned; Domain=com.; Path=/"},
            )
        if host == "evil.com.." and path == "/set":
            return httpx.Response(
                200,
                headers={"Set-Cookie": "session2=pwned; Domain=com..; Path=/"},
            )
        if host == "com" and path == "/set":
            return httpx.Response(
                200,
                headers={"Set-Cookie": "tld=pwned; Domain=com; Path=/"},
            )
        if host == "evil.co.uk." and path == "/set":
            return httpx.Response(
                200,
                headers={"Set-Cookie": "cc=pwned; Domain=co.uk.; Path=/"},
            )
        if host == "evil.co.uk" and path == "/set":
            return httpx.Response(
                200,
                headers={"Set-Cookie": "cc2=pwned; Domain=co.uk; Path=/"},
            )
        if host == "evil.com.au" and path == "/set":
            return httpx.Response(
                200,
                headers={"Set-Cookie": "au=pwned; Domain=com.au; Path=/"},
            )
        if host == "evil.localhost." and path == "/set":
            return httpx.Response(
                200,
                headers={"Set-Cookie": "loc=pwned; Domain=localhost.; Path=/"},
            )
        if host == "sub.example.com" and path == "/set":
            return httpx.Response(
                200,
                headers={"Set-Cookie": "valid=ok; Domain=example.com; Path=/"},
            )
        if host == "sub.example.com." and path == "/set":
            return httpx.Response(
                200,
                headers={"Set-Cookie": "fqdn=ok; Domain=example.com.; Path=/"},
            )
        if host == "sub.example.co.uk" and path == "/set":
            return httpx.Response(
                200,
                headers={"Set-Cookie": "uk=ok; Domain=example.co.uk; Path=/"},
            )
        if host == "sub.example.co.uk." and path == "/set":
            return httpx.Response(
                200,
                headers={"Set-Cookie": "ukfqdn=ok; Domain=example.co.uk.; Path=/"},
            )
        if host == "sub.example.uk" and path == "/set":
            return httpx.Response(
                200,
                headers={"Set-Cookie": "uk2=ok; Domain=example.uk; Path=/"},
            )
        if host == "localhost" and path == "/set":
            return httpx.Response(
                200,
                headers={"Set-Cookie": "dev=ok; Domain=localhost; Path=/"},
            )
        return httpx.Response(200, text="ok")

    def _run_sync() -> None:
        with httpx.Client(
            transport=httpx.MockTransport(handler), trust_env=False
        ) as client:
            # Supercookie attacks must be rejected and never leaked
            client.get("https://evil.com./set")
            client.get("https://victim.com./check")
            assert seen[-1] == ("https://victim.com./check", None)

            client.get("https://evil.com../set")
            client.get("https://victim.com../check")
            assert seen[-1] == ("https://victim.com../check", None)

            client.get("http://com/set")
            client.get("https://example.com/check")
            assert seen[-1] == ("https://example.com/check", None)

            client.get("https://evil.co.uk./set")
            client.get("https://victim.co.uk./check")
            assert seen[-1] == ("https://victim.co.uk./check", None)

            client.get("https://evil.co.uk/set")
            client.get("https://victim.co.uk/check")
            assert seen[-1] == ("https://victim.co.uk/check", None)

            client.get("https://evil.com.au/set")
            client.get("https://victim.com.au/check")
            assert seen[-1] == ("https://victim.com.au/check", None)

            client.get("http://evil.localhost./set")
            client.get("http://victim.localhost./check")
            assert seen[-1] == ("http://victim.localhost./check", None)

            # Valid multi-label, trailing-dot FQDN, and localhost cookies work
            client.get("https://sub.example.com/set")
            client.get("https://other.example.com/check")
            assert seen[-1] == ("https://other.example.com/check", "valid=ok")

            client.get("https://sub.example.com./set")
            client.get("https://other.example.com./check")
            assert seen[-1] == ("https://other.example.com./check", "fqdn=ok")

            client.get("https://sub.example.co.uk/set")
            client.get("https://other.example.co.uk/check")
            assert seen[-1] == ("https://other.example.co.uk/check", "uk=ok")

            client.get("https://sub.example.co.uk./set")
            client.get("https://other.example.co.uk./check")
            assert seen[-1] == ("https://other.example.co.uk./check", "ukfqdn=ok")

            client.get("https://sub.example.uk/set")
            client.get("https://other.example.uk/check")
            assert seen[-1] == ("https://other.example.uk/check", "uk2=ok")

            client.get("http://localhost/set")
            client.get("http://sub.localhost/check")
            assert seen[-1] == ("http://sub.localhost/check", "dev=ok")
            client.get("http://localhost.local/check")
            assert seen[-1] == ("http://localhost.local/check", None)

    async def _run_async() -> None:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), trust_env=False
        ) as client:
            await client.get("https://evil.com./set")
            await client.get("https://victim.com./check")
            assert seen[-1] == ("https://victim.com./check", None)

            await client.get("https://evil.com../set")
            await client.get("https://victim.com../check")
            assert seen[-1] == ("https://victim.com../check", None)

            await client.get("http://com/set")
            await client.get("https://example.com/check")
            assert seen[-1] == ("https://example.com/check", None)

            await client.get("https://evil.co.uk./set")
            await client.get("https://victim.co.uk./check")
            assert seen[-1] == ("https://victim.co.uk./check", None)

            await client.get("https://evil.co.uk/set")
            await client.get("https://victim.co.uk/check")
            assert seen[-1] == ("https://victim.co.uk/check", None)

            await client.get("https://evil.com.au/set")
            await client.get("https://victim.com.au/check")
            assert seen[-1] == ("https://victim.com.au/check", None)

            await client.get("http://evil.localhost./set")
            await client.get("http://victim.localhost./check")
            assert seen[-1] == ("http://victim.localhost./check", None)

            await client.get("https://sub.example.com/set")
            await client.get("https://other.example.com/check")
            assert seen[-1] == ("https://other.example.com/check", "valid=ok")

            await client.get("https://sub.example.com./set")
            await client.get("https://other.example.com./check")
            assert seen[-1] == ("https://other.example.com./check", "fqdn=ok")

            await client.get("https://sub.example.co.uk/set")
            await client.get("https://other.example.co.uk/check")
            assert seen[-1] == ("https://other.example.co.uk/check", "uk=ok")

            await client.get("https://sub.example.co.uk./set")
            await client.get("https://other.example.co.uk./check")
            assert seen[-1] == ("https://other.example.co.uk./check", "ukfqdn=ok")

            await client.get("https://sub.example.uk/set")
            await client.get("https://other.example.uk/check")
            assert seen[-1] == ("https://other.example.uk/check", "uk2=ok")

            await client.get("http://localhost/set")
            await client.get("http://sub.localhost/check")
            assert seen[-1] == ("http://sub.localhost/check", "dev=ok")
            await client.get("http://localhost.local/check")
            assert seen[-1] == ("http://localhost.local/check", None)

    _run_sync()
    seen.clear()
    await _run_async()

    # Defense-in-depth in return_ok_domain for manually populated jars
    manual = httpx.Cookies()
    manual.set("a", "1", domain=".com")
    manual.set("b", "2", domain=".com.")
    manual.set("c", "3", domain=".example.com")
    manual.set("d", "4", domain=".co.uk")
    manual.set("e", "5", domain=".co.uk.")

    req_example = httpx.Request("GET", "https://example.com/", cookies=manual)
    assert _parse_cookie_header(req_example.headers.get("cookie")) == {"c": "3"}

    req_com = httpx.Request("GET", "http://com/", cookies=manual)
    assert _parse_cookie_header(req_com.headers.get("cookie")) == {"a": "1"}

    req_victim_dot = httpx.Request("GET", "https://victim.com./", cookies=manual)
    assert req_victim_dot.headers.get("cookie") is None

    req_victim_uk = httpx.Request("GET", "https://victim.co.uk/", cookies=manual)
    assert req_victim_uk.headers.get("cookie") is None

    req_victim_uk_dot = httpx.Request("GET", "https://victim.co.uk./", cookies=manual)
    assert req_victim_uk_dot.headers.get("cookie") is None


@pytest.mark.anyio
async def test_pr35a_c1_2_plain_http_cannot_evict_or_overwrite_secure_cookies() -> None:
    seen: list[tuple[str, dict[str, str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(
            (str(request.url), _parse_cookie_header(request.headers.get("cookie")))
        )
        path = request.url.path
        host = request.url.host

        if host == "victim.example" and path == "/set":
            return httpx.Response(
                200,
                headers=[
                    ("Set-Cookie", "__Host-sid=host_secret; Secure; Path=/"),
                    ("Set-Cookie", "__Secure-sid=secure_secret; Secure; Path=/"),
                    ("Set-Cookie", "sid=secure_val; Secure; Path=/"),
                    (
                        "Set-Cookie",
                        "dom_sid=dom_secure; Domain=victim.example; Secure; Path=/",
                    ),
                    ("Set-Cookie", "sub_sid=app_secure; Secure; Path=/app"),
                    ("Set-Cookie", "plain=v1; Path=/"),
                ],
            )
        if host == "victim.example" and path == "/http-evict-max-age":
            return httpx.Response(
                200,
                headers=[
                    ("Set-Cookie", "__Host-sid=; Max-Age=0; Path=/"),
                    ("Set-Cookie", "__Secure-sid=; Max-Age=0; Path=/"),
                    ("Set-Cookie", "sid=; Max-Age=0; Path=/"),
                    (
                        "Set-Cookie",
                        "dom_sid=; Domain=victim.example; Max-Age=0; Path=/",
                    ),
                    ("Set-Cookie", "plain=; Max-Age=0; Path=/"),
                ],
            )
        if host == "victim.example" and path == "/http-evict-expires":
            past = "Thu, 01 Jan 1970 00:00:00 GMT"
            return httpx.Response(
                200,
                headers=[
                    ("Set-Cookie", f"__Host-sid=; Expires={past}; Path=/"),
                    ("Set-Cookie", f"__Secure-sid=; Expires={past}; Path=/"),
                    ("Set-Cookie", f"sid=; Expires={past}; Path=/"),
                ],
            )
        if host == "victim.example" and path == "/http-overwrite":
            return httpx.Response(
                200,
                headers=[
                    ("Set-Cookie", "sid=attacker; Path=/"),
                    ("Set-Cookie", "sid=attacker_sec; Secure; Path=/"),
                    ("Set-Cookie", "dom_sid=attacker_host; Path=/"),
                    ("Set-Cookie", "sid=attacker_dom; Domain=victim.example; Path=/"),
                    ("Set-Cookie", "sub_sid=attacker_sub; Path=/app/admin"),
                    ("Set-Cookie", "sub_sid=ok_app2; Path=/app2"),
                    ("Set-Cookie", "sub_sid=ok_public; Path=/public"),
                    ("Set-Cookie", "brand_new_sec=evil; Secure; Path=/"),
                    ("Set-Cookie", "plain=v2; Path=/"),
                ],
            )
        if host == "victim.example" and path == "/http-overwrite-plain":
            return httpx.Response(
                200,
                headers={"Set-Cookie": "plain=v3; Path=/"},
            )
        if host == "other.example" and path == "/http-set":
            return httpx.Response(
                200,
                headers={"Set-Cookie": "sid=other_ok; Path=/"},
            )
        if host == "victim.example" and path == "/https-rotate":
            return httpx.Response(
                200,
                headers=[
                    ("Set-Cookie", "__Host-sid=host_rotated; Secure; Path=/"),
                    ("Set-Cookie", "sid=secure_rotated; Secure; Path=/"),
                ],
            )
        if host == "victim.example" and path == "/https-logout":
            return httpx.Response(
                200,
                headers=[
                    ("Set-Cookie", "__Host-sid=; Max-Age=0; Secure; Path=/"),
                    ("Set-Cookie", "__Secure-sid=; Max-Age=0; Secure; Path=/"),
                    ("Set-Cookie", "sid=; Max-Age=0; Secure; Path=/"),
                    (
                        "Set-Cookie",
                        "dom_sid=; Domain=victim.example; Max-Age=0; Secure; Path=/",
                    ),
                ],
            )
        return httpx.Response(200, text="ok")

    def _run_sync() -> None:
        with httpx.Client(
            transport=httpx.MockTransport(handler), trust_env=False
        ) as client:
            client.get("https://victim.example/set")

            # Plain HTTP Max-Age=0 and past Expires cannot evict Secure cookies
            client.get("http://victim.example/http-evict-max-age")
            client.get("http://victim.example/http-evict-expires")
            client.get("https://victim.example/check")
            assert seen[-1][1] == {
                "__Host-sid": "host_secret",
                "__Secure-sid": "secure_secret",
                "sid": "secure_val",
                "dom_sid": "dom_secure",
            }

            # Plain HTTP cannot overwrite or shadow Secure cookies, nor set new Secure
            client.get("http://victim.example/http-overwrite")
            client.get("http://victim.example/http-overwrite-plain")
            client.get("http://other.example/http-set")

            client.get("https://victim.example/check")
            assert seen[-1][1] == {
                "__Host-sid": "host_secret",
                "__Secure-sid": "secure_secret",
                "sid": "secure_val",
                "dom_sid": "dom_secure",
                "plain": "v3",
            }

            client.get("https://victim.example/app/admin")
            assert seen[-1][1]["sub_sid"] == "app_secure"

            client.get("http://victim.example/public")
            assert seen[-1][1]["sub_sid"] == "ok_public"

            client.get("http://victim.example/app2")
            assert seen[-1][1]["sub_sid"] == "ok_app2"

            client.get("http://other.example/check")
            assert seen[-1][1] == {"sid": "other_ok"}

            # HTTPS rotation and eviction continue working cleanly
            client.get("https://victim.example/https-rotate")
            client.get("https://victim.example/check")
            assert seen[-1][1]["__Host-sid"] == "host_rotated"
            assert seen[-1][1]["sid"] == "secure_rotated"

            client.get("https://victim.example/https-logout")
            client.get("https://victim.example/check")
            assert seen[-1][1] == {"plain": "v3"}

            # Direct Cookies.delete() / Cookies.clear() still delete Secure cookies
            client.get("https://victim.example/set")
            client.cookies.delete("__Host-sid", domain="victim.example", path="/")
            assert client.cookies.get("__Host-sid", domain="victim.example") is None
            client.cookies.clear()
            assert len(client.cookies) == 0

    async def _run_async() -> None:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), trust_env=False
        ) as client:
            await client.get("https://victim.example/set")

            await client.get("http://victim.example/http-evict-max-age")
            await client.get("http://victim.example/http-evict-expires")
            await client.get("https://victim.example/check")
            assert seen[-1][1] == {
                "__Host-sid": "host_secret",
                "__Secure-sid": "secure_secret",
                "sid": "secure_val",
                "dom_sid": "dom_secure",
            }

            await client.get("http://victim.example/http-overwrite")
            await client.get("http://victim.example/http-overwrite-plain")
            await client.get("http://other.example/http-set")

            await client.get("https://victim.example/check")
            assert seen[-1][1] == {
                "__Host-sid": "host_secret",
                "__Secure-sid": "secure_secret",
                "sid": "secure_val",
                "dom_sid": "dom_secure",
                "plain": "v3",
            }

            await client.get("https://victim.example/app/admin")
            assert seen[-1][1]["sub_sid"] == "app_secure"

            await client.get("http://victim.example/public")
            assert seen[-1][1]["sub_sid"] == "ok_public"

            await client.get("http://victim.example/app2")
            assert seen[-1][1]["sub_sid"] == "ok_app2"

            await client.get("http://other.example/check")
            assert seen[-1][1] == {"sid": "other_ok"}

            await client.get("https://victim.example/https-rotate")
            await client.get("https://victim.example/check")
            assert seen[-1][1]["__Host-sid"] == "host_rotated"
            assert seen[-1][1]["sid"] == "secure_rotated"

            await client.get("https://victim.example/https-logout")
            await client.get("https://victim.example/check")
            assert seen[-1][1] == {"plain": "v3"}

            await client.get("https://victim.example/set")
            client.cookies.delete("__Host-sid", domain="victim.example", path="/")
            assert client.cookies.get("__Host-sid", domain="victim.example") is None
            client.cookies.clear()
            assert len(client.cookies) == 0

    _run_sync()
    seen.clear()
    await _run_async()


@pytest.mark.anyio
async def test_pr35a_c1_2_parent_path_subdomain_isolation_and_expired_secure() -> None:
    seen: list[tuple[str, dict[str, str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(
            (str(request.url), _parse_cookie_header(request.headers.get("cookie")))
        )
        host = request.url.host
        path = request.url.path

        if host == "victim.example" and path == "/set":
            return httpx.Response(
                200,
                headers=[
                    ("Set-Cookie", "sub_sid=app_secure; Secure; Path=/app"),
                    ("Set-Cookie", "host_only_sec=parent_only; Secure; Path=/"),
                    (
                        "Set-Cookie",
                        "dom_sec=parent_dom; Domain=victim.example; Secure; Path=/",
                    ),
                ],
            )
        if host == "victim.example" and path == "/http-parent-shadow":
            # Plain HTTP attempting to plant Path=/ shadowing Path=/app Secure cookie
            return httpx.Response(
                200,
                headers={"Set-Cookie": "sub_sid=evil_parent; Path=/"},
            )
        if host == "sub.victim.example" and path == "/http-sub":
            # Host-only parent Secure does NOT block unrelated host-only subdomain HTTP;
            # domain-scoped parent Secure DOES block subdomain HTTP;
            # domain-scoped HTTP from subdomain cannot shadow parent host-only Secure.
            return httpx.Response(
                200,
                headers=[
                    ("Set-Cookie", "host_only_sec=sub_http_ok; Path=/"),
                    ("Set-Cookie", "dom_sec=evil_sub_shadow; Path=/"),
                    (
                        "Set-Cookie",
                        "host_only_sec=evil_dom_shadow; Domain=victim.example; Path=/",
                    ),
                ],
            )
        if host == "sub.victim.example" and path == "/set-sub-secure":
            return httpx.Response(
                200,
                headers={"Set-Cookie": "leaf_sec=leaf_secret; Secure; Path=/"},
            )
        if host == "sub.victim.example" and path == "/http-dom-over-leaf":
            return httpx.Response(
                200,
                headers={
                    "Set-Cookie": "leaf_sec=evil_dom; Domain=victim.example; Path=/"
                },
            )
        if host == "victim.example" and path == "/http-after-expire":
            return httpx.Response(
                200,
                headers={"Set-Cookie": "exp_sid=http_recovered; Path=/"},
            )
        return httpx.Response(200, text="ok")

    def _run_sync() -> None:
        with httpx.Client(
            transport=httpx.MockTransport(handler), trust_env=False
        ) as client:
            client.get("https://victim.example/set")

            # Catch #2: plain HTTP Path=/ cannot shadow Secure cookie at Path=/app
            client.get("http://victim.example/http-parent-shadow")
            client.get("https://victim.example/app")
            assert seen[-1][1]["sub_sid"] == "app_secure"
            client.get("http://victim.example/check")
            assert "sub_sid" not in seen[-1][1]

            # Catch #3: host-only vs domain-scoped overlap across parent & subdomain
            client.get("http://sub.victim.example/http-sub")
            client.get("http://sub.victim.example/check")
            assert seen[-1][1] == {"host_only_sec": "sub_http_ok"}
            client.get("https://sub.victim.example/check")
            assert seen[-1][1] == {
                "host_only_sec": "sub_http_ok",
                "dom_sec": "parent_dom",
            }
            client.get("https://victim.example/check")
            assert seen[-1][1]["host_only_sec"] == "parent_only"
            assert seen[-1][1]["dom_sec"] == "parent_dom"

            # Subdomain host-only Secure blocks Domain=victim.example HTTP shadowing
            client.get("https://sub.victim.example/set-sub-secure")
            client.get("http://sub.victim.example/http-dom-over-leaf")
            client.get("https://sub.victim.example/check")
            assert seen[-1][1]["leaf_sec"] == "leaf_secret"
            client.get("http://victim.example/check")
            assert "leaf_sec" not in seen[-1][1]

            # Catch #4: expired Secure cookie does not permanently block plain HTTP
            client.cookies.set(
                "exp_sid",
                "old_secret",
                domain="victim.example",
                path="/",
            )
            for cookie in client.cookies.jar:
                if cookie.name == "exp_sid":
                    cookie.secure = True
                    cookie.expires = 1
            client.get("http://victim.example/http-after-expire")
            client.get("http://victim.example/check")
            assert seen[-1][1]["exp_sid"] == "http_recovered"

    async def _run_async() -> None:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), trust_env=False
        ) as client:
            await client.get("https://victim.example/set")

            await client.get("http://victim.example/http-parent-shadow")
            await client.get("https://victim.example/app")
            assert seen[-1][1]["sub_sid"] == "app_secure"
            await client.get("http://victim.example/check")
            assert "sub_sid" not in seen[-1][1]

            await client.get("http://sub.victim.example/http-sub")
            await client.get("http://sub.victim.example/check")
            assert seen[-1][1] == {"host_only_sec": "sub_http_ok"}
            await client.get("https://sub.victim.example/check")
            assert seen[-1][1] == {
                "host_only_sec": "sub_http_ok",
                "dom_sec": "parent_dom",
            }
            await client.get("https://victim.example/check")
            assert seen[-1][1]["host_only_sec"] == "parent_only"
            assert seen[-1][1]["dom_sec"] == "parent_dom"

            await client.get("https://sub.victim.example/set-sub-secure")
            await client.get("http://sub.victim.example/http-dom-over-leaf")
            await client.get("https://sub.victim.example/check")
            assert seen[-1][1]["leaf_sec"] == "leaf_secret"
            await client.get("http://victim.example/check")
            assert "leaf_sec" not in seen[-1][1]

            client.cookies.set(
                "exp_sid",
                "old_secret",
                domain="victim.example",
                path="/",
            )
            for cookie in client.cookies.jar:
                if cookie.name == "exp_sid":
                    cookie.secure = True
                    cookie.expires = 1
            await client.get("http://victim.example/http-after-expire")
            await client.get("http://victim.example/check")
            assert seen[-1][1]["exp_sid"] == "http_recovered"

    _run_sync()
    seen.clear()
    await _run_async()
