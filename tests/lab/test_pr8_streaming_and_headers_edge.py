from __future__ import annotations

import typing

import anyio
import pytest

import httpx

# ---------------------------------------------------------------------------
# 1. Response.encoding Premature Caching Before Body Read (Sync & Async)
# ---------------------------------------------------------------------------


class _SyncChunksStream(httpx.SyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    def __iter__(self) -> typing.Iterator[bytes]:
        yield from self._chunks


class _AsyncChunksStream(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk


@pytest.mark.anyio
async def test_pr8_response_encoding_not_prematurely_cached_before_read() -> None:
    latin1_bytes = b"caf\xe9"

    def detect_encoding(data: bytes) -> str:
        assert data == latin1_bytes
        return "iso-8859-1"

    class _SyncLatin1Transport(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"Content-Type": "text/plain"},
                stream=_SyncChunksStream([latin1_bytes]),
            )

    class _AsyncLatin1Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"Content-Type": "text/plain"},
                stream=_AsyncChunksStream([latin1_bytes]),
            )

    # Sync: streaming inspection before read() AND response hook before read()
    sync_hook_seen: list[str | None] = []

    def sync_hook(resp: httpx.Response) -> None:
        sync_hook_seen.append(resp.encoding)

    with httpx.Client(
        transport=_SyncLatin1Transport(),
        default_encoding=detect_encoding,
        event_hooks={"response": [sync_hook]},
    ) as sync_client:
        with sync_client.stream("GET", "https://enc.test/stream") as sr_stream:
            assert sr_stream.encoding == "utf-8"
            sr_stream.read()
            assert sr_stream.encoding == "iso-8859-1"
            assert sr_stream.text == "café"

        sr_buf = sync_client.get("https://enc.test/buffered")
        assert sr_buf.encoding == "iso-8859-1"
        assert sr_buf.text == "café"

    assert sync_hook_seen == ["utf-8", "utf-8"]

    # Async: streaming inspection before aread() AND response hook before aread()
    async_hook_seen: list[str | None] = []

    async def async_hook(resp: httpx.Response) -> None:
        async_hook_seen.append(resp.encoding)

    async with httpx.AsyncClient(
        transport=_AsyncLatin1Transport(),
        default_encoding=detect_encoding,
        event_hooks={"response": [async_hook]},
    ) as async_client:
        async with async_client.stream("GET", "https://enc.test/stream") as ar_stream:
            assert ar_stream.encoding == "utf-8"
            await ar_stream.aread()
            assert ar_stream.encoding == "iso-8859-1"
            assert ar_stream.text == "café"

        ar_buf = await async_client.get("https://enc.test/buffered")
        assert ar_buf.encoding == "iso-8859-1"
        assert ar_buf.text == "café"

    assert async_hook_seen == ["utf-8", "utf-8"]


# ---------------------------------------------------------------------------
# 2. ASGITransport Early-Return Request Stream Cleanup (asyncio & trio)
# ---------------------------------------------------------------------------


class _ClosableAsyncIterStream:
    """AsyncIterable/Iterator with explicit aclose() for zero-read ASGI early return."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks
        self.closed = False

    def __aiter__(self) -> _ClosableAsyncIterStream:
        return self  # pragma: no cover

    async def __anext__(self) -> bytes:
        raise AssertionError("not consumed on zero-read 413")  # pragma: no cover

    async def aclose(self) -> None:
        self.closed = True


class _NoAcloseAsyncIter:
    """Custom AsyncIterator lacking .aclose() to confirm graceful handling."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._iter = iter(chunks)

    def __aiter__(self) -> _NoAcloseAsyncIter:
        return self

    async def __anext__(self) -> bytes:
        try:
            return next(self._iter)
        except StopIteration:  # pragma: no cover
            raise StopAsyncIteration


