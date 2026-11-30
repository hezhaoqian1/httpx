from __future__ import annotations

import pytest

import httpx


@pytest.mark.parametrize(
    "encoding",
    ["utf-8-sig", "utf-16", "utf-16-le", "utf-32", "cp500"],
)
def test_pr40d_request_multipart_boundary_with_non_ascii_compatible_headers(
    encoding: str,
) -> None:
    headers = httpx.Headers(
        {"Content-Type": "multipart/form-data; boundary=custombound123"},
        encoding=encoding,
    )
    req = httpx.Request(
        "POST",
        "https://example.com/upload",
        headers=headers,
        files={"file": ("hello.txt", b"payload", "text/plain")},
    )
    body = req.read()
    assert req.headers["content-type"] == (
        "multipart/form-data; boundary=custombound123"
    )
    assert body.startswith(b"--custombound123\r\n")
    assert body.endswith(b"--custombound123--\r\n")


def test_pr40d_request_multipart_boundary_iso_8859_1_params_and_validation() -> None:
    headers = httpx.Headers(
        [(b"Content-Type", b"multipart/form-data; x-note=caf\xe9; boundary=ok123")]
    )
    assert headers.encoding == "iso-8859-1"
    req = httpx.Request(
        "POST",
        "https://example.com/upload",
        headers=headers,
        files={"file": ("a.txt", b"ok", "text/plain")},
    )
    body = req.read()
    assert body.startswith(b"--ok123\r\n")
    assert body.endswith(b"--ok123--\r\n")

    bad_headers = httpx.Headers(
        [(b"Content-Type", b"multipart/form-data; boundary=caf\xe9")]
    )
    with pytest.raises(ValueError, match="Invalid multipart boundary"):
        httpx.Request(
            "POST",
            "https://example.com/upload",
            headers=bad_headers,
            files={"file": ("a.txt", b"ok", "text/plain")},
        )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "encoding",
    ["utf-8-sig", "utf-16", "utf-16-le", "utf-32", "cp500"],
)
async def test_pr40d_digest_auth_401_set_cookie_with_non_ascii_compatible_headers(
    encoding: str,
) -> None:
    seen_cookies: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_cookies.append(request.headers.get("cookie"))
        if "authorization" not in request.headers:
            challenge_headers = httpx.Headers(
                [
                    (
                        "WWW-Authenticate",
                        'Digest realm="test", nonce="n123", qop="auth"',
                    ),
                    ("X-Noise", "ignore"),
                    ("Set-Cookie", "session=abc123; Path=/"),
                    ("Set-Cookie", "stale=; Max-Age=0; Path=/"),
                ],
                encoding=encoding,
            )
            return httpx.Response(401, headers=challenge_headers)
        return httpx.Response(200, text="ok")

    # Sync
    with httpx.Client(
        transport=httpx.MockTransport(handler),
        auth=httpx.DigestAuth("user", "pass"),
        trust_env=False,
    ) as client:
        resp = client.get(
            "https://example.com/protected",
            headers={"Cookie": "keep=1; stale=old"},
        )
    assert resp.status_code == 200
    assert seen_cookies == ["keep=1; stale=old", "keep=1; session=abc123"]

    # Async parity
    seen_cookies.clear()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        auth=httpx.DigestAuth("user", "pass"),
        trust_env=False,
    ) as aclient:
        aresp = await aclient.get(
            "https://example.com/protected",
            headers={"Cookie": "keep=1; stale=old"},
        )
    assert aresp.status_code == 200
    assert seen_cookies == ["keep=1; stale=old", "keep=1; session=abc123"]


def test_pr40d_digest_auth_401_set_cookie_preserves_raw_iso_8859_1_path() -> None:
    seen_cookies: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_cookies.append(request.headers.get("cookie"))
        if "authorization" not in request.headers:
            challenge_headers = httpx.Headers(
                [
                    (
                        b"WWW-Authenticate",
                        b'Digest realm="test", nonce="n123", qop="auth"',
                    ),
                    (b"Set-Cookie", b"tok=caf\xe9; Path=/"),
                ]
            )
            assert challenge_headers.encoding == "iso-8859-1"
            return httpx.Response(401, headers=challenge_headers)
        return httpx.Response(200, text="ok")

    with httpx.Client(
        transport=httpx.MockTransport(handler),
        auth=httpx.DigestAuth("user", "pass"),
        trust_env=False,
    ) as client:
        resp = client.get("https://example.com/protected")
    assert resp.status_code == 200
    assert seen_cookies == [None, "tok=caf\xe9"]
