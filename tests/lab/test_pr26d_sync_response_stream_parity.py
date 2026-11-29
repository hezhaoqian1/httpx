from __future__ import annotations

import contextlib
import typing

import httpcore
import pytest

import httpx
from httpx._transports.default import AsyncResponseStream, ResponseStream


class _TrackedSyncHttpcoreStream:
    def __init__(
        self,
        chunks: tuple[bytes, ...],
        *,
        on_yield: typing.Callable[[], None] | None = None,
        fail_on_gen_close: bool = False,
        fail_after_first: bool = False,
    ) -> None:
        self._chunks = chunks
        self._on_yield = on_yield
        self._fail_on_gen_close = fail_on_gen_close
        self._fail_after_first = fail_after_first
        self.gen_closed: list[bool] = []
        self.close_count = 0

    def __iter__(self) -> typing.Iterator[bytes]:
        try:
            for idx, chunk in enumerate(self._chunks):
                if self._on_yield is not None:
                    self._on_yield()
                yield chunk
                if self._fail_after_first and idx == 0:
                    raise httpcore.ReadTimeout("sync-read-timeout")
        finally:
            self.gen_closed.append(True)
            if self._fail_on_gen_close:
                raise httpcore.ReadError("httpcore-gen-close-boom")

    def close(self) -> None:
        self.close_count += 1


class _TrackedAsyncHttpcoreStream:
    def __init__(
        self,
        chunks: tuple[bytes, ...],
        *,
        on_yield: typing.Callable[[], typing.Awaitable[None]] | None = None,
        fail_on_gen_close: bool = False,
        fail_after_first: bool = False,
    ) -> None:
        self._chunks = chunks
        self._on_yield = on_yield
        self._fail_on_gen_close = fail_on_gen_close
        self._fail_after_first = fail_after_first
        self.gen_closed: list[bool] = []
        self.close_count = 0

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        try:
            for idx, chunk in enumerate(self._chunks):
                if self._on_yield is not None:
                    await self._on_yield()
                yield chunk
                if self._fail_after_first and idx == 0:
                    raise httpcore.ReadTimeout("async-read-timeout")
        finally:
            self.gen_closed.append(True)
            if self._fail_on_gen_close:
                raise httpcore.ReadError("httpcore-gen-close-boom")

    async def aclose(self) -> None:
        self.close_count += 1


class _NoCloseSyncIterable:
    def __init__(self, chunks: tuple[bytes, ...]) -> None:
        self._chunks = chunks
        self.gen_closed: list[bool] = []

    def __iter__(self) -> typing.Iterator[bytes]:
        try:
            yield from self._chunks
        finally:
            self.gen_closed.append(True)


class _NoAcloseAsyncIterable:
    def __init__(self, chunks: tuple[bytes, ...]) -> None:
        self._chunks = chunks
        self.gen_closed: list[bool] = []

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        try:
            for chunk in self._chunks:
                yield chunk
        finally:
            self.gen_closed.append(True)


class _SelfIterableSyncHttpcoreStream:
    def __init__(self, chunks: tuple[bytes, ...]) -> None:
        self._chunks = chunks
        self._idx = 0
        self.close_count = 0

    def __iter__(self) -> _SelfIterableSyncHttpcoreStream:
        return self

    def __next__(self) -> bytes:
        if self._idx >= len(self._chunks):
            raise StopIteration
        chunk = self._chunks[self._idx]
        self._idx += 1
        return chunk

    def close(self) -> None:
        self.close_count += 1


class _SelfIterableAsyncHttpcoreStream:
    def __init__(self, chunks: tuple[bytes, ...]) -> None:
        self._chunks = chunks
        self._idx = 0
        self.close_count = 0

    def __aiter__(self) -> _SelfIterableAsyncHttpcoreStream:
        return self

    async def __anext__(self) -> bytes:
        if self._idx >= len(self._chunks):
            raise StopAsyncIteration
        chunk = self._chunks[self._idx]
        self._idx += 1
        return chunk

    async def aclose(self) -> None:
        self.close_count += 1


