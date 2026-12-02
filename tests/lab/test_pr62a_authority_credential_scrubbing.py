from __future__ import annotations

import pytest

import httpx
from httpx._urlparse import AUTHORITY_REGEX

SECRET = "SUPERSECRET_PW_99123"


@pytest.mark.parametrize(
    "bad_url",
    [
        f"https://alice:{SECRET}@evil.com\\foo/",
        f"https://alice:{SECRET}@[::1]8080/",
        f"https://alice:{SECRET}@evil]host/",
        f"https://alice:{SECRET}@[unclosed/",
        f"https://alice:p@ss:{SECRET}@[::1]8080/",
        f"https://:{SECRET}@[::1]8080/",
        f"https://alice:{SECRET}@example.com:notaport/",
    ],
)
def test_pr62a_url_and_proxy_never_leak_password_in_invalid_authority_or_port(
    bad_url: str,
) -> None:
    with pytest.raises(httpx.InvalidURL) as exc_info:
        httpx.URL(bad_url)
    msg = str(exc_info.value)
    assert SECRET not in msg
    if "notaport" not in bad_url:
        assert "[secure]@" in msg

    with pytest.raises(httpx.InvalidURL) as proxy_exc:
        httpx.Proxy(bad_url)
    assert SECRET not in str(proxy_exc.value)


def test_pr62a_authority_regex_no_userinfo_backtracking_and_non_secret_preserved() -> (
    None
):
    assert AUTHORITY_REGEX.fullmatch(f"alice:{SECRET}@[::1]8080") is None
    assert AUTHORITY_REGEX.fullmatch(f"alice:{SECRET}@evil]host") is None

    # Username-only and credential-free invalid authorities keep diagnostic text.
    with pytest.raises(httpx.InvalidURL, match=r"alice@evil\]host"):
        httpx.URL("https://alice@evil]host/")

    with pytest.raises(httpx.InvalidURL, match=r"evil\.com\\\\foo"):
        httpx.URL("https://evil.com\\foo/")

    # Valid credentials (including '@' inside password and IPv6 host) still parse.
    parsed = httpx.URL(f"https://alice:my@{SECRET}@[::1]:8443/path")
    assert parsed.username == "alice"
    assert parsed.password == f"my@{SECRET}"
    assert parsed.userinfo == f"alice:my%40{SECRET}".encode("ascii")
    assert parsed.host == "::1"
    assert parsed.port == 8443

    # Empty userinfo ('@host') and empty password ('user:@host') still parse.
    u_empty_user = httpx.URL("https://@example.com/")
    assert u_empty_user.userinfo == b""
    assert u_empty_user.host == "example.com"

    u_empty_pw = httpx.URL("https://alice:@example.com/")
    assert u_empty_pw.username == "alice"
    assert u_empty_pw.password == ""


@pytest.mark.parametrize(
    "bad_location",
    [
        f"https://alice:{SECRET}@[::1]8080/",
        f"https://alice:{SECRET}@evil.com\\foo/",
        f"https://alice:{SECRET}@evil]host/",
    ],
)
def test_pr62a_sync_redirect_invalid_location_scrubs_password(
    bad_location: str,
) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": bad_location})

    with httpx.Client(
        transport=httpx.MockTransport(handler), follow_redirects=True
    ) as client:
        with pytest.raises(httpx.RemoteProtocolError) as exc_info:
            client.get("https://origin.example.com/start")
    msg = str(exc_info.value)
    assert SECRET not in msg
    assert "[secure]@" in msg


@pytest.mark.anyio
@pytest.mark.parametrize(
    "bad_location",
    [
        f"https://alice:{SECRET}@[::1]8080/",
        f"https://alice:{SECRET}@evil.com\\foo/",
        f"https://alice:{SECRET}@evil]host/",
    ],
)
async def test_pr62a_async_redirect_invalid_location_scrubs_password(
    bad_location: str,
) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": bad_location})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), follow_redirects=True
    ) as client:
        with pytest.raises(httpx.RemoteProtocolError) as exc_info:
            await client.get("https://origin.example.com/start")
    msg = str(exc_info.value)
    assert SECRET not in msg
    assert "[secure]@" in msg
