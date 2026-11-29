from __future__ import annotations

import hashlib
import typing
from urllib.parse import quote_from_bytes

import pytest

import httpx


def _parse_digest_auth_header(auth_header: str) -> dict[str, tuple[str, bool]]:
    """
    Parse a Digest Authorization header into `{key: (value, was_quoted)}`.
    Asserts no duplicate keys are emitted.
    """
    assert auth_header.startswith("Digest ")
    raw = auth_header[len("Digest ") :]
    parsed: dict[str, tuple[str, bool]] = {}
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
            i += 1
            val = "".join(chars)
            was_quoted = True
        else:
            start = i
            while i < n and raw[i] != ",":
                i += 1
            val = raw[start:i].strip()
            was_quoted = False
        assert key not in parsed, f"Duplicate Digest param {key!r} in {auth_header!r}"
        parsed[key] = (val, was_quoted)
    return parsed


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# 1. Empty opaque="" preservation & empty realm="" (RFC 7616 §3.3 / §3.4)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr27a_empty_opaque_and_empty_realm_preserved_parity() -> None:
    seen_sync: list[str] = []
    seen_async: list[str] = []

    def make_handler(
        captured: list[str], *, www_auth: str
    ) -> typing.Callable[[httpx.Request], httpx.Response]:
        def handler(request: httpx.Request) -> httpx.Response:
            auth = request.headers.get("Authorization")
            if auth is None:
                return httpx.Response(401, headers={"WWW-Authenticate": www_auth})
            captured.append(auth)
            return httpx.Response(200, text="ok")

        return handler

    # Empty opaque="" AND empty realm="" MUST both be returned unchanged
    empty_opaque_hdr = (
        'Digest realm="", nonce="n-empty-1", opaque="", qop="auth", algorithm="SHA-256"'
    )
    with httpx.Client(
        transport=httpx.MockTransport(
            make_handler(seen_sync, www_auth=empty_opaque_hdr)
        ),
        auth=httpx.DigestAuth("alice", "secret"),
        trust_env=False,
    ) as sc:
        assert sc.get("https://rfc7616.test/opaque").status_code == 200

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            make_handler(seen_async, www_auth=empty_opaque_hdr)
        ),
        auth=httpx.DigestAuth("alice", "secret"),
        trust_env=False,
    ) as ac:
        assert (await ac.get("https://rfc7616.test/opaque")).status_code == 200

    for auth_hdr in (seen_sync[0], seen_async[0]):
        fields = _parse_digest_auth_header(auth_hdr)
        assert fields["opaque"] == ("", True)
        assert fields["realm"] == ("", True)
        assert fields["algorithm"] == ("SHA-256", False)
        assert 'opaque=""' in auth_hdr

    # Omitted opaque MUST remain omitted; escaped quotes in realm round-trip cleanly
    omitted_sync: list[str] = []
    with httpx.Client(
        transport=httpx.MockTransport(
            make_handler(
                omitted_sync,
                www_auth=(
                    'Digest realm="a\\"b", nonce="n-omit", qop="auth", '
                    "algorithm=sha-256"
                ),
            )
        ),
        auth=httpx.DigestAuth("alice", "secret"),
        trust_env=False,
    ) as sc:
        assert sc.get("https://rfc7616.test/no-opaque").status_code == 200
    omitted_fields = _parse_digest_auth_header(omitted_sync[0])
    assert "opaque" not in omitted_fields
    assert omitted_fields["realm"] == ('a"b', True)


