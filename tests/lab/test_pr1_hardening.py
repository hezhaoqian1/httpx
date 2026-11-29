from __future__ import annotations

import io
import tempfile
import typing

import pytest

import httpx
from httpx._client import _is_https_redirect, _same_origin

# ---------------------------------------------------------------------------
# Helpers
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
    def __init__(self, tracker: _StreamTracker) -> None:
        self._tracker = tracker
        self._tracker.register(id(self))

    def __iter__(self) -> typing.Iterator[bytes]:
        raise AssertionError("stream should not be consumed")  # pragma: no cover
        yield b""  # pragma: no cover

    def close(self) -> None:
        self._tracker.mark_closed(id(self))


class _TrackedAsyncStream(httpx.AsyncByteStream):
    def __init__(self, tracker: _StreamTracker) -> None:
        self._tracker = tracker
        self._tracker.register(id(self))

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        raise AssertionError("stream should not be consumed")  # pragma: no cover
        yield b""  # pragma: no cover

    async def aclose(self) -> None:
        self._tracker.mark_closed(id(self))


# ---------------------------------------------------------------------------
# 1. Cross-Origin & Upgrade Redirect Proxy-Authorization Stripping
# ---------------------------------------------------------------------------


PROXY_AUTH_REDIRECT_CASES: list[tuple[str, str, bool, bool]] = [
    # (start_url, location, keep_authorization, keep_proxy_authorization)
    # Cross-host: strips BOTH Authorization and Proxy-Authorization
    ("https://a.test/1", "https://b.test/2", False, False),
    ("https://a.test/1", "//b.test/2", False, False),
    # Direct HTTP:80 -> HTTPS:443 same-host upgrade:
    # keeps Authorization, MUST strip Proxy-Authorization
    ("http://a.test/1", "https://a.test/2", True, False),
    ("http://a.test:80/1", "https://a.test:443/2", True, False),
    ("http://A.TEST/1", "https://a.test/2", True, False),
    # HTTPS -> HTTP downgrade: strips BOTH
    ("https://a.test/1", "http://a.test/2", False, False),
    # Cross-port: strips BOTH
    ("https://a.test:8443/1", "https://a.test:9443/2", False, False),
    ("http://a.test:8080/1", "https://a.test:8443/2", False, False),
    # Same-origin: preserves BOTH
    ("https://a.test/1", "https://a.test/2", True, True),
    ("https://a.test/1", "/2", True, True),
    ("HTTPS://A.TEST:443/1", "https://a.test/2", True, True),
    ("https://müller.test/1", "https://xn--mller-kva.test/2", True, True),
]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "start_url,location,keep_auth,keep_proxy_auth", PROXY_AUTH_REDIRECT_CASES
)
async def test_pr1_redirect_proxy_authorization_stripping_sync_and_async(
    start_url: str,
    location: str,
    keep_auth: bool,
    keep_proxy_auth: bool,
) -> None:
    auth_val = "Bearer origin-token"
    proxy_auth_val = "Basic cHJveHk6c2VjcmV0"

    def make_handler(
        seen: list[tuple[str, str | None, str | None]],
    ) -> typing.Callable[[httpx.Request], httpx.Response]:
        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(
                (
                    str(request.url),
                    request.headers.get("Authorization"),
                    request.headers.get("Proxy-Authorization"),
                )
            )
            if len(seen) == 1:
                return httpx.Response(302, headers={"Location": location})
            return httpx.Response(200, text="ok")

        return handler

    req_headers = {
        "Authorization": auth_val,
        "Proxy-Authorization": proxy_auth_val,
    }

    sync_seen: list[tuple[str, str | None, str | None]] = []
    with httpx.Client(
        transport=httpx.MockTransport(make_handler(sync_seen)),
        follow_redirects=True,
    ) as sync_client:
        sync_client.get(start_url, headers=req_headers)

    async_seen: list[tuple[str, str | None, str | None]] = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(make_handler(async_seen)),
        follow_redirects=True,
    ) as async_client:
        await async_client.get(start_url, headers=req_headers)

    assert sync_seen == async_seen
    assert len(sync_seen) == 2
    assert sync_seen[0][1] == auth_val
    assert sync_seen[0][2] == proxy_auth_val
    assert sync_seen[1][1] == (auth_val if keep_auth else None)
    assert sync_seen[1][2] == (proxy_auth_val if keep_proxy_auth else None)


