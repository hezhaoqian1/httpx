from __future__ import annotations

import gc
import inspect
import pickle
import typing
import warnings

import anyio
import pytest

import httpx

if typing.TYPE_CHECKING:  # pragma: no cover
    from _typeshed.wsgi import StartResponse, WSGIEnvironment

_ASGIMessage = typing.MutableMapping[str, typing.Any]
_ASGIReceive = typing.Callable[[], typing.Awaitable[_ASGIMessage]]
_ASGISend = typing.Callable[[_ASGIMessage], typing.Awaitable[None]]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _read_asgi_body(receive: _ASGIReceive) -> bytes:
    parts: list[bytes] = []
    more_body = True
    while more_body:
        msg = await receive()
        parts.append(msg.get("body", b""))
        more_body = bool(msg.get("more_body", False))
    return b"".join(parts)


class _FailingSyncAiterStream(httpx.SyncByteStream):
    def __init__(self) -> None:
        self.close_count = 0

    def __iter__(self) -> typing.Iterator[bytes]:
        raise RuntimeError("sync-iter-init-boom")

    def close(self) -> None:
        self.close_count += 1


class _FailingAsyncAiterStream(httpx.AsyncByteStream):
    def __init__(self) -> None:
        self.close_count = 0

    def __aiter__(self) -> typing.AsyncIterator[bytes]:
        raise RuntimeError("async-aiter-init-boom")

    async def aclose(self) -> None:
        self.close_count += 1


class _FailingAsyncAnextStream(httpx.AsyncByteStream):
    def __init__(self) -> None:
        self.close_count = 0

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        raise RuntimeError("async-anext-boom")
        yield b""  # pragma: no cover

    async def aclose(self) -> None:
        self.close_count += 1


class _NoAcloseCustomAsyncIter:
    def __init__(self, chunks: tuple[bytes, ...]) -> None:
        self._chunks = chunks
        self._idx = 0

    def __aiter__(self) -> _NoAcloseCustomAsyncIter:
        return self

    async def __anext__(self) -> bytes:
        if self._idx >= len(self._chunks):
            raise StopAsyncIteration
        chunk = self._chunks[self._idx]
        self._idx += 1
        return chunk


class _NoAcloseAsyncByteStream(httpx.AsyncByteStream):
    def __init__(self, chunks: tuple[bytes, ...]) -> None:
        self._chunks = chunks
        self.close_count = 0

    def __aiter__(self) -> typing.AsyncIterator[bytes]:
        return _NoAcloseCustomAsyncIter(self._chunks)

    async def aclose(self) -> None:
        self.close_count += 1  # pragma: no cover


class _ClosableAsyncIter:
    def __init__(self, chunks: tuple[bytes, ...]) -> None:
        self._chunks = chunks
        self._idx = 0
        self.close_count = 0

    def __aiter__(self) -> _ClosableAsyncIter:
        return self

    async def __anext__(self) -> bytes:
        if self._idx >= len(self._chunks):
            raise StopAsyncIteration
        chunk = self._chunks[self._idx]
        self._idx += 1
        return chunk

    async def aclose(self) -> None:
        self.close_count += 1


class _SelfIterableSyncStream(httpx.SyncByteStream):
    def __init__(self, chunks: tuple[bytes, ...]) -> None:
        self._chunks = chunks
        self._idx = 0
        self.close_count = 0

    def __iter__(self) -> _SelfIterableSyncStream:
        return self

    def __next__(self) -> bytes:
        if self._idx >= len(self._chunks):
            raise StopIteration
        chunk = self._chunks[self._idx]
        self._idx += 1
        return chunk

    def close(self) -> None:
        self.close_count += 1


class _SelfIterableAsyncStream(httpx.AsyncByteStream):
    def __init__(self, chunks: tuple[bytes, ...]) -> None:
        self._chunks = chunks
        self._idx = 0
        self.close_count = 0

    def __aiter__(self) -> _SelfIterableAsyncStream:
        return self

    async def __anext__(self) -> bytes:
        if self._idx >= len(self._chunks):
            raise StopAsyncIteration
        chunk = self._chunks[self._idx]
        self._idx += 1
        return chunk

    async def aclose(self) -> None:
        self.close_count += 1


