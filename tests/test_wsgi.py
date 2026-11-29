from __future__ import annotations

import ast
import os
import pathlib
import subprocess
import sys
import traceback
import typing
import wsgiref.validate
from functools import partial
from io import StringIO

import pytest

import httpx
from httpx._transports import wsgi as wsgi_module
from httpx._transports.wsgi import WSGIByteStream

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


class _ClosableWSGIResult:
    def __init__(
        self,
        chunks: tuple[bytes, ...],
        *,
        fail_on_index: int | None = None,
        close_error: BaseException | None = None,
        iterator_close_error: BaseException | None = None,
    ) -> None:
        self._chunks = chunks
        self._fail_on_index = fail_on_index
        self._close_error = close_error
        self._iterator_close_error = iterator_close_error
        self.close_count = 0
        self.iterator_closed = False

    def __iter__(self) -> typing.Iterator[bytes]:
        try:
            for idx, chunk in enumerate(self._chunks):
                if self._fail_on_index == idx:
                    raise RuntimeError(f"boom at {idx}")
                yield chunk
        finally:
            self.iterator_closed = True
            if self._iterator_close_error is not None:
                raise self._iterator_close_error

    def close(self) -> None:
        self.close_count += 1
        if self._close_error is not None:
            raise self._close_error


class _CustomBaseAbort(BaseException):
    pass


