from __future__ import annotations

import inspect
import pathlib
import typing

import anyio
import httpcore
import pytest

import httpx


class _EarlyRejectSyncStream(httpcore.NetworkStream):
    def __init__(
        self,
        *,
        status_line: bytes = b"HTTP/1.1 413 Payload Too Large",
        headers: bytes = b"Content-Length: 9\r\nConnection: close\r\n",
        body: bytes = b"too large",
        fail_after_writes: int = 2,
        fail_read: bool = False,
    ) -> None:
        self._status_line = status_line
        self._headers = headers
        self._body = body
        self._fail_after_writes = fail_after_writes
        self._fail_read = fail_read
        self._writes = 0
        self._read_done = False

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        if self._fail_read:
            raise httpcore.ReadError("connection reset by peer")
        if not self._read_done:
            self._read_done = True
            return self._status_line + b"\r\n" + self._headers + b"\r\n" + self._body
        return b""  # pragma: no cover

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self._writes += 1
        if self._writes >= self._fail_after_writes:
            raise httpcore.WriteError("server rejected upload early")

    def close(self) -> None:
        pass

    def start_tls(
        self, *args: typing.Any, **kwargs: typing.Any
    ) -> httpcore.NetworkStream:
        raise NotImplementedError  # pragma: no cover

    def get_extra_info(self, info: str) -> typing.Any:
        return None  # pragma: no cover


class _SequenceSyncBackend(httpcore.NetworkBackend):
    def __init__(self, streams: typing.Sequence[httpcore.NetworkStream]) -> None:
        self._streams = list(streams)

    def connect_tcp(
        self, *args: typing.Any, **kwargs: typing.Any
    ) -> httpcore.NetworkStream:
        return self._streams.pop(0)

    def connect_unix_socket(
        self, *args: typing.Any, **kwargs: typing.Any
    ) -> httpcore.NetworkStream:
        raise NotImplementedError  # pragma: no cover

    def sleep(self, seconds: float) -> None:
        pass  # pragma: no cover


class _EarlyRejectAsyncStream(httpcore.AsyncNetworkStream):
    def __init__(
        self,
        *,
        status_line: bytes = b"HTTP/1.1 413 Payload Too Large",
        headers: bytes = b"Content-Length: 9\r\nConnection: close\r\n",
        body: bytes = b"too large",
        fail_after_writes: int = 2,
        fail_read: bool = False,
    ) -> None:
        self._status_line = status_line
        self._headers = headers
        self._body = body
        self._fail_after_writes = fail_after_writes
        self._fail_read = fail_read
        self._writes = 0
        self._read_done = False

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        if self._fail_read:
            raise httpcore.ReadError("connection reset by peer")
        if not self._read_done:
            self._read_done = True
            return self._status_line + b"\r\n" + self._headers + b"\r\n" + self._body
        return b""  # pragma: no cover

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self._writes += 1
        if self._writes >= self._fail_after_writes:
            raise httpcore.WriteError("server rejected upload early")

    async def aclose(self) -> None:
        pass

    async def start_tls(
        self, *args: typing.Any, **kwargs: typing.Any
    ) -> httpcore.AsyncNetworkStream:
        raise NotImplementedError  # pragma: no cover

    def get_extra_info(self, info: str) -> typing.Any:
        return None  # pragma: no cover


class _SequenceAsyncBackend(httpcore.AsyncNetworkBackend):
    def __init__(self, streams: typing.Sequence[httpcore.AsyncNetworkStream]) -> None:
        self._streams = list(streams)

    async def connect_tcp(
        self, *args: typing.Any, **kwargs: typing.Any
    ) -> httpcore.AsyncNetworkStream:
        return self._streams.pop(0)

    async def connect_unix_socket(
        self, *args: typing.Any, **kwargs: typing.Any
    ) -> httpcore.AsyncNetworkStream:
        raise NotImplementedError  # pragma: no cover

    async def sleep(self, seconds: float) -> None:
        await anyio.lowlevel.checkpoint()  # pragma: no cover


# ---------------------------------------------------------------------------
# 1. Early 413 rejection closes abandoned custom SyncByteStream / AsyncByteStream
#    generators (and open file handles) deterministically BEFORE return
# ---------------------------------------------------------------------------


