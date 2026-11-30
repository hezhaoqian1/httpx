from __future__ import annotations

import pytest

import httpx


@pytest.mark.anyio
@pytest.mark.parametrize(
    "base_url,expected_prefix",
    [
        ("https://example.com/api/?", "https://example.com/api/"),
        ("https://example.com/api?", "https://example.com/api/"),
        ("https://example.com?", "https://example.com/"),
    ],
    ids=["trailing-slash-q", "no-trailing-slash-q", "root-q"],
)
@pytest.mark.parametrize(
    "relative_url,expected_suffix",
    [
        ("/items", "items?"),
        (httpx.URL("/items"), "items?"),
        ("", "?"),
        ("#top", "?#top"),
        ("/items?x=1", "items?x=1"),
        ("/items?", "items?"),
        ("/a/../items", "items?"),
    ],
    ids=[
        "fast-str-path",
        "slow-url-obj",
        "empty-str",
        "fragment-only",
        "relative-query-overrides",
        "relative-empty-query",
        "dot-segment-slow-str",
    ],
)
async def test_pr44u_merge_url_preserves_explicit_empty_base_query_sync_and_async(
    base_url: str,
    expected_prefix: str,
    relative_url: httpx.URL | str,
    expected_suffix: str,
) -> None:
    expected = expected_prefix + expected_suffix

    with httpx.Client(base_url=base_url, trust_env=False) as client:
        merged_sync = client._merge_url(relative_url)
        built_sync = client.build_request("GET", relative_url).url

    async with httpx.AsyncClient(base_url=base_url, trust_env=False) as aclient:
        merged_async = aclient._merge_url(relative_url)
        built_async = aclient.build_request("GET", relative_url).url

    assert str(merged_sync) == expected
    assert str(built_sync) == expected
    assert str(merged_async) == expected
    assert str(built_async) == expected
    assert merged_sync._uri_reference.query is not None
    assert merged_async._uri_reference.query is not None


@pytest.mark.anyio
async def test_pr44u_merge_url_without_base_query_and_non_empty_base_query() -> None:
    # Base URL without '?' must stay without '?' across both fast and slow paths.
    with httpx.Client(base_url="https://example.com/api/", trust_env=False) as client:
        async with httpx.AsyncClient(
            base_url="https://example.com/api/", trust_env=False
        ) as aclient:
            for rel, expected in (
                ("/items", "https://example.com/api/items"),
                (httpx.URL("/items"), "https://example.com/api/items"),
                ("/a/../items", "https://example.com/api/items"),
                ("#top", "https://example.com/api/#top"),
                ("/items?", "https://example.com/api/items?"),
            ):
                m_sync = client._merge_url(rel)
                m_async = aclient._merge_url(rel)
                assert str(m_sync) == expected
                assert str(m_async) == expected
                if "?" not in expected:
                    assert m_sync._uri_reference.query is None
                    assert m_async._uri_reference.query is None
                else:
                    assert m_sync._uri_reference.query == ""
                    assert m_async._uri_reference.query == ""

    # Non-empty base query continues to be preserved and overridden cleanly.
    with httpx.Client(
        base_url="https://example.com/api/?v=1", trust_env=False
    ) as client:
        async with httpx.AsyncClient(
            base_url="https://example.com/api/?v=1", trust_env=False
        ) as aclient:
            for rel, expected in (
                ("/items", "https://example.com/api/items?v=1"),
                (httpx.URL("/items"), "https://example.com/api/items?v=1"),
                ("/items?x=2", "https://example.com/api/items?x=2"),
                ("/items?", "https://example.com/api/items?"),
            ):
                assert str(client._merge_url(rel)) == expected
                assert str(aclient._merge_url(rel)) == expected
