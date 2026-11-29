from __future__ import annotations

import inspect
import io
import itertools
import pathlib
import typing

import pytest

import httpx
from httpx._content import (
    AsyncIteratorByteStream,
    IteratorByteStream,
    _DualIteratorByteStream,
    encode_content,
)


class _OneShotSyncIterator:
    """Custom non-generator Iterator (__iter__ + __next__)."""

    def __init__(self, chunks: tuple[bytes, ...]) -> None:
        self._chunks = chunks
        self._index = 0
        self.closed = False

    def __iter__(self) -> _OneShotSyncIterator:
        return self

    def __next__(self) -> bytes:
        if self._index >= len(self._chunks):
            raise StopIteration
        chunk = self._chunks[self._index]
        self._index += 1
        return chunk

    def close(self) -> None:
        self.closed = True


class _ReplayableSyncIterable:
    """Custom replayable Iterable (__iter__ returns a fresh iterator, no __next__)."""

    def __init__(self, chunks: tuple[bytes, ...]) -> None:
        self._chunks = chunks

    def __iter__(self) -> typing.Iterator[bytes]:
        return iter(self._chunks)


class _OneShotAsyncIterator:
    """Custom non-generator AsyncIterator (__aiter__ + __anext__)."""

    def __init__(self, chunks: tuple[bytes, ...]) -> None:
        self._chunks = chunks
        self._index = 0
        self.aclosed = False

    def __aiter__(self) -> _OneShotAsyncIterator:
        return self

    async def __anext__(self) -> bytes:
        if self._index >= len(self._chunks):
            raise StopAsyncIteration
        chunk = self._chunks[self._index]
        self._index += 1
        return chunk

    async def aclose(self) -> None:
        self.aclosed = True


class _ReplayableAsyncIterable:
    """Custom replayable AsyncIterable (__aiter__ returns a fresh iterator)."""

    def __init__(self, chunks: tuple[bytes, ...]) -> None:
        self._chunks = chunks

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk


class _OneShotDualIterator:
    """Custom dual sync+async one-shot iterator sharing a single cursor."""

    def __init__(self, chunks: tuple[bytes, ...]) -> None:
        self._chunks = chunks
        self._index = 0

    def __iter__(self) -> _OneShotDualIterator:
        return self

    def __next__(self) -> bytes:
        if self._index >= len(self._chunks):
            raise StopIteration
        chunk = self._chunks[self._index]
        self._index += 1
        return chunk

    def __aiter__(self) -> _OneShotDualIterator:
        return self

    async def __anext__(self) -> bytes:
        if self._index >= len(self._chunks):
            raise StopAsyncIteration
        chunk = self._chunks[self._index]
        self._index += 1
        return chunk


class _ReplayableDualIterable:
    """Custom replayable dual Iterable + AsyncIterable (no __next__/__anext__)."""

    def __init__(self, chunks: tuple[bytes, ...]) -> None:
        self._chunks = chunks

    def __iter__(self) -> typing.Iterator[bytes]:
        return iter(self._chunks)

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk


class _NonSeekableSyncFile:
    """Binary file-like object that reports seekable() == False."""

    def __init__(self, payload: bytes) -> None:
        self._buf = io.BytesIO(payload)

    def seekable(self) -> bool:
        return False

    def tell(self) -> int:
        return self._buf.tell()

    def seek(self, offset: int, whence: int = 0) -> int:
        return self._buf.seek(offset, whence)

    def read(self, size: int = -1) -> bytes:
        return self._buf.read(size)

    def __iter__(self) -> typing.Iterator[bytes]:
        return iter(self._buf)


class _OneShotAsyncFile:
    """Async file-like object implementing aread()."""

    def __init__(self, payload: bytes) -> None:
        self._buf = io.BytesIO(payload)

    async def aread(self, size: int = -1) -> bytes:
        return self._buf.read(size)

    def __aiter__(self) -> typing.AsyncIterator[bytes]:
        return _OneShotAsyncIterator(())


class _ConsumingSyncTransport(httpx.BaseTransport):
    """Minimal sync transport that streams request.stream without calling .read()."""

    def __init__(
        self, handler: typing.Callable[[httpx.Request, bytes], httpx.Response]
    ) -> None:
        self._handler = handler

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        assert isinstance(request.stream, httpx.SyncByteStream)
        body = b"".join(request.stream)
        return self._handler(request, body)


