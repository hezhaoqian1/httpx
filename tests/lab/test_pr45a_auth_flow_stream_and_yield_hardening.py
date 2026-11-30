from __future__ import annotations

import gc
import io
import typing
import warnings

import pytest

import httpx


class _TrackedSyncStream(httpx.SyncByteStream):
    def __init__(self, payload: bytes = b"body") -> None:
        self.payload = payload
        self.closed = 0

    def __iter__(self) -> typing.Iterator[bytes]:
        yield self.payload

    def close(self) -> None:
        self.closed += 1


class _TrackedAsyncStream(httpx.AsyncByteStream):
    def __init__(self, payload: bytes = b"body") -> None:
        self.payload = payload
        self.closed = 0

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        yield self.payload

    async def aclose(self) -> None:
        self.closed += 1


def test_pr45a_sync_auth_first_yield_replacement_closes_initial_stream() -> None:
    # 1. Transport error on token request closes both token stream and initial stream
    token_stream = _TrackedSyncStream(b"tok")
    init_stream = _TrackedSyncStream(b"payload")

    class _OAuthTransportError(httpx.Auth):
        def auth_flow(
            self, request: httpx.Request
        ) -> typing.Generator[httpx.Request, httpx.Response, None]:
            yield httpx.Request(
                "POST", "https://auth.example/token", stream=token_stream
            )
            yield request  # pragma: no cover

    def fail_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=request)

    with httpx.Client(
        transport=httpx.MockTransport(fail_handler),
        auth=_OAuthTransportError(),
        trust_env=False,
    ) as client:
        with pytest.raises(httpx.ConnectError):
            client.post("https://api.example/upload", content=init_stream)
    assert token_stream.closed == 1
    assert init_stream.closed == 1

    # 2. Normal StopIteration when auth aborts after token 403 closes initial stream
    init_stream_abort = _TrackedSyncStream(b"payload")

    class _OAuthAbortOn403(httpx.Auth):
        def auth_flow(
            self, request: httpx.Request
        ) -> typing.Generator[httpx.Request, httpx.Response, None]:
            token_resp = yield httpx.Request("POST", "https://auth.example/token")
            if token_resp.status_code == 403:
                return
            yield request  # pragma: no cover

    with httpx.Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(403, text="denied")),
        auth=_OAuthAbortOn403(),
        trust_env=False,
    ) as client:
        resp = client.post("https://api.example/upload", content=init_stream_abort)
    assert resp.status_code == 403
    assert init_stream_abort.closed == 1

    # 3. auth_flow.close() error on StopIteration still closes initial stream
    init_stream_close_err = _TrackedSyncStream(b"payload")

    class _OAuthCloseError(httpx.Auth):
        def auth_flow(
            self, request: httpx.Request
        ) -> typing.Generator[httpx.Request, httpx.Response, None]:
            try:
                yield httpx.Request("GET", "https://auth.example/token")
            finally:
                raise RuntimeError("close failed")

    with httpx.Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, text="tok")),
        auth=_OAuthCloseError(),
        trust_env=False,
    ) as client:
        with pytest.raises(RuntimeError, match="close failed"):
            client.post("https://api.example/upload", content=init_stream_close_err)
    assert init_stream_close_err.closed == 1

    # 4. Normal 2-step OAuth flow dispatches initial_request cleanly on hop 2
    init_stream_ok = _TrackedSyncStream(b"secret-body")
    seen_bodies: list[bytes] = []

    class _OAuthSuccess(httpx.Auth):
        def auth_flow(
            self, request: httpx.Request
        ) -> typing.Generator[httpx.Request, httpx.Response, None]:
            token_resp = yield httpx.Request("POST", "https://auth.example/token")
            request.headers["Authorization"] = f"Bearer {token_resp.text}"
            yield request

    def oauth_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "auth.example":
            return httpx.Response(200, text="tok123")
        seen_bodies.append(request.read())
        assert request.headers["Authorization"] == "Bearer tok123"
        return httpx.Response(200, text="done")

    with httpx.Client(
        transport=httpx.MockTransport(oauth_handler),
        auth=_OAuthSuccess(),
        trust_env=False,
    ) as client:
        ok_resp = client.post("https://api.example/upload", content=init_stream_ok)
    assert ok_resp.status_code == 200
    assert seen_bodies == [b"secret-body"]

    # 5. FunctionAuth returning a brand-new Request closes replaced initial stream,
    #    while preserving caller-owned io.BytesIO
    replaced_stream = _TrackedSyncStream(b"old")
    caller_bio = io.BytesIO(b"keep-open")

    def replace_req(request: httpx.Request) -> httpx.Request:
        return httpx.Request("POST", request.url, content=b"new")

    with httpx.Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, text="ok")),
        auth=httpx.FunctionAuth(replace_req),
        trust_env=False,
    ) as client:
        assert (
            client.post("https://api.example/r", content=replaced_stream).status_code
            == 200
        )
        assert (
            client.post("https://api.example/r", content=caller_bio).status_code == 200
        )
    assert replaced_stream.closed == 1
    assert not caller_bio.closed


