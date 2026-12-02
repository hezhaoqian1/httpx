from __future__ import annotations

import contextlib
import inspect
import io
import pickle
import typing

import anyio
import httpcore
import pytest

import httpx
from httpx._content import AsyncIteratorByteStream, IteratorByteStream
from httpx._models import _aclose_stream_iter
from httpx._transports.default import AsyncResponseStream, ResponseStream

if typing.TYPE_CHECKING:  # pragma: no cover
    from _typeshed.wsgi import StartResponse, WSGIEnvironment

_ASGIMessage = typing.MutableMapping[str, typing.Any]
_ASGIReceive = typing.Callable[[], typing.Awaitable[_ASGIMessage]]
_ASGISend = typing.Callable[[_ASGIMessage], typing.Awaitable[None]]

_CORRUPT_GZIP_CHUNKS: tuple[bytes, ...] = (
    b"\x1f\x8b\x08\x00not-valid-gzip",
    b"never-reached-chunk",
)


# ---------------------------------------------------------------------------
# Helpers: Sync & Async tracked streams, iterables, and self-iterable streams
# ---------------------------------------------------------------------------


def _consume_sync(
    iterable: typing.Iterable[typing.Any],
    *,
    stop_after: int | None = None,
) -> list[typing.Any]:
    out: list[typing.Any] = []
    for item in iterable:
        out.append(item)
        if stop_after is not None and len(out) >= stop_after:
            break
    return out


async def _consume_async(
    iterable: typing.AsyncIterable[typing.Any],
    *,
    stop_after: int | None = None,
) -> list[typing.Any]:
    out: list[typing.Any] = []
    async for item in iterable:
        out.append(item)
        if stop_after is not None and len(out) >= stop_after:
            break
    return out


def _as_async_gen(
    it: typing.AsyncIterator[bytes],
) -> typing.AsyncGenerator[bytes, None]:
    assert isinstance(it, typing.AsyncGenerator)
    return it


class _GenTrackedSyncStream(httpx.SyncByteStream):
    def __init__(self, chunks: tuple[bytes, ...]) -> None:
        self._chunks = chunks
        self.gen_closed: list[bool] = []
        self.close_count = 0
        self.iter_count = 0

    def __iter__(self) -> typing.Iterator[bytes]:
        self.iter_count += 1
        try:
            for chunk in self._chunks:
                yield chunk
        finally:
            self.gen_closed.append(True)

    def close(self) -> None:
        self.close_count += 1


class _GenTrackedAsyncStream(httpx.AsyncByteStream):
    def __init__(
        self,
        chunks: tuple[bytes, ...],
        *,
        checkpoint_on_gen_close: bool = False,
        checkpoint_on_aclose: bool = False,
    ) -> None:
        self._chunks = chunks
        self._checkpoint_on_gen_close = checkpoint_on_gen_close
        self._checkpoint_on_aclose = checkpoint_on_aclose
        self.gen_closed: list[bool] = []
        self.close_count = 0
        self.iter_count = 0

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        self.iter_count += 1
        try:
            for chunk in self._chunks:
                yield chunk
        finally:
            if self._checkpoint_on_gen_close:
                await anyio.lowlevel.checkpoint()
            self.gen_closed.append(True)

    async def aclose(self) -> None:
        if self._checkpoint_on_aclose:
            await anyio.lowlevel.checkpoint()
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


class _TrackedSyncIterable:
    def __init__(self, chunks: tuple[bytes, ...]) -> None:
        self._chunks = chunks
        self.gen_closed: list[bool] = []
        self.iter_count = 0
        self.iterable_closed = False

    def __iter__(self) -> typing.Iterator[bytes]:
        self.iter_count += 1
        try:
            for chunk in self._chunks:
                yield chunk
        finally:
            self.gen_closed.append(True)

    def close(self) -> None:
        self.iterable_closed = True  # pragma: no cover


class _TrackedAsyncIterable:
    def __init__(
        self,
        chunks: tuple[bytes, ...],
        *,
        checkpoint_on_gen_close: bool = False,
    ) -> None:
        self._chunks = chunks
        self._checkpoint_on_gen_close = checkpoint_on_gen_close
        self.gen_closed: list[bool] = []
        self.iter_count = 0
        self.iterable_closed = False

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        self.iter_count += 1
        try:
            for chunk in self._chunks:
                yield chunk
        finally:
            if self._checkpoint_on_gen_close:
                await anyio.lowlevel.checkpoint()
            self.gen_closed.append(True)

    async def aclose(self) -> None:
        self.iterable_closed = True  # pragma: no cover


class _TrackedHttpcoreSyncStream:
    def __init__(self, chunks: tuple[bytes, ...]) -> None:
        self._chunks = chunks
        self.gen_closed: list[bool] = []
        self.close_count = 0

    def __iter__(self) -> typing.Iterator[bytes]:
        try:
            for chunk in self._chunks:
                yield chunk
        finally:
            self.gen_closed.append(True)

    def close(self) -> None:
        self.close_count += 1


class _TrackedHttpcoreAsyncStream:
    def __init__(
        self,
        chunks: tuple[bytes, ...],
        *,
        stall_after_first: bool = False,
        first_yielded: anyio.Event | None = None,
        checkpoint_on_gen_close: bool = False,
        checkpoint_on_aclose: bool = False,
        fail_on_gen_close: bool = False,
    ) -> None:
        self._chunks = chunks
        self._stall_after_first = stall_after_first
        self._first_yielded = first_yielded
        self._checkpoint_on_gen_close = checkpoint_on_gen_close
        self._checkpoint_on_aclose = checkpoint_on_aclose
        self._fail_on_gen_close = fail_on_gen_close
        self.gen_closed: list[bool] = []
        self.close_count = 0

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        try:
            for chunk in self._chunks:
                yield chunk
                if self._first_yielded is not None:
                    self._first_yielded.set()
                if self._stall_after_first:
                    await anyio.sleep(10.0)
        finally:
            if self._checkpoint_on_gen_close:
                await anyio.lowlevel.checkpoint()
            self.gen_closed.append(True)
            if self._fail_on_gen_close:
                raise httpcore.ReadError("httpcore-gen-close-boom")

    async def aclose(self) -> None:
        if self._checkpoint_on_aclose:
            await anyio.lowlevel.checkpoint()
        self.close_count += 1


class _SelfIterableHttpcoreAsyncStream:
    def __init__(self, chunks: tuple[bytes, ...]) -> None:
        self._chunks = chunks
        self._idx = 0
        self.close_count = 0

    def __aiter__(self) -> _SelfIterableHttpcoreAsyncStream:
        return self

    async def __anext__(self) -> bytes:
        if self._idx >= len(self._chunks):
            raise StopAsyncIteration
        chunk = self._chunks[self._idx]
        self._idx += 1
        return chunk

    async def aclose(self) -> None:
        self.close_count += 1


