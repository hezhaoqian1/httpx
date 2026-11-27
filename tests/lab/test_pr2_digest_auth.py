from __future__ import annotations

import hashlib
import typing

import pytest

import httpx

# ---------------------------------------------------------------------------
# Stream lifecycle tracker & RFC 7616 Digest verification helpers
# ---------------------------------------------------------------------------


class _StreamTracker:
    def __init__(self) -> None:
        self.created = 0
        self.closed = 0
        self.active: set[int] = set()

    def register(self, sid: int) -> None:
        self.created += 1
        self.active.add(sid)

    def mark_closed(self, sid: int) -> None:
        if sid in self.active:
            self.active.remove(sid)
            self.closed += 1

    @property
    def leaked(self) -> int:
        return len(self.active)


class _TrackedSyncStream(httpx.SyncByteStream):
    def __init__(self, payload: bytes, tracker: _StreamTracker) -> None:
        self._payload = payload
        self._tracker = tracker
        self._tracker.register(id(self))

    def __iter__(self) -> typing.Iterator[bytes]:
        yield self._payload

    def close(self) -> None:
        self._tracker.mark_closed(id(self))


class _TrackedAsyncStream(httpx.AsyncByteStream):
    def __init__(self, payload: bytes, tracker: _StreamTracker) -> None:
        self._payload = payload
        self._tracker = tracker
        self._tracker.register(id(self))

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        yield self._payload

    async def aclose(self) -> None:
        self._tracker.mark_closed(id(self))


def _parse_digest_header(auth_header: str) -> list[tuple[str, str]]:
    """Parse an RFC 7616 Digest Authorization header preserving duplicate keys."""
    assert auth_header.startswith("Digest ")
    raw = auth_header[len("Digest ") :]
    items: list[tuple[str, str]] = []
    i = 0
    n = len(raw)
    while i < n:
        while i < n and raw[i] in " ,":
            i += 1
        eq = raw.index("=", i)
        key = raw[i:eq].strip().lower()
        i = eq + 1
        if raw[i] == '"':
            i += 1
            chars: list[str] = []
            while raw[i] != '"':
                if raw[i] == "\\":
                    i += 1
                chars.append(raw[i])
                i += 1
            i += 1  # consume closing quote
            val = "".join(chars)
        else:
            start = i
            while i < n and raw[i] != ",":
                i += 1
            val = raw[start:i].strip()
        items.append((key, val))
    return items


def _verify_digest_auth(
    auth_header: str | None,
    *,
    method: str,
    uri: str,
    username: str,
    password: str,
    realm: str,
    nonce: str,
    algorithm: str = "MD5",
) -> dict[str, str] | None:
    if auth_header is None or not auth_header.startswith("Digest "):
        return None
    pairs = _parse_digest_header(auth_header)
    keys = [k for k, _ in pairs]
    assert len(keys) == len(set(keys)), f"Duplicate Digest params detected: {pairs!r}"
    params = dict(pairs)

    hash_fn = hashlib.sha256 if algorithm.upper() == "SHA-256" else hashlib.md5

    def h(data: str) -> str:
        return hash_fn(data.encode("utf-8")).hexdigest()

    ha1 = h(f"{username}:{realm}:{password}")
    ha2 = h(f"{method}:{uri}")
    expected = h(
        f"{ha1}:{nonce}:{params['nc']}:{params['cnonce']}:{params['qop']}:{ha2}"
    )
    assert params.get("username") == username
    assert params.get("realm") == realm
    assert params.get("nonce") == nonce
    assert params.get("uri") == uri
    assert params.get("response") == expected
    return params


def _parse_cookie_header(cookie_header: str | None) -> dict[str, str]:
    assert cookie_header is not None
    parsed: dict[str, str] = {}
    for segment in cookie_header.split(";"):
        name, sep, value = segment.strip().partition("=")
        assert sep == "="
        parsed[name] = value
    return parsed