def test_pr48b_sync_early_413_closes_custom_stream_and_direct_generator(
    tmp_path: pathlib.Path,
) -> None:
    sample = tmp_path / "upload.bin"
    sample.write_bytes(b"X" * 262_144)

    # (a) Custom SyncByteStream with default no-op close() holding a real open file
    gen_ref: typing.Generator[bytes, None, None] | None = None
    opened_fh: typing.BinaryIO | None = None
    finally_ran = False

    class _CustomSyncFileStream(httpx.SyncByteStream):
        def __iter__(self) -> typing.Iterator[bytes]:
            nonlocal gen_ref

            def _gen() -> typing.Generator[bytes, None, None]:
                nonlocal opened_fh, finally_ran
                with open(sample, "rb") as f:
                    opened_fh = f
                    try:
                        while True:
                            yield f.read(16_384)
                    finally:
                        finally_ran = True

            gen_ref = _gen()
            return gen_ref

    transport = httpx.HTTPTransport(trust_env=False)
    transport._pool._network_backend = _SequenceSyncBackend([_EarlyRejectSyncStream()])
    with httpx.Client(transport=transport, trust_env=False) as client:
        resp = client.post(
            "http://example.test/upload", content=_CustomSyncFileStream()
        )
        assert resp.status_code == 413
        assert gen_ref is not None
        assert inspect.getgeneratorstate(gen_ref) == inspect.GEN_CLOSED
        assert finally_ran is True
        assert opened_fh is not None and opened_fh.closed is True

    # (b) Direct transport.handle_request() with plain generator (IteratorByteStream)
    direct_finally = False

    def _plain_gen() -> typing.Generator[bytes, None, None]:
        nonlocal direct_finally
        try:
            while True:
                yield b"Y" * 16_384
        finally:
            direct_finally = True

    plain = _plain_gen()
    direct_tr = httpx.HTTPTransport(trust_env=False)
    direct_tr._pool._network_backend = _SequenceSyncBackend([_EarlyRejectSyncStream()])
    with direct_tr:
        req = httpx.Request("POST", "http://example.test/upload", content=plain)
        resp2 = direct_tr.handle_request(req)
        assert resp2.status_code == 413
        assert inspect.getgeneratorstate(plain) == inspect.GEN_CLOSED
        assert direct_finally is True
        resp2.close()


@pytest.mark.anyio
async def test_pr48b_async_early_413_closes_custom_stream_and_direct_generator(
    tmp_path: pathlib.Path,
) -> None:
    sample = tmp_path / "upload.bin"
    sample.write_bytes(b"X" * 262_144)

    # (a) Custom AsyncByteStream with default no-op aclose() holding a real open file
    ag_ref: typing.AsyncGenerator[bytes, None] | None = None
    opened_fh: typing.BinaryIO | None = None
    finally_ran = False

    class _CustomAsyncFileStream(httpx.AsyncByteStream):
        def __aiter__(self) -> typing.AsyncIterator[bytes]:
            nonlocal ag_ref

            async def _agen() -> typing.AsyncGenerator[bytes, None]:
                nonlocal opened_fh, finally_ran
                with open(sample, "rb") as f:
                    opened_fh = f
                    try:
                        while True:
                            yield f.read(16_384)
                    finally:
                        finally_ran = True

            ag_ref = _agen()
            return ag_ref

    transport = httpx.AsyncHTTPTransport(
        trust_env=False,
        network_backend=_SequenceAsyncBackend([_EarlyRejectAsyncStream()]),
    )
    async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
        resp = await client.post(
            "http://example.test/upload", content=_CustomAsyncFileStream()
        )
        assert resp.status_code == 413
        assert ag_ref is not None
        assert inspect.getasyncgenstate(ag_ref) == inspect.AGEN_CLOSED
        assert finally_ran is True
        assert opened_fh is not None and opened_fh.closed is True

    # (b) Direct transport.handle_async_request() with plain async generator
    direct_finally = False

    async def _plain_agen() -> typing.AsyncGenerator[bytes, None]:
        nonlocal direct_finally
        try:
            while True:
                yield b"Y" * 16_384
        finally:
            direct_finally = True

    plain = _plain_agen()
    direct_tr = httpx.AsyncHTTPTransport(
        trust_env=False,
        network_backend=_SequenceAsyncBackend([_EarlyRejectAsyncStream()]),
    )
    async with direct_tr:
        req = httpx.Request("POST", "http://example.test/upload", content=plain)
        resp2 = await direct_tr.handle_async_request(req)
        assert resp2.status_code == 413
        assert inspect.getasyncgenstate(plain) == inspect.AGEN_CLOSED
        assert direct_finally is True
        await resp2.aclose()