class _ConsumingAsyncTransport(httpx.AsyncBaseTransport):
    """Minimal async transport that streams request.stream without calling .aread()."""

    def __init__(
        self, handler: typing.Callable[[httpx.Request, bytes], httpx.Response]
    ) -> None:
        self._handler = handler

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        assert isinstance(request.stream, httpx.AsyncByteStream)
        body = b"".join([chunk async for chunk in request.stream])
        return self._handler(request, body)


def _make_sync_one_shot_factories() -> list[
    tuple[str, typing.Callable[[], typing.Iterable[bytes]], bytes]
]:
    return [
        ("list_iterator", lambda: iter([b"a", b"b"]), b"ab"),
        ("tuple_iterator", lambda: iter((b"a", b"b")), b"ab"),
        ("map_iterator", lambda: map(lambda chunk: chunk, [b"a", b"b"]), b"ab"),
        (
            "islice_iterator",
            lambda: itertools.islice([b"a", b"b", b"c"], 2),
            b"ab",
        ),
        (
            "custom_iterator",
            lambda: _OneShotSyncIterator((b"a", b"b")),
            b"ab",
        ),
        (
            "dual_iterator",
            lambda: _OneShotDualIterator((b"a", b"b")),
            b"ab",
        ),
    ]


# ---------------------------------------------------------------------------
# 1. Direct stream & Request/Response one-shot Iterator / AsyncIterator checks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name,factory,expected",
    _make_sync_one_shot_factories(),
    ids=lambda val: val if isinstance(val, str) else None,
)
def test_sync_oneshot_iterators_raise_stream_consumed_on_replay(
    name: str,
    factory: typing.Callable[[], typing.Iterable[bytes]],
    expected: bytes,
) -> None:
    _, stream = encode_content(factory())
    assert isinstance(stream, httpx.SyncByteStream)
    assert b"".join(stream) == expected
    with pytest.raises(httpx.StreamConsumed):
        list(stream)

    # Partial consumption: 2nd iteration raises StreamConsumed while preserving
    # the active 1st iterator and its close() lifecycle.
    _, partial_stream = encode_content(factory())
    assert isinstance(partial_stream, httpx.SyncByteStream)
    first_iter = iter(partial_stream)
    assert next(first_iter) == b"a"
    with pytest.raises(httpx.StreamConsumed):
        list(partial_stream)
    assert next(first_iter) == b"b"
    with pytest.raises(StopIteration):
        next(first_iter)

    # Partial consumption closed cleanly after failed 2nd iteration attempt.
    _, close_stream = encode_content(factory())
    assert isinstance(close_stream, httpx.SyncByteStream)
    active = iter(close_stream)
    assert next(active) == b"a"
    with pytest.raises(httpx.StreamConsumed):
        list(close_stream)
    close_stream.close()
    with pytest.raises(StopIteration):
        next(active)

    # Request.read() after prior stream consumption raises StreamConsumed,
    # while Request.read() before consumption buffers into ByteStream cleanly.
    consumed_req = httpx.Request("POST", "https://example.test/r", content=factory())
    assert isinstance(consumed_req.stream, httpx.SyncByteStream)
    assert b"".join(consumed_req.stream) == expected
    with pytest.raises(httpx.StreamConsumed):
        consumed_req.read()

    buffered_req = httpx.Request("POST", "https://example.test/b", content=factory())
    assert buffered_req.read() == expected
    assert buffered_req.read() == expected

    # Response with one-shot iterator raises StreamConsumed on 2nd pass.
    resp = httpx.Response(200, content=factory())
    assert isinstance(resp.stream, httpx.SyncByteStream)
    assert b"".join(resp.stream) == expected
    with pytest.raises(httpx.StreamConsumed):
        list(resp.stream)


def test_sync_empty_and_non_seekable_oneshot_streams() -> None:
    empty_stream = IteratorByteStream(iter([]))
    assert list(empty_stream) == []
    with pytest.raises(httpx.StreamConsumed):
        list(empty_stream)

    non_seekable = _NonSeekableSyncFile(b"pipe-data")
    assert non_seekable.tell() == 0
    assert non_seekable.seek(0) == 0
    assert list(iter(non_seekable)) == [b"pipe-data"]
    non_seekable.seek(0)

    ns_stream = IteratorByteStream(non_seekable)
    assert b"".join(ns_stream) == b"pipe-data"
    with pytest.raises(httpx.StreamConsumed):
        list(ns_stream)


