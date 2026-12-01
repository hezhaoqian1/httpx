from __future__ import annotations

import typing
import warnings

import pytest

import httpx


def test_pr55c_proxy_rejects_lone_surrogates_in_auth_eagerly() -> None:
    for scheme in ("http", "https", "socks5", "socks5h"):
        url = f"{scheme}://proxy.example:8080"
        with pytest.raises(ValueError, match="valid UTF-8"):
            httpx.Proxy(url, auth=("u\ud800", "pass"))
        with pytest.raises(ValueError, match="valid UTF-8"):
            httpx.Proxy(url, auth=("user", "p\udfff"))

    # Valid ASCII and non-ASCII UTF-8 credentials succeed and encode cleanly
    proxy_utf8 = httpx.Proxy("http://proxy.example:8080", auth=("用户", "密码"))
    assert proxy_utf8.raw_auth == ("用户".encode(), "密码".encode())

    with pytest.raises(ValueError, match="must not contain ':'"):
        httpx.Proxy("http://proxy.example:8080", auth=("a:b", "pass"))


def test_pr55c_create_ssl_context_rejects_falsy_and_invalid_cert() -> None:
    bad_types: list[typing.Any] = [0, False, [], {}, 123, (123,), (None, "key.pem")]
    for bad in bad_types:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            with pytest.raises(TypeError, match="Invalid"):
                httpx.create_ssl_context(cert=bad, trust_env=False)

    bad_values: list[typing.Any] = [
        "",
        (),
        ("",),
        ("", "key.pem"),
        ("a.pem", "b.pem", "c.pem", "d.pem"),
    ]
    for bad in bad_values:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            with pytest.raises(ValueError, match="Invalid 'cert'"):
                httpx.create_ssl_context(cert=bad, trust_env=False)

    # cert=None still succeeds with no warning
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        ctx = httpx.create_ssl_context(cert=None, trust_env=False)
    assert ctx is not None
    assert caught == []
