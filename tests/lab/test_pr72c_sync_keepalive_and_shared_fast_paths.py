from __future__ import annotations

import datetime
import gzip
import types
import typing

import httpcore
import pytest

import httpx
from httpx._client import BaseClient, BoundAsyncStream, BoundSyncStream
from httpx._transports.default import AsyncResponseStream, ResponseStream


class _BytesSub(bytes):
    pass


class _SyncHttpcoreStream:
    def __init__(
        self,
        chunks: list[bytes],
        *,
        on_yield: typing.Callable[[], None] | None = None,
        iter_error: BaseException | None = None,
        read_error: BaseException | None = None,
        close_error: BaseException | None = None,
    ) -> None:
        self._chunks = chunks
        self._on_yield = on_yield
        self._iter_error = iter_error
        self._read_error = read_error
        self._close_error = close_error
        self.close_calls = 0

    def __iter__(self) -> typing.Iterator[bytes]:
        if self._iter_error is not None:
            raise self._iter_error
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


class _NoCloseSyncStream:
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    def __iter__(self) -> typing.Iterator[bytes]:
        return iter(self._chunks)


class _NoneCloseSyncStream:
    close: typing.Any = None

    def __iter__(self) -> typing.Iterator[bytes]:
        yield b"ok"


class _CustomSyncByteStream(httpx.SyncByteStream):
    def __init__(self, data: bytes) -> None:
        self._data = data
        self.close_calls = 0

    def __iter__(self) -> typing.Iterator[bytes]:
        yield self._data

    def close(self) -> None:
        self.close_calls += 1


class _AsyncHttpcoreStream:
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks
        self.aclose_calls = 0

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk

    async def aclose(self) -> None:
        self.aclose_calls += 1


class _CustomAsyncByteStream(httpx.AsyncByteStream):
    def __init__(self, data: bytes) -> None:
        self._data = data
        self.aclose_calls = 0

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        yield self._data

    async def aclose(self) -> None:
        self.aclose_calls += 1


def test_headers_list_common_lower_bytes_and_edge_cases() -> None:
    sub_key = _BytesSub(b"content-type")
    headers = httpx.Headers(
        typing.cast(
            typing.Any,
            [
                (b"content-type", b"application/json"),
                (b"cache-control", b"no-cache"),
                (b"X-Custom-Upper", b"val"),
                ("X-Str-Key", "str-val"),
                ["x-list-item", "list-val"],
            ],
        )
    )
    assert headers.encoding == "ascii"
    assert headers["content-type"] == "application/json"
    assert headers["x-custom-upper"] == "val"
    assert headers["x-str-key"] == "str-val"
    assert headers["x-list-item"] == "list-val"

    non_ascii_val_hit = httpx.Headers([(b"content-type", b"text/plain; \xe9")])
    assert non_ascii_val_hit._encoding is None
    assert non_ascii_val_hit.encoding == "iso-8859-1"

    non_ascii_val_miss = httpx.Headers([(b"x-other", b"v\xe9")])
    assert non_ascii_val_miss._encoding is None

    non_ascii_key = httpx.Headers([(b"x-\xc3\xa9", b"ok")])
    assert non_ascii_key.encoding == "utf-8"

    sub_headers = httpx.Headers([(sub_key, b"text/plain")])
    raw_k, lower_k, _ = sub_headers._list[0]
    assert raw_k == b"content-type"
    assert lower_k == b"content-type"


def test_response_get_content_decoder_fast_scan_and_fallbacks() -> None:
    r_plain = httpx.Response(200, headers=[(b"content-type", b"text/plain")])
    assert type(r_plain._get_content_decoder()).__name__ == "IdentityDecoder"

    payload = gzip.compress(b"hello")
    r_gzip = httpx.Response(
        200,
        headers=[(b"content-type", b"text/plain"), (b"content-encoding", b"gzip")],
        content=payload,
    )
    assert r_gzip.content == b"hello"

    utf8_headers = httpx.Headers([(b"x-a", b"1")], encoding="utf-8")
    r_utf8 = httpx.Response(200, headers=utf8_headers)
    assert type(r_utf8._get_content_decoder()).__name__ == "IdentityDecoder"

    cp037_plain = httpx.Headers([("x-a", "1")], encoding="cp037")
    r_cp037_plain = httpx.Response(200, headers=cp037_plain)
    assert type(r_cp037_plain._get_content_decoder()).__name__ == "IdentityDecoder"

    cp037_gzip = httpx.Headers([("content-encoding", "gzip")], encoding="cp037")
    r_cp037_gzip = httpx.Response(200, headers=cp037_gzip, content=payload)
    assert r_cp037_gzip.content == b"hello"

    class _SubHeaders(httpx.Headers):
        pass

    r_sub = httpx.Response(200, headers=_SubHeaders([(b"x-a", b"1")]))
    assert type(r_sub._get_content_decoder()).__name__ == "IdentityDecoder"


