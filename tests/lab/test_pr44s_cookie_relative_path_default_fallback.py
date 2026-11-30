from __future__ import annotations

import pytest

import httpx
from httpx._models import _cookie_default_path


@pytest.mark.parametrize(
    ("request_path", "expected"),
    [
        ("", "/"),
        ("relative/path", "/"),
        ("/", "/"),
        ("/page", "/"),
        ("/dir/sub/page", "/dir/sub"),
        ("/dir/sub/", "/dir/sub"),
        ("/a/", "/a"),
    ],
)
def test_pr44s_cookie_default_path_rfc6265_5_1_4(
    request_path: str, expected: str
) -> None:
    assert _cookie_default_path(request_path) == expected


def test_pr44s_relative_and_empty_path_fallback_and_host_prefix_rejection() -> None:
    # 1. Nested request path /dir/sub/page -> default-path /dir/sub
    resp_nested = httpx.Response(
        200,
        headers=[
            ("Set-Cookie", "rel=1; Path=relative"),
            ("Set-Cookie", "empty=2; Path="),
            ("Set-Cookie", "valid=3; Path=/valid"),
            ("Set-Cookie", "ver1=4; Path=relative; Version=1"),
        ],
        request=httpx.Request("GET", "https://example.com/dir/sub/page"),
    )
    cookies = httpx.Cookies()
    cookies.extract_cookies(resp_nested)
    by_name = {c.name: (c.path, c.path_specified) for c in cookies.jar}
    assert by_name == {
        "rel": ("/dir/sub", False),
        "empty": ("/dir/sub", False),
        "valid": ("/valid", True),
        "ver1": ("/dir/sub", False),
    }

    # Expired cookie with relative Path= clears the default-path cookie cleanly
    resp_expire = httpx.Response(
        200,
        headers=[("Set-Cookie", "rel=; Path=relative; Max-Age=0")],
        request=httpx.Request("GET", "https://example.com/dir/sub/page"),
    )
    cookies.extract_cookies(resp_expire)
    assert "rel" not in cookies
    assert "empty" in cookies

    # 2. Single-segment request path /page -> default-path /
    resp_root = httpx.Response(
        200,
        headers=[
            ("Set-Cookie", "r1=a; Path=relative"),
            ("Set-Cookie", "r2=b; Path="),
        ],
        request=httpx.Request("GET", "https://example.com/page"),
    )
    root_cookies = httpx.Cookies()
    root_cookies.extract_cookies(resp_root)
    assert {c.name: (c.path, c.path_specified) for c in root_cookies.jar} == {
        "r1": ("/", False),
        "r2": ("/", False),
    }

    # 3. SECURITY INVARIANT: __Host- MUST still be rejected on Path=relative and Path=
    #    even when requested from https://example.com/page (whose default-path is "/")!
    host_jar = httpx.Cookies()
    resp_host_bad = httpx.Response(
        200,
        headers=[
            ("Set-Cookie", "__Host-rel=bad; Secure; Path=relative"),
            ("Set-Cookie", "__Host-empty=bad; Secure; Path="),
            ("Set-Cookie", "__Host-ok=good; Secure; Path=/"),
        ],
        request=httpx.Request("GET", "https://example.com/page"),
    )
    host_jar.extract_cookies(resp_host_bad)
    assert dict(host_jar) == {"__Host-ok": "good"}

    # Expired __Host- with Path=relative or Path= MUST NOT revoke valid __Host-ok
    resp_host_revoke = httpx.Response(
        200,
        headers=[
            ("Set-Cookie", "__Host-ok=; Secure; Path=relative; Max-Age=0"),
            ("Set-Cookie", "__Host-ok=; Secure; Path=; Max-Age=0"),
        ],
        request=httpx.Request("GET", "https://example.com/page"),
    )
    host_jar.extract_cookies(resp_host_revoke)
    assert dict(host_jar) == {"__Host-ok": "good"}


@pytest.mark.anyio
async def test_pr44s_sync_and_async_client_relative_path_cookie_routing() -> None:
    def make_handler(
        seen: list[tuple[str, str | None]],
    ) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            seen.append((request.url.path, request.headers.get("cookie")))
            if request.url.path == "/dir/sub/set":
                return httpx.Response(
                    200,
                    headers=[
                        ("Set-Cookie", "rel=1; Path=relative"),
                        ("Set-Cookie", "__Host-bad=x; Secure; Path=relative"),
                    ],
                )
            return httpx.Response(200, text="ok")

        return httpx.MockTransport(handler)

    expected_seen = [
        ("/dir/sub/set", None),
        ("/dir/sub/next", "rel=1"),
        ("/dir/sub", "rel=1"),
        ("/dir/other", None),
        ("/dir/sub2/nope", None),
    ]

    # Sync Client
    seen_sync: list[tuple[str, str | None]] = []
    with httpx.Client(transport=make_handler(seen_sync), trust_env=False) as client:
        for path in (
            "/dir/sub/set",
            "/dir/sub/next",
            "/dir/sub",
            "/dir/other",
            "/dir/sub2/nope",
        ):
            assert client.get(f"https://example.com{path}").status_code == 200
    assert seen_sync == expected_seen

    # AsyncClient parity
    seen_async: list[tuple[str, str | None]] = []
    async with httpx.AsyncClient(
        transport=make_handler(seen_async), trust_env=False
    ) as aclient:
        for path in (
            "/dir/sub/set",
            "/dir/sub/next",
            "/dir/sub",
            "/dir/other",
            "/dir/sub2/nope",
        ):
            assert (await aclient.get(f"https://example.com{path}")).status_code == 200
    assert seen_async == expected_seen
