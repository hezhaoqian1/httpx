from __future__ import annotations

import asyncio
import contextlib
import time
import typing
import zlib
from types import TracebackType

import anyio
import httpcore
import pytest

import httpx
import httpx._models
from httpx._decoders import ByteChunker, DeflateDecoder, TextChunker
from httpx._transports.default import AsyncResponseStream, ResponseStream

# ---------------------------------------------------------------------------
# Stream & transport lifecycle trackers
# ---------------------------------------------------------------------------


class _StreamTracker:
    def __init__(self) -> None:
        self.created = 0
        self.closed = 0
        self.active: set[int] = set()

    def register(self, sid: int) -> None:
        self.created += 1
        self.active.add(sid)

    def mark_closed(self, sid: int) -> None:
        if sid in self.active:
            self.active.remove(sid)
            self.closed += 1

    @property
    def leaked(self) -> int:
        return len(self.active)


class _TrackedSyncStream(httpx.SyncByteStream):
    def __init__(self, chunks: list[bytes], tracker: _StreamTracker) -> None:
        self._chunks = chunks
        self._tracker = tracker
        self._tracker.register(id(self))

    def __iter__(self) -> typing.Iterator[bytes]:
        yield from self._chunks

    def close(self) -> None:
        self._tracker.mark_closed(id(self))


class _TrackedAsyncStream(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes], tracker: _StreamTracker) -> None:
        self._chunks = chunks
        self._tracker = tracker
        self._tracker.register(id(self))

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk

    async def aclose(self) -> None:
        self._tracker.mark_closed(id(self))


class _LifecycleSyncTransport(httpx.BaseTransport):
    def __init__(
        self,
        name: str,
        events: list[str],
        *,
        fail_enter: bool = False,
        fail_exit: bool = False,
        fail_close: bool = False,
    ) -> None:
        self._name = name
        self._events = events
        self._fail_enter = fail_enter
        self._fail_exit = fail_exit
        self._fail_close = fail_close

    def __enter__(self) -> _LifecycleSyncTransport:
        self._events.append(f"{self._name}:enter")
        if self._fail_enter:
            raise RuntimeError(f"{self._name} enter boom")
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None = None,
        exc_value: BaseException | None = None,
        traceback: TracebackType | None = None,
    ) -> None:
        self._events.append(f"{self._name}:exit")
        if self._fail_exit:
            raise RuntimeError(f"{self._name} exit boom")

    def close(self) -> None:
        self._events.append(f"{self._name}:close")
        if self._fail_close:
            raise RuntimeError(f"{self._name} close boom")

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        raise AssertionError("not called")  # pragma: no cover


class _LifecycleAsyncTransport(httpx.AsyncBaseTransport):
    def __init__(
        self,
        name: str,
        events: list[str],
        *,
        fail_enter: bool = False,
        fail_exit: bool = False,
        fail_close: bool = False,
    ) -> None:
        self._name = name
        self._events = events
        self._fail_enter = fail_enter
        self._fail_exit = fail_exit
        self._fail_close = fail_close

    async def __aenter__(self) -> _LifecycleAsyncTransport:
        self._events.append(f"{self._name}:enter")
        if self._fail_enter:
            raise RuntimeError(f"{self._name} enter boom")
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None = None,
        exc_value: BaseException | None = None,
        traceback: TracebackType | None = None,
    ) -> None:
        self._events.append(f"{self._name}:exit")
        if self._fail_exit:
            raise RuntimeError(f"{self._name} exit boom")

    async def aclose(self) -> None:
        self._events.append(f"{self._name}:close")
        if self._fail_close:
            raise RuntimeError(f"{self._name} close boom")

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        raise AssertionError("not called")  # pragma: no cover