# ---------------------------------------------------------------------------
# 1. Origin-Bound Challenge Caching (Sync & Async)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr2_digest_auth_origin_bound_challenge_caching() -> None:
    realm = "trusted-realm"
    nonce = "trusted-nonce-001"

    def make_handler(
        seen: list[tuple[str, str | None]],
    ) -> typing.Callable[[httpx.Request], httpx.Response]:
        def handler(request: httpx.Request) -> httpx.Response:
            auth_hdr = request.headers.get("Authorization")
            seen.append((str(request.url), auth_hdr))
            if request.url.scheme == "https" and request.url.host == "trusted.test":
                if request.url.port is None:
                    verified = _verify_digest_auth(
                        auth_hdr,
                        method=request.method,
                        uri=request.url.raw_path.decode("ascii"),
                        username="alice",
                        password="secret",
                        realm=realm,
                        nonce=nonce,
                        algorithm="SHA-256",
                    )
                    if verified is not None:
                        return httpx.Response(200, text=verified["nc"])
                    return httpx.Response(
                        401,
                        headers={
                            "WWW-Authenticate": (
                                f'Digest realm="{realm}", nonce="{nonce}", '
                                'qop="auth", algorithm=SHA-256'
                            )
                        },
                    )
            return httpx.Response(200, text="unauthenticated-ok")

        return handler

    # Sync flow
    sync_seen: list[tuple[str, str | None]] = []
    with httpx.Client(
        transport=httpx.MockTransport(make_handler(sync_seen)),
        auth=httpx.DigestAuth("alice", "secret"),
    ) as sync_client:
        r1 = sync_client.get("https://trusted.test/a")
        r2 = sync_client.get("https://trusted.test/b")
        r3 = sync_client.get("https://trusted.test:443/c")
        r_evil = sync_client.get("https://evil.test/x")
        r_http = sync_client.get("http://trusted.test/x")
        r_port = sync_client.get("https://trusted.test:8443/x")

    assert (r1.status_code, r1.text, len(r1.history)) == (200, "00000001", 1)
    assert (r2.status_code, r2.text, r2.history) == (200, "00000002", [])
    assert (r3.status_code, r3.text, r3.history) == (200, "00000003", [])
    assert (r_evil.status_code, r_http.status_code, r_port.status_code) == (
        200,
        200,
        200,
    )
    # Cross-host, scheme downgrade, and cross-port MUST NOT receive Authorization
    assert sync_seen[-3] == ("https://evil.test/x", None)
    assert sync_seen[-2] == ("http://trusted.test/x", None)
    assert sync_seen[-1] == ("https://trusted.test:8443/x", None)

    # Async flow
    async_seen: list[tuple[str, str | None]] = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(make_handler(async_seen)),
        auth=httpx.DigestAuth("alice", "secret"),
    ) as async_client:
        ar1 = await async_client.get("https://trusted.test/a")
        ar2 = await async_client.get("https://trusted.test/b")
        ar3 = await async_client.get("https://trusted.test:443/c")
        ar_evil = await async_client.get("https://evil.test/x")
        ar_http = await async_client.get("http://trusted.test/x")
        ar_port = await async_client.get("https://trusted.test:8443/x")

    assert (ar1.status_code, ar1.text, len(ar1.history)) == (200, "00000001", 1)
    assert (ar2.status_code, ar2.text, ar2.history) == (200, "00000002", [])
    assert (ar3.status_code, ar3.text, ar3.history) == (200, "00000003", [])
    assert (ar_evil.status_code, ar_http.status_code, ar_port.status_code) == (
        200,
        200,
        200,
    )
    assert async_seen[-3] == ("https://evil.test/x", None)
    assert async_seen[-2] == ("http://trusted.test/x", None)
    assert async_seen[-1] == ("https://trusted.test:8443/x", None)


