from __future__ import annotations

import hashlib
import http.cookiejar
import pickle
import re
import typing

import pytest

import httpx


def _parse_digest_params(auth_header: str) -> dict[str, str]:
    assert auth_header.startswith("Digest ")
    params: dict[str, str] = {}
    for match in re.finditer(
        r'([a-zA-Z0-9_-]+)=(?:"([^"]*)"|([^\s,]+))', auth_header[7:]
    ):
        params[match.group(1)] = (
            match.group(2) if match.group(2) is not None else match.group(3)
        )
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
    if not auth_header or not auth_header.startswith("Digest "):
        return False
    params = _parse_digest_params(auth_header)
    ha1 = hashlib.sha256(f"{username}:{realm}:{password}".encode()).hexdigest()
    ha2 = hashlib.sha256(
        f"{request.method}:{request.url.raw_path.decode('ascii')}".encode()
    ).hexdigest()
    expected = hashlib.sha256(
        f"{ha1}:{nonce}:{params['nc']}:{params['cnonce']}:{params['qop']}:{ha2}".encode()
    ).hexdigest()
    return params.get("response") == expected


def _cookie_pairs(cookie_header: str | None) -> list[tuple[str, str]]:
    if not cookie_header:
        return []
    pairs: list[tuple[str, str]] = []
    for part in cookie_header.split(";"):
        name, _, val = part.strip().partition("=")
        pairs.append((name.strip(), val.strip()))
    return pairs


def _make_digest_handler(
    *,
    realm: str,
    nonce: str,
    challenge_set_cookies: list[tuple[str, str]],
    seen_headers: list[str | None],
) -> typing.Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(request.headers.get("Cookie"))
        if _verify_digest(
            request,
            username="alice",
            password="secret",
            realm=realm,
            nonce=nonce,
        ):
            return httpx.Response(200, text="ok")
        challenge = (
            f'Digest realm="{realm}", nonce="{nonce}", qop="auth", algorithm=SHA-256'
        )
        headers: list[tuple[str, str]] = [
            ("WWW-Authenticate", challenge),
            *challenge_set_cookies,
        ]
        return httpx.Response(401, headers=headers)

    return handler


