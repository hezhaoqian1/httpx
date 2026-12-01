import typing
from types import MappingProxyType

import pytest

import httpx


def app(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/redirect":
        return httpx.Response(303, headers={"server": "testserver", "location": "/"})
    elif request.url.path.startswith("/status/"):
        status_code = int(request.url.path[-3:])
        return httpx.Response(status_code, headers={"server": "testserver"})

    return httpx.Response(200, headers={"server": "testserver"})


def test_event_hooks():
    events = []

    def on_request(request):
        events.append({"event": "request", "headers": dict(request.headers)})

    def on_response(response):
        events.append({"event": "response", "headers": dict(response.headers)})

    event_hooks = {"request": [on_request], "response": [on_response]}

    with httpx.Client(
        event_hooks=event_hooks, transport=httpx.MockTransport(app)
    ) as http:
        http.get("http://127.0.0.1:8000/", auth=("username", "password"))

    assert events == [
        {
            "event": "request",
            "headers": {
                "host": "127.0.0.1:8000",
                "user-agent": f"python-httpx/{httpx.__version__}",
                "accept": "*/*",
                "accept-encoding": "gzip, deflate, br, zstd",
                "connection": "keep-alive",
                "authorization": "Basic dXNlcm5hbWU6cGFzc3dvcmQ=",
            },
        },
        {
            "event": "response",
            "headers": {"server": "testserver"},
        },
    ]


def test_event_hooks_raising_exception(server):
    def raise_on_4xx_5xx(response):
        response.raise_for_status()

    event_hooks = {"response": [raise_on_4xx_5xx]}

    with httpx.Client(
        event_hooks=event_hooks, transport=httpx.MockTransport(app)
    ) as http:
        try:
            http.get("http://127.0.0.1:8000/status/400")
        except httpx.HTTPStatusError as exc:
            assert exc.response.is_closed


@pytest.mark.anyio
async def test_async_event_hooks():
    events = []

    async def on_request(request):
        events.append({"event": "request", "headers": dict(request.headers)})

    async def on_response(response):
        events.append({"event": "response", "headers": dict(response.headers)})

    event_hooks = {"request": [on_request], "response": [on_response]}

    async with httpx.AsyncClient(
        event_hooks=event_hooks, transport=httpx.MockTransport(app)
    ) as http:
        await http.get("http://127.0.0.1:8000/", auth=("username", "password"))

    assert events == [
        {
            "event": "request",
            "headers": {
                "host": "127.0.0.1:8000",
                "user-agent": f"python-httpx/{httpx.__version__}",
                "accept": "*/*",
                "accept-encoding": "gzip, deflate, br, zstd",
                "connection": "keep-alive",
                "authorization": "Basic dXNlcm5hbWU6cGFzc3dvcmQ=",
            },
        },
        {
            "event": "response",
            "headers": {"server": "testserver"},
        },
    ]


@pytest.mark.anyio
async def test_async_event_hooks_raising_exception():
    async def raise_on_4xx_5xx(response):
        response.raise_for_status()

    event_hooks = {"response": [raise_on_4xx_5xx]}

    async with httpx.AsyncClient(
        event_hooks=event_hooks, transport=httpx.MockTransport(app)
    ) as http:
        try:
            await http.get("http://127.0.0.1:8000/status/400")
        except httpx.HTTPStatusError as exc:
            assert exc.response.is_closed


def test_event_hooks_with_redirect():
    """
    A redirect request should trigger additional 'request' and 'response' event hooks.
    """

    events = []

    def on_request(request):
        events.append({"event": "request", "headers": dict(request.headers)})

    def on_response(response):
        events.append({"event": "response", "headers": dict(response.headers)})

    event_hooks = {"request": [on_request], "response": [on_response]}

    with httpx.Client(
        event_hooks=event_hooks,
        transport=httpx.MockTransport(app),
        follow_redirects=True,
    ) as http:
        http.get("http://127.0.0.1:8000/redirect", auth=("username", "password"))

    assert events == [
        {
            "event": "request",
            "headers": {
                "host": "127.0.0.1:8000",
                "user-agent": f"python-httpx/{httpx.__version__}",
                "accept": "*/*",
                "accept-encoding": "gzip, deflate, br, zstd",
                "connection": "keep-alive",
                "authorization": "Basic dXNlcm5hbWU6cGFzc3dvcmQ=",
            },
        },
        {
            "event": "response",
            "headers": {"location": "/", "server": "testserver"},
        },
        {
            "event": "request",
            "headers": {
                "host": "127.0.0.1:8000",
                "user-agent": f"python-httpx/{httpx.__version__}",
                "accept": "*/*",
                "accept-encoding": "gzip, deflate, br, zstd",
                "connection": "keep-alive",
                "authorization": "Basic dXNlcm5hbWU6cGFzc3dvcmQ=",
            },
        },
        {
            "event": "response",
            "headers": {"server": "testserver"},
        },
    ]


@pytest.mark.anyio
async def test_async_event_hooks_with_redirect():
    """
    A redirect request should trigger additional 'request' and 'response' event hooks.
    """

    events = []

    async def on_request(request):
        events.append({"event": "request", "headers": dict(request.headers)})

    async def on_response(response):
        events.append({"event": "response", "headers": dict(response.headers)})

    event_hooks = {"request": [on_request], "response": [on_response]}

    async with httpx.AsyncClient(
        event_hooks=event_hooks,
        transport=httpx.MockTransport(app),
        follow_redirects=True,
    ) as http:
        await http.get("http://127.0.0.1:8000/redirect", auth=("username", "password"))

    assert events == [
        {
            "event": "request",
            "headers": {
                "host": "127.0.0.1:8000",
                "user-agent": f"python-httpx/{httpx.__version__}",
                "accept": "*/*",
                "accept-encoding": "gzip, deflate, br, zstd",
                "connection": "keep-alive",
                "authorization": "Basic dXNlcm5hbWU6cGFzc3dvcmQ=",
            },
        },
        {
            "event": "response",
            "headers": {"location": "/", "server": "testserver"},
        },
        {
            "event": "request",
            "headers": {
                "host": "127.0.0.1:8000",
                "user-agent": f"python-httpx/{httpx.__version__}",
                "accept": "*/*",
                "accept-encoding": "gzip, deflate, br, zstd",
                "connection": "keep-alive",
                "authorization": "Basic dXNlcm5hbWU6cGFzc3dvcmQ=",
            },
        },
        {
            "event": "response",
            "headers": {"server": "testserver"},
        },
    ]


@pytest.mark.anyio
async def test_event_hooks_validation_and_none_reset() -> None:
    def ok_hook(_arg: typing.Any) -> None:
        return None

    # MappingProxyType and None reset work in both __init__ and setter
    with httpx.Client(
        event_hooks=MappingProxyType({"request": [ok_hook]}),
        transport=httpx.MockTransport(app),
    ) as client:
        assert client.event_hooks == {"request": [ok_hook], "response": []}
        client.event_hooks = None
        assert client.event_hooks == {"request": [], "response": []}

        with pytest.raises(TypeError, match="Expected a mapping or None"):
            client.event_hooks = [ok_hook]  # type: ignore[assignment]
        with pytest.raises(ValueError, match="Unknown event hook key"):
            client.event_hooks = {"bad_key": [ok_hook]}
        for bad_hooks in (
            "abc",
            b"abc",
            bytearray(b"abc"),
            memoryview(b"abc"),
            {"a": ok_hook},
            123,
        ):
            with pytest.raises(TypeError, match="must be an iterable of callables"):
                client.event_hooks = {"request": bad_hooks}  # type: ignore[dict-item]
        with pytest.raises(TypeError, match="must be callable"):
            client.event_hooks = {"request": [123]}  # type: ignore[list-item]
        # Failed setter leaves existing hooks intact
        assert client.event_hooks == {"request": [], "response": []}

    with pytest.raises(ValueError, match="Unknown event hook key"):
        httpx.Client(event_hooks={"unknown": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(app)) as async_client:
        with pytest.raises(ValueError, match="Unknown event hook key"):
            async_client.event_hooks = {"unknown": []}


@pytest.mark.anyio
async def test_event_hooks_mode_mismatch_and_dispatch_snapshot() -> None:
    class _CustomAwaitable:
        def __await__(self) -> typing.Generator[None, None, None]:
            if False:  # pragma: no cover
                yield

    async def async_hook(_arg: typing.Any) -> None:
        return None

    def sync_hook(_arg: typing.Any) -> None:
        return None

    def custom_awaitable_hook(_arg: typing.Any) -> _CustomAwaitable:
        return _CustomAwaitable()

    # Sync client rejects both coroutine and custom-awaitable hooks
    with httpx.Client(
        event_hooks={"request": [async_hook]},
        transport=httpx.MockTransport(app),
    ) as client:
        with pytest.raises(TypeError, match="async event hook in a sync Client"):
            client.get("http://127.0.0.1:8000/")

    with httpx.Client(
        event_hooks={"response": [custom_awaitable_hook]},
        transport=httpx.MockTransport(app),
    ) as client:
        with pytest.raises(TypeError, match="async event hook in a sync Client"):
            client.get("http://127.0.0.1:8000/")

    # Async client rejects sync hooks and accepts custom-awaitable wrappers
    async with httpx.AsyncClient(
        event_hooks={"request": [sync_hook]},
        transport=httpx.MockTransport(app),
    ) as async_client:
        with pytest.raises(TypeError, match="sync event hook in an AsyncClient"):
            await async_client.get("http://127.0.0.1:8000/")

    async with httpx.AsyncClient(
        event_hooks={"response": [custom_awaitable_hook]},
        transport=httpx.MockTransport(app),
    ) as async_client:
        resp = await async_client.get("http://127.0.0.1:8000/")
        assert resp.status_code == 200

    # Mutating hook list mid-dispatch does not skip remaining hooks
    sync_calls: list[str] = []
    with httpx.Client(transport=httpx.MockTransport(app)) as client:

        def first_sync(_req: httpx.Request) -> None:
            sync_calls.append("first")
            client.event_hooks["request"].clear()

        def second_sync(_req: httpx.Request) -> None:
            sync_calls.append("second")

        client.event_hooks = {"request": [first_sync, second_sync]}
        client.get("http://127.0.0.1:8000/")
    assert sync_calls == ["first", "second"]

    async_calls: list[str] = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(app)) as async_client:

        async def first_async(_resp: httpx.Response) -> None:
            async_calls.append("first")
            async_client.event_hooks["response"].clear()

        async def second_async(_resp: httpx.Response) -> None:
            async_calls.append("second")

        async_client.event_hooks = {"response": [first_async, second_async]}
        await async_client.get("http://127.0.0.1:8000/")
    assert async_calls == ["first", "second"]