@pytest.mark.anyio
async def test_pr8_asgi_transport_closes_request_stream_on_early_return() -> None:
    async def early_413_app(
        scope: typing.MutableMapping[str, typing.Any],
        receive: typing.Callable[
            [], typing.Awaitable[typing.MutableMapping[str, typing.Any]]
        ],
        send: typing.Callable[
            [typing.MutableMapping[str, typing.Any]], typing.Awaitable[None]
        ],
    ) -> None:
        if scope["path"] == "/read-one":
            msg = await receive()
            assert msg["body"] == b"chunk1"
        await send(
            {
                "type": "http.response.start",
                "status": 413,
                "headers": [(b"content-type", b"text/plain")],
            }
        )
        await send(
            {
                "type": "http.response.body",
                "body": b"Payload Too Large",
                "more_body": False,
            }
        )

    transport = httpx.ASGITransport(app=early_413_app)
    async with httpx.AsyncClient(transport=transport) as client:
        # Case A: Async generator partially consumed (1 chunk read) then 413 return
        gen_closed: list[bool] = []

        async def body_gen() -> typing.AsyncIterator[bytes]:
            try:
                yield b"chunk1"
                yield b"chunk2"  # pragma: no cover
            finally:
                gen_closed.append(True)

        live_gen = body_gen()
        resp_partial = await client.post("https://asgi.test/read-one", content=live_gen)
        assert resp_partial.status_code == 413
        # Must be closed deterministically while live_gen reference is still alive
        assert live_gen is not None
        assert gen_closed == [True]

        # Case B: Zero-read 413 early return closes custom closable async stream
        closable_stream = _ClosableAsyncIterStream([b"chunk1", b"chunk2"])
        resp_zero = await client.post(
            "https://asgi.test/zero-read", content=closable_stream
        )
        assert resp_zero.status_code == 413
        assert closable_stream.closed is True

        # Case C: Custom AsyncIterator without .aclose() succeeds cleanly
        no_aclose_stream = _NoAcloseAsyncIter([b"chunk1", b"chunk2"])
        resp_no_aclose = await client.post(
            "https://asgi.test/read-one", content=no_aclose_stream
        )
        assert resp_no_aclose.status_code == 413


