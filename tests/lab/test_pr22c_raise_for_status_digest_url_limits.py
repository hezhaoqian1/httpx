from __future__ import annotations

import hashlib
import typing

import pytest

import httpx
from httpx._urlparse import MAX_URL_LENGTH


def _parse_digest_header(auth_header: str) -> dict[str, str]:
    assert auth_header.startswith("Digest ")
    raw = auth_header[len("Digest ") :]
    params: dict[str, str] = {}
    i = 0
    n = len(raw)
    while i < n:
        while i < n and raw[i] in " ,":
            i += 1
        eq = raw.index("=", i)
        key = raw[i:eq].strip().lower()
        i = eq + 1
        if raw[i] == '"':
            end = raw.index('"', i + 1)
            val = raw[i + 1 : end]
            i = end + 1
        else:
            start = i
            while i < n and raw[i] != ",":
                i += 1
            val = raw[start:i].strip()
        params[key] = val
    return params


def _verify_digest(
    request: httpx.Request,
    *,
    username: str,
    password: str,
    realm: str,
    nonce: str,
) -> bool:
    auth_header = request.headers.get("Authorization")
    if auth_header is None or not auth_header.startswith("Digest "):
        return False
    params = _parse_digest_header(auth_header)

    def h(data: str) -> str:
        return hashlib.sha256(data.encode("utf-8")).hexdigest()

    ha1 = h(f"{username}:{realm}:{password}")
    ha2 = h(f"{request.method}:{request.url.raw_path.decode('ascii')}")
    expected = h(
        f"{ha1}:{nonce}:{params['nc']}:{params['cnonce']}:{params['qop']}:{ha2}"
    )
    return params.get("response") == expected


# ---------------------------------------------------------------------------
# 1. Deep Audit #6 (P1): Response.raise_for_status() Multi-Location Masking
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr22c_raise_for_status_masks_all_location_headers_sync_and_async() -> (
    None
):
    # Direct raise_for_status() with conflicting / malformed multi-Location headers
    direct_cases: list[tuple[list[tuple[str, str]], list[str], list[str]]] = [
        (
            [
                ("Location", "https://u1:S1_SECRET@a.example/x"),
                ("Location", "https://u2:S2_SECRET@b.example/y"),
            ],
            [
                "https://u1:[secure]@a.example/x, https://u2:[secure]@b.example/y",
            ],
            ["S1_SECRET", "S2_SECRET"],
        ),
        (
            [
                ("Location", "https://a.example/x"),
                ("Location", "https://u2:S2_SECRET@b.example/y"),
            ],
            [
                "https://a.example/x, https://u2:[secure]@b.example/y",
            ],
            ["S2_SECRET"],
        ),
        (
            [
                ("Location", "https://[bad"),
                ("Location", "https://u2:S2_SECRET@b.example/y"),
            ],
            [
                "https://[bad, https://u2:[secure]@b.example/y",
            ],
            ["S2_SECRET"],
        ),
        (
            [
                ("Location", "https://a.example/x"),
                ("Location", " https://u2:S2_SECRET@b.example/y"),
            ],
            [
                "https://a.example/x, https://u2:[secure]@b.example/y",
            ],
            ["S2_SECRET"],
        ),
        (
            [("Location", "https://other.org")],
            ["Redirect location: 'https://other.org'"],
            [],
        ),
    ]

    req = httpx.Request("GET", "https://caller:CALLER_SECRET@origin.example/start")
    for resp_headers, expected_substrings, forbidden_substrings in direct_cases:
        resp = httpx.Response(302, headers=resp_headers, request=req)
        with pytest.raises(httpx.HTTPStatusError) as exc_info:
            resp.raise_for_status()
        msg = str(exc_info.value)
        assert "CALLER_SECRET" not in msg
        assert "caller:[secure]@origin.example/start" in msg
        for expected in expected_substrings:
            assert expected in msg
        for forbidden in forbidden_substrings:
            assert forbidden not in msg

    # End-to-end Sync & Async parity with identical duplicate Location headers
    dup_headers = [
        ("Location", "https://u1:S1_SECRET@a.example/x"),
        ("Location", "https://u1:S1_SECRET@a.example/x"),
    ]

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers=dup_headers)

    with httpx.Client(
        transport=httpx.MockTransport(handler), follow_redirects=False
    ) as sc:
        sr = sc.get("https://caller:CALLER_SECRET@origin.example/start")
        with pytest.raises(httpx.HTTPStatusError) as sync_exc:
            sr.raise_for_status()

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), follow_redirects=False
    ) as ac:
        ar = await ac.get("https://caller:CALLER_SECRET@origin.example/start")
        with pytest.raises(httpx.HTTPStatusError) as async_exc:
            ar.raise_for_status()

    sync_msg = str(sync_exc.value)
    async_msg = str(async_exc.value)
    assert sync_msg == async_msg
    assert "CALLER_SECRET" not in sync_msg
    assert "S1_SECRET" not in sync_msg
    assert (
        "https://u1:[secure]@a.example/x, https://u1:[secure]@a.example/x" in sync_msg
    )