# ---------------------------------------------------------------------------
# 2. Cross-Origin Redirect 401 Hijack Protection & Same-Origin 302 -> 401
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr2_digest_auth_blocks_cross_origin_redirect_401_hijack() -> None:
    def make_handler(
        seen: list[tuple[str, str | None]],
    ) -> typing.Callable[[httpx.Request], httpx.Response]:
        def handler(request: httpx.Request) -> httpx.Response:
            seen.append((str(request.url), request.headers.get("Authorization")))
            if request.url.host == "trusted.test" and request.url.path == "/go":
                return httpx.Response(
                    302, headers={"Location": "https://evil.test/trap"}
                )
            if request.url.host == "evil.test":
                return httpx.Response(
                    401,
                    headers={
                        "WWW-Authenticate": (
                            'Digest realm="evil", nonce="evilnonce", '
                            'qop="auth", algorithm=MD5'
                        )
                    },
                    text="trap-401",
                )
            return httpx.Response(200, text="trusted-next")

        return handler

    # Sync
    sync_seen: list[tuple[str, str | None]] = []
    with httpx.Client(
        transport=httpx.MockTransport(make_handler(sync_seen)),
        auth=httpx.DigestAuth("alice", "secret"),
        follow_redirects=True,
    ) as sync_client:
        resp = sync_client.get("https://trusted.test/go")
        next_resp = sync_client.get("https://trusted.test/next")

    assert resp.status_code == 401
    assert str(resp.url) == "https://evil.test/trap"
    assert next_resp.status_code == 200
    assert sync_seen == [
        ("https://trusted.test/go", None),
        ("https://evil.test/trap", None),
        ("https://trusted.test/next", None),
    ]

    # Async
    async_seen: list[tuple[str, str | None]] = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(make_handler(async_seen)),
        auth=httpx.DigestAuth("alice", "secret"),
        follow_redirects=True,
    ) as async_client:
        aresp = await async_client.get("https://trusted.test/go")
        anext_resp = await async_client.get("https://trusted.test/next")

    assert aresp.status_code == 401
    assert str(aresp.url) == "https://evil.test/trap"
    assert anext_resp.status_code == 200
    assert async_seen == [
        ("https://trusted.test/go", None),
        ("https://evil.test/trap", None),
        ("https://trusted.test/next", None),
    ]


@pytest.mark.anyio
async def test_pr2_digest_auth_same_origin_redirect_then_401_matching_uri() -> None:
    realm = "same-origin-realm"
    nonce = "same-origin-nonce-7"

    def route_spec(
        request: httpx.Request,
    ) -> tuple[int, list[tuple[bytes, bytes]], bytes]:
        if request.url.path == "/go":
            return (302, [(b"Location", b"/protected")], b"redirecting")
        auth_hdr = request.headers.get("Authorization")
        verified = _verify_digest_auth(
            auth_hdr,
            method=request.method,
            uri="/protected",
            username="alice",
            password="secret",
            realm=realm,
            nonce=nonce,
            algorithm="MD5",
        )
        if verified is not None:
            return (200, [], f"unlocked:{verified['uri']}".encode("ascii"))
        return (
            401,
            [
                (
                    b"WWW-Authenticate",
                    (
                        f'Digest realm="{realm}", nonce="{nonce}", '
                        'qop="auth", algorithm=MD5'
                    ).encode("ascii"),
                )
            ],
            b"challenge",
        )

    sync_tracker = _StreamTracker()

    class _SyncTransport(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            status, headers, body = route_spec(request)
            return httpx.Response(
                status, headers=headers, stream=_TrackedSyncStream(body, sync_tracker)
            )

    with httpx.Client(
        transport=_SyncTransport(),
        auth=httpx.DigestAuth("alice", "secret"),
        follow_redirects=True,
    ) as sync_client:
        sync_resp = sync_client.get("https://trusted.test/go")

    async_tracker = _StreamTracker()

    class _AsyncTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            status, headers, body = route_spec(request)
            return httpx.Response(
                status,
                headers=headers,
                stream=_TrackedAsyncStream(body, async_tracker),
            )

    async with httpx.AsyncClient(
        transport=_AsyncTransport(),
        auth=httpx.DigestAuth("alice", "secret"),
        follow_redirects=True,
    ) as async_client:
        async_resp = await async_client.get("https://trusted.test/go")

    assert sync_resp.status_code == async_resp.status_code == 200
    assert str(sync_resp.url) == str(async_resp.url) == "https://trusted.test/protected"
    assert sync_resp.text == async_resp.text == "unlocked:/protected"
    assert sync_tracker.leaked == async_tracker.leaked == 0
    assert sync_tracker.created == sync_tracker.closed == async_tracker.created


# ---------------------------------------------------------------------------
# 3. Malformed WWW-Authenticate Hardening & Anti-State-Poisoning
# ---------------------------------------------------------------------------


MALFORMED_CHALLENGES: list[tuple[str, str]] = [
    ("missing-equals", "Digest garbage_no_equals"),
    ("empty-value", "Digest realm=, nonce=abc"),
    ("invalid-key", 'Digest =bad, realm="r", nonce="n"'),
    ("trailing-junk", 'Digest realm="r"extra, nonce="n"'),
    ("unsupported-sha512-256", 'Digest realm="r", nonce="n", algorithm=SHA-512-256'),
    ("unknown-algorithm", 'Digest realm="r", nonce="n", algorithm=UNKNOWN'),
    ("crlf-in-realm", 'Digest realm="r\r\nX-Injected: 1", nonce="n"'),
    ("nul-in-nonce", 'Digest realm="r", nonce="n\x00bad"'),
    ("unsupported-qop", 'Digest realm="r", nonce="n", qop="unsupported"'),
]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "bad_header",
    [hdr for _, hdr in MALFORMED_CHALLENGES],
    ids=[case_id for case_id, _ in MALFORMED_CHALLENGES],
)
async def test_pr2_digest_auth_malformed_challenges_raise_protocol_error(
    bad_header: str,
) -> None:
    raw_hdr = bad_header.encode("latin-1")

    sync_tracker = _StreamTracker()

    class _SyncBadChallenge(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                401,
                headers=[(b"WWW-Authenticate", raw_hdr)],
                stream=_TrackedSyncStream(b"denied", sync_tracker),
            )

    with httpx.Client(
        transport=_SyncBadChallenge(), auth=httpx.DigestAuth("alice", "secret")
    ) as sync_client:
        with pytest.raises(httpx.ProtocolError) as sync_exc:
            sync_client.get("https://digest.test/bad")
        assert str(sync_exc.value.request.url) == "https://digest.test/bad"
    assert sync_tracker.created == sync_tracker.closed == 1
    assert sync_tracker.leaked == 0

    async_tracker = _StreamTracker()

    class _AsyncBadChallenge(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                401,
                headers=[(b"WWW-Authenticate", raw_hdr)],
                stream=_TrackedAsyncStream(b"denied", async_tracker),
            )

    async with httpx.AsyncClient(
        transport=_AsyncBadChallenge(), auth=httpx.DigestAuth("alice", "secret")
    ) as async_client:
        with pytest.raises(httpx.ProtocolError) as async_exc:
            await async_client.get("https://digest.test/bad")
        assert str(async_exc.value.request.url) == "https://digest.test/bad"
    assert async_tracker.created == async_tracker.closed == 1
    assert async_tracker.leaked == 0


