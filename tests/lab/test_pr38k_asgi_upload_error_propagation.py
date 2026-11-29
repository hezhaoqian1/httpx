from __future__ import annotations

import typing

import pytest

import httpx

Scope = typing.MutableMapping[str, typing.Any]
Message = typing.MutableMapping[str, typing.Any]
Receive = typing.Callable[[], typing.Awaitable[Message]]
Send = typing.Callable[[Message], typing.Awaitable[None]]


class _FailingAsyncStream(httpx.AsyncByteStream):
    def __init__(self, exc: Exception) -> None:
        self._exc = exc
        self.closed = False

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        yield b"partial-"
        raise self._exc

    async def aclose(self) -> None:
        self.closed = True


async def _read_before_start_app(scope: Scope, receive: Receive, send: Send) -> None:
    chunks: list[bytes] = []
    more_body = True
    while more_body:
        message = await receive()
        chunks.append(message.get("body", b""))
        more_body = message.get("more_body", False)
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send(
        {"type": "http.response.body", "body": b"".join(chunks), "more_body": False}
    )


async def _streaming_echo_app(scope: Scope, receive: Receive, send: Send) -> None:
    await send({"type": "http.response.start", "status": 200, "headers": []})
    more_body = True
    while more_body:
        message = await receive()
        body = message.get("body", b"")
        more_body = message.get("more_body", False)
        await send({"type": "http.response.body", "body": body, "more_body": more_body})


async def _recovering_app(scope: Scope, receive: Receive, send: Send) -> None:
    try:
        while True:
            await receive()
    except ValueError:
        await send({"type": "http.response.start", "status": 400, "headers": []})
        await send(
            {
                "type": "http.response.body",
                "body": b"handled-client-error",
                "more_body": False,
            }
        )


async def _app_bug_after_read(scope: Scope, receive: Receive, send: Send) -> None:
    message = await receive()
    assert message["type"] == "http.request"
    raise RuntimeError("genuine app bug")


@pytest.mark.anyio
async def test_pr38k_client_upload_error_propagates_before_response_start() -> None:
    stream = _FailingAsyncStream(ValueError("client disk read error"))
    transport = httpx.ASGITransport(
        app=_read_before_start_app, raise_app_exceptions=False
    )
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(ValueError, match="client disk read error"):
            await client.post("https://example.test/upload", content=stream)
    assert stream.closed is True


@pytest.mark.anyio
async def test_pr38k_client_upload_error_propagates_after_response_start() -> None:
    stream = _FailingAsyncStream(ValueError("client stream crash mid-echo"))
    transport = httpx.ASGITransport(app=_streaming_echo_app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(ValueError, match="client stream crash mid-echo"):
            await client.post("https://example.test/echo", content=stream)
    assert stream.closed is True


@pytest.mark.anyio
async def test_pr38k_async_generator_upload_error_propagates_and_closes() -> None:
    closed = False

    async def failing_gen() -> typing.AsyncIterator[bytes]:
        nonlocal closed
        try:
            yield b"chunk-1"
            raise ValueError("asyncgen upload boom")
        finally:
            closed = True

    transport = httpx.ASGITransport(app=_streaming_echo_app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(ValueError, match="asyncgen upload boom"):
            await client.post("https://example.test/echo", content=failing_gen())
    assert closed is True


@pytest.mark.anyio
async def test_pr38k_app_recovery_and_genuine_app_exceptions_preserved() -> None:
    # 1. App explicitly catching receive() error and returning 400 is respected.
    stream = _FailingAsyncStream(ValueError("recoverable upload error"))
    transport_recover = httpx.ASGITransport(
        app=_recovering_app, raise_app_exceptions=False
    )
    async with httpx.AsyncClient(transport=transport_recover) as client:
        resp = await client.post("https://example.test/recover", content=stream)
    assert resp.status_code == 400
    assert resp.content == b"handled-client-error"
    assert stream.closed is True

    # 2. Genuine app exception after reading body still returns 500 when
    #    raise_app_exceptions=False.
    transport_app_bug = httpx.ASGITransport(
        app=_app_bug_after_read, raise_app_exceptions=False
    )
    async with httpx.AsyncClient(transport=transport_app_bug) as client:
        resp_500 = await client.post("https://example.test/bug", content=b"ok")
    assert resp_500.status_code == 500
    assert resp_500.content == b""

    # 3. Normal streaming upload still succeeds completely (both before-start and echo).
    transport_ok = httpx.ASGITransport(
        app=_read_before_start_app, raise_app_exceptions=False
    )
    async with httpx.AsyncClient(transport=transport_ok) as client:
        resp_ok = await client.post("https://example.test/ok", content=b"hello-world")
    assert resp_ok.status_code == 200
    assert resp_ok.content == b"hello-world"

    transport_echo_ok = httpx.ASGITransport(
        app=_streaming_echo_app, raise_app_exceptions=False
    )
    async with httpx.AsyncClient(transport=transport_echo_ok) as client:
        resp_echo = await client.post("https://example.test/echo", content=b"echo-ok")
    assert resp_echo.status_code == 200
    assert resp_echo.content == b"echo-ok"
