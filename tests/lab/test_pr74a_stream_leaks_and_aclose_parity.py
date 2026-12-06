from __future__ import annotations

import time
import types
import typing

import anyio
import pytest

import httpx
import httpx._models as _models_mod
from httpx._client import BoundAsyncStream, BoundSyncStream
from httpx._content import AsyncIteratorByteStream, IteratorByteStream
from httpx._transports.default import AsyncResponseStream, ResponseStream


class _OneShotSyncIter:
    def __init__(self, chunks: list[bytes] | None = None) -> None:
        self._chunks = list(chunks or [])
        self._idx = 0
        self.close_calls = 0

    def __iter__(self) -> _OneShotSyncIter:
        return self

    def __next__(self) -> bytes:
        if self._idx >= len(self._chunks):
            raise StopIteration
        chunk = self._chunks[self._idx]
        self._idx += 1
        return chunk

    def close(self) -> None:
        self.close_calls += 1


class _OneShotAsyncIter:
    def __init__(self, chunks: list[bytes] | None = None) -> None:
        self._chunks = list(chunks or [])
        self._idx = 0
        self.aclose_calls = 0

    def __aiter__(self) -> _OneShotAsyncIter:
        return self

    async def __anext__(self) -> bytes:
        if self._idx >= len(self._chunks):
            raise StopAsyncIteration
        chunk = self._chunks[self._idx]
        self._idx += 1
        return chunk

    async def aclose(self) -> None:
        self.aclose_calls += 1


class _OneShotDualIter:
    def __init__(self, chunks: list[bytes] | None = None) -> None:
        self._chunks = list(chunks or [])
        self._idx = 0
        self.close_calls = 0
        self.aclose_calls = 0

    def __iter__(self) -> _OneShotDualIter:
        return self

    def __next__(self) -> bytes:
        if self._idx >= len(self._chunks):
            raise StopIteration
        chunk = self._chunks[self._idx]
        self._idx += 1
        return chunk

    def close(self) -> None:
        self.close_calls += 1

    def __aiter__(self) -> _OneShotDualIter:
        return self

    async def __anext__(self) -> bytes:
        if self._idx >= len(self._chunks):
            raise StopAsyncIteration
        chunk = self._chunks[self._idx]
        self._idx += 1
        return chunk

    async def aclose(self) -> None:
        self.aclose_calls += 1


class _FileLikeSyncIter:
    def __init__(self, data: bytes) -> None:
        self._data = data
        self._pos = 0
        self.close_calls = 0

    def read(self, size: int = 65536) -> bytes:
        if self._pos >= len(self._data):
            return b""
        chunk = self._data[self._pos : self._pos + size]
        self._pos += len(chunk)
        return chunk

    def __iter__(self) -> _FileLikeSyncIter:
        return self  # pragma: no cover

    def __next__(self) -> bytes:
        raise StopIteration  # pragma: no cover

    def close(self) -> None:
        self.close_calls += 1  # pragma: no cover


class _FileLikeAsyncIter:
    def __init__(self, data: bytes) -> None:
        self._data = data
        self._pos = 0
        self.aclose_calls = 0

    async def aread(self, size: int = 65536) -> bytes:
        if self._pos >= len(self._data):
            return b""
        chunk = self._data[self._pos : self._pos + size]
        self._pos += len(chunk)
        return chunk

    def __aiter__(self) -> _FileLikeAsyncIter:
        return self  # pragma: no cover

    async def __anext__(self) -> bytes:
        raise StopAsyncIteration  # pragma: no cover

    async def aclose(self) -> None:
        self.aclose_calls += 1  # pragma: no cover


class _FailingSyncStream(httpx.SyncByteStream):
    def __init__(self, *, fail_iter: bool) -> None:
        self._fail_iter = fail_iter
        self.close_calls = 0

    def __iter__(self) -> typing.Iterator[bytes]:
        if self._fail_iter:
            raise RuntimeError("sync iter boom")
        yield b"x"  # pragma: no cover

    def close(self) -> None:
        self.close_calls += 1


