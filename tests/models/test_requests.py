import pickle
import typing

import pytest

import httpx


def test_request_repr():
    request = httpx.Request("GET", "http://example.org")
    assert repr(request) == "<Request('GET', 'http://example.org')>"


def test_no_content():
    request = httpx.Request("GET", "http://example.org")
    assert "Content-Length" not in request.headers


def test_content_length_header():
    request = httpx.Request("POST", "http://example.org", content=b"test 123")
    assert request.headers["Content-Length"] == "8"


def test_iterable_content():
    class Content:
        def __iter__(self):
            yield b"test 123"  # pragma: no cover

    request = httpx.Request("POST", "http://example.org", content=Content())
    assert request.headers == {"Host": "example.org", "Transfer-Encoding": "chunked"}


def test_generator_with_transfer_encoding_header():
    def content() -> typing.Iterator[bytes]:
        yield b"test 123"  # pragma: no cover

    request = httpx.Request("POST", "http://example.org", content=content())
    assert request.headers == {"Host": "example.org", "Transfer-Encoding": "chunked"}


def test_generator_with_content_length_header():
    def content() -> typing.Iterator[bytes]:
        yield b"test 123"  # pragma: no cover

    headers = {"Content-Length": "8"}
    request = httpx.Request(
        "POST", "http://example.org", content=content(), headers=headers
    )
    assert request.headers == {"Host": "example.org", "Content-Length": "8"}


def test_url_encoded_data():
    request = httpx.Request("POST", "http://example.org", data={"test": "123"})
    request.read()

    assert request.headers["Content-Type"] == "application/x-www-form-urlencoded"
    assert request.content == b"test=123"


def test_json_encoded_data():
    request = httpx.Request("POST", "http://example.org", json={"test": 123})
    request.read()

    assert request.headers["Content-Type"] == "application/json"
    assert request.content == b'{"test":123}'


def test_headers():
    request = httpx.Request("POST", "http://example.org", json={"test": 123})

    assert request.headers == {
        "Host": "example.org",
        "Content-Type": "application/json",
        "Content-Length": "12",
    }


def test_read_and_stream_data():
    # Ensure a request may still be streamed if it has been read.
    # Needed for cases such as authentication classes that read the request body.
    request = httpx.Request("POST", "http://example.org", json={"test": 123})
    request.read()
    assert request.stream is not None
    assert isinstance(request.stream, typing.Iterable)
    content = b"".join(list(request.stream))
    assert content == request.content


@pytest.mark.anyio
async def test_aread_and_stream_data():
    # Ensure a request may still be streamed if it has been read.
    # Needed for cases such as authentication classes that read the request body.
    request = httpx.Request("POST", "http://example.org", json={"test": 123})
    await request.aread()
    assert request.stream is not None
    assert isinstance(request.stream, typing.AsyncIterable)
    content = b"".join([part async for part in request.stream])
    assert content == request.content


def test_cannot_access_streaming_content_without_read():
    # Ensure that streaming requests
    def streaming_body() -> typing.Iterator[bytes]:  # pragma: no cover
        yield b""

    request = httpx.Request("POST", "http://example.org", content=streaming_body())
    with pytest.raises(httpx.RequestNotRead):
        request.content  # noqa: B018


def test_transfer_encoding_header():
    async def streaming_body(data: bytes) -> typing.AsyncIterator[bytes]:
        yield data  # pragma: no cover

    data = streaming_body(b"test 123")

    request = httpx.Request("POST", "http://example.org", content=data)
    assert "Content-Length" not in request.headers
    assert request.headers["Transfer-Encoding"] == "chunked"


def test_ignore_transfer_encoding_header_if_content_length_exists():
    """
    `Transfer-Encoding` should be ignored if `Content-Length` has been set explicitly.
    See https://github.com/encode/httpx/issues/1168
    """

    def streaming_body(data: bytes) -> typing.Iterator[bytes]:
        yield data  # pragma: no cover

    data = streaming_body(b"abcd")

    headers = {"Content-Length": "4"}
    request = httpx.Request("POST", "http://example.org", content=data, headers=headers)
    assert "Transfer-Encoding" not in request.headers
    assert request.headers["Content-Length"] == "4"


