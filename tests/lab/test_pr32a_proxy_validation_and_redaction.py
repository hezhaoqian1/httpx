from __future__ import annotations

import typing

import httpcore
import pytest

import httpx


def test_proxy_http_https_rejects_colon_in_username_rfc7617() -> None:
    colon_urls = (
        "http://a%3Ab:s3cr3t_pw@proxy.example:8080",
        "https://a%3Ab:s3cr3t_pw@proxy.example:8443",
        "HTTP://a%3Ab:s3cr3t_pw@proxy.example:8080",
        "HTTPS://a%3Ab:s3cr3t_pw@proxy.example:8443",
        "http://tok%3Aval@proxy.example:8080",
        "https://tok%3Aval@proxy.example:8443",
    )
    for raw in colon_urls:
        with pytest.raises(
            ValueError, match="Proxy auth username must not contain ':'."
        ) as exc_info:
            httpx.Proxy(raw)
        msg = str(exc_info.value)
        assert "s3cr3t_pw" not in msg
        assert "tok" not in msg

        with pytest.raises(
            ValueError, match="Proxy auth username must not contain ':'."
        ):
            httpx.Client(proxy=raw, trust_env=False)

        with pytest.raises(
            ValueError, match="Proxy auth username must not contain ':'."
        ):
            httpx.AsyncClient(proxy=raw, trust_env=False)

    # Explicit auth= with colon in username rejected for http & https
    for base in (
        "http://proxy.example:8080",
        "https://proxy.example:8443",
        "http://clean:urlpass@proxy.example:8080",
    ):
        with pytest.raises(
            ValueError, match="Proxy auth username must not contain ':'."
        ) as exc_info:
            httpx.Proxy(base, auth=("user:smuggled", "s3cr3t_pw"))
        assert "user:smuggled" not in str(exc_info.value)
        assert "s3cr3t_pw" not in str(exc_info.value)

    # Explicit clean auth= overrides URL-embedded %3A userinfo and scrubs URL
    override = httpx.Proxy(
        "http://a%3Ab:urlpass@proxy.example:8080",
        auth=("clean_user", "clean_pass"),
    )
    assert str(override.url) == "http://proxy.example:8080"
    assert override.auth == ("clean_user", "clean_pass")
    assert override.raw_auth == (b"clean_user", b"clean_pass")

    # RFC 7617 allows ':' in password (URL-encoded or explicit auth=)
    pw_url = httpx.Proxy("http://user:p%3As%3As@proxy.example:8080")
    assert str(pw_url.url) == "http://proxy.example:8080"
    assert pw_url.auth == ("user", "p:s:s")
    assert pw_url.raw_auth == (b"user", b"p:s:s")

    pw_explicit = httpx.Proxy("https://proxy.example:8443", auth=("user", "p:s:s"))
    assert pw_explicit.auth == ("user", "p:s:s")
    assert pw_explicit.raw_auth == (b"user", b"p:s:s")


@pytest.mark.anyio
async def test_proxy_socks5_and_socks5h_allow_colon_in_username_rfc1929() -> None:
    for scheme in ("socks5", "socks5h"):
        p_url = httpx.Proxy(f"{scheme}://a%3Ab:p%3Ass@proxy.example:1080")
        assert str(p_url.url) == f"{scheme}://proxy.example:1080"
        assert p_url.auth == ("a:b", "p:ss")
        assert p_url.raw_auth == (b"a:b", b"p:ss")

        p_auth = httpx.Proxy(
            f"{scheme}://proxy.example:1080", auth=("a:b", "pass:word")
        )
        assert str(p_auth.url) == f"{scheme}://proxy.example:1080"
        assert p_auth.auth == ("a:b", "pass:word")
        assert p_auth.raw_auth == (b"a:b", b"pass:word")

        with httpx.Client(proxy=p_auth, trust_env=False) as client:
            transport = client._transport_for_url(httpx.URL("http://target.example/"))
            assert isinstance(transport, httpx.HTTPTransport)
            assert isinstance(transport._pool, httpcore.SOCKSProxy)

        async with httpx.AsyncClient(proxy=p_auth, trust_env=False) as aclient:
            atransport = aclient._transport_for_url(httpx.URL("http://target.example/"))
            assert isinstance(atransport, httpx.AsyncHTTPTransport)
            assert isinstance(atransport._pool, httpcore.AsyncSOCKSProxy)


