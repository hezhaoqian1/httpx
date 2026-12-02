from __future__ import annotations

import asyncio
import typing
from http.cookiejar import CookieJar

import pytest

import httpx
from httpx._urlparse import MAX_URL_LENGTH


class _StrSubclass(str):
    pass


class _DictSubclass(dict[str, str]):
    pass


class _HeadersSubclass(httpx.Headers):
    pass


class _URLSubclass(httpx.URL):
    pass


def test_pr57f_headers_update_ascii_dict_fastpath_and_invariants() -> None:
    # 1. No-collision ASCII dict update preserves cached encoding
    h = httpx.Headers({"Accept": "*/*"})
    assert h.encoding == "ascii"
    h.update({"X-Trace": "t1", "X-Id": "42"})
    assert h["accept"] == "*/*"
    assert h["x-trace"] == "t1"
    assert h["x-id"] == "42"
    assert h.encoding == "ascii"

    # 2. Collision with mixed-case duplicate keys inside same dict
    h2 = httpx.Headers({"X-A": "old", "Keep": "yes"})
    h2.update({"x-a": "new1", "X-A": "new2"})
    assert h2.get_list("x-a") == ["new1", "new2"]
    assert h2["keep"] == "yes"

    # 3. Replacing sole non-ASCII implicit header with ASCII resets _encoding to ascii
    h_nonascii = httpx.Headers([(b"x-note", "caf\xe9".encode("iso-8859-1"))])
    assert h_nonascii.encoding == "iso-8859-1"
    h_nonascii.update({"X-Note": "plain"})
    assert h_nonascii["x-note"] == "plain"
    assert h_nonascii.encoding == "ascii"

    # 4. Explicit utf-8 encoding preserved on collision; explicit utf-16 falls back
    h_utf8 = httpx.Headers({"X-A": "1"}, encoding="utf-8")
    h_utf8.update({"X-A": "2"})
    assert h_utf8.encoding == "utf-8"
    assert h_utf8["x-a"] == "2"

    h_utf16 = httpx.Headers({"X-A": "1"}, encoding="utf-16")
    h_utf16.update({"X-B": "2"})
    assert h_utf16["x-a"] == "1"
    assert h_utf16["x-b"] == "2"

    # 5. Non-ASCII value, lone surrogate, str subclass, non-str value, dict/Headers sub
    with pytest.raises(UnicodeEncodeError):
        httpx.Headers({"X-A": "1"}).update({"X-Uni": "caf\xe9"})

    h_u = httpx.Headers({"X-A": "1"}, encoding="utf-8")
    h_u.update({"X-Uni": "caf\xe9"})
    assert h_u["x-uni"] == "caf\xe9"

    with pytest.raises(UnicodeEncodeError):
        httpx.Headers().update({"X-Bad": "\ud800"})

    h_sub = httpx.Headers()
    sub_headers: dict[str, str] = {_StrSubclass("X-Sub"): _StrSubclass("val")}
    h_sub.update(sub_headers)
    assert h_sub["x-sub"] == "val"

    h_dict_sub = httpx.Headers()
    h_dict_sub.update(_DictSubclass({"X-D": "1"}))
    assert h_dict_sub["x-d"] == "1"

    h_cls_sub = _HeadersSubclass({"X-Base": "1"})
    h_cls_sub.update({"X-Add": "2"})
    assert h_cls_sub["x-add"] == "2"

    with pytest.raises(TypeError):
        httpx.Headers().update(typing.cast(typing.Any, {"X-Bad": 123}))


