from __future__ import annotations

import sys
import typing
import wsgiref.validate
from functools import partial
from io import StringIO

import pytest

import httpx

if typing.TYPE_CHECKING:  # pragma: no cover
    from _typeshed.wsgi import StartResponse, WSGIApplication, WSGIEnvironment


def application_factory(output: typing.Iterable[bytes]) -> WSGIApplication:
    def application(environ, start_response):
        status = "200 OK"

        response_headers = [
            ("Content-type", "text/plain"),
        ]

        start_response(status, response_headers)

        for item in output:
            yield item

    return wsgiref.validate.validator(application)


def echo_body(
    environ: WSGIEnvironment, start_response: StartResponse
) -> typing.Iterable[bytes]:
    status = "200 OK"
    output = environ["wsgi.input"].read()

    response_headers = [
        ("Content-type", "text/plain"),
    ]

    start_response(status, response_headers)

    return [output]


def echo_body_with_response_stream(
    environ: WSGIEnvironment, start_response: StartResponse
) -> typing.Iterable[bytes]:
    status = "200 OK"

    response_headers = [("Content-Type", "text/plain")]

    start_response(status, response_headers)

    def output_generator(f: typing.IO[bytes]) -> typing.Iterator[bytes]:
        while True:
            output = f.read(2)
            if not output:
                break
            yield output

    return output_generator(f=environ["wsgi.input"])


def raise_exc(
    environ: WSGIEnvironment,
    start_response: StartResponse,
    exc: type[Exception] = ValueError,
) -> typing.Iterable[bytes]:
    status = "500 Server Error"
    output = b"Nope!"

    response_headers = [
        ("Content-type", "text/plain"),
    ]

    try:
        raise exc()
    except exc:
        exc_info = sys.exc_info()
        start_response(status, response_headers, exc_info)

    return [output]


def log_to_wsgi_log_buffer(environ, start_response):
    print("test1", file=environ["wsgi.errors"])
    environ["wsgi.errors"].write("test2")
    return echo_body(environ, start_response)


def test_wsgi():
    transport = httpx.WSGITransport(app=application_factory([b"Hello, World!"]))
    client = httpx.Client(transport=transport)
    response = client.get("http://www.example.org/")
    assert response.status_code == 200
    assert response.text == "Hello, World!"


def test_wsgi_upload():
    transport = httpx.WSGITransport(app=echo_body)
    client = httpx.Client(transport=transport)
    response = client.post("http://www.example.org/", content=b"example")
    assert response.status_code == 200
    assert response.text == "example"


def test_wsgi_upload_with_response_stream():
    transport = httpx.WSGITransport(app=echo_body_with_response_stream)
    client = httpx.Client(transport=transport)
    response = client.post("http://www.example.org/", content=b"example")
    assert response.status_code == 200
    assert response.text == "example"


def test_wsgi_exc():
    transport = httpx.WSGITransport(app=raise_exc)
    client = httpx.Client(transport=transport)
    with pytest.raises(ValueError):
        client.get("http://www.example.org/")


def test_wsgi_http_error():
    transport = httpx.WSGITransport(app=partial(raise_exc, exc=RuntimeError))
    client = httpx.Client(transport=transport)
    with pytest.raises(RuntimeError):
        client.get("http://www.example.org/")


def test_wsgi_generator():
    output = [b"", b"", b"Some content", b" and more content"]
    transport = httpx.WSGITransport(app=application_factory(output))
    client = httpx.Client(transport=transport)
    response = client.get("http://www.example.org/")
    assert response.status_code == 200
    assert response.text == "Some content and more content"


def test_wsgi_generator_empty():
    output = [b"", b"", b"", b""]
    transport = httpx.WSGITransport(app=application_factory(output))
    client = httpx.Client(transport=transport)
    response = client.get("http://www.example.org/")
    assert response.status_code == 200
    assert response.text == ""


def test_logging():
    buffer = StringIO()
    transport = httpx.WSGITransport(app=log_to_wsgi_log_buffer, wsgi_errors=buffer)
    client = httpx.Client(transport=transport)
    response = client.post("http://www.example.org/", content=b"example")
    assert response.status_code == 200  # no errors
    buffer.seek(0)
    assert buffer.read() == "test1\ntest2"


@pytest.mark.parametrize(
    "url, expected_server_port",
    [
        pytest.param("http://www.example.org", "80", id="auto-http"),
        pytest.param("https://www.example.org", "443", id="auto-https"),
        pytest.param("http://www.example.org:8000", "8000", id="explicit-port"),
    ],
)
def test_wsgi_server_port(url: str, expected_server_port: str) -> None:
    """
    SERVER_PORT is populated correctly from the requested URL.
    """
    hello_world_app = application_factory([b"Hello, World!"])
    server_port: str | None = None

    def app(environ, start_response):
        nonlocal server_port
        server_port = environ["SERVER_PORT"]
        return hello_world_app(environ, start_response)

    transport = httpx.WSGITransport(app=app)
    client = httpx.Client(transport=transport)
    response = client.get(url)
    assert response.status_code == 200
    assert response.text == "Hello, World!"
    assert server_port == expected_server_port


def test_wsgi_server_protocol():
    server_protocol = None

    def app(environ, start_response):
        nonlocal server_protocol
        server_protocol = environ["SERVER_PROTOCOL"]
        start_response("200 OK", [("Content-Type", "text/plain")])
        return [b"success"]

    transport = httpx.WSGITransport(app=app)
    with httpx.Client(transport=transport, base_url="http://testserver") as client:
        response = client.get("/")

    assert response.status_code == 200
    assert response.text == "success"
    assert server_protocol == "HTTP/1.1"


