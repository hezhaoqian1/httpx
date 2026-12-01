from __future__ import annotations

import typing
from http.cookiejar import CookieJar, DefaultCookiePolicy

import anyio
import pytest

import httpx
from httpx._types import AsyncByteStream, SyncByteStream


class _StreamingSyncBody(SyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks
        self.closed = False

    def __iter__(self) -> typing.Iterator[bytes]:
        yield from self._chunks

    def close(self) -> None:
        self.closed = True


class _StreamingAsyncBody(AsyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks
        self.closed = False

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk

    async def aclose(self) -> None:
        self.closed = True


# ---------------------------------------------------------------------------
# Finding #1 (P1): Response hooks iterating/closing intermediate 302/401
# responses must not crash _read_bounded / _aread_bounded.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("hook_action", ["iter_bytes", "partial_raw", "close"])
def test_pr50a_sync_hook_consumed_or_closed_intermediate(
    hook_action: str,
) -> None:
    seen_intermediate: list[httpx.Response] = []
    held_iters: list[typing.Iterator[bytes]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/redir":
            return httpx.Response(
                302,
                headers={"Location": "/final"},
                stream=_StreamingSyncBody([b"a", b"b"]),
            )
        if request.url.path == "/auth":
            if "authorization" in request.headers:
                return httpx.Response(200, text="authed")
            return httpx.Response(
                401,
                headers={
                    "WWW-Authenticate": 'Digest realm="r", nonce="n1", qop="auth"'
                },
                stream=_StreamingSyncBody([b"un", b"auth"]),
            )
        return httpx.Response(200, text="final")

    def resp_hook(response: httpx.Response) -> None:
        if response.status_code in (302, 401):
            seen_intermediate.append(response)
            if hook_action == "iter_bytes":
                list(response.iter_bytes())
            elif hook_action == "partial_raw":
                raw_iter = response.iter_raw()
                next(raw_iter)
                held_iters.append(raw_iter)
            else:
                response.close()

    with httpx.Client(
        transport=httpx.MockTransport(handler),
        follow_redirects=True,
        event_hooks={"response": [resp_hook]},
    ) as client:
        r1 = client.get("https://example.org/redir")
        assert r1.status_code == 200
        assert r1.text == "final"

        with client.stream("GET", "https://example.org/redir") as r2:
            assert r2.status_code == 200
            assert r2.read() == b"final"

        r3 = client.get(
            "https://example.org/auth",
            auth=httpx.DigestAuth("alice", "secret"),
        )
        assert r3.status_code == 200
        assert r3.text == "authed"

    assert len(seen_intermediate) == 3
    assert all(resp.is_closed for resp in seen_intermediate)


@pytest.mark.anyio
@pytest.mark.parametrize("hook_action", ["iter_bytes", "partial_raw", "close"])
async def test_pr50a_async_hook_consumed_or_closed_intermediate(
    hook_action: str,
) -> None:
    seen_intermediate: list[httpx.Response] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/redir":
            return httpx.Response(
                302,
                headers={"Location": "/final"},
                stream=_StreamingAsyncBody([b"a", b"b"]),
            )
        if request.url.path == "/auth":
            if "authorization" in request.headers:
                return httpx.Response(200, text="authed")
            return httpx.Response(
                401,
                headers={
                    "WWW-Authenticate": 'Digest realm="r", nonce="n1", qop="auth"'
                },
                stream=_StreamingAsyncBody([b"un", b"auth"]),
            )
        return httpx.Response(200, text="final")

    async def resp_hook(response: httpx.Response) -> None:
        if response.status_code in (302, 401):
            seen_intermediate.append(response)
            if hook_action == "iter_bytes":
                async for _ in response.aiter_bytes():
                    pass
            elif hook_action == "partial_raw":
                raw_aiter = response.aiter_raw()
                await raw_aiter.__anext__()
            else:
                await response.aclose()

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        follow_redirects=True,
        event_hooks={"response": [resp_hook]},
    ) as client:
        r1 = await client.get("https://example.org/redir")
        assert r1.status_code == 200
        assert r1.text == "final"

        async with client.stream("GET", "https://example.org/redir") as r2:
            assert r2.status_code == 200
            assert await r2.aread() == b"final"

        r3 = await client.get(
            "https://example.org/auth",
            auth=httpx.DigestAuth("alice", "secret"),
        )
        assert r3.status_code == 200
        assert r3.text == "authed"

    assert len(seen_intermediate) == 3
    assert all(resp.is_closed for resp in seen_intermediate)


# ---------------------------------------------------------------------------
# Finding #3 (P1): Assigning client.base_url after Client(cookies=...) must
# scope existing domainless cookies to the new base_url.
# ---------------------------------------------------------------------------


def test_pr50a_sync_base_url_setter_scopes_existing_domainless_cookies() -> None:
    seen: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url), request.headers.get("cookie")))
        return httpx.Response(200)

    with httpx.Client(
        transport=httpx.MockTransport(handler),
        cookies={"sid": "SECRET"},
    ) as client:
        client.base_url = "https://origin.example"
        client.get("/me")
        client.get("https://evil.example/steal")
        client.get("http://origin.example/downgrade")
        # Re-assigning base_url must NOT re-bind already-scoped origin.example cookies.
        client.base_url = "https://other.example"
        client.get("/other")
        # Empty base_url is a no-op.
        client.base_url = ""

    assert seen == [
        ("https://origin.example/me", "sid=SECRET"),
        ("https://evil.example/steal", None),
        ("http://origin.example/downgrade", None),
        ("https://other.example/other", None),
    ]