# ---------------------------------------------------------------------------
# 1. _send_single_request Post-Transport Exception Stream Leak (Sync & Async)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr7_send_single_request_closes_stream_on_post_transport_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom_extract(_response: httpx.Response) -> None:
        raise RuntimeError("cookie extract boom")

    # Sync
    sync_tracker = _StreamTracker()
    sync_responses: list[httpx.Response] = []

    class _SyncTransport(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            resp = httpx.Response(
                200, stream=_TrackedSyncStream([b"hello"], sync_tracker)
            )
            sync_responses.append(resp)
            return resp

    with httpx.Client(transport=_SyncTransport()) as sync_client:
        monkeypatch.setattr(sync_client.cookies, "extract_cookies", boom_extract)
        with pytest.raises(RuntimeError, match="cookie extract boom"):
            sync_client.get("https://leak.test/sync")

    assert len(sync_responses) == 1
    assert sync_responses[0].is_closed is True
    assert sync_tracker.created == sync_tracker.closed == 1
    assert sync_tracker.leaked == 0

    # Async
    async_tracker = _StreamTracker()
    async_responses: list[httpx.Response] = []

    class _AsyncTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            resp = httpx.Response(
                200, stream=_TrackedAsyncStream([b"hello"], async_tracker)
            )
            async_responses.append(resp)
            return resp

    async with httpx.AsyncClient(transport=_AsyncTransport()) as async_client:
        monkeypatch.setattr(async_client.cookies, "extract_cookies", boom_extract)
        with pytest.raises(RuntimeError, match="cookie extract boom"):
            await async_client.get("https://leak.test/async")

    assert len(async_responses) == 1
    assert async_responses[0].is_closed is True
    assert async_tracker.created == async_tracker.closed == 1
    assert async_tracker.leaked == 0


# ---------------------------------------------------------------------------
# 2. _send_handling_auth Return-Window Leak on auth_flow.close() / aclose()
# ---------------------------------------------------------------------------


class _CancelledLikeError(BaseException):
    pass


class _ReturnWindowSyncFlow(typing.Generator[httpx.Request, httpx.Response, None]):
    """Yields one request, exits cleanly on send(), then raises inside close()."""

    def __init__(
        self,
        request: httpx.Request,
        exc_factory: typing.Callable[[], BaseException],
    ) -> None:
        self._request = request
        self._exc_factory = exc_factory
        self._sent = False

    def send(self, value: httpx.Response | None) -> httpx.Request:
        if not self._sent:
            self._sent = True
            return self._request
        raise StopIteration

    def throw(
        self,
        typ: typing.Any,
        val: typing.Any = None,
        tb: TracebackType | None = None,
    ) -> httpx.Request:
        raise AssertionError("throw not expected")  # pragma: no cover

    def close(self) -> None:
        raise self._exc_factory()


class _ReturnWindowAsyncFlow(typing.AsyncGenerator[httpx.Request, httpx.Response]):
    """Yields one request, exits cleanly on asend(), then raises inside aclose()."""

    def __init__(
        self,
        request: httpx.Request,
        exc_factory: typing.Callable[[], BaseException],
    ) -> None:
        self._request = request
        self._exc_factory = exc_factory
        self._sent = False

    async def asend(self, value: httpx.Response | None) -> httpx.Request:
        if not self._sent:
            self._sent = True
            return self._request
        raise StopAsyncIteration

    async def athrow(
        self,
        typ: typing.Any,
        val: typing.Any = None,
        tb: TracebackType | None = None,
    ) -> httpx.Request:
        raise AssertionError("athrow not expected")  # pragma: no cover

    async def aclose(self) -> None:
        raise self._exc_factory()


class _ExplodingFinallyAuth(httpx.Auth):
    def __init__(self, exc_factory: typing.Callable[[], BaseException]) -> None:
        self._exc_factory = exc_factory

    def sync_auth_flow(
        self, request: httpx.Request
    ) -> typing.Generator[httpx.Request, httpx.Response, None]:
        return _ReturnWindowSyncFlow(request, self._exc_factory)

    def async_auth_flow(
        self, request: httpx.Request
    ) -> typing.AsyncGenerator[httpx.Request, httpx.Response]:
        return _ReturnWindowAsyncFlow(request, self._exc_factory)


@pytest.mark.anyio
async def test_pr7_send_handling_auth_closes_response_when_auth_cleanup_raises() -> (
    None
):
    # Sync RuntimeError in auth_flow.close()
    sync_tracker = _StreamTracker()
    sync_resps: list[httpx.Response] = []

    class _SyncT(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            resp = httpx.Response(
                200, stream=_TrackedSyncStream([b"body"], sync_tracker)
            )
            sync_resps.append(resp)
            return resp

    with httpx.Client(
        transport=_SyncT(),
        auth=_ExplodingFinallyAuth(lambda: RuntimeError("cleanup boom")),
    ) as sync_client:
        with pytest.raises(RuntimeError, match="cleanup boom"):
            sync_client.get("https://auth-leak.test/sync")

    assert sync_resps[0].is_closed is True
    assert sync_tracker.created == sync_tracker.closed == 1
    assert sync_tracker.leaked == 0

    # Async RuntimeError and BaseException (cancellation-style) in auth_flow.aclose()
    for exc_cls in (RuntimeError, _CancelledLikeError):
        async_tracker = _StreamTracker()
        async_resps: list[httpx.Response] = []

        class _AsyncT(httpx.AsyncBaseTransport):
            def __init__(self, t: _StreamTracker, out: list[httpx.Response]) -> None:
                self._t = t
                self._out = out

            async def handle_async_request(
                self, request: httpx.Request
            ) -> httpx.Response:
                resp = httpx.Response(
                    200, stream=_TrackedAsyncStream([b"body"], self._t)
                )
                self._out.append(resp)
                return resp

        def _make_exc(cls: type[BaseException] = exc_cls) -> BaseException:
            return cls("async cleanup boom")

        async with httpx.AsyncClient(
            transport=_AsyncT(async_tracker, async_resps),
            auth=_ExplodingFinallyAuth(_make_exc),
        ) as async_client:
            with pytest.raises(exc_cls, match="async cleanup boom"):
                await async_client.get("https://auth-leak.test/async")

        assert async_resps[0].is_closed is True
        assert async_tracker.created == async_tracker.closed == 1
        assert async_tracker.leaked == 0


# ---------------------------------------------------------------------------
# 3. Multi-Mount Lifecycle Rollback & Resilient Close-All (Sync & Async)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr7_multi_mount_partial_enter_rollback_sync_and_async() -> None:
    # Sync: t1 (longer host -> higher priority -> enters before t2)
    sync_events: list[str] = []
    t0 = _LifecycleSyncTransport("t0", sync_events)
    t1 = _LifecycleSyncTransport("t1", sync_events)
    t2 = _LifecycleSyncTransport("t2", sync_events, fail_enter=True)
    sync_client = httpx.Client(
        transport=t0,
        mounts={"http://longer-first.test": t1, "http://b.test": t2},
    )
    with pytest.raises(RuntimeError, match="t2 enter boom"):
        with sync_client:
            raise AssertionError("should not enter body")  # pragma: no cover

    assert sync_events == ["t0:enter", "t1:enter", "t2:enter", "t1:exit", "t0:exit"]
    assert sync_client.is_closed is True
    with pytest.raises(RuntimeError, match="closed"):
        sync_client.get("http://longer-first.test/")

    # Async
    async_events: list[str] = []
    at0 = _LifecycleAsyncTransport("t0", async_events)
    at1 = _LifecycleAsyncTransport("t1", async_events)
    at2 = _LifecycleAsyncTransport("t2", async_events, fail_enter=True)
    async_client = httpx.AsyncClient(
        transport=at0,
        mounts={"http://longer-first.test": at1, "http://b.test": at2},
    )
    with pytest.raises(RuntimeError, match="t2 enter boom"):
        async with async_client:
            raise AssertionError("should not enter body")  # pragma: no cover

    assert async_events == ["t0:enter", "t1:enter", "t2:enter", "t1:exit", "t0:exit"]
    assert async_client.is_closed is True
    with pytest.raises(RuntimeError, match="closed"):
        await async_client.get("http://longer-first.test/")

    # Partial rollback when an unwound mount ALSO raises in __exit__/__aexit__:
    # earlier transports MUST still unwind and the original enter error MUST propagate.
    sync_unwind_events: list[str] = []
    ut0 = _LifecycleSyncTransport("t0", sync_unwind_events)
    ut1 = _LifecycleSyncTransport("t1", sync_unwind_events, fail_exit=True)
    ut2 = _LifecycleSyncTransport("t2", sync_unwind_events, fail_enter=True)
    with pytest.raises(RuntimeError, match="t2 enter boom"):
        with httpx.Client(
            transport=ut0,
            mounts={"http://longer-first.test": ut1, "http://b.test": ut2},
        ):
            raise AssertionError("should not enter body")  # pragma: no cover
    assert sync_unwind_events == [
        "t0:enter",
        "t1:enter",
        "t2:enter",
        "t1:exit",
        "t0:exit",
    ]

    async_unwind_events: list[str] = []
    aut0 = _LifecycleAsyncTransport("t0", async_unwind_events)
    aut1 = _LifecycleAsyncTransport("t1", async_unwind_events, fail_exit=True)
    aut2 = _LifecycleAsyncTransport("t2", async_unwind_events, fail_enter=True)
    with pytest.raises(RuntimeError, match="t2 enter boom"):
        async with httpx.AsyncClient(
            transport=aut0,
            mounts={"http://longer-first.test": aut1, "http://b.test": aut2},
        ):
            raise AssertionError("should not enter body")  # pragma: no cover
    assert async_unwind_events == [
        "t0:enter",
        "t1:enter",
        "t2:enter",
        "t1:exit",
        "t0:exit",
    ]


@pytest.mark.anyio
async def test_pr7_multi_mount_resilient_close_and_exit_sync_and_async() -> None:
    # Sync close() when primary transport raises: mounts MUST still close
    sync_close_events: list[str] = []
    sc = httpx.Client(
        transport=_LifecycleSyncTransport("t0", sync_close_events, fail_close=True),
        mounts={
            "http://a.test": _LifecycleSyncTransport("t1", sync_close_events),
            "http://b.test": _LifecycleSyncTransport("t2", sync_close_events),
        },
    )
    with pytest.raises(RuntimeError, match="t0 close boom"):
        sc.close()
    assert sc.is_closed is True
    assert set(sync_close_events) == {"t0:close", "t1:close", "t2:close"}

    # Sync __exit__() when primary transport raises: mounts MUST still exit
    sync_exit_events: list[str] = []
    sc_ctx = httpx.Client(
        transport=_LifecycleSyncTransport("t0", sync_exit_events, fail_exit=True),
        mounts={
            "http://a.test": _LifecycleSyncTransport("t1", sync_exit_events),
            "http://b.test": _LifecycleSyncTransport("t2", sync_exit_events),
        },
    )
    with pytest.raises(RuntimeError, match="t0 exit boom"):
        with sc_ctx:
            pass
    assert sc_ctx.is_closed is True
    assert {"t0:exit", "t1:exit", "t2:exit"}.issubset(sync_exit_events)

    # Async aclose() when primary transport raises: mounts MUST still aclose
    async_close_events: list[str] = []
    ac = httpx.AsyncClient(
        transport=_LifecycleAsyncTransport("t0", async_close_events, fail_close=True),
        mounts={
            "http://a.test": _LifecycleAsyncTransport("t1", async_close_events),
            "http://b.test": _LifecycleAsyncTransport("t2", async_close_events),
        },
    )
    with pytest.raises(RuntimeError, match="t0 close boom"):
        await ac.aclose()
    assert ac.is_closed is True
    assert set(async_close_events) == {"t0:close", "t1:close", "t2:close"}

    # Async __aexit__() when primary transport raises: mounts MUST still aexit
    async_exit_events: list[str] = []
    ac_ctx = httpx.AsyncClient(
        transport=_LifecycleAsyncTransport("t0", async_exit_events, fail_exit=True),
        mounts={
            "http://a.test": _LifecycleAsyncTransport("t1", async_exit_events),
            "http://b.test": _LifecycleAsyncTransport("t2", async_exit_events),
        },
    )
    with pytest.raises(RuntimeError, match="t0 exit boom"):
        async with ac_ctx:
            pass
    assert ac_ctx.is_closed is True
    assert {"t0:exit", "t1:exit", "t2:exit"}.issubset(async_exit_events)


# ---------------------------------------------------------------------------
# 4. Auth.sync_auth_flow / async_auth_flow Deterministic Inner Cleanup
# ---------------------------------------------------------------------------


class _FinallyTrackingAuth(httpx.Auth):
    requires_response_body = True

    def __init__(self) -> None:
        self.cleaned: list[bool] = []

    def auth_flow(
        self, request: httpx.Request
    ) -> typing.Generator[httpx.Request, httpx.Response, None]:
        try:
            yield request
        finally:
            self.cleaned.append(True)


class _FailingSyncBodyStream(httpx.SyncByteStream):
    def __iter__(self) -> typing.Iterator[bytes]:
        raise httpx.ReadError("body read boom")
        yield b""  # pragma: no cover


class _FailingAsyncBodyStream(httpx.AsyncByteStream):
    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        raise httpx.ReadError("async body read boom")
        yield b""  # pragma: no cover


@pytest.mark.anyio
async def test_pr7_auth_inner_generator_closed_deterministically_on_error() -> None:
    class _SyncFailTransport(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, stream=_FailingSyncBodyStream())

    class _AsyncFailTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, stream=_FailingAsyncBodyStream())

    # Sync: exc_info holds traceback frame of sync_auth_flow; inner auth_flow MUST
    # still be closed deterministically before exc_info is garbage-collected.
    sync_auth = _FinallyTrackingAuth()
    with httpx.Client(transport=_SyncFailTransport(), auth=sync_auth) as sync_client:
        with pytest.raises(httpx.ReadError) as sync_exc_info:
            sync_client.get("https://cleanup.test/sync")
        assert sync_exc_info.value is not None
        assert sync_auth.cleaned == [True]

    # Async: exc_info holds traceback frame of async_auth_flow; inner auth_flow MUST
    # still be closed deterministically before exc_info is garbage-collected.
    async_auth = _FinallyTrackingAuth()
    async with httpx.AsyncClient(
        transport=_AsyncFailTransport(), auth=async_auth
    ) as async_client:
        with pytest.raises(httpx.ReadError) as async_exc_info:
            await async_client.get("https://cleanup.test/async")
        assert async_exc_info.value is not None
        assert async_auth.cleaned == [True]


# ---------------------------------------------------------------------------
# 5. max_redirects=0 + DigestAuth & 302 -> 401 -> 200 Complete History
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr7_max_redirects_zero_allows_digest_401_and_blocks_real_302() -> None:
    def auth_handler(request: httpx.Request) -> httpx.Response:
        if request.headers.get("Authorization", "").startswith("Digest "):
            return httpx.Response(200, text="authed")
        return httpx.Response(
            401,
            headers={"WWW-Authenticate": 'Digest realm="r", nonce="n1", qop="auth"'},
        )

    def redir_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "/next"})

    # Sync: 401 -> 200 succeeds with max_redirects=0; 302 raises TooManyRedirects
    with httpx.Client(
        transport=httpx.MockTransport(auth_handler),
        auth=httpx.DigestAuth("u", "p"),
        max_redirects=0,
    ) as sync_client:
        sr = sync_client.get("https://maxr.test/secret")
    assert sr.status_code == 200
    assert sr.text == "authed"
    assert [h.status_code for h in sr.history] == [401]

    with httpx.Client(
        transport=httpx.MockTransport(redir_handler),
        follow_redirects=True,
        max_redirects=0,
    ) as sync_redir:
        with pytest.raises(httpx.TooManyRedirects):
            sync_redir.get("https://maxr.test/bounce")

    # Async: 401 -> 200 succeeds with max_redirects=0; 302 raises TooManyRedirects
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(auth_handler),
        auth=httpx.DigestAuth("u", "p"),
        max_redirects=0,
    ) as async_client:
        ar = await async_client.get("https://maxr.test/secret")
    assert ar.status_code == 200
    assert ar.text == "authed"
    assert [h.status_code for h in ar.history] == [401]

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(redir_handler),
        follow_redirects=True,
        max_redirects=0,
    ) as async_redir:
        with pytest.raises(httpx.TooManyRedirects):
            await async_redir.get("https://maxr.test/bounce")