class _SelfIterableAsyncByteStream(httpx.AsyncByteStream):
    """Self-iterable AsyncByteStream whose __aiter__ returns self."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._iter = iter(chunks)
        self.close_count = 0

    def __aiter__(self) -> _SelfIterableAsyncByteStream:
        return self

    async def __anext__(self) -> bytes:
        try:
            return next(self._iter)
        except StopIteration:  # pragma: no cover
            raise StopAsyncIteration

    async def aclose(self) -> None:
        self.close_count += 1


class _AppBoom(RuntimeError):
    pass


@pytest.mark.anyio
async def test_pr8_asgi_transport_app_exception_cancel_and_self_iterable_stream() -> (
    None
):
    # 1. App raising an exception (raise_app_exceptions=True & False) with unconsumed
    #    / partially-consumed async generator body -> deterministically closed
    async def boom_app(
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
        raise _AppBoom("asgi handler failed")

    for raise_flag in (True, False):
        closed_events: list[bool] = []

        async def _gen(
            events: list[bool] = closed_events,
        ) -> typing.AsyncIterator[bytes]:
            try:
                yield b"part1"
                yield b"part2"  # pragma: no cover
            finally:
                events.append(True)

        live_gen = _gen()
        transport = httpx.ASGITransport(app=boom_app, raise_app_exceptions=raise_flag)
        async with httpx.AsyncClient(transport=transport) as client:
            if raise_flag:
                with pytest.raises(_AppBoom):
                    await client.post("https://asgi.test/boom", content=live_gen)
            else:
                resp = await client.post("https://asgi.test/boom", content=live_gen)
                assert resp.status_code == 500
        assert live_gen is not None
        assert closed_events == [True]

    # 2. Active CancelScope mid-request while generator finally awaits checkpoint
    cancel_closed: list[bool] = []

    async def hanging_app(
        scope: typing.MutableMapping[str, typing.Any],
        receive: typing.Callable[
            [], typing.Awaitable[typing.MutableMapping[str, typing.Any]]
        ],
        send: typing.Callable[
            [typing.MutableMapping[str, typing.Any]], typing.Awaitable[None]
        ],
    ) -> None:
        msg = await receive()
        assert msg["body"] == b"first"
        await anyio.sleep(10.0)

    async def checkpoint_gen() -> typing.AsyncIterator[bytes]:
        try:
            yield b"first"
            yield b"second"  # pragma: no cover
        finally:
            await anyio.lowlevel.checkpoint()
            cancel_closed.append(True)

    live_cancel_gen = checkpoint_gen()
    with anyio.CancelScope() as scope:

        async def _cancel_soon() -> None:
            await anyio.sleep(0.01)
            scope.cancel()

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=hanging_app)
        ) as client:
            async with anyio.create_task_group() as tg:
                tg.start_soon(_cancel_soon)
                await client.post("https://asgi.test/hang", content=live_cancel_gen)

    assert scope.cancelled_caught is True
    assert live_cancel_gen is not None
    assert cancel_closed == [True]

    # 3. Self-iterable AsyncByteStream (__aiter__ returns self) -> aclose() called ONCE
    async def early_ok_app(
        scope: typing.MutableMapping[str, typing.Any],
        receive: typing.Callable[
            [], typing.Awaitable[typing.MutableMapping[str, typing.Any]]
        ],
        send: typing.Callable[
            [typing.MutableMapping[str, typing.Any]], typing.Awaitable[None]
        ],
    ) -> None:
        msg = await receive()
        assert msg["body"] == b"one"
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/plain")],
            }
        )
        await send({"type": "http.response.body", "body": b"ok", "more_body": False})

    self_stream = _SelfIterableAsyncByteStream([b"one", b"two"])
    req = httpx.Request("POST", "https://asgi.test/self", stream=self_stream)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=early_ok_app)
    ) as client:
        resp_self = await client.send(req)
    assert resp_self.status_code == 200
    assert self_stream.close_count == 1


# ---------------------------------------------------------------------------
# 3. Client.stream() & AsyncClient.stream() Per-Request cookies Deprecation Parity
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr8_stream_and_request_per_request_cookies_deprecation_parity() -> None:
    def echo_cookie(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=request.headers.get("Cookie", ""))

    with httpx.Client(transport=httpx.MockTransport(echo_cookie)) as sync_client:
        with pytest.warns(DeprecationWarning, match="cookies"):
            sr_req = sync_client.request(
                "GET", "https://cookie-warn.test/req", cookies={"a": "1"}
            )
        assert sr_req.text == "a=1"

        with pytest.warns(DeprecationWarning, match="cookies"):
            with sync_client.stream(
                "GET", "https://cookie-warn.test/stream", cookies={"a": "1"}
            ) as sr_stream:
                sr_stream.read()
                assert sr_stream.text == "a=1"

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(echo_cookie)
    ) as async_client:
        with pytest.warns(DeprecationWarning, match="cookies"):
            ar_req = await async_client.request(
                "GET", "https://cookie-warn.test/req", cookies={"a": "1"}
            )
        assert ar_req.text == "a=1"

        with pytest.warns(DeprecationWarning, match="cookies"):
            async with async_client.stream(
                "GET", "https://cookie-warn.test/stream", cookies={"a": "1"}
            ) as ar_stream:
                await ar_stream.aread()
                assert ar_stream.text == "a=1"


# ---------------------------------------------------------------------------
# 4. Headers Encoding Consistency & Type-Safe Comparison / Containment
# ---------------------------------------------------------------------------


def test_pr8_headers_encoding_mutation_and_type_safe_eq_contains() -> None:
    # Auto-detected ASCII encoding MUST upgrade cleanly to UTF-8 on __setitem__
    h = httpx.Headers({"a": "1"})
    assert h.encoding == "ascii"
    h["b"] = "café"
    assert h["b"] == "café"
    assert h.encoding == "utf-8"

    # Auto-detected ASCII encoding MUST upgrade cleanly to UTF-8 on update()
    h2 = httpx.Headers({"a": "1"})
    assert h2.encoding == "ascii"
    h2.update(httpx.Headers({"x-utf8": "☃"}, encoding="utf-8"))
    assert h2["x-utf8"] == "☃"
    assert h2.encoding == "utf-8"

    # Explicit encoding setter MUST remain pinned
    h_pin = httpx.Headers([(b"Custom", "Code point: ☃".encode("utf-8"))])
    h_pin.encoding = "iso-8859-1"
    assert h_pin["custom"] == "Code point: â\x98\x83"
    assert h_pin.encoding == "iso-8859-1"

    # Type-safe equality (NEVER raises TypeError on non-iterables / None)
    base = httpx.Headers({"a": "1"})
    other_int: object = 123
    other_none: object = None
    assert (base == other_int) is False
    assert (base == other_none) is False

    # Type-safe membership (NEVER raises AttributeError or UnicodeEncodeError)
    key_int: object = 123
    key_bytes: object = b"a"
    assert (key_int in base) is False
    assert (key_bytes in base) is False
    assert ("café" in base) is False
