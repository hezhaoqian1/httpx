from __future__ import annotations

import typing

import pytest

import httpx

_ASGIMessage = typing.MutableMapping[str, typing.Any]
_ASGIReceive = typing.Callable[[], typing.Awaitable[_ASGIMessage]]
_ASGISend = typing.Callable[[_ASGIMessage], typing.Awaitable[None]]


class _TrackedAsyncStream(httpx.AsyncByteStream):
    def __init__(self, payload: bytes = b"body") -> None:
        self._payload = payload
        self.aclose_count = 0

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        yield self._payload  # pragma: no cover

    async def aclose(self) -> None:
        self.aclose_count += 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("url", "expected_server"),
    [
        ("http://example.org/", ("example.org", 80)),
        ("https://example.org/", ("example.org", 443)),
        ("http://example.org:8080/", ("example.org", 8080)),
        ("https://example.org:8443/", ("example.org", 8443)),
        ("http://example.org:0/", ("example.org", 0)),
        ("custom://example.org/", ("example.org", None)),
    ],
)
async def test_pr44m_asgi_scope_server_default_and_explicit_ports(
    url: str,
    expected_server: tuple[str, int | None],
) -> None:
    seen_server: list[typing.Any] = []

    async def _app(scope: _ASGIMessage, receive: _ASGIReceive, send: _ASGISend) -> None:
        seen_server.append(scope["server"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok", "more_body": False})

    transport = httpx.ASGITransport(app=_app)
    request = httpx.Request("GET", url)
    response = await transport.handle_async_request(request)
    assert response.status_code == 200
    assert await response.aread() == b"ok"
    assert seen_server == [expected_server]


@pytest.mark.anyio
@pytest.mark.parametrize("bad_status", [-1, 0, 99, 1000, 999999])
async def test_pr44m_asgi_rejects_out_of_bounds_status_codes(bad_status: int) -> None:
    async def _bad_status_app(
        scope: _ASGIMessage, receive: _ASGIReceive, send: _ASGISend
    ) -> None:
        await send({"type": "http.response.start", "status": bad_status, "headers": []})
        await send(
            {"type": "http.response.body", "body": b"", "more_body": False}
        )  # pragma: no cover

    # 1. raise_app_exceptions=True -> RuntimeError + stream closed
    stream_raise = _TrackedAsyncStream()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_bad_status_app, raise_app_exceptions=True),
        trust_env=False,
    ) as client:
        with pytest.raises(RuntimeError, match="between 100 and 999"):
            await client.send(
                httpx.Request("POST", "http://asgi.test/bad", stream=stream_raise)
            )
    assert stream_raise.aclose_count == 1

    # 2. raise_app_exceptions=False -> 500 fallback + stream closed
    stream_500 = _TrackedAsyncStream()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_bad_status_app, raise_app_exceptions=False),
        trust_env=False,
    ) as client:
        resp = await client.send(
            httpx.Request("POST", "http://asgi.test/bad", stream=stream_500)
        )
    assert resp.status_code == 500
    assert resp.content == b""
    assert stream_500.aclose_count == 1


@pytest.mark.anyio
@pytest.mark.parametrize("valid_status", [100, 200, 999])
async def test_pr44m_asgi_accepts_boundary_valid_status_codes(
    valid_status: int,
) -> None:
    async def _ok_app(
        scope: _ASGIMessage, receive: _ASGIReceive, send: _ASGISend
    ) -> None:
        await send(
            {"type": "http.response.start", "status": valid_status, "headers": []}
        )
        await send({"type": "http.response.body", "body": b"ok", "more_body": False})

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_ok_app), trust_env=False
    ) as client:
        resp = await client.get("http://asgi.test/ok")
    assert resp.status_code == valid_status
    assert resp.content == b"ok"