@pytest.mark.anyio
async def test_pr7_redirect_then_401_preserves_full_ordered_history() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/start":
            return httpx.Response(302, headers={"Location": "/protected"})
        if request.headers.get("Authorization", "").startswith("Digest "):
            return httpx.Response(200, text="done")
        return httpx.Response(
            401,
            headers={"WWW-Authenticate": 'Digest realm="r", nonce="n2", qop="auth"'},
        )

    with httpx.Client(
        transport=httpx.MockTransport(handler),
        auth=httpx.DigestAuth("u", "p"),
        follow_redirects=True,
    ) as sync_client:
        sr = sync_client.get("https://hist.test/start")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        auth=httpx.DigestAuth("u", "p"),
        follow_redirects=True,
    ) as async_client:
        ar = await async_client.get("https://hist.test/start")

    expected = [
        (302, "https://hist.test/start"),
        (401, "https://hist.test/protected"),
    ]
    assert sr.status_code == ar.status_code == 200
    assert [(h.status_code, str(h.url)) for h in sr.history] == expected
    assert [(h.status_code, str(h.url)) for h in ar.history] == expected


# ---------------------------------------------------------------------------
# 6. Transport & ResponseStream close() / aclose() Exception Mapping
# ---------------------------------------------------------------------------


class _FailingSyncPool:
    def __enter__(self) -> _FailingSyncPool:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None = None,
        exc_value: BaseException | None = None,
        traceback: TracebackType | None = None,
    ) -> None:
        raise httpcore.NetworkError("pool exit fail")

    def close(self) -> None:
        raise httpcore.NetworkError("pool close fail")


