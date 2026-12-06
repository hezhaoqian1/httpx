from __future__ import annotations

import pytest

import httpx


@pytest.mark.parametrize("encoding", ["utf-16", "utf-16-le", "utf-32", "cp037"])
@pytest.mark.anyio
async def test_pr71c_cross_origin_redirect_strips_raw_ascii_with_non_ascii_enc(
    encoding: str,
) -> None:
    seen: list[tuple[str, list[tuple[bytes, bytes]]]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url), list(request.headers.raw)))
        if request.url.host == "a.example":
            return httpx.Response(
                302, headers={"Location": "https://evil.example/steal"}
            )
        return httpx.Response(200)

    # Sync
    with httpx.Client(
        transport=httpx.MockTransport(_handler), follow_redirects=True
    ) as sc:
        req = sc.build_request(
            "POST",
            "https://a.example/1",
            headers={
                "Authorization": "Bearer SECRET",
                "Proxy-Authorization": "Basic P",
                "Cookie": "sid=1",
                "Content-Type": "text/plain",
            },
            content=b"payload",
        )
        req.headers.encoding = encoding
        resp = sc.send(req)
        assert resp.status_code == 200
    assert len(seen) == 2
    hop2_names_sync = [k.lower() for k, _ in seen[1][1]]
    assert b"authorization" not in hop2_names_sync
    assert b"proxy-authorization" not in hop2_names_sync
    assert b"cookie" not in hop2_names_sync
    assert b"content-length" not in hop2_names_sync
    assert b"content-type" not in hop2_names_sync
    assert b"host" not in hop2_names_sync

    # Async
    seen.clear()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_handler), follow_redirects=True
    ) as ac:
        req = ac.build_request(
            "POST",
            "https://a.example/1",
            headers={
                "Authorization": "Bearer SECRET",
                "Proxy-Authorization": "Basic P",
                "Cookie": "sid=1",
                "Content-Type": "text/plain",
            },
            content=b"payload",
        )
        req.headers.encoding = encoding
        resp = await ac.send(req)
        assert resp.status_code == 200
    assert len(seen) == 2
    hop2_names_async = [k.lower() for k, _ in seen[1][1]]
    assert b"authorization" not in hop2_names_async
    assert b"proxy-authorization" not in hop2_names_async
    assert b"cookie" not in hop2_names_async
    assert b"content-length" not in hop2_names_async
    assert b"content-type" not in hop2_names_async
    assert b"host" not in hop2_names_async