def test_pr50a_base_url_setter_preserves_policy_and_empty_or_scoped_jar() -> None:
    # Empty cookies + base_url assignment is a no-op.
    c_empty = httpx.Client()
    jar_empty = c_empty.cookies.jar
    c_empty.base_url = "https://origin.example"
    assert c_empty.cookies.jar is jar_empty
    c_empty.close()

    # Already-scoped CookieJar preserves jar identity & policy.
    scoped_cookies = httpx.Cookies()
    scoped_cookies.set("a", "1", domain="a.example")
    c_scoped = httpx.Client(cookies=scoped_cookies)
    jar_scoped = c_scoped.cookies.jar
    c_scoped.base_url = "https://origin.example"
    assert c_scoped.cookies.jar is jar_scoped
    c_scoped.close()

    # Custom DefaultCookiePolicy(blocked_domains=...) is preserved on re-scoping.
    policy = DefaultCookiePolicy(blocked_domains=["origin.example"])
    jar = CookieJar(policy=policy)
    c_policy = httpx.Client(cookies=jar)
    c_policy.cookies.set("sid", "SECRET")
    c_policy.base_url = "https://origin.example"
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("cookie"))
        return httpx.Response(200)

    c_policy._transport = httpx.MockTransport(handler)
    c_policy.get("/blocked")
    c_policy.close()
    assert seen == [None]


@pytest.mark.anyio
async def test_pr50a_async_base_url_setter_scopes_existing_domainless_cookies() -> None:
    seen: list[tuple[str, str | None]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url), request.headers.get("cookie")))
        return httpx.Response(200)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        cookies={"sid": "SECRET"},
    ) as client:
        client.base_url = "https://origin.example"
        await client.get("/me")
        await client.get("https://evil.example/steal")
        await client.get("http://origin.example/downgrade")

    assert seen == [
        ("https://origin.example/me", "sid=SECRET"),
        ("https://evil.example/steal", None),
        ("http://origin.example/downgrade", None),
    ]


# ---------------------------------------------------------------------------
# Finding #6 (P2): Relative/hostless URLs with cookies must not crash in
# stdlib urllib.request with raw ValueError("unknown url type").
# ---------------------------------------------------------------------------


def test_pr50a_sync_relative_and_hostless_urls_with_cookies() -> None:
    req = httpx.Request("GET", "/relative", cookies={"a": "1"})
    assert "cookie" not in req.headers

    req_no_host = httpx.Request("GET", "http:///path", cookies={"a": "1"})
    assert "cookie" not in req_no_host.headers

    jar = httpx.Cookies()
    resp_rel = httpx.Response(
        200,
        headers={"Set-Cookie": "s=1; Path=/"},
        request=httpx.Request("GET", "/relative"),
    )
    jar.extract_cookies(resp_rel)
    assert len(jar) == 0

    resp_no_host = httpx.Response(
        200,
        headers={"Set-Cookie": "s=1; Path=/"},
        request=httpx.Request("GET", "http:///path"),
    )
    jar.extract_cookies(resp_no_host)
    assert len(jar) == 0

    with httpx.Client(cookies={"a": "1"}) as client:
        built = client.build_request("GET", "/relative")
        assert built.url == httpx.URL("/relative")
        assert "cookie" not in built.headers
        with pytest.raises(httpx.LocalProtocolError):
            client.get("/relative")


@pytest.mark.anyio
async def test_pr50a_async_relative_url_with_cookies() -> None:
    async with httpx.AsyncClient(cookies={"a": "1"}) as client:
        built = client.build_request("GET", "/relative")
        assert built.url == httpx.URL("/relative")
        assert "cookie" not in built.headers
        with pytest.raises(httpx.LocalProtocolError):
            await client.get("/relative")


# ---------------------------------------------------------------------------
# Finding #7 (P2): _send_single_request closes request.stream if
# _transport_for_url(request.url) raises.
# ---------------------------------------------------------------------------


def test_pr50a_sync_transport_for_url_error_closes_request_stream() -> None:
    stream = _StreamingSyncBody([b"payload"])

    def corrupt_url_hook(request: httpx.Request) -> None:
        if request.url.path == "/upload":
            request.url = "https://mutated.example/"  # type: ignore[assignment]

    with httpx.Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(200)),
        mounts={
            "https://other.example": httpx.MockTransport(
                lambda req: httpx.Response(200)
            )
        },
        event_hooks={"request": [corrupt_url_hook]},
    ) as client:
        req = httpx.Request("POST", "https://example.org/upload", stream=stream)
        with pytest.raises(AttributeError):
            client.send(req)
        assert client.get("https://example.org/ok").status_code == 200

    assert stream.closed is True


@pytest.mark.anyio
async def test_pr50a_async_transport_for_url_error_closes_request_stream() -> None:
    stream = _StreamingAsyncBody([b"payload"])

    async def corrupt_url_hook(request: httpx.Request) -> None:
        await anyio.lowlevel.checkpoint()
        if request.url.path == "/upload":
            request.url = "https://mutated.example/"  # type: ignore[assignment]

    async def ok_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(ok_handler),
        mounts={"https://other.example": httpx.MockTransport(ok_handler)},
        event_hooks={"request": [corrupt_url_hook]},
    ) as client:
        req = httpx.Request("POST", "https://example.org/upload", stream=stream)
        with pytest.raises(AttributeError):
            await client.send(req)
        assert (await client.get("https://example.org/ok")).status_code == 200

    assert stream.closed is True
