from __future__ import annotations

import io
import random
import typing

import pytest

import httpx
from httpx._multipart import MultipartStream

# ---------------------------------------------------------------------------
# Helpers for stream-leak tracking and deterministic fuzz generation
# ---------------------------------------------------------------------------


class _LeakTracker:
    def __init__(self) -> None:
        self.created = 0
        self.closed = 0
        self.active: set[int] = set()

    def register(self, sid: int) -> None:
        self.created += 1
        self.active.add(sid)

    def close(self, sid: int) -> None:
        if sid in self.active:
            self.active.remove(sid)
            self.closed += 1

    @property
    def leaked(self) -> int:
        return len(self.active)


class _TrackedSyncBytes(httpx.SyncByteStream):
    def __init__(self, data: bytes, tracker: _LeakTracker) -> None:
        self._data = data
        self._tracker = tracker
        self._tracker.register(id(self))

    def __iter__(self) -> typing.Iterator[bytes]:
        if self._data:
            yield self._data

    def close(self) -> None:
        self._tracker.close(id(self))


def _default_port(scheme: str) -> int | None:
    return {"http": 80, "https": 443}.get(scheme)


def _expected_keep_auth(src: httpx.URL, dst: httpx.URL) -> bool:
    src_port = src.port if src.port is not None else _default_port(src.scheme)
    dst_port = dst.port if dst.port is not None else _default_port(dst.scheme)
    same_origin = (
        src.scheme == dst.scheme and src.host == dst.host and src_port == dst_port
    )
    if same_origin:
        return True
    # Direct HTTP:80 -> HTTPS:443 upgrade on exact same host preserves Authorization
    return (
        src.host == dst.host
        and src.scheme == "http"
        and src_port == 80
        and dst.scheme == "https"
        and dst_port == 443
    )


# ---------------------------------------------------------------------------
# (a) Cross-origin redirect credential stripping
# ---------------------------------------------------------------------------


CROSS_ORIGIN_AUTH_CASES: list[tuple[str, str, bool]] = [
    # Same-origin (preserve Authorization)
    ("https://origin.example.test/a", "/b", True),
    ("https://origin.example.test/a", "https://origin.example.test:443/b", True),
    ("https://origin.example.test/a", "https://ORIGIN.EXAMPLE.TEST/b", True),
    ("https://[::1]:8443/a", "https://[::1]:8443/b", True),
    # HTTP:80 -> HTTPS:443 same-host upgrade (preserve Authorization)
    ("http://origin.example.test/a", "https://origin.example.test/b", True),
    ("http://origin.example.test:80/a", "https://origin.example.test:443/b", True),
    ("http://origin.example.test/a", "https://ORIGIN.EXAMPLE.TEST/b", True),
    ("http://[::1]/a", "https://[::1]/b", True),
    # Cross-host (MUST strip Authorization)
    ("https://origin.example.test/a", "https://evil.example.test/b", False),
    ("https://origin.example.test/a", "//evil.example.test/b", False),
    (
        "https://origin.example.test/a",
        "https://origin.example.test.evil.test/b",
        False,
    ),
    # Subdomain / parent-domain redirects (MUST strip Authorization)
    ("https://origin.example.test/a", "https://sub.origin.example.test/b", False),
    ("https://sub.origin.example.test/a", "https://origin.example.test/b", False),
    # Cross-port (MUST strip Authorization)
    ("https://origin.example.test/a", "https://origin.example.test:8443/b", False),
    ("http://origin.example.test:8080/a", "http://origin.example.test:9090/b", False),
    ("http://origin.example.test/a", "https://origin.example.test:8443/b", False),
    ("http://origin.example.test:8080/a", "https://origin.example.test:8443/b", False),
    # Scheme downgrade HTTPS -> HTTP (MUST strip Authorization)
    ("https://origin.example.test/a", "http://origin.example.test/b", False),
    ("https://origin.example.test/a", "http://ORIGIN.EXAMPLE.TEST/b", False),
    ("https://[::1]/a", "http://[::1]/b", False),
    # IPv6 cross-host / cross-port (MUST strip Authorization)
    ("https://[::1]:8443/a", "https://[::1]:9443/b", False),
    ("https://[::1]:8443/a", "https://[::2]:8443/b", False),
    ("https://[::1]/a", "https://[2001:db8::1]/b", False),
]