def test_override_host_header():
    headers = {"host": "1.2.3.4:80"}

    request = httpx.Request("GET", "http://example.org", headers=headers)
    assert request.headers["Host"] == "1.2.3.4:80"


def test_override_accept_encoding_header():
    headers = {"Accept-Encoding": "identity"}

    request = httpx.Request("GET", "http://example.org", headers=headers)
    assert request.headers["Accept-Encoding"] == "identity"


def test_override_content_length_header():
    async def streaming_body(data: bytes) -> typing.AsyncIterator[bytes]:
        yield data  # pragma: no cover

    data = streaming_body(b"test 123")
    headers = {"Content-Length": "8"}

    request = httpx.Request("POST", "http://example.org", content=data, headers=headers)
    assert request.headers["Content-Length"] == "8"


def test_url():
    url = "http://example.org"
    request = httpx.Request("GET", url)
    assert request.url.scheme == "http"
    assert request.url.port is None
    assert request.url.path == "/"
    assert request.url.raw_path == b"/"

    url = "https://example.org/abc?foo=bar"
    request = httpx.Request("GET", url)
    assert request.url.scheme == "https"
    assert request.url.port is None
    assert request.url.path == "/abc"
    assert request.url.raw_path == b"/abc?foo=bar"


def test_request_picklable():
    request = httpx.Request("POST", "http://example.org", json={"test": 123})
    pickle_request = pickle.loads(pickle.dumps(request))
    assert pickle_request.method == "POST"
    assert pickle_request.url.path == "/"
    assert pickle_request.headers["Content-Type"] == "application/json"
    assert pickle_request.content == b'{"test":123}'
    assert pickle_request.stream is not None
    assert request.headers == {
        "Host": "example.org",
        "Content-Type": "application/json",
        "content-length": "12",
    }


@pytest.mark.anyio
async def test_request_async_streaming_content_picklable():
    async def streaming_body(data: bytes) -> typing.AsyncIterator[bytes]:
        yield data

    data = streaming_body(b"test 123")
    request = httpx.Request("POST", "http://example.org", content=data)
    pickle_request = pickle.loads(pickle.dumps(request))
    with pytest.raises(httpx.RequestNotRead):
        pickle_request.content  # noqa: B018
    with pytest.raises(httpx.StreamClosed):
        await pickle_request.aread()

    request = httpx.Request("POST", "http://example.org", content=data)
    await request.aread()
    pickle_request = pickle.loads(pickle.dumps(request))
    assert pickle_request.content == b"test 123"


def test_request_generator_content_picklable():
    def content() -> typing.Iterator[bytes]:
        yield b"test 123"  # pragma: no cover

    request = httpx.Request("POST", "http://example.org", content=content())
    pickle_request = pickle.loads(pickle.dumps(request))
    with pytest.raises(httpx.RequestNotRead):
        pickle_request.content  # noqa: B018
    with pytest.raises(httpx.StreamClosed):
        pickle_request.read()

    request = httpx.Request("POST", "http://example.org", content=content())
    request.read()
    pickle_request = pickle.loads(pickle.dumps(request))
    assert pickle_request.content == b"test 123"


def test_request_params():
    request = httpx.Request("GET", "http://example.com", params={})
    assert str(request.url) == "http://example.com"

    request = httpx.Request(
        "GET", "http://example.com?c=3", params={"a": "1", "b": "2"}
    )
    assert str(request.url) == "http://example.com?a=1&b=2"

    request = httpx.Request("GET", "http://example.com?a=1", params={})
    assert str(request.url) == "http://example.com"


