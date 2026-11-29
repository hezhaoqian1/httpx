from __future__ import annotations

import io
import typing

import anyio
import pytest

import httpx
from httpx._content import (
    AsyncIteratorByteStream,
    ByteStream,
    IteratorByteStream,
    encode_content,
)

if typing.TYPE_CHECKING:  # pragma: no cover
    from _typeshed.wsgi import StartResponse, WSGIEnvironment

_ASGIMessage = typing.MutableMapping[str, typing.Any]
_ASGIReceive = typing.Callable[[], typing.Awaitable[_ASGIMessage]]
_ASGISend = typing.Callable[[_ASGIMessage], typing.Awaitable[None]]


class _TrackedSyncStream(httpx.SyncByteStream):
    def __init__(self, chunks: tuple[bytes, ...] = (b"hello-", b"sync")) -> None:
        self._chunks = chunks
        self.close_count = 0
        self.iter_count = 0

    def __iter__(self) -> typing.Iterator[bytes]:
        self.iter_count += 1
        for chunk in self._chunks:
            yield chunk

    def close(self) -> None:
        self.close_count += 1


class _TrackedAsyncStream(httpx.AsyncByteStream):
    def __init__(
        self,
        chunks: tuple[bytes, ...] = (b"hello-", b"async"),
        *,
        checkpoint_on_aclose: bool = False,
    ) -> None:
        self._chunks = chunks
        self._checkpoint_on_aclose = checkpoint_on_aclose
        self.close_count = 0
        self.iter_count = 0

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        self.iter_count += 1
        for chunk in self._chunks:
            yield chunk

    async def aclose(self) -> None:
        if self._checkpoint_on_aclose:
            await anyio.lowlevel.checkpoint()
        self.close_count += 1


class _SelfIterableAsyncStream(httpx.AsyncByteStream):
    def __init__(self, chunks: tuple[bytes, ...] = (b"self-", b"async")) -> None:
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


class _FileLikeSyncStream(httpx.SyncByteStream):
    def __init__(self, payload: bytes) -> None:
        self._buf = io.BytesIO(payload)
        self.close_count = 0

    def tell(self) -> int:
        return self._buf.tell()

    def seek(self, offset: int, whence: int = 0) -> int:
        return self._buf.seek(offset, whence)

    def __iter__(self) -> typing.Iterator[bytes]:
        self._buf.seek(0)
        yield self._buf.read()

    def close(self) -> None:
        self.close_count += 1
        self._buf.close()


class _DualTrackedStream(httpx.SyncByteStream, httpx.AsyncByteStream):
    def __init__(self, payload: bytes = b"dual") -> None:
        self._payload = payload
        self.sync_closes = 0
        self.async_closes = 0

    def __iter__(self) -> typing.Iterator[bytes]:
        yield self._payload

    def close(self) -> None:
        self.sync_closes += 1

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        yield self._payload

    async def aclose(self) -> None:
        self.async_closes += 1


@pytest.mark.anyio
async def test_pr28a_encode_content_passes_through_bytestreams_without_wrapping() -> (
    None
):
    sync_s = _TrackedSyncStream()
    headers_s, stream_s = encode_content(sync_s)
    assert stream_s is sync_s
    assert headers_s == {"Transfer-Encoding": "chunked"}

    async_s = _TrackedAsyncStream()
    headers_a, stream_a = encode_content(async_s)
    assert stream_a is async_s
    assert headers_a == {"Transfer-Encoding": "chunked"}

    file_s = _FileLikeSyncStream(b"12345")
    headers_f, stream_f = encode_content(file_s)
    assert stream_f is file_s
    assert headers_f == {"Content-Length": "5"}

    dual_s = _DualTrackedStream()
    headers_d, stream_d = encode_content(dual_s)
    assert stream_d is dual_s
    assert headers_d == {"Transfer-Encoding": "chunked"}
    assert b"".join(dual_s) == b"dual"
    assert b"".join([c async for c in dual_s]) == b"dual"
    dual_s.close()
    await dual_s.aclose()
    assert (dual_s.sync_closes, dual_s.async_closes) == (1, 1)

    # Existing IteratorByteStream / AsyncIteratorByteStream are not double-wrapped
    ibs = IteratorByteStream([b"x"])
    _, stream_ibs = encode_content(ibs)
    assert stream_ibs is ibs

    async def _agen() -> typing.AsyncIterator[bytes]:
        yield b"y"  # pragma: no cover

    aibs = AsyncIteratorByteStream(_agen())
    _, stream_aibs = encode_content(aibs)
    assert stream_aibs is aibs
    await aibs.aclose()

    # ByteStream preserves Content-Length vs empty headers
    bs_full = ByteStream(b"abc")
    h_full, s_full = encode_content(bs_full)
    assert s_full is bs_full and h_full == {"Content-Length": "3"}
    bs_empty = ByteStream(b"")
    h_empty, s_empty = encode_content(bs_empty)
    assert s_empty is bs_empty and h_empty == {}