@pytest.mark.anyio
@pytest.mark.parametrize("start_url,location,keep_auth", CROSS_ORIGIN_AUTH_CASES)
async def test_cross_origin_redirect_authorization_stripping(
    start_url: str, location: str, keep_auth: bool
) -> None:
    secret_header = "Bearer super-secret-token-xyz"

    def make_handler(
        seen: list[tuple[str, str | None, str | None]],
    ) -> typing.Callable[[httpx.Request], httpx.Response]:
        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(
                (
                    str(request.url),
                    request.headers.get("Authorization"),
                    request.headers.get("Host"),
                )
            )
            if len(seen) == 1:
                return httpx.Response(302, headers={"Location": location})
            return httpx.Response(200, text="ok")

        return handler

    sync_seen: list[tuple[str, str | None, str | None]] = []
    with httpx.Client(
        transport=httpx.MockTransport(make_handler(sync_seen)),
        follow_redirects=True,
    ) as sync_client:
        sync_client.get(start_url, headers={"Authorization": secret_header})

    async_seen: list[tuple[str, str | None, str | None]] = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(make_handler(async_seen)),
        follow_redirects=True,
    ) as async_client:
        await async_client.get(start_url, headers={"Authorization": secret_header})

    assert sync_seen == async_seen
    assert len(sync_seen) == 2
    assert sync_seen[0][1] == secret_header
    expected_auth = secret_header if keep_auth else None
    assert sync_seen[1][1] == expected_auth
    # Host header MUST always match destination netloc
    dst_url = httpx.URL(sync_seen[1][0])
    assert sync_seen[1][2] == dst_url.netloc.decode("ascii")


def test_cross_origin_redirect_chain_does_not_resurrect_stripped_auth() -> None:
    """Origin A -> B (strips Auth) -> A MUST NOT resurrect Authorization."""
    seen: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url), request.headers.get("Authorization")))
        if len(seen) == 1:
            return httpx.Response(
                302, headers={"Location": "https://other.example.test/bounce"}
            )
        if len(seen) == 2:
            return httpx.Response(
                302, headers={"Location": "https://origin.example.test/back"}
            )
        return httpx.Response(200, text="done")

    with httpx.Client(
        transport=httpx.MockTransport(handler), follow_redirects=True
    ) as client:
        client.get(
            "https://origin.example.test/start",
            headers={"Authorization": "Bearer secret"},
        )

    assert seen == [
        ("https://origin.example.test/start", "Bearer secret"),
        ("https://other.example.test/bounce", None),
        ("https://origin.example.test/back", None),
    ]


@pytest.mark.parametrize(
    "start_url,location,expect_auth,expect_userinfo",
    [
        (
            "https://alice:s3cr3t@origin.example.test/a",
            "https://evil.example.test/b",
            False,
            False,
        ),
        (
            "https://alice:s3cr3t@origin.example.test/a",
            "//evil.example.test/b",
            False,
            False,
        ),
        (
            "https://alice:s3cr3t@origin.example.test/a",
            "http://origin.example.test/b",
            False,
            False,
        ),
        (
            "https://alice:s3cr3t@origin.example.test/a",
            "https://origin.example.test:8443/b",
            False,
            False,
        ),
        (
            "https://alice:s3cr3t@origin.example.test/a",
            "https://sub.origin.example.test/b",
            False,
            False,
        ),
        (
            "https://alice:s3cr3t@origin.example.test/a",
            "/same-origin",
            True,
            True,
        ),
        (
            "http://alice:s3cr3t@origin.example.test/a",
            "https://origin.example.test/b",
            True,
            False,
        ),
    ],
)
def test_cross_origin_redirect_url_userinfo_stripping(
    start_url: str, location: str, expect_auth: bool, expect_userinfo: bool
) -> None:
    seen: list[tuple[httpx.URL, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url, request.headers.get("Authorization")))
        if len(seen) == 1:
            return httpx.Response(302, headers={"Location": location})
        return httpx.Response(200)

    with httpx.Client(
        transport=httpx.MockTransport(handler), follow_redirects=True
    ) as client:
        client.get(start_url)

    assert len(seen) == 2
    assert seen[0][1] is not None and seen[0][1].startswith("Basic ")
    dst_url, dst_auth = seen[1]
    assert (dst_auth is not None) is expect_auth
    assert bool(dst_url.userinfo) is expect_userinfo
    if not expect_userinfo:
        assert "s3cr3t" not in str(dst_url)


