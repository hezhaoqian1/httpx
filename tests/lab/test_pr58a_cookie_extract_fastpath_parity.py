from __future__ import annotations

import concurrent.futures
import time
import typing
from http.cookiejar import Cookie, CookieJar, DefaultCookiePolicy

import pytest

import httpx
from httpx._models import (
    _StrictCookieJar,
    _StrictCookiePolicy,
)


def _snapshot_jar(
    cookies: httpx.Cookies,
) -> list[tuple[typing.Any, ...]]:
    items: list[tuple[typing.Any, ...]] = []
    for c in cookies.jar:
        rest: dict[str, str | None] = c.__dict__["_rest"]
        items.append(
            (
                c.version,
                c.name,
                c.value,
                c.port,
                c.port_specified,
                c.domain,
                c.domain_specified,
                c.domain_initial_dot,
                c.path,
                c.path_specified,
                c.secure,
                c.expires,
                c.discard,
                c.comment,
                c.comment_url,
                tuple(sorted(rest.items())),
            )
        )
    items.sort()
    return items


class _ForcedStdlibCookies(httpx.Cookies):
    class _CookieCompatResponse(httpx.Cookies._CookieCompatResponse):
        pass


def _extract_reference(cookies: httpx.Cookies, response: httpx.Response) -> None:
    _ForcedStdlibCookies(cookies.jar).extract_cookies(response)


def _seed_cookies(cookies: httpx.Cookies) -> None:
    for url, hdr in (
        ("https://api.example.com/v1/items", "sid=oldsec; Path=/; Secure"),
        ("https://api.example.com/v1/items", "plain=oldplain; Path=/"),
        ("https://api.example.com/v1/items", "__Host-h=oldhost; Path=/; Secure"),
        ("https://api.example.com/v1/items", "__Secure-s=oldsec2; Path=/; Secure"),
        ("https://localhost/a/b", "sid=locsec; Path=/; Secure"),
        (
            "https://api.example.com/v1/items",
            "dom=olddom; Domain=example.com; Path=/; Secure",
        ),
    ):
        resp = httpx.Response(
            200,
            headers=[("Set-Cookie", hdr)],
            request=httpx.Request("GET", url),
        )
        _extract_reference(cookies, resp)


def test_pr58a_fastpath_bypasses_stdlib_make_cookies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cookies = httpx.Cookies()
    req = httpx.Request("GET", "https://api.example.com/v1/items")
    resp = httpx.Response(
        200,
        headers=[
            ("Set-Cookie", "sid=abc123; Path=/; Max-Age=3600; HttpOnly; Secure"),
            (
                "Set-Cookie",
                "pref=dark; Domain=example.com; Path=/; "
                "Expires=Wed, 21 Oct 2035 07:28:00 GMT",
            ),
        ],
        request=req,
    )

    # Spy on _CookieCompatResponse creation (only used on fallback) and
    # _FastCookieCompatResponse usage by checking jar._next_expiry and exact cookies.
    called = False

    class _SpyCompat(httpx.Cookies._CookieCompatRequest):
        def __init__(self, request: httpx.Request) -> None:
            nonlocal called
            called = True
            super().__init__(request)

    monkeypatch.setattr(httpx.Cookies, "_CookieCompatRequest", _SpyCompat)
    # Patching class _CookieCompatRequest itself triggers fallback guard!
    cookies.extract_cookies(resp)
    assert called is True

    # Patching class _CookieCompatResponse also falls back to _CookieCompatResponse
    monkeypatch.undo()
    resp_called = False

    class _SpyCompatResp(httpx.Cookies._CookieCompatResponse):
        def __init__(self, response: httpx.Response) -> None:
            nonlocal resp_called
            resp_called = True
            super().__init__(response)

    monkeypatch.setattr(httpx.Cookies, "_CookieCompatResponse", _SpyCompatResp)
    httpx.Cookies().extract_cookies(resp)
    assert resp_called is True

    # Reset and verify fast path returns True directly without fallback.
    monkeypatch.undo()
    cookies2 = httpx.Cookies()
    jar = cookies2.jar
    assert isinstance(jar, _StrictCookieJar)
    assert (
        cookies2._try_extract_strict_cookies(
            req,
            jar,
            [
                b"sid=abc123; Path=/; Max-Age=3600; HttpOnly; Secure",
                b"pref=dark; Domain=example.com; Path=/; "
                b"Expires=Wed, 21 Oct 2035 07:28:00 GMT",
            ],
        )
        is True
    )
    assert cookies2.get("sid", domain="api.example.com") == "abc123"
    assert cookies2.get("pref", domain=".example.com") == "dark"
    assert jar._next_expiry is not None


