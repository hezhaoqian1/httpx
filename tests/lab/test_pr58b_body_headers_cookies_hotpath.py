from __future__ import annotations

import typing

import pytest

import httpx
from httpx._types import AsyncByteStream, SyncByteStream


class _CustomByteStream(httpx.ByteStream):
    pass


class _SyncStream(SyncByteStream):
    def __iter__(self) -> typing.Iterator[bytes]:
        yield b"sync-body"


class _AsyncStream(AsyncByteStream):
    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        yield b"async-body"


def _assert_request_parity(fast_req: httpx.Request, ref_req: httpx.Request) -> None:
    assert fast_req.method == ref_req.method
    assert fast_req.url == ref_req.url
    assert fast_req.headers.raw == ref_req.headers.raw
    assert fast_req.extensions == ref_req.extensions
    assert hasattr(fast_req, "_content") == hasattr(ref_req, "_content")
    if hasattr(fast_req, "_content"):
        assert fast_req._content == ref_req._content
    assert type(fast_req.stream) is type(ref_req.stream)
    assert fast_req._cookie_header_snapshot == ref_req._cookie_header_snapshot


def test_pr58b_build_request_body_fastpath_parity_and_guards() -> None:
    cookies = httpx.Cookies()
    cookies.set("sid", "abc", domain="api.example.com", path="/")
    client_headers = {"X-App": "demo", "Accept": "application/json"}
    req_headers = {"X-Trace": "t1"}

    with httpx.Client(
        base_url="https://api.example.com",
        headers=client_headers,
        cookies=cookies,
    ) as client:
        # 1. Parity across json (incl. falsy values), data, content, and streams
        cases: list[dict[str, typing.Any]] = [
            {"json": {"a": 1, "b": [True, None]}},
            {"json": False},
            {"json": 0},
            {"json": ""},
            {"json": []},
            {"json": {}},
            {"data": {"u": "alice", "r": "admin"}},
            {"content": b""},
            {"content": b"raw-bytes"},
            {"content": "hello-text"},
            {"content": _SyncStream()},
            {"content": _CustomByteStream(b"sub")},
            {"content": _AsyncStream()},
        ]
        for kwargs in cases:
            fast_req = client.build_request(
                "POST", "/v1/items", headers=req_headers, **kwargs
            )
            merged_hdrs = client._merge_headers(req_headers)
            ref_ext = {"timeout": client.timeout.as_dict()}
            ref_req = httpx.Request(
                "POST",
                "https://api.example.com/v1/items",
                headers=merged_hdrs,
                cookies=cookies,
                extensions=ref_ext,
                **kwargs,
            )
            _assert_request_parity(fast_req, ref_req)

        # Custom ByteStream subclass must not eagerly populate _content
        sub_req = client.build_request(
            "POST", "/v1/items", content=_CustomByteStream(b"sub")
        )
        assert not hasattr(sub_req, "_content")
        assert sub_req.read() == b"sub"

        sync_req = client.build_request("POST", "/v1/items", content=_SyncStream())
        assert sync_req.read() == b"sync-body"

        # 2. Error during encode_request does not mutate client headers or caller dict
        before_client_raw = list(client.headers.raw)
        caller_hdrs = {"X-Caller": "keep"}
        with pytest.raises(TypeError):
            client.build_request(
                "POST", "/v1/items", headers=caller_hdrs, json=object()
            )
        assert client.headers.raw == before_client_raw
        assert caller_hdrs == {"X-Caller": "keep"}

        # 3. Caller extensions with explicit timeout are not mutated
        caller_ext = {"timeout": {"connect": 1.0}}
        req_ext = client.build_request(
            "POST", "/v1/items", json={"k": 1}, extensions=caller_ext
        )
        assert req_ext.extensions is not caller_ext
        assert req_ext.extensions == caller_ext


