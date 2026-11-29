from __future__ import annotations

import inspect
import typing

import anyio
import pytest

import httpx
from httpx._content import UnattachedStream

_ASGIMessage = typing.MutableMapping[str, typing.Any]
_ASGIReceive = typing.Callable[[], typing.Awaitable[_ASGIMessage]]
_ASGISend = typing.Callable[[_ASGIMessage], typing.Awaitable[None]]


class _TrackedCustomAsyncStream(httpx.AsyncByteStream):
    """Custom AsyncByteStream tracking iteration and aclose() calls."""

    def __init__(self, chunks: tuple[bytes, ...]) -> None:
        self._chunks = chunks
        self.pulled: list[bytes] = []
        self.aclose_count = 0

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        for chunk in self._chunks:
            self.pulled.append(chunk)
            yield chunk

    async def aclose(self) -> None:
        self.aclose_count += 1


class _OneShotAsyncIterator:
    """Custom non-generator AsyncIterator (__aiter__ + __anext__)."""

    def __init__(self, chunks: tuple[bytes, ...]) -> None:
        self._chunks = chunks
        self._index = 0
        self.pulled = 0

    def __aiter__(self) -> _OneShotAsyncIterator:
        return self

    async def __anext__(self) -> bytes:
        if self._index >= len(self._chunks):
            raise StopAsyncIteration
        chunk = self._chunks[self._index]
        self._index += 1
        self.pulled += 1
        return chunk


class _RetryOnceAuth(httpx.Auth):
    """Minimal auth that retries once upon 401 by adding X-Auth: ok."""

    def auth_flow(
        self, request: httpx.Request
    ) -> typing.Generator[httpx.Request, httpx.Response, None]:
        response = yield request
        assert response.status_code == 401
        request.headers["X-Auth"] = "ok"
        yield request


async def _read_full_body(receive: _ASGIReceive) -> bytes:
    parts: list[bytes] = []
    while True:
        msg = await receive()
        body = msg.get("body", b"")
        if body:
            parts.append(body)
        if not msg.get("more_body", False):
            break
    return b"".join(parts)


# ---------------------------------------------------------------------------
# 1. GET / sends response then calls receive() repeatedly -> http.disconnect
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr38j_get_receive_after_response_complete_returns_disconnect() -> None:
    observed: list[_ASGIMessage] = []

    async def _app(scope: _ASGIMessage, receive: _ASGIReceive, send: _ASGISend) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok", "more_body": False})
        observed.append(await receive())
        observed.append(await receive())
        observed.append(await receive())

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_app), trust_env=False
    ) as client:
        resp = await client.get("http://asgi.test/")

    assert resp.status_code == 200
    assert resp.content == b"ok"
    assert observed == [
        {"type": "http.disconnect"},
        {"type": "http.disconnect"},
        {"type": "http.disconnect"},
    ]


# ---------------------------------------------------------------------------
# 2. 307 / 308 redirect & 401 auth retry with post-response receive() probe
#    (simulating Starlette/FastAPI request.is_disconnected() middleware)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("status_code", [307, 308])
async def test_pr38j_redirect_307_308_post_response_receive_preserves_stream_replay(
    status_code: int,
) -> None:
    hop1_events: list[_ASGIMessage] = []

    async def _app(scope: _ASGIMessage, receive: _ASGIReceive, send: _ASGISend) -> None:
        if scope["path"] == "/old":
            await send(
                {
                    "type": "http.response.start",
                    "status": status_code,
                    "headers": [(b"location", b"/new")],
                }
            )
            await send({"type": "http.response.body", "body": b"", "more_body": False})
            # Middleware calls receive() after completing the redirect response.
            hop1_events.append(await receive())
            return

        body = await _read_full_body(receive)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": body, "more_body": False})

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_app),
        follow_redirects=True,
        trust_env=False,
    ) as client:
        # (a) One-shot async generator
        async def _agen() -> typing.AsyncIterator[bytes]:
            yield b"hello-"
            yield b"world"

        resp_gen = await client.post("http://asgi.test/old", content=_agen())
        assert resp_gen.status_code == 200
        assert resp_gen.content == b"hello-world"

        # (b) Custom non-generator one-shot AsyncIterator
        ait = _OneShotAsyncIterator((b"one-", b"shot"))
        resp_ait = await client.post("http://asgi.test/old", content=ait)
        assert resp_ait.status_code == 200
        assert resp_ait.content == b"one-shot"
        assert ait.pulled == 2

        # (c) Custom AsyncByteStream preserved on hop 1, consumed in full on hop 2
        custom = _TrackedCustomAsyncStream((b"cust-", b"stream"))
        resp_custom = await client.send(
            httpx.Request("POST", "http://asgi.test/old", stream=custom)
        )
        assert resp_custom.status_code == 200
        assert resp_custom.content == b"cust-stream"
        assert custom.pulled == [b"cust-", b"stream"]

    assert hop1_events == [
        {"type": "http.disconnect"},
        {"type": "http.disconnect"},
        {"type": "http.disconnect"},
    ]


