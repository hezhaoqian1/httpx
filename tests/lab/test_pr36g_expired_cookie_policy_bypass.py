from __future__ import annotations

import ast
import pathlib
import typing

import pytest

import httpx
from httpx._auth import _RevocationTrackingCookieJar
from httpx._models import _StrictCookieJar, _StrictCookiePolicy

_PAST_EXPIRES = "Thu, 01 Jan 1970 00:00:00 GMT"


def _parse_cookie_header(header: str | None) -> dict[str, str]:
    if not header:
        return {}
    result: dict[str, str] = {}
    for pair in header.split(";"):
        k, _, v = pair.strip().partition("=")
        result[k] = v
    return result


@pytest.mark.anyio
async def test_pr36g_digest_auth_rejects_tld_and_ccsld_supercookie_revocation() -> None:
    """Vector 1: 401 Set-Cookie with TLD/ccSLD supercookie + Max-Age=0/Expires."""
    cases = [
        ("https://example.com/api", "sid=; Domain=com; Max-Age=0; Path=/"),
        ("https://example.com./api", "sid=; Domain=com.; Max-Age=0; Path=/"),
        ("https://example.co.uk/api", "sid=; Domain=co.uk; Max-Age=0; Path=/"),
        ("https://example.co.uk./api", "sid=; Domain=co.uk.; Max-Age=0; Path=/"),
        ("https://sub.localhost./api", "sid=; Domain=localhost.; Max-Age=0; Path=/"),
        (
            "https://example.co.uk/api",
            f"sid=; Domain=co.uk; Expires={_PAST_EXPIRES}; Path=/",
        ),
    ]
    for url, sc_header in cases:
        seen_sync: list[str | None] = []

        def _make_handler(
            sc: str, seen: list[str | None]
        ) -> typing.Callable[[httpx.Request], httpx.Response]:
            def _handler(request: httpx.Request) -> httpx.Response:
                seen.append(request.headers.get("cookie"))
                if len(seen) == 1:
                    return httpx.Response(
                        401,
                        headers=[
                            (
                                "WWW-Authenticate",
                                'Digest realm="r", nonce="n1", qop="auth"',
                            ),
                            ("Set-Cookie", sc),
                        ],
                    )
                return httpx.Response(200, text="ok")

            return _handler

        with httpx.Client(
            transport=httpx.MockTransport(_make_handler(sc_header, seen_sync)),
            auth=httpx.DigestAuth("u", "p"),
            trust_env=False,
        ) as client:
            resp = client.get(url, headers={"Cookie": "sid=SECRET; keep=1"})
            assert resp.status_code == 200
        assert seen_sync == ["sid=SECRET; keep=1", "sid=SECRET; keep=1"]

        seen_async: list[str | None] = []
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_make_handler(sc_header, seen_async)),
            auth=httpx.DigestAuth("u", "p"),
            trust_env=False,
        ) as aclient:
            aresp = await aclient.get(url, headers={"Cookie": "sid=SECRET; keep=1"})
            assert aresp.status_code == 200
        assert seen_async == ["sid=SECRET; keep=1", "sid=SECRET; keep=1"]