class _CustomClosableAsyncIter:
    def __init__(self, chunks: tuple[bytes, ...]) -> None:
        self._chunks = chunks
        self._idx = 0
        self.close_count = 0

    def __aiter__(self) -> _CustomClosableAsyncIter:
        return self

    async def __anext__(self) -> bytes:
        if self._idx >= len(self._chunks):
            raise StopAsyncIteration
        chunk = self._chunks[self._idx]
        self._idx += 1
        return chunk

    async def aclose(self) -> None:
        self.close_count += 1


class _CustomNoAcloseAsyncIter:
    def __init__(self, chunks: tuple[bytes, ...]) -> None:
        self._chunks = chunks
        self._idx = 0

    def __aiter__(self) -> _CustomNoAcloseAsyncIter:
        return self

    async def __anext__(self) -> bytes:
        if self._idx >= len(self._chunks):
            raise StopAsyncIteration
        chunk = self._chunks[self._idx]
        self._idx += 1
        return chunk


class _CustomIterFactoryAsyncIterable:
    def __init__(
        self,
        factory: typing.Callable[[], typing.AsyncIterator[bytes]],
    ) -> None:
        self._factory = factory

    def __aiter__(self) -> typing.AsyncIterator[bytes]:
        return self._factory()


class _AsyncReadFileLike:
    def __init__(self, chunks: tuple[bytes, ...]) -> None:
        self._chunks = list(chunks)
        self.closed = False

    def __aiter__(self) -> typing.AsyncIterator[bytes]:
        raise AssertionError("aread path expected")  # pragma: no cover

    async def aread(self, size: int = -1) -> bytes:
        if not self._chunks:
            return b""
        return self._chunks.pop(0)

    async def aclose(self) -> None:
        self.closed = True  # pragma: no cover


# ---------------------------------------------------------------------------
# Finding #2 (P1): Unclosed async generators & Sync/Async cleanup parity
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr21b_finding2_decoding_error_closes_inner_generators_parity() -> None:
    # 1. Direct Response.read()/iter_bytes() vs aread()/aiter_bytes() on ByteStream
    for mode in ("read", "iter_bytes", "iter_bytes_chunked"):
        s_stream = _GenTrackedSyncStream(_CORRUPT_GZIP_CHUNKS)
        s_resp = httpx.Response(
            200, headers={"Content-Encoding": "gzip"}, stream=s_stream
        )
        with pytest.raises(httpx.DecodingError) as s_exc:
            if mode == "read":
                s_resp.read()
            elif mode == "iter_bytes":
                list(s_resp.iter_bytes())
            else:
                list(s_resp.iter_bytes(chunk_size=4))
        assert s_exc.value is not None
        assert s_resp.is_closed is True
        assert s_stream.gen_closed == [True]
        assert s_stream.close_count == 1

        a_stream = _GenTrackedAsyncStream(_CORRUPT_GZIP_CHUNKS)
        a_resp = httpx.Response(
            200, headers={"Content-Encoding": "gzip"}, stream=a_stream
        )
        with pytest.raises(httpx.DecodingError) as a_exc:
            if mode == "read":
                await a_resp.aread()
            elif mode == "iter_bytes":
                _ = [c async for c in a_resp.aiter_bytes()]
            else:
                _ = [c async for c in a_resp.aiter_bytes(chunk_size=4)]
        assert a_exc.value is not None
        assert a_resp.is_closed is True
        assert a_stream.gen_closed == [True]
        assert a_stream.close_count == 1

    # 2. Through Client / AsyncClient (BoundSyncStream / BoundAsyncStream) +
    #    ResponseStream / AsyncResponseStream wrapping httpcore stream
    hc_sync_ok = _TrackedHttpcoreSyncStream((b"ok",))
    assert list(ResponseStream(hc_sync_ok)) == [b"ok"]
    assert hc_sync_ok.gen_closed == [True]

    hc_async_ok = _TrackedHttpcoreAsyncStream((b"ok",))
    assert [c async for c in AsyncResponseStream(hc_async_ok)] == [b"ok"]
    assert hc_async_ok.gen_closed == [True]

    hc_sync = _TrackedHttpcoreSyncStream(_CORRUPT_GZIP_CHUNKS)
    hc_async = _TrackedHttpcoreAsyncStream(_CORRUPT_GZIP_CHUNKS)

    class _SyncHCTransport(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"Content-Encoding": "gzip"},
                stream=ResponseStream(hc_sync),
            )

    class _AsyncHCTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"Content-Encoding": "gzip"},
                stream=AsyncResponseStream(hc_async),
            )

    with httpx.Client(transport=_SyncHCTransport(), trust_env=False) as s_client:
        with pytest.raises(httpx.DecodingError) as s_hc_exc:
            s_client.get("https://example.com/corrupt")
        assert s_hc_exc.value is not None
        assert hc_sync.gen_closed == [True]
        assert hc_sync.close_count == 1

    async with httpx.AsyncClient(
        transport=_AsyncHCTransport(), trust_env=False
    ) as a_client:
        with pytest.raises(httpx.DecodingError) as a_hc_exc:
            await a_client.get("https://example.com/corrupt")
        assert a_hc_exc.value is not None
        assert hc_async.gen_closed == [True]
        assert hc_async.close_count == 1

    # 3. IteratorByteStream / AsyncIteratorByteStream wrapping non-generator Iterable
    s_iter_ok = _TrackedSyncIterable((b"ok",))
    assert list(IteratorByteStream(s_iter_ok)) == [b"ok"]
    assert s_iter_ok.gen_closed == [True]

    s_iter = _TrackedSyncIterable(_CORRUPT_GZIP_CHUNKS)
    s_iter_resp = httpx.Response(
        200, headers={"Content-Encoding": "gzip"}, content=s_iter
    )
    with pytest.raises(httpx.DecodingError) as s_it_exc:
        s_iter_resp.read()
    assert s_it_exc.value is not None
    assert s_iter.gen_closed == [True]
    assert s_iter.iterable_closed is False

    a_iter = _TrackedAsyncIterable(_CORRUPT_GZIP_CHUNKS)
    a_iter_resp = httpx.Response(
        200, headers={"Content-Encoding": "gzip"}, content=a_iter
    )
    with pytest.raises(httpx.DecodingError) as a_it_exc:
        await a_iter_resp.aread()
    assert a_it_exc.value is not None
    assert a_iter.gen_closed == [True]
    assert a_iter.iterable_closed is False

    # 4. Direct generator / async generator content on normal read AND DecodingError
    s_gen_closed: list[bool] = []
    a_gen_closed: list[bool] = []

    def _sgen(chunks: tuple[bytes, ...]) -> typing.Iterator[bytes]:
        try:
            for c in chunks:
                yield c
        finally:
            s_gen_closed.append(True)

    async def _agen(chunks: tuple[bytes, ...]) -> typing.AsyncIterator[bytes]:
        try:
            for c in chunks:
                yield c
        finally:
            a_gen_closed.append(True)

    assert httpx.Response(200, content=_sgen((b"ok",))).read() == b"ok"
    assert await httpx.Response(200, content=_agen((b"ok",))).aread() == b"ok"
    s_gen_closed.clear()
    a_gen_closed.clear()

    s_gen_resp = httpx.Response(
        200, headers={"Content-Encoding": "gzip"}, content=_sgen(_CORRUPT_GZIP_CHUNKS)
    )
    with pytest.raises(httpx.DecodingError):
        s_gen_resp.read()
    assert s_gen_closed == [True]

    a_gen_resp = httpx.Response(
        200, headers={"Content-Encoding": "gzip"}, content=_agen(_CORRUPT_GZIP_CHUNKS)
    )
    with pytest.raises(httpx.DecodingError):
        await a_gen_resp.aread()
    assert a_gen_closed == [True]

    # 5. Response pickle round-trip excludes runtime _active_stream_aiter cleanly
    picklable = httpx.Response(200, content=b"pickled")
    restored = pickle.loads(pickle.dumps(picklable))
    assert restored.content == b"pickled"
    assert restored._active_stream_aiter is None