@pytest.mark.anyio
async def test_pr1_empty_host_redirect_strips_credentials() -> None:
    """Hostless HTTP -> HTTPS redirects MUST NOT be treated as HTTPS upgrades."""
    auth_val = "Bearer secret"
    proxy_auth_val = "Basic cHJveHk6cGFzcw=="

    def make_handler(
        seen: list[tuple[str, str | None, str | None]],
    ) -> typing.Callable[[httpx.Request], httpx.Response]:
        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(
                (
                    str(request.url),
                    request.headers.get("Authorization"),
                    request.headers.get("Proxy-Authorization"),
                )
            )
            if len(seen) == 1:
                return httpx.Response(302, headers={"Location": "https:/b"})
            return httpx.Response(200, text="ok")

        return handler

    sync_seen: list[tuple[str, str | None, str | None]] = []
    with httpx.Client(
        transport=httpx.MockTransport(make_handler(sync_seen)),
        follow_redirects=True,
    ) as sync_client:
        sync_req = httpx.Request(
            "GET",
            "http:/a",
            headers={
                "Authorization": auth_val,
                "Proxy-Authorization": proxy_auth_val,
            },
        )
        sync_client.send(sync_req)

    async_seen: list[tuple[str, str | None, str | None]] = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(make_handler(async_seen)),
        follow_redirects=True,
    ) as async_client:
        async_req = httpx.Request(
            "GET",
            "http:/a",
            headers={
                "Authorization": auth_val,
                "Proxy-Authorization": proxy_auth_val,
            },
        )
        await async_client.send(async_req)

    assert (
        sync_seen
        == async_seen
        == [
            ("http:/a", auth_val, proxy_auth_val),
            ("https:/b", None, None),
        ]
    )
    assert _is_https_redirect(httpx.URL("http://"), httpx.URL("https://")) is False
    assert _same_origin(httpx.URL("http://"), httpx.URL("http://")) is False


# ---------------------------------------------------------------------------
# 2. Malformed Location Redirect Wrapping (Sync & Async + Zero Stream Leaks)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize(
    "start_url,bad_location",
    [
        ("https://origin.test/start", "http:relative"),
        ("https://origin.test/start", "https:relative"),
        ("https://origin.test/start", "https://xn--/"),
        ("https://origin.test/start", "https://[::1%ü]/"),
        ("https://origin.test/start", "https://[::1%foo bar]/"),
        (
            "https://origin.test/" + ("a" * 40000) + "/page",
            "rel/" + ("b" * 30000),
        ),
    ],
    ids=[
        "http-scheme-no-host",
        "https-scheme-no-host",
        "invalid-punycode",
        "ipv6-zone-non-ascii",
        "ipv6-zone-space",
        "oversized-relative-join",
    ],
)
async def test_pr1_malformed_location_raises_remote_protocol_error_and_closes_stream(
    start_url: str, bad_location: str
) -> None:
    raw_location = bad_location.encode("utf-8")
    sync_tracker = _StreamTracker()

    class _SyncBadLocTransport(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                302,
                headers=[(b"Location", raw_location)],
                stream=_TrackedSyncStream(sync_tracker),
            )

    with httpx.Client(
        transport=_SyncBadLocTransport(), follow_redirects=True
    ) as sync_client:
        with pytest.raises(httpx.RemoteProtocolError) as sync_exc:
            sync_client.get(start_url)
        assert str(sync_exc.value.request.url) == start_url
    assert sync_tracker.created == sync_tracker.closed == 1
    assert sync_tracker.leaked == 0

    async_tracker = _StreamTracker()

    class _AsyncBadLocTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                302,
                headers=[(b"Location", raw_location)],
                stream=_TrackedAsyncStream(async_tracker),
            )

    async with httpx.AsyncClient(
        transport=_AsyncBadLocTransport(), follow_redirects=True
    ) as async_client:
        with pytest.raises(httpx.RemoteProtocolError) as async_exc:
            await async_client.get(start_url)
        assert str(async_exc.value.request.url) == start_url
    assert async_tracker.created == async_tracker.closed == 1
    assert async_tracker.leaked == 0


