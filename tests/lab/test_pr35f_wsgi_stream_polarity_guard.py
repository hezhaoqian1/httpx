from __future__ import annotations

import ast
import inspect
import os
import pathlib
import subprocess
import sys
import typing

import pytest

import httpx
import httpx._transports.wsgi as wsgi_mod

if typing.TYPE_CHECKING:  # pragma: no cover
    from _typeshed.wsgi import StartResponse, WSGIEnvironment

_ASGIMessage = typing.MutableMapping[str, typing.Any]
_ASGIReceive = typing.Callable[[], typing.Awaitable[_ASGIMessage]]
_ASGISend = typing.Callable[[_ASGIMessage], typing.Awaitable[None]]


class _TrackedSyncStream(httpx.SyncByteStream):
    def __init__(self, chunks: tuple[bytes, ...] = (b"sync",)) -> None:
        self._chunks = chunks
        self.iterated = False
        self.closed = False

    def __iter__(self) -> typing.Iterator[bytes]:
        self.iterated = True
        yield from self._chunks

    def close(self) -> None:
        self.closed = True


class _TrackedAsyncStream(httpx.AsyncByteStream):
    def __init__(self, chunks: tuple[bytes, ...] = (b"async",)) -> None:
        self._chunks = chunks
        self.iterated = False
        self.closed = False

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        self.iterated = True  # pragma: no cover
        for chunk in self._chunks:  # pragma: no cover
            yield chunk  # pragma: no cover

    async def aclose(self) -> None:
        self.closed = True  # pragma: no cover


def _make_echo_wsgi_app(
    calls: list[bytes],
) -> typing.Callable[[WSGIEnvironment, StartResponse], typing.Iterable[bytes]]:
    def _app(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        body = environ["wsgi.input"].read()
        calls.append(body)
        start_response("200 OK", [("Content-Type", "application/octet-stream")])
        return [body]

    return _app


def _make_echo_asgi_app(
    calls: list[bytes],
) -> typing.Callable[[_ASGIMessage, _ASGIReceive, _ASGISend], typing.Awaitable[None]]:
    async def _app(scope: _ASGIMessage, receive: _ASGIReceive, send: _ASGISend) -> None:
        chunks: list[bytes] = []
        more_body = True
        while more_body:
            message = await receive()
            chunks.append(message.get("body", b""))
            more_body = bool(message.get("more_body", False))
        body = b"".join(chunks)
        calls.append(body)
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"application/octet-stream")],
            }
        )
        await send({"type": "http.response.body", "body": body, "more_body": False})

    return _app


@pytest.mark.parametrize("raise_app_exceptions", [True, False])
def test_pr35f_wsgi_rejects_prebuffered_async_stream(
    raise_app_exceptions: bool,
) -> None:
    calls: list[bytes] = []
    transport = httpx.WSGITransport(
        app=_make_echo_wsgi_app(calls),
        raise_app_exceptions=raise_app_exceptions,
    )
    expected_msg = (
        r"^Attempted to send an async request with a WSGITransport instance\.$"
    )

    # Pre-buffered Request carrying an AsyncByteStream (_content already set)
    prebuffered_stream = _TrackedAsyncStream()
    prebuffered_req = httpx.Request(
        "POST", "http://wsgi.test/prebuffered", stream=prebuffered_stream
    )
    prebuffered_req._content = b"already-buffered"
    with pytest.raises(RuntimeError, match=expected_msg):
        transport.handle_request(prebuffered_req)
    assert calls == []
    assert prebuffered_stream.iterated is False
    assert prebuffered_stream.closed is False
    assert prebuffered_req.content == b"already-buffered"

    # Client.send() also rejects eagerly before reaching the transport
    client_msg = r"^Attempted to send an async request with a sync Client instance\.$"
    with httpx.Client(transport=transport, trust_env=False) as client:
        with pytest.raises(RuntimeError, match=client_msg):
            client.send(prebuffered_req)
    assert calls == []
    assert prebuffered_stream.iterated is False
    assert prebuffered_stream.closed is False
    assert prebuffered_req.content == b"already-buffered"