class _FailingAsyncPool:
    async def __aenter__(self) -> _FailingAsyncPool:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None = None,
        exc_value: BaseException | None = None,
        traceback: TracebackType | None = None,
    ) -> None:
        raise httpcore.NetworkError("async pool exit fail")

    async def aclose(self) -> None:
        raise httpcore.NetworkError("async pool close fail")


class _FailingSyncHttpcoreStream:
    def __iter__(self) -> typing.Iterator[bytes]:
        raise AssertionError("not iterated")  # pragma: no cover
        yield b""  # pragma: no cover

    def close(self) -> None:
        raise httpcore.ReadError("stream close fail")


class _FailingAsyncHttpcoreStream:
    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        raise AssertionError("not iterated")  # pragma: no cover
        yield b""  # pragma: no cover

    async def aclose(self) -> None:
        raise httpcore.ReadError("async stream close fail")


@pytest.mark.anyio
async def test_pr7_transport_and_response_stream_close_maps_httpcore_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # HTTPTransport.close() & __exit__()
    sync_transport = httpx.HTTPTransport()
    sync_transport.close()
    monkeypatch.setattr(sync_transport, "_pool", _FailingSyncPool())
    with pytest.raises(httpx.NetworkError, match="pool close fail"):
        sync_transport.close()
    with pytest.raises(httpx.NetworkError, match="pool exit fail"):
        with sync_transport:
            pass

    # AsyncHTTPTransport.aclose() & __aexit__()
    async_transport = httpx.AsyncHTTPTransport()
    await async_transport.aclose()
    monkeypatch.setattr(async_transport, "_pool", _FailingAsyncPool())
    with pytest.raises(httpx.NetworkError, match="async pool close fail"):
        await async_transport.aclose()
    with pytest.raises(httpx.NetworkError, match="async pool exit fail"):
        async with async_transport:
            pass

    # ResponseStream.close()
    sync_stream = ResponseStream(_FailingSyncHttpcoreStream())
    with pytest.raises(httpx.ReadError, match="stream close fail"):
        sync_stream.close()

    # AsyncResponseStream.aclose()
    async_stream = AsyncResponseStream(_FailingAsyncHttpcoreStream())
    with pytest.raises(httpx.ReadError, match="async stream close fail"):
        await async_stream.aclose()