# ---------------------------------------------------------------------------
# 1. Partial iteration + close()/aclose() closes active inner generator 1:1
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr26d_response_stream_partial_iter_close_parity() -> None:
    chunks = (b"c1", b"c2", b"c3")

    # (a) Partial iteration while iterator ref stays alive + close()/aclose()
    hc_sync = _TrackedSyncHttpcoreStream(chunks)
    rs = ResponseStream(hc_sync)
    sync_it = iter(rs)
    assert next(sync_it) == b"c1"
    rs.close()
    assert hc_sync.gen_closed == [True]
    assert hc_sync.close_count == 1
    assert isinstance(sync_it, typing.Generator)
    sync_it.close()
    assert hc_sync.gen_closed == [True]

    hc_async = _TrackedAsyncHttpcoreStream(chunks)
    ars = AsyncResponseStream(hc_async)
    async_it = aiter(ars)
    assert await anext(async_it) == b"c1"
    await ars.aclose()
    assert hc_async.gen_closed == [True]
    assert hc_async.close_count == 1
    assert isinstance(async_it, typing.AsyncGenerator)
    await async_it.aclose()
    assert hc_async.gen_closed == [True]

    # (b) Explicit closing()/aclosing() closes inner gen first, then close()/aclose()
    hc_sync_ctx = _TrackedSyncHttpcoreStream(chunks)
    rs_ctx = ResponseStream(hc_sync_ctx)
    sync_gen = iter(rs_ctx)
    assert isinstance(sync_gen, typing.Generator)
    with contextlib.closing(sync_gen) as g:
        assert next(g) == b"c1"
    assert hc_sync_ctx.gen_closed == [True]
    assert hc_sync_ctx.close_count == 0
    rs_ctx.close()
    assert hc_sync_ctx.close_count == 1

    hc_async_ctx = _TrackedAsyncHttpcoreStream(chunks)
    ars_ctx = AsyncResponseStream(hc_async_ctx)
    async_gen = aiter(ars_ctx)
    assert isinstance(async_gen, typing.AsyncGenerator)
    async with contextlib.aclosing(async_gen) as ag:
        assert await anext(ag) == b"c1"
    assert hc_async_ctx.gen_closed == [True]
    assert hc_async_ctx.close_count == 0
    await ars_ctx.aclose()
    assert hc_async_ctx.close_count == 1

    # (c) Unstarted iterator + close()/aclose() cleans up without starting inner iter
    hc_sync_unstarted = _TrackedSyncHttpcoreStream(chunks)
    rs_unstarted = ResponseStream(hc_sync_unstarted)
    _ = iter(rs_unstarted)
    rs_unstarted.close()
    assert hc_sync_unstarted.gen_closed == []
    assert hc_sync_unstarted.close_count == 1

    hc_async_unstarted = _TrackedAsyncHttpcoreStream(chunks)
    ars_unstarted = AsyncResponseStream(hc_async_unstarted)
    _ = aiter(ars_unstarted)
    await ars_unstarted.aclose()
    assert hc_async_unstarted.gen_closed == []
    assert hc_async_unstarted.close_count == 1

    # (d) Underlying iterable without .close()/.aclose() still closes inner generator
    no_close_sync = _NoCloseSyncIterable(chunks)
    rs_no_close = ResponseStream(no_close_sync)
    nc_sync_it = iter(rs_no_close)
    assert next(nc_sync_it) == b"c1"
    rs_no_close.close()
    assert no_close_sync.gen_closed == [True]

    no_aclose_async = _NoAcloseAsyncIterable(chunks)
    ars_no_aclose = AsyncResponseStream(no_aclose_async)
    nc_async_it = aiter(ars_no_aclose)
    assert await anext(nc_async_it) == b"c1"
    await ars_no_aclose.aclose()
    assert no_aclose_async.gen_closed == [True]

    # Full exhaustion on no-close iterables also closes inner generator cleanly
    assert list(ResponseStream(_NoCloseSyncIterable(chunks))) == list(chunks)
    assert [c async for c in AsyncResponseStream(_NoAcloseAsyncIterable(chunks))] == (
        list(chunks)
    )


# ---------------------------------------------------------------------------
# 2. Re-entrant close()/aclose() while gi_running / ag_running is True
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr26d_response_stream_reentrant_close_gi_running_parity() -> None:
    chunks = (b"r1", b"r2")

    # Sync: rs.close() called re-entrantly inside httpcore_stream.__iter__()
    rs_holder: list[ResponseStream] = []

    def _sync_reentrant() -> None:
        rs_holder[0].close()

    hc_sync = _TrackedSyncHttpcoreStream(chunks, on_yield=_sync_reentrant)
    rs = ResponseStream(hc_sync)
    rs_holder.append(rs)
    assert list(rs) == [b"r1", b"r2"]
    assert hc_sync.close_count == 2
    assert hc_sync.gen_closed == [True]

    # Async: ars.aclose() called re-entrantly inside httpcore_stream.__aiter__()
    ars_holder: list[AsyncResponseStream] = []

    async def _async_reentrant() -> None:
        await ars_holder[0].aclose()

    hc_async = _TrackedAsyncHttpcoreStream(chunks, on_yield=_async_reentrant)
    ars = AsyncResponseStream(hc_async)
    ars_holder.append(ars)
    assert [c async for c in ars] == [b"r1", b"r2"]
    assert hc_async.close_count == 2
    assert hc_async.gen_closed == [True]

    # End-to-end via Response.close() called re-entrantly during iter_bytes()
    resp_holder: list[httpx.Response] = []

    def _resp_reentrant() -> None:
        resp_holder[0].close()

    hc_resp = _TrackedSyncHttpcoreStream(chunks, on_yield=_resp_reentrant)
    resp = httpx.Response(200, stream=ResponseStream(hc_resp))
    resp_holder.append(resp)
    assert list(resp.iter_bytes()) == [b"r1", b"r2"]
    assert resp.is_closed is True
    assert hc_resp.close_count == 1
    assert hc_resp.gen_closed == [True]