@pytest.mark.parametrize("raise_app_exceptions", [True, False])
def test_pr35f_wsgi_rejects_unbuffered_and_invalid_async_streams(
    raise_app_exceptions: bool,
) -> None:
    calls: list[bytes] = []
    transport = httpx.WSGITransport(
        app=_make_echo_wsgi_app(calls),
        raise_app_exceptions=raise_app_exceptions,
    )
    expected_msg = (
        r"^Attempted to send an async request with a WSGITransport instance\.$"
    )

    # 1. Unbuffered AsyncByteStream rejected directly by WSGITransport
    unbuffered_stream = _TrackedAsyncStream()
    unbuffered_req = httpx.Request(
        "POST", "http://wsgi.test/unbuffered", stream=unbuffered_stream
    )
    with pytest.raises(RuntimeError, match=expected_msg):
        transport.handle_request(unbuffered_req)
    assert calls == []
    assert unbuffered_stream.iterated is False
    assert unbuffered_stream.closed is False
    assert not hasattr(unbuffered_req, "_content")

    # Client.send() also rejects eagerly before reaching the transport
    client_msg = r"^Attempted to send an async request with a sync Client instance\.$"
    with httpx.Client(transport=transport, trust_env=False) as client:
        with pytest.raises(RuntimeError, match=client_msg):
            client.send(unbuffered_req)
    assert calls == []
    assert unbuffered_stream.iterated is False
    assert unbuffered_stream.closed is False
    assert not hasattr(unbuffered_req, "_content")

    # 2. Async generator body (AsyncIteratorByteStream) remains unstarted
    async def _agen() -> typing.AsyncGenerator[bytes, None]:
        yield b"chunk"  # pragma: no cover

    agen = _agen()
    agen_req = httpx.Request("POST", "http://wsgi.test/agen", content=agen)
    with pytest.raises(RuntimeError, match=expected_msg):
        transport.handle_request(agen_req)
    assert calls == []
    assert inspect.getasyncgenstate(agen) == inspect.AGEN_CREATED

    # 3. Arbitrary non-SyncByteStream object (unbuffered and pre-buffered)
    invalid_req = httpx.Request("POST", "http://wsgi.test/invalid")
    invalid_req.stream = typing.cast(typing.Any, object())
    with pytest.raises(RuntimeError, match=expected_msg):
        transport.handle_request(invalid_req)

    invalid_req._content = b"prebuffered-invalid"
    with pytest.raises(RuntimeError, match=expected_msg):
        transport.handle_request(invalid_req)
    assert calls == []


@pytest.mark.anyio
@pytest.mark.parametrize("raise_app_exceptions", [True, False])
async def test_pr35f_wsgi_asgi_stream_polarity_symmetry(
    raise_app_exceptions: bool,
) -> None:
    wsgi_calls: list[bytes] = []
    asgi_calls: list[bytes] = []
    wsgi_transport = httpx.WSGITransport(
        app=_make_echo_wsgi_app(wsgi_calls),
        raise_app_exceptions=raise_app_exceptions,
    )
    asgi_transport = httpx.ASGITransport(
        app=_make_echo_asgi_app(asgi_calls),
        raise_app_exceptions=raise_app_exceptions,
    )

    for prebuffered in (False, True):
        # WSGITransport + AsyncByteStream
        async_stream = _TrackedAsyncStream()
        wsgi_req = httpx.Request("POST", "http://wsgi.test/sym", stream=async_stream)
        if prebuffered:
            wsgi_req._content = b"prebuffered"
        with pytest.raises(
            RuntimeError,
            match=(
                r"^Attempted to send an async request with a WSGITransport"
                r" instance\.$"
            ),
        ):
            wsgi_transport.handle_request(wsgi_req)
        assert async_stream.iterated is False
        assert async_stream.closed is False

        # ASGITransport + SyncByteStream
        sync_stream = _TrackedSyncStream()
        asgi_req = httpx.Request("POST", "http://asgi.test/sym", stream=sync_stream)
        if prebuffered:
            asgi_req._content = b"prebuffered"
        with pytest.raises(
            RuntimeError,
            match=(
                r"^Attempted to send a sync request with an ASGITransport"
                r" instance\.$"
            ),
        ):
            await asgi_transport.handle_async_request(asgi_req)
        assert sync_stream.iterated is False
        assert sync_stream.closed is False

    assert wsgi_calls == []
    assert asgi_calls == []

    # Dual-protocol ByteStream works cleanly on BOTH transports
    async with httpx.AsyncClient(
        transport=asgi_transport, trust_env=False
    ) as async_client:
        asgi_ok = await async_client.post("http://asgi.test/ok", content=b"dual-ok")
    assert asgi_ok.status_code == 200
    assert asgi_ok.content == b"dual-ok"
    assert asgi_calls == [b"dual-ok"]

    with httpx.Client(transport=wsgi_transport, trust_env=False) as sync_client:
        wsgi_ok = sync_client.post("http://wsgi.test/ok", content=b"dual-ok")
    assert wsgi_ok.status_code == 200
    assert wsgi_ok.content == b"dual-ok"
    assert wsgi_calls == [b"dual-ok"]


