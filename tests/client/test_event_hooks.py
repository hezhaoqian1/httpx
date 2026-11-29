import typing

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


class _Retry401Auth(httpx.Auth):
    def auth_flow(
        self, request: httpx.Request
    ) -> typing.Generator[httpx.Request, httpx.Response, None]:
        response = yield request
        if response.status_code == 401:
            retry_request = httpx.Request(
                request.method,
                request.url,
                headers={"X-Authed": "1"},
            )
            yield retry_request


def _history_app(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path == "/start":
        if "X-Authed" not in request.headers:
            return httpx.Response(401)
        return httpx.Response(302, headers={"Location": "/hop1"})
    if path == "/hop1":
        return httpx.Response(302, headers={"Location": "/final"})
    if path == "/redirect-to-404":
        return httpx.Response(302, headers={"Location": "/missing"})
    if path == "/missing":
        return httpx.Response(404)
    return httpx.Response(200, text="ok")


def test_sync_response_event_hooks_see_history_and_preserve_on_raise() -> None:
    seen: list[tuple[int, list[int]]] = []

    def on_response(response: httpx.Response) -> None:
        seen.append((response.status_code, [r.status_code for r in response.history]))
        # Mutating response.history inside a hook must not corrupt client's history.
        response.history.append(httpx.Response(599))

    with httpx.Client(
        event_hooks={"response": [on_response]},
        transport=httpx.MockTransport(_history_app),
        follow_redirects=True,
    ) as client:
        response = client.get("https://example.org/start", auth=_Retry401Auth())
        direct_ok = client.get("https://example.org/final", auth=_Retry401Auth())

    assert response.status_code == 200
    assert direct_ok.status_code == 200
    assert seen == [
        (401, []),
        (302, [401]),
        (302, [401, 302]),
        (200, [401, 302, 302]),
        (200, []),
    ]

    # Documented raise_for_status() hook preserves history and closes response on error.
    def raise_on_error(response: httpx.Response) -> None:
        if response.is_error:
            response.raise_for_status()

    with httpx.Client(
        event_hooks={"response": [raise_on_error]},
        transport=httpx.MockTransport(_history_app),
        follow_redirects=True,
    ) as client:
        with pytest.raises(httpx.HTTPStatusError) as exc_info:
            client.get("https://example.org/redirect-to-404")

    assert [r.status_code for r in exc_info.value.response.history] == [302]
    assert exc_info.value.response.is_closed is True


@pytest.mark.anyio
async def test_async_response_event_hooks_see_history_and_preserve_on_raise() -> None:
    seen: list[tuple[int, list[int]]] = []

    async def on_response(response: httpx.Response) -> None:
        seen.append((response.status_code, [r.status_code for r in response.history]))
        # Mutating response.history inside a hook must not corrupt client's history.
        response.history.append(httpx.Response(599))

    async with httpx.AsyncClient(
        event_hooks={"response": [on_response]},
        transport=httpx.MockTransport(_history_app),
        follow_redirects=True,
    ) as client:
        response = await client.get("https://example.org/start", auth=_Retry401Auth())

    assert response.status_code == 200
    assert seen == [
        (401, []),
        (302, [401]),
        (302, [401, 302]),
        (200, [401, 302, 302]),
    ]

    async def raise_on_error(response: httpx.Response) -> None:
        if response.is_error:
            response.raise_for_status()

    async with httpx.AsyncClient(
        event_hooks={"response": [raise_on_error]},
        transport=httpx.MockTransport(_history_app),
        follow_redirects=True,
    ) as client:
        with pytest.raises(httpx.HTTPStatusError) as exc_info:
            await client.get("https://example.org/redirect-to-404")

    assert [r.status_code for r in exc_info.value.response.history] == [302]
    assert exc_info.value.response.is_closed is True