@pytest.mark.anyio
async def test_pr38j_auth_401_retry_post_response_receive_preserves_stream_replay() -> (
    None
):
    hop1_events: list[_ASGIMessage] = []

    async def _app(scope: _ASGIMessage, receive: _ASGIReceive, send: _ASGISend) -> None:
        headers = dict(scope["headers"])
        if headers.get(b"x-auth") != b"ok":
            await send({"type": "http.response.start", "status": 401, "headers": []})
            await send({"type": "http.response.body", "body": b"", "more_body": False})
            hop1_events.append(await receive())
            return

        body = await _read_full_body(receive)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": body, "more_body": False})

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_app),
        auth=_RetryOnceAuth(),
        trust_env=False,
    ) as client:

        async def _agen() -> typing.AsyncIterator[bytes]:
            yield b"auth-"
            yield b"payload"

        resp = await client.post("http://asgi.test/protected", content=_agen())

    assert resp.status_code == 200
    assert resp.content == b"auth-payload"
    assert hop1_events == [{"type": "http.disconnect"}]


# ---------------------------------------------------------------------------
# 3. 200 OK without reading body + post-response receive() still closes &
#    detaches unconsumed stream cleanly (PR-35D preserved)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr38j_200_unread_body_receive_after_complete_closes_and_detaches() -> (
    None
):
    observed: list[_ASGIMessage] = []

    async def _app(scope: _ASGIMessage, receive: _ASGIReceive, send: _ASGISend) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"done", "more_body": False})
        observed.append(await receive())

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_app), trust_env=False
    ) as client:
        # (a) Custom AsyncByteStream: never pulled, closed once, detached
        custom_stream = _TrackedCustomAsyncStream((b"chunk1", b"chunk2"))
        req = httpx.Request("POST", "http://asgi.test/done", stream=custom_stream)
        resp = await client.send(req)
        assert resp.status_code == 200
        assert resp.content == b"done"
        assert custom_stream.pulled == []
        assert custom_stream.aclose_count == 1
        assert isinstance(req.stream, UnattachedStream)

        # (b) Primed (AGEN_SUSPENDED) async generator: never advanced further, closed
        closed: list[bool] = []

        async def _primed() -> typing.AsyncGenerator[bytes, None]:
            try:
                yield b"first"
                yield b"second"  # pragma: no cover
            finally:
                closed.append(True)

        pgen = _primed()
        assert await anext(pgen) == b"first"
        resp_p = await client.post("http://asgi.test/done", content=pgen)
        assert resp_p.status_code == 200
        assert inspect.getasyncgenstate(pgen) == inspect.AGEN_CLOSED
        assert closed == [True]

    assert observed == [
        {"type": "http.disconnect"},
        {"type": "http.disconnect"},
    ]


# ---------------------------------------------------------------------------
# 4. Partial read + early response, full read + post-complete receive(), and
#    concurrent disconnect listener waiting on response_complete.wait()
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr38j_partial_read_full_read_and_concurrent_disconnect_wait() -> None:
    # (a) Partial body read (1st chunk only), early 413 response, then receive()
    # returns http.disconnect WITHOUT pulling chunk 2.
    partial_events: list[_ASGIMessage] = []

    async def _partial_app(
        scope: _ASGIMessage, receive: _ASGIReceive, send: _ASGISend
    ) -> None:
        first = await receive()
        assert first == {"type": "http.request", "body": b"c1", "more_body": True}
        await send({"type": "http.response.start", "status": 413, "headers": []})
        await send({"type": "http.response.body", "body": b"big", "more_body": False})
        partial_events.append(await receive())

    partial_stream = _TrackedCustomAsyncStream((b"c1", b"c2"))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_partial_app), trust_env=False
    ) as client:
        resp_413 = await client.send(
            httpx.Request("POST", "http://asgi.test/partial", stream=partial_stream)
        )
    assert resp_413.status_code == 413
    assert resp_413.content == b"big"
    assert partial_stream.pulled == [b"c1"]
    assert partial_events == [{"type": "http.disconnect"}]

    # (b) Full body read (request_complete=True) + concurrent disconnect task
    # awaiting receive() BEFORE response_complete is set, plus a subsequent
    # post-completion receive() call.
    concurrent_events: list[_ASGIMessage] = []
    post_events: list[_ASGIMessage] = []

    async def _concurrent_disconnect_app(
        scope: _ASGIMessage, receive: _ASGIReceive, send: _ASGISend
    ) -> None:
        body = await _read_full_body(receive)
        assert body == b"full-body"
        listener_started = anyio.Event()

        async def _watch_disconnect() -> None:
            listener_started.set()
            concurrent_events.append(await receive())

        async with anyio.create_task_group() as tg:
            tg.start_soon(_watch_disconnect)
            await listener_started.wait()
            await anyio.lowlevel.checkpoint()
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": body, "more_body": False})

        post_events.append(await receive())

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_concurrent_disconnect_app),
        trust_env=False,
    ) as client:
        resp_200 = await client.post("http://asgi.test/full", content=b"full-body")

    assert resp_200.status_code == 200
    assert resp_200.content == b"full-body"
    assert concurrent_events == [{"type": "http.disconnect"}]
    assert post_events == [{"type": "http.disconnect"}]
