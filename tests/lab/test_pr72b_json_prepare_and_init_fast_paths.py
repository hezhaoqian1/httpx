from __future__ import annotations

import types
import typing

import pytest

import httpx
import httpx._content as _content_mod
import httpx._models as _models_mod


def test_pr72b_encode_json_cached_encoder_parity_and_monkeypatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = {"id": 1, "msg": "héllo 日本語", "items": [True, False, None, 2.5]}
    headers, stream = _content_mod.encode_json(payload)
    assert headers == {
        "Content-Length": str(len(stream._stream)),
        "Content-Type": "application/json",
    }
    assert stream._stream == (
        '{"id":1,"msg":"héllo 日本語","items":[true,false,null,2.5]}'.encode("utf-8")
    )

    for bad_float in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError, match="Out of range float"):
            _content_mod.encode_json({"x": bad_float})

    cyc: list[typing.Any] = []
    cyc.append(cyc)
    with pytest.raises(ValueError, match="Circular reference"):
        _content_mod.encode_json(cyc)

    with pytest.raises(TypeError):
        _content_mod.encode_json(object())

    # Monkeypatching httpx._content.json_dumps bypasses cached encoder.
    calls: list[object] = []

    def _custom_dumps(obj: typing.Any, **kwargs: typing.Any) -> str:
        calls.append((obj, kwargs))
        return '{"patched":true}'

    monkeypatch.setattr(_content_mod, "json_dumps", _custom_dumps)
    ph, ps = _content_mod.encode_json({"a": 1})
    assert ps._stream == b'{"patched":true}'
    assert ph["Content-Length"] == "16"
    assert len(calls) == 1


def test_pr72b_request_init_and_prepare_fast_paths_and_subclasses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _CustomMethod(str):
        def upper(self) -> str:
            return "CUSTOM"

    class _CustomURL(httpx.URL):
        pass

    class _CustomDict(dict[str, typing.Any]):
        pass

    class _SpoofedKey(str):
        def __eq__(self, other: object) -> bool:
            if other == "Content-Length":  # pragma: no cover
                return True  # pragma: no cover
            return super().__eq__(other)  # pragma: no cover

        def __hash__(self) -> int:
            return hash("Content-Length")

    # Method fast path, lowercase, str subclass, invalid type.
    assert httpx.Request("GET", "https://example.com/").method == "GET"
    assert httpx.Request("post", "https://example.com/").method == "POST"
    assert (
        httpx.Request(_CustomMethod("get"), "https://example.com/").method == "CUSTOM"
    )
    with pytest.raises(TypeError, match="Invalid type for 'method'"):
        httpx.Request(typing.cast(typing.Any, 123), "https://example.com/")

    # URL subclass preserved when params is None.
    sub_url = _CustomURL("https://example.com/sub")
    assert httpx.Request("GET", sub_url).url is sub_url
    req_sub_post = httpx.Request("POST", sub_url, json={"k": "v"})
    assert req_sub_post.headers["host"] == "example.com"

    # Extensions copied cleanly (None, exact dict, MappingProxyType, dict subclass).
    src_ext: dict[str, typing.Any] = {"trace": "a"}
    r_ext = httpx.Request("GET", "https://example.com/", extensions=src_ext)
    src_ext["trace"] = "mutated"
    assert r_ext.extensions == {"trace": "a"}
    r_mp = httpx.Request(
        "GET",
        "https://example.com/",
        extensions=types.MappingProxyType({"k": 1}),
    )
    assert r_mp.extensions == {"k": 1}
    r_cd = httpx.Request("GET", "https://example.com/", extensions=_CustomDict(x=2))
    assert r_cd.extensions == {"x": 2}

    # RFC 9112 §6.3 mutual exclusion & insertion order in Request._prepare fast path.
    r_te = httpx.Request(
        "POST",
        "https://example.com/",
        json={"a": 1},
        headers={"Transfer-Encoding": "chunked", "Content-Type": "application/custom"},
    )
    assert "content-length" not in r_te.headers
    assert r_te.headers["content-type"] == "application/custom"

    r_cl = httpx.Request(
        "POST",
        "https://example.com/",
        content=iter([b"x"]),
        headers={"Content-Length": "1"},
    )
    assert "transfer-encoding" not in r_cl.headers
    assert r_cl.headers["content-length"] == "1"

    r_stream = httpx.Request("POST", "https://example.com/", content=iter([b"x"]))
    assert r_stream.headers["transfer-encoding"] == "chunked"

    # Empty POST prepends Host & Content-Length: 0 (both, host-only, cl-only, relative).
    r_empty = httpx.Request("POST", "https://example.com/")
    assert r_empty.headers.raw[:2] == [
        (b"Host", b"example.com"),
        (b"Content-Length", b"0"),
    ]
    r_empty_with_host = httpx.Request(
        "POST", "https://example.com/", headers={"Host": "override.example"}
    )
    assert r_empty_with_host.headers.raw[0] == (b"Content-Length", b"0")
    assert r_empty_with_host.headers["host"] == "override.example"
    r_rel_post = httpx.Request("POST", "/relative")
    assert r_rel_post.headers.raw == [(b"Content-Length", b"0")]

    # Non-standard default_headers keys, spoofed str-subclass key, dict subclass.
    r_direct = httpx.Request("GET", "https://example.com/")
    r_direct._prepare({"X-Extra": "1"})
    assert r_direct.headers["x-extra"] == "1"

    r_spoof = httpx.Request("GET", "https://example.com/")
    r_spoof._prepare({_SpoofedKey("X-Spoof"): "5"})
    assert r_spoof.headers["x-spoof"] == "5"

    r_subdict = httpx.Request("GET", "https://example.com/")
    r_subdict._prepare(_CustomDict({"Content-Type": "text/plain"}))
    assert r_subdict.headers["content-type"] == "text/plain"

    # Reversed order & simultaneous CL+TE inside default_headers.
    r_rev = httpx.Request("GET", "https://example.com/", headers={"Host": "a.example"})
    r_rev._prepare(
        {
            "Content-Type": "text/plain",
            "Content-Length": "3",
            "Transfer-Encoding": "chunked",
        }
    )
    assert r_rev.headers.raw == [
        (b"Host", b"a.example"),
        (b"Content-Type", b"text/plain"),
        (b"Content-Length", b"3"),
    ]

    # Monkeypatching httpx._models.encode_request bypasses empty-body shortcut.
    seen: list[bool] = []
    orig_encode = _content_mod.encode_request

    def _patched_encode(
        *args: typing.Any, **kwargs: typing.Any
    ) -> tuple[dict[str, str], httpx.SyncByteStream | httpx.AsyncByteStream]:
        seen.append(True)
        return orig_encode(*args, **kwargs)

    monkeypatch.setattr(_models_mod, "encode_request", _patched_encode)
    httpx.Request("GET", "https://example.com/")
    assert seen == [True]


