from __future__ import annotations

import copy
import datetime
import gc
import pickle
import types
import typing
import weakref

import httpcore
import pytest

import httpx
import httpx._models as _models_mod
from httpx._client import BoundAsyncStream, BoundSyncStream
from httpx._decoders import IdentityDecoder
from httpx._exceptions import request_context
from httpx._transports.default import AsyncResponseStream, ResponseStream


class _SyncStream:
    def __init__(
        self,
        chunks: list[bytes],
        *,
        on_yield: typing.Callable[[], None] | None = None,
        read_error: BaseException | None = None,
        close_error: BaseException | None = None,
    ) -> None:
        self._chunks = chunks
        self._on_yield = on_yield
        self._read_error = read_error
        self._close_error = close_error
        self.close_calls = 0

    def __iter__(self) -> typing.Iterator[bytes]:
        for chunk in self._chunks:
            if self._on_yield is not None:
                self._on_yield()
            yield chunk
        if self._read_error is not None:
            raise self._read_error

    def close(self) -> None:
        self.close_calls += 1
        if self._close_error is not None:
            raise self._close_error


class _AsyncStream:
    def __init__(
        self,
        chunks: list[bytes],
        *,
        on_yield: typing.Callable[[], None] | None = None,
        read_error: BaseException | None = None,
        aclose_error: BaseException | None = None,
    ) -> None:
        self._chunks = chunks
        self._on_yield = on_yield
        self._read_error = read_error
        self._aclose_error = aclose_error
        self.aclose_calls = 0

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        for chunk in self._chunks:
            if self._on_yield is not None:
                self._on_yield()
            yield chunk
        if self._read_error is not None:
            raise self._read_error

    async def aclose(self) -> None:
        self.aclose_calls += 1
        if self._aclose_error is not None:
            raise self._aclose_error


class _CustomSyncByteStream(httpx.SyncByteStream):
    def __init__(
        self, data: bytes, *, close_error: BaseException | None = None
    ) -> None:
        self._data = data
        self._close_error = close_error
        self.close_calls = 0

    def __iter__(self) -> typing.Iterator[bytes]:
        yield self._data  # pragma: no cover

    def close(self) -> None:
        self.close_calls += 1
        if self._close_error is not None:
            raise self._close_error


class _CustomAsyncByteStream(httpx.AsyncByteStream):
    def __init__(
        self, data: bytes, *, aclose_error: BaseException | None = None
    ) -> None:
        self._data = data
        self._aclose_error = aclose_error
        self.aclose_calls = 0

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        yield self._data  # pragma: no cover

    async def aclose(self) -> None:
        self.aclose_calls += 1
        if self._aclose_error is not None:
            raise self._aclose_error


def _make_sync_pool(
    *,
    read_error: BaseException | None = None,
    close_error: BaseException | None = None,
) -> typing.Any:
    class _Pool:
        def __enter__(self) -> _Pool:
            return self

        def __exit__(self, *args: object) -> None:
            pass

        def handle_request(self, req: httpcore.Request) -> httpcore.Response:
            return httpcore.Response(
                200,
                headers=[(b"content-type", b"text/plain"), (b"content-length", b"2")],
                content=_SyncStream(
                    [b"ok"], read_error=read_error, close_error=close_error
                ),
            )

    return _Pool()


def _make_async_pool(
    *,
    read_error: BaseException | None = None,
    aclose_error: BaseException | None = None,
) -> typing.Any:
    class _Pool:
        async def __aenter__(self) -> _Pool:
            return self

        async def __aexit__(self, *args: object) -> None:
            pass

        async def handle_async_request(
            self, req: httpcore.Request
        ) -> httpcore.Response:
            return httpcore.Response(
                200,
                headers=[(b"content-type", b"text/plain"), (b"content-length", b"2")],
                content=_AsyncStream(
                    [b"ok"], read_error=read_error, aclose_error=aclose_error
                ),
            )

    return _Pool()


