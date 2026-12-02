from __future__ import annotations

import threading
import types
import typing
from http.cookiejar import Cookie, CookieJar

import pytest

import httpx
import httpx._models as _models
from httpx._models import Cookies, _scope_cookies_for_url, _StrictCookieJar


class _SubStr(str):
    def lower(self) -> str:
        return "lowered.example"


def test_pr59b_cookies_init_scope_and_set_exact_cookie_parity() -> None:
    # Exact 17-attribute parity with stdlib Cookie.__init__.
    expected_cookie = Cookie(
        version=0,
        name="sid",
        value="abc",
        port=None,
        port_specified=False,
        domain="",
        domain_specified=False,
        domain_initial_dot=False,
        path="/",
        path_specified=True,
        secure=False,
        expires=None,
        discard=True,
        comment=None,
        comment_url=None,
        rest={"HttpOnly": ""},
        rfc2109=False,
    )

    c_dict = Cookies({"sid": "abc", "theme": "dark"})
    assert isinstance(c_dict.jar, _StrictCookieJar)
    assert c_dict.jar._extracting_host_local is None
    stored = next(c for c in c_dict.jar if c.name == "sid")
    assert stored.__dict__ == expected_cookie.__dict__
    assert c_dict["theme"] == "dark"

    # Empty dict/list keep jar empty (no empty domain bucket created).
    c_empty_dict = Cookies({})
    c_empty_list = Cookies([])
    assert not c_empty_dict
    assert not c_empty_list
    assert c_empty_dict.jar.__dict__["_cookies"] == {}
    assert c_empty_list.jar.__dict__["_cookies"] == {}

    # Custom Mapping and list (including duplicates and non-tuple 2-element items).
    c_map = Cookies(types.MappingProxyType({"a": "1", "b": "2"}))
    assert dict(c_map) == {"a": "1", "b": "2"}
    c_list = Cookies([("a", "1"), ("a", "2"), ["b", "3"]])  # type: ignore[list-item]
    assert dict(c_list) == {"a": "2", "b": "3"}

    # _scope_cookies_for_url on dict, custom Mapping, and list (with & without host).
    scoped_https = _scope_cookies_for_url(
        {"sid": "v1"}, httpx.URL("https://example.com/p")
    )
    assert isinstance(scoped_https, Cookies)
    sc = next(iter(scoped_https.jar))
    assert (sc.domain, sc.path, sc.secure, sc.get_nonstandard_attr("_httpx_host")) == (
        "example.com",
        "/",
        True,
        "example.com",
    )

    scoped_rel = _scope_cookies_for_url([("k", "v")], httpx.URL("/relative"))
    assert isinstance(scoped_rel, Cookies)
    rc = next(iter(scoped_rel.jar))
    assert (rc.domain, rc.secure, rc.get_nonstandard_attr("_httpx_host")) == (
        "",
        False,
        None,
    )

    scoped_map = _scope_cookies_for_url(
        types.MappingProxyType({"m": "1"}), httpx.URL("http://example.com/")
    )
    assert isinstance(scoped_map, Cookies)
    assert scoped_map["m"] == "1"

    # Empty / non-cookie inputs through _scope_cookies_for_url short-circuit cleanly.
    assert _scope_cookies_for_url({}, "https://example.com/") == {}
    assert _scope_cookies_for_url([], "https://example.com/") == []
    assert (
        _scope_cookies_for_url(typing.cast(typing.Any, 123), "https://example.com/")
        == 123
    )


