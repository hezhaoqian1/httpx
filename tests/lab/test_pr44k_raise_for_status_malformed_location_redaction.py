from __future__ import annotations

import pytest

import httpx


@pytest.mark.parametrize(
    ("raw_location", "expected_masked"),
    [
        (
            "https://alice:S3CR3T@evil.com:badport/x",
            "https://alice:[secure]@evil.com:badport/x",
        ),
        (
            "https://alice:S3CR3T@[bad/x",
            "https://alice:[secure]@[bad/x",
        ),
        (
            "https://alice:S3CR3T\\evil@example.com/x",
            "https://alice:[secure]@example.com/x",
        ),
        (
            "//alice:S3CR3T@evil.com:badport/x",
            "//alice:[secure]@evil.com:badport/x",
        ),
        (
            "https://alice:p@ss:S3CR3T@evil.com:badport?q=1#frag",
            "https://alice:[secure]@evil.com:badport?q=1#frag",
        ),
        (
            "https://:S3CR3T@evil.com:badport#frag",
            "https://:[secure]@evil.com:badport#frag",
        ),
        (
            "  https://alice:S3CR3T@evil.com:badport",
            "  https://alice:[secure]@evil.com:badport",
        ),
    ],
)
def test_pr44k_raise_for_status_redacts_malformed_location_credentials(
    raw_location: str,
    expected_masked: str,
) -> None:
    req = httpx.Request("GET", "https://origin.example/start")
    resp = httpx.Response(302, headers={"Location": raw_location}, request=req)
    with pytest.raises(httpx.HTTPStatusError) as exc_info:
        resp.raise_for_status()
    msg = str(exc_info.value)
    assert "S3CR3T" not in msg
    assert expected_masked in msg


@pytest.mark.parametrize(
    "raw_location",
    [
        "https://[bad",
        "https://alice@evil.com:badport/x",
        "/relative/path?next=https://alice:keep@host\x7f",
        "not-a-valid-url\x7f",
    ],
)
def test_pr44k_raise_for_status_preserves_malformed_location_without_authority_secret(
    raw_location: str,
) -> None:
    req = httpx.Request("GET", "https://origin.example/start")
    resp = httpx.Response(302, headers={"Location": raw_location}, request=req)
    with pytest.raises(httpx.HTTPStatusError) as exc_info:
        resp.raise_for_status()
    assert f"Redirect location: '{raw_location}'" in str(exc_info.value)