@pytest.mark.anyio
async def test_pr58b_sync_async_post_and_cookies_parity() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "cookie": request.headers.get("cookie", ""),
                "ct": request.headers.get("content-type", ""),
                "cl": request.headers.get("content-length", ""),
                "body": request.content.decode("utf-8"),
            },
        )

    cookies = httpx.Cookies()
    for i in range(5):
        cookies.set(f"ck{i}", f"val{i}", domain="api.example.com", path="/")

    with httpx.Client(
        base_url="https://api.example.com",
        cookies=cookies,
        transport=httpx.MockTransport(handler),
    ) as sc:
        s_json = sc.post("/items", json={"n": 1}, headers={"X-T": "1"}).json()
        s_data = sc.post("/items", data={"k": "v"}, headers={"X-T": "1"}).json()
        s_get = sc.get("/items", headers={"X-T": "1"}).json()

    async with httpx.AsyncClient(
        base_url="https://api.example.com",
        cookies=cookies,
        transport=httpx.MockTransport(handler),
    ) as ac:
        a_json = (await ac.post("/items", json={"n": 1}, headers={"X-T": "1"})).json()
        a_data = (await ac.post("/items", data={"k": "v"}, headers={"X-T": "1"})).json()
        a_get = (await ac.get("/items", headers={"X-T": "1"})).json()
        async_req = ac.build_request("POST", "/items", content=_AsyncStream())
        assert await async_req.aread() == b"async-body"

    assert s_json == a_json
    assert s_data == a_data
    assert s_get == a_get
    assert "ck0=val0" in s_json["cookie"]
    assert "ck4=val4" in s_json["cookie"]
    assert s_json["ct"] == "application/json"
    assert s_data["ct"] == "application/x-www-form-urlencoded"


def test_pr58b_headers_update_dict_first_and_fallback_paths() -> None:
    h = httpx.Headers({"X-Base": "1"})
    # Empty dict fast path
    h.update({})
    assert h == httpx.Headers({"X-Base": "1"})
    # ASCII dict fast path
    h.update({"X-New": "2"})
    assert h["x-new"] == "2"
    # Non-ASCII dict raises on ASCII-only Headers and succeeds on utf-8 Headers
    with pytest.raises(UnicodeEncodeError):
        h.update({"X-Utf": "caf\xe9"})
    h_utf = httpx.Headers({"X-Base": "1"}, encoding="utf-8")
    h_utf.update({"X-Utf": "caf\xe9"})
    assert h_utf["x-utf"] == "caf\xe9"
    # Empty non-dict iterable fast return
    h.update([])
    # Invalid container raises TypeError
    for bad in ("bad", b"bad", 123, False):
        with pytest.raises(TypeError):
            h.update(typing.cast(typing.Any, bad))

    # Subclass of Headers bypasses exact-Headers fast path
    class _SubHeaders(httpx.Headers):
        pass

    sh = _SubHeaders({"X-Base": "1"})
    sh.update({"X-Sub": "2"})
    assert sh["x-sub"] == "2"


def test_pr58b_cookie_bucket_ip_hoist_and_mutated_domain_fallback() -> None:
    cookies = httpx.Cookies()
    # Multiple host-only cookies in same IPv4 bucket + domainless bucket
    cookies.set("a", "1", domain="127.0.0.1", path="/")
    cookies.set("b", "2", domain="127.0.0.1", path="/")
    cookies.set("any", "3", domain="", path="/")

    req_ip = httpx.Request("GET", "https://127.0.0.1/test")
    cookies.set_cookie_header(req_ip)
    hdr_ip = req_ip.headers["cookie"]
    assert "a=1" in hdr_ip and "b=2" in hdr_ip and "any=3" in hdr_ip

    # Mutating cookie.domain in place after insertion (cookie_domain != bucket key)
    # must still evaluate cookie_ip via the fallback branch accurately.
    cookies2 = httpx.Cookies()
    cookies2.set("ok", "1", domain="api.example.com", path="/")
    cookies2.set("mut", "2", domain="api.example.com", path="/")
    for c in cookies2.jar:
        if c.name == "mut":
            c.domain = "127.0.0.1"
    req_dom = httpx.Request("GET", "https://api.example.com/test")
    cookies2.set_cookie_header(req_dom)
    assert req_dom.headers["cookie"] == "ok=1"