def test_pr58a_differential_parity_matrix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(time, "time", lambda: 1_700_000_000.0)
    urls = (
        "https://api.example.com/v1/items",
        "http://api.example.com/v1/items",
        "https://api.example.com",
        "https://localhost/a/b",
        "http://localhost",
        "https://intranet/x",
        "https://127.0.0.1:8443/a%2fb/c",
        "https://example.co.uk/a/b/",
        "https://a.example.com./x/y",
        "https://[::1]/a",
        "https://a.localhost/x",
        "https://foo.local/x",
    )
    header_cases: tuple[list[tuple[str, str]], ...] = (
        [("Set-Cookie", "sid=abc123; Path=/; HttpOnly; Secure; SameSite=Lax")],
        [("Set-Cookie", "sid=abc123; Path=/; Max-Age=3600; HttpOnly; Secure")],
        [("Set-Cookie", "sid=abc123; Path=/; Max-Age=0; Secure")],
        [("Set-Cookie", "sid=abc123; Path=/; Max-Age=-10")],
        [("Set-Cookie", "sid=abc123; Path=/; Max-Age=abc")],
        [("Set-Cookie", "sid=abc123; Path=/; Max-Age=10; Max-Age=20")],
        [("Set-Cookie", "sid=abc123; Path=/; Expires=Wed, 21 Oct 2035 07:28:00 GMT")],
        [("Set-Cookie", "sid=abc123; Path=/; Expires=Thu, 01 Jan 1970 00:00:00 GMT")],
        [("Set-Cookie", "sid=abc123; Path=/; Expires")],
        [
            (
                "Set-Cookie",
                "sid=abc123; Path=/; Expires=bad; "
                "Expires=Wed, 21 Oct 2035 07:28:00 GMT",
            )
        ],
        [
            (
                "Set-Cookie",
                "sid=abc123; Path=/; Expires=Wed, 21 Oct 2035 07:28:00 GMT; Max-Age=0",
            )
        ],
        [
            (
                "Set-Cookie",
                "sid=abc123; Path=/; Max-Age=0; Expires=Wed, 21 Oct 2035 07:28:00 GMT",
            )
        ],
        [
            (
                "Set-Cookie",
                "sid=abc123; Path=/; Expires=Thu, 01 Jan 1970 00:00:00 GMT; "
                "Max-Age=3600",
            )
        ],
        [
            (
                "Set-Cookie",
                "sid=abc123; Path=/; Max-Age=3600; "
                "Expires=Thu, 01 Jan 1970 00:00:00 GMT",
            )
        ],
        [("Set-Cookie", 'sid=abc123; Path=/; Expires="Wed, 21 Oct 2035 07:28:00 GMT"')],
        [("Set-Cookie", "sid=abc123; Domain=example.com; Path=/")],
        [("Set-Cookie", "sid=abc123; Domain=.example.com; Path=/")],
        [("Set-Cookie", "sid=abc123; Domain=EXAMPLE.COM; Path=/")],
        [("Set-Cookie", "sid=abc123; Domain=..example.com; Path=/")],
        [("Set-Cookie", "sid=abc123; Domain=.; Path=/")],
        [("Set-Cookie", "sid=abc123; Domain=; Path=/")],
        [("Set-Cookie", "sid=abc123; Domain; Path=/")],
        [("Set-Cookie", "sid=abc123; Domain=com; Path=/")],
        [("Set-Cookie", "sid=abc123; Domain=co.uk; Path=/")],
        [("Set-Cookie", "sid=abc123; Domain=localhost; Path=/")],
        [("Set-Cookie", "sid=abc123; Domain=.localhost; Path=/")],
        [("Set-Cookie", "sid=abc123; Domain=intranet; Path=/")],
        [("Set-Cookie", "sid=abc123; Domain=127.0.0.1; Path=/")],
        [("Set-Cookie", "sid=abc123; Domain=0.0.1; Path=/")],
        [("Set-Cookie", "sid=abc123; Domain=other.org; Path=/")],
        [("Set-Cookie", "sid=abc123; Domain=example.com; Domain=other.org; Path=/")],
        [("Set-Cookie", "sid=abc123; Domain=example.com; Domain; Path=/")],
        [("Set-Cookie", "sid=abc123; Path=/v1/a%2fb")],
        [("Set-Cookie", "sid=abc123; Path=/a b")],
        [("Set-Cookie", "sid=abc123; Path=rel")],
        [("Set-Cookie", "sid=abc123; Path=")],
        [("Set-Cookie", "sid=abc123; Path")],
        [("Set-Cookie", "sid=abc123; Path=/a; Path=rel")],
        [("Set-Cookie", "sid=abc123")],
        [("Set-Cookie", "sid=abc123; Secure=1")],
        [("Set-Cookie", "sid=abc123; Secure; Secure=0")],
        [("Set-Cookie", "sid=abc123; Discard; Discard; Max-Age=60")],
        [("Set-Cookie", "sid=abc123; Discard=1")],
        [
            (
                "Set-Cookie",
                "sid=abc123; SameSite=Lax; SameSite=Strict; _httpx_host=evil.com",
            )
        ],
        [("Set-Cookie", "__Secure-s=1; Secure; Path=/")],
        [("Set-Cookie", "__Secure-s=1; Path=/")],
        [("Set-Cookie", "__Secure-s=1; Secure; Path=/; Max-Age=0")],
        [("Set-Cookie", "__Secure-s=1; Path=/; Max-Age=0")],
        [("Set-Cookie", "__Host-h=1; Secure; Path=/")],
        [("Set-Cookie", "__Host-h=1; Secure; Path=/v1")],
        [("Set-Cookie", "__Host-h=1; Secure; Path=/; Domain=api.example.com")],
        [("Set-Cookie", "__Host-h=1; Secure; Path=/; Max-Age=0")],
        [("Set-Cookie", "__Host-h=1; Secure; Path=/v1; Max-Age=0")],
        [("Set-Cookie", "__Host-h=1; Path=/")],
        [("Set-Cookie", "dom=; Domain=example.com; Path=/; Max-Age=0; Secure")],
        [("Set-Cookie", "dom=; Domain=.example.com; Path=/; Max-Age=0; Secure")],
        [("Set-Cookie", "dom=; Domain=other.org; Path=/; Max-Age=0; Secure")],
        [("Set-Cookie", "plain=; Path=/; Max-Age=0")],
        [("Set-Cookie", "missing=; Path=/other; Max-Age=0")],
        [("Set-Cookie", "valueless; Path=/; HttpOnly")],
        [("Set-Cookie", "=noname; Path=/")],
        [("Set-Cookie", "a=1; ; ; Path=/")],
        [("Set-Cookie", "a=1; Version=1; Path=/")],
        [("Set-Cookie", "a=1; Port=80; Path=/")],
        [("Set-Cookie", "a=1; Comment=hi; Path=/")],
        [("Set-Cookie", "a=1; CommentURL=http://x; Path=/")],
        [
            ("Set-Cookie", "plain=1; Path=/"),
            ("Set-Cookie", "plain=2; Path=/; Max-Age=0"),
        ],
        [
            ("Set-Cookie", "plain=2; Path=/; Max-Age=0"),
            ("Set-Cookie", "plain=1; Path=/"),
        ],
        [
            ("Set-Cookie", "plain=1; Path=/"),
            ("Set-Cookie", "plain=2; Path=/"),
        ],
        [
            ("Set-Cookie", "plain=1; Path=/"),
            ("Set-Cookie", "plain=2; Path=/other"),
        ],
        [
            ("Set-Cookie", "p1=1"),
            ("Set-Cookie", "p2=2"),
        ],
        [
            ("Set-Cookie", "a=1; Path=/"),
            ("Set-Cookie", "b=2; Version=1; Path=/"),
        ],
    )

    for seed_mode in (False, True):
        for url in urls:
            req = httpx.Request("GET", url)
            for hdrs in header_cases:
                resp = httpx.Response(200, headers=hdrs, request=req)
                c_fast = httpx.Cookies()
                c_ref = httpx.Cookies()
                if seed_mode:
                    _seed_cookies(c_fast)
                    _seed_cookies(c_ref)
                c_fast.extract_cookies(resp)
                _extract_reference(c_ref, resp)
                assert _snapshot_jar(c_fast) == _snapshot_jar(c_ref), (
                    seed_mode,
                    url,
                    hdrs,
                )


