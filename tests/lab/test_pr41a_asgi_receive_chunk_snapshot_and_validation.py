from __future__ import annotations

import typing

import pytest

import httpx


class _ReusedBytearrayStream(httpx.AsyncByteStream):
    def __init__(self, yield_memoryview: bool = False) -> None:
        self.yield_memoryview = yield_memoryview
        self.iter_closed = False

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        try:
            buf = bytearray(b"AAAA")
            yield memoryview(buf) if self.yield_memoryview else buf  # type: ignore[misc]
            buf[:] = b"BBBB"
            yield memoryview(buf) if self.yield_memoryview else buf  # type: ignore[misc]
        finally:
            self.iter_closed = True


class _BytesSubclass(bytes):
    pass


class _BytesSubclassStream(httpx.AsyncByteStream):
    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        yield _BytesSubclass(b"hello")


class _BadChunkStream(httpx.AsyncByteStream):
    def __init__(self, bad_chunk: typing.Any) -> None:
        self.bad_chunk = bad_chunk
        self.closed = False

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        yield self.bad_chunk

    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.anyio
@pytest.mark.parametrize("yield_memoryview", [False, True])
async def test_pr41a_asgi_receive_snapshots_mutable_request_chunks(
    yield_memoryview: bool,
) -> None:
    seen_types: list[type[object]] = []
    seen_parts: list[bytes] = []

    async def app(
        scope: typing.MutableMapping[str, typing.Any],
        receive: typing.Callable[
            [], typing.Awaitable[typing.MutableMapping[str, typing.Any]]
        ],
        send: typing.Callable[
            [typing.MutableMapping[str, typing.Any]], typing.Awaitable[None]
        ],
    ) -> None:
        while True:
            message = await receive()
            body = message.get("body", b"")
            seen_types.append(type(body))
            seen_parts.append(body)
            if not message.get("more_body", False):
                break
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"".join(seen_parts)})

    stream = _ReusedBytearrayStream(yield_memoryview=yield_memoryview)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False)
    ) as client:
        response = await client.post("http://testserver/upload", content=stream)

    assert response.status_code == 200
    assert response.content == b"AAAABBBB"
    assert all(t is bytes for t in seen_types)
    assert stream.iter_closed is True


@pytest.mark.anyio
async def test_pr41a_asgi_receive_snapshots_bytes_subclass() -> None:
    seen_types: list[type[object]] = []

    async def app(
        scope: typing.MutableMapping[str, typing.Any],
        receive: typing.Callable[
            [], typing.Awaitable[typing.MutableMapping[str, typing.Any]]
        ],
        send: typing.Callable[
            [typing.MutableMapping[str, typing.Any]], typing.Awaitable[None]
        ],
    ) -> None:
        parts: list[bytes] = []
        while True:
            message = await receive()
            body = message.get("body", b"")
            seen_types.append(type(body))
            parts.append(body)
            if not message.get("more_body", False):
                break
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"".join(parts)})

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as client:
        response = await client.post(
            "http://testserver/upload", content=_BytesSubclassStream()
        )

    assert response.status_code == 200
    assert response.content == b"hello"
    assert all(t is bytes for t in seen_types)


@pytest.mark.anyio
@pytest.mark.parametrize("bad_chunk", ["oops", 123, None])
@pytest.mark.parametrize("raise_app_exceptions", [True, False])
@pytest.mark.parametrize("start_before_read", [False, True])
async def test_pr41a_asgi_receive_rejects_non_bytes_chunks_without_masking(
    bad_chunk: typing.Any,
    raise_app_exceptions: bool,
    start_before_read: bool,
) -> None:
    async def app(
        scope: typing.MutableMapping[str, typing.Any],
        receive: typing.Callable[
            [], typing.Awaitable[typing.MutableMapping[str, typing.Any]]
        ],
        send: typing.Callable[
            [typing.MutableMapping[str, typing.Any]], typing.Awaitable[None]
        ],
    ) -> None:
        if start_before_read:
            await send({"type": "http.response.start", "status": 200, "headers": []})
        await receive()

    stream = _BadChunkStream(bad_chunk)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(
            app=app, raise_app_exceptions=raise_app_exceptions
        )
    ) as client:
        with pytest.raises(TypeError, match="Expected bytes, bytearray, or memoryview"):
            await client.post("http://testserver/upload", content=stream)

    assert stream.closed is True


@pytest.mark.anyio
async def test_pr41a_asgi_receive_closes_bad_chunk_stream_when_app_recovers() -> None:
    caught: list[TypeError] = []

    async def app(
        scope: typing.MutableMapping[str, typing.Any],
        receive: typing.Callable[
            [], typing.Awaitable[typing.MutableMapping[str, typing.Any]]
        ],
        send: typing.Callable[
            [typing.MutableMapping[str, typing.Any]], typing.Awaitable[None]
        ],
    ) -> None:
        try:
            await receive()
        except TypeError as exc:
            caught.append(exc)
        await send({"type": "http.response.start", "status": 400, "headers": []})
        await send({"type": "http.response.body", "body": b"bad chunk"})

    stream = _BadChunkStream("not-bytes")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False)
    ) as client:
        response = await client.post("http://testserver/upload", content=stream)

    assert response.status_code == 400
    assert len(caught) == 1
    assert stream.closed is True
