from __future__ import annotations

import datetime
import typing

import anyio
import anyio.lowlevel
import httpcore
import pytest

import httpx
import httpx._models as _models
from httpx._client import BoundAsyncStream, BoundSyncStream
from httpx._transports.default import AsyncResponseStream


class _SyncCheckpointStream(httpx.AsyncByteStream):
    def __init__(self, *, yields: int = 1) -> None:
        self._yields = yields
        self.closed = 0

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        yield b"ok"  # pragma: no cover

    async def aclose(self) -> None:
        await anyio.lowlevel.checkpoint_if_cancelled()
        for _ in range(self._yields):
            await anyio.sleep(0)
        self.closed += 1


class _StubHttpcoreBody:
    def __init__(
        self, *, suspend_on_close: bool = False, fail_close: bool = False
    ) -> None:
        self._suspend_on_close = suspend_on_close
        self._fail_close = fail_close
        self.closed = 0

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        yield b"body-1"
        yield b"body-2"  # pragma: no cover

    async def aclose(self) -> None:
        if self._suspend_on_close:
            await anyio.sleep(0)
        self.closed += 1
        if self._fail_close:
            raise httpcore.ReadError("close boom")


class _NoAcloseHttpcoreBody:
    def __init__(self) -> None:
        self.gen_closed = 0

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        try:
            yield b"chunk-1"
            yield b"chunk-2"  # pragma: no cover
        finally:
            self.gen_closed += 1


@pytest.mark.anyio
async def test_pr69c_bytestream_and_bound_bytestream_close_aclose_parity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Bare ByteStream sync + async fast paths (no CancelScope allocated).
    rs = httpx.Response(200, stream=httpx.ByteStream(b"sync"))
    rs.close()
    assert rs.is_closed is True
    assert rs.is_stream_consumed is False
    rs.close()

    ra = httpx.Response(200, stream=httpx.ByteStream(b"async"))
    await ra.aclose()
    assert ra.is_closed is True
    assert ra.is_stream_consumed is False
    await ra.aclose()

    # BoundSyncStream(ByteStream) & BoundAsyncStream(ByteStream) update elapsed
    # on stream._response without entering CancelScope.
    target_s = httpx.Response(200)
    bs = BoundSyncStream(httpx.ByteStream(b"s"), response=target_s, start=0.0)
    holder_s = httpx.Response(200, stream=bs)
    holder_s.close()
    assert holder_s.is_closed is True
    assert isinstance(target_s.elapsed, datetime.timedelta)
    assert target_s.elapsed.total_seconds() >= 0.0

    target_a = httpx.Response(200)
    ba = BoundAsyncStream(httpx.ByteStream(b"a"), response=target_a, start=0.0)
    holder_a = httpx.Response(200, stream=ba)
    await holder_a.aclose()
    assert holder_a.is_closed is True
    assert isinstance(target_a.elapsed, datetime.timedelta)
    assert target_a.elapsed.total_seconds() >= 0.0

    # End-to-end MockTransport sync + async parity (unclosed ByteStream response).
    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=httpx.ByteStream(b"mock"))

    with httpx.Client(transport=httpx.MockTransport(_handler)) as sc:
        resp_s = sc.get("https://example.com/mock")
        assert resp_s.content == b"mock"
        assert resp_s.elapsed.total_seconds() >= 0.0

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as ac:
        resp_a = await ac.get("https://example.com/mock")
        assert resp_a.content == b"mock"
        assert resp_a.elapsed.total_seconds() >= 0.0

    # Instance monkeypatches on ByteStream / BoundAsyncStream bypass fast paths cleanly.
    called: list[str] = []
    bs_override = httpx.ByteStream(b"x")
    bs_override.close = lambda: called.append("sync_bs_close")  # type: ignore[method-assign]
    httpx.Response(200, stream=bs_override).close()

    ba_override = httpx.ByteStream(b"x")

    async def _custom_aclose() -> None:
        called.append("async_bs_aclose")

    ba_override.aclose = _custom_aclose  # type: ignore[method-assign]
    await httpx.Response(200, stream=ba_override).aclose()

    inner_override = httpx.ByteStream(b"x")

    async def _custom_inner_aclose() -> None:
        called.append("bound_inner_aclose")

    inner_override.aclose = _custom_inner_aclose  # type: ignore[method-assign]
    bound_inner = BoundAsyncStream(
        inner_override, response=httpx.Response(200), start=0.0
    )
    await httpx.Response(200, stream=bound_inner).aclose()

    bound_override = BoundAsyncStream(
        httpx.ByteStream(b"x"), response=httpx.Response(200), start=0.0
    )

    async def _custom_bound_aclose() -> None:
        called.append("bound_aclose_override")

    bound_override.aclose = _custom_bound_aclose  # type: ignore[method-assign]
    await httpx.Response(200, stream=bound_override).aclose()

    assert called == [
        "sync_bs_close",
        "async_bs_aclose",
        "bound_inner_aclose",
        "bound_aclose_override",
    ]

    # Monkeypatched _shield_cancellation bypasses zero-op fast paths cleanly.
    shield_calls = 0
    orig_shield = _models._shield_cancellation

    def _counting_shield(timeout: float | None = None) -> anyio.CancelScope:
        nonlocal shield_calls
        shield_calls += 1
        return orig_shield(timeout)

    monkeypatch.setattr(_models, "_shield_cancellation", _counting_shield)
    await httpx.Response(200, stream=httpx.ByteStream(b"x")).aclose()
    bound_plain = BoundAsyncStream(
        httpx.ByteStream(b"x"), response=httpx.Response(200), start=0.0
    )
    await httpx.Response(200, stream=bound_plain).aclose()
    body_shield = _StubHttpcoreBody()
    inner_shield = AsyncResponseStream(body_shield)
    r_shield = httpx.Response(200, stream=inner_shield)
    r_shield.stream = BoundAsyncStream(inner_shield, response=r_shield, start=0.0)
    await r_shield.aclose()
    assert body_shield.closed == 1
    assert shield_calls == 3