def test_pr58a_fallback_guards_and_edge_cases() -> None:
    req = httpx.Request("GET", "https://api.example.com/v1")

    # 1. Non-ASCII Set-Cookie falls back cleanly without mutating earlier cookies
    c_utf = httpx.Cookies()
    resp_utf = httpx.Response(
        200,
        headers=httpx.Headers(
            [
                (b"Set-Cookie", b"a=1; Path=/"),
                (b"Set-Cookie", "b=caf\xe9; Path=/".encode("latin-1")),
            ],
            encoding="latin-1",
        ),
        request=req,
    )
    c_utf.extract_cookies(resp_utf)
    assert c_utf.get("a") == "1"
    assert c_utf.get("b") == "caf\xe9"

    # 2. Custom policy / blocked domains / non-default policy flags fall back cleanly
    blocked_policy = _StrictCookiePolicy(blocked_domains=["api.example.com"])
    jar_blocked = _StrictCookieJar(policy=blocked_policy)
    c_blocked = httpx.Cookies(jar_blocked)
    resp_ok = httpx.Response(
        200,
        headers=[("Set-Cookie", "a=1; Path=/")],
        request=req,
    )
    c_blocked.extract_cookies(resp_ok)
    assert len(c_blocked) == 0

    non_strict_policy = DefaultCookiePolicy()
    jar_plain_policy = _StrictCookieJar(policy=non_strict_policy)
    c_plain_policy = httpx.Cookies(jar_plain_policy)
    c_plain_policy.extract_cookies(resp_ok)
    assert c_plain_policy.get("a") == "1"

    # 3. Instance-level jar method override falls back cleanly
    c_override = httpx.Cookies()
    seen: list[str] = []
    orig_set = c_override.jar.set_cookie

    def _recording_set(cookie: Cookie) -> None:
        seen.append(cookie.name)
        orig_set(cookie)

    c_override.jar.__dict__["set_cookie"] = _recording_set
    c_override.extract_cookies(resp_ok)
    assert seen == ["a"]

    # 4. Custom URL subclass & non-http scheme fall back cleanly
    class _SubURL(httpx.URL):
        pass

    req_sub = httpx.Request("GET", "https://api.example.com/v1")
    req_sub.url = _SubURL("https://api.example.com/v1")
    c_sub = httpx.Cookies()
    c_sub.extract_cookies(
        httpx.Response(200, headers=[("Set-Cookie", "a=1; Path=/")], request=req_sub)
    )
    assert c_sub.get("a") == "1"

    req_ftp = httpx.Request("GET", "ftp://api.example.com/v1")
    c_ftp = httpx.Cookies()
    c_ftp.extract_cookies(
        httpx.Response(200, headers=[("Set-Cookie", "a=1; Path=/")], request=req_ftp)
    )
    assert c_ftp.get("a") == "1"

    # 5. Plain CookieJar (not _StrictCookieJar) and Set-Cookie2 use fallback cleanly
    c_std = httpx.Cookies(CookieJar())
    c_std.extract_cookies(resp_ok)
    assert c_std.get("a") == "1"

    resp_sc2 = httpx.Response(
        200,
        headers=[("Set-Cookie2", "a=1; Version=1; Path=/")],
        request=req,
    )
    c_sc2 = httpx.Cookies()
    c_sc2.extract_cookies(resp_sc2)
    assert len(c_sc2) == 0

    # 6. Plain-HTTP _is_blocked_by_secure_cookie on non-empty jar with non-matching
    # domain and direct _StrictCookieJar.set_cookie path
    c_sec = httpx.Cookies()
    c_sec.extract_cookies(
        httpx.Response(
            200,
            headers=[("Set-Cookie", "tok=secret; Path=/; Secure")],
            request=httpx.Request("GET", "https://other.example.com/"),
        )
    )
    # Different domain does not block setting `tok` on api.example.com over HTTP
    c_sec.extract_cookies(
        httpx.Response(
            200,
            headers=[("Set-Cookie", "tok=plain; Path=/")],
            request=httpx.Request("GET", "http://api.example.com/"),
        )
    )
    assert c_sec.get("tok", domain="api.example.com") == "plain"
    assert c_sec.get("tok", domain="other.example.com") == "secret"

    # Non-existent domain clear is a no-op
    c_empty = httpx.Cookies()
    c_empty.extract_cookies(
        httpx.Response(
            200,
            headers=[("Set-Cookie", "nope=; Path=/; Max-Age=0")],
            request=httpx.Request("GET", "https://api.example.com/"),
        )
    )
    assert len(c_empty) == 0

    # Earlier Max-Age updates _next_expiry; later Max-Age does not regress it
    c_exp = httpx.Cookies()
    jar_exp = c_exp.jar
    assert isinstance(jar_exp, _StrictCookieJar)
    c_exp.extract_cookies(
        httpx.Response(
            200,
            headers=[
                ("Set-Cookie", "long=1; Path=/; Max-Age=7200"),
                ("Set-Cookie", "short=1; Path=/; Max-Age=60"),
                ("Set-Cookie", "longer=1; Path=/; Max-Age=9999"),
            ],
            request=req,
        )
    )
    assert jar_exp._next_expiry is not None
    assert jar_exp._next_expiry <= time.time() + 65


