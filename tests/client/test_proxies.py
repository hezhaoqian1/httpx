import ssl
from pathlib import Path

import httpcore
import pytest

import httpx


def url_to_origin(url: str) -> httpcore.URL:
    """
    Given a URL string, return the origin in the raw tuple format that
    `httpcore` uses for it's representation.
    """
    u = httpx.URL(url)
    return httpcore.URL(scheme=u.raw_scheme, host=u.raw_host, port=u.port, target="/")


def test_socks_proxy():
    url = httpx.URL("http://www.example.com")

    for proxy in ("socks5://localhost/", "socks5h://localhost/"):
        client = httpx.Client(proxy=proxy)
        transport = client._transport_for_url(url)
        assert isinstance(transport, httpx.HTTPTransport)
        assert isinstance(transport._pool, httpcore.SOCKSProxy)

        async_client = httpx.AsyncClient(proxy=proxy)
        async_transport = async_client._transport_for_url(url)
        assert isinstance(async_transport, httpx.AsyncHTTPTransport)
        assert isinstance(async_transport._pool, httpcore.AsyncSOCKSProxy)


PROXY_URL = "http://[::1]"


@pytest.mark.parametrize(
    ["url", "proxies", "expected"],
    [
        ("http://example.com", {}, None),
        ("http://example.com", {"https://": PROXY_URL}, None),
        ("http://example.com", {"http://example.net": PROXY_URL}, None),
        # Using "*" should match any domain name.
        ("http://example.com", {"http://*": PROXY_URL}, PROXY_URL),
        ("https://example.com", {"http://*": PROXY_URL}, None),
        # Using "example.com" should match example.com, but not www.example.com
        ("http://example.com", {"http://example.com": PROXY_URL}, PROXY_URL),
        ("http://www.example.com", {"http://example.com": PROXY_URL}, None),
        # Using "*.example.com" should match www.example.com, but not example.com
        ("http://example.com", {"http://*.example.com": PROXY_URL}, None),
        ("http://www.example.com", {"http://*.example.com": PROXY_URL}, PROXY_URL),
        # Using "*example.com" should match example.com and www.example.com
        ("http://example.com", {"http://*example.com": PROXY_URL}, PROXY_URL),
        ("http://www.example.com", {"http://*example.com": PROXY_URL}, PROXY_URL),
        ("http://wwwexample.com", {"http://*example.com": PROXY_URL}, None),
        # ...
        ("http://example.com:443", {"http://example.com": PROXY_URL}, PROXY_URL),
        ("http://example.com", {"all://": PROXY_URL}, PROXY_URL),
        ("http://example.com", {"http://": PROXY_URL}, PROXY_URL),
        ("http://example.com", {"all://example.com": PROXY_URL}, PROXY_URL),
        ("http://example.com", {"http://example.com": PROXY_URL}, PROXY_URL),
        ("http://example.com", {"http://example.com:80": PROXY_URL}, PROXY_URL),
        ("http://example.com:8080", {"http://example.com:8080": PROXY_URL}, PROXY_URL),
        ("http://example.com:8080", {"http://example.com": PROXY_URL}, PROXY_URL),
        (
            "http://example.com",
            {
                "all://": PROXY_URL + ":1",
                "http://": PROXY_URL + ":2",
                "all://example.com": PROXY_URL + ":3",
                "http://example.com": PROXY_URL + ":4",
            },
            PROXY_URL + ":4",
        ),
        (
            "http://example.com",
            {
                "all://": PROXY_URL + ":1",
                "http://": PROXY_URL + ":2",
                "all://example.com": PROXY_URL + ":3",
            },
            PROXY_URL + ":3",
        ),
        (
            "http://example.com",
            {"all://": PROXY_URL + ":1", "http://": PROXY_URL + ":2"},
            PROXY_URL + ":2",
        ),
    ],
)
def test_transport_for_request(url, proxies, expected):
    mounts = {key: httpx.HTTPTransport(proxy=value) for key, value in proxies.items()}
    client = httpx.Client(mounts=mounts)

    transport = client._transport_for_url(httpx.URL(url))

    if expected is None:
        assert transport is client._transport
    else:
        assert isinstance(transport, httpx.HTTPTransport)
        assert isinstance(transport._pool, httpcore.HTTPProxy)
        assert transport._pool._proxy_url == url_to_origin(expected)