@pytest.mark.anyio
async def test_async_oneshot_iterators_raise_stream_consumed_on_replay() -> None:
    factories: list[typing.Callable[[], typing.AsyncIterable[bytes]]] = [
        lambda: _OneShotAsyncIterator((b"a", b"b")),
        lambda: _OneShotDualIterator((b"a", b"b")),
    ]
    for factory in factories:
        _, stream = encode_content(factory())
        assert isinstance(stream, httpx.AsyncByteStream)
        assert b"".join([chunk async for chunk in stream]) == b"ab"
        with pytest.raises(httpx.StreamConsumed):
            _ = [chunk async for chunk in stream]

        # Partial consumption preserves 1st active async iterator.
        _, partial_stream = encode_content(factory())
        assert isinstance(partial_stream, httpx.AsyncByteStream)
        first_aiter = aiter(partial_stream)
        assert await anext(first_aiter) == b"a"
        with pytest.raises(httpx.StreamConsumed):
            _ = [chunk async for chunk in partial_stream]
        assert await anext(first_aiter) == b"b"
        with pytest.raises(StopAsyncIteration):
            await anext(first_aiter)

        # Partial consumption closed cleanly via aclose() after failed 2nd attempt.
        _, close_stream = encode_content(factory())
        assert isinstance(close_stream, httpx.AsyncByteStream)
        active = aiter(close_stream)
        assert await anext(active) == b"a"
        with pytest.raises(httpx.StreamConsumed):
            _ = [chunk async for chunk in close_stream]
        await close_stream.aclose()
        with pytest.raises(StopAsyncIteration):
            await anext(active)

        # Request.aread() after consumption raises StreamConsumed; before buffers.
        consumed_req = httpx.Request(
            "POST", "https://example.test/ar", content=factory()
        )
        assert isinstance(consumed_req.stream, httpx.AsyncByteStream)
        assert b"".join([c async for c in consumed_req.stream]) == b"ab"
        with pytest.raises(httpx.StreamConsumed):
            await consumed_req.aread()

        buffered_req = httpx.Request(
            "POST", "https://example.test/ab", content=factory()
        )
        assert await buffered_req.aread() == b"ab"
        assert await buffered_req.aread() == b"ab"

        # Response with one-shot AsyncIterator raises StreamConsumed on 2nd pass.
        resp = httpx.Response(200, content=factory())
        assert isinstance(resp.stream, httpx.AsyncByteStream)
        assert b"".join([c async for c in resp.stream]) == b"ab"
        with pytest.raises(httpx.StreamConsumed):
            _ = [c async for c in resp.stream]

    # Empty custom AsyncIterator still marks consumed after 1st pass.
    empty_ait = AsyncIteratorByteStream(_OneShotAsyncIterator(()))
    assert [c async for c in empty_ait] == []
    with pytest.raises(httpx.StreamConsumed):
        _ = [c async for c in empty_ait]

    # Async file-like with aread() remains one-shot.
    afile = _OneShotAsyncFile(b"async-file")
    assert [c async for c in afile] == []
    afile_stream = AsyncIteratorByteStream(afile)
    assert b"".join([c async for c in afile_stream]) == b"async-file"
    with pytest.raises(httpx.StreamConsumed):
        _ = [c async for c in afile_stream]


# ---------------------------------------------------------------------------
# 2. Dual stream cross-polarity & replayable iterables / seekable files
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_dual_stream_oneshot_and_replayable_parity() -> None:
    # One-shot dual iterator: sync -> async raises StreamConsumed
    _, dual_sa = encode_content(_OneShotDualIterator((b"x", b"y")))
    assert isinstance(dual_sa, _DualIteratorByteStream)
    assert b"".join(dual_sa) == b"xy"
    with pytest.raises(httpx.StreamConsumed):
        _ = [c async for c in dual_sa]
    dual_sa.close()
    await dual_sa.aclose()

    # One-shot dual iterator: async -> sync raises StreamConsumed
    _, dual_as = encode_content(_OneShotDualIterator((b"x", b"y")))
    assert isinstance(dual_as, _DualIteratorByteStream)
    assert b"".join([c async for c in dual_as]) == b"xy"
    with pytest.raises(httpx.StreamConsumed):
        list(dual_as)
    dual_as.close()
    await dual_as.aclose()

    # Replayable dual iterable: replays cleanly in sync, async, and cross-polarity
    _, dual_ok = encode_content(_ReplayableDualIterable((b"m", b"n")))
    assert isinstance(dual_ok, _DualIteratorByteStream)
    assert b"".join(dual_ok) == b"mn"
    assert b"".join(dual_ok) == b"mn"
    assert b"".join([c async for c in dual_ok]) == b"mn"
    assert b"".join([c async for c in dual_ok]) == b"mn"
    assert b"".join(dual_ok) == b"mn"
    dual_ok.close()
    await dual_ok.aclose()