def test_cross_origin_redirect_cookie_isolation() -> None:
    # 1. Explicit Cookie request header MUST be stripped on redirects
    seen_raw: list[tuple[str, str | None]] = []

    def raw_handler(request: httpx.Request) -> httpx.Response:
        seen_raw.append((str(request.url), request.headers.get("Cookie")))
        if len(seen_raw) == 1:
            return httpx.Response(
                302, headers={"Location": "https://other.example.test/landing"}
            )
        return httpx.Response(200)

    with httpx.Client(
        transport=httpx.MockTransport(raw_handler), follow_redirects=True
    ) as client:
        client.get(
            "https://origin.example.test/start", headers={"Cookie": "sid=raw-secret"}
        )
    assert seen_raw == [
        ("https://origin.example.test/start", "sid=raw-secret"),
        ("https://other.example.test/landing", None),
    ]

    # 2. Set-Cookie from origin MUST NOT leak to an unrelated cross-domain target,
    #    and MUST be forwarded on same-origin redirects.
    #    (Note: Host-only Set-Cookie leaking to subdomains via DefaultCookiePolicy
    #    is a cataloged upstream finding reported separately.)
    seen_cross: list[tuple[str, str | None]] = []

    def cross_sc_handler(request: httpx.Request) -> httpx.Response:
        seen_cross.append((str(request.url), request.headers.get("Cookie")))
        if len(seen_cross) == 1:
            return httpx.Response(
                302,
                headers={
                    "Location": "https://other.example.test/landing",
                    "Set-Cookie": "sid=origin-secret; Path=/",
                },
            )
        return httpx.Response(200)

    with httpx.Client(
        transport=httpx.MockTransport(cross_sc_handler), follow_redirects=True
    ) as client:
        client.get("https://origin.example.test/start")
    assert seen_cross[1][1] is None

    seen_same: list[tuple[str, str | None]] = []

    def same_sc_handler(request: httpx.Request) -> httpx.Response:
        seen_same.append((str(request.url), request.headers.get("Cookie")))
        if len(seen_same) == 1:
            return httpx.Response(
                302,
                headers={
                    "Location": "https://origin.example.test/next",
                    "Set-Cookie": "sid=origin-secret; Path=/",
                },
            )
        return httpx.Response(200)

    with httpx.Client(
        transport=httpx.MockTransport(same_sc_handler), follow_redirects=True
    ) as client:
        client.get("https://origin.example.test/start")
    assert seen_same[1][1] == "sid=origin-secret"

    # 3. Secure Set-Cookie MUST NOT leak on HTTPS -> HTTP downgrade
    seen_downgrade: list[tuple[str, str | None]] = []

    def downgrade_handler(request: httpx.Request) -> httpx.Response:
        seen_downgrade.append((str(request.url), request.headers.get("Cookie")))
        if len(seen_downgrade) == 1:
            return httpx.Response(
                302,
                headers={
                    "Location": "http://origin.example.test/plain",
                    "Set-Cookie": "sec_tok=topsecret; Path=/; Secure",
                },
            )
        return httpx.Response(200)

    with httpx.Client(
        transport=httpx.MockTransport(downgrade_handler), follow_redirects=True
    ) as client:
        client.get("https://origin.example.test/tls")
    assert seen_downgrade[1][1] is None


def test_fuzz_cross_origin_redirect_matrix() -> None:
    """Seeded deterministic fuzzer over 150 random cross/same-origin redirect pairs."""
    rng = random.Random(20261127)
    schemes = ["http", "https"]
    hosts = [
        "alpha.example.test",
        "ALPHA.EXAMPLE.TEST",
        "sub.alpha.example.test",
        "beta.example.test",
        "127.0.0.1",
        "127.0.0.2",
        "[::1]",
        "[2001:db8::1]",
        "müller.example.test",
        "xn--mller-kva.example.test",
    ]
    ports: list[int | None] = [None, 80, 443, 8080, 8443]

    def build_origin(scheme: str, host: str, port: int | None, path: str) -> str:
        port_part = f":{port}" if port is not None else ""
        return f"{scheme}://{host}{port_part}{path}"

    for i in range(150):
        src_str = build_origin(
            rng.choice(schemes), rng.choice(hosts), rng.choice(ports), f"/src/{i}"
        )
        dst_str = build_origin(
            rng.choice(schemes), rng.choice(hosts), rng.choice(ports), f"/dst/{i}"
        )
        src_url = httpx.URL(src_str)
        dst_url = httpx.URL(dst_str)
        expected_keep = _expected_keep_auth(src_url, dst_url)

        seen: list[tuple[httpx.URL, str | None, str | None]] = []

        def handler(
            request: httpx.Request,
            _seen: list[tuple[httpx.URL, str | None, str | None]] = seen,
            _dst: str = dst_str,
        ) -> httpx.Response:
            _seen.append(
                (
                    request.url,
                    request.headers.get("Authorization"),
                    request.headers.get("Host"),
                )
            )
            if len(_seen) == 1:
                return httpx.Response(
                    302, headers=[(b"Location", _dst.encode("utf-8"))]
                )
            return httpx.Response(200)

        with httpx.Client(
            transport=httpx.MockTransport(handler), follow_redirects=True
        ) as client:
            client.get(src_str, headers={"Authorization": f"Bearer tok-{i}"})

        assert len(seen) == 2
        got_url, got_auth, got_host = seen[1]
        if expected_keep:
            assert got_auth == f"Bearer tok-{i}", (
                f"Expected auth kept: {src_str} -> {dst_str}"
            )
        else:
            assert got_auth is None, (
                f"Auth leaked across origin: {src_str} -> {dst_str}"
            )
        assert got_host == got_url.netloc.decode("ascii")


