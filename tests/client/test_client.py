from __future__ import annotations

import typing
from datetime import timedelta

import chardet
import pytest

import httpx


def autodetect(content):
    return chardet.detect(content).get("encoding")


def test_get(server):
    url = server.url
    with httpx.Client(http2=True) as http:
        response = http.get(url)
    assert response.status_code == 200
    assert response.url == url
    assert response.content == b"Hello, world!"
    assert response.text == "Hello, world!"
    assert response.http_version == "HTTP/1.1"
    assert response.encoding == "utf-8"
    assert response.request.url == url
    assert response.headers
    assert response.is_redirect is False
    assert repr(response) == "<Response [200 OK]>"
    assert response.elapsed > timedelta(0)


@pytest.mark.parametrize(
    "url",
    [
        pytest.param("invalid://example.org", id="scheme-not-http(s)"),
        pytest.param("://example.org", id="no-scheme"),
        pytest.param("http://", id="no-host"),
    ],
)
def test_get_invalid_url(server, url):
    with httpx.Client() as client:
        with pytest.raises((httpx.UnsupportedProtocol, httpx.LocalProtocolError)):
            client.get(url)


def test_build_request(server):
    url = server.url.copy_with(path="/echo_headers")
    headers = {"Custom-header": "value"}

    with httpx.Client() as client:
        request = client.build_request("GET", url)
        request.headers.update(headers)
        response = client.send(request)

    assert response.status_code == 200
    assert response.url == url

    assert response.json()["Custom-header"] == "value"


def test_build_post_request(server):
    url = server.url.copy_with(path="/echo_headers")
    headers = {"Custom-header": "value"}

    with httpx.Client() as client:
        request = client.build_request("POST", url)
        request.headers.update(headers)
        response = client.send(request)

    assert response.status_code == 200
    assert response.url == url

    assert response.json()["Content-length"] == "0"
    assert response.json()["Custom-header"] == "value"


def test_post(server):
    with httpx.Client() as client:
        response = client.post(server.url, content=b"Hello, world!")
    assert response.status_code == 200
    assert response.reason_phrase == "OK"


def test_post_json(server):
    with httpx.Client() as client:
        response = client.post(server.url, json={"text": "Hello, world!"})
    assert response.status_code == 200
    assert response.reason_phrase == "OK"


def test_stream_response(server):
    with httpx.Client() as client:
        with client.stream("GET", server.url) as response:
            content = response.read()
    assert response.status_code == 200
    assert content == b"Hello, world!"


def test_stream_iterator(server):
    body = b""

    with httpx.Client() as client:
        with client.stream("GET", server.url) as response:
            for chunk in response.iter_bytes():
                body += chunk

    assert response.status_code == 200
    assert body == b"Hello, world!"


def test_raw_iterator(server):
    body = b""

    with httpx.Client() as client:
        with client.stream("GET", server.url) as response:
            for chunk in response.iter_raw():
                body += chunk

    assert response.status_code == 200
    assert body == b"Hello, world!"


def test_cannot_stream_async_request(server):
    async def hello_world() -> typing.AsyncIterator[bytes]:  # pragma: no cover
        yield b"Hello, "
        yield b"world!"

    with httpx.Client() as client:
        with pytest.raises(RuntimeError):
            client.post(server.url, content=hello_world())


def test_raise_for_status(server):
    with httpx.Client() as client:
        for status_code in (200, 400, 404, 500, 505):
            response = client.request(
                "GET", server.url.copy_with(path=f"/status/{status_code}")
            )
            if 400 <= status_code < 600:
                with pytest.raises(httpx.HTTPStatusError) as exc_info:
                    response.raise_for_status()
                assert exc_info.value.response == response
                assert exc_info.value.request.url.path == f"/status/{status_code}"
            else:
                assert response.raise_for_status() is response


def test_options(server):
    with httpx.Client() as client:
        response = client.options(server.url)
    assert response.status_code == 200
    assert response.reason_phrase == "OK"


def test_head(server):
    with httpx.Client() as client:
        response = client.head(server.url)
    assert response.status_code == 200
    assert response.reason_phrase == "OK"


