from __future__ import annotations

import typing

import anyio
import pytest

import httpx


class _StrictOnceSyncStream(httpx.SyncByteStream):
    def __init__(
        self, payload: bytes = b"body", *, fail_on_first: bool = False
    ) -> None:
        self._payload = payload
        self._fail_on_first = fail_on_first
        self.closes = 0

    def __iter__(self) -> typing.Iterator[bytes]:
        yield self._payload

    def close(self) -> None:
        self.closes += 1
        if self._fail_on_first or self.closes > 1:
            raise RuntimeError(f"sync close #{self.closes}")


class _StrictOnceAsyncStream(httpx.AsyncByteStream):
    def __init__(
        self, payload: bytes = b"body", *, fail_on_first: bool = False
    ) -> None:
        self._payload = payload
        self._fail_on_first = fail_on_first
        self.closes = 0

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        yield self._payload

    async def aclose(self) -> None:
        self.closes += 1
        if self._fail_on_first or self.closes > 1:
            raise RuntimeError(f"async aclose #{self.closes}")


@pytest.mark.anyio
async def test_pr71d_finding2_auth_turn2_read_no_double_or_triple_close() -> None:
    # 1. Happy path: 401 -> auth calls request.read()/aread() -> yields request -> 200.
    #    Stream must be closed exactly once (non-idempotent close() must not crash).
    class _SyncTransport(httpx.BaseTransport):
        def __init__(self) -> None:
            self.calls = 0

        def handle_request(self, request: httpx.Request) -> httpx.Response:
            self.calls += 1
            if self.calls == 1:
                return httpx.Response(401)
            return httpx.Response(200, content=request.read())

    class _SyncReadOnRetryAuth(httpx.Auth):
        def auth_flow(
            self, request: httpx.Request
        ) -> typing.Generator[httpx.Request, httpx.Response, None]:
            resp = yield request
            assert resp.status_code == 401
            request.read()
            yield request

    s_ok = _StrictOnceSyncStream(b"sync-ok")
    with httpx.Client(transport=_SyncTransport(), auth=_SyncReadOnRetryAuth()) as sc:
        rs = sc.post("https://a.example/retry", content=s_ok)
        assert rs.status_code == 200
        assert rs.content == b"sync-ok"
    assert s_ok.closes == 1

    class _AsyncTransport(httpx.AsyncBaseTransport):
        def __init__(self) -> None:
            self.calls = 0

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            self.calls += 1
            if self.calls == 1:
                return httpx.Response(401)
            return httpx.Response(200, content=await request.aread())

    class _AsyncReadOnRetryAuth(httpx.Auth):
        async def async_auth_flow(
            self, request: httpx.Request
        ) -> typing.AsyncGenerator[httpx.Request, httpx.Response]:
            resp = yield request
            assert resp.status_code == 401
            await request.aread()
            yield request

    a_ok = _StrictOnceAsyncStream(b"async-ok")
    async with httpx.AsyncClient(
        transport=_AsyncTransport(), auth=_AsyncReadOnRetryAuth()
    ) as ac:
        ra = await ac.post("https://a.example/retry", content=a_ok)
        assert ra.status_code == 200
        assert ra.content == b"async-ok"
    assert a_ok.closes == 1

    # 2. Error path: 401 -> auth calls request.read()/aread() -> raises -> closes == 1.
    class _SyncReadThenFailAuth(httpx.Auth):
        def auth_flow(
            self, request: httpx.Request
        ) -> typing.Generator[httpx.Request, httpx.Response, None]:
            yield request
            request.read()
            raise ValueError("auth turn2 boom")

    s_err = _StrictOnceSyncStream(b"sync-err")
    with httpx.Client(transport=_SyncTransport(), auth=_SyncReadThenFailAuth()) as sc:
        with pytest.raises(ValueError, match="auth turn2 boom"):
            sc.post("https://a.example/retry-err", content=s_err)
    assert s_err.closes == 1

    class _AsyncReadThenFailAuth(httpx.Auth):
        async def async_auth_flow(
            self, request: httpx.Request
        ) -> typing.AsyncGenerator[httpx.Request, httpx.Response]:
            yield request
            await request.aread()
            raise ValueError("async auth turn2 boom")

    a_err = _StrictOnceAsyncStream(b"async-err")
    async with httpx.AsyncClient(
        transport=_AsyncTransport(), auth=_AsyncReadThenFailAuth()
    ) as ac:
        with pytest.raises(ValueError, match="async auth turn2 boom"):
            await ac.post("https://a.example/retry-err", content=a_err)
    assert a_err.closes == 1

    # 3. Replaced stream whose close()/aclose() raises on happy-path swap is NOT
    #    closed a second time in the except BaseException handler.
    class _SyncSwapAuth(httpx.Auth):
        def auth_flow(
            self, request: httpx.Request
        ) -> typing.Generator[httpx.Request, httpx.Response, None]:
            resp = yield request
            assert resp.status_code == 401
            request.stream = httpx.ByteStream(b"replacement")
            yield request

    s_fail = _StrictOnceSyncStream(b"old", fail_on_first=True)
    with httpx.Client(transport=_SyncTransport(), auth=_SyncSwapAuth()) as sc:
        with pytest.raises(RuntimeError, match="sync close #1"):
            sc.post("https://a.example/swap-fail", content=s_fail)
    assert s_fail.closes == 1

    class _AsyncSwapAuth(httpx.Auth):
        async def async_auth_flow(
            self, request: httpx.Request
        ) -> typing.AsyncGenerator[httpx.Request, httpx.Response]:
            resp = yield request
            assert resp.status_code == 401
            request.stream = httpx.ByteStream(b"replacement")
            yield request

    a_fail = _StrictOnceAsyncStream(b"old", fail_on_first=True)
    async with httpx.AsyncClient(
        transport=_AsyncTransport(), auth=_AsyncSwapAuth()
    ) as ac:
        with pytest.raises(RuntimeError, match="async aclose #1"):
            await ac.post("https://a.example/swap-fail", content=a_fail)
    assert a_fail.closes == 1

    # 4. Two-step handshake auth: Turn 1 yields a separate token request, Turn 2
    #    reads initial_request (happy + error) -> initial_stream closed once.
    class _SyncHandshakeAuth(httpx.Auth):
        def __init__(self, *, fail_after_read: bool = False) -> None:
            self._fail_after_read = fail_after_read

        def auth_flow(
            self, request: httpx.Request
        ) -> typing.Generator[httpx.Request, httpx.Response, None]:
            yield httpx.Request("GET", "https://a.example/token")
            request.read()
            if self._fail_after_read:
                raise ValueError("sync handshake boom")
            yield request

    s_hs_ok = _StrictOnceSyncStream(b"hs-sync")
    with httpx.Client(transport=_SyncTransport(), auth=_SyncHandshakeAuth()) as sc:
        rs = sc.post("https://a.example/target", content=s_hs_ok)
        assert rs.status_code == 200
        assert rs.content == b"hs-sync"
    assert s_hs_ok.closes == 1

    s_hs_err = _StrictOnceSyncStream(b"hs-sync-err")
    with httpx.Client(
        transport=_SyncTransport(), auth=_SyncHandshakeAuth(fail_after_read=True)
    ) as sc:
        with pytest.raises(ValueError, match="sync handshake boom"):
            sc.post("https://a.example/target", content=s_hs_err)
    assert s_hs_err.closes == 1

    class _AsyncHandshakeAuth(httpx.Auth):
        def __init__(self, *, fail_after_read: bool = False) -> None:
            self._fail_after_read = fail_after_read

        async def async_auth_flow(
            self, request: httpx.Request
        ) -> typing.AsyncGenerator[httpx.Request, httpx.Response]:
            yield httpx.Request("GET", "https://a.example/token")
            await request.aread()
            if self._fail_after_read:
                raise ValueError("async handshake boom")
            yield request

    a_hs_ok = _StrictOnceAsyncStream(b"hs-async")
    async with httpx.AsyncClient(
        transport=_AsyncTransport(), auth=_AsyncHandshakeAuth()
    ) as ac:
        ra = await ac.post("https://a.example/target", content=a_hs_ok)
        assert ra.status_code == 200
        assert ra.content == b"hs-async"
    assert a_hs_ok.closes == 1

    a_hs_err = _StrictOnceAsyncStream(b"hs-async-err")
    async with httpx.AsyncClient(
        transport=_AsyncTransport(), auth=_AsyncHandshakeAuth(fail_after_read=True)
    ) as ac:
        with pytest.raises(ValueError, match="async handshake boom"):
            await ac.post("https://a.example/target", content=a_hs_err)
    assert a_hs_err.closes == 1


