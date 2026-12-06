from __future__ import annotations

import typing

import anyio
import pytest

import httpx


class _OneShotDualIterator:
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks
        self._idx = 0
        self.aclosed = 0

    def __iter__(self) -> _OneShotDualIterator:
        return self  # pragma: no cover

    def __next__(self) -> bytes:
        raise StopIteration  # pragma: no cover

    def __aiter__(self) -> _OneShotDualIterator:
        return self

    async def __anext__(self) -> bytes:
        if self._idx >= len(self._chunks):
            raise StopAsyncIteration
        chunk = self._chunks[self._idx]
        self._idx += 1
        return chunk

    async def aclose(self) -> None:
        self.aclosed += 1


class _OneShotDualNoAclose:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload
        self._done = False

    def __iter__(self) -> _OneShotDualNoAclose:
        return self  # pragma: no cover

    def __next__(self) -> bytes:
        raise StopIteration  # pragma: no cover

    def __aiter__(self) -> _OneShotDualNoAclose:
        return self  # pragma: no cover

    async def __anext__(self) -> bytes:
        raise StopAsyncIteration  # pragma: no cover


class _ReusableDualIterable:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload
        self.aclosed = 0

    def __iter__(self) -> typing.Iterator[bytes]:
        yield self._payload  # pragma: no cover

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        yield self._payload  # pragma: no cover

    async def aclose(self) -> None:
        self.aclosed += 1  # pragma: no cover


class _TrackedSyncStream(httpx.SyncByteStream):
    def __init__(self, payload: bytes, *, fail_close: bool = False) -> None:
        self._payload = payload
        self._fail_close = fail_close
        self.closed = 0

    def __iter__(self) -> typing.Iterator[bytes]:
        yield self._payload

    def close(self) -> None:
        self.closed += 1
        if self._fail_close:
            raise RuntimeError("close error")


class _TrackedAsyncStream(httpx.AsyncByteStream):
    def __init__(
        self,
        payload: bytes,
        *,
        suspend_on_close: bool = False,
        fail_close: bool = False,
    ) -> None:
        self._payload = payload
        self._suspend_on_close = suspend_on_close
        self._fail_close = fail_close
        self.closed = 0

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        yield self._payload

    async def aclose(self) -> None:
        if self._suspend_on_close:
            await anyio.sleep(0)
        self.closed += 1
        if self._fail_close:
            raise RuntimeError("aclose error")


@pytest.mark.anyio
async def test_pr71b_asgi_closes_oneshot_dual_iterator_with_aclose() -> None:
    # 1. Skip-receive 200
    async def _skip_app(
        scope: typing.MutableMapping[str, typing.Any],
        receive: typing.Callable[
            [], typing.Awaitable[typing.MutableMapping[str, typing.Any]]
        ],
        send: typing.Callable[
            [typing.MutableMapping[str, typing.Any]], typing.Awaitable[None]
        ],
    ) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    dual_skip = _OneShotDualIterator([b"a", b"b"])
    dual_no_aclose = _OneShotDualNoAclose(b"n")
    reusable = _ReusableDualIterable(b"reusable")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_skip_app)) as ac:
        r = await ac.post("http://test/skip", content=dual_skip)
        assert r.status_code == 200
        r_na = await ac.post("http://test/noaclose", content=dual_no_aclose)
        assert r_na.status_code == 200
        r2 = await ac.post("http://test/reusable", content=reusable)
        assert r2.status_code == 200
    assert dual_skip.aclosed == 1
    assert reusable.aclosed == 0

    # 2. Partial read 200
    async def _partial_app(
        scope: typing.MutableMapping[str, typing.Any],
        receive: typing.Callable[
            [], typing.Awaitable[typing.MutableMapping[str, typing.Any]]
        ],
        send: typing.Callable[
            [typing.MutableMapping[str, typing.Any]], typing.Awaitable[None]
        ],
    ) -> None:
        msg = await receive()
        assert msg["body"] == b"part1"
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"partial"})

    dual_partial = _OneShotDualIterator([b"part1", b"part2"])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_partial_app)) as ac:
        r = await ac.post("http://test/partial", content=dual_partial)
        assert r.status_code == 200
    assert dual_partial.aclosed == 1

    # 3. App exception
    async def _fail_app(
        scope: typing.MutableMapping[str, typing.Any],
        receive: typing.Callable[
            [], typing.Awaitable[typing.MutableMapping[str, typing.Any]]
        ],
        send: typing.Callable[
            [typing.MutableMapping[str, typing.Any]], typing.Awaitable[None]
        ],
    ) -> None:
        raise RuntimeError("asgi app boom")

    dual_err = _OneShotDualIterator([b"x"])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_fail_app)) as ac:
        with pytest.raises(RuntimeError, match="asgi app boom"):
            await ac.post("http://test/fail", content=dual_err)
    assert dual_err.aclosed == 1

    # 4. 307 unconsumed redirect preserves dual iterator for retry, then closes on 200
    async def _redirect_app(
        scope: typing.MutableMapping[str, typing.Any],
        receive: typing.Callable[
            [], typing.Awaitable[typing.MutableMapping[str, typing.Any]]
        ],
        send: typing.Callable[
            [typing.MutableMapping[str, typing.Any]], typing.Awaitable[None]
        ],
    ) -> None:
        if scope["path"] == "/start":
            await send(
                {
                    "type": "http.response.start",
                    "status": 307,
                    "headers": [(b"location", b"/final")],
                }
            )
            await send({"type": "http.response.body", "body": b""})
            return
        body = bytearray()
        while True:
            msg = await receive()
            body.extend(msg["body"])
            if not msg.get("more_body", False):
                break
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": bytes(body)})

    dual_redir = _OneShotDualIterator([b"re", b"try"])
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_redirect_app), follow_redirects=True
    ) as ac:
        r = await ac.post("http://test/start", content=dual_redir)
        assert r.status_code == 200
        assert r.content == b"retry"
    assert dual_redir.aclosed == 1


