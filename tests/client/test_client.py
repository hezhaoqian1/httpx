from __future__ import annotations

import types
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
async def test_client_transport_polarity_and_type_validation() -> None:
    def dummy_wsgi(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        start_response("200 OK", [])  # pragma: no cover
        return [b""]  # pragma: no cover

    async def dummy_asgi(
        scope: typing.MutableMapping[str, typing.Any],
        receive: typing.Callable[
            [], typing.Awaitable[typing.MutableMapping[str, typing.Any]]
        ],
        send: typing.Callable[
            [typing.MutableMapping[str, typing.Any]], typing.Awaitable[None]
        ],
    ) -> None:
        return  # pragma: no cover

    async with httpx.AsyncHTTPTransport() as async_transport:
        with pytest.raises(
            TypeError,
            match=(
                r"Client 'transport' must be a BaseTransport, "
                r"not an AsyncBaseTransport\."
            ),
        ):
            httpx.Client(
                transport=typing.cast(typing.Any, async_transport), trust_env=False
            )

    asgi_transport = httpx.ASGITransport(app=dummy_asgi)
    with pytest.raises(
        TypeError,
        match=(
            r"Client 'transport' must be a BaseTransport, "
            r"not an AsyncBaseTransport\."
        ),
    ):
        httpx.Client(transport=typing.cast(typing.Any, asgi_transport), trust_env=False)

    with httpx.HTTPTransport() as sync_transport:
        with pytest.raises(
            TypeError,
            match=(
                r"AsyncClient 'transport' must be an AsyncBaseTransport, "
                r"not a BaseTransport\."
            ),
        ):
            httpx.AsyncClient(
                transport=typing.cast(typing.Any, sync_transport), trust_env=False
            )

    wsgi_transport = httpx.WSGITransport(app=dummy_wsgi)
    with pytest.raises(
        TypeError,
        match=(
            r"AsyncClient 'transport' must be an AsyncBaseTransport, "
            r"not a BaseTransport\."
        ),
    ):
        httpx.AsyncClient(
            transport=typing.cast(typing.Any, wsgi_transport), trust_env=False
        )

    for bad_transport in (123, "http://example.com", object()):
        with pytest.raises(
            TypeError,
            match=r"Invalid type for 'transport'\. Expected BaseTransport or None",
        ):
            httpx.Client(
                transport=typing.cast(typing.Any, bad_transport), trust_env=False
            )

        with pytest.raises(
            TypeError,
            match=(
                r"Invalid type for 'transport'\. Expected AsyncBaseTransport or None"
            ),
        ):
            httpx.AsyncClient(
                transport=typing.cast(typing.Any, bad_transport), trust_env=False
            )


@pytest.mark.anyio
async def test_client_mounts_validation_and_no_transport_leak() -> None:
    for bad_mounts in ("https://", [], [("https://", None)], 123):
        with pytest.raises(
            TypeError,
            match=r"Invalid type for 'mounts'\. Expected a mapping or None",
        ):
            httpx.Client(mounts=typing.cast(typing.Any, bad_mounts), trust_env=False)

        with pytest.raises(
            TypeError,
            match=r"Invalid type for 'mounts'\. Expected a mapping or None",
        ):
            httpx.AsyncClient(
                mounts=typing.cast(typing.Any, bad_mounts), trust_env=False
            )

    for bad_key in (123, None):
        with pytest.raises(
            TypeError,
            match=r"Invalid type for mount pattern\. Expected str",
        ):
            httpx.Client(
                mounts=typing.cast(typing.Any, {bad_key: None}), trust_env=False
            )

        with pytest.raises(
            TypeError,
            match=r"Invalid type for mount pattern\. Expected str",
        ):
            httpx.AsyncClient(
                mounts=typing.cast(typing.Any, {bad_key: None}), trust_env=False
            )

    async with httpx.AsyncHTTPTransport() as async_transport:
        with pytest.raises(
            TypeError,
            match=(
                r"Client mount transport must be a BaseTransport, "
                r"not an AsyncBaseTransport\."
            ),
        ):
            httpx.Client(
                mounts=typing.cast(typing.Any, {"https://": async_transport}),
                trust_env=False,
            )

    with httpx.HTTPTransport() as sync_transport:
        with pytest.raises(
            TypeError,
            match=(
                r"AsyncClient mount transport must be an AsyncBaseTransport, "
                r"not a BaseTransport\."
            ),
        ):
            httpx.AsyncClient(
                mounts=typing.cast(typing.Any, {"https://": sync_transport}),
                trust_env=False,
            )

    for bad_val in (123, "http://proxy.example.com"):
        with pytest.raises(
            TypeError,
            match=r"Invalid type for mount transport\. Expected BaseTransport or None",
        ):
            httpx.Client(
                mounts=typing.cast(typing.Any, {"https://": bad_val}), trust_env=False
            )

        with pytest.raises(
            TypeError,
            match=(
                r"Invalid type for mount transport\. "
                r"Expected AsyncBaseTransport or None"
            ),
        ):
            httpx.AsyncClient(
                mounts=typing.cast(typing.Any, {"https://": bad_val}), trust_env=False
            )

    sync_init_calls: list[str] = []

    class TrackingClient(httpx.Client):
        def _init_transport(
            self, *args: typing.Any, **kwargs: typing.Any
        ) -> httpx.BaseTransport:
            sync_init_calls.append("transport")  # pragma: no cover
            return super()._init_transport(*args, **kwargs)  # pragma: no cover

        def _init_proxy_transport(
            self, *args: typing.Any, **kwargs: typing.Any
        ) -> httpx.BaseTransport:
            sync_init_calls.append("proxy")  # pragma: no cover
            return super()._init_proxy_transport(*args, **kwargs)  # pragma: no cover

    async_init_calls: list[str] = []

    class TrackingAsyncClient(httpx.AsyncClient):
        def _init_transport(
            self, *args: typing.Any, **kwargs: typing.Any
        ) -> httpx.AsyncBaseTransport:
            async_init_calls.append("transport")  # pragma: no cover
            return super()._init_transport(*args, **kwargs)  # pragma: no cover

        def _init_proxy_transport(
            self, *args: typing.Any, **kwargs: typing.Any
        ) -> httpx.AsyncBaseTransport:
            async_init_calls.append("proxy")  # pragma: no cover
            return super()._init_proxy_transport(*args, **kwargs)  # pragma: no cover

    for bad_kwargs in (
        {"mounts": "invalid"},
        {"mounts": {123: None}},
        {"mounts": {"https://": 123}},
        {"transport": 123},
    ):
        with pytest.raises(TypeError):
            TrackingClient(
                proxy="http://proxy.example.com:8080",
                trust_env=False,
                **typing.cast(typing.Any, bad_kwargs),
            )
        with pytest.raises(TypeError):
            TrackingAsyncClient(
                proxy="http://proxy.example.com:8080",
                trust_env=False,
                **typing.cast(typing.Any, bad_kwargs),
            )

    assert sync_init_calls == []
    assert async_init_calls == []


@pytest.mark.anyio
async def test_client_valid_transport_and_mounts() -> None:
    class CustomSyncTransport(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text="custom-sync")

    class CustomAsyncTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text="custom-async")

    def sync_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="mock-sync")

    async def async_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="mock-async")

    mock_sync = httpx.MockTransport(sync_handler)
    with httpx.Client(
        transport=mock_sync,
        mounts=types.MappingProxyType(
            {"https://example.com": mock_sync, "http://": None}
        ),
        trust_env=False,
    ) as client:
        assert client.get("https://example.com/").text == "mock-sync"
        assert client.get("http://other.example.com/").text == "mock-sync"

    mock_async = httpx.MockTransport(async_handler)
    async with httpx.AsyncClient(
        transport=mock_async,
        mounts=types.MappingProxyType(
            {"https://example.com": mock_async, "http://": None}
        ),
        trust_env=False,
    ) as async_client:
        assert (await async_client.get("https://example.com/")).text == "mock-async"
        assert (
            await async_client.get("http://other.example.com/")
        ).text == "mock-async"

    with httpx.Client(
        transport=CustomSyncTransport(), mounts={}, trust_env=False
    ) as custom_client:
        assert custom_client.get("https://example.com/").text == "custom-sync"

    async with httpx.AsyncClient(
        transport=CustomAsyncTransport(), mounts={}, trust_env=False
    ) as custom_async_client:
        assert (
            await custom_async_client.get("https://example.com/")
        ).text == "custom-async"
