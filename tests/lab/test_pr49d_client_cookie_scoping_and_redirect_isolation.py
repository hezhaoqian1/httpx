from __future__ import annotations

import typing
from http.cookiejar import Cookie, CookieJar, DefaultCookiePolicy

import pytest

import httpx


def _make_raw_cookie(
    name: str, value: str, *, domain: str = "", secure: bool = False
) -> Cookie:
    return Cookie(
        version=0,
        name=name,
        value=value,
        port=None,
        port_specified=False,
        domain=domain,
        domain_specified=bool(domain),
        domain_initial_dot=domain.startswith("."),
        path="/",
        path_specified=True,
        secure=secure,
        expires=None,
        discard=True,
        comment=None,
        comment_url=None,
        rest={"HttpOnly": ""},
        rfc2109=False,
    )


@pytest.mark.anyio
async def test_pr49d_base_url_scopes_initial_and_setter_cookies_parity() -> None:
    def _make_handler(
        seen: list[tuple[str, str | None]],
    ) -> typing.Callable[[httpx.Request], httpx.Response]:
        def _handler(request: httpx.Request) -> httpx.Response:
            seen.append((str(request.url), request.headers.get("cookie")))
            if request.url.path == "/redir-evil":
                return httpx.Response(
                    302, headers={"Location": "https://evil.example/steal"}
                )
            if request.url.path == "/redir-downgrade":
                return httpx.Response(
                    302, headers={"Location": "http://origin.example/plain"}
                )
            if request.url.path == "/redir-upgrade":
                return httpx.Response(
                    302, headers={"Location": "https://origin.example/upgraded"}
                )
            return httpx.Response(200, text="ok")

        return _handler

    # 1. Dict, list, Cookies, and CookieJar inputs on HTTPS base_url (Sync & Async)
    source_cookies = httpx.Cookies()
    source_cookies.set("sid", "SECRET")
    source_cookies.set("partner", "OK", domain="partner.example")

    source_jar = CookieJar()
    source_jar.set_cookie(_make_raw_cookie("sid", "SECRET", domain=""))
    source_jar.set_cookie(_make_raw_cookie("partner", "OK", domain="partner.example"))

    inputs: list[httpx._types.CookieTypes] = [
        {"sid": "SECRET"},
        [("sid", "SECRET")],
        source_cookies,
        source_jar,
    ]

    for cookie_input in inputs:
        sync_seen: list[tuple[str, str | None]] = []
        with httpx.Client(
            base_url="https://origin.example",
            cookies=cookie_input,
            transport=httpx.MockTransport(_make_handler(sync_seen)),
            follow_redirects=True,
            trust_env=False,
        ) as sc:
            assert sc.cookies["sid"] == "SECRET"
            assert sc.get("/me").status_code == 200
            assert sc.get("https://evil.example/direct").status_code == 200
            assert sc.get("https://sub.origin.example/sub").status_code == 200
            assert sc.get("http://origin.example/http").status_code == 200
            assert sc.get("/redir-evil").status_code == 200
            assert sc.get("/redir-downgrade").status_code == 200

        async_seen: list[tuple[str, str | None]] = []

        async def _async_handler(
            request: httpx.Request,
            out: list[tuple[str, str | None]] = async_seen,
        ) -> httpx.Response:
            return _make_handler(out)(request)

        async with httpx.AsyncClient(
            base_url="https://origin.example",
            cookies=cookie_input,
            transport=httpx.MockTransport(_async_handler),
            follow_redirects=True,
            trust_env=False,
        ) as ac:
            assert ac.cookies["sid"] == "SECRET"
            assert (await ac.get("/me")).status_code == 200
            assert (await ac.get("https://evil.example/direct")).status_code == 200
            assert (await ac.get("https://sub.origin.example/sub")).status_code == 200
            assert (await ac.get("http://origin.example/http")).status_code == 200
            assert (await ac.get("/redir-evil")).status_code == 200
            assert (await ac.get("/redir-downgrade")).status_code == 200

        assert sync_seen == async_seen
        by_url = dict(sync_seen)
        assert by_url["https://origin.example/me"] == "sid=SECRET"
        assert by_url["https://evil.example/direct"] is None
        assert by_url["https://sub.origin.example/sub"] is None
        assert by_url["http://origin.example/http"] is None
        assert by_url["https://evil.example/steal"] is None
        assert by_url["http://origin.example/plain"] is None

    # Original caller Cookies / CookieJar must remain unmutated (still domainless)
    assert any(c.name == "sid" and c.domain == "" for c in source_cookies.jar)
    assert any(c.name == "sid" and c.domain == "" for c in source_jar)

    # 2. client.cookies setter also scopes when base_url has a host
    setter_seen_s: list[tuple[str, str | None]] = []
    with httpx.Client(
        base_url="https://origin.example",
        transport=httpx.MockTransport(_make_handler(setter_seen_s)),
        trust_env=False,
    ) as sc:
        sc.cookies = {"token": "SETTER_SECRET"}
        sc.get("/ok")
        sc.get("https://evil.example/no")
        sc.get("http://origin.example/no")
    assert dict(setter_seen_s) == {
        "https://origin.example/ok": "token=SETTER_SECRET",
        "https://evil.example/no": None,
        "http://origin.example/no": None,
    }

    setter_seen_a: list[tuple[str, str | None]] = []

    async def _setter_async_handler(request: httpx.Request) -> httpx.Response:
        return _make_handler(setter_seen_a)(request)

    async with httpx.AsyncClient(
        base_url="https://origin.example",
        transport=httpx.MockTransport(_setter_async_handler),
        trust_env=False,
    ) as ac:
        ac.cookies = {"token": "SETTER_SECRET"}
        await ac.get("/ok")
        await ac.get("https://evil.example/no")
        await ac.get("http://origin.example/no")
    assert setter_seen_a == setter_seen_s

    # 3. HTTP base_url permits same-host HTTP->HTTPS upgrade, blocks cross-origin
    http_seen: list[tuple[str, str | None]] = []
    with httpx.Client(
        base_url="http://origin.example",
        cookies={"sid": "HTTP_SID"},
        transport=httpx.MockTransport(_make_handler(http_seen)),
        follow_redirects=True,
        trust_env=False,
    ) as sc:
        sc.get("/redir-upgrade")
        sc.get("/redir-evil")
    http_map = dict(http_seen)
    assert http_map["https://origin.example/upgraded"] == "sid=HTTP_SID"
    assert http_map["https://evil.example/steal"] is None

    # 4. Already-scoped Cookies input on base_url keeps defensive copy semantics,
    #    and DefaultCookiePolicy(blocked_domains=...) + policy=None are preserved!
    already_scoped = httpx.Cookies()
    already_scoped.set("only_origin", "1", domain="origin.example")
    with httpx.Client(
        base_url="https://origin.example",
        cookies=already_scoped,
        transport=httpx.MockTransport(_make_handler([])),
        trust_env=False,
    ) as sc:
        sc.cookies.set("extra", "2", domain="origin.example")
        assert "extra" not in already_scoped

    blocked_jar = CookieJar(
        policy=DefaultCookiePolicy(blocked_domains=["evil.example"])
    )
    blocked_jar.set_cookie(_make_raw_cookie("wild", "SECRET", domain=""))
    blocked_jar.set_cookie(
        _make_raw_cookie("blocked", "NO_SEND", domain="evil.example")
    )

    blocked_base_s: list[tuple[str, str | None]] = []
    with httpx.Client(
        base_url="https://origin.example",
        cookies=blocked_jar,
        transport=httpx.MockTransport(_make_handler(blocked_base_s)),
        follow_redirects=True,
        trust_env=False,
    ) as sc:
        sc.get("/me")
        sc.get("https://evil.example/direct")
        sc.get("/redir-evil")

    blocked_base_a: list[tuple[str, str | None]] = []

    async def _blocked_base_async(r: httpx.Request) -> httpx.Response:
        return _make_handler(blocked_base_a)(r)

    async with httpx.AsyncClient(
        base_url="https://origin.example",
        cookies=blocked_jar,
        transport=httpx.MockTransport(_blocked_base_async),
        follow_redirects=True,
        trust_env=False,
    ) as ac:
        await ac.get("/me")
        await ac.get("https://evil.example/direct")
        await ac.get("/redir-evil")

    assert blocked_base_a == blocked_base_s
    blocked_base_map = dict(blocked_base_s)
    assert blocked_base_map["https://origin.example/me"] == "wild=SECRET"
    assert blocked_base_map["https://evil.example/direct"] is None
    assert blocked_base_map["https://evil.example/steal"] is None

    none_policy_jar = CookieJar()
    none_policy_jar.set_cookie(_make_raw_cookie("wild", "SECRET", domain=""))
    none_policy_jar.set_policy(typing.cast(typing.Any, None))
    none_seen: list[tuple[str, str | None]] = []
    with httpx.Client(
        base_url="https://origin.example",
        cookies=none_policy_jar,
        transport=httpx.MockTransport(_make_handler(none_seen)),
        trust_env=False,
    ) as sc:
        sc.get("/me")
        sc.get("https://evil.example/direct")
    assert dict(none_seen) == {
        "https://origin.example/me": "wild=SECRET",
        "https://evil.example/direct": None,
    }