@pytest.mark.anyio
@pytest.mark.network
async def test_async_proxy_close():
    try:
        transport = httpx.AsyncHTTPTransport(proxy=PROXY_URL)
        client = httpx.AsyncClient(mounts={"https://": transport})
        await client.get("http://example.com")
    finally:
        await client.aclose()


@pytest.mark.network
def test_sync_proxy_close():
    try:
        transport = httpx.HTTPTransport(proxy=PROXY_URL)
        client = httpx.Client(mounts={"https://": transport})
        client.get("http://example.com")
    finally:
        client.close()


def test_unsupported_proxy_scheme():
    with pytest.raises(ValueError):
        httpx.Client(proxy="ftp://127.0.0.1")


@pytest.mark.parametrize(
    ["url", "env", "expected"],
    [
        ("http://google.com", {}, None),
        (
            "http://google.com",
            {"HTTP_PROXY": "http://example.com"},
            "http://example.com",
        ),
        # Auto prepend http scheme
        ("http://google.com", {"HTTP_PROXY": "example.com"}, "http://example.com"),
        (
            "http://google.com",
            {"HTTP_PROXY": "http://example.com", "NO_PROXY": "google.com"},
            None,
        ),
        # Everything proxied when NO_PROXY is empty/unset
        (
            "http://127.0.0.1",
            {"ALL_PROXY": "http://localhost:123", "NO_PROXY": ""},
            "http://localhost:123",
        ),
        # Not proxied if NO_PROXY matches URL.
        (
            "http://127.0.0.1",
            {"ALL_PROXY": "http://localhost:123", "NO_PROXY": "127.0.0.1"},
            None,
        ),
        # Proxied if NO_PROXY scheme does not match URL.
        (
            "http://127.0.0.1",
            {"ALL_PROXY": "http://localhost:123", "NO_PROXY": "https://127.0.0.1"},
            "http://localhost:123",
        ),
        # Proxied if NO_PROXY scheme does not match host.
        (
            "http://127.0.0.1",
            {"ALL_PROXY": "http://localhost:123", "NO_PROXY": "1.1.1.1"},
            "http://localhost:123",
        ),
        # Not proxied if NO_PROXY matches host domain suffix.
        (
            "http://courses.mit.edu",
            {"ALL_PROXY": "http://localhost:123", "NO_PROXY": "mit.edu"},
            None,
        ),
        # Proxied even though NO_PROXY matches host domain *prefix*.
        (
            "https://mit.edu.info",
            {"ALL_PROXY": "http://localhost:123", "NO_PROXY": "mit.edu"},
            "http://localhost:123",
        ),
        # Not proxied if one item in NO_PROXY case matches host domain suffix.
        (
            "https://mit.edu.info",
            {"ALL_PROXY": "http://localhost:123", "NO_PROXY": "mit.edu,edu.info"},
            None,
        ),
        # Not proxied if one item in NO_PROXY case matches host domain suffix.
        # May include whitespace.
        (
            "https://mit.edu.info",
            {"ALL_PROXY": "http://localhost:123", "NO_PROXY": "mit.edu, edu.info"},
            None,
        ),
        # Proxied if no items in NO_PROXY match.
        (
            "https://mit.edu.info",
            {"ALL_PROXY": "http://localhost:123", "NO_PROXY": "mit.edu,mit.info"},
            "http://localhost:123",
        ),
        # Proxied if NO_PROXY domain doesn't match.
        (
            "https://foo.example.com",
            {"ALL_PROXY": "http://localhost:123", "NO_PROXY": "www.example.com"},
            "http://localhost:123",
        ),
        # Not proxied for subdomains matching NO_PROXY, with a leading ".".
        (
            "https://www.example1.com",
            {"ALL_PROXY": "http://localhost:123", "NO_PROXY": ".example1.com"},
            None,
        ),
        # Proxied, because NO_PROXY subdomains only match if "." separated.
        (
            "https://www.example2.com",
            {"ALL_PROXY": "http://localhost:123", "NO_PROXY": "ample2.com"},
            "http://localhost:123",
        ),
        # No requests are proxied if NO_PROXY="*" is set.
        (
            "https://www.example3.com",
            {"ALL_PROXY": "http://localhost:123", "NO_PROXY": "*"},
            None,
        ),
    ],
)
@pytest.mark.parametrize("client_class", [httpx.Client, httpx.AsyncClient])
def test_proxies_environ(monkeypatch, client_class, url, env, expected):
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    client = client_class()
    transport = client._transport_for_url(httpx.URL(url))

    if expected is None:
        assert transport == client._transport
    else:
        assert transport._pool._proxy_url == url_to_origin(expected)


