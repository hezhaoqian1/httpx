from __future__ import annotations

import pytest

import httpx

# ---------------------------------------------------------------------------
# 1. WHATWG §4.5: Prevent authority smuggling when serializing hostless '//'
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw_url, expected_scheme, expected_path, expected_str",
    [
        ("https:/a/..//evil.com", "https", "//evil.com", "https:/.//evil.com"),
        ("http:/a/..//evil.com", "http", "//evil.com", "http:/.//evil.com"),
        ("https:/..//evil.com", "https", "//evil.com", "https:/.//evil.com"),
        ("https:/.//evil.com", "https", "//evil.com", "https:/.//evil.com"),
        ("https:/a/b/../..//evil.com", "https", "//evil.com", "https:/.//evil.com"),
        ("https:a/..//evil.com", "https", "//evil.com", "https:/.//evil.com"),
        ("https:a/..///evil.com", "https", "///evil.com", "https:/.///evil.com"),
        ("https:./..///evil.com", "https", "//evil.com", "https:/.//evil.com"),
        ("file:///a/..//evil.com", "file", "//evil.com", "file:/.//evil.com"),
        ("file:///..//evil.com", "file", "//evil.com", "file:/.//evil.com"),
        ("file:/.//evil.com", "file", "//evil.com", "file:/.//evil.com"),
        ("mailto:a/..//evil.com", "mailto", "//evil.com", "mailto:/.//evil.com"),
        ("mailto:.///evil.com", "mailto", "//evil.com", "mailto:/.//evil.com"),
        ("mailto:..///evil.com", "mailto", "//evil.com", "mailto:/.//evil.com"),
        ("non-spec:/a/..//path", "non-spec", "//path", "non-spec:/.//path"),
        ("non-spec:/.//", "non-spec", "//", "non-spec:/.//"),
    ],
)
def test_pr35c_urlparse_prevents_authority_smuggling_and_roundtrips(
    raw_url: str,
    expected_scheme: str,
    expected_path: str,
    expected_str: str,
) -> None:
    u = httpx.URL(raw_url)
    assert u.scheme == expected_scheme
    assert u.host == ""
    assert u.path == expected_path
    assert str(u) == expected_str
    assert repr(u) == f"URL({expected_str!r})"

    # Must NEVER smuggle host on re-parse, and must satisfy round-trip + hash parity.
    reparsed = httpx.URL(str(u))
    assert reparsed == u
    assert reparsed.host == ""
    assert reparsed.scheme == expected_scheme
    assert reparsed.path == expected_path
    assert hash(reparsed) == hash(u)
    assert u == expected_str
    assert u != f"{expected_scheme}://evil.com"
    assert u != httpx.URL(f"{expected_scheme}://evil.com")


def test_pr35c_copy_with_and_authority_urls_after_dot_collapse() -> None:
    # Hostless copy_with(path=...) and copy_with(raw_path=...) preserve round-trip.
    u_path = httpx.URL("file:///a").copy_with(path="/..//evil.com")
    assert u_path.host == ""
    assert str(u_path) == "file:/.//evil.com"
    assert httpx.URL(str(u_path)) == u_path

    u_raw = httpx.URL("https:/a").copy_with(raw_path=b"/a/..//evil.com?k=1")
    assert u_raw.host == ""
    assert str(u_raw) == "https:/.//evil.com?k=1"
    assert httpx.URL(str(u_raw)) == u_raw

    # URLs with an authority serialize without '/.' and keep their original host.
    with_auth = httpx.URL("https://trusted.example/a/..//evil.com")
    assert with_auth.scheme == "https"
    assert with_auth.host == "trusted.example"
    assert with_auth.path == "//evil.com"
    assert str(with_auth) == "https://trusted.example//evil.com"
    assert with_auth == httpx.URL(str(with_auth))

    # Hostless kwarg URL with '//' path also round-trips cleanly without hijacking host.
    kw_url = httpx.URL(scheme="http", path="//evil.com/a")
    assert kw_url.host == ""
    assert str(kw_url) == "http:/.//evil.com/a"
    assert httpx.URL(str(kw_url)) == kw_url
    assert kw_url != httpx.URL("http://evil.com/a")