def test_sync_response_breaks_reference_cycle_immediately_on_close() -> None:
    transport = httpx.HTTPTransport()
    transport._pool = _make_sync_pool()
    with httpx.Client(transport=transport, trust_env=False) as client:
        req = client.build_request("GET", "http://example.test/ok")
        req_t = client.build_request("GET", "http://example.test/ok", timeout=2.5)
        assert req_t.extensions["timeout"]["read"] == 2.5
        req_ext = client.build_request(
            "GET", "http://example.test/ok", extensions={"custom": 1}
        )
        assert req_ext.extensions["custom"] == 1
        assert "timeout" in req_ext.extensions
        gc.collect()
        assert gc.isenabled()
        gc.disable()
        try:
            finalized = 0

            def _bump() -> None:
                nonlocal finalized
                finalized += 1

            # 1. Buffered send (stream=False) -> inline read() close
            resp = client.send(req)
            assert resp.content == b"ok"
            assert isinstance(resp.elapsed, datetime.timedelta)
            weakref.finalize(resp, _bump)
            del resp
            assert finalized == 1

            # 2. Streaming send (stream=True) + explicit close()
            resp2 = client.send(req, stream=True)
            weakref.finalize(resp2, _bump)
            resp2.close()
            assert isinstance(resp2.elapsed, datetime.timedelta)
            del resp2
            assert finalized == 2

            # 3. Context-managed client.stream()
            with client.stream("GET", "http://example.test/ok") as resp3:
                weakref.finalize(resp3, _bump)
            del resp3
            assert finalized == 3

            # 4. ByteStream wrapped in BoundSyncStream
            resp4 = httpx.Response(200, stream=httpx.ByteStream(b"bs"), request=req)
            resp4.stream = BoundSyncStream(
                httpx.ByteStream(b"bs"), response=resp4, start=0.0
            )
            weakref.finalize(resp4, _bump)
            resp4.close()
            del resp4
            assert finalized == 4

            # 5. Mid-read error path still breaks BoundSyncStream cycle
            err_t = httpx.HTTPTransport()
            err_t._pool = _make_sync_pool(read_error=httpcore.ReadError("boom"))
            with httpx.Client(transport=err_t, trust_env=False) as err_c:
                r_err = err_c.send(req, stream=True)
                weakref.finalize(r_err, _bump)
                caught = False
                try:
                    r_err.read()
                except httpx.ReadError as e:
                    caught = True
                    e.__traceback__ = None
                    assert e.__cause__ is not None
                    e.__cause__.__traceback__ = None
                assert caught
                assert isinstance(r_err.stream, BoundSyncStream)
                assert r_err.stream._response is None
                del r_err
            assert finalized == 5

            # 6. Close error path still breaks BoundSyncStream cycle
            cerr_t = httpx.HTTPTransport()
            cerr_t._pool = _make_sync_pool(close_error=RuntimeError("cboom"))
            with httpx.Client(transport=cerr_t, trust_env=False) as cerr_c:
                r_cerr = cerr_c.send(req, stream=True)
                weakref.finalize(r_cerr, _bump)
                caught_c = False
                try:
                    r_cerr.close()
                except RuntimeError as e:
                    caught_c = "cboom" in str(e)
                    e.__traceback__ = None
                assert caught_c
                assert isinstance(r_cerr.stream, BoundSyncStream)
                assert r_cerr.stream._response is None
                del r_cerr
            assert finalized == 6

            assert gc.collect() == 0
        finally:
            gc.enable()


