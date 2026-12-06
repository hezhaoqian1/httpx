from __future__ import annotations

import pytest

import httpx


@pytest.mark.parametrize(
    ("raw_location", "expected_masked"),
    [
        (
            "://user:secret@evil.com:abc/path",
            "://user:[secure]@evil.com:abc/path",
        ),
        (
            "://user:topsecret@evil.com:bad/next?k=v#frag",
            "://user:[secure]@evil.com:bad/next?k=v#frag",
        ),
        (
            "://user:p@ss:word@evil.com:bad/a",
            "://user:[secure]@evil.com:bad/a",
        ),
        (
            "://user:secret@evil.com/a\x7fb",
            "://user:[secure]@evil.com/a\x7fb",
        ),
        (
            "https://user:secret@evil.com:abc/path",
            "https://user:[secure]@evil.com:abc/path",
        ),
        (
            "//user:secret@evil.com:abc/path",
            "//user:[secure]@evil.com:abc/path",
        ),
    ],
)
@pytest.mark.anyio
async def test_pr71a_raise_for_status_masks_malformed_schemeless_location_credentials(
    raw_location: str,
    expected_masked: str,
) -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": raw_location})

    with httpx.Client(transport=httpx.MockTransport(_handler)) as sc:
        rs = sc.get("https://trusted.example/start")
        with pytest.raises(httpx.HTTPStatusError) as exc_s:
            rs.raise_for_status()
        msg_s = str(exc_s.value)
        assert expected_masked in msg_s
        assert "secret" not in msg_s
        assert "p@ss:word" not in msg_s

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as ac:
        ra = await ac.get("https://trusted.example/start")
        with pytest.raises(httpx.HTTPStatusError) as exc_a:
            ra.raise_for_status()
        msg_a = str(exc_a.value)
        assert expected_masked in msg_a
        assert "secret" not in msg_a
        assert "p@ss:word" not in msg_a


@pytest.mark.parametrize(
    "raw_location",
    [
        "://useronly@evil.com:abc/path",
        "relative/path:with:colon@host/a\x7fb",
        "/path/://user:secret@evil.com:abc/a\x7fb",
    ],
)
def test_pr71a_malformed_location_without_authority_password_unchanged(
    raw_location: str,
) -> None:
    req = httpx.Request("GET", "https://trusted.example/start")
    resp = httpx.Response(302, headers={"Location": raw_location}, request=req)
    with pytest.raises(httpx.HTTPStatusError) as exc_info:
        resp.raise_for_status()
    assert f"Redirect location: '{raw_location}'" in str(exc_info.value)


def test_pr71a_malformed_schemeless_location_with_leading_whitespace() -> None:
    assert (
        httpx._models._mask_malformed_location_credentials(
            "  ://user:topsecret@evil.com:abc/next?k=v#frag"
        )
        == "  ://user:[secure]@evil.com:abc/next?k=v#frag"
    )
