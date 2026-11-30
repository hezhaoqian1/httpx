from __future__ import annotations

import typing

import pytest

import httpx


def _make_digest_redirect_handler() -> typing.Tuple[
    list[tuple[str, str, str | None]], typing.Callable[[httpx.Request], httpx.Response]
]:
    seen: list[tuple[str, str, str | None]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("authorization")
        seen.append((request.method, request.url.path, auth))

        if request.url.path == "/a":
            if not auth:
                return httpx.Response(
                    401,
                    headers={
                        "WWW-Authenticate": 'Digest realm="r", nonce="n1", qop="auth"'
                    },
                )
            assert 'uri="/a"' in auth
            return httpx.Response(302, headers={"Location": "/b"})

        if request.url.path == "/b":
            assert auth is None
            return httpx.Response(
                401,
                headers={
                    "WWW-Authenticate": 'Digest realm="r", nonce="n2", qop="auth"'
                },
            )

        if request.url.path == "/login":
            if not auth:
                return httpx.Response(
                    401,
                    headers={
                        "WWW-Authenticate": 'Digest realm="r", nonce="n3", qop="auth"'
                    },
                )
            return httpx.Response(303, headers={"Location": "/dashboard"})

        if request.url.path == "/dashboard":
            assert auth is None
            return httpx.Response(200, text="welcome")

        if request.url.path == "/old":
            return httpx.Response(302, headers={"Location": "/new"})

        assert request.url.path == "/new"
        assert auth is None or 'uri="/old"' not in auth
        if not auth:
            return httpx.Response(
                401,
                headers={
                    "WWW-Authenticate": 'Digest realm="r", nonce="n4", qop="auth"'
                },
            )
        assert 'uri="/new"' in auth
        return httpx.Response(200, text="ok-new")

    return seen, _handler


def test_pr43d_sync_redirects_strip_stale_digest_auth_and_preserve_other_schemes() -> (
    None
):
    seen, handler = _make_digest_redirect_handler()
    auth = httpx.DigestAuth("alice", "secret")
    with httpx.Client(
        transport=httpx.MockTransport(handler),
        auth=auth,
        follow_redirects=True,
        trust_env=False,
    ) as client:
        # 1. GET /a -> 401 -> 302 /b -> no stale Digest sent to /b (clean 401, not 400)
        resp1 = client.get("https://example.com/a")
        assert resp1.status_code == 401

        # 2. POST /login -> 401 -> 303 /dashboard -> no stale Digest sent -> 200
        resp2 = client.post(
            "https://example.com/login",
            content=b"x=1",
            auth=httpx.DigestAuth("alice", "secret"),
        )
        assert resp2.status_code == 200
        assert resp2.text == "welcome"

        # 3. Cached DigestAuth: GET /old -> 302 /new -> stripped, re-signed /new -> 200
        resp3 = client.get("https://example.com/old")
        assert resp3.status_code == 200
        assert resp3.text == "ok-new"

    assert any(path == "/b" and hdr is None for _, path, hdr in seen)
    assert any(path == "/dashboard" and hdr is None for _, path, hdr in seen)
    assert any(path == "/new" and hdr is None for _, path, hdr in seen)


@pytest.mark.anyio
async def test_pr43d_async_redirects_strip_stale_digest_auth() -> None:
    seen, handler = _make_digest_redirect_handler()
    auth = httpx.DigestAuth("alice", "secret")
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        auth=auth,
        follow_redirects=True,
        trust_env=False,
    ) as client:
        resp1 = await client.get("https://example.com/a")
        assert resp1.status_code == 401

        resp2 = await client.post(
            "https://example.com/login",
            content=b"x=1",
            auth=httpx.DigestAuth("alice", "secret"),
        )
        assert resp2.status_code == 200
        assert resp2.text == "welcome"

        resp3 = await client.get("https://example.com/old")
        assert resp3.status_code == 200
        assert resp3.text == "ok-new"

    assert any(path == "/b" and hdr is None for _, path, hdr in seen)
    assert any(path == "/dashboard" and hdr is None for _, path, hdr in seen)