@pytest.mark.anyio
async def test_pr69c_bound_async_response_stream_inline_unwrap_and_shielding() -> None:
    # Already-cancelled CancelScope stays shielded on BOTH asyncio and Trio.
    stream = _SyncCheckpointStream(yields=2)
    resp = httpx.Response(200, stream=stream)
    with anyio.CancelScope() as outer:
        outer.cancel()
        await resp.aclose()
    assert stream.closed == 1
    assert resp.is_closed is True

    # BoundAsyncStream(AsyncResponseStream): both non-suspending and suspending
    # closes update elapsed and close underlying httpcore body under cancellation.
    for suspend in (False, True):
        body = _StubHttpcoreBody(suspend_on_close=suspend)
        inner = AsyncResponseStream(body)
        r = httpx.Response(
            200,
            request=httpx.Request("GET", "https://example.com/"),
            stream=inner,
        )
        r.stream = BoundAsyncStream(inner, response=r, start=0.0)
        with anyio.CancelScope() as outer:
            outer.cancel()
            await r.aclose()
        assert body.closed == 1
        assert r.elapsed.total_seconds() >= 0.0

    # Primed _aiter_gen inside BoundAsyncStream(AsyncResponseStream) is closed
    # AND underlying httpcore body is closed (both with and without aclose).
    body_primed = _StubHttpcoreBody(suspend_on_close=False)
    inner_primed = AsyncResponseStream(body_primed)
    r_primed = httpx.Response(200, stream=inner_primed)
    r_primed.stream = BoundAsyncStream(inner_primed, response=r_primed, start=0.0)
    gen = aiter(inner_primed)
    assert await anext(gen) == b"body-1"
    await r_primed.aclose()
    assert body_primed.closed == 1
    assert r_primed.elapsed.total_seconds() >= 0.0

    # BoundAsyncStream(AsyncResponseStream) with no aclose on httpcore stream:
    # unprimed returns immediately; primed still closes active _aiter_gen.
    no_aclose_idle = _NoAcloseHttpcoreBody()
    inner_idle = AsyncResponseStream(no_aclose_idle)
    r_idle = httpx.Response(200, stream=inner_idle)
    r_idle.stream = BoundAsyncStream(inner_idle, response=r_idle, start=0.0)
    await r_idle.aclose()
    assert r_idle.elapsed.total_seconds() >= 0.0

    no_aclose_primed = _NoAcloseHttpcoreBody()
    inner_np = AsyncResponseStream(no_aclose_primed)
    r_np = httpx.Response(200, stream=inner_np)
    r_np.stream = BoundAsyncStream(inner_np, response=r_np, start=0.0)
    gen_np = aiter(inner_np)
    assert await anext(gen_np) == b"chunk-1"
    await r_np.aclose()
    assert no_aclose_primed.gen_closed == 1

    # Mapped httpcore exception raised from inline-unwrapped BoundAsyncStream
    # preserves request context.
    for suspend in (False, True):
        body = _StubHttpcoreBody(suspend_on_close=suspend, fail_close=True)
        req = httpx.Request("GET", "https://example.com/fail-close")
        inner = AsyncResponseStream(body)
        r = httpx.Response(200, request=req, stream=inner)
        r.stream = BoundAsyncStream(inner, response=r, start=0.0)
        with pytest.raises(httpx.ReadError, match="close boom") as exc_info:
            await r.aclose()
        assert exc_info.value.request is req
        assert body.closed == 1


@pytest.mark.anyio
async def test_pr69c_partial_iter_sync_async_parity_and_inner_override() -> None:
    # Partial iteration (active_iter is not None) on ByteStream still closes iterator
    # (sync + async parity).
    r_sync = httpx.Response(200, stream=httpx.ByteStream(b"chunk"))
    with _models._closing_iter(r_sync.iter_raw()) as it:
        assert next(it) == b"chunk"
        r_sync.close()
        assert r_sync.is_closed is True

    r_async = httpx.Response(200, stream=httpx.ByteStream(b"chunk"))
    async with _models._aclosing_iter(r_async.aiter_raw()) as ait:
        assert await anext(ait) == b"chunk"
        await r_async.aclose()
        assert r_async.is_closed is True

    # Instance-level _aclose_unshielded override on AsyncResponseStream inside
    # BoundAsyncStream bypasses the inline unwrap cleanly.
    override_hit = False
    body = _StubHttpcoreBody()
    inner = AsyncResponseStream(body)

    async def _override_unshielded() -> None:
        nonlocal override_hit
        override_hit = True  # pragma: no cover

    inner.__dict__["_aclose_unshielded"] = _override_unshielded
    r = httpx.Response(200, stream=inner)
    r.stream = BoundAsyncStream(inner, response=r, start=0.0)
    await r.aclose()
    assert override_hit is False
    assert body.closed == 1
