import json
import typing

import pytest

import httpx


async def hello_world(scope, receive, send):
    status = 200
    output = b"Hello, World!"
    headers = [(b"content-type", "text/plain"), (b"content-length", str(len(output)))]

    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": output})


async def echo_path(scope, receive, send):
    status = 200
    output = json.dumps({"path": scope["path"]}).encode("utf-8")
    headers = [(b"content-type", "text/plain"), (b"content-length", str(len(output)))]

    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": output})


async def echo_raw_path(scope, receive, send):
    status = 200
    output = json.dumps({"raw_path": scope["raw_path"].decode("ascii")}).encode("utf-8")
    headers = [(b"content-type", "text/plain"), (b"content-length", str(len(output)))]

    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": output})


async def echo_body(scope, receive, send):
    status = 200
    headers = [(b"content-type", "text/plain")]

    await send({"type": "http.response.start", "status": status, "headers": headers})
    more_body = True
    while more_body:
        message = await receive()
        body = message.get("body", b"")
        more_body = message.get("more_body", False)
        await send({"type": "http.response.body", "body": body, "more_body": more_body})


async def echo_headers(scope, receive, send):
    status = 200
    output = json.dumps(
        {"headers": [[k.decode(), v.decode()] for k, v in scope["headers"]]}
    ).encode("utf-8")
    headers = [(b"content-type", "text/plain"), (b"content-length", str(len(output)))]

    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": output})


async def raise_exc(scope, receive, send):
    raise RuntimeError()


async def raise_exc_after_response(scope, receive, send):
    status = 200
    output = b"Hello, World!"
    headers = [(b"content-type", "text/plain"), (b"content-length", str(len(output)))]

    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": output})
    raise RuntimeError()


@pytest.mark.anyio
async def test_asgi_transport():
    async with httpx.ASGITransport(app=hello_world) as transport:
        request = httpx.Request("GET", "http://www.example.com/")
        response = await transport.handle_async_request(request)
        await response.aread()
        assert response.status_code == 200
        assert response.content == b"Hello, World!"


@pytest.mark.anyio
async def test_asgi_transport_no_body():
    async with httpx.ASGITransport(app=echo_body) as transport:
        request = httpx.Request("GET", "http://www.example.com/")
        response = await transport.handle_async_request(request)
        await response.aread()
        assert response.status_code == 200
        assert response.content == b""


@pytest.mark.anyio
async def test_asgi():
    transport = httpx.ASGITransport(app=hello_world)
    async with httpx.AsyncClient(transport=transport) as client:
        response = await client.get("http://www.example.org/")

    assert response.status_code == 200
    assert response.text == "Hello, World!"


@pytest.mark.anyio
async def test_asgi_urlencoded_path():
    transport = httpx.ASGITransport(app=echo_path)
    async with httpx.AsyncClient(transport=transport) as client:
        url = httpx.URL("http://www.example.org/").copy_with(path="/user@example.org")
        response = await client.get(url)

    assert response.status_code == 200
    assert response.json() == {"path": "/user@example.org"}


@pytest.mark.anyio
async def test_asgi_raw_path():
    transport = httpx.ASGITransport(app=echo_raw_path)
    async with httpx.AsyncClient(transport=transport) as client:
        url = httpx.URL("http://www.example.org/").copy_with(path="/user@example.org")
        response = await client.get(url)

    assert response.status_code == 200
    assert response.json() == {"raw_path": "/user@example.org"}


@pytest.mark.anyio
async def test_asgi_raw_path_should_not_include_querystring_portion():
    """
    See https://github.com/encode/httpx/issues/2810
    """
    transport = httpx.ASGITransport(app=echo_raw_path)
    async with httpx.AsyncClient(transport=transport) as client:
        url = httpx.URL("http://www.example.org/path?query")
        response = await client.get(url)

    assert response.status_code == 200
    assert response.json() == {"raw_path": "/path"}


@pytest.mark.anyio
async def test_asgi_upload():
    transport = httpx.ASGITransport(app=echo_body)
    async with httpx.AsyncClient(transport=transport) as client:
        response = await client.post("http://www.example.org/", content=b"example")

    assert response.status_code == 200
    assert response.text == "example"


