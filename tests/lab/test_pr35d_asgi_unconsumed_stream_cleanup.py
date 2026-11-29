from __future__ import annotations

import inspect
import typing

import pytest

import httpx
from httpx._content import UnattachedStream, _DualIteratorByteStream
from httpx._multipart import MultipartStream
from httpx._transports.default import _aclose_request_stream_on_error

_ASGIMessage = typing.MutableMapping[str, typing.Any]
_ASGIReceive = typing.Callable[[], typing.Awaitable[_ASGIMessage]]
_ASGISend = typing.Callable[[_ASGIMessage], typing.Awaitable[None]]


class _GenCustomAsyncStream(httpx.AsyncByteStream):
    def __init__(self, chunks: tuple[bytes, ...]) -> None:
        self._chunks = chunks
        self.aclose_count = 0

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk

    async def aclose(self) -> None:
        self.aclose_count += 1


class _SelfCustomAsyncStream(httpx.AsyncByteStream):
    def __init__(self, chunks: tuple[bytes, ...]) -> None:
        self._chunks = list(chunks)
        self._idx = 0
        self.aclose_count = 0

    def __aiter__(self) -> _SelfCustomAsyncStream:
        return self

    async def __anext__(self) -> bytes:
        if self._idx >= len(self._chunks):
            raise StopAsyncIteration
        chunk = self._chunks[self._idx]
        self._idx += 1
        return chunk

    async def aclose(self) -> None:
        self.aclose_count += 1


async def _read_asgi_body(receive: _ASGIReceive) -> bytes:
    parts: list[bytes] = []
    while True:
        msg = await receive()
        body = msg.get("body", b"")
        if body:
            parts.append(body)
        if not msg.get("more_body", False):
            break
    return b"".join(parts)


@pytest.mark.anyio
@pytest.mark.parametrize("status", [200, 302, 400, 500])
async def test_pr35d_asgi_non_retry_skip_receive_closes_streams_and_primed_gen(
    status: int,
) -> None:
    async def _skip_receive_app(
        scope: _ASGIMessage, receive: _ASGIReceive, send: _ASGISend
    ) -> None:
        headers = [(b"location", b"/next")] if status == 302 else []
        await send(
            {"type": "http.response.start", "status": status, "headers": headers}
        )
        await send({"type": "http.response.body", "body": b"done"})

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_skip_receive_app),
        follow_redirects=False,
        trust_env=False,
    ) as client:
        # (a) Custom AsyncByteStream with generator-returning __aiter__
        gen_stream = _GenCustomAsyncStream((b"a", b"b"))
        resp_gen = await client.send(
            httpx.Request("POST", "http://asgi.test/non-retry", stream=gen_stream)
        )
        assert resp_gen.status_code == status
        assert gen_stream.aclose_count == 1

        # (b) Self-iterable custom AsyncByteStream (no double-close)
        self_stream = _SelfCustomAsyncStream((b"a", b"b"))
        resp_self = await client.send(
            httpx.Request("POST", "http://asgi.test/non-retry", stream=self_stream)
        )
        assert resp_self.status_code == status
        assert self_stream.aclose_count == 1

        # (c) Pre-started (AGEN_SUSPENDED) async generator
        closed: list[bool] = []

        async def _primed_gen() -> typing.AsyncGenerator[bytes, None]:
            try:
                yield b"first"
                yield b"second"  # pragma: no cover
            finally:
                closed.append(True)

        pgen = _primed_gen()
        assert await anext(pgen) == b"first"
        assert inspect.getasyncgenstate(pgen) == inspect.AGEN_SUSPENDED
        resp_pgen = await client.post("http://asgi.test/non-retry", content=pgen)
        assert resp_pgen.status_code == status
        assert inspect.getasyncgenstate(pgen) == inspect.AGEN_CLOSED
        assert closed == [True]