def test_pr45a_sync_auth_non_request_and_coroutine_yield_rejected() -> None:
    async def async_fn(request: httpx.Request) -> httpx.Request:
        return request  # pragma: no cover

    class _YieldNoneFirst(httpx.Auth):
        def auth_flow(
            self, request: httpx.Request
        ) -> typing.Generator[httpx.Request, httpx.Response, None]:
            yield typing.cast(httpx.Request, None)

    class _YieldBadSecond(httpx.Auth):
        def __init__(self, bad: object) -> None:
            self._bad = bad

        def auth_flow(
            self, request: httpx.Request
        ) -> typing.Generator[httpx.Request, httpx.Response, None]:
            yield request
            yield typing.cast(httpx.Request, self._bad)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", RuntimeWarning)

        # 1st yield: coroutine from FunctionAuth(async_fn)
        s1 = _TrackedSyncStream()
        with httpx.Client(
            transport=httpx.MockTransport(lambda req: httpx.Response(200)),
            auth=httpx.FunctionAuth(typing.cast(typing.Any, async_fn)),
            trust_env=False,
        ) as client:
            with pytest.raises(TypeError, match="Auth flow must yield a Request"):
                client.post("https://api.example/1", content=s1)
        assert s1.closed == 1

        # 1st yield: None
        s2 = _TrackedSyncStream()
        with httpx.Client(
            transport=httpx.MockTransport(lambda req: httpx.Response(200)),
            auth=_YieldNoneFirst(),
            trust_env=False,
        ) as client:
            with pytest.raises(TypeError, match="Auth flow must yield a Request"):
                client.post("https://api.example/2", content=s2)
        assert s2.closed == 1

        # 2nd yield: None and coroutine
        for bad in (None, async_fn(httpx.Request("GET", "https://api.example/c"))):
            s3 = _TrackedSyncStream()
            with httpx.Client(
                transport=httpx.MockTransport(lambda req: httpx.Response(401)),
                auth=_YieldBadSecond(bad),
                trust_env=False,
            ) as client:
                with pytest.raises(TypeError, match="Auth flow must yield a Request"):
                    client.post("https://api.example/3", content=s3)
            assert s3.closed == 1

        gc.collect()
    assert not [w for w in caught if issubclass(w.category, RuntimeWarning)]