# ---------------------------------------------------------------------------
# 7. DeflateDecoder 0/1-Byte First-Chunk Raw-Deflate & chunk_size <= 0
# ---------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("split_mode", ["leading-empty", "one-byte-first"])
async def test_pr7_deflate_decoder_raw_deflate_zero_and_one_byte_first_chunk(
    split_mode: str,
) -> None:
    # Byte 0 of this raw-deflate payload is buffered by zlib's header check.
    plain = (
        "line-alpha-café-日本語-🚀\r\n"
        "line-beta-naïve-über-✓\n"
        "line-gamma-0123456789abcdef\r\n"
    ).encode("utf-8") * 60
    comp = zlib.compressobj(level=6, wbits=-zlib.MAX_WBITS)
    raw_deflate = comp.compress(plain) + comp.flush()

    if split_mode == "leading-empty":
        wire_chunks = [b"", raw_deflate[:32], raw_deflate[32:]]
    else:
        wire_chunks = [raw_deflate[:1], raw_deflate[1:64], raw_deflate[64:]]

    # Direct DeflateDecoder check (exercises leading b"" before ByteChunker filtering)
    direct_decoder = DeflateDecoder()
    direct_out = (
        b"".join(direct_decoder.decode(c) for c in wire_chunks) + direct_decoder.flush()
    )
    assert direct_out == plain

    sync_tracker = _StreamTracker()

    class _SyncDeflateTransport(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"Content-Encoding": "deflate"},
                stream=_TrackedSyncStream(wire_chunks, sync_tracker),
            )

    async_tracker = _StreamTracker()

    class _AsyncDeflateTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"Content-Encoding": "deflate"},
                stream=_TrackedAsyncStream(wire_chunks, async_tracker),
            )

    with httpx.Client(transport=_SyncDeflateTransport()) as sync_client:
        sr_buf = sync_client.get("https://deflate.test/buf")
        with sync_client.stream("GET", "https://deflate.test/stream") as sr_stream:
            sync_streamed = b"".join(sr_stream.iter_bytes())

    async with httpx.AsyncClient(transport=_AsyncDeflateTransport()) as async_client:
        ar_buf = await async_client.get("https://deflate.test/buf")
        async with async_client.stream(
            "GET", "https://deflate.test/stream"
        ) as ar_stream:
            async_streamed = b"".join([c async for c in ar_stream.aiter_bytes()])

    assert sr_buf.content == ar_buf.content == plain
    assert sync_streamed == async_streamed == plain
    assert sync_tracker.leaked == async_tracker.leaked == 0
    assert sync_tracker.created == sync_tracker.closed == 2
    assert async_tracker.created == async_tracker.closed == 2


