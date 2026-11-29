import http
import time

import pytest

import httpx
from httpx._models import _StrictCookieJar


def test_cookies():
    cookies = httpx.Cookies({"name": "value"})
    assert cookies["name"] == "value"
    assert "name" in cookies
    assert len(cookies) == 1
    assert dict(cookies) == {"name": "value"}
    assert bool(cookies) is True

    del cookies["name"]
    assert "name" not in cookies
    assert len(cookies) == 0
    assert dict(cookies) == {}
    assert bool(cookies) is False


def test_cookies_update():
    cookies = httpx.Cookies()
    more_cookies = httpx.Cookies()
    more_cookies.set("name", "value", domain="example.com")

    cookies.update(more_cookies)
    assert dict(cookies) == {"name": "value"}
    assert cookies.get("name", domain="example.com") == "value"


def test_cookies_with_domain():
    cookies = httpx.Cookies()
    cookies.set("name", "value", domain="example.com")
    cookies.set("name", "value", domain="example.org")

    with pytest.raises(httpx.CookieConflict):
        cookies["name"]

    cookies.clear(domain="example.com")
    assert len(cookies) == 1


def test_cookies_with_domain_and_path():
    cookies = httpx.Cookies()
    cookies.set("name", "value", domain="example.com", path="/subpath/1")
    cookies.set("name", "value", domain="example.com", path="/subpath/2")
    cookies.clear(domain="example.com", path="/subpath/1")
    assert len(cookies) == 1
    cookies.delete("name", domain="example.com", path="/subpath/2")
    assert len(cookies) == 0


def test_multiple_set_cookie():
    jar = http.cookiejar.CookieJar()
    headers = [
        (
            b"Set-Cookie",
            b"1P_JAR=2020-08-09-18; expires=Tue, 08-Sep-2099 18:33:35 GMT; "
            b"path=/; domain=.example.org; Secure",
        ),
        (
            b"Set-Cookie",
            b"NID=204=KWdXOuypc86YvRfBSiWoW1dEXfSl_5qI7sxZY4umlk4J35yNTeNEkw15"
            b"MRaujK6uYCwkrtjihTTXZPp285z_xDOUzrdHt4dj0Z5C0VOpbvdLwRdHatHAzQs7"
            b"7TsaiWY78a3qU9r7KP_RbSLvLl2hlhnWFR2Hp5nWKPsAcOhQgSg; expires=Mon, "
            b"08-Feb-2099 18:33:35 GMT; path=/; domain=.example.org; HttpOnly",
        ),
    ]
    request = httpx.Request("GET", "https://www.example.org")
    response = httpx.Response(200, request=request, headers=headers)

    cookies = httpx.Cookies(jar)
    cookies.extract_cookies(response)

    assert len(cookies) == 2


def test_cookies_can_be_a_list_of_tuples():
    cookies_val = [("name1", "val1"), ("name2", "val2")]

    cookies = httpx.Cookies(cookies_val)

    assert len(cookies.items()) == 2
    for k, v in cookies_val:
        assert cookies[k] == v


def test_cookies_repr():
    cookies = httpx.Cookies()
    cookies.set(name="foo", value="bar", domain="http://blah.com")
    cookies.set(name="fizz", value="buzz", domain="http://hello.com")

    assert repr(cookies) == (
        "<Cookies[<Cookie foo=bar for http://blah.com />,"
        " <Cookie fizz=buzz for http://hello.com />]>"
    )


def _extract(cookies: httpx.Cookies, url: str, set_cookie: str) -> None:
    request = httpx.Request("GET", url)
    response = httpx.Response(200, request=request, headers={"Set-Cookie": set_cookie})
    cookies.extract_cookies(response)


def _cookie_header(cookies: httpx.Cookies, url: str) -> str | None:
    request = httpx.Request("GET", url)
    cookies.set_cookie_header(request)
    value: str | None = request.headers.get("cookie")
    return value


@pytest.mark.parametrize(
    ("url", "set_cookie"),
    [
        ("http://com/", "a=1; Domain=com"),
        ("http://foo.com./", "a=1; Domain=com."),
        ("http://foo.com../", "a=1; Domain=com.."),
        ("http://localhost./", "a=1; Domain=localhost."),
        ("http://localhost/", "a=1; Domain=."),
        ("http://a.co.uk/", "a=1; Domain=co.uk"),
        ("http://a.co.uk./", "a=1; Domain=co.uk."),
        ("http://a.com.au/", "a=1; Domain=com.au"),
        ("http://a.example.com/", "a=1; Domain=evil.com"),
    ],
)
def test_reject_supercookie_domains(url: str, set_cookie: str) -> None:
    cookies = httpx.Cookies()
    _extract(cookies, url, set_cookie)
    assert len(cookies) == 0