# ---------------------------------------------------------------------------
# 3. URL Parsing, Ports, IPv6 netloc, & Multi-Label IDNA
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw_url,canonical_url",
    [
        ("HTTP://example.com:80", "http://example.com"),
        ("HTTPS://example.com:443", "https://example.com"),
        ("WS://example.com:80", "ws://example.com"),
        ("WSS://example.com:443", "wss://example.com"),
        ("FTP://example.com:21", "ftp://example.com"),
    ],
)
def test_pr1_uppercase_scheme_default_port_normalization(
    raw_url: str, canonical_url: str
) -> None:
    parsed = httpx.URL(raw_url)
    canonical = httpx.URL(canonical_url)
    assert parsed.port is None
    assert parsed == canonical


def test_pr1_strict_unsigned_ascii_ports() -> None:
    assert httpx.URL("http://example.com:0").port == 0
    assert httpx.URL("http://example.com:0080").port is None
    assert httpx.URL("http://example.com:8080").port == 8080
    # Preserves upstream test_exceptions.py large numeric port contract
    assert httpx.URL("http://example.com:123456").port == 123456

    invalid_ports = [
        "-1",
        "+80",
        "8_0",
        " 80 ",
        "８０",
        "²",
        "9" * 5000,
    ]
    for bad_port in invalid_ports:
        with pytest.raises(httpx.InvalidURL, match="Invalid port:"):
            httpx.URL(f"http://example.com:{bad_port}/")

    with pytest.raises(httpx.InvalidURL, match="Invalid port:"):
        httpx.URL("http://example.com/").copy_with(port=-1)

    # bool is a subclass of int in Python; MUST be rejected as an invalid port
    for bool_port in (True, False):
        with pytest.raises(httpx.InvalidURL, match="Invalid port:"):
            httpx.URL(scheme="https", host="example.com", port=bool_port)


@pytest.mark.parametrize(
    "malformed_url",
    [
        "http://[::1]8080",
        "http://[::1]8080/",
        "http://[::1]foo/",
        "http://[abc]8080",
        "http://[foo]bar:80",
        "http://[invalid",
        "http://example.com]80",
        "http://user@[::1]foo",
        "http://user@[::1]foo/",
        "http://[::1][::2]",
    ],
)
def test_pr1_authority_regex_strict_bracket_and_colon_rejection(
    malformed_url: str,
) -> None:
    with pytest.raises(httpx.InvalidURL):
        httpx.URL(malformed_url)


def test_pr1_copy_with_host_and_netloc_bracket_injection_rejected() -> None:
    base = httpx.URL("https://example.com")
    with pytest.raises(httpx.InvalidURL):
        base.copy_with(host="foo]bar")
    for bad_netloc in (b"foo]bar", b"[::1]bad", b"[::1"):
        with pytest.raises(httpx.InvalidURL):
            base.copy_with(netloc=bad_netloc)


def test_pr1_ipv6_netloc_copy_with_and_lowercase_normalization() -> None:
    base = httpx.URL("http://example.com:9000/path")

    with_port = base.copy_with(netloc=b"[::1]:8080")
    assert with_port.host == "::1"
    assert with_port.port == 8080
    assert str(with_port) == "http://[::1]:8080/path"

    # Omitting port in IPv6 netloc MUST clear prior port
    cleared_port = base.copy_with(netloc=b"[::1]")
    assert cleared_port.host == "::1"
    assert cleared_port.port is None
    assert str(cleared_port) == "http://[::1]/path"

    # Empty trailing colon clears port
    empty_colon = base.copy_with(netloc=b"[::1]:")
    assert empty_colon.host == "::1"
    assert empty_colon.port is None

    # Uppercase IPv6 + default HTTPS port 443 -> lowercased host & port None
    https_base = httpx.URL("https://example.com/secure")
    https_ipv6 = https_base.copy_with(netloc=b"[2001:DB8::1]:443")
    assert https_ipv6.host == "2001:db8::1"
    assert https_ipv6.port is None
    assert str(https_ipv6) == "https://[2001:db8::1]/secure"

    # Non-IPv6 netloc replacement still works
    non_ipv6 = base.copy_with(netloc=b"other.test:7070")
    assert non_ipv6.host == "other.test"
    assert non_ipv6.port == 7070

    # Malformed bracketed netloc values MUST raise InvalidURL
    for bad_netloc in (b"[::1]foo", b"[::1]8080", b"[::1", b"[::1][::2]"):
        with pytest.raises(httpx.InvalidURL):
            base.copy_with(netloc=bad_netloc)

    # IPv6 literal lowercase normalization + IPv4-mapped IPv6 preservation
    upper_v6 = httpx.URL("https://[2001:DB8::ABCD]/")
    lower_v6 = httpx.URL("https://[2001:db8::abcd]/")
    assert upper_v6 == lower_v6
    assert upper_v6.host == "2001:db8::abcd"
    assert httpx.URL("https://[::ffff:192.168.0.1]/").host == "::ffff:192.168.0.1"

    # RISK-1: IPv6 zone-IDs MUST be rejected with InvalidURL (never UnicodeEncodeError)
    for zone_url in (
        "https://[::1%ü]/",
        "https://[::1%foo bar]/",
        "https://[::1%25eth0]/",
        "https://[::1%eth0]/",
    ):
        with pytest.raises(httpx.InvalidURL, match="Invalid IPv6 address:"):
            httpx.URL(zone_url)