def test_put(server):
    with httpx.Client() as client:
        response = client.put(server.url, content=b"Hello, world!")
    assert response.status_code == 200
    assert response.reason_phrase == "OK"


def test_patch(server):
    with httpx.Client() as client:
        response = client.patch(server.url, content=b"Hello, world!")
    assert response.status_code == 200
    assert response.reason_phrase == "OK"


def test_delete(server):
    with httpx.Client() as client:
        response = client.delete(server.url)
    assert response.status_code == 200
    assert response.reason_phrase == "OK"


def test_base_url(server):
    base_url = server.url
    with httpx.Client(base_url=base_url) as client:
        response = client.get("/")
    assert response.status_code == 200
    assert response.url == base_url


def test_merge_absolute_url():
    client = httpx.Client(base_url="https://www.example.com/")
    request = client.build_request("GET", "http://www.example.com/")
    assert request.url == "http://www.example.com/"


def test_merge_relative_url():
    client = httpx.Client(base_url="https://www.example.com/")
    request = client.build_request("GET", "/testing/123")
    assert request.url == "https://www.example.com/testing/123"


def test_merge_relative_url_with_path():
    client = httpx.Client(base_url="https://www.example.com/some/path")
    request = client.build_request("GET", "/testing/123")
    assert request.url == "https://www.example.com/some/path/testing/123"


def test_merge_relative_url_with_dotted_path():
    client = httpx.Client(base_url="https://www.example.com/some/path")
    request = client.build_request("GET", "../testing/123")
    assert request.url == "https://www.example.com/some/testing/123"


def test_merge_relative_url_with_path_including_colon():
    client = httpx.Client(base_url="https://www.example.com/some/path")
    request = client.build_request("GET", "/testing:123")
    assert request.url == "https://www.example.com/some/path/testing:123"


def test_merge_relative_url_with_encoded_slashes():
    client = httpx.Client(base_url="https://www.example.com/")
    request = client.build_request("GET", "/testing%2F123")
    assert request.url == "https://www.example.com/testing%2F123"

    client = httpx.Client(base_url="https://www.example.com/base%2Fpath")
    request = client.build_request("GET", "/testing")
    assert request.url == "https://www.example.com/base%2Fpath/testing"


def test_context_managed_transport():
    class Transport(httpx.BaseTransport):
        def __init__(self) -> None:
            self.events: list[str] = []

        def close(self):
            # The base implementation of httpx.BaseTransport just
            # calls into `.close`, so simple transport cases can just override
            # this method for any cleanup, where more complex cases
            # might want to additionally override `__enter__`/`__exit__`.
            self.events.append("transport.close")

        def __enter__(self):
            super().__enter__()
            self.events.append("transport.__enter__")

        def __exit__(self, *args):
            super().__exit__(*args)
            self.events.append("transport.__exit__")

    transport = Transport()
    with httpx.Client(transport=transport):
        pass

    assert transport.events == [
        "transport.__enter__",
        "transport.close",
        "transport.__exit__",
    ]


def test_context_managed_transport_and_mount():
    class Transport(httpx.BaseTransport):
        def __init__(self, name: str) -> None:
            self.name: str = name
            self.events: list[str] = []

        def close(self):
            # The base implementation of httpx.BaseTransport just
            # calls into `.close`, so simple transport cases can just override
            # this method for any cleanup, where more complex cases
            # might want to additionally override `__enter__`/`__exit__`.
            self.events.append(f"{self.name}.close")

        def __enter__(self):
            super().__enter__()
            self.events.append(f"{self.name}.__enter__")

        def __exit__(self, *args):
            super().__exit__(*args)
            self.events.append(f"{self.name}.__exit__")

    transport = Transport(name="transport")
    mounted = Transport(name="mounted")
    with httpx.Client(transport=transport, mounts={"http://www.example.org": mounted}):
        pass

    assert transport.events == [
        "transport.__enter__",
        "transport.close",
        "transport.__exit__",
    ]
    assert mounted.events == [
        "mounted.__enter__",
        "mounted.close",
        "mounted.__exit__",
    ]


