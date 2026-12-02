from __future__ import annotations

import asyncio
import time
import typing
import urllib.request
from http.cookiejar import Cookie, CookieJar, DefaultCookiePolicy

import httpx
from httpx._models import _StrictCookieJar, _StrictCookiePolicy


def _make_cookie(
    name: str,
    value: str | None,
    *,
    domain: str = "api.example.com",
    domain_specified: bool = False,
    domain_initial_dot: bool = False,
    path: str = "/",
    path_specified: bool = True,
    secure: bool = False,
    expires: int | None = None,
    version: int = 0,
    port: str | None = None,
    rest: dict[str, str] | None = None,
) -> Cookie:
    return Cookie(
        version=version,
        name=name,
        value=value,
        port=port,
        port_specified=port is not None,
        domain=domain,
        domain_specified=domain_specified,
        domain_initial_dot=domain_initial_dot,
        path=path,
        path_specified=path_specified,
        secure=secure,
        expires=expires,
        discard=expires is None,
        comment=None,
        comment_url=None,
        rest=rest if rest is not None else {},
        rfc2109=False,
    )


def _cookie_sig(
    cookies: typing.Iterable[Cookie],
) -> list[tuple[str, str | None, str, str]]:
    return [(c.name, c.value, c.domain, c.path) for c in cookies]


def _assert_differential_parity(
    jar_builder: typing.Callable[[], _StrictCookieJar],
    url: str | httpx.URL,
    *,
    headers: httpx.Headers | dict[str, str] | None = None,
) -> tuple[httpx.Request, _StrictCookieJar]:
    jar_fast = jar_builder()
    jar_ref = jar_builder()

    req_fast = httpx.Request("GET", url, headers=headers)
    req_ref = httpx.Request("GET", url, headers=headers)

    httpx.Cookies(jar_fast).set_cookie_header(req_fast)

    urllib_req = httpx.Cookies._CookieCompatRequest(req_ref)
    jar_ref.add_cookie_header(urllib_req)
    if urllib_req._cookie_header_value is not None and urllib_req._matched_cookies:
        req_ref._cookie_header_snapshot = (
            urllib_req._cookie_header_value,
            tuple(urllib_req._matched_cookies),
        )

    assert req_fast.headers.get("Cookie") == req_ref.headers.get("Cookie")
    if req_ref._cookie_header_snapshot is None:
        assert req_fast._cookie_header_snapshot is None
    else:
        assert req_fast._cookie_header_snapshot is not None
        assert req_fast._cookie_header_snapshot[0] == req_ref._cookie_header_snapshot[0]
        assert _cookie_sig(req_fast._cookie_header_snapshot[1]) == _cookie_sig(
            req_ref._cookie_header_snapshot[1]
        )
    assert _cookie_sig(jar_fast) == _cookie_sig(jar_ref)
    return req_fast, jar_fast


class _URLSubclass(httpx.URL):
    pass


class _HeadersSubclass(httpx.Headers):
    pass


class _CookieSubclass(Cookie):
    def __init__(self, *args: typing.Any, force_expired: bool = False) -> None:
        super().__init__(*args)
        self.force_expired = force_expired
        self.last_now: typing.Any = None

    def is_expired(self, now: int | None = None) -> bool:
        self.last_now = now
        if self.force_expired:
            return True
        return super().is_expired(now)