class _GenTrackedSyncStream(httpx.SyncByteStream):
    def __init__(
        self,
        chunks: tuple[bytes, ...],
        *,
        on_yield: typing.Callable[[], None] | None = None,
    ) -> None:
        self._chunks = chunks
        self._on_yield = on_yield
        self.gen_closed: list[bool] = []
        self.close_count = 0

    def __iter__(self) -> typing.Iterator[bytes]:
        try:
            for chunk in self._chunks:
                if self._on_yield is not None:
                    self._on_yield()
                yield chunk
        finally:
            self.gen_closed.append(True)

    def close(self) -> None:
        self.close_count += 1


class _GenTrackedAsyncStream(httpx.AsyncByteStream):
    def __init__(self, chunks: tuple[bytes, ...]) -> None:
        self._chunks = chunks
        self.gen_closed: list[bool] = []
        self.close_count = 0

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        try:
            for chunk in self._chunks:
                yield chunk
        finally:
            self.gen_closed.append(True)

    async def aclose(self) -> None:
        self.close_count += 1


class _ListIterSyncStream(httpx.SyncByteStream):
    """SyncByteStream returning a distinct iterator lacking .close()."""

    def __init__(self, chunks: tuple[bytes, ...]) -> None:
        self._chunks = chunks
        self.close_count = 0

    def __iter__(self) -> typing.Iterator[bytes]:
        return iter(self._chunks)

    def close(self) -> None:
        self.close_count += 1


# ---------------------------------------------------------------------------
# Finding #4 (P1): ASGITransport request.stream leak on __aiter__() error
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr22b_finding4_asgi_stream_aiter_error_closes_stream_parity() -> None:
    def _ok_wsgi(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        raise AssertionError(
            "wsgi app must not run on stream error"
        )  # pragma: no cover

    async def _ok_asgi(
        scope: _ASGIMessage, receive: _ASGIReceive, send: _ASGISend
    ) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def _echo_asgi(
        scope: _ASGIMessage, receive: _ASGIReceive, send: _ASGISend
    ) -> None:
        body = await _read_asgi_body(receive)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": body})

    # 1. Sync WSGITransport baseline vs Async ASGITransport (both raise flags)
    for raise_flag in (True, False):
        s_fail = _FailingSyncAiterStream()
        with httpx.Client(
            transport=httpx.WSGITransport(
                app=_ok_wsgi, raise_app_exceptions=raise_flag
            ),
            trust_env=False,
        ) as sc:
            with pytest.raises(RuntimeError, match="sync-iter-init-boom"):
                sc.send(httpx.Request("POST", "http://test.local/f", stream=s_fail))
        assert s_fail.close_count == 1

        # ASGI with app that does NOT call receive() AND app that DOES call receive()
        for app in (_ok_asgi, _echo_asgi):
            a_fail = _FailingAsyncAiterStream()
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, raise_app_exceptions=raise_flag),
                trust_env=False,
            ) as ac:
                with pytest.raises(RuntimeError, match="async-aiter-init-boom"):
                    await ac.send(
                        httpx.Request("POST", "http://test.local/f", stream=a_fail)
                    )
            assert a_fail.close_count == 1

    # 2. AsyncByteStream raising inside __anext__() when ASGI app calls receive()
    a_anext_fail = _FailingAsyncAnextStream()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_echo_asgi, raise_app_exceptions=True),
        trust_env=False,
    ) as ac:
        with pytest.raises(RuntimeError, match="async-anext-boom"):
            await ac.send(
                httpx.Request("POST", "http://test.local/anext", stream=a_anext_fail)
            )
    assert a_anext_fail.close_count == 1

    # 3. Custom AsyncByteStream returning a distinct iterator WITHOUT .aclose()
    assert [c async for c in _NoAcloseCustomAsyncIter((b"z",))] == [b"z"]
    no_aclose_stream = _NoAcloseAsyncByteStream((b"hi-", b"asgi"))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_echo_asgi), trust_env=False
    ) as ac:
        resp = await ac.send(
            httpx.Request("POST", "http://test.local/echo", stream=no_aclose_stream)
        )
    assert resp.status_code == 200
    assert resp.content == b"hi-asgi"
    assert no_aclose_stream.close_count == 0

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_ok_asgi), trust_env=False
    ) as ac_ok:
        r_ok = await ac_ok.get("http://test.local/ok")
    assert r_ok.status_code == 200
    assert r_ok.content == b"ok"