@pytest.mark.anyio
@pytest.mark.parametrize(
    "setup_cookies,url,challenge_set_cookies,expected_retry_pairs",
    [
        # 1. Both Path=/ and Path=/app exist; revoking Path=/app preserves Path=/
        (
            [
                ("sid", "root_login", "app.test", "/"),
                ("sid", "sub_old", "app.test", "/app"),
            ],
            "https://app.test/app/protected",
            [("Set-Cookie", "sid=; Path=/app; Max-Age=0")],
            [("sid", "root_login")],
        ),
        # 2. Only Path=/ exists; revoking non-existent Path=/app preserves Path=/
        (
            [("sid", "root_login", "app.test", "/")],
            "https://app.test/app/protected",
            [("Set-Cookie", "sid=; Path=/app; Max-Age=0")],
            [("sid", "root_login")],
        ),
        # 3. Only Path=/ exists; setting Path=/app sends both cookies on retry
        (
            [("sid", "root_login", "app.test", "/")],
            "https://app.test/app/protected",
            [("Set-Cookie", "sid=sub_new; Path=/app")],
            [("sid", "root_login"), ("sid", "sub_new")],
        ),
        # 4. Both Path=/ and Path=/app exist; updating Path=/app preserves Path=/
        (
            [
                ("sid", "root_login", "app.test", "/"),
                ("sid", "sub_old", "app.test", "/app"),
            ],
            "https://app.test/app/protected",
            [("Set-Cookie", "sid=sub_new; Path=/app")],
            [("sid", "root_login"), ("sid", "sub_new")],
        ),
        # 5. Both Path=/ and Path=/app exist; revoking Path=/ preserves Path=/app
        (
            [
                ("sid", "root_login", "app.test", "/"),
                ("sid", "sub_old", "app.test", "/app"),
            ],
            "https://app.test/app/protected",
            [("Set-Cookie", "sid=; Path=/; Max-Age=0")],
            [("sid", "sub_old")],
        ),
        # 6. Both Path=/ and Path=/app exist; revoke /app + set csrf at Path=/
        (
            [
                ("sid", "root_login", "app.test", "/"),
                ("sid", "sub_old", "app.test", "/app"),
            ],
            "https://app.test/app/protected",
            [
                ("Set-Cookie", "sid=; Path=/app; Max-Age=0"),
                ("Set-Cookie", "csrf=tok; Path=/"),
            ],
            [("sid", "root_login"), ("csrf", "tok")],
        ),
        # 7. Both Path=/ and Path=/app exist; revoking both removes Cookie header
        (
            [
                ("sid", "root_login", "app.test", "/"),
                ("sid", "sub_old", "app.test", "/app"),
            ],
            "https://app.test/app/protected",
            [
                ("Set-Cookie", "sid=; Path=/; Max-Age=0"),
                ("Set-Cookie", "sid=; Path=/app; Max-Age=0"),
            ],
            [],
        ),
        # 8. Parent Domain=.app.test vs host-only sub.app.test revocation
        (
            [
                ("sid", "parent_login", ".app.test", "/"),
                ("sid", "sub_session", "sub.app.test", "/"),
            ],
            "https://sub.app.test/panel",
            [("Set-Cookie", "sid=; Path=/; Max-Age=0")],
            [("sid", "parent_login")],
        ),
        # 9. Parent Domain=.app.test + host-only sub.app.test update -> both sent
        (
            [
                ("sid", "parent_login", ".app.test", "/"),
                ("sid", "sub_old", "sub.app.test", "/"),
            ],
            "https://sub.app.test/panel",
            [("Set-Cookie", "sid=sub_new; Path=/")],
            [("sid", "parent_login"), ("sid", "sub_new")],
        ),
        # 10. Domainless client cookies at / and /app: revoking /app preserves /
        (
            [("sid", "root_login", "", "/"), ("sid", "sub_old", "", "/app")],
            "https://app.test/app/protected",
            [("Set-Cookie", "sid=; Path=/app; Max-Age=0")],
            [("sid", "root_login")],
        ),
        # 11. IPv6 host with Path=/ and Path=/app: revoking /app preserves /
        (
            [("sid", "root_v6", "[::1]", "/"), ("sid", "sub_v6", "[::1]", "/app")],
            "http://[::1]/app/protected",
            [("Set-Cookie", "sid=; Path=/app; Max-Age=0")],
            [("sid", "root_v6")],
        ),
        # 12. Single-label localhost at / and /app: revoking /app preserves /
        (
            [
                ("sid", "root_loc", "localhost", "/"),
                ("sid", "sub_loc", "localhost", "/app"),
            ],
            "http://localhost/app/protected",
            [("Set-Cookie", "sid=; Path=/app; Max-Age=0")],
            [("sid", "root_loc")],
        ),
    ],
)
async def test_pr46b_digest_auth_preserves_same_name_cookies_across_paths(
    setup_cookies: list[tuple[str, str, str, str]],
    url: str,
    challenge_set_cookies: list[tuple[str, str]],
    expected_retry_pairs: list[tuple[str, str]],
) -> None:
    realm = "multipath-realm"
    nonce = "multipath-nonce-1"

    # Sync Client
    sync_seen: list[str | None] = []
    with httpx.Client(
        transport=httpx.MockTransport(
            _make_digest_handler(
                realm=realm,
                nonce=nonce,
                challenge_set_cookies=challenge_set_cookies,
                seen_headers=sync_seen,
            )
        ),
        auth=httpx.DigestAuth("alice", "secret"),
    ) as sc:
        for name, value, domain, path in setup_cookies:
            sc.cookies.set(name, value, domain=domain, path=path)
        sr = sc.get(url)
        # Verify retry Cookie header matches Client.cookies post-401
        follow_req = sc.build_request("GET", url)
        expected_client_pairs = sorted(_cookie_pairs(follow_req.headers.get("Cookie")))

    # Async Client
    async_seen: list[str | None] = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            _make_digest_handler(
                realm=realm,
                nonce=nonce,
                challenge_set_cookies=challenge_set_cookies,
                seen_headers=async_seen,
            )
        ),
        auth=httpx.DigestAuth("alice", "secret"),
    ) as ac:
        for name, value, domain, path in setup_cookies:
            ac.cookies.set(name, value, domain=domain, path=path)
        ar = await ac.get(url)

    assert sr.status_code == ar.status_code == 200
    assert len(sync_seen) == len(async_seen) == 2
    assert sorted(_cookie_pairs(sync_seen[1])) == sorted(expected_retry_pairs)
    assert sorted(_cookie_pairs(async_seen[1])) == sorted(expected_retry_pairs)
    if not expected_retry_pairs:
        assert sync_seen[1] is None
        assert async_seen[1] is None
    # Parity with client.cookies (when cookies had explicit domains)
    if all(domain != "" for _, _, domain, _ in setup_cookies):
        assert sorted(_cookie_pairs(sync_seen[1])) == expected_client_pairs