class _RawSyncStream(httpx.SyncByteStream):
    def __init__(self, chunks: tuple[bytes, ...]) -> None:
        self._chunks = chunks

    def __iter__(self) -> typing.Iterator[bytes]:
        for chunk in self._chunks:
            yield chunk


def test_wsgi_underscore_headers_do_not_spoof_cgi_keys() -> None:
    captured: list[dict[str, typing.Any]] = []

    def app(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        captured.append(dict(environ))
        length = int(environ.get("CONTENT_LENGTH") or 0)
        body = environ["wsgi.input"].read(length)
        start_response("200 OK", [("Content-Type", "application/octet-stream")])
        return [body]

    with httpx.Client(transport=httpx.WSGITransport(app=app)) as client:
        resp_post = client.post(
            "http://wsgi.test/post",
            content=b"hello",
            headers={
                "Content-Type": "application/json",
                "Content_Type": "text/spoofed",
                "Content_Length": "999",
            },
        )
        assert resp_post.status_code == 200
        assert resp_post.content == b"hello"
        env_post = captured[-1]
        assert env_post["CONTENT_TYPE"] == "application/json"
        assert env_post["HTTP_CONTENT_TYPE"] == "text/spoofed"
        assert env_post["CONTENT_LENGTH"] == "5"
        assert env_post["HTTP_CONTENT_LENGTH"] == "999"

        resp_get = client.get(
            "http://wsgi.test/get",
            headers={
                "Content_Type": "text/spoofed",
                "Content_Length": "42",
                "tRaNsFeR_eNcOdInG": "ChUnKeD",
            },
        )
        assert resp_get.status_code == 200
        env_get = captured[-1]
        assert "CONTENT_TYPE" not in env_get
        assert "CONTENT_LENGTH" not in env_get
        assert env_get["HTTP_CONTENT_TYPE"] == "text/spoofed"
        assert env_get["HTTP_CONTENT_LENGTH"] == "42"
        assert env_get["HTTP_TRANSFER_ENCODING"] == "ChUnKeD"

        req_mixed = httpx.Request(
            "POST",
            "http://wsgi.test/mixed",
            headers=[
                ("tRaNsFeR-eNcOdInG", "ChUnKeD"),
                ("cOnTeNt-TyPe", "text/plain"),
                ("cOnTeNt_TyPe", "text/spoofed"),
                ("cOnTeNt_LeNgTh", "999"),
                ("tRaNsFeR_eNcOdInG", "keep-me"),
            ],
            stream=_RawSyncStream((b"mixed",)),
        )
        resp_mixed = client.send(req_mixed)
        assert resp_mixed.status_code == 200
        assert resp_mixed.content == b"mixed"
        env_mixed = captured[-1]
        assert env_mixed["CONTENT_LENGTH"] == "5"
        assert env_mixed["CONTENT_TYPE"] == "text/plain"
        assert env_mixed["HTTP_CONTENT_TYPE"] == "text/spoofed"
        assert env_mixed["HTTP_CONTENT_LENGTH"] == "999"
        assert env_mixed["HTTP_TRANSFER_ENCODING"] == "keep-me"


def test_wsgi_chunked_and_streaming_content_length_and_duplicate_headers() -> None:
    captured: list[dict[str, typing.Any]] = []

    def app(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        captured.append(dict(environ))
        length = int(environ.get("CONTENT_LENGTH") or 0)
        body = environ["wsgi.input"].read(length)
        start_response("200 OK", [("Content-Type", "application/octet-stream")])
        return [body]

    validated_app = wsgiref.validate.validator(app)
    with httpx.Client(transport=httpx.WSGITransport(app=validated_app)) as client:

        def _chunks() -> typing.Iterator[bytes]:
            yield b"hello "
            yield b"wsgi!"

        r_chunked = client.post("http://wsgi.test/chunked", content=_chunks())
        assert r_chunked.status_code == 200
        assert r_chunked.content == b"hello wsgi!"
        env_chunked = captured[-1]
        assert env_chunked["CONTENT_LENGTH"] == "11"
        assert "HTTP_TRANSFER_ENCODING" not in env_chunked

        def _empty_chunks() -> typing.Iterator[bytes]:
            if False:  # pragma: no cover
                yield b""

        r_empty = client.post("http://wsgi.test/empty", content=_empty_chunks())
        assert r_empty.status_code == 200
        assert r_empty.content == b""
        env_empty = captured[-1]
        assert env_empty["CONTENT_LENGTH"] == "0"
        assert "HTTP_TRANSFER_ENCODING" not in env_empty

        req_multi_te = httpx.Request(
            "POST",
            "http://wsgi.test/multi-te",
            headers=[
                ("Transfer-Encoding", "gzip, , ChUnKeD"),
                ("Cookie", "a=1"),
                ("Cookie", "b=2"),
                ("X-Custom", "one"),
                ("X-Custom", "two"),
            ],
            stream=_RawSyncStream((b"ok",)),
        )
        r_multi = client.send(req_multi_te)
        assert r_multi.status_code == 200
        assert r_multi.content == b"ok"
        env_multi = captured[-1]
        assert env_multi["CONTENT_LENGTH"] == "2"
        assert env_multi["HTTP_TRANSFER_ENCODING"] == "gzip"
        assert env_multi["HTTP_COOKIE"] == "a=1; b=2"
        assert env_multi["HTTP_X_CUSTOM"] == "one, two"

        req_raw_stream = httpx.Request(
            "POST",
            "http://wsgi.test/raw-stream",
            stream=_RawSyncStream((b"raw",)),
        )
        r_raw = client.send(req_raw_stream)
        assert r_raw.status_code == 200
        assert r_raw.content == b"raw"
        assert captured[-1]["CONTENT_LENGTH"] == "3"
