from __future__ import annotations

import http.cookiejar
import pathlib

import pytest

import httpx


@pytest.mark.parametrize(
    "bad_domain",
    [
        "example.com\r\n.evil.com\tTRUE\t/\tFALSE\t0\tinjected\tpwn",
        "example.com\n.evil.com",
        "example.com\r.evil.com",
        "example.com\t.evil.com",
        "example.com\x00.evil.com",
        "example.com\x7f",
        "example.com evil.com",
        "example.com;Path=/",
        "bücher.example\r\n.evil.com",
    ],
)
def test_pr64a_cookies_set_rejects_control_ws_and_semicolon_in_domain(
    bad_domain: str, tmp_path: pathlib.Path
) -> None:
    jar = http.cookiejar.MozillaCookieJar(str(tmp_path / "cookies.txt"))
    cookies = httpx.Cookies(jar)
    with pytest.raises(ValueError, match="Invalid cookie domain"):
        cookies.set("session", "abc", domain=bad_domain)
    assert len(cookies) == 0


@pytest.mark.parametrize(
    "bad_path",
    [
        "/a\r\n",
        "/a\nb",
        "/a\rb",
        "/a\tb",
        "/a\x00b",
        "/a\x1fb",
        "/a\x7fb",
        "/a;Domain=.evil.com",
    ],
)
def test_pr64a_cookies_set_rejects_control_and_semicolon_in_path(
    bad_path: str,
) -> None:
    cookies = httpx.Cookies()
    with pytest.raises(ValueError, match="Invalid cookie path"):
        cookies.set("session", "abc", domain="example.com", path=bad_path)
    assert len(cookies) == 0


def test_pr64a_cookies_set_preserves_valid_domains_paths_and_type_checks() -> None:
    cookies = httpx.Cookies()
    cookies.set("a", "1")
    cookies.set("b", "2", domain="example.com", path="/app/v1")
    cookies.set("c", "3", domain=".example.com", path="")
    cookies.set("d", "4", domain="::1", path="/with space")
    cookies.set("e", "5", domain="bücher.example", path="/")
    cookies.set("f", "6", domain="http://blah.com", path="/")

    assert cookies.get("a") == "1"
    assert cookies.get("b", domain="example.com", path="/app/v1") == "2"
    assert cookies.get("c", domain=".example.com", path="") == "3"
    assert cookies.get("d", domain="[::1]", path="/with space") == "4"
    assert cookies.get("e", domain="xn--bcher-kva.example", path="/") == "5"
    assert cookies.get("f", domain="http://blah.com", path="/") == "6"

    with pytest.raises(TypeError, match="Cookie domain must be str"):
        cookies.set("x", "1", domain=123)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="Cookie path must be str"):
        cookies.set("x", "1", path=123)  # type: ignore[arg-type]

    class _AlwaysEq:
        def __eq__(self, other: object) -> bool:
            return True  # pragma: no cover

        def __bool__(self) -> bool:
            raise AssertionError("__bool__ must not run on non-str")  # pragma: no cover

    with pytest.raises(TypeError, match="Cookie path must be str"):
        cookies.set("x", "1", path=_AlwaysEq())  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="Cookie domain must be str"):
        cookies.set("x", "1", domain=_AlwaysEq())  # type: ignore[arg-type]

    class _MyStr(str):
        pass

    cookies.set("sub", "ok", domain=_MyStr("example.org"), path=_MyStr("/"))
    assert cookies.get("sub", domain="example.org", path="/") == "ok"
    with pytest.raises(ValueError, match="Invalid cookie path"):
        cookies.set("sub2", "ok", path=_MyStr("/a\n"))


@pytest.mark.anyio
async def test_pr64a_sync_async_client_cookies_set_parity() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200)  # pragma: no cover

    with httpx.Client(transport=httpx.MockTransport(handler)) as sync_client:
        with pytest.raises(ValueError, match="Invalid cookie domain"):
            sync_client.cookies.set("sid", "1", domain="example.com\r\n.evil.com")
        with pytest.raises(ValueError, match="Invalid cookie path"):
            sync_client.cookies.set("sid", "1", domain="example.com", path="/a\r\n")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler)
    ) as async_client:
        with pytest.raises(ValueError, match="Invalid cookie domain"):
            async_client.cookies.set("sid", "1", domain="example.com\r\n.evil.com")
        with pytest.raises(ValueError, match="Invalid cookie path"):
            async_client.cookies.set("sid", "1", domain="example.com", path="/a\r\n")
