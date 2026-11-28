from __future__ import annotations

import httpcore
import pytest

import httpx


def test_pr19a_f15_base_url_query_fragment_and_scheme_relative_merge() -> None:
    for client_cls in (httpx.Client, httpx.AsyncClient):
        client = client_cls(
            base_url="https://example.com/api?k=1",
            trust_env=False,
        )
        assert str(client.base_url) == "https://example.com/api/?k=1"

        # Relative path preserves base_url query without corrupting it
        req_rel = client.build_request("GET", "/users")
        assert str(req_rel.url) == "https://example.com/api/users?k=1"

        # Explicit relative query replaces base_url query cleanly
        req_q = client.build_request("GET", "/users?a=2")
        assert str(req_q.url) == "https://example.com/api/users?a=2"

        # Relative fragments (including percent-encoded & empty '#') are preserved
        assert (
            str(client.build_request("GET", "/users#section-1").url)
            == "https://example.com/api/users?k=1#section-1"
        )
        assert (
            str(client.build_request("GET", "/users#a%0Ab").url)
            == "https://example.com/api/users?k=1#a%0Ab"
        )
        assert (
            str(client.build_request("GET", "/users#a%2520b").url)
            == "https://example.com/api/users?k=1#a%2520b"
        )
        assert (
            str(client.build_request("GET", "/users#a%23b").url)
            == "https://example.com/api/users?k=1#a%23b"
        )
        assert (
            str(client.build_request("GET", "/users#").url)
            == "https://example.com/api/users?k=1#"
        )

        # base_url fragment is stripped when relative URL has no fragment (RFC 3986)
        client_frag = client_cls(
            base_url="https://example.com/api#base-frag",
            trust_env=False,
        )
        assert (
            str(client_frag.build_request("GET", "/users").url)
            == "https://example.com/api/users"
        )

        # Scheme-relative //host URL inherits base_url scheme instead of host
        req_net = client.build_request("GET", "//other.example/x?q=1#f")
        assert str(req_net.url) == "https://other.example/x?q=1#f"

        # Encoded slashes in base_url path remain intact
        client_enc = client_cls(
            base_url="https://example.com/base%2Fpath?v=1",
            trust_env=False,
        )
        assert str(client_enc.base_url) == "https://example.com/base%2Fpath/?v=1"
        assert (
            str(client_enc.build_request("GET", "/item").url)
            == "https://example.com/base%2Fpath/item?v=1"
        )


def _redirect_n07_handler(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/hostless-same":
        return httpx.Response(302, headers={"Location": "http:///next"})
    if request.url.path == "/hostless-https":
        return httpx.Response(302, headers={"Location": "https:///secure"})
    if request.url.path == "/dup-conflict":
        return httpx.Response(
            302, headers=[("Location", "/first"), ("Location", "/second")]
        )
    if request.url.path == "/dup-identical":
        return httpx.Response(
            302, headers=[("Location", "/same"), ("Location", "/same")]
        )
    return httpx.Response(200, text=str(request.url))


def test_pr19a_n07_sync_hostless_port_and_duplicate_location_headers() -> None:
    with httpx.Client(
        transport=httpx.MockTransport(_redirect_n07_handler),
        follow_redirects=True,
        trust_env=False,
    ) as client:
        r_same = client.get("http://example.org:8080/hostless-same")
        assert r_same.status_code == 200
        assert str(r_same.url) == "http://example.org:8080/next"

        r_https = client.get("http://example.org:8080/hostless-https")
        assert r_https.status_code == 200
        assert str(r_https.url) == "https://example.org/secure"

        with pytest.raises(httpx.RemoteProtocolError, match="Location"):
            client.get("http://example.org:8080/dup-conflict")

        r_dup_ok = client.get("http://example.org:8080/dup-identical")
        assert r_dup_ok.status_code == 200
        assert str(r_dup_ok.url) == "http://example.org:8080/same"


@pytest.mark.anyio
async def test_pr19a_n07_async_hostless_port_and_duplicate_location_headers() -> None:
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_redirect_n07_handler),
        follow_redirects=True,
        trust_env=False,
    ) as client:
        r_same = await client.get("http://example.org:8080/hostless-same")
        assert r_same.status_code == 200
        assert str(r_same.url) == "http://example.org:8080/next"

        with pytest.raises(httpx.RemoteProtocolError, match="Location"):
            await client.get("http://example.org:8080/dup-conflict")

        r_dup_ok = await client.get("http://example.org:8080/dup-identical")
        assert r_dup_ok.status_code == 200
        assert str(r_dup_ok.url) == "http://example.org:8080/same"


def test_pr19a_n08_proxy_transports_forward_retries_local_address_and_uds() -> None:
    sync_http = httpx.HTTPTransport(
        proxy="http://127.0.0.1:8080",
        retries=3,
        local_address="127.0.0.1",
        uds="/tmp/proxy.sock",
        trust_env=False,
    )
    assert isinstance(sync_http._pool, httpcore.HTTPProxy)
    assert sync_http._pool._retries == 3
    assert sync_http._pool._local_address == "127.0.0.1"
    assert sync_http._pool._uds == "/tmp/proxy.sock"

    async_http = httpx.AsyncHTTPTransport(
        proxy="http://127.0.0.1:8080",
        retries=4,
        local_address="127.0.0.1",
        uds="/tmp/async-proxy.sock",
        trust_env=False,
    )
    assert isinstance(async_http._pool, httpcore.AsyncHTTPProxy)
    assert async_http._pool._retries == 4
    assert async_http._pool._local_address == "127.0.0.1"
    assert async_http._pool._uds == "/tmp/async-proxy.sock"
    assert async_http._uds == "/tmp/async-proxy.sock"

    sync_socks = httpx.HTTPTransport(
        proxy="socks5://127.0.0.1:1080",
        retries=2,
        trust_env=False,
    )
    assert isinstance(sync_socks._pool, httpcore.SOCKSProxy)
    assert sync_socks._pool._retries == 2

    async_socks = httpx.AsyncHTTPTransport(
        proxy="socks5://127.0.0.1:1080",
        retries=5,
        trust_env=False,
    )
    assert isinstance(async_socks._pool, httpcore.AsyncSOCKSProxy)
    assert async_socks._pool._retries == 5
