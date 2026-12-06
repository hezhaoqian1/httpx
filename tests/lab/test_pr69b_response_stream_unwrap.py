from __future__ import annotations

import gzip
import typing

import httpcore
import pytest

import httpx
from httpx._client import BoundAsyncStream, BoundSyncStream
from httpx._transports.default import AsyncResponseStream, ResponseStream


class _MultiChunkSyncBody:
    def __init__(self, chunks: list[bytes], *, fail_on: int | None = None) -> None:
        self._chunks = chunks
        self._fail_on = fail_on
        self.gen_closed = 0
        self.closed = 0

    def __iter__(self) -> typing.Iterator[bytes]:
        try:
            for idx, chunk in enumerate(self._chunks):
                if self._fail_on is not None and idx == self._fail_on:
                    raise httpcore.ReadError("sync read failure")
                yield chunk
        finally:
            self.gen_closed += 1

    def close(self) -> None:
        self.closed += 1


class _MultiChunkAsyncBody:
    def __init__(self, chunks: list[bytes], *, fail_on: int | None = None) -> None:
        self._chunks = chunks
        self._fail_on = fail_on
        self.gen_closed = 0
        self.closed = 0

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        try:
            for idx, chunk in enumerate(self._chunks):
                if self._fail_on is not None and idx == self._fail_on:
                    raise httpcore.ReadError("async read failure")
                yield chunk
        finally:
            self.gen_closed += 1

    async def aclose(self) -> None:
        self.closed += 1


class _StubSyncPool:
    def __init__(
        self,
        body_factory: typing.Callable[[], _MultiChunkSyncBody],
        headers: list[tuple[bytes, bytes]] | None = None,
    ) -> None:
        self._body_factory = body_factory
        self._headers = headers or []
        self.last_body: _MultiChunkSyncBody | None = None

    def __enter__(self) -> _StubSyncPool:
        return self

    def __exit__(self, *args: typing.Any) -> None:
        self.close()

    def handle_request(self, request: httpcore.Request) -> httpcore.Response:
        self.last_body = self._body_factory()
        return httpcore.Response(
            status=200, headers=self._headers, content=self.last_body
        )

    def close(self) -> None:
        pass


class _StubAsyncPool:
    def __init__(
        self,
        body_factory: typing.Callable[[], _MultiChunkAsyncBody],
        headers: list[tuple[bytes, bytes]] | None = None,
    ) -> None:
        self._body_factory = body_factory
        self._headers = headers or []
        self.last_body: _MultiChunkAsyncBody | None = None

    async def __aenter__(self) -> _StubAsyncPool:
        return self

    async def __aexit__(self, *args: typing.Any) -> None:
        await self.aclose()

    async def handle_async_request(
        self, request: httpcore.Request
    ) -> httpcore.Response:
        self.last_body = self._body_factory()
        return httpcore.Response(
            status=200, headers=self._headers, content=self.last_body
        )

    async def aclose(self) -> None:
        pass


@pytest.mark.anyio
async def test_pr69b_unwrap_multichunk_and_gzip_sync_async_parity() -> None:
    chunks = [b"", *[f"chunk-{i:02d}-".encode() * 64 for i in range(16)]]
    expected = b"".join(chunks)

    # Identity multi-chunk via BoundSync/AsyncStream -> (Async)ResponseStream.
    sync_pool = _StubSyncPool(lambda: _MultiChunkSyncBody(chunks))
    sync_tr = httpx.HTTPTransport()
    sync_tr._pool = typing.cast(typing.Any, sync_pool)

    async_pool = _StubAsyncPool(lambda: _MultiChunkAsyncBody(chunks))
    async_tr = httpx.AsyncHTTPTransport()
    async_tr._pool = typing.cast(typing.Any, async_pool)

    with httpx.Client(transport=sync_tr, trust_env=False) as sc:
        rs = sc.get("https://example.com/multi")
        assert rs.content == expected
        assert rs.num_bytes_downloaded == len(expected)
        assert rs.elapsed.total_seconds() >= 0.0
    assert sync_pool.last_body is not None
    assert sync_pool.last_body.gen_closed == 1
    assert sync_pool.last_body.closed == 1

    async with httpx.AsyncClient(transport=async_tr, trust_env=False) as ac:
        ra = await ac.get("https://example.com/multi")
        assert ra.content == expected
        assert ra.num_bytes_downloaded == len(expected)
        assert ra.elapsed.total_seconds() >= 0.0
    assert async_pool.last_body is not None
    assert async_pool.last_body.gen_closed == 1
    assert async_pool.last_body.closed == 1

    # Gzip multi-chunk decoding through unwrapped fast path
    # (including empty chunk and 2-byte header chunk).
    gz = gzip.compress(expected)
    gz_chunks = [b"", gz[:2], *[gz[i : i + 128] for i in range(2, len(gz), 128)]]
    gz_headers = [(b"content-encoding", b"gzip")]

    sync_gz_pool = _StubSyncPool(lambda: _MultiChunkSyncBody(gz_chunks), gz_headers)
    sync_gz_tr = httpx.HTTPTransport()
    sync_gz_tr._pool = typing.cast(typing.Any, sync_gz_pool)

    async_gz_pool = _StubAsyncPool(lambda: _MultiChunkAsyncBody(gz_chunks), gz_headers)
    async_gz_tr = httpx.AsyncHTTPTransport()
    async_gz_tr._pool = typing.cast(typing.Any, async_gz_pool)

    with httpx.Client(transport=sync_gz_tr, trust_env=False) as sc:
        assert sc.get("https://example.com/gz").content == expected

    async with httpx.AsyncClient(transport=async_gz_tr, trust_env=False) as ac:
        assert (await ac.get("https://example.com/gz")).content == expected


