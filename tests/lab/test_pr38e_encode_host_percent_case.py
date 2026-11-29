from __future__ import annotations

import pytest

import httpx


@pytest.mark.parametrize(
    ("raw_url", "expected_host"),
    [
        ("https://example.com<x>/", "example.com%3cx%3e"),
        ("https://Example.COM<X>/path?a=1", "example.com%3cx%3e"),
        ("http://a b.example/foo", "a%20b.example"),
        ("https://host^name/path", "host%5ename"),
        ("https://a<b^c>d.example/", "a%3cb%5ec%3ed.example"),
    ],
)
def test_pr38e_encode_host_percent_escapes_lowercase_and_roundtrips(
    raw_url: str, expected_host: str
) -> None:
    u1 = httpx.URL(raw_url)
    assert u1.host == expected_host
    assert u1.raw_host == expected_host.encode("ascii")

    serialized = str(u1)
    u2 = httpx.URL(serialized)

    # Round-trip equality, hash consistency, and URL.__eq__ transitivity with str
    assert u1 == serialized
    assert u2 == serialized
    assert u1 == u2
    assert u2 == u1
    assert hash(u1) == hash(u2)
    assert len({u1, u2}) == 1


@pytest.mark.parametrize(
    ("new_host", "expected_host"),
    [
        ("evil.com/path", "evil.com%2fpath"),
        ("host?query", "host%3fquery"),
        ("host#frag", "host%23frag"),
        ("host<tag>", "host%3ctag%3e"),
        ("host%2Fupper", "host%2fupper"),
    ],
)
def test_pr38e_copy_with_host_percent_escapes_idempotent(
    new_host: str, expected_host: str
) -> None:
    base = httpx.URL("https://example.com/resource")
    u1 = base.copy_with(host=new_host)
    assert u1.host == expected_host
    assert u1.raw_host == expected_host.encode("ascii")

    s = str(u1)
    u2 = httpx.URL(s)
    assert u1 == s
    assert u2 == s
    assert u1 == u2
    assert hash(u1) == hash(u2)
    assert u1.copy_with(host=u1.host) == u1