class _TrackedByteStream(httpx.ByteStream):
    def __init__(
        self, stream: bytes = b"payload", *, fail_after_first: bool = False
    ) -> None:
        super().__init__(stream)
        self._fail_after_first = fail_after_first
        self.iter_count = 0
        self.aiter_count = 0
        self.close_count = 0
        self.aclose_count = 0

    def __iter__(self) -> typing.Iterator[bytes]:
        if self.close_count > 0:  # pragma: no cover
            raise RuntimeError("iterated after sync close")
        self.iter_count += 1
        yield self._stream
        if self._fail_after_first:
            raise RuntimeError("sync-iter-boom")

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        if self.aclose_count > 0:  # pragma: no cover
            raise RuntimeError("iterated after async aclose")
        self.aiter_count += 1
        yield self._stream
        if self._fail_after_first:
            raise RuntimeError("async-iter-boom")

    def close(self) -> None:
        self.close_count += 1

    async def aclose(self) -> None:
        self.aclose_count += 1


class _PreYieldFailBodyAuth(httpx.Auth):
    requires_request_body = True

    def auth_flow(
        self, request: httpx.Request
    ) -> typing.Generator[httpx.Request, httpx.Response, None]:
        raise RuntimeError("auth-pre-yield-boom")
        yield request  # pragma: no cover


class _PassThroughBodyAuth(httpx.Auth):
    requires_request_body = True

    def auth_flow(
        self, request: httpx.Request
    ) -> typing.Generator[httpx.Request, httpx.Response, None]:
        request.headers["X-Body-Len"] = str(len(request.content))
        yield request