@pytest.mark.anyio
async def test_pr71c_same_origin_digest_stripped_basic_kept_utf16() -> None:
    seen: list[list[tuple[bytes, bytes]]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append(list(request.headers.raw))
        if request.url.path == "/1":
            return httpx.Response(302, headers={"Location": "http://[::1]/2"})
        return httpx.Response(200)

    # Raw ASCII Digest + Basic headers under utf-16 encoding across a same-origin
    # IPv6 netloc canonicalization redirect ([0:0::1] -> [::1]):
    # Digest must be stripped, Basic must remain, and raw ASCII Host must update.
    raw_headers = httpx.Headers(
        [
            (b"Host", b"[0:0::1]"),
            (b"Authorization", b'Digest username="alice", nonce="abc"'),
            (b"Authorization", b"Basic dXNlcjpwYXNz"),
        ],
        encoding="utf-16",
    )
    # Also include UTF-16-encoded Digest header to ensure both decoded and raw
    # Digest headers are stripped while non-Digest UTF-16 headers stay intact.
    raw_headers._list.append(
        (
            "Authorization".encode("utf-16"),
            "authorization".encode("utf-16"),
            'Digest username="bob"'.encode("utf-16"),
        )
    )
    # Include malformed bytes and even-length raw ASCII Digest under encoded
    # Authorization keys (utf-16 / utf-16-le / cp037) plus malformed non-Digest bytes.
    raw_headers._list.append(
        (
            "Authorization".encode("utf-16"),
            "authorization".encode("utf-16"),
            b"Digest ",
        )
    )
    raw_headers._list.append(
        (
            "Authorization".encode("utf-16"),
            "authorization".encode("utf-16"),
            b"Digest a",
        )
    )
    raw_headers._list.append(
        (
            "Authorization".encode("utf-16"),
            "authorization".encode("utf-16"),
            b"\xff",
        )
    )

    assert httpx._client._is_digest_authorization_bytes(b"Digest a", "utf-16-le")
    assert httpx._client._is_digest_authorization_bytes(b"Digest a", "cp037")
    assert not httpx._client._is_digest_authorization_bytes(b"\xff", "utf-16")

    start_url = httpx.URL("http://[0:0::1]/1")
    with httpx.Client(
        transport=httpx.MockTransport(_handler), follow_redirects=True
    ) as sc:
        req = httpx.Request("GET", start_url, headers=raw_headers)
        sc.send(req)
    assert len(seen) == 2
    hop2 = seen[1]
    assert (b"Authorization", b"Basic dXNlcjpwYXNz") in hop2
    assert not any(b"Digest" in v or "Digest".encode("utf-16") in v for _, v in hop2)
    assert (b"Host", b"[0:0::1]") not in hop2

    seen.clear()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_handler), follow_redirects=True
    ) as ac:
        req = httpx.Request("GET", start_url, headers=raw_headers)
        await ac.send(req)
    assert len(seen) == 2
    hop2_async = seen[1]
    assert (b"Authorization", b"Basic dXNlcjpwYXNz") in hop2_async
    assert not any(
        b"Digest" in v or "Digest".encode("utf-16") in v for _, v in hop2_async
    )
    assert (b"Host", b"[0:0::1]") not in hop2_async


def test_pr71c_proxy_rejects_auth_plus_raw_ascii_proxy_authorization_with_utf16() -> (
    None
):
    headers = httpx.Headers(
        [(b"Proxy-Authorization", b"Basic dXNlcjpwYXNz")],
        encoding="utf-16",
    )
    with pytest.raises(
        ValueError,
        match="Cannot specify both proxy 'auth' and a 'Proxy-Authorization' header.",
    ):
        httpx.Proxy("http://proxy.example:8080", auth=("u", "p"), headers=headers)


@pytest.mark.parametrize(
    ("raw_location", "expected_masked"),
    [
        (
            b"\x00//user:TOPSECRET@evil.com/path",
            "\x00//user:[secure]@evil.com/path",
        ),
        (
            b"\x7f//user:TOPSECRET@evil.com/path",
            "\x7f//user:[secure]@evil.com/path",
        ),
        (
            b"\x01 \x1f://user:TOPSECRET@evil.com:bad/path",
            "\x01 \x1f://user:[secure]@evil.com:bad/path",
        ),
    ],
)
@pytest.mark.anyio
async def test_pr71c_raise_for_status_masks_ctl_prefixed_protocol_relative_location(
    raw_location: bytes,
    expected_masked: str,
) -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers=[(b"Location", raw_location)])

    with httpx.Client(transport=httpx.MockTransport(_handler)) as sc:
        rs = sc.get("https://trusted.example/start")
        with pytest.raises(httpx.HTTPStatusError) as exc_s:
            rs.raise_for_status()
        assert expected_masked in str(exc_s.value)
        assert "TOPSECRET" not in str(exc_s.value)

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as ac:
        ra = await ac.get("https://trusted.example/start")
        with pytest.raises(httpx.HTTPStatusError) as exc_a:
            ra.raise_for_status()
        assert expected_masked in str(exc_a.value)
        assert "TOPSECRET" not in str(exc_a.value)

    # All-control-char location returns unchanged without error.
    assert httpx._models._mask_malformed_location_credentials("\x00\x7f") == "\x00\x7f"
