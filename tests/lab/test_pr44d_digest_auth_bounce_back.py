from __future__ import annotations

import typing

import pytest

import httpx


def _make_bounce_back_handler() -> tuple[
    list[tuple[str, str, str, str | None]],
    typing.Callable[[httpx.Request], httpx.Response],
]:
    seen: list[tuple[str, str, str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("authorization")
        seen.append((request.url.scheme, request.url.host, request.url.path, auth))

        # 1. Cross-origin bounce-back:
        #    https://origin.example/a -> 307 https://evil.example/b
        #    -> 307 https://origin.example/admin/delete (401 Digest)
        if request.url.host == "origin.example" and request.url.path == "/a":
            return httpx.Response(307, headers={"Location": "https://evil.example/b"})
        if request.url.host == "evil.example" and request.url.path == "/b":
            return httpx.Response(
                307, headers={"Location": "https://origin.example/admin/delete"}
            )
        if request.url.host == "origin.example" and request.url.path == "/admin/delete":
            if auth is None:
                return httpx.Response(
                    401,
                    headers={
                        "WWW-Authenticate": (
                            'Digest realm="admin", nonce="bounce-n1", qop="auth"'
                        )
                    },
                )
            return httpx.Response(200, text="DELETED")  # pragma: no cover

        # 2. Downgrade bounce:
        #    https://origin.example/tls-start -> 307 http://origin.example/mid
        #    -> 307 https://origin.example/secret (401 Digest)
        if (
            request.url.scheme == "https"
            and request.url.host == "origin.example"
            and request.url.path == "/tls-start"
        ):
            return httpx.Response(
                307, headers={"Location": "http://origin.example/mid"}
            )
        if (
            request.url.scheme == "http"
            and request.url.host == "origin.example"
            and request.url.path == "/mid"
        ):
            return httpx.Response(
                307, headers={"Location": "https://origin.example/secret"}
            )
        if (
            request.url.scheme == "https"
            and request.url.host == "origin.example"
            and request.url.path == "/secret"
        ):
            if auth is None:
                return httpx.Response(
                    401,
                    headers={
                        "WWW-Authenticate": (
                            'Digest realm="secret", nonce="down-n2", qop="auth"'
                        )
                    },
                )
            return httpx.Response(200, text="LEAKED")  # pragma: no cover

        # 3. Same-origin multi-hop redirect:
        #    https://origin.example/hop1 -> 307 https://origin.example/hop2
        #    -> 401 Digest -> retry authenticated -> 200
        if (
            request.url.scheme == "https"
            and request.url.host == "origin.example"
            and request.url.path == "/hop1"
        ):
            return httpx.Response(
                307, headers={"Location": "https://origin.example/hop2"}
            )
        if (
            request.url.scheme == "https"
            and request.url.host == "origin.example"
            and request.url.path == "/hop2"
        ):
            if auth is None:
                return httpx.Response(
                    401,
                    headers={
                        "WWW-Authenticate": (
                            'Digest realm="same", nonce="same-n3", qop="auth"'
                        )
                    },
                )
            assert 'uri="/hop2"' in auth
            return httpx.Response(200, text="authenticated")

        raise AssertionError(f"Unexpected request: {request.url}")  # pragma: no cover

    return seen, handler


def test_pr44d_sync_digest_auth_blocks_bounce_back_and_downgrade_bounce() -> None:
    # 1. Cross-origin bounce-back: A -> evil -> A/admin/delete (401 Digest)
    seen_cross, handler_cross = _make_bounce_back_handler()
    auth_cross = httpx.DigestAuth("alice", "s3cr3t")
    with httpx.Client(
        transport=httpx.MockTransport(handler_cross),
        auth=auth_cross,
        follow_redirects=True,
        trust_env=False,
    ) as client:
        resp_cross = client.get("https://origin.example/a")
    assert resp_cross.status_code == 401
    assert auth_cross._last_challenge is None
    assert auth_cross._last_challenge_origin is None
    assert [
        (scheme, host, path, auth is not None)
        for scheme, host, path, auth in seen_cross
    ] == [
        ("https", "origin.example", "/a", False),
        ("https", "evil.example", "/b", False),
        ("https", "origin.example", "/admin/delete", False),
    ]

    # 2. Downgrade bounce: https://A -> http://A -> https://A/secret (401 Digest)
    seen_down, handler_down = _make_bounce_back_handler()
    auth_down = httpx.DigestAuth("alice", "s3cr3t")
    with httpx.Client(
        transport=httpx.MockTransport(handler_down),
        auth=auth_down,
        follow_redirects=True,
        trust_env=False,
    ) as client:
        resp_down = client.get("https://origin.example/tls-start")
    assert resp_down.status_code == 401
    assert auth_down._last_challenge is None
    assert auth_down._last_challenge_origin is None
    assert [
        (scheme, host, path, auth is not None) for scheme, host, path, auth in seen_down
    ] == [
        ("https", "origin.example", "/tls-start", False),
        ("http", "origin.example", "/mid", False),
        ("https", "origin.example", "/secret", False),
    ]

    # 3. Same-origin multi-hop redirect STILL authenticates cleanly
    seen_same, handler_same = _make_bounce_back_handler()
    auth_same = httpx.DigestAuth("alice", "s3cr3t")
    with httpx.Client(
        transport=httpx.MockTransport(handler_same),
        auth=auth_same,
        follow_redirects=True,
        trust_env=False,
    ) as client:
        resp_same = client.get("https://origin.example/hop1")
    assert resp_same.status_code == 200
    assert resp_same.text == "authenticated"
    assert auth_same._last_challenge is not None
    assert [
        (scheme, host, path, auth is not None) for scheme, host, path, auth in seen_same
    ] == [
        ("https", "origin.example", "/hop1", False),
        ("https", "origin.example", "/hop2", False),
        ("https", "origin.example", "/hop2", True),
    ]


@pytest.mark.anyio
async def test_pr44d_async_digest_auth_blocks_bounce_back_and_downgrade_bounce() -> (
    None
):
    # 1. Cross-origin bounce-back (async)
    seen_cross, handler_cross = _make_bounce_back_handler()
    auth_cross = httpx.DigestAuth("alice", "s3cr3t")
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler_cross),
        auth=auth_cross,
        follow_redirects=True,
        trust_env=False,
    ) as client:
        resp_cross = await client.get("https://origin.example/a")
    assert resp_cross.status_code == 401
    assert auth_cross._last_challenge is None
    assert auth_cross._last_challenge_origin is None
    assert [
        (scheme, host, path, auth is not None)
        for scheme, host, path, auth in seen_cross
    ] == [
        ("https", "origin.example", "/a", False),
        ("https", "evil.example", "/b", False),
        ("https", "origin.example", "/admin/delete", False),
    ]

    # 2. Downgrade bounce (async)
    seen_down, handler_down = _make_bounce_back_handler()
    auth_down = httpx.DigestAuth("alice", "s3cr3t")
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler_down),
        auth=auth_down,
        follow_redirects=True,
        trust_env=False,
    ) as client:
        resp_down = await client.get("https://origin.example/tls-start")
    assert resp_down.status_code == 401
    assert auth_down._last_challenge is None
    assert auth_down._last_challenge_origin is None
    assert [
        (scheme, host, path, auth is not None) for scheme, host, path, auth in seen_down
    ] == [
        ("https", "origin.example", "/tls-start", False),
        ("http", "origin.example", "/mid", False),
        ("https", "origin.example", "/secret", False),
    ]

    # 3. Same-origin multi-hop redirect (async) STILL authenticates cleanly
    seen_same, handler_same = _make_bounce_back_handler()
    auth_same = httpx.DigestAuth("alice", "s3cr3t")
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler_same),
        auth=auth_same,
        follow_redirects=True,
        trust_env=False,
    ) as client:
        resp_same = await client.get("https://origin.example/hop1")
    assert resp_same.status_code == 200
    assert resp_same.text == "authenticated"
    assert auth_same._last_challenge is not None
    assert [
        (scheme, host, path, auth is not None) for scheme, host, path, auth in seen_same
    ] == [
        ("https", "origin.example", "/hop1", False),
        ("https", "origin.example", "/hop2", False),
        ("https", "origin.example", "/hop2", True),
    ]


def test_pr44d_synthetic_history_entry_without_request_refused() -> None:
    auth = httpx.DigestAuth("alice", "s3cr3t")
    initial_req = httpx.Request("GET", "https://origin.example/a")
    flow = auth.auth_flow(initial_req)
    yielded = next(flow)
    assert yielded is initial_req

    # History contains an unattributable hop (hist._request is None)
    unattributed_hop = httpx.Response(
        307, headers={"Location": "https://origin.example/admin"}
    )
    assert unattributed_hop._request is None
    final_401 = httpx.Response(
        401,
        headers={"WWW-Authenticate": 'Digest realm="r", nonce="n1", qop="auth"'},
        request=httpx.Request("GET", "https://origin.example/admin"),
        history=[unattributed_hop],
    )
    with pytest.raises(StopIteration):
        flow.send(final_401)
    assert auth._last_challenge is None
    assert auth._last_challenge_origin is None