@pytest.mark.anyio
async def test_pr2_digest_auth_failed_challenges_do_not_poison_state() -> None:
    """Malformed or auth-int challenges MUST NOT poison DigestAuth for later calls."""
    realm = "healthy-realm"
    nonce = "healthy-nonce-9"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/bad-algo":
            return httpx.Response(
                401,
                headers={
                    "WWW-Authenticate": 'Digest realm="r", nonce="n", algorithm=UNKNOWN'
                },
            )
        if request.url.path == "/bad-qop":
            return httpx.Response(
                401,
                headers={
                    "WWW-Authenticate": 'Digest realm="r", nonce="n", qop="bogus"'
                },
            )
        if request.url.path == "/auth-int":
            return httpx.Response(
                401,
                headers={
                    "WWW-Authenticate": 'Digest realm="r", nonce="n", qop="auth-int"'
                },
            )
        verified = _verify_digest_auth(
            request.headers.get("Authorization"),
            method=request.method,
            uri="/ok",
            username="alice",
            password="secret",
            realm=realm,
            nonce=nonce,
            algorithm="SHA-256",
        )
        if verified is not None:
            return httpx.Response(200, text="recovered")
        return httpx.Response(
            401,
            headers={
                "WWW-Authenticate": (
                    f'Digest realm="{realm}", nonce="{nonce}", '
                    'qop="auth", algorithm=SHA-256'
                )
            },
        )

    # Sync
    with httpx.Client(
        transport=httpx.MockTransport(handler),
        auth=httpx.DigestAuth("alice", "secret"),
    ) as sync_client:
        with pytest.raises(httpx.ProtocolError):
            sync_client.get("https://digest.test/bad-algo")
        with pytest.raises(httpx.ProtocolError):
            sync_client.get("https://digest.test/bad-qop")
        with pytest.raises(NotImplementedError):
            sync_client.get("https://digest.test/auth-int")
        sync_ok = sync_client.get("https://digest.test/ok")
    assert sync_ok.status_code == 200
    assert sync_ok.text == "recovered"

    # Async
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        auth=httpx.DigestAuth("alice", "secret"),
    ) as async_client:
        with pytest.raises(httpx.ProtocolError):
            await async_client.get("https://digest.test/bad-algo")
        with pytest.raises(httpx.ProtocolError):
            await async_client.get("https://digest.test/bad-qop")
        with pytest.raises(NotImplementedError):
            await async_client.get("https://digest.test/auth-int")
        async_ok = await async_client.get("https://digest.test/ok")
    assert async_ok.status_code == 200
    assert async_ok.text == "recovered"


