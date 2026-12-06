from __future__ import annotations

import pickle
import typing

import pytest

import httpx


class _TrackedSyncStream(httpx.SyncByteStream):
    def __init__(
        self,
        chunks: list[bytes] | None = None,
        *,
        fail_on_iter: bool = False,
    ) -> None:
        self._chunks = chunks if chunks is not None else [b"body"]
        self._fail_on_iter = fail_on_iter
        self.closed = 0

    def __iter__(self) -> typing.Iterator[bytes]:
        for chunk in self._chunks:
            yield chunk
        if self._fail_on_iter:
            raise RuntimeError("sync read boom")

    def close(self) -> None:
        self.closed += 1


class _TrackedAsyncStream(httpx.AsyncByteStream):
    def __init__(
        self,
        chunks: list[bytes] | None = None,
        *,
        fail_on_iter: bool = False,
    ) -> None:
        self._chunks = chunks if chunks is not None else [b"body"]
        self._fail_on_iter = fail_on_iter
        self.closed = 0

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk
        if self._fail_on_iter:
            raise RuntimeError("async read boom")

    async def aclose(self) -> None:
        self.closed += 1


@pytest.mark.anyio
async def test_pr71f_bug3_read_failure_no_double_close_and_swap_then_read_no_leak() -> (
    None
):
    # --- A. Mid-read failure in hook -> closed == 1 (no double-close) ---
    s_hook_fail = _TrackedSyncStream(fail_on_iter=True)
    with httpx.Client(
        transport=httpx.MockTransport(lambda r: httpx.Response(200)),
        event_hooks={"request": [lambda r: r.read()]},
    ) as sc:
        with pytest.raises(RuntimeError, match="sync read boom"):
            sc.post("https://example.com/", content=s_hook_fail)
    assert s_hook_fail.closed == 1

    a_hook_fail = _TrackedAsyncStream(fail_on_iter=True)

    async def _ah_read(r: httpx.Request) -> None:
        await r.aread()

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200)),
        event_hooks={"request": [_ah_read]},
    ) as ac:
        with pytest.raises(RuntimeError, match="async read boom"):
            await ac.post("https://example.com/", content=a_hook_fail)
    assert a_hook_fail.closed == 1

    # --- B. Mid-read failure in Auth Turn 1 -> closed == 1 ---
    class _AuthTurn1ReadFail(httpx.Auth):
        def sync_auth_flow(
            self, request: httpx.Request
        ) -> typing.Generator[httpx.Request, httpx.Response, None]:
            request.read()
            yield request  # pragma: no cover

        async def async_auth_flow(
            self, request: httpx.Request
        ) -> typing.AsyncGenerator[httpx.Request, httpx.Response]:
            await request.aread()
            yield request  # pragma: no cover

    s_t1_fail = _TrackedSyncStream(fail_on_iter=True)
    with httpx.Client(
        transport=httpx.MockTransport(lambda r: httpx.Response(200))
    ) as sc:
        with pytest.raises(RuntimeError, match="sync read boom"):
            sc.post(
                "https://example.com/", content=s_t1_fail, auth=_AuthTurn1ReadFail()
            )
    assert s_t1_fail.closed == 1

    a_t1_fail = _TrackedAsyncStream(fail_on_iter=True)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200))
    ) as ac:
        with pytest.raises(RuntimeError, match="async read boom"):
            await ac.post(
                "https://example.com/", content=a_t1_fail, auth=_AuthTurn1ReadFail()
            )
    assert a_t1_fail.closed == 1

    # --- C. Mid-read failure in Auth Turn 2 -> closed == 1 ---
    class _NoReadTransport(httpx.BaseTransport, httpx.AsyncBaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(401)

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(401)

    class _AuthTurn2ReadFail(httpx.Auth):
        def sync_auth_flow(
            self, request: httpx.Request
        ) -> typing.Generator[httpx.Request, httpx.Response, None]:
            yield request
            request.read()
            yield request  # pragma: no cover

        async def async_auth_flow(
            self, request: httpx.Request
        ) -> typing.AsyncGenerator[httpx.Request, httpx.Response]:
            yield request
            await request.aread()
            yield request  # pragma: no cover

    s_t2_fail = _TrackedSyncStream(fail_on_iter=True)
    with httpx.Client(transport=_NoReadTransport()) as sc:
        with pytest.raises(RuntimeError, match="sync read boom"):
            sc.post(
                "https://example.com/", content=s_t2_fail, auth=_AuthTurn2ReadFail()
            )
    assert s_t2_fail.closed == 1

    a_t2_fail = _TrackedAsyncStream(fail_on_iter=True)
    async with httpx.AsyncClient(transport=_NoReadTransport()) as ac:
        with pytest.raises(RuntimeError, match="async read boom"):
            await ac.post(
                "https://example.com/", content=a_t2_fail, auth=_AuthTurn2ReadFail()
            )
    assert a_t2_fail.closed == 1

    # --- D. Swap-then-read-then-raise in hook -> s_old closed == 1 ---
    sh_old, sh_new = _TrackedSyncStream(), _TrackedSyncStream()

    def _sync_swap_read_fail(r: httpx.Request) -> None:
        r.stream = sh_new
        r.read()
        raise RuntimeError("hook-boom")

    with httpx.Client(
        transport=httpx.MockTransport(lambda r: httpx.Response(200)),
        event_hooks={"request": [_sync_swap_read_fail]},
    ) as sc:
        with pytest.raises(RuntimeError, match="hook-boom"):
            sc.post("https://example.com/", content=sh_old)
    assert (sh_old.closed, sh_new.closed) == (1, 1)

    ah_old, ah_new = _TrackedAsyncStream(), _TrackedAsyncStream()

    async def _async_swap_read_fail(r: httpx.Request) -> None:
        r.stream = ah_new
        await r.aread()
        raise RuntimeError("hook-boom")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200)),
        event_hooks={"request": [_async_swap_read_fail]},
    ) as ac:
        with pytest.raises(RuntimeError, match="hook-boom"):
            await ac.post("https://example.com/", content=ah_old)
    assert (ah_old.closed, ah_new.closed) == (1, 1)

    # --- E. Swap-then-read in Auth Turn 1 & Turn 2 -> old stream closed == 1 ---
    sa1_old, sa1_new = _TrackedSyncStream(), _TrackedSyncStream()
    aa1_old, aa1_new = _TrackedAsyncStream(), _TrackedAsyncStream()

    class _AuthTurn1SwapRead(httpx.Auth):
        def sync_auth_flow(
            self, request: httpx.Request
        ) -> typing.Generator[httpx.Request, httpx.Response, None]:
            request.stream = sa1_new
            request.read()
            yield request

        async def async_auth_flow(
            self, request: httpx.Request
        ) -> typing.AsyncGenerator[httpx.Request, httpx.Response]:
            request.stream = aa1_new
            await request.aread()
            yield request

    with httpx.Client(
        transport=httpx.MockTransport(lambda r: httpx.Response(200))
    ) as sc:
        assert (
            sc.post(
                "https://example.com/", content=sa1_old, auth=_AuthTurn1SwapRead()
            ).status_code
            == 200
        )
    assert (sa1_old.closed, sa1_new.closed) == (1, 1)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200))
    ) as ac:
        assert (
            await ac.post(
                "https://example.com/", content=aa1_old, auth=_AuthTurn1SwapRead()
            )
        ).status_code == 200
    assert (aa1_old.closed, aa1_new.closed) == (1, 1)

    class _One401Then200(httpx.BaseTransport, httpx.AsyncBaseTransport):
        def __init__(self) -> None:
            self.n = 0

        def handle_request(self, request: httpx.Request) -> httpx.Response:
            self.n += 1
            return httpx.Response(401 if self.n == 1 else 200)

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            self.n += 1
            return httpx.Response(401 if self.n == 1 else 200)

    sa2_old, sa2_new = _TrackedSyncStream(), _TrackedSyncStream()
    aa2_old, aa2_new = _TrackedAsyncStream(), _TrackedAsyncStream()

    class _AuthTurn2SwapRead(httpx.Auth):
        def sync_auth_flow(
            self, request: httpx.Request
        ) -> typing.Generator[httpx.Request, httpx.Response, None]:
            yield request
            request.stream = sa2_new
            request.read()
            yield request

        async def async_auth_flow(
            self, request: httpx.Request
        ) -> typing.AsyncGenerator[httpx.Request, httpx.Response]:
            yield request
            request.stream = aa2_new
            await request.aread()
            yield request

    with httpx.Client(transport=_One401Then200()) as sc:
        assert (
            sc.post(
                "https://example.com/", content=sa2_old, auth=_AuthTurn2SwapRead()
            ).status_code
            == 200
        )
    assert (sa2_old.closed, sa2_new.closed) == (1, 1)

    async with httpx.AsyncClient(transport=_One401Then200()) as ac:
        assert (
            await ac.post(
                "https://example.com/", content=aa2_old, auth=_AuthTurn2SwapRead()
            )
        ).status_code == 200
    assert (aa2_old.closed, aa2_new.closed) == (1, 1)

    # --- F. Multiple reads append to _read_closed_streams & pickle works ---
    req_p = httpx.Request(
        "POST", "https://example.com/", content=_TrackedSyncStream(fail_on_iter=True)
    )
    with pytest.raises(RuntimeError, match="sync read boom"):
        req_p.read()
    req_p.stream = _TrackedSyncStream()
    assert req_p.read() == b"body"
    restored = pickle.loads(pickle.dumps(req_p))
    assert restored.content == b"body"

    req_pa = httpx.Request(
        "POST", "https://example.com/", content=_TrackedAsyncStream(fail_on_iter=True)
    )
    with pytest.raises(RuntimeError, match="async read boom"):
        await req_pa.aread()
    req_pa.stream = _TrackedAsyncStream()
    assert await req_pa.aread() == b"body"
    restored_a = pickle.loads(pickle.dumps(req_pa))
    assert restored_a.content == b"body"


