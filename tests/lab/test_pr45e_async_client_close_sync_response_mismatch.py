from __future__ import annotations

import typing

import pytest

import httpx


class _TrackedAsyncReqStream(httpx.AsyncByteStream):
    def __init__(self) -> None:
        self.closed = 0

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        yield b"req"  # pragma: no cover

    async def aclose(self) -> None:
        self.closed += 1


class _TrackedSyncRespStream(httpx.SyncByteStream):
    def __init__(self, *, fail_close: bool = False) -> None:
        self.closed = 0
        self.gen_finally = 0
        self._fail_close = fail_close

    def __iter__(self) -> typing.Iterator[bytes]:
        try:
            yield b"chunk1"
            yield b"chunk2"  # pragma: no cover
        finally:
            self.gen_finally += 1

    def close(self) -> None:
        self.closed += 1
        if self._fail_close:
            raise OSError("secondary close failure")


@pytest.mark.anyio
async def test_pr45e_async_client_closes_sync_response_on_mismatch() -> None:
    # 1. SyncByteStream response from async transport is closed alongside request stream
    req_stream = _TrackedAsyncReqStream()
    resp_stream = _TrackedSyncRespStream()

    class _SyncRespTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, stream=resp_stream)

    async with httpx.AsyncClient(
        transport=_SyncRespTransport(), trust_env=False
    ) as client:
        with pytest.raises(
            RuntimeError,
            match="Attempted to return a sync response stream from an async transport",
        ):
            await client.post("https://example.com/a", content=req_stream)
    assert resp_stream.closed == 1
    assert req_stream.closed == 1

    # 2. Secondary error from response.stream.close() does NOT mask RuntimeError
    req_stream_err = _TrackedAsyncReqStream()
    resp_stream_err = _TrackedSyncRespStream(fail_close=True)

    class _FailingCloseSyncRespTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, stream=resp_stream_err)

    async with httpx.AsyncClient(
        transport=_FailingCloseSyncRespTransport(), trust_env=False
    ) as client:
        with pytest.raises(
            RuntimeError,
            match="Attempted to return a sync response stream from an async transport",
        ):
            await client.post("https://example.com/b", content=req_stream_err)
    assert resp_stream_err.closed == 1
    assert req_stream_err.closed == 1

    # 3. Non-SyncByteStream / non-AsyncByteStream response object still raises cleanly
    req_stream_other = _TrackedAsyncReqStream()

    class _BogusStreamTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            resp = httpx.Response(200)
            resp.stream = typing.cast(typing.Any, object())
            return resp

    async with httpx.AsyncClient(
        transport=_BogusStreamTransport(), trust_env=False
    ) as client:
        with pytest.raises(
            RuntimeError,
            match="Attempted to return a sync response stream from an async transport",
        ):
            await client.post("https://example.com/c", content=req_stream_other)
    assert req_stream_other.closed == 1

    # 4. Already-closed sync Response must NOT be double-closed
    req_stream_already = _TrackedAsyncReqStream()
    resp_stream_already = _TrackedSyncRespStream()
    already_resp = httpx.Response(200, stream=resp_stream_already)
    already_resp.close()
    assert resp_stream_already.closed == 1

    class _AlreadyClosedSyncRespTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return already_resp

    async with httpx.AsyncClient(
        transport=_AlreadyClosedSyncRespTransport(), trust_env=False
    ) as client:
        with pytest.raises(
            RuntimeError,
            match="Attempted to return a sync response stream from an async transport",
        ):
            await client.post("https://example.com/d", content=req_stream_already)
    assert resp_stream_already.closed == 1
    assert req_stream_already.closed == 1

    # 5. Partially-iterated sync Response closes active generator and marks is_closed
    req_stream_partial = _TrackedAsyncReqStream()
    resp_stream_partial = _TrackedSyncRespStream()
    partial_resp = httpx.Response(200, stream=resp_stream_partial)
    it = partial_resp.iter_bytes()
    assert next(it) == b"chunk1"
    assert resp_stream_partial.gen_finally == 0
    assert partial_resp.is_closed is False

    class _PartialSyncRespTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return partial_resp

    async with httpx.AsyncClient(
        transport=_PartialSyncRespTransport(), trust_env=False
    ) as client:
        with pytest.raises(
            RuntimeError,
            match="Attempted to return a sync response stream from an async transport",
        ):
            await client.post("https://example.com/e", content=req_stream_partial)
    assert resp_stream_partial.gen_finally == 1
    assert resp_stream_partial.closed == 1
    assert partial_resp.is_closed is True
    assert req_stream_partial.closed == 1