@pytest.mark.anyio
async def test_pr36g_expired_prefix_and_plain_http_secure_bypass_blocked() -> None:
    """Vectors 2, 3, 4 across _StrictCookieJar (Client & AsyncClient) and DigestAuth."""
    # --- Part A: _StrictCookieJar (Client & AsyncClient) ---
    seen: list[tuple[str, dict[str, str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(
            (str(request.url), _parse_cookie_header(request.headers.get("cookie")))
        )
        path = request.url.path
        if path == "/seed":
            return httpx.Response(
                200,
                headers=[
                    ("Set-Cookie", "__Secure-sid=sec_val; Secure; Path=/"),
                    ("Set-Cookie", "__Host-sid=host_val; Secure; Path=/"),
                    ("Set-Cookie", "plain=plain_val; Path=/"),
                    ("Set-Cookie", "dom_sid=dom_val; Domain=example.com; Path=/"),
                ],
            )
        if path == "/attack-https-prefixes":
            return httpx.Response(
                200,
                headers=[
                    # Vector 2: HTTPS __Secure- / __Host- eviction missing Secure attr
                    ("Set-Cookie", "__Secure-sid=; Max-Age=0; Path=/"),
                    ("Set-Cookie", f"__Secure-sid=; Expires={_PAST_EXPIRES}; Path=/"),
                    ("Set-Cookie", "__Host-sid=; Max-Age=0; Path=/"),
                    ("Set-Cookie", f"__Host-sid=; Expires={_PAST_EXPIRES}; Path=/"),
                    # Vector 3: HTTPS __Host- eviction missing explicit Path=/
                    ("Set-Cookie", "__Host-sid=; Secure; Max-Age=0"),
                    ("Set-Cookie", f"__Host-sid=; Secure; Expires={_PAST_EXPIRES}"),
                    ("Set-Cookie", "__Host-sid=; Secure; Path=; Max-Age=0"),
                ],
            )
        if path == "/attack-http-secure-attr":
            # Vector 4: plain HTTP Set-Cookie WITH Secure attr + Max-Age=0 / Expires
            return httpx.Response(
                200,
                headers=[
                    ("Set-Cookie", "plain=; Secure; Max-Age=0; Path=/"),
                    ("Set-Cookie", f"plain=; Secure; Expires={_PAST_EXPIRES}; Path=/"),
                    (
                        "Set-Cookie",
                        "dom_sid=; Domain=example.com; Secure; Max-Age=0; Path=/",
                    ),
                ],
            )
        if path == "/valid-https-evict":
            return httpx.Response(
                200,
                headers=[
                    ("Set-Cookie", "__Secure-sid=; Secure; Max-Age=0; Path=/"),
                    ("Set-Cookie", "__Host-sid=; Secure; Path=/; Max-Age=0"),
                    ("Set-Cookie", "dom_sid=; Domain=example.com; Max-Age=0; Path=/"),
                ],
            )
        if path == "/valid-http-evict":
            return httpx.Response(
                200,
                headers=[("Set-Cookie", "plain=; Max-Age=0; Path=/")],
            )
        return httpx.Response(200, text="ok")

    expected_all = {
        "__Secure-sid": "sec_val",
        "__Host-sid": "host_val",
        "plain": "plain_val",
        "dom_sid": "dom_val",
    }

    with httpx.Client(
        transport=httpx.MockTransport(handler), trust_env=False
    ) as client:
        client.get("https://example.com/seed")
        # Also attack on root URL "/" where default path is "/" for Vector 3!
        resp_root = httpx.Response(
            200,
            request=httpx.Request("GET", "https://example.com/"),
            headers=[
                ("Set-Cookie", "__Host-sid=; Secure; Max-Age=0"),
                ("Set-Cookie", f"__Host-sid=; Secure; Expires={_PAST_EXPIRES}"),
            ],
        )
        client.cookies.extract_cookies(resp_root)
        client.get("https://example.com/attack-https-prefixes")
        client.get("http://example.com/attack-http-secure-attr")
        client.get("https://example.com/check")
        assert seen[-1][1] == expected_all

        # Valid HTTPS & plain-HTTP evictions continue working cleanly
        client.get("https://example.com/valid-https-evict")
        client.get("https://example.com/check")
        assert seen[-1][1] == {"plain": "plain_val"}

        client.get("http://example.com/valid-http-evict")
        client.get("https://example.com/check")
        assert seen[-1][1] == {}

    seen.clear()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), trust_env=False
    ) as aclient:
        await aclient.get("https://example.com/seed")
        resp_root_a = httpx.Response(
            200,
            request=httpx.Request("GET", "https://example.com/"),
            headers=[("Set-Cookie", "__Host-sid=; Secure; Max-Age=0")],
        )
        aclient.cookies.extract_cookies(resp_root_a)
        await aclient.get("https://example.com/attack-https-prefixes")
        await aclient.get("http://example.com/attack-http-secure-attr")
        await aclient.get("https://example.com/check")
        assert seen[-1][1] == expected_all

        await aclient.get("https://example.com/valid-https-evict")
        await aclient.get("https://example.com/check")
        assert seen[-1][1] == {"plain": "plain_val"}

        await aclient.get("http://example.com/valid-http-evict")
        await aclient.get("https://example.com/check")
        assert seen[-1][1] == {}

    # --- Part B: DigestAuth 401 revocation checks for Vectors 2, 3, 4 + valid ---
    digest_cases = [
        # Vector 2: HTTPS __Secure- / __Host- without Secure attr MUST NOT revoke
        (
            "https://example.com/",
            "__Secure-sid=S; __Host-sid=H; keep=1",
            "__Secure-sid=; Max-Age=0; Path=/",
            "__Secure-sid=S; __Host-sid=H; keep=1",
        ),
        (
            "https://example.com/",
            "__Secure-sid=S; __Host-sid=H; keep=1",
            "__Host-sid=; Max-Age=0; Path=/",
            "__Secure-sid=S; __Host-sid=H; keep=1",
        ),
        # Vector 3: HTTPS __Host- on root URL without explicit Path=/ MUST NOT revoke
        (
            "https://example.com/",
            "__Host-sid=H; keep=1",
            "__Host-sid=; Secure; Max-Age=0",
            "__Host-sid=H; keep=1",
        ),
        (
            "https://example.com/",
            "__Host-sid=H; keep=1",
            f"__Host-sid=; Secure; Expires={_PAST_EXPIRES}",
            "__Host-sid=H; keep=1",
        ),
        # Vector 4: Plain HTTP with Secure attr + Max-Age=0 / Expires MUST NOT revoke
        (
            "http://example.com/",
            "sid=PLAIN; keep=1",
            "sid=; Secure; Max-Age=0; Path=/",
            "sid=PLAIN; keep=1",
        ),
        (
            "http://example.com/",
            "sid=PLAIN; keep=1",
            f"sid=; Secure; Expires={_PAST_EXPIRES}; Path=/",
            "sid=PLAIN; keep=1",
        ),
        # Valid HTTPS __Host- and __Secure- and Domain=example.com revocations work
        (
            "https://example.com/",
            "__Host-sid=H; keep=1",
            "__Host-sid=; Secure; Path=/; Max-Age=0",
            "keep=1",
        ),
        (
            "https://example.com/",
            "__Secure-sid=S; keep=1",
            "__Secure-sid=; Secure; Path=/; Max-Age=0",
            "keep=1",
        ),
        (
            "https://sub.example.com/",
            "dom=D; keep=1",
            "dom=; Domain=example.com; Path=/; Max-Age=0",
            "keep=1",
        ),
        # Valid plain-HTTP revocation of non-Secure cookie works
        (
            "http://example.com/",
            "plain=P; keep=1",
            "plain=; Path=/; Max-Age=0",
            "keep=1",
        ),
        # Exact IP literal Domain= revokes cleanly; partial IP suffix MUST NOT revoke
        (
            "https://127.0.0.1/",
            "ip=1; keep=1",
            "ip=; Domain=127.0.0.1; Path=/; Max-Age=0",
            "keep=1",
        ),
        (
            "https://127.0.0.1/",
            "ip=1; keep=1",
            "ip=; Domain=0.0.1; Path=/; Max-Age=0",
            "ip=1; keep=1",
        ),
        # sub.localhost MUST NOT revoke Domain=localhost; localhost itself DOES revoke
        (
            "https://sub.localhost/",
            "sid=S; keep=1",
            "sid=; Domain=localhost; Max-Age=0; Path=/",
            "sid=S; keep=1",
        ),
        (
            "https://localhost/",
            "sid=S; keep=1",
            "sid=; Domain=localhost; Max-Age=0; Path=/",
            "keep=1",
        ),
        # Malformed double-leading-dot Domain=..example.com MUST NOT revoke
        (
            "https://example.com/",
            "sid=S; keep=1",
            "sid=; Domain=..example.com; Max-Age=0; Path=/",
            "sid=S; keep=1",
        ),
    ]
    for url, initial_cookie, sc_val, expected_cookie in digest_cases:
        seen_d: list[str | None] = []

        def _d_handler(
            req: httpx.Request,
            _sc: str = sc_val,
            _seen: list[str | None] = seen_d,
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
            transport=httpx.MockTransport(_d_handler),
            auth=httpx.DigestAuth("u", "p"),
            trust_env=False,
        ) as dclient:
            dr = dclient.get(url, headers={"Cookie": initial_cookie})
            assert dr.status_code == 200
        assert seen_d == [initial_cookie, expected_cookie]


def test_pr36g_defense_in_depth_clear_and_zero_bare_asserts() -> None:
    """Direct defense-in-depth checks for clear() guards and zero bare asserts."""
    # 1. _StrictCookieJar.clear() defense-in-depth during active extraction context
    jar = _StrictCookieJar(policy=_StrictCookiePolicy())
    cookies = httpx.Cookies(jar)
    cookies.set("tld", "1", domain=".com", path="/")
    cookies.set("cc", "1", domain=".co.uk", path="/")
    cookies.set("__Host-x", "1", domain="example.com", path="/")

    jar._extracting_host.host = "example.com"
    jar._extracting_host.is_secure = False
    try:
        jar.clear(".com", "/", "tld")
        jar.clear(".co.uk", "/", "cc")
        jar.clear("example.com", "/", "__Host-x")
    finally:
        jar._extracting_host.host = None
        jar._extracting_host.is_secure = None

    assert cookies.get("tld", domain=".com") == "1"
    assert cookies.get("cc", domain=".co.uk") == "1"
    assert cookies.get("__Host-x", domain="example.com") == "1"

    # 2. _StrictCookieJar rejects expired Domain=localhost from sub.localhost and
    #    Domain=..example.com, while allowing localhost itself to evict Domain=localhost
    jar_v2 = httpx.Cookies()
    jar_v2.extract_cookies(
        httpx.Response(
            200,
            request=httpx.Request("GET", "https://localhost/"),
            headers={"Set-Cookie": "loc=KEEP; Domain=localhost; Path=/"},
        )
    )
    jar_v2.extract_cookies(
        httpx.Response(
            200,
            request=httpx.Request("GET", "https://example.com/"),
            headers={"Set-Cookie": "dom=KEEP; Domain=example.com; Path=/"},
        )
    )
    jar_v2.extract_cookies(
        httpx.Response(
            200,
            request=httpx.Request("GET", "https://sub.localhost/"),
            headers={"Set-Cookie": "loc=; Domain=localhost; Max-Age=0; Path=/"},
        )
    )
    jar_v2.extract_cookies(
        httpx.Response(
            200,
            request=httpx.Request("GET", "https://example.com/"),
            headers={"Set-Cookie": "dom=; Domain=..example.com; Max-Age=0; Path=/"},
        )
    )
    assert jar_v2.get("loc", domain=".localhost") == "KEEP"
    assert jar_v2.get("dom", domain=".example.com") == "KEEP"

    jar_v2.extract_cookies(
        httpx.Response(
            200,
            request=httpx.Request("GET", "https://localhost/"),
            headers={"Set-Cookie": "loc=; Domain=localhost; Max-Age=0; Path=/"},
        )
    )
    assert jar_v2.get("loc", domain=".localhost") is None

    # 3. _RevocationTrackingCookieJar.clear() without bare assert (handles None args
    #    and enforces supercookie defense-in-depth even when invoked directly)
    tracker = _RevocationTrackingCookieJar("example.co.uk", "/app", is_secure=True)
    tracker.clear()
    assert tracker.revoked_names == set()

    with pytest.raises(KeyError):
        tracker.clear(".co.uk", "/", "sid")
    assert tracker.revoked_names == set()

    # 3. Verify zero bare ast.Assert in httpx/_auth.py and httpx/_models.py (python -O)
    root = pathlib.Path(httpx.__file__).resolve().parent
    for filename in ("_auth.py", "_models.py"):
        tree = ast.parse((root / filename).read_text(encoding="utf-8"))
        asserts = [n.lineno for n in ast.walk(tree) if isinstance(n, ast.Assert)]
        assert asserts == [], f"Unexpected bare assert in {filename}: {asserts}"
