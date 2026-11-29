from __future__ import annotations

import typing
from http.cookiejar import Cookie, CookieJar, DefaultCookiePolicy

import pytest

import httpx
from httpx._models import _scope_cookies_for_url


def _make_domainless_cookie(
    name: str,
    value: str,
    *,
    path: str = "/",
    secure: bool = False,
) -> Cookie:
    return Cookie(
        version=0,
        name=name,
        value=value,
        port=None,
        port_specified=False,
        domain="",
        domain_specified=False,
        domain_initial_dot=False,
        path=path,
        path_specified=True,
        secure=secure,
        expires=None,
        discard=True,
        comment=None,
        comment_url=None,
        rest={"HttpOnly": ""},
        rfc2109=False,
    )


def _patch_api_transport(
    monkeypatch: pytest.MonkeyPatch,
    handler: typing.Callable[[httpx.Request], httpx.Response],
) -> None:
    real_client = httpx.Client

    def _client_factory(*args: typing.Any, **kwargs: typing.Any) -> httpx.Client:
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(httpx._api, "Client", _client_factory)


@pytest.mark.parametrize("use_cookiejar", [False, True])
def test_pr38a_api_request_and_stream_do_not_leak_cookies_cross_origin_or_downgrade(
    monkeypatch: pytest.MonkeyPatch, use_cookiejar: bool
) -> None:
    seen: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url), request.headers.get("cookie")))
        if request.url.path == "/to-other-origin":
            return httpx.Response(302, headers={"location": "https://b.example/steal"})
        if request.url.path == "/to-http":
            return httpx.Response(
                302, headers={"location": "http://a.example/downgrade"}
            )
        if request.url.path == "/to-same-origin":
            return httpx.Response(302, headers={"location": "https://a.example/next"})
        return httpx.Response(200, text="ok")

    _patch_api_transport(monkeypatch, handler)

    if use_cookiejar:
        jar_in = CookieJar()
        jar_in.set_cookie(_make_domainless_cookie("sid", "SECRET"))
        cookies: httpx.Cookies | CookieJar = jar_in
    else:
        cookies = httpx.Cookies({"sid": "SECRET"})

    # 1. Cross-origin redirect must NOT leak domainless cookie
    seen.clear()
    r1 = httpx.get(
        "https://a.example/to-other-origin",
        cookies=cookies,
        follow_redirects=True,
    )
    assert r1.status_code == 200
    assert seen == [
        ("https://a.example/to-other-origin", "sid=SECRET"),
        ("https://b.example/steal", None),
    ]

    # 2. HTTPS -> HTTP downgrade must NOT leak cookie (tested via httpx.stream too)
    seen.clear()
    with httpx.stream(
        "GET",
        "https://a.example/to-http",
        cookies=cookies,
        follow_redirects=True,
    ) as r2:
        assert r2.status_code == 200
    assert seen == [
        ("https://a.example/to-http", "sid=SECRET"),
        ("http://a.example/downgrade", None),
    ]

    # 3. Same-origin redirect STILL sends the cookie
    seen.clear()
    r3 = httpx.get(
        "https://a.example/to-same-origin",
        cookies=cookies,
        follow_redirects=True,
    )
    assert r3.status_code == 200
    assert seen == [
        ("https://a.example/to-same-origin", "sid=SECRET"),
        ("https://a.example/next", "sid=SECRET"),
    ]

    # Caller's Cookies / CookieJar must remain completely unmutated (still domain="")
    jar = cookies.jar if isinstance(cookies, httpx.Cookies) else cookies
    orig_cookies = list(jar)
    assert len(orig_cookies) == 1
    assert orig_cookies[0].domain == ""
    assert orig_cookies[0].secure is False


