from __future__ import annotations

import typing

import anyio
import httpcore
import pytest

import httpx
from httpx._content import (
    AsyncIteratorByteStream,
    ByteStream,
    IteratorByteStream,
    UnattachedStream,
)
from httpx._transports.default import (
    _aclose_request_stream_on_error,
    _close_request_stream_on_error,
)

_ASGIMessage = typing.MutableMapping[str, typing.Any]
_ASGIReceive = typing.Callable[[], typing.Awaitable[_ASGIMessage]]
_ASGISend = typing.Callable[[_ASGIMessage], typing.Awaitable[None]]


class _TrackedByteStream(ByteStream):
    def __init__(self, stream: bytes = b"payload") -> None:
        super().__init__(stream)
        self.sync_closes = 0
        self.async_closes = 0

    def close(self) -> None:
        self.sync_closes += 1

    async def aclose(self) -> None:
        await anyio.lowlevel.checkpoint()
        self.async_closes += 1


@pytest.mark.anyio
async def test_pr35i_close_helpers_handle_bytestream_subclass_and_base_types(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. ByteStream subclass MUST be closed in both sync and async helpers.
    sync_sub = _TrackedByteStream(b"sync-sub")
    _close_request_stream_on_error(sync_sub)
    assert sync_sub.sync_closes == 1

    async_sub = _TrackedByteStream(b"async-sub")
    await _aclose_request_stream_on_error(async_sub)
    assert async_sub.async_closes == 1

    # Shielded aclose() must still complete under an already-cancelled CancelScope.
    shielded_sub = _TrackedByteStream(b"shielded")
    with anyio.CancelScope() as scope:
        scope.cancel()
        await _aclose_request_stream_on_error(shielded_sub)
    assert shielded_sub.async_closes == 1

    # 2. Exact base ByteStream and UnattachedStream remain skipped (no-ops).
    base_calls: list[str] = []

    def _fail_sync_close(self: ByteStream) -> None:
        base_calls.append("sync")  # pragma: no cover

    async def _fail_async_close(self: ByteStream) -> None:
        base_calls.append("async")  # pragma: no cover

    monkeypatch.setattr(ByteStream, "close", _fail_sync_close)
    monkeypatch.setattr(ByteStream, "aclose", _fail_async_close)

    _close_request_stream_on_error(ByteStream(b"base"))
    _close_request_stream_on_error(UnattachedStream())
    await _aclose_request_stream_on_error(ByteStream(b"base"))
    await _aclose_request_stream_on_error(UnattachedStream())
    assert base_calls == []

    # 3. IteratorByteStream / AsyncIteratorByteStream unstarted vs suspended parity.
    sync_gen_closed = 0

    def _sync_gen() -> typing.Iterator[bytes]:
        nonlocal sync_gen_closed
        try:
            yield b"a"
        finally:
            sync_gen_closed += 1

    unstarted_sync = IteratorByteStream(_sync_gen())
    _close_request_stream_on_error(unstarted_sync)
    assert sync_gen_closed == 0

    suspended_gen = _sync_gen()
    assert next(suspended_gen) == b"a"
    suspended_sync = IteratorByteStream(suspended_gen)
    _close_request_stream_on_error(suspended_sync)
    assert sync_gen_closed == 1

    async_gen_closed = 0

    async def _async_gen() -> typing.AsyncIterator[bytes]:
        nonlocal async_gen_closed
        try:
            yield b"a"
        finally:
            async_gen_closed += 1

    unstarted_async = AsyncIteratorByteStream(_async_gen())
    await _aclose_request_stream_on_error(unstarted_async)
    assert async_gen_closed == 0

    suspended_agen = _async_gen()
    assert await suspended_agen.__anext__() == b"a"
    suspended_async = AsyncIteratorByteStream(suspended_agen)
    await _aclose_request_stream_on_error(suspended_async)
    assert async_gen_closed == 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    "core_exc, httpx_exc",
    [
        (httpcore.ConnectError("connect-failed"), httpx.ConnectError),
        (httpcore.WriteError("write-failed"), httpx.WriteError),
    ],
)
async def test_pr35i_default_transports_close_bytestream_subclass_on_error(
    monkeypatch: pytest.MonkeyPatch,
    core_exc: Exception,
    httpx_exc: type[httpx.HTTPError],
) -> None:
    # Sync HTTPTransport
    def _fail_sync(_req: httpcore.Request) -> httpcore.Response:
        raise core_exc

    sync_stream = _TrackedByteStream(b"sync-body")
    sync_req = httpx.Request("POST", "https://example.test/upload", content=sync_stream)
    with httpx.HTTPTransport() as transport:
        monkeypatch.setattr(transport._pool, "handle_request", _fail_sync)
        with pytest.raises(httpx_exc):
            transport.handle_request(sync_req)
    assert sync_stream.sync_closes == 1

    # Async AsyncHTTPTransport
    async def _fail_async(_req: httpcore.Request) -> httpcore.Response:
        raise core_exc

    async_stream = _TrackedByteStream(b"async-body")
    async_req = httpx.Request(
        "POST", "https://example.test/upload", content=async_stream
    )
    async with httpx.AsyncHTTPTransport() as atransport:
        monkeypatch.setattr(atransport._pool, "handle_async_request", _fail_async)
        with pytest.raises(httpx_exc):
            await atransport.handle_async_request(async_req)
    assert async_stream.async_closes == 1


@pytest.mark.anyio
async def test_pr35i_asgi_transport_closes_bytestream_subclass_on_app_exception() -> (
    None
):
    async def _failing_app(
        scope: _ASGIMessage, receive: _ASGIReceive, send: _ASGISend
    ) -> None:
        await receive()
        raise RuntimeError("asgi-boom")

    stream = _TrackedByteStream(b"asgi-body")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_failing_app, raise_app_exceptions=True),
        trust_env=False,
    ) as client:
        with pytest.raises(RuntimeError, match="asgi-boom"):
            await client.post("https://asgi.test/fail", content=stream)
    assert stream.async_closes == 1

    # Also verify raise_app_exceptions=False (500 fallback) closes the subclass stream.
    stream_500 = _TrackedByteStream(b"asgi-body-500")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_failing_app, raise_app_exceptions=False),
        trust_env=False,
    ) as client:
        resp = await client.post("https://asgi.test/fail-500", content=stream_500)
    assert resp.status_code == 500
    assert stream_500.async_closes == 1
