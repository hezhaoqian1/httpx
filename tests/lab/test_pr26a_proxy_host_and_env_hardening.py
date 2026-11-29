from __future__ import annotations

import httpcore
import pytest

import httpx
from httpx._utils import get_environment_proxies

# ---------------------------------------------------------------------------
# 1. Hostless Proxy URLs Rejected with Credential Redaction (Sync & Async)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr26a_proxy_rejects_hostless_urls_and_redacts_credentials() -> None:
    hostless_urls = (
        "http://:8080",
        "http:///path",
        "http://",
        "https://:8443",
        "https://",
        "socks5://:1080",
        "socks5://",
        "socks5h://",
        "http://user:s3cr3t@:8080",
        "http://:s3cr3t@:8080",
        "http://tok_secret_value@:8080",
        "socks5h://user:s3cr3t@",
    )

    for raw in hostless_urls:
        with pytest.raises(ValueError, match="Missing host") as exc_info:
            httpx.Proxy(raw)
        err_msg = str(exc_info.value)
        assert "s3cr3t" not in err_msg
        assert "tok_secret_value" not in err_msg
        assert "user" not in err_msg

        with pytest.raises(ValueError, match="Missing host") as url_exc:
            httpx.Proxy(httpx.URL(raw))
        assert "s3cr3t" not in str(url_exc.value)
        assert "tok_secret_value" not in str(url_exc.value)

        with pytest.raises(ValueError, match="Missing host"):
            httpx.Client(proxy=raw, trust_env=False)

        with pytest.raises(ValueError, match="Missing host"):
            httpx.AsyncClient(proxy=raw, trust_env=False)

    # Explicit auth= credentials also must not leak on hostless proxy URLs
    with pytest.raises(ValueError, match="Missing host") as auth_exc:
        httpx.Proxy("http://:8080", auth=("alice", "s3cr3t"))
    assert "alice" not in str(auth_exc.value)
    assert "s3cr3t" not in str(auth_exc.value)


# ---------------------------------------------------------------------------
# 2. Valid Proxy URLs Preserved (IPv4, IPv6, IDN, localhost, SOCKS, auth)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr26a_proxy_preserves_valid_hosts_ipv4_ipv6_idn_and_auth_parity() -> (
    None
):
    http_cases = (
        ("http://127.0.0.1:8080", b"http", b"127.0.0.1", 8080),
        ("http://[::1]:8080", b"http", b"::1", 8080),
        ("http://müller.de:8080", b"http", b"xn--mller-kva.de", 8080),
        ("https://localhost:8443", b"https", b"localhost", 8443),
    )

    for raw, expected_scheme, expected_host, expected_port in http_cases:
        proxy = httpx.Proxy(raw, auth=("proxyuser", "proxypass"))
        assert proxy.auth == ("proxyuser", "proxypass")
        assert proxy.url.raw_host == expected_host
        expected_origin = httpcore.URL(
            scheme=expected_scheme,
            host=expected_host,
            port=expected_port,
            target=b"/",
        )

        with httpx.Client(proxy=proxy, trust_env=False) as client:
            transport = client._transport_for_url(httpx.URL("http://target.example/"))
            assert isinstance(transport, httpx.HTTPTransport)
            assert isinstance(transport._pool, httpcore.HTTPProxy)
            assert transport._pool._proxy_url == expected_origin

        async with httpx.AsyncClient(proxy=proxy, trust_env=False) as aclient:
            atransport = aclient._transport_for_url(httpx.URL("http://target.example/"))
            assert isinstance(atransport, httpx.AsyncHTTPTransport)
            assert isinstance(atransport._pool, httpcore.AsyncHTTPProxy)
            assert atransport._pool._proxy_url == expected_origin

    for socks_raw in ("socks5://127.0.0.1:1080", "socks5h://proxy.local:1080"):
        socks_proxy = httpx.Proxy(socks_raw)
        with httpx.Client(proxy=socks_proxy, trust_env=False) as client:
            transport = client._transport_for_url(httpx.URL("http://target.example/"))
            assert isinstance(transport, httpx.HTTPTransport)
            assert isinstance(transport._pool, httpcore.SOCKSProxy)

        async with httpx.AsyncClient(proxy=socks_proxy, trust_env=False) as aclient:
            atransport = aclient._transport_for_url(httpx.URL("http://target.example/"))
            assert isinstance(atransport, httpx.AsyncHTTPTransport)
            assert isinstance(atransport._pool, httpcore.AsyncSOCKSProxy)


