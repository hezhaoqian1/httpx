from __future__ import annotations

import typing

import anyio
import pytest

import httpx
from httpx._types import AsyncByteStream, SyncByteStream


class _TrackedAsyncStream(AsyncByteStream):
    def __init__(self) -> None:
        self.closed = 0

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        yield b"chunk"  # pragma: no cover

    async def aclose(self) -> None:
        await anyio.lowlevel.checkpoint()
        self.closed += 1


class _TrackedSyncStream(SyncByteStream):
    def __init__(self) -> None:
        self.closed = 0

    def __iter__(self) -> typing.Iterator[bytes]:
        yield b"chunk"  # pragma: no cover

    def close(self) -> None:
        self.closed += 1


# ---------------------------------------------------------------------------
# Finding #1 (P1): ASGITransport rejects malformed messages, Mapping headers,
# and CRLF/NUL/non-token response headers while closing request streams.
# ---------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("bad_message", "expected_match"),
    [
        ("not-a-mapping", "non-mapping message"),
        ({}, "missing or non-str 'type'"),
        ({"type": 123}, "missing or non-str 'type'"),
        ({"type": "http.response.start"}, "missing 'status'"),
    ],
)
async def test_pr51a_asgi_malformed_messages_raise_runtime_error(
    bad_message: typing.Any,
    expected_match: str,
) -> None:
    async def bad_app(
        scope: typing.MutableMapping[str, typing.Any],
        receive: typing.Callable[
            [], typing.Awaitable[typing.MutableMapping[str, typing.Any]]
        ],
        send: typing.Callable[
            [typing.MutableMapping[str, typing.Any]], typing.Awaitable[None]
        ],
    ) -> None:
        await send(bad_message)

    stream = _TrackedAsyncStream()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=bad_app, raise_app_exceptions=True)
    ) as client:
        with pytest.raises(RuntimeError, match=expected_match):
            await client.send(
                httpx.Request("POST", "http://testserver/", stream=stream)
            )
    assert stream.closed == 1

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=bad_app, raise_app_exceptions=False)
    ) as client:
        resp = await client.get("http://testserver/")
        assert resp.status_code == 500


@pytest.mark.anyio
@pytest.mark.parametrize(
    "bad_headers",
    [
        {"X-A": "1"},
        ["ab"],
        [b"ab"],
        [bytearray(b"ab")],
        [memoryview(b"ab")],
        [{"a": "1", "b": "2"}],
    ],
)
async def test_pr51a_asgi_rejects_mapping_and_non_pair_header_items(
    bad_headers: typing.Any,
) -> None:
    async def bad_items_app(
        scope: typing.MutableMapping[str, typing.Any],
        receive: typing.Callable[
            [], typing.Awaitable[typing.MutableMapping[str, typing.Any]]
        ],
        send: typing.Callable[
            [typing.MutableMapping[str, typing.Any]], typing.Awaitable[None]
        ],
    ) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": bad_headers,
            }
        )

    stream = _TrackedAsyncStream()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=bad_items_app, raise_app_exceptions=True)
    ) as client:
        with pytest.raises(TypeError, match="iterable of \\(name, value\\) pairs"):
            await client.send(
                httpx.Request("POST", "http://testserver/", stream=stream)
            )
    assert stream.closed == 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    "bad_headers",
    [
        [(b"x-a\r\nx-b", b"v")],
        [(b"x-a", b"v\r\nx-b: 1")],
        [(b"x-a", b"v\nnext")],
        [(b"x-a", b"v\x00nul")],
        [(b"bad key", b"v")],
        [(b"x-foo:bar", b"v")],
        [(b"", b"v")],
        [(b"x-a\x00", b"v")],
        [(b"x-del\x7f", b"v")],
    ],
)
async def test_pr51a_asgi_rejects_invalid_and_crlf_response_headers(
    bad_headers: list[tuple[bytes, bytes]],
) -> None:
    async def bad_hdr_app(
        scope: typing.MutableMapping[str, typing.Any],
        receive: typing.Callable[
            [], typing.Awaitable[typing.MutableMapping[str, typing.Any]]
        ],
        send: typing.Callable[
            [typing.MutableMapping[str, typing.Any]], typing.Awaitable[None]
        ],
    ) -> None:
        await send(
            {"type": "http.response.start", "status": 200, "headers": bad_headers}
        )

    stream = _TrackedAsyncStream()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=bad_hdr_app, raise_app_exceptions=True)
    ) as client:
        with pytest.raises(RuntimeError, match="invalid header name or value"):
            await client.send(
                httpx.Request("POST", "http://testserver/", stream=stream)
            )
    assert stream.closed == 1

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=bad_hdr_app, raise_app_exceptions=False)
    ) as client:
        resp = await client.get("http://testserver/")
        assert resp.status_code == 500