# ---------------------------------------------------------------------------
# (b) Malformed URLs, Location headers, and copy_with injection (CVE-2021-41945)
# ---------------------------------------------------------------------------


def test_url_rejects_all_ascii_control_characters_and_crlf() -> None:
    control_chars = [chr(c) for c in range(0x20)] + [chr(0x7F)]
    templates = [
        "https://example.test/{c}path",
        "https://example.test/path?k=v{c}2",
        "https://example.test/path#frag{c}x",
        "https://user{c}:pass@example.test/",
        "https://ex{c}ample.test/",
    ]
    for ch in control_chars:
        for tmpl in templates:
            bad = tmpl.format(c=ch)
            with pytest.raises(httpx.InvalidURL):
                httpx.URL(bad)

    # CRLF and NUL in Location headers MUST raise RemoteProtocolError with .request
    bad_locations = [
        "https://example.test/ok\r\nX-Injected: evil",
        "https://example.test/ok\nX-Injected: evil",
        "https://example.test/ok\rX-Injected: evil",
        "https://example.test/ok\x00null",
        "/relative/\x7fdel",
        "/relative/\t/tab",
    ]
    for loc in bad_locations:
        tracker = _LeakTracker()

        class _BadLocTransport(httpx.BaseTransport):
            def __init__(self, location_val: str, t: _LeakTracker) -> None:
                self._loc = location_val
                self._t = t

            def handle_request(self, request: httpx.Request) -> httpx.Response:
                return httpx.Response(
                    302,
                    headers=[(b"Location", self._loc.encode("latin-1"))],
                    stream=_TrackedSyncBytes(b"redirect", self._t),
                )

        with httpx.Client(
            transport=_BadLocTransport(loc, tracker), follow_redirects=True
        ) as client:
            with pytest.raises(httpx.RemoteProtocolError) as exc_info:
                client.get("https://origin.example.test/start")
            assert (
                str(exc_info.value.request.url) == "https://origin.example.test/start"
            )
        assert tracker.leaked == 0


def test_url_length_boundary_and_oversized_rejection() -> None:
    prefix = "https://example.test/"
    exact_max = prefix + ("a" * (65536 - len(prefix)))
    assert len(exact_max) == 65536
    url = httpx.URL(exact_max)
    assert len(str(url)) == 65536

    over_max = exact_max + "a"
    assert len(over_max) == 65537
    with pytest.raises(httpx.InvalidURL):
        httpx.URL(over_max)

    # Oversized component via copy_with
    base = httpx.URL("https://example.test/")
    with pytest.raises(httpx.InvalidURL):
        base.copy_with(path="/" + "x" * 65536)
    with pytest.raises(httpx.InvalidURL):
        base.copy_with(query=b"q=" + b"x" * 65535)
    with pytest.raises(httpx.InvalidURL):
        base.copy_with(fragment="f" * 65537)

    # Oversized Location header in redirect raises RemoteProtocolError
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": over_max})

    with httpx.Client(
        transport=httpx.MockTransport(handler), follow_redirects=True
    ) as client:
        with pytest.raises(httpx.RemoteProtocolError):
            client.get("https://example.test/start")


