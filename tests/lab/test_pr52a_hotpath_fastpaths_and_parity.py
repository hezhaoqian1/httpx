from __future__ import annotations

import typing
from http.cookiejar import CookieJar
from types import MappingProxyType

import pytest

import httpx
from httpx._models import (
    Cookies,
    _CookieHeadersInfo,
    _StrictCookieJar,
    _StrictCookiePolicy,
)
from httpx._transports.default import (
    _MAX_FINITE_TIMEOUT,
    _normalize_timeout_extension,
)
from httpx._urls import URL, QueryParams, _encode_query_dict_fast


class _SubURL(URL):
    @property
    def host(self) -> str:
        return super().host


class _SubCookieJar(_StrictCookieJar):
    def __init__(self) -> None:
        super().__init__(policy=_StrictCookiePolicy())
        self.seen_headers: list[tuple[str, str]] = []

    def extract_cookies(self, response: typing.Any, request: typing.Any) -> None:
        info = response.info()
        self.seen_headers = list(info.items())
        super().extract_cookies(response, request)


class _MergeOverrideClient(httpx.Client):
    def __init__(self, *args: typing.Any, **kwargs: typing.Any) -> None:
        super().__init__(*args, **kwargs)
        self.merge_url_calls = 0
        self.merge_params_calls = 0

    def _merge_url(self, url: URL | str) -> URL:
        self.merge_url_calls += 1
        return super()._merge_url(url)

    def _merge_queryparams(self, params: typing.Any | None = None) -> typing.Any | None:
        self.merge_params_calls += 1
        return super()._merge_queryparams(params)


def test_pr52a_encode_query_dict_fast_matches_queryparams() -> None:
    assert _encode_query_dict_fast({}) == ""
    cases: list[dict[str, str]] = [
        {"page": "1", "limit": "50"},
        {"q": "hello world", "k=1": "a&b+c", "utf8": "café"},
        {"empty": ""},
    ]
    for mapping in cases:
        assert _encode_query_dict_fast(mapping) == str(QueryParams(mapping))

    assert _encode_query_dict_fast({"n": 1}) == "n=1"
    assert _encode_query_dict_fast({"f": 1.5}) is None
    assert _encode_query_dict_fast({"flag": True}) is None
    assert _encode_query_dict_fast({1: "a"}) is None
    assert _encode_query_dict_fast({"multi": ["a", "b"]}) is None


@pytest.mark.anyio
async def test_pr52a_build_request_single_shot_url_params_sync_async_parity() -> None:
    client_configs: list[dict[str, typing.Any]] = [
        {"base_url": "https://api.example.com/v1/"},
        {"base_url": "https://api.example.com/v1/?base=1"},
        {"base_url": "https://api.example.com/v1/", "params": {"client_k": "cv"}},
        {"base_url": "https://api.example.com/v1/#frag"},
        {"base_url": _SubURL("https://api.example.com/v1/")},
    ]
    call_cases: list[tuple[URL | str, typing.Any]] = [
        ("/items", None),
        ("/items", {}),
        ("/items", {"page": "1", "limit": "50"}),
        ("/items", {"q": "hello world", "u": "café"}),
        ("/items", {"n": 1, "flag": True, "empty": [], "tags": ["a", "b"]}),
        ("/items", {"empty_only": []}),
        ("/items", QueryParams({"qp": "1"})),
        ("/items", [("a", "1"), ("a", "2")]),
        ("/items", ""),
        ("/items?old=1", {"new": "2"}),
        ("/items#sec", {"p": "1"}),
        ("/a/../items", {"p": "1"}),
        (URL("/items"), {"p": "1"}),
    ]

    for cfg in client_configs:
        with (
            httpx.Client(trust_env=False, **cfg) as sync_client,
            _MergeOverrideClient(trust_env=False, **cfg) as ref_client,
        ):
            async with httpx.AsyncClient(trust_env=False, **cfg) as async_client:
                for raw_url, params in call_cases:
                    req_sync = sync_client.build_request("GET", raw_url, params=params)
                    req_async = async_client.build_request(
                        "GET", raw_url, params=params
                    )
                    req_ref = ref_client.build_request("GET", raw_url, params=params)
                    assert str(req_sync.url) == str(req_ref.url)
                    assert str(req_async.url) == str(req_ref.url)
                    assert req_sync.headers.raw == req_ref.headers.raw
                    assert req_async.headers.raw == req_ref.headers.raw

                assert ref_client.merge_url_calls == len(call_cases)
                assert ref_client.merge_params_calls == len(call_cases)

    # Client with URL subclass as base_url bypasses fast path cleanly
    with httpx.Client(trust_env=False) as sub_base_client:
        sub_base_client._base_url = _SubURL("https://api.example.com/v1/")
        sub_req = sub_base_client.build_request("GET", "/items", params={"p": "1"})
        assert str(sub_req.url) == "https://api.example.com/v1/items?p=1"

    # Invalid control char in discarded query still raises InvalidURL
    with httpx.Client(
        base_url="https://api.example.com/v1/", trust_env=False
    ) as client:
        with pytest.raises(httpx.InvalidURL):
            client.build_request("GET", "/items?bad\nquery", params={"b": "2"})