@pytest.mark.parametrize(
    ["proxies", "is_valid"],
    [
        ({"http": "http://127.0.0.1"}, False),
        ({"https": "http://127.0.0.1"}, False),
        ({"all": "http://127.0.0.1"}, False),
        ({"http://": "http://127.0.0.1"}, True),
        ({"https://": "http://127.0.0.1"}, True),
        ({"all://": "http://127.0.0.1"}, True),
    ],
)
def test_for_deprecated_proxy_params(proxies, is_valid):
    mounts = {key: httpx.HTTPTransport(proxy=value) for key, value in proxies.items()}

    if not is_valid:
        with pytest.raises(ValueError):
            httpx.Client(mounts=mounts)
    else:
        httpx.Client(mounts=mounts)


def test_proxy_with_mounts():
    proxy_transport = httpx.HTTPTransport(proxy="http://127.0.0.1")
    client = httpx.Client(mounts={"http://": proxy_transport})

    transport = client._transport_for_url(httpx.URL("http://example.com"))
    assert transport == proxy_transport


@pytest.mark.parametrize(
    "transport_cls, pool_cls",
    [
        (httpx.HTTPTransport, httpcore.HTTPProxy),
        (httpx.AsyncHTTPTransport, httpcore.AsyncHTTPProxy),
    ],
)
def test_https_proxy_default_ssl_context_honors_trust_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    transport_cls: type[httpx.HTTPTransport] | type[httpx.AsyncHTTPTransport],
    pool_cls: type[httpcore.HTTPProxy] | type[httpcore.AsyncHTTPProxy],
) -> None:
    keylog_path = tmp_path / "proxy_keylog.txt"
    monkeypatch.setenv("SSLKEYLOGFILE", str(keylog_path))

    transport_no_env = transport_cls(
        proxy="https://proxy.example.com:8443", trust_env=False
    )
    assert isinstance(
        transport_no_env._pool, (httpcore.HTTPProxy, httpcore.AsyncHTTPProxy)
    )
    assert isinstance(transport_no_env._pool, pool_cls)
    proxy_ssl_no_env = transport_no_env._pool._proxy_ssl_context
    assert proxy_ssl_no_env is not None
    assert proxy_ssl_no_env.keylog_filename is None
    assert not keylog_path.exists()

    transport_env = transport_cls(
        proxy="https://proxy.example.com:8443", trust_env=True
    )
    assert isinstance(
        transport_env._pool, (httpcore.HTTPProxy, httpcore.AsyncHTTPProxy)
    )
    assert isinstance(transport_env._pool, pool_cls)
    proxy_ssl_env = transport_env._pool._proxy_ssl_context
    assert proxy_ssl_env is not None
    assert proxy_ssl_env.keylog_filename == str(keylog_path)

    custom_ctx = ssl.create_default_context()
    transport_custom = transport_cls(
        proxy=httpx.Proxy("https://proxy.example.com:8443", ssl_context=custom_ctx),
        trust_env=False,
    )
    assert isinstance(
        transport_custom._pool, (httpcore.HTTPProxy, httpcore.AsyncHTTPProxy)
    )
    assert isinstance(transport_custom._pool, pool_cls)
    assert transport_custom._pool._proxy_ssl_context is custom_ctx

    transport_http = transport_cls(
        proxy="http://proxy.example.com:8080", trust_env=False
    )
    assert isinstance(
        transport_http._pool, (httpcore.HTTPProxy, httpcore.AsyncHTTPProxy)
    )
    assert isinstance(transport_http._pool, pool_cls)
    assert transport_http._pool._proxy_ssl_context is None


