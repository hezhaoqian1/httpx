from __future__ import annotations

import pytest

import httpx
from httpx._urlparse import encode_host, urlparse

SECRET = "SUPERSECRET_TOKEN_987"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"scheme": "https", "netloc": f"alice:{SECRET}@evil.com".encode("ascii")},
        {
            "scheme": "https",
            "netloc": f"alice:{SECRET}@[::1]:8080".encode("ascii"),
        },
        {
            "scheme": "https",
            "netloc": f"[alice:{SECRET}@evil.com]:8080".encode("ascii"),
        },
        {"scheme": "https", "host": f"alice:{SECRET}@evil.com"},
        {"scheme": "https", "host": f"[alice:{SECRET}@evil.com]"},
        {"scheme": "https", "host": f"alice:{SECRET}@evil.com/x"},
    ],
)
def test_pr63a_url_kwargs_reject_at_without_leaking_secret(
    kwargs: dict[str, object],
) -> None:
    with pytest.raises(httpx.InvalidURL) as exc_info:
        httpx.URL(**kwargs)  # type: ignore[arg-type]
    assert SECRET not in str(exc_info.value)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"netloc": f"alice:{SECRET}@evil.com".encode("ascii")},
        {"netloc": f"alice:{SECRET}@[::1]:8080".encode("ascii")},
        {"host": f"alice:{SECRET}@evil.com"},
        {"host": f"[alice:{SECRET}@evil.com]"},
        {"host": f"alice:{SECRET}@evil.com/x"},
    ],
)
def test_pr63a_url_copy_with_rejects_at_without_leaking_secret(
    kwargs: dict[str, object],
) -> None:
    base = httpx.URL("https://example.com/path")
    with pytest.raises(httpx.InvalidURL) as exc_info:
        base.copy_with(**kwargs)
    assert SECRET not in str(exc_info.value)


@pytest.mark.parametrize(
    "bad_host,expected_fragment",
    [
        (f"[alice:{SECRET}@evil.com]", "[alice:[secure]@evil.com]"),
        (f"[alice:{SECRET}@evil%eth0]", "[alice:[secure]@evil%eth0]"),
        (f"alice:{SECRET}@evil.com/x", "alice:[secure]@evil.com/x"),
        (f"alice:{SECRET}@ü..invalid", "alice:[secure]@ü..invalid"),
        (f"xn--bad.alice:{SECRET}@evil.com", "xn--bad.alice:[secure]@evil.com"),
        (f"xn--n3h.alice:{SECRET}@evil.com", "xn--n3h.alice:[secure]@evil.com"),
    ],
)
def test_pr63a_encode_host_direct_scrubs_credentials_in_errors(
    bad_host: str, expected_fragment: str
) -> None:
    with pytest.raises(httpx.InvalidURL) as exc_info:
        encode_host(bad_host)
    message = str(exc_info.value)
    assert SECRET not in message
    assert expected_fragment in message


def test_pr63a_urlparse_direct_and_valid_ipv6_netloc_host_preserved() -> None:
    with pytest.raises(httpx.InvalidURL) as exc_netloc:
        urlparse(scheme="https", netloc=f"alice:{SECRET}@evil.com")
    assert SECRET not in str(exc_netloc.value)

    with pytest.raises(httpx.InvalidURL) as exc_host:
        urlparse(scheme="https", host=f"alice:{SECRET}@evil.com")
    assert SECRET not in str(exc_host.value)

    with pytest.raises(httpx.InvalidURL) as exc_port:
        urlparse(scheme="https", host="example.com", port=f"{SECRET}@evil.com")
    assert SECRET not in str(exc_port.value)

    # Fragment and port kwargs without '@' still parse cleanly.
    p_frag = urlparse(scheme="https", host="example.com", port="8443", fragment="top")
    assert p_frag.port == 8443
    assert p_frag.fragment == "top"

    # Legitimate IPv6 host / netloc / userinfo remain unchanged.
    u1 = httpx.URL(scheme="https", host="2001:db8::1", port=8443)
    assert u1.host == "2001:db8::1"
    assert u1.port == 8443

    u2 = httpx.URL("https://example.com/").copy_with(netloc=b"[::1]:8080")
    assert u2.host == "::1"
    assert u2.port == 8080

    u3 = httpx.URL(
        scheme="https",
        username="alice",
        password=SECRET,
        host="example.com",
    )
    assert u3.username == "alice"
    assert u3.password == SECRET
    assert u3.host == "example.com"


@pytest.mark.anyio
async def test_pr63a_sync_async_client_url_copy_with_parity() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200)  # pragma: no cover

    with httpx.Client(transport=httpx.MockTransport(handler)) as sync_client:
        with pytest.raises(httpx.InvalidURL) as sync_exc:
            sync_client.get(
                httpx.URL("https://example.com/").copy_with(
                    netloc=f"alice:{SECRET}@evil.com".encode("ascii")
                )
            )
    assert SECRET not in str(sync_exc.value)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler)
    ) as async_client:
        with pytest.raises(httpx.InvalidURL) as async_exc:
            await async_client.get(
                httpx.URL("https://example.com/").copy_with(
                    host=f"alice:{SECRET}@evil.com"
                )
            )
    assert SECRET not in str(async_exc.value)