@pytest.mark.anyio
async def test_pr21b_finding2_early_break_aclosing_and_bare_break_aclose_parity() -> (
    None
):
    chunks = (b"", b"line-1\n", b"line-2\n", b"line-3\n")

    # 1. Early break with contextlib.closing / contextlib.aclosing across all iterators
    for method, kwargs in (
        ("bytes", {}),
        ("bytes", {"chunk_size": 4}),
        ("raw", {}),
        ("raw", {"chunk_size": 4}),
        ("text", {}),
        ("lines", {}),
    ):
        s_stream = _GenTrackedSyncStream(chunks)
        s_resp = httpx.Response(200, stream=s_stream)
        s_gen = getattr(s_resp, f"iter_{method}")(**kwargs)
        with contextlib.closing(s_gen) as it:
            first_s = next(it)
            assert first_s
        assert s_resp.is_closed is True
        assert s_stream.gen_closed == [True]
        assert s_stream.close_count == 1

        a_stream = _GenTrackedAsyncStream(chunks)
        a_resp = httpx.Response(200, stream=a_stream)
        a_gen = getattr(a_resp, f"aiter_{method}")(**kwargs)
        async with contextlib.aclosing(a_gen) as ait:
            first_a = await anext(ait)
            assert first_a
        assert a_resp.is_closed is True
        assert a_stream.gen_closed == [True]
        assert a_stream.close_count == 1

    # Also verify full exhaustion of _consume_sync/_consume_async + empty-chunk skip
    full_sync = _GenTrackedSyncStream(chunks)
    assert _consume_sync(httpx.Response(200, stream=full_sync).iter_bytes()) == [
        b"line-1\n",
        b"line-2\n",
        b"line-3\n",
    ]
    full_async = _GenTrackedAsyncStream(chunks)
    assert await _consume_async(
        httpx.Response(200, stream=full_async).aiter_bytes()
    ) == [b"line-1\n", b"line-2\n", b"line-3\n"]

    # 2. Bare break WITHOUT contextlib.aclosing(), closed by client.stream() / aclose()
    #    followed by closing the abandoned outer generator (must not double-close!)
    for method, kwargs in (
        ("aiter_bytes", {}),
        ("aiter_raw", {}),
        ("aiter_raw", {"chunk_size": 4}),
        ("aiter_lines", {}),
    ):
        a_stream = _GenTrackedAsyncStream(chunks)

        class _SingleAsyncTransport(httpx.AsyncBaseTransport):
            def __init__(self, s: httpx.AsyncByteStream) -> None:
                self._s = s

            async def handle_async_request(
                self, request: httpx.Request
            ) -> httpx.Response:
                return httpx.Response(200, stream=self._s)

        async with httpx.AsyncClient(
            transport=_SingleAsyncTransport(a_stream), trust_env=False
        ) as client:
            async with client.stream("GET", "https://example.com/bare-break") as resp:
                outer_ait = getattr(resp, method)(**kwargs)
                assert inspect.isasyncgen(outer_ait)
                taken = await _consume_async(outer_ait, stop_after=1)
                assert len(taken) == 1
            # Immediately closed on exiting client.stream(), even while outer_ait lives!
            assert a_stream.gen_closed == [True]
            assert a_stream.close_count == 1
            # Later finalizing outer_ait MUST NOT double-close stream or inner gen
            await outer_ait.aclose()
            assert a_stream.gen_closed == [True]
            assert a_stream.close_count == 1

    # 3. Direct AsyncResponseStream: aclosing, bare break + aclose, no-aclose stream,
    #    and httpcore error raised inside inner generator finally mapped to httpx
    hc_aclosing = _TrackedHttpcoreAsyncStream(chunks[1:])
    ars_1 = AsyncResponseStream(hc_aclosing)
    async with contextlib.aclosing(_as_async_gen(aiter(ars_1))) as ait1:
        assert await anext(ait1) == b"line-1\n"
    assert hc_aclosing.gen_closed == [True]
    assert hc_aclosing.close_count == 0
    await ars_1.aclose()
    assert hc_aclosing.close_count == 1

    hc_bare = _TrackedHttpcoreAsyncStream(chunks[1:])
    ars_2 = AsyncResponseStream(hc_bare)
    assert await _consume_async(ars_2, stop_after=1) == [b"line-1\n"]
    await ars_2.aclose()
    assert hc_bare.gen_closed == [True]
    assert hc_bare.close_count == 1

    # httpcore stream without .aclose() attribute
    no_aclose_hc = _TrackedAsyncIterable(chunks[1:])

    class _NoAcloseAsyncIterable:
        async def __aiter__(self) -> typing.AsyncIterator[bytes]:
            async for c in no_aclose_hc:
                yield c

    ars_no_aclose = AsyncResponseStream(_NoAcloseAsyncIterable())
    assert [c async for c in ars_no_aclose] == list(chunks[1:])
    await ars_no_aclose.aclose()
    assert no_aclose_hc.gen_closed == [True]

    # httpcore.ReadError inside inner generator close still calls httpcore.aclose()
    hc_fail_gen_close = _TrackedHttpcoreAsyncStream(chunks[1:], fail_on_gen_close=True)
    ars_fail = AsyncResponseStream(hc_fail_gen_close)
    assert await _consume_async(ars_fail, stop_after=1) == [b"line-1\n"]
    with pytest.raises(httpx.ReadError, match="httpcore-gen-close-boom"):
        await ars_fail.aclose()
    assert hc_fail_gen_close.gen_closed == [True]
    assert hc_fail_gen_close.close_count == 1

    # 4. Direct IteratorByteStream / AsyncIteratorByteStream edge cases:
    #    (a) bare break + close()/aclose() on non-generator Iterable / AsyncIterable
    s_iterable = _TrackedSyncIterable(chunks[1:])
    ibs = IteratorByteStream(s_iterable)
    s_it = iter(ibs)
    assert next(s_it) == b"line-1\n"
    ibs.close()
    assert s_iterable.gen_closed == [True]
    assert s_iterable.iterable_closed is False

    # Sync non-closable iterable (list) and self-iterable iterator (iter(list))
    assert list(IteratorByteStream([b"a", b"b"])) == [b"a", b"b"]
    assert list(IteratorByteStream(iter([b"a", b"b"]))) == [b"a", b"b"]

    a_iterable = _TrackedAsyncIterable(chunks[1:])
    aibs = AsyncIteratorByteStream(a_iterable)
    a_it = aiter(aibs)
    assert await anext(a_it) == b"line-1\n"
    await aibs.aclose()
    assert a_iterable.gen_closed == [True]
    assert a_iterable.iterable_closed is False

    #    (b) custom AsyncIterable returning non-generator AsyncIterator WITH & WITHOUT
    #        .aclose() (both early exit and full exhaustion!)
    closable_iters: list[_CustomClosableAsyncIter] = []

    def _make_closable() -> typing.AsyncIterator[bytes]:
        it = _CustomClosableAsyncIter(chunks[1:])
        closable_iters.append(it)
        return it

    aibs_closable = AsyncIteratorByteStream(
        _CustomIterFactoryAsyncIterable(_make_closable)
    )
    async with contextlib.aclosing(_as_async_gen(aiter(aibs_closable))) as ait_c:
        assert await anext(ait_c) == b"line-1\n"
    assert len(closable_iters) == 1
    assert closable_iters[0].close_count == 1
    assert [c async for c in aibs_closable] == list(chunks[1:])
    assert len(closable_iters) == 2
    assert closable_iters[1].close_count == 1

    aibs_no_aclose = AsyncIteratorByteStream(
        _CustomIterFactoryAsyncIterable(lambda: _CustomNoAcloseAsyncIter(chunks[1:]))
    )
    async with contextlib.aclosing(_as_async_gen(aiter(aibs_no_aclose))) as ait_nc:
        assert await anext(ait_nc) == b"line-1\n"
    assert [c async for c in aibs_no_aclose] == list(chunks[1:])

    #    (c) file-like read()/aread() on IteratorByteStream / AsyncIteratorByteStream
    bio = io.BytesIO(b"hello-file")
    ibs_file = IteratorByteStream(bio)
    assert list(ibs_file) == [b"hello-file"]
    ibs_file.close()
    assert bio.closed is False

    afile = _AsyncReadFileLike((b"hello-", b"afile"))
    aibs_file = AsyncIteratorByteStream(afile)
    assert [c async for c in aibs_file] == [b"hello-", b"afile"]
    await aibs_file.aclose()
    assert afile.closed is False

    #    (d) Sync/Async mid-upload transport error closes non-generator Iterable's
    #        inner generator deterministically even while exc_info holds frame alive
    s_upload_iter = _TrackedSyncIterable((b"p1", b"p2"))

    class _SyncUploadFailTransport(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            assert isinstance(request.stream, httpx.SyncByteStream)
            it = iter(request.stream)
            assert next(it) == b"p1"
            raise httpx.WriteError("sync-upload-fail")

    with httpx.Client(
        transport=_SyncUploadFailTransport(), trust_env=False
    ) as s_client:
        with pytest.raises(httpx.WriteError, match="sync-upload-fail") as s_up_exc:
            s_client.post("https://example.com/up", content=s_upload_iter)
        assert s_up_exc.value is not None
        assert s_upload_iter.gen_closed == [True]
        assert s_upload_iter.iterable_closed is False

    a_upload_iter = _TrackedAsyncIterable((b"p1", b"p2"))

    class _AsyncUploadFailTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            assert isinstance(request.stream, httpx.AsyncByteStream)
            ait = aiter(request.stream)
            assert await anext(ait) == b"p1"
            raise httpx.WriteError("async-upload-fail")

    async with httpx.AsyncClient(
        transport=_AsyncUploadFailTransport(), trust_env=False
    ) as a_client:
        with pytest.raises(httpx.WriteError, match="async-upload-fail") as a_up_exc:
            await a_client.post("https://example.com/up", content=a_upload_iter)
        assert a_up_exc.value is not None
        assert a_upload_iter.gen_closed == [True]
        assert a_upload_iter.iterable_closed is False


@pytest.mark.anyio
async def test_pr21b_finding2_self_iterable_async_stream_no_double_aclose() -> None:
    # 1. Direct Response: aread(), DecodingError, and early break + aclosing()
    s1 = _SelfIterableAsyncStream((b"ab", b"cd"))
    r1 = httpx.Response(200, stream=s1)
    assert await r1.aread() == b"abcd"
    assert s1.close_count == 1

    s2 = _SelfIterableAsyncStream(_CORRUPT_GZIP_CHUNKS)
    r2 = httpx.Response(200, headers={"Content-Encoding": "gzip"}, stream=s2)
    with pytest.raises(httpx.DecodingError):
        await r2.aread()
    assert s2.close_count == 1

    s3 = _SelfIterableAsyncStream((b"ab", b"cd"))
    r3 = httpx.Response(200, stream=s3)
    async with contextlib.aclosing(_as_async_gen(r3.aiter_bytes())) as ait3:
        assert await anext(ait3) == b"ab"
    assert s3.close_count == 1

    # 2. Through AsyncClient (BoundAsyncStream wrapping self-iterable AsyncByteStream!)
    streams: list[_SelfIterableAsyncStream] = []

    class _SelfIterTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if request.url.path == "/corrupt":
                s = _SelfIterableAsyncStream(_CORRUPT_GZIP_CHUNKS)
                streams.append(s)
                return httpx.Response(
                    200, headers={"Content-Encoding": "gzip"}, stream=s
                )
            s = _SelfIterableAsyncStream((b"one", b"two"))
            streams.append(s)
            return httpx.Response(200, stream=s)

    async with httpx.AsyncClient(
        transport=_SelfIterTransport(), trust_env=False
    ) as client:
        ok = await client.get("https://example.com/ok")
        assert ok.content == b"onetwo"
        assert streams[-1].close_count == 1

        with pytest.raises(httpx.DecodingError):
            await client.get("https://example.com/corrupt")
        assert streams[-1].close_count == 1

        async with client.stream("GET", "https://example.com/early") as resp:
            assert await _consume_async(resp.aiter_bytes(), stop_after=1) == [b"one"]
        assert streams[-1].close_count == 1

    # 3. AsyncResponseStream wrapping self-iterable httpcore stream (early & full)
    hc_self = _SelfIterableHttpcoreAsyncStream((b"x", b"y"))
    ars = AsyncResponseStream(hc_self)
    async with contextlib.aclosing(_as_async_gen(aiter(ars))) as ait_hc:
        assert await anext(ait_hc) == b"x"
    assert hc_self.close_count == 0
    await ars.aclose()
    assert hc_self.close_count == 1

    hc_self_full = _SelfIterableHttpcoreAsyncStream((b"x", b"y"))
    ars_full = AsyncResponseStream(hc_self_full)
    assert [c async for c in ars_full] == [b"x", b"y"]
    await ars_full.aclose()
    assert hc_self_full.close_count == 1


@pytest.mark.anyio
async def test_pr21b_finding2_cancellation_closes_inner_async_generators() -> None:
    # 1. Consumer cancelled while Response.aiter_bytes() stream generator is suspended:
    #    both inner generator finally (with checkpoint) and stream.aclose() MUST run!
    first_ready = anyio.Event()
    stream_bytes = _GenTrackedAsyncStream(
        (b"c1", b"c2"),
        checkpoint_on_gen_close=True,
        checkpoint_on_aclose=True,
    )
    resp_bytes = httpx.Response(200, stream=stream_bytes)

    with anyio.CancelScope() as scope_bytes:

        async def _cancel_bytes() -> None:
            await first_ready.wait()
            scope_bytes.cancel()

        async with anyio.create_task_group() as tg:
            tg.start_soon(_cancel_bytes)
            async with contextlib.aclosing(
                _as_async_gen(resp_bytes.aiter_bytes())
            ) as ait:
                assert await anext(ait) == b"c1"
                first_ready.set()
                await anyio.sleep(10.0)

    assert scope_bytes.cancelled_caught is True
    assert resp_bytes.is_closed is True
    assert stream_bytes.gen_closed == [True]
    assert stream_bytes.close_count == 1

    # 2. AsyncClient.stream() cancelled without contextlib.aclosing() while iterating
    #    AsyncResponseStream -> Response.aclose() shields inner httpcore gen close!
    hc_ready = anyio.Event()
    hc_stream = _TrackedHttpcoreAsyncStream(
        (b"h1", b"h2"),
        checkpoint_on_gen_close=True,
        checkpoint_on_aclose=True,
    )

    class _AsyncHCCancelTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, stream=AsyncResponseStream(hc_stream))

    with anyio.CancelScope() as scope_hc:

        async def _cancel_hc() -> None:
            await hc_ready.wait()
            scope_hc.cancel()

        async with httpx.AsyncClient(
            transport=_AsyncHCCancelTransport(), trust_env=False
        ) as client:
            async with anyio.create_task_group() as tg:
                tg.start_soon(_cancel_hc)
                async with client.stream("GET", "https://example.com/hc") as resp:
                    ait_hc = resp.aiter_bytes()
                    assert await anext(ait_hc) == b"h1"
                    hc_ready.set()
                    await anyio.sleep(10.0)

    assert scope_hc.cancelled_caught is True
    assert hc_stream.gen_closed == [True]
    assert hc_stream.close_count == 1

    # 3. Stream stalling inside Response.aread() cancelled under CancelScope
    aread_ready = anyio.Event()
    aread_hc = _TrackedHttpcoreAsyncStream(
        (b"r1", b"r2"),
        stall_after_first=True,
        first_yielded=aread_ready,
        checkpoint_on_aclose=True,
    )
    resp_aread = httpx.Response(200, stream=AsyncResponseStream(aread_hc))

    with anyio.CancelScope() as scope_aread:

        async def _cancel_aread() -> None:
            await aread_ready.wait()
            scope_aread.cancel()

        async with anyio.create_task_group() as tg:
            tg.start_soon(_cancel_aread)
            await resp_aread.aread()

    assert scope_aread.cancelled_caught is True
    assert resp_aread.is_closed is True
    assert aread_hc.gen_closed == [True]
    assert aread_hc.close_count == 1

    # 4. AsyncIteratorByteStream(custom AsyncIterable) cancelled while suspended
    iter_ready = anyio.Event()
    custom_iter = _TrackedAsyncIterable(
        (b"i1", b"i2"),
        checkpoint_on_gen_close=True,
    )
    resp_iter = httpx.Response(200, content=custom_iter)

    with anyio.CancelScope() as scope_iter:

        async def _cancel_iter() -> None:
            await iter_ready.wait()
            scope_iter.cancel()

        async with anyio.create_task_group() as tg:
            tg.start_soon(_cancel_iter)
            async with contextlib.aclosing(_as_async_gen(resp_iter.aiter_raw())) as ait:
                assert await anext(ait) == b"i1"
                iter_ready.set()
                await anyio.sleep(10.0)

    assert scope_iter.cancelled_caught is True
    assert resp_iter.is_closed is True
    assert custom_iter.gen_closed == [True]
    assert custom_iter.iterable_closed is False