@pytest.mark.anyio
async def test_pr71d_finding3_request_hook_read_no_double_close() -> None:
    # 1. Sync hook reads body then raises -> stream closed once (not twice).
    s_hook = _StrictOnceSyncStream(b"hook-sync")

    def _sync_read_and_fail(request: httpx.Request) -> None:
        assert request.read() == b"hook-sync"
        raise ValueError("sync hook boom")

    with httpx.Client(
        transport=httpx.MockTransport(lambda r: httpx.Response(200)),
        event_hooks={"request": [_sync_read_and_fail]},
    ) as sc:
        with pytest.raises(ValueError, match="sync hook boom"):
            sc.post("https://a.example/hook-read", content=s_hook)
    assert s_hook.closes == 1

    # 2. Chained sync hooks: hook1 reads body, hook2 raises -> closed once.
    s_chain = _StrictOnceSyncStream(b"hook-chain")

    def _sync_read_only(request: httpx.Request) -> None:
        assert request.read() == b"hook-chain"

    def _sync_fail_only(request: httpx.Request) -> None:
        raise ValueError("sync hook2 boom")

    with httpx.Client(
        transport=httpx.MockTransport(lambda r: httpx.Response(200)),
        event_hooks={"request": [_sync_read_only, _sync_fail_only]},
    ) as sc:
        with pytest.raises(ValueError, match="sync hook2 boom"):
            sc.post("https://a.example/hook-chain", content=s_chain)
    assert s_chain.closes == 1

    # 3. Async hook awaits aread() then raises -> closed once (asyncio & Trio).
    a_hook = _StrictOnceAsyncStream(b"hook-async")

    async def _async_read_and_fail(request: httpx.Request) -> None:
        assert await request.aread() == b"hook-async"
        raise ValueError("async hook boom")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200)),
        event_hooks={"request": [_async_read_and_fail]},
    ) as ac:
        with pytest.raises(ValueError, match="async hook boom"):
            await ac.post("https://a.example/hook-read", content=a_hook)
    assert a_hook.closes == 1

    # 3b. Chained async hooks: hook1 reads body, hook2 raises -> closed once.
    a_chain = _StrictOnceAsyncStream(b"hook-achain")

    async def _async_read_only(request: httpx.Request) -> None:
        assert await request.aread() == b"hook-achain"

    async def _async_fail_only(request: httpx.Request) -> None:
        raise ValueError("async hook2 boom")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200)),
        event_hooks={"request": [_async_read_only, _async_fail_only]},
    ) as ac:
        with pytest.raises(ValueError, match="async hook2 boom"):
            await ac.post("https://a.example/hook-achain", content=a_chain)
    assert a_chain.closes == 1

    # 4. Async hook awaits aread() then gets cancelled -> closed once (asyncio & Trio).
    a_cancel = _StrictOnceAsyncStream(b"hook-cancel")

    async def _async_read_and_hang(request: httpx.Request) -> None:
        assert await request.aread() == b"hook-cancel"
        await anyio.sleep(10)  # pragma: no cover

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200)),
        event_hooks={"request": [_async_read_and_hang]},
    ) as ac:
        with anyio.move_on_after(0.02):
            await ac.post("https://a.example/hook-cancel", content=a_cancel)
    assert a_cancel.closes == 1