def test_pr57e_cookie_compat_request_zero_urlparse_parity() -> None:
    urls: list[str | httpx.URL] = [
        "http://example.com",
        "https://api.example.com",
        "https://api.example.com?a=1&b=2",
        "https://api.example.com?",
        "https://api.example.com:8443/v1/items?x=1#section",
        "https://api.example.com:443/v1/items#",
        "https://user:secret@api.example.com/path",
        "https://[::1]/ipv6",
        "https://[2001:0db8::0001]:8443/v2?q=ok",
        "https://müller.de/café?k=ü",
        _URLSubclass("https://sub.example.com/custom"),
    ]
    for u in urls:
        for method in ("GET", "POST", ""):
            req = httpx.Request(method, u)
            compat = httpx.Cookies._CookieCompatRequest(req)

            # Build stdlib urllib.request.Request reference identically
            compat_url = req.url
            if compat_url._uri_reference.userinfo:
                compat_url = compat_url.copy_with(userinfo=None)
            raw_host = compat_url._uri_reference.host
            if ":" in raw_host:
                canon = httpx._utils.canonical_host(raw_host.encode("ascii")).decode(
                    "ascii"
                )
                if canon != raw_host:
                    compat_url = compat_url.copy_with(host=canon)
                    raw_host = canon
            raw_host_l = raw_host.lower()
            origin_host = f"[{raw_host_l}]" if ":" in raw_host_l else raw_host_l
            ref = urllib.request.Request(
                url=str(compat_url),
                origin_req_host=origin_host,
                method=req.method,
            )

            assert compat.full_url == ref.full_url
            assert compat.get_full_url() == ref.get_full_url()
            assert compat.type == ref.type
            assert compat.host == ref.host
            assert compat.selector == ref.selector
            assert compat.fragment == ref.__dict__["fragment"]
            assert compat.origin_req_host == ref.origin_req_host
            assert compat.unverifiable == ref.unverifiable
            assert compat.headers == ref.headers
            assert compat.unredirected_hdrs == ref.unredirected_hdrs
            assert compat.data == ref.data
            assert compat.get_method() == ref.get_method()
            assert compat._httpx_raw_host == raw_host_l