@pytest.mark.anyio
async def test_pr51a_asgi_invalid_header_is_atomic_and_preserves_valid_headers() -> (
    None
):
    async def recover_app(
        scope: typing.MutableMapping[str, typing.Any],
        receive: typing.Callable[
            [], typing.Awaitable[typing.MutableMapping[str, typing.Any]]
        ],
        send: typing.Callable[
            [typing.MutableMapping[str, typing.Any]], typing.Awaitable[None]
        ],
    ) -> None:
        with pytest.raises(RuntimeError, match="invalid header name or value"):
            await send(
                {
                    "type": "http.response.start",
                    "status": 201,
                    "headers": [(b"bad key", b"v")],
                }
            )
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", "text/plain"), (b"x-custom_1", b"ok")],
            }
        )
        await send({"type": "http.response.body", "body": b"hello"})

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=recover_app)
    ) as client:
        resp = await client.get("http://testserver/")
        assert resp.status_code == 200
        assert resp.headers["content-type"] == "text/plain"
        assert resp.headers["x-custom_1"] == "ok"
        assert resp.text == "hello"


# ---------------------------------------------------------------------------
# Finding #2 (P1): WSGITransport rejects non-str header pairs and non-token
# header names with RuntimeError (never AttributeError), closing streams.
# ---------------------------------------------------------------------------


class _ClosableWSGIResult:
    def __init__(self) -> None:
        self.closed = 0

    def __iter__(self) -> typing.Iterator[bytes]:
        yield b"unused"  # pragma: no cover

    def close(self) -> None:
        self.closed += 1


@pytest.mark.parametrize(
    "bad_headers",
    [
        [(b"Content-Type", b"text/plain")],
        [("Content-Type", b"text/plain")],
        [("Content-Length", 10)],
        [(123, "val")],
        [("Bad Key", "val")],
        [("X-Foo: bar", "baz")],
        [("X-Del\x7f", "val")],
        [("X-NonAscii\xe9", "val")],
    ],
)
def test_pr51a_wsgi_rejects_non_str_and_non_token_response_headers(
    bad_headers: typing.Any,
) -> None:
    created: list[_ClosableWSGIResult] = []

    def bad_wsgi_app(
        environ: dict[str, typing.Any],
        start_response: typing.Callable[..., typing.Any],
    ) -> _ClosableWSGIResult:
        start_response("200 OK", bad_headers)
        res = _ClosableWSGIResult()
        created.append(res)
        return res

    stream = _TrackedSyncStream()
    with httpx.Client(
        transport=httpx.WSGITransport(app=bad_wsgi_app, raise_app_exceptions=True)
    ) as client:
        with pytest.raises(RuntimeError, match="header name or value"):
            client.send(httpx.Request("POST", "http://testserver/", stream=stream))
    assert stream.closed == 1
    assert len(created) == 1
    assert created[0].closed == 1

    with httpx.Client(
        transport=httpx.WSGITransport(app=bad_wsgi_app, raise_app_exceptions=False)
    ) as client:
        resp = client.get("http://testserver/")
        assert resp.status_code == 500
    assert len(created) == 2
    assert created[1].closed == 1