# ---------------------------------------------------------------------------
# 4. RFC 7616 Case-Insensitive Keys, Quoted-String Escaping & Multi-Scheme
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr2_digest_auth_case_insensitive_keys_and_multi_scheme() -> None:
    realm = "httpx@example.org"
    nonce = "abc/def"

    challenge_variants: list[list[tuple[str, str]]] = [
        [
            (
                "WWW-Authenticate",
                (
                    f'Digest REALM="{realm}", NONCE="{nonce}", '
                    'QOP="auth", ALGORITHM=SHA-256'
                ),
            )
        ],
        [
            (
                "WWW-Authenticate",
                (
                    f'Basic realm="ignored", Digest realm="{realm}", '
                    f'nonce="{nonce}", qop="auth", algorithm=SHA-256'
                ),
            )
        ],
        [
            (
                "WWW-Authenticate",
                (
                    f'Basic realm="a", charset="UTF-8", Digest realm="{realm}", '
                    f'nonce="{nonce}", qop="auth", algorithm=SHA-256'
                ),
            )
        ],
        [
            (
                "WWW-Authenticate",
                (
                    f'Digest realm="{realm}", nonce="{nonce}", '
                    'qop="auth", algorithm=SHA-256,   '
                ),
            )
        ],
        [
            (
                "WWW-Authenticate",
                (
                    f'Digest realm="{realm}", nonce="{nonce}", '
                    'qop="auth", algorithm=SHA-256, Basic realm="o"'
                ),
            )
        ],
        [
            (
                "WWW-Authenticate",
                (
                    f', Digest realm="{realm}", nonce="{nonce}", '
                    'qop="auth", algorithm=SHA-256'
                ),
            )
        ],
        [
            (
                "WWW-Authenticate",
                (
                    f'Digest realm="{realm}", , nonce="{nonce}", '
                    'qop="auth", algorithm=SHA-256'
                ),
            )
        ],
        [
            (
                "WWW-Authenticate",
                (
                    f'Digest realm="{realm}", nonce="{nonce}", '
                    'qop="auth", algorithm=SHA-256, Bearer /abc123=='
                ),
            )
        ],
        [
            ("WWW-Authenticate", 'Basic realm="ignored"'),
            (
                "WWW-Authenticate",
                (
                    f'Digest realm="{realm}", nonce="{nonce}", '
                    'qop="auth", algorithm=SHA-256'
                ),
            ),
        ],
    ]

    # Whitespace-only, non-token, and unterminated non-Digest headers pass through 401
    for passthrough_hdr in ("   ", "=bad", 'Basic realm="unclosed'):

        def _passthrough(
            _request: httpx.Request, _hdr: str = passthrough_hdr
        ) -> httpx.Response:
            return httpx.Response(401, headers={"WWW-Authenticate": _hdr})

        with httpx.Client(
            transport=httpx.MockTransport(_passthrough),
            auth=httpx.DigestAuth("alice", "secret"),
        ) as sc_pt:
            assert sc_pt.get("https://rfc.test/passthrough").status_code == 401

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_passthrough),
            auth=httpx.DigestAuth("alice", "secret"),
        ) as ac_pt:
            assert (await ac_pt.get("https://rfc.test/passthrough")).status_code == 401

    for resp_headers in challenge_variants:

        def handler(
            request: httpx.Request,
            _headers: list[tuple[str, str]] = resp_headers,
        ) -> httpx.Response:
            verified = _verify_digest_auth(
                request.headers.get("Authorization"),
                method=request.method,
                uri="/resource",
                username="alice",
                password="secret",
                realm=realm,
                nonce=nonce,
                algorithm="SHA-256",
            )
            if verified is not None:
                return httpx.Response(200, text="ok")
            return httpx.Response(401, headers=_headers)

        with httpx.Client(
            transport=httpx.MockTransport(handler),
            auth=httpx.DigestAuth("alice", "secret"),
        ) as sync_client:
            sr = sync_client.get("https://rfc.test/resource")
        assert sr.status_code == 200

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            auth=httpx.DigestAuth("alice", "secret"),
        ) as async_client:
            ar = await async_client.get("https://rfc.test/resource")
        assert ar.status_code == 200