def hello_world(request):
    return httpx.Response(200, text="Hello, world!")


def test_client_closed_state_using_implicit_open():
    client = httpx.Client(transport=httpx.MockTransport(hello_world))

    assert not client.is_closed
    client.get("http://example.com")

    assert not client.is_closed
    client.close()

    assert client.is_closed

    # Once we're close we cannot make any more requests.
    with pytest.raises(RuntimeError):
        client.get("http://example.com")

    # Once we're closed we cannot reopen the client.
    with pytest.raises(RuntimeError):
        with client:
            pass  # pragma: no cover


def test_client_closed_state_using_with_block():
    with httpx.Client(transport=httpx.MockTransport(hello_world)) as client:
        assert not client.is_closed
        client.get("http://example.com")

    assert client.is_closed
    with pytest.raises(RuntimeError):
        client.get("http://example.com")


def echo_raw_headers(request: httpx.Request) -> httpx.Response:
    data = [
        (name.decode("ascii"), value.decode("ascii"))
        for name, value in request.headers.raw
    ]
    return httpx.Response(200, json=data)


def test_raw_client_header():
    """
    Set a header in the Client.
    """
    url = "http://example.org/echo_headers"
    headers = {"Example-Header": "example-value"}

    client = httpx.Client(
        transport=httpx.MockTransport(echo_raw_headers), headers=headers
    )
    response = client.get(url)

    assert response.status_code == 200
    assert response.json() == [
        ["Host", "example.org"],
        ["Accept", "*/*"],
        ["Accept-Encoding", "gzip, deflate, br, zstd"],
        ["Connection", "keep-alive"],
        ["User-Agent", f"python-httpx/{httpx.__version__}"],
        ["Example-Header", "example-value"],
    ]


def unmounted(request: httpx.Request) -> httpx.Response:
    data = {"app": "unmounted"}
    return httpx.Response(200, json=data)


def mounted(request: httpx.Request) -> httpx.Response:
    data = {"app": "mounted"}
    return httpx.Response(200, json=data)


def test_mounted_transport():
    transport = httpx.MockTransport(unmounted)
    mounts = {"custom://": httpx.MockTransport(mounted)}

    client = httpx.Client(transport=transport, mounts=mounts)

    response = client.get("https://www.example.com")
    assert response.status_code == 200
    assert response.json() == {"app": "unmounted"}

    response = client.get("custom://www.example.com")
    assert response.status_code == 200
    assert response.json() == {"app": "mounted"}


def test_all_mounted_transport():
    mounts = {"all://": httpx.MockTransport(mounted)}

    client = httpx.Client(mounts=mounts)

    response = client.get("https://www.example.com")
    assert response.status_code == 200
    assert response.json() == {"app": "mounted"}


def test_server_extensions(server):
    url = server.url.copy_with(path="/http_version_2")
    with httpx.Client(http2=True) as client:
        response = client.get(url)
    assert response.status_code == 200
    assert response.extensions["http_version"] == b"HTTP/1.1"


def test_client_decode_text_using_autodetect():
    # Ensure that a 'default_encoding=autodetect' on the response allows for
    # encoding autodetection to be used when no "Content-Type: text/plain; charset=..."
    # info is present.
    #
    # Here we have some french text encoded with ISO-8859-1, rather than UTF-8.
    text = (
        "Non-seulement Despréaux ne se trompait pas, mais de tous les écrivains "
        "que la France a produits, sans excepter Voltaire lui-même, imprégné de "
        "l'esprit anglais par son séjour à Londres, c'est incontestablement "
        "Molière ou Poquelin qui reproduit avec l'exactitude la plus vive et la "
        "plus complète le fond du génie français."
    )

    def cp1252_but_no_content_type(request):
        content = text.encode("ISO-8859-1")
        return httpx.Response(200, content=content)

    transport = httpx.MockTransport(cp1252_but_no_content_type)
    with httpx.Client(transport=transport, default_encoding=autodetect) as client:
        response = client.get("http://www.example.com")

        assert response.status_code == 200
        assert response.reason_phrase == "OK"
        assert response.encoding == "ISO-8859-1"
        assert response.text == text


