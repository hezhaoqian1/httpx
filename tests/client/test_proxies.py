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


@pytest.mark.anyio
async def test_outbound_http_request_smuggling_validation_sync_and_async() -> None:
    sync_tr = httpx.HTTPTransport()
    async_tr = httpx.AsyncHTTPTransport()
    try:
        # Invalid method
        bad_method = httpx.Request("GET /evil HTTP/1.1", "http://example.com/")
        with pytest.raises(httpx.LocalProtocolError, match="Invalid HTTP method"):
            sync_tr.handle_request(bad_method)
        with pytest.raises(httpx.LocalProtocolError, match="Invalid HTTP method"):
            await async_tr.handle_async_request(bad_method)

        # Invalid targets (bytes CRLF, non-ASCII str, non-str/bytes, empty bytes)
        for bad_target in (b"/ok HTTP/1.1\r\nX: 1", "/caf\xe9", 123, b""):
            req_t = httpx.Request(
                "GET", "http://example.com/", extensions={"target": bad_target}
            )
            with pytest.raises(
                httpx.LocalProtocolError, match="Invalid HTTP request target"
            ):
                sync_tr.handle_request(req_t)
            with pytest.raises(
                httpx.LocalProtocolError, match="Invalid HTTP request target"
            ):
                await async_tr.handle_async_request(req_t)

        # Valid str target passes validation (verified via direct helper)
        from httpx._transports.default import _validate_outbound_http_request

        _validate_outbound_http_request(
            "CUSTOM",
            "/valid-str",
            [
                (b"Host", b"example.com"),
                (b"Accept", b""),
                (b"X-Empty", b""),
                (b"X-Seventeen-Bytes", b"1"),
                (b"Content-Length", b"5"),
                (b"Content-Length", b"5"),
            ],
        )

        # Bad header values on safe names & custom names (leading/trailing space, CRLF)
        for bad_hdrs in (
            [(b"Host", b"example.com"), (b"User-Agent", b" bad")],
            [(b"Host", b"example.com"), (b"User-Agent", b"a\r\nb: 1")],
            [(b"Host", b"example.com"), (b"X-Custom", b"bad ")],
            [(b"Host", b"example.com"), (b"X-Custom", b"a\x00b")],
        ):
            req_h = httpx.Request("GET", "http://example.com/", headers=bad_hdrs)
            with pytest.raises(
                httpx.LocalProtocolError, match="Invalid HTTP header value"
            ):
                sync_tr.handle_request(req_h)
            with pytest.raises(
                httpx.LocalProtocolError, match="Invalid HTTP header value"
            ):
                await async_tr.handle_async_request(req_h)

        # Bad header names (empty, space/CRLF)
        for bad_name in (b"", b"X Bad", b"X-Bad\r\n"):
            req_n = httpx.Request(
                "GET",
                "http://example.com/",
                headers=[(b"Host", b"example.com"), (bad_name, b"1")],
            )
            with pytest.raises(
                httpx.LocalProtocolError, match="Invalid HTTP header name"
            ):
                sync_tr.handle_request(req_n)
            with pytest.raises(
                httpx.LocalProtocolError, match="Invalid HTTP header name"
            ):
                await async_tr.handle_async_request(req_n)

        # Host validation: missing, duplicate (standard & mixed-case), bad chars
        req_no_host = httpx.Request(
            "GET", "http://example.com/", stream=httpx.ByteStream(b"")
        )
        with pytest.raises(httpx.LocalProtocolError, match="Missing mandatory Host"):
            sync_tr.handle_request(req_no_host)
        with pytest.raises(httpx.LocalProtocolError, match="Missing mandatory Host"):
            await async_tr.handle_async_request(req_no_host)

        for dup_host in (
            [(b"Host", b"a.com"), (b"host", b"b.com")],
            [(b"HOST", b"a.com"), (b"hOsT", b"b.com")],
        ):
            req_dh = httpx.Request("GET", "http://example.com/", headers=dup_host)
            with pytest.raises(httpx.LocalProtocolError, match="Duplicate Host"):
                sync_tr.handle_request(req_dh)

        for bad_host in (
            [(b"Host", b"a.com@evil.com")],
            [(b"Host", b"a.com/path")],
            [(b"Host", b"a.com\x80")],
            [(b"HOST", b"a.com\r\nX: 1")],
        ):
            req_bh = httpx.Request("GET", "http://example.com/", headers=bad_host)
            with pytest.raises(
                httpx.LocalProtocolError, match="Invalid Host header value"
            ):
                sync_tr.handle_request(req_bh)

        # Framing smuggling: invalid Content-Length, conflicting Content-Length, CL + TE
        for framing_hdrs, pattern in (
            (
                [(b"Host", b"example.com"), (b"Content-Length", b"12abc")],
                "Invalid Content-Length",
            ),
            (
                [
                    (b"Host", b"example.com"),
                    (b"Content-Length", b"5"),
                    (b"Content-Length", b"6"),
                ],
                "Conflicting Content-Length",
            ),
            (
                [
                    (b"Host", b"example.com"),
                    (b"Content-Length", b"5"),
                    (b"Transfer-Encoding", b"chunked"),
                ],
                "Cannot send both Content-Length and Transfer-Encoding",
            ),
        ):
            req_f = httpx.Request("POST", "http://example.com/", headers=framing_hdrs)
            with pytest.raises(httpx.LocalProtocolError, match=pattern):
                sync_tr.handle_request(req_f)
            with pytest.raises(httpx.LocalProtocolError, match=pattern):
                await async_tr.handle_async_request(req_f)
    finally:
        sync_tr.close()
        await async_tr.aclose()