def test_bytestream_subclass_not_eagerly_read_in_request_init(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sub = _TrackedByteStream(b"lazy")
    request_from_stream = httpx.Request("POST", "http://example.org/", stream=sub)
    with pytest.raises(httpx.RequestNotRead):
        _ = request_from_stream.content
    assert sub.iter_count == 0
    assert sub.close_count == 0

    # Exact type(stream) is ByteStream guard in Request.__init__ also avoids
    # eager read when encode_request returns a ByteStream subclass.
    sub_encoded = _TrackedByteStream(b"encoded-sub")
    monkeypatch.setattr(
        httpx._models,
        "encode_request",
        lambda **kwargs: ({"Transfer-Encoding": "chunked"}, sub_encoded),
    )
    request_from_content = httpx.Request("POST", "http://example.org/", content=b"x")
    assert request_from_content.stream is sub_encoded
    with pytest.raises(httpx.RequestNotRead):
        _ = request_from_content.content
    assert sub_encoded.iter_count == 0
    assert sub_encoded.close_count == 0


def test_request_read_closes_and_replaces_bytestream_subclass() -> None:
    sub = _TrackedByteStream(b"sync-data")
    request = httpx.Request("POST", "http://example.org/", stream=sub)
    with pytest.raises(httpx.RequestNotRead):
        _ = request.content

    assert request.read() == b"sync-data"
    assert sub.iter_count == 1
    assert sub.close_count == 1
    assert type(request.stream) is httpx.ByteStream

    # Subsequent reads & stream iteration use the buffered ByteStream cleanly.
    assert request.read() == b"sync-data"
    assert request.content == b"sync-data"
    assert isinstance(request.stream, httpx.SyncByteStream)
    assert b"".join(request.stream) == b"sync-data"
    assert sub.iter_count == 1
    assert sub.close_count == 1

    # Exact ByteStream retains identity and skips close().
    base = httpx.ByteStream(b"base")
    req_base = httpx.Request("POST", "http://example.org/", stream=base)
    assert req_base.read() == b"base"
    assert req_base.stream is base

    # Calling sync read() on an async-only stream raises RuntimeError.
    async def async_chunks() -> typing.AsyncIterator[bytes]:
        yield b"async"  # pragma: no cover

    req_async = httpx.Request("POST", "http://example.org/", content=async_chunks())
    with pytest.raises(RuntimeError, match="sync read on an async stream"):
        req_async.read()


@pytest.mark.anyio
async def test_request_aread_closes_and_replaces_bytestream_subclass() -> None:
    sub = _TrackedByteStream(b"async-data")
    request = httpx.Request("POST", "http://example.org/", stream=sub)
    with pytest.raises(httpx.RequestNotRead):
        _ = request.content

    assert await request.aread() == b"async-data"
    assert sub.aiter_count == 1
    assert sub.aclose_count == 1
    assert type(request.stream) is httpx.ByteStream

    # Subsequent aread() & async iteration use the buffered ByteStream cleanly.
    assert await request.aread() == b"async-data"
    assert request.content == b"async-data"
    assert isinstance(request.stream, httpx.AsyncByteStream)
    assert b"".join([part async for part in request.stream]) == b"async-data"
    assert sub.aiter_count == 1
    assert sub.aclose_count == 1

    # Exact ByteStream retains identity and skips aclose().
    base = httpx.ByteStream(b"base")
    req_base = httpx.Request("POST", "http://example.org/", stream=base)
    assert await req_base.aread() == b"base"
    assert req_base.stream is base

    # Calling async aread() on a sync-only stream raises RuntimeError.
    def sync_chunks() -> typing.Iterator[bytes]:
        yield b"sync"  # pragma: no cover

    req_sync = httpx.Request("POST", "http://example.org/", content=sync_chunks())
    with pytest.raises(RuntimeError, match="async read on a sync stream"):
        await req_sync.aread()


@pytest.mark.anyio
async def test_request_read_and_aread_close_bytestream_subclass_on_error() -> None:
    failing_sync = _TrackedByteStream(b"partial", fail_after_first=True)
    req_sync = httpx.Request("POST", "http://example.org/", stream=failing_sync)
    with pytest.raises(RuntimeError, match="sync-iter-boom"):
        req_sync.read()
    assert failing_sync.iter_count == 1
    assert failing_sync.close_count == 1
    with pytest.raises(httpx.RequestNotRead):
        _ = req_sync.content

    failing_async = _TrackedByteStream(b"partial", fail_after_first=True)
    req_async = httpx.Request("POST", "http://example.org/", stream=failing_async)
    with pytest.raises(RuntimeError, match="async-iter-boom"):
        await req_async.aread()
    assert failing_async.aiter_count == 1
    assert failing_async.aclose_count == 1
    with pytest.raises(httpx.RequestNotRead):
        _ = req_async.content


@pytest.mark.anyio
async def test_wsgi_asgi_and_body_auth_bytestream_subclass_cleanup_parity() -> None:
    def wsgi_app(
        environ: typing.Mapping[str, typing.Any],
        start_response: typing.Callable[..., typing.Any],
    ) -> typing.Iterable[bytes]:
        path = environ["PATH_INFO"]
        if path == "/boom":
            raise RuntimeError("wsgi-app-boom")
        if path == "/hop1":
            start_response("307 Temporary Redirect", [("Location", "/hop2")])
            return [b""]
        body = environ["wsgi.input"].read()
        start_response(
            "200 OK", [("X-Seen-Len", environ.get("HTTP_X_BODY_LEN", "none"))]
        )
        return [body]

    async def asgi_app(
        scope: typing.MutableMapping[str, typing.Any],
        receive: typing.Callable[
            [], typing.Awaitable[typing.MutableMapping[str, typing.Any]]
        ],
        send: typing.Callable[
            [typing.MutableMapping[str, typing.Any]], typing.Awaitable[None]
        ],
    ) -> None:
        path = scope["path"]
        if path == "/boom":
            raise RuntimeError("asgi-app-boom")
        if path == "/hop1":
            await send(
                {
                    "type": "http.response.start",
                    "status": 307,
                    "headers": [(b"location", b"/hop2")],
                }
            )
            await send({"type": "http.response.body", "body": b""})
            return
        parts: list[bytes] = []
        more_body = True
        while more_body:
            message = await receive()
            chunk = message.get("body", b"")
            if chunk:
                parts.append(chunk)
            more_body = message.get("more_body", False)
        seen_len = dict(scope["headers"]).get(b"x-body-len", b"none")
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"x-seen-len", seen_len)],
            }
        )
        await send({"type": "http.response.body", "body": b"".join(parts)})

    # 1. WSGITransport direct & app-exception cleanup
    with httpx.Client(
        transport=httpx.WSGITransport(app=wsgi_app, raise_app_exceptions=True)
    ) as client:
        s_ok = _TrackedByteStream(b"wsgi-body")
        r_ok = client.send(
            httpx.Request("POST", "http://example.org/echo", stream=s_ok)
        )
        assert r_ok.status_code == 200
        assert r_ok.content == b"wsgi-body"
        assert s_ok.iter_count == 1
        assert s_ok.close_count == 1

        s_boom = _TrackedByteStream(b"wsgi-boom")
        with pytest.raises(RuntimeError, match="wsgi-app-boom"):
            client.send(httpx.Request("POST", "http://example.org/boom", stream=s_boom))
        assert s_boom.iter_count == 1
        assert s_boom.close_count == 1

        # Pre-yield Auth(requires_request_body=True) error still closes subclass once
        s_auth_fail = _TrackedByteStream(b"secret")
        with pytest.raises(RuntimeError, match="auth-pre-yield-boom"):
            client.send(
                httpx.Request("POST", "http://example.org/echo", stream=s_auth_fail),
                auth=_PreYieldFailBodyAuth(),
            )
        assert s_auth_fail.iter_count == 1
        assert s_auth_fail.close_count == 1

        # Pass-through Auth(requires_request_body=True) + 307 redirect replays once
        s_redir = _TrackedByteStream(b"replayed-sync")
        r_redir = client.send(
            httpx.Request("POST", "http://example.org/hop1", stream=s_redir),
            auth=_PassThroughBodyAuth(),
            follow_redirects=True,
        )
        assert r_redir.status_code == 200
        assert r_redir.content == b"replayed-sync"
        assert r_redir.headers["X-Seen-Len"] == "13"
        assert s_redir.iter_count == 1
        assert s_redir.close_count == 1

    # 2. ASGITransport + Auth(requires_request_body=True) parity (asyncio & trio)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=asgi_app, raise_app_exceptions=True)
    ) as aclient:
        a_auth_fail = _TrackedByteStream(b"secret")
        with pytest.raises(RuntimeError, match="auth-pre-yield-boom"):
            await aclient.send(
                httpx.Request("POST", "http://example.org/echo", stream=a_auth_fail),
                auth=_PreYieldFailBodyAuth(),
            )
        assert a_auth_fail.aiter_count == 1
        assert a_auth_fail.aclose_count == 1

        a_boom = _TrackedByteStream(b"asgi-boom")
        with pytest.raises(RuntimeError, match="asgi-app-boom"):
            await aclient.send(
                httpx.Request("POST", "http://example.org/boom", stream=a_boom),
                auth=_PassThroughBodyAuth(),
            )
        assert a_boom.aiter_count == 1
        assert a_boom.aclose_count == 1

        a_redir = _TrackedByteStream(b"replayed-async")
        ar_redir = await aclient.send(
            httpx.Request("POST", "http://example.org/hop1", stream=a_redir),
            auth=_PassThroughBodyAuth(),
            follow_redirects=True,
        )
        assert ar_redir.status_code == 200
        assert ar_redir.content == b"replayed-async"
        assert ar_redir.headers["X-Seen-Len"] == "14"
        assert a_redir.aiter_count == 1
        assert a_redir.aclose_count == 1

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=asgi_app, raise_app_exceptions=False)
    ) as aclient_500:
        a_500 = _TrackedByteStream(b"asgi-500")
        ar_500 = await aclient_500.send(
            httpx.Request("POST", "http://example.org/boom", stream=a_500),
            auth=_PassThroughBodyAuth(),
        )
        assert ar_500.status_code == 500
        assert a_500.aiter_count == 1
        assert a_500.aclose_count == 1