def test_pr35f_wsgi_accepts_bytestream_and_custom_sync_stream() -> None:
    calls: list[bytes] = []
    transport = httpx.WSGITransport(app=_make_echo_wsgi_app(calls))

    with httpx.Client(transport=transport, trust_env=False) as client:
        # 1. Default GET (empty ByteStream, inherits AsyncByteStream & SyncByteStream)
        resp_get = client.get("http://wsgi.test/get")
        assert resp_get.status_code == 200
        assert resp_get.content == b""

        # 2. Explicit ByteStream
        bs_req = httpx.Request(
            "POST",
            "http://wsgi.test/bytestream",
            stream=httpx.ByteStream(b"explicit-bytes"),
        )
        resp_bs = client.send(bs_req)
        assert resp_bs.status_code == 200
        assert resp_bs.content == b"explicit-bytes"

        # 3. Custom SyncByteStream
        sync_stream = _TrackedSyncStream((b"part-1-", b"part-2"))
        sync_req = httpx.Request(
            "POST", "http://wsgi.test/sync-stream", stream=sync_stream
        )
        resp_sync = client.send(sync_req)
        assert resp_sync.status_code == 200
        assert resp_sync.content == b"part-1-part-2"
        assert sync_stream.iterated is True
        assert sync_stream.closed is True

        # 4. Sync generator body (IteratorByteStream)
        def _sgen() -> typing.Iterator[bytes]:
            yield b"gen-"
            yield b"body"

        resp_gen = client.post("http://wsgi.test/gen", content=_sgen())
        assert resp_gen.status_code == 200
        assert resp_gen.content == b"gen-body"

    assert calls == [b"", b"explicit-bytes", b"part-1-part-2", b"gen-body"]


def test_pr35f_python_optimized_mode_enforces_wsgi_stream_polarity() -> None:
    """Zero bare asserts in wsgi.py and stream polarity guard holds under python -O."""
    wsgi_path = pathlib.Path(wsgi_mod.__file__).resolve()
    tree = ast.parse(wsgi_path.read_text(encoding="utf-8"), filename=str(wsgi_path))
    assert_lines = [
        node.lineno for node in ast.walk(tree) if isinstance(node, ast.Assert)
    ]
    assert assert_lines == [], f"Bare assert found in wsgi.py: {assert_lines}"

    script = """
import httpx

class TrackedAsync(httpx.AsyncByteStream):
    def __init__(self):
        self.iterated = False
        self.closed = False

    async def __aiter__(self):
        self.iterated = True
        yield b"async"

    async def aclose(self):
        self.closed = True

class TrackedSync(httpx.SyncByteStream):
    def __init__(self):
        self.iterated = False
        self.closed = False

    def __iter__(self):
        self.iterated = True
        yield b"sync-ok"

    def close(self):
        self.closed = True

if __debug__:
    raise SystemExit("Expected python -O (__debug__ must be False)")

calls = []

def echo_app(environ, start_response):
    body = environ["wsgi.input"].read()
    calls.append(body)
    start_response("200 OK", [("Content-Type", "application/octet-stream")])
    return [body]

for raise_exc in (True, False):
    transport = httpx.WSGITransport(app=echo_app, raise_app_exceptions=raise_exc)
    for prebuffered in (False, True):
        stream = TrackedAsync()
        req = httpx.Request("POST", "http://wsgi.test/", stream=stream)
        if prebuffered:
            req._content = b"prebuffered"
        try:
            transport.handle_request(req)
        except RuntimeError as exc:
            if (
                str(exc)
                != "Attempted to send an async request with a WSGITransport instance."
            ):
                raise SystemExit(f"Unexpected message: {exc!r}")
        else:
            raise SystemExit(
                f"Expected RuntimeError (raise_exc={raise_exc}, "
                f"prebuffered={prebuffered})"
            )
        if stream.iterated or stream.closed:
            raise SystemExit("AsyncByteStream was consumed or closed")

if calls:
    raise SystemExit(f"WSGI app should not have been called, got {calls!r}")

transport_ok = httpx.WSGITransport(app=echo_app)
r_bytes = transport_ok.handle_request(
    httpx.Request("POST", "http://wsgi.test/bytes", stream=httpx.ByteStream(b"ok"))
)
r_bytes.read()
if r_bytes.status_code != 200 or r_bytes.content != b"ok":
    raise SystemExit(f"Unexpected ByteStream response: {r_bytes.status_code}")

sync_stream = TrackedSync()
r_sync = transport_ok.handle_request(
    httpx.Request("POST", "http://wsgi.test/sync", stream=sync_stream)
)
r_sync.read()
if (
    r_sync.status_code != 200
    or r_sync.content != b"sync-ok"
    or not sync_stream.iterated
    or not sync_stream.closed
):
    raise SystemExit("Unexpected custom SyncByteStream response")

print("PYTHON_O_WSGI_POLARITY_OK")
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
    assert proc.stdout.strip() == "PYTHON_O_WSGI_POLARITY_OK"
