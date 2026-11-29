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


def test_valueless_set_cookie_mutable_mapping_and_wire_serialization() -> None:
    response = httpx.Response(
        200,
        headers=[
            ("Set-Cookie", "a=1; Path=/"),
            ("Set-Cookie", "flagonly; Path=/"),
        ],
        request=httpx.Request("GET", "https://example.com/"),
    )
    cookies = response.cookies

    assert len(cookies) == 2
    assert list(cookies) == ["a", "flagonly"]
    assert "flagonly" in cookies
    assert cookies["flagonly"] == ""
    assert cookies.get("flagonly") == ""
    assert cookies.get("flagonly", "MISS") == ""
    assert cookies.get("missing") is None
    assert cookies.get("missing", "MISS") == "MISS"
    with pytest.raises(KeyError):
        _ = cookies["missing"]

    assert dict(cookies) == {"a": "1", "flagonly": ""}
    assert list(cookies.items()) == [("a", "1"), ("flagonly", "")]
    assert list(cookies.values()) == ["1", ""]

    copied = httpx.Cookies(dict(cookies))
    assert copied["flagonly"] == ""

    # Underlying Cookie.value stays None so wire serialization remains `flagonly`
    assert {c.name: c.value for c in cookies.jar} == {"a": "1", "flagonly": None}

    seen_cookie_headers: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_cookie_headers.append(request.headers.get("cookie"))
        if request.url.path == "/set":
            return httpx.Response(200, headers=[("Set-Cookie", "flagonly; Path=/")])
        return httpx.Response(200, text="ok")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        r1 = client.get("https://example.com/set")
        assert r1.cookies["flagonly"] == ""
        assert client.cookies["flagonly"] == ""
        assert dict(client.cookies) == {"flagonly": ""}
        r2 = client.get("https://example.com/next")
        assert r2.status_code == 200

    assert seen_cookie_headers == [None, "flagonly"]


def test_valueless_cookies_conflict_and_qualified_lookup() -> None:
    cookies = httpx.Cookies()
    for host in ("a.example", "b.example"):
        resp = httpx.Response(
            200,
            headers=[("Set-Cookie", "flag; Path=/")],
            request=httpx.Request("GET", f"https://{host}/"),
        )
        cookies.extract_cookies(resp)

    with pytest.raises(httpx.CookieConflict, match="flag"):
        cookies.get("flag")
    with pytest.raises(httpx.CookieConflict, match="flag"):
        _ = cookies["flag"]

    assert cookies.get("flag", domain="a.example") == ""
    assert cookies.get("flag", domain="b.example") == ""

    # Mixed valueless + valued cookies with same name also raise CookieConflict
    mixed = httpx.Cookies()
    mixed.extract_cookies(
        httpx.Response(
            200,
            headers=[("Set-Cookie", "dup; Path=/")],
            request=httpx.Request("GET", "https://a.example/"),
        )
    )
    mixed.extract_cookies(
        httpx.Response(
            200,
            headers=[("Set-Cookie", "dup=val; Path=/")],
            request=httpx.Request("GET", "https://b.example/"),
        )
    )
    with pytest.raises(httpx.CookieConflict, match="dup"):
        mixed.get("dup")
    assert mixed.get("dup", domain="a.example") == ""
    assert mixed.get("dup", domain="b.example") == "val"


@pytest.mark.anyio
async def test_async_valueless_cookie_mapping_and_wire_serialization() -> None:
    seen_cookie_headers: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_cookie_headers.append(request.headers.get("cookie"))
        if request.url.path == "/set":
            return httpx.Response(200, headers=[("Set-Cookie", "flagonly; Path=/")])
        return httpx.Response(200, text="ok")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        r1 = await client.get("https://example.com/set")
        assert "flagonly" in r1.cookies
        assert r1.cookies["flagonly"] == ""
        assert dict(client.cookies) == {"flagonly": ""}
        r2 = await client.get("https://example.com/next")
        assert r2.status_code == 200

    assert seen_cookie_headers == [None, "flagonly"]
