import json
import typing

import anyio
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
async def test_asgi_disconnect_after_response_complete_without_reading_body() -> None:
    events: list[typing.MutableMapping[str, typing.Any]] = []

    async def app(
        scope: typing.MutableMapping[str, typing.Any],
        receive: typing.Callable[
            [], typing.Awaitable[typing.MutableMapping[str, typing.Any]]
        ],
        send: typing.Callable[
            [typing.MutableMapping[str, typing.Any]], typing.Awaitable[None]
        ],
    ) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok", "more_body": False})
        events.append(await receive())
        events.append(await receive())

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport) as client:
        response = await client.get("http://www.example.org/")

    assert response.status_code == 200
    assert response.content == b"ok"
    assert events == [{"type": "http.disconnect"}, {"type": "http.disconnect"}]


@pytest.mark.anyio
async def test_asgi_disconnect_after_response_complete_preserves_unread_stream() -> (
    None
):
    post_response_events: list[typing.MutableMapping[str, typing.Any]] = []

    async def app(
        scope: typing.MutableMapping[str, typing.Any],
        receive: typing.Callable[
            [], typing.Awaitable[typing.MutableMapping[str, typing.Any]]
        ],
        send: typing.Callable[
            [typing.MutableMapping[str, typing.Any]], typing.Awaitable[None]
        ],
    ) -> None:
        if scope["path"] == "/skip":
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send(
                {"type": "http.response.body", "body": b"done", "more_body": False}
            )
            post_response_events.append(await receive())
            return

        if scope["path"] == "/old":
            await send(
                {
                    "type": "http.response.start",
                    "status": 307,
                    "headers": [(b"location", b"/new")],
                }
            )
            await send({"type": "http.response.body", "body": b"", "more_body": False})
            post_response_events.append(await receive())
            return

        if scope["path"] == "/partial":
            first = await receive()
            assert first == {
                "type": "http.request",
                "body": b"first",
                "more_body": True,
            }
            await send({"type": "http.response.start", "status": 413, "headers": []})
            await send(
                {"type": "http.response.body", "body": b"too large", "more_body": False}
            )
            post_response_events.append(await receive())
            return

        parts: list[bytes] = []
        more_body = True
        while more_body:
            message = await receive()
            body = message.get("body", b"")
            if body:
                parts.append(body)
            more_body = message.get("more_body", False)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send(
            {"type": "http.response.body", "body": b"".join(parts), "more_body": False}
        )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, follow_redirects=True) as client:
        skipped_pulled: list[bytes] = []

        async def skipped_body() -> typing.AsyncIterator[bytes]:
            skipped_pulled.append(b"never")  # pragma: no cover
            yield b"never"  # pragma: no cover

        skip_response = await client.post(
            "http://www.example.org/skip", content=skipped_body()
        )
        assert skip_response.status_code == 200
        assert skip_response.content == b"done"
        assert skipped_pulled == []

        async def redirect_body() -> typing.AsyncIterator[bytes]:
            yield b"hello-"
            yield b"world"

        redirect_response = await client.post(
            "http://www.example.org/old", content=redirect_body()
        )
        assert redirect_response.status_code == 200
        assert redirect_response.content == b"hello-world"

        partial_pulled: list[bytes] = []

        async def partial_body() -> typing.AsyncIterator[bytes]:
            partial_pulled.append(b"first")
            yield b"first"
            partial_pulled.append(b"second")  # pragma: no cover
            yield b"second"  # pragma: no cover

        partial_response = await client.post(
            "http://www.example.org/partial", content=partial_body()
        )
        assert partial_response.status_code == 413
        assert partial_response.content == b"too large"
        assert partial_pulled == [b"first"]

    assert post_response_events == [
        {"type": "http.disconnect"},
        {"type": "http.disconnect"},
        {"type": "http.disconnect"},
    ]


@pytest.mark.anyio
async def test_asgi_concurrent_disconnect_wait_after_request_complete() -> None:
    concurrent_events: list[typing.MutableMapping[str, typing.Any]] = []
    post_events: list[typing.MutableMapping[str, typing.Any]] = []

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
        more_body = True
        while more_body:
            message = await receive()
            body = message.get("body", b"")
            if body:
                parts.append(body)
            more_body = message.get("more_body", False)

        listener_started = anyio.Event()

        async def watch_disconnect() -> None:
            listener_started.set()
            concurrent_events.append(await receive())

        async with anyio.create_task_group() as tg:
            tg.start_soon(watch_disconnect)
            await listener_started.wait()
            await anyio.lowlevel.checkpoint()
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send(
                {
                    "type": "http.response.body",
                    "body": b"".join(parts),
                    "more_body": False,
                }
            )

        post_events.append(await receive())

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport) as client:
        response = await client.post("http://www.example.org/", content=b"payload")

    assert response.status_code == 200
    assert response.content == b"payload"
    assert concurrent_events == [{"type": "http.disconnect"}]
    assert post_events == [{"type": "http.disconnect"}]