def test_pr57e_strict_cookie_header_differential_parity() -> None:
    def _build_rich_jar() -> _StrictCookieJar:
        jar = _StrictCookieJar(policy=_StrictCookiePolicy())
        # Domainless, host-only (with and without _httpx_host), domain-specified
        jar.set_cookie(_make_cookie("dl", "1", domain="", path="/"))
        jar.set_cookie(
            _make_cookie(
                "host_only",
                "ho",
                domain="api.example.com",
                domain_specified=False,
                path="/",
                rest={"_httpx_host": "api.example.com"},
            )
        )
        jar.set_cookie(
            _make_cookie(
                "host_only_no_attr",
                "h2",
                domain="api.example.com",
                domain_specified=False,
                path="/api",
            )
        )
        jar.set_cookie(
            _make_cookie(
                "dom_wide",
                "dw",
                domain=".example.com",
                domain_specified=True,
                domain_initial_dot=True,
                path="/api/v1",
            )
        )
        jar.set_cookie(
            _make_cookie(
                "dom_nodot",
                "dn",
                domain="example.com",
                domain_specified=True,
                path="/",
            )
        )
        jar.set_cookie(
            _make_cookie(
                "sec_only",
                "s",
                domain=".example.com",
                domain_specified=True,
                domain_initial_dot=True,
                path="/",
                secure=True,
            )
        )
        jar.set_cookie(
            _make_cookie(
                "valueless",
                None,
                domain="api.example.com",
                domain_specified=False,
                path="/api",
            )
        )
        jar.set_cookie(
            _make_cookie(
                "empty_val",
                "",
                domain="api.example.com",
                domain_specified=False,
                path="/api",
            )
        )
        # Security rejections: TLD, ccSLD, trailing dot, uppercase, single-label
        jar.set_cookie(
            _make_cookie("tld", "bad", domain=".com", domain_specified=True, path="/")
        )
        jar.set_cookie(
            _make_cookie(
                "ccsld", "bad", domain="co.uk", domain_specified=True, path="/"
            )
        )
        jar.set_cookie(
            _make_cookie(
                "trail_lh",
                "bad",
                domain="localhost.",
                domain_specified=True,
                path="/",
            )
        )
        jar.set_cookie(
            _make_cookie(
                "lh_sub",
                "ok",
                domain="localhost",
                domain_specified=True,
                path="/",
            )
        )
        jar.set_cookie(
            _make_cookie(
                "lh_local",
                "local",
                domain="localhost.local",
                domain_specified=False,
                path="/",
                rest={"_httpx_host": "localhost"},
            )
        )
        jar.set_cookie(
            _make_cookie(
                "intranet_only",
                "in",
                domain="intranet",
                domain_specified=True,
                path="/",
            )
        )
        jar.set_cookie(
            _make_cookie(
                "upper_dom",
                "up",
                domain="API.EXAMPLE.COM",
                domain_specified=True,
                path="/",
            )
        )
        jar.set_cookie(
            _make_cookie(
                "ip_cookie",
                "ip",
                domain="127.0.0.1",
                domain_specified=True,
                path="/",
            )
        )
        jar.set_cookie(
            _make_cookie(
                "other_ip",
                "ip2",
                domain="127.0.0.2",
                domain_specified=True,
                path="/",
            )
        )
        jar.set_cookie(
            _make_cookie(
                "escaped_path",
                "ep",
                domain="api.example.com",
                domain_specified=False,
                path="/api/%2F",
            )
        )
        # IP suffix attack (.0.1 against 127.0.0.1) & host-only leak guards
        jar.set_cookie(
            _make_cookie(
                "ip_suffix",
                "bad",
                domain=".0.1",
                domain_specified=True,
                domain_initial_dot=True,
                path="/",
            )
        )
        jar.set_cookie(
            _make_cookie(
                "ho_parent_attr",
                "bad",
                domain="example.com",
                domain_specified=False,
                path="/",
                rest={"_httpx_host": "example.com"},
            )
        )
        jar.set_cookie(
            _make_cookie(
                "ho_parent_plain",
                "bad",
                domain="example.com",
                domain_specified=False,
                path="/",
            )
        )
        # Mismatched cookie.domain vs outer bucket key (localhost & uppercase domain)
        jar.__dict__["_cookies"].setdefault("", {}).setdefault("/", {})[
            "misbucket_lh"
        ] = _make_cookie(
            "misbucket_lh",
            "bad",
            domain="localhost",
            domain_specified=True,
            path="/",
        )
        misbucket_case = _make_cookie(
            "misbucket_case",
            "bad",
            domain="example.com",
            domain_specified=True,
            path="/",
        )
        misbucket_case.domain = "EXAMPLE.COM"
        jar.__dict__["_cookies"].setdefault("example.com", {}).setdefault("/", {})[
            "misbucket_case"
        ] = misbucket_case
        return jar

    target_urls = [
        "https://api.example.com/api/v1/users",
        "http://api.example.com/api/v1/users",
        "https://api.example.com",
        "https://api.example.com/api2",
        "https://api.example.com/api/%2f/nested",
        "https://other.example.com/api",
        "https://sub.co.uk/",
        "http://localhost/",
        "http://sub.localhost/",
        "http://localhost./",
        "http://intranet/",
        "http://intranet.local/",
        "http://127.0.0.1/",
        "http://127.0.0.1.evil.com/",
        "https://.example.com/",
        "https://[::1]/",
        "https://nomatch.org/",
    ]
    for url in target_urls:
        _assert_differential_parity(_build_rich_jar, url)

    # Single-cookie fast path, unmatched jar, non-ASCII value, existing Cookie
    def _single_jar() -> _StrictCookieJar:
        j = _StrictCookieJar(policy=_StrictCookiePolicy())
        j.set_cookie(_make_cookie("one", "val", domain="single.example.com", path="/"))
        return j

    req_single, _ = _assert_differential_parity(
        _single_jar, "https://single.example.com/"
    )
    assert req_single.headers["Cookie"] == "one=val"

    req_none, _ = _assert_differential_parity(_single_jar, "https://other.example.org/")
    assert "Cookie" not in req_none.headers

    req_existing, _ = _assert_differential_parity(
        _single_jar,
        "https://single.example.com/",
        headers={"Cookie": "manual=1"},
    )
    assert req_existing.headers["Cookie"] == "manual=1"
    assert req_existing._cookie_header_snapshot is None

    def _latin1_jar() -> _StrictCookieJar:
        j = _StrictCookieJar(policy=_StrictCookiePolicy())
        j.set_cookie(
            _make_cookie("caf", "caf\xe9", domain="latin.example.com", path="/")
        )
        return j

    req_latin, _ = _assert_differential_parity(
        _latin1_jar,
        "https://latin.example.com/",
        headers=httpx.Headers(encoding="iso-8859-1"),
    )
    assert req_latin.headers["Cookie"] == "caf=caf\xe9"