def _bind_sync(resp: httpx.Response, stream: httpx.SyncByteStream) -> BoundSyncStream:
    bound = BoundSyncStream(stream, response=resp, start=0.0)
    resp.stream = bound
    return bound


def _bind_async(
    resp: httpx.Response, stream: httpx.AsyncByteStream
) -> BoundAsyncStream:
    bound = BoundAsyncStream(stream, response=resp, start=0.0)
    resp.stream = bound
    return bound


def test_response_read_inline_close_happy_and_error_paths() -> None:
    req = httpx.Request("GET", "http://example.test/")

    hc = _SyncHttpcoreStream([b"hello ", b"world"])
    rs = ResponseStream(hc)
    resp = httpx.Response(200, stream=rs, request=req)
    _bind_sync(resp, rs)
    assert resp.read() == b"hello world"
    assert resp.is_closed
    assert hc.close_calls == 1
    assert isinstance(resp.elapsed, datetime.timedelta)

    hc_unbound = _SyncHttpcoreStream([b"unbound"])
    resp_unbound = httpx.Response(200, stream=ResponseStream(hc_unbound), request=req)
    assert resp_unbound.read() == b"unbound"
    assert resp_unbound.is_closed
    assert hc_unbound.close_calls == 1
    with pytest.raises(RuntimeError):
        _ = resp_unbound.elapsed

    resp_noclose = httpx.Response(
        200, stream=ResponseStream(_NoCloseSyncStream([b"nc"])), request=req
    )
    assert resp_noclose.read() == b"nc"
    assert resp_noclose.is_closed

    resp_noneclose = httpx.Response(
        200, stream=ResponseStream(_NoneCloseSyncStream()), request=req
    )
    with pytest.raises(TypeError):
        resp_noneclose.read()
    assert resp_noneclose.is_closed

    hc_read_err = _SyncHttpcoreStream([b"a"], read_error=httpcore.ReadError("boom"))
    rs_read_err = ResponseStream(hc_read_err)
    resp_read_err = httpx.Response(200, stream=rs_read_err, request=req)
    _bind_sync(resp_read_err, rs_read_err)
    with pytest.raises(httpx.ReadError) as exc_info:
        resp_read_err.read()
    assert exc_info.value.request is req
    assert resp_read_err.is_closed
    assert hc_read_err.close_calls == 1
    assert isinstance(resp_read_err.elapsed, datetime.timedelta)

    hc_close_err = _SyncHttpcoreStream([b"a"], close_error=httpcore.ReadError("cboom"))
    rs_close_err = ResponseStream(hc_close_err)
    resp_close_err = httpx.Response(200, stream=rs_close_err, request=req)
    _bind_sync(resp_close_err, rs_close_err)
    with pytest.raises(httpx.ReadError) as exc_info2:
        resp_close_err.read()
    assert exc_info2.value.request is req
    assert resp_close_err.is_closed
    assert hc_close_err.close_calls == 1

    hc_iter_err = _SyncHttpcoreStream([], iter_error=httpcore.ReadError("iboom"))
    rs_iter_err = ResponseStream(hc_iter_err)
    resp_iter_err = httpx.Response(200, stream=rs_iter_err, request=req)
    _bind_sync(resp_iter_err, rs_iter_err)
    with pytest.raises(httpx.ReadError) as exc_info3:
        resp_iter_err.read()
    assert exc_info3.value.request is req
    assert resp_iter_err.is_closed
    assert hc_iter_err.close_calls == 1

    custom_stream = _CustomSyncByteStream(b"custom")
    resp_custom = httpx.Response(200, stream=custom_stream, request=req)
    assert resp_custom.read() == b"custom"
    assert custom_stream.close_calls == 1

    resp_bytes = httpx.Response(200, stream=httpx.ByteStream(b"bs"), request=req)
    assert resp_bytes.read() == b"bs"