@pytest.mark.anyio
async def test_asgi_headers():
    transport = httpx.ASGITransport(app=echo_headers)
    async with httpx.AsyncClient(transport=transport) as client:
        response = await client.get("http://www.example.org/")

    assert response.status_code == 200
    assert response.json() == {
        "headers": [
            ["host", "www.example.org"],
            ["accept", "*/*"],
            ["accept-encoding", "gzip, deflate, br, zstd"],
            ["connection", "keep-alive"],
            ["user-agent", f"python-httpx/{httpx.__version__}"],
        ]
    }


@pytest.mark.anyio
async def test_asgi_exc():
    transport = httpx.ASGITransport(app=raise_exc)
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(RuntimeError):
            await client.get("http://www.example.org/")


@pytest.mark.anyio
async def test_asgi_exc_after_response():
    transport = httpx.ASGITransport(app=raise_exc_after_response)
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(RuntimeError):
            await client.get("http://www.example.org/")


@pytest.mark.anyio
async def test_asgi_disconnect_after_response_complete():
    disconnect = False

    async def read_body(scope, receive, send):
        nonlocal disconnect

        status = 200
        headers = [(b"content-type", "text/plain")]

        await send(
            {"type": "http.response.start", "status": status, "headers": headers}
        )
        more_body = True
        while more_body:
            message = await receive()
            more_body = message.get("more_body", False)

        await send({"type": "http.response.body", "body": b"", "more_body": False})

        # The ASGI spec says of the Disconnect message:
        # "Sent to the application when a HTTP connection is closed or if receive is
        # called after a response has been sent."
        # So if receive() is called again, the disconnect message should be received
        message = await receive()
        disconnect = message.get("type") == "http.disconnect"

    transport = httpx.ASGITransport(app=read_body)
    async with httpx.AsyncClient(transport=transport) as client:
        response = await client.post("http://www.example.org/", content=b"example")

    assert response.status_code == 200
    assert disconnect


@pytest.mark.anyio
async def test_asgi_exc_no_raise():
    transport = httpx.ASGITransport(app=raise_exc, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport) as client:
        response = await client.get("http://www.example.org/")

        assert response.status_code == 500


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("method", "status_code", "expect_closed"),
    [
        ("POST", 200, True),
        ("POST", 413, True),
        ("POST", 301, True),
        ("PUT", 301, False),
        ("POST", 307, False),
        ("POST", 308, False),
        ("POST", 401, False),
        ("POST", 407, False),
    ],
)
async def test_asgi_unconsumed_custom_stream_cleanup_and_replay_preservation(
    method: str, status_code: int, expect_closed: bool
) -> None:
    from httpx._content import UnattachedStream

    closed = 0

    class CustomStream(httpx.AsyncByteStream):
        async def __aiter__(self):  # pragma: no cover
            yield b"payload"

        async def aclose(self) -> None:
            nonlocal closed
            closed += 1

    async def early_response_app(
        scope: typing.Any, receive: typing.Any, send: typing.Any
    ) -> None:
        await send(
            {"type": "http.response.start", "status": status_code, "headers": []}
        )
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    stream = CustomStream()
    request = httpx.Request(method, "http://www.example.org/upload", stream=stream)
    transport = httpx.ASGITransport(app=early_response_app)
    response = await transport.handle_async_request(request)

    assert response.status_code == status_code
    assert closed == (1 if expect_closed else 0)
    assert isinstance(request.stream, UnattachedStream) is expect_closed