@pytest.mark.parametrize("status_code", [301, 302, 303])
@pytest.mark.anyio
async def test_pr71f_asgi_partial_read_redirect_closes_custom_stream_once(
    status_code: int,
) -> None:
    async def _asgi_partial_redirect(
        scope: typing.MutableMapping[str, typing.Any],
        receive: typing.Callable[
            [], typing.Awaitable[typing.MutableMapping[str, typing.Any]]
        ],
        send: typing.Callable[
            [typing.MutableMapping[str, typing.Any]], typing.Awaitable[None]
        ],
    ) -> None:
        await receive()  # partial read: 1st chunk only
        await send(
            {
                "type": "http.response.start",
                "status": status_code,
                "headers": [(b"location", b"/target")],
            }
        )
        await send({"type": "http.response.body", "body": b""})

    a_direct = _TrackedAsyncStream([b"part1", b"part2"])
    t_asgi = httpx.ASGITransport(app=_asgi_partial_redirect)
    req_direct = httpx.Request("POST", "https://example.com/1", content=a_direct)
    resp_direct = await t_asgi.handle_async_request(req_direct)
    assert resp_direct.status_code == status_code
    assert a_direct.closed == 1

    a_via_client = _TrackedAsyncStream([b"part1", b"part2"])
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_asgi_partial_redirect),
        follow_redirects=False,
    ) as ac:
        resp_c = await ac.post("https://example.com/1", content=a_via_client)
        assert resp_c.status_code == status_code
    assert a_via_client.closed == 1

    # 301 PUT partial read keeps replayable custom AsyncByteStream open.
    if status_code == 301:
        a_put = _TrackedAsyncStream([b"part1", b"part2"])
        req_put = httpx.Request("PUT", "https://example.com/1", content=a_put)
        resp_put = await t_asgi.handle_async_request(req_put)
        assert resp_put.status_code == 301
        assert a_put.closed == 0


