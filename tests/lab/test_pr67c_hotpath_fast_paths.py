from __future__ import annotations

import http.cookiejar
import typing

import pytest

import httpx
from httpx._urls import _encode_query_dict_fast


class _IntSub(int):
    pass


class _SlowMergeClient(httpx.Client):
    def _merge_queryparams(self, params: typing.Any = None) -> typing.Any:
        return super()._merge_queryparams(params)


@pytest.mark.anyio
async def test_extract_cookies_zero_alloc_fast_path_and_multi_headers_parity() -> None:
    # 1. No-cookie response (zero-allocation fast skip) in Sync and Async.
    def no_cookie_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers=[("content-type", "application/json"), ("x-test", "1")],
            content=b"{}",
        )

    with httpx.Client(
        transport=httpx.MockTransport(no_cookie_handler), trust_env=False
    ) as client:
        r_sync = client.get("https://example.org/api")
        assert r_sync.status_code == 200
        assert len(client.cookies) == 0

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(no_cookie_handler), trust_env=False
    ) as async_client:
        r_async = await async_client.get("https://example.org/api")
        assert r_async.status_code == 200
        assert len(async_client.cookies) == 0

    # 2. Multiple Set-Cookie and multiple Set-Cookie2 headers (both first & append).
    req = httpx.Request("GET", "https://example.org/")
    resp_multi = httpx.Response(
        200,
        headers=[
            ("x-other", "val"),
            ("set-cookie", "a=1; Path=/"),
            ("set-cookie", "b=2; Path=/"),
            ("set-cookie2", 'c=3; Path="/"; Version=1'),
            ("set-cookie2", 'd=4; Path="/"; Version=1'),
        ],
        request=req,
    )
    cookies_strict = httpx.Cookies()
    cookies_strict.extract_cookies(resp_multi)
    assert cookies_strict.get("a") == "1"
    assert cookies_strict.get("b") == "2"

    # With rfc2965=True on stdlib CookieJar, both Set-Cookie and Set-Cookie2 work.
    rfc2965_jar = http.cookiejar.CookieJar(
        policy=http.cookiejar.DefaultCookiePolicy(rfc2965=True)
    )
    cookies_2965 = httpx.Cookies(rfc2965_jar)
    cookies_2965.extract_cookies(resp_multi)
    assert cookies_2965.get("a") == "1"
    assert cookies_2965.get("b") == "2"
    assert cookies_2965.get("c") == "3"
    assert cookies_2965.get("d") == "4"

    # Set-Cookie2 only (raw_set_cookie is None)
    resp_sc2_only = httpx.Response(
        200,
        headers=[("set-cookie2", 'only2=9; Path="/"; Version=1')],
        request=req,
    )
    jar_sc2 = http.cookiejar.CookieJar(
        policy=http.cookiejar.DefaultCookiePolicy(rfc2965=True)
    )
    cookies_sc2 = httpx.Cookies(jar_sc2)
    cookies_sc2.extract_cookies(resp_sc2_only)
    assert cookies_sc2.get("only2") == "9"

    # Relative request URL (no scheme/host) skips extraction on fast & fallback paths.
    rel_req = httpx.Request("GET", "/relative")
    resp_rel = httpx.Response(
        200, headers=[("set-cookie", "rel=1; Path=/")], request=rel_req
    )
    cookies_rel = httpx.Cookies()
    cookies_rel.extract_cookies(resp_rel)
    assert len(cookies_rel) == 0

    class _SubJar(http.cookiejar.CookieJar):
        pass

    cookies_sub_rel = httpx.Cookies(_SubJar())
    cookies_sub_rel.extract_cookies(resp_rel)
    assert len(cookies_sub_rel) == 0

    cookies_sub = httpx.Cookies(_SubJar())
    resp_one = httpx.Response(
        200, headers=[("set-cookie", "sub=ok; Path=/")], request=req
    )
    cookies_sub.extract_cookies(resp_one)
    assert cookies_sub.get("sub") == "ok"


@pytest.mark.anyio
async def test_build_request_absolute_url_params_fast_path_matches_slow_path() -> None:
    urls: list[str | httpx.URL] = [
        "https://example.com/api",
        "https://example.com/api?old=1",
        "https://example.com/api?old=1#frag",
        httpx.URL("https://example.com/api?old=1#frag"),
    ]
    param_cases: list[typing.Any] = [
        None,
        {},
        {"a": "1", "b": "hello world"},
        {"page": 1, "limit": 20, "neg": -5, "q": "a+b&c=d"},
        {"flag": True, "off": False},
        {"sub": _IntSub(7)},
        {1: "non_str_key"},
        [("multi", "1"), ("multi", "2")],
    ]

    with (
        httpx.Client(trust_env=False) as fast_sync,
        _SlowMergeClient(trust_env=False) as slow_sync,
    ):
        async with httpx.AsyncClient(trust_env=False) as fast_async:
            for url in urls:
                for params in param_cases:
                    r_fast_sync = fast_sync.build_request("GET", url, params=params)
                    r_slow_sync = slow_sync.build_request("GET", url, params=params)
                    r_fast_async = fast_async.build_request("GET", url, params=params)
                    assert str(r_fast_sync.url) == str(r_slow_sync.url)
                    assert str(r_fast_async.url) == str(r_slow_sync.url)

    # Client-level params still merge cleanly (bypasses empty-client-params fast path).
    with httpx.Client(params={"client": "1"}, trust_env=False) as client_with_params:
        req = client_with_params.build_request(
            "GET", "https://example.com/api", params={"page": 2}
        )
        assert str(req.url) == "https://example.com/api?client=1&page=2"


def test_encode_query_dict_fast_and_build_request_security_bounds() -> None:
    assert _encode_query_dict_fast({}) == ""
    assert _encode_query_dict_fast({"page": 1, "q": "hi there"}) == "page=1&q=hi+there"
    assert _encode_query_dict_fast({"flag": True}) is None
    assert _encode_query_dict_fast({1: "x"}) is None

    with httpx.Client(trust_env=False) as client:
        # Lone surrogate still raises InvalidURL.
        with pytest.raises(httpx.InvalidURL):
            client.build_request(
                "GET", "https://example.com/api", params={"k": "\ud800"}
            )

        # Oversized query still enforces MAX_URL_LENGTH.
        with pytest.raises(httpx.InvalidURL, match="too long"):
            client.build_request(
                "GET", "https://example.com/api", params={"k": "x" * 70_000}
            )

        # Oversized total URL (path + query > MAX_URL_LENGTH) raises InvalidURL.
        with pytest.raises(httpx.InvalidURL, match="too long"):
            client.build_request(
                "GET",
                "https://example.com/" + ("p" * 40_000),
                params={"k": "q" * 30_000},
            )