def test_pr43d_redirect_headers_digest_scheme_edge_cases() -> None:
    client = httpx.Client(trust_env=False)
    try:
        # 1. HTTP->HTTPS upgrade strips Digest variants, keeps Basic/Bearer/DigestCustom
        for digest_val in (
            'Digest username="u", uri="/a"',
            "  DIGEST\tusername=u",
            "digest",
        ):
            req = httpx.Request(
                "GET",
                "http://example.com/a",
                headers=[
                    ("Authorization", digest_val),
                    ("Authorization", "Bearer keep-me"),
                    ("Authorization", "DigestCustom stay"),
                ],
            )
            hdrs = client._redirect_headers(
                req, httpx.URL("https://example.com/a"), "GET"
            )
            assert hdrs.get_list("Authorization") == [
                "Bearer keep-me",
                "DigestCustom stay",
            ]

        # 2. Pure Basic / Bearer on same-origin redirect stays untouched
        req_basic = httpx.Request(
            "GET",
            "https://example.com/a",
            headers={"Authorization": "Basic dXNlcjpwYXNz"},
        )
        hdrs_basic = client._redirect_headers(
            req_basic, httpx.URL("https://example.com/b"), "GET"
        )
        assert hdrs_basic.get_list("Authorization") == ["Basic dXNlcjpwYXNz"]

        # 3. Single Digest-only header is removed completely
        req_only_digest = httpx.Request(
            "GET",
            "https://example.com/a",
            headers={"Authorization": 'Digest username="u", uri="/a"'},
        )
        hdrs_only = client._redirect_headers(
            req_only_digest, httpx.URL("https://example.com/b"), "GET"
        )
        assert "authorization" not in hdrs_only

        # 4. Non-ASCII implicit ISO-8859-1 / UTF-8 and explicit utf-16 / utf-8-sig
        # keep non-Digest Authorization headers without encoding errors or transcoding
        for raw_token in (b"Bearer caf\xe9", b"Bearer caf\xc3\xa9"):
            req_raw = httpx.Request(
                "GET",
                "https://example.com/a",
                headers=httpx.Headers(
                    [
                        (b"Authorization", b'Digest username="u", uri="/a"'),
                        (b"Authorization", raw_token),
                    ]
                ),
            )
            hdrs_raw = client._redirect_headers(
                req_raw, httpx.URL("https://example.com/b"), "GET"
            )
            assert [v for k, v in hdrs_raw.raw if k.lower() == b"authorization"] == [
                raw_token
            ]

        for enc in ("utf-16", "utf-8-sig"):
            req_enc = httpx.Request(
                "GET",
                "https://example.com/a",
                headers=httpx.Headers(
                    [
                        ("Authorization", 'Digest username="u", uri="/a"'),
                        ("Authorization", "Bearer café"),
                    ],
                    encoding=enc,
                ),
            )
            hdrs_enc = client._redirect_headers(
                req_enc, httpx.URL("https://example.com/b"), "GET"
            )
            assert hdrs_enc.encoding == enc
            assert hdrs_enc.get_list("Authorization") == ["Bearer café"]
    finally:
        client.close()


def _make_cross_host_digest_handler() -> typing.Tuple[
    list[tuple[str, str, str | None]], typing.Callable[[httpx.Request], httpx.Response]
]:
    seen: list[tuple[str, str, str | None]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("authorization")
        seen.append((request.url.host, request.url.path, auth))
        if request.url.host == "trusted.example":
            if not auth:
                return httpx.Response(
                    401,
                    headers={
                        "WWW-Authenticate": 'Digest realm="r", nonce="n1", qop="auth"'
                    },
                )
            return httpx.Response(
                302, headers={"Location": "https://evil.example/steal"}
            )
        assert request.url.host == "evil.example"
        assert auth is None
        return httpx.Response(
            401,
            headers={"WWW-Authenticate": 'Digest realm="evil", nonce="n2", qop="auth"'},
        )

    return seen, _handler


def test_pr43d_sync_cross_host_redirect_never_leaks_digest_credentials() -> None:
    seen, handler = _make_cross_host_digest_handler()
    with httpx.Client(
        transport=httpx.MockTransport(handler),
        auth=httpx.DigestAuth("alice", "secret"),
        follow_redirects=True,
        trust_env=False,
    ) as client:
        resp = client.get("https://trusted.example/start")
    assert resp.status_code == 401
    assert [(host, path, auth is not None) for host, path, auth in seen] == [
        ("trusted.example", "/start", False),
        ("trusted.example", "/start", True),
        ("evil.example", "/steal", False),
    ]


@pytest.mark.anyio
async def test_pr43d_async_cross_host_redirect_never_leaks_digest_credentials() -> None:
    seen, handler = _make_cross_host_digest_handler()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        auth=httpx.DigestAuth("alice", "secret"),
        follow_redirects=True,
        trust_env=False,
    ) as client:
        resp = await client.get("https://trusted.example/start")
    assert resp.status_code == 401
    assert [(host, path, auth is not None) for host, path, auth in seen] == [
        ("trusted.example", "/start", False),
        ("trusted.example", "/start", True),
        ("evil.example", "/steal", False),
    ]
