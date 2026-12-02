from __future__ import annotations

import typing
from datetime import timedelta

import pytest

import httpx


@pytest.mark.anyio
async def test_get(server):
    url = server.url
    async with httpx.AsyncClient(http2=True) as client:
        response = await client.get(url)
    assert response.status_code == 200
    assert response.text == "Hello, world!"
    assert response.http_version == "HTTP/1.1"
    assert response.headers
    assert repr(response) == "<Response [200 OK]>"
    assert response.elapsed > timedelta(seconds=0)


@pytest.mark.parametrize(
    "url",
    [
        pytest.param("invalid://example.org", id="scheme-not-http(s)"),
        pytest.param("://example.org", id="no-scheme"),
        pytest.param("http://", id="no-host"),
    ],
)
@pytest.mark.anyio
async def test_get_invalid_url(server, url):
    async with httpx.AsyncClient() as client:
        with pytest.raises((httpx.UnsupportedProtocol, httpx.LocalProtocolError)):
            await client.get(url)


@pytest.mark.anyio
async def test_build_request(server):
    url = server.url.copy_with(path="/echo_headers")
    headers = {"Custom-header": "value"}
    async with httpx.AsyncClient() as client:
        request = client.build_request("GET", url)
        request.headers.update(headers)
        response = await client.send(request)

    assert response.status_code == 200
    assert response.url == url

    assert response.json()["Custom-header"] == "value"


@pytest.mark.anyio
async def test_post(server):
    url = server.url
    async with httpx.AsyncClient() as client:
        response = await client.post(url, content=b"Hello, world!")
    assert response.status_code == 200


@pytest.mark.anyio
async def test_post_json(server):
    url = server.url
    async with httpx.AsyncClient() as client:
        response = await client.post(url, json={"text": "Hello, world!"})
    assert response.status_code == 200


@pytest.mark.anyio
async def test_stream_response(server):
    async with httpx.AsyncClient() as client:
        async with client.stream("GET", server.url) as response:
            body = await response.aread()

    assert response.status_code == 200
    assert body == b"Hello, world!"
    assert response.content == b"Hello, world!"


@pytest.mark.anyio
async def test_access_content_stream_response(server):
    async with httpx.AsyncClient() as client:
        async with client.stream("GET", server.url) as response:
            pass

    assert response.status_code == 200
    with pytest.raises(httpx.ResponseNotRead):
        response.content  # noqa: B018


@pytest.mark.anyio
async def test_stream_request(server):
    async def hello_world() -> typing.AsyncIterator[bytes]:
        yield b"Hello, "
        yield b"world!"

    async with httpx.AsyncClient() as client:
        response = await client.post(server.url, content=hello_world())
    assert response.status_code == 200


@pytest.mark.anyio
async def test_cannot_stream_sync_request(server):
    def hello_world() -> typing.Iterator[bytes]:  # pragma: no cover
        yield b"Hello, "
        yield b"world!"

    async with httpx.AsyncClient() as client:
        with pytest.raises(RuntimeError):
            await client.post(server.url, content=hello_world())


@pytest.mark.anyio
async def test_raise_for_status(server):
    async with httpx.AsyncClient() as client:
        for status_code in (200, 400, 404, 500, 505):
            response = await client.request(
                "GET", server.url.copy_with(path=f"/status/{status_code}")
            )

            if 400 <= status_code < 600:
                with pytest.raises(httpx.HTTPStatusError) as exc_info:
                    response.raise_for_status()
                assert exc_info.value.response == response
            else:
                assert response.raise_for_status() is response


@pytest.mark.anyio
async def test_options(server):
    async with httpx.AsyncClient() as client:
        response = await client.options(server.url)
    assert response.status_code == 200
    assert response.text == "Hello, world!"


@pytest.mark.anyio
async def test_head(server):
    async with httpx.AsyncClient() as client:
        response = await client.head(server.url)
    assert response.status_code == 200
    assert response.text == ""


@pytest.mark.anyio
async def test_put(server):
    async with httpx.AsyncClient() as client:
        response = await client.put(server.url, content=b"Hello, world!")
    assert response.status_code == 200


@pytest.mark.anyio
async def test_patch(server):
    async with httpx.AsyncClient() as client:
        response = await client.patch(server.url, content=b"Hello, world!")
    assert response.status_code == 200


