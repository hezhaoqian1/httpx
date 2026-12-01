from __future__ import annotations

import typing

import pytest

import httpx
from httpx._urlparse import urlparse


@pytest.mark.parametrize(
    ("kwargs", "expected_pair"),
    [
        ({"raw_path": b"/new", "params": {"x": "1"}}, ("raw_path", "params")),
        ({"raw_path": b"/new?a=1", "params": None}, ("raw_path", "params")),
        ({"raw_path": b"/new", "params": {}}, ("raw_path", "params")),
        ({"raw_path": None, "params": {"x": "1"}}, ("raw_path", "params")),
        ({"raw_path": b"/new", "query": b"x=1"}, ("raw_path", "query")),
        ({"raw_path": b"/new?a=1", "query": None}, ("raw_path", "query")),
        ({"raw_path": None, "query": b"x=1"}, ("raw_path", "query")),
        ({"raw_path": b"/new?a=1", "path": "/other"}, ("raw_path", "path")),
        ({"raw_path": b"/new", "path": None}, ("raw_path", "path")),
        ({"raw_path": None, "path": "/other"}, ("raw_path", "path")),
        ({"query": b"a=1", "params": {"b": "2"}}, ("query", "params")),
        ({"query": b"a=1", "params": None}, ("query", "params")),
        ({"query": None, "params": {"b": "2"}}, ("query", "params")),
        ({"netloc": b"other.com", "port": 8080}, ("netloc", "port")),
        ({"netloc": b"other.com:9090", "port": 8080}, ("netloc", "port")),
        ({"netloc": b"other.com:9090", "port": None}, ("netloc", "port")),
        ({"netloc": None, "port": 8080}, ("netloc", "port")),
        ({"netloc": b"other.com:9090", "host": "third.com"}, ("netloc", "host")),
        ({"netloc": b"other.com", "host": None}, ("netloc", "host")),
        ({"netloc": None, "host": "third.com"}, ("netloc", "host")),
    ],
)
def test_pr46a_url_rejects_conflicting_component_kwargs(
    kwargs: dict[str, typing.Any],
    expected_pair: tuple[str, str],
) -> None:
    first, second = expected_pair
    base = httpx.URL("https://example.com:8000/old?old=1#frag")

    targets: tuple[typing.Callable[[], httpx.URL], ...] = (
        lambda: httpx.URL("https://example.com:8000/old?old=1", **kwargs),
        lambda: httpx.URL(base, **kwargs),
        lambda: base.copy_with(**kwargs),
    )
    for target in targets:
        with pytest.raises(ValueError) as exc_info:
            target()
        msg = str(exc_info.value)
        assert first in msg
        assert second in msg


@pytest.mark.parametrize(
    ("kwargs", "expected_pair"),
    [
        ({"raw_path": "/new", "path": "/other"}, ("raw_path", "path")),
        ({"raw_path": "/new", "query": "x=1"}, ("raw_path", "query")),
        ({"netloc": "other.com", "host": "third.com"}, ("netloc", "host")),
        ({"netloc": "other.com", "port": "8080"}, ("netloc", "port")),
        ({"netloc": "other.com", "port": 8080}, ("netloc", "port")),
    ],
)
def test_pr46a_urlparse_and_parse_result_copy_with_reject_conflicts(
    kwargs: dict[str, typing.Any],
    expected_pair: tuple[str, str],
) -> None:
    first, second = expected_pair
    parsed = urlparse("https://example.com:8000/old?old=1#frag")

    with pytest.raises(ValueError) as exc_info1:
        urlparse("https://example.com/old", **kwargs)
    assert first in str(exc_info1.value)
    assert second in str(exc_info1.value)

    with pytest.raises(ValueError) as exc_info2:
        parsed.copy_with(**kwargs)
    assert first in str(exc_info2.value)
    assert second in str(exc_info2.value)


def test_pr46a_non_conflicting_composite_combinations_still_work() -> None:
    base = httpx.URL("https://example.com:8080/old?old=1#old")

    # raw_path + fragment (used by BaseClient._merge_url)
    assert (
        str(base.copy_with(raw_path=b"/new?a=1", fragment="top"))
        == "https://example.com:8080/new?a=1#top"
    )
    assert (
        str(base.copy_with(raw_path=b"/new", fragment="top"))
        == "https://example.com:8080/new#top"
    )

    # raw_path + netloc (non-overlapping composite pairs)
    assert (
        str(base.copy_with(raw_path=b"/new", netloc=b"other.com:8443"))
        == "https://other.com:8443/new#old"
    )

    # netloc + path + params (clears previous port and keeps path & params)
    assert (
        str(base.copy_with(netloc=b"other.com", path="/new", params={"k": "v"}))
        == "https://other.com/new?k=v#old"
    )

    # Constructing from scratch with non-overlapping composite kwargs
    built = httpx.URL(
        scheme="https",
        netloc=b"[::1]:8443",
        raw_path=b"/api?v=1",
        fragment="sec",
    )
    assert str(built) == "https://[::1]:8443/api?v=1#sec"

    # Relative & hostless copy_with(raw_path=...) fallback path in _copy_with_raw_path
    assert str(httpx.URL("/rel?old=1").copy_with(raw_path=b"/new?a=2")) == "/new?a=2"
    assert str(httpx.URL("https:/a").copy_with(raw_path=b"/b?c=3")) == "https:/b?c=3"
    assert (
        str(httpx.URL("/rel?old=1#f1").copy_with(raw_path=b"/new?a=2", fragment="f2"))
        == "/new?a=2#f2"
    )

    # PR-19C userinfo + password merge contract preserved
    creds = httpx.URL("https://alice:pw@example.com/").copy_with(
        userinfo=b"bob:old", password="new"
    )
    assert creds.username == "bob"
    assert creds.password == "new"

    # TypeError checks still run before conflict checks
    with pytest.raises(TypeError):
        httpx.URL("https://example.com/", raw_path="/not-bytes", params={"x": "1"})
    with pytest.raises(TypeError):
        httpx.URL("https://example.com/", bogus="1", raw_path=b"/new")