def test_response_read_honors_overrides_and_midread_stream_swaps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    req = httpx.Request("GET", "http://example.test/")
    calls: list[str] = []

    class _SubResp(httpx.Response):
        def close(self) -> None:
            calls.append("sub_close")
            super().close()

    r_sub = _SubResp(
        200, stream=ResponseStream(_SyncHttpcoreStream([b"1"])), request=req
    )
    assert r_sub.read() == b"1"
    assert calls == ["sub_close"]

    orig_close = httpx.Response.close

    def _patched_close(self: httpx.Response) -> None:
        calls.append("cls_close")
        orig_close(self)

    monkeypatch.setattr(httpx.Response, "close", _patched_close)
    r_cls = httpx.Response(
        200, stream=ResponseStream(_SyncHttpcoreStream([b"2"])), request=req
    )
    assert r_cls.read() == b"2"
    assert calls[-1] == "cls_close"
    monkeypatch.undo()

    r_inst = httpx.Response(
        200, stream=ResponseStream(_SyncHttpcoreStream([b"3"])), request=req
    )

    def _inst_close() -> None:
        calls.append("inst_close")
        orig_close(r_inst)

    r_inst.close = _inst_close  # type: ignore[method-assign]
    assert r_inst.read() == b"3"
    assert calls[-1] == "inst_close"

    orig_elapsed: typing.Any = httpx.Response.__dict__["elapsed"]

    def _set_elapsed(self: httpx.Response, val: datetime.timedelta) -> None:
        calls.append("cls_elapsed")
        self._elapsed = val

    monkeypatch.setattr(
        httpx.Response, "elapsed", property(orig_elapsed.fget, _set_elapsed)
    )
    rs_el = ResponseStream(_SyncHttpcoreStream([b"4"]))
    r_el = httpx.Response(200, stream=rs_el, request=req)
    _bind_sync(r_el, rs_el)
    assert r_el.read() == b"4"
    assert calls[-1] == "cls_elapsed"
    monkeypatch.undo()

    swapped = _CustomSyncByteStream(b"")
    r_swap: httpx.Response
    hc_swap = _SyncHttpcoreStream(
        [b"5"], on_yield=lambda: setattr(r_swap, "stream", swapped)
    )
    r_swap = httpx.Response(200, stream=ResponseStream(hc_swap), request=req)
    assert r_swap.read() == b"5"
    assert swapped.close_calls == 1
    assert hc_swap.close_calls == 0

    swapped_inner = _CustomSyncByteStream(b"")
    bound_swap: BoundSyncStream
    hc_bswap = _SyncHttpcoreStream(
        [b"6"], on_yield=lambda: setattr(bound_swap, "_stream", swapped_inner)
    )
    rs_bswap = ResponseStream(hc_bswap)
    r_bswap = httpx.Response(200, stream=rs_bswap, request=req)
    bound_swap = _bind_sync(r_bswap, rs_bswap)
    assert r_bswap.read() == b"6"
    assert swapped_inner.close_calls == 1
    assert hc_bswap.close_calls == 0

    swapped_hc = _SyncHttpcoreStream([])
    rs_swap: ResponseStream
    hc_hswap = _SyncHttpcoreStream(
        [b"7"], on_yield=lambda: setattr(rs_swap, "_httpcore_stream", swapped_hc)
    )
    rs_swap = ResponseStream(hc_hswap)
    r_hswap = httpx.Response(200, stream=rs_swap, request=req)
    assert r_hswap.read() == b"7"
    assert swapped_hc.close_calls == 1
    assert hc_hswap.close_calls == 0

    # Duck-typed response bound to BoundSyncStream (no class .elapsed descriptor)
    ns_read = types.SimpleNamespace()
    hc_ns_read = _SyncHttpcoreStream([b"ns"])
    r_ns_read = httpx.Response(200, stream=ResponseStream(hc_ns_read), request=req)
    r_ns_read.stream = BoundSyncStream(
        ResponseStream(hc_ns_read),
        response=typing.cast(httpx.Response, ns_read),
        start=0.0,
    )
    assert r_ns_read.read() == b"ns"
    assert isinstance(ns_read.elapsed, datetime.timedelta)
    assert hc_ns_read.close_calls == 1

    ns_close_rs = types.SimpleNamespace()
    hc_ns_close = _SyncHttpcoreStream([b"ns"])
    r_ns_close = httpx.Response(200, stream=ResponseStream(hc_ns_close), request=req)
    r_ns_close.stream = BoundSyncStream(
        ResponseStream(hc_ns_close),
        response=typing.cast(httpx.Response, ns_close_rs),
        start=0.0,
    )
    r_ns_close.close()
    assert isinstance(ns_close_rs.elapsed, datetime.timedelta)
    assert hc_ns_close.close_calls == 1

    ns_close_bs = types.SimpleNamespace()
    r_ns_bs = httpx.Response(200, stream=httpx.ByteStream(b"ns"), request=req)
    r_ns_bs.stream = BoundSyncStream(
        httpx.ByteStream(b"ns"),
        response=typing.cast(httpx.Response, ns_close_bs),
        start=0.0,
    )
    r_ns_bs.close()
    assert isinstance(ns_close_bs.elapsed, datetime.timedelta)

    # Response subclass with custom __setattr__ observes "elapsed" assignment
    seen_attrs: list[str] = []

    class _TrackSetattrResp(httpx.Response):
        def __setattr__(self, name: str, value: typing.Any) -> None:
            if name == "elapsed":
                seen_attrs.append(name)
            super().__setattr__(name, value)

    rs_sa1 = ResponseStream(_SyncHttpcoreStream([b"sa"]))
    r_sa1 = _TrackSetattrResp(200, stream=rs_sa1, request=req)
    _bind_sync(r_sa1, rs_sa1)
    assert r_sa1.read() == b"sa"

    rs_sa2 = ResponseStream(_SyncHttpcoreStream([b"sa"]))
    r_sa2 = _TrackSetattrResp(200, stream=rs_sa2, request=req)
    _bind_sync(r_sa2, rs_sa2)
    r_sa2.close()
    assert seen_attrs == ["elapsed", "elapsed"]

    # Dual read + close error maps __context__ to httpx.ReadError with .request
    hc_dual = _SyncHttpcoreStream(
        [b"d"],
        read_error=httpcore.ReadError("read-fail"),
        close_error=RuntimeError("close-fail"),
    )
    rs_dual = ResponseStream(hc_dual)
    r_dual = httpx.Response(200, stream=rs_dual, request=req)
    _bind_sync(r_dual, rs_dual)
    with pytest.raises(RuntimeError, match="close-fail") as dual_exc:
        r_dual.read()
    assert isinstance(dual_exc.value.__context__, httpx.ReadError)
    assert dual_exc.value.__context__.request is req
    assert r_dual.is_closed
    assert hc_dual.close_calls == 1