@pytest.mark.parametrize("method", ["HEAD", "GET"])
@pytest.mark.parametrize("read_hop1", [False, True])
@pytest.mark.anyio
async def test_pr71f_bug2_head_and_get_302_custom_stream_asgi_wsgi_parity(
    method: str,
    read_hop1: bool,
) -> None:
    def _wsgi_app(
        environ: typing.MutableMapping[str, typing.Any],
        start_response: typing.Callable[
            [str, list[tuple[str, str]]], typing.Callable[[bytes], typing.Any]
        ],
    ) -> typing.Iterable[bytes]:
        if environ["PATH_INFO"] == "/1":
            if read_hop1:
                environ["wsgi.input"].read()
            start_response("302 Found", [("Location", "/2")])
            return [b""]
        data = environ["wsgi.input"].read()
        start_response("200 OK", [])
        return [data]

    async def _asgi_app(
        scope: typing.MutableMapping[str, typing.Any],
        receive: typing.Callable[
            [], typing.Awaitable[typing.MutableMapping[str, typing.Any]]
        ],
        send: typing.Callable[
            [typing.MutableMapping[str, typing.Any]], typing.Awaitable[None]
        ],
    ) -> None:
        if scope["path"] == "/1":
            if read_hop1:
                await receive()
            await send(
                {
                    "type": "http.response.start",
                    "status": 302,
                    "headers": [(b"location", b"/2")],
                }
            )
            await send({"type": "http.response.body", "body": b""})
        else:
            msg = await receive()
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": msg["body"]})

    with httpx.Client(
        transport=httpx.WSGITransport(app=_wsgi_app), follow_redirects=True
    ) as sc:
        rw = sc.send(
            httpx.Request(method, "http://test/1", content=_TrackedSyncStream())
        )
        assert rw.status_code == 200

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_asgi_app), follow_redirects=True
    ) as ac:
        ra = await ac.send(
            httpx.Request(method, "http://test/1", content=_TrackedAsyncStream())
        )
        assert ra.status_code == 200
        if method == "GET":
            assert ra.content == b"body"