def test_pr72b_response_init_fast_paths() -> None:
    ext = {"http_version": b"HTTP/1.1"}
    hist = [httpx.Response(302)]
    r = httpx.Response(200, extensions=ext, history=hist, default_encoding="utf-8")
    ext["http_version"] = b"HTTP/2"
    hist.clear()
    assert r.extensions == {"http_version": b"HTTP/1.1"}
    assert len(r.history) == 1
    assert r.default_encoding == "utf-8"

    r_mp = httpx.Response(
        200,
        extensions=types.MappingProxyType({"a": 1}),
        default_encoding=lambda b: "utf-8",
    )
    assert r_mp.extensions == {"a": 1}
    assert callable(r_mp.default_encoding)

    with pytest.raises(TypeError, match="Invalid type for 'default_encoding'"):
        httpx.Response(200, default_encoding=typing.cast(typing.Any, 42))


@pytest.mark.anyio
async def test_pr72b_sync_async_post_json_parity() -> None:
    payload = {"user": "alice", "lang": "中文", "count": 3}

    def _echo(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=request.read(),
            headers={
                "X-CT": request.headers["content-type"],
                "X-CL": request.headers["content-length"],
            },
        )

    with httpx.Client(transport=httpx.MockTransport(_echo)) as sc:
        rs = sc.post("https://example.com/api", json=payload)
    async with httpx.AsyncClient(transport=httpx.MockTransport(_echo)) as ac:
        ra = await ac.post("https://example.com/api", json=payload)

    assert rs.content == ra.content
    assert rs.json() == ra.json() == payload
    assert rs.headers["x-ct"] == ra.headers["x-ct"] == "application/json"
    assert rs.headers["x-cl"] == ra.headers["x-cl"] == str(len(rs.content))