def test_pr1_multilabel_idna_and_punycode_validation() -> None:
    u_unicode = httpx.URL("https://www.中国.icom.museum/")
    assert u_unicode.host == "www.中国.icom.museum"
    assert u_unicode.raw_host == b"www.xn--fiqs8s.icom.museum"

    u_punycode = httpx.URL("https://www.xn--fiqs8s.icom.museum/")
    assert u_punycode.host == "www.中国.icom.museum"
    assert u_punycode.raw_host == b"www.xn--fiqs8s.icom.museum"
    assert u_unicode == u_punycode

    # WHATWG IDNA-2003 compatibility (disallowed in strict IDNA-2008, valid punycode)
    u_snowman = httpx.URL("https://xn--n3h/")
    assert u_snowman.host == "xn--n3h"
    assert u_snowman.raw_host == b"xn--n3h"

    malformed_punycode_urls = [
        "http://xn--/",
        "http://www.xn--/",
        "http://xn--a-/",
        "http://xn--1234/",
        "http://xn---bbk/",
        "http://xn--9999999999/",
        "http://xn--a_b/",
        "http://xn--a/",
        "http://a.b.c.xn--pokxncvks/",
        "http://xn--fiqs8s..icom.museum/",
        "https://xn--n3h.xn--/",
        "https://xn--n3h..icom.museum/",
        "https://xn--n3h../",
        "https://.xn--n3h/",
        f"https://xn--n3h.{'a' * 64}.example/",
    ]
    for bad_url in malformed_punycode_urls:
        with pytest.raises(httpx.InvalidURL, match="Invalid IDNA hostname:"):
            httpx.URL(bad_url)


# ---------------------------------------------------------------------------
# 4. Text-Mode Wrapped File Multipart Rejection
# ---------------------------------------------------------------------------


def test_pr1_multipart_rejects_text_mode_tempfiles_and_accepts_binary() -> None:
    with tempfile.TemporaryFile(mode="w", encoding="utf-8") as tmp_text:
        tmp_text.write("hello text")
        tmp_text.seek(0)
        bad_files: typing.Any = {"f": ("t.txt", tmp_text)}
        with pytest.raises(TypeError, match="binary mode"):
            httpx.Request("POST", "https://example.test/upload", files=bad_files)

    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8") as named_text:
        named_text.write("hello named text")
        named_text.seek(0)
        bad_named: typing.Any = {"f": ("nt.txt", named_text)}
        with pytest.raises(TypeError, match="binary mode"):
            httpx.Request("POST", "https://example.test/upload", files=bad_named)

    with io.TextIOWrapper(io.BytesIO(b"wrapped"), encoding="utf-8") as wrapped_text:
        bad_wrapped: typing.Any = {"f": ("w.txt", wrapped_text)}
        with pytest.raises(TypeError, match="binary mode"):
            httpx.Request("POST", "https://example.test/upload", files=bad_wrapped)

    with tempfile.TemporaryFile(mode="w+b") as tmp_bin:
        tmp_bin.write(b"binary-temp-payload")
        tmp_bin.seek(0)
        req = httpx.Request(
            "POST",
            "https://example.test/upload",
            files={"f": ("b.bin", tmp_bin)},
        )
        assert b"binary-temp-payload" in req.read()

    with tempfile.NamedTemporaryFile(mode="w+b") as named_bin:
        named_bin.write(b"binary-named-payload")
        named_bin.seek(0)
        req2 = httpx.Request(
            "POST",
            "https://example.test/upload",
            files={"f": ("nb.bin", named_bin)},
        )
        assert b"binary-named-payload" in req2.read()