class _FailingAsyncStream(httpx.AsyncByteStream):
    def __init__(self, *, fail_iter: bool) -> None:
        self._fail_iter = fail_iter
        self.aclose_calls = 0

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        if self._fail_iter:
            raise RuntimeError("async aiter boom")
        yield b"x"  # pragma: no cover

    async def aclose(self) -> None:
        self.aclose_calls += 1


def test_finding_2_1_sync_oneshot_iterator_closed_without_closing_filelike() -> None:
    # 1. HTTPTransport LocalProtocolError closes one-shot Iterator once
    s_lpe = _OneShotSyncIter([b"a"])
    with httpx.HTTPTransport() as t:
        with pytest.raises(httpx.LocalProtocolError):
            t.handle_request(
                httpx.Request(
                    "POST",
                    "http://example.test/",
                    headers={"X-Bad": "a\r\nb"},
                    content=s_lpe,
                )
            )
    assert s_lpe.close_calls == 1

    # 2. Request.read() closes one-shot Iterator once
    s_read = _OneShotSyncIter([b"hi"])
    req = httpx.Request("POST", "http://example.test/", content=s_read)
    assert req.read() == b"hi"
    assert s_read.close_calls == 1

    # 3. 303 redirect closes discarded one-shot Iterator once
    s_redir = _OneShotSyncIter([b"body"])
    with httpx.Client(
        transport=httpx.MockTransport(
            lambda r: (
                httpx.Response(303, headers={"Location": "http://example.test/2"})
                if r.method == "POST"
                else httpx.Response(200, content=b"ok")
            )
        ),
        follow_redirects=True,
        trust_env=False,
    ) as client:
        assert client.post("http://example.test/1", content=s_redir).content == b"ok"
    assert s_redir.close_calls == 1

    # 4. Pre-send error closes one-shot Iterator once (incl. raising/non-callable)
    s_presend = _OneShotSyncIter([b"x"])
    with httpx.Client(trust_env=False) as client:
        with pytest.raises(httpx.InvalidURL):
            client.post("http://[::1", content=s_presend)
    assert s_presend.close_calls == 1

    class _RaiseCloseIter(_OneShotSyncIter):
        def close(self) -> None:
            super().close()
            raise RuntimeError("close err")

    s_raise_close = _RaiseCloseIter([b"x"])
    with httpx.Client(trust_env=False) as client:
        with pytest.raises(httpx.InvalidURL):
            client.post("http://[::1", content=s_raise_close)
    assert s_raise_close.close_calls == 1

    class _NonCallableCloseIter:
        close = False

        def __iter__(self) -> _NonCallableCloseIter:
            return self  # pragma: no cover

        def __next__(self) -> bytes:
            raise StopIteration  # pragma: no cover

    with httpx.Client(trust_env=False) as client:
        with pytest.raises(httpx.InvalidURL):
            client.post("http://[::1", content=_NonCallableCloseIter())

    # Direct IteratorByteStream wrapping SyncByteStream and non-callable close iterator
    s_wrapped = _FailingSyncStream(fail_iter=False)
    ibs_wrapped = IteratorByteStream(s_wrapped)
    ibs_wrapped.close()
    ibs_wrapped.close()
    assert s_wrapped.close_calls == 1
    IteratorByteStream(_NonCallableCloseIter()).close()

    # Running sync generator must NOT crash on re-entrant close()
    reentrant_resp: httpx.Response

    def _running_sync_gen() -> typing.Iterator[bytes]:
        reentrant_resp.close()
        yield b"ok"

    reentrant_resp = httpx.Response(200, content=_running_sync_gen())
    assert b"".join(reentrant_resp.iter_bytes()) == b"ok"

    # Consumed one-shot & dual iterators closed on 200 OK & partial 413 (HTTPTransport)
    class _ConsumeSyncPool:
        def __init__(self, status: int, partial: bool) -> None:
            self._status = status
            self._partial = partial

        def __enter__(self) -> _ConsumeSyncPool:
            return self

        def __exit__(self, *args: object) -> None:
            pass

        def handle_request(self, req: typing.Any) -> typing.Any:
            it = iter(req.stream)
            if self._partial:
                next(it)
            else:
                list(it)
            return types.SimpleNamespace(
                status=self._status, headers=[], stream=[b"done"], extensions={}
            )

    for status, partial in ((200, False), (413, True)):
        st_ok = httpx.HTTPTransport()
        st_ok._pool = _ConsumeSyncPool(status, partial)  # type: ignore[assignment]
        s_ok = _OneShotSyncIter([b"a", b"b"])
        d_ok = _OneShotDualIter([b"a", b"b"])
        with httpx.Client(transport=st_ok, trust_env=False) as c_ok:
            assert c_ok.post("http://example.test/", content=s_ok).status_code == status
            assert c_ok.post("http://example.test/", content=d_ok).status_code == status
        assert s_ok.close_calls == 1
        assert d_ok.close_calls == 1

    # 5. Dual one-shot iterator closed once via HTTPTransport LPE and Request.read()
    d_lpe = _OneShotDualIter([b"d"])
    with httpx.HTTPTransport() as t:
        with pytest.raises(httpx.LocalProtocolError):
            t.handle_request(
                httpx.Request(
                    "POST",
                    "http://example.test/",
                    headers={"X-Bad": "a\r\nb"},
                    content=d_lpe,
                )
            )
    assert d_lpe.close_calls == 1

    d_read = _OneShotDualIter([b"d2"])
    assert httpx.Request("POST", "http://example.test/", content=d_read).read() == b"d2"
    assert d_read.close_calls == 1

    # 6. WSGITransport does NOT double-close one-shot Iterator (normal & LPE)
    s_wsgi = _OneShotSyncIter([b"w"])
    wsgi = httpx.WSGITransport(app=lambda env, sr: (sr("200 OK", []), [b"ok"])[1])
    wsgi.handle_request(
        httpx.Request("POST", "http://example.test/", content=s_wsgi)
    ).read()
    assert s_wsgi.close_calls == 1

    s_wsgi_lpe = _OneShotSyncIter([b"w"])
    with pytest.raises(httpx.LocalProtocolError):
        wsgi.handle_request(
            httpx.Request(
                "POST",
                "http://example.test/",
                headers={"X-Bad": "a\r\nb"},
                content=s_wsgi_lpe,
            )
        )
    assert s_wsgi_lpe.close_calls == 1

    # 7. Caller-owned file-like (.read) iterator is NOT closed
    f_sync = _FileLikeSyncIter(b"filedata")
    assert (
        httpx.Request("POST", "http://example.test/", content=f_sync).read()
        == b"filedata"
    )
    assert f_sync.close_calls == 0

    f_presend = _FileLikeSyncIter(b"filedata")
    with httpx.Client(trust_env=False) as client:
        with pytest.raises(httpx.InvalidURL):
            client.post("http://[::1", content=f_presend)
    assert f_presend.close_calls == 0