def test_proxy_unknown_scheme_masks_userinfo_credentials() -> None:
    cases = (
        ("socks4://secret_bearer_token@proxy.example:1080", ("secret_bearer_token",)),
        ("socks4a://api_key_999@proxy.example:1080", ("api_key_999",)),
        ("ftp://alice:s3cr3t_pw@proxy.example:21", ("alice", "s3cr3t_pw")),
        ("http2://:only_secret@proxy.example:8080", ("only_secret",)),
    )
    for raw, secrets in cases:
        for candidate in (raw, httpx.URL(raw)):
            with pytest.raises(
                ValueError, match="Unknown scheme for proxy URL"
            ) as exc_info:
                httpx.Proxy(candidate)
            err = str(exc_info.value)
            for secret in secrets:
                assert secret not in err
            assert "@" not in err
            assert "proxy.example" in err

    with pytest.raises(
        ValueError,
        match=r"Unknown scheme for proxy URL URL\('ftp://proxy\.example'\)",
    ):
        httpx.Proxy("ftp://proxy.example:21")


def test_proxy_auth_element_type_validation() -> None:
    bad_element_auths: tuple[typing.Any, ...] = (
        (b"u", b"p"),
        (b"u", "p"),
        ("u", b"p"),
        (123, "p"),
        ("u", 456),
        (None, None),
        (None, "p"),
        ("u", None),
    )
    for scheme in ("http", "https", "socks5", "socks5h"):
        for bad_auth in bad_element_auths:
            with pytest.raises(
                TypeError,
                match="Proxy 'auth' credentials must be a 2-tuple of strings.",
            ):
                httpx.Proxy(f"{scheme}://proxy.example:8080", auth=bad_auth)

    bad_shape_auths: tuple[typing.Any, ...] = (
        (),
        ("only",),
        ("a", "b", "c"),
        "ab",
        ["u", "p"],
    )
    for bad_shape in bad_shape_auths:
        with pytest.raises(
            ValueError,
            match="Proxy auth must be a 2-tuple of \\(username, password\\).",
        ):
            httpx.Proxy("http://proxy.example:8080", auth=bad_shape)


@pytest.mark.anyio
async def test_client_and_async_client_proxy_type_guard_parity() -> None:
    invalid_proxies: tuple[typing.Any, ...] = (
        123,
        b"http://proxy.example:8080",
        {"http://": "http://proxy.example:8080"},
        ["http://proxy.example:8080"],
        object(),
        True,
    )
    for bad_proxy in invalid_proxies:
        expected_msg = (
            "Invalid type for 'proxy'. "
            f"Expected str, URL, or Proxy, got {type(bad_proxy).__name__}."
        )
        with pytest.raises(TypeError, match=expected_msg):
            httpx.Client(proxy=bad_proxy, trust_env=False)

        with pytest.raises(TypeError, match=expected_msg):
            httpx.AsyncClient(proxy=bad_proxy, trust_env=False)

    # Valid proxy types (str, URL, Proxy, None) continue working on both clients
    valid_proxies: tuple[str | httpx.URL | httpx.Proxy | None, ...] = (
        "http://proxy.example:8080",
        httpx.URL("http://proxy.example:8080"),
        httpx.Proxy("http://proxy.example:8080"),
        None,
    )
    for valid_proxy in valid_proxies:
        with httpx.Client(proxy=valid_proxy, trust_env=False) as client:
            transport = client._transport_for_url(httpx.URL("http://target.example/"))
            assert isinstance(transport, httpx.HTTPTransport)

        async with httpx.AsyncClient(proxy=valid_proxy, trust_env=False) as aclient:
            atransport = aclient._transport_for_url(httpx.URL("http://target.example/"))
            assert isinstance(atransport, httpx.AsyncHTTPTransport)