def test_pr7_deflate_decoder_empty_and_single_byte_flush() -> None:
    empty_dec = DeflateDecoder()
    assert empty_dec.decode(b"") == b""
    assert empty_dec.flush() == b""

    one_byte_dec = DeflateDecoder()
    assert one_byte_dec.decode(b"\x03") == b""
    with pytest.raises(httpx.DecodingError):
        one_byte_dec.flush()

    bad_split_dec = DeflateDecoder()
    assert bad_split_dec.decode(b"\xff") == b""
    with pytest.raises(httpx.DecodingError):
        bad_split_dec.decode(b"\xff")


@pytest.mark.anyio
@pytest.mark.parametrize("bad_chunk_size", [0, -1])
async def test_pr7_chunk_size_non_positive_raises_value_error(
    bad_chunk_size: int,
) -> None:
    with pytest.raises(ValueError):
        ByteChunker(chunk_size=bad_chunk_size)
    with pytest.raises(ValueError):
        TextChunker(chunk_size=bad_chunk_size)

    # Buffered Response
    buf_resp = httpx.Response(200, content=b"abcdef")
    with pytest.raises(ValueError):
        list(buf_resp.iter_bytes(chunk_size=bad_chunk_size))
    with pytest.raises(ValueError):
        _ = [c async for c in buf_resp.aiter_bytes(chunk_size=bad_chunk_size)]
    with pytest.raises(ValueError):
        list(buf_resp.iter_text(chunk_size=bad_chunk_size))
    with pytest.raises(ValueError):
        _ = [c async for c in buf_resp.aiter_text(chunk_size=bad_chunk_size)]

    # Streamed Sync & Async Responses
    sync_tracker = _StreamTracker()
    for method_name in ("iter_raw", "iter_bytes", "iter_text"):
        s_resp = httpx.Response(
            200, stream=_TrackedSyncStream([b"abcdef"], sync_tracker)
        )
        with pytest.raises(ValueError):
            list(getattr(s_resp, method_name)(chunk_size=bad_chunk_size))
        s_resp.close()
    assert sync_tracker.leaked == 0

    async_tracker = _StreamTracker()
    for method_name in ("aiter_raw", "aiter_bytes", "aiter_text"):
        a_resp = httpx.Response(
            200, stream=_TrackedAsyncStream([b"abcdef"], async_tracker)
        )
        with pytest.raises(ValueError):
            _ = [
                c async for c in getattr(a_resp, method_name)(chunk_size=bad_chunk_size)
            ]
        await a_resp.aclose()
    assert async_tracker.leaked == 0

    # Empty buffered response with chunk_size=None still yields []
    empty_resp = httpx.Response(200, content=b"")
    assert list(empty_resp.iter_bytes(chunk_size=None)) == []
    assert [c async for c in empty_resp.aiter_bytes(chunk_size=None)] == []


# ---------------------------------------------------------------------------
# 8. PR-7 v2 Red-Team Regressions: Iterator Cleanup, Shielded Cancel & Multi-Hop
# ---------------------------------------------------------------------------


class _FailOnSecondChunkSyncStream(httpx.SyncByteStream):
    def __init__(self, tracker: _StreamTracker) -> None:
        self._tracker = tracker
        self._tracker.register(id(self))

    def __iter__(self) -> typing.Iterator[bytes]:
        yield b"chunk-1"
        raise httpx.ReadError("sync mid-stream fail")

    def close(self) -> None:
        self._tracker.mark_closed(id(self))


class _FailOnSecondChunkAsyncStream(httpx.AsyncByteStream):
    def __init__(self, tracker: _StreamTracker) -> None:
        self._tracker = tracker
        self._tracker.register(id(self))

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        yield b"chunk-1"
        raise httpx.ReadError("async mid-stream fail")

    async def aclose(self) -> None:
        self._tracker.mark_closed(id(self))


