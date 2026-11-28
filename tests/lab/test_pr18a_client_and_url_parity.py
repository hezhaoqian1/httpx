from __future__ import annotations

import typing

import pytest

import httpx


class _NonReadingSyncTransport(httpx.BaseTransport):
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.body_was_read: list[bool] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.body_was_read.append(hasattr(request, "_content"))
        return httpx.Response(200, text="ok")


class _NonReadingAsyncTransport(httpx.AsyncBaseTransport):
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.body_was_read: list[bool] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.body_was_read.append(hasattr(request, "_content"))
        return httpx.Response(200, text="ok")


def _make_ipv6_redirect_handler(
    seen: list[httpx.Request],
) -> typing.Callable[[httpx.Request], httpx.Response]:
    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/start":
            return httpx.Response(302, headers={"Location": "http://[::1]:8000/next"})
        if request.url.path == "/v4map":
            return httpx.Response(
                302, headers={"Location": "https://[::ffff:127.0.0.1]/next"}
            )
        return httpx.Response(200, text="ok")

    return _handler


def test_pr18a_sync_ipv6_canonical_redirect_updates_auto_host_and_keeps_custom() -> (
    None
):
    seen: list[httpx.Request] = []
    with httpx.Client(
        transport=httpx.MockTransport(_make_ipv6_redirect_handler(seen)),
        follow_redirects=True,
        trust_env=False,
    ) as client:
        r1 = client.get(
            "http://[0:0:0:0:0:0:0:1]:8000/start",
            headers={"Authorization": "Bearer tok"},
        )
        assert r1.status_code == 200
        assert seen[-1].headers["Host"] == "[::1]:8000"
        assert seen[-1].headers["Authorization"] == "Bearer tok"

        r2 = client.get("https://[::ffff:7f00:1]/v4map")
        assert r2.status_code == 200
        assert seen[-1].headers["Host"] == "[::ffff:127.0.0.1]"

        # Explicit user-overridden Host header on same-origin redirect is preserved
        r3 = client.get(
            "http://[0:0:0:0:0:0:0:1]:8000/start",
            headers={"Host": "custom.vhost.example"},
        )
        assert r3.status_code == 200
        assert seen[-1].headers["Host"] == "custom.vhost.example"


@pytest.mark.anyio
async def test_pr18a_async_ipv6_canonical_redirect_updates_auto_host_parity() -> None:
    seen: list[httpx.Request] = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_make_ipv6_redirect_handler(seen)),
        follow_redirects=True,
        trust_env=False,
    ) as client:
        r1 = await client.get(
            "http://[0:0:0:0:0:0:0:1]:8000/start",
            headers={"Authorization": "Bearer tok"},
        )
        assert r1.status_code == 200
        assert seen[-1].headers["Host"] == "[::1]:8000"
        assert seen[-1].headers["Authorization"] == "Bearer tok"

        r2 = await client.get("https://[::ffff:7f00:1]/v4map")
        assert r2.status_code == 200
        assert seen[-1].headers["Host"] == "[::ffff:127.0.0.1]"


def test_pr18a_sync_custom_auth_instance_and_monkeypatch_not_bypassed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Instance with requires_request_body=True reads body before transport
    tr = _NonReadingSyncTransport()
    auth_req_body = httpx.Auth()
    auth_req_body.requires_request_body = True
    with httpx.Client(transport=tr, auth=auth_req_body, trust_env=False) as client:
        resp = client.post("https://example.com/upload", content=iter([b"abc"]))
    assert resp.status_code == 200
    assert tr.body_was_read == [True]

    # 2. Instance with custom auth_flow attribute runs
    tr2 = _NonReadingSyncTransport()
    auth_custom_flow = httpx.Auth()

    def _custom_flow(
        request: httpx.Request,
    ) -> typing.Generator[httpx.Request, httpx.Response, None]:
        request.headers["X-Instance-Auth"] = "applied"
        yield request

    monkeypatch.setattr(auth_custom_flow, "auth_flow", _custom_flow)
    with httpx.Client(transport=tr2, auth=auth_custom_flow, trust_env=False) as client:
        client.get("https://example.com/")
    assert tr2.requests[0].headers["X-Instance-Auth"] == "applied"

    # 3. Class-level monkeypatch of Auth.auth_flow runs even with default auth
    tr3 = _NonReadingSyncTransport()

    def _class_flow(
        self: httpx.Auth, request: httpx.Request
    ) -> typing.Generator[httpx.Request, httpx.Response, None]:
        request.headers["X-Class-Auth"] = "patched"
        yield request

    monkeypatch.setattr(httpx.Auth, "auth_flow", _class_flow)
    with httpx.Client(transport=tr3, trust_env=False) as client:
        client.get("https://example.com/")
    assert tr3.requests[0].headers["X-Class-Auth"] == "patched"