def test_url_userinfo_at_confusion_and_invalid_ip_or_idna() -> None:
    # '@' confusion: authority MUST resolve host to rightmost '@'-delimited host
    # and percent-encode any '@' within userinfo so only one raw '@' remains.
    confusion_cases = [
        ("https://trusted.example.test@evil.example.test/path", "evil.example.test"),
        ("https://a@b@c@evil.example.test/path", "evil.example.test"),
        (
            "https://user:pass@trusted.example.test:443@evil.example.test/p",
            "evil.example.test",
        ),
    ]
    for raw, expected_host in confusion_cases:
        parsed = httpx.URL(raw)
        assert parsed.host == expected_host
        authority_part = str(parsed).split("://", 1)[1].split("/", 1)[0]
        assert authority_part.count("@") == 1

    # Invalid IPv4, IPv6, and IDNA hosts MUST raise InvalidURL
    invalid_urls = [
        "http://256.0.0.1/",
        "http://999.999.999.999/",
        "http://1.2.3.04/",
        "http://01.2.3.4/",
        "http://[::1/",
        "http://[gggg::1]/",
        "http://[1:2:3:4:5:6:7:8:9]/",
        "http://[::1::2]/",
        "http://[not-ipv6]/",
        "http://[::1]:abc/",
        "http://example.test:notaport/",
        "http://example.test:80:90/",
        "http://\u3002\u3002/",
        "http://-badlabel.ü.example/",
        "http://" + ("ü" * 64) + ".example/",
    ]
    for bad in invalid_urls:
        with pytest.raises(httpx.InvalidURL, match=".*"):
            httpx.URL(bad)


def test_url_copy_with_injection_vectors_cve_2021_41945() -> None:
    """Verify CVE-2021-41945 & component injection defenses in URL.copy_with."""
    base = httpx.URL("https://trusted.example.test/api/v1")

    # Component injections that MUST raise InvalidURL
    rejected_kwargs: list[dict[str, typing.Any]] = [
        {"scheme": "http://evil.test?"},
        {"scheme": "https\r\n"},
        {"scheme": "123invalid"},
        {"path": "relative-without-slash"},
        {"path": "/ok?injected=1"},
        {"path": "/ok#injected"},
        {"path": "/ok\r\nX-Evil: 1"},
        {"query": b"a=1#injected"},
        {"query": b"a=1\r\nX-Evil: 1"},
        {"raw_path": b"noslash"},
        {"raw_path": b"/ok#injected"},
        {"raw_path": b"/ok\r\nX-Evil: 1"},
        {"userinfo": b"a@evil.test"},
        {"userinfo": b"user:pass\r\n"},
        {"fragment": "ok\r\nX-Evil: 1"},
        {"host": "evil.test:8080"},
        {"host": "evil.test\r\n"},
        {"netloc": b"evil.test:notaport"},
    ]
    for kwargs in rejected_kwargs:
        with pytest.raises(httpx.InvalidURL):
            base.copy_with(**kwargs)

    # Host injection strings containing '/', '?', '#', '@' MUST NOT escape host boundary
    for hostile_host in (
        "evil.test/steal",
        "user@evil.test",
        "evil.test?x=1",
        "evil.test#frag",
    ):
        mutated = base.copy_with(host=hostile_host)
        assert mutated.path == "/api/v1"
        assert mutated.query == b""
        assert mutated.fragment == ""
        assert mutated.userinfo == b""
        assert "/" not in mutated.raw_host.decode("ascii")
        assert "?" not in mutated.raw_host.decode("ascii")
        assert "#" not in mutated.raw_host.decode("ascii")
        assert "@" not in mutated.raw_host.decode("ascii")


