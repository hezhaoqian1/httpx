from __future__ import annotations

import typing

import pytest

import httpx


def test_pr54a_basic_auth_blocks_memoryview_colon_bypass_and_bad_types() -> None:
    # Security: memoryview(b"a:b") must NOT bypass RFC 7617 ':' rejection
    bad_values: list[typing.Any] = [
        memoryview(b"a:b"),
        memoryview(b"user"),
        bytearray(b"a:b"),
        bytearray(b"user"),
        123,
        None,
        ["user"],
    ]
    for bad in bad_values:
        with pytest.raises(TypeError, match="Invalid type for 'username'"):
            httpx.BasicAuth(bad, "pass")
        with pytest.raises(TypeError, match="Invalid type for 'password'"):
            httpx.BasicAuth("user", bad)
        with pytest.raises(TypeError, match="Invalid type for 'username'"):
            httpx.Client(auth=(bad, "pass"), trust_env=False)
        with pytest.raises(TypeError, match="Invalid type for 'password'"):
            httpx.Client(auth=("user", bad), trust_env=False)

    # Valid str and bytes credentials continue to work cleanly
    auth_str = httpx.BasicAuth("user", "pass")
    auth_bytes = httpx.BasicAuth(b"user", b"pass")
    req_str = httpx.Request("GET", "https://example.com")
    req_bytes = httpx.Request("GET", "https://example.com")
    next(auth_str.auth_flow(req_str))
    next(auth_bytes.auth_flow(req_bytes))
    assert req_str.headers["authorization"] == req_bytes.headers["authorization"]
    assert req_str.headers["authorization"] == "Basic dXNlcjpwYXNz"

    # ':' in str or bytes username still raises ValueError
    with pytest.raises(ValueError, match="must not contain ':'"):
        httpx.BasicAuth("a:b", "pass")
    with pytest.raises(ValueError, match="must not contain ':'"):
        httpx.BasicAuth(b"a:b", b"pass")


def test_pr54a_digest_auth_and_function_auth_validate_constructor_args() -> None:
    bad_creds: list[typing.Any] = [
        123,
        None,
        memoryview(b"user"),
        bytearray(b"user"),
        ("user",),
    ]
    for bad in bad_creds:
        with pytest.raises(TypeError, match="Invalid type for 'username'"):
            httpx.DigestAuth(bad, "pass")
        with pytest.raises(TypeError, match="Invalid type for 'password'"):
            httpx.DigestAuth("user", bad)

    # Valid str and bytes DigestAuth credentials work cleanly
    da_str = httpx.DigestAuth("user", "pass")
    da_bytes = httpx.DigestAuth(b"user", b"pass")
    assert da_str._username == b"user"
    assert da_str._password == b"pass"
    assert da_bytes._username == b"user"
    assert da_bytes._password == b"pass"

    # FunctionAuth rejects non-callables eagerly in __init__
    bad_funcs: list[typing.Any] = [123, None, "not-callable", {}]
    for bad_func in bad_funcs:
        with pytest.raises(TypeError, match="Invalid type for 'func'"):
            httpx.FunctionAuth(bad_func)

    # Valid callable FunctionAuth works cleanly
    def _add_hdr(request: httpx.Request) -> httpx.Request:
        request.headers["X-Auth"] = "ok"
        return request

    fa = httpx.FunctionAuth(_add_hdr)
    req = httpx.Request("GET", "https://example.com")
    out = next(fa.auth_flow(req))
    assert out.headers["X-Auth"] == "ok"