# ---------------------------------------------------------------------------
# 2. Mid-upload ReadError / cancellation closes suspended custom stream iter
# ---------------------------------------------------------------------------


def test_pr48b_sync_mid_upload_read_error_closes_custom_stream_iter() -> None:
    gen_ref: typing.Generator[bytes, None, None] | None = None
    finally_ran = False

    class _CustomSyncStream(httpx.SyncByteStream):
        def __iter__(self) -> typing.Iterator[bytes]:
            nonlocal gen_ref

            def _gen() -> typing.Generator[bytes, None, None]:
                nonlocal finally_ran
                try:
                    while True:
                        yield b"Z" * 16_384
                finally:
                    finally_ran = True

            gen_ref = _gen()
            return gen_ref

    transport = httpx.HTTPTransport(trust_env=False)
    transport._pool._network_backend = _SequenceSyncBackend(
        [_EarlyRejectSyncStream(fail_read=True)]
    )
    with httpx.Client(transport=transport, trust_env=False) as client:
        with pytest.raises(httpx.ReadError):
            client.post("http://example.test/upload", content=_CustomSyncStream())
        assert gen_ref is not None
        assert inspect.getgeneratorstate(gen_ref) == inspect.GEN_CLOSED
        assert finally_ran is True


@pytest.mark.anyio
async def test_pr48b_async_mid_upload_read_error_and_cancel_close_custom_iter() -> None:
    # (a) ReadError mid-upload
    ag_ref: typing.AsyncGenerator[bytes, None] | None = None
    finally_ran = False

    class _CustomAsyncStream(httpx.AsyncByteStream):
        def __aiter__(self) -> typing.AsyncIterator[bytes]:
            nonlocal ag_ref

            async def _agen() -> typing.AsyncGenerator[bytes, None]:
                nonlocal finally_ran
                try:
                    while True:
                        yield b"Z" * 16_384
                finally:
                    finally_ran = True

            ag_ref = _agen()
            return ag_ref

    transport = httpx.AsyncHTTPTransport(
        trust_env=False,
        network_backend=_SequenceAsyncBackend(
            [_EarlyRejectAsyncStream(fail_read=True)]
        ),
    )
    async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
        with pytest.raises(httpx.ReadError):
            await client.post(
                "http://example.test/upload", content=_CustomAsyncStream()
            )
        assert ag_ref is not None
        assert inspect.getasyncgenstate(ag_ref) == inspect.AGEN_CLOSED
        assert finally_ran is True

    # (b) CancelScope cancellation mid-write shields suspended generator aclose()
    cancel_finally = False
    cancel_ag: typing.AsyncGenerator[bytes, None] | None = None

    with anyio.CancelScope() as cs:

        class _CancelOnWriteStream(_EarlyRejectAsyncStream):
            async def write(self, buffer: bytes, timeout: float | None = None) -> None:
                self._writes += 1
                if self._writes >= 2:
                    cs.cancel()
                    await anyio.lowlevel.checkpoint()

        class _CancelStream(httpx.AsyncByteStream):
            def __aiter__(self) -> typing.AsyncIterator[bytes]:
                nonlocal cancel_ag

                async def _agen() -> typing.AsyncGenerator[bytes, None]:
                    nonlocal cancel_finally
                    try:
                        yield b"chunk-1"
                        yield b"chunk-2"  # pragma: no cover
                    finally:
                        await anyio.lowlevel.checkpoint()
                        cancel_finally = True

                cancel_ag = _agen()
                return cancel_ag

        tr_cancel = httpx.AsyncHTTPTransport(
            trust_env=False,
            network_backend=_SequenceAsyncBackend([_CancelOnWriteStream()]),
        )
        async with httpx.AsyncClient(transport=tr_cancel, trust_env=False) as client:
            await client.post("http://example.test/upload", content=_CancelStream())

    assert cs.cancelled_caught is True
    assert cancel_ag is not None
    assert inspect.getasyncgenstate(cancel_ag) == inspect.AGEN_CLOSED
    assert cancel_finally is True