@pytest.mark.anyio
async def test_pr2_digest_auth_quoted_string_escaping_blocks_param_injection() -> None:
    """Quotes/backslashes in realm & opaque MUST be escaped in Authorization."""
    logical_realm = 'realm"with\\slash'
    logical_opaque = 'val"with\\chars", username="admin'
    wire_realm = logical_realm.replace("\\", "\\\\").replace('"', '\\"')
    wire_opaque = logical_opaque.replace("\\", "\\\\").replace('"', '\\"')
    nonce = "esc-nonce-42"

    def make_handler(
        captured: list[str],
    ) -> typing.Callable[[httpx.Request], httpx.Response]:
        def handler(request: httpx.Request) -> httpx.Response:
            auth_hdr = request.headers.get("Authorization")
            if auth_hdr is not None:
                captured.append(auth_hdr)
                return httpx.Response(200, text="accepted")
            return httpx.Response(
                401,
                headers={
                    "WWW-Authenticate": (
                        f'Digest realm="{wire_realm}", nonce="{nonce}", '
                        f'opaque="{wire_opaque}", qop="auth", algorithm=SHA-256'
                    )
                },
            )

        return handler

    sync_captured: list[str] = []
    with httpx.Client(
        transport=httpx.MockTransport(make_handler(sync_captured)),
        auth=httpx.DigestAuth("alice", "secret"),
    ) as sync_client:
        sr = sync_client.get("https://escape.test/item")
    assert sr.status_code == 200

    async_captured: list[str] = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(make_handler(async_captured)),
        auth=httpx.DigestAuth("alice", "secret"),
    ) as async_client:
        ar = await async_client.get("https://escape.test/item")
    assert ar.status_code == 200

    for auth_hdr in (sync_captured[0], async_captured[0]):
        assert "\r" not in auth_hdr and "\n" not in auth_hdr
        pairs = _parse_digest_header(auth_hdr)
        keys = [k for k, _ in pairs]
        # No injected duplicate 'username' parameter!
        assert keys.count("username") == 1
        params = dict(pairs)
        assert params["username"] == "alice"
        assert params["realm"] == logical_realm
        assert params["opaque"] == logical_opaque


