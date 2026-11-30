from __future__ import annotations

import typing

import pytest

import httpx


class _StrictTrackedByteStream(httpx.ByteStream):
    def __init__(self, stream: bytes = b"payload") -> None:
        super().__init__(stream)
        self.close_count = 0
        self.aclose_count = 0

    def __iter__(self) -> typing.Iterator[bytes]:
        if self.close_count > 0:  # pragma: no cover
            raise RuntimeError("iterated after sync close")
        yield self._stream

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        if self.aclose_count > 0:  # pragma: no cover
            raise RuntimeError("iterated after async aclose")
        yield self._stream

    def close(self) -> None:
        self.close_count += 1

    async def aclose(self) -> None:
        self.aclose_count += 1


class _PreYieldFailBodyAuth(httpx.Auth):
    requires_request_body = True

    def auth_flow(
        self, request: httpx.Request
    ) -> typing.Generator[httpx.Request, httpx.Response, None]:
        raise RuntimeError("auth-pre-yield-boom")
        yield request  # pragma: no cover


class _PassThroughBodyAuth(httpx.Auth):
    requires_request_body = True

    def auth_flow(
        self, request: httpx.Request
    ) -> typing.Generator[httpx.Request, httpx.Response, None]:
        request.headers["X-Body-Len"] = str(len(request.content))
        yield request


@pytest.mark.anyio
async def test_pr42a_bytestream_subclass_content_read_and_aread_close_once() -> None:
    s_sync = _StrictTrackedByteStream(b"sync-data")
    req_sync = httpx.Request("POST", "https://example.test/", content=s_sync)
    with pytest.raises(httpx.RequestNotRead):
        _ = req_sync.content
    assert req_sync.read() == b"sync-data"
    assert s_sync.close_count == 1
    assert type(req_sync.stream) is httpx.ByteStream
    assert req_sync.read() == b"sync-data"
    assert s_sync.close_count == 1

    s_async = _StrictTrackedByteStream(b"async-data")
    req_async = httpx.Request("POST", "https://example.test/", content=s_async)
    with pytest.raises(httpx.RequestNotRead):
        _ = req_async.content
    assert await req_async.aread() == b"async-data"
    assert s_async.aclose_count == 1
    assert type(req_async.stream) is httpx.ByteStream
    assert await req_async.aread() == b"async-data"
    assert s_async.aclose_count == 1

    # Exact base ByteStream keeps eager _content fast path and stream identity
    base = httpx.ByteStream(b"base")
    req_base = httpx.Request("POST", "https://example.test/", content=base)
    assert req_base.content == b"base"
    assert req_base.stream is base


@pytest.mark.anyio
async def test_pr42a_wsgi_and_asgi_bytestream_subclass_error_cleanup_parity() -> None:
    def wsgi_boom(
        environ: typing.Mapping[str, typing.Any],
        start_response: typing.Callable[..., typing.Any],
    ) -> typing.Iterable[bytes]:
        raise RuntimeError("wsgi-app-boom")

    async def asgi_boom(
        scope: typing.MutableMapping[str, typing.Any],
        receive: typing.Callable[
            [], typing.Awaitable[typing.MutableMapping[str, typing.Any]]
        ],
        send: typing.Callable[
            [typing.MutableMapping[str, typing.Any]], typing.Awaitable[None]
        ],
    ) -> None:
        raise RuntimeError("asgi-app-boom")

    # raise_app_exceptions=True
    s_wsgi_raise = _StrictTrackedByteStream(b"w1")
    with httpx.Client(
        transport=httpx.WSGITransport(app=wsgi_boom, raise_app_exceptions=True),
        trust_env=False,
    ) as client:
        with pytest.raises(RuntimeError, match="wsgi-app-boom"):
            client.post("https://example.test/fail", content=s_wsgi_raise)
    assert s_wsgi_raise.close_count == 1

    s_asgi_raise = _StrictTrackedByteStream(b"a1")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=asgi_boom, raise_app_exceptions=True),
        trust_env=False,
    ) as aclient:
        with pytest.raises(RuntimeError, match="asgi-app-boom"):
            await aclient.post("https://example.test/fail", content=s_asgi_raise)
    assert s_asgi_raise.aclose_count == 1

    # raise_app_exceptions=False (500 fallback)
    s_wsgi_500 = _StrictTrackedByteStream(b"w2")
    with httpx.Client(
        transport=httpx.WSGITransport(app=wsgi_boom, raise_app_exceptions=False),
        trust_env=False,
    ) as client:
        resp_w = client.post("https://example.test/fail", content=s_wsgi_500)
    assert resp_w.status_code == 500
    assert s_wsgi_500.close_count == 1

    s_asgi_500 = _StrictTrackedByteStream(b"a2")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=asgi_boom, raise_app_exceptions=False),
        trust_env=False,
    ) as aclient:
        resp_a = await aclient.post("https://example.test/fail", content=s_asgi_500)
    assert resp_a.status_code == 500
    assert s_asgi_500.aclose_count == 1