def test_response_close_and_iter_bytes_fast_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    req = httpx.Request("GET", "http://example.test/")

    r_bs = httpx.Response(200, stream=httpx.ByteStream(b"a"), request=req)
    r_bs.close()
    assert r_bs.is_closed

    bs_bound = httpx.ByteStream(b"a")
    r_bound_bs = httpx.Response(200, stream=bs_bound, request=req)
    _bind_sync(r_bound_bs, bs_bound)
    r_bound_bs.close()
    assert isinstance(r_bound_bs.elapsed, datetime.timedelta)

    inner_bs = httpx.ByteStream(b"a")
    custom_closed: list[bool] = []
    inner_bs.close = lambda: custom_closed.append(True)  # type: ignore[method-assign]
    r_bound_bs_custom = httpx.Response(200, stream=inner_bs, request=req)
    _bind_sync(r_bound_bs_custom, inner_bs)
    r_bound_bs_custom.close()
    assert custom_closed == [True]

    hc_ok = _SyncHttpcoreStream([b"a"])
    rs_ok = ResponseStream(hc_ok)
    r_bound_rs = httpx.Response(200, stream=rs_ok, request=req)
    _bind_sync(r_bound_rs, rs_ok)
    r_bound_rs.close()
    assert hc_ok.close_calls == 1
    assert isinstance(r_bound_rs.elapsed, datetime.timedelta)

    hc_err = _SyncHttpcoreStream([b"a"], close_error=httpcore.ReadError("close_fail"))
    rs_err = ResponseStream(hc_err)
    r_bound_err = httpx.Response(200, stream=rs_err, request=req)
    _bind_sync(r_bound_err, rs_err)
    with pytest.raises(httpx.ReadError) as exc_info:
        r_bound_err.close()
    assert exc_info.value.request is req
    assert hc_err.close_calls == 1

    rs_nc = ResponseStream(_NoCloseSyncStream([b"a"]))
    r_bound_nc = httpx.Response(200, stream=rs_nc, request=req)
    _bind_sync(r_bound_nc, rs_nc)
    r_bound_nc.close()
    assert isinstance(r_bound_nc.elapsed, datetime.timedelta)

    rs_none = ResponseStream(_NoneCloseSyncStream())
    r_bound_none = httpx.Response(200, stream=rs_none, request=req)
    _bind_sync(r_bound_none, rs_none)
    with pytest.raises(TypeError):
        r_bound_none.close()

    el_calls: list[bool] = []
    orig_elapsed: typing.Any = httpx.Response.__dict__["elapsed"]

    def _set_el(self: httpx.Response, v: datetime.timedelta) -> None:
        el_calls.append(True)
        self._elapsed = v

    monkeypatch.setattr(httpx.Response, "elapsed", property(orig_elapsed.fget, _set_el))
    hc_el = _SyncHttpcoreStream([b"a"])
    rs_el2 = ResponseStream(hc_el)
    r_bound_el = httpx.Response(200, stream=rs_el2, request=req)
    _bind_sync(r_bound_el, rs_el2)
    r_bound_el.close()
    assert el_calls == [True]
    assert hc_el.close_calls == 1
    monkeypatch.undo()

    custom_sync = _CustomSyncByteStream(b"z")
    r_bound_custom = httpx.Response(200, stream=custom_sync, request=req)
    r_bound_custom.stream = BoundSyncStream(
        custom_sync, response=r_bound_custom, start=0.0
    )
    r_bound_custom.close()
    assert custom_sync.close_calls == 1

    hc_raw = _SyncHttpcoreStream([b"a", b"b"])
    r_raw = httpx.Response(200, stream=ResponseStream(hc_raw), request=req)
    it = r_raw.iter_raw()
    assert next(it) == b"a"
    r_raw.close()
    assert hc_raw.close_calls == 1

    r_async = httpx.Response(200, stream=_CustomAsyncByteStream(b"a"), request=req)
    with pytest.raises(RuntimeError, match="sync close on an async stream"):
        r_async.close()

    # iter_bytes exact-type branches
    for stream in (
        httpx.ByteStream(b"ib1"),
        ResponseStream(_SyncHttpcoreStream([b"ib2"])),
        _CustomSyncByteStream(b"ib3"),
    ):
        r_ib = httpx.Response(200, stream=stream, request=req)
        assert b"".join(r_ib.iter_bytes()) in (b"ib1", b"ib2", b"ib3")

    rs_ib4 = ResponseStream(_SyncHttpcoreStream([b"ib4"]))
    r_ib_bound = httpx.Response(200, stream=rs_ib4, request=req)
    _bind_sync(r_ib_bound, rs_ib4)
    assert b"".join(r_ib_bound.iter_bytes()) == b"ib4"