# ---------------------------------------------------------------------------
# Finding #5 (P1): ASGITransport premature close truncating 307/308/401 POSTs
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr22b_finding5_asgi_unconsumed_body_preserved_307_308_401() -> None:
    # 1. 307 & 308 redirects where hop-1 app does NOT call receive()
    for status in (307, 308):
        seen_bodies: list[bytes] = []

        async def _redirect_no_receive_asgi(
            scope: _ASGIMessage,
            receive: _ASGIReceive,
            send: _ASGISend,
            *,
            redirect_status: int = status,
            bodies: list[bytes] = seen_bodies,
        ) -> None:
            if scope["path"] == "/step1":
                await send(
                    {
                        "type": "http.response.start",
                        "status": redirect_status,
                        "headers": [(b"location", b"/step2")],
                    }
                )
                await send({"type": "http.response.body", "body": b""})
                return
            body = await _read_asgi_body(receive)
            bodies.append(body)
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": body})

        # (a) Unstarted async generator
        agen_closed: list[bool] = []

        async def _agen(
            closed: list[bool] = agen_closed,
        ) -> typing.AsyncGenerator[bytes, None]:
            try:
                yield b"IMPORTANT"
            finally:
                closed.append(True)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=_redirect_no_receive_asgi),
            follow_redirects=True,
            trust_env=False,
        ) as client:
            r_gen = await client.post("http://asgi.test/step1", content=_agen())
        assert r_gen.status_code == 200
        assert r_gen.content == b"IMPORTANT"
        assert seen_bodies == [b"IMPORTANT"]
        assert agen_closed == [True]

        # (b) Primed async generator
        seen_bodies.clear()
        primed_closed: list[bool] = []

        async def _primed_agen(
            closed: list[bool] = primed_closed,
        ) -> typing.AsyncGenerator[bytes, None]:
            try:
                yield b"header"
                yield b"IMPORTANT"
            finally:
                closed.append(True)

        pgen = _primed_agen()
        assert await anext(pgen) == b"header"
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=_redirect_no_receive_asgi),
            follow_redirects=True,
            trust_env=False,
        ) as client:
            r_primed = await client.post("http://asgi.test/step1", content=pgen)
        assert r_primed.status_code == 200
        assert r_primed.content == b"IMPORTANT"
        assert seen_bodies == [b"IMPORTANT"]
        assert primed_closed == [True]

        # (c) Custom closable AsyncIterator (not generator)
        seen_bodies.clear()
        closable = _ClosableAsyncIter((b"IMP", b"ORTANT"))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=_redirect_no_receive_asgi),
            follow_redirects=True,
            trust_env=False,
        ) as client:
            r_closable = await client.post("http://asgi.test/step1", content=closable)
        assert r_closable.status_code == 200
        assert r_closable.content == b"IMPORTANT"
        assert seen_bodies == [b"IMPORTANT"]
        assert closable.close_count == 1

        # (d) Self-iterable AsyncByteStream
        seen_bodies.clear()
        self_stream = _SelfIterableAsyncStream((b"IMP", b"ORTANT"))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=_redirect_no_receive_asgi),
            follow_redirects=True,
            trust_env=False,
        ) as client:
            r_self = await client.send(
                httpx.Request("POST", "http://asgi.test/step1", stream=self_stream)
            )
        assert r_self.status_code == 200
        assert r_self.content == b"IMPORTANT"
        assert seen_bodies == [b"IMPORTANT"]
        assert self_stream.close_count == 1

    # 2. 401 DigestAuth retry where hop-1 ASGI app challenges WITHOUT calling receive()
    digest_bodies: list[bytes] = []

    async def _digest_asgi(
        scope: _ASGIMessage, receive: _ASGIReceive, send: _ASGISend
    ) -> None:
        hdrs = dict(scope["headers"])
        if b"authorization" not in hdrs:
            await send(
                {
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [
                        (
                            b"www-authenticate",
                            b'Digest realm="r", nonce="n1", qop="auth"',
                        )
                    ],
                }
            )
            await send({"type": "http.response.body", "body": b""})
            return
        body = await _read_asgi_body(receive)
        digest_bodies.append(body)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": body})

    digest_closed: list[bool] = []

    async def _digest_gen() -> typing.AsyncGenerator[bytes, None]:
        try:
            yield b"IMPORTANT"
        finally:
            digest_closed.append(True)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_digest_asgi),
        auth=httpx.DigestAuth("alice", "secret"),
        trust_env=False,
    ) as client:
        r_digest = await client.post(
            "http://asgi.test/protected", content=_digest_gen()
        )
    assert r_digest.status_code == 200
    assert r_digest.content == b"IMPORTANT"
    assert digest_bodies == [b"IMPORTANT"]
    assert digest_closed == [True]

    # 3. Sync WSGITransport parity on 307 redirect & 401 DigestAuth
    def _wsgi_307(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        if environ["PATH_INFO"] == "/step1":
            start_response("307 Temporary Redirect", [("Location", "/step2")])
            return [b""]
        body = environ["wsgi.input"].read()
        start_response("200 OK", [("Content-Type", "application/octet-stream")])
        return [body]

    def _s_gen() -> typing.Generator[bytes, None, None]:
        yield b"IMPORTANT"

    with httpx.Client(
        transport=httpx.WSGITransport(app=_wsgi_307),
        follow_redirects=True,
        trust_env=False,
    ) as sc:
        r_wsgi = sc.post("http://wsgi.test/step1", content=_s_gen())
    assert r_wsgi.status_code == 200
    assert r_wsgi.content == b"IMPORTANT"

    # 4. Zero-read 413 preserves unstarted async gen (AGEN_CREATED) while still closing
    #    custom closable AsyncIterator (preserving PR-8 Case B & PR-14 parity!)
    async def _zero_read_413(
        scope: _ASGIMessage, receive: _ASGIReceive, send: _ASGISend
    ) -> None:
        await send({"type": "http.response.start", "status": 413, "headers": []})
        await send({"type": "http.response.body", "body": b"too large"})

    unstarted_closed: list[bool] = []

    async def _unstarted_413_gen() -> typing.AsyncGenerator[bytes, None]:
        try:
            yield b"untouched"
        finally:
            unstarted_closed.append(True)

    live_unstarted = _unstarted_413_gen()
    closable_413 = _ClosableAsyncIter((b"x",))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_zero_read_413), trust_env=False
    ) as client:
        r_u = await client.post("http://asgi.test/413", content=live_unstarted)
        r_c = await client.post("http://asgi.test/413", content=closable_413)
    assert r_u.status_code == 413
    assert inspect.getasyncgenstate(live_unstarted) == inspect.AGEN_CREATED
    assert unstarted_closed == []
    assert [c async for c in live_unstarted] == [b"untouched"]
    assert unstarted_closed == [True]
    assert r_c.status_code == 413
    assert closable_413.close_count == 1