# ---------------------------------------------------------------------------
# 2. Multi-challenge RFC 7616 §3.3 negotiation (single & multi header)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr27a_multi_digest_challenge_negotiation_parity() -> None:
    cases: list[tuple[list[tuple[str, str]], str, str]] = [
        # Single WWW-Authenticate header: SHA-512-256 (unsupported) -> SHA-256
        (
            [
                (
                    "WWW-Authenticate",
                    (
                        'Digest realm="r", nonce="n1", algorithm=SHA-512-256, '
                        'qop="auth", Digest realm="r", nonce="n2", '
                        'algorithm=SHA-256, qop="auth"'
                    ),
                )
            ],
            "SHA-256",
            "n2",
        ),
        # Multiple WWW-Authenticate headers: SHA-512-256 -> SHA-256
        (
            [
                (
                    "WWW-Authenticate",
                    'Digest realm="r", nonce="n1", algorithm=SHA-512-256, qop="auth"',
                ),
                (
                    "WWW-Authenticate",
                    'Digest realm="r", nonce="n2", algorithm=SHA-256, qop="auth"',
                ),
            ],
            "SHA-256",
            "n2",
        ),
        # Interleaved non-Digest schemes (Basic, Bearer, Negotiate token68) + fallback
        (
            [
                (
                    "WWW-Authenticate",
                    (
                        'Basic realm="b", Digest realm="r", nonce="n1", '
                        'algorithm=SHA-512-256, qop="auth", Bearer realm="o", '
                        'Negotiate dG9rZW4=, Digest realm="r", nonce="n3", '
                        'algorithm=SHA-256, qop="auth"'
                    ),
                )
            ],
            "SHA-256",
            "n3",
        ),
        # Fallback from qop="auth-int" to qop="auth"
        (
            [
                (
                    "WWW-Authenticate",
                    (
                        'Digest realm="r", nonce="n-int", algorithm=SHA-256, '
                        'qop="auth-int", Digest realm="r", nonce="n-auth", '
                        'algorithm=SHA-256, qop="auth"'
                    ),
                )
            ],
            "SHA-256",
            "n-auth",
        ),
        # Server preference order preserved: SHA-256 chosen over MD5
        (
            [
                (
                    "WWW-Authenticate",
                    (
                        'Digest realm="r", nonce="n-256", algorithm=SHA-256, '
                        'qop="auth", Digest realm="r", nonce="n-md5", '
                        'algorithm=MD5, qop="auth"'
                    ),
                )
            ],
            "SHA-256",
            "n-256",
        ),
        # Valid Digest followed by unterminated unrelated non-Digest challenge
        (
            [
                (
                    "WWW-Authenticate",
                    (
                        'Digest realm="r", nonce="n-ok", algorithm=SHA-256, '
                        'qop="auth", Basic realm="unterminated'
                    ),
                )
            ],
            "SHA-256",
            "n-ok",
        ),
    ]

    for resp_headers, expected_algo, expected_nonce in cases:
        sync_auth: list[str] = []
        async_auth: list[str] = []

        def make_handler(
            captured: list[str],
            _hdrs: list[tuple[str, str]] = resp_headers,
        ) -> typing.Callable[[httpx.Request], httpx.Response]:
            def handler(request: httpx.Request) -> httpx.Response:
                auth = request.headers.get("Authorization")
                if auth is None:
                    return httpx.Response(401, headers=_hdrs)
                captured.append(auth)
                return httpx.Response(200, text="ok")

            return handler

        with httpx.Client(
            transport=httpx.MockTransport(make_handler(sync_auth)),
            auth=httpx.DigestAuth("alice", "secret"),
            trust_env=False,
        ) as sc:
            assert sc.get("https://multi.test/res").status_code == 200

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(make_handler(async_auth)),
            auth=httpx.DigestAuth("alice", "secret"),
            trust_env=False,
        ) as ac:
            assert (await ac.get("https://multi.test/res")).status_code == 200

        for auth_hdr in (sync_auth[0], async_auth[0]):
            fields = _parse_digest_auth_header(auth_hdr)
            assert fields["algorithm"] == (expected_algo, False)
            assert fields["nonce"] == (expected_nonce, True)

    # All Digest challenges unsupported -> re-raises first error without state poison
    all_bad_headers = [
        (
            "WWW-Authenticate",
            'Digest realm="r", nonce="n1", algorithm=SHA-512-256, qop="auth"',
        ),
        (
            "WWW-Authenticate",
            'Digest realm="r", nonce="n2", algorithm=UNKNOWN, qop="auth"',
        ),
    ]

    def _bad_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, headers=all_bad_headers)

    with httpx.Client(
        transport=httpx.MockTransport(_bad_handler),
        auth=httpx.DigestAuth("alice", "secret"),
        trust_env=False,
    ) as sc:
        with pytest.raises(httpx.ProtocolError, match="SHA-512-256"):
            sc.get("https://multi.test/all-bad")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_bad_handler),
        auth=httpx.DigestAuth("alice", "secret"),
        trust_env=False,
    ) as ac:
        with pytest.raises(httpx.ProtocolError, match="SHA-512-256"):
            await ac.get("https://multi.test/all-bad")