def test_pr38a_localhost_isolation_ipv6_mixed_domains_and_custom_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url), request.headers.get("cookie")))
        if request.url.path == "/to-local":
            return httpx.Response(
                302, headers={"location": "http://localhost.local/steal"}
            )
        if request.url.path == "/to-b":
            return httpx.Response(302, headers={"location": "https://b.example/target"})
        return httpx.Response(200, text="ok")

    _patch_api_transport(monkeypatch, handler)

    # 1. Single-label localhost CookieJar must NOT leak to localhost.local
    local_jar = CookieJar()
    local_jar.set_cookie(_make_domainless_cookie("tok", "LOCAL"))
    r_local = httpx.get(
        "http://localhost/to-local", cookies=local_jar, follow_redirects=True
    )
    assert r_local.status_code == 200
    assert seen == [
        ("http://localhost/to-local", "tok=LOCAL"),
        ("http://localhost.local/steal", None),
    ]

    # 2. Mixed jar: domainless cookie scoped to a.example, explicit b.example preserved
    mixed = httpx.Cookies()
    mixed.set("a_only", "1")
    mixed.set("b_explicit", "2", domain="b.example")
    seen.clear()
    r_mixed = httpx.get("https://a.example/to-b", cookies=mixed, follow_redirects=True)
    assert r_mixed.status_code == 200
    assert seen == [
        ("https://a.example/to-b", "a_only=1"),
        ("https://b.example/target", "b_explicit=2"),
    ]
    # Caller's mixed Cookies untouched
    assert {c.name: c.domain for c in mixed.jar} == {
        "a_only": "",
        "b_explicit": "b.example",
    }

    # 3. Pre-existing secure=True on a domainless cookie is NOT downgraded on http://
    sec_jar = CookieJar()
    sec_jar.set_cookie(_make_domainless_cookie("sec", "1", secure=True))
    scoped_http = _scope_cookies_for_url(sec_jar, "http://a.example/")
    assert isinstance(scoped_http, httpx.Cookies)
    assert list(scoped_http.jar)[0].secure is True
    assert list(scoped_http.jar)[0].domain == "a.example"

    # 4. IPv6 & IPv4-mapped IPv6 & hostless URL edge cases
    c_ipv6 = _scope_cookies_for_url(httpx.Cookies({"k": "v"}), "https://[::1]/")
    assert isinstance(c_ipv6, httpx.Cookies)
    assert list(c_ipv6.jar)[0].domain == "[::1].local"

    c_v4mapped = _scope_cookies_for_url(
        httpx.Cookies({"k": "v"}), "https://[::ffff:127.0.0.1]/"
    )
    assert isinstance(c_v4mapped, httpx.Cookies)
    assert list(c_v4mapped.jar)[0].domain == "[::ffff:127.0.0.1]"

    c_hostless = _scope_cookies_for_url(httpx.Cookies({"k": "v"}), "/relative")
    assert isinstance(c_hostless, httpx.Cookies)
    assert list(c_hostless.jar)[0].domain == ""

    # 5. Fast path when empty or all cookies already have explicit domains
    assert _scope_cookies_for_url(None, "https://a.example/") is None
    empty_cookies = httpx.Cookies()
    assert _scope_cookies_for_url(empty_cookies, "https://a.example/") is empty_cookies
    empty_jar = CookieJar()
    assert _scope_cookies_for_url(empty_jar, "https://a.example/") is empty_jar

    explicit_only = httpx.Cookies()
    explicit_only.set("k", "v", domain="a.example")
    assert _scope_cookies_for_url(explicit_only, "https://a.example/") is explicit_only

    # 6. Custom CookiePolicy subclass is preserved on CookieJar
    class _CustomPolicy(DefaultCookiePolicy):
        pass

    custom_policy = _CustomPolicy()
    custom_jar = CookieJar(policy=custom_policy)
    custom_jar.set_cookie(_make_domainless_cookie("k", "v"))
    scoped_custom = _scope_cookies_for_url(custom_jar, "https://a.example/")
    assert isinstance(scoped_custom, httpx.Cookies)
    assert getattr(scoped_custom.jar, "_policy", None) is custom_policy
    assert list(scoped_custom.jar)[0].domain == "a.example"

    # Single-label host with custom DefaultCookiePolicy subclass appends .local
    # so stdlib eff_request_host() sends the cookie on localhost and blocks others.
    seen.clear()
    r_custom_local = httpx.get(
        "http://localhost/to-b", cookies=custom_jar, follow_redirects=True
    )
    assert r_custom_local.status_code == 200
    assert seen == [
        ("http://localhost/to-b", "k=v"),
        ("https://b.example/target", None),
    ]