# ---------------------------------------------------------------------------
# Finding #5 (P2): Pre-send request.stream cleanup (TooManyRedirects & hooks)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr21b_finding5_too_many_redirects_closes_request_stream_parity() -> None:
    # 1. Streaming transport: 307 chain > max_redirects=1 closes replayable stream
    class _Sync307Transport(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            assert isinstance(request.stream, httpx.SyncByteStream)
            _ = b"".join(request.stream)
            return httpx.Response(307, headers={"Location": "/next"})

    class _Async307Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            assert isinstance(request.stream, httpx.AsyncByteStream)
            _ = b"".join([c async for c in request.stream])
            return httpx.Response(307, headers={"Location": "/next"})

    sync_stream = _GenTrackedSyncStream((b"pay", b"load"))
    sync_req = httpx.Request("POST", "https://example.com/start", stream=sync_stream)
    with httpx.Client(
        transport=_Sync307Transport(),
        follow_redirects=True,
        max_redirects=1,
        trust_env=False,
    ) as s_client:
        with pytest.raises(httpx.TooManyRedirects):
            s_client.send(sync_req)
    assert sync_stream.iter_count == 2
    assert sync_stream.gen_closed == [True, True]
    assert sync_stream.close_count == 1

    async_stream = _GenTrackedAsyncStream((b"pay", b"load"))
    async_req = httpx.Request("POST", "https://example.com/start", stream=async_stream)
    async with httpx.AsyncClient(
        transport=_Async307Transport(),
        follow_redirects=True,
        max_redirects=1,
        trust_env=False,
    ) as a_client:
        with pytest.raises(httpx.TooManyRedirects):
            await a_client.send(async_req)
    assert async_stream.iter_count == 2
    assert async_stream.gen_closed == [True, True]
    assert async_stream.close_count == 1

    # 2. ASGITransport 307 chain > max_redirects=1 closes replayable AsyncByteStream
    async def _asgi_307_app(
        scope: _ASGIMessage, receive: _ASGIReceive, send: _ASGISend
    ) -> None:
        while True:
            msg = await receive()
            if not msg.get("more_body", False):
                break
        await send(
            {
                "type": "http.response.start",
                "status": 307,
                "headers": [(b"location", b"/loop")],
            }
        )
        await send({"type": "http.response.body", "body": b""})

    asgi_stream = _GenTrackedAsyncStream((b"a", b"b"))
    asgi_req = httpx.Request("POST", "http://asgi.test/loop", stream=asgi_stream)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_asgi_307_app),
        follow_redirects=True,
        max_redirects=1,
        trust_env=False,
    ) as asgi_client:
        with pytest.raises(httpx.TooManyRedirects):
            await asgi_client.send(asgi_req)
    assert asgi_stream.iter_count == 2
    assert asgi_stream.gen_closed == [True, True]
    assert asgi_stream.close_count == 1

    # 3. max_redirects=-1 (pre-send before hop 1) on Mock, WSGI & ASGI transports
    def _mock_ok(request: httpx.Request) -> httpx.Response:
        raise AssertionError("transport must not be called")  # pragma: no cover

    def _wsgi_never(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        raise AssertionError("wsgi must not be called")  # pragma: no cover

    for sync_transport in (
        httpx.MockTransport(_mock_ok),
        httpx.WSGITransport(app=_wsgi_never),
    ):
        s_neg = _GenTrackedSyncStream((b"pre",))
        s_neg_req = httpx.Request("POST", "http://test.local/neg", stream=s_neg)
        with httpx.Client(
            transport=sync_transport,
            max_redirects=-1,
            trust_env=False,
        ) as sc:
            with pytest.raises(httpx.TooManyRedirects):
                sc.send(s_neg_req)
        assert s_neg.close_count == 1

    for async_transport in (
        httpx.MockTransport(_mock_ok),
        httpx.ASGITransport(app=_asgi_307_app),
    ):
        a_neg = _GenTrackedAsyncStream((b"pre",))
        a_neg_req = httpx.Request("POST", "http://test.local/neg", stream=a_neg)
        async with httpx.AsyncClient(
            transport=async_transport,
            max_redirects=-1,
            trust_env=False,
        ) as ac:
            with pytest.raises(httpx.TooManyRedirects):
                await ac.send(a_neg_req)
        assert a_neg.close_count == 1

    # 4. MockTransport & WSGITransport 307 > max_redirects=1 -> close_count == 1
    #    (no double-close after hop 1 request.read()/aread() converted to ByteStream)
    def _mock_307(request: httpx.Request) -> httpx.Response:
        return httpx.Response(307, headers={"Location": "/again"})

    def _wsgi_307(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        start_response("307 Temporary Redirect", [("Location", "/again")])
        return [b""]

    for sync_t in (
        httpx.MockTransport(_mock_307),
        httpx.WSGITransport(app=_wsgi_307),
    ):
        s_once = _GenTrackedSyncStream((b"once",))
        with httpx.Client(
            transport=sync_t,
            follow_redirects=True,
            max_redirects=1,
            trust_env=False,
        ) as sc:
            with pytest.raises(httpx.TooManyRedirects):
                sc.send(httpx.Request("POST", "http://test.local/a", stream=s_once))
        assert s_once.close_count == 1

    a_once = _GenTrackedAsyncStream((b"once",))
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_mock_307),
        follow_redirects=True,
        max_redirects=1,
        trust_env=False,
    ) as ac:
        with pytest.raises(httpx.TooManyRedirects):
            await ac.send(httpx.Request("POST", "http://test.local/a", stream=a_once))
    assert a_once.close_count == 1