@pytest.mark.anyio
async def test_delete(server):
    async with httpx.AsyncClient() as client:
        response = await client.delete(server.url)
    assert response.status_code == 200
    assert response.text == "Hello, world!"


@pytest.mark.anyio
async def test_100_continue(server):
    headers = {"Expect": "100-continue"}
    content = b"Echo request body"

    async with httpx.AsyncClient() as client:
        response = await client.post(
            server.url.copy_with(path="/echo_body"), headers=headers, content=content
        )

    assert response.status_code == 200
    assert response.content == content


@pytest.mark.anyio
async def test_context_managed_transport():
    class Transport(httpx.AsyncBaseTransport):
        def __init__(self) -> None:
            self.events: list[str] = []

        async def aclose(self):
            # The base implementation of httpx.AsyncBaseTransport just
            # calls into `.aclose`, so simple transport cases can just override
            # this method for any cleanup, where more complex cases
            # might want to additionally override `__aenter__`/`__aexit__`.
            self.events.append("transport.aclose")

        async def __aenter__(self):
            await super().__aenter__()
            self.events.append("transport.__aenter__")

        async def __aexit__(self, *args):
            await super().__aexit__(*args)
            self.events.append("transport.__aexit__")

    transport = Transport()
    async with httpx.AsyncClient(transport=transport):
        pass

    assert transport.events == [
        "transport.__aenter__",
        "transport.aclose",
        "transport.__aexit__",
    ]


@pytest.mark.anyio
async def test_context_managed_transport_and_mount():
    class Transport(httpx.AsyncBaseTransport):
        def __init__(self, name: str) -> None:
            self.name: str = name
            self.events: list[str] = []

        async def aclose(self):
            # The base implementation of httpx.AsyncBaseTransport just
            # calls into `.aclose`, so simple transport cases can just override
            # this method for any cleanup, where more complex cases
            # might want to additionally override `__aenter__`/`__aexit__`.
            self.events.append(f"{self.name}.aclose")

        async def __aenter__(self):
            await super().__aenter__()
            self.events.append(f"{self.name}.__aenter__")

        async def __aexit__(self, *args):
            await super().__aexit__(*args)
            self.events.append(f"{self.name}.__aexit__")

    transport = Transport(name="transport")
    mounted = Transport(name="mounted")
    async with httpx.AsyncClient(
        transport=transport, mounts={"http://www.example.org": mounted}
    ):
        pass

    assert transport.events == [
        "transport.__aenter__",
        "transport.aclose",
        "transport.__aexit__",
    ]
    assert mounted.events == [
        "mounted.__aenter__",
        "mounted.aclose",
        "mounted.__aexit__",
    ]


def hello_world(request):
    return httpx.Response(200, text="Hello, world!")


@pytest.mark.anyio
async def test_client_closed_state_using_implicit_open():
    client = httpx.AsyncClient(transport=httpx.MockTransport(hello_world))

    assert not client.is_closed
    await client.get("http://example.com")

    assert not client.is_closed
    await client.aclose()

    assert client.is_closed
    # Once we're close we cannot make any more requests.
    with pytest.raises(RuntimeError):
        await client.get("http://example.com")

    # Once we're closed we cannot reopen the client.
    with pytest.raises(RuntimeError):
        async with client:
            pass  # pragma: no cover


@pytest.mark.anyio
async def test_client_closed_state_using_with_block():
    async with httpx.AsyncClient(transport=httpx.MockTransport(hello_world)) as client:
        assert not client.is_closed
        await client.get("http://example.com")

    assert client.is_closed
    with pytest.raises(RuntimeError):
        await client.get("http://example.com")


def unmounted(request: httpx.Request) -> httpx.Response:
    data = {"app": "unmounted"}
    return httpx.Response(200, json=data)


def mounted(request: httpx.Request) -> httpx.Response:
    data = {"app": "mounted"}
    return httpx.Response(200, json=data)


@pytest.mark.anyio
async def test_mounted_transport():
    transport = httpx.MockTransport(unmounted)
    mounts = {"custom://": httpx.MockTransport(mounted)}

    async with httpx.AsyncClient(transport=transport, mounts=mounts) as client:
        response = await client.get("https://www.example.com")
        assert response.status_code == 200
        assert response.json() == {"app": "unmounted"}

        response = await client.get("custom://www.example.com")
        assert response.status_code == 200
        assert response.json() == {"app": "mounted"}