def test_pr57e_expiry_tracking_fallback_guards_and_sync_async_e2e() -> None:
    now = int(time.time())

    # 1. _next_expiry tracking, expired matching & unrelated-domain pruning, clear()
    jar = _StrictCookieJar(policy=_StrictCookiePolicy())
    jar.set_cookie(_make_cookie("sess", "1", domain="a.example.com"))
    assert jar._next_expiry is None

    jar.set_cookie(_make_cookie("far", "2", domain="a.example.com", expires=now + 3600))
    assert jar._next_expiry == now + 3600

    jar.set_cookie(_make_cookie("near", "3", domain="a.example.com", expires=now + 600))
    assert jar._next_expiry == now + 600

    jar.set_cookie(
        _make_cookie("dead_match", "x", domain="a.example.com", expires=now - 10)
    )
    assert jar._next_expiry == now - 10

    req_prune = httpx.Request("GET", "https://a.example.com/")
    httpx.Cookies(jar).set_cookie_header(req_prune)
    assert "dead_match" not in req_prune.headers["Cookie"]
    assert "sess=1" in req_prune.headers["Cookie"]
    assert jar._next_expiry == now + 600

    # Expired cookie on unrelated domain still pruned via _next_expiry <= now_float
    jar.set_cookie(
        _make_cookie("dead_other", "y", domain="unrelated.org", expires=now - 5)
    )
    req_other = httpx.Request("GET", "https://a.example.com/")
    httpx.Cookies(jar).set_cookie_header(req_other)
    assert "dead_other" not in [c.name for c in jar]
    assert jar._next_expiry == now + 600

    # Custom Cookie subclass: surviving sets _next_expiry=-inf & receives float now;
    # expired custom Cookie with expires=None on unrelated domain pruned on request.
    sub_cookie = _CookieSubclass(
        0,
        "sub_alive",
        "v",
        None,
        False,
        "sub.org",
        False,
        False,
        "/",
        True,
        False,
        now + 1200,
        False,
        None,
        None,
        {},
        False,
    )
    jar.set_cookie(sub_cookie)
    assert jar._next_expiry == float("-inf")
    jar.clear_expired_cookies()
    assert "sub_alive" in [c.name for c in jar]
    assert isinstance(sub_cookie.last_now, float)
    assert jar._next_expiry == float("-inf")

    sub_expired_unrelated = _CookieSubclass(
        0,
        "sub_dead",
        "v",
        None,
        False,
        "unrelated-custom.org",
        False,
        False,
        "/",
        True,
        False,
        None,
        True,
        None,
        None,
        {},
        False,
        force_expired=True,
    )
    jar.set_cookie(sub_expired_unrelated)
    req_custom_prune = httpx.Request("GET", "https://a.example.com/")
    httpx.Cookies(jar).set_cookie_header(req_custom_prune)
    assert "sub_dead" not in [c.name for c in jar]
    assert isinstance(sub_expired_unrelated.last_now, float)

    # Full clear resets _next_expiry; empty jars & relative URLs short-circuit cleanly
    jar.clear()
    assert jar._next_expiry is None
    httpx.Cookies(jar).set_cookie_header(httpx.Request("GET", "/relative"))
    httpx.Cookies(jar).set_cookie_header(httpx.Request("GET", "https://example.com/"))
    plain_jar = CookieJar()
    httpx.Cookies(plain_jar).set_cookie_header(
        httpx.Request("GET", "https://example.com/")
    )
    plain_jar.set_cookie(_make_cookie("pj", "1", domain="example.com"))
    req_plain_jar = httpx.Request("GET", "https://example.com/")
    httpx.Cookies(plain_jar).set_cookie_header(req_plain_jar)
    assert req_plain_jar.headers["Cookie"] == "pj=1"
    jar.set_cookie(_make_cookie("tmp", "1", domain="only.org"))
    jar.clear("only.org", "/", "tmp")
    req_empty_nested = httpx.Request("GET", "https://[::1]/")
    httpx.Cookies(jar).set_cookie_header(req_empty_nested)
    assert "Cookie" not in req_empty_nested.headers

    # 2. Fallback guards (policy flags, custom policy, patched jar, v1/port)
    def _jar_with_policy(policy: DefaultCookiePolicy) -> _StrictCookieJar:
        j = _StrictCookieJar(policy=policy)
        j.set_cookie(_make_cookie("k", "v", domain="api.example.com"))
        return j

    _assert_differential_parity(
        lambda: _jar_with_policy(_StrictCookiePolicy(allowed_domains=[])),
        "https://api.example.com/",
    )
    _assert_differential_parity(
        lambda: _jar_with_policy(
            _StrictCookiePolicy(blocked_domains=["api.example.com"])
        ),
        "https://api.example.com/",
    )
    _assert_differential_parity(
        lambda: _jar_with_policy(_StrictCookiePolicy(rfc2965=True)),
        "https://api.example.com/",
    )
    _assert_differential_parity(
        lambda: _jar_with_policy(_StrictCookiePolicy(netscape=False)),
        "https://api.example.com/",
    )
    _assert_differential_parity(
        lambda: _jar_with_policy(
            _StrictCookiePolicy(
                strict_ns_domain=DefaultCookiePolicy.DomainStrictNonDomain
            )
        ),
        "https://api.example.com/",
    )
    _assert_differential_parity(
        lambda: _jar_with_policy(DefaultCookiePolicy()),
        "https://api.example.com/",
    )

    def _jar_v1() -> _StrictCookieJar:
        j = _StrictCookieJar(policy=_StrictCookiePolicy())
        j.set_cookie(_make_cookie("v1", "x", domain="api.example.com", version=1))
        return j

    _assert_differential_parity(_jar_v1, "https://api.example.com/")

    def _jar_port() -> _StrictCookieJar:
        j = _StrictCookieJar(policy=_StrictCookiePolicy())
        j.set_cookie(_make_cookie("pt", "x", domain="api.example.com", port="443"))
        return j

    _assert_differential_parity(_jar_port, "https://api.example.com/")

    def _jar_patched() -> _StrictCookieJar:
        j = _StrictCookieJar(policy=_StrictCookiePolicy())
        j.set_cookie(_make_cookie("p", "1", domain="api.example.com"))
        j.__dict__["clear_expired_cookies"] = j.clear_expired_cookies
        return j

    _assert_differential_parity(_jar_patched, "https://api.example.com/")

    # Non-http scheme, URL subclass, Headers subclass, explicit utf-16 Headers
    _assert_differential_parity(
        lambda: _jar_with_policy(_StrictCookiePolicy()),
        "ftp://api.example.com/file",
    )
    _assert_differential_parity(
        lambda: _jar_with_policy(_StrictCookiePolicy()),
        _URLSubclass("https://api.example.com/sub"),
    )
    _assert_differential_parity(
        lambda: _jar_with_policy(_StrictCookiePolicy()),
        "https://api.example.com/",
        headers=_HeadersSubclass(),
    )
    _assert_differential_parity(
        lambda: _jar_with_policy(_StrictCookiePolicy()),
        "https://api.example.com/",
        headers=httpx.Headers(encoding="utf-16"),
    )

    # 3. Sync & Async E2E parity with Set-Cookie + Cookie emission
    seen_sync: list[str | None] = []
    seen_async: list[str | None] = []

    def _make_handler(
        seen: list[str | None],
    ) -> typing.Callable[[httpx.Request], httpx.Response]:
        def _handle(request: httpx.Request) -> httpx.Response:
            seen.append(request.headers.get("Cookie"))
            if request.url.path == "/login":
                return httpx.Response(
                    200,
                    headers=[
                        ("Set-Cookie", "__Host-sid=s1; Path=/; Secure; HttpOnly"),
                        ("Set-Cookie", "pref=dark; Domain=example.com; Path=/v1"),
                    ],
                )
            return httpx.Response(200, text="ok")

        return _handle

    with httpx.Client(
        base_url="https://api.example.com",
        transport=httpx.MockTransport(_make_handler(seen_sync)),
        trust_env=False,
    ) as client:
        client.get("/login")
        client.get("/v1/data")
        client.get("http://api.example.com/v1/data")

    async def _run_async() -> None:
        async with httpx.AsyncClient(
            base_url="https://api.example.com",
            transport=httpx.MockTransport(_make_handler(seen_async)),
            trust_env=False,
        ) as aclient:
            await aclient.get("/login")
            await aclient.get("/v1/data")
            await aclient.get("http://api.example.com/v1/data")

    asyncio.run(_run_async())

    assert seen_sync == seen_async
    assert seen_sync[0] is None
    assert seen_sync[1] == "pref=dark; __Host-sid=s1"
    assert seen_sync[2] == "pref=dark"