@pytest.mark.anyio
async def test_async_response_breaks_reference_cycle_immediately_on_aclose() -> None:
    transport = httpx.AsyncHTTPTransport()
    transport._pool = _make_async_pool()
    async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
        req = client.build_request("GET", "http://example.test/ok")
        req_t = client.build_request("GET", "http://example.test/ok", timeout=2.5)
        assert req_t.extensions["timeout"]["read"] == 2.5
        req_ext = client.build_request(
            "GET", "http://example.test/ok", extensions={"custom": 1}
        )
        assert req_ext.extensions["custom"] == 1
        assert "timeout" in req_ext.extensions
        gc.collect()
        assert gc.isenabled()
        gc.disable()
        try:
            finalized = 0

            def _bump() -> None:
                nonlocal finalized
                finalized += 1

            resp = await client.send(req)
            assert resp.content == b"ok"
            assert isinstance(resp.elapsed, datetime.timedelta)
            weakref.finalize(resp, _bump)
            del resp
            assert finalized == 1

            resp2 = await client.send(req, stream=True)
            weakref.finalize(resp2, _bump)
            await resp2.aclose()
            assert isinstance(resp2.elapsed, datetime.timedelta)
            del resp2
            assert finalized == 2

            async with client.stream("GET", "http://example.test/ok") as resp3:
                weakref.finalize(resp3, _bump)
            del resp3
            assert finalized == 3

            resp4 = httpx.Response(200, stream=httpx.ByteStream(b"bs"), request=req)
            resp4.stream = BoundAsyncStream(
                httpx.ByteStream(b"bs"), response=resp4, start=0.0
            )
            weakref.finalize(resp4, _bump)
            await resp4.aclose()
            del resp4
            assert finalized == 4

            err_t = httpx.AsyncHTTPTransport()
            err_t._pool = _make_async_pool(read_error=httpcore.ReadError("aboom"))
            async with httpx.AsyncClient(transport=err_t, trust_env=False) as err_c:
                r_err = await err_c.send(req, stream=True)
                weakref.finalize(r_err, _bump)
                caught = False
                try:
                    await r_err.aread()
                except httpx.ReadError as e:
                    caught = True
                    e.__traceback__ = None
                    assert e.__cause__ is not None
                    e.__cause__.__traceback__ = None
                assert caught
                assert isinstance(r_err.stream, BoundAsyncStream)
                assert r_err.stream._response is None
                del r_err
            assert finalized == 5

            cerr_t = httpx.AsyncHTTPTransport()
            cerr_t._pool = _make_async_pool(aclose_error=RuntimeError("acboom"))
            async with httpx.AsyncClient(transport=cerr_t, trust_env=False) as cerr_c:
                r_cerr = await cerr_c.send(req, stream=True)
                weakref.finalize(r_cerr, _bump)
                caught_c = False
                try:
                    await r_cerr.aclose()
                except RuntimeError as e:
                    caught_c = "acboom" in str(e)
                    e.__traceback__ = None
                assert caught_c
                assert isinstance(r_cerr.stream, BoundAsyncStream)
                assert r_cerr.stream._response is None
                del r_cerr
            assert finalized == 6
        finally:
            gc.enable()