def test_fuzz_url_parser_and_redirect_locations() -> None:
    """Seeded fuzzer over 350 adversarial URLs and 81 hostile Location headers."""
    rng = random.Random(2026112701)
    alphabet = list(
        "abcdefghijklmnopqrstuvwxyz0123456789.:/@?#[]%+-_~"
        '\r\n\t\x00\x1f\x7f <>"`\\{}|^ü中'
    )
    prefixes = [
        "http://",
        "https://",
        "HTTP://",
        "//",
        "/",
        "",
        "http://user:pass@",
        "https://[::1]:8080/",
    ]

    for _ in range(350):
        prefix = rng.choice(prefixes)
        body = "".join(rng.choices(alphabet, k=rng.randint(0, 64)))
        candidate = prefix + body
        try:
            u = httpx.URL(candidate)
        except httpx.InvalidURL:
            continue
        rendered = str(u)
        # Invariant 1: Canonical URL MUST NEVER contain ASCII control characters
        assert not any(c.isascii() and not c.isprintable() for c in rendered)
        # Invariant 2: Scheme MUST be lowercased
        assert u.scheme == u.scheme.lower()
        # Invariant 3: Accessing host/byte/structural properties & repr MUST NOT crash
        _ = (
            u.host,
            u.raw_scheme,
            u.raw_host,
            u.raw_path,
            u.netloc,
            u.query,
            u.fragment,
            repr(u),
        )

    # Hostile Location header fuzzing with stream-leak enforcement
    hostile_locations: list[str] = [
        "http://evil.test/\r\nX-Hdr: 1",
        "http://evil.test/\x00",
        "http://[::1",
        "http://256.256.256.256/",
        "http://example.test:badport/",
        "http:relative-no-slash",
        "mailto:user@example.test",
        "https://xn--/",
        "http://" + "a" * 70000,
    ]
    for _ in range(72):
        frag = "".join(rng.choices(alphabet, k=rng.randint(1, 48)))
        hostile_locations.append(
            rng.choice(["http://", "https://", "/", "//", ""]) + frag
        )

    for loc in hostile_locations:
        tracker = _LeakTracker()

        class _LocFuzzTransport(httpx.BaseTransport):
            def __init__(self, target_loc: str, t: _LeakTracker) -> None:
                self._loc = target_loc
                self._t = t
                self._calls = 0

            def handle_request(self, request: httpx.Request) -> httpx.Response:
                self._calls += 1
                if self._calls == 1:
                    return httpx.Response(
                        302,
                        headers=[(b"Location", self._loc.encode("utf-8"))],
                        stream=_TrackedSyncBytes(b"redir", self._t),
                    )
                return httpx.Response(200, stream=_TrackedSyncBytes(b"ok", self._t))

        with httpx.Client(
            transport=_LocFuzzTransport(loc, tracker),
            follow_redirects=True,
            max_redirects=2,
        ) as client:
            try:
                resp = client.get("https://origin.example.test/start")
                # If redirect succeeded, resulting URL must have zero control chars
                assert not any(
                    c.isascii() and not c.isprintable() for c in str(resp.url)
                )
            except (httpx.RemoteProtocolError, httpx.TooManyRedirects):
                pass
        assert tracker.leaked == 0, f"Stream leaked on Location={loc!r}"


# ---------------------------------------------------------------------------
# (c) DigestAuth hostile WWW-Authenticate challenges & malformed headers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_header",
    [
        "Digest ",
        'Digest realm="only-realm"',
        'Digest nonce="only-nonce"',
        'Digest realm="r", nonce="n", qop="bogus"',
        'Digest realm="r", nonce="n", qop=""',
        'Digest realm="r", nonce="n", qop="auth-int, bogus"',
    ],
)
def test_digest_auth_rejects_malformed_challenges_with_protocol_error(
    bad_header: str,
) -> None:
    tracker = _LeakTracker()

    class _ChallengeTransport(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                401,
                headers={"WWW-Authenticate": bad_header},
                stream=_TrackedSyncBytes(b"denied", tracker),
            )

    with httpx.Client(
        transport=_ChallengeTransport(), auth=httpx.DigestAuth("user", "pass")
    ) as client:
        with pytest.raises(httpx.ProtocolError) as exc_info:
            client.get("https://digest.example.test/resource")
        assert str(exc_info.value.request.url) == "https://digest.example.test/resource"
    assert tracker.leaked == 0


def test_digest_auth_supported_algorithms_and_non_digest_passthrough() -> None:
    # Non-Digest 401 responses MUST return 401 without crashing or retrying
    for non_digest in ('Basic realm="x"', 'Bearer error="invalid_token"', ""):
        calls = 0

        def passthrough(
            _request: httpx.Request, _hdr: str = non_digest
        ) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(401, headers={"WWW-Authenticate": _hdr})

        with httpx.Client(
            transport=httpx.MockTransport(passthrough),
            auth=httpx.DigestAuth("u", "p"),
        ) as client:
            resp = client.get("https://digest.example.test/non-digest")
        assert resp.status_code == 401
        assert calls == 1

    # All RFC 7616 supported algorithms MUST produce valid Digest retries
    algorithms = [
        "MD5",
        "MD5-SESS",
        "SHA",
        "SHA-SESS",
        "SHA-256",
        "SHA-256-SESS",
        "SHA-512",
        "SHA-512-SESS",
    ]
    for algo in algorithms:
        seen_auth: list[str] = []

        def algo_handler(
            request: httpx.Request,
            _algo: str = algo,
            _seen: list[str] = seen_auth,
        ) -> httpx.Response:
            auth_hdr = request.headers.get("Authorization")
            if auth_hdr is None:
                return httpx.Response(
                    401,
                    headers=[
                        ("WWW-Authenticate", 'Basic realm="ignored"'),
                        (
                            "WWW-Authenticate",
                            (
                                'Digest realm="r", nonce="n123", '
                                f'qop="auth", algorithm={_algo}'
                            ),
                        ),
                    ],
                )
            _seen.append(auth_hdr)
            return httpx.Response(200)

        with httpx.Client(
            transport=httpx.MockTransport(algo_handler),
            auth=httpx.DigestAuth("alice", "secret"),
        ) as client:
            resp = client.get("https://digest.example.test/algo")
        assert resp.status_code == 200
        assert len(seen_auth) == 1
        assert f"algorithm={algo}" in seen_auth[0]