@pytest.mark.anyio
async def test_pr71f_bug5_and_bug6_wsgi_asgi_inner_iter_close_parity() -> None:
    class _DualOneShotIter:
        def __init__(
            self, *, fail_close: bool = False, fail_iter: bool = False
        ) -> None:
            self.sc = 0
            self.ac = 0
            self._fail_close = fail_close
            self._fail_iter = fail_iter

        def __iter__(self) -> _DualOneShotIter:
            return self

        def __next__(self) -> bytes:
            if self._fail_iter:
                raise RuntimeError("wsgi iter boom")
            raise StopIteration

        def close(self) -> None:
            self.sc += 1
            if self._fail_close:
                raise RuntimeError("sync inner close boom")

        def __aiter__(self) -> _DualOneShotIter:
            return self

        async def __anext__(self) -> bytes:
            raise StopAsyncIteration

        async def aclose(self) -> None:
            self.ac += 1
            if self._fail_close:
                raise RuntimeError("async inner aclose boom")

    class _SyncOnlyOneShotIter:
        def __init__(self) -> None:
            self.closed = 0

        def __iter__(self) -> _SyncOnlyOneShotIter:
            return self

        def __next__(self) -> bytes:
            raise StopIteration

        def close(self) -> None:
            self.closed += 1

    class _FileLikeIter:
        def __init__(self) -> None:
            self.closed = 0
            self.aclosed = 0
            self._done = False

        def read(self, size: int = -1) -> bytes:
            if self._done:
                return b""
            self._done = True
            return b"file"

        async def aread(self, size: int = -1) -> bytes:
            return self.read(size)

        def __iter__(self) -> _FileLikeIter:
            return self  # pragma: no cover

        def __next__(self) -> bytes:
            raise StopIteration  # pragma: no cover

        def __aiter__(self) -> _FileLikeIter:
            return self  # pragma: no cover

        async def __anext__(self) -> bytes:
            raise StopAsyncIteration  # pragma: no cover

        def close(self) -> None:
            self.closed += 1  # pragma: no cover

        async def aclose(self) -> None:
            self.aclosed += 1  # pragma: no cover

    def _wapp(
        environ: typing.MutableMapping[str, typing.Any],
        start_response: typing.Callable[
            [str, list[tuple[str, str]]], typing.Callable[[bytes], typing.Any]
        ],
    ) -> typing.Iterable[bytes]:
        start_response("200 OK", [])
        return [b"ok"]

    async def _aapp(
        scope: typing.MutableMapping[str, typing.Any],
        receive: typing.Callable[
            [], typing.Awaitable[typing.MutableMapping[str, typing.Any]]
        ],
        send: typing.Callable[
            [typing.MutableMapping[str, typing.Any]], typing.Awaitable[None]
        ],
    ) -> None:
        await receive()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    # 1. BUG-5: Raising inner close/aclose must NOT mask LocalProtocolError.
    d_err_s = _DualOneShotIter(fail_close=True)
    with pytest.raises(httpx.LocalProtocolError):
        httpx.WSGITransport(app=_wapp).handle_request(
            httpx.Request(
                "GET", "http://t/", headers={"X-Bad": "a\r\nb"}, content=d_err_s
            )
        )
    assert d_err_s.sc == 1

    d_err_a = _DualOneShotIter(fail_close=True)
    with pytest.raises(httpx.LocalProtocolError):
        await httpx.ASGITransport(app=_aapp).handle_async_request(
            httpx.Request(
                "GET", "http://t/", headers={"X-Bad": "a\r\nb"}, content=d_err_a
            )
        )
    assert d_err_a.ac == 1

    # 2. BUG-6: WSGITransport closes DualIter & one-shot Iterator matching ASGI.
    d_ok_s = _DualOneShotIter()
    assert (
        httpx.WSGITransport(app=_wapp)
        .handle_request(httpx.Request("POST", "http://t/", content=d_ok_s))
        .status_code
        == 200
    )
    assert d_ok_s.sc == 1

    d_ok_a = _DualOneShotIter()
    assert (
        await httpx.ASGITransport(app=_aapp).handle_async_request(
            httpx.Request("POST", "http://t/", content=d_ok_a)
        )
    ).status_code == 200
    assert d_ok_a.ac == 1

    s_only_err = _SyncOnlyOneShotIter()
    with pytest.raises(httpx.LocalProtocolError):
        httpx.WSGITransport(app=_wapp).handle_request(
            httpx.Request(
                "GET", "http://t/", headers={"X-Bad": "a\r\nb"}, content=s_only_err
            )
        )
    assert s_only_err.closed == 1

    s_only_ok = _SyncOnlyOneShotIter()
    assert (
        httpx.WSGITransport(app=_wapp)
        .handle_request(httpx.Request("POST", "http://t/", content=s_only_ok))
        .status_code
        == 200
    )
    assert s_only_ok.closed == 1

    # Mid-read failure in WSGITransport still closes inner iterator cleanly.
    d_read_boom = _DualOneShotIter(fail_iter=True, fail_close=True)
    with pytest.raises(RuntimeError, match="wsgi iter boom"):
        httpx.WSGITransport(app=_wapp).handle_request(
            httpx.Request("POST", "http://t/", content=d_read_boom)
        )
    assert d_read_boom.sc == 1

    # 3. File-like iterators with read()/aread() are NOT closed by WSGI or ASGI,
    #    non-callable close=False is ignored, and ByteStream LPE succeeds cleanly.
    f_sync = _FileLikeIter()
    httpx.WSGITransport(app=_wapp).handle_request(
        httpx.Request("POST", "http://t/", content=f_sync)
    )
    assert f_sync.closed == 0

    f_async = _FileLikeIter()
    await httpx.ASGITransport(app=_aapp).handle_async_request(
        httpx.Request("POST", "http://t/", content=f_async)
    )
    assert f_async.aclosed == 0

    class _NonCallableCloseIter:
        close = False

        def __iter__(self) -> _NonCallableCloseIter:
            return self

        def __next__(self) -> bytes:
            raise StopIteration

    assert (
        httpx.WSGITransport(app=_wapp)
        .handle_request(
            httpx.Request("POST", "http://t/", content=_NonCallableCloseIter())
        )
        .status_code
        == 200
    )
    with pytest.raises(httpx.LocalProtocolError):
        httpx.WSGITransport(app=_wapp).handle_request(
            httpx.Request("GET", "http://t/", headers={"X-Bad": "a\r\nb"})
        )
