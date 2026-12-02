import http

import pytest

import httpx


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


@pytest.mark.parametrize(
    "jar_factory",
    [
        http.cookiejar.CookieJar,
        http.cookiejar.MozillaCookieJar,
        http.cookiejar.LWPCookieJar,
    ],
)
def test_set_cookie_wire_order_set_then_revoke_and_revoke_then_set(jar_factory):
    request = httpx.Request("GET", "https://example.com/")

    # Set followed by revocation in the same response must leave the cookie absent
    # and prune empty domain/path buckets.
    set_then_revoke = httpx.Cookies(jar_factory())
    resp1 = httpx.Response(
        200,
        request=request,
        headers=[
            ("Set-Cookie", "sid=new; Path=/"),
            ("Set-Cookie", "sid=dead; Path=/; Max-Age=0"),
        ],
    )
    set_then_revoke.extract_cookies(resp1)
    assert "sid" not in set_then_revoke
    assert set_then_revoke.jar._cookies == {}  # type: ignore[attr-defined]

    # Revocation followed by set in the same response must retain the new value.
    revoke_then_set = httpx.Cookies(jar_factory())
    revoke_then_set.set("sid", "old", domain="example.com", path="/")
    resp2 = httpx.Response(
        200,
        request=request,
        headers=[
            ("Set-Cookie", "sid=dead; Path=/; Max-Age=0"),
            ("Set-Cookie", "sid=fresh; Path=/"),
        ],
    )
    revoke_then_set.extract_cookies(resp2)
    assert revoke_then_set.get("sid", domain="example.com", path="/") == "fresh"


def test_set_cookie2_ignored_when_rfc2965_disabled():
    request = httpx.Request("GET", "https://example.com/")

    # Set-Cookie2 alone is ignored under default policy (rfc2965=False).
    cookies_only_sc2 = httpx.Cookies()
    resp_only_sc2 = httpx.Response(
        200,
        request=request,
        headers=[("Set-Cookie2", 'sc2=1; Version=1; Path="/"')],
    )
    cookies_only_sc2.extract_cookies(resp_only_sc2)
    assert dict(cookies_only_sc2) == {}

    # Single Set-Cookie alongside ignored Set-Cookie2 extracts only Set-Cookie.
    cookies_mixed = httpx.Cookies()
    resp_mixed = httpx.Response(
        200,
        request=request,
        headers=[
            ("Set-Cookie", "sc=1; Path=/"),
            ("Set-Cookie2", 'sc2=2; Version=1; Path="/"'),
        ],
    )
    cookies_mixed.extract_cookies(resp_mixed)
    assert dict(cookies_mixed) == {"sc": "1"}


def test_set_cookie2_rfc2965_wire_order_folded_and_quoted_commas():
    request = httpx.Request("GET", "https://example.com/")
    policy = http.cookiejar.DefaultCookiePolicy(rfc2965=True)

    # Folded comma-separated Set-Cookie2 set-then-revoke honors wire order.
    jar = http.cookiejar.CookieJar(policy=policy)
    cookies = httpx.Cookies(jar)
    resp = httpx.Response(
        200,
        request=request,
        headers=[
            ("Set-Cookie", "legacy=1; Path=/"),
            (
                "Set-Cookie2",
                'sid="new"; Version=1; Path="/", '
                'sid="dead"; Version=1; Path="/"; Max-Age=0',
            ),
            ("Set-Cookie2", 'portcookie="ok"; Version=1; Path="/"; Port="80,443"'),
            ("Set-Cookie2", 'plain="yes"; Version=1; Path="/"'),
        ],
    )
    cookies.extract_cookies(resp)
    assert "sid" not in cookies
    assert cookies.get("legacy") == "1"
    assert cookies.get("portcookie") == "ok"
    assert cookies.get("plain") == "yes"


def test_custom_cookiejar_extract_cookies_override_preserved():
    called = False

    class CustomJar(http.cookiejar.CookieJar):
        def extract_cookies(self, response, request):
            nonlocal called
            called = True
            return super().extract_cookies(response, request)

    jar = CustomJar()
    cookies = httpx.Cookies(jar)
    request = httpx.Request("GET", "https://example.com/")
    response = httpx.Response(
        200, request=request, headers=[("Set-Cookie", "a=1; Path=/")]
    )
    cookies.extract_cookies(response)
    assert called is True
    assert cookies.get("a") == "1"


def test_cookies_delete_and_clear_prune_empty_buckets():
    cookies = httpx.Cookies()
    cookies.set("a", "1", domain="example.com", path="/p1")
    cookies.set("b", "2", domain="example.com", path="/p1")
    cookies.set("c", "3", domain="example.com", path="/p2")

    # Deleting one cookie from a multi-cookie path keeps the path bucket.
    cookies.delete("a", domain="example.com", path="/p1")
    assert "/p1" in cookies.jar._cookies["example.com"]  # type: ignore[attr-defined]

    # Deleting the last cookie in /p1 removes /p1 while keeping /p2.
    cookies.delete("b", domain="example.com", path="/p1")
    assert list(cookies.jar._cookies["example.com"]) == ["/p2"]  # type: ignore[attr-defined]

    # Clearing /p2 leaves no cookies for example.com and removes the domain bucket.
    cookies.clear(domain="example.com", path="/p2")
    assert cookies.jar._cookies == {}  # type: ignore[attr-defined]

    # Deleting by name alone also prunes empty buckets.
    cookies.set("solo", "1", domain="example.org", path="/")
    cookies.delete("solo")
    assert cookies.jar._cookies == {}  # type: ignore[attr-defined]


def test_custom_lockless_and_no_cookies_dict_jar_pruning_safe():
    class NoDictJar(http.cookiejar.CookieJar):
        def __init__(self) -> None:
            pass

        def extract_cookies(self, response, request):
            return None

        def clear(self, domain=None, path=None, name=None):
            return None

    no_dict = httpx.Cookies(NoDictJar())
    req = httpx.Request("GET", "https://example.com/")
    resp = httpx.Response(200, request=req, headers=[("Set-Cookie", "a=1; Path=/")])
    no_dict.extract_cookies(resp)
    no_dict.clear()

    class LocklessJar(http.cookiejar.CookieJar):
        def __init__(self) -> None:
            self._cookies = {"empty.com": {"/": {}}, "non_dict": []}

        def clear(self, domain=None, path=None, name=None):
            return None

    lockless = httpx.Cookies(LocklessJar())
    lockless.clear()
    assert lockless.jar._cookies == {}  # type: ignore[attr-defined]