# ---------------------------------------------------------------------------
# 2. WHATWG §4.5: URL.join() authority-smuggling prevention on hostless bases
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "base, rel, expected_scheme, expected_path, expected_str",
    [
        ("file:///a", "/..//evil.com", "file", "//evil.com", "file:/.//evil.com"),
        ("file:///a/b", "..//evil.com", "file", "//evil.com", "file:/.//evil.com"),
        ("file:///a", ".//evil.com", "file", "//evil.com", "file:/.//evil.com"),
        ("https:/a", "/..//evil.com", "https", "//evil.com", "https:/.//evil.com"),
        ("https:/a/b", "..//evil.com", "https", "//evil.com", "https:/.//evil.com"),
        ("http:/a", "/a/..//evil.com", "http", "//evil.com", "http:/.//evil.com"),
        ("mailto:a/b", "..//evil.com", "mailto", "//evil.com", "mailto:/.//evil.com"),
        ("mailto:a", ".///evil.com", "mailto", "//evil.com", "mailto:/.//evil.com"),
        ("non-spec:/p", "/..//path", "non-spec", "//path", "non-spec:/.//path"),
        ("non-spec:/.//p", "../path", "non-spec", "/path", "non-spec:/path"),
        (
            "https://trusted.example/",
            "https:/a/..//evil.com",
            "https",
            "//evil.com",
            "https:/.//evil.com",
        ),
    ],
)
def test_pr35c_url_join_prevents_hostless_authority_smuggling(
    base: str,
    rel: str,
    expected_scheme: str,
    expected_path: str,
    expected_str: str,
) -> None:
    joined = httpx.URL(base).join(rel)
    assert joined.scheme == expected_scheme
    assert joined.host == ""
    assert joined.path == expected_path
    assert str(joined) == expected_str

    reparsed = httpx.URL(str(joined))
    assert reparsed == joined
    assert reparsed.host == ""
    assert hash(reparsed) == hash(joined)


# ---------------------------------------------------------------------------
# 3. RFC 3986 §4.2: Prevent scheme+authority smuggling via colon after collapse
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "base, rel, expected_path",
    [
        ("", "./https://evil.com/steal", "./https://evil.com/steal"),
        ("", "../https://evil.com/steal", "./https://evil.com/steal"),
        ("", "././https://evil.com/steal", "./https://evil.com/steal"),
        ("foo", "./https://evil.com/steal", "./https://evil.com/steal"),
        ("foo", "../https://evil.com/steal", "./https://evil.com/steal"),
        ("foo", "./bar:baz", "./bar:baz"),
        ("foo", "../bar:baz", "./bar:baz"),
        ("", "./a:b/c", "./a:b/c"),
        ("", "./123:456", "./123:456"),
        # Leading '/' from RFC 3986 §5.2.4 pop already prevents scheme interpretation.
        ("a/", "../https://evil.com/steal", "/https://evil.com/steal"),
        ("a/", "../foo:bar", "/foo:bar"),
        ("a/b", "../https://evil.com/steal", "/https://evil.com/steal"),
    ],
)
def test_pr35c_url_join_prevents_colon_scheme_smuggling_and_roundtrips(
    base: str, rel: str, expected_path: str
) -> None:
    joined = httpx.URL(base).join(rel)
    assert joined.scheme == ""
    assert joined.host == ""
    assert joined.path == expected_path
    assert str(joined) == expected_path

    # Critical round-trip invariant: reparsing str(joined) yields the exact same URL.
    reparsed = httpx.URL(str(joined))
    assert reparsed == joined
    assert reparsed.scheme == ""
    assert reparsed.host == ""
    assert hash(reparsed) == hash(joined)

    # Joining the result against a trusted origin MUST stay on that trusted origin.
    anchored = httpx.URL("https://trusted.example/dir/page").join(joined)
    assert anchored.scheme == "https"
    assert anchored.host == "trusted.example"


# ---------------------------------------------------------------------------
# 4. Redirect Location safety (Sync & Async parity)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr35c_redirect_location_dot_collapse_never_hijacks_host() -> None:
    seen_sync: list[httpx.URL] = []
    seen_async: list[httpx.URL] = []

    def _sync_handler(request: httpx.Request) -> httpx.Response:
        seen_sync.append(request.url)
        if len(seen_sync) == 1:
            return httpx.Response(
                302, headers={"Location": "https:/a/..//evil.example/x"}
            )
        return httpx.Response(200, text="ok")

    async def _async_handler(request: httpx.Request) -> httpx.Response:
        seen_async.append(request.url)
        if len(seen_async) == 1:
            return httpx.Response(
                302, headers={"Location": "https:/a/..//evil.example/x"}
            )
        return httpx.Response(200, text="ok")

    with httpx.Client(
        transport=httpx.MockTransport(_sync_handler),
        follow_redirects=True,
        trust_env=False,
    ) as sc:
        sr = sc.get("https://trusted.example/start")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_async_handler),
        follow_redirects=True,
        trust_env=False,
    ) as ac:
        ar = await ac.get("https://trusted.example/start")

    assert sr.status_code == ar.status_code == 200
    assert seen_sync[-1] == seen_async[-1]
    assert seen_sync[-1].host == "trusted.example"
    assert seen_sync[-1].path == "//evil.example/x"

    # Hostless redirect Location: /..//evil.com stays hostless and round-trips safely.
    hostless_req = httpx.Request("GET", httpx.URL("file:///a"))
    hostless_resp = httpx.Response(
        302, headers={"Location": "/..//evil.com"}, request=hostless_req
    )
    with httpx.Client(trust_env=False) as sc2:
        s_url = sc2._redirect_url(hostless_req, hostless_resp)
    async with httpx.AsyncClient(trust_env=False) as ac2:
        a_url = ac2._redirect_url(hostless_req, hostless_resp)
    assert s_url == a_url
    assert s_url.host == ""
    assert str(s_url) == "file:/.//evil.com"
    assert httpx.URL(str(s_url)).host == ""
