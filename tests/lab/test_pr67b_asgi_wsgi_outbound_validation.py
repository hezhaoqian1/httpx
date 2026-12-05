from __future__ import annotations

import typing

import pytest

import httpx


def _make_wsgi_app(
    called: list[str],
) -> typing.Callable[
    [dict[str, typing.Any], typing.Callable[..., typing.Any]], list[bytes]
]:
    def app(
        environ: dict[str, typing.Any],
        start_response: typing.Callable[..., typing.Any],
    ) -> list[bytes]:
        called.append(environ["REQUEST_METHOD"])
        start_response("200 OK", [("Content-Type", "text/plain")])
        return [b"ok"]

    return app


def _make_asgi_app(
    called: list[str],
) -> typing.Callable[
    [
        typing.MutableMapping[str, typing.Any],
        typing.Callable[[], typing.Awaitable[typing.MutableMapping[str, typing.Any]]],
        typing.Callable[
            [typing.MutableMapping[str, typing.Any]], typing.Awaitable[None]
        ],
    ],
    typing.Awaitable[None],
]:
    async def app(
        scope: typing.MutableMapping[str, typing.Any],
        receive: typing.Callable[
            [], typing.Awaitable[typing.MutableMapping[str, typing.Any]]
        ],
        send: typing.Callable[
            [typing.MutableMapping[str, typing.Any]], typing.Awaitable[None]
        ],
    ) -> None:
        called.append(scope["method"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    return app


@pytest.mark.anyio
@pytest.mark.parametrize(
    "bad_method",
    [
        "",
        "GET ",
        " GET",
        "G\tET",
        "G:ET",
        "GET\r\nX-Evil: 1",
        "GET\nEvil",
        "GET\rEvil",
        "GET\x00",
        "G\u00c9T",
    ],
)
async def test_wsgi_and_asgi_reject_invalid_outbound_methods(bad_method: str) -> None:
    wsgi_called: list[str] = []
    asgi_called: list[str] = []

    with httpx.Client(
        transport=httpx.WSGITransport(
            app=_make_wsgi_app(wsgi_called), raise_app_exceptions=False
        )
    ) as client:
        with pytest.raises(httpx.LocalProtocolError, match="Invalid HTTP method"):
            client.request(bad_method, "http://test/")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(
            app=_make_asgi_app(asgi_called), raise_app_exceptions=False
        )
    ) as async_client:
        with pytest.raises(httpx.LocalProtocolError, match="Invalid HTTP method"):
            await async_client.request(bad_method, "http://test/")

    assert wsgi_called == []
    assert asgi_called == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    "bad_name",
    [
        b"",
        b"X-Foo\r\nBar",
        b"X Foo",
        b"X:Foo",
        b"X-Foo\x00",
        b"X-Foo\x7f",
    ],
)
async def test_wsgi_and_asgi_reject_invalid_outbound_header_names(
    bad_name: bytes,
) -> None:
    wsgi_called: list[str] = []
    asgi_called: list[str] = []
    raw_headers = [(bad_name, b"val")]

    with httpx.Client(
        transport=httpx.WSGITransport(
            app=_make_wsgi_app(wsgi_called), raise_app_exceptions=False
        )
    ) as client:
        with pytest.raises(httpx.LocalProtocolError, match="Invalid HTTP header name"):
            client.get("http://test/", headers=raw_headers)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(
            app=_make_asgi_app(asgi_called), raise_app_exceptions=False
        )
    ) as async_client:
        with pytest.raises(httpx.LocalProtocolError, match="Invalid HTTP header name"):
            await async_client.get("http://test/", headers=raw_headers)

    assert wsgi_called == []
    assert asgi_called == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    "bad_value",
    [
        b"a\r\nX-Injected: 1",
        b"a\nInjected",
        b"a\rInjected",
        b"a\x00b",
        b"a\x7fb",
        b" leading",
        b"trailing ",
        b"\tleading",
        b"trailing\t",
    ],
)
async def test_wsgi_and_asgi_reject_invalid_outbound_header_values(
    bad_value: bytes,
) -> None:
    wsgi_called: list[str] = []
    asgi_called: list[str] = []
    raw_headers = [(b"x-foo", bad_value)]

    with httpx.Client(
        transport=httpx.WSGITransport(
            app=_make_wsgi_app(wsgi_called), raise_app_exceptions=False
        )
    ) as client:
        with pytest.raises(httpx.LocalProtocolError, match="Invalid HTTP header value"):
            client.get("http://test/", headers=raw_headers)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(
            app=_make_asgi_app(asgi_called), raise_app_exceptions=False
        )
    ) as async_client:
        with pytest.raises(httpx.LocalProtocolError, match="Invalid HTTP header value"):
            await async_client.get("http://test/", headers=raw_headers)

    assert wsgi_called == []
    assert asgi_called == []


@pytest.mark.anyio
async def test_wsgi_and_asgi_close_custom_request_stream_on_validation_error() -> None:
    sync_closed = 0
    async_closed = 0

    class TrackedSyncStream(httpx.SyncByteStream):
        def __iter__(self) -> typing.Iterator[bytes]:  # pragma: no cover
            yield b"body"

        def close(self) -> None:
            nonlocal sync_closed
            sync_closed += 1

    class TrackedAsyncStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> typing.AsyncIterator[bytes]:  # pragma: no cover
            yield b"body"

        async def aclose(self) -> None:
            nonlocal async_closed
            async_closed += 1

    wsgi_called: list[str] = []
    asgi_called: list[str] = []

    sync_req = httpx.Request(
        "POST\r\nX-Evil: 1", "http://test/", stream=TrackedSyncStream()
    )
    with pytest.raises(httpx.LocalProtocolError):
        httpx.WSGITransport(app=_make_wsgi_app(wsgi_called)).handle_request(sync_req)
    assert sync_closed == 1
    assert wsgi_called == []

    async_req = httpx.Request(
        "POST\r\nX-Evil: 1", "http://test/", stream=TrackedAsyncStream()
    )
    with pytest.raises(httpx.LocalProtocolError):
        await httpx.ASGITransport(app=_make_asgi_app(asgi_called)).handle_async_request(
            async_req
        )
    assert async_closed == 1
    assert asgi_called == []


@pytest.mark.anyio
async def test_wsgi_and_asgi_accept_valid_extension_method_and_headers() -> None:
    wsgi_called: list[str] = []
    asgi_called: list[str] = []
    valid_headers = [
        (b"x-empty", b""),
        (b"x-tab", b"a\tb"),
        (b"x-space", b"hello world"),
        (b"x-latin1", b"caf\xe9"),
    ]

    with httpx.Client(
        transport=httpx.WSGITransport(app=_make_wsgi_app(wsgi_called))
    ) as client:
        r_sync = client.request("PROPFIND", "http://test/", headers=valid_headers)
    assert r_sync.status_code == 200
    assert wsgi_called == ["PROPFIND"]

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_make_asgi_app(asgi_called))
    ) as async_client:
        r_async = await async_client.request(
            "PROPFIND", "http://test/", headers=valid_headers
        )
    assert r_async.status_code == 200
    assert asgi_called == ["PROPFIND"]