# ---------------------------------------------------------------------------
# 3. Environment Proxies: Whitespace-Only Values Skipped (Sync & Async)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr26a_env_proxies_skip_whitespace_only_values_parity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HTTP_PROXY", "   ")
    monkeypatch.setenv("HTTPS_PROXY", "\t \n")
    monkeypatch.setenv("ALL_PROXY", "  ")

    assert get_environment_proxies() == {}

    with httpx.Client(trust_env=True) as client:
        assert (
            client._transport_for_url(httpx.URL("http://example.com/"))
            is client._transport
        )
        assert (
            client._transport_for_url(httpx.URL("https://example.com/"))
            is client._transport
        )

    async with httpx.AsyncClient(trust_env=True) as aclient:
        assert (
            aclient._transport_for_url(httpx.URL("http://example.com/"))
            is aclient._transport
        )
        assert (
            aclient._transport_for_url(httpx.URL("https://example.com/"))
            is aclient._transport
        )

    # Lowercase whitespace-only env var overrides uppercase proxy cleanly
    monkeypatch.setenv("HTTP_PROXY", "http://ignored.local:8080")
    monkeypatch.setenv("http_proxy", "   \t ")
    monkeypatch.setenv("NO_PROXY", "localhost")
    assert get_environment_proxies() == {"all://localhost": None}

    # Wildcard NO_PROXY with surrounding whitespace clears all mounts
    monkeypatch.setenv("HTTP_PROXY", "  http://proxy.local:8080  ")
    monkeypatch.delenv("http_proxy", raising=False)
    monkeypatch.setenv("NO_PROXY", "  *  ")
    assert get_environment_proxies() == {}


# ---------------------------------------------------------------------------
# 4. Environment Proxies: Whitespace-Padded Valid Values Trimmed (Sync & Async)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr26a_env_proxies_trim_whitespace_padded_values_parity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # (a) Explicit schemes + IPv6 + SOCKS5 with leading/trailing whitespace
    monkeypatch.setenv("HTTP_PROXY", "  http://proxy.local:8080  ")
    monkeypatch.setenv("HTTPS_PROXY", "  https://[::1]:8443  ")
    monkeypatch.setenv("ALL_PROXY", " \t socks5://127.0.0.1:1080 \n ")

    assert get_environment_proxies() == {
        "http://": "http://proxy.local:8080",
        "https://": "https://[::1]:8443",
        "all://": "socks5://127.0.0.1:1080",
    }

    expected_http = httpcore.URL(
        scheme=b"http", host=b"proxy.local", port=8080, target=b"/"
    )
    expected_https = httpcore.URL(scheme=b"https", host=b"::1", port=8443, target=b"/")

    with httpx.Client(trust_env=True) as client:
        t_http = client._transport_for_url(httpx.URL("http://example.com/"))
        assert isinstance(t_http, httpx.HTTPTransport)
        assert isinstance(t_http._pool, httpcore.HTTPProxy)
        assert t_http._pool._proxy_url == expected_http

        t_https = client._transport_for_url(httpx.URL("https://example.com/"))
        assert isinstance(t_https, httpx.HTTPTransport)
        assert isinstance(t_https._pool, httpcore.HTTPProxy)
        assert t_https._pool._proxy_url == expected_https

    async with httpx.AsyncClient(trust_env=True) as aclient:
        at_http = aclient._transport_for_url(httpx.URL("http://example.com/"))
        assert isinstance(at_http, httpx.AsyncHTTPTransport)
        assert isinstance(at_http._pool, httpcore.AsyncHTTPProxy)
        assert at_http._pool._proxy_url == expected_http

        at_https = aclient._transport_for_url(httpx.URL("https://example.com/"))
        assert isinstance(at_https, httpx.AsyncHTTPTransport)
        assert isinstance(at_https._pool, httpcore.AsyncHTTPProxy)
        assert at_https._pool._proxy_url == expected_https

    # (b) Bare host:port & bare IPv6 host:port with whitespace auto-prepend http://
    monkeypatch.setenv("HTTP_PROXY", "  proxy.local:8080  ")
    monkeypatch.setenv("HTTPS_PROXY", "\t[::1]:8443\n")
    monkeypatch.delenv("ALL_PROXY", raising=False)

    assert get_environment_proxies() == {
        "http://": "http://proxy.local:8080",
        "https://": "http://[::1]:8443",
    }

    with httpx.Client(trust_env=True) as client:
        t_bare = client._transport_for_url(httpx.URL("http://example.com/"))
        assert isinstance(t_bare, httpx.HTTPTransport)
        assert isinstance(t_bare._pool, httpcore.HTTPProxy)
        assert t_bare._pool._proxy_url == expected_http

    async with httpx.AsyncClient(trust_env=True) as aclient:
        at_bare = aclient._transport_for_url(httpx.URL("http://example.com/"))
        assert isinstance(at_bare, httpx.AsyncHTTPTransport)
        assert isinstance(at_bare._pool, httpcore.AsyncHTTPProxy)
        assert at_bare._pool._proxy_url == expected_http

    # (c) Uppercase scheme with surrounding whitespace parses cleanly
    monkeypatch.setenv("HTTP_PROXY", "  HTTP://proxy.local:8080  ")
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    assert get_environment_proxies() == {"http://": "HTTP://proxy.local:8080"}

    with httpx.Client(trust_env=True) as client:
        t_upper = client._transport_for_url(httpx.URL("http://example.com/"))
        assert isinstance(t_upper, httpx.HTTPTransport)
        assert isinstance(t_upper._pool, httpcore.HTTPProxy)
        assert t_upper._pool._proxy_url == expected_http

    # (d) Whitespace-padded hostless env proxy is trimmed and rejected by Client/Async
    monkeypatch.setenv("HTTP_PROXY", "  http://:8080  ")
    assert get_environment_proxies() == {"http://": "http://:8080"}
    with pytest.raises(ValueError, match="Missing host"):
        httpx.Client(trust_env=True)
    with pytest.raises(ValueError, match="Missing host"):
        httpx.AsyncClient(trust_env=True)