@pytest.mark.anyio
async def test_pr42a_body_auth_error_no_leak_and_transport_error_no_double_close() -> (
    None
):
    # 1. Auth(requires_request_body=True) failing pre-yield MUST close subclass once
    s_sync_auth = _StrictTrackedByteStream(b"secret")
    with httpx.Client(
        transport=httpx.MockTransport(lambda r: httpx.Response(200)),
        trust_env=False,
    ) as client:
        with pytest.raises(RuntimeError, match="auth-pre-yield-boom"):
            client.post(
                "https://example.test/auth",
                content=s_sync_auth,
                auth=_PreYieldFailBodyAuth(),
            )
    assert s_sync_auth.close_count == 1

    s_async_auth = _StrictTrackedByteStream(b"secret")
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200)),
        trust_env=False,
    ) as aclient:
        with pytest.raises(RuntimeError, match="auth-pre-yield-boom"):
            await aclient.post(
                "https://example.test/auth",
                content=s_async_auth,
                auth=_PreYieldFailBodyAuth(),
            )
    assert s_async_auth.aclose_count == 1

    # 2. Auth(requires_request_body=True) succeeds, then transport fails -> no dup close
    def fail_transport(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("transport-down")

    s_sync_nodup = _StrictTrackedByteStream(b"nodup")
    with httpx.Client(
        transport=httpx.MockTransport(fail_transport), trust_env=False
    ) as client:
        with pytest.raises(httpx.ConnectError, match="transport-down"):
            client.post(
                "https://example.test/down",
                content=s_sync_nodup,
                auth=_PassThroughBodyAuth(),
            )
    assert s_sync_nodup.close_count == 1

    s_async_nodup = _StrictTrackedByteStream(b"nodup")
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(fail_transport), trust_env=False
    ) as aclient:
        with pytest.raises(httpx.ConnectError, match="transport-down"):
            await aclient.post(
                "https://example.test/down",
                content=s_async_nodup,
                auth=_PassThroughBodyAuth(),
            )
    assert s_async_nodup.aclose_count == 1

    # 3. Auth(requires_request_body=True) + 307 redirect replays safely after 1 close
    def redirect_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/hop1":
            return httpx.Response(307, headers={"Location": "/hop2"})
        return httpx.Response(200, content=request.read())

    s_sync_redir = _StrictTrackedByteStream(b"replayed-body")
    with httpx.Client(
        transport=httpx.MockTransport(redirect_handler),
        follow_redirects=True,
        trust_env=False,
    ) as client:
        r_sync = client.post(
            "https://example.test/hop1",
            content=s_sync_redir,
            auth=_PassThroughBodyAuth(),
        )
    assert r_sync.status_code == 200
    assert r_sync.content == b"replayed-body"
    assert s_sync_redir.close_count == 1

    s_async_redir = _StrictTrackedByteStream(b"replayed-body")
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(redirect_handler),
        follow_redirects=True,
        trust_env=False,
    ) as aclient:
        r_async = await aclient.post(
            "https://example.test/hop1",
            content=s_async_redir,
            auth=_PassThroughBodyAuth(),
        )
    assert r_async.status_code == 200
    assert r_async.content == b"replayed-body"
    assert s_async_redir.aclose_count == 1
