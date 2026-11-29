from __future__ import annotations

import gzip
import typing

import pytest

import httpx


class _BytesSubclass(bytes):
    pass


class _ReusingBytearraySyncStream(httpx.SyncByteStream):
    def __init__(self, payloads: list[bytes]) -> None:
        self._payloads = payloads
        self.buf = bytearray()

    def __iter__(self) -> typing.Iterator[bytes]:
        for item in self._payloads:
            self.buf[:] = item
            yield typing.cast(bytes, self.buf)


class _ReusingBytearrayAsyncStream(httpx.AsyncByteStream):
    def __init__(self, payloads: list[bytes]) -> None:
        self._payloads = payloads
        self.buf = bytearray()

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        for item in self._payloads:
            self.buf[:] = item
            yield typing.cast(bytes, self.buf)


class _ReusingMemoryviewSyncStream(httpx.SyncByteStream):
    def __init__(self, payloads: list[bytes]) -> None:
        self._payloads = payloads
        max_len = max((len(p) for p in payloads), default=0)
        self.backing = bytearray(max_len)

    def __iter__(self) -> typing.Iterator[bytes]:
        for item in self._payloads:
            n = len(item)
            self.backing[:n] = item
            yield typing.cast(bytes, memoryview(self.backing)[:n])


class _ReusingMemoryviewAsyncStream(httpx.AsyncByteStream):
    def __init__(self, payloads: list[bytes]) -> None:
        self._payloads = payloads
        max_len = max((len(p) for p in payloads), default=0)
        self.backing = bytearray(max_len)

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        for item in self._payloads:
            n = len(item)
            self.backing[:n] = item
            yield typing.cast(bytes, memoryview(self.backing)[:n])


class _StaticSyncStream(httpx.SyncByteStream):
    def __init__(self, chunks: list[typing.Any]) -> None:
        self._chunks = chunks

    def __iter__(self) -> typing.Iterator[bytes]:
        for chunk in self._chunks:
            yield chunk


class _StaticAsyncStream(httpx.AsyncByteStream):
    def __init__(self, chunks: list[typing.Any]) -> None:
        self._chunks = chunks

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk


@pytest.mark.anyio
async def test_pr36b_request_read_and_aread_snapshot_mutable_buffers() -> None:
    payloads = [b"AAAA", b"BBBB"]
    expected = b"AAAABBBB"

    # Sync bytearray & memoryview
    req_ba = httpx.Request(
        "POST", "https://example.test/", stream=_ReusingBytearraySyncStream(payloads)
    )
    assert req_ba.read() == expected
    assert type(req_ba.content) is bytes

    req_mv = httpx.Request(
        "POST", "https://example.test/", stream=_ReusingMemoryviewSyncStream(payloads)
    )
    assert req_mv.read() == expected
    assert type(req_mv.content) is bytes

    # Async bytearray & memoryview (asyncio + trio)
    areq_ba = httpx.Request(
        "POST", "https://example.test/", stream=_ReusingBytearrayAsyncStream(payloads)
    )
    assert await areq_ba.aread() == expected
    assert type(areq_ba.content) is bytes

    areq_mv = httpx.Request(
        "POST", "https://example.test/", stream=_ReusingMemoryviewAsyncStream(payloads)
    )
    assert await areq_mv.aread() == expected
    assert type(areq_mv.content) is bytes

    # Single-chunk buffer mutated after read must not corrupt cached _content
    single_sync = _ReusingBytearraySyncStream([b"ONLY"])
    req_one = httpx.Request("POST", "https://example.test/", stream=single_sync)
    assert req_one.read() == b"ONLY"
    single_sync.buf[:] = b"XXXX"
    assert req_one.content == b"ONLY"

    single_async = _ReusingBytearrayAsyncStream([b"ONLY"])
    areq_one = httpx.Request("POST", "https://example.test/", stream=single_async)
    assert await areq_one.aread() == b"ONLY"
    single_async.buf[:] = b"XXXX"
    assert areq_one.content == b"ONLY"