def test_pr57f_url_init_and_copy_with_params_dict_parity() -> None:
    base = httpx.URL("https://api.example.com/v1/items?old=1#frag")

    # 1. URL.copy_with(params=dict) & URL(url, params=dict) exact parity
    u_copy = base.copy_with(params={"a": "1", "b": "hello world"})
    assert str(u_copy) == "https://api.example.com/v1/items?a=1&b=hello+world#frag"

    u_init = httpx.URL(base, params={"a": "1", "b": "hello world"})
    assert u_init == u_copy

    u_str_init = httpx.URL(
        "https://api.example.com/v1/items", params={"a": "1", "b": "2"}
    )
    assert str(u_str_init) == "https://api.example.com/v1/items?a=1&b=2"

    # 2. Empty dict clears query without trailing '?'
    assert str(base.copy_with(params={})) == "https://api.example.com/v1/items#frag"
    assert str(httpx.URL(base, params={})) == "https://api.example.com/v1/items#frag"

    # 3. Non-str / list / str-subclass values fall back cleanly to QueryParams
    assert (
        str(base.copy_with(params={"n": 1, "b": True, "l": ["x", "y"]}))
        == "https://api.example.com/v1/items?n=1&b=true&l=x&l=y#frag"
    )
    assert (
        str(httpx.URL(base, params={"n": 1, "s": _StrSubclass("ok")}))
        == "https://api.example.com/v1/items?n=1&s=ok#frag"
    )
    assert (
        str(httpx.URL(base, params=httpx.QueryParams({"q": "1"})))
        == "https://api.example.com/v1/items?q=1#frag"
    )
    assert str(httpx.URL(base, params=None)) == "https://api.example.com/v1/items#frag"
    assert (
        str(httpx.URL(base, params=[("k", "v")]))
        == "https://api.example.com/v1/items?k=v#frag"
    )
    assert (
        str(httpx.URL(_URLSubclass("https://api.example.com/v1"), params={"a": "1"}))
        == "https://api.example.com/v1?a=1"
    )

    # 4. Security & validation invariants (MAX_URL_LENGTH, surrogates, conflicts)
    huge_params = {"k": "a" * (MAX_URL_LENGTH + 1)}
    with pytest.raises(httpx.InvalidURL, match="too long"):
        base.copy_with(params=huge_params)
    with pytest.raises(httpx.InvalidURL, match="too long"):
        httpx.URL(base, params=huge_params)
    with pytest.raises(httpx.InvalidURL):
        base.copy_with(params={"bad": "\ud800"})
    with pytest.raises(httpx.InvalidURL):
        httpx.URL(base, params={"bad": "\ud800"})
    with pytest.raises(ValueError, match="Cannot specify both"):
        httpx.URL(base, params={"a": "1"}, query=b"b=2")