@pytest.mark.anyio
async def test_bound_stream_double_close_pickle_and_elapsed_setter_contracts() -> None:
    req = httpx.Request("GET", "http://example.test/")

    # Sync repeated direct close() on BoundSyncStream
    inner_s = _CustomSyncByteStream(b"s")
    target_s = httpx.Response(200, stream=inner_s, request=req)
    bound_s = BoundSyncStream(inner_s, response=target_s, start=0.0)
    bound_s.close()
    first_elapsed = target_s.elapsed
    assert bound_s._response is None
    bound_s.close()
    assert inner_s.close_calls == 2
    assert target_s.elapsed == first_elapsed

    # Sync pre-closed BoundSyncStream passed to Response.read() / close()
    hc_pre = _SyncStream([b"hi"])
    rs_pre = ResponseStream(hc_pre)
    r_pre = httpx.Response(200, stream=rs_pre, request=req)
    b_pre = BoundSyncStream(rs_pre, response=r_pre, start=0.0)
    b_pre.close()
    r_pre.stream = b_pre
    assert r_pre.read() == b"hi"
    assert hc_pre.close_calls == 2

    # Sync subclass @is_closed.setter closing stream re-entrantly during read()
    class _ReentrantCloseResp(httpx.Response):
        _is_closed_flag: bool = False

        @property
        def is_closed(self) -> bool:
            return self._is_closed_flag

        @is_closed.setter
        def is_closed(self, value: bool) -> None:
            self._is_closed_flag = value
            if value:
                self.stream.close()  # type: ignore[union-attr]

    target_re = httpx.Response(200, content=b"")
    hc_re = _SyncStream([b"re"])
    rs_re = ResponseStream(hc_re)
    b_re = BoundSyncStream(rs_re, response=target_re, start=0.0)
    r_re = _ReentrantCloseResp(200, stream=b_re, request=req)
    assert r_re.read() == b"re"
    assert isinstance(target_re.elapsed, datetime.timedelta)
    assert b_re._response is None

    # Unbound ResponseStream.read() takes inline close with bound_resp is None
    hc_ub = _SyncStream([b"ub"])
    r_ub = httpx.Response(200, stream=ResponseStream(hc_ub), request=req)
    assert r_ub.read() == b"ub"
    assert hc_ub.close_calls == 1

    # Sync elapsed setter raising still clears _response
    class _BadElapsedResp(httpx.Response):
        @property
        def elapsed(self) -> datetime.timedelta:  # pragma: no cover
            return super().elapsed

        @elapsed.setter
        def elapsed(self, value: datetime.timedelta) -> None:
            raise ValueError("bad elapsed")

    r_bad_s = _BadElapsedResp(200, stream=httpx.ByteStream(b"x"), request=req)
    b_bad_s = BoundSyncStream(httpx.ByteStream(b"x"), response=r_bad_s, start=0.0)
    with pytest.raises(ValueError, match="bad elapsed"):
        b_bad_s.close()
    assert b_bad_s._response is None

    # Async repeated direct aclose() and _aclose_unshielded()
    inner_a = _CustomAsyncByteStream(b"a")
    target_a = httpx.Response(200, stream=inner_a, request=req)
    bound_a = BoundAsyncStream(inner_a, response=target_a, start=0.0)
    await bound_a.aclose()
    first_aelapsed = target_a.elapsed
    assert bound_a._response is None
    await bound_a.aclose()
    assert inner_a.aclose_calls == 2
    assert target_a.elapsed == first_aelapsed

    inner_au = _CustomAsyncByteStream(b"u")
    target_au = httpx.Response(200, stream=inner_au, request=req)
    bound_au = BoundAsyncStream(inner_au, response=target_au, start=0.0)
    await bound_au._aclose_unshielded()
    assert bound_au._response is None
    await bound_au._aclose_unshielded()
    assert inner_au.aclose_calls == 2

    # Async pre-closed BoundAsyncStream on ByteStream and AsyncResponseStream fast paths
    r_apre_bs = httpx.Response(200, stream=httpx.ByteStream(b"b"), request=req)
    b_apre_bs = BoundAsyncStream(httpx.ByteStream(b"b"), response=r_apre_bs, start=0.0)
    await b_apre_bs.aclose()
    r_apre_bs.stream = b_apre_bs
    await r_apre_bs.aclose()
    assert r_apre_bs.is_closed

    ahc_pre = _AsyncStream([b"c"])
    ars_pre = AsyncResponseStream(ahc_pre)
    r_apre_rs = httpx.Response(200, stream=ars_pre, request=req)
    b_apre_rs = BoundAsyncStream(ars_pre, response=r_apre_rs, start=0.0)
    await b_apre_rs.aclose()
    r_apre_rs.stream = b_apre_rs
    await r_apre_rs.aclose()
    assert ahc_pre.aclose_calls == 2

    # Async duck-typed SimpleNamespace _response cleared on aclose()
    ns = types.SimpleNamespace()
    r_ns = httpx.Response(200, stream=httpx.ByteStream(b"n"), request=req)
    b_ns = BoundAsyncStream(
        httpx.ByteStream(b"n"),
        response=typing.cast(httpx.Response, ns),
        start=0.0,
    )
    r_ns.stream = b_ns
    await r_ns.aclose()
    assert isinstance(ns.elapsed, datetime.timedelta)
    assert b_ns._response is None

    # Pickle / deepcopy of closed response
    r_pick = httpx.Response(200, content=b"payload", request=req)
    r_pick.stream = BoundSyncStream(
        httpx.ByteStream(b"payload"), response=r_pick, start=0.0
    )
    r_pick.is_closed = False
    r_pick.close()
    restored = pickle.loads(pickle.dumps(r_pick))
    assert restored.content == b"payload"
    assert copy.deepcopy(r_pick).content == b"payload"


def test_identity_decoder_singleton_immutability_and_subclass_contracts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    r1 = httpx.Response(200, headers=[(b"content-type", b"text/plain")])
    r2 = httpx.Response(200, headers=httpx.Headers([("x-a", "1")], encoding="cp037"))
    r3 = httpx.Response(200, headers=[(b"content-encoding", b"identity")])
    d1 = r1._get_content_decoder()
    d2 = r2._get_content_decoder()
    d3 = r3._get_content_decoder()
    assert type(d1) is IdentityDecoder
    assert isinstance(d1, IdentityDecoder)
    assert d1 is d2
    assert d1 is d3
    assert d1.decode(b"abc") == b"abc"
    assert d1.flush() == b""

    # Singleton is immutable (__slots__ = ())
    with pytest.raises(AttributeError):
        d1.poisoned = True  # type: ignore[attr-defined]

    # Pickling works across protocols
    for proto in (0, 2, pickle.HIGHEST_PROTOCOL):
        unpickled = pickle.loads(pickle.dumps(d1, protocol=proto))
        assert type(unpickled) is IdentityDecoder

    # Subclass retains __dict__ and is not bypassed
    class _UpperIdentity(IdentityDecoder):
        def __init__(self) -> None:
            self.calls = 0

        def decode(self, data: bytes) -> bytes:
            self.calls += 1
            return data.upper()

    sub = _UpperIdentity()
    r_sub = httpx.Response(200, stream=httpx.ByteStream(b"abc"))
    r_sub._decoder = sub
    assert r_sub.read() == b"ABC"
    assert sub.calls == 1

    # Monkeypatching httpx._models.IdentityDecoder bypasses singleton cleanly
    created: list[IdentityDecoder] = []

    class _PatchedIdentity(IdentityDecoder):
        def __init__(self) -> None:
            created.append(self)

    monkeypatch.setattr(_models_mod, "IdentityDecoder", _PatchedIdentity)
    for resp in (
        httpx.Response(200, headers=[(b"x-a", b"1")]),
        httpx.Response(200, headers=httpx.Headers([("x-a", "1")], encoding="cp037")),
        httpx.Response(200, headers=[(b"content-encoding", b"unknown-codec")]),
    ):
        assert type(resp._get_content_decoder()) is _PatchedIdentity
    assert len(created) == 3