# ---------------------------------------------------------------------------
# Finding #7 (P2): WSGITransport(raise_app_exceptions=False) mid-stream parity
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr22b_finding7_wsgi_raise_app_exceptions_false_mid_stream_parity() -> (
    None
):
    wsgi_events: list[str] = []

    class _ClosableMidFailWSGIResult:
        def __init__(self, label: str) -> None:
            self._label = label
            self.close_count = 0

        def __iter__(self) -> typing.Iterator[bytes]:
            try:
                yield b"p1"
                raise RuntimeError("mid-stream-boom")
            finally:
                wsgi_events.append(f"gen:{self._label}")

        def close(self) -> None:
            self.close_count += 1
            wsgi_events.append(f"close:{self._label}")

    created_results: list[_ClosableMidFailWSGIResult] = []

    def _mid_fail_wsgi_app(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        start_response("200 OK", [("Content-Type", "text/plain")])
        res = _ClosableMidFailWSGIResult(environ["PATH_INFO"])
        created_results.append(res)
        return res

    async def _mid_fail_asgi_app(
        scope: _ASGIMessage, receive: _ASGIReceive, send: _ASGISend
    ) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/plain")],
            }
        )
        await send({"type": "http.response.body", "body": b"p1", "more_body": True})
        raise RuntimeError("mid-stream-boom")

    # 1. raise_app_exceptions=False: WSGI (buffered & streaming) == ASGI (200, b"p1")
    with httpx.Client(
        transport=httpx.WSGITransport(
            app=_mid_fail_wsgi_app, raise_app_exceptions=False
        ),
        trust_env=False,
    ) as sc:
        r_wsgi_buf = sc.get("http://test.local/buf-false")
        assert (r_wsgi_buf.status_code, r_wsgi_buf.content) == (200, b"p1")
        assert created_results[-1].close_count == 1

        with sc.stream("GET", "http://test.local/stream-false") as r_wsgi_stream:
            chunks = list(r_wsgi_stream.iter_bytes())
        assert (r_wsgi_stream.status_code, b"".join(chunks)) == (200, b"p1")
        assert created_results[-1].close_count == 1

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(
            app=_mid_fail_asgi_app, raise_app_exceptions=False
        ),
        trust_env=False,
    ) as ac:
        r_asgi = await ac.get("http://test.local/asgi-false")
        assert (r_asgi.status_code, r_asgi.content) == (200, b"p1")

    # 2. raise_app_exceptions=True: WSGI & ASGI both raise RuntimeError & close cleanly
    with httpx.Client(
        transport=httpx.WSGITransport(
            app=_mid_fail_wsgi_app, raise_app_exceptions=True
        ),
        trust_env=False,
    ) as sc_raise:
        with pytest.raises(RuntimeError, match="mid-stream-boom"):
            sc_raise.get("http://test.local/buf-true")
        assert created_results[-1].close_count == 1

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(
            app=_mid_fail_asgi_app, raise_app_exceptions=True
        ),
        trust_env=False,
    ) as ac_raise:
        with pytest.raises(RuntimeError, match="mid-stream-boom"):
            await ac_raise.get("http://test.local/asgi-true")

    assert wsgi_events == [
        "gen:/buf-false",
        "close:/buf-false",
        "gen:/stream-false",
        "close:/stream-false",
        "gen:/buf-true",
        "close:/buf-true",
    ]