@pytest.mark.anyio
async def test_pr21b_finding5_request_hook_error_and_generator_contracts_parity() -> (
    None
):
    # 1. Request hook raising on hop 1 closes replayable Sync/Async ByteStream
    def _sync_boom_hook(request: httpx.Request) -> None:
        raise RuntimeError("sync-request-hook-boom")

    async def _async_boom_hook(request: httpx.Request) -> None:
        raise RuntimeError("async-request-hook-boom")

    def _never_transport(request: httpx.Request) -> httpx.Response:
        raise AssertionError("transport must not be called")  # pragma: no cover

    s_hook_stream = _GenTrackedSyncStream((b"body",))
    with httpx.Client(
        transport=httpx.MockTransport(_never_transport),
        event_hooks={"request": [_sync_boom_hook]},
        trust_env=False,
    ) as sc:
        with pytest.raises(RuntimeError, match="sync-request-hook-boom"):
            sc.send(
                httpx.Request("POST", "https://example.com/h", stream=s_hook_stream)
            )
    assert s_hook_stream.close_count == 1

    a_hook_stream = _GenTrackedAsyncStream((b"body",))
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_never_transport),
        event_hooks={"request": [_async_boom_hook]},
        trust_env=False,
    ) as ac:
        with pytest.raises(RuntimeError, match="async-request-hook-boom"):
            await ac.send(
                httpx.Request("POST", "https://example.com/h", stream=a_hook_stream)
            )
    assert a_hook_stream.close_count == 1

    # 2. Request hook raising on hop 2 (after 307 redirect) closes replayable stream
    sync_hook_calls = 0

    def _sync_hop2_boom(request: httpx.Request) -> None:
        nonlocal sync_hook_calls
        sync_hook_calls += 1
        if sync_hook_calls == 2:
            raise RuntimeError("sync-hop2-hook-boom")

    async_hook_calls = 0

    async def _async_hop2_boom(request: httpx.Request) -> None:
        nonlocal async_hook_calls
        async_hook_calls += 1
        if async_hook_calls == 2:
            raise RuntimeError("async-hop2-hook-boom")

    class _SyncHop1307(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            assert isinstance(request.stream, httpx.SyncByteStream)
            _ = b"".join(request.stream)
            return httpx.Response(307, headers={"Location": "/hop2"})

    class _AsyncHop1307(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            assert isinstance(request.stream, httpx.AsyncByteStream)
            _ = b"".join([c async for c in request.stream])
            return httpx.Response(307, headers={"Location": "/hop2"})

    s_hop2 = _GenTrackedSyncStream((b"hop",))
    with httpx.Client(
        transport=_SyncHop1307(),
        follow_redirects=True,
        event_hooks={"request": [_sync_hop2_boom]},
        trust_env=False,
    ) as sc:
        with pytest.raises(RuntimeError, match="sync-hop2-hook-boom"):
            sc.send(httpx.Request("POST", "https://example.com/hop1", stream=s_hop2))
    assert s_hop2.iter_count == 1
    assert s_hop2.close_count == 1

    a_hop2 = _GenTrackedAsyncStream((b"hop",))
    async with httpx.AsyncClient(
        transport=_AsyncHop1307(),
        follow_redirects=True,
        event_hooks={"request": [_async_hop2_boom]},
        trust_env=False,
    ) as ac:
        with pytest.raises(RuntimeError, match="async-hop2-hook-boom"):
            await ac.send(
                httpx.Request("POST", "https://example.com/hop1", stream=a_hop2)
            )
    assert a_hop2.iter_count == 1
    assert a_hop2.close_count == 1

    # 3. Cancelled async request hook shields request.stream.aclose() on asyncio & trio
    hook_entered = anyio.Event()

    async def _hanging_request_hook(request: httpx.Request) -> None:
        hook_entered.set()
        await anyio.sleep(10.0)

    a_cancel_stream = _GenTrackedAsyncStream((b"c",), checkpoint_on_aclose=True)
    with anyio.CancelScope() as hook_scope:

        async def _cancel_hook() -> None:
            await hook_entered.wait()
            hook_scope.cancel()

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_never_transport),
            event_hooks={"request": [_hanging_request_hook]},
            trust_env=False,
        ) as ac:
            async with anyio.create_task_group() as tg:
                tg.start_soon(_cancel_hook)
                await ac.send(
                    httpx.Request(
                        "POST", "https://example.com/cancel", stream=a_cancel_stream
                    )
                )
    assert hook_scope.cancelled_caught is True
    assert a_cancel_stream.close_count == 1

    # 4. PR-12 contract preserved: unstarted generator & caller BytesIO stay open on
    #    pre-send request hook failure / max_redirects=-1 (retryable!)
    s_unstarted_closed: list[bool] = []

    def _s_unstarted() -> typing.Generator[bytes, None, None]:
        try:
            yield b"retry-me"
        finally:
            s_unstarted_closed.append(True)

    s_gen = _s_unstarted()
    bio = io.BytesIO(b"keep-open")
    with httpx.Client(
        transport=httpx.MockTransport(_never_transport),
        event_hooks={"request": [_sync_boom_hook]},
        trust_env=False,
    ) as sc:
        with pytest.raises(RuntimeError, match="sync-request-hook-boom"):
            sc.post("https://example.com/unstarted", content=s_gen)
        with pytest.raises(RuntimeError, match="sync-request-hook-boom"):
            sc.post("https://example.com/bio", content=bio)
    assert inspect.getgeneratorstate(s_gen) == inspect.GEN_CREATED
    assert s_unstarted_closed == []
    assert list(s_gen) == [b"retry-me"]
    assert s_unstarted_closed == [True]
    assert bio.closed is False

    a_unstarted_closed: list[bool] = []

    async def _a_unstarted() -> typing.AsyncGenerator[bytes, None]:
        try:
            yield b"retry-async"
        finally:
            a_unstarted_closed.append(True)

    a_gen = _a_unstarted()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_never_transport),
        event_hooks={"request": [_async_boom_hook]},
        trust_env=False,
    ) as ac:
        with pytest.raises(RuntimeError, match="async-request-hook-boom"):
            await ac.post("https://example.com/unstarted", content=a_gen)
    assert inspect.getasyncgenstate(a_gen) == inspect.AGEN_CREATED
    assert a_unstarted_closed == []
    assert [c async for c in a_gen] == [b"retry-async"]
    assert a_unstarted_closed == [True]

    # 5. Request hook that partially consumes generator and then raises DOES close it
    s_consumed_closed: list[bool] = []

    def _s_partial() -> typing.Iterator[bytes]:
        try:
            yield b"p1"
            yield b"p2"  # pragma: no cover
        finally:
            s_consumed_closed.append(True)

    def _sync_peek_then_boom(request: httpx.Request) -> None:
        assert isinstance(request.stream, httpx.SyncByteStream)
        assert next(iter(request.stream)) == b"p1"
        raise RuntimeError("sync-peek-boom")

    with httpx.Client(
        transport=httpx.MockTransport(_never_transport),
        event_hooks={"request": [_sync_peek_then_boom]},
        trust_env=False,
    ) as sc:
        with pytest.raises(RuntimeError, match="sync-peek-boom"):
            sc.post("https://example.com/partial", content=_s_partial())
    assert s_consumed_closed == [True]

    a_consumed_closed: list[bool] = []

    async def _a_partial() -> typing.AsyncIterator[bytes]:
        try:
            yield b"p1"
            yield b"p2"  # pragma: no cover
        finally:
            a_consumed_closed.append(True)

    async def _async_peek_then_boom(request: httpx.Request) -> None:
        assert isinstance(request.stream, httpx.AsyncByteStream)
        assert await anext(aiter(request.stream)) == b"p1"
        raise RuntimeError("async-peek-boom")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_never_transport),
        event_hooks={"request": [_async_peek_then_boom]},
        trust_env=False,
    ) as ac:
        with pytest.raises(RuntimeError, match="async-peek-boom"):
            await ac.post("https://example.com/partial", content=_a_partial())
    assert a_consumed_closed == [True]

    # 6. Wrong stream polarity with failing request hook preserves original exception
    wrong_async_stream = _GenTrackedAsyncStream((b"x",))
    with httpx.Client(
        transport=httpx.MockTransport(_never_transport),
        event_hooks={"request": [_sync_boom_hook]},
        trust_env=False,
    ) as sc:
        with pytest.raises(RuntimeError, match="sync-request-hook-boom"):
            sc.send(
                httpx.Request(
                    "POST", "https://example.com/w", stream=wrong_async_stream
                )
            )
    assert wrong_async_stream.close_count == 0

    wrong_sync_stream = _GenTrackedSyncStream((b"x",))
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_never_transport),
        event_hooks={"request": [_async_boom_hook]},
        trust_env=False,
    ) as ac:
        with pytest.raises(RuntimeError, match="async-request-hook-boom"):
            await ac.send(
                httpx.Request("POST", "https://example.com/w", stream=wrong_sync_stream)
            )
    # PR-60B: AsyncClient closes mismatched SyncByteStream without masking hook error.
    assert wrong_sync_stream.close_count == 1