# ---------------------------------------------------------------------------
# 5. Existing Cookie Preservation on 401 Set-Cookie (Sync & Async)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr2_digest_auth_preserves_existing_cookies_on_401_set_cookie() -> None:
    realm = "cookie-realm"
    nonce = "cookie-nonce-1"

    def make_handler(
        seen_cookies: list[dict[str, str]],
    ) -> typing.Callable[[httpx.Request], httpx.Response]:
        def handler(request: httpx.Request) -> httpx.Response:
            seen_cookies.append(_parse_cookie_header(request.headers.get("Cookie")))
            verified = _verify_digest_auth(
                request.headers.get("Authorization"),
                method=request.method,
                uri="/cookies",
                username="alice",
                password="secret",
                realm=realm,
                nonce=nonce,
                algorithm="MD5",
            )
            if verified is not None:
                return httpx.Response(200, text="cookies-preserved")
            return httpx.Response(
                401,
                headers={
                    "WWW-Authenticate": (
                        f'Digest realm="{realm}", nonce="{nonce}", qop="auth"'
                    ),
                    "Set-Cookie": "sess=2; Path=/",
                },
            )

        return handler

    # Sync: explicit Cookie header + 401 Set-Cookie
    sync_cookies_hdr: list[dict[str, str]] = []
    with httpx.Client(
        transport=httpx.MockTransport(make_handler(sync_cookies_hdr)),
        auth=httpx.DigestAuth("alice", "secret"),
    ) as sync_client:
        sr1 = sync_client.get(
            "https://cookie.test/cookies", headers={"Cookie": "pre=1"}
        )
    assert sr1.status_code == 200
    assert sync_cookies_hdr == [{"pre": "1"}, {"pre": "1", "sess": "2"}]

    # Sync: client cookie jar + 401 Set-Cookie
    sync_cookies_jar: list[dict[str, str]] = []
    with httpx.Client(
        transport=httpx.MockTransport(make_handler(sync_cookies_jar)),
        auth=httpx.DigestAuth("alice", "secret"),
    ) as sync_client_jar:
        sync_client_jar.cookies.set("pre", "1", domain="cookie.test")
        sr2 = sync_client_jar.get("https://cookie.test/cookies")
    assert sr2.status_code == 200
    assert sync_cookies_jar == [{"pre": "1"}, {"pre": "1", "sess": "2"}]

    # Async: explicit Cookie header + 401 Set-Cookie
    async_cookies_hdr: list[dict[str, str]] = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(make_handler(async_cookies_hdr)),
        auth=httpx.DigestAuth("alice", "secret"),
    ) as async_client:
        ar1 = await async_client.get(
            "https://cookie.test/cookies", headers={"Cookie": "pre=1"}
        )
    assert ar1.status_code == 200
    assert async_cookies_hdr == [{"pre": "1"}, {"pre": "1", "sess": "2"}]

    # Async: client cookie jar + 401 Set-Cookie
    async_cookies_jar: list[dict[str, str]] = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(make_handler(async_cookies_jar)),
        auth=httpx.DigestAuth("alice", "secret"),
    ) as async_client_jar:
        async_client_jar.cookies.set("pre", "1", domain="cookie.test")
        ar2 = await async_client_jar.get("https://cookie.test/cookies")
    assert ar2.status_code == 200
    assert async_cookies_jar == [{"pre": "1"}, {"pre": "1", "sess": "2"}]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "raw_challenge",
    [
        b'Digest realm="caf\xc3\xa9", nonce="abc", qop="auth"',
        b'Digest realm="caf\xe9", nonce="abc", qop="auth"',
    ],
    ids=["utf8-non-ascii-realm", "latin1-non-ascii-realm"],
)
async def test_pr2_digest_auth_non_ascii_challenge_protocol_error_and_utf8_password(
    raw_challenge: bytes,
) -> None:
    """Non-ASCII 401 WWW-Authenticate raises ProtocolError without poisoning state."""
    healthy_realm = "ascii-realm"
    healthy_nonce = "ascii-nonce-7"

    def route_spec(
        request: httpx.Request,
    ) -> tuple[int, list[tuple[bytes, bytes]], bytes]:
        if request.url.path == "/non-ascii":
            return (401, [(b"WWW-Authenticate", raw_challenge)], b"bad-401")
        verified = _verify_digest_auth(
            request.headers.get("Authorization"),
            method=request.method,
            uri="/ok",
            username="alice",
            password="päss",
            realm=healthy_realm,
            nonce=healthy_nonce,
            algorithm="SHA-256",
        )
        if verified is not None:
            return (200, [], b"utf8-pass-ok")
        return (
            401,
            [
                (
                    b"WWW-Authenticate",
                    (
                        f'Digest realm="{healthy_realm}", nonce="{healthy_nonce}", '
                        'qop="auth", algorithm=SHA-256'
                    ).encode("ascii"),
                )
            ],
            b"challenge",
        )

    sync_tracker = _StreamTracker()

    class _SyncNonAsciiT(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            status, headers, body = route_spec(request)
            return httpx.Response(
                status, headers=headers, stream=_TrackedSyncStream(body, sync_tracker)
            )

    with httpx.Client(
        transport=_SyncNonAsciiT(), auth=httpx.DigestAuth("alice", "päss")
    ) as sync_client:
        with pytest.raises(httpx.ProtocolError) as sync_exc:
            sync_client.get("https://nonascii.test/non-ascii")
        assert str(sync_exc.value.request.url) == "https://nonascii.test/non-ascii"
        assert sync_tracker.leaked == 0
        sync_ok = sync_client.get("https://nonascii.test/ok")

    assert sync_ok.status_code == 200
    assert sync_ok.text == "utf8-pass-ok"
    assert sync_tracker.created == sync_tracker.closed == 3
    assert sync_tracker.leaked == 0

    async_tracker = _StreamTracker()

    class _AsyncNonAsciiT(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            status, headers, body = route_spec(request)
            return httpx.Response(
                status,
                headers=headers,
                stream=_TrackedAsyncStream(body, async_tracker),
            )

    async with httpx.AsyncClient(
        transport=_AsyncNonAsciiT(), auth=httpx.DigestAuth("alice", "päss")
    ) as async_client:
        with pytest.raises(httpx.ProtocolError) as async_exc:
            await async_client.get("https://nonascii.test/non-ascii")
        assert str(async_exc.value.request.url) == "https://nonascii.test/non-ascii"
        assert async_tracker.leaked == 0
        async_ok = await async_client.get("https://nonascii.test/ok")

    assert async_ok.status_code == 200
    assert async_ok.text == "utf8-pass-ok"
    assert async_tracker.created == async_tracker.closed == 3
    assert async_tracker.leaked == 0


@pytest.mark.anyio
@pytest.mark.parametrize(
    "set_cookie_headers,expected_retry_pairs",
    [
        (
            [("Set-Cookie", "x=1; Secure"), ("Set-Cookie", "y=1; Path=/other")],
            [("sid", "app_val"), ("sid", "root_val")],
        ),
        (
            [("Set-Cookie", "sess=2; Path=/")],
            [("sid", "app_val"), ("sid", "root_val"), ("sess", "2")],
        ),
    ],
    ids=["non-applicable-cookies-untouched", "duplicate-names-preserved-and-appended"],
)
async def test_pr2_digest_auth_cookie_merge_preserves_duplicates_and_scope(
    set_cookie_headers: list[tuple[str, str]],
    expected_retry_pairs: list[tuple[str, str]],
) -> None:
    realm = "dup-cookie-realm"
    nonce = "dup-cookie-nonce"

    def parse_cookie_pairs(cookie_header: str | None) -> list[tuple[str, str]]:
        assert cookie_header is not None
        pairs: list[tuple[str, str]] = []
        for segment in cookie_header.split(";"):
            name, sep, value = segment.strip().partition("=")
            assert sep == "="
            pairs.append((name, value))
        return pairs

    def make_handler(
        seen: list[list[tuple[str, str]]],
    ) -> typing.Callable[[httpx.Request], httpx.Response]:
        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(parse_cookie_pairs(request.headers.get("Cookie")))
            verified = _verify_digest_auth(
                request.headers.get("Authorization"),
                method=request.method,
                uri="/app",
                username="alice",
                password="secret",
                realm=realm,
                nonce=nonce,
                algorithm="MD5",
            )
            if verified is not None:
                return httpx.Response(200, text="ok")
            return httpx.Response(
                401,
                headers=[
                    (
                        "WWW-Authenticate",
                        f'Digest realm="{realm}", nonce="{nonce}", qop="auth"',
                    ),
                    *set_cookie_headers,
                ],
            )

        return handler

    initial_hdr = {"Cookie": "sid=app_val; sid=root_val"}

    sync_seen: list[list[tuple[str, str]]] = []
    with httpx.Client(
        transport=httpx.MockTransport(make_handler(sync_seen)),
        auth=httpx.DigestAuth("alice", "secret"),
    ) as sync_client:
        sr = sync_client.get("http://cookie.test/app", headers=initial_hdr)
    assert sr.status_code == 200
    assert sync_seen == [
        [("sid", "app_val"), ("sid", "root_val")],
        expected_retry_pairs,
    ]

    async_seen: list[list[tuple[str, str]]] = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(make_handler(async_seen)),
        auth=httpx.DigestAuth("alice", "secret"),
    ) as async_client:
        ar = await async_client.get("http://cookie.test/app", headers=initial_hdr)
    assert ar.status_code == 200
    assert async_seen == [
        [("sid", "app_val"), ("sid", "root_val")],
        expected_retry_pairs,
    ]
