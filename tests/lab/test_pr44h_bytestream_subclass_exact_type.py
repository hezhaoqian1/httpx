from __future__ import annotations

import typing

import pytest

import httpx


class _DynamicByteStream(httpx.ByteStream):
    """ByteStream subclass whose streamed payload differs from super().__init__."""

    def __init__(self, chunks: list[bytes]) -> None:
        super().__init__(b"x")
        self._chunks = chunks
        self.close_count = 0
        self.aclose_count = 0

    def __iter__(self) -> typing.Iterator[bytes]:
        yield from self._chunks

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk

    def close(self) -> None:
        self.close_count += 1

    async def aclose(self) -> None:
        self.aclose_count += 1


class _NoSuperInitByteStream(httpx.ByteStream):
    """ByteStream subclass that does not call super().__init__ (no `_stream`)."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks
        self.close_count = 0
        self.aclose_count = 0

    def __iter__(self) -> typing.Iterator[bytes]:
        yield from self._chunks

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk

    def close(self) -> None:
        self.close_count += 1

    async def aclose(self) -> None:
        self.aclose_count += 1


class _AsyncOnlyByteStream(httpx.ByteStream):
    """ByteStream subclass usable only asynchronously (no sync __iter__)."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks
        self.aclose_count = 0

    def __iter__(self) -> typing.Iterator[bytes]:
        raise RuntimeError("sync iteration not supported")  # pragma: no cover

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk

    async def aclose(self) -> None:
        self.aclose_count += 1


@pytest.mark.anyio
async def test_pr44h_request_bytestream_subclass_headers_and_client_parity() -> None:
    chunks = [b"hello-", b"dynamic-", b"world"]
    expected = b"".join(chunks)

    for factory in (_DynamicByteStream, _NoSuperInitByteStream):
        sub_sync = factory(chunks)
        req_sync = httpx.Request(
            "POST", "https://example.test/upload", content=sub_sync
        )
        assert req_sync.headers.get("Transfer-Encoding") == "chunked"
        assert "Content-Length" not in req_sync.headers
        assert req_sync.stream is sub_sync
        with pytest.raises(httpx.RequestNotRead):
            _ = req_sync.content

        def sync_handler(request: httpx.Request) -> httpx.Response:
            assert request.headers.get("Transfer-Encoding") == "chunked"
            assert "Content-Length" not in request.headers
            return httpx.Response(200, content=request.read())

        with httpx.Client(
            transport=httpx.MockTransport(sync_handler), trust_env=False
        ) as client:
            resp_sync = client.post(
                "https://example.test/upload", content=factory(chunks)
            )
        assert resp_sync.status_code == 200
        assert resp_sync.content == expected

        async def async_handler(request: httpx.Request) -> httpx.Response:
            assert request.headers.get("Transfer-Encoding") == "chunked"
            assert "Content-Length" not in request.headers
            return httpx.Response(200, content=await request.aread())

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(async_handler), trust_env=False
        ) as aclient:
            resp_async = await aclient.post(
                "https://example.test/upload", content=factory(chunks)
            )
        assert resp_async.status_code == 200
        assert resp_async.content == expected


@pytest.mark.anyio
async def test_pr44h_response_bytestream_subclass_remains_streaming() -> None:
    chunks = [b"chunk-1-", b"chunk-2"]
    expected = b"".join(chunks)

    # Sync read() & iter_bytes() on Dynamic & NoSuperInit ByteStream subclasses
    for factory in (_DynamicByteStream, _NoSuperInitByteStream):
        s_read = factory(chunks)
        r_read = httpx.Response(200, content=s_read)
        assert r_read.headers.get("Transfer-Encoding") == "chunked"
        assert "Content-Length" not in r_read.headers
        assert r_read.is_stream_consumed is False
        assert r_read.is_closed is False
        with pytest.raises(httpx.ResponseNotRead):
            _ = r_read.content
        assert r_read.read() == expected
        assert r_read.is_stream_consumed is True
        assert r_read.is_closed is True
        assert s_read.close_count == 1

        s_iter = factory(chunks)
        r_iter = httpx.Response(200, content=s_iter)
        assert list(r_iter.iter_bytes()) == chunks
        assert r_iter.is_stream_consumed is True
        assert r_iter.is_closed is True
        assert s_iter.close_count == 1

        s_aread = factory(chunks)
        r_aread = httpx.Response(200, content=s_aread)
        assert r_aread.is_stream_consumed is False
        assert await r_aread.aread() == expected
        assert r_aread.is_stream_consumed is True
        assert r_aread.is_closed is True
        assert s_aread.aclose_count == 1

        s_aiter = factory(chunks)
        r_aiter = httpx.Response(200, content=s_aiter)
        assert [c async for c in r_aiter.aiter_bytes()] == chunks
        assert r_aiter.is_stream_consumed is True
        assert r_aiter.is_closed is True
        assert s_aiter.aclose_count == 1

    # Async-only ByteStream subclass must not crash Response.__init__() with sync read
    s_async_only = _AsyncOnlyByteStream(chunks)
    r_async_only = httpx.Response(200, content=s_async_only)
    assert r_async_only.headers.get("Transfer-Encoding") == "chunked"
    assert r_async_only.is_stream_consumed is False
    assert r_async_only.is_closed is False
    assert await r_async_only.aread() == expected
    assert r_async_only.is_closed is True
    assert s_async_only.aclose_count == 1


def test_pr44h_exact_bytestream_fast_contracts_preserved() -> None:
    non_empty = httpx.ByteStream(b"hello")
    req_ne = httpx.Request("POST", "https://example.test/", content=non_empty)
    assert req_ne.headers.get("Content-Length") == "5"
    assert "Transfer-Encoding" not in req_ne.headers
    assert req_ne.content == b"hello"
    assert req_ne.stream is non_empty

    resp_ne = httpx.Response(200, content=httpx.ByteStream(b"hello"))
    assert resp_ne.headers.get("Content-Length") == "5"
    assert resp_ne.is_stream_consumed is True
    assert resp_ne.is_closed is True
    assert resp_ne.content == b"hello"

    empty = httpx.ByteStream(b"")
    req_empty = httpx.Request("POST", "https://example.test/", content=empty)
    assert req_empty.headers.get("Content-Length") == "0"
    assert req_empty.content == b""

    resp_empty = httpx.Response(200, content=httpx.ByteStream(b""))
    assert "Content-Length" not in resp_empty.headers
    assert resp_empty.is_stream_consumed is True
    assert resp_empty.is_closed is True
    assert resp_empty.content == b""