@pytest.mark.anyio
@pytest.mark.parametrize("status", [307, 308, 401, 407])
async def test_pr35d_asgi_retry_statuses_skip_receive_preserve_for_replay(
    status: int,
) -> None:
    async def _retry_then_echo_app(
        scope: _ASGIMessage, receive: _ASGIReceive, send: _ASGISend
    ) -> None:
        if scope["path"] == "/hop1":
            headers = [(b"location", b"/hop2")] if status in (307, 308) else []
            await send(
                {"type": "http.response.start", "status": status, "headers": headers}
            )
            await send({"type": "http.response.body", "body": b""})
            return
        body = await _read_asgi_body(receive)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": body})

    transport = httpx.ASGITransport(app=_retry_then_echo_app)

    # (a) Custom generator-returning AsyncByteStream preserved on hop1, replayed on hop2
    gen_stream = _GenCustomAsyncStream((b"pay", b"load"))
    req1 = httpx.Request("POST", "http://asgi.test/hop1", stream=gen_stream)
    r1 = await transport.handle_async_request(req1)
    assert r1.status_code == status
    assert gen_stream.aclose_count == 0
    r2 = await transport.handle_async_request(
        httpx.Request("POST", "http://asgi.test/hop2", stream=gen_stream)
    )
    assert r2.status_code == 200
    assert await r2.aread() == b"payload"

    # (b) Self-iterable AsyncByteStream preserved on hop1, consumed & closed on hop2
    self_stream = _SelfCustomAsyncStream((b"pay", b"load"))
    r1_s = await transport.handle_async_request(
        httpx.Request("POST", "http://asgi.test/hop1", stream=self_stream)
    )
    assert r1_s.status_code == status
    assert self_stream.aclose_count == 0
    r2_s = await transport.handle_async_request(
        httpx.Request("POST", "http://asgi.test/hop2", stream=self_stream)
    )
    assert r2_s.status_code == 200
    assert await r2_s.aread() == b"payload"
    assert self_stream.aclose_count == 1

    # (c) Pre-started (AGEN_SUSPENDED) async generator preserved on hop1, replayed hop2
    closed: list[bool] = []

    async def _primed_gen() -> typing.AsyncGenerator[bytes, None]:
        try:
            yield b"hdr"
            yield b"payload"
        finally:
            closed.append(True)

    pgen = _primed_gen()
    assert await anext(pgen) == b"hdr"
    req_p = httpx.Request("POST", "http://asgi.test/hop1", content=pgen)
    r1_p = await transport.handle_async_request(req_p)
    assert r1_p.status_code == status
    assert inspect.getasyncgenstate(pgen) == inspect.AGEN_SUSPENDED
    assert closed == []

    r2_p = await transport.handle_async_request(
        httpx.Request("POST", "http://asgi.test/hop2", stream=req_p.stream)
    )
    assert r2_p.status_code == 200
    assert await r2_p.aread() == b"payload"
    assert inspect.getasyncgenstate(pgen) == inspect.AGEN_CLOSED
    assert closed == [True]


@pytest.mark.anyio
@pytest.mark.parametrize("raise_exc", [True, False])
async def test_pr35d_asgi_app_error_still_closes_unconsumed_streams(
    raise_exc: bool,
) -> None:
    async def _boom_app(
        scope: _ASGIMessage, receive: _ASGIReceive, send: _ASGISend
    ) -> None:
        raise RuntimeError("asgi-skip-receive-boom")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_boom_app, raise_app_exceptions=raise_exc),
        trust_env=False,
    ) as client:
        gen_stream = _GenCustomAsyncStream((b"x",))
        self_stream = _SelfCustomAsyncStream((b"x",))
        closed: list[bool] = []

        async def _primed_gen() -> typing.AsyncGenerator[bytes, None]:
            try:
                yield b"first"
                yield b"second"  # pragma: no cover
            finally:
                closed.append(True)

        pgen = _primed_gen()
        assert await anext(pgen) == b"first"

        if raise_exc:
            with pytest.raises(RuntimeError, match="asgi-skip-receive-boom"):
                await client.send(
                    httpx.Request("POST", "http://asgi.test/boom", stream=gen_stream)
                )
            with pytest.raises(RuntimeError, match="asgi-skip-receive-boom"):
                await client.send(
                    httpx.Request("POST", "http://asgi.test/boom", stream=self_stream)
                )
            with pytest.raises(RuntimeError, match="asgi-skip-receive-boom"):
                await client.post("http://asgi.test/boom", content=pgen)
        else:
            r1 = await client.send(
                httpx.Request("POST", "http://asgi.test/boom", stream=gen_stream)
            )
            r2 = await client.send(
                httpx.Request("POST", "http://asgi.test/boom", stream=self_stream)
            )
            r3 = await client.post("http://asgi.test/boom", content=pgen)
            assert (r1.status_code, r2.status_code, r3.status_code) == (500, 500, 500)

        assert gen_stream.aclose_count == 1
        assert self_stream.aclose_count == 1
        assert inspect.getasyncgenstate(pgen) == inspect.AGEN_CLOSED
        assert closed == [True]