@pytest.mark.anyio
async def test_pr21b_finding5_response_hook_error_closes_response_and_gen_parity() -> (
    None
):
    # 1. Response hook raising directly closes response stream (Sync & Async parity)
    s_resp_stream_1 = _GenTrackedSyncStream((b"a", b"b"))
    a_resp_stream_1 = _GenTrackedAsyncStream((b"a", b"b"))

    class _SyncRespTransport(httpx.BaseTransport):
        def __init__(self, s: httpx.SyncByteStream) -> None:
            self._s = s

        def handle_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, stream=self._s)

    class _AsyncRespTransport(httpx.AsyncBaseTransport):
        def __init__(self, s: httpx.AsyncByteStream) -> None:
            self._s = s

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, stream=self._s)

    def _sync_resp_boom(response: httpx.Response) -> None:
        raise RuntimeError("sync-response-hook-boom")

    async def _async_resp_boom(response: httpx.Response) -> None:
        raise RuntimeError("async-response-hook-boom")

    with httpx.Client(
        transport=_SyncRespTransport(s_resp_stream_1),
        event_hooks={"response": [_sync_resp_boom]},
        trust_env=False,
    ) as sc:
        with pytest.raises(RuntimeError, match="sync-response-hook-boom"):
            sc.get("https://example.com/r1")
    assert s_resp_stream_1.close_count == 1

    async with httpx.AsyncClient(
        transport=_AsyncRespTransport(a_resp_stream_1),
        event_hooks={"response": [_async_resp_boom]},
        trust_env=False,
    ) as ac:
        with pytest.raises(RuntimeError, match="async-response-hook-boom"):
            await ac.get("https://example.com/r1")
    assert a_resp_stream_1.close_count == 1

    # 2. Response hook partially reading response stream (bare break) then raising
    #    closes BOTH the response stream AND its inner generator deterministically!
    s_resp_stream_2 = _GenTrackedSyncStream((b"first", b"second"))
    a_resp_stream_2 = _GenTrackedAsyncStream((b"first", b"second"))

    def _sync_resp_peek_boom(response: httpx.Response) -> None:
        assert _consume_sync(response.iter_bytes(), stop_after=1) == [b"first"]
        raise RuntimeError("sync-response-peek-boom")

    async def _async_resp_peek_boom(response: httpx.Response) -> None:
        assert await _consume_async(response.aiter_bytes(), stop_after=1) == [b"first"]
        raise RuntimeError("async-response-peek-boom")

    with httpx.Client(
        transport=_SyncRespTransport(s_resp_stream_2),
        event_hooks={"response": [_sync_resp_peek_boom]},
        trust_env=False,
    ) as sc:
        with pytest.raises(RuntimeError, match="sync-response-peek-boom"):
            sc.get("https://example.com/r2")
    assert s_resp_stream_2.gen_closed == [True]
    assert s_resp_stream_2.close_count == 1

    async with httpx.AsyncClient(
        transport=_AsyncRespTransport(a_resp_stream_2),
        event_hooks={"response": [_async_resp_peek_boom]},
        trust_env=False,
    ) as ac:
        with pytest.raises(RuntimeError, match="async-response-peek-boom"):
            await ac.get("https://example.com/r2")
    assert a_resp_stream_2.gen_closed == [True]
    assert a_resp_stream_2.close_count == 1