def test_pr59b_validation_and_subclass_monkeypatch_guards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Security & type validation still enforced on every fast path.
    with pytest.raises(ValueError):
        Cookies({"bad": "v; injected=1"})
    with pytest.raises(ValueError):
        Cookies([("bad\r\n", "v")])
    with pytest.raises(TypeError):
        Cookies({123: "v"})  # type: ignore[dict-item]
    with pytest.raises(TypeError):
        Cookies({"k": 123})  # type: ignore[dict-item]
    with pytest.raises(ValueError):
        _scope_cookies_for_url({"k": "a\nb"}, "https://example.com/")

    # Cookies.set preserves str-subclass normalization and type errors.
    c = Cookies()
    c.set("k1", "v1")
    c.set("k2", "v2", domain="EXAMPLE.COM", path="/api")
    c.set("k3", "v3", domain=_SubStr(""))
    assert c.get("k1") == "v1"
    assert c.get("k2", domain="example.com", path="/api") == "v2"
    assert c.get("k3", domain="lowered.example") == "v3"
    with pytest.raises(TypeError):
        c.set("k", "v", domain=None)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        c.set("k", "v", path=123)  # type: ignore[arg-type]

    # Subclass overriding Cookies.set() uses fallback for dict and list init.
    recorded: list[tuple[str, str]] = []

    class _RecordingCookies(Cookies):
        def set(self, name: str, value: str, domain: str = "", path: str = "/") -> None:
            recorded.append((name, value))
            super().set(name, value, domain=domain, path=path)

    rc_dict = _RecordingCookies({"a": "1"})
    rc_list = _RecordingCookies([("b", "2"), ["c", "3"]])  # type: ignore[list-item]
    assert rc_dict["a"] == "1"
    assert dict(rc_list) == {"b": "2", "c": "3"}
    assert recorded == [("a", "1"), ("b", "2"), ("c", "3")]

    # Subclass of _StrictCookieJar hits super().set_cookie fallback.
    class _SubJar(_StrictCookieJar):
        pass

    sub_jar = _SubJar()
    sub_c = Cookies(sub_jar)
    sub_c.set("sub", "ok")
    assert sub_c["sub"] == "ok"

    # Monkeypatching httpx._models.Cookie hits Cookie(...) fallback.
    cookie_calls: list[str] = []
    orig_cookie = Cookie

    def _spy_cookie(*args: typing.Any, **kwargs: typing.Any) -> Cookie:
        cookie_calls.append(kwargs["name"])
        return orig_cookie(*args, **kwargs)

    monkeypatch.setattr(_models, "Cookie", _spy_cookie)
    c_spy = Cookies({"m": "1"})
    assert c_spy["m"] == "1"
    assert cookie_calls == ["m"]
    monkeypatch.undo()

    # Monkeypatching CookieJar.set_cookie hits fallback in _scope_cookies_for_url & set.
    jar_calls: list[str] = []
    orig_jar_set = CookieJar.set_cookie

    def _spy_jar_set(self: CookieJar, cookie: Cookie) -> None:
        jar_calls.append(cookie.name)
        orig_jar_set(self, cookie)

    monkeypatch.setattr(CookieJar, "set_cookie", _spy_jar_set)
    scoped_fb = _scope_cookies_for_url({"fb": "1"}, "https://example.com/")
    assert isinstance(scoped_fb, Cookies)
    assert scoped_fb["fb"] == "1"
    assert jar_calls == ["fb"]

    # _scope_cookies_for_url with non-empty iterator yielding 0 items (edge coverage).
    class _EmptyTruthyMap(typing.Mapping[str, str]):
        def __bool__(self) -> bool:
            return True

        def __getitem__(self, key: str) -> str:  # pragma: no cover
            raise KeyError(key)

        def __iter__(self) -> typing.Iterator[str]:
            return iter(())

        def __len__(self) -> int:  # pragma: no cover
            return 0

    monkeypatch.undo()
    scoped_empty_truthy = _scope_cookies_for_url(
        _EmptyTruthyMap(), "https://example.com/"
    )
    assert isinstance(scoped_empty_truthy, Cookies)
    assert not scoped_empty_truthy


def test_pr59b_lazy_extracting_host_and_concurrent_set_cookie_isolation() -> None:
    # clear() before any extract_cookies() keeps _extracting_host_local as None.
    c = Cookies({"a": "1"})
    assert isinstance(c.jar, _StrictCookieJar)
    c.clear()
    assert c.jar._extracting_host_local is None

    # Direct property access lazily initializes _extracting_host_local (PR-36G compat).
    local_obj = c.jar._extracting_host
    assert c.jar._extracting_host_local is local_obj
    assert c.jar._extracting_host is local_obj

    # Plain HTTP fallback extract_cookies() still blocks Secure cookie overwrite,
    # while concurrent direct set_cookie() on another thread is NOT blocked.
    c2 = Cookies()
    assert isinstance(c2.jar, _StrictCookieJar)
    https_req = httpx.Request("GET", "https://example.com/")
    https_resp = httpx.Response(
        200,
        headers={"Set-Cookie": "auth=secret; Path=/; Secure"},
        request=https_req,
    )
    c2.extract_cookies(https_resp)
    assert c2["auth"] == "secret"

    entered = threading.Event()
    release = threading.Event()

    class _SlowCompatResp(Cookies._CookieCompatResponse):
        def info(self) -> typing.Any:
            entered.set()
            release.wait(timeout=5.0)
            return super().info()

    http_req = httpx.Request("GET", "http://example.com/")
    http_resp = httpx.Response(
        200,
        headers={"Set-Cookie": "auth=spoofed; Path=/"},
        request=http_req,
    )
    orig_extract = c2.jar.extract_cookies

    def _run_http_extract() -> None:
        orig_extract(_SlowCompatResp(http_resp), Cookies._CookieCompatRequest(http_req))

    t = threading.Thread(target=_run_http_extract)
    t.start()
    assert entered.wait(timeout=5.0)
    assert c2.jar._extracting_host_local is not None

    # Direct set_cookie() on a separate thread is unaffected by Thread 1's HTTP extract.
    c2.set("other", "ok", domain="example.com", path="/")
    assert c2.get("other", domain="example.com") == "ok"

    release.set()
    t.join(timeout=5.0)
    assert c2.get("auth", domain="example.com") == "secret"


@pytest.mark.anyio
async def test_pr59b_sync_async_client_base_url_cookies_parity() -> None:
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("Cookie"))
        return httpx.Response(200, text="ok")

    cookies = {"session": "abc123", "theme": "dark"}
    with httpx.Client(
        base_url="https://example.com",
        cookies=cookies,
        transport=httpx.MockTransport(handler),
    ) as client:
        assert client.get("/v1").status_code == 200
        assert client.get("https://other.example/v1").status_code == 200

    async with httpx.AsyncClient(
        base_url="https://example.com",
        cookies=cookies,
        transport=httpx.MockTransport(handler),
    ) as async_client:
        assert (await async_client.get("/v1")).status_code == 200
        assert (await async_client.get("https://other.example/v1")).status_code == 200

    assert seen[0] == seen[2]
    assert (
        seen[0] is not None and "session=abc123" in seen[0] and "theme=dark" in seen[0]
    )
    assert seen[1] is None and seen[3] is None