@pytest.mark.anyio
async def test_pr35d_closed_custom_stream_detached_prevents_client_double_close() -> (
    None
):
    async def _app(scope: _ASGIMessage, receive: _ASGIReceive, send: _ASGISend) -> None:
        if scope["path"].startswith("/read-"):
            await _read_asgi_body(receive)
        status = 302 if scope["path"].endswith("-302") else 200
        if scope["path"] == "/skip-307":
            status = 307
        headers = [(b"location", b"/next")] if status in (302, 307) else []
        await send(
            {"type": "http.response.start", "status": status, "headers": headers}
        )
        await send({"type": "http.response.body", "body": b"ok"})

    transport = httpx.ASGITransport(app=_app)

    # 1. Skip-receive 200 & 302 detach closed custom streams (gen & self-iterable)
    for path in ("/skip-200", "/skip-302"):
        gen_stream = _GenCustomAsyncStream((b"a",))
        req_gen = httpx.Request("POST", f"http://asgi.test{path}", stream=gen_stream)
        await transport.handle_async_request(req_gen)
        assert gen_stream.aclose_count == 1
        assert isinstance(req_gen.stream, UnattachedStream)
        await _aclose_request_stream_on_error(req_gen.stream)
        assert gen_stream.aclose_count == 1

        self_stream = _SelfCustomAsyncStream((b"a",))
        req_self = httpx.Request("POST", f"http://asgi.test{path}", stream=self_stream)
        await transport.handle_async_request(req_self)
        assert self_stream.aclose_count == 1
        assert isinstance(req_self.stream, UnattachedStream)
        await _aclose_request_stream_on_error(req_self.stream)
        assert self_stream.aclose_count == 1

    # 2. Consumed self-iterable custom stream (200 & 302) is also detached after close
    for path in ("/read-200", "/read-302"):
        self_stream = _SelfCustomAsyncStream((b"a", b"b"))
        req_self = httpx.Request("POST", f"http://asgi.test{path}", stream=self_stream)
        await transport.handle_async_request(req_self)
        assert self_stream.aclose_count == 1
        assert isinstance(req_self.stream, UnattachedStream)
        await _aclose_request_stream_on_error(req_self.stream)
        assert self_stream.aclose_count == 1

    # 3. ByteStream, 307-preserved streams, and PR-16B consumed replayable streams
    #    retain their original request.stream
    raw_stream = httpx.ByteStream(b"raw")
    req_raw = httpx.Request("POST", "http://asgi.test/skip-200", stream=raw_stream)
    await transport.handle_async_request(req_raw)
    assert req_raw.stream is raw_stream

    preserved_stream = _GenCustomAsyncStream((b"keep",))
    req_307 = httpx.Request(
        "POST", "http://asgi.test/skip-307", stream=preserved_stream
    )
    await transport.handle_async_request(req_307)
    assert preserved_stream.aclose_count == 0
    assert req_307.stream is preserved_stream

    replayable_stream = _GenCustomAsyncStream((b"replay",))
    req_read = httpx.Request(
        "POST", "http://asgi.test/read-200", stream=replayable_stream
    )
    await transport.handle_async_request(req_read)
    assert replayable_stream.aclose_count == 0
    assert req_read.stream is replayable_stream


@pytest.mark.anyio
async def test_pr35d_multipart_and_dual_iterable_preserved_on_skip_and_403() -> None:
    class _ReusableDualIterable:
        def __init__(self, chunks: tuple[bytes, ...]) -> None:
            self._chunks = chunks

        def __iter__(self) -> typing.Iterator[bytes]:
            yield from self._chunks

        async def __aiter__(self) -> typing.AsyncIterator[bytes]:
            for chunk in self._chunks:
                yield chunk

    class _RetryOn403Auth(httpx.Auth):
        def auth_flow(
            self, request: httpx.Request
        ) -> typing.Generator[httpx.Request, httpx.Response, None]:
            response = yield request
            assert response.status_code == 403
            request.headers["X-Retry"] = "1"
            yield request

    async def _app(scope: _ASGIMessage, receive: _ASGIReceive, send: _ASGISend) -> None:
        if scope["path"] == "/skip-200":
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})
            return
        hdrs = dict(scope["headers"])
        if b"x-retry" not in hdrs:
            await send({"type": "http.response.start", "status": 403, "headers": []})
            await send({"type": "http.response.body", "body": b"denied"})
            return
        body = await _read_asgi_body(receive)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": body})

    dual = _ReusableDualIterable((b"dual-", b"body"))
    assert b"".join(dual) == b"dual-body"

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_app), trust_env=False
    ) as client:
        # 1. Skip-receive 200 preserves MultipartStream & _DualIteratorByteStream
        #    so response hooks / callers can still await response.request.aread()
        r_mp = await client.post(
            "http://asgi.test/skip-200", files={"f": ("a.txt", b"payload")}
        )
        assert r_mp.status_code == 200
        assert isinstance(r_mp.request.stream, MultipartStream)
        assert b"payload" in await r_mp.request.aread()

        r_dual = await client.post("http://asgi.test/skip-200", content=dual)
        assert r_dual.status_code == 200
        assert isinstance(r_dual.request.stream, _DualIteratorByteStream)
        assert await r_dual.request.aread() == b"dual-body"

        # 2. Custom Auth retry after skip-receive 403 replays full body cleanly
        r_mp_403 = await client.post(
            "http://asgi.test/auth-403",
            files={"f": ("a.txt", b"retry-payload")},
            auth=_RetryOn403Auth(),
        )
        assert r_mp_403.status_code == 200
        assert b"retry-payload" in r_mp_403.content

        r_dual_403 = await client.post(
            "http://asgi.test/auth-403",
            content=dual,
            auth=_RetryOn403Auth(),
        )
        assert r_dual_403.status_code == 200
        assert r_dual_403.content == b"dual-body"


