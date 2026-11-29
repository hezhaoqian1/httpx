from __future__ import annotations

import pytest

import httpx
from httpx._multipart import get_multipart_boundary_from_content_type


def test_pr18b_proxy_repr_redacts_sensitive_headers() -> None:
    proxy = httpx.Proxy(
        "http://proxy.example:8080",
        headers={
            "Proxy-Authorization": "Basic c2VjcmV0OnBhc3M=",
            "Authorization": "Bearer super-secret-token",
            "X-Trace": "visible-123",
        },
    )
    rendered = repr(proxy)
    assert "c2VjcmV0OnBhc3M=" not in rendered
    assert "super-secret-token" not in rendered
    assert "[secure]" in rendered
    assert "visible-123" in rendered


def _make_digest_handler(qop_header: str) -> httpx.MockTransport:
    def _handler(request: httpx.Request) -> httpx.Response:
        if "Authorization" not in request.headers:
            return httpx.Response(
                401,
                headers={
                    "WWW-Authenticate": (
                        f'Digest realm="api", nonce="abc123", qop="{qop_header}"'
                    )
                },
            )
        auth_hdr = request.headers["Authorization"]
        assert auth_hdr.startswith("Digest ")
        assert "qop=auth" in auth_hdr
        return httpx.Response(200, text="authed")

    return httpx.MockTransport(_handler)


def test_pr18b_sync_digest_auth_case_insensitive_qop() -> None:
    for qop_val in ("AUTH", "Auth, Auth-Int", " AUTH-INT , AUTH "):
        with httpx.Client(
            transport=_make_digest_handler(qop_val),
            auth=httpx.DigestAuth("alice", "secret"),
            trust_env=False,
        ) as client:
            resp = client.get("https://example.com/protected")
        assert resp.status_code == 200
        assert resp.text == "authed"

    # Uppercase AUTH-INT alone still raises NotImplementedError (not ProtocolError)
    with httpx.Client(
        transport=_make_digest_handler("AUTH-INT"),
        auth=httpx.DigestAuth("alice", "secret"),
        trust_env=False,
    ) as client:
        with pytest.raises(NotImplementedError):
            client.get("https://example.com/protected")


@pytest.mark.anyio
async def test_pr18b_async_digest_auth_case_insensitive_qop() -> None:
    for qop_val in ("AUTH", "Auth-Int, Auth"):
        async with httpx.AsyncClient(
            transport=_make_digest_handler(qop_val),
            auth=httpx.DigestAuth("alice", "secret"),
            trust_env=False,
        ) as client:
            resp = await client.get("https://example.com/protected")
        assert resp.status_code == 200
        assert resp.text == "authed"


def test_pr18b_multipart_boundary_quote_aware_parsing() -> None:
    # Semicolon + fake boundary inside an earlier quoted param must NOT hijack boundary
    assert (
        get_multipart_boundary_from_content_type(
            b'multipart/form-data; foo="a;boundary=evil"; boundary="real;123"'
        )
        == b"real;123"
    )
    # Escaped quote/backslash inside quoted boundary + OWS after closing quote
    assert (
        get_multipart_boundary_from_content_type(
            b'multipart/form-data; boundary="a\\"b\\\\c" ; extra=1'
        )
        == b'a"b\\c'
    )
    # Valueless parameter, OWS around '=', uppercase param name, trailing junk
    assert (
        get_multipart_boundary_from_content_type(
            b"multipart/form-data; flag; BOUNDARY =  abc123 ; charset=utf-8"
        )
        == b"abc123"
    )
    # Unterminated quoted boundary preserves leading '"' so MultipartStream rejects it
    assert (
        get_multipart_boundary_from_content_type(
            b'multipart/form-data; boundary="unclosed'
        )
        == b'"unclosed'
    )
    # Explicit empty quoted boundary returns b"" (rejected by MultipartStream);
    # absent boundary with trailing semicolons returns None cleanly
    assert (
        get_multipart_boundary_from_content_type(b'multipart/form-data; boundary=""; ;')
        == b""
    )
    assert (
        get_multipart_boundary_from_content_type(b'multipart/form-data; foo="bar"; ; ')
        is None
    )
