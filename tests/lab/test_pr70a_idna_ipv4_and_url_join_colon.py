from __future__ import annotations

import pytest

import httpx


@pytest.mark.parametrize(
    "bad_host",
    [
        "999\u3002999\u3002999\u3002999",
        "999\uff0e999\uff0e999\uff0e999",
        "999\uff61999\uff61999\uff61999",
        "0177\u30020\u30020\u30021",
        "0177\uff0e0\uff0e0\uff0e1",
        "0177\uff610\uff610\uff611",
        "127\u30020\u30020\u300201",
    ],
)
def test_pr70a_idna_unicode_dot_rejects_invalid_and_octal_ipv4(bad_host: str) -> None:
    with pytest.raises(httpx.InvalidURL, match="Invalid IPv4 address"):
        httpx.URL(f"http://{bad_host}/")


@pytest.mark.parametrize(
    ("raw_host", "expected_host"),
    [
        ("1\u30022\u30023\u30024", "1.2.3.4"),
        ("127\uff0e0\uff0e0\uff0e1", "127.0.0.1"),
        ("123\u3002example\u3002com", "123.example.com"),
        ("m\u00fcller.de", "m\u00fcller.de"),
    ],
)
def test_pr70a_idna_unicode_dot_preserves_valid_ipv4_and_domains(
    raw_host: str, expected_host: str
) -> None:
    url = httpx.URL(f"http://{raw_host}/")
    assert url.host == expected_host
    # Round-trip invariant holds.
    assert httpx.URL(str(url)) == url


@pytest.mark.parametrize(
    ("base", "rel", "expected"),
    [
        ("", "./:foo", "./:foo"),
        ("", "../:foo", "./:foo"),
        ("a", "./:foo", "./:foo"),
        ("a", "../:foo", "./:foo"),
        ("a/b", "../:foo", "/:foo"),
        ("", "./a:b", "./a:b"),
        ("https://example.com/a", "./:foo", "https://example.com/:foo"),
    ],
)
def test_pr70a_url_join_disambiguates_leading_colon_before_validate_path(
    base: str, rel: str, expected: str
) -> None:
    joined = httpx.URL(base).join(rel)
    assert str(joined) == expected
    assert httpx.URL(str(joined)) == joined


def test_pr70a_raw_leading_colon_remains_rejected() -> None:
    with pytest.raises(httpx.InvalidURL):
        httpx.URL("").join(":foo")
    with pytest.raises(httpx.InvalidURL):
        httpx.URL("").join(":https://evil.example/")
