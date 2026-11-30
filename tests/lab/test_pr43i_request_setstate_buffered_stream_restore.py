from __future__ import annotations

import copy
import pickle
import typing

import httpcore
import pytest

import httpx


def _echo_wsgi_app(
    environ: typing.Any, start_response: typing.Any
) -> typing.Iterable[bytes]:
    body = environ["wsgi.input"].read()
    start_response("200 OK", [("Content-Type", "application/octet-stream")])
    return [body]


async def _echo_asgi_app(
    scope: typing.MutableMapping[str, typing.Any],
    receive: typing.Callable[
        [], typing.Awaitable[typing.MutableMapping[str, typing.Any]]
    ],
    send: typing.Callable[
        [typing.MutableMapping[str, typing.Any]], typing.Awaitable[None]
    ],
) -> None:
    chunks: list[bytes] = []
    while True:
        msg = await receive()
        chunks.append(msg.get("body", b""))
        if not msg.get("more_body", False):
            break
    await send(
        {
            "type": "http.response.start",
            "status": 200,
            "headers": [(b"content-type", b"application/octet-stream")],
        }
    )
    await send({"type": "http.response.body", "body": b"".join(chunks)})


class _CapturingSyncPool:
    def __init__(self) -> None:
        self.bodies: list[bytes] = []

    def handle_request(self, req: httpcore.Request) -> httpcore.Response:
        body = b"".join(typing.cast(typing.Iterable[bytes], req.stream))
        self.bodies.append(body)
        return httpcore.Response(200, content=body)

    def __enter__(self) -> _CapturingSyncPool:
        return self

    def __exit__(self, *args: object) -> None:
        pass


class _CapturingAsyncPool:
    def __init__(self) -> None:
        self.bodies: list[bytes] = []

    async def handle_async_request(self, req: httpcore.Request) -> httpcore.Response:
        chunks = [
            chunk
            async for chunk in typing.cast(typing.AsyncIterable[bytes], req.stream)
        ]
        body = b"".join(chunks)
        self.bodies.append(body)
        return httpcore.Response(200, content=body)

    async def __aenter__(self) -> _CapturingAsyncPool:
        return self

    async def __aexit__(self, *args: object) -> None:
        pass


@pytest.mark.parametrize(
    "clone_fn", [copy.deepcopy, lambda r: pickle.loads(pickle.dumps(r))]
)
def test_pr43i_cloned_buffered_request_works_on_http_and_wsgi_transports(
    clone_fn: typing.Callable[[httpx.Request], httpx.Request],
) -> None:
    for orig, expected in (
        (httpx.Request("GET", "https://example.com/get"), b""),
        (
            httpx.Request("POST", "https://example.com/post", content=b"payload-123"),
            b"payload-123",
        ),
        (
            httpx.Request("POST", "https://example.com/json", json={"k": "v"}),
            b'{"k":"v"}',
        ),
    ):
        cloned = clone_fn(orig)
        assert isinstance(cloned.stream, httpx.ByteStream)
        assert b"".join(typing.cast(typing.Iterable[bytes], cloned.stream)) == expected
        # Replayable twice
        assert b"".join(typing.cast(typing.Iterable[bytes], cloned.stream)) == expected

        # Works with HTTPTransport
        transport = httpx.HTTPTransport(trust_env=False)
        pool = _CapturingSyncPool()
        transport._pool = typing.cast(typing.Any, pool)
        with httpx.Client(transport=transport, trust_env=False) as client:
            resp = client.send(cloned)
        assert resp.status_code == 200
        assert resp.content == expected
        assert pool.bodies == [expected]

        # Works with WSGITransport
        with httpx.Client(
            transport=httpx.WSGITransport(app=_echo_wsgi_app), trust_env=False
        ) as client:
            resp_wsgi = client.send(cloned)
        assert resp_wsgi.status_code == 200
        assert resp_wsgi.content == expected


@pytest.mark.anyio
@pytest.mark.parametrize(
    "clone_fn", [copy.deepcopy, lambda r: pickle.loads(pickle.dumps(r))]
)
async def test_pr43i_cloned_buffered_request_works_on_asgi_and_async_http_transports(
    clone_fn: typing.Callable[[httpx.Request], httpx.Request],
) -> None:
    orig = httpx.Request("POST", "https://example.com/async", content=b"async-body")
    cloned = clone_fn(orig)
    assert isinstance(cloned.stream, httpx.ByteStream)
    assert (
        b"".join(
            [c async for c in typing.cast(typing.AsyncIterable[bytes], cloned.stream)]
        )
        == b"async-body"
    )

    # Works with ASGITransport
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_echo_asgi_app), trust_env=False
    ) as client:
        resp_asgi = await client.send(cloned)
    assert resp_asgi.status_code == 200
    assert resp_asgi.content == b"async-body"

    # Works with AsyncHTTPTransport
    transport = httpx.AsyncHTTPTransport(trust_env=False)
    pool = _CapturingAsyncPool()
    transport._pool = typing.cast(typing.Any, pool)
    async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
        resp_http = await client.send(cloned)
    assert resp_http.status_code == 200
    assert resp_http.content == b"async-body"
    assert pool.bodies == [b"async-body"]


@pytest.mark.anyio
async def test_pr43i_streaming_request_read_vs_unread_clone_semantics() -> None:
    def _gen() -> typing.Iterator[bytes]:
        yield b"streamed-sync"

    # Unread sync generator -> UnattachedStream (StreamClosed on read/send)
    unread_sync = httpx.Request("POST", "https://example.com/s", content=_gen())
    cloned_unread = pickle.loads(pickle.dumps(unread_sync))
    with pytest.raises(httpx.RequestNotRead):
        _ = cloned_unread.content
    with pytest.raises(httpx.StreamClosed):
        cloned_unread.read()

    # Read sync generator -> restored as ByteStream and sendable via ASGITransport
    read_sync = httpx.Request("POST", "https://example.com/s", content=_gen())
    assert read_sync.read() == b"streamed-sync"
    cloned_read = copy.deepcopy(read_sync)
    assert isinstance(cloned_read.stream, httpx.ByteStream)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_echo_asgi_app), trust_env=False
    ) as client:
        resp = await client.send(cloned_read)
    assert resp.content == b"streamed-sync"

    # Unread vs read async generator
    async def _agen() -> typing.AsyncIterator[bytes]:
        yield b"streamed-async"

    unread_async = httpx.Request("POST", "https://example.com/a", content=_agen())
    cloned_unread_a = copy.deepcopy(unread_async)
    with pytest.raises(httpx.StreamClosed):
        await cloned_unread_a.aread()

    read_async = httpx.Request("POST", "https://example.com/a", content=_agen())
    assert await read_async.aread() == b"streamed-async"
    cloned_read_a = pickle.loads(pickle.dumps(read_async))
    assert isinstance(cloned_read_a.stream, httpx.ByteStream)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_echo_asgi_app), trust_env=False
    ) as client:
        resp_a = await client.send(cloned_read_a)
    assert resp_a.content == b"streamed-async"