def test_pr57f_client_build_request_redirects_and_sync_async_parity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Response.has_redirect_location across all 5 redirect codes & 200
    for status in (301, 302, 303, 307, 308):
        assert httpx.Response(
            status, headers={"Location": "/next"}
        ).has_redirect_location
        assert not httpx.Response(status).has_redirect_location
    assert not httpx.Response(
        200, headers={"Location": "/ignored"}
    ).has_redirect_location

    # 2. BaseClient.build_request: PR-44U empty query, /.well-known, params, cookies
    with httpx.Client(
        base_url="https://api.example.com/.well-known/?", trust_env=False
    ) as c:
        r_empty_q = c.build_request("GET", "/openid")
        assert str(r_empty_q.url) == "https://api.example.com/.well-known/openid?"
        assert r_empty_q.headers["host"] == "api.example.com"

        r_post = c.build_request("post", "/submit", headers={"X-A": "1"})
        assert r_post.method == "POST"
        assert r_post.headers["content-length"] == "0"
        assert r_post.headers["x-a"] == "1"

        r_params = c.build_request("GET", "/items", params={"a": "1"})
        assert str(r_params.url) == "https://api.example.com/.well-known/items?a=1"

        r_params_int = c.build_request("GET", "/items", params={"n": 2})
        assert str(r_params_int.url) == "https://api.example.com/.well-known/items?n=2"

        r_params_empty = c.build_request("GET", "/items", params={})
        assert str(r_params_empty.url) == "https://api.example.com/.well-known/items"

        # Unsafe path char falls back cleanly to _merge_url quoting
        r_space = c.build_request("GET", "/hello world")
        assert str(r_space.url) == "https://api.example.com/.well-known/hello%20world?"

        # Caller-owned extensions (both with and without timeout) must NOT be mutated
        caller_ext: dict[str, typing.Any] = {
            "timeout": {"connect": 1.0, "read": 1.0, "write": 1.0, "pool": 1.0}
        }
        r_ext = c.build_request("GET", "/ext", extensions=caller_ext)
        assert r_ext.extensions is not caller_ext
        r_ext.extensions["custom"] = True
        assert "custom" not in caller_ext

        caller_ext_no_to: dict[str, typing.Any] = {"trace": "ok"}
        r_ext2 = c.build_request("GET", "/ext2", extensions=caller_ext_no_to)
        assert r_ext2.extensions["trace"] == "ok"
        assert "timeout" in r_ext2.extensions
        assert "timeout" not in caller_ext_no_to

        # Oversized query raises InvalidURL
        with pytest.raises(httpx.InvalidURL, match="too long"):
            c.build_request("GET", "/items", params={"k": "x" * (MAX_URL_LENGTH + 1)})

        # Cookie-bearing fast-constructed Request attaches Cookie header
        c.cookies.set("sid", "abc", domain="api.example.com", path="/")
        r_ck = c.build_request("GET", "/items")
        assert r_ck.headers["cookie"] == "sid=abc"

    # 3. Subclass _set_timeout override, monkeypatched Request.__init__, pre-filled
    #    response.history reset, and Sync/Async redirect + hook parity
    timeout_calls: list[str] = []

    class _CustomSyncClient(httpx.Client):
        def _set_timeout(self, request: httpx.Request) -> None:
            timeout_calls.append(f"sync:{request.url.path}")
            super()._set_timeout(request)

    class _CustomAsyncClient(httpx.AsyncClient):
        def _set_timeout(self, request: httpx.Request) -> None:
            timeout_calls.append(f"async:{request.url.path}")
            super()._set_timeout(request)

    def _transport_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/redir":
            return httpx.Response(302, headers={"Location": "/final"})
        # Return a Response with stale pre-populated history to verify reset when empty
        resp = httpx.Response(200, content=b"ok")
        resp.history = [httpx.Response(301)]
        return resp

    sync_hooks_fired: list[str] = []
    async_hooks_fired: list[str] = []

    def _sync_req_hook(req: httpx.Request) -> None:
        sync_hooks_fired.append(f"req:{req.url.path}")

    def _sync_resp_hook(resp: httpx.Response) -> None:
        sync_hooks_fired.append(f"resp:{resp.status_code}")

    async def _async_req_hook(req: httpx.Request) -> None:
        async_hooks_fired.append(f"req:{req.url.path}")

    async def _async_resp_hook(resp: httpx.Response) -> None:
        async_hooks_fired.append(f"resp:{resp.status_code}")

    with _CustomSyncClient(
        base_url="https://api.example.com",
        transport=httpx.MockTransport(_transport_handler),
        event_hooks={"request": [_sync_req_hook], "response": [_sync_resp_hook]},
        follow_redirects=True,
        trust_env=False,
    ) as sc:
        r_plain = sc.get("/final")
        assert r_plain.history == []
        r_redir = sc.get("/redir")
        assert len(r_redir.history) == 1
        assert r_redir.history[0].status_code == 302
        # Request built manually without timeout extension still gets timeout populated
        manual_req = httpx.Request("GET", "https://api.example.com/final")
        sc.send(manual_req)
        assert "timeout" in manual_req.extensions

    async def _run_async() -> None:
        async with _CustomAsyncClient(
            base_url="https://api.example.com",
            transport=httpx.MockTransport(_transport_handler),
            event_hooks={
                "request": [_async_req_hook],
                "response": [_async_resp_hook],
            },
            follow_redirects=True,
            trust_env=False,
        ) as ac:
            r_plain_a = await ac.get("/final")
            assert r_plain_a.history == []
            r_redir_a = await ac.get("/redir")
            assert len(r_redir_a.history) == 1
            assert r_redir_a.history[0].status_code == 302
            manual_req_a = httpx.Request("GET", "https://api.example.com/final")
            await ac.send(manual_req_a)
            assert "timeout" in manual_req_a.extensions

    asyncio.run(_run_async())

    assert sync_hooks_fired == async_hooks_fired
    assert sync_hooks_fired == [
        "req:/final",
        "resp:200",
        "req:/redir",
        "resp:302",
        "req:/final",
        "resp:200",
        "req:/final",
        "resp:200",
    ]
    assert "sync:/final" in timeout_calls and "async:/final" in timeout_calls

    # 4. Monkeypatched Request.__init__, empty custom CookieJar, instance-level
    #    _merge_headers non-mutation, and instance-level _set_timeout on redirects
    orig_init = httpx.Request.__init__
    init_calls = 0

    def _wrapped_init(
        self: httpx.Request, *args: typing.Any, **kwargs: typing.Any
    ) -> None:
        nonlocal init_calls
        init_calls += 1
        orig_init(self, *args, **kwargs)

    monkeypatch.setattr(httpx.Request, "__init__", _wrapped_init)
    with httpx.Client(base_url="https://api.example.com", trust_env=False) as c_patch:
        c_patch.build_request("GET", "/patched")
    assert init_calls == 1
    monkeypatch.undo()

    class _SpyJar(CookieJar):
        def __init__(self) -> None:
            super().__init__()
            self.calls: list[str] = []

        def add_cookie_header(self, request: typing.Any) -> None:
            self.calls.append(str(request.get_full_url()))
            super().add_cookie_header(request)

    spy_jar = _SpyJar()
    with httpx.Client(base_url="https://api.example.com", trust_env=False) as c_spy:
        c_spy.build_request("GET", "/no-cookies", cookies=httpx.Cookies(spy_jar))
        assert spy_jar.calls == []

        shared_hdrs = httpx.Headers({"X-Shared": "1"})
        monkeypatch.setattr(c_spy, "_merge_headers", lambda _h: shared_hdrs)
        req_shared = c_spy.build_request("POST", "/submit")
        assert req_shared.headers["x-shared"] == "1"
        assert req_shared.headers["content-length"] == "0"
        assert "content-length" not in shared_hdrs
        assert "host" not in shared_hdrs

    httpx.Cookies(spy_jar).set("k", "v", domain="api.example.com", path="/")
    with httpx.Client(
        base_url="https://api.example.com", cookies=spy_jar, trust_env=False
    ) as c_spy2:
        r_spy = c_spy2.build_request("GET", "/with-cookies")
        assert r_spy.headers["cookie"] == "k=v"
        assert spy_jar.calls == ["https://api.example.com/with-cookies"]

    inst_sync_to: list[str] = []
    inst_async_to: list[str] = []
    with httpx.Client(
        base_url="https://api.example.com",
        transport=httpx.MockTransport(_transport_handler),
        follow_redirects=True,
        trust_env=False,
    ) as sc_inst:
        orig_set_to = sc_inst._set_timeout

        def _spy_sync_to(req: httpx.Request) -> None:
            inst_sync_to.append(req.url.path)
            orig_set_to(req)

        monkeypatch.setattr(sc_inst, "_set_timeout", _spy_sync_to)
        sc_inst.get("/redir")

    async def _run_inst_async() -> None:
        async with httpx.AsyncClient(
            base_url="https://api.example.com",
            transport=httpx.MockTransport(_transport_handler),
            follow_redirects=True,
            trust_env=False,
        ) as ac_inst:
            orig_aset_to = ac_inst._set_timeout

            def _spy_async_to(req: httpx.Request) -> None:
                inst_async_to.append(req.url.path)
                orig_aset_to(req)

            monkeypatch.setattr(ac_inst, "_set_timeout", _spy_async_to)
            await ac_inst.get("/redir")

    asyncio.run(_run_inst_async())
    assert "/final" in inst_sync_to
    assert inst_sync_to == inst_async_to