@pytest.mark.anyio
async def test_pr28a_request_and_response_close_custom_bytestreams_parity() -> None:
    # 1. Request.read() / Request.aread()
    req_sync_s = _TrackedSyncStream((b"req-", b"sync"))
    req_sync = httpx.Request("POST", "https://example.test/req", content=req_sync_s)
    assert req_sync.stream is req_sync_s
    assert req_sync.read() == b"req-sync"
    assert req_sync_s.close_count == 1

    req_file_s = _FileLikeSyncStream(b"sized-body")
    req_file = httpx.Request("POST", "https://example.test/file", content=req_file_s)
    assert req_file.headers["Content-Length"] == "10"
    assert req_file.read() == b"sized-body"
    assert req_file_s.close_count == 1

    req_async_s = _TrackedAsyncStream((b"req-", b"async"))
    req_async = httpx.Request("POST", "https://example.test/req", content=req_async_s)
    assert req_async.stream is req_async_s
    assert await req_async.aread() == b"req-async"
    assert req_async_s.close_count == 1

    # 2. Response.close()/read() and Response.aclose()/aread()
    resp_sync_close = _TrackedSyncStream((b"a", b"b"))
    r_sc = httpx.Response(200, content=resp_sync_close)
    assert r_sc.stream is resp_sync_close
    r_sc.close()
    assert resp_sync_close.close_count == 1

    resp_sync_read = _TrackedSyncStream((b"resp-", b"sync"))
    r_sr = httpx.Response(200, content=resp_sync_read)
    assert r_sr.read() == b"resp-sync"
    assert resp_sync_read.close_count == 1

    resp_async_close = _TrackedAsyncStream((b"a", b"b"))
    r_ac = httpx.Response(200, content=resp_async_close)
    assert r_ac.stream is resp_async_close
    await r_ac.aclose()
    assert resp_async_close.close_count == 1

    resp_async_read = _TrackedAsyncStream((b"resp-", b"async"))
    r_ar = httpx.Response(200, content=resp_async_read)
    assert await r_ar.aread() == b"resp-async"
    assert resp_async_read.close_count == 1