@pytest.mark.anyio
async def test_async_response_exact_type_short_circuits() -> None:
    req = httpx.Request("GET", "http://example.test/")

    for stream in (
        httpx.ByteStream(b"a1"),
        AsyncResponseStream(_AsyncHttpcoreStream([b"a2"])),
        _CustomAsyncByteStream(b"a3"),
    ):
        r1 = httpx.Response(200, stream=stream, request=req)
        assert await r1.aread() in (b"a1", b"a2", b"a3")

    ars_a4 = AsyncResponseStream(_AsyncHttpcoreStream([b"a4"]))
    r_bound = httpx.Response(200, stream=ars_a4, request=req)
    _bind_async(r_bound, ars_a4)
    assert await r_bound.aread() == b"a4"

    for stream in (
        httpx.ByteStream(b"b1"),
        AsyncResponseStream(_AsyncHttpcoreStream([b"b2"])),
        _CustomAsyncByteStream(b"b3"),
    ):
        r2 = httpx.Response(200, stream=stream, request=req)
        chunks = [c async for c in r2.aiter_bytes()]
        assert b"".join(chunks) in (b"b1", b"b2", b"b3")

    ars_b4 = AsyncResponseStream(_AsyncHttpcoreStream([b"b4"]))
    r_ib_bound = httpx.Response(200, stream=ars_b4, request=req)
    _bind_async(r_ib_bound, ars_b4)
    assert b"".join([c async for c in r_ib_bound.aiter_bytes()]) == b"b4"

    ahc = _AsyncHttpcoreStream([b"c"])
    r_ac = httpx.Response(200, stream=AsyncResponseStream(ahc), request=req)
    await r_ac.aclose()
    assert ahc.aclose_calls == 1

    ahc_raw = _AsyncHttpcoreStream([b"a", b"b"])
    r_araw = httpx.Response(200, stream=AsyncResponseStream(ahc_raw), request=req)
    ait = r_araw.aiter_raw()
    assert await anext(ait) == b"a"
    await r_araw.aclose()
    assert ahc_raw.aclose_calls == 1

    r_ac_custom = httpx.Response(200, stream=_CustomAsyncByteStream(b"c"), request=req)
    await r_ac_custom.aclose()
    assert r_ac_custom.is_closed

    r_sync_err = httpx.Response(200, stream=_CustomSyncByteStream(b"s"), request=req)
    with pytest.raises(RuntimeError, match="async close on a sync stream"):
        await r_sync_err.aclose()


def test_http_transport_url_unwrap_and_stream_guards() -> None:
    captured: list[httpcore.Request] = []

    class _Pool:
        def handle_request(self, req: httpcore.Request) -> httpcore.Response:
            captured.append(req)
            return httpcore.Response(200, content=b"ok")

        def close(self) -> None:
            pass

    transport = httpx.HTTPTransport()
    transport._pool = _Pool()  # type: ignore[assignment]
    try:
        r_empty = transport.handle_request(httpx.Request("GET", "http://example.test"))
        r_empty.close()
        assert captured[-1].url.scheme == b"http"
        assert captured[-1].url.host == b"example.test"
        assert captured[-1].url.target == b"/"

        r_q = transport.handle_request(
            httpx.Request("GET", "https://example.test:8443/p?a=1&b=2")
        )
        r_q.close()
        assert captured[-1].url.scheme == b"https"
        assert captured[-1].url.port == 8443
        assert captured[-1].url.target == b"/p?a=1&b=2"

        r_custom_scheme = transport.handle_request(
            httpx.Request("GET", "ftp://example.test/file")
        )
        r_custom_scheme.close()
        assert captured[-1].url.scheme == b"ftp"

        r_stream = transport.handle_request(
            httpx.Request(
                "POST",
                "http://example.test/up",
                headers={"Host": "example.test"},
                stream=_CustomSyncByteStream(b"hi"),
            )
        )
        r_stream.close()

        class _SubURL(httpx.URL):
            @property
            def raw_path(self) -> bytes:
                return b"/sub"

        req_sub = httpx.Request("GET", _SubURL("http://example.test/orig"))
        req_sub.url = _SubURL("http://example.test/orig")
        r_sub = transport.handle_request(req_sub)
        r_sub.close()
        assert captured[-1].url.target == b"/sub"

        class _ExplodingPathURL(httpx.URL):
            @property
            def raw_path(self) -> bytes:
                raise AssertionError(
                    "raw_path accessed before raw_host validation"
                )  # pragma: no cover

        req_bad_host = httpx.Request("GET", "http://example.test/")
        req_bad_host.url = _ExplodingPathURL("http:///missing")
        with pytest.raises(httpx.LocalProtocolError, match="missing a host"):
            transport.handle_request(req_bad_host)

        with pytest.raises(RuntimeError, match="async request with an HTTPTransport"):
            transport.handle_request(
                httpx.Request(
                    "GET", "http://example.test/", stream=_CustomAsyncByteStream(b"x")
                )
            )
    finally:
        transport.close()