@pytest.mark.anyio
async def test_pr58a_sync_async_client_parity_and_security() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/login":
            return httpx.Response(
                200,
                headers=[
                    (
                        "Set-Cookie",
                        "sid=sec123; Path=/; HttpOnly; Secure; Max-Age=3600",
                    ),
                    ("Set-Cookie", "__Host-csrf=tok; Path=/; Secure"),
                    ("Set-Cookie", "dom=ok; Domain=example.com; Path=/"),
                ],
                content=b"logged-in",
            )
        if request.url.path == "/attack":
            return httpx.Response(
                200,
                headers=[
                    ("Set-Cookie", "sid=evil; Path=/"),
                    ("Set-Cookie", "sid=; Path=/; Max-Age=0"),
                    ("Set-Cookie", "__Host-csrf=; Path=/; Max-Age=0"),
                ],
                content=b"attacked",
            )
        if request.url.path == "/logout":
            return httpx.Response(
                200,
                headers=[
                    ("Set-Cookie", "sid=; Path=/; Max-Age=0; Secure"),
                    ("Set-Cookie", "__Host-csrf=; Path=/; Max-Age=0; Secure"),
                ],
                content=b"logged-out",
            )
        return httpx.Response(200, text=request.headers.get("cookie", ""))

    with httpx.Client(transport=httpx.MockTransport(handler)) as sync_client:
        sync_client.get("https://api.example.com/login")
        sync_client.get("http://api.example.com/attack")
        sync_after_attack = sync_client.get("https://api.example.com/echo").text
        sync_client.get("https://api.example.com/logout")
        sync_after_logout = sync_client.get("https://api.example.com/echo").text

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler)
    ) as async_client:
        await async_client.get("https://api.example.com/login")
        await async_client.get("http://api.example.com/attack")
        async_after_attack = (
            await async_client.get("https://api.example.com/echo")
        ).text
        await async_client.get("https://api.example.com/logout")
        async_after_logout = (
            await async_client.get("https://api.example.com/echo")
        ).text

    assert sync_after_attack == async_after_attack
    assert "sid=sec123" in sync_after_attack
    assert "__Host-csrf=tok" in sync_after_attack
    assert "dom=ok" in sync_after_attack
    assert sync_after_logout == async_after_logout
    assert "sid=" not in sync_after_logout
    assert "__Host-csrf=" not in sync_after_logout
    assert "dom=ok" in sync_after_logout


def test_pr58a_multithreaded_extract_and_header_stress() -> None:
    cookies = httpx.Cookies()
    req_https = httpx.Request("GET", "https://api.example.com/v1/items")

    def worker(tid: int) -> None:
        for i in range(60):
            resp = httpx.Response(
                200,
                headers=[
                    ("Set-Cookie", f"k{tid}={i}; Path=/; Max-Age=3600; Secure"),
                    (
                        "Set-Cookie",
                        f"tmp{tid}=x; Path=/; Max-Age={0 if i % 2 else 60}; Secure",
                    ),
                ],
                request=req_https,
            )
            cookies.extract_cookies(resp)
            probe = httpx.Request("GET", "https://api.example.com/v1/items")
            cookies.set_cookie_header(probe)
            assert f"k{tid}={i}" in probe.headers.get("cookie", "")

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        futs = [pool.submit(worker, tid) for tid in range(8)]
        for fut in futs:
            fut.result()
