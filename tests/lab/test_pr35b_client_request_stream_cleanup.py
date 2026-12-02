from __future__ import annotations

import collections.abc
import inspect
import io
import typing

import anyio
import pytest

import httpx


class _SyncTransport(httpx.BaseTransport):
    """Minimal sync transport (like HTTPTransport) that never eagerly calls read()."""

    def __init__(
        self, handler: typing.Callable[[httpx.Request], httpx.Response]
    ) -> None:
        self._handler = handler

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        return self._handler(request)


class _AsyncTransport(httpx.AsyncBaseTransport):
    """Minimal async transport (like AsyncHTTPTransport) without eager aread()."""

    def __init__(
        self,
        handler: typing.Callable[[httpx.Request], typing.Awaitable[httpx.Response]],
    ) -> None:
        self._handler = handler

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return await self._handler(request)


class _TrackedSyncStream(httpx.SyncByteStream):
    def __init__(
        self,
        chunks: tuple[bytes, ...] = (b"pay", b"load"),
        *,
        close_error: Exception | None = None,
    ) -> None:
        self._chunks = chunks
        self._close_error = close_error
        self.iter_count = 0
        self.close_count = 0

    def __iter__(self) -> typing.Iterator[bytes]:
        self.iter_count += 1
        yield from self._chunks

    def close(self) -> None:
        self.close_count += 1
        if self._close_error is not None:
            raise self._close_error


class _TrackedAsyncStream(httpx.AsyncByteStream):
    def __init__(
        self,
        chunks: tuple[bytes, ...] = (b"pay", b"load"),
        *,
        checkpoint_on_aclose: bool = False,
        close_error: Exception | None = None,
    ) -> None:
        self._chunks = chunks
        self._checkpoint_on_aclose = checkpoint_on_aclose
        self._close_error = close_error
        self.iter_count = 0
        self.close_count = 0

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        self.iter_count += 1
        for chunk in self._chunks:
            yield chunk

    async def aclose(self) -> None:
        if self._checkpoint_on_aclose:
            await anyio.lowlevel.checkpoint()
        self.close_count += 1
        if self._close_error is not None:
            raise self._close_error


class _FailingReadSyncResponseStream(httpx.SyncByteStream):
    def __init__(self) -> None:
        self.close_count = 0

    def __iter__(self) -> typing.Iterator[bytes]:
        raise httpx.ReadError("sync-resp-read-boom")
        yield b""  # pragma: no cover

    def close(self) -> None:
        self.close_count += 1


class _FailingReadAsyncResponseStream(httpx.AsyncByteStream):
    def __init__(self) -> None:
        self.close_count = 0

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        raise httpx.ReadError("async-resp-read-boom")
        yield b""  # pragma: no cover

    async def aclose(self) -> None:
        self.close_count += 1


class _TrackedResponseSyncStream(httpx.SyncByteStream):
    def __init__(self, payload: bytes = b"ok") -> None:
        self._payload = payload
        self.close_count = 0

    def __iter__(self) -> typing.Iterator[bytes]:
        yield self._payload  # pragma: no cover

    def close(self) -> None:
        self.close_count += 1


class _TrackedResponseAsyncStream(httpx.AsyncByteStream):
    def __init__(
        self, payload: bytes = b"ok", *, checkpoint_on_aclose: bool = False
    ) -> None:
        self._payload = payload
        self._checkpoint_on_aclose = checkpoint_on_aclose
        self.close_count = 0

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        yield self._payload  # pragma: no cover

    async def aclose(self) -> None:
        if self._checkpoint_on_aclose:
            await anyio.lowlevel.checkpoint()
        self.close_count += 1