# ---------------------------------------------------------------------------
# 3. RFC 7616 §3.4.2 `-sess` session cnonce-prime & no-qop cnonce emission
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr27a_sess_algorithm_preserves_cnonce_prime_and_no_qop_cnonce() -> None:
    realm = "sess-realm"
    nonce_1 = "sess-nonce-1"
    nonce_2 = "sess-nonce-2"
    username = "alice"
    password = "secret"

    # A. SHA-256-sess WITH qop="auth" across nc=1, nc=2 (cached), and stale=TRUE reset
    def make_sess_qop_handler(
        seen_cnonces: list[str],
    ) -> typing.Callable[[httpx.Request], httpx.Response]:
        cached_ha1: dict[str, str] = {}
        active_nonce = nonce_1

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal active_nonce
            auth = request.headers.get("Authorization")
            if auth is None or (
                request.url.path == "/stale" and active_nonce == nonce_1
            ):
                if request.url.path == "/stale":
                    active_nonce = nonce_2
                    stale_flag = "TRUE"
                else:
                    stale_flag = "false"
                return httpx.Response(
                    401,
                    headers={
                        "WWW-Authenticate": (
                            f'Digest realm="{realm}", nonce="{active_nonce}", '
                            f'qop="auth", algorithm=SHA-256-sess, stale={stale_flag}'
                        )
                    },
                )

            fields = _parse_digest_auth_header(auth)
            req_nonce = fields["nonce"][0]
            req_nc = fields["nc"][0]
            req_cnonce = fields["cnonce"][0]
            seen_cnonces.append(req_cnonce)

            if req_nc == "00000001":
                base_ha1 = _sha256(f"{username}:{realm}:{password}".encode())
                cached_ha1[req_nonce] = _sha256(
                    f"{base_ha1}:{req_nonce}:{req_cnonce}".encode()
                )
            ha1 = cached_ha1[req_nonce]
            ha2 = _sha256(f"{request.method}:{request.url.raw_path.decode()}".encode())
            expected = _sha256(
                f"{ha1}:{req_nonce}:{req_nc}:{req_cnonce}:auth:{ha2}".encode()
            )
            assert fields["response"][0] == expected
            return httpx.Response(200, text=f"{req_nonce}:{req_nc}")

        return handler

    # Deterministic distinct cnonces per call so nc=1 and nc=2 MUST differ!
    def make_deterministic_auth() -> httpx.DigestAuth:
        auth = httpx.DigestAuth(username, password)
        counter = 0

        def fake_cnonce(nonce_count: int, nonce: bytes) -> bytes:
            nonlocal counter
            counter += 1
            return f"cnonce-{nonce.decode()}-{counter:02d}".encode()

        auth._get_client_nonce = fake_cnonce  # type: ignore[method-assign]
        return auth

    sync_cnonces: list[str] = []
    with httpx.Client(
        transport=httpx.MockTransport(make_sess_qop_handler(sync_cnonces)),
        auth=make_deterministic_auth(),
        trust_env=False,
    ) as sc:
        r1 = sc.get("https://sess.test/one")
        r2 = sc.get("https://sess.test/two")
        r3 = sc.get("https://sess.test/stale")
    assert (r1.status_code, r1.text) == (200, f"{nonce_1}:00000001")
    assert (r2.status_code, r2.text) == (200, f"{nonce_1}:00000002")
    assert (r3.status_code, r3.text) == (200, f"{nonce_2}:00000001")
    # nc=1 and nc=2 used distinct per-request cnonces while keeping HA1 on cnonce-prime!
    assert sync_cnonces[0] != sync_cnonces[1]

    async_cnonces: list[str] = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(make_sess_qop_handler(async_cnonces)),
        auth=make_deterministic_auth(),
        trust_env=False,
    ) as ac:
        ar1 = await ac.get("https://sess.test/one")
        ar2 = await ac.get("https://sess.test/two")
        ar3 = await ac.get("https://sess.test/stale")
    assert (ar1.status_code, ar1.text) == (200, f"{nonce_1}:00000001")
    assert (ar2.status_code, ar2.text) == (200, f"{nonce_1}:00000002")
    assert (ar3.status_code, ar3.text) == (200, f"{nonce_2}:00000001")
    assert async_cnonces[0] != async_cnonces[1]

    # B. SHA-256-sess WITHOUT qop MUST still emit cnonce and verify on nc=1 and nc=2
    def make_sess_no_qop_handler() -> typing.Callable[[httpx.Request], httpx.Response]:
        def handler(request: httpx.Request) -> httpx.Response:
            auth = request.headers.get("Authorization")
            if auth is None:
                return httpx.Response(
                    401,
                    headers={
                        "WWW-Authenticate": (
                            f'Digest realm="{realm}", nonce="{nonce_1}", '
                            "algorithm=SHA-256-sess"
                        )
                    },
                )
            fields = _parse_digest_auth_header(auth)
            assert "qop" not in fields
            assert "nc" not in fields
            assert "cnonce" in fields
            cnonce_val = fields["cnonce"][0]
            base_ha1 = _sha256(f"{username}:{realm}:{password}".encode())
            ha1 = _sha256(f"{base_ha1}:{nonce_1}:{cnonce_val}".encode())
            ha2 = _sha256(f"{request.method}:{request.url.raw_path.decode()}".encode())
            expected = _sha256(f"{ha1}:{nonce_1}:{ha2}".encode())
            assert fields["response"][0] == expected
            return httpx.Response(200, text=cnonce_val)

        return handler

    with httpx.Client(
        transport=httpx.MockTransport(make_sess_no_qop_handler()),
        auth=make_deterministic_auth(),
        trust_env=False,
    ) as sc:
        rn1 = sc.get("https://sess-noqop.test/a")
        rn2 = sc.get("https://sess-noqop.test/b")
    assert rn1.status_code == rn2.status_code == 200
    assert rn1.text == rn2.text

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(make_sess_no_qop_handler()),
        auth=make_deterministic_auth(),
        trust_env=False,
    ) as ac:
        arn1 = await ac.get("https://sess-noqop.test/a")
        arn2 = await ac.get("https://sess-noqop.test/b")
    assert arn1.status_code == arn2.status_code == 200
    assert arn1.text == arn2.text


