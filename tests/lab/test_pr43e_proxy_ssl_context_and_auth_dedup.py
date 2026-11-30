from __future__ import annotations

import ssl
import typing

import httpcore
import pytest

import httpx


def test_pr43e_proxy_ssl_context_validated_for_type_and_https_scheme() -> None:
    ctx = ssl.create_default_context()

    # 1. Valid HTTPS proxy with SSLContext succeeds
    https_proxy = httpx.Proxy("https://proxy.example:8443", ssl_context=ctx)
    assert https_proxy.ssl_context is ctx

    # 2. Non-HTTPS schemes (http, socks5, socks5h) reject ssl_context upfront
    for raw_url in (
        "http://alice:s3cr3t@proxy.example:8080",
        "socks5://alice:s3cr3t@proxy.example:1080",
        "socks5h://alice:s3cr3t@proxy.example:1080",
    ):
        with pytest.raises(
            ValueError, match="only supported for 'https' proxies"
        ) as ei:
            httpx.Proxy(raw_url, ssl_context=ctx)
        assert "alice" not in str(ei.value)
        assert "s3cr3t" not in str(ei.value)

    # 3. Non-SSLContext objects rejected with TypeError upfront (including bool/str)
    for bad_ctx in (True, False, "not-a-context", object()):
        with pytest.raises(TypeError, match="ssl.SSLContext"):
            httpx.Proxy(
                "https://proxy.example:8443",
                ssl_context=typing.cast(typing.Any, bad_ctx),
            )


def test_pr43e_proxy_auth_header_dedup_and_conflict_rejection() -> None:
    # 1. URL userinfo + Proxy-Authorization header: header wins, URL scrubbed, 1 header
    for scheme in ("http", "https"):
        proxy = httpx.Proxy(
            f"{scheme}://urluser:urlpass@proxy.example:8080",
            headers={"Proxy-Authorization": "Bearer custom-token"},
        )
        assert str(proxy.url) == f"{scheme}://proxy.example:8080"
        assert proxy.auth is None
        assert proxy.raw_auth is None
        assert proxy.headers.get_list("Proxy-Authorization") == ["Bearer custom-token"]

        for transport_cls in (httpx.HTTPTransport, httpx.AsyncHTTPTransport):
            t = transport_cls(proxy=proxy, trust_env=False)
            pool = typing.cast(
                typing.Union[httpcore.HTTPProxy, httpcore.AsyncHTTPProxy], t._pool
            )
            pa_headers = [
                (k, v)
                for k, v in pool._proxy_headers
                if k.lower() == b"proxy-authorization"
            ]
            assert pa_headers == [(b"Proxy-Authorization", b"Bearer custom-token")]
            if isinstance(t, httpx.HTTPTransport):
                t.close()

    # 2. Explicit auth= + Proxy-Authorization header on HTTP/HTTPS raises ValueError
    for scheme in ("http", "https"):
        with pytest.raises(ValueError, match="Proxy-Authorization") as ei:
            httpx.Proxy(
                f"{scheme}://proxy.example:8080",
                auth=("secret_u", "secret_p"),
                headers={"proxy-authorization": "Bearer secret_tok"},
            )
        assert "secret_u" not in str(ei.value)
        assert "secret_p" not in str(ei.value)
        assert "secret_tok" not in str(ei.value)

    # 3. Post-construction proxy.headers["Proxy-Authorization"] mutation emits 1 header
    mutated = httpx.Proxy("http://urluser:urlpass@proxy.example:8080")
    assert mutated.auth == ("urluser", "urlpass")
    mutated.headers["Proxy-Authorization"] = "Bearer mutated-override"

    sync_t = httpx.HTTPTransport(proxy=mutated, trust_env=False)
    try:
        sync_pool = typing.cast(httpcore.HTTPProxy, sync_t._pool)
        assert [
            (k, v)
            for k, v in sync_pool._proxy_headers
            if k.lower() == b"proxy-authorization"
        ] == [(b"Proxy-Authorization", b"Bearer mutated-override")]
    finally:
        sync_t.close()

    async_t = httpx.AsyncHTTPTransport(proxy=mutated, trust_env=False)
    async_pool = typing.cast(httpcore.AsyncHTTPProxy, async_t._pool)
    assert [
        (k, v)
        for k, v in async_pool._proxy_headers
        if k.lower() == b"proxy-authorization"
    ] == [(b"Proxy-Authorization", b"Bearer mutated-override")]

    # 4. SOCKS proxy ignores HTTP headers; URL userinfo still becomes SOCKS auth
    socks_proxy = httpx.Proxy(
        "socks5://socks_u:socks_p@proxy.example:1080",
        headers={"Proxy-Authorization": "Bearer ignored"},
    )
    assert socks_proxy.auth == ("socks_u", "socks_p")
