from __future__ import annotations

from base64 import b64encode
from pathlib import Path

import pytest

import httpx


def _basic(user: str, password: str) -> str:
    token = b64encode(f"{user}:{password}".encode()).decode("ascii")
    return f"Basic {token}"


def _write_netrc(tmp_path: Path) -> str:
    netrc_path = tmp_path / ".netrc"
    netrc_path.write_text(
        "machine api.example.com login apiuser password apipass\n"
        "machine . login dotuser password dotpass\n"
        "default login defuser password defpass\n",
        encoding="utf-8",
    )
    return str(netrc_path)


def _echo_auth_handler(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200,
        json={"authorization": request.headers.get("authorization")},
    )


def test_pr61c_netrc_auth_skips_hostless_and_dot_only_urls_sync(
    tmp_path: Path,
) -> None:
    auth = httpx.NetRCAuth(_write_netrc(tmp_path))
    assert "" not in auth._hosts

    with httpx.Client(
        transport=httpx.MockTransport(_echo_auth_handler), auth=auth
    ) as client:
        for url in ("/relative", "https:///nohost", "https://./dot-only"):
            response = client.send(httpx.Request("GET", url))
            assert response.json() == {"authorization": None}

        preserved = client.send(
            httpx.Request(
                "GET",
                "/relative",
                headers={"Authorization": "Bearer explicit-token"},
            )
        )
        assert preserved.json() == {"authorization": "Bearer explicit-token"}

        default_resp = client.get("https://other.example.com/ok")
        assert default_resp.json() == {"authorization": _basic("defuser", "defpass")}

        host_resp = client.get("https://api.example.com./ok")
        assert host_resp.json() == {"authorization": _basic("apiuser", "apipass")}

    with httpx.Client(
        base_url="https://api.example.com",
        transport=httpx.MockTransport(_echo_auth_handler),
        auth=auth,
    ) as base_client:
        resolved = base_client.get("/relative")
        assert resolved.json() == {"authorization": _basic("apiuser", "apipass")}

    # Verify default-only netrc also never leaks to hostless or dot-only URLs.
    default_only_path = tmp_path / ".netrc-default-only"
    default_only_path.write_text(
        "default login defuser password defpass\n", encoding="utf-8"
    )
    default_only_auth = httpx.NetRCAuth(str(default_only_path))
    with httpx.Client(
        transport=httpx.MockTransport(_echo_auth_handler), auth=default_only_auth
    ) as default_client:
        for url in ("/relative", "https:///nohost", "https://./dot-only"):
            response = default_client.send(httpx.Request("GET", url))
            assert response.json() == {"authorization": None}
        ok = default_client.get("https://example.com/ok")
        assert ok.json() == {"authorization": _basic("defuser", "defpass")}


@pytest.mark.anyio
async def test_pr61c_netrc_auth_skips_hostless_and_dot_only_urls_async(
    tmp_path: Path,
) -> None:
    auth = httpx.NetRCAuth(_write_netrc(tmp_path))

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_echo_auth_handler), auth=auth
    ) as client:
        for url in ("/relative", "https:///nohost", "https://./dot-only"):
            response = await client.send(httpx.Request("GET", url))
            assert response.json() == {"authorization": None}

        preserved = await client.send(
            httpx.Request(
                "GET",
                "/relative",
                headers={"Authorization": "Bearer explicit-token"},
            )
        )
        assert preserved.json() == {"authorization": "Bearer explicit-token"}

        default_resp = await client.get("https://other.example.com/ok")
        assert default_resp.json() == {"authorization": _basic("defuser", "defpass")}

        host_resp = await client.get("https://api.example.com./ok")
        assert host_resp.json() == {"authorization": _basic("apiuser", "apipass")}

    async with httpx.AsyncClient(
        base_url="https://api.example.com",
        transport=httpx.MockTransport(_echo_auth_handler),
        auth=auth,
    ) as base_client:
        resolved = await base_client.get("/relative")
        assert resolved.json() == {"authorization": _basic("apiuser", "apipass")}