def test_fuzz_digest_auth_hostile_www_authenticate_challenges() -> None:
    """Seeded deterministic fuzzer over 200 hostile WWW-Authenticate headers."""
    rng = random.Random(2026112702)
    targeted_hostile = [
        "Digest garbage",
        "Digest , , ,",
        "Digest realm=, nonce=abc",
        'Digest realm="a", nonce="b", algorithm="UNKNOWN-HASH"',
        'Digest REALM="a", NONCE="b"',
        'Digest realm="unclosed, nonce="b"',
        'Digest realm="a", nonce="b", qop="auth-int"',
        'Digest realm="a", nonce="b", qop=" auth , auth-int "',
        'Digest realm="", nonce=""',
        'Digest realm="a", nonce="' + ("x" * 4096) + '"',
        "Digest " + (", ".join(f'k{i}="v{i}"' for i in range(100))),
        'Basic realm="x", Digest realm="a", nonce="b"',
        "Digest =",
        "Digest ===",
        'Digest realm="a\\",b", nonce="c"',
    ]

    tokens = [
        "realm",
        "nonce",
        "opaque",
        "qop",
        "algorithm",
        "stale",
        "domain",
        "=",
        ",",
        '"',
        " ",
        "auth",
        "auth-int",
        "MD5",
        "SHA-256",
        "BOGUS",
        "\\",
        "abc",
        "",
    ]
    fuzzed = list(targeted_hostile)
    for _ in range(200 - len(targeted_hostile)):
        prefix = rng.choice(["Digest ", "digest ", "DIGEST ", "Basic ", ""])
        body = "".join(rng.choices(tokens, k=rng.randint(0, 24)))
        fuzzed.append(prefix + body)

    for header_val in fuzzed:
        tracker = _LeakTracker()

        class _HostileDigestTransport(httpx.BaseTransport):
            def __init__(self, hv: str, t: _LeakTracker) -> None:
                self._hv = hv
                self._t = t
                self._calls = 0

            def handle_request(self, request: httpx.Request) -> httpx.Response:
                self._calls += 1
                if self._calls == 1:
                    return httpx.Response(
                        401,
                        headers=[(b"WWW-Authenticate", self._hv.encode("latin-1"))],
                        stream=_TrackedSyncBytes(b"401-body", self._t),
                    )
                return httpx.Response(200, stream=_TrackedSyncBytes(b"ok", self._t))

        with httpx.Client(
            transport=_HostileDigestTransport(header_val, tracker),
            auth=httpx.DigestAuth("u", "p"),
        ) as client:
            try:
                resp = client.get("https://digest.example.test/fuzz")
                assert resp.status_code in (200, 401)
            except (
                httpx.ProtocolError,
                # TODO(PR-2): Remove ValueError/IndexError/KeyError once DigestAuth
                # parser hardening wraps all malformed challenges in ProtocolError.
                ValueError,
                IndexError,
                KeyError,
                NotImplementedError,
            ):
                pass
        assert tracker.leaked == 0, f"Stream leaked on WWW-Authenticate={header_val!r}"


# ---------------------------------------------------------------------------
# (d) Headers case-insensitivity, multi-value joining, redaction & Multipart escaping
# ---------------------------------------------------------------------------