@pytest.mark.anyio
async def test_pr45a_async_auth_first_yield_and_non_request_parity() -> None:
    # 1. Transport error on token request closes both token stream and initial stream
    token_stream = _TrackedAsyncStream(b"tok")
    init_stream = _TrackedAsyncStream(b"payload")

    class _AsyncOAuthTransportError(httpx.Auth):
        async def async_auth_flow(
            self, request: httpx.Request
        ) -> typing.AsyncGenerator[httpx.Request, httpx.Response]:
            yield httpx.Request(
                "POST", "https://auth.example/token", stream=token_stream
            )
            yield request  # pragma: no cover

    def fail_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=request)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(fail_handler),
        auth=_AsyncOAuthTransportError(),
        trust_env=False,
    ) as client:
        with pytest.raises(httpx.ConnectError):
            await client.post("https://api.example/upload", content=init_stream)
    assert token_stream.closed == 1
    assert init_stream.closed == 1

    # 2. Normal StopAsyncIteration closes replaced initial stream
    init_stream_abort = _TrackedAsyncStream(b"payload")

    class _AsyncOAuthAbort(httpx.Auth):
        async def async_auth_flow(
            self, request: httpx.Request
        ) -> typing.AsyncGenerator[httpx.Request, httpx.Response]:
            token_resp = yield httpx.Request("POST", "https://auth.example/token")
            if token_resp.status_code == 403:
                return
            yield request  # pragma: no cover

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(403, text="denied")),
        auth=_AsyncOAuthAbort(),
        trust_env=False,
    ) as client:
        resp = await client.post(
            "https://api.example/upload", content=init_stream_abort
        )
    assert resp.status_code == 403
    assert init_stream_abort.closed == 1

    # 3. auth_flow.aclose() error still closes initial stream
    init_stream_close_err = _TrackedAsyncStream(b"payload")

    class _AsyncOAuthCloseError(httpx.Auth):
        async def async_auth_flow(
            self, request: httpx.Request
        ) -> typing.AsyncGenerator[httpx.Request, httpx.Response]:
            try:
                yield httpx.Request("GET", "https://auth.example/token")
            finally:
                raise RuntimeError("aclose failed")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, text="tok")),
        auth=_AsyncOAuthCloseError(),
        trust_env=False,
    ) as client:
        with pytest.raises(RuntimeError, match="aclose failed"):
            await client.post(
                "https://api.example/upload", content=init_stream_close_err
            )
    assert init_stream_close_err.closed == 1

    # 4. Normal 2-step async OAuth dispatches initial_request cleanly on hop 2
    init_stream_ok = _TrackedAsyncStream(b"async-secret")
    seen_bodies: list[bytes] = []

    class _AsyncOAuthSuccess(httpx.Auth):
        async def async_auth_flow(
            self, request: httpx.Request
        ) -> typing.AsyncGenerator[httpx.Request, httpx.Response]:
            token_resp = yield httpx.Request("POST", "https://auth.example/token")
            request.headers["Authorization"] = f"Bearer {token_resp.text}"
            yield request

    async def oauth_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "auth.example":
            return httpx.Response(200, text="tok456")
        seen_bodies.append(await request.aread())
        assert request.headers["Authorization"] == "Bearer tok456"
        return httpx.Response(200, text="done")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(oauth_handler),
        auth=_AsyncOAuthSuccess(),
        trust_env=False,
    ) as client:
        ok_resp = await client.post(
            "https://api.example/upload", content=init_stream_ok
        )
    assert ok_resp.status_code == 200
    assert seen_bodies == [b"async-secret"]

    # 5. Non-Request & coroutine yields on 1st and 2nd yield raise TypeError cleanly
    async def async_fn(request: httpx.Request) -> httpx.Request:
        return request  # pragma: no cover

    class _AsyncYieldBadSecond(httpx.Auth):
        def __init__(self, bad: object) -> None:
            self._bad = bad

        async def async_auth_flow(
            self, request: httpx.Request
        ) -> typing.AsyncGenerator[httpx.Request, httpx.Response]:
            yield request
            yield typing.cast(httpx.Request, self._bad)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", RuntimeWarning)

        s1 = _TrackedAsyncStream()
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda req: httpx.Response(200)),
            auth=httpx.FunctionAuth(typing.cast(typing.Any, async_fn)),
            trust_env=False,
        ) as client:
            with pytest.raises(TypeError, match="Auth flow must yield a Request"):
                await client.post("https://api.example/1", content=s1)
        assert s1.closed == 1

        for bad in (None, async_fn(httpx.Request("GET", "https://api.example/c"))):
            s2 = _TrackedAsyncStream()
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(lambda req: httpx.Response(401)),
                auth=_AsyncYieldBadSecond(bad),
                trust_env=False,
            ) as client:
                with pytest.raises(TypeError, match="Auth flow must yield a Request"):
                    await client.post("https://api.example/2", content=s2)
            assert s2.closed == 1

        gc.collect()
    assert not [w for w in caught if issubclass(w.category, RuntimeWarning)]