def test_wsgi_start_response_write() -> None:
    def write_and_return(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        write = start_response("200 OK", [("Content-Type", "text/plain")])
        write(b"")
        write(b"hello ")
        write(b"world")
        return [b"!"]

    validated_app = wsgiref.validate.validator(write_and_return)
    with httpx.Client(transport=httpx.WSGITransport(app=validated_app)) as client:
        response = client.get("http://www.example.org/")
        assert response.status_code == 200
        assert response.content == b"hello world!"

        with client.stream("GET", "http://www.example.org/") as streamed:
            assert list(streamed.iter_raw()) == [b"hello ", b"world", b"!"]

    # Mutable bytes-like buffers passed to write() are snapshotted via bytes(data)
    def write_bytearray(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        write = start_response("200 OK", [("Content-Type", "text/plain")])
        buf = bytearray(b"snapshot")
        write(typing.cast(bytes, buf))
        buf[:] = b"MUTATED!"
        return []

    with httpx.Client(transport=httpx.WSGITransport(app=write_bytearray)) as client:
        resp_snap = client.get("http://www.example.org/")
        assert resp_snap.status_code == 200
        assert resp_snap.content == b"snapshot"

    # Interleaved write() between generator yields and trailing write() after last yield
    def interleaved_write(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        write = start_response("200 OK", [("Content-Type", "text/plain")])
        write(b"pre-")
        yield b"y1-"
        write(b"mid-")
        yield b"y2-"
        write(b"post")

    with httpx.Client(transport=httpx.WSGITransport(app=interleaved_write)) as client:
        with client.stream("GET", "http://www.example.org/") as streamed:
            assert list(streamed.iter_raw()) == [
                b"pre-",
                b"y1-",
                b"mid-",
                b"y2-",
                b"post",
            ]

    # Backward compatibility: direct WSGIByteStream without written_chunks
    assert list(WSGIByteStream([b"direct"])) == [b"direct"]


def test_wsgi_head_omits_body_and_closes_result() -> None:
    created: list[_ClosableWSGIResult] = []

    def head_app(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        write = start_response("200 OK", [("Content-Type", "text/plain")])
        write(b"ignored-write")
        res = _ClosableWSGIResult((b"ignored-body",))
        created.append(res)
        return res

    with httpx.Client(transport=httpx.WSGITransport(app=head_app)) as client:
        response = client.head("http://www.example.org/")

    assert response.status_code == 200
    assert response.headers["Content-Type"] == "text/plain"
    assert response.content == b""
    assert created[0].close_count == 1
    assert created[0].iterator_closed is True


def test_wsgi_exc_info_headers_sent_and_duplicate_start_response() -> None:
    def _origin_failure() -> typing.NoReturn:
        raise KeyError("origin-boom")

    # (a) exc_info before headers_sent replaces headers;
    #     suppressed when raise_app_exceptions=False
    def exc_before_headers(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        start_response("200 OK", [("X-Stage", "initial")])
        try:
            _origin_failure()
        except KeyError:
            start_response(
                "503 Service Unavailable",
                [("X-Stage", "error")],
                sys.exc_info(),
            )
        return [b"error-body"]

    with httpx.Client(
        transport=httpx.WSGITransport(app=exc_before_headers, raise_app_exceptions=True)
    ) as client:
        with pytest.raises(KeyError, match="origin-boom") as exc_info:
            client.get("http://www.example.org/")
        tb_names = [frame.name for frame in traceback.extract_tb(exc_info.tb)]
        assert "_origin_failure" in tb_names

    with httpx.Client(
        transport=httpx.WSGITransport(
            app=exc_before_headers, raise_app_exceptions=False
        )
    ) as client:
        response = client.get("http://www.example.org/")
        assert response.status_code == 503
        assert response.headers["X-Stage"] == "error"
        assert response.content == b"error-body"

    # (b) exc_info AFTER write() re-raises immediately inside start_response
    after_write_caught: list[str] = []

    def exc_after_write(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        write = start_response("200 OK", [("Content-Type", "text/plain")])
        write(b"partial")
        try:
            _origin_failure()
        except KeyError:
            try:
                start_response(
                    "500 Internal Server Error",
                    [("Content-Type", "text/plain")],
                    sys.exc_info(),
                )
            except KeyError as reraised:
                after_write_caught.append(str(reraised))
                raise
        return []  # pragma: no cover

    with httpx.Client(
        transport=httpx.WSGITransport(app=exc_after_write, raise_app_exceptions=True)
    ) as client:
        with pytest.raises(KeyError, match="origin-boom") as exc_info:
            client.get("http://www.example.org/")
        tb_names = [frame.name for frame in traceback.extract_tb(exc_info.tb)]
        assert "_origin_failure" in tb_names
    assert after_write_caught == ["'origin-boom'"]

    # (c) exc_info AFTER Response returned (mid-stream) re-raises immediately
    def exc_mid_stream(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        start_response("200 OK", [("Content-Type", "text/plain")])
        yield b"chunk-1"
        try:
            _origin_failure()
        except KeyError:
            start_response(
                "500 Internal Server Error",
                [("Content-Type", "text/plain")],
                sys.exc_info(),
            )

    with httpx.Client(
        transport=httpx.WSGITransport(app=exc_mid_stream, raise_app_exceptions=True)
    ) as client:
        with pytest.raises(KeyError, match="origin-boom"):
            client.get("http://www.example.org/")

    # (d) Duplicate start_response without exc_info raises RuntimeError
    def dup_start_response(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        start_response("200 OK", [])
        start_response("201 Created", [])
        return [b"dup"]  # pragma: no cover

    with httpx.Client(
        transport=httpx.WSGITransport(app=dup_start_response, raise_app_exceptions=True)
    ) as client:
        with pytest.raises(RuntimeError, match="more than once without 'exc_info'"):
            client.get("http://www.example.org/")

    with httpx.Client(
        transport=httpx.WSGITransport(
            app=dup_start_response, raise_app_exceptions=False
        )
    ) as client:
        resp_dup = client.get("http://www.example.org/")
        assert resp_dup.status_code == 500
        assert resp_dup.content == b""

    # (e) Missing start_response raises RuntimeError and closes result
    missing_results: list[_ClosableWSGIResult] = []

    def no_start_response(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        res = _ClosableWSGIResult((b"data",))
        missing_results.append(res)
        return res

    with httpx.Client(
        transport=httpx.WSGITransport(app=no_start_response, raise_app_exceptions=True)
    ) as client:
        with pytest.raises(RuntimeError, match="without calling 'start_response'"):
            client.get("http://www.example.org/")
    assert missing_results[-1].close_count == 1
    assert missing_results[-1].iterator_closed is True

    with httpx.Client(
        transport=httpx.WSGITransport(app=no_start_response, raise_app_exceptions=False)
    ) as client:
        resp_missing = client.get("http://www.example.org/")
        assert resp_missing.status_code == 500
        assert resp_missing.content == b""
    assert missing_results[-1].close_count == 1
    assert missing_results[-1].iterator_closed is True


@pytest.mark.parametrize(
    "bad_status, expected_exc",
    [
        ("", ValueError),
        ("   ", ValueError),
        ("20 OK", ValueError),
        ("2000 OK", ValueError),
        ("200OK", ValueError),
        ("099 Bad", ValueError),
        ("abc OK", ValueError),
        ("\uff12\uff10\uff10 OK", ValueError),
        (None, RuntimeError),
        (200, RuntimeError),
    ],
)
def test_wsgi_invalid_status_validation(
    bad_status: typing.Any, expected_exc: type[Exception]
) -> None:
    created: list[_ClosableWSGIResult] = []

    def app(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        start_response(bad_status, [("Content-Type", "text/plain")])
        res = _ClosableWSGIResult((b"body",))
        created.append(res)
        return res

    with httpx.Client(
        transport=httpx.WSGITransport(app=app, raise_app_exceptions=True)
    ) as client:
        with pytest.raises(expected_exc):
            client.get("http://www.example.org/")
    assert created[-1].close_count == 1
    assert created[-1].iterator_closed is True

    with httpx.Client(
        transport=httpx.WSGITransport(app=app, raise_app_exceptions=False)
    ) as client:
        resp = client.get("http://www.example.org/")
    assert resp.status_code == 500
    assert resp.content == b""
    assert created[-1].close_count == 1
    assert created[-1].iterator_closed is True


def test_wsgi_invalid_headers_base_exception_and_midstream_suppression() -> None:
    # (a) response_headers=None raises RuntimeError / falls back to 500
    created_hdr: list[_ClosableWSGIResult] = []

    def none_headers_app(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        start_response("200 OK", typing.cast(typing.Any, None))
        res = _ClosableWSGIResult((b"body",))
        created_hdr.append(res)
        return res

    with httpx.Client(
        transport=httpx.WSGITransport(app=none_headers_app, raise_app_exceptions=True)
    ) as client:
        with pytest.raises(RuntimeError, match="response_headers"):
            client.get("http://www.example.org/")
    assert created_hdr[-1].close_count == 1

    with httpx.Client(
        transport=httpx.WSGITransport(app=none_headers_app, raise_app_exceptions=False)
    ) as client:
        resp = client.get("http://www.example.org/")
    assert resp.status_code == 500
    assert resp.content == b""
    assert created_hdr[-1].close_count == 1

    # (b) BaseException via exc_info closes stream and is never swallowed
    created_base: list[_ClosableWSGIResult] = []

    def base_exc_app(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        try:
            raise _CustomBaseAbort("abort")
        except _CustomBaseAbort:
            start_response("500 Error", [], sys.exc_info())
        res = _ClosableWSGIResult((b"body",))
        created_base.append(res)
        return res

    with httpx.Client(
        transport=httpx.WSGITransport(app=base_exc_app, raise_app_exceptions=True)
    ) as client:
        with pytest.raises(_CustomBaseAbort, match="abort"):
            client.get("http://www.example.org/")
    assert created_base[-1].close_count == 1
    assert created_base[-1].iterator_closed is True

    # (c) Priming failure in WSGIByteStream.__init__ closes result deterministically
    priming_results: list[_ClosableWSGIResult] = []

    def priming_fail_app(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        start_response("200 OK", [])
        res = _ClosableWSGIResult((b"first",), fail_on_index=0)
        priming_results.append(res)
        return res

    with httpx.Client(
        transport=httpx.WSGITransport(app=priming_fail_app, raise_app_exceptions=True)
    ) as client:
        with pytest.raises(RuntimeError, match="boom at 0"):
            client.get("http://www.example.org/")
    assert priming_results[-1].close_count == 1
    assert priming_results[-1].iterator_closed is True

    with httpx.Client(
        transport=httpx.WSGITransport(app=priming_fail_app, raise_app_exceptions=False)
    ) as client:
        resp_prime = client.get("http://www.example.org/")
    assert resp_prime.status_code == 500
    assert priming_results[-1].close_count == 1
    assert priming_results[-1].iterator_closed is True

    # (d) Mid-stream exception: raised when True, suppressed cleanly when False
    mid_results: list[_ClosableWSGIResult] = []

    def mid_fail_app(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        start_response("200 OK", [])
        res = _ClosableWSGIResult((b"part1", b"part2"), fail_on_index=1)
        mid_results.append(res)
        return res

    with httpx.Client(
        transport=httpx.WSGITransport(app=mid_fail_app, raise_app_exceptions=True)
    ) as client:
        with pytest.raises(RuntimeError, match="boom at 1"):
            client.get("http://www.example.org/")
    assert mid_results[-1].close_count == 1
    assert mid_results[-1].iterator_closed is True

    with httpx.Client(
        transport=httpx.WSGITransport(app=mid_fail_app, raise_app_exceptions=False)
    ) as client:
        resp_mid = client.get("http://www.example.org/")
    assert resp_mid.status_code == 200
    assert resp_mid.content == b"part1"
    assert mid_results[-1].close_count == 1
    assert mid_results[-1].iterator_closed is True


def test_wsgi_close_lifecycle_errors_and_duplicate_request_headers() -> None:
    # (a) Early stream close runs inner generator cleanup and outer close() once
    early_results: list[_ClosableWSGIResult] = []

    def multi_chunk_app(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        start_response("200 OK", [("Content-Type", "text/plain")])
        res = _ClosableWSGIResult((b"c1", b"c2", b"c3"))
        early_results.append(res)
        return res

    with httpx.Client(transport=httpx.WSGITransport(app=multi_chunk_app)) as client:
        full = client.get("http://www.example.org/")
        assert full.content == b"c1c2c3"
        assert early_results[-1].close_count == 1
        assert early_results[-1].iterator_closed is True

        with client.stream("GET", "http://www.example.org/") as response:
            first = next(response.iter_raw())
            assert first == b"c1"
        # Calling close() again is idempotent
        response.close()
    assert early_results[-1].close_count == 1
    assert early_results[-1].iterator_closed is True

    # (b) When both iterator.close() and result.close() fail, both run & first raises
    both_fail = _ClosableWSGIResult(
        (b"c1", b"c2"),
        iterator_close_error=RuntimeError("iter-close-err"),
        close_error=ValueError("result-close-err"),
    )
    stream = WSGIByteStream(both_fail)
    with pytest.raises(RuntimeError, match="iter-close-err"):
        stream.close()
    assert both_fail.iterator_closed is True
    assert both_fail.close_count == 1

    # (c) Duplicate Cookie ('; ') and other repeated headers (', ') + default port
    seen_env: dict[str, typing.Any] = {}

    def env_app(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        seen_env.update(environ)
        start_response("200 OK", [("X-Latin", "caf\xe9")])
        return [b"ok"]

    with httpx.Client(transport=httpx.WSGITransport(app=env_app)) as client:
        resp = client.get(
            "http://www.example.org/",
            headers=[
                ("Cookie", "a=1"),
                ("Cookie", "b=2"),
                ("X-Multi", "one"),
                ("X-Multi", "two"),
                ("Content-Type", "text/plain"),
            ],
        )
    assert resp.status_code == 200
    assert seen_env["HTTP_COOKIE"] == "a=1; b=2"
    assert seen_env["HTTP_X_MULTI"] == "one, two"
    assert seen_env["CONTENT_TYPE"] == "text/plain"


def test_wsgi_optimized_mode_without_asserts() -> None:
    wsgi_path = pathlib.Path(wsgi_module.__file__).resolve()
    tree = ast.parse(wsgi_path.read_text(encoding="utf-8"), filename=str(wsgi_path))
    assert_lines = [
        node.lineno for node in ast.walk(tree) if isinstance(node, ast.Assert)
    ]
    assert assert_lines == []

    script = """
import httpx

def no_start(environ, start_response):
    return [b"missing"]

def dup_start(environ, start_response):
    start_response("200 OK", [])
    start_response("201 Created", [])
    return [b"dup"]

def bad_status(environ, start_response):
    start_response("200OK", [])
    return [b"bad"]

def none_status(environ, start_response):
    start_response(None, [])
    return [b"bad"]

def none_headers(environ, start_response):
    start_response("200 OK", None)
    return [b"bad"]

if __debug__:
    raise SystemExit("Expected python -O")

for app, exc_type in (
    (no_start, RuntimeError),
    (dup_start, RuntimeError),
    (bad_status, ValueError),
    (none_status, RuntimeError),
    (none_headers, RuntimeError),
):
    with httpx.Client(
        transport=httpx.WSGITransport(app=app, raise_app_exceptions=True)
    ) as client:
        try:
            client.get("http://www.example.org/")
        except exc_type:
            pass
        else:
            raise SystemExit(f"Expected {exc_type.__name__} for {app.__name__}")

    with httpx.Client(
        transport=httpx.WSGITransport(app=app, raise_app_exceptions=False)
    ) as client:
        resp = client.get("http://www.example.org/")
        if resp.status_code != 500 or resp.content != b"":
            raise SystemExit(f"Expected 500 for {app.__name__}")

print("OK")
"""
    env = os.environ.copy()
    env["PYTHONPATH"] = os.path.dirname(
        os.path.dirname(os.path.abspath(httpx.__file__))
    )
    proc = subprocess.run(
        [sys.executable, "-O", "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r}\nstdout={proc.stdout!r}"
    assert proc.stdout.strip() == "OK"


@pytest.mark.parametrize(
    "bad_status",
    [
        "200 OK\r\nX-Injected: 1",
        "200 OK\nBad",
        "200 OK\x00",
        "200 OK\x7f",
        " 200 OK",
        "200\tOK",
        "200 \u2603",
    ],
)
def test_wsgi_status_rejects_crlf_ctls_and_non_latin1(bad_status: str) -> None:
    def bad_app(environ: WSGIEnvironment, start_response: StartResponse) -> list[bytes]:
        start_response(bad_status, [("Content-Type", "text/plain")])
        return [b"ok"]

    with httpx.Client(transport=httpx.WSGITransport(app=bad_app)) as client:
        with pytest.raises(ValueError, match="Invalid WSGI status line"):
            client.get("http://www.example.org/")

    with httpx.Client(
        transport=httpx.WSGITransport(app=bad_app, raise_app_exceptions=False)
    ) as client:
        response = client.get("http://www.example.org/")
    assert response.status_code == 500


@pytest.mark.parametrize(
    ("valid_status", "expected_code"),
    [
        ("200", 200),
        ("200 ", 200),
        ("200 OK\twith tab", 200),
        ("200 Caf\xe9", 200),
    ],
)
def test_wsgi_status_accepts_rfc9112_reason_phrases_and_bare_code(
    valid_status: str, expected_code: int
) -> None:
    def ok_app(environ: WSGIEnvironment, start_response: StartResponse) -> list[bytes]:
        start_response(valid_status, [("Content-Type", "text/plain")])
        return [b"ok"]

    with httpx.Client(transport=httpx.WSGITransport(app=ok_app)) as client:
        response = client.get("http://www.example.org/")
    assert response.status_code == expected_code
    assert response.content == b"ok"