@pytest.mark.anyio
async def test_finding_2_1_async_oneshot_iterator_closed_without_closing_filelike() -> (
    None
):
    a_lpe = _OneShotAsyncIter([b"a"])
    async with httpx.AsyncHTTPTransport() as t:
        with pytest.raises(httpx.LocalProtocolError):
            await t.handle_async_request(
                httpx.Request(
                    "POST",
                    "http://example.test/",
                    headers={"X-Bad": "a\r\nb"},
                    content=a_lpe,
                )
            )
    assert a_lpe.aclose_calls == 1

    a_read = _OneShotAsyncIter([b"hi"])
    assert (
        await httpx.Request("POST", "http://example.test/", content=a_read).aread()
        == b"hi"
    )
    assert a_read.aclose_calls == 1

    a_redir = _OneShotAsyncIter([b"body"])
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda r: (
                httpx.Response(303, headers={"Location": "http://example.test/2"})
                if r.method == "POST"
                else httpx.Response(200, content=b"ok")
            )
        ),
        follow_redirects=True,
        trust_env=False,
    ) as client:
        assert (
            await client.post("http://example.test/1", content=a_redir)
        ).content == b"ok"
    assert a_redir.aclose_calls == 1

    a_presend = _OneShotAsyncIter([b"x"])
    async with httpx.AsyncClient(trust_env=False) as client:
        with pytest.raises(httpx.InvalidURL):
            await client.post("http://[::1", content=a_presend)
    assert a_presend.aclose_calls == 1

    class _RaiseAcloseIter(_OneShotAsyncIter):
        async def aclose(self) -> None:
            await super().aclose()
            raise RuntimeError("aclose err")

    a_raise_close = _RaiseAcloseIter([b"x"])
    async with httpx.AsyncClient(trust_env=False) as client:
        with pytest.raises(httpx.InvalidURL):
            await client.post("http://[::1", content=a_raise_close)
    assert a_raise_close.aclose_calls == 1

    class _NonCallableAcloseIter:
        aclose = False

        def __aiter__(self) -> _NonCallableAcloseIter:
            return self  # pragma: no cover

        async def __anext__(self) -> bytes:
            raise StopAsyncIteration  # pragma: no cover

    class _RaiseCloseSyncIter(_OneShotSyncIter):
        def close(self) -> None:
            super().close()
            raise RuntimeError("sync close err")

    class _NonCallableCloseSyncIter:
        close = False

        def __iter__(self) -> _NonCallableCloseSyncIter:
            return self  # pragma: no cover

        def __next__(self) -> bytes:
            raise StopIteration  # pragma: no cover

    s_in_async_ok = _OneShotSyncIter([b"x"])
    s_in_async_err = _RaiseCloseSyncIter([b"x"])
    async with httpx.AsyncClient(trust_env=False) as client:
        with pytest.raises(httpx.InvalidURL):
            await client.post("http://[::1", content=_NonCallableAcloseIter())
        with pytest.raises(httpx.InvalidURL):
            await client.post("http://[::1", content=s_in_async_ok)
        with pytest.raises(httpx.InvalidURL):
            await client.post("http://[::1", content=s_in_async_err)
        with pytest.raises(httpx.InvalidURL):
            await client.post("http://[::1", content=_NonCallableCloseSyncIter())
    assert s_in_async_ok.close_calls == 1
    assert s_in_async_err.close_calls == 1

    # Direct AsyncIteratorByteStream wrapping AsyncByteStream & non-callable aclose
    a_wrapped = _FailingAsyncStream(fail_iter=False)
    aibs_wrapped = AsyncIteratorByteStream(a_wrapped)
    await aibs_wrapped.aclose()
    await aibs_wrapped.aclose()
    assert a_wrapped.aclose_calls == 1
    await AsyncIteratorByteStream(_NonCallableAcloseIter()).aclose()

    # Running async generator must NOT crash on re-entrant aclose()
    reentrant_aresp: httpx.Response

    async def _running_async_gen() -> typing.AsyncIterator[bytes]:
        await reentrant_aresp.aclose()
        yield b"aok"

    reentrant_aresp = httpx.Response(200, content=_running_async_gen())
    assert b"".join([c async for c in reentrant_aresp.aiter_bytes()]) == b"aok"

    # Async file-like object also implementing sync Iterator must NOT call .close()
    class _AsyncFileAlsoSyncIter:
        def __init__(self) -> None:
            self.close_calls = 0
            self.aclose_calls = 0

        async def aread(self, size: int = 65536) -> bytes:
            return b""  # pragma: no cover

        def __aiter__(self) -> _AsyncFileAlsoSyncIter:
            return self  # pragma: no cover

        async def __anext__(self) -> bytes:
            raise StopAsyncIteration  # pragma: no cover

        def __iter__(self) -> _AsyncFileAlsoSyncIter:
            return self  # pragma: no cover

        def __next__(self) -> bytes:
            raise StopIteration  # pragma: no cover

        def close(self) -> None:
            self.close_calls += 1  # pragma: no cover

        async def aclose(self) -> None:
            self.aclose_calls += 1  # pragma: no cover

    af_dual = _AsyncFileAlsoSyncIter()
    sf_in_async = _FileLikeSyncIter(b"x")
    async with httpx.AsyncClient(trust_env=False) as client:
        with pytest.raises(httpx.InvalidURL):
            await client.post("http://[::1", content=af_dual)
        with pytest.raises(httpx.InvalidURL):
            await client.post("http://[::1", content=sf_in_async)
    assert af_dual.close_calls == 0
    assert af_dual.aclose_calls == 0
    assert sf_in_async.close_calls == 0

    # Consumed one-shot & dual iterators closed on 200 OK & partial 413 (AsyncHTTP)
    class _ConsumeAsyncPool:
        def __init__(self, status: int, partial: bool) -> None:
            self._status = status
            self._partial = partial

        async def __aenter__(self) -> _ConsumeAsyncPool:
            return self

        async def __aexit__(self, *args: object) -> None:
            pass

        async def handle_async_request(self, req: typing.Any) -> typing.Any:
            ait = aiter(req.stream)
            if self._partial:
                await anext(ait)
            else:
                async for _ in ait:
                    pass

            async def _resp_body() -> typing.AsyncIterator[bytes]:
                yield b"done"

            return types.SimpleNamespace(
                status=self._status,
                headers=[],
                stream=_resp_body(),
                extensions={},
            )

    for status, partial in ((200, False), (413, True)):
        at_ok = httpx.AsyncHTTPTransport()
        at_ok._pool = _ConsumeAsyncPool(status, partial)  # type: ignore[assignment]
        a_ok = _OneShotAsyncIter([b"a", b"b"])
        d_ok = _OneShotDualIter([b"a", b"b"])
        async with httpx.AsyncClient(transport=at_ok, trust_env=False) as ac_ok:
            assert (
                await ac_ok.post("http://example.test/", content=a_ok)
            ).status_code == status
            assert (
                await ac_ok.post("http://example.test/", content=d_ok)
            ).status_code == status
        assert a_ok.aclose_calls == 1
        assert d_ok.aclose_calls == 1

    # Request.aread() mid-read error suppresses failing one-shot aclose
    class _FailIterAndAcloseIter(_OneShotAsyncIter):
        async def __anext__(self) -> bytes:
            raise RuntimeError("async iter fail")

        async def aclose(self) -> None:
            await super().aclose()
            raise RuntimeError("async close fail")

    a_both = _FailIterAndAcloseIter()
    req_both = httpx.Request("POST", "http://example.test/", content=a_both)
    with pytest.raises(RuntimeError, match="async iter fail"):
        await req_both.aread()
    assert a_both.aclose_calls == 1
    # Duplicate _mark_stream_closed is idempotent
    req_both._mark_stream_closed(req_both.stream)

    d_lpe = _OneShotDualIter([b"d"])
    async with httpx.AsyncHTTPTransport() as t:
        with pytest.raises(httpx.LocalProtocolError):
            await t.handle_async_request(
                httpx.Request(
                    "POST",
                    "http://example.test/",
                    headers={"X-Bad": "a\r\nb"},
                    content=d_lpe,
                )
            )
    assert d_lpe.aclose_calls == 1

    d_read = _OneShotDualIter([b"d2"])
    assert (
        await httpx.Request("POST", "http://example.test/", content=d_read).aread()
        == b"d2"
    )
    assert d_read.aclose_calls == 1

    async def _app(scope: typing.Any, receive: typing.Any, send: typing.Any) -> None:
        while True:
            msg = await receive()
            if not msg.get("more_body", False):
                break
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    asgi = httpx.ASGITransport(app=_app)
    a_asgi = _OneShotAsyncIter([b"as"])
    await (
        await asgi.handle_async_request(
            httpx.Request("POST", "http://example.test/", content=a_asgi)
        )
    ).aread()
    assert a_asgi.aclose_calls == 1

    a_asgi_lpe = _OneShotAsyncIter([b"as"])
    with pytest.raises(httpx.LocalProtocolError):
        await asgi.handle_async_request(
            httpx.Request(
                "POST",
                "http://example.test/",
                headers={"X-Bad": "a\r\nb"},
                content=a_asgi_lpe,
            )
        )
    assert a_asgi_lpe.aclose_calls == 1

    f_async = _FileLikeAsyncIter(b"afile")
    assert (
        await httpx.Request("POST", "http://example.test/", content=f_async).aread()
        == b"afile"
    )
    assert f_async.aclose_calls == 0

    f_presend = _FileLikeAsyncIter(b"afile")
    async with httpx.AsyncClient(trust_env=False) as client:
        with pytest.raises(httpx.InvalidURL):
            await client.post("http://[::1", content=f_presend)
    assert f_presend.aclose_calls == 0