def test_client_decode_text_using_explicit_encoding():
    # Ensure that a 'default_encoding="..."' on the response is used for text decoding
    # when no "Content-Type: text/plain; charset=..."" info is present.
    #
    # Here we have some french text encoded with ISO-8859-1, rather than UTF-8.
    text = (
        "Non-seulement Despréaux ne se trompait pas, mais de tous les écrivains "
        "que la France a produits, sans excepter Voltaire lui-même, imprégné de "
        "l'esprit anglais par son séjour à Londres, c'est incontestablement "
        "Molière ou Poquelin qui reproduit avec l'exactitude la plus vive et la "
        "plus complète le fond du génie français."
    )

    def cp1252_but_no_content_type(request):
        content = text.encode("ISO-8859-1")
        return httpx.Response(200, content=content)

    transport = httpx.MockTransport(cp1252_but_no_content_type)
    with httpx.Client(transport=transport, default_encoding=autodetect) as client:
        response = client.get("http://www.example.com")

        assert response.status_code == 200
        assert response.reason_phrase == "OK"
        assert response.encoding == "ISO-8859-1"
        assert response.text == text


def test_sync_transport_closes_pool_response_and_req_stream_on_post_pool_error():
    class _TrackedSyncReqStream(httpx.SyncByteStream):
        def __init__(self, *, fail_close: bool = False) -> None:
            self.closed = 0
            self.fail_close = fail_close

        def __iter__(self) -> typing.Iterator[bytes]:
            yield b"body"  # pragma: no cover

        def close(self) -> None:
            self.closed += 1
            if self.fail_close:
                raise RuntimeError("req close boom")

    class _FakePoolResp:
        def __init__(
            self,
            stream: typing.Any,
            *,
            headers: typing.Any = None,
            has_close: bool = True,
            fail_close: bool = False,
        ) -> None:
            self.status = 200
            self.headers = headers if headers is not None else []
            self.stream = stream
            self.extensions: dict[str, typing.Any] = {}
            self.closed = 0
            self._fail_close = fail_close
            if has_close:
                self.close = self._do_close

        def _do_close(self) -> None:
            self.closed += 1
            if self._fail_close:
                raise RuntimeError("resp close boom")

    class _CloseableStream:
        def __init__(self) -> None:
            self.closed = 0

        def __iter__(self) -> typing.Iterator[bytes]:
            yield b"ok"  # pragma: no cover

        def close(self) -> None:
            self.closed += 1

    class _FakePool:
        def __init__(self, resp: typing.Any) -> None:
            self._resp = resp

        def handle_request(self, req: typing.Any) -> typing.Any:
            return self._resp

    t = httpx.HTTPTransport()
    t.close()
    fake_resp = _FakePoolResp(stream=object(), has_close=True, fail_close=True)
    t._pool = _FakePool(fake_resp)  # type: ignore[assignment]
    req_stream = _TrackedSyncReqStream(fail_close=True)
    req = httpx.Request("POST", "https://example.com/", stream=req_stream)
    with pytest.raises(RuntimeError, match="sync iterable response stream"):
        t.handle_request(req)
    assert fake_resp.closed == 1
    assert req_stream.closed == 1

    fake_resp_ok_close = _FakePoolResp(stream=object(), has_close=True)
    t._pool = _FakePool(fake_resp_ok_close)  # type: ignore[assignment]
    req_stream_ok = _TrackedSyncReqStream()
    req_ok = httpx.Request("POST", "https://example.com/", stream=req_stream_ok)
    with pytest.raises(RuntimeError, match="sync iterable response stream"):
        t.handle_request(req_ok)
    assert fake_resp_ok_close.closed == 1
    assert req_stream_ok.closed == 1

    inner_stream = _CloseableStream()
    fake_resp2 = _FakePoolResp(
        stream=inner_stream, headers=[(123, b"bad")], has_close=False
    )
    t._pool = _FakePool(fake_resp2)  # type: ignore[assignment]
    req_bs = httpx.Request("POST", "https://example.com/", content=b"hi")
    with pytest.raises(AttributeError):
        t.handle_request(req_bs)
    assert inner_stream.closed == 1

    fake_resp3 = _FakePoolResp(stream=object(), has_close=False)
    t._pool = _FakePool(fake_resp3)  # type: ignore[assignment]
    with pytest.raises(RuntimeError, match="sync iterable response stream"):
        t.handle_request(req_bs)