# ---------------------------------------------------------------------------
# 1. POST -> GET redirects close abandoned streams; 307/308, BytesIO, GEN_CREATED kept
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr35b_post_to_get_redirect_closes_stream_and_preserves_307() -> None:
    # (a) 301/302/303 early redirects (without reading body) close custom streams &
    #     pre-started GEN_SUSPENDED / AGEN_SUSPENDED generators
    for status in (301, 302, 303):

        def _early_redirect_sync(
            request: httpx.Request, *, code: int = status
        ) -> httpx.Response:
            if request.url.path == "/step1":
                return httpx.Response(code, headers={"Location": "/step2"})
            assert request.method == "GET"
            return httpx.Response(200, text="final-sync")

        async def _early_redirect_async(
            request: httpx.Request, *, code: int = status
        ) -> httpx.Response:
            if request.url.path == "/step1":
                return httpx.Response(code, headers={"Location": "/step2"})
            assert request.method == "GET"
            return httpx.Response(200, text="final-async")

        s_stream = _TrackedSyncStream()
        with httpx.Client(
            transport=_SyncTransport(_early_redirect_sync),
            follow_redirects=True,
            trust_env=False,
        ) as sc:
            rs = sc.post("https://redir.test/step1", content=s_stream)
        assert (rs.status_code, rs.text) == (200, "final-sync")
        assert s_stream.close_count == 1

        a_stream = _TrackedAsyncStream(checkpoint_on_aclose=True)
        async with httpx.AsyncClient(
            transport=_AsyncTransport(_early_redirect_async),
            follow_redirects=True,
            trust_env=False,
        ) as ac:
            ra = await ac.post("https://redir.test/step1", content=a_stream)
        assert (ra.status_code, ra.text) == (200, "final-async")
        assert a_stream.close_count == 1

    # Pre-started GEN_SUSPENDED & AGEN_SUSPENDED generators closed on POST -> 302 GET
    s_gen_closed: list[bool] = []

    def _s_gen() -> typing.Generator[bytes, None, None]:
        try:
            yield b"prime"
            yield b"rest"  # pragma: no cover
        finally:
            s_gen_closed.append(True)

    sg = _s_gen()
    assert next(sg) == b"prime"
    assert inspect.getgeneratorstate(sg) == inspect.GEN_SUSPENDED

    def _302_sync(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/step1":
            return httpx.Response(302, headers={"Location": "/step2"})
        return httpx.Response(200, text="ok")

    with httpx.Client(
        transport=_SyncTransport(_302_sync),
        follow_redirects=True,
        trust_env=False,
    ) as sc:
        assert sc.post("https://redir.test/step1", content=sg).status_code == 200
    assert s_gen_closed == [True]

    a_gen_closed: list[bool] = []

    async def _a_gen() -> typing.AsyncGenerator[bytes, None]:
        try:
            yield b"prime"
            yield b"rest"  # pragma: no cover
        finally:
            a_gen_closed.append(True)

    ag = _a_gen()
    assert await anext(ag) == b"prime"
    assert inspect.getasyncgenstate(ag) == inspect.AGEN_SUSPENDED

    async def _302_async(request: httpx.Request) -> httpx.Response:
        return _302_sync(request)

    async with httpx.AsyncClient(
        transport=_AsyncTransport(_302_async),
        follow_redirects=True,
        trust_env=False,
    ) as ac:
        assert (
            await ac.post("https://redir.test/step1", content=ag)
        ).status_code == 200
    assert a_gen_closed == [True]

    # (b) follow_redirects=False does NOT close caller stream
    s_nof = _TrackedSyncStream()
    with httpx.Client(
        transport=_SyncTransport(_302_sync),
        follow_redirects=False,
        trust_env=False,
    ) as sc:
        r_nof = sc.post("https://redir.test/step1", content=s_nof)
    assert r_nof.status_code == 302
    assert s_nof.close_count == 0

    a_nof = _TrackedAsyncStream()
    async with httpx.AsyncClient(
        transport=_AsyncTransport(_302_async),
        follow_redirects=False,
        trust_env=False,
    ) as ac:
        ar_nof = await ac.post("https://redir.test/step1", content=a_nof)
    assert ar_nof.status_code == 302
    assert a_nof.close_count == 0

    # (c) 307/308 redirects preserve replayable stream (no premature close on hop 1)
    for code in (307, 308):

        def _307_sync(request: httpx.Request, *, c: int = code) -> httpx.Response:
            assert isinstance(request.stream, httpx.SyncByteStream)
            body = b"".join(request.stream)
            if request.url.path == "/step1":
                return httpx.Response(c, headers={"Location": "/step2"})
            return httpx.Response(200, content=body)

        async def _307_async(
            request: httpx.Request, *, c: int = code
        ) -> httpx.Response:
            assert isinstance(request.stream, httpx.AsyncByteStream)
            body = b"".join([part async for part in request.stream])
            if request.url.path == "/step1":
                return httpx.Response(c, headers={"Location": "/step2"})
            return httpx.Response(200, content=body)

        rs_stream = _TrackedSyncStream((b"re", b"play"))
        with httpx.Client(
            transport=_SyncTransport(_307_sync),
            follow_redirects=True,
            trust_env=False,
        ) as sc:
            r307 = sc.post("https://redir.test/step1", content=rs_stream)
        assert (r307.status_code, r307.content, rs_stream.iter_count) == (
            200,
            b"replay",
            2,
        )
        assert rs_stream.close_count == 0

        ra_stream = _TrackedAsyncStream((b"re", b"play"))
        async with httpx.AsyncClient(
            transport=_AsyncTransport(_307_async),
            follow_redirects=True,
            trust_env=False,
        ) as ac:
            ar307 = await ac.post("https://redir.test/step1", content=ra_stream)
        assert (ar307.status_code, ar307.content, ra_stream.iter_count) == (
            200,
            b"replay",
            2,
        )
        assert ra_stream.close_count == 0

    # (d) Caller-owned io.BytesIO and unstarted GEN_CREATED preserved per PR-12
    bio = io.BytesIO(b"caller-owned")
    with httpx.Client(
        transport=_SyncTransport(_302_sync),
        follow_redirects=True,
        trust_env=False,
    ) as sc:
        assert sc.post("https://redir.test/step1", content=bio).status_code == 200
    assert bio.closed is False

    unstarted_closed: list[bool] = []

    def _unstarted_gen() -> typing.Generator[bytes, None, None]:
        try:
            yield b"untouched"
        finally:
            unstarted_closed.append(True)

    ug = _unstarted_gen()
    with httpx.Client(
        transport=_SyncTransport(_302_sync),
        follow_redirects=True,
        trust_env=False,
    ) as sc:
        assert sc.post("https://redir.test/step1", content=ug).status_code == 200
    assert inspect.getgeneratorstate(ug) == inspect.GEN_CREATED
    assert unstarted_closed == []
    assert list(ug) == [b"untouched"]
    assert unstarted_closed == [True]


# ---------------------------------------------------------------------------
# 2. Post-transport hook, _build_redirect_request, and redirect read() errors
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr35b_post_transport_hook_and_redirect_errors_close_request_stream() -> (
    None
):
    # (a) event_hooks["response"] raising closes both response and request.stream
    resp_s_stream = _TrackedResponseSyncStream()
    req_s_stream = _TrackedSyncStream()

    def _sync_hook_boom(response: httpx.Response) -> None:
        raise RuntimeError("sync-resp-hook-boom")

    with httpx.Client(
        transport=_SyncTransport(lambda _r: httpx.Response(200, stream=resp_s_stream)),
        event_hooks={"response": [_sync_hook_boom]},
        trust_env=False,
    ) as sc:
        with pytest.raises(RuntimeError, match="sync-resp-hook-boom"):
            sc.post("https://err.test/hook", content=req_s_stream)
    assert resp_s_stream.close_count == 1
    assert req_s_stream.close_count == 1

    resp_a_stream = _TrackedResponseAsyncStream()
    req_a_stream = _TrackedAsyncStream(checkpoint_on_aclose=True)

    async def _async_hook_boom(response: httpx.Response) -> None:
        raise RuntimeError("async-resp-hook-boom")

    async def _ret_resp_a(_r: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=resp_a_stream)

    async with httpx.AsyncClient(
        transport=_AsyncTransport(_ret_resp_a),
        event_hooks={"response": [_async_hook_boom]},
        trust_env=False,
    ) as ac:
        with pytest.raises(RuntimeError, match="async-resp-hook-boom"):
            await ac.post("https://err.test/hook", content=req_a_stream)
    assert resp_a_stream.close_count == 1
    assert req_a_stream.close_count == 1

    # (b) _build_redirect_request raising RemoteProtocolError (conflicting Location)
    resp_loc_s = _TrackedResponseSyncStream()
    req_loc_s = _TrackedSyncStream()
    bad_loc_headers = [("Location", "/a"), ("Location", "/b")]

    with httpx.Client(
        transport=_SyncTransport(
            lambda _r: httpx.Response(302, headers=bad_loc_headers, stream=resp_loc_s)
        ),
        follow_redirects=True,
        trust_env=False,
    ) as sc:
        with pytest.raises(httpx.RemoteProtocolError, match="conflicting Location"):
            sc.post("https://err.test/bad-loc", content=req_loc_s)
    assert resp_loc_s.close_count == 1
    assert req_loc_s.close_count == 1

    resp_loc_a = _TrackedResponseAsyncStream()
    req_loc_a = _TrackedAsyncStream(checkpoint_on_aclose=True)

    async def _ret_bad_loc_a(_r: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers=bad_loc_headers, stream=resp_loc_a)

    async with httpx.AsyncClient(
        transport=_AsyncTransport(_ret_bad_loc_a),
        follow_redirects=True,
        trust_env=False,
    ) as ac:
        with pytest.raises(httpx.RemoteProtocolError, match="conflicting Location"):
            await ac.post("https://err.test/bad-loc", content=req_loc_a)
    assert resp_loc_a.close_count == 1
    assert req_loc_a.close_count == 1

    # (c) response.read()/aread() raising during redirect drain closes response,
    #     prev_request.stream, AND distinct next_request.stream!
    next_s_stream = _TrackedSyncStream()
    prev_s_stream = _TrackedSyncStream()
    fail_resp_s = _FailingReadSyncResponseStream()

    class _DistinctNextSyncClient(httpx.Client):
        def _build_redirect_request(
            self, request: httpx.Request, response: httpx.Response
        ) -> httpx.Request:
            return httpx.Request("POST", "https://err.test/next", stream=next_s_stream)

    with _DistinctNextSyncClient(
        transport=_SyncTransport(
            lambda _r: httpx.Response(
                302, headers={"Location": "/next"}, stream=fail_resp_s
            )
        ),
        follow_redirects=True,
        trust_env=False,
    ) as sc:
        with pytest.raises(httpx.ReadError, match="sync-resp-read-boom"):
            sc.post("https://err.test/drain", content=prev_s_stream)
    assert fail_resp_s.close_count == 1
    assert prev_s_stream.close_count == 1
    assert next_s_stream.close_count == 1

    next_a_stream = _TrackedAsyncStream(checkpoint_on_aclose=True)
    prev_a_stream = _TrackedAsyncStream(checkpoint_on_aclose=True)
    fail_resp_a = _FailingReadAsyncResponseStream()

    class _DistinctNextAsyncClient(httpx.AsyncClient):
        def _build_redirect_request(
            self, request: httpx.Request, response: httpx.Response
        ) -> httpx.Request:
            return httpx.Request("POST", "https://err.test/next", stream=next_a_stream)

    async def _ret_fail_a(_r: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "/next"}, stream=fail_resp_a)

    async with _DistinctNextAsyncClient(
        transport=_AsyncTransport(_ret_fail_a),
        follow_redirects=True,
        trust_env=False,
    ) as ac:
        with pytest.raises(httpx.ReadError, match="async-resp-read-boom"):
            await ac.post("https://err.test/drain", content=prev_a_stream)
    assert fail_resp_a.close_count == 1
    assert prev_a_stream.close_count == 1
    assert next_a_stream.close_count == 1