@pytest.mark.anyio
async def test_pr35d_301_redirect_preserves_put_stream_and_closes_post_stream() -> None:
    async def _redirect_301_app(
        scope: _ASGIMessage, receive: _ASGIReceive, send: _ASGISend
    ) -> None:
        if scope["path"] == "/hop1":
            await send(
                {
                    "type": "http.response.start",
                    "status": 301,
                    "headers": [(b"location", b"/hop2")],
                }
            )
            await send({"type": "http.response.body", "body": b""})
            return
        body = await _read_asgi_body(receive)
        method_bytes = scope["method"].encode("ascii")
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": method_bytes + b":" + body})

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_redirect_301_app),
        follow_redirects=True,
        trust_env=False,
    ) as client:
        # PUT + 301 preserves MultipartStream, custom AsyncByteStream, & primed gen
        r_put_mp = await client.put(
            "http://asgi.test/hop1", files={"f": ("a.txt", b"put-mp")}
        )
        assert r_put_mp.status_code == 200
        assert r_put_mp.content.startswith(b"PUT:")
        assert b"put-mp" in r_put_mp.content

        put_stream = _GenCustomAsyncStream((b"put-", b"gen"))
        r_put_gen = await client.send(
            httpx.Request("PUT", "http://asgi.test/hop1", stream=put_stream)
        )
        assert r_put_gen.status_code == 200
        assert r_put_gen.content == b"PUT:put-gen"
        assert put_stream.aclose_count == 0

        put_closed: list[bool] = []

        async def _put_pgen() -> typing.AsyncGenerator[bytes, None]:
            try:
                yield b"hdr"
                yield b"put-pgen"
            finally:
                put_closed.append(True)

        pgen_put = _put_pgen()
        assert await anext(pgen_put) == b"hdr"
        r_put_pgen = await client.put("http://asgi.test/hop1", content=pgen_put)
        assert r_put_pgen.status_code == 200
        assert r_put_pgen.content == b"PUT:put-pgen"
        assert inspect.getasyncgenstate(pgen_put) == inspect.AGEN_CLOSED
        assert put_closed == [True]

        # POST + 301 converts to GET, so hop-1 closes & detaches custom stream & gen
        post_stream = _GenCustomAsyncStream((b"post-", b"gen"))
        post_req = httpx.Request("POST", "http://asgi.test/hop1", stream=post_stream)
        r_post_gen = await client.send(post_req)
        assert r_post_gen.status_code == 200
        assert r_post_gen.content == b"GET:"
        assert post_stream.aclose_count == 1
        assert isinstance(post_req.stream, UnattachedStream)

        post_closed: list[bool] = []

        async def _post_pgen() -> typing.AsyncGenerator[bytes, None]:
            try:
                yield b"hdr"
                yield b"never"  # pragma: no cover
            finally:
                post_closed.append(True)

        pgen_post = _post_pgen()
        assert await anext(pgen_post) == b"hdr"
        r_post_pgen = await client.post("http://asgi.test/hop1", content=pgen_post)
        assert r_post_pgen.status_code == 200
        assert r_post_pgen.content == b"GET:"
        assert inspect.getasyncgenstate(pgen_post) == inspect.AGEN_CLOSED
        assert post_closed == [True]