@pytest.mark.anyio
async def test_pr7_response_iterators_close_stream_on_error_and_early_break() -> None:
    corrupt_gzip = [b"\x1f\x8b\x08\x00not-valid-gzip"]
    multi_lines = [b"line-1\n", b"line-2\n", b"line-3\n"]

    # Sync: corrupt-gzip read() & iter_bytes(), ReadError iter_raw(), early break
    st = _StreamTracker()

    r_read = httpx.Response(
        200,
        headers={"Content-Encoding": "gzip"},
        stream=_TrackedSyncStream(corrupt_gzip, st),
    )
    with pytest.raises(httpx.DecodingError):
        r_read.read()
    assert r_read.is_closed is True

    r_bytes = httpx.Response(
        200,
        headers={"Content-Encoding": "gzip"},
        stream=_TrackedSyncStream(corrupt_gzip, st),
    )
    with pytest.raises(httpx.DecodingError):
        list(r_bytes.iter_bytes())
    assert r_bytes.is_closed is True

    r_raw = httpx.Response(200, stream=_FailOnSecondChunkSyncStream(st))
    with pytest.raises(httpx.ReadError):
        list(r_raw.iter_raw())
    assert r_raw.is_closed is True

    r_break_b = httpx.Response(200, stream=_TrackedSyncStream(multi_lines, st))
    raw_it_b = r_break_b.iter_bytes()
    assert isinstance(raw_it_b, typing.Generator)
    with contextlib.closing(raw_it_b) as it_b:
        assert next(it_b) == b"line-1\n"
    assert r_break_b.is_closed is True

    r_break_l = httpx.Response(200, stream=_TrackedSyncStream(multi_lines, st))
    raw_it_l = r_break_l.iter_lines()
    assert isinstance(raw_it_l, typing.Generator)
    with contextlib.closing(raw_it_l) as it_l:
        assert next(it_l) == "line-1"
    assert r_break_l.is_closed is True

    assert st.leaked == 0
    assert st.created == st.closed == 5

    # Async: corrupt-gzip aread() & aiter_bytes(), ReadError aiter_raw(), early break
    at = _StreamTracker()

    ar_read = httpx.Response(
        200,
        headers={"Content-Encoding": "gzip"},
        stream=_TrackedAsyncStream(corrupt_gzip, at),
    )
    with pytest.raises(httpx.DecodingError):
        await ar_read.aread()
    assert ar_read.is_closed is True

    ar_bytes = httpx.Response(
        200,
        headers={"Content-Encoding": "gzip"},
        stream=_TrackedAsyncStream(corrupt_gzip, at),
    )
    with pytest.raises(httpx.DecodingError):
        _ = [c async for c in ar_bytes.aiter_bytes()]
    assert ar_bytes.is_closed is True

    ar_raw = httpx.Response(200, stream=_FailOnSecondChunkAsyncStream(at))
    with pytest.raises(httpx.ReadError):
        _ = [c async for c in ar_raw.aiter_raw()]
    assert ar_raw.is_closed is True

    ar_break_b = httpx.Response(200, stream=_TrackedAsyncStream(multi_lines, at))
    raw_ait_b = ar_break_b.aiter_bytes()
    assert isinstance(raw_ait_b, typing.AsyncGenerator)
    async with contextlib.aclosing(raw_ait_b) as ait_b:
        assert await ait_b.__anext__() == b"line-1\n"
    assert ar_break_b.is_closed is True

    ar_break_l = httpx.Response(200, stream=_TrackedAsyncStream(multi_lines, at))
    raw_ait_l = ar_break_l.aiter_lines()
    assert isinstance(raw_ait_l, typing.AsyncGenerator)
    async with contextlib.aclosing(raw_ait_l) as ait_l:
        assert await ait_l.__anext__() == "line-1"
    assert ar_break_l.is_closed is True

    assert at.leaked == 0
    assert at.created == at.closed == 5


class _CheckpointAsyncStream(httpx.AsyncByteStream):
    """Stream whose aclose() runs an async checkpoint (tests trio.Cancelled)."""

    def __init__(self, tracker: _StreamTracker) -> None:
        self._tracker = tracker
        self._tracker.register(id(self))

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        yield b"chunk-1"
        await anyio.sleep(10.0)
        yield b"unreachable"  # pragma: no cover

    async def aclose(self) -> None:
        await anyio.lowlevel.checkpoint()
        self._tracker.mark_closed(id(self))


class _CheckpointAsyncTransport(httpx.AsyncBaseTransport):
    def __init__(
        self,
        name: str,
        exits: list[str],
        tracker: _StreamTracker | None = None,
    ) -> None:
        self._name = name
        self._exits = exits
        self._tracker = tracker

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        assert self._tracker is not None
        return httpx.Response(200, stream=_CheckpointAsyncStream(self._tracker))

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None = None,
        exc_value: BaseException | None = None,
        traceback: TracebackType | None = None,
    ) -> None:
        await anyio.lowlevel.checkpoint()
        self._exits.append(f"{self._name}:aexit")


@pytest.mark.anyio
async def test_pr7_shielded_cancel_teardown_completes_stream_and_mounts() -> None:
    """Under active CancelScope cancel (asyncio & trio), teardown MUST complete."""
    tracker = _StreamTracker()
    exits: list[str] = []
    t0 = _CheckpointAsyncTransport("t0", exits)
    t1 = _CheckpointAsyncTransport("t1", exits, tracker=tracker)
    t2 = _CheckpointAsyncTransport("t2", exits)

    captured_resp: list[httpx.Response] = []
    with anyio.CancelScope() as scope:
        async with httpx.AsyncClient(
            transport=t0,
            mounts={"http://a.test": t1, "http://b.test": t2},
        ) as client:
            async with client.stream("GET", "http://a.test/stream") as resp:
                captured_resp.append(resp)
                raw_ait = resp.aiter_bytes()
                assert isinstance(raw_ait, typing.AsyncGenerator)
                async with contextlib.aclosing(raw_ait) as ait:
                    assert await ait.__anext__() == b"chunk-1"
                    scope.cancel()
                    await ait.__anext__()

    assert scope.cancelled_caught is True
    assert len(captured_resp) == 1
    assert captured_resp[0].is_closed is True
    assert tracker.created == tracker.closed == 1
    assert tracker.leaked == 0
    assert set(exits) == {"t0:aexit", "t1:aexit", "t2:aexit"}