@pytest.mark.anyio
async def test_replayable_iterables_and_seekable_files_still_replay(
    tmp_path: pathlib.Path,
) -> None:
    # Sync list, tuple, custom Iterable
    sync_replayables: list[typing.Iterable[bytes]] = [
        [b"a", b"b"],
        (b"a", b"b"),
        _ReplayableSyncIterable((b"a", b"b")),
    ]
    for item in sync_replayables:
        _, stream = encode_content(item)
        assert isinstance(stream, httpx.SyncByteStream)
        assert b"".join(stream) == b"ab"
        assert b"".join(stream) == b"ab"

    # Seekable io.BytesIO starting at non-zero offset
    bio = io.BytesIO(b"skip-payload")
    bio.seek(5)
    _, bio_stream = encode_content(bio)
    assert isinstance(bio_stream, httpx.SyncByteStream)
    assert b"".join(bio_stream) == b"payload"
    assert b"".join(bio_stream) == b"payload"

    # Real seekable binary file starting at non-zero offset
    bin_path = tmp_path / "body.bin"
    bin_path.write_bytes(b"hdr:file-body")
    with bin_path.open("rb") as fh:
        fh.seek(4)
        _, fh_stream = encode_content(fh)
        assert isinstance(fh_stream, httpx.SyncByteStream)
        assert b"".join(fh_stream) == b"file-body"
        assert b"".join(fh_stream) == b"file-body"

    # Async replayable AsyncIterable
    _, astream = encode_content(_ReplayableAsyncIterable((b"a", b"b")))
    assert isinstance(astream, httpx.AsyncByteStream)
    assert b"".join([c async for c in astream]) == b"ab"
    assert b"".join([c async for c in astream]) == b"ab"


# ---------------------------------------------------------------------------
# 3. End-to-end 307 / 308 redirect & DigestAuth 401 retry (Sync, asyncio, trio)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status_code", [307, 308])
@pytest.mark.anyio
async def test_redirect_307_308_oneshot_raises_and_replayable_succeeds(
    status_code: int,
) -> None:
    def redirect_handler(request: httpx.Request, body: bytes) -> httpx.Response:
        if request.url.path == "/start":
            return httpx.Response(status_code, headers={"Location": "/target"})
        return httpx.Response(200, content=body)

    # Sync one-shot iterators -> StreamConsumed
    with httpx.Client(
        transport=_ConsumingSyncTransport(redirect_handler),
        follow_redirects=True,
        trust_env=False,
    ) as client:
        for _, factory, _ in _make_sync_one_shot_factories():
            with pytest.raises(httpx.StreamConsumed):
                client.post("https://example.test/start", content=factory())

        # Sync replayable iterables & seekable BytesIO -> 200 OK with full body
        bio = io.BytesIO(b"xx:ab")
        bio.seek(3)
        for replayable in (
            [b"a", b"b"],
            (b"a", b"b"),
            _ReplayableSyncIterable((b"a", b"b")),
            _ReplayableDualIterable((b"a", b"b")),
            bio,
        ):
            res = client.post("https://example.test/start", content=replayable)
            assert res.status_code == 200
            assert res.content == b"ab"

    # Async (asyncio + trio) one-shot iterators -> StreamConsumed
    async with httpx.AsyncClient(
        transport=_ConsumingAsyncTransport(redirect_handler),
        follow_redirects=True,
        trust_env=False,
    ) as aclient:
        for afactory in (
            lambda: _OneShotAsyncIterator((b"a", b"b")),
            lambda: _OneShotDualIterator((b"a", b"b")),
        ):
            with pytest.raises(httpx.StreamConsumed):
                await aclient.post("https://example.test/start", content=afactory())

        # Async replayable iterables -> 200 OK with full body
        for areplayable in (
            _ReplayableAsyncIterable((b"a", b"b")),
            _ReplayableDualIterable((b"a", b"b")),
        ):
            ares = await aclient.post("https://example.test/start", content=areplayable)
            assert ares.status_code == 200
            assert ares.content == b"ab"