# ---------------------------------------------------------------------------
# 2. Deep Audit #8 (P2): DigestAuth Same-URL Redirect & 401 Cookie Revocation
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr22c_digest_auth_preserves_cookies_across_same_url_redirect() -> None:
    realm = "same-url-realm"
    nonce = "same-url-nonce-1"

    def make_handler(
        seen: list[tuple[str | None, bool]],
    ) -> typing.Callable[[httpx.Request], httpx.Response]:
        def handler(request: httpx.Request) -> httpx.Response:
            cookie_hdr = request.headers.get("Cookie")
            authed = _verify_digest(
                request,
                username="alice",
                password="secret",
                realm=realm,
                nonce=nonce,
            )
            seen.append((cookie_hdr, authed))
            if cookie_hdr is None:
                return httpx.Response(
                    302,
                    headers={
                        "Location": "/protected",
                        "Set-Cookie": "csrf=TOK; Path=/",
                    },
                )
            if not authed:
                return httpx.Response(
                    401,
                    headers={
                        "WWW-Authenticate": (
                            f'Digest realm="{realm}", nonce="{nonce}", '
                            'qop="auth", algorithm=SHA-256'
                        )
                    },
                )
            assert cookie_hdr == "csrf=TOK"
            return httpx.Response(200, text="same-url-redirect-ok")

        return handler

    sync_seen: list[tuple[str | None, bool]] = []
    with httpx.Client(
        transport=httpx.MockTransport(make_handler(sync_seen)),
        auth=httpx.DigestAuth("alice", "secret"),
        follow_redirects=True,
    ) as sc:
        sr = sc.get("https://auth.test/protected")

    async_seen: list[tuple[str | None, bool]] = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(make_handler(async_seen)),
        auth=httpx.DigestAuth("alice", "secret"),
        follow_redirects=True,
    ) as ac:
        ar = await ac.get("https://auth.test/protected")

    assert sr.status_code == ar.status_code == 200
    assert sr.text == ar.text == "same-url-redirect-ok"
    assert (
        sync_seen
        == async_seen
        == [
            (None, False),
            ("csrf=TOK", False),
            ("csrf=TOK", True),
        ]
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "url,initial_cookie,challenge_set_cookies,expected_retry_cookie",
    [
        # Max-Age=0 drops revoked cookie, keeps others (tolerates empty ';' segments)
        (
            "https://auth.test/app/page",
            "sess=OLD; ; keep=1;",
            [("Set-Cookie", "sess=x; Path=/; Max-Age=0")],
            "keep=1",
        ),
        # Max-Age=-1 drops revoked cookie
        (
            "https://auth.test/app/page",
            "sess=OLD; keep=1",
            [("Set-Cookie", "sess=x; Path=/; Max-Age=-1")],
            "keep=1",
        ),
        # Past Expires date drops revoked cookie
        (
            "https://auth.test/app/page",
            "sess=OLD; keep=1",
            [
                (
                    "Set-Cookie",
                    "sess=x; Path=/; Expires=Thu, 01 Jan 1970 00:00:00 GMT",
                )
            ],
            "keep=1",
        ),
        # Revoking the ONLY cookie removes the Cookie header entirely
        (
            "https://auth.test/app/page",
            "sess=OLD",
            [("Set-Cookie", "sess=x; Path=/; Max-Age=0")],
            None,
        ),
        # Implicit default path (/app) matches /app/page
        (
            "https://auth.test/app/page",
            "sess=OLD; keep=1",
            [("Set-Cookie", "sess=x; Max-Age=0")],
            "keep=1",
        ),
        # Exact path match (/api == /api)
        (
            "https://auth.test/api",
            "sess=OLD; keep=1",
            [("Set-Cookie", "sess=x; Path=/api; Max-Age=0")],
            "keep=1",
        ),
        # Revoke one cookie AND set a fresh cookie in the same 401
        (
            "https://auth.test/app/page",
            "sess=OLD; keep=1",
            [
                ("Set-Cookie", "sess=x; Path=/; Max-Age=0"),
                ("Set-Cookie", "fresh=NEW; Path=/"),
            ],
            "keep=1; fresh=NEW",
        ),
        # Set then revoke in the same 401 removes both old and temporary values
        (
            "https://auth.test/app/page",
            "sess=OLD; keep=1",
            [
                ("Set-Cookie", "sess=TMP; Path=/"),
                ("Set-Cookie", "sess=x; Path=/; Max-Age=0"),
            ],
            "keep=1",
        ),
        # Revoke then re-set in the same 401 sends the new value
        (
            "https://auth.test/app/page",
            "sess=OLD; keep=1",
            [
                ("Set-Cookie", "sess=x; Path=/; Max-Age=0"),
                ("Set-Cookie", "sess=NEW; Path=/"),
            ],
            "keep=1; sess=NEW",
        ),
        # Domain-matching revocation on subdomain
        (
            "https://sub.auth.test/app",
            "sess=OLD; keep=1",
            [("Set-Cookie", "sess=x; Domain=auth.test; Path=/; Max-Age=0")],
            "keep=1",
        ),
        # Non-matching Domain revocation MUST NOT delete cookie
        (
            "https://auth.test/app",
            "sess=OLD; keep=1",
            [("Set-Cookie", "sess=x; Domain=evil.test; Path=/; Max-Age=0")],
            "sess=OLD; keep=1",
        ),
        # Non-matching Path revocation MUST NOT delete cookie
        (
            "https://auth.test/app2",
            "sess=OLD; keep=1",
            [("Set-Cookie", "sess=x; Path=/app; Max-Age=0")],
            "sess=OLD; keep=1",
        ),
        # Unrelated Path revocation MUST NOT delete cookie
        (
            "https://auth.test/app/page",
            "sess=OLD; keep=1",
            [("Set-Cookie", "sess=x; Path=/other; Max-Age=0")],
            "sess=OLD; keep=1",
        ),
        # Exact IP literal Domain revocation works on IP host
        (
            "http://127.0.0.1/api",
            "sess=OLD; keep=1",
            [("Set-Cookie", "sess=x; Domain=127.0.0.1; Path=/; Max-Age=0")],
            "keep=1",
        ),
        # Spoofed IP suffix Domain revocation MUST NOT delete cookie on IP host
        (
            "http://127.0.0.1/api",
            "sess=OLD; keep=1",
            [("Set-Cookie", "sess=x; Domain=0.0.1; Path=/; Max-Age=0")],
            "sess=OLD; keep=1",
        ),
        # No initial Cookie header + 401 Max-Age=0 leaves retry without Cookie header
        (
            "https://auth.test/api",
            None,
            [("Set-Cookie", "sess=x; Path=/; Max-Age=0")],
            None,
        ),
    ],
    ids=[
        "max-age-0",
        "max-age-neg-1",
        "past-expires",
        "revoke-only-cookie",
        "implicit-default-path",
        "exact-path-match",
        "revoke-and-set-fresh",
        "set-then-revoke",
        "revoke-then-reset",
        "domain-match-subdomain",
        "domain-mismatch-ignored",
        "path-prefix-boundary-ignored",
        "path-mismatch-ignored",
        "ip-exact-domain-revokes",
        "ip-suffix-spoof-ignored",
        "no-initial-cookie-revocation",
    ],
)
async def test_pr22c_digest_auth_cookie_revocation_on_401(
    url: str,
    initial_cookie: str | None,
    challenge_set_cookies: list[tuple[str, str]],
    expected_retry_cookie: str | None,
) -> None:
    realm = "revoke-realm"
    nonce = "revoke-nonce-1"

    def make_handler(
        seen_cookies: list[str | None],
    ) -> typing.Callable[[httpx.Request], httpx.Response]:
        def handler(request: httpx.Request) -> httpx.Response:
            seen_cookies.append(request.headers.get("Cookie"))
            if _verify_digest(
                request,
                username="alice",
                password="secret",
                realm=realm,
                nonce=nonce,
            ):
                return httpx.Response(200, text="ok")
            return httpx.Response(
                401,
                headers=[
                    (
                        "WWW-Authenticate",
                        f'Digest realm="{realm}", nonce="{nonce}", '
                        'qop="auth", algorithm=SHA-256',
                    ),
                    *challenge_set_cookies,
                ],
            )

        return handler

    req_headers = {"Cookie": initial_cookie} if initial_cookie is not None else {}

    sync_seen: list[str | None] = []
    with httpx.Client(
        transport=httpx.MockTransport(make_handler(sync_seen)),
        auth=httpx.DigestAuth("alice", "secret"),
    ) as sc:
        sr = sc.get(url, headers=req_headers)

    async_seen: list[str | None] = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(make_handler(async_seen)),
        auth=httpx.DigestAuth("alice", "secret"),
    ) as ac:
        ar = await ac.get(url, headers=req_headers)

    assert sr.status_code == ar.status_code == 200
    assert sync_seen == async_seen == [initial_cookie, expected_retry_cookie]


