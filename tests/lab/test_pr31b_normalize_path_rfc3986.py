from __future__ import annotations

import pytest

import httpx
from httpx._urlparse import normalize_path
from httpx._urls import _remove_dot_segments

# ---------------------------------------------------------------------------
# 1. Direct normalize_path() RFC 3986 §5.2.4 Parity (Rooted & Relative)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_path", "expected"),
    [
        ("", ""),
        ("/no/dots", "/no/dots"),
        ("/file.txt", "/file.txt"),
        ("/a/b/.hidden", "/a/b/.hidden"),
        ("/.", "/"),
        ("/..", "/"),
        ("/../..", "/"),
        ("/./..", "/"),
        ("/../.", "/"),
        ("/a/b/.", "/a/b/"),
        ("/a/b/..", "/a/"),
        ("/a/b/./", "/a/b/"),
        ("/a/b/../", "/a/"),
        ("/a/b/./c", "/a/b/c"),
        ("/a/b/../c", "/a/c"),
        ("/a/..", "/"),
        ("/a/.", "/a/"),
        ("/.//path", "//path"),
        ("/.//", "//"),
        ("/../", "/"),
        ("/./", "/"),
        (".", ""),
        ("..", ""),
        ("./", ""),
        ("../", ""),
        ("./a", "a"),
        ("../a", "a"),
        ("a/.", "a/"),
        ("a/..", "/"),
        ("a/./", "a/"),
        ("a/../", "/"),
        ("a/b/.", "a/b/"),
        ("a/b/..", "a/"),
        ("a/b/../..", "/"),
        ("a/../b", "/b"),
        ("a/./b", "a/b"),
        ("/path/./to/somewhere/..", "/path/to/"),
    ],
)
def test_pr31b_normalize_path_rfc3986_parity(raw_path: str, expected: str) -> None:
    assert normalize_path(raw_path) == expected
    assert normalize_path(raw_path) == _remove_dot_segments(raw_path)


def test_pr31b_normalize_path_long_path_linear_and_exact() -> None:
    long_path = "/a" * 5000
    assert normalize_path(f"{long_path}/.") == f"{long_path}/"
    assert normalize_path(f"{long_path}/..") == "/a" * 4999 + "/"


# ---------------------------------------------------------------------------
# 2. URL(...) vs URL.join(...) Trailing-Slash Parity & Chained .join("c")
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("path_suffix", "expected_url", "joined_c"),
    [
        ("/.", "https://example.com/", "https://example.com/c"),
        ("/..", "https://example.com/", "https://example.com/c"),
        ("/../..", "https://example.com/", "https://example.com/c"),
        ("/./..", "https://example.com/", "https://example.com/c"),
        ("/../.", "https://example.com/", "https://example.com/c"),
        ("/a/b/.", "https://example.com/a/b/", "https://example.com/a/b/c"),
        ("/a/b/..", "https://example.com/a/", "https://example.com/a/c"),
        ("/a/b/./", "https://example.com/a/b/", "https://example.com/a/b/c"),
        ("/a/b/../", "https://example.com/a/", "https://example.com/a/c"),
        ("/a/b/./c", "https://example.com/a/b/c", "https://example.com/a/b/c"),
        ("/a/b/../c", "https://example.com/a/c", "https://example.com/a/c"),
    ],
)
def test_pr31b_url_and_url_join_trailing_slash_parity(
    path_suffix: str, expected_url: str, joined_c: str
) -> None:
    direct = httpx.URL(f"https://example.com{path_suffix}")
    via_join = httpx.URL("https://example.com").join(path_suffix)

    assert str(direct) == expected_url
    assert str(via_join) == expected_url
    assert direct == via_join
    assert str(direct.join("c")) == joined_c
    assert str(via_join.join("c")) == joined_c


def test_pr31b_relative_and_schemed_rootless_urls_and_copy_with() -> None:
    # Pure relative URLs (no scheme, no authority) remain unnormalized
    assert httpx.URL("./foo").path == "./foo"
    assert httpx.URL("../foo").path == "../foo"
    assert httpx.URL("a/b/.").path == "a/b/."
    assert httpx.URL("a/b/..").path == "a/b/.."

    # Schemed rootless URLs match RFC 3986 §5.2.4 and URL.join()
    assert str(httpx.URL("foo:a/b/.")) == "foo:a/b/"
    assert str(httpx.URL("foo:a/b/..")) == "foo:a/"
    assert str(httpx.URL("foo:a/..")) == "foo:/"
    assert str(httpx.URL("foo:a/b/.").join("c")) == "foo:a/b/c"
    assert str(httpx.URL("foo:a/b/..").join("c")) == "foo:a/c"

    # Query and fragment preserved alongside normalized trailing slash
    assert (
        str(httpx.URL("https://example.com/a/b/.?k=1#frag"))
        == "https://example.com/a/b/?k=1#frag"
    )
    assert (
        str(httpx.URL("https://example.com/a/b/..?k=1#frag"))
        == "https://example.com/a/?k=1#frag"
    )
    assert (
        str(httpx.URL("https://example.com/.?k=1#frag"))
        == "https://example.com/?k=1#frag"
    )
    assert (
        str(httpx.URL("https://example.com/..?k=1#frag"))
        == "https://example.com/?k=1#frag"
    )

    # copy_with(path=...) and copy_with(raw_path=...) preserve trailing slash
    base = httpx.URL("https://example.com/start")
    assert str(base.copy_with(path="/a/b/.")) == "https://example.com/a/b/"
    assert str(base.copy_with(path="/a/b/..")) == "https://example.com/a/"
    assert str(base.copy_with(path="/a/my dir/..")) == "https://example.com/a/"
    assert str(base.copy_with(raw_path=b"/a/b/.?x=1")) == "https://example.com/a/b/?x=1"
    assert str(base.copy_with(raw_path=b"/a/b/..?x=1")) == "https://example.com/a/?x=1"
    assert (
        str(base.copy_with(raw_path=b"/a/my dir/..?x=1"))
        == "https://example.com/a/?x=1"
    )


# ---------------------------------------------------------------------------
# 3. End-to-End Sync & Async Redirect Resolution with Location: /a/b/.. and /.
# ---------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("location", "expected_final_url"),
    [
        ("/a/b/..", "https://example.com/a/"),
        ("/a/b/.", "https://example.com/a/b/"),
        ("https://example.com/a/b/..", "https://example.com/a/"),
        ("https://example.com/a/b/.", "https://example.com/a/b/"),
        ("/..", "https://example.com/"),
        ("/.", "https://example.com/"),
    ],
)
async def test_pr31b_redirect_location_dot_segments_sync_and_async(
    location: str, expected_final_url: str
) -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/start":
            return httpx.Response(302, headers={"Location": location})
        return httpx.Response(200, text=str(request.url))

    with httpx.Client(
        transport=httpx.MockTransport(_handler),
        follow_redirects=True,
        trust_env=False,
    ) as sc:
        sr = sc.get("https://example.com/start")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_handler),
        follow_redirects=True,
        trust_env=False,
    ) as ac:
        ar = await ac.get("https://example.com/start")

    assert str(sr.url) == expected_final_url
    assert sr.text == expected_final_url
    assert str(ar.url) == expected_final_url
    assert ar.text == expected_final_url