@pytest.mark.anyio
async def test_async_mock_transport():
    async def hello_world(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="Hello, world!")

    transport = httpx.MockTransport(hello_world)

    async with httpx.AsyncClient(transport=transport) as client:
        response = await client.get("https://www.example.com")
        assert response.status_code == 200
        assert response.text == "Hello, world!"


@pytest.mark.anyio
async def test_cancellation_during_stream():
    """
    If any BaseException is raised during streaming the response, then the
    stream should be closed.

    This includes:

    * `asyncio.CancelledError` (A subclass of BaseException from Python 3.8 onwards.)
    * `trio.Cancelled`
    * `KeyboardInterrupt`
    * `SystemExit`

    See https://github.com/encode/httpx/issues/2139
    """
    stream_was_closed = False

    def response_with_cancel_during_stream(request):
        class CancelledStream(httpx.AsyncByteStream):
            async def __aiter__(self) -> typing.AsyncIterator[bytes]:
                yield b"Hello"
                raise KeyboardInterrupt()
                yield b", world"  # pragma: no cover

            async def aclose(self) -> None:
                nonlocal stream_was_closed
                stream_was_closed = True

        return httpx.Response(
            200, headers={"Content-Length": "12"}, stream=CancelledStream()
        )

    transport = httpx.MockTransport(response_with_cancel_during_stream)

    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(KeyboardInterrupt):
            await client.get("https://www.example.com")
        assert stream_was_closed


@pytest.mark.anyio
async def test_server_extensions(server):
    url = server.url
    async with httpx.AsyncClient(http2=True) as client:
        response = await client.get(url)
    assert response.status_code == 200
    assert response.extensions["http_version"] == b"HTTP/1.1"