@pytest.mark.anyio
async def test_async_http_transport_url_unwrap_and_stream_guards() -> None:
    captured: list[httpcore.Request] = []

    class _AsyncPool:
        async def handle_async_request(
            self, req: httpcore.Request
        ) -> httpcore.Response:
            captured.append(req)
            return httpcore.Response(200, content=b"ok")

        async def aclose(self) -> None:
            pass

    transport = httpx.AsyncHTTPTransport()
    transport._pool = _AsyncPool()  # type: ignore[assignment]
    try:
        r_empty = await transport.handle_async_request(
            httpx.Request("GET", "http://example.test")
        )
        await r_empty.aclose()
        assert captured[-1].url.target == b"/"

        r_q = await transport.handle_async_request(
            httpx.Request("GET", "https://example.test:8443/p?x=9")
        )
        await r_q.aclose()
        assert captured[-1].url.target == b"/p?x=9"

        r_ftp = await transport.handle_async_request(
            httpx.Request("GET", "ftp://example.test/f")
        )
        await r_ftp.aclose()
        assert captured[-1].url.scheme == b"ftp"

        r_stream = await transport.handle_async_request(
            httpx.Request(
                "POST",
                "http://example.test/up",
                headers={"Host": "example.test"},
                stream=_CustomAsyncByteStream(b"hi"),
            )
        )
        await r_stream.aclose()

        class _SubURL(httpx.URL):
            @property
            def raw_path(self) -> bytes:
                return b"/asub"

        req_sub = httpx.Request("GET", "http://example.test/orig")
        req_sub.url = _SubURL("http://example.test/orig")
        r_sub = await transport.handle_async_request(req_sub)
        await r_sub.aclose()
        assert captured[-1].url.target == b"/asub"

        class _ExplodingPathURL(httpx.URL):
            @property
            def raw_path(self) -> bytes:
                raise AssertionError(
                    "raw_path accessed before raw_host validation"
                )  # pragma: no cover

        req_bad_host = httpx.Request("GET", "http://example.test/")
        req_bad_host.url = _ExplodingPathURL("http:///missing")
        with pytest.raises(httpx.LocalProtocolError, match="missing a host"):
            await transport.handle_async_request(req_bad_host)

        with pytest.raises(
            RuntimeError, match="sync request with an AsyncHTTPTransport"
        ):
            await transport.handle_async_request(
                httpx.Request(
                    "GET", "http://example.test/", stream=_CustomSyncByteStream(b"x")
                )
            )
    finally:
        await transport.aclose()