@pytest.mark.anyio
async def test_pr18a_async_custom_auth_instance_and_monkeypatch_not_bypassed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tr = _NonReadingAsyncTransport()
    auth_req_body = httpx.Auth()
    auth_req_body.requires_request_body = True

    async def _abody() -> typing.AsyncIterator[bytes]:
        yield b"abc"

    async with httpx.AsyncClient(
        transport=tr, auth=auth_req_body, trust_env=False
    ) as client:
        resp = await client.post("https://example.com/upload", content=_abody())
    assert resp.status_code == 200
    assert tr.body_was_read == [True]

    tr2 = _NonReadingAsyncTransport()
    auth_custom_flow = httpx.Auth()

    def _custom_flow(
        request: httpx.Request,
    ) -> typing.Generator[httpx.Request, httpx.Response, None]:
        request.headers["X-Instance-Auth"] = "applied"
        yield request

    monkeypatch.setattr(auth_custom_flow, "auth_flow", _custom_flow)
    async with httpx.AsyncClient(
        transport=tr2, auth=auth_custom_flow, trust_env=False
    ) as client:
        await client.get("https://example.com/")
    assert tr2.requests[0].headers["X-Instance-Auth"] == "applied"

    tr3 = _NonReadingAsyncTransport()

    def _class_flow(
        self: httpx.Auth, request: httpx.Request
    ) -> typing.Generator[httpx.Request, httpx.Response, None]:
        request.headers["X-Class-Auth"] = "patched"
        yield request

    monkeypatch.setattr(httpx.Auth, "auth_flow", _class_flow)
    async with httpx.AsyncClient(transport=tr3, trust_env=False) as client:
        await client.get("https://example.com/")
    assert tr3.requests[0].headers["X-Class-Auth"] == "patched"


def test_pr18a_sync_negative_max_redirects_raises_immediately() -> None:
    hits = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal hits
        hits += 1  # pragma: no cover
        return httpx.Response(200)  # pragma: no cover

    with httpx.Client(
        transport=httpx.MockTransport(_handler),
        max_redirects=-1,
        trust_env=False,
    ) as client:
        with pytest.raises(httpx.TooManyRedirects):
            client.get("https://example.com/")
    assert hits == 0


@pytest.mark.anyio
async def test_pr18a_async_negative_max_redirects_raises_immediately() -> None:
    hits = 0

    async def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal hits
        hits += 1  # pragma: no cover
        return httpx.Response(200)  # pragma: no cover

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_handler),
        max_redirects=-1,
        trust_env=False,
    ) as client:
        with pytest.raises(httpx.TooManyRedirects):
            await client.get("https://example.com/")
    assert hits == 0


def test_pr18a_url_eq_transitivity_for_ambiguous_authorityless_paths() -> None:
    u1 = httpx.URL(scheme="http", path="//example.com/a")
    u2 = httpx.URL("http://example.com/a")
    assert (u1 == u2) is False
    assert (u1 == str(u2)) is False
    assert (u2 == str(u2)) is True

    # Schemeless path with ':' in first segment must also preserve transitivity
    u_evil = httpx.URL(path="http://evil.com")
    u_real = httpx.URL("http://evil.com")
    assert (u_evil == u_real) is False
    assert (u_evil == str(u_real)) is False

    u_colon = httpx.URL(path="foo:bar")
    assert (u_colon == httpx.URL("foo:bar")) is False
    assert (u_colon == "foo:bar") is False

    # Unambiguous relative path with ':' after '/' stays True
    assert httpx.URL(path="foo/bar:baz") == "foo/bar:baz"
    assert httpx.URL(path="123:bar") == "123:bar"