@pytest.mark.anyio
async def test_asgi_partial_read_and_self_iterable_and_error_cleanup():
    from httpx._content import UnattachedStream

    # 1. Partial read closes inner async generator deterministically.
    gen_closed = False

    async def body_gen() -> typing.AsyncIterator[bytes]:
        nonlocal gen_closed
        try:
            yield b"chunk1"
            yield b"chunk2"  # pragma: no cover
        finally:
            gen_closed = True

    async def partial_read_app(
        scope: typing.Any, receive: typing.Any, send: typing.Any
    ) -> None:
        msg = await receive()
        assert msg["body"] == b"chunk1"
        await send({"type": "http.response.start", "status": 413, "headers": []})
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    transport = httpx.ASGITransport(app=partial_read_app)
    async with httpx.AsyncClient(transport=transport) as client:
        response = await client.post("http://www.example.org/", content=body_gen())
    assert response.status_code == 413
    assert gen_closed

    # 2. Self-iterable custom stream is closed once (no double close) and detached.
    self_closed = 0

    class SelfIterableStream(httpx.AsyncByteStream):
        def __init__(self) -> None:
            self._done = False

        def __aiter__(self):
            return self

        async def __anext__(self) -> bytes:
            if self._done:
                raise StopAsyncIteration
            self._done = True
            return b"once"

        async def aclose(self) -> None:
            nonlocal self_closed
            self_closed += 1

    async def full_read_app(
        scope: typing.Any, receive: typing.Any, send: typing.Any
    ) -> None:
        chunks = []
        while True:
            msg = await receive()
            chunks.append(msg.get("body", b""))
            if not msg.get("more_body", False):
                break
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send(
            {"type": "http.response.body", "body": b"".join(chunks), "more_body": False}
        )

    self_stream = SelfIterableStream()
    req = httpx.Request("POST", "http://www.example.org/", stream=self_stream)
    resp = await httpx.ASGITransport(app=full_read_app).handle_async_request(req)
    await resp.aread()
    assert resp.content == b"once"
    assert self_closed == 1
    assert isinstance(req.stream, UnattachedStream)

    # 3. BaseException (KeyboardInterrupt/CancelledError) closes custom stream too.
    cancelled_closed = 0

    class TrackedStream(httpx.AsyncByteStream):
        async def __aiter__(self):  # pragma: no cover
            yield b"x"

        async def aclose(self) -> None:
            nonlocal cancelled_closed
            cancelled_closed += 1

    class _Abort(BaseException):
        pass

    async def abort_app(
        scope: typing.Any, receive: typing.Any, send: typing.Any
    ) -> None:
        raise _Abort()

    abort_req = httpx.Request("POST", "http://www.example.org/", stream=TrackedStream())
    with pytest.raises(_Abort):
        await httpx.ASGITransport(app=abort_app).handle_async_request(abort_req)
    assert cancelled_closed == 1
    assert isinstance(abort_req.stream, UnattachedStream)

    # 4. 307 redirect preserves unconsumed AsyncIteratorByteStream for replay.
    async def redirect_307_app(
        scope: typing.Any, receive: typing.Any, send: typing.Any
    ) -> None:
        if scope["path"] == "/start":
            await send(
                {
                    "type": "http.response.start",
                    "status": 307,
                    "headers": [(b"location", b"/final")],
                }
            )
            await send({"type": "http.response.body", "body": b"", "more_body": False})
            return
        await full_read_app(scope, receive, send)

    async def replay_body() -> typing.AsyncIterator[bytes]:
        yield b"replayed"

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=redirect_307_app), follow_redirects=True
    ) as client:
        redirect_resp = await client.post(
            "http://www.example.org/start", content=replay_body()
        )
    assert redirect_resp.status_code == 200
    assert redirect_resp.content == b"replayed"

    # 5. Custom stream returning a plain async iterator without .aclose().
    plain_iter_closed = 0

    class PlainAsyncIter:
        def __init__(self) -> None:
            self._done = False

        def __aiter__(self) -> "PlainAsyncIter":
            return self  # pragma: no cover

        async def __anext__(self) -> bytes:
            if self._done:
                raise StopAsyncIteration
            self._done = True
            return b"plain"

    class PlainIterStream(httpx.AsyncByteStream):
        def __aiter__(self) -> typing.AsyncIterator[bytes]:
            return PlainAsyncIter()

        async def aclose(self) -> None:
            nonlocal plain_iter_closed
            plain_iter_closed += 1

    plain_req = httpx.Request(
        "POST", "http://www.example.org/", stream=PlainIterStream()
    )
    plain_resp = await httpx.ASGITransport(app=full_read_app).handle_async_request(
        plain_req
    )
    await plain_resp.aread()
    assert plain_resp.content == b"plain"
    assert plain_iter_closed == 1
    assert isinstance(plain_req.stream, UnattachedStream)
