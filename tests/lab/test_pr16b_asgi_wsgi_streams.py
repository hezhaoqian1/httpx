from __future__ import annotations

import typing

import anyio
import pytest

import httpx

if typing.TYPE_CHECKING:  # pragma: no cover
    from _typeshed.wsgi import StartResponse, WSGIEnvironment

_ASGIMessage = typing.MutableMapping[str, typing.Any]
_ASGIReceive = typing.Callable[[], typing.Awaitable[_ASGIMessage]]
_ASGISend = typing.Callable[[_ASGIMessage], typing.Awaitable[None]]


class _ReplayableAsyncStream(httpx.AsyncByteStream):
    def __init__(self, chunks: tuple[bytes, ...]) -> None:
        self._chunks = chunks
        self.closed = False
        self.iter_count = 0
        self.gen_closed_count = 0

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        if self.closed:
            raise RuntimeError("ReplayableAsyncStream was closed prematurely")
        self.iter_count += 1
        try:
            for chunk in self._chunks:
                yield chunk
        finally:
            self.gen_closed_count += 1

    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.anyio
async def test_pr16b_asgi_replayable_stream_307_and_error_close() -> None:
    seen_bodies: list[bytes] = []

    async def _redirect_app(
        scope: _ASGIMessage, receive: _ASGIReceive, send: _ASGISend
    ) -> None:
        parts: list[bytes] = []
        while True:
            msg = await receive()
            body = msg.get("body", b"")
            if body:
                parts.append(body)
            if not msg.get("more_body", False):
                break
        received = b"".join(parts)
        seen_bodies.append(received)
        if scope["path"] == "/step1":
            await send(
                {
                    "type": "http.response.start",
                    "status": 307,
                    "headers": [(b"location", b"/step2")],
                }
            )
            await send({"type": "http.response.body", "body": b""})
            return
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/plain")],
            }
        )
        await send({"type": "http.response.body", "body": b"GOT:" + received})

    stream = _ReplayableAsyncStream((b"pay", b"load"))
    req = httpx.Request("POST", "http://asgi.test/step1", stream=stream)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_redirect_app),
        follow_redirects=True,
        trust_env=False,
    ) as client:
        resp = await client.send(req)

    assert resp.status_code == 200
    assert resp.content == b"GOT:payload"
    assert seen_bodies == [b"payload", b"payload"]
    assert stream.iter_count == 2
    assert stream.gen_closed_count == 2
    assert stream.closed is False

    # On app exception (raise_app_exceptions=True), custom stream IS closed
    async def _boom_app(
        scope: _ASGIMessage, receive: _ASGIReceive, send: _ASGISend
    ) -> None:
        await receive()
        raise RuntimeError("asgi-boom")

    err_stream = _ReplayableAsyncStream((b"part1", b"part2"))
    err_req = httpx.Request("POST", "http://asgi.test/boom", stream=err_stream)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_boom_app, raise_app_exceptions=True),
        trust_env=False,
    ) as client:
        with pytest.raises(RuntimeError, match="asgi-boom"):
            await client.send(err_req)
    assert err_stream.closed is True
    assert err_stream.gen_closed_count == 1
    with pytest.raises(RuntimeError, match="closed prematurely"):
        await anext(aiter(err_stream))

    # On cancellation (BaseException), custom stream IS closed
    started = anyio.Event()

    async def _hang_app(
        scope: _ASGIMessage, receive: _ASGIReceive, send: _ASGISend
    ) -> None:
        await receive()
        started.set()
        await anyio.sleep(10.0)  # pragma: no cover

    cancel_stream = _ReplayableAsyncStream((b"c1", b"c2"))
    cancel_req = httpx.Request("POST", "http://asgi.test/hang", stream=cancel_stream)
    with anyio.CancelScope() as scope:

        async def _cancel_soon() -> None:
            await started.wait()
            scope.cancel()

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=_hang_app),
            trust_env=False,
        ) as client:
            async with anyio.create_task_group() as tg:
                tg.start_soon(_cancel_soon)
                await client.send(cancel_req)
    assert scope.cancelled_caught is True
    assert cancel_stream.closed is True
    assert cancel_stream.gen_closed_count == 1


def test_pr16b_wsgi_bytestream_closes_inner_generator_cleanly() -> None:
    closed_events: list[str] = []

    class _GenIterable:
        def __init__(self, label: str, *, fail_on_first: bool = False) -> None:
            self._label = label
            self._fail_on_first = fail_on_first

        def __iter__(self) -> typing.Iterator[bytes]:
            try:
                if self._fail_on_first:
                    yield b""
                    raise RuntimeError("boom-in-leading-empty")
                yield b""
                yield b"chunk1"
                yield b"chunk2"  # pragma: no cover
            finally:
                closed_events.append(self._label)

    # 1. Early break + resp.close() closes inner generator immediately
    def _stream_app(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        start_response("200 OK", [("Content-Type", "text/plain")])
        return _GenIterable("early-break")

    with httpx.Client(
        transport=httpx.WSGITransport(app=_stream_app), trust_env=False
    ) as client:
        with client.stream("GET", "http://wsgi.test/stream") as resp:
            first = next(resp.iter_bytes())
            assert first == b"chunk1"
        assert closed_events == ["early-break"]

    # 2. HEAD request closes inner generator immediately without waiting for GC
    def _head_app(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        start_response("200 OK", [("Content-Type", "text/plain")])
        return _GenIterable("head-close")

    with httpx.Client(
        transport=httpx.WSGITransport(app=_head_app), trust_env=False
    ) as client:
        r_head = client.head("http://wsgi.test/head")
        assert r_head.status_code == 200
        assert r_head.content == b""
        assert closed_events == ["early-break", "head-close"]

    # 3. Exception while skipping leading empty chunks still closes inner generator
    def _err_app(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        start_response("200 OK", [("Content-Type", "text/plain")])
        return _GenIterable("leading-err", fail_on_first=True)

    with httpx.Client(
        transport=httpx.WSGITransport(app=_err_app), trust_env=False
    ) as client:
        with pytest.raises(RuntimeError, match="boom-in-leading-empty"):
            client.get("http://wsgi.test/err")
        assert closed_events == ["early-break", "head-close", "leading-err"]