# ---------------------------------------------------------------------------
# 3. Replayable custom stream on 307 redirect, multi-attempt retries,
#    iterator-close error cleanup, and ByteStream zero-overhead fast path
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr48b_replayable_custom_stream_307_redirect_sync_and_async() -> None:
    # Sync 307: attempt 1 iter closes, stream stays open, attempt 2 succeeds
    sync_iters: list[typing.Generator[bytes, None, None]] = []
    sync_stream_closed = False

    class _ReplaySyncStream(httpx.SyncByteStream):
        def __iter__(self) -> typing.Iterator[bytes]:
            def _gen() -> typing.Generator[bytes, None, None]:
                yield b"part-1-"
                yield b"part-2"

            g = _gen()
            sync_iters.append(g)
            return g

        def close(self) -> None:
            nonlocal sync_stream_closed
            sync_stream_closed = True  # pragma: no cover

    s_307 = _EarlyRejectSyncStream(
        status_line=b"HTTP/1.1 307 Temporary Redirect",
        headers=b"Location: /final\r\nContent-Length: 0\r\nConnection: close\r\n",
        body=b"",
        fail_after_writes=2,
    )
    s_200 = _EarlyRejectSyncStream(
        status_line=b"HTTP/1.1 200 OK",
        headers=b"Content-Length: 2\r\nConnection: close\r\n",
        body=b"ok",
        fail_after_writes=100,
    )
    tr_s = httpx.HTTPTransport(trust_env=False)
    tr_s._pool._network_backend = _SequenceSyncBackend([s_307, s_200])
    with httpx.Client(
        transport=tr_s, follow_redirects=True, trust_env=False
    ) as client_s:
        r_s = client_s.post("http://example.test/start", content=_ReplaySyncStream())
        assert r_s.status_code == 200
        assert r_s.text == "ok"
        assert len(sync_iters) == 2
        assert inspect.getgeneratorstate(sync_iters[0]) == inspect.GEN_CLOSED
        assert inspect.getgeneratorstate(sync_iters[1]) == inspect.GEN_CLOSED
        assert sync_stream_closed is False

    # Async 307 -> exact 1:1 parity
    async_iters: list[typing.AsyncGenerator[bytes, None]] = []
    async_stream_closed = False

    class _ReplayAsyncStream(httpx.AsyncByteStream):
        def __aiter__(self) -> typing.AsyncIterator[bytes]:
            async def _agen() -> typing.AsyncGenerator[bytes, None]:
                yield b"part-1-"
                yield b"part-2"

            ag = _agen()
            async_iters.append(ag)
            return ag

        async def aclose(self) -> None:
            nonlocal async_stream_closed
            async_stream_closed = True  # pragma: no cover

    a_307 = _EarlyRejectAsyncStream(
        status_line=b"HTTP/1.1 307 Temporary Redirect",
        headers=b"Location: /final\r\nContent-Length: 0\r\nConnection: close\r\n",
        body=b"",
        fail_after_writes=2,
    )
    a_200 = _EarlyRejectAsyncStream(
        status_line=b"HTTP/1.1 200 OK",
        headers=b"Content-Length: 2\r\nConnection: close\r\n",
        body=b"ok",
        fail_after_writes=100,
    )
    tr_a = httpx.AsyncHTTPTransport(
        trust_env=False,
        network_backend=_SequenceAsyncBackend([a_307, a_200]),
    )
    async with httpx.AsyncClient(
        transport=tr_a, follow_redirects=True, trust_env=False
    ) as client_a:
        r_a = await client_a.post(
            "http://example.test/start", content=_ReplayAsyncStream()
        )
        assert r_a.status_code == 200
        assert r_a.text == "ok"
        assert len(async_iters) == 2
        assert inspect.getasyncgenstate(async_iters[0]) == inspect.AGEN_CLOSED
        assert inspect.getasyncgenstate(async_iters[1]) == inspect.AGEN_CLOSED
        assert async_stream_closed is False