# ---------------------------------------------------------------------------
# 4. qop token list OWS / tabs / mixed-case selection & auth-int error contract
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr27a_qop_ows_and_fallback_parity() -> None:
    def make_qop_handler(
        qop_val: str,
    ) -> typing.Callable[[httpx.Request], httpx.Response]:
        def _handler(request: httpx.Request) -> httpx.Response:
            auth = request.headers.get("Authorization")
            if auth is None:
                return httpx.Response(
                    401,
                    headers={
                        "WWW-Authenticate": (
                            f'Digest realm="r", nonce="n1", '
                            f'qop="{qop_val}", algorithm=SHA-256'
                        )
                    },
                )
            fields = _parse_digest_auth_header(auth)
            assert fields["qop"] == ("auth", False)
            return httpx.Response(200, text="ok")

        return _handler

    for qop_val in ("\tauth-int\t,\tAUTH\t", "custom ,  auth , auth-int"):
        with httpx.Client(
            transport=httpx.MockTransport(make_qop_handler(qop_val)),
            auth=httpx.DigestAuth("alice", "secret"),
            trust_env=False,
        ) as sc:
            assert sc.get("https://qop.test/ok").status_code == 200

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(make_qop_handler(qop_val)),
            auth=httpx.DigestAuth("alice", "secret"),
            trust_env=False,
        ) as ac:
            assert (await ac.get("https://qop.test/ok")).status_code == 200

    # Pure auth-int with surrounding OWS raises NotImplementedError
    with httpx.Client(
        transport=httpx.MockTransport(make_qop_handler(" \tAUTH-INT\t ")),
        auth=httpx.DigestAuth("alice", "secret"),
        trust_env=False,
    ) as sc:
        with pytest.raises(NotImplementedError, match="auth-int"):
            sc.get("https://qop.test/int")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(make_qop_handler(" \tAUTH-INT\t ")),
        auth=httpx.DigestAuth("alice", "secret"),
        trust_env=False,
    ) as ac:
        with pytest.raises(NotImplementedError, match="auth-int"):
            await ac.get("https://qop.test/int")

    # Control characters (CRLF) inside qop MUST still raise ProtocolError
    def _crlf_qop_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401,
            headers=[
                (
                    b"WWW-Authenticate",
                    b'Digest realm="r", nonce="n1", qop="auth, bad\r\n"',
                )
            ],
        )

    with httpx.Client(
        transport=httpx.MockTransport(_crlf_qop_handler),
        auth=httpx.DigestAuth("alice", "secret"),
        trust_env=False,
    ) as sc:
        with pytest.raises(httpx.ProtocolError, match="Invalid character"):
            sc.get("https://qop.test/crlf")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_crlf_qop_handler),
        auth=httpx.DigestAuth("alice", "secret"),
        trust_env=False,
    ) as ac:
        with pytest.raises(httpx.ProtocolError, match="Invalid character"):
            await ac.get("https://qop.test/crlf")