@pytest.mark.anyio
async def test_pr21b_concurrent_aclose_and_reentrant_close_never_crash() -> None:
    # 1. Concurrent Response.aclose() on custom AsyncByteStream during aiter_bytes()
    class _BlockingAsyncStream(httpx.AsyncByteStream):
        def __init__(self) -> None:
            self.blocked = anyio.Event()
            self.unblock = anyio.Event()
            self.gen_closed = 0
            self.close_count = 0

        async def __aiter__(self) -> typing.AsyncIterator[bytes]:
            try:
                yield b"chunk1"
                self.blocked.set()
                await self.unblock.wait()
                yield b"chunk2"
            finally:
                self.gen_closed += 1

        async def aclose(self) -> None:
            self.close_count += 1
            self.unblock.set()

    stream_custom = _BlockingAsyncStream()
    resp_custom = httpx.Response(200, stream=stream_custom)
    seen_custom: list[bytes] = []

    async def _read_custom() -> None:
        async for chunk in resp_custom.aiter_bytes():
            seen_custom.append(chunk)

    async def _close_custom() -> None:
        await stream_custom.blocked.wait()
        await anyio.sleep(0.01)
        await resp_custom.aclose()

    async with anyio.create_task_group() as tg:
        tg.start_soon(_read_custom)
        tg.start_soon(_close_custom)

    assert seen_custom == [b"chunk1", b"chunk2"]
    assert stream_custom.close_count == 1
    assert stream_custom.gen_closed == 1

    # 2. Concurrent Response.aclose() on AsyncResponseStream (aread & aiter_bytes)
    async def _run_hc_mode(mode: str) -> None:
        blocked = anyio.Event()
        unblock = anyio.Event()
        gen_closed = 0
        close_count = 0

        class _SlowHttpcoreStream:
            async def __aiter__(self) -> typing.AsyncIterator[bytes]:
                nonlocal gen_closed
                try:
                    yield b"part1"
                    blocked.set()
                    await unblock.wait()
                    yield b"part2"
                finally:
                    gen_closed += 1

            async def aclose(self) -> None:
                nonlocal close_count
                close_count += 1
                unblock.set()

        resp_hc = httpx.Response(200, stream=AsyncResponseStream(_SlowHttpcoreStream()))
        got_hc: list[bytes] = []

        async def _read_hc() -> None:
            if mode == "aread":
                got_hc.append(await resp_hc.aread())
            else:
                async for part in resp_hc.aiter_bytes():
                    got_hc.append(part)

        async def _close_hc() -> None:
            await blocked.wait()
            await anyio.sleep(0.01)
            await resp_hc.aclose()

        async with anyio.create_task_group() as tg:
            tg.start_soon(_read_hc)
            tg.start_soon(_close_hc)

        assert b"".join(got_hc) == b"part1part2"
        assert close_count == 1
        assert gen_closed == 1

    await _run_hc_mode("aread")
    await _run_hc_mode("aiter_bytes")

    # 3. Concurrent AsyncIteratorByteStream.aclose() while awaiting next chunk
    a_blocked = anyio.Event()
    a_unblock = anyio.Event()
    a_gen_closed = 0

    async def _slow_agen() -> typing.AsyncGenerator[bytes, None]:
        nonlocal a_gen_closed
        try:
            yield b"a1"
            a_blocked.set()
            await a_unblock.wait()
            yield b"a2"
        finally:
            a_gen_closed += 1

    async_iter_stream = AsyncIteratorByteStream(_slow_agen())
    a_chunks: list[bytes] = []

    async def _consume_slow_agen() -> None:
        async for c in async_iter_stream:
            a_chunks.append(c)

    async def _close_slow_agen() -> None:
        await a_blocked.wait()
        await anyio.sleep(0.01)
        await async_iter_stream.aclose()
        a_unblock.set()

    async with anyio.create_task_group() as tg:
        tg.start_soon(_consume_slow_agen)
        tg.start_soon(_close_slow_agen)

    assert a_chunks == [b"a1", b"a2"]
    assert a_gen_closed == 1

    # 4. Direct _aclose_stream_iter defense-in-depth when iterator.ag_running is True
    d_blocked = anyio.Event()
    d_unblock = anyio.Event()
    d_closed = 0

    async def _direct_running_agen() -> typing.AsyncGenerator[bytes, None]:
        nonlocal d_closed
        try:
            d_blocked.set()
            await d_unblock.wait()
            yield b"done"
        finally:
            d_closed += 1

    d_it = _direct_running_agen()
    d_vals: list[bytes] = []

    async def _step_direct() -> None:
        async for item in d_it:
            d_vals.append(item)

    async def _try_close_running() -> None:
        await d_blocked.wait()
        await anyio.sleep(0.01)
        await _aclose_stream_iter(object(), d_it)  # type: ignore[arg-type]
        d_unblock.set()

    async with anyio.create_task_group() as tg:
        tg.start_soon(_step_direct)
        tg.start_soon(_try_close_running)

    assert d_vals == [b"done"]
    assert d_closed == 1

    # 5. Sync re-entrant IteratorByteStream.close() while generator is running
    s_gen_closed = 0
    holder: list[IteratorByteStream] = []

    def _reentrant_gen() -> typing.Generator[bytes, None, None]:
        nonlocal s_gen_closed
        try:
            yield b"s1"
            holder[0].close()
            yield b"s2"
        finally:
            s_gen_closed += 1

    sync_iter_stream = IteratorByteStream(_reentrant_gen())
    holder.append(sync_iter_stream)
    assert list(sync_iter_stream) == [b"s1", b"s2"]
    assert s_gen_closed == 1