# ---------------------------------------------------------------------------
# 3. Self-iterable httpcore stream: never double-closed on early or full read
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr26d_response_stream_self_iterable_no_double_close_parity() -> None:
    chunks = (b"s1", b"s2")

    # Partial read + close()/aclose() -> close_count == 1
    self_sync_early = _SelfIterableSyncHttpcoreStream(chunks)
    rs_early = ResponseStream(self_sync_early)
    it_early = iter(rs_early)
    assert next(it_early) == b"s1"
    rs_early.close()
    assert self_sync_early.close_count == 1

    self_async_early = _SelfIterableAsyncHttpcoreStream(chunks)
    ars_early = AsyncResponseStream(self_async_early)
    ait_early = aiter(ars_early)
    assert await anext(ait_early) == b"s1"
    await ars_early.aclose()
    assert self_async_early.close_count == 1

    # Full exhaustion + close()/aclose() -> close_count == 1
    self_sync_full = _SelfIterableSyncHttpcoreStream(chunks)
    rs_full = ResponseStream(self_sync_full)
    assert list(rs_full) == [b"s1", b"s2"]
    assert self_sync_full.close_count == 0
    rs_full.close()
    assert self_sync_full.close_count == 1

    self_async_full = _SelfIterableAsyncHttpcoreStream(chunks)
    ars_full = AsyncResponseStream(self_async_full)
    assert [c async for c in ars_full] == [b"s1", b"s2"]
    assert self_async_full.close_count == 0
    await ars_full.aclose()
    assert self_async_full.close_count == 1


# ---------------------------------------------------------------------------
# 4. Inner generator close exception mapped & httpcore_stream still closed
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr26d_response_stream_inner_gen_error_mapped_and_closes_core() -> None:
    chunks = (b"e1", b"e2")

    # (a) httpcore.ReadError raised inside inner generator finally on close()/aclose()
    hc_sync_err = _TrackedSyncHttpcoreStream(chunks, fail_on_gen_close=True)
    rs_err = ResponseStream(hc_sync_err)
    sync_it = iter(rs_err)
    assert next(sync_it) == b"e1"
    with pytest.raises(httpx.ReadError, match="httpcore-gen-close-boom"):
        rs_err.close()
    assert hc_sync_err.gen_closed == [True]
    assert hc_sync_err.close_count == 1

    hc_async_err = _TrackedAsyncHttpcoreStream(chunks, fail_on_gen_close=True)
    ars_err = AsyncResponseStream(hc_async_err)
    async_it = aiter(ars_err)
    assert await anext(async_it) == b"e1"
    with pytest.raises(httpx.ReadError, match="httpcore-gen-close-boom"):
        await ars_err.aclose()
    assert hc_async_err.gen_closed == [True]
    assert hc_async_err.close_count == 1

    # (b) httpcore.ReadTimeout during iteration mapped to httpx.ReadTimeout + cleanup
    hc_sync_to = _TrackedSyncHttpcoreStream(chunks, fail_after_first=True)
    rs_to = ResponseStream(hc_sync_to)
    with pytest.raises(httpx.ReadTimeout, match="sync-read-timeout"):
        list(rs_to)
    assert hc_sync_to.gen_closed == [True]
    rs_to.close()
    assert hc_sync_to.close_count == 1

    hc_async_to = _TrackedAsyncHttpcoreStream(chunks, fail_after_first=True)
    ars_to = AsyncResponseStream(hc_async_to)
    with pytest.raises(httpx.ReadTimeout, match="async-read-timeout"):
        _ = [c async for c in ars_to]
    assert hc_async_to.gen_closed == [True]
    await ars_to.aclose()
    assert hc_async_to.close_count == 1


# ---------------------------------------------------------------------------
# 5. Normal exhaustion, idempotent close(), and Response.read() / iter_bytes()
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr26d_response_stream_exhaustion_idempotent_close_and_response() -> None:
    chunks = (b"a", b"b")

    hc_sync = _TrackedSyncHttpcoreStream(chunks)
    rs = ResponseStream(hc_sync)
    assert list(rs) == [b"a", b"b"]
    assert hc_sync.gen_closed == [True]
    rs.close()
    rs.close()
    assert hc_sync.gen_closed == [True]
    assert hc_sync.close_count == 2

    hc_async = _TrackedAsyncHttpcoreStream(chunks)
    ars = AsyncResponseStream(hc_async)
    assert [c async for c in ars] == [b"a", b"b"]
    assert hc_async.gen_closed == [True]
    await ars.aclose()
    await ars.aclose()
    assert hc_async.gen_closed == [True]
    assert hc_async.close_count == 2

    # End-to-end Response(stream=ResponseStream(...)) read() & early break + close()
    hc_read = _TrackedSyncHttpcoreStream(chunks)
    resp_read = httpx.Response(200, stream=ResponseStream(hc_read))
    assert resp_read.read() == b"ab"
    assert hc_read.gen_closed == [True]
    assert hc_read.close_count == 1

    hc_break = _TrackedSyncHttpcoreStream(chunks)
    resp_break = httpx.Response(200, stream=ResponseStream(hc_break))
    outer_it = resp_break.iter_bytes()
    assert next(outer_it) == b"a"
    resp_break.close()
    assert hc_break.gen_closed == [True]
    assert hc_break.close_count == 1