@pytest.mark.anyio
async def test_inline_request_context_contracts_sync_and_async() -> None:
    req1 = httpx.Request("GET", "http://example.test/1")
    req2 = httpx.Request("GET", "http://example.test/2")

    # Public request_context remains intact
    with pytest.raises(httpx.ReadError) as pub_exc:
        with request_context(request=req1):
            raise httpx.ReadError("pub")
    assert pub_exc.value.request is req1

    # Client._send_single_request: attaches request BEFORE closing request stream
    class _SyncErrTransport(httpx.BaseTransport):
        def __init__(self, exc: BaseException) -> None:
            self._exc = exc

        def handle_request(self, request: httpx.Request) -> httpx.Response:
            raise self._exc

    err_stream_s = _CustomSyncByteStream(b"x", close_error=RuntimeError("close_boom"))
    req_err_s = httpx.Request("POST", "http://example.test/s", stream=err_stream_s)
    with httpx.Client(
        transport=_SyncErrTransport(httpx.ReadError("net")), trust_env=False
    ) as sc:
        with pytest.raises(RuntimeError, match="close_boom") as exc_s:
            sc.send(req_err_s)
        assert isinstance(exc_s.value.__context__, httpx.ReadError)
        assert exc_s.value.__context__.request is req_err_s

    with httpx.Client(
        transport=_SyncErrTransport(RuntimeError("non_req")), trust_env=False
    ) as sc2:
        with pytest.raises(RuntimeError, match="non_req") as exc_s2:
            sc2.get("http://example.test/s")
        assert not hasattr(exc_s2.value, "request")

    # AsyncClient._send_single_request parity
    class _AsyncErrTransport(httpx.AsyncBaseTransport):
        def __init__(self, exc: BaseException) -> None:
            self._exc = exc

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            raise self._exc

    err_stream_a = _CustomAsyncByteStream(
        b"x", aclose_error=RuntimeError("aclose_boom")
    )
    req_err_a = httpx.Request("POST", "http://example.test/a", stream=err_stream_a)
    async with httpx.AsyncClient(
        transport=_AsyncErrTransport(httpx.ReadError("anet")), trust_env=False
    ) as ac:
        with pytest.raises(RuntimeError, match="aclose_boom") as exc_a:
            await ac.send(req_err_a)
        assert isinstance(exc_a.value.__context__, httpx.ReadError)
        assert exc_a.value.__context__.request is req_err_a

    async with httpx.AsyncClient(
        transport=_AsyncErrTransport(RuntimeError("anon_req")), trust_env=False
    ) as ac2:
        with pytest.raises(RuntimeError, match="anon_req") as exc_a2:
            await ac2.get("http://example.test/a")
        assert not hasattr(exc_a2.value, "request")

    # Response.read(): captures self._request before loop, overwrites prior request,
    # preserves existing request when self._request is None
    r_mut: httpx.Response
    hc_mut = _SyncStream(
        [b"a"],
        on_yield=lambda: setattr(r_mut, "_request", None),
        read_error=httpx.ReadError("prior", request=req2),
    )
    r_mut = httpx.Response(200, stream=ResponseStream(hc_mut), request=req1)
    with pytest.raises(httpx.ReadError) as exc_rm:
        r_mut.read()
    assert exc_rm.value.request is req1

    r_none = httpx.Response(
        200,
        stream=ResponseStream(
            _SyncStream([], read_error=httpx.ReadError("keep", request=req2))
        ),
    )
    with pytest.raises(httpx.ReadError) as exc_rn:
        r_none.read()
    assert exc_rn.value.request is req2

    # Response.aread() parity
    ar_mut: httpx.Response
    ahc_mut = _AsyncStream(
        [b"a"],
        on_yield=lambda: setattr(ar_mut, "_request", None),
        read_error=httpx.ReadError("aprior", request=req2),
    )
    ar_mut = httpx.Response(200, stream=AsyncResponseStream(ahc_mut), request=req1)
    with pytest.raises(httpx.ReadError) as exc_arm:
        await ar_mut.aread()
    assert exc_arm.value.request is req1

    ar_none = httpx.Response(
        200,
        stream=AsyncResponseStream(
            _AsyncStream([], read_error=httpx.ReadError("akeep", request=req2))
        ),
    )
    with pytest.raises(httpx.ReadError) as exc_arn:
        await ar_none.aread()
    assert exc_arn.value.request is req2

    # Response.close() fast path attaches request / preserves when _request is None
    hc_close_s = _SyncStream([], close_error=httpcore.ReadError("sc_err"))
    rs_close_s = ResponseStream(hc_close_s)
    r_sc1 = httpx.Response(200, stream=rs_close_s, request=req1)
    r_sc1.stream = BoundSyncStream(rs_close_s, response=r_sc1, start=0.0)
    with pytest.raises(httpx.ReadError) as exc_sc1:
        r_sc1.close()
    assert exc_sc1.value.request is req1

    hc_close_s_none = _SyncStream([], close_error=httpx.ReadError("sk", request=req2))
    rs_close_s_none = ResponseStream(hc_close_s_none)
    r_sc2 = httpx.Response(200, stream=rs_close_s_none)
    r_sc2.stream = BoundSyncStream(rs_close_s_none, response=r_sc2, start=0.0)
    with pytest.raises(httpx.ReadError) as exc_sc2:
        r_sc2.close()
    assert exc_sc2.value.request is req2

    # Response.aclose() fast path attaches request / preserves when _request is None
    ahc_close = _AsyncStream([], aclose_error=httpcore.ReadError("ac_err"))
    ars_close = AsyncResponseStream(ahc_close)
    r_ac1 = httpx.Response(200, stream=ars_close, request=req1)
    r_ac1.stream = BoundAsyncStream(ars_close, response=r_ac1, start=0.0)
    with pytest.raises(httpx.ReadError) as exc_ac1:
        await r_ac1.aclose()
    assert exc_ac1.value.request is req1

    ahc_close_none = _AsyncStream([], aclose_error=httpx.ReadError("k", request=req2))
    ars_close_none = AsyncResponseStream(ahc_close_none)
    r_ac2 = httpx.Response(200, stream=ars_close_none)
    r_ac2.stream = BoundAsyncStream(ars_close_none, response=r_ac2, start=0.0)
    with pytest.raises(httpx.ReadError) as exc_ac2:
        await r_ac2.aclose()
    assert exc_ac2.value.request is req2

    # Raising RequestError.request setter must still close request stream (Sync & Async)
    class _ReadOnlyReqErr(httpx.ReadError):
        @property
        def request(self) -> httpx.Request:  # pragma: no cover
            return super().request

        @request.setter
        def request(self, value: httpx.Request) -> None:
            raise RuntimeError("readonly request")

    ro_stream_s = _CustomSyncByteStream(b"x")
    ro_req_s = httpx.Request("POST", "http://example.test/ro", stream=ro_stream_s)
    with httpx.Client(
        transport=_SyncErrTransport(_ReadOnlyReqErr("ro")), trust_env=False
    ) as sc_ro:
        with pytest.raises(RuntimeError, match="readonly request"):
            sc_ro.send(ro_req_s)
    assert ro_stream_s.close_calls == 1

    ro_stream_a = _CustomAsyncByteStream(b"x")
    ro_req_a = httpx.Request("POST", "http://example.test/ro", stream=ro_stream_a)
    async with httpx.AsyncClient(
        transport=_AsyncErrTransport(_ReadOnlyReqErr("ro")), trust_env=False
    ) as ac_ro:
        with pytest.raises(RuntimeError, match="readonly request"):
            await ac_ro.send(ro_req_a)
    assert ro_stream_a.aclose_calls == 1

    # Built-in HTTPTransport / AsyncHTTPTransport error skips duplicate client close
    with httpx.Client(trust_env=False) as sc_builtin:
        with pytest.raises(httpx.LocalProtocolError):
            sc_builtin.send(httpx.Request("GET", "http:///missing-host"))

    async with httpx.AsyncClient(trust_env=False) as ac_builtin:
        with pytest.raises(httpx.LocalProtocolError):
            await ac_builtin.send(httpx.Request("GET", "http:///missing-host"))
