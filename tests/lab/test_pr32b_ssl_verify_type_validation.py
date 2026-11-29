from __future__ import annotations

import pathlib
import ssl
import typing

import pytest
import trustme

import httpx


def test_create_ssl_context_rejects_invalid_verify_types() -> None:
    invalid_values: tuple[typing.Any, ...] = (
        None,
        0,
        1,
        pathlib.Path("/ca.pem"),
        b"/ca.pem",
        object(),
        {},
    )
    for bad_verify in invalid_values:
        expected = (
            "Invalid type for 'verify'. Expected bool, str, or ssl.SSLContext, "
            f"got {type(bad_verify).__name__}."
        )
        for trust_env in (True, False):
            with pytest.raises(TypeError, match=expected):
                httpx.create_ssl_context(verify=bad_verify, trust_env=trust_env)


@pytest.mark.anyio
async def test_transports_and_clients_reject_invalid_verify_parity() -> None:
    invalid_values: tuple[typing.Any, ...] = (
        None,
        0,
        1,
        pathlib.Path("/ca.pem"),
        object(),
    )
    for bad_verify in invalid_values:
        expected = (
            "Invalid type for 'verify'. Expected bool, str, or ssl.SSLContext, "
            f"got {type(bad_verify).__name__}."
        )
        with pytest.raises(TypeError, match=expected):
            httpx.HTTPTransport(verify=bad_verify, trust_env=False)

        with pytest.raises(TypeError, match=expected):
            httpx.AsyncHTTPTransport(verify=bad_verify, trust_env=False)

        with pytest.raises(TypeError, match=expected):
            httpx.Client(verify=bad_verify, trust_env=False)

        with pytest.raises(TypeError, match=expected):
            httpx.AsyncClient(verify=bad_verify, trust_env=False)

    # Also verify trust_env=True rejects verify=None immediately
    none_msg = (
        "Invalid type for 'verify'. Expected bool, str, or ssl.SSLContext, "
        "got NoneType."
    )
    with pytest.raises(TypeError, match=none_msg):
        httpx.Client(verify=None, trust_env=True)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match=none_msg):
        httpx.AsyncClient(verify=None, trust_env=True)  # type: ignore[arg-type]


@pytest.mark.anyio
async def test_create_ssl_context_valid_verify_types_and_subclass(
    tmp_path: pathlib.Path,
) -> None:
    ctx_true = httpx.create_ssl_context(verify=True, trust_env=False)
    assert isinstance(ctx_true, ssl.SSLContext)
    assert ctx_true.verify_mode == ssl.CERT_REQUIRED
    assert ctx_true.check_hostname is True

    ctx_false = httpx.create_ssl_context(verify=False)
    assert isinstance(ctx_false, ssl.SSLContext)
    assert ctx_false.verify_mode == ssl.CERT_NONE
    assert ctx_false.check_hostname is False

    ca = trustme.CA()
    ca_file = tmp_path / "ca.pem"
    ca.cert_pem.write_to_path(ca_file)
    with pytest.warns(DeprecationWarning):
        ctx_str = httpx.create_ssl_context(verify=str(ca_file))
    assert isinstance(ctx_str, ssl.SSLContext)

    existing = ssl.create_default_context()
    assert httpx.create_ssl_context(verify=existing) is existing

    class _CustomSSLContext(ssl.SSLContext):
        pass

    sub_ctx = _CustomSSLContext(ssl.PROTOCOL_TLS_CLIENT)
    assert httpx.create_ssl_context(verify=sub_ctx) is sub_ctx

    with httpx.Client(verify=sub_ctx, trust_env=False) as client:
        assert isinstance(client._transport, httpx.HTTPTransport)

    async with httpx.AsyncClient(verify=sub_ctx, trust_env=False) as aclient:
        assert isinstance(aclient._transport, httpx.AsyncHTTPTransport)
