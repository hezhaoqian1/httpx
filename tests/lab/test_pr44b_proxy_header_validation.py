from __future__ import annotations

import typing

import httpcore
import pytest

import httpx


@pytest.mark.parametrize("scheme", ["http", "https"])
@pytest.mark.parametrize(
    "header_name,header_value",
    [
        ("Host", "evil.example"),
        ("host", "evil.example"),
        ("HOST", "evil.example"),
        ("Content-Length", "0"),
        ("content-length", "42"),
        ("Transfer-Encoding", "chunked"),
        ("transfer-encoding", "chunked"),
    ],
)
def test_pr44b_proxy_rejects_forbidden_framing_and_host_headers(
    scheme: str, header_name: str, header_value: str
) -> None:
    with pytest.raises(ValueError, match="not allowed"):
        httpx.Proxy(
            f"{scheme}://proxy.example:8080",
            headers={header_name: header_value},
        )


@pytest.mark.parametrize("scheme", ["http", "https"])
@pytest.mark.parametrize(
    "bad_name",
    [
        b"",
        b"Bad Name",
        b"X-Bad\r\n",
        b":authority",
        b"X-Bad:Colon",
        b"X-Tab\tName",
        b"X-NonAscii-\xff",
    ],
)
def test_pr44b_proxy_rejects_invalid_header_names(scheme: str, bad_name: bytes) -> None:
    with pytest.raises(ValueError, match="Invalid proxy header name"):
        httpx.Proxy(
            f"{scheme}://proxy.example:8080",
            headers=[(bad_name, b"ok")],
        )


@pytest.mark.parametrize("scheme", ["http", "https"])
@pytest.mark.parametrize(
    "bad_value",
    [
        b"ok\r\nInjected: 1",
        b"ok\rbad",
        b"ok\nbad",
        b"ok\x00bad",
        b"ok\x01bad",
        b"ok\x7fbad",
        b" leading",
        b"trailing ",
        b"\tleading",
        b"trailing\t",
        b" ",
    ],
)
def test_pr44b_proxy_rejects_invalid_header_values(
    scheme: str, bad_value: bytes
) -> None:
    with pytest.raises(ValueError, match="Invalid proxy header value"):
        httpx.Proxy(
            f"{scheme}://proxy.example:8080",
            headers=[(b"X-Test", bad_value)],
        )


def test_pr44b_proxy_invalid_header_value_does_not_leak_secret() -> None:
    with pytest.raises(ValueError, match="Proxy-Authorization") as ei:
        httpx.Proxy(
            "http://proxy.example:8080",
            headers=[(b"Proxy-Authorization", b"Bearer super-secret-tok\r\nEvil: 1")],
        )
    assert "super-secret-tok" not in str(ei.value)


def test_pr44b_proxy_allows_valid_headers_and_socks_passthrough() -> None:
    proxy = httpx.Proxy(
        "http://proxy.example:8080",
        headers=[
            (b"Proxy-Authorization", b"Bearer valid-token"),
            (b"Proxy-Connection", b"keep-alive"),
            (b"X-Empty", b""),
            (b"X-Spaces", b"hello world\tagain"),
            (b"X-Latin1", b"caf\xe9"),
        ],
    )
    assert proxy.headers["Proxy-Connection"] == "keep-alive"
    assert proxy.headers["X-Empty"] == ""

    sync_t = httpx.HTTPTransport(proxy=proxy, trust_env=False)
    try:
        pool = typing.cast(httpcore.HTTPProxy, sync_t._pool)
        assert (b"Proxy-Connection", b"keep-alive") in pool._proxy_headers
    finally:
        sync_t.close()

    async_t = httpx.AsyncHTTPTransport(proxy=proxy, trust_env=False)
    async_pool = typing.cast(httpcore.AsyncHTTPProxy, async_t._pool)
    assert (b"Proxy-Connection", b"keep-alive") in async_pool._proxy_headers

    # Mutating proxy.headers after transport creation must not affect either pool
    proxy.headers["Host"] = "evil.example"
    assert all(k.lower() != b"host" for k, _ in pool._proxy_headers)
    assert all(k.lower() != b"host" for k, _ in async_pool._proxy_headers)

    # SOCKS proxy does not send HTTP proxy headers
    socks = httpx.Proxy(
        "socks5://proxy.example:1080",
        headers={"X-Ignored": "1"},
    )
    assert socks.url.scheme == "socks5"


@pytest.mark.parametrize(
    "header_name,header_value,match",
    [
        (b"Host", b"evil.example", "not allowed"),
        (b"Transfer-Encoding", b"chunked", "not allowed"),
        (b"Content-Length", b"5", "not allowed"),
        (b"Bad Name", b"ok", "Invalid proxy header name"),
        (b"X-Bad", b"ok\r\nEvil: 1", "Invalid proxy header value"),
    ],
)
def test_pr44b_transport_rejects_post_init_mutated_proxy_headers(
    header_name: bytes, header_value: bytes, match: str
) -> None:
    proxy = httpx.Proxy("http://proxy.example:8080")
    proxy.headers._list.append((header_name, header_name.lower(), header_value))

    with pytest.raises(ValueError, match=match):
        httpx.HTTPTransport(proxy=proxy, trust_env=False)

    with pytest.raises(ValueError, match=match):
        httpx.AsyncHTTPTransport(proxy=proxy, trust_env=False)
