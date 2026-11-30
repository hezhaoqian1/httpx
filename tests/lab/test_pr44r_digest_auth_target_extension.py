from __future__ import annotations

import hashlib
import re

import pytest

import httpx


def _parse_digest_authorization(header: str) -> dict[str, str]:
    assert header.startswith("Digest ")
    params: dict[str, str] = {}
    for match in re.finditer(r'([a-zA-Z0-9_*]+)=(?:"([^"]*)"|([^,\s]+))', header[7:]):
        key = match.group(1)
        val = match.group(2) if match.group(2) is not None else match.group(3)
        params[key] = val
    return params


def _verify_digest_response(
    *,
    header: str,
    username: str,
    password: str,
    method: str,
    expected_uri: str,
) -> None:
    params = _parse_digest_authorization(header)
    assert params["uri"] == expected_uri
    ha1 = hashlib.sha256(
        f"{username}:{params['realm']}:{password}".encode("ascii")
    ).hexdigest()
    ha2 = hashlib.sha256(f"{method}:{expected_uri}".encode("ascii")).hexdigest()
    expected = hashlib.sha256(
        f"{ha1}:{params['nonce']}:{params['nc']}:{params['cnonce']}:"
        f"{params['qop']}:{ha2}".encode("ascii")
    ).hexdigest()
    assert params["response"] == expected


def _make_digest_echo_handler(
    expected_uri: str,
    expected_method: str,
    seen_auth: list[str],
) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("authorization")
        if auth is None:
            return httpx.Response(
                401,
                headers={
                    "WWW-Authenticate": (
                        'Digest realm="api", nonce="nonce-44r", '
                        'qop="auth", algorithm="SHA-256"'
                    )
                },
            )
        seen_auth.append(auth)
        _verify_digest_response(
            header=auth,
            username="alice",
            password="secret",
            method=expected_method,
            expected_uri=expected_uri,
        )
        return httpx.Response(200, text="ok")

    return httpx.MockTransport(handler)


def test_pr44r_sync_digest_auth_honors_extensions_target() -> None:
    # 1. bytes override (different raw path + query than request.url.raw_path)
    seen_override: list[str] = []
    auth = httpx.DigestAuth("alice", "secret")
    with httpx.Client(
        transport=_make_digest_echo_handler("/raw/override?x=1", "GET", seen_override),
        auth=auth,
        trust_env=False,
    ) as client:
        r1 = client.get(
            "https://example.com/ignored",
            extensions={"target": b"/raw/override?x=1"},
        )
        assert r1.status_code == 200
        # Cached preemptive second request also honors extensions["target"]
        r2 = client.get(
            "https://example.com/ignored-again",
            extensions={"target": b"/raw/override?x=1"},
        )
        assert r2.status_code == 200
    assert len(seen_override) == 2

    # 2. OPTIONS * with extensions={"target": b"*"}
    seen_options: list[str] = []
    with httpx.Client(
        transport=_make_digest_echo_handler("*", "OPTIONS", seen_options),
        auth=httpx.DigestAuth("alice", "secret"),
        trust_env=False,
    ) as client:
        r_opt = client.options(
            "https://example.com/",
            extensions={"target": b"*"},
        )
        assert r_opt.status_code == 200
    assert len(seen_options) == 1

    # 3. str target override
    seen_str: list[str] = []
    with httpx.Client(
        transport=_make_digest_echo_handler("/str-target", "GET", seen_str),
        auth=httpx.DigestAuth("alice", "secret"),
        trust_env=False,
    ) as client:
        r_str = client.get(
            "https://example.com/ignored",
            extensions={"target": "/str-target"},
        )
        assert r_str.status_code == 200
    assert len(seen_str) == 1

    # 4. extensions={"target": None} falls back to request.url.raw_path
    seen_none: list[str] = []
    with httpx.Client(
        transport=_make_digest_echo_handler("/fallback?k=v", "GET", seen_none),
        auth=httpx.DigestAuth("alice", "secret"),
        trust_env=False,
    ) as client:
        r_none = client.get(
            "https://example.com/fallback?k=v",
            extensions={"target": None},
        )
        assert r_none.status_code == 200
    assert len(seen_none) == 1


@pytest.mark.anyio
async def test_pr44r_async_digest_auth_honors_extensions_target() -> None:
    seen_override: list[str] = []
    async with httpx.AsyncClient(
        transport=_make_digest_echo_handler("/raw/override?x=1", "GET", seen_override),
        auth=httpx.DigestAuth("alice", "secret"),
        trust_env=False,
    ) as client:
        r1 = await client.get(
            "https://example.com/ignored",
            extensions={"target": b"/raw/override?x=1"},
        )
        assert r1.status_code == 200
    assert len(seen_override) == 1

    seen_options: list[str] = []
    async with httpx.AsyncClient(
        transport=_make_digest_echo_handler("*", "OPTIONS", seen_options),
        auth=httpx.DigestAuth("alice", "secret"),
        trust_env=False,
    ) as client:
        r_opt = await client.options(
            "https://example.com/",
            extensions={"target": b"*"},
        )
        assert r_opt.status_code == 200
    assert len(seen_options) == 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    "bad_target",
    [
        "/caf\u00e9",
        b"/bad\r\nHeader: injected",
        b"/bad target",
        b'/a",evil="1',
        b'/a"b',
        b"/a\\b",
        '/a"b',
        b"",
        "",
        123,
    ],
)
async def test_pr44r_invalid_extensions_target_raises_protocol_error(
    bad_target: object,
) -> None:
    def challenge_handler(request: httpx.Request) -> httpx.Response:
        if request.headers.get("authorization") is not None:
            return httpx.Response(200, text="ok")
        return httpx.Response(
            401,
            headers={
                "WWW-Authenticate": (
                    'Digest realm="api", nonce="nonce-44r", qop="auth"'
                )
            },
        )

    # 1. Sync Client: challenge retry & cached preemptive path
    sync_auth = httpx.DigestAuth("alice", "secret")
    with httpx.Client(
        transport=httpx.MockTransport(challenge_handler),
        auth=sync_auth,
        trust_env=False,
    ) as client:
        with pytest.raises(httpx.ProtocolError, match="Digest auth field"):
            client.get(
                "https://example.com/path",
                extensions={"target": bad_target},
            )

        # Prime cached Digest challenge, then verify preemptive path rejects bad_target
        primed_sync = client.get("https://example.com/valid")
        assert primed_sync.status_code == 200
        with pytest.raises(httpx.ProtocolError, match="Digest auth field"):
            client.get(
                "https://example.com/path",
                extensions={"target": bad_target},
            )

    # 2. AsyncClient (asyncio & trio): exact 1:1 parity on challenge & preemptive paths
    async_auth = httpx.DigestAuth("alice", "secret")
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(challenge_handler),
        auth=async_auth,
        trust_env=False,
    ) as aclient:
        with pytest.raises(httpx.ProtocolError, match="Digest auth field"):
            await aclient.get(
                "https://example.com/path",
                extensions={"target": bad_target},
            )

        primed_async = await aclient.get("https://example.com/valid")
        assert primed_async.status_code == 200
        with pytest.raises(httpx.ProtocolError, match="Digest auth field"):
            await aclient.get(
                "https://example.com/path",
                extensions={"target": bad_target},
            )