@pytest.mark.anyio
async def test_pr28a_client_upload_error_redirect_and_polarity_parity() -> None:
    # 1. Normal upload: WSGITransport (sync) & ASGITransport (async)
    def _wsgi_echo(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        body = environ["wsgi.input"].read()
        start_response("200 OK", [("Content-Type", "application/octet-stream")])
        return [body]

    async def _asgi_echo(
        scope: _ASGIMessage, receive: _ASGIReceive, send: _ASGISend
    ) -> None:
        parts: list[bytes] = []
        while True:
            msg = await receive()
            parts.append(msg.get("body", b""))
            if not msg.get("more_body", False):
                break
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"".join(parts)})

    wsgi_stream = _TrackedSyncStream((b"wsgi-", b"ok"))
    with httpx.Client(
        transport=httpx.WSGITransport(app=_wsgi_echo), trust_env=False
    ) as sc:
        r_wsgi = sc.post("http://wsgi.test/echo", content=wsgi_stream)
    assert r_wsgi.status_code == 200
    assert r_wsgi.content == b"wsgi-ok"
    assert wsgi_stream.close_count == 1

    asgi_self_stream = _SelfIterableAsyncStream((b"asgi-", b"ok"))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_asgi_echo), trust_env=False
    ) as ac:
        r_asgi = await ac.post("http://asgi.test/echo", content=asgi_self_stream)
    assert r_asgi.status_code == 200
    assert r_asgi.content == b"asgi-ok"
    assert asgi_self_stream.close_count == 1

    # 2. Mid-upload transport error MUST close custom SyncByteStream & AsyncByteStream
    class _FailingSyncTransport(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            assert isinstance(request.stream, httpx.SyncByteStream)
            it = iter(request.stream)
            assert next(it) == b"part1"
            raise httpx.WriteError("sync-mid-upload-boom")

    class _FailingAsyncTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            assert isinstance(request.stream, httpx.AsyncByteStream)
            ait = aiter(request.stream)
            assert await anext(ait) == b"part1"
            raise httpx.WriteError("async-mid-upload-boom")

    err_sync = _TrackedSyncStream((b"part1", b"part2"))
    with httpx.Client(transport=_FailingSyncTransport(), trust_env=False) as sc:
        with pytest.raises(httpx.WriteError, match="sync-mid-upload-boom"):
            sc.post("https://example.test/fail", content=err_sync)
    assert err_sync.close_count == 1

    err_async = _TrackedAsyncStream((b"part1", b"part2"))
    async with httpx.AsyncClient(
        transport=_FailingAsyncTransport(), trust_env=False
    ) as ac:
        with pytest.raises(httpx.WriteError, match="async-mid-upload-boom"):
            await ac.post("https://example.test/fail", content=err_async)
    assert err_async.close_count == 1

    # 3. 307 redirect replays replayable custom stream cleanly, and closes on loop error
    class _RedirectSyncTransport(httpx.BaseTransport):
        def __init__(self, *, loop_forever: bool = False) -> None:
            self._loop_forever = loop_forever

        def handle_request(self, request: httpx.Request) -> httpx.Response:
            assert isinstance(request.stream, httpx.SyncByteStream)
            body = b"".join(request.stream)
            if self._loop_forever or request.url.path == "/step1":
                return httpx.Response(307, headers={"Location": "/step2"})
            return httpx.Response(200, content=body)

    class _RedirectAsyncTransport(httpx.AsyncBaseTransport):
        def __init__(self, *, loop_forever: bool = False) -> None:
            self._loop_forever = loop_forever

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            assert isinstance(request.stream, httpx.AsyncByteStream)
            body = b"".join([c async for c in request.stream])
            if self._loop_forever or request.url.path == "/step1":
                return httpx.Response(307, headers={"Location": "/step2"})
            return httpx.Response(200, content=body)

    replay_sync = _TrackedSyncStream((b"re", b"play"))
    with httpx.Client(
        transport=_RedirectSyncTransport(), follow_redirects=True, trust_env=False
    ) as sc:
        rs = sc.post("https://example.test/step1", content=replay_sync)
    assert (rs.status_code, rs.content, replay_sync.iter_count) == (200, b"replay", 2)

    loop_sync = _TrackedSyncStream((b"loop",))
    with httpx.Client(
        transport=_RedirectSyncTransport(loop_forever=True),
        follow_redirects=True,
        max_redirects=1,
        trust_env=False,
    ) as sc:
        with pytest.raises(httpx.TooManyRedirects):
            sc.post("https://example.test/step1", content=loop_sync)
    assert loop_sync.close_count == 1

    replay_async = _TrackedAsyncStream((b"re", b"play"))
    async with httpx.AsyncClient(
        transport=_RedirectAsyncTransport(), follow_redirects=True, trust_env=False
    ) as ac:
        ra = await ac.post("https://example.test/step1", content=replay_async)
    assert (ra.status_code, ra.content, replay_async.iter_count) == (200, b"replay", 2)

    loop_async = _TrackedAsyncStream((b"loop",))
    async with httpx.AsyncClient(
        transport=_RedirectAsyncTransport(loop_forever=True),
        follow_redirects=True,
        max_redirects=1,
        trust_env=False,
    ) as ac:
        with pytest.raises(httpx.TooManyRedirects):
            await ac.post("https://example.test/step1", content=loop_async)
    assert loop_async.close_count == 1

    # 4. Wrong stream polarity raises exact RuntimeError
    with httpx.Client(
        transport=httpx.MockTransport(lambda _r: httpx.Response(200)), trust_env=False
    ) as sc:
        with pytest.raises(
            RuntimeError,
            match="Attempted to send an async request with a sync Client instance",
        ):
            sc.post("https://example.test/wrong", content=_TrackedAsyncStream())

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _r: httpx.Response(200)), trust_env=False
    ) as ac:
        with pytest.raises(
            RuntimeError,
            match="Attempted to send a sync request with an AsyncClient instance",
        ):
            await ac.post("https://example.test/wrong", content=_TrackedSyncStream())


@pytest.mark.anyio
async def test_pr28a_direct_iterator_wrapper_delegates_close_idempotently() -> None:
    # 1. Sync IteratorByteStream(custom_sync) delegates close() once, preserves BytesIO
    s1 = _TrackedSyncStream((b"a", b"b"))
    w1 = IteratorByteStream(s1)
    it1 = iter(w1)
    assert next(it1) == b"a"
    w1.close()
    w1.close()
    assert s1.close_count == 1

    bio = io.BytesIO(b"caller-owned")
    w_bio = IteratorByteStream(bio)
    assert list(w_bio) == [b"caller-owned"]
    w_bio.close()
    assert bio.closed is False

    # 2. Async AsyncIteratorByteStream(custom_async) delegates aclose() once & shields
    a1 = _TrackedAsyncStream((b"a", b"b"), checkpoint_on_aclose=True)
    aw1 = AsyncIteratorByteStream(a1)
    ait1 = aiter(aw1)
    assert await anext(ait1) == b"a"
    with anyio.CancelScope() as scope:
        scope.cancel()
        await aw1.aclose()
    await aw1.aclose()
    assert a1.close_count == 1