# ---------------------------------------------------------------------------
# Finding #11 (P2): Sync Response.close() _active_stream_iter parity,
# primed generator cleanup, and MockTransport unawaited coroutine cleanup
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr22b_finding11_sync_response_close_active_iter_reentrant() -> None:
    # 1. Exact Sync vs Async parity: Response.close()/aclose() closes active inner gen
    #    IMMEDIATELY while outer iterator reference `it`/`ait` is still alive!
    for method, kwargs in (
        ("bytes", {}),
        ("raw", {}),
        ("raw", {"chunk_size": 3}),
        ("lines", {}),
    ):
        s_stream = _GenTrackedSyncStream((b"", b"abc\n", b"def\n"))
        s_resp = httpx.Response(200, stream=s_stream)
        s_it = getattr(s_resp, f"iter_{method}")(**kwargs)
        assert next(s_it)
        s_resp.close()
        assert s_stream.gen_closed == [True]
        assert s_stream.close_count == 1
        # Later closing outer generator MUST NOT double-close
        s_it.close()
        assert s_stream.gen_closed == [True]
        assert s_stream.close_count == 1

        a_stream = _GenTrackedAsyncStream((b"", b"abc\n", b"def\n"))
        a_resp = httpx.Response(200, stream=a_stream)
        a_it = getattr(a_resp, f"aiter_{method}")(**kwargs)
        assert await anext(a_it)
        await a_resp.aclose()
        assert a_stream.gen_closed == [True]
        assert a_stream.close_count == 1
        await a_it.aclose()
        assert a_stream.gen_closed == [True]
        assert a_stream.close_count == 1

    # 2. Normal read()/aread()/Request.read() and DecodingError paths
    s_ok = _GenTrackedSyncStream((b"", b"ok"))
    assert httpx.Response(200, stream=s_ok).read() == b"ok"
    assert s_ok.gen_closed == [True]
    assert s_ok.close_count == 1

    a_ok = _GenTrackedAsyncStream((b"", b"ok"))
    assert await httpx.Response(200, stream=a_ok).aread() == b"ok"
    assert a_ok.gen_closed == [True]
    assert a_ok.close_count == 1

    s_err = _GenTrackedSyncStream((b"\x1f\x8b\x08\x00bad", b"more"))
    r_err = httpx.Response(200, headers={"Content-Encoding": "gzip"}, stream=s_err)
    with pytest.raises(httpx.DecodingError):
        r_err.read()
    assert s_err.gen_closed == [True]
    assert s_err.close_count == 1

    req_stream = _GenTrackedSyncStream((b"req-", b"body"))
    req = httpx.Request("POST", "https://example.com/", stream=req_stream)
    assert req.read() == b"req-body"
    assert req_stream.gen_closed == [True]
    assert req_stream.close_count == 1

    # Pickle round-trip resets _active_stream_iter to None cleanly
    restored = pickle.loads(pickle.dumps(httpx.Response(200, content=b"pickled")))
    assert restored.content == b"pickled"
    assert restored._active_stream_iter is None

    # 3. Self-iterable SyncByteStream (direct & BoundSyncStream) -> NO double close!
    self_direct = _SelfIterableSyncStream((b"a", b"b"))
    r_self = httpx.Response(200, stream=self_direct)
    assert r_self.read() == b"ab"
    assert self_direct.close_count == 1

    bound_streams: list[_SelfIterableSyncStream] = []

    class _SyncSelfTransport(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            s = _SelfIterableSyncStream((b"x", b"y"))
            bound_streams.append(s)
            return httpx.Response(200, stream=s)

    with httpx.Client(transport=_SyncSelfTransport(), trust_env=False) as sc:
        assert sc.get("https://example.com/").content == b"xy"
        assert bound_streams[-1].close_count == 1

    # 4. SyncByteStream returning distinct iterator WITHOUT .close() (list iterator)
    list_stream = _ListIterSyncStream((b"p1", b"p2"))
    r_list = httpx.Response(200, stream=list_stream)
    it_list = r_list.iter_raw()
    assert next(it_list) == b"p1"
    r_list.close()
    assert list_stream.close_count == 1

    # 5. Re-entrant Response.close() called from INSIDE stream.__iter__() MUST NOT
    #    raise ValueError("generator already executing")!
    reentrant_resp: list[httpx.Response] = []

    def _close_reentrantly() -> None:
        if reentrant_resp and not reentrant_resp[0].is_closed:
            reentrant_resp[0].close()

    re_stream = _GenTrackedSyncStream((b"c1", b"c2"), on_yield=_close_reentrantly)
    resp_re = httpx.Response(200, stream=re_stream)
    reentrant_resp.append(resp_re)
    assert list(resp_re.iter_raw()) == [b"c1", b"c2"]
    assert resp_re.is_closed is True
    assert re_stream.gen_closed == [True]
    assert re_stream.close_count == 1

    # Direct _close_stream_iter guard on a currently running generator
    running_checked: list[bool] = []

    def _running_gen() -> typing.Generator[bytes, None, None]:
        httpx._models._close_stream_iter(object(), active_running)  # type: ignore[arg-type]
        running_checked.append(True)
        yield b"done"

    active_running = _running_gen()
    assert list(active_running) == [b"done"]
    assert running_checked == [True]


@pytest.mark.anyio
async def test_pr22b_finding11_primed_gen_cleanup_and_mock_coro_cleanup() -> None:
    def _never_handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("transport must not run")  # pragma: no cover

    def _sync_hook_boom(request: httpx.Request) -> None:
        raise RuntimeError("sync-hook-boom")

    async def _async_hook_boom(request: httpx.Request) -> None:
        raise RuntimeError("async-hook-boom")

    class _SyncConnectFail(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("sync-connect-boom")

    class _AsyncConnectFail(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("async-connect-boom")

    # 1. Primed sync & async generators closed on hook error, TooManyRedirects,
    #    ConnectError, AND ASGITransport app exception!
    for scenario in ("hook", "redirects", "connect"):
        s_closed: list[bool] = []

        def _s_pgen(
            closed: list[bool] = s_closed,
        ) -> typing.Generator[bytes, None, None]:
            try:
                yield b"prime"
                yield b"rest"  # pragma: no cover
            finally:
                closed.append(True)

        sg = _s_pgen()
        assert next(sg) == b"prime"
        assert inspect.getgeneratorstate(sg) == inspect.GEN_SUSPENDED

        if scenario == "hook":
            with httpx.Client(
                transport=httpx.MockTransport(_never_handler),
                event_hooks={"request": [_sync_hook_boom]},
                trust_env=False,
            ) as sc:
                with pytest.raises(RuntimeError, match="sync-hook-boom"):
                    sc.post("https://example.com/", content=sg)
        elif scenario == "redirects":
            with httpx.Client(
                transport=httpx.MockTransport(_never_handler),
                max_redirects=-1,
                trust_env=False,
            ) as sc:
                with pytest.raises(httpx.TooManyRedirects):
                    sc.post("https://example.com/", content=sg)
        else:
            with httpx.Client(transport=_SyncConnectFail(), trust_env=False) as sc:
                with pytest.raises(httpx.ConnectError, match="sync-connect-boom"):
                    sc.post("https://example.com/", content=sg)
        assert s_closed == [True]
        assert inspect.getgeneratorstate(sg) == inspect.GEN_CLOSED

        a_closed: list[bool] = []

        async def _a_pgen(
            closed: list[bool] = a_closed,
        ) -> typing.AsyncGenerator[bytes, None]:
            try:
                yield b"prime"
                yield b"rest"  # pragma: no cover
            finally:
                await anyio.lowlevel.checkpoint()
                closed.append(True)

        ag = _a_pgen()
        assert await anext(ag) == b"prime"
        assert inspect.getasyncgenstate(ag) == inspect.AGEN_SUSPENDED

        if scenario == "hook":
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(_never_handler),
                event_hooks={"request": [_async_hook_boom]},
                trust_env=False,
            ) as ac:
                with pytest.raises(RuntimeError, match="async-hook-boom"):
                    await ac.post("https://example.com/", content=ag)
        elif scenario == "redirects":
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(_never_handler),
                max_redirects=-1,
                trust_env=False,
            ) as ac:
                with pytest.raises(httpx.TooManyRedirects):
                    await ac.post("https://example.com/", content=ag)
        else:
            async with httpx.AsyncClient(
                transport=_AsyncConnectFail(), trust_env=False
            ) as ac:
                with pytest.raises(httpx.ConnectError, match="async-connect-boom"):
                    await ac.post("https://example.com/", content=ag)
        assert a_closed == [True]
        assert inspect.getasyncgenstate(ag) == inspect.AGEN_CLOSED

    # Primed async generator closed on ASGITransport app exception before receive()
    asgi_primed_closed: list[bool] = []

    async def _asgi_boom(
        scope: _ASGIMessage, receive: _ASGIReceive, send: _ASGISend
    ) -> None:
        raise RuntimeError("asgi-before-receive-boom")

    async def _asgi_pgen() -> typing.AsyncGenerator[bytes, None]:
        try:
            yield b"prime"
            yield b"rest"  # pragma: no cover
        finally:
            asgi_primed_closed.append(True)

    asgi_ag = _asgi_pgen()
    assert await anext(asgi_ag) == b"prime"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_asgi_boom), trust_env=False
    ) as ac:
        with pytest.raises(RuntimeError, match="asgi-before-receive-boom"):
            await ac.post("http://asgi.test/boom", content=asgi_ag)
    assert asgi_primed_closed == [True]

    # 2. Unstarted generators MUST STILL stay open on ConnectError (PR-12 contract!)
    s_u_closed: list[bool] = []

    def _s_ugen() -> typing.Generator[bytes, None, None]:
        try:
            yield b"retry"
        finally:
            s_u_closed.append(True)

    s_u = _s_ugen()
    with httpx.Client(transport=_SyncConnectFail(), trust_env=False) as sc:
        with pytest.raises(httpx.ConnectError):
            sc.post("https://example.com/", content=s_u)
    assert inspect.getgeneratorstate(s_u) == inspect.GEN_CREATED
    assert list(s_u) == [b"retry"]
    assert s_u_closed == [True]

    a_u_closed: list[bool] = []

    async def _a_ugen() -> typing.AsyncGenerator[bytes, None]:
        try:
            yield b"retry"
        finally:
            a_u_closed.append(True)

    a_u = _a_ugen()
    async with httpx.AsyncClient(transport=_AsyncConnectFail(), trust_env=False) as ac:
        with pytest.raises(httpx.ConnectError):
            await ac.post("https://example.com/", content=a_u)
    assert inspect.getasyncgenstate(a_u) == inspect.AGEN_CREATED
    assert [c async for c in a_u] == [b"retry"]
    assert a_u_closed == [True]

    # 3. MockTransport sync Client with async handler closes coroutine (no warning!)
    async def _async_mock_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200)  # pragma: no cover

    def _bad_sync_mock_handler(request: httpx.Request) -> httpx.Response:
        return None  # type: ignore[return-value]

    with warnings.catch_warnings():
        warnings.simplefilter("error", RuntimeWarning)
        with httpx.Client(
            transport=httpx.MockTransport(_async_mock_handler), trust_env=False
        ) as sc:
            with pytest.raises(TypeError, match="async handler"):
                sc.get("https://example.com/")
        gc.collect()

    with httpx.Client(
        transport=httpx.MockTransport(_bad_sync_mock_handler), trust_env=False
    ) as sc:
        with pytest.raises(
            TypeError, match="MockTransport handler must return a Response"
        ):
            sc.get("https://example.com/")
