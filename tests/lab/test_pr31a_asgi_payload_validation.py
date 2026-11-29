from __future__ import annotations

import ast
import os
import pathlib
import subprocess
import sys
import typing

import pytest

import httpx
import httpx._transports.asgi as asgi_mod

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


class _BytesSubclass(bytes):
    pass


class _NoAcloseAsyncIter:
    def __init__(self, chunk: bytes) -> None:
        self._chunk: bytes | None = chunk

    def __aiter__(self) -> _NoAcloseAsyncIter:
        return self

    async def __anext__(self) -> bytes:
        if self._chunk is None:
            raise StopAsyncIteration
        chunk = self._chunk
        self._chunk = None
        return chunk


# ---------------------------------------------------------------------------
# 1. Malformed `headers` validation inside send() (raise True & False)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr31a_asgi_malformed_headers_validation_and_stream_cleanup() -> None:
    malformed_cases: tuple[
        tuple[typing.Callable[[], typing.Any], type[Exception]], ...
    ] = (
        (lambda: [(b"x",)], ValueError),
        (lambda: 123, TypeError),
        (lambda: "ab", TypeError),
        (lambda: "", TypeError),
        (lambda: b"ab", TypeError),
        (lambda: b"", TypeError),
        (lambda: bytearray(b"ab"), TypeError),
        (lambda: memoryview(b"ab"), TypeError),
        (lambda: [(b"k", 123)], TypeError),
        (lambda: (item for item in [(b"x",)]), ValueError),
    )

    for make_headers, expected_exc in malformed_cases:

        async def _bad_headers_app(
            scope: _ASGIMessage,
            receive: _ASGIReceive,
            send: _ASGISend,
            *,
            factory: typing.Callable[[], typing.Any] = make_headers,
        ) -> None:
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": factory(),
                }
            )
            await send(
                {"type": "http.response.body", "body": b"never"}
            )  # pragma: no cover

        stream_raise = _TrackedAsyncStream()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(
                app=_bad_headers_app, raise_app_exceptions=True
            ),
            trust_env=False,
        ) as client:
            with pytest.raises(expected_exc):
                await client.send(
                    httpx.Request(
                        "POST", "http://asgi.test/bad-hdrs", stream=stream_raise
                    )
                )
        assert stream_raise.closed is True

        stream_suppress = _TrackedAsyncStream()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(
                app=_bad_headers_app, raise_app_exceptions=False
            ),
            trust_env=False,
        ) as client:
            resp = await client.send(
                httpx.Request(
                    "POST", "http://asgi.test/bad-hdrs", stream=stream_suppress
                )
            )
        assert resp.status_code == 500
        assert resp.content == b""
        assert stream_suppress.closed is True

    # Failed header validation must NOT set response_started=True or status_code
    async def _recover_after_bad_headers_app(
        scope: _ASGIMessage, receive: _ASGIReceive, send: _ASGISend
    ) -> None:
        first = await receive()
        await receive()
        try:
            await send({"type": "http.response.start", "status": 201, "headers": "ab"})
        except TypeError:
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [(b"x-recovered", b"yes")],
                }
            )
            await send({"type": "http.response.body", "body": b"ok:" + first["body"]})

    stream_rec = _TrackedAsyncStream((b"req",))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(
            app=_recover_after_bad_headers_app, raise_app_exceptions=True
        ),
        trust_env=False,
    ) as client:
        resp_rec = await client.send(
            httpx.Request("POST", "http://asgi.test/recover", stream=stream_rec)
        )
        resp_iter = await client.post(
            "http://asgi.test/recover", content=_NoAcloseAsyncIter(b"iter")
        )
    assert resp_rec.status_code == 200
    assert resp_rec.headers["x-recovered"] == "yes"
    assert resp_rec.content == b"ok:req"
    assert resp_iter.status_code == 200
    assert resp_iter.content == b"ok:iter"