@pytest.mark.anyio
async def test_pr7_bounded_shield_prevents_hang_on_stuck_aclose_and_aexit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bounded shield MUST cap stuck stream.aclose() and transport.__aexit__()."""
    monkeypatch.setattr(httpx._models, "_SHIELDED_CLOSE_TIMEOUT", 0.05)

    events: list[str] = []

    class _StuckCloseAsyncStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> typing.AsyncIterator[bytes]:
            yield b"first-chunk"
            await anyio.sleep(60.0)
            yield b"unreachable"  # pragma: no cover

        async def aclose(self) -> None:
            events.append("stream:aclose:start")
            await anyio.sleep(60.0)
            events.append("stream:aclose:done")  # pragma: no cover

    class _StuckExitAsyncTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, stream=_StuckCloseAsyncStream())

        async def __aexit__(
            self,
            exc_type: type[BaseException] | None = None,
            exc_value: BaseException | None = None,
            traceback: TracebackType | None = None,
        ) -> None:
            events.append("stuck:aexit:start")
            await anyio.sleep(60.0)
            events.append("stuck:aexit:done")  # pragma: no cover

    healthy_root = _CheckpointAsyncTransport("healthy_root", events)
    stuck_mount = _StuckExitAsyncTransport()
    healthy_sibling = _CheckpointAsyncTransport("healthy_sibling", events)

    t0 = time.monotonic()
    with anyio.CancelScope() as scope:
        async with httpx.AsyncClient(
            transport=healthy_root,
            mounts={
                "http://stuck.test": stuck_mount,
                "http://healthy.test": healthy_sibling,
            },
        ) as client:
            async with client.stream("GET", "http://stuck.test/hang") as resp:
                raw_ait = resp.aiter_bytes()
                assert isinstance(raw_ait, typing.AsyncGenerator)
                async with contextlib.aclosing(raw_ait) as ait:
                    assert await ait.__anext__() == b"first-chunk"
                    scope.cancel()
                    await ait.__anext__()
    elapsed = time.monotonic() - t0

    assert scope.cancelled_caught is True
    assert elapsed < 0.5
    assert "stream:aclose:start" in events
    assert "stuck:aexit:start" in events
    assert "stream:aclose:done" not in events
    assert "stuck:aexit:done" not in events
    assert "healthy_root:aexit" in events
    assert "healthy_sibling:aexit" in events


def test_pr7_response_aclose_works_under_plain_asyncio_run() -> None:
    tracker = _StreamTracker()

    class _PlainAsyncStream(httpx.AsyncByteStream):
        def __init__(self) -> None:
            tracker.register(id(self))

        async def __aiter__(self) -> typing.AsyncIterator[bytes]:
            yield b"hi"  # pragma: no cover

        async def aclose(self) -> None:
            await asyncio.sleep(0)
            tracker.mark_closed(id(self))

    async def _run() -> bool:
        resp = httpx.Response(200, stream=_PlainAsyncStream())
        await resp.aclose()
        return resp.is_closed

    assert asyncio.run(_run()) is True
    assert tracker.created == tracker.closed == 1
    assert tracker.leaked == 0


@pytest.mark.anyio
async def test_pr7_multi_hop_redirect_auth_redirect_max_redirects_and_history() -> None:
    """302 -> 401 -> 302 -> 200 checks max_redirects=1 vs 2 & independent history."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/step1":
            return httpx.Response(302, headers={"Location": "/step2"})
        if request.url.path == "/step2":
            if request.headers.get("Authorization", "").startswith("Digest "):
                return httpx.Response(302, headers={"Location": "/step3"})
            return httpx.Response(
                401,
                headers={
                    "WWW-Authenticate": 'Digest realm="r", nonce="n3", qop="auth"'
                },
            )
        return httpx.Response(200, text="final-step3")

    expected_chain = [
        (302, "https://chain.test/step1"),
        (401, "https://chain.test/step2"),
        (302, "https://chain.test/step2"),
    ]

    # Sync: max_redirects=1 fails; max_redirects=2 succeeds with independent histories
    with httpx.Client(
        transport=httpx.MockTransport(handler),
        auth=httpx.DigestAuth("u", "p"),
        follow_redirects=True,
        max_redirects=1,
    ) as sc1:
        with pytest.raises(httpx.TooManyRedirects):
            sc1.get("https://chain.test/step1")

    with httpx.Client(
        transport=httpx.MockTransport(handler),
        auth=httpx.DigestAuth("u", "p"),
        follow_redirects=True,
        max_redirects=2,
    ) as sc2:
        sr = sc2.get("https://chain.test/step1")

    assert sr.status_code == 200
    assert sr.text == "final-step3"
    assert [(h.status_code, str(h.url)) for h in sr.history] == expected_chain
    assert [len(h.history) for h in sr.history] == [0, 1, 2]
    assert sr.history[1].history is not sr.history[2].history

    # Async: max_redirects=1 fails; max_redirects=2 succeeds with independent histories
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        auth=httpx.DigestAuth("u", "p"),
        follow_redirects=True,
        max_redirects=1,
    ) as ac1:
        with pytest.raises(httpx.TooManyRedirects):
            await ac1.get("https://chain.test/step1")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        auth=httpx.DigestAuth("u", "p"),
        follow_redirects=True,
        max_redirects=2,
    ) as ac2:
        ar = await ac2.get("https://chain.test/step1")

    assert ar.status_code == 200
    assert ar.text == "final-step3"
    assert [(h.status_code, str(h.url)) for h in ar.history] == expected_chain
    assert [len(h.history) for h in ar.history] == [0, 1, 2]
    assert ar.history[1].history is not ar.history[2].history