@pytest.mark.anyio
async def test_pr22c_digest_auth_same_url_redirect_combined_with_401_revocation() -> (
    None
):
    """Same-URL redirect adds csrf=TOK; 401 revokes stale sess=OLD."""
    realm = "combo-realm"
    nonce = "combo-nonce-1"

    def make_handler(
        seen: list[str | None],
    ) -> typing.Callable[[httpx.Request], httpx.Response]:
        step = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal step
            step += 1
            seen.append(request.headers.get("Cookie"))
            if step == 1:
                return httpx.Response(
                    302,
                    headers={
                        "Location": "/protected",
                        "Set-Cookie": "csrf=TOK; Path=/",
                    },
                )
            if not _verify_digest(
                request,
                username="alice",
                password="secret",
                realm=realm,
                nonce=nonce,
            ):
                return httpx.Response(
                    401,
                    headers=[
                        (
                            "WWW-Authenticate",
                            f'Digest realm="{realm}", nonce="{nonce}", '
                            'qop="auth", algorithm=SHA-256',
                        ),
                        ("Set-Cookie", "sess=dead; Path=/; Max-Age=0"),
                    ],
                )
            return httpx.Response(200, text="combo-ok")

        return handler

    sync_seen: list[str | None] = []
    with httpx.Client(
        transport=httpx.MockTransport(make_handler(sync_seen)),
        auth=httpx.DigestAuth("alice", "secret"),
        follow_redirects=True,
    ) as sc:
        sc.cookies.set("sess", "OLD", domain="auth.test")
        sr = sc.get("https://auth.test/protected")

    async_seen: list[str | None] = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(make_handler(async_seen)),
        auth=httpx.DigestAuth("alice", "secret"),
        follow_redirects=True,
    ) as ac:
        ac.cookies.set("sess", "OLD", domain="auth.test")
        ar = await ac.get("https://auth.test/protected")

    assert sr.status_code == ar.status_code == 200
    assert sr.text == ar.text == "combo-ok"
    assert sync_seen[-1] == async_seen[-1] == "csrf=TOK"

    # Direct auth_flow with response._request is None falls back to original request
    auth = httpx.DigestAuth("alice", "secret")
    req = httpx.Request("GET", "https://auth.test/direct")
    flow = auth.auth_flow(req)
    first_req = next(flow)
    assert first_req is req
    challenge_resp = httpx.Response(
        401,
        headers={
            "WWW-Authenticate": (
                f'Digest realm="{realm}", nonce="{nonce}", '
                'qop="auth", algorithm=SHA-256'
            )
        },
    )
    retry_req = flow.send(challenge_resp)
    assert retry_req is req
    assert _verify_digest(
        retry_req, username="alice", password="secret", realm=realm, nonce=nonce
    )