# ---------------------------------------------------------------------------
# 2. Non-bytes `body` validation on GET, HEAD, first chunk, and second chunk
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr31a_asgi_non_bytes_body_validation_get_head_and_partial() -> None:
    bad_bodies: tuple[typing.Any, ...] = ("not-bytes", 123, None)

    for bad_body in bad_bodies:

        async def _first_bad_body_app(
            scope: _ASGIMessage,
            receive: _ASGIReceive,
            send: _ASGISend,
            *,
            payload: typing.Any = bad_body,
        ) -> None:
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": payload})

        for method in ("GET", "HEAD"):
            stream_raise = _TrackedAsyncStream()
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(
                    app=_first_bad_body_app, raise_app_exceptions=True
                ),
                trust_env=False,
            ) as client:
                with pytest.raises(TypeError, match="'body' must be bytes"):
                    await client.send(
                        httpx.Request(
                            method, "http://asgi.test/bad-body", stream=stream_raise
                        )
                    )
            assert stream_raise.closed is True

            stream_suppress = _TrackedAsyncStream()
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(
                    app=_first_bad_body_app, raise_app_exceptions=False
                ),
                trust_env=False,
            ) as client:
                resp = await client.send(
                    httpx.Request(
                        method, "http://asgi.test/bad-body", stream=stream_suppress
                    )
                )
            assert resp.status_code == 200
            assert resp.content == b""
            assert stream_suppress.closed is True

        # Chunk 1 valid (b"ok"), chunk 2 invalid -> raises or preserves chunk 1
        async def _second_bad_body_app(
            scope: _ASGIMessage,
            receive: _ASGIReceive,
            send: _ASGISend,
            *,
            payload: typing.Any = bad_body,
        ) -> None:
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok", "more_body": True})
            await send(
                {"type": "http.response.body", "body": payload, "more_body": False}
            )

        stream_p_raise = _TrackedAsyncStream()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(
                app=_second_bad_body_app, raise_app_exceptions=True
            ),
            trust_env=False,
        ) as client:
            with pytest.raises(TypeError, match="'body' must be bytes"):
                await client.send(
                    httpx.Request(
                        "POST", "http://asgi.test/partial", stream=stream_p_raise
                    )
                )
        assert stream_p_raise.closed is True

        stream_p_suppress = _TrackedAsyncStream()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(
                app=_second_bad_body_app, raise_app_exceptions=False
            ),
            trust_env=False,
        ) as client:
            resp_partial = await client.send(
                httpx.Request(
                    "POST", "http://asgi.test/partial", stream=stream_p_suppress
                )
            )
        assert resp_partial.status_code == 200
        assert resp_partial.content == b"ok"
        assert stream_p_suppress.closed is True


# ---------------------------------------------------------------------------
# 3. bytearray / memoryview snapshot safety & bytes subclass support
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr31a_asgi_bytearray_memoryview_and_bytes_subclass_snapshot() -> None:
    async def _mutable_and_subclass_app(
        scope: _ASGIMessage, receive: _ASGIReceive, send: _ASGISend
    ) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        buf1 = bytearray(b"part1-")
        await send({"type": "http.response.body", "body": buf1, "more_body": True})
        buf1[:] = b"XXXXXX"

        buf2 = bytearray(b"part2-")
        await send(
            {"type": "http.response.body", "body": memoryview(buf2), "more_body": True}
        )
        buf2[:] = b"YYYYYY"

        await send(
            {
                "type": "http.response.body",
                "body": _BytesSubclass(b"part3"),
                "more_body": False,
            }
        )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_mutable_and_subclass_app),
        trust_env=False,
    ) as client:
        resp_get = await client.get("http://asgi.test/snapshot")
        resp_head = await client.head("http://asgi.test/snapshot")

    assert resp_get.status_code == 200
    assert resp_get.content == b"part1-part2-part3"
    assert resp_head.status_code == 200
    assert resp_head.content == b""


# ---------------------------------------------------------------------------
# 4. Zero bare asserts & real `python -O` subprocess verification (asyncio+trio)
# ---------------------------------------------------------------------------


def test_pr31a_python_optimized_mode_enforces_asgi_payload_validation() -> None:
    asgi_path = pathlib.Path(asgi_mod.__file__).resolve()
    tree = ast.parse(asgi_path.read_text(encoding="utf-8"), filename=str(asgi_path))
    assert_lines = [
        node.lineno for node in ast.walk(tree) if isinstance(node, ast.Assert)
    ]
    assert assert_lines == [], f"Bare assert found in asgi.py: {assert_lines}"

    script = """
import anyio
import httpx

async def bad_headers_tuple(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": [(b"x",)]})

async def bad_headers_str(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": "ab"})

async def bad_headers_int(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": 123})

async def bad_body_str(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": "not-bytes"})

async def bad_body_second(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok", "more_body": True})
    await send({"type": "http.response.body", "body": None, "more_body": False})

async def snap_bytearray(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": []})
    ba = bytearray(b"safe")
    await send({"type": "http.response.body", "body": ba, "more_body": False})
    ba[:] = b"XXXX"

async def check():
    if __debug__:
        raise SystemExit("Expected python -O (__debug__ must be False)")

    for app, exc_type, expected_status, expected_body in (
        (bad_headers_tuple, ValueError, 500, b""),
        (bad_headers_str, TypeError, 500, b""),
        (bad_headers_int, TypeError, 500, b""),
        (bad_body_str, TypeError, 200, b""),
        (bad_body_second, TypeError, 200, b"ok"),
    ):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=True),
            trust_env=False,
        ) as client:
            try:
                await client.get("http://asgi.test/")
            except exc_type:
                pass
            else:
                raise SystemExit(f"Expected {exc_type.__name__} for {app.__name__}")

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

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=bad_body_str, raise_app_exceptions=True),
        trust_env=False,
    ) as client:
        try:
            await client.head("http://asgi.test/")
        except TypeError:
            pass
        else:
            raise SystemExit("Expected TypeError for HEAD non-bytes body")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=snap_bytearray),
        trust_env=False,
    ) as client:
        resp_snap = await client.get("http://asgi.test/")
        if resp_snap.content != b"safe":
            raise SystemExit(f"bytearray mutated: {resp_snap.content!r}")

for backend in ("asyncio", "trio"):
    anyio.run(check, backend=backend)
print("PYTHON_O_ASGI_PAYLOAD_OK")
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
    assert proc.stdout.strip() == "PYTHON_O_ASGI_PAYLOAD_OK"