@pytest.mark.anyio
async def test_pr48b_multi_iter_retry_and_close_error_cleanup_sync_and_async() -> None:
    # 1. Pool calls iter()/aiter() twice (simulated retry) -> BOTH iterators closed!
    sync_closed_ids: list[int] = []

    class _MultiSyncStream(httpx.SyncByteStream):
        def __init__(self) -> None:
            self._n = 0

        def __iter__(self) -> typing.Iterator[bytes]:
            idx = self._n
            self._n += 1

            def _gen() -> typing.Generator[bytes, None, None]:
                try:
                    yield b"a"
                    yield b"b"  # pragma: no cover
                finally:
                    sync_closed_ids.append(idx)

            return _gen()

    class _DoubleIterSyncPool:
        def handle_request(self, req: httpcore.Request) -> httpcore.Response:
            assert isinstance(req.stream, typing.Iterable)
            next(iter(req.stream))
            next(iter(req.stream))
            return httpcore.Response(200, content=b"ok")

    tr_ms = httpx.HTTPTransport(trust_env=False)
    tr_ms._pool = typing.cast(httpcore.ConnectionPool, _DoubleIterSyncPool())
    r_ms = tr_ms.handle_request(
        httpx.Request("POST", "http://example.test/", content=_MultiSyncStream())
    )
    r_ms.close()
    assert sync_closed_ids == [0, 1]

    async_closed_ids: list[int] = []

    class _MultiAsyncStream(httpx.AsyncByteStream):
        def __init__(self) -> None:
            self._n = 0

        def __aiter__(self) -> typing.AsyncIterator[bytes]:
            idx = self._n
            self._n += 1

            async def _agen() -> typing.AsyncGenerator[bytes, None]:
                try:
                    yield b"a"
                    yield b"b"  # pragma: no cover
                finally:
                    async_closed_ids.append(idx)

            return _agen()

    class _DoubleIterAsyncPool:
        async def handle_async_request(
            self, req: httpcore.Request
        ) -> httpcore.Response:
            assert isinstance(req.stream, typing.AsyncIterable)
            await anext(aiter(req.stream))
            await anext(aiter(req.stream))
            return httpcore.Response(200, content=b"ok")

    tr_ma = httpx.AsyncHTTPTransport(trust_env=False)
    tr_ma._pool = typing.cast(httpcore.AsyncConnectionPool, _DoubleIterAsyncPool())
    r_ma = await tr_ma.handle_async_request(
        httpx.Request("POST", "http://example.test/", content=_MultiAsyncStream())
    )
    await r_ma.aclose()
    assert sorted(async_closed_ids) == [0, 1]

    # 2. If abandoned iterator's finally raises on 413, httpcore resp still closes
    sync_resp_closed = False

    class _TrackedSyncResp:
        def __iter__(self) -> typing.Iterator[bytes]:
            yield b"err"  # pragma: no cover

        def close(self) -> None:
            nonlocal sync_resp_closed
            sync_resp_closed = True

    class _BoomCloseSyncStream(httpx.SyncByteStream):
        def __iter__(self) -> typing.Iterator[bytes]:
            try:
                yield b"a"
                yield b"b"  # pragma: no cover
            finally:
                raise RuntimeError("sync-iter-close-boom")

    class _EarlySyncPool:
        def handle_request(self, req: httpcore.Request) -> httpcore.Response:
            assert isinstance(req.stream, typing.Iterable)
            next(iter(req.stream))
            return httpcore.Response(413, content=_TrackedSyncResp())

    tr_bs = httpx.HTTPTransport(trust_env=False)
    tr_bs._pool = typing.cast(httpcore.ConnectionPool, _EarlySyncPool())
    with pytest.raises(RuntimeError, match="sync-iter-close-boom"):
        tr_bs.handle_request(
            httpx.Request(
                "POST", "http://example.test/", content=_BoomCloseSyncStream()
            )
        )
    assert sync_resp_closed is True

    async_resp_closed = False

    class _TrackedAsyncResp:
        async def __aiter__(self) -> typing.AsyncIterator[bytes]:
            yield b"err"  # pragma: no cover

        async def aclose(self) -> None:
            nonlocal async_resp_closed
            async_resp_closed = True

    class _BoomCloseAsyncStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> typing.AsyncIterator[bytes]:
            try:
                yield b"a"
                yield b"b"  # pragma: no cover
            finally:
                raise RuntimeError("async-iter-close-boom")

    class _EarlyAsyncPool:
        async def handle_async_request(
            self, req: httpcore.Request
        ) -> httpcore.Response:
            assert isinstance(req.stream, typing.AsyncIterable)
            await anext(aiter(req.stream))
            return httpcore.Response(413, content=_TrackedAsyncResp())

    tr_ba = httpx.AsyncHTTPTransport(trust_env=False)
    tr_ba._pool = typing.cast(httpcore.AsyncConnectionPool, _EarlyAsyncPool())
    with pytest.raises(RuntimeError, match="async-iter-close-boom"):
        await tr_ba.handle_async_request(
            httpx.Request(
                "POST", "http://example.test/", content=_BoomCloseAsyncStream()
            )
        )
    assert async_resp_closed is True

    # 2b. Multiple abandoned iterators ALL failing on close still close every iter
    sync_err_closed: list[int] = []

    class _DoubleBoomSyncStream(httpx.SyncByteStream):
        def __init__(self) -> None:
            self._n = 0

        def __iter__(self) -> typing.Iterator[bytes]:
            idx = self._n
            self._n += 1

            def _gen() -> typing.Generator[bytes, None, None]:
                try:
                    yield b"a"
                    yield b"b"  # pragma: no cover
                finally:
                    sync_err_closed.append(idx)
                    raise RuntimeError(f"sync-boom-{idx}")

            return _gen()

    tr_dbs = httpx.HTTPTransport(trust_env=False)
    tr_dbs._pool = typing.cast(httpcore.ConnectionPool, _DoubleIterSyncPool())
    with pytest.raises(RuntimeError, match="sync-boom-0"):
        tr_dbs.handle_request(
            httpx.Request(
                "POST", "http://example.test/", content=_DoubleBoomSyncStream()
            )
        )
    assert sync_err_closed == [0, 1]

    async_err_closed: list[int] = []

    class _DoubleBoomAsyncStream(httpx.AsyncByteStream):
        def __init__(self) -> None:
            self._n = 0

        def __aiter__(self) -> typing.AsyncIterator[bytes]:
            idx = self._n
            self._n += 1

            async def _agen() -> typing.AsyncGenerator[bytes, None]:
                try:
                    yield b"a"
                    yield b"b"  # pragma: no cover
                finally:
                    async_err_closed.append(idx)
                    raise RuntimeError(f"async-boom-{idx}")

            return _agen()

    tr_dba = httpx.AsyncHTTPTransport(trust_env=False)
    tr_dba._pool = typing.cast(httpcore.AsyncConnectionPool, _DoubleIterAsyncPool())
    with pytest.raises(RuntimeError, match="async-boom-0"):
        await tr_dba.handle_async_request(
            httpx.Request(
                "POST", "http://example.test/", content=_DoubleBoomAsyncStream()
            )
        )
    assert async_err_closed == [0, 1]

    # 3. Exact ByteStream fast path does NOT wrap req.stream (zero allocation)
    seen_sync_stream: list[object] = []

    class _CaptureSyncPool:
        def handle_request(self, req: httpcore.Request) -> httpcore.Response:
            seen_sync_stream.append(req.stream)
            return httpcore.Response(200, content=b"ok")

    tr_fast_s = httpx.HTTPTransport(trust_env=False)
    tr_fast_s._pool = typing.cast(httpcore.ConnectionPool, _CaptureSyncPool())
    req_fast_s = httpx.Request("POST", "http://example.test/", content=b"plain")
    tr_fast_s.handle_request(req_fast_s).close()
    assert seen_sync_stream == [req_fast_s.stream]

    seen_async_stream: list[object] = []

    class _CaptureAsyncPool:
        async def handle_async_request(
            self, req: httpcore.Request
        ) -> httpcore.Response:
            seen_async_stream.append(req.stream)
            return httpcore.Response(200, content=b"ok")

    tr_fast_a = httpx.AsyncHTTPTransport(trust_env=False)
    tr_fast_a._pool = typing.cast(httpcore.AsyncConnectionPool, _CaptureAsyncPool())
    req_fast_a = httpx.Request("POST", "http://example.test/", content=b"plain")
    await (await tr_fast_a.handle_async_request(req_fast_a)).aclose()
    assert seen_async_stream == [req_fast_a.stream]