@pytest.mark.anyio
async def test_async_client_mount_rollback_resilient_aclose_auth_and_stream_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import anyio

    events: list[str] = []

    class _TrackingAsyncTransport(httpx.AsyncBaseTransport):
        def __init__(
            self,
            name: str,
            *,
            fail_enter: bool = False,
            fail_exit: bool = False,
            fail_close: bool = False,
        ) -> None:
            self.name = name
            self.fail_enter = fail_enter
            self.fail_exit = fail_exit
            self.fail_close = fail_close

        async def __aenter__(self) -> _TrackingAsyncTransport:
            events.append(f"enter:{self.name}")
            if self.fail_enter:
                raise RuntimeError(f"enter-fail:{self.name}")
            return self

        async def __aexit__(self, *args: typing.Any) -> None:
            await anyio.sleep(0)
            events.append(f"exit:{self.name}")
            if self.fail_exit:
                raise RuntimeError(f"exit-fail:{self.name}")

        async def aclose(self) -> None:
            await anyio.sleep(0)
            events.append(f"aclose:{self.name}")
            if self.fail_close:
                raise RuntimeError(f"aclose-fail:{self.name}")

    # 1. LIFO rollback when a mount __aenter__ fails
    t_base = _TrackingAsyncTransport("base")
    t_ok = _TrackingAsyncTransport("ok", fail_exit=True)
    t_bad = _TrackingAsyncTransport("bad", fail_enter=True)
    with pytest.raises(RuntimeError, match="enter-fail:bad"):
        async with httpx.AsyncClient(
            transport=t_base,
            mounts={"http://a.example": t_ok, "http://b.example": t_bad},
            trust_env=False,
        ):
            pass
    assert events == ["enter:base", "enter:ok", "enter:bad", "exit:ok", "exit:base"]

    # 2. Resilient aclose() & __aexit__() close all transports even when one raises
    events.clear()
    c_close = httpx.AsyncClient(
        transport=_TrackingAsyncTransport("base", fail_close=True),
        mounts={"http://a.example": _TrackingAsyncTransport("m1", fail_close=True)},
        trust_env=False,
    )
    with pytest.raises(RuntimeError, match="aclose-fail:base"):
        await c_close.aclose()
    assert events == ["aclose:base", "aclose:m1"]

    events.clear()
    with pytest.raises(RuntimeError, match="exit-fail:base"):
        async with httpx.AsyncClient(
            transport=_TrackingAsyncTransport("base", fail_exit=True),
            mounts={"http://a.example": _TrackingAsyncTransport("m1", fail_exit=True)},
            trust_env=False,
        ):
            pass
    assert events == ["enter:base", "enter:m1", "exit:base", "exit:m1"]
    await httpx.AsyncHTTPTransport().aclose()

    # 3. Cancelled task still runs AsyncBaseTransport.__aexit__ under shielding
    events.clear()

    class _ShieldedAcloseTransport(httpx.AsyncBaseTransport):
        async def aclose(self) -> None:
            await anyio.sleep(0)
            events.append("aclose:shield")

    with anyio.CancelScope() as scope:
        async with _ShieldedAcloseTransport():
            scope.cancel()
    assert events == ["aclose:shield"]

    # 4. Async auth generator cleanup, abandoned upload close, single-request close
    auth_closed = False
    upload_closed = 0
    resp_closed = 0

    class _TrackedAsyncUpload(httpx.AsyncByteStream):
        async def __aiter__(self) -> typing.AsyncIterator[bytes]:
            yield b"body"

        async def aclose(self) -> None:
            nonlocal upload_closed
            upload_closed += 1

    class _TrackedAsyncResp(httpx.AsyncByteStream):
        async def __aiter__(self) -> typing.AsyncIterator[bytes]:
            yield b"ok"

        async def aclose(self) -> None:
            nonlocal resp_closed
            resp_closed += 1

    class _GenAuth(httpx.Auth):
        def auth_flow(
            self, request: httpx.Request
        ) -> typing.Generator[httpx.Request, httpx.Response, None]:
            nonlocal auth_closed
            try:
                resp = yield request
                if resp.status_code == 401:
                    yield httpx.Request("POST", request.url, content=b"retry")
            finally:
                auth_closed = True

    calls = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if request.url.path == "/auth" and calls == 1:
            return httpx.Response(401, stream=_TrackedAsyncResp())
        if request.url.path == "/redir":
            return httpx.Response(303, headers={"Location": "/done"})
        return httpx.Response(200, stream=_TrackedAsyncResp())

    class _StreamingAsyncMockTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return _handler(request)

    async with httpx.AsyncClient(
        transport=_StreamingAsyncMockTransport(),
        follow_redirects=True,
        trust_env=False,
    ) as client:
        req_auth = httpx.Request(
            "POST", "https://example.com/auth", stream=_TrackedAsyncUpload()
        )
        r1 = await client.send(req_auth, auth=_GenAuth())
        assert r1.status_code == 200
        assert auth_closed is True
        assert upload_closed == 1

        req_redir = httpx.Request(
            "POST", "https://example.com/redir", stream=_TrackedAsyncUpload()
        )
        r2 = await client.send(req_redir)
        assert r2.status_code == 200
        assert upload_closed == 2

        req_aread = httpx.Request(
            "POST", "https://example.com/read", stream=_TrackedAsyncUpload()
        )
        assert await req_aread.aread() == b"body"
        assert upload_closed == 3

        monkeypatch.setattr(
            client.cookies,
            "extract_cookies",
            lambda _r: (_ for _ in ()).throw(RuntimeError("cookie-boom")),
        )
        prev_resp_closed = resp_closed
        with pytest.raises(RuntimeError, match="cookie-boom"):
            await client.get("https://example.com/done")
        assert resp_closed == prev_resp_closed + 1