@pytest.mark.anyio
async def test_pr69b_unwrap_maps_httpcore_errors_and_closes_iterators() -> None:
    chunks = [b"part1", b"part2", b"part3"]

    sync_pool = _StubSyncPool(lambda: _MultiChunkSyncBody(chunks, fail_on=1))
    sync_tr = httpx.HTTPTransport()
    sync_tr._pool = typing.cast(typing.Any, sync_pool)

    async_pool = _StubAsyncPool(lambda: _MultiChunkAsyncBody(chunks, fail_on=1))
    async_tr = httpx.AsyncHTTPTransport()
    async_tr._pool = typing.cast(typing.Any, async_pool)

    with httpx.Client(transport=sync_tr, trust_env=False) as sc:
        with pytest.raises(httpx.ReadError, match="sync read failure") as exc_s:
            sc.get("https://example.com/err")
        assert exc_s.value.request.url == "https://example.com/err"
    assert sync_pool.last_body is not None
    assert sync_pool.last_body.gen_closed == 1
    assert sync_pool.last_body.closed == 1

    async with httpx.AsyncClient(transport=async_tr, trust_env=False) as ac:
        with pytest.raises(httpx.ReadError, match="async read failure") as exc_a:
            await ac.get("https://example.com/err")
        assert exc_a.value.request.url == "https://example.com/err"
    assert async_pool.last_body is not None
    assert async_pool.last_body.gen_closed == 1
    assert async_pool.last_body.closed == 1


@pytest.mark.anyio
async def test_pr69b_subclass_and_monkeypatch_bypass_unwrap_cleanly() -> None:
    sync_calls = 0

    class _CustomResponseStream(ResponseStream):
        def __iter__(self) -> typing.Iterator[bytes]:
            nonlocal sync_calls
            sync_calls += 1
            return super().__iter__()

    rs_sub = httpx.Response(
        200, stream=_CustomResponseStream(_MultiChunkSyncBody([b"", b"sub-sync"]))
    )
    assert rs_sub.read() == b"sub-sync"
    assert sync_calls == 1

    # BoundSyncStream wrapping a non-ResponseStream falls back cleanly.
    bs = BoundSyncStream(
        httpx.ByteStream(b"bound-sync"),
        response=httpx.Response(200),
        start=0.0,
    )
    r_bs = httpx.Response(200, stream=bs)
    assert r_bs.read() == b"bound-sync"

    async_calls = 0

    class _CustomAsyncResponseStream(AsyncResponseStream):
        def __aiter__(self) -> typing.AsyncIterator[bytes]:
            nonlocal async_calls
            async_calls += 1
            return super().__aiter__()

    ra_sub = httpx.Response(
        200,
        stream=_CustomAsyncResponseStream(_MultiChunkAsyncBody([b"", b"sub-async"])),
    )
    assert await ra_sub.aread() == b"sub-async"
    assert async_calls == 1

    ba = BoundAsyncStream(
        httpx.ByteStream(b"bound-async"),
        response=httpx.Response(200),
        start=0.0,
    )
    r_ba = httpx.Response(200, stream=ba)
    assert await r_ba.aread() == b"bound-async"

    # Custom/fallback stream + gzip decoding AND flush-emitting custom decoder
    # on both unwrapped and fallback paths (sync + async parity).
    gz_payload = gzip.compress(b"decoded-body")
    gz_parts = [b"", gz_payload[:2], gz_payload[2:]]
    rs_sub_gz = httpx.Response(
        200,
        headers={"content-encoding": "gzip"},
        stream=_CustomResponseStream(_MultiChunkSyncBody(gz_parts)),
    )
    assert rs_sub_gz.read() == b"decoded-body"
    ra_sub_gz = httpx.Response(
        200,
        headers={"content-encoding": "gzip"},
        stream=_CustomAsyncResponseStream(_MultiChunkAsyncBody(gz_parts)),
    )
    assert await ra_sub_gz.aread() == b"decoded-body"

    class _FlushingDecoder(httpx._decoders.ContentDecoder):
        def __init__(self) -> None:
            self._tail = bytearray()

        def decode(self, data: bytes) -> bytes:
            self._tail.extend(data)
            return b""

        def flush(self) -> bytes:
            return bytes(self._tail)

    class _FlushingResponse(httpx.Response):
        def _get_content_decoder(self) -> httpx._decoders.ContentDecoder:
            return _FlushingDecoder()

    r_flush_sync_fast = _FlushingResponse(
        200, stream=ResponseStream(_MultiChunkSyncBody([b"", b"fast-flush"]))
    )
    assert r_flush_sync_fast.read() == b"fast-flush"
    r_flush_sync_slow = _FlushingResponse(
        200, stream=_CustomResponseStream(_MultiChunkSyncBody([b"", b"slow-flush"]))
    )
    assert r_flush_sync_slow.read() == b"slow-flush"

    r_flush_async_fast = _FlushingResponse(
        200, stream=AsyncResponseStream(_MultiChunkAsyncBody([b"", b"fast-aflush"]))
    )
    assert await r_flush_async_fast.aread() == b"fast-aflush"
    r_flush_async_slow = _FlushingResponse(
        200,
        stream=_CustomAsyncResponseStream(_MultiChunkAsyncBody([b"", b"slow-aflush"])),
    )
    assert await r_flush_async_slow.aread() == b"slow-aflush"
