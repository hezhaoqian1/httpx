from __future__ import annotations

import hashlib
import typing
from urllib.request import parse_keqv_list

import pytest

import httpx
from httpx._auth import _extract_digest_challenges


def _parse_digest_auth_header(header: str) -> dict[str, str]:
    assert header.startswith("Digest ")
    parsed = _extract_digest_challenges(header)
    assert len(parsed) == 1
    return parsed[0]


def _sha512_256_hex(data: bytes) -> str:
    return hashlib.new("sha512_256", data).hexdigest()


@pytest.mark.anyio
async def test_digest_auth_rfc7616_sha512_256_exact_vector_sync_and_async(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # RFC 7616 §3.9.1 inputs verified directly against FIPS 180-4 SHA-512/256.
    realm = "http-auth@example.org"
    nonce = "7ypf/xlj9XXwfDPEoM4URrv/xwf94BcCAzFZH4GiTo0v"
    cnonce = "f2/wE4q74E6zIJEtWaHKaf5wv/H5QzzpXusqGemxURZJ"
    uri = "/dir/index.html"
    opaque = "FQhe/qaU925kfnzjCev0ciny7QMkPqMAFRtzCUYo5tdS"

    # Verify NIST FIPS 180-4 SHA-512/256("abc") distinct IV (not truncated SHA-512).
    assert (
        _sha512_256_hex(b"abc")
        == "53048e2681941ef99b2e29b76b4c7dabe4c2d0c634fc6d46e0e2f13107e7af23"
    )
    assert _sha512_256_hex(b"abc") != hashlib.sha512(b"abc").hexdigest()[:64]

    expected_response = (
        "430d05014cecc49cab6fbe03176d41a1da86cbfe24a16580e22aaad928d960d0"
    )
    assert len(expected_response) == 64

    seen_auth_headers: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        auth_hdr = request.headers.get("Authorization")
        if auth_hdr is None:
            return httpx.Response(
                401,
                headers={
                    "WWW-Authenticate": (
                        f'Digest realm="{realm}", qop="auth", '
                        f'algorithm=SHA-512-256, nonce="{nonce}", opaque="{opaque}"'
                    )
                },
            )
        seen_auth_headers.append(auth_hdr)
        return httpx.Response(200, text="ok")

    sync_auth = httpx.DigestAuth("Mufasa", "Circle of Life")
    monkeypatch.setattr(
        sync_auth,
        "_get_client_nonce",
        lambda nonce_count, nonce: cnonce.encode("ascii"),
    )
    with httpx.Client(transport=httpx.MockTransport(handler), auth=sync_auth) as client:
        r1 = client.get(f"https://example.org{uri}")
        assert r1.status_code == 200

    async_auth = httpx.DigestAuth("Mufasa", "Circle of Life")
    monkeypatch.setattr(
        async_auth,
        "_get_client_nonce",
        lambda nonce_count, nonce: cnonce.encode("ascii"),
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), auth=async_auth
    ) as async_client:
        r2 = await async_client.get(f"https://example.org{uri}")
        assert r2.status_code == 200

    assert len(seen_auth_headers) == 2
    assert seen_auth_headers[0] == seen_auth_headers[1]
    fields = _parse_digest_auth_header(seen_auth_headers[0])
    assert fields["algorithm"] == "SHA-512-256"
    assert fields["response"] == expected_response
    assert fields["nc"] == "00000001"
    assert fields["qop"] == "auth"
    assert fields["opaque"] == opaque


@pytest.mark.anyio
@pytest.mark.parametrize(
    "algorithm", ["SHA-512-256", "sha-512-256", "SHA-512-256-SESS", "sha-512-256-sess"]
)
async def test_digest_auth_sha512_256_and_sess_sync_async_parity(
    algorithm: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    realm = "testrealm"
    nonce = "server-nonce-123"
    cnonce_seq = [b"1111111111111111", b"2222222222222222"]

    def make_handler(
        recorded: list[str],
    ) -> typing.Callable[[httpx.Request], httpx.Response]:
        def handler(request: httpx.Request) -> httpx.Response:
            auth_hdr = request.headers.get("Authorization")
            if auth_hdr is None:
                return httpx.Response(
                    401,
                    headers={
                        "WWW-Authenticate": (
                            f'Digest realm="{realm}", qop="auth", '
                            f'algorithm={algorithm}, nonce="{nonce}"'
                        )
                    },
                )
            recorded.append(auth_hdr)
            return httpx.Response(200)

        return handler

    sync_headers: list[str] = []
    sync_auth = httpx.DigestAuth("alice", "secret")
    sync_iter = iter(cnonce_seq)
    monkeypatch.setattr(
        sync_auth, "_get_client_nonce", lambda nonce_count, nonce: next(sync_iter)
    )
    with httpx.Client(
        transport=httpx.MockTransport(make_handler(sync_headers)), auth=sync_auth
    ) as sync_client:
        assert sync_client.get("https://example.org/res").status_code == 200
        assert sync_client.get("https://example.org/res").status_code == 200

    async_headers: list[str] = []
    async_auth = httpx.DigestAuth("alice", "secret")
    async_iter = iter(cnonce_seq)
    monkeypatch.setattr(
        async_auth, "_get_client_nonce", lambda nonce_count, nonce: next(async_iter)
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(make_handler(async_headers)), auth=async_auth
    ) as async_client:
        assert (await async_client.get("https://example.org/res")).status_code == 200
        assert (await async_client.get("https://example.org/res")).status_code == 200

    assert sync_headers == async_headers
    assert len(sync_headers) == 2

    # Verify exact SHA-512/256 digest math including -sess HA1 cnonce pinning on nc=2.
    ha1 = _sha512_256_hex(f"alice:{realm}:secret".encode())
    if algorithm.lower().endswith("-sess"):
        ha1 = _sha512_256_hex(f"{ha1}:{nonce}:1111111111111111".encode())
    ha2 = _sha512_256_hex(b"GET:/res")
    expected_r1 = _sha512_256_hex(
        f"{ha1}:{nonce}:00000001:1111111111111111:auth:{ha2}".encode()
    )
    expected_r2 = _sha512_256_hex(
        f"{ha1}:{nonce}:00000002:2222222222222222:auth:{ha2}".encode()
    )

    f1 = parse_keqv_list(sync_headers[0][len("Digest ") :].split(", "))
    f2 = parse_keqv_list(sync_headers[1][len("Digest ") :].split(", "))
    assert f1["response"] == expected_r1
    assert f2["response"] == expected_r2
    assert f1["nc"] == "00000001"
    assert f2["nc"] == "00000002"


def test_default_digest_algorithms_gracefully_omits_when_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from httpx._auth import _default_digest_algorithms

    monkeypatch.setattr(hashlib, "algorithms_available", {"md5", "sha1", "sha256"})
    algs = _default_digest_algorithms()
    assert "SHA-512-256" not in algs
    assert "SHA-512-256-SESS" not in algs
    assert "SHA-256" in algs