def test_pr52a_parse_result_netloc_and_request_prepare_fastpath() -> None:
    assert URL("https://example.com/a").netloc == b"example.com"
    assert URL("https://example.com:8443/a").netloc == b"example.com:8443"
    assert URL("http://[::1]/a").netloc == b"[::1]"
    assert URL("http://[::1]:8080/a").netloc == b"[::1]:8080"

    # GET auto-prepends Host, preserves explicit Host, handles hostless & URL subclass
    req_auto = httpx.Request("GET", "https://example.com/x")
    assert req_auto.headers["host"] == "example.com"

    req_explicit = httpx.Request(
        "GET", "https://example.com/x", headers={"Host": "override.example"}
    )
    assert req_explicit.headers["host"] == "override.example"

    req_rel = httpx.Request("GET", "/relative")
    assert "host" not in req_rel.headers

    req_sub_url = httpx.Request("GET", _SubURL("https://sub.example.com/x"))
    assert req_sub_url.headers["host"] == "sub.example.com"

    req_post = httpx.Request("POST", "https://example.com/x")
    assert req_post.headers["content-length"] == "0"
    assert req_post.headers["host"] == "example.com"


@pytest.mark.anyio
async def test_pr52a_extract_cookies_fastpath_and_custom_jar_compatibility() -> None:
    # Direct _CookieHeadersInfo contract
    info = _CookieHeadersInfo(["a=1"], [])
    assert info.get_all("Set-Cookie", []) == ["a=1"]
    assert info.get_all("Set-Cookie2", []) == []
    assert info.get_all("X-Other", ["fallback"]) == ["fallback"]

    info2 = _CookieHeadersInfo([], ['c2="v2"; Version=1'])
    assert info2.get_all("Set-Cookie", []) == []
    assert info2.get_all("Set-Cookie2", []) == ['c2="v2"; Version=1']

    resp_headers: list[tuple[bytes, bytes]] = [
        (b"Date", b"Tue, 01 Dec 2026 16:55:00 GMT"),
        (b"Content-Type", b"application/json"),
        (b"X-Custom-Meta", b"present"),
        (b"Set-Cookie", b"sid=abc123; Path=/; HttpOnly; Secure"),
        (b"Set-Cookie", b"theme=dark; Path=/"),
        (b"Set-Cookie2", b'v2="ok"; Version=1; Path=/'),
    ]
    req = httpx.Request("GET", "https://api.example.com/v1/me")
    resp = httpx.Response(200, headers=resp_headers, content=b"{}", request=req)

    # Fast path on default _StrictCookieJar & stdlib CookieJar matches subclass exactly
    c_strict = Cookies()
    c_strict.extract_cookies(resp)
    c_stdlib = Cookies(CookieJar())
    c_stdlib.extract_cookies(resp)
    sub_jar = _SubCookieJar()
    c_sub = Cookies(sub_jar)
    c_sub.extract_cookies(resp)

    assert dict(c_strict) == dict(c_sub) == {"sid": "abc123", "theme": "dark"}
    assert dict(c_stdlib) == {"sid": "abc123", "theme": "dark"}
    # Subclass still received full email.message.Message including non-cookie headers
    assert ("x-custom-meta", "present") in sub_jar.seen_headers

    # Instance-level monkeypatch on jar.make_cookies receives full email.message.Message
    patched_jar = _StrictCookieJar(policy=_StrictCookiePolicy())
    seen_in_monkeypatch: list[tuple[str, str]] = []
    real_make_cookies = patched_jar.make_cookies

    def _spy_make_cookies(
        response: typing.Any, request: typing.Any
    ) -> typing.Sequence[typing.Any]:
        seen_in_monkeypatch.extend(response.info().items())
        return real_make_cookies(response, request)

    patched_jar.make_cookies = _spy_make_cookies  # type: ignore[method-assign]
    c_patched = Cookies(patched_jar)
    c_patched.extract_cookies(resp)
    assert ("x-custom-meta", "present") in seen_in_monkeypatch
    assert dict(c_patched) == {"sid": "abc123", "theme": "dark"}

    # Hostless/relative URL with Set-Cookie short-circuits cleanly on both paths
    rel_resp = httpx.Response(
        200,
        headers=[(b"Set-Cookie", b"a=1; Path=/")],
        request=httpx.Request("GET", "/rel"),
    )
    c_rel = Cookies()
    c_rel.extract_cookies(rel_resp)
    assert len(c_rel) == 0
    c_rel_sub = Cookies(_SubCookieJar())
    c_rel_sub.extract_cookies(rel_resp)
    assert len(c_rel_sub) == 0

    # No Set-Cookie headers short-circuits cleanly
    no_cookie_resp = httpx.Response(
        200,
        headers=[(b"Content-Type", b"text/plain")],
        request=req,
    )
    c_none = Cookies()
    c_none.extract_cookies(no_cookie_resp)
    assert len(c_none) == 0

    # Sync & Async end-to-end client cookie extraction parity
    def _handler(_r: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers=resp_headers, content=b"{}")

    with httpx.Client(
        base_url="https://api.example.com",
        transport=httpx.MockTransport(_handler),
        trust_env=False,
    ) as sc:
        sc.get("/v1/me")
        assert dict(sc.cookies) == {"sid": "abc123", "theme": "dark"}

    async with httpx.AsyncClient(
        base_url="https://api.example.com",
        transport=httpx.MockTransport(_handler),
        trust_env=False,
    ) as ac:
        await ac.get("/v1/me")
        assert dict(ac.cookies) == {"sid": "abc123", "theme": "dark"}