@pytest.mark.anyio
async def test_pr46b_plain_stdlib_cookiejar_hook_override_and_pickle_safety() -> None:
    realm = "jar-realm"
    nonce = "jar-nonce-1"

    def _make_plain_jar() -> http.cookiejar.CookieJar:
        jar = http.cookiejar.CookieJar()
        for val, path in (("root_login", "/"), ("sub_old", "/app")):
            jar.set_cookie(
                http.cookiejar.Cookie(
                    version=0,
                    name="sid",
                    value=val,
                    port=None,
                    port_specified=False,
                    domain="app.test",
                    domain_specified=False,
                    domain_initial_dot=False,
                    path=path,
                    path_specified=True,
                    secure=True,
                    expires=None,
                    discard=True,
                    comment=None,
                    comment_url=None,
                    rest={},
                    rfc2109=False,
                )
            )
        return jar

    # 1. Plain stdlib CookieJar preserves Path=/ when 401 revokes Path=/app
    seen_plain: list[str | None] = []
    req_plain = httpx.Request(
        "GET", "https://app.test/app/protected", cookies=_make_plain_jar()
    )
    # Request with cookie snapshot remains picklable and works after unpickling
    unpickled_req = pickle.loads(pickle.dumps(req_plain))
    with httpx.Client(
        transport=httpx.MockTransport(
            _make_digest_handler(
                realm=realm,
                nonce=nonce,
                challenge_set_cookies=[("Set-Cookie", "sid=; Path=/app; Max-Age=0")],
                seen_headers=seen_plain,
            )
        ),
        auth=httpx.DigestAuth("alice", "secret"),
    ) as sc:
        resp = sc.send(unpickled_req)
    assert resp.status_code == 200
    assert _cookie_pairs(seen_plain[1]) == [("sid", "root_login")]

    # 2. If a request hook manually mutates Cookie after build_request, fallback
    # preserves the hook's custom cookie instead of clobbering it from snapshot.
    seen_hook: list[str | None] = []

    def _append_hook(request: httpx.Request) -> None:
        if "Authorization" not in request.headers:
            existing = request.headers.get("Cookie", "")
            request.headers["Cookie"] = f"{existing}; hook_added=1"

    with httpx.Client(
        transport=httpx.MockTransport(
            _make_digest_handler(
                realm=realm,
                nonce=nonce,
                challenge_set_cookies=[("Set-Cookie", "csrf=new; Path=/")],
                seen_headers=seen_hook,
            )
        ),
        auth=httpx.DigestAuth("alice", "secret"),
        event_hooks={"request": [_append_hook]},
    ) as sc_hook:
        sc_hook.cookies.set("sid", "root_login", domain="app.test", path="/")
        resp_hook = sc_hook.get("https://app.test/app/protected")
    assert resp_hook.status_code == 200
    assert sorted(_cookie_pairs(seen_hook[1])) == [
        ("csrf", "new"),
        ("hook_added", "1"),
        ("sid", "root_login"),
    ]

    # 3. UTF-16 401 response headers preserve Path=/ while revoking Path=/app
    seen_utf16: list[str | None] = []

    def _utf16_handler(request: httpx.Request) -> httpx.Response:
        seen_utf16.append(request.headers.get("Cookie"))
        if _verify_digest(
            request,
            username="alice",
            password="secret",
            realm=realm,
            nonce=nonce,
        ):
            return httpx.Response(200, text="utf16-ok")
        challenge = (
            f'Digest realm="{realm}", nonce="{nonce}", qop="auth", algorithm=SHA-256'
        )
        return httpx.Response(
            401,
            headers=httpx.Headers(
                [
                    ("WWW-Authenticate", challenge),
                    ("Set-Cookie", "sid=; Path=/app; Max-Age=0"),
                    ("Set-Cookie", "extra=1; Path=/"),
                ],
                encoding="utf-16",
            ),
        )

    with httpx.Client(
        transport=httpx.MockTransport(_utf16_handler),
        auth=httpx.DigestAuth("alice", "secret"),
    ) as sc_u16:
        sc_u16.cookies.set("sid", "root_login", domain="app.test", path="/")
        sc_u16.cookies.set("sid", "sub_old", domain="app.test", path="/app")
        r_u16 = sc_u16.get("https://app.test/app/protected")
    assert r_u16.status_code == 200
    assert sorted(_cookie_pairs(seen_utf16[1])) == [
        ("extra", "1"),
        ("sid", "root_login"),
    ]

    # 4. Non-Cookie unredirected header (Cookie2 under RFC 2965 policy) does not
    # clobber the captured Cookie header snapshot.
    rfc2965_jar = http.cookiejar.CookieJar(
        policy=http.cookiejar.DefaultCookiePolicy(rfc2965=True, hide_cookie2=False)
    )
    for val, path in (("root_login", "/"), ("sub_old", "/app")):
        rfc2965_jar.set_cookie(
            http.cookiejar.Cookie(
                version=0,
                name="sid",
                value=val,
                port=None,
                port_specified=False,
                domain="app.test",
                domain_specified=False,
                domain_initial_dot=False,
                path=path,
                path_specified=True,
                secure=True,
                expires=None,
                discard=True,
                comment=None,
                comment_url=None,
                rest={},
                rfc2109=False,
            )
        )
    req_2965 = httpx.Request(
        "GET", "https://app.test/app/protected", cookies=rfc2965_jar
    )
    assert req_2965.headers.get("Cookie2") == '$Version="1"'
    seen_2965: list[str | None] = []
    with httpx.Client(
        transport=httpx.MockTransport(
            _make_digest_handler(
                realm=realm,
                nonce=nonce,
                challenge_set_cookies=[("Set-Cookie", "sid=; Path=/app; Max-Age=0")],
                seen_headers=seen_2965,
            )
        ),
        auth=httpx.DigestAuth("alice", "secret"),
    ) as sc_2965:
        r_2965 = sc_2965.send(req_2965)
    assert r_2965.status_code == 200
    assert _cookie_pairs(seen_2965[1]) == [("sid", "root_login")]

    # 5. Custom CookieJar subclass overriding add_cookie_header without calling super()
    # must not crash with AttributeError or store an empty snapshot that wipes cookies.
    class _CustomJarNoNow(http.cookiejar.CookieJar):
        def add_cookie_header(self, request: typing.Any) -> None:
            request.add_unredirected_header("Cookie", "pre=1")

    custom_jar = _CustomJarNoNow()
    httpx.Cookies(custom_jar).set("pre", "1", domain="app.test", path="/")
    req_custom = httpx.Request("GET", "https://app.test/app", cookies=custom_jar)
    assert req_custom.headers["Cookie"] == "pre=1"
    seen_custom: list[str | None] = []
    with httpx.Client(
        transport=httpx.MockTransport(
            _make_digest_handler(
                realm=realm,
                nonce=nonce,
                challenge_set_cookies=[("Set-Cookie", "csrf=new; Path=/")],
                seen_headers=seen_custom,
            )
        ),
        auth=httpx.DigestAuth("alice", "secret"),
    ) as sc_custom:
        r_custom = sc_custom.send(req_custom)
    assert r_custom.status_code == 200
    assert sorted(_cookie_pairs(seen_custom[1])) == [("csrf", "new"), ("pre", "1")]

    # 6. Plain stdlib CookieJar non-matching domain leaves Cookie unset cleanly
    other_jar = _make_plain_jar()
    req_nomatch = httpx.Request("GET", "https://other.test/page", cookies=other_jar)
    assert "cookie" not in req_nomatch.headers