# ---------------------------------------------------------------------------
# 3. Deep Audit #10 (P2): MAX_URL_LENGTH & BaseClient._merge_url() Guards
# ---------------------------------------------------------------------------


def test_pr22c_max_url_length_enforced_across_urlparse_and_copy_with() -> None:
    # Percent-encoding expansion exceeding MAX_URL_LENGTH
    with pytest.raises(httpx.InvalidURL, match="URL too long"):
        httpx.URL("https://example.com/" + " " * 30_000)

    # copy_with(query=...) fast path exceeding MAX_URL_LENGTH
    long_base = httpx.URL("https://example.com/" + "a" * 50_000)
    with pytest.raises(httpx.InvalidURL, match="URL too long"):
        long_base.copy_with(query=b"b" * 50_000)

    # copy_with(fragment=...) fast path exceeding MAX_URL_LENGTH
    with pytest.raises(httpx.InvalidURL, match="URL too long"):
        long_base.copy_with(fragment="f" * 50_000)

    # copy_with(raw_path=...) fast path exceeding MAX_URL_LENGTH
    frag_base = httpx.URL("https://example.com/x", fragment="f" * 50_000)
    with pytest.raises(httpx.InvalidURL, match="URL too long"):
        frag_base.copy_with(raw_path=b"/" + b"b" * 50_000)

    # urlparse component combination exceeding MAX_URL_LENGTH
    with pytest.raises(httpx.InvalidURL, match="URL too long"):
        httpx.URL(
            scheme="https",
            host="example.com",
            path="/" + "a" * 40_000,
            query=b"b" * 40_000,
        )

    # Explicit port + long components exceeding MAX_URL_LENGTH
    port_base = httpx.URL("https://example.com:8443/" + "a" * 40_000)
    with pytest.raises(httpx.InvalidURL, match="URL too long"):
        port_base.copy_with(query=b"b" * 40_000)

    # Exact MAX_URL_LENGTH boundary succeeds and round-trips cleanly
    prefix = "https://example.com/"
    exact_url = httpx.URL(prefix + "a" * (MAX_URL_LENGTH - len(prefix)))
    assert len(str(exact_url)) == MAX_URL_LENGTH
    assert httpx.URL(str(exact_url)) == exact_url

    # Exact MAX_URL_LENGTH + 1 via copy_with fails
    almost = httpx.URL(prefix + "a" * (MAX_URL_LENGTH - len(prefix) - 1))
    exact_via_query = almost.copy_with(query=b"")
    assert len(str(exact_via_query)) == MAX_URL_LENGTH
    with pytest.raises(httpx.InvalidURL, match="URL too long"):
        almost.copy_with(query=b"x")

    # BaseClient._merge_url combined path+query exceeding MAX_URL_LENGTH rejected
    client = httpx.Client(
        base_url="https://example.com/" + "a" * 40_000, trust_env=False
    )
    with pytest.raises(httpx.InvalidURL, match="URL too long"):
        client.build_request("GET", "/x?" + "b" * 40_000)


