from __future__ import annotations

import sys
import typing
from datetime import timedelta

import chardet
import pytest

import httpx

if typing.TYPE_CHECKING:  # pragma: no cover
    from _typeshed.wsgi import StartResponse, WSGIEnvironment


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


@pytest.mark.anyio
async def test_client_elapsed_on_prebuffered_responses() -> None:
    factories: tuple[typing.Callable[[], httpx.Response], ...] = (
        lambda: httpx.Response(200),
        lambda: httpx.Response(200, content=b"raw-bytes"),
        lambda: httpx.Response(200, text="hello-text"),
        lambda: httpx.Response(200, json={"ok": True}),
    )

    for make_response in factories:
        sync_hook_elapsed: list[timedelta] = []

        def sync_handler(
            request: httpx.Request,
            *,
            factory: typing.Callable[[], httpx.Response] = make_response,
        ) -> httpx.Response:
            return factory()

        def sync_hook(
            response: httpx.Response,
            *,
            sink: list[timedelta] = sync_hook_elapsed,
        ) -> None:
            sink.append(response.elapsed)

        with httpx.Client(
            transport=httpx.MockTransport(sync_handler),
            event_hooks={"response": [sync_hook]},
            trust_env=False,
        ) as client:
            r_get = client.get("https://example.com/get")
            assert isinstance(r_get.elapsed, timedelta)
            assert r_get.elapsed >= timedelta(0)
            assert type(r_get.stream) is httpx.ByteStream

            with client.stream("GET", "https://example.com/stream") as r_stream:
                assert isinstance(r_stream.elapsed, timedelta)
                assert r_stream.elapsed >= timedelta(0)
                assert type(r_stream.stream) is httpx.ByteStream
                r_stream.read()
            assert isinstance(r_stream.elapsed, timedelta)

        assert len(sync_hook_elapsed) == 2
        assert all(e >= timedelta(0) for e in sync_hook_elapsed)

        async_hook_elapsed: list[timedelta] = []

        async def async_handler(
            request: httpx.Request,
            *,
            factory: typing.Callable[[], httpx.Response] = make_response,
        ) -> httpx.Response:
            return factory()

        async def async_hook(
            response: httpx.Response,
            *,
            sink: list[timedelta] = async_hook_elapsed,
        ) -> None:
            sink.append(response.elapsed)

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(async_handler),
            event_hooks={"response": [async_hook]},
            trust_env=False,
        ) as async_client:
            ar_get = await async_client.get("https://example.com/get")
            assert isinstance(ar_get.elapsed, timedelta)
            assert ar_get.elapsed >= timedelta(0)
            assert type(ar_get.stream) is httpx.ByteStream

            async with async_client.stream(
                "GET", "https://example.com/stream"
            ) as ar_stream:
                assert isinstance(ar_stream.elapsed, timedelta)
                assert ar_stream.elapsed >= timedelta(0)
                assert type(ar_stream.stream) is httpx.ByteStream
                await ar_stream.aread()
            assert isinstance(ar_stream.elapsed, timedelta)

        assert len(async_hook_elapsed) == 2
        assert all(e >= timedelta(0) for e in async_hook_elapsed)