# ---------------------------------------------------------------------------
# 3. Auth retry read()/aread() failure & replaced request stream cleanup
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr35b_auth_retry_read_failure_and_replaced_request_cleanup() -> None:
    # (a) Auth yields streaming next_request, then response.read()/aread() fails
    class _StreamingRetryAuth(httpx.Auth):
        def __init__(self, next_stream: httpx.SyncByteStream | httpx.AsyncByteStream):
            self._next_stream = next_stream

        def auth_flow(
            self, request: httpx.Request
        ) -> typing.Generator[httpx.Request, httpx.Response, None]:
            resp = yield request
            assert resp.status_code == 401
            yield httpx.Request(
                "POST", "https://auth.test/retry", stream=self._next_stream
            )

    prev_s = _TrackedSyncStream()
    next_s = _TrackedSyncStream()
    fail_r_s = _FailingReadSyncResponseStream()

    with httpx.Client(
        transport=_SyncTransport(lambda _r: httpx.Response(401, stream=fail_r_s)),
        auth=_StreamingRetryAuth(next_s),
        trust_env=False,
    ) as sc:
        with pytest.raises(httpx.ReadError, match="sync-resp-read-boom"):
            sc.post("https://auth.test/start", content=prev_s)
    assert fail_r_s.close_count == 1
    assert prev_s.close_count == 1
    assert next_s.close_count == 1

    prev_a = _TrackedAsyncStream(checkpoint_on_aclose=True)
    next_a = _TrackedAsyncStream(checkpoint_on_aclose=True)
    fail_r_a = _FailingReadAsyncResponseStream()

    async def _ret_fail_auth_a(_r: httpx.Request) -> httpx.Response:
        return httpx.Response(401, stream=fail_r_a)

    async with httpx.AsyncClient(
        transport=_AsyncTransport(_ret_fail_auth_a),
        auth=_StreamingRetryAuth(next_a),
        trust_env=False,
    ) as ac:
        with pytest.raises(httpx.ReadError, match="async-resp-read-boom"):
            await ac.post("https://auth.test/start", content=prev_a)
    assert fail_r_a.close_count == 1
    assert prev_a.close_count == 1
    assert next_a.close_count == 1

    # (b) Auth yields distinct next_request & read() succeeds -> closes abandoned prev
    prev_ok_s = _TrackedSyncStream((b"old",))
    next_ok_s = _TrackedSyncStream((b"new-sync",))

    def _auth_ok_sync(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/start":
            return httpx.Response(401, content=b"challenge")
        assert isinstance(request.stream, httpx.SyncByteStream)
        return httpx.Response(200, content=b"".join(request.stream))

    with httpx.Client(
        transport=_SyncTransport(_auth_ok_sync),
        auth=_StreamingRetryAuth(next_ok_s),
        trust_env=False,
    ) as sc:
        r_ok_s = sc.post("https://auth.test/start", content=prev_ok_s)
    assert (r_ok_s.status_code, r_ok_s.content) == (200, b"new-sync")
    assert prev_ok_s.close_count == 1
    assert next_ok_s.close_count == 0

    prev_ok_a = _TrackedAsyncStream((b"old",), checkpoint_on_aclose=True)
    next_ok_a = _TrackedAsyncStream((b"new-async",))

    async def _auth_ok_async(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/start":
            return httpx.Response(401, content=b"challenge")
        assert isinstance(request.stream, httpx.AsyncByteStream)
        return httpx.Response(200, content=b"".join([c async for c in request.stream]))

    async with httpx.AsyncClient(
        transport=_AsyncTransport(_auth_ok_async),
        auth=_StreamingRetryAuth(next_ok_a),
        trust_env=False,
    ) as ac:
        r_ok_a = await ac.post("https://auth.test/start", content=prev_ok_a)
    assert (r_ok_a.status_code, r_ok_a.content) == (200, b"new-async")
    assert prev_ok_a.close_count == 1
    assert next_ok_a.close_count == 0

    # (c) Auth yields SAME request (retry) -> does NOT prematurely close stream
    class _SameRequestRetryAuth(httpx.Auth):
        def auth_flow(
            self, request: httpx.Request
        ) -> typing.Generator[httpx.Request, httpx.Response, None]:
            resp = yield request
            assert resp.status_code == 401
            request.headers["Authorization"] = "Bearer ok"
            yield request

    def _same_auth_sync(request: httpx.Request) -> httpx.Response:
        if "authorization" not in request.headers:
            return httpx.Response(401, content=b"challenge")
        assert isinstance(request.stream, httpx.SyncByteStream)
        return httpx.Response(200, content=b"".join(request.stream))

    async def _same_auth_async(request: httpx.Request) -> httpx.Response:
        if "authorization" not in request.headers:
            return httpx.Response(401, content=b"challenge")
        assert isinstance(request.stream, httpx.AsyncByteStream)
        return httpx.Response(200, content=b"".join([c async for c in request.stream]))

    same_s = _TrackedSyncStream((b"same-sync",))
    with httpx.Client(
        transport=_SyncTransport(_same_auth_sync),
        auth=_SameRequestRetryAuth(),
        trust_env=False,
    ) as sc:
        r_same_s = sc.post("https://auth.test/protected", content=same_s)
    assert (r_same_s.status_code, r_same_s.content) == (200, b"same-sync")
    assert same_s.close_count == 0

    same_a = _TrackedAsyncStream((b"same-async",))
    async with httpx.AsyncClient(
        transport=_AsyncTransport(_same_auth_async),
        auth=_SameRequestRetryAuth(),
        trust_env=False,
    ) as ac:
        r_same_a = await ac.post("https://auth.test/protected", content=same_a)
    assert (r_same_a.status_code, r_same_a.content) == (200, b"same-async")
    assert same_a.close_count == 0

    # (d) Auth yielding wrong-polarity next_request on read() error keeps error
    wrong_async_in_sync = _TrackedAsyncStream()
    prev_s2 = _TrackedSyncStream()
    fail_r_s2 = _FailingReadSyncResponseStream()
    with httpx.Client(
        transport=_SyncTransport(lambda _r: httpx.Response(401, stream=fail_r_s2)),
        auth=_StreamingRetryAuth(wrong_async_in_sync),
        trust_env=False,
    ) as sc:
        with pytest.raises(httpx.ReadError, match="sync-resp-read-boom"):
            sc.post("https://auth.test/start", content=prev_s2)
    assert prev_s2.close_count == 1
    assert wrong_async_in_sync.close_count == 0

    wrong_sync_in_async = _TrackedSyncStream()
    prev_a2 = _TrackedAsyncStream()
    fail_r_a2 = _FailingReadAsyncResponseStream()

    async def _ret_fail_auth_a2(_r: httpx.Request) -> httpx.Response:
        return httpx.Response(401, stream=fail_r_a2)

    async with httpx.AsyncClient(
        transport=_AsyncTransport(_ret_fail_auth_a2),
        auth=_StreamingRetryAuth(wrong_sync_in_async),
        trust_env=False,
    ) as ac:
        with pytest.raises(httpx.ReadError, match="async-resp-read-boom"):
            await ac.post("https://auth.test/start", content=prev_a2)
    assert prev_a2.close_count == 1
    # PR-60B: AsyncClient closes mismatched SyncByteStream without masking read error.
    assert wrong_sync_in_async.close_count == 1

    # (e) Auth flow raising directly after 401 still closes response and request.stream
    class _BoomAfterRespAuth(httpx.Auth):
        def auth_flow(
            self, request: httpx.Request
        ) -> typing.Generator[httpx.Request, httpx.Response, None]:
            yield request
            raise RuntimeError("auth-post-resp-boom")

    boom_resp_s = _TrackedResponseSyncStream()
    boom_req_s = _TrackedSyncStream()
    with httpx.Client(
        transport=_SyncTransport(lambda _r: httpx.Response(401, stream=boom_resp_s)),
        auth=_BoomAfterRespAuth(),
        trust_env=False,
    ) as sc:
        with pytest.raises(RuntimeError, match="auth-post-resp-boom"):
            sc.post("https://auth.test/boom", content=boom_req_s)
    assert boom_resp_s.close_count == 1
    assert boom_req_s.close_count == 1

    boom_resp_a = _TrackedResponseAsyncStream()
    boom_req_a = _TrackedAsyncStream()

    async def _ret_boom_resp_a(_r: httpx.Request) -> httpx.Response:
        return httpx.Response(401, stream=boom_resp_a)

    async with httpx.AsyncClient(
        transport=_AsyncTransport(_ret_boom_resp_a),
        auth=_BoomAfterRespAuth(),
        trust_env=False,
    ) as ac:
        with pytest.raises(RuntimeError, match="auth-post-resp-boom"):
            await ac.post("https://auth.test/boom", content=boom_req_a)
    assert boom_resp_a.close_count == 1
    assert boom_req_a.close_count == 1


# ---------------------------------------------------------------------------
# 4. Finding #1: Stale hop-1 request in _send_handling_auth after redirects
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr35b_redirect_before_auth_401_avoids_double_close() -> None:
    digest_hdr = 'Digest realm="test", nonce="abc123", qop="auth"'

    # (a) POST (stream1) -> 302 GET /login -> 401 DigestAuth -> retry 200 OK
    def _digest_redir_sync(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/start":
            return httpx.Response(302, headers={"Location": "/login"})
        assert request.method == "GET"
        if "authorization" not in request.headers:
            return httpx.Response(401, headers={"WWW-Authenticate": digest_hdr})
        return httpx.Response(200, text="digest-ok")

    async def _digest_redir_async(request: httpx.Request) -> httpx.Response:
        return _digest_redir_sync(request)

    s1 = _TrackedSyncStream()
    with httpx.Client(
        transport=_SyncTransport(_digest_redir_sync),
        auth=httpx.DigestAuth("user", "pass"),
        follow_redirects=True,
        trust_env=False,
    ) as sc:
        rs = sc.post("https://auth-redir.test/start", content=s1)
    assert (rs.status_code, rs.text) == (200, "digest-ok")
    assert s1.close_count == 1

    a1 = _TrackedAsyncStream(checkpoint_on_aclose=True)
    async with httpx.AsyncClient(
        transport=_AsyncTransport(_digest_redir_async),
        auth=httpx.DigestAuth("user", "pass"),
        follow_redirects=True,
        trust_env=False,
    ) as ac:
        ra = await ac.post("https://auth-redir.test/start", content=a1)
    assert (ra.status_code, ra.text) == (200, "digest-ok")
    assert a1.close_count == 1

    # (b) POST (stream1) -> 302 GET /login -> 401 with failing response.read()/aread()
    fail_s = _FailingReadSyncResponseStream()

    def _digest_fail_read_sync(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/start":
            return httpx.Response(302, headers={"Location": "/login"})
        return httpx.Response(
            401, headers={"WWW-Authenticate": digest_hdr}, stream=fail_s
        )

    s2 = _TrackedSyncStream()
    with httpx.Client(
        transport=_SyncTransport(_digest_fail_read_sync),
        auth=httpx.DigestAuth("user", "pass"),
        follow_redirects=True,
        trust_env=False,
    ) as sc:
        with pytest.raises(httpx.ReadError, match="sync-resp-read-boom"):
            sc.post("https://auth-redir.test/start", content=s2)
    assert fail_s.close_count == 1
    assert s2.close_count == 1

    fail_a = _FailingReadAsyncResponseStream()

    async def _digest_fail_read_async(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/start":
            return httpx.Response(302, headers={"Location": "/login"})
        return httpx.Response(
            401, headers={"WWW-Authenticate": digest_hdr}, stream=fail_a
        )

    a2 = _TrackedAsyncStream(checkpoint_on_aclose=True)
    async with httpx.AsyncClient(
        transport=_AsyncTransport(_digest_fail_read_async),
        auth=httpx.DigestAuth("user", "pass"),
        follow_redirects=True,
        trust_env=False,
    ) as ac:
        with pytest.raises(httpx.ReadError, match="async-resp-read-boom"):
            await ac.post("https://auth-redir.test/start", content=a2)
    assert fail_a.close_count == 1
    assert a2.close_count == 1

    # (c) Hop-2 distinct stream is closed (not leaked) & hop-1 stream is closed once
    class _RaiseOn401Auth(httpx.Auth):
        def auth_flow(
            self, request: httpx.Request
        ) -> typing.Generator[httpx.Request, httpx.Response, None]:
            resp = yield request
            assert resp.status_code == 401
            raise RuntimeError("auth-401-boom")

    hop1_s = _TrackedSyncStream()
    hop2_s = _TrackedSyncStream()
    resp401_s = _TrackedResponseSyncStream()

    class _Hop2StreamSyncClient(httpx.Client):
        def _build_redirect_request(
            self, request: httpx.Request, response: httpx.Response
        ) -> httpx.Request:
            return httpx.Request("POST", "https://auth-redir.test/hop2", stream=hop2_s)

    def _hop2_401_sync(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/start":
            return httpx.Response(302, headers={"Location": "/hop2"})
        return httpx.Response(401, stream=resp401_s)

    with _Hop2StreamSyncClient(
        transport=_SyncTransport(_hop2_401_sync),
        auth=_RaiseOn401Auth(),
        follow_redirects=True,
        trust_env=False,
    ) as sc:
        with pytest.raises(RuntimeError, match="auth-401-boom"):
            sc.post("https://auth-redir.test/start", content=hop1_s)
    assert resp401_s.close_count == 1
    assert hop1_s.close_count == 1
    assert hop2_s.close_count == 1

    hop1_a = _TrackedAsyncStream(checkpoint_on_aclose=True)
    hop2_a = _TrackedAsyncStream(checkpoint_on_aclose=True)
    resp401_a = _TrackedResponseAsyncStream()

    class _Hop2StreamAsyncClient(httpx.AsyncClient):
        def _build_redirect_request(
            self, request: httpx.Request, response: httpx.Response
        ) -> httpx.Request:
            return httpx.Request("POST", "https://auth-redir.test/hop2", stream=hop2_a)

    async def _hop2_401_async(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/start":
            return httpx.Response(302, headers={"Location": "/hop2"})
        return httpx.Response(401, stream=resp401_a)

    async with _Hop2StreamAsyncClient(
        transport=_AsyncTransport(_hop2_401_async),
        auth=_RaiseOn401Auth(),
        follow_redirects=True,
        trust_env=False,
    ) as ac:
        with pytest.raises(RuntimeError, match="auth-401-boom"):
            await ac.post("https://auth-redir.test/start", content=hop1_a)
    assert resp401_a.close_count == 1
    assert hop1_a.close_count == 1
    assert hop2_a.close_count == 1


# ---------------------------------------------------------------------------
# 5. Finding #3: Error-cleanup isolation & non-error close propagation
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr35b_cleanup_error_isolation_and_normal_prev_close_propagation() -> (
    None
):
    # (a) Redirect drain ReadError + request.stream.close() raising ->
    #     next_request.stream STILL closes and ReadError is NOT masked
    prev_s = _TrackedSyncStream(close_error=RuntimeError("prev-close-err"))
    next_s = _TrackedSyncStream(close_error=RuntimeError("next-close-err"))
    fail_r_s = _FailingReadSyncResponseStream()

    class _RedirIsoSyncClient(httpx.Client):
        def _build_redirect_request(
            self, request: httpx.Request, response: httpx.Response
        ) -> httpx.Request:
            return httpx.Request("POST", "https://iso.test/next", stream=next_s)

    with _RedirIsoSyncClient(
        transport=_SyncTransport(
            lambda _r: httpx.Response(
                302, headers={"Location": "/next"}, stream=fail_r_s
            )
        ),
        follow_redirects=True,
        trust_env=False,
    ) as sc_iso:
        with pytest.raises(httpx.ReadError, match="sync-resp-read-boom"):
            sc_iso.post("https://iso.test/start", content=prev_s)
    assert fail_r_s.close_count == 1
    assert prev_s.close_count == 1
    assert next_s.close_count == 1

    prev_a = _TrackedAsyncStream(
        checkpoint_on_aclose=True, close_error=RuntimeError("prev-aclose-err")
    )
    next_a = _TrackedAsyncStream(
        checkpoint_on_aclose=True, close_error=RuntimeError("next-aclose-err")
    )
    fail_r_a = _FailingReadAsyncResponseStream()

    class _RedirIsoAsyncClient(httpx.AsyncClient):
        def _build_redirect_request(
            self, request: httpx.Request, response: httpx.Response
        ) -> httpx.Request:
            return httpx.Request("POST", "https://iso.test/next", stream=next_a)

    async def _ret_fail_redir_a(_r: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "/next"}, stream=fail_r_a)

    async with _RedirIsoAsyncClient(
        transport=_AsyncTransport(_ret_fail_redir_a),
        follow_redirects=True,
        trust_env=False,
    ) as ac_iso:
        with pytest.raises(httpx.ReadError, match="async-resp-read-boom"):
            await ac_iso.post("https://iso.test/start", content=prev_a)
    assert fail_r_a.close_count == 1
    assert prev_a.close_count == 1
    assert next_a.close_count == 1

    # (b) Auth retry ReadError + request.stream.close() raising ->
    #     next_request.stream STILL closes and ReadError is NOT masked
    class _RetryAuth(httpx.Auth):
        def __init__(self, next_stream: httpx.SyncByteStream | httpx.AsyncByteStream):
            self._next_stream = next_stream

        def auth_flow(
            self, request: httpx.Request
        ) -> typing.Generator[httpx.Request, httpx.Response, None]:
            resp = yield request
            assert resp.status_code == 401
            yield httpx.Request(
                "POST", "https://iso.test/retry", stream=self._next_stream
            )

    auth_prev_s = _TrackedSyncStream(close_error=RuntimeError("auth-prev-close"))
    auth_next_s = _TrackedSyncStream(close_error=RuntimeError("auth-next-close"))
    auth_fail_s = _FailingReadSyncResponseStream()
    with httpx.Client(
        transport=_SyncTransport(lambda _r: httpx.Response(401, stream=auth_fail_s)),
        auth=_RetryAuth(auth_next_s),
        trust_env=False,
    ) as sc_auth:
        with pytest.raises(httpx.ReadError, match="sync-resp-read-boom"):
            sc_auth.post("https://iso.test/auth", content=auth_prev_s)
    assert auth_fail_s.close_count == 1
    assert auth_prev_s.close_count == 1
    assert auth_next_s.close_count == 1

    auth_prev_a = _TrackedAsyncStream(
        checkpoint_on_aclose=True, close_error=RuntimeError("auth-prev-aclose")
    )
    auth_next_a = _TrackedAsyncStream(
        checkpoint_on_aclose=True, close_error=RuntimeError("auth-next-aclose")
    )
    auth_fail_a = _FailingReadAsyncResponseStream()

    async def _ret_auth_fail_a(_r: httpx.Request) -> httpx.Response:
        return httpx.Response(401, stream=auth_fail_a)

    async with httpx.AsyncClient(
        transport=_AsyncTransport(_ret_auth_fail_a),
        auth=_RetryAuth(auth_next_a),
        trust_env=False,
    ) as ac_auth:
        with pytest.raises(httpx.ReadError, match="async-resp-read-boom"):
            await ac_auth.post("https://iso.test/auth", content=auth_prev_a)
    assert auth_fail_a.close_count == 1
    assert auth_prev_a.close_count == 1
    assert auth_next_a.close_count == 1

    # (c) Normal redirect transition: prev_stream.close() error propagates,
    #     next_stream closes ONCE (unmasking), and prev_stream is not double-closed
    norm_prev_s = _TrackedSyncStream(close_error=RuntimeError("normal-prev-close-boom"))
    norm_next_s = _TrackedSyncStream(close_error=RuntimeError("secondary-next-close"))

    class _NormCloseSyncClient(httpx.Client):
        def _build_redirect_request(
            self, request: httpx.Request, response: httpx.Response
        ) -> httpx.Request:
            return httpx.Request("POST", "https://iso.test/next", stream=norm_next_s)

    with _NormCloseSyncClient(
        transport=_SyncTransport(
            lambda _r: httpx.Response(302, headers={"Location": "/next"}, content=b"ok")
        ),
        follow_redirects=True,
        trust_env=False,
    ) as sc_norm:
        with pytest.raises(RuntimeError, match="normal-prev-close-boom"):
            sc_norm.post("https://iso.test/start", content=norm_prev_s)
    assert norm_prev_s.close_count == 1
    assert norm_next_s.close_count == 1

    norm_prev_a = _TrackedAsyncStream(
        checkpoint_on_aclose=True,
        close_error=RuntimeError("normal-prev-aclose-boom"),
    )
    norm_next_a = _TrackedAsyncStream(
        checkpoint_on_aclose=True,
        close_error=RuntimeError("secondary-next-aclose"),
    )

    class _NormCloseAsyncClient(httpx.AsyncClient):
        def _build_redirect_request(
            self, request: httpx.Request, response: httpx.Response
        ) -> httpx.Request:
            return httpx.Request("POST", "https://iso.test/next", stream=norm_next_a)

    async def _ret_302_ok_a(_r: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "/next"}, content=b"ok")

    async with _NormCloseAsyncClient(
        transport=_AsyncTransport(_ret_302_ok_a),
        follow_redirects=True,
        trust_env=False,
    ) as ac_norm:
        with pytest.raises(RuntimeError, match="normal-prev-aclose-boom"):
            await ac_norm.post("https://iso.test/start", content=norm_prev_a)
    assert norm_prev_a.close_count == 1
    assert norm_next_a.close_count == 1


# ---------------------------------------------------------------------------
# 6. Finding #3 (async): Real active cancellation shields stream cleanup
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr35b_async_active_cancellation_shields_stream_cleanup() -> None:
    class _CancellingAsyncResponseStream(httpx.AsyncByteStream):
        def __init__(self, scope: anyio.CancelScope) -> None:
            self._scope = scope
            self.close_count = 0

        async def __aiter__(self) -> typing.AsyncIterator[bytes]:
            self._scope.cancel()
            await anyio.lowlevel.checkpoint()
            yield b""  # pragma: no cover

        async def aclose(self) -> None:
            await anyio.lowlevel.checkpoint()
            self.close_count += 1

    # (a) Cancellation during redirect drain await response.aread()
    prev_redir = _TrackedAsyncStream(checkpoint_on_aclose=True)
    next_redir = _TrackedAsyncStream(checkpoint_on_aclose=True)

    class _CancelRedirClient(httpx.AsyncClient):
        def _build_redirect_request(
            self, request: httpx.Request, response: httpx.Response
        ) -> httpx.Request:
            return httpx.Request("POST", "https://cancel.test/next", stream=next_redir)

    with anyio.CancelScope() as scope_redir:
        cancel_resp_redir = _CancellingAsyncResponseStream(scope_redir)

        async def _ret_cancel_redir(_r: httpx.Request) -> httpx.Response:
            return httpx.Response(
                302, headers={"Location": "/next"}, stream=cancel_resp_redir
            )

        async with _CancelRedirClient(
            transport=_AsyncTransport(_ret_cancel_redir),
            follow_redirects=True,
            trust_env=False,
        ) as ac_redir:
            await ac_redir.post("https://cancel.test/start", content=prev_redir)
    assert scope_redir.cancelled_caught is True
    assert cancel_resp_redir.close_count == 1
    assert prev_redir.close_count == 1
    assert next_redir.close_count == 1

    # (b) Cancellation during async response hook
    hook_req_stream = _TrackedAsyncStream(checkpoint_on_aclose=True)
    hook_resp_stream = _TrackedResponseAsyncStream(checkpoint_on_aclose=True)

    with anyio.CancelScope() as scope_hook:

        async def _cancel_hook(response: httpx.Response) -> None:
            scope_hook.cancel()
            await anyio.lowlevel.checkpoint()

        async def _ret_hook_resp(_r: httpx.Request) -> httpx.Response:
            return httpx.Response(200, stream=hook_resp_stream)

        async with httpx.AsyncClient(
            transport=_AsyncTransport(_ret_hook_resp),
            event_hooks={"response": [_cancel_hook]},
            trust_env=False,
        ) as ac_hook:
            await ac_hook.post("https://cancel.test/hook", content=hook_req_stream)
    assert scope_hook.cancelled_caught is True
    assert hook_resp_stream.close_count == 1
    assert hook_req_stream.close_count == 1

    # (c) Cancellation during AsyncClient.send() await response.aread()
    send_req_stream = _TrackedAsyncStream(checkpoint_on_aclose=True)
    with anyio.CancelScope() as scope_send:
        cancel_resp_send = _CancellingAsyncResponseStream(scope_send)

        async def _ret_cancel_send(_r: httpx.Request) -> httpx.Response:
            return httpx.Response(200, stream=cancel_resp_send)

        async with httpx.AsyncClient(
            transport=_AsyncTransport(_ret_cancel_send),
            trust_env=False,
        ) as ac_send:
            await ac_send.post("https://cancel.test/send", content=send_req_stream)
    assert scope_send.cancelled_caught is True
    assert cancel_resp_send.close_count == 1
    assert send_req_stream.close_count == 1


# ---------------------------------------------------------------------------
# 7. Finding #4: send() read() errors, _send_single_request post-transport
#    errors, and _send_handling_auth finally auth_flow.close()/aclose() errors
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr35b_send_read_single_request_cookie_and_auth_finally_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # (a) Client.send() / AsyncClient.send() read()/aread() failure on non-redirect 200
    send_req_s = _TrackedSyncStream()
    send_fail_s = _FailingReadSyncResponseStream()
    with httpx.Client(
        transport=_SyncTransport(lambda _r: httpx.Response(200, stream=send_fail_s)),
        trust_env=False,
    ) as sc:
        with pytest.raises(httpx.ReadError, match="sync-resp-read-boom"):
            sc.post("https://send.test/200", content=send_req_s)
    assert send_fail_s.close_count == 1
    assert send_req_s.close_count == 1

    send_req_a = _TrackedAsyncStream(checkpoint_on_aclose=True)
    send_fail_a = _FailingReadAsyncResponseStream()

    async def _ret_send_fail_a(_r: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=send_fail_a)

    async with httpx.AsyncClient(
        transport=_AsyncTransport(_ret_send_fail_a),
        trust_env=False,
    ) as ac:
        with pytest.raises(httpx.ReadError, match="async-resp-read-boom"):
            await ac.post("https://send.test/200", content=send_req_a)
    assert send_fail_a.close_count == 1
    assert send_req_a.close_count == 1

    # (b) send() read()/aread() failure AFTER POST -> 302 -> GET 200 does NOT
    #     double-close hop-1 stream
    redir_s = _TrackedSyncStream()
    redir_fail_s = _FailingReadSyncResponseStream()

    def _redir_then_fail_sync(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/step1":
            return httpx.Response(302, headers={"Location": "/step2"})
        return httpx.Response(200, stream=redir_fail_s)

    with httpx.Client(
        transport=_SyncTransport(_redir_then_fail_sync),
        follow_redirects=True,
        trust_env=False,
    ) as sc:
        with pytest.raises(httpx.ReadError, match="sync-resp-read-boom"):
            sc.post("https://send.test/step1", content=redir_s)
    assert redir_fail_s.close_count == 1
    assert redir_s.close_count == 1

    redir_a = _TrackedAsyncStream(checkpoint_on_aclose=True)
    redir_fail_a = _FailingReadAsyncResponseStream()

    async def _redir_then_fail_async(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/step1":
            return httpx.Response(302, headers={"Location": "/step2"})
        return httpx.Response(200, stream=redir_fail_a)

    async with httpx.AsyncClient(
        transport=_AsyncTransport(_redir_then_fail_async),
        follow_redirects=True,
        trust_env=False,
    ) as ac:
        with pytest.raises(httpx.ReadError, match="async-resp-read-boom"):
            await ac.post("https://send.test/step1", content=redir_a)
    assert redir_fail_a.close_count == 1
    assert redir_a.close_count == 1

    # (c) _send_single_request post-transport cookies.extract_cookies failure
    #     closes both response and request.stream without masking cookie error
    cookie_req_s = _TrackedSyncStream(close_error=RuntimeError("ignored-close"))
    cookie_resp_s = _TrackedResponseSyncStream()

    def _cookie_boom(response: httpx.Response) -> None:
        raise RuntimeError("cookie-extract-boom")

    with httpx.Client(
        transport=_SyncTransport(lambda _r: httpx.Response(200, stream=cookie_resp_s)),
        trust_env=False,
    ) as sc:
        monkeypatch.setattr(sc.cookies, "extract_cookies", _cookie_boom)
        with pytest.raises(RuntimeError, match="cookie-extract-boom"):
            sc.post("https://cookie.test/fail", content=cookie_req_s)
    assert cookie_resp_s.close_count == 1
    assert cookie_req_s.close_count == 1

    cookie_req_a = _TrackedAsyncStream(
        checkpoint_on_aclose=True, close_error=RuntimeError("ignored-aclose")
    )
    cookie_resp_a = _TrackedResponseAsyncStream()

    async def _ret_cookie_resp_a(_r: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=cookie_resp_a)

    async with httpx.AsyncClient(
        transport=_AsyncTransport(_ret_cookie_resp_a),
        trust_env=False,
    ) as ac:
        monkeypatch.setattr(ac.cookies, "extract_cookies", _cookie_boom)
        with pytest.raises(RuntimeError, match="cookie-extract-boom"):
            await ac.post("https://cookie.test/fail", content=cookie_req_a)
    assert cookie_resp_a.close_count == 1
    assert cookie_req_a.close_count == 1

    # (d) _send_handling_auth finally: auth_flow.close()/aclose() raising
    #     (both response is not None AND response is None after prior error)
    class _FailingCloseSyncFlow(
        collections.abc.Generator[httpx.Request, httpx.Response, None]
    ):
        def __init__(self, request: httpx.Request, *, retry_once: bool) -> None:
            self._request = request
            self._retry_once = retry_once
            self._step = 0

        def send(self, value: httpx.Response | None) -> httpx.Request:
            if self._step == 0:
                self._step = 1
                return self._request
            if self._step == 1 and self._retry_once:
                self._step = 2
                return self._request
            raise StopIteration

        def throw(
            self, typ: typing.Any, val: typing.Any = None, tb: typing.Any = None
        ) -> httpx.Request:
            raise typ  # pragma: no cover

        def close(self) -> None:
            raise RuntimeError("sync-auth-flow-close-boom")

    class _FailingCloseAsyncFlow(
        collections.abc.AsyncGenerator[httpx.Request, httpx.Response]
    ):
        def __init__(self, request: httpx.Request, *, retry_once: bool) -> None:
            self._request = request
            self._retry_once = retry_once
            self._step = 0

        async def asend(self, value: httpx.Response | None) -> httpx.Request:
            if self._step == 0:
                self._step = 1
                return self._request
            if self._step == 1 and self._retry_once:
                self._step = 2
                return self._request
            raise StopAsyncIteration

        async def athrow(
            self, typ: typing.Any, val: typing.Any = None, tb: typing.Any = None
        ) -> httpx.Request:
            raise typ  # pragma: no cover

        async def aclose(self) -> None:
            await anyio.lowlevel.checkpoint()
            raise RuntimeError("async-auth-flow-aclose-boom")

    class _FailingCloseAuth(httpx.Auth):
        def __init__(self, *, retry_once: bool) -> None:
            self._retry_once = retry_once

        def sync_auth_flow(
            self, request: httpx.Request
        ) -> typing.Generator[httpx.Request, httpx.Response, None]:
            return _FailingCloseSyncFlow(request, retry_once=self._retry_once)

        def async_auth_flow(
            self, request: httpx.Request
        ) -> typing.AsyncGenerator[httpx.Request, httpx.Response]:
            return _FailingCloseAsyncFlow(request, retry_once=self._retry_once)

    # (d.1) StopIteration -> return response -> auth_flow.close() raises (resp open)
    fin_req_s = _TrackedSyncStream()
    fin_resp_s = _TrackedResponseSyncStream()
    with httpx.Client(
        transport=_SyncTransport(lambda _r: httpx.Response(200, stream=fin_resp_s)),
        auth=_FailingCloseAuth(retry_once=False),
        trust_env=False,
    ) as sc:
        with pytest.raises(RuntimeError, match="sync-auth-flow-close-boom"):
            sc.post("https://auth-fin.test/ok", content=fin_req_s)
    assert fin_resp_s.close_count == 1
    assert fin_req_s.close_count == 1

    fin_req_a = _TrackedAsyncStream(checkpoint_on_aclose=True)
    fin_resp_a = _TrackedResponseAsyncStream(checkpoint_on_aclose=True)

    async def _ret_fin_resp_a(_r: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=fin_resp_a)

    async with httpx.AsyncClient(
        transport=_AsyncTransport(_ret_fin_resp_a),
        auth=_FailingCloseAuth(retry_once=False),
        trust_env=False,
    ) as ac:
        with pytest.raises(RuntimeError, match="async-auth-flow-aclose-boom"):
            await ac.post("https://auth-fin.test/ok", content=fin_req_a)
    assert fin_resp_a.close_count == 1
    assert fin_req_a.close_count == 1

    # (d.2) Prior ReadError already closed response & request.stream (response=None),
    #       then auth_flow.close() raises -> NO double-close!
    fin_err_req_s = _TrackedSyncStream()
    fin_err_resp_s = _FailingReadSyncResponseStream()
    with httpx.Client(
        transport=_SyncTransport(lambda _r: httpx.Response(401, stream=fin_err_resp_s)),
        auth=_FailingCloseAuth(retry_once=True),
        trust_env=False,
    ) as sc:
        with pytest.raises(RuntimeError, match="sync-auth-flow-close-boom"):
            sc.post("https://auth-fin.test/err", content=fin_err_req_s)
    assert fin_err_resp_s.close_count == 1
    assert fin_err_req_s.close_count == 1

    fin_err_req_a = _TrackedAsyncStream(checkpoint_on_aclose=True)
    fin_err_resp_a = _FailingReadAsyncResponseStream()

    async def _ret_fin_err_resp_a(_r: httpx.Request) -> httpx.Response:
        return httpx.Response(401, stream=fin_err_resp_a)

    async with httpx.AsyncClient(
        transport=_AsyncTransport(_ret_fin_err_resp_a),
        auth=_FailingCloseAuth(retry_once=True),
        trust_env=False,
    ) as ac:
        with pytest.raises(RuntimeError, match="async-auth-flow-aclose-boom"):
            await ac.post("https://auth-fin.test/err", content=fin_err_req_a)
    assert fin_err_resp_a.close_count == 1
    assert fin_err_req_a.close_count == 1