@pytest.mark.anyio
async def test_pr71d_finding4_asgi_local_protocol_error_closes_inner_iterators() -> (
    None
):
    class _OneShotAsyncIter:
        def __init__(self, *, suspend: bool = False) -> None:
            self._suspend = suspend
            self.aclosed = 0

        def __aiter__(self) -> _OneShotAsyncIter:
            return self  # pragma: no cover

        async def __anext__(self) -> bytes:
            raise StopAsyncIteration  # pragma: no cover

        async def aclose(self) -> None:
            if self._suspend:
                await anyio.sleep(0)
            self.aclosed += 1

    class _OneShotDualIter:
        def __init__(self) -> None:
            self.aclosed = 0

        def __iter__(self) -> _OneShotDualIter:
            return self  # pragma: no cover

        def __next__(self) -> bytes:
            raise StopIteration  # pragma: no cover

        def __aiter__(self) -> _OneShotDualIter:
            return self  # pragma: no cover

        async def __anext__(self) -> bytes:
            raise StopAsyncIteration  # pragma: no cover

        async def aclose(self) -> None:
            self.aclosed += 1

    class _ReusableDual:
        def __init__(self) -> None:
            self.aclosed = 0

        def __iter__(self) -> typing.Iterator[bytes]:
            yield b"r"  # pragma: no cover

        async def __aiter__(self) -> typing.AsyncIterator[bytes]:
            yield b"r"  # pragma: no cover

        async def aclose(self) -> None:
            self.aclosed += 1  # pragma: no cover

    class _OneShotNoAclose:
        def __aiter__(self) -> _OneShotNoAclose:
            return self  # pragma: no cover

        async def __anext__(self) -> bytes:
            raise StopAsyncIteration  # pragma: no cover

    class _OneShotNonCallableAclose:
        aclose = False

        def __aiter__(self) -> _OneShotNonCallableAclose:
            return self  # pragma: no cover

        async def __anext__(self) -> bytes:
            raise StopAsyncIteration  # pragma: no cover

    async def _app(
        scope: typing.MutableMapping[str, typing.Any],
        receive: typing.Callable[
            [], typing.Awaitable[typing.MutableMapping[str, typing.Any]]
        ],
        send: typing.Callable[
            [typing.MutableMapping[str, typing.Any]], typing.Awaitable[None]
        ],
    ) -> None:
        raise AssertionError("app should not be called")  # pragma: no cover

    dual_iter = _OneShotDualIter()
    async_iter = _OneShotAsyncIter()
    async_iter_cancelled = _OneShotAsyncIter(suspend=True)
    reusable = _ReusableDual()
    no_aclose = _OneShotNoAclose()
    non_callable_aclose = _OneShotNonCallableAclose()

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app)) as ac:
        for obj in (
            dual_iter,
            async_iter,
            reusable,
            no_aclose,
            non_callable_aclose,
        ):
            with pytest.raises(httpx.LocalProtocolError):
                await ac.post("http://test/", content=obj, headers={"Bad Header": "x"})

        # Even under an already-cancelled CancelScope, inner aclose is shielded.
        with anyio.CancelScope() as scope:
            scope.cancel()
            with pytest.raises(httpx.LocalProtocolError):
                await ac.post(
                    "http://test/",
                    content=async_iter_cancelled,
                    headers={"Bad Header": "x"},
                )

    assert dual_iter.aclosed == 1
    assert async_iter.aclosed == 1
    assert async_iter_cancelled.aclosed == 1
    assert reusable.aclosed == 0