def test_pr52a_normalize_timeout_extension_fastpath_and_edge_cases() -> None:
    valid_ext: dict[str, typing.Any] = {
        "timeout": {
            "connect": 0.0,
            "read": -0.0,
            "write": 5.0,
            "pool": _MAX_FINITE_TIMEOUT,
        }
    }
    assert _normalize_timeout_extension(valid_ext, clamp_negative=False) is valid_ext
    assert _normalize_timeout_extension(valid_ext, clamp_negative=True) is valid_ext

    # None, int, oversized, negative, NaN, bool, MappingProxyType, non-Mapping
    none_ext: dict[str, typing.Any] = {"timeout": {"connect": None, "read": 5.0}}
    assert _normalize_timeout_extension(none_ext, clamp_negative=False) is none_ext

    int_ext: dict[str, typing.Any] = {"timeout": {"connect": 5, "read": 5.0}}
    assert _normalize_timeout_extension(int_ext, clamp_negative=False) is int_ext

    huge_ext: dict[str, typing.Any] = {
        "timeout": {"connect": float("inf"), "read": _MAX_FINITE_TIMEOUT + 1.0}
    }
    norm_huge = _normalize_timeout_extension(huge_ext, clamp_negative=False)
    assert norm_huge["timeout"] == {"connect": None, "read": None}

    empty_ext: dict[str, typing.Any] = {}
    assert _normalize_timeout_extension(empty_ext, clamp_negative=False) is empty_ext

    neg_ext: dict[str, typing.Any] = {"timeout": {"connect": -1.5, "read": -2.0}}
    assert _normalize_timeout_extension(neg_ext, clamp_negative=False) is neg_ext
    norm_neg = _normalize_timeout_extension(neg_ext, clamp_negative=True)
    assert norm_neg["timeout"] == {"connect": 0.0, "read": 0.0}

    with pytest.raises(ValueError, match="NaN"):
        _normalize_timeout_extension(
            {"timeout": {"connect": float("nan")}}, clamp_negative=False
        )

    with pytest.raises(TypeError, match="Invalid timeout value"):
        _normalize_timeout_extension(
            {"timeout": {"connect": True}}, clamp_negative=False
        )

    proxy_ext: dict[str, typing.Any] = {
        "timeout": MappingProxyType({"connect": 5.0, "read": None})
    }
    assert _normalize_timeout_extension(proxy_ext, clamp_negative=False) is proxy_ext

    non_map_ext: dict[str, typing.Any] = {"timeout": "invalid"}
    with pytest.raises(TypeError, match="Invalid 'timeout' extension"):
        _normalize_timeout_extension(non_map_ext, clamp_negative=False)