def test_sync_client_build_send_redirect_and_single_request_fast_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []

    with httpx.Client(
        base_url="http://example.test",
        headers={"X-Base": "1"},
        timeout=httpx.Timeout(1.0, read=2.0, write=3.0, pool=4.0),
        trust_env=False,
    ) as client:
        req1 = client.build_request("GET", "/a")
        req1.headers["X-Mutated"] = "yes"
        assert "X-Mutated" not in client.headers
        assert req1.extensions["timeout"] == {
            "connect": 1.0,
            "read": 2.0,
            "write": 3.0,
            "pool": 4.0,
        }

        req_explicit = client.build_request(
            "GET", "/a", headers={"X-Extra": "2"}, cookies={"sid": "abc"}, timeout=9.0
        )
        assert req_explicit.headers["X-Extra"] == "2"
        assert "sid=abc" in req_explicit.headers["Cookie"]
        assert req_explicit.extensions["timeout"]["read"] == 9.0

        client.cookies.set("persisted", "p1", domain="example.test")
        req_cookie = client.build_request("GET", "/a")
        assert "persisted=p1" in req_cookie.headers["Cookie"]

    orig_mh = BaseClient._merge_headers

    def _patched_mh(self: BaseClient, h: typing.Any = None) -> typing.Any:
        events.append("mh")
        return orig_mh(self, h)

    monkeypatch.setattr(BaseClient, "_merge_headers", _patched_mh)
    with httpx.Client(base_url="http://example.test", trust_env=False) as c_mh:
        c_mh.build_request("GET", "/a")
    assert events == ["mh"]
    monkeypatch.undo()

    orig_as_dict = httpx.Timeout.as_dict

    def _patched_as_dict(self: httpx.Timeout) -> dict[str, float | None]:
        events.append("timeout_as_dict")
        return orig_as_dict(self)

    monkeypatch.setattr(httpx.Timeout, "as_dict", _patched_as_dict)
    with httpx.Client(base_url="http://example.test", trust_env=False) as c_td:
        c_td.build_request("GET", "/a")
    assert "timeout_as_dict" in events
    monkeypatch.undo()

    orig_st = BaseClient._set_timeout

    def _patched_st(self: BaseClient, r: httpx.Request) -> None:
        events.append("st")
        orig_st(self, r)

    monkeypatch.setattr(BaseClient, "_set_timeout", _patched_st)
    with httpx.Client(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, content=b"ok")),
        trust_env=False,
    ) as c_st:
        c_st.get("http://example.test/a")
    assert "st" in events
    monkeypatch.undo()

    class _SubReq(httpx.Request):
        pass

    class _SubResp(httpx.Response):
        @property
        def has_redirect_location(self) -> bool:
            events.append("sub_redir")
            return super().has_redirect_location

    gen_closed: list[bool] = []

    def _body_gen() -> typing.Iterator[bytes]:
        try:
            yield b"part"
        finally:
            gen_closed.append(True)

    mode = "ok"

    class _SwitchTransport(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            if mode == "sub_resp":
                return _SubResp(200, content=b"sub")
            if mode == "bad_resp":
                return "not-a-response"  # type: ignore[return-value]
            if mode == "bad_stream":
                return httpx.Response(200, stream=_CustomAsyncByteStream(b"x"))
            if mode == "resp_stream":
                return httpx.Response(
                    200, stream=ResponseStream(_SyncHttpcoreStream([b"rs"]))
                )
            if mode == "custom_stream":
                return httpx.Response(200, stream=_CustomSyncByteStream(b"cs"))
            if mode == "consume_gen":
                list(request.stream)  # type: ignore[arg-type]
                return httpx.Response(200, content=b"gen")
            if mode == "redir_no_loc":
                return httpx.Response(302)
            if request.url.path == "/hop":
                return httpx.Response(302, headers={"Location": "/final"})
            return httpx.Response(200, content=b"final")

    with httpx.Client(transport=_SwitchTransport(), trust_env=False) as client:
        with pytest.raises(TypeError, match="Expected Request"):
            client.send("nope")  # type: ignore[arg-type]

        r_sub_req = client.send(_SubReq("GET", "http://example.test/final"))
        assert r_sub_req.content == b"final"

        mode = "sub_resp"
        assert client.get("http://example.test/x").content == b"sub"
        assert "sub_redir" in events

        orig_hrl: typing.Any = httpx.Response.__dict__["has_redirect_location"]

        def _patched_hrl(self: httpx.Response) -> bool:
            events.append("cls_hrl")
            return bool(orig_hrl.fget(self))

        monkeypatch.setattr(
            httpx.Response, "has_redirect_location", property(_patched_hrl)
        )
        mode = "ok"
        assert client.get("http://example.test/final").content == b"final"
        assert "cls_hrl" in events
        monkeypatch.undo()

        mode = "redir_no_loc"
        assert (
            client.get("http://example.test/x", follow_redirects=True).status_code
            == 302
        )

        mode = "ok"
        r_hop = client.get("http://example.test/hop", follow_redirects=True)
        assert r_hop.content == b"final"
        assert len(r_hop.history) == 1

        shared = [0]
        r_shared = client._send_handling_redirects(
            client.build_request("GET", "http://example.test/hop"),
            follow_redirects=True,
            history=[],
            redirects_followed=shared,
        )
        r_shared.read()
        assert shared == [1]

        prior = httpx.Response(302, headers={"Location": "/hop"})
        with pytest.raises(httpx.TooManyRedirects):
            client.max_redirects = 1
            client._send_handling_redirects(
                client.build_request("GET", "http://example.test/hop"),
                follow_redirects=True,
                history=[prior],
            )
        with pytest.raises(httpx.TooManyRedirects):
            client.max_redirects = 0
            client._send_handling_redirects(
                client.build_request("GET", "http://example.test/final"),
                follow_redirects=True,
                history=[prior],
            )
        client.max_redirects = 20

        mode = "resp_stream"
        assert client.get("http://example.test/rs").content == b"rs"

        mode = "custom_stream"
        assert client.get("http://example.test/cs").content == b"cs"

        mode = "consume_gen"
        assert (
            client.post("http://example.test/g", content=_body_gen()).content == b"gen"
        )
        assert gen_closed == [True]

        mode = "bad_resp"
        with pytest.raises(TypeError, match="Transport must return a Response"):
            client.get("http://example.test/bad")

        mode = "bad_stream"
        with pytest.raises(RuntimeError, match="async response stream"):
            client.get("http://example.test/bads")

        with pytest.raises(RuntimeError, match="async request with a sync Client"):
            client.send(
                httpx.Request(
                    "GET", "http://example.test/", stream=_CustomAsyncByteStream(b"a")
                )
            )


@pytest.mark.anyio
async def test_async_client_send_redirect_and_single_request_fast_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []

    orig_st = BaseClient._set_timeout

    def _patched_ast(self: BaseClient, r: httpx.Request) -> None:
        events.append("ast")
        orig_st(self, r)

    monkeypatch.setattr(BaseClient, "_set_timeout", _patched_ast)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, content=b"ok")),
        trust_env=False,
    ) as c_st:
        await c_st.get("http://example.test/a")
    assert "ast" in events
    monkeypatch.undo()

    class _SubReq(httpx.Request):
        pass

    class _SubResp(httpx.Response):
        @property
        def has_redirect_location(self) -> bool:
            events.append("asub_redir")
            return super().has_redirect_location

    agen_closed: list[bool] = []

    async def _abody_gen() -> typing.AsyncIterator[bytes]:
        try:
            yield b"part"
        finally:
            agen_closed.append(True)

    mode = "ok"

    class _AsyncSwitchTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if mode == "sub_resp":
                return _SubResp(200, content=b"sub")
            if mode == "bad_resp":
                return "not-a-response"  # type: ignore[return-value]
            if mode == "bad_stream":
                return httpx.Response(200, stream=_CustomSyncByteStream(b"x"))
            if mode == "resp_stream":
                return httpx.Response(
                    200, stream=AsyncResponseStream(_AsyncHttpcoreStream([b"ars"]))
                )
            if mode == "custom_stream":
                return httpx.Response(200, stream=_CustomAsyncByteStream(b"acs"))
            if mode == "consume_gen":
                async for _ in request.stream:  # type: ignore[union-attr]
                    pass
                return httpx.Response(200, content=b"agen")
            if mode == "redir_no_loc":
                return httpx.Response(302)
            if request.url.path == "/hop":
                return httpx.Response(302, headers={"Location": "/final"})
            return httpx.Response(200, content=b"final")

    async with httpx.AsyncClient(
        transport=_AsyncSwitchTransport(), trust_env=False
    ) as client:
        with pytest.raises(TypeError, match="Expected Request"):
            await client.send("nope")  # type: ignore[arg-type]

        r_sub_req = await client.send(_SubReq("GET", "http://example.test/final"))
        assert r_sub_req.content == b"final"

        mode = "sub_resp"
        assert (await client.get("http://example.test/x")).content == b"sub"
        assert "asub_redir" in events

        orig_hrl: typing.Any = httpx.Response.__dict__["has_redirect_location"]

        def _patched_ahrl(self: httpx.Response) -> bool:
            events.append("acls_hrl")
            return bool(orig_hrl.fget(self))

        monkeypatch.setattr(
            httpx.Response, "has_redirect_location", property(_patched_ahrl)
        )
        mode = "ok"
        assert (await client.get("http://example.test/final")).content == b"final"
        assert "acls_hrl" in events
        monkeypatch.undo()

        mode = "redir_no_loc"
        assert (
            await client.get("http://example.test/x", follow_redirects=True)
        ).status_code == 302

        mode = "ok"
        r_hop = await client.get("http://example.test/hop", follow_redirects=True)
        assert r_hop.content == b"final"
        assert len(r_hop.history) == 1

        shared = [0]
        r_shared = await client._send_handling_redirects(
            client.build_request("GET", "http://example.test/hop"),
            follow_redirects=True,
            history=[],
            redirects_followed=shared,
        )
        await r_shared.aread()
        assert shared == [1]

        prior = httpx.Response(302, headers={"Location": "/hop"})
        with pytest.raises(httpx.TooManyRedirects):
            client.max_redirects = 1
            await client._send_handling_redirects(
                client.build_request("GET", "http://example.test/hop"),
                follow_redirects=True,
                history=[prior],
            )
        with pytest.raises(httpx.TooManyRedirects):
            client.max_redirects = 0
            await client._send_handling_redirects(
                client.build_request("GET", "http://example.test/final"),
                follow_redirects=True,
                history=[prior],
            )
        client.max_redirects = 20

        mode = "resp_stream"
        assert (await client.get("http://example.test/rs")).content == b"ars"

        mode = "custom_stream"
        assert (await client.get("http://example.test/cs")).content == b"acs"

        mode = "consume_gen"
        assert (
            await client.post("http://example.test/g", content=_abody_gen())
        ).content == b"agen"
        assert agen_closed == [True]

        mode = "bad_resp"
        with pytest.raises(TypeError, match="Transport must return a Response"):
            await client.get("http://example.test/bad")

        mode = "bad_stream"
        with pytest.raises(RuntimeError, match="sync response stream"):
            await client.get("http://example.test/bads")

        with pytest.raises(RuntimeError, match="sync request with an AsyncClient"):
            await client.send(
                httpx.Request(
                    "GET", "http://example.test/", stream=_CustomSyncByteStream(b"s")
                )
            )