@pytest.mark.anyio
async def test_digest_auth_401_retry_oneshot_raises_and_replayable_succeeds() -> None:
    challenge = (
        'Digest realm="example.test", nonce="deadbeef", qop="auth", '
        'opaque="0123456789", algorithm=SHA-256'
    )

    def digest_handler(request: httpx.Request, body: bytes) -> httpx.Response:
        if "Authorization" not in request.headers:
            return httpx.Response(401, headers={"WWW-Authenticate": challenge})
        return httpx.Response(200, content=body)

    # Sync one-shot iterators -> StreamConsumed on 401 retry
    with httpx.Client(
        transport=_ConsumingSyncTransport(digest_handler),
        trust_env=False,
    ) as client:
        for _, factory, _ in _make_sync_one_shot_factories():
            with pytest.raises(httpx.StreamConsumed):
                client.post(
                    "https://example.test/protected",
                    content=factory(),
                    auth=httpx.DigestAuth("alice", "secret"),
                )

        bio = io.BytesIO(b"pad:ab")
        bio.seek(4)
        for replayable in (
            [b"a", b"b"],
            _ReplayableSyncIterable((b"a", b"b")),
            _ReplayableDualIterable((b"a", b"b")),
            bio,
        ):
            res = client.post(
                "https://example.test/protected",
                content=replayable,
                auth=httpx.DigestAuth("alice", "secret"),
            )
            assert res.status_code == 200
            assert res.content == b"ab"

    # Async (asyncio + trio) one-shot iterators -> StreamConsumed on 401 retry
    async with httpx.AsyncClient(
        transport=_ConsumingAsyncTransport(digest_handler),
        trust_env=False,
    ) as aclient:
        for afactory in (
            lambda: _OneShotAsyncIterator((b"a", b"b")),
            lambda: _OneShotDualIterator((b"a", b"b")),
        ):
            with pytest.raises(httpx.StreamConsumed):
                await aclient.post(
                    "https://example.test/protected",
                    content=afactory(),
                    auth=httpx.DigestAuth("alice", "secret"),
                )

        for areplayable in (
            _ReplayableAsyncIterable((b"a", b"b")),
            _ReplayableDualIterable((b"a", b"b")),
        ):
            ares = await aclient.post(
                "https://example.test/protected",
                content=areplayable,
                auth=httpx.DigestAuth("alice", "secret"),
            )
            assert ares.status_code == 200
            assert ares.content == b"ab"


# ---------------------------------------------------------------------------
# 4. Generator ._is_generator vs ._is_one_shot lifecycle separation
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_generator_close_lifecycle_preserved_and_non_gen_not_auto_closed() -> (
    None
):
    gen_closed = False

    def sync_gen() -> typing.Generator[bytes, None, None]:
        nonlocal gen_closed
        try:
            yield b"g1"
            yield b"g2"
        finally:
            gen_closed = True

    g = sync_gen()
    gs = IteratorByteStream(g)
    assert gs._is_generator is True
    assert gs._is_one_shot is True
    assert inspect.getgeneratorstate(g) == inspect.GEN_CREATED
    assert list(gs) == [b"g1", b"g2"]
    assert gen_closed is True
    with pytest.raises(httpx.StreamConsumed):
        list(gs)

    # Non-generator custom Iterator: _is_generator is False, _is_one_shot is True,
    # and its .close() method is NOT auto-invoked on exhaustion (caller owns it).
    custom_sync = _OneShotSyncIterator((b"c1", b"c2"))
    cs = IteratorByteStream(custom_sync)
    assert cs._is_generator is False
    assert cs._is_one_shot is True
    assert list(cs) == [b"c1", b"c2"]
    assert custom_sync.closed is False
    custom_sync.close()
    assert custom_sync.closed is True
    with pytest.raises(httpx.StreamConsumed):
        list(cs)

    agen_closed = False

    async def async_gen() -> typing.AsyncGenerator[bytes, None]:
        nonlocal agen_closed
        try:
            yield b"ag1"
            yield b"ag2"
        finally:
            agen_closed = True

    ag = async_gen()
    ags = AsyncIteratorByteStream(ag)
    assert ags._is_generator is True
    assert ags._is_one_shot is True
    assert inspect.getasyncgenstate(ag) == inspect.AGEN_CREATED
    assert [c async for c in ags] == [b"ag1", b"ag2"]
    assert agen_closed is True
    with pytest.raises(httpx.StreamConsumed):
        _ = [c async for c in ags]

    custom_async = _OneShotAsyncIterator((b"ac1", b"ac2"))
    acs = AsyncIteratorByteStream(custom_async)
    assert acs._is_generator is False
    assert acs._is_one_shot is True
    assert [c async for c in acs] == [b"ac1", b"ac2"]
    assert custom_async.aclosed is False
    await custom_async.aclose()
    assert custom_async.aclosed is True
    with pytest.raises(httpx.StreamConsumed):
        _ = [c async for c in acs]