@pytest.mark.anyio
async def test_pr49d_domainless_cookies_filtered_on_cross_origin_redirects() -> None:
    def _route(
        request: httpx.Request, seen: list[tuple[str, str | None]]
    ) -> httpx.Response:
        seen.append((str(request.url), request.headers.get("cookie")))
        url_str = str(request.url)
        if url_str == "https://origin.example/same":
            return httpx.Response(302, headers={"Location": "/same-landed"})
        if url_str == "http://origin.example/upgrade":
            return httpx.Response(
                302, headers={"Location": "https://origin.example/upgraded"}
            )
        if url_str == "https://origin.example/cross-2hop":
            return httpx.Response(
                302, headers={"Location": "https://evil.example/hop1"}
            )
        if url_str == "https://evil.example/hop1":
            # Same-origin self-redirect on evil.example MUST NOT re-attach wild cookie!
            return httpx.Response(302, headers={"Location": "/hop2"})
        if url_str == "https://evil.example/hop2":
            # Bounce back to origin MUST also keep wild cookie suppressed!
            return httpx.Response(
                302, headers={"Location": "https://origin.example/bounced"}
            )
        if url_str == "https://origin.example/downgrade-2hop":
            return httpx.Response(
                302, headers={"Location": "http://origin.example/down1"}
            )
        if url_str == "http://origin.example/down1":
            return httpx.Response(302, headers={"Location": "/down2"})
        if url_str == "http://127.0.0.1:8001/cross-port":
            return httpx.Response(
                302, headers={"Location": "http://127.0.0.1:8002/other-port"}
            )
        return httpx.Response(200, text="ok")

    # 1. Pure domainless Client(cookies=...) (no base_url)
    sync_seen: list[tuple[str, str | None]] = []
    with httpx.Client(
        cookies={"wild": "SECRET"},
        transport=httpx.MockTransport(lambda r: _route(r, sync_seen)),
        follow_redirects=True,
        trust_env=False,
    ) as sc:
        assert sc.get("https://origin.example/same").status_code == 200
        assert sc.get("http://origin.example/upgrade").status_code == 200
        assert sc.get("https://origin.example/cross-2hop").status_code == 200
        assert sc.get("https://origin.example/downgrade-2hop").status_code == 200
        assert sc.get("http://127.0.0.1:8001/cross-port").status_code == 200
        # Fresh direct request after redirects still has client.cookies unmutated
        assert sc.get("https://origin.example/fresh").status_code == 200

    async_seen: list[tuple[str, str | None]] = []

    async def _async_route(r: httpx.Request) -> httpx.Response:
        return _route(r, async_seen)

    async with httpx.AsyncClient(
        cookies={"wild": "SECRET"},
        transport=httpx.MockTransport(_async_route),
        follow_redirects=True,
        trust_env=False,
    ) as ac:
        assert (await ac.get("https://origin.example/same")).status_code == 200
        assert (await ac.get("http://origin.example/upgrade")).status_code == 200
        assert (await ac.get("https://origin.example/cross-2hop")).status_code == 200
        assert (
            await ac.get("https://origin.example/downgrade-2hop")
        ).status_code == 200
        assert (await ac.get("http://127.0.0.1:8001/cross-port")).status_code == 200
        assert (await ac.get("https://origin.example/fresh")).status_code == 200

    assert sync_seen == async_seen
    by_url = dict(sync_seen)
    assert by_url["https://origin.example/same-landed"] == "wild=SECRET"
    assert by_url["https://origin.example/upgraded"] == "wild=SECRET"
    assert by_url["https://evil.example/hop1"] is None
    assert by_url["https://evil.example/hop2"] is None
    assert by_url["https://origin.example/bounced"] is None
    assert by_url["http://origin.example/down1"] is None
    assert by_url["http://origin.example/down2"] is None
    assert by_url["http://127.0.0.1:8002/other-port"] is None
    assert by_url["https://origin.example/fresh"] == "wild=SECRET"

    # 2. Manual follow_redirects=False preserves sticky suppression across next_request
    manual_seen_s: list[tuple[str, str | None]] = []
    with httpx.Client(
        cookies={"wild": "SECRET"},
        transport=httpx.MockTransport(lambda r: _route(r, manual_seen_s)),
        follow_redirects=False,
        trust_env=False,
    ) as sc:
        r0 = sc.get("https://origin.example/cross-2hop")
        assert r0.next_request is not None
        r1 = sc.send(r0.next_request)
        assert r1.next_request is not None
        r2 = sc.send(r1.next_request)
        assert r2.next_request is not None
        r3 = sc.send(r2.next_request)
        assert r3.status_code == 200
    manual_map = dict(manual_seen_s)
    assert manual_map["https://evil.example/hop1"] is None
    assert manual_map["https://evil.example/hop2"] is None
    assert manual_map["https://origin.example/bounced"] is None

    # 3. Mixed cookies (domainless + domain-scoped) preserve target-scoped cookies
    #    across httpx.Cookies, stdlib CookieJar(DefaultCookiePolicy), & custom policy.
    class _CustomPolicy(DefaultCookiePolicy):
        pass

    jar_strict = httpx.Cookies()
    jar_strict.set("wild", "SECRET")
    jar_strict.set("scoped", "ALLOWED", domain="evil.example")

    jar_default = CookieJar()
    jar_default.set_cookie(_make_raw_cookie("wild", "SECRET", domain=""))
    jar_default.set_cookie(_make_raw_cookie("scoped", "ALLOWED", domain="evil.example"))

    jar_custom = CookieJar(policy=_CustomPolicy())
    jar_custom.set_cookie(_make_raw_cookie("wild", "SECRET", domain=""))
    jar_custom.set_cookie(_make_raw_cookie("scoped", "ALLOWED", domain="evil.example"))

    jar_only_scoped = httpx.Cookies()
    jar_only_scoped.set("scoped", "ALLOWED", domain="evil.example")

    for mixed_jar in (jar_strict, jar_default, jar_custom, jar_only_scoped):
        seen_mixed_s: list[tuple[str, str | None]] = []
        with httpx.Client(
            cookies=mixed_jar,
            transport=httpx.MockTransport(lambda r, out=seen_mixed_s: _route(r, out)),
            follow_redirects=True,
            trust_env=False,
        ) as sc:
            assert sc.get("https://origin.example/cross-2hop").status_code == 200
        seen_map_s = dict(seen_mixed_s)
        assert seen_map_s["https://evil.example/hop1"] == "scoped=ALLOWED"
        assert seen_map_s["https://evil.example/hop2"] == "scoped=ALLOWED"
        assert seen_map_s["https://origin.example/bounced"] is None

        seen_mixed_a: list[tuple[str, str | None]] = []

        async def _mixed_async(
            r: httpx.Request, out: list[tuple[str, str | None]] = seen_mixed_a
        ) -> httpx.Response:
            return _route(r, out)

        async with httpx.AsyncClient(
            cookies=mixed_jar,
            transport=httpx.MockTransport(_mixed_async),
            follow_redirects=True,
            trust_env=False,
        ) as ac:
            assert (
                await ac.get("https://origin.example/cross-2hop")
            ).status_code == 200
        assert seen_mixed_a == seen_mixed_s

    # 4. Configured DefaultCookiePolicy(blocked_domains=...) MUST stay enforced
    #    after cross-origin redirect filtering (Sync & Async).
    blocked_redir_jar = CookieJar(
        policy=DefaultCookiePolicy(blocked_domains=["evil.example"])
    )
    blocked_redir_jar.set_cookie(_make_raw_cookie("wild", "SECRET", domain=""))
    blocked_redir_jar.set_cookie(
        _make_raw_cookie("blocked", "NO_SEND", domain="evil.example")
    )

    seen_blocked_s: list[tuple[str, str | None]] = []
    with httpx.Client(
        cookies=blocked_redir_jar,
        transport=httpx.MockTransport(lambda r: _route(r, seen_blocked_s)),
        follow_redirects=True,
        trust_env=False,
    ) as sc:
        assert sc.get("https://origin.example/cross-2hop").status_code == 200

    seen_blocked_a: list[tuple[str, str | None]] = []

    async def _blocked_redir_async(r: httpx.Request) -> httpx.Response:
        return _route(r, seen_blocked_a)

    async with httpx.AsyncClient(
        cookies=blocked_redir_jar,
        transport=httpx.MockTransport(_blocked_redir_async),
        follow_redirects=True,
        trust_env=False,
    ) as ac:
        assert (await ac.get("https://origin.example/cross-2hop")).status_code == 200

    assert seen_blocked_a == seen_blocked_s
    blocked_map = dict(seen_blocked_s)
    assert blocked_map["https://evil.example/hop1"] is None
    assert blocked_map["https://evil.example/hop2"] is None
    assert blocked_map["https://origin.example/bounced"] is None