def test_preloaded_supercookie_domains_do_not_leak() -> None:
    cookies = httpx.Cookies()
    cookies.set("tld", "1", domain=".com")
    cookies.set("tld_dot", "1", domain=".com.")
    cookies.set("loc_dot", "1", domain=".localhost.")
    cookies.set("ccsld", "1", domain=".co.uk")
    cookies.set("ccsld_dot", "1", domain=".co.uk.")
    cookies.set("ccsld_au", "1", domain=".com.au")
    cookies.set("local_dom", "1", domain=".example.local")

    assert _cookie_header(cookies, "http://evil.com/") is None
    assert _cookie_header(cookies, "http://evil.com./") is None
    assert _cookie_header(cookies, "http://sub.localhost./") is None
    assert _cookie_header(cookies, "http://evil.co.uk/") is None
    assert _cookie_header(cookies, "http://evil.co.uk./") is None
    assert _cookie_header(cookies, "http://evil.com.au/") is None
    assert _cookie_header(cookies, "http://example/") is None


@pytest.mark.parametrize(
    ("set_url", "set_cookie", "match_url", "nomatch_url"),
    [
        (
            "http://a.example.com/",
            "k=v; Domain=example.com",
            "http://b.example.com/",
            "http://evil.org/",
        ),
        (
            "http://a.example.com./",
            "k=v; Domain=example.com.",
            "http://b.example.com./",
            "http://b.example.com/",
        ),
        (
            "http://a.example.co.uk/",
            "k=v; Domain=example.co.uk",
            "http://b.example.co.uk/",
            "http://other.co.uk/",
        ),
        (
            "http://a.example.uk/",
            "k=v; Domain=example.uk",
            "http://b.example.uk/",
            "http://other.uk/",
        ),
        (
            "http://app1.example.com/",
            "k=v; Domain=app1.example.com",
            "http://sub.app1.example.com/",
            "http://app2.example.com/",
        ),
        (
            "http://localhost/",
            "k=v; Domain=localhost",
            "http://sub.localhost/",
            "http://localhost.local/",
        ),
        (
            "http://127.0.0.1/",
            "k=v; Domain=127.0.0.1",
            "http://127.0.0.1/",
            "http://evil.127.0.0.1/",
        ),
        (
            "http://[::1]/",
            "k=v; Domain=[::1]",
            "http://[::1]/",
            "http://example.com/",
        ),
    ],
)
def test_valid_cookie_domains_and_ip_literals(
    set_url: str, set_cookie: str, match_url: str, nomatch_url: str
) -> None:
    cookies = httpx.Cookies()
    _extract(cookies, set_url, set_cookie)
    assert cookies.get("k") == "v"
    assert _cookie_header(cookies, match_url) == "k=v"
    assert _cookie_header(cookies, nomatch_url) is None


