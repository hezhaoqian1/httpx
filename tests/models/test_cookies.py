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


def test_cookie_name_value_validation_and_scoping() -> None:
    from httpx._models import _filter_domainless_cookies, _scope_cookies_for_url

    cookies = httpx.Cookies()
    for bad_name in ("", "bad name", "a;b", "a\r\nb", "a=b"):
        with pytest.raises(ValueError, match="Invalid cookie name"):
            cookies.set(bad_name, "v")
    with pytest.raises(TypeError, match="Cookie name must be str"):
        cookies.set(123, "v")  # type: ignore[arg-type]

    for bad_val in ("secret; Evil=1", "secret\r\nX-Inject: 1", "secret\x00nul"):
        with pytest.raises(ValueError, match="Invalid cookie value") as exc_info:
            cookies.set("sid", bad_val)
        assert "secret" not in str(exc_info.value)
    with pytest.raises(TypeError, match="Cookie value must be str"):
        cookies.set("sid", 123)  # type: ignore[arg-type]

    # _scope_cookies_for_url across empty, dict, list, Cookies, IPv6, localhost
    assert _scope_cookies_for_url(None, "https://example.com") is None
    assert _scope_cookies_for_url({}, "https://example.com") == {}

    scoped_dict = _scope_cookies_for_url({"a": "1"}, "https://example.com/p")
    assert isinstance(scoped_dict, httpx.Cookies)
    c_dict = list(scoped_dict.jar)[0]
    assert c_dict.domain == "example.com"
    assert c_dict.secure is True

    scoped_list = _scope_cookies_for_url([("b", "2")], "http://localhost/p")
    assert isinstance(scoped_list, httpx.Cookies)
    c_list = list(scoped_list.jar)[0]
    assert c_list.domain == "localhost.local"
    assert c_list.secure is False

    scoped_v6 = _scope_cookies_for_url({"v": "6"}, "https://[2001:0db8::0001]/")
    assert isinstance(scoped_v6, httpx.Cookies)
    assert list(scoped_v6.jar)[0].domain == "[2001:db8::1]"

    scoped_rel = _scope_cookies_for_url({"r": "1"}, "/relative")
    assert isinstance(scoped_rel, httpx.Cookies)
    assert list(scoped_rel.jar)[0].domain == ""

    mixed = httpx.Cookies()
    mixed.set("dl", "1")
    mixed.set("sc", "2", domain="keep.example.com")
    scoped_mixed = _scope_cookies_for_url(mixed, "https://origin.example.com")
    assert {c.name: c.domain for c in scoped_mixed.jar} == {
        "dl": "origin.example.com",
        "sc": "keep.example.com",
    }
    # Already-scoped jar returns unchanged
    assert (
        _scope_cookies_for_url(scoped_mixed, "https://other.example.com")
        is scoped_mixed
    )

    # _filter_domainless_cookies: mixed, all-domainless, and none-domainless
    filtered_mixed = _filter_domainless_cookies(mixed)
    assert filtered_mixed is not None
    assert [c.name for c in filtered_mixed.jar] == ["sc"]

    only_dl = httpx.Cookies({"dl": "1"})
    assert _filter_domainless_cookies(only_dl) is None
    assert _filter_domainless_cookies(scoped_mixed) is scoped_mixed