# ---------------------------------------------------------------------------
# 5. RFC 7616 §3.4.4 charset=UTF-8 & username* (RFC 8187) handling
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr27a_charset_utf8_username_star_and_validation_parity() -> None:
    username = "Jäsøn Doe"
    password = "Secret, or not?"
    realm = "api@example.org"
    nonce = "5TsQWLVdgBehicv0tmF8xR02rB712345"
    expected_ext_val = "UTF-8''" + quote_from_bytes(
        username.encode("utf-8"), safe=b"!#$&+-.^_`|~"
    )
    assert expected_ext_val == "UTF-8''J%C3%A4s%C3%B8n%20Doe"

    def make_utf8_handler(
        charset_param: str,
    ) -> typing.Callable[[httpx.Request], httpx.Response]:
        def handler(request: httpx.Request) -> httpx.Response:
            auth = request.headers.get("Authorization")
            if auth is None:
                return httpx.Response(
                    401,
                    headers={
                        "WWW-Authenticate": (
                            f'Digest realm="{realm}", nonce="{nonce}", '
                            f'qop="auth", algorithm=SHA-256, {charset_param}'
                        )
                    },
                )
            fields = _parse_digest_auth_header(auth)
            assert "username" not in fields
            assert fields["username*"] == (expected_ext_val, False)
            ha1 = _sha256(f"{username}:{realm}:{password}".encode("utf-8"))
            ha2 = _sha256(f"{request.method}:{request.url.raw_path.decode()}".encode())
            expected = _sha256(
                f"{ha1}:{nonce}:{fields['nc'][0]}:{fields['cnonce'][0]}:auth:{ha2}".encode()
            )
            assert fields["response"][0] == expected
            return httpx.Response(200, text=fields["nc"][0])

        return handler

    for charset_param in ("charset=UTF-8", 'charset="utf-8"'):
        with httpx.Client(
            transport=httpx.MockTransport(make_utf8_handler(charset_param)),
            auth=httpx.DigestAuth(username, password),
            trust_env=False,
        ) as sc:
            r1 = sc.get("https://utf8.test/a")
            r2 = sc.get("https://utf8.test/b")
        assert (r1.status_code, r1.text) == (200, "00000001")
        assert (r2.status_code, r2.text) == (200, "00000002")

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(make_utf8_handler(charset_param)),
            auth=httpx.DigestAuth(username, password),
            trust_env=False,
        ) as ac:
            ar1 = await ac.get("https://utf8.test/a")
            ar2 = await ac.get("https://utf8.test/b")
        assert (ar1.status_code, ar1.text) == (200, "00000001")
        assert (ar2.status_code, ar2.text) == (200, "00000002")

    # ASCII username with charset=UTF-8 still uses standard quoted username="..."
    ascii_seen: list[str] = []

    def _ascii_utf8_handler(request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("Authorization")
        if auth is None:
            return httpx.Response(
                401,
                headers={
                    "WWW-Authenticate": (
                        f'Digest realm="{realm}", nonce="{nonce}", '
                        'qop="auth", algorithm=SHA-256, charset=UTF-8'
                    )
                },
            )
        ascii_seen.append(auth)
        return httpx.Response(200, text="ok")

    with httpx.Client(
        transport=httpx.MockTransport(_ascii_utf8_handler),
        auth=httpx.DigestAuth("alice", "pässwörd"),
        trust_env=False,
    ) as sc:
        assert sc.get("https://utf8.test/ascii").status_code == 200
    ascii_fields = _parse_digest_auth_header(ascii_seen[0])
    assert ascii_fields["username"] == ("alice", True)
    assert "username*" not in ascii_fields

    # Security rejections:
    # 1. Non-ASCII username WITHOUT charset=UTF-8 -> ProtocolError
    # 2. Non-ASCII username WITH charset=ISO-8859-1 -> ProtocolError
    # 3. Non-ASCII username WITH control char even with charset=UTF-8 -> ProtocolError
    # 4. Invalid raw non-UTF-8 bytes username even with charset=UTF-8 -> ProtocolError
    reject_cases: list[tuple[str | bytes, str]] = [
        (username, f'Digest realm="{realm}", nonce="{nonce}", qop="auth"'),
        (
            username,
            f'Digest realm="{realm}", nonce="{nonce}", qop="auth", charset=ISO-8859-1',
        ),
        (
            "Jäsøn\r\nDoe",
            f'Digest realm="{realm}", nonce="{nonce}", qop="auth", charset=UTF-8',
        ),
        (
            b"\xff\xfe",
            f'Digest realm="{realm}", nonce="{nonce}", qop="auth", charset=UTF-8',
        ),
    ]
    for bad_user, hdr in reject_cases:

        def _reject_handler(_request: httpx.Request, _hdr: str = hdr) -> httpx.Response:
            return httpx.Response(401, headers={"WWW-Authenticate": _hdr})

        with httpx.Client(
            transport=httpx.MockTransport(_reject_handler),
            auth=httpx.DigestAuth(bad_user, "secret"),
            trust_env=False,
        ) as sc:
            with pytest.raises(httpx.ProtocolError, match="Invalid character"):
                sc.get("https://utf8.test/reject")

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_reject_handler),
            auth=httpx.DigestAuth(bad_user, "secret"),
            trust_env=False,
        ) as ac:
            with pytest.raises(httpx.ProtocolError, match="Invalid character"):
                await ac.get("https://utf8.test/reject")