@pytest.mark.anyio
async def test_client_elapsed_redirects_closed_errors_and_preset_preservation() -> None:
    # Redirect chain with pre-buffered responses (sync & async)
    def redirect_sync(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/start":
            return httpx.Response(302, headers={"Location": "/end"})
        return httpx.Response(200, text="done")

    async def redirect_async(request: httpx.Request) -> httpx.Response:
        return redirect_sync(request)

    with httpx.Client(
        transport=httpx.MockTransport(redirect_sync),
        follow_redirects=True,
        trust_env=False,
    ) as client:
        r_redir = client.get("https://example.com/start")
    assert r_redir.status_code == 200
    assert len(r_redir.history) == 1
    assert isinstance(r_redir.history[0].elapsed, timedelta)
    assert r_redir.history[0].elapsed >= timedelta(0)
    assert isinstance(r_redir.elapsed, timedelta)
    assert r_redir.elapsed >= timedelta(0)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(redirect_async),
        follow_redirects=True,
        trust_env=False,
    ) as async_client:
        ar_redir = await async_client.get("https://example.com/start")
    assert ar_redir.status_code == 200
    assert len(ar_redir.history) == 1
    assert isinstance(ar_redir.history[0].elapsed, timedelta)
    assert ar_redir.history[0].elapsed >= timedelta(0)
    assert isinstance(ar_redir.elapsed, timedelta)
    assert ar_redir.elapsed >= timedelta(0)

    # Custom transports returning pre-closed Response(500) (sync & async)
    class Closed500SyncTransport(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(500)

    class Closed500AsyncTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(500)

    with httpx.Client(transport=Closed500SyncTransport(), trust_env=False) as client:
        r_500 = client.get("https://example.com/error")
    assert r_500.status_code == 500
    assert isinstance(r_500.elapsed, timedelta)
    assert r_500.elapsed >= timedelta(0)

    async with httpx.AsyncClient(
        transport=Closed500AsyncTransport(), trust_env=False
    ) as async_client:
        ar_500 = await async_client.get("https://example.com/error")
    assert ar_500.status_code == 500
    assert isinstance(ar_500.elapsed, timedelta)
    assert ar_500.elapsed >= timedelta(0)

    # WSGITransport(raise_app_exceptions=False) 500 response populates elapsed
    def error_wsgi(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        try:
            raise RuntimeError("wsgi-error")
        except RuntimeError:
            start_response("500 Internal Server Error", [], sys.exc_info())
        return [b"error"]

    with httpx.Client(
        transport=httpx.WSGITransport(app=error_wsgi, raise_app_exceptions=False),
        trust_env=False,
    ) as client:
        r_wsgi = client.get("http://wsgi.example.com/error")
    assert r_wsgi.status_code == 500
    assert isinstance(r_wsgi.elapsed, timedelta)
    assert r_wsgi.elapsed >= timedelta(0)

    # Pre-set elapsed on an already-closed response is preserved untouched
    preset = timedelta(seconds=12.5)

    def preset_sync(request: httpx.Request) -> httpx.Response:
        resp = httpx.Response(200, content=b"cached")
        resp.elapsed = preset
        return resp

    async def preset_async(request: httpx.Request) -> httpx.Response:
        return preset_sync(request)

    with httpx.Client(
        transport=httpx.MockTransport(preset_sync), trust_env=False
    ) as client:
        r_preset = client.get("https://example.com/cached")
    assert r_preset.elapsed == preset

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(preset_async), trust_env=False
    ) as async_client:
        ar_preset = await async_client.get("https://example.com/cached")
    assert ar_preset.elapsed == preset


@pytest.mark.anyio
async def test_client_elapsed_streaming_and_standalone_contracts() -> None:
    class SyncStream(httpx.SyncByteStream):
        def __iter__(self) -> typing.Iterator[bytes]:
            yield b"stream-sync"

    class AsyncStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> typing.AsyncIterator[bytes]:
            yield b"stream-async"

    def stream_sync(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=SyncStream())

    async def stream_async(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=AsyncStream())

    with httpx.Client(
        transport=httpx.MockTransport(stream_sync), trust_env=False
    ) as client:
        with client.stream("GET", "https://example.com/stream") as r_sync:
            with pytest.raises(RuntimeError, match=r"'\.elapsed'"):
                _ = r_sync.elapsed
            assert r_sync.read() == b"stream-sync"
        assert isinstance(r_sync.elapsed, timedelta)
        assert r_sync.elapsed >= timedelta(0)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(stream_async), trust_env=False
    ) as async_client:
        async with async_client.stream("GET", "https://example.com/stream") as r_async:
            with pytest.raises(RuntimeError, match=r"'\.elapsed'"):
                _ = r_async.elapsed
            assert await r_async.aread() == b"stream-async"
        assert isinstance(r_async.elapsed, timedelta)
        assert r_async.elapsed >= timedelta(0)

    # Standalone pre-buffered Response outside a client still raises RuntimeError
    standalone = httpx.Response(200, content=b"standalone")
    with pytest.raises(RuntimeError, match=r"'\.elapsed'"):
        _ = standalone.elapsed