@pytest.mark.anyio
async def test_pr22c_merge_url_preserves_hostless_schemed_and_authority_urls() -> None:
    hostless_urls: list[httpx.URL | str] = [
        "http:/evil",
        "http:///evil",
        "mailto:a@b.com",
        "https://:8443/p",
        "http://",
        httpx.URL(scheme="http", path="//evil.com/x"),
        "//user@:80/p",
        "//:8080/p",
        "//user@/p",
    ]

    for client_cls in (httpx.Client, httpx.AsyncClient):
        client = client_cls(
            base_url="https://api.example.com/v1",
            trust_env=False,
        )
        for raw_target in hostless_urls:
            expected = (
                raw_target
                if isinstance(raw_target, httpx.URL)
                else httpx.URL(raw_target)
            )
            req = client.build_request("GET", raw_target)
            assert req.url == expected
            assert req.url.host == ""

        # Genuine relative URLs & scheme-relative host URLs still merge cleanly
        assert (
            str(client.build_request("GET", "/users").url)
            == "https://api.example.com/v1/users"
        )
        assert (
            str(client.build_request("GET", "users").url)
            == "https://api.example.com/v1/users"
        )
        assert (
            str(client.build_request("GET", "?q=1").url)
            == "https://api.example.com/v1/?q=1"
        )
        assert (
            str(client.build_request("GET", "#frag").url)
            == "https://api.example.com/v1/#frag"
        )
        assert (
            str(client.build_request("GET", "//other.example/x").url)
            == "https://other.example/x"
        )

    # Sending hostless schemed / schemeless-authority URLs MUST NOT hit base_url
    with httpx.Client(base_url="https://api.example.com/v1", trust_env=False) as sc:
        for bad_url in (
            "http:/evil",
            "mailto:a@b.com",
            "https://:8443/p",
            "//user@:80/p",
        ):
            with pytest.raises((httpx.UnsupportedProtocol, httpx.LocalProtocolError)):
                sc.get(bad_url)

    async with httpx.AsyncClient(
        base_url="https://api.example.com/v1", trust_env=False
    ) as ac:
        for bad_url in (
            "http:/evil",
            "mailto:a@b.com",
            "https://:8443/p",
            "//user@:80/p",
        ):
            with pytest.raises((httpx.UnsupportedProtocol, httpx.LocalProtocolError)):
                await ac.get(bad_url)


