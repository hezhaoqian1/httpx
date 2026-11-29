from __future__ import annotations

import os
import subprocess
import sys
import typing

import pytest

import httpx

_ASGIMessage = typing.MutableMapping[str, typing.Any]
_ASGIReceive = typing.Callable[[], typing.Awaitable[_ASGIMessage]]
_ASGISend = typing.Callable[[_ASGIMessage], typing.Awaitable[None]]


class _TrackedAsyncStream(httpx.AsyncByteStream):
    def __init__(self, chunks: tuple[bytes, ...] = (b"body",)) -> None:
        self._chunks = chunks
        self.closed = False

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk

    async def aclose(self) -> None:
        self.closed = True


class _DummySyncStream(httpx.SyncByteStream):
    def __iter__(self) -> typing.Iterator[bytes]:
        yield b"sync"  # pragma: no cover


@pytest.mark.anyio
async def test_pr26f_duplicate_response_start() -> None:
    async def _dup_start_app(
        scope: _ASGIMessage, receive: _ASGIReceive, send: _ASGISend
    ) -> None:
        await receive()
        await receive()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.start", "status": 201, "headers": []})

    stream_raise = _TrackedAsyncStream()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_dup_start_app, raise_app_exceptions=True),
        trust_env=False,
    ) as client:
        with pytest.raises(RuntimeError, match="duplicate 'http.response.start'"):
            await client.send(
                httpx.Request("POST", "http://asgi.test/dup", stream=stream_raise)
            )
    assert stream_raise.closed is True

    stream_no_raise = _TrackedAsyncStream()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_dup_start_app, raise_app_exceptions=False),
        trust_env=False,
    ) as client:
        resp = await client.send(
            httpx.Request("POST", "http://asgi.test/dup", stream=stream_no_raise)
        )
    assert resp.status_code == 200
    assert stream_no_raise.closed is True


@pytest.mark.anyio
async def test_pr26f_body_before_response_start() -> None:
    async def _body_first_app(
        scope: _ASGIMessage, receive: _ASGIReceive, send: _ASGISend
    ) -> None:
        await send({"type": "http.response.body", "body": b"premature"})

    stream_raise = _TrackedAsyncStream()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_body_first_app, raise_app_exceptions=True),
        trust_env=False,
    ) as client:
        with pytest.raises(
            RuntimeError, match="'http.response.body' before 'http.response.start'"
        ):
            await client.send(
                httpx.Request("POST", "http://asgi.test/early", stream=stream_raise)
            )
    assert stream_raise.closed is True

    stream_no_raise = _TrackedAsyncStream()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_body_first_app, raise_app_exceptions=False),
        trust_env=False,
    ) as client:
        resp = await client.send(
            httpx.Request("POST", "http://asgi.test/early", stream=stream_no_raise)
        )
    assert resp.status_code == 500
    assert resp.content == b""
    assert stream_no_raise.closed is True


@pytest.mark.anyio
async def test_pr26f_body_after_response_complete() -> None:
    async def _extra_body_app(
        scope: _ASGIMessage, receive: _ASGIReceive, send: _ASGISend
    ) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok", "more_body": False})
        await send({"type": "http.response.body", "body": b"trailing"})

    stream_raise = _TrackedAsyncStream()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_extra_body_app, raise_app_exceptions=True),
        trust_env=False,
    ) as client:
        with pytest.raises(
            RuntimeError, match="'http.response.body' after response was completed"
        ):
            await client.send(
                httpx.Request("POST", "http://asgi.test/extra", stream=stream_raise)
            )
    assert stream_raise.closed is True

    stream_no_raise = _TrackedAsyncStream()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_extra_body_app, raise_app_exceptions=False),
        trust_env=False,
    ) as client:
        resp = await client.send(
            httpx.Request("POST", "http://asgi.test/extra", stream=stream_no_raise)
        )
    assert resp.status_code == 200
    assert resp.content == b"ok"
    assert stream_no_raise.closed is True


@pytest.mark.anyio
async def test_pr26f_return_without_start_and_without_complete() -> None:
    async def _no_start_app(
        scope: _ASGIMessage, receive: _ASGIReceive, send: _ASGISend
    ) -> None:
        return

    async def _incomplete_body_app(
        scope: _ASGIMessage, receive: _ASGIReceive, send: _ASGISend
    ) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"part", "more_body": True})

    # 1. App returns without sending http.response.start
    s1 = _TrackedAsyncStream()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_no_start_app, raise_app_exceptions=True),
        trust_env=False,
    ) as client:
        with pytest.raises(RuntimeError, match="without starting a response"):
            await client.send(
                httpx.Request("POST", "http://asgi.test/nostart", stream=s1)
            )
    assert s1.closed is True

    s2 = _TrackedAsyncStream()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_no_start_app, raise_app_exceptions=False),
        trust_env=False,
    ) as client:
        resp = await client.send(
            httpx.Request("POST", "http://asgi.test/nostart", stream=s2)
        )
    assert resp.status_code == 500
    assert resp.content == b""
    assert s2.closed is True

    # 2. App returns after http.response.start without more_body=False
    s3 = _TrackedAsyncStream()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(
            app=_incomplete_body_app, raise_app_exceptions=True
        ),
        trust_env=False,
    ) as client:
        with pytest.raises(RuntimeError, match="without completing the response"):
            await client.send(
                httpx.Request("POST", "http://asgi.test/incomplete", stream=s3)
            )
    assert s3.closed is True

    s4 = _TrackedAsyncStream()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(
            app=_incomplete_body_app, raise_app_exceptions=False
        ),
        trust_env=False,
    ) as client:
        resp_inc = await client.send(
            httpx.Request("POST", "http://asgi.test/incomplete", stream=s4)
        )
    assert resp_inc.status_code == 200
    assert resp_inc.content == b"part"
    assert s4.closed is True