@pytest.mark.anyio
async def test_async_transport_closes_pool_response_and_req_stream_on_error():
    class _TrackedAsyncReqStream(httpx.AsyncByteStream):
        def __init__(self, *, fail_close: bool = False) -> None:
            self.aclosed = 0
            self.fail_close = fail_close

        async def __aiter__(self) -> typing.AsyncIterator[bytes]:
            yield b"body"  # pragma: no cover

        async def aclose(self) -> None:
            self.aclosed += 1
            if self.fail_close:
                raise RuntimeError("req aclose boom")

    class _FakeAsyncPoolResp:
        def __init__(
            self,
            stream: typing.Any,
            *,
            headers: typing.Any = None,
            has_aclose: bool = True,
            fail_close: bool = False,
        ) -> None:
            self.status = 200
            self.headers = headers if headers is not None else []
            self.stream = stream
            self.extensions: dict[str, typing.Any] = {}
            self.aclosed = 0
            self._fail_close = fail_close
            if has_aclose:
                self.aclose = self._do_aclose

        async def _do_aclose(self) -> None:
            self.aclosed += 1
            if self._fail_close:
                raise RuntimeError("resp aclose boom")

    class _ACloseableStream:
        def __init__(self) -> None:
            self.aclosed = 0

        async def __aiter__(self) -> typing.AsyncIterator[bytes]:
            yield b"ok"  # pragma: no cover

        async def aclose(self) -> None:
            self.aclosed += 1

    class _FakeAsyncPool:
        def __init__(self, resp: typing.Any) -> None:
            self._resp = resp

        async def handle_async_request(self, req: typing.Any) -> typing.Any:
            return self._resp

    t = httpx.AsyncHTTPTransport()
    await t.aclose()
    fake_resp = _FakeAsyncPoolResp(stream=object(), has_aclose=True, fail_close=True)
    t._pool = _FakeAsyncPool(fake_resp)  # type: ignore[assignment]
    req_stream = _TrackedAsyncReqStream(fail_close=True)
    req = httpx.Request("POST", "https://example.com/", stream=req_stream)
    with pytest.raises(RuntimeError, match="async iterable response stream"):
        await t.handle_async_request(req)
    assert fake_resp.aclosed == 1
    assert req_stream.aclosed == 1

    fake_resp_ok_close = _FakeAsyncPoolResp(stream=object(), has_aclose=True)
    t._pool = _FakeAsyncPool(fake_resp_ok_close)  # type: ignore[assignment]
    req_stream_ok = _TrackedAsyncReqStream()
    req_ok = httpx.Request("POST", "https://example.com/", stream=req_stream_ok)
    with pytest.raises(RuntimeError, match="async iterable response stream"):
        await t.handle_async_request(req_ok)
    assert fake_resp_ok_close.aclosed == 1
    assert req_stream_ok.aclosed == 1

    inner_stream = _ACloseableStream()
    fake_resp2 = _FakeAsyncPoolResp(
        stream=inner_stream, headers=[(123, b"bad")], has_aclose=False
    )
    t._pool = _FakeAsyncPool(fake_resp2)  # type: ignore[assignment]
    req_bs = httpx.Request("POST", "https://example.com/", content=b"hi")
    with pytest.raises(AttributeError):
        await t.handle_async_request(req_bs)
    assert inner_stream.aclosed == 1

    fake_resp3 = _FakeAsyncPoolResp(stream=object(), has_aclose=False)
    t._pool = _FakeAsyncPool(fake_resp3)  # type: ignore[assignment]
    with pytest.raises(RuntimeError, match="async iterable response stream"):
        await t.handle_async_request(req_bs)