def test_headers_case_insensitivity_multivalue_and_sensitive_redaction() -> None:
    rng = random.Random(2026112703)

    def random_case(s: str) -> str:
        return "".join(ch.upper() if rng.random() < 0.5 else ch.lower() for ch in s)

    # Randomized casing invariants across 50 trials
    for i in range(50):
        k1 = random_case("X-Custom-Header")
        k2 = random_case("X-Custom-Header")
        k3 = random_case("X-Other-Header")
        h = httpx.Headers([(k1, f"v1-{i}"), (k2, f"v2-{i}"), (k3, "a, b, c")])

        probe_key = random_case("x-custom-header")
        assert probe_key in h
        assert h[probe_key] == f"v1-{i}, v2-{i}"
        assert h.get_list(probe_key) == [f"v1-{i}", f"v2-{i}"]
        assert h.get_list(random_case("x-other-header"), split_commas=True) == [
            "a",
            "b",
            "c",
        ]

        # Overwrite collapses duplicates and keeps order
        h[random_case("x-custom-header")] = "replaced"
        assert h.get_list("x-custom-header") == ["replaced"]
        assert list(h.keys()) == ["x-custom-header", "x-other-header"]

        # Deletion removes case-insensitively
        del h[random_case("x-custom-header")]
        assert "x-custom-header" not in h

    # Sensitive header redaction in repr() across all casings & duplicate-key list repr
    secret = "s3cr3t-bearer-token-987654"
    for sensitive in ("Authorization", "Proxy-Authorization"):
        for _ in range(10):
            key_var = random_case(sensitive)
            h_single = httpx.Headers({key_var: secret, "X-Public": "visible"})
            r_single = repr(h_single)
            assert secret not in r_single
            assert "[secure]" in r_single
            assert "visible" in r_single

            h_multi = httpx.Headers(
                [(key_var, secret), (key_var.swapcase(), secret + "-2")]
            )
            r_multi = repr(h_multi)
            assert secret not in r_multi
            assert r_multi.count("[secure]") == 2

    # URL.__repr__ password redaction
    secret_pw = "mySuperSecretPass42"
    u = httpx.URL(f"https://alice:{secret_pw}@example.test/private")
    assert secret_pw not in repr(u)
    assert "[secure]" in repr(u)


def test_multipart_escaping_against_quote_and_crlf_injection() -> None:
    """Verify DataField & FileField escaping blocks header/quote/CRLF injection."""
    rng = random.Random(2026112704)
    adversarial_strings = [
        "normal.txt",
        'quote"injected.txt',
        'evil"; filename="override.exe',
        "crlf\r\nX-Injected: pwned\r\n\r\nbody",
        "lf\nX-Injected: pwned",
        "cr\rX-Injected: pwned",
        "nul\x00byte.bin",
        'backslash\\quote\\".txt',
        "all-c0-" + "".join(chr(c) for c in range(0x20) if c != 0x1B),
        'unicode-café-日本語-"quoted"\r\n.txt',
    ]

    # Add 120 seeded fuzzed adversarial names/filenames
    fuzz_chars = list('abc123._-"\r\n\t\x00\x0b\x0c\x1f\\;:=()<>é日')
    for _ in range(120):
        adversarial_strings.append(
            "f_" + "".join(rng.choices(fuzz_chars, k=rng.randint(1, 32)))
        )

    boundary = b"lab-sec-boundary-999"
    for idx, hostile in enumerate(adversarial_strings):
        stream = MultipartStream(
            data={hostile: f"val-{idx}"},
            files={
                hostile: (
                    hostile,
                    io.BytesIO(b"file-bytes"),
                    "application/octet-stream",
                )
            },
            boundary=boundary,
        )
        headers = stream.get_headers()
        body = b"".join(stream)
        assert int(headers["Content-Length"]) == len(body)

        # Split multipart body by boundary and inspect every part's header block
        parts = body.split(b"--" + boundary)
        # First item is empty before opening boundary, last is b"--\r\n"
        content_parts = parts[1:-1]
        assert len(content_parts) == 2

        for part_idx, raw_part in enumerate(content_parts):
            assert raw_part.startswith(b"\r\n")
            header_block, sep, _part_body = raw_part[2:].partition(b"\r\n\r\n")
            assert sep == b"\r\n\r\n"
            header_lines = header_block.split(b"\r\n")

            # Data part has exactly 1 header (Content-Disposition);
            # File part has exactly 2 headers (Content-Disposition + Content-Type).
            expected_header_count = 1 if part_idx == 0 else 2
            assert len(header_lines) == expected_header_count, (
                f"Header injection detected for {hostile!r}: {header_lines!r}"
            )
            cd_line = header_lines[0]
            assert cd_line.startswith(b"Content-Disposition: form-data; ")
            assert b"\r" not in cd_line
            assert b"\n" not in cd_line
            assert b"\x00" not in cd_line

            # Exactly 2 double-quotes in DataField (name="...") and 4 in FileField
            # (name="..."; filename="...") — proves zero unescaped quote breakout!
            expected_quotes = 2 if part_idx == 0 else 4
            assert cd_line.count(b'"') == expected_quotes, (
                f"Quote breakout detected for {hostile!r}: {cd_line!r}"
            )