@pytest.mark.anyio
async def test_pr71b_request_hook_inplace_stream_swap_cleanup_sync_async_parity() -> (
    None
):
    # 1. Single & chained request hooks swapping request.stream before raising
    #    (errors closing superseded streams are suppressed so the hook error wins)
    s1, s2, s3 = (
        _TrackedSyncStream(b"s1", fail_close=True),
        _TrackedSyncStream(b"s2"),
        _TrackedSyncStream(b"s3"),
    )

    def _sync_h1(req: httpx.Request) -> None:
        req.stream = s2

    def _sync_h2(req: httpx.Request) -> None:
        req.stream = s3
        raise RuntimeError("sync hook boom")

    with httpx.Client(
        transport=httpx.MockTransport(lambda r: httpx.Response(200)),
        event_hooks={"request": [_sync_h1, _sync_h2]},
    ) as sc:
        with pytest.raises(RuntimeError, match="sync hook boom"):
            sc.post("https://example.com/hook", content=s1)
    assert (s1.closed, s2.closed, s3.closed) == (1, 1, 1)

    a1, a2, a3 = (
        _TrackedAsyncStream(b"a1", fail_close=True),
        _TrackedAsyncStream(b"a2"),
        _TrackedAsyncStream(b"a3"),
    )

    async def _async_h1(req: httpx.Request) -> None:
        req.stream = a2

    async def _async_h2(req: httpx.Request) -> None:
        req.stream = a3
        raise RuntimeError("async hook boom")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200)),
        event_hooks={"request": [_async_h1, _async_h2]},
    ) as ac:
        with pytest.raises(RuntimeError, match="async hook boom"):
            await ac.post("https://example.com/hook", content=a1)
    assert (a1.closed, a2.closed, a3.closed) == (1, 1, 1)

    # 2. Deduplication when hook swaps s1 -> s2 -> s1 and raises (zero double-close)
    sd1, sd2 = _TrackedSyncStream(b"d1"), _TrackedSyncStream(b"d2")

    def _sync_cycle1(req: httpx.Request) -> None:
        req.stream = sd2

    def _sync_cycle2(req: httpx.Request) -> None:
        req.stream = sd1
        raise RuntimeError("sync cycle")

    with httpx.Client(
        transport=httpx.MockTransport(lambda r: httpx.Response(200)),
        event_hooks={"request": [_sync_cycle1, _sync_cycle2]},
    ) as sc:
        with pytest.raises(RuntimeError, match="sync cycle"):
            sc.post("https://example.com/cycle", content=sd1)
    assert (sd1.closed, sd2.closed) == (1, 1)

    ad1, ad2 = _TrackedAsyncStream(b"d1"), _TrackedAsyncStream(b"d2")

    async def _async_cycle1(req: httpx.Request) -> None:
        req.stream = ad2

    async def _async_cycle2(req: httpx.Request) -> None:
        req.stream = ad1
        raise RuntimeError("async cycle")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200)),
        event_hooks={"request": [_async_cycle1, _async_cycle2]},
    ) as ac:
        with pytest.raises(RuntimeError, match="async cycle"):
            await ac.post("https://example.com/cycle", content=ad1)
    assert (ad1.closed, ad2.closed) == (1, 1)

    # 3. Async cancellation after hook stream swap shields cleanup on asyncio & Trio
    ac1 = _TrackedAsyncStream(b"c1", suspend_on_close=True)
    ac2 = _TrackedAsyncStream(b"c2", suspend_on_close=True)

    async def _async_cancel_hook(req: httpx.Request) -> None:
        req.stream = ac2
        await anyio.sleep(10)  # pragma: no cover

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200)),
        event_hooks={"request": [_async_cancel_hook]},
    ) as ac:
        with anyio.move_on_after(0.02):
            await ac.post("https://example.com/cancel", content=ac1)
    assert (ac1.closed, ac2.closed) == (1, 1)

    # 4. Happy path: hook wraps orig stream into new stream; orig is NOT closed early
    sw_orig = _TrackedSyncStream(b"wrapped-sync")

    class _SyncWrapper(httpx.SyncByteStream):
        def __init__(self, inner: _TrackedSyncStream) -> None:
            self._inner = inner

        def __iter__(self) -> typing.Iterator[bytes]:
            assert self._inner.closed == 0
            yield from self._inner

        def close(self) -> None:
            self._inner.close()

    def _sync_wrap_hook(req: httpx.Request) -> None:
        req.stream = _SyncWrapper(sw_orig)

    def _echo_sync(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=req.read())

    with httpx.Client(
        transport=httpx.MockTransport(_echo_sync),
        event_hooks={"request": [_sync_wrap_hook]},
    ) as sc:
        rs = sc.post("https://example.com/wrap", content=sw_orig)
        assert rs.content == b"wrapped-sync"
    assert sw_orig.closed == 1

    aw_orig = _TrackedAsyncStream(b"wrapped-async")

    class _AsyncWrapper(httpx.AsyncByteStream):
        def __init__(self, inner: _TrackedAsyncStream) -> None:
            self._inner = inner

        async def __aiter__(self) -> typing.AsyncIterator[bytes]:
            assert self._inner.closed == 0
            async for chunk in self._inner:
                yield chunk

        async def aclose(self) -> None:
            await self._inner.aclose()

    async def _async_wrap_hook(req: httpx.Request) -> None:
        req.stream = _AsyncWrapper(aw_orig)

    async def _echo_async(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=await req.aread())

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_echo_async),
        event_hooks={"request": [_async_wrap_hook]},
    ) as ac:
        ra = await ac.post("https://example.com/wrap", content=aw_orig)
        assert ra.content == b"wrapped-async"
    assert aw_orig.closed == 1

    # 5. Async hook swapping SyncByteStream -> AsyncByteStream before raising,
    #    plus no-swap hook error parity (sync & async, including sync stream on async)
    mixed_sync = _TrackedSyncStream(b"ms")
    mixed_async = _TrackedAsyncStream(b"ma")

    async def _async_mixed_hook(req: httpx.Request) -> None:
        req.stream = mixed_async
        raise RuntimeError("mixed boom")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200)),
        event_hooks={"request": [_async_mixed_hook]},
    ) as ac:
        req = httpx.Request("POST", "https://example.com/mixed", stream=mixed_sync)
        with pytest.raises(RuntimeError, match="mixed boom"):
            await ac.send(req)
    assert (mixed_sync.closed, mixed_async.closed) == (1, 1)

    noswap_s = _TrackedSyncStream(b"ns")

    def _sync_noswap_hook(req: httpx.Request) -> None:
        raise RuntimeError("sync noswap")

    with httpx.Client(
        transport=httpx.MockTransport(lambda r: httpx.Response(200)),
        event_hooks={"request": [_sync_noswap_hook]},
    ) as sc:
        with pytest.raises(RuntimeError, match="sync noswap"):
            sc.post("https://example.com/noswap", content=noswap_s)
    assert noswap_s.closed == 1

    noswap_a_sync = _TrackedSyncStream(b"nas")

    async def _async_noswap_hook(req: httpx.Request) -> None:
        raise RuntimeError("async noswap")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200)),
        event_hooks={"request": [_async_noswap_hook]},
    ) as ac:
        req2 = httpx.Request("POST", "https://example.com/noswap", stream=noswap_a_sync)
        with pytest.raises(RuntimeError, match="async noswap"):
            await ac.send(req2)
    assert noswap_a_sync.closed == 1
