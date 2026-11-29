from __future__ import annotations

import pytest

import httpx


def test_pr39b_valueless_set_cookie_mutable_mapping_and_wire_serialization() -> None:
    resp = httpx.Response(
        200,
        headers=[
            ("Set-Cookie", "a=1; Path=/"),
            ("Set-Cookie", "flagonly; Path=/"),
        ],
        request=httpx.Request("GET", "https://example.com/"),
    )
    ck = resp.cookies

    assert len(ck) == 2
    assert list(ck) == ["a", "flagonly"]
    assert "flagonly" in ck
    assert ck["flagonly"] == ""
    assert ck.get("flagonly") == ""
    assert ck.get("flagonly", "MISS") == ""
    assert ck.get("missing") is None
    assert ck.get("missing", "MISS") == "MISS"
    with pytest.raises(KeyError):
        _ = ck["missing"]

    assert dict(ck) == {"a": "1", "flagonly": ""}
    assert list(ck.items()) == [("a", "1"), ("flagonly", "")]
    assert list(ck.values()) == ["1", ""]

    # Copying via dict(resp.cookies) succeeds cleanly
    copied = httpx.Cookies(dict(ck))
    assert copied["flagonly"] == ""

    # Underlying Cookie.value remains None so wire serialization stays `flagonly`
    raw_cookies = {c.name: c.value for c in ck.jar}
    assert raw_cookies == {"a": "1", "flagonly": None}

    seen_cookie_headers: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_cookie_headers.append(request.headers.get("cookie"))
        if request.url.path == "/set":
            return httpx.Response(
                200,
                headers=[("Set-Cookie", "flagonly; Path=/")],
            )
        return httpx.Response(200, text="ok")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        r1 = client.get("https://example.com/set")
        assert r1.cookies["flagonly"] == ""
        assert client.cookies["flagonly"] == ""
        assert dict(client.cookies) == {"flagonly": ""}
        r2 = client.get("https://example.com/next")
        assert r2.status_code == 200

    assert seen_cookie_headers == [None, "flagonly"]


def test_pr39b_valueless_cookies_raise_cookie_conflict_on_ambiguous_lookup() -> None:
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

    # Domain-qualified lookup resolves unambiguously to ""
    assert cookies.get("flag", domain="a.example") == ""
    assert cookies.get("flag", domain="b.example") == ""

    # Mixing a valueless cookie and a valued cookie of the same name also conflicts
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
async def test_pr39b_async_client_valueless_cookie_parity() -> None:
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
