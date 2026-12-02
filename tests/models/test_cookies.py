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
    "bad_domain",
    [
        "example.com\r\n.evil.com\tTRUE\t/\tFALSE\t0\tinjected\tpwn",
        "example.com\n.evil.com",
        "example.com\t.evil.com",
        "example.com\x00",
        "example.com evil.com",
        "example.com;Path=/",
    ],
)
def test_cookies_set_rejects_invalid_domain(bad_domain: str) -> None:
    cookies = httpx.Cookies()
    with pytest.raises(ValueError, match="Invalid cookie domain"):
        cookies.set("session", "abc", domain=bad_domain)
    assert len(cookies) == 0


@pytest.mark.parametrize(
    "bad_path",
    ["/a\r\n", "/a\tb", "/a\x00b", "/a\x7fb", "/a;Domain=.evil.com"],
)
def test_cookies_set_rejects_invalid_path(bad_path: str) -> None:
    cookies = httpx.Cookies()
    with pytest.raises(ValueError, match="Invalid cookie path"):
        cookies.set("session", "abc", domain="example.com", path=bad_path)
    assert len(cookies) == 0


def test_cookies_set_validates_domain_and_path_types() -> None:
    class _AlwaysEq:
        def __eq__(self, other: object) -> bool:
            return True  # pragma: no cover

        def __bool__(self) -> bool:
            raise AssertionError("__bool__ must not run")  # pragma: no cover

    class _MyStr(str):
        pass

    cookies = httpx.Cookies()
    with pytest.raises(TypeError, match="Cookie domain must be str"):
        cookies.set("x", "1", domain=_AlwaysEq())  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="Cookie path must be str"):
        cookies.set("x", "1", path=_AlwaysEq())  # type: ignore[arg-type]

    cookies.set("ok", "1", domain=_MyStr("example.org"), path=_MyStr("/"))
    cookies.set("ok2", "2", domain="example.org", path="/with space")
    assert cookies.get("ok", domain="example.org", path="/") == "1"
    assert cookies.get("ok2", domain="example.org", path="/with space") == "2"


def test_cookies_get_delete_clear_validate_domain_and_path_types() -> None:
    cookies = httpx.Cookies()
    cookies.set("a", "1", domain="example.org", path="/")

    for bad in (123, b"/"):
        with pytest.raises(TypeError, match="Cookie domain must be str"):
            cookies.get("a", domain=bad)  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="Cookie path must be str"):
            cookies.get("a", path=bad)  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="Cookie domain must be str"):
            cookies.delete("a", domain=bad)  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="Cookie path must be str"):
            cookies.delete("a", path=bad)  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="Cookie domain must be str"):
            cookies.clear(domain=bad)  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="Cookie path must be str"):
            cookies.clear(domain="example.org", path=bad)  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="Cookie path must be str"):
            cookies.clear(path=bad)  # type: ignore[arg-type]

    # Mapping.get(non_str_key) still returns default without raising TypeError.
    assert cookies.get(123) is None  # type: ignore[arg-type]
    cookies.delete("a", domain="example.org", path="/")
    assert cookies.get("a") is None
    cookies.set("b", "2", domain="example.org", path="/")
    cookies.clear(domain="example.org", path="/")
    assert cookies.get("b") is None