@pytest.mark.anyio
async def test_finding_2_2_no_double_close_on_transport_read_or_subclass_lpe() -> None:
    # Sync MockTransport calling request.read() which fails mid-read
    s_mock = _FailingSyncStream(fail_iter=True)
    with httpx.Client(
        transport=httpx.MockTransport(lambda r: (r.read(), httpx.Response(200))[1]),
        trust_env=False,
    ) as client:
        with pytest.raises(RuntimeError, match="sync iter boom"):
            client.post("http://example.test/", content=s_mock)
    assert s_mock.close_calls == 1

    # Sync HTTPTransport & WSGITransport subclasses delegating to super() on LPE
    class _SubHTTP(httpx.HTTPTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            return super().handle_request(request)

    s_http = _FailingSyncStream(fail_iter=False)
    with httpx.Client(transport=_SubHTTP(), trust_env=False) as client:
        with pytest.raises(httpx.LocalProtocolError):
            client.post(
                "http://example.test/", headers={"X-Bad": "a\r\nb"}, content=s_http
            )
    assert s_http.close_calls == 1

    class _SubWSGI(httpx.WSGITransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            return super().handle_request(request)

    s_wsgi = _FailingSyncStream(fail_iter=False)
    with httpx.Client(
        transport=_SubWSGI(app=lambda e, sr: (sr("200 OK", []), [])[1]),
        trust_env=False,
    ) as client:
        with pytest.raises(httpx.LocalProtocolError):
            client.post(
                "http://example.test/", headers={"X-Bad": "a\r\nb"}, content=s_wsgi
            )
    assert s_wsgi.close_calls == 1

    # Async MockTransport & custom AsyncBaseTransport calling request.aread()
    a_mock = _FailingAsyncStream(fail_iter=True)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda r: httpx.Response(200)
        ),  # pragma: no cover
        trust_env=False,
    ) as aclient:
        with pytest.raises(RuntimeError, match="async aiter boom"):
            await aclient.post("http://example.test/", content=a_mock)
    assert a_mock.aclose_calls == 1

    class _CustomReadAsyncTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            await request.aread()
            return httpx.Response(200)  # pragma: no cover

    a_custom = _FailingAsyncStream(fail_iter=True)
    async with httpx.AsyncClient(
        transport=_CustomReadAsyncTransport(), trust_env=False
    ) as aclient:
        with pytest.raises(RuntimeError, match="async aiter boom"):
            await aclient.post("http://example.test/", content=a_custom)
    assert a_custom.aclose_calls == 1

    # Async AsyncHTTPTransport & ASGITransport subclasses delegating to super() on LPE
    class _SubAsyncHTTP(httpx.AsyncHTTPTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return await super().handle_async_request(request)

    a_http = _FailingAsyncStream(fail_iter=False)
    async with httpx.AsyncClient(transport=_SubAsyncHTTP(), trust_env=False) as aclient:
        with pytest.raises(httpx.LocalProtocolError):
            await aclient.post(
                "http://example.test/", headers={"X-Bad": "a\r\nb"}, content=a_http
            )
    assert a_http.aclose_calls == 1

    class _SubASGI(httpx.ASGITransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return await super().handle_async_request(request)

    async def _noop_app(s: typing.Any, r: typing.Any, snd: typing.Any) -> None:
        pass  # pragma: no cover

    a_asgi = _FailingAsyncStream(fail_iter=False)
    async with httpx.AsyncClient(
        transport=_SubASGI(app=_noop_app), trust_env=False
    ) as aclient:
        with pytest.raises(httpx.LocalProtocolError):
            await aclient.post(
                "http://example.test/", headers={"X-Bad": "a\r\nb"}, content=a_asgi
            )
    assert a_asgi.aclose_calls == 1

    # Post-pool non-iterable response stream still closes & marks request stream
    class _BadSyncPool:
        def handle_request(self, req: typing.Any) -> typing.Any:
            return types.SimpleNamespace(
                status=200, headers=[], stream=123, extensions={}
            )

        def close(self) -> None:
            pass

    s_postpool = _FailingSyncStream(fail_iter=False)
    st_bad = httpx.HTTPTransport()
    st_bad._pool = _BadSyncPool()  # type: ignore[assignment]
    try:
        with pytest.raises(RuntimeError, match="sync iterable"):
            st_bad.handle_request(
                httpx.Request(
                    "POST",
                    "http://example.test/",
                    headers={"Host": "example.test"},
                    stream=s_postpool,
                )
            )
    finally:
        st_bad.close()
    assert s_postpool.close_calls == 1

    class _BadAsyncPool:
        async def handle_async_request(self, req: typing.Any) -> typing.Any:
            return types.SimpleNamespace(
                status=200, headers=[], stream=123, extensions={}
            )

        async def aclose(self) -> None:
            pass

    a_postpool = _FailingAsyncStream(fail_iter=False)
    at_bad = httpx.AsyncHTTPTransport()
    at_bad._pool = _BadAsyncPool()  # type: ignore[assignment]
    try:
        with pytest.raises(RuntimeError, match="async iterable"):
            await at_bad.handle_async_request(
                httpx.Request(
                    "POST",
                    "http://example.test/",
                    headers={"Host": "example.test"},
                    stream=a_postpool,
                )
            )
    finally:
        await at_bad.aclose()
    assert a_postpool.aclose_calls == 1


@pytest.mark.anyio
async def test_finding_2_3_and_3_1_independent_shield_scopes_on_aiter_gen_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _SlowGenHttpcore:
        def __init__(self) -> None:
            self.started = 0
            self.finished = 0

        async def __aiter__(self) -> typing.AsyncIterator[bytes]:
            try:
                yield b"c1"
                yield b"c2"  # pragma: no cover
            finally:
                await anyio.sleep(0.15)

        async def aclose(self) -> None:
            self.started += 1
            await anyio.sleep(0)
            self.finished += 1

    monkeypatch.setattr(_models_mod, "_SHIELDED_CLOSE_TIMEOUT", 0.03)
    req = httpx.Request("GET", "http://example.test/")

    # 1. BoundAsyncStream(AsyncResponseStream) fast path in Response.aclose()
    hc1 = _SlowGenHttpcore()
    ars1 = AsyncResponseStream(hc1)
    r1 = httpx.Response(200, stream=ars1, request=req)
    r1.stream = BoundAsyncStream(ars1, response=r1, start=time.perf_counter())
    assert await anext(aiter(ars1)) == b"c1"
    await r1.aclose()
    assert (hc1.started, hc1.finished) == (1, 1)

    # 2. Bare AsyncResponseStream in Response.aclose() -> _aclose_unshielded()
    hc2 = _SlowGenHttpcore()
    ars2 = AsyncResponseStream(hc2)
    r2 = httpx.Response(200, stream=ars2, request=req)
    assert await anext(aiter(ars2)) == b"c1"
    await r2.aclose()
    assert (hc2.started, hc2.finished) == (1, 1)

    # 3. Direct AsyncResponseStream.aclose() control
    hc3 = _SlowGenHttpcore()
    ars3 = AsyncResponseStream(hc3)
    assert await anext(aiter(ars3)) == b"c1"
    await ars3.aclose()
    assert (hc3.started, hc3.finished) == (1, 1)

    # 4. AsyncResponseStream._aclose_unshielded() without .aclose on httpcore_stream
    class _NoAcloseHC:
        async def __aiter__(self) -> typing.AsyncIterator[bytes]:
            yield b"x"
            yield b"y"  # pragma: no cover

    ars_no1 = AsyncResponseStream(_NoAcloseHC())
    assert await anext(aiter(ars_no1)) == b"x"
    await ars_no1._aclose_unshielded()

    ars_no2 = AsyncResponseStream(_NoAcloseHC())
    await ars_no2._aclose_unshielded()


@pytest.mark.anyio
async def test_finding_2_4_elapsed_setter_error_still_closes_underlying_stream() -> (
    None
):
    class _BadElapsedResp(httpx.Response):
        @property
        def elapsed(self) -> typing.Any:  # pragma: no cover
            return super().elapsed

        @elapsed.setter
        def elapsed(self, value: typing.Any) -> None:
            raise ValueError("bad elapsed")

    class _SyncTrack(httpx.SyncByteStream):
        def __init__(self) -> None:
            self.close_calls = 0

        def __iter__(self) -> typing.Iterator[bytes]:
            yield b"x"  # pragma: no cover

        def close(self) -> None:
            self.close_calls += 1

    class _AsyncTrack(httpx.AsyncByteStream):
        def __init__(self) -> None:
            self.aclose_calls = 0

        async def __aiter__(self) -> typing.AsyncIterator[bytes]:
            yield b"x"  # pragma: no cover

        async def aclose(self) -> None:
            self.aclose_calls += 1

    class _HCTrack:
        def __init__(self) -> None:
            self.aclose_calls = 0

        async def __aiter__(self) -> typing.AsyncIterator[bytes]:
            yield b"x"  # pragma: no cover

        async def aclose(self) -> None:
            self.aclose_calls += 1

    # Sync BoundSyncStream.close()
    ts = _SyncTrack()
    rs = _BadElapsedResp(200, stream=ts)
    rs.stream = BoundSyncStream(ts, response=rs, start=time.perf_counter())
    with pytest.raises(ValueError, match="bad elapsed"):
        rs.close()
    assert ts.close_calls == 1
    assert rs.is_closed

    # Async BoundAsyncStream.aclose() & _aclose_unshielded()
    ta = _AsyncTrack()
    ra1 = _BadElapsedResp(200, stream=ta)
    ra1.stream = BoundAsyncStream(ta, response=ra1, start=time.perf_counter())
    with pytest.raises(ValueError, match="bad elapsed"):
        await ra1.aclose()
    assert ta.aclose_calls == 1
    assert ra1.is_closed

    ta_direct = _AsyncTrack()
    ra_direct = _BadElapsedResp(200, stream=ta_direct)
    bound_direct = BoundAsyncStream(
        ta_direct, response=ra_direct, start=time.perf_counter()
    )
    with pytest.raises(ValueError, match="bad elapsed"):
        await bound_direct.aclose()
    assert ta_direct.aclose_calls == 1

    # Async Response.aclose() fast path for BoundAsyncStream(AsyncResponseStream)
    hc = _HCTrack()
    ars = AsyncResponseStream(hc)
    ra2 = _BadElapsedResp(200, stream=ars)
    ra2.stream = BoundAsyncStream(ars, response=ra2, start=time.perf_counter())
    with pytest.raises(ValueError, match="bad elapsed"):
        await ra2.aclose()
    assert hc.aclose_calls == 1
    assert ra2.is_closed


@pytest.mark.anyio
async def test_finding_3_2_sync_async_parity_when_httpcore_close_is_none() -> None:
    class _NoneCloseHC:
        close: typing.Any = None
        aclose: typing.Any = None

        def __iter__(self) -> typing.Iterator[bytes]:
            yield b"a"  # pragma: no cover

        async def __aiter__(self) -> typing.AsyncIterator[bytes]:
            yield b"a"  # pragma: no cover

    rs = httpx.Response(200, stream=ResponseStream(_NoneCloseHC()))
    rs.stream = BoundSyncStream(
        typing.cast(httpx.SyncByteStream, rs.stream),
        response=rs,
        start=time.perf_counter(),
    )
    with pytest.raises(TypeError):
        rs.close()

    ra = httpx.Response(200, stream=AsyncResponseStream(_NoneCloseHC()))
    ra.stream = BoundAsyncStream(
        typing.cast(httpx.AsyncByteStream, ra.stream),
        response=ra,
        start=time.perf_counter(),
    )
    with pytest.raises(TypeError):
        await ra.aclose()

    with pytest.raises(TypeError):
        await AsyncResponseStream(_NoneCloseHC()).aclose()