@pytest.mark.anyio
@pytest.mark.parametrize(
    "url",
    [
        "http://localhost/app/protected",
        "http://[::1]/app/protected",
    ],
)
async def test_pr46b_plain_stdlib_cookiejar_dotless_hosts_set_cookie_roundtrip(
    url: str,
) -> None:
    realm = "dotless-realm"
    nonce = "dotless-nonce-1"

    # Populate a plain stdlib CookieJar via Set-Cookie responses (creating
    # localhost.local / [::1].local host-only entries inside stdlib CookieJar).
    plain_jar = http.cookiejar.CookieJar()
    plain_cookies = httpx.Cookies(plain_jar)
    init_req = httpx.Request("GET", url)
    init_resp = httpx.Response(
        200,
        headers=[
            ("Set-Cookie", "sid=root_login; Path=/"),
            ("Set-Cookie", "sid=sub_old; Path=/app"),
        ],
        request=init_req,
    )
    plain_cookies.extract_cookies(init_resp)

    seen: list[str | None] = []
    req = httpx.Request("GET", url, cookies=plain_jar)
    with httpx.Client(
        transport=httpx.MockTransport(
            _make_digest_handler(
                realm=realm,
                nonce=nonce,
                challenge_set_cookies=[("Set-Cookie", "sid=; Path=/app; Max-Age=0")],
                seen_headers=seen,
            )
        ),
        auth=httpx.DigestAuth("alice", "secret"),
    ) as sc:
        resp = sc.send(req)

    assert resp.status_code == 200
    assert sorted(_cookie_pairs(seen[0])) == [
        ("sid", "root_login"),
        ("sid", "sub_old"),
    ]
    assert _cookie_pairs(seen[1]) == [("sid", "root_login")]