@pytest.mark.parametrize("client_class", [httpx.Client, httpx.AsyncClient])
def test_explicit_mounts_take_precedence_over_env_proxies(
    monkeypatch: pytest.MonkeyPatch,
    client_class: type[httpx.Client] | type[httpx.AsyncClient],
) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://env-http-proxy:8080")
    monkeypatch.setenv("HTTPS_PROXY", "http://env-https-proxy:8443")
    monkeypatch.setenv("NO_PROXY", "internal.corp")

    mock_all = httpx.MockTransport(lambda _r: httpx.Response(200, text="mock_all"))
    mock_api = httpx.MockTransport(lambda _r: httpx.Response(200, text="mock_api"))

    # Catch-all mounts override env proxies and NO_PROXY without shadowed proxies.
    for catchall in ("all://", "", "ALL://", "all://*"):
        client = client_class(mounts={catchall: mock_all})
        for url in (
            "http://example.com/",
            "https://example.com/",
            "http://internal.corp/",
            "https://internal.corp/",
        ):
            assert client._transport_for_url(httpx.URL(url)) is mock_all
        assert len(client._mounts) == 1

    # Scheme catch-all mounts win over NO_PROXY and drop shadowed scheme proxy.
    for scheme_key in ("http://", "HTTP://"):
        client = client_class(mounts={scheme_key: mock_all})
        assert client._transport_for_url(httpx.URL("http://internal.corp/")) is mock_all
        assert len(client._mounts) == 3
        https_other = client._transport_for_url(httpx.URL("https://other.example/"))
        assert https_other is not mock_all
        assert https_other is not client._transport
        assert (
            client._transport_for_url(httpx.URL("https://internal.corp/"))
            is client._transport
        )

    # Narrow mount preserves env proxy for unrelated hosts.
    client = client_class(mounts={"https://specific.corp": mock_api})
    assert client._transport_for_url(httpx.URL("https://specific.corp/a")) is mock_api
    other_tr = client._transport_for_url(httpx.URL("https://other.example/a"))
    assert other_tr is not mock_api
    assert other_tr is not client._transport

    # Explicit mounts={"all://": None} cleanly bypasses env proxies.
    client = client_class(mounts={"all://": None})
    assert (
        client._transport_for_url(httpx.URL("http://example.com/")) is client._transport
    )

    # Explicit proxy= with narrow and catch-all mounts preserves specificity.
    client = client_class(
        proxy="http://explicit-proxy:8080",
        mounts={"https://specific.corp": mock_api},
    )
    assert client._transport_for_url(httpx.URL("https://specific.corp/")) is mock_api
    other_tr = client._transport_for_url(httpx.URL("https://other.example/"))
    assert other_tr is not mock_api
    assert other_tr is not client._transport

    client = client_class(
        proxy="http://explicit-proxy:8080",
        mounts={"all://": mock_all},
    )
    assert client._transport_for_url(httpx.URL("https://other.example/")) is mock_all
    assert len(client._mounts) == 1

    client = client_class(
        mounts={"all://": mock_all, "https://api.example.com": mock_api}
    )
    assert (
        client._transport_for_url(httpx.URL("https://api.example.com/v1")) is mock_api
    )
    assert client._transport_for_url(httpx.URL("http://internal.corp/")) is mock_all