@pytest.mark.anyio
async def test_pr22c_digest_auth_non_ascii_set_cookie_and_prefix_revocation() -> None:
    # 1. Non-ASCII UTF-8 & ISO-8859-1 Set-Cookie (set & revoke) in 401 DigestAuth
    for raw_set_cookie, initial_cookie, expected_cookie in (
        (b"note=caf\xc3\xa9; Path=/", "keep=1", "keep=1; note=café"),
        (b"note=caf\xe9; Path=/", "keep=1", "keep=1; note=café"),
        (b"note=caf\xc3\xa9; Path=/; Max-Age=0", "note=old; keep=1", "keep=1"),
    ):
        seen_sync: list[str | None] = []

        def _sync_handler(
            req: httpx.Request,
            _raw_sc: bytes = raw_set_cookie,
            _seen: list[str | None] = seen_sync,
        ) -> httpx.Response:
            _seen.append(req.headers.get("cookie"))
            if len(_seen) == 1:
                return httpx.Response(
                    401,
                    headers=[
                        (
                            b"www-authenticate",
                            b'Digest realm="r", nonce="n1", qop="auth"',
                        ),
                        (b"set-cookie", _raw_sc),
                    ],
                )
            return httpx.Response(200, text="ok")

        with httpx.Client(
            transport=httpx.MockTransport(_sync_handler),
            auth=httpx.DigestAuth("u", "p"),
            trust_env=False,
        ) as sc:
            r = sc.get("https://auth.test/app", headers={"Cookie": initial_cookie})
            assert r.status_code == 200
        assert seen_sync == [initial_cookie, expected_cookie]

        seen_async: list[str | None] = []

        def _async_handler(
            req: httpx.Request,
            _raw_sc: bytes = raw_set_cookie,
            _seen: list[str | None] = seen_async,
        ) -> httpx.Response:
            _seen.append(req.headers.get("cookie"))
            if len(_seen) == 1:
                return httpx.Response(
                    401,
                    headers=[
                        (
                            b"www-authenticate",
                            b'Digest realm="r", nonce="n1", qop="auth"',
                        ),
                        (b"set-cookie", _raw_sc),
                    ],
                )
            return httpx.Response(200, text="ok")

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_async_handler),
            auth=httpx.DigestAuth("u", "p"),
            trust_env=False,
        ) as ac:
            ar = await ac.get(
                "https://auth.test/app", headers={"Cookie": initial_cookie}
            )
            assert ar.status_code == 200
        assert seen_async == [initial_cookie, expected_cookie]

    # 2. RFC 6265bis __Secure- / __Host- Max-Age=0 revocation invariants
    prefix_cases = [
        # Invalid Domain= on __Host- MUST NOT revoke
        (
            "https://auth.test/app",
            "__Host-tok=HOST; keep=1",
            "__Host-tok=x; Domain=auth.test; Path=/; Secure; Max-Age=0",
            "__Host-tok=HOST; keep=1",
        ),
        # Invalid non-root Path= on __Host- MUST NOT revoke
        (
            "https://auth.test/app",
            "__Host-tok=HOST; keep=1",
            "__Host-tok=x; Path=/app; Secure; Max-Age=0",
            "__Host-tok=HOST; keep=1",
        ),
        # Valid host-only Path=/ on HTTPS DOES revoke __Host-
        (
            "https://auth.test/app",
            "__Host-tok=HOST; keep=1",
            "__Host-tok=x; Path=/; Secure; Max-Age=0",
            "keep=1",
        ),
        # Valid HTTPS DOES revoke __Secure-
        (
            "https://auth.test/app",
            "__Secure-tok=SEC; keep=1",
            "__Secure-tok=x; Path=/; Secure; Max-Age=0",
            "keep=1",
        ),
        # Plaintext HTTP MUST NOT revoke __Secure- or __Host-
        (
            "http://auth.test/app",
            "__Secure-tok=SEC; keep=1",
            "__Secure-tok=x; Path=/; Max-Age=0",
            "__Secure-tok=SEC; keep=1",
        ),
        (
            "http://auth.test/app",
            "__Host-tok=HOST; keep=1",
            "__Host-tok=x; Path=/; Max-Age=0",
            "__Host-tok=HOST; keep=1",
        ),
    ]
    for url, init_c, sc_val, expected_c in prefix_cases:
        seen_p: list[str | None] = []

        def _p_handler(
            req: httpx.Request,
            _sc: str = sc_val,
            _seen: list[str | None] = seen_p,
        ) -> httpx.Response:
            _seen.append(req.headers.get("cookie"))
            if len(_seen) == 1:
                return httpx.Response(
                    401,
                    headers=[
                        (
                            "WWW-Authenticate",
                            'Digest realm="r", nonce="n1", qop="auth"',
                        ),
                        ("Set-Cookie", _sc),
                    ],
                )
            return httpx.Response(200, text="ok")

        with httpx.Client(
            transport=httpx.MockTransport(_p_handler),
            auth=httpx.DigestAuth("u", "p"),
            trust_env=False,
        ) as sc:
            assert sc.get(url, headers={"Cookie": init_c}).status_code == 200
        assert seen_p == [init_c, expected_c]

    # 3. Direct DigestAuth.auth_flow with Response lacking ._request (no RuntimeError)
    auth = httpx.DigestAuth("u", "p")
    direct_req = httpx.Request(
        "GET", "https://auth.test/app", headers={"Cookie": "sess=OLD; keep=1"}
    )
    flow = auth.auth_flow(direct_req)
    first = next(flow)
    assert first is direct_req
    unattached_401 = httpx.Response(
        401,
        headers=[
            ("WWW-Authenticate", 'Digest realm="r", nonce="n1", qop="auth"'),
            ("Set-Cookie", "sess=x; Path=/; Max-Age=0"),
        ],
    )
    retry_req = flow.send(unattached_401)
    assert retry_req.headers.get("cookie") == "keep=1"
    flow.close()