@pytest.mark.anyio
async def test_pr36b_response_read_and_streaming_snapshot_mutable_buffers() -> None:
    payloads = [b"AAAA", b"BBBB"]
    expected = b"AAAABBBB"
    gzipped = gzip.compress(expected)
    gz_mid = len(gzipped) // 2
    gz_payloads = [gzipped[:gz_mid], gzipped[gz_mid:]]

    for sync_cls, async_cls in [
        (_ReusingBytearraySyncStream, _ReusingBytearrayAsyncStream),
        (_ReusingMemoryviewSyncStream, _ReusingMemoryviewAsyncStream),
    ]:
        # 1. Response.read() / aread() — IdentityDecoder, MultiDecoder(identity), gzip
        r_id = httpx.Response(200, stream=sync_cls(payloads))
        assert r_id.read() == expected
        assert type(r_id.content) is bytes

        ar_id = httpx.Response(200, stream=async_cls(payloads))
        assert await ar_id.aread() == expected
        assert type(ar_id.content) is bytes

        r_multi = httpx.Response(
            200,
            headers={"Content-Encoding": "identity, identity"},
            stream=sync_cls(payloads),
        )
        assert r_multi.read() == expected
        assert type(r_multi.content) is bytes

        ar_multi = httpx.Response(
            200,
            headers={"Content-Encoding": "identity, identity"},
            stream=async_cls(payloads),
        )
        assert await ar_multi.aread() == expected
        assert type(ar_multi.content) is bytes

        r_gz = httpx.Response(
            200,
            headers={"Content-Encoding": "gzip"},
            stream=sync_cls(gz_payloads),
        )
        assert r_gz.read() == expected
        assert type(r_gz.content) is bytes

        ar_gz = httpx.Response(
            200,
            headers={"Content-Encoding": "gzip"},
            stream=async_cls(gz_payloads),
        )
        assert await ar_gz.aread() == expected
        assert type(ar_gz.content) is bytes

        # 2. iter_bytes / aiter_bytes (chunk_size=None and chunk_size=4)
        for chunk_size in (None, 4):
            rb = httpx.Response(200, stream=sync_cls(payloads))
            sync_chunks = list(rb.iter_bytes(chunk_size=chunk_size))
            assert all(type(c) is bytes for c in sync_chunks)
            assert b"".join(sync_chunks) == expected

            arb = httpx.Response(200, stream=async_cls(payloads))
            async_chunks = [c async for c in arb.aiter_bytes(chunk_size=chunk_size)]
            assert all(type(c) is bytes for c in async_chunks)
            assert b"".join(async_chunks) == expected

        # 3. iter_raw / aiter_raw (chunk_size=None and chunk_size=4)
        for chunk_size in (None, 4):
            rr = httpx.Response(200, stream=sync_cls(payloads))
            raw_sync = list(rr.iter_raw(chunk_size=chunk_size))
            assert all(type(c) is bytes for c in raw_sync)
            assert b"".join(raw_sync) == expected

            arr = httpx.Response(200, stream=async_cls(payloads))
            raw_async = [c async for c in arr.aiter_raw(chunk_size=chunk_size)]
            assert all(type(c) is bytes for c in raw_async)
            assert b"".join(raw_async) == expected

    # Single-chunk Response.read()/aread() mutated afterwards stays intact
    s1 = _ReusingBytearraySyncStream([b"SOLO"])
    r1 = httpx.Response(200, stream=s1)
    assert r1.read() == b"SOLO"
    s1.buf[:] = b"ZZZZ"
    assert r1.content == b"SOLO"

    as1 = _ReusingBytearrayAsyncStream([b"SOLO"])
    ar1 = httpx.Response(200, stream=as1)
    assert await ar1.aread() == b"SOLO"
    as1.buf[:] = b"ZZZZ"
    assert ar1.content == b"SOLO"


@pytest.mark.anyio
async def test_pr36b_bytes_subclass_and_invalid_chunks_raise_typeerror() -> None:
    # 1. bytes subclass normalized cleanly to exact bytes across all sync/async paths
    sub_chunks = [_BytesSubclass(b"AA"), _BytesSubclass(b"BB")]

    req_s = httpx.Request(
        "POST", "https://example.test/", stream=_StaticSyncStream(sub_chunks)
    )
    assert req_s.read() == b"AABB"
    assert type(req_s.content) is bytes

    req_a = httpx.Request(
        "POST", "https://example.test/", stream=_StaticAsyncStream(sub_chunks)
    )
    assert await req_a.aread() == b"AABB"
    assert type(req_a.content) is bytes

    rs_read = httpx.Response(200, stream=_StaticSyncStream([_BytesSubclass(b"ONE")]))
    assert rs_read.read() == b"ONE"
    assert type(rs_read.content) is bytes

    ra_read = httpx.Response(200, stream=_StaticAsyncStream([_BytesSubclass(b"ONE")]))
    assert await ra_read.aread() == b"ONE"
    assert type(ra_read.content) is bytes

    rs_ib = httpx.Response(200, stream=_StaticSyncStream(sub_chunks))
    ib_chunks = list(rs_ib.iter_bytes())
    assert ib_chunks == [b"AA", b"BB"]
    assert all(type(c) is bytes for c in ib_chunks)

    ra_ib = httpx.Response(200, stream=_StaticAsyncStream(sub_chunks))
    aib_chunks = [c async for c in ra_ib.aiter_bytes()]
    assert aib_chunks == [b"AA", b"BB"]
    assert all(type(c) is bytes for c in aib_chunks)

    rs_ir = httpx.Response(200, stream=_StaticSyncStream(sub_chunks))
    ir_chunks = list(rs_ir.iter_raw())
    assert ir_chunks == [b"AA", b"BB"]
    assert all(type(c) is bytes for c in ir_chunks)

    ra_ir = httpx.Response(200, stream=_StaticAsyncStream(sub_chunks))
    air_chunks = [c async for c in ra_ir.aiter_raw()]
    assert air_chunks == [b"AA", b"BB"]
    assert all(type(c) is bytes for c in air_chunks)

    # 2. Invalid non-bytes chunks (int 5 must NEVER turn into b"\x00" * 5!)
    for bad in (5, "not-bytes"):
        with pytest.raises(TypeError):
            httpx.Request(
                "POST", "https://example.test/", stream=_StaticSyncStream([bad])
            ).read()

        with pytest.raises(TypeError):
            await httpx.Request(
                "POST", "https://example.test/", stream=_StaticAsyncStream([bad])
            ).aread()

        with pytest.raises(TypeError):
            httpx.Response(200, stream=_StaticSyncStream([bad])).read()

        with pytest.raises(TypeError):
            await httpx.Response(200, stream=_StaticAsyncStream([bad])).aread()

        with pytest.raises(TypeError):
            list(httpx.Response(200, stream=_StaticSyncStream([bad])).iter_bytes())

        with pytest.raises(TypeError):
            _ = [
                c
                async for c in httpx.Response(
                    200, stream=_StaticAsyncStream([bad])
                ).aiter_bytes()
            ]

        with pytest.raises(TypeError):
            list(httpx.Response(200, stream=_StaticSyncStream([bad])).iter_raw())

        with pytest.raises(TypeError):
            _ = [
                c
                async for c in httpx.Response(
                    200, stream=_StaticAsyncStream([bad])
                ).aiter_raw()
            ]