@pytest.mark.anyio
async def test_pr26f_invalid_status_headers_none_extensions_and_sync_stream() -> None:
    async def _bad_status_app(
        scope: _ASGIMessage, receive: _ASGIReceive, send: _ASGISend
    ) -> None:
        await send({"type": "http.response.start", "status": None, "headers": []})

    async def _bool_status_app(
        scope: _ASGIMessage, receive: _ASGIReceive, send: _ASGISend
    ) -> None:
        await send({"type": "http.response.start", "status": True, "headers": []})

    for bad_app in (_bad_status_app, _bool_status_app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=bad_app, raise_app_exceptions=True),
            trust_env=False,
        ) as client:
            with pytest.raises(RuntimeError, match="'status' must be an int"):
                await client.get("http://asgi.test/bad-status")

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=bad_app, raise_app_exceptions=False),
            trust_env=False,
        ) as client:
            resp = await client.get("http://asgi.test/bad-status")
        assert resp.status_code == 500

    # headers=None and unknown ASGI extension message are handled cleanly
    async def _headers_none_and_ext_app(
        scope: _ASGIMessage, receive: _ASGIReceive, send: _ASGISend
    ) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": None})
        await send({"type": "http.response.body", "body": b"ok", "more_body": False})
        await send({"type": "http.response.trailers", "headers": []})

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_headers_none_and_ext_app),
        trust_env=False,
    ) as client:
        resp_ok = await client.get("http://asgi.test/ext")
    assert resp_ok.status_code == 200
    assert resp_ok.content == b"ok"

    # Passing a SyncByteStream directly to ASGITransport raises RuntimeError
    transport = httpx.ASGITransport(app=_headers_none_and_ext_app)
    sync_req = httpx.Request("POST", "http://asgi.test/sync", stream=_DummySyncStream())
    with pytest.raises(RuntimeError, match="sync request with an ASGITransport"):
        await transport.handle_async_request(sync_req)


def test_pr26f_python_optimized_mode_enforces_asgi_protocol() -> None:
    """Under `python -O` (where all bare asserts vanish), protocol checks MUST hold."""
    script = """
import anyio
import httpx

class SyncOnly(httpx.SyncByteStream):
    def __iter__(self):
        yield b"x"

async def dup_start(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.start", "status": 201, "headers": []})

async def body_before_start(scope, receive, send):
    await send({"type": "http.response.body", "body": b"early"})

async def body_after_complete(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok", "more_body": False})
    await send({"type": "http.response.body", "body": b"extra"})

async def no_start(scope, receive, send):
    return

async def incomplete(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"p", "more_body": True})

async def check():
    if __debug__:
        raise SystemExit("Expected python -O (__debug__ must be False)")
    apps = (
        dup_start,
        body_before_start,
        body_after_complete,
        no_start,
        incomplete,
    )
    for app in apps:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=True),
            trust_env=False,
        ) as client:
            try:
                await client.get("http://asgi.test/")
            except RuntimeError:
                pass
            else:
                raise SystemExit(f"Expected RuntimeError for {app.__name__}")

    for app, expected_status, expected_body in (
        (dup_start, 200, b""),
        (body_before_start, 500, b""),
        (body_after_complete, 200, b"ok"),
        (no_start, 500, b""),
        (incomplete, 200, b"p"),
    ):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            trust_env=False,
        ) as client:
            resp = await client.get("http://asgi.test/")
            if resp.status_code != expected_status or resp.content != expected_body:
                raise SystemExit(
                    f"Unexpected for {app.__name__}: "
                    f"{resp.status_code!r}, {resp.content!r}"
                )

    t = httpx.ASGITransport(app=no_start)
    sync_req = httpx.Request("POST", "http://asgi.test/", stream=SyncOnly())
    try:
        await t.handle_async_request(sync_req)
    except RuntimeError:
        pass
    else:
        raise SystemExit("Expected RuntimeError for SyncByteStream")

for backend in ("asyncio", "trio"):
    anyio.run(check, backend=backend)
print("PYTHON_O_OK")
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
    assert proc.stdout.strip() == "PYTHON_O_OK"