@pytest.mark.anyio
async def test_async_client_send_closes_mismatched_sync_request_stream() -> None:
    class _TrackedSyncStream(httpx.SyncByteStream):
        def __init__(self, *, fail_close: bool = False) -> None:
            self.closed = 0
            self.fail_close = fail_close

        def __iter__(self) -> typing.Iterator[bytes]:
            yield b"payload"  # pragma: no cover

        def close(self) -> None:
            self.closed += 1
            if self.fail_close:
                raise RuntimeError("close failed")

    transport = httpx.MockTransport(lambda _r: httpx.Response(200))
    async with httpx.AsyncClient(transport=transport) as client:
        s_ok = _TrackedSyncStream()
        req_ok = httpx.Request("POST", "https://example.com/upload", stream=s_ok)
        with pytest.raises(
            RuntimeError,
            match="Attempted to send a sync request with an AsyncClient instance.",
        ):
            await client.send(req_ok)
        assert s_ok.closed == 1

        s_err = _TrackedSyncStream(fail_close=True)
        req_err = httpx.Request("POST", "https://example.com/upload", stream=s_err)
        with pytest.raises(
            RuntimeError,
            match="Attempted to send a sync request with an AsyncClient instance.",
        ):
            await client.send(req_err)
        assert s_err.closed == 1

        req_other = httpx.Request("POST", "https://example.com/upload")
        req_other.stream = object()  # type: ignore[assignment]
        with pytest.raises(
            RuntimeError,
            match="Attempted to send a sync request with an AsyncClient instance.",
        ):
            await client.send(req_other)

        # Auth pre-yield error (requires_request_body + SyncByteStream and custom auth
        # raising before yield with failing AsyncByteStream.aclose) closes stream.
        class _RequiresBodyAuth(httpx.Auth):
            requires_request_body = True

            def auth_flow(
                self, request: httpx.Request
            ) -> typing.Generator[
                httpx.Request, httpx.Response, None
            ]:  # pragma: no cover
                yield request

        s_auth = _TrackedSyncStream()
        req_auth = httpx.Request("POST", "https://example.com/upload", stream=s_auth)
        with pytest.raises(AssertionError):
            await client.send(req_auth, auth=_RequiresBodyAuth())
        assert s_auth.closed == 1

        class _FailingPreYieldAuth(httpx.Auth):
            async def async_auth_flow(
                self, request: httpx.Request
            ) -> typing.AsyncGenerator[httpx.Request, httpx.Response]:
                raise RuntimeError("auth pre-yield boom")
                yield request  # pragma: no cover

        class _FailingAsyncStream(httpx.AsyncByteStream):
            def __init__(self) -> None:
                self.aclosed = 0

            async def __aiter__(self) -> typing.AsyncIterator[bytes]:
                yield b"x"  # pragma: no cover

            async def aclose(self) -> None:
                self.aclosed += 1
                raise RuntimeError("aclose boom")

        a_auth = _FailingAsyncStream()
        req_a_auth = httpx.Request("POST", "https://example.com/upload", stream=a_auth)
        with pytest.raises(RuntimeError, match="auth pre-yield boom"):
            await client.send(req_a_auth, auth=_FailingPreYieldAuth())
        assert a_auth.aclosed == 1

        # requires_request_body + failing non-ByteStream AsyncByteStream closes once.
        class _FailingReadAsyncStream(httpx.AsyncByteStream):
            def __init__(self) -> None:
                self.aclosed = 0

            async def __aiter__(self) -> typing.AsyncIterator[bytes]:
                raise RuntimeError("read boom")
                yield b""  # pragma: no cover

            async def aclose(self) -> None:
                self.aclosed += 1

        a_read_fail = _FailingReadAsyncStream()
        req_a_read = httpx.Request(
            "POST", "https://example.com/upload", stream=a_read_fail
        )
        with pytest.raises(RuntimeError, match="read boom"):
            await client.send(req_a_read, auth=_RequiresBodyAuth())
        assert a_read_fail.aclosed == 1

        # Non-ByteStream sentinel in pre-yield auth failure does not crash cleanup.
        req_auth_other = httpx.Request("POST", "https://example.com/upload")
        req_auth_other.stream = object()  # type: ignore[assignment]
        with pytest.raises(RuntimeError, match="auth pre-yield boom"):
            await client.send(req_auth_other, auth=_FailingPreYieldAuth())

    # Request hook failure closes mismatched SyncByteStream.
    async def _bad_hook(_r: httpx.Request) -> None:
        raise RuntimeError("hook boom")

    async with httpx.AsyncClient(
        transport=transport, event_hooks={"request": [_bad_hook]}
    ) as hook_client:
        s_hook = _TrackedSyncStream()
        req_hook = httpx.Request("POST", "https://example.com/upload", stream=s_hook)
        with pytest.raises(RuntimeError, match="hook boom"):
            await hook_client.send(req_hook)
        assert s_hook.closed == 1

        req_hook_other = httpx.Request("POST", "https://example.com/upload")
        req_hook_other.stream = object()  # type: ignore[assignment]
        with pytest.raises(RuntimeError, match="hook boom"):
            await hook_client.send(req_hook_other)