def test_host_only_ip_and_localhost_isolation() -> None:
    cookies = httpx.Cookies()
    _extract(cookies, "http://localhost/", "loc=1")
    _extract(cookies, "http://[::1]/", "v6=1")
    _extract(cookies, "http://evil.127.0.0.1/", "spoof=1; Domain=127.0.0.1")

    assert cookies.get("spoof") is None
    assert _cookie_header(cookies, "http://localhost/") == "loc=1"
    assert _cookie_header(cookies, "http://localhost.local/") is None
    assert _cookie_header(cookies, "http://[::1]/") == "v6=1"
    assert _cookie_header(cookies, "http://127.0.0.1/") is None

    # Clearing host-only localhost cookie via Max-Age=0 works cleanly.
    _extract(cookies, "http://localhost/", "loc=; Max-Age=0")
    assert cookies.get("loc") is None

    # Manually constructed host-only cookie without _httpx_host matches exact host.
    manual = http.cookiejar.Cookie(
        version=0,
        name="hostonly",
        value="ok",
        port=None,
        port_specified=False,
        domain="example.com",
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
    cookies.jar.set_cookie(manual)
    assert _cookie_header(cookies, "http://example.com/") == "hostonly=ok"
    assert _cookie_header(cookies, "http://sub.example.com/") is None


def test_cookies_copy_preserves_jar_policy() -> None:
    strict_copy = httpx.Cookies(httpx.Cookies())
    _extract(strict_copy, "http://a.co.uk/", "bad=1; Domain=co.uk")
    assert len(strict_copy) == 0

    raw_jar = http.cookiejar.CookieJar()
    compat_copy = httpx.Cookies(httpx.Cookies(raw_jar))
    assert type(compat_copy.jar) is http.cookiejar.CookieJar


@pytest.mark.parametrize(
    ("url", "set_cookie", "expected"),
    [
        ("http://example.com/", "s=1; Secure", False),
        ("http://example.com/", "__Secure-s=1; Secure", False),
        ("http://example.com/", "__Secure-s=1", False),
        ("http://example.com/", "__Host-s=1; Secure; Path=/", False),
        ("http://example.com/", "__Host-s=1; Path=/", False),
        ("https://example.com/", "__Secure-s=1", False),
        ("https://example.com/", "__SECURE-s=1; Secure", True),
        ("https://example.com/", "__Host-s=1; Secure", False),
        ("https://example.com/", "__Host-s=1; Secure; Path=/sub", False),
        (
            "https://example.com/",
            "__Host-s=1; Secure; Domain=example.com; Path=/",
            False,
        ),
        ("https://example.com/", "__Host-s=1; Secure; Path=/", True),
        ("https://example.com/", "s=1; Secure", True),
    ],
)
def test_secure_and_cookie_prefixes(url: str, set_cookie: str, expected: bool) -> None:
    cookies = httpx.Cookies()
    _extract(cookies, url, set_cookie)
    assert bool(cookies) is expected


def test_plain_http_cannot_evict_secure_or_prefix_cookies() -> None:
    cookies = httpx.Cookies()
    _extract(cookies, "https://example.com/", "sid=secret; Secure; Path=/")
    _extract(
        cookies,
        "https://example.com/",
        "dom=secret; Domain=example.com; Secure; Path=/",
    )
    _extract(cookies, "https://example.com/", "__Secure-tok=s1; Secure; Path=/")
    _extract(cookies, "https://example.com/", "__Host-tok=h1; Secure; Path=/")
    _extract(cookies, "https://localhost/", "loc=secret; Secure; Path=/")
    _extract(cookies, "http://example.com/", "plain=ok; Path=/")

    # Plain HTTP Max-Age=0 / past Expires must not evict Secure / prefix cookies.
    _extract(cookies, "http://example.com/", "sid=; Path=/; Max-Age=0")
    _extract(
        cookies,
        "http://example.com/",
        "sid=; Path=/; Expires=Thu, 01 Jan 1970 00:00:00 GMT",
    )
    _extract(
        cookies,
        "http://sub.example.com/",
        "dom=; Domain=example.com; Path=/; Max-Age=0",
    )
    _extract(cookies, "http://example.com/", "__Secure-tok=; Path=/; Max-Age=0")
    _extract(cookies, "http://example.com/", "__Host-tok=; Path=/; Max-Age=0")
    _extract(cookies, "http://localhost/", "loc=; Path=/; Max-Age=0")

    # Cross-domain eviction must not evict even non-Secure cookies.
    _extract(
        cookies, "http://evil.com/", "plain=; Domain=example.com; Path=/; Max-Age=0"
    )

    assert cookies.get("sid", domain="example.com") == "secret"
    assert cookies.get("dom", domain=".example.com") == "secret"
    assert cookies.get("__Secure-tok", domain="example.com") == "s1"
    assert cookies.get("__Host-tok", domain="example.com") == "h1"
    assert cookies.get("loc", domain="localhost") == "secret"
    assert cookies.get("plain", domain="example.com") == "ok"

    # Plain HTTP can still evict non-Secure cookies (and ignore missing ones).
    _extract(cookies, "http://example.com/", "plain=; Path=/; Max-Age=0")
    _extract(cookies, "http://example.com/", "missing=; Path=/; Max-Age=0")
    assert cookies.get("plain") is None

    # HTTPS can rotate and evict Secure / prefix cookies.
    _extract(cookies, "https://example.com/", "sid=rotated; Secure; Path=/")
    assert cookies.get("sid", domain="example.com") == "rotated"
    _extract(cookies, "https://example.com/", "sid=; Path=/; Max-Age=0")
    _extract(cookies, "https://example.com/", "__Host-tok=; Secure; Path=/; Max-Age=0")
    assert cookies.get("sid") is None
    assert cookies.get("__Host-tok") is None

    # Direct API delete() and clear() remain unaffected.
    cookies.delete("__Secure-tok")
    assert cookies.get("__Secure-tok") is None
    cookies.clear()
    assert len(cookies) == 0


def test_plain_http_cannot_overwrite_or_shadow_secure_cookies() -> None:
    cookies = httpx.Cookies({"wildcard": "w"})
    _extract(cookies, "https://other.org/", "other=1; Secure; Path=/")
    _extract(cookies, "https://example.com/", "host_sec=h; Secure; Path=/")
    _extract(
        cookies,
        "https://example.com/",
        "dom_sec=d; Domain=example.com; Secure; Path=/",
    )
    _extract(cookies, "https://sub.example.com/", "sub_sec=s; Secure; Path=/")
    _extract(cookies, "https://example.com/", "path_sub=ps; Secure; Path=/admin")
    _extract(cookies, "https://example.com/", "path_root=pr; Secure; Path=/")

    # 1. Exact overwrite blocked.
    _extract(cookies, "http://example.com/", "host_sec=evil; Path=/")
    assert cookies.get("host_sec", domain="example.com") == "h"

    # 2. Subdomain shadowing parent Domain Secure cookie blocked.
    _extract(cookies, "http://sub.example.com/", "dom_sec=evil; Path=/")
    assert cookies.get("dom_sec", domain="sub.example.com") is None

    # 3. Parent Domain cookie shadowing subdomain host-only Secure cookie blocked.
    _extract(
        cookies, "http://sub.example.com/", "sub_sec=evil; Domain=example.com; Path=/"
    )
    assert cookies.get("sub_sec", domain=".example.com") is None

    # 4. Bidirectional path shadowing blocked (parent->sub and sub->parent).
    _extract(cookies, "http://example.com/", "path_sub=evil; Path=/")
    _extract(cookies, "http://example.com/", "path_root=evil; Path=/admin")
    assert cookies.get("path_sub", domain="example.com", path="/") is None
    assert cookies.get("path_root", domain="example.com", path="/admin") is None

    # 5. Disjoint paths (/admin vs /admin2, /a vs /b) are NOT over-blocked.
    _extract(cookies, "http://example.com/", "path_sub=ok2; Path=/admin2")
    _extract(cookies, "http://example.com/", "path_sub=oka; Path=/a")
    assert cookies.get("path_sub", domain="example.com", path="/admin2") == "ok2"
    assert cookies.get("path_sub", domain="example.com", path="/a") == "oka"

    # 6. Host-only Secure cookie on parent does NOT block host-only HTTP on subdomain.
    _extract(cookies, "http://sub.example.com/", "host_sec=sub_ok; Path=/")
    assert cookies.get("host_sec", domain="sub.example.com") == "sub_ok"
    assert cookies.get("host_sec", domain="example.com") == "h"

    # 7. Expired Secure cookie does NOT permanently block plain HTTP.
    for cookie in cookies.jar:
        if cookie.name == "host_sec" and cookie.domain == "example.com":
            cookie.expires = int(time.time()) - 10
    _extract(cookies, "http://example.com/", "host_sec=fresh; Path=/")
    assert cookies.get("host_sec", domain="example.com") == "fresh"


def test_expired_set_cookie_enforces_domain_and_prefix_rules() -> None:
    past = "Thu, 01 Jan 1970 00:00:00 GMT"
    cookies = httpx.Cookies()
    _extract(cookies, "https://example.com/", "__Secure-s=s1; Secure; Path=/")
    _extract(cookies, "https://example.com/", "__Host-h=h1; Secure; Path=/")
    _extract(cookies, "http://example.com/", "plain=p1; Path=/")
    _extract(cookies, "https://example.com/", "dom=d1; Domain=example.com; Path=/")
    _extract(cookies, "https://localhost/", "loc=l1; Domain=localhost; Path=/")
    _extract(cookies, "https://127.0.0.1/", "ip=i1; Domain=127.0.0.1; Path=/")
    # Pre-load supercookie domains to verify expired TLD/ccSLD headers are rejected.
    cookies.set("tld", "t1", domain=".com", path="/")
    cookies.set("ccsld", "c1", domain=".co.uk", path="/")

    # 1. HTTPS __Secure- / __Host- eviction missing Secure attr must be ignored.
    _extract(cookies, "https://example.com/", "__Secure-s=; Max-Age=0; Path=/")
    _extract(cookies, "https://example.com/", f"__Secure-s=; Expires={past}; Path=/")
    _extract(cookies, "https://example.com/", "__Host-h=; Max-Age=0; Path=/")
    _extract(cookies, "https://example.com/", f"__Host-h=; Expires={past}; Path=/")

    # 2. HTTPS __Host- eviction missing explicit Path=/ (even on root "/") ignored.
    _extract(cookies, "https://example.com/", "__Host-h=; Secure; Max-Age=0")
    _extract(cookies, "https://example.com/", f"__Host-h=; Secure; Expires={past}")
    _extract(cookies, "https://example.com/", "__Host-h=; Secure; Path=; Max-Age=0")
    _extract(
        cookies,
        "https://example.com/",
        "__Host-h=; Secure; Domain=example.com; Path=/; Max-Age=0",
    )

    # 3. Plain HTTP Set-Cookie with Secure attr + Max-Age=0 / Expires must be ignored.
    _extract(cookies, "http://example.com/", "plain=; Secure; Max-Age=0; Path=/")
    _extract(cookies, "http://example.com/", f"plain=; Secure; Expires={past}; Path=/")

    # 4. Invalid expired Domain= (TLD, ccSLD, sub.localhost, ..example.com, bad IP).
    _extract(cookies, "https://example.com/", "tld=; Domain=com; Max-Age=0; Path=/")
    _extract(cookies, "https://example.com./", "tld=; Domain=com.; Max-Age=0; Path=/")
    _extract(
        cookies, "https://example.co.uk/", "ccsld=; Domain=co.uk; Max-Age=0; Path=/"
    )
    _extract(
        cookies,
        "https://example.co.uk/",
        f"ccsld=; Domain=co.uk; Expires={past}; Path=/",
    )
    _extract(
        cookies, "https://sub.localhost/", "loc=; Domain=localhost; Max-Age=0; Path=/"
    )
    _extract(
        cookies, "https://example.com/", "dom=; Domain=..example.com; Max-Age=0; Path=/"
    )
    _extract(cookies, "https://127.0.0.1/", "ip=; Domain=0.0.1; Max-Age=0; Path=/")

    assert cookies.get("__Secure-s", domain="example.com") == "s1"
    assert cookies.get("__Host-h", domain="example.com") == "h1"
    assert cookies.get("plain", domain="example.com") == "p1"
    assert cookies.get("dom", domain=".example.com") == "d1"
    assert cookies.get("loc", domain=".localhost") == "l1"
    assert cookies.get("ip", domain=".127.0.0.1") == "i1"
    assert cookies.get("tld", domain=".com") == "t1"
    assert cookies.get("ccsld", domain=".co.uk") == "c1"

    # 5. Valid HTTPS, localhost, IP, and plain-HTTP evictions succeed.
    _extract(cookies, "https://example.com/", "__Secure-s=; Secure; Path=/; Max-Age=0")
    _extract(cookies, "https://example.com/", "__Host-h=; Secure; Path=/; Max-Age=0")
    _extract(cookies, "https://localhost/", "loc=; Domain=localhost; Path=/; Max-Age=0")
    _extract(cookies, "https://127.0.0.1/", "ip=; Domain=127.0.0.1; Path=/; Max-Age=0")
    _extract(cookies, "http://example.com/", "plain=; Path=/; Max-Age=0")
    assert cookies.get("__Secure-s") is None
    assert cookies.get("__Host-h") is None
    assert cookies.get("loc") is None
    assert cookies.get("ip") is None
    assert cookies.get("plain") is None

    # 6. Defense-in-depth in _StrictCookieJar.clear() during extraction context.
    cookies.set("__Host-direct", "hd", domain="example.com", path="/")
    assert isinstance(cookies.jar, _StrictCookieJar)
    cookies.jar._extracting_host.host = "example.com"
    cookies.jar._extracting_host.is_secure = False
    try:
        cookies.jar.clear(".com", "/", "tld")
        cookies.jar.clear(".co.uk", "/", "ccsld")
        cookies.jar.clear("example.com", "/", "__Host-direct")
    finally:
        cookies.jar._extracting_host.host = None
        cookies.jar._extracting_host.is_secure = None
    assert cookies.get("tld", domain=".com") == "t1"
    assert cookies.get("ccsld", domain=".co.uk") == "c1"
    assert cookies.get("__Host-direct", domain="example.com") == "hd"
