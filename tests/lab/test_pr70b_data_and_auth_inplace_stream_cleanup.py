from __future__ import annotations

import typing

import pytest

import httpx


class _TrackedSyncStream(httpx.SyncByteStream):
    def __init__(self, payload: bytes = b"sync") -> None:
        self._payload = payload
        self.closed = 0

    def __iter__(self) -> typing.Iterator[bytes]:
        yield self._payload

    def close(self) -> None:
        self.closed += 1


class _TrackedAsyncStream(httpx.AsyncByteStream):
    def __init__(self, payload: bytes = b"async") -> None:
        self._payload = payload
        self.closed = 0

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        yield self._payload

    async def aclose(self) -> None:
        self.closed += 1


@pytest.mark.anyio
async def test_pr70b_presend_error_closes_non_mapping_data_stream_with_content() -> (
    None
):
    # Bug #4: When both content (even b"") and non-Mapping data stream are passed
    # and build_request fails, both Sync and Async must close the data stream.
    s_data = _TrackedSyncStream()
    s_content = _TrackedSyncStream()
    with httpx.Client(
        transport=httpx.MockTransport(lambda r: httpx.Response(200)), trust_env=False
    ) as client:
        with pytest.raises(httpx.InvalidURL):
            client.post("https://example.com/\n", content=b"", data=s_data)  # type: ignore[arg-type]
        assert s_data.closed == 1

        # Both content and data streams closed when distinct.
        s_data2 = _TrackedSyncStream()
        with pytest.raises(httpx.InvalidURL):
            client.post("https://example.com/\n", content=s_content, data=s_data2)  # type: ignore[arg-type]
        assert s_data2.closed == 1
        assert s_content.closed == 1

        # Same stream passed to both content and data is closed strictly once.
        s_same = _TrackedSyncStream()
        with pytest.raises(httpx.InvalidURL):
            client.post("https://example.com/\n", content=s_same, data=s_same)  # type: ignore[arg-type]
        assert s_same.closed == 1

    a_data = _TrackedAsyncStream()
    a_content = _TrackedAsyncStream()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200)), trust_env=False
    ) as async_client:
        with pytest.raises(httpx.InvalidURL):
            await async_client.post("https://example.com/\n", content=b"", data=a_data)  # type: ignore[arg-type]
        assert a_data.closed == 1

        a_data2 = _TrackedAsyncStream()
        with pytest.raises(httpx.InvalidURL):
            await async_client.post(
                "https://example.com/\n",
                content=a_content,
                data=a_data2,  # type: ignore[arg-type]
            )
        assert a_data2.closed == 1
        assert a_content.closed == 1

        a_same = _TrackedAsyncStream()
        with pytest.raises(httpx.InvalidURL):
            await async_client.post(
                "https://example.com/\n",
                content=a_same,
                data=typing.cast(typing.Any, a_same),
            )
        assert a_same.closed == 1


@pytest.mark.anyio
async def test_pr70b_auth_inplace_stream_swap_closes_original_on_yield_and_raise() -> (
    None
):
    # Bug #5 parts 1 & 2: Auth mutating request.stream on yield or pre-yield raise.
    class _SwapYieldAuth(httpx.Auth):
        def auth_flow(
            self, request: httpx.Request
        ) -> typing.Generator[httpx.Request, httpx.Response, None]:
            request.stream = httpx.ByteStream(b"swapped")
            yield request

    class _AsyncSwapRaiseAuth(httpx.Auth):
        def __init__(self, replacement: _TrackedAsyncStream) -> None:
            self._replacement = replacement

        async def async_auth_flow(
            self, request: httpx.Request
        ) -> typing.AsyncGenerator[httpx.Request, httpx.Response]:
            request.stream = self._replacement
            raise RuntimeError("pre-yield async boom")
            yield request  # pragma: no cover

    transport = httpx.MockTransport(lambda r: httpx.Response(200))

    # Sync yield swap
    s1 = _TrackedSyncStream()
    with httpx.Client(transport=transport, auth=_SwapYieldAuth(), trust_env=False) as c:
        resp = c.post("https://example.com/", content=s1)
        assert resp.status_code == 200
    assert s1.closed == 1

    # Sync pre-yield raise swap (both initial and replacement closed)
    s2 = _TrackedSyncStream()
    rep_sync = _TrackedSyncStream()

    class _SyncSwapRaiseAuth(httpx.Auth):
        def auth_flow(
            self, request: httpx.Request
        ) -> typing.Generator[httpx.Request, httpx.Response, None]:
            request.stream = rep_sync
            raise RuntimeError("pre-yield sync boom")
            yield request  # pragma: no cover

    with httpx.Client(
        transport=transport, auth=_SyncSwapRaiseAuth(), trust_env=False
    ) as c:
        with pytest.raises(RuntimeError, match="pre-yield sync boom"):
            c.post("https://example.com/", content=s2)
    assert s2.closed == 1
    assert rep_sync.closed == 1

    # Async yield swap
    a1 = _TrackedAsyncStream()
    async with httpx.AsyncClient(
        transport=transport, auth=_SwapYieldAuth(), trust_env=False
    ) as ac:
        resp = await ac.post("https://example.com/", content=a1)
        assert resp.status_code == 200
    assert a1.closed == 1

    # Async pre-yield raise swap (both initial and replacement closed)
    a2 = _TrackedAsyncStream()
    rep_async = _TrackedAsyncStream()
    async with httpx.AsyncClient(
        transport=transport, auth=_AsyncSwapRaiseAuth(rep_async), trust_env=False
    ) as ac:
        with pytest.raises(RuntimeError, match="pre-yield async boom"):
            await ac.post("https://example.com/", content=a2)
    assert a2.closed == 1
    assert rep_async.closed == 1


@pytest.mark.anyio
async def test_pr70b_auth_inplace_stream_swap_on_401_retry_and_retry_error() -> None:
    # Bug #5 part 3: Auth mutating request.stream during 401 retry & retry error.
    # Use transports that do NOT call request.read()/aread() on 401 so we prove
    # _send_handling_auth itself closes the unconsumed prev_stream.
    class _Unread401SyncTransport(httpx.BaseTransport):
        def __init__(self, always_401: bool = False) -> None:
            self.calls = 0
            self.always_401 = always_401

        def handle_request(self, request: httpx.Request) -> httpx.Response:
            self.calls += 1
            if self.always_401 or self.calls == 1:
                return httpx.Response(401)
            request.read()
            return httpx.Response(200)

    class _Unread401AsyncTransport(httpx.AsyncBaseTransport):
        def __init__(self, always_401: bool = False) -> None:
            self.calls = 0
            self.always_401 = always_401

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            self.calls += 1
            if self.always_401 or self.calls == 1:
                return httpx.Response(401)
            await request.aread()
            return httpx.Response(200)

    s_retry_1 = _TrackedSyncStream(b"first")
    s_retry_2 = _TrackedSyncStream(b"second")

    class _SyncRetrySwapAuth(httpx.Auth):
        def auth_flow(
            self, request: httpx.Request
        ) -> typing.Generator[httpx.Request, httpx.Response, None]:
            request.stream = s_retry_1
            response = yield request
            assert response.status_code == 401
            request.stream = s_retry_2
            yield request

    s_init = _TrackedSyncStream(b"init")
    with httpx.Client(
        transport=_Unread401SyncTransport(),
        auth=_SyncRetrySwapAuth(),
        trust_env=False,
    ) as c:
        resp = c.post("https://example.com/", content=s_init)
        assert resp.status_code == 200
    assert s_init.closed == 1
    assert s_retry_1.closed == 1
    assert s_retry_2.closed == 1

    # Sync retry swap then raise inside auth_flow.send()
    s_err_init = _TrackedSyncStream(b"init")
    s_err_1 = _TrackedSyncStream(b"first")
    s_err_2 = _TrackedSyncStream(b"second")

    class _SyncRetrySwapRaiseAuth(httpx.Auth):
        def auth_flow(
            self, request: httpx.Request
        ) -> typing.Generator[httpx.Request, httpx.Response, None]:
            request.stream = s_err_1
            response = yield request
            assert response.status_code == 401
            request.stream = s_err_2
            raise RuntimeError("retry swap boom")

    with httpx.Client(
        transport=_Unread401SyncTransport(always_401=True),
        auth=_SyncRetrySwapRaiseAuth(),
        trust_env=False,
    ) as c:
        with pytest.raises(RuntimeError, match="retry swap boom"):
            c.post("https://example.com/", content=s_err_init)
    assert s_err_init.closed == 1
    assert s_err_1.closed == 1
    assert s_err_2.closed == 1

    # Async retry swap
    a_retry_1 = _TrackedAsyncStream(b"first")
    a_retry_2 = _TrackedAsyncStream(b"second")

    class _AsyncRetrySwapAuth(httpx.Auth):
        async def async_auth_flow(
            self, request: httpx.Request
        ) -> typing.AsyncGenerator[httpx.Request, httpx.Response]:
            request.stream = a_retry_1
            response = yield request
            assert response.status_code == 401
            request.stream = a_retry_2
            yield request

    a_init = _TrackedAsyncStream(b"init")
    async with httpx.AsyncClient(
        transport=_Unread401AsyncTransport(),
        auth=_AsyncRetrySwapAuth(),
        trust_env=False,
    ) as ac:
        resp = await ac.post("https://example.com/", content=a_init)
        assert resp.status_code == 200
    assert a_init.closed == 1
    assert a_retry_1.closed == 1
    assert a_retry_2.closed == 1

    # Async retry swap then raise inside auth_flow.asend()
    a_err_init = _TrackedAsyncStream(b"init")
    a_err_1 = _TrackedAsyncStream(b"first")
    a_err_2 = _TrackedAsyncStream(b"second")

    class _AsyncRetrySwapRaiseAuth(httpx.Auth):
        async def async_auth_flow(
            self, request: httpx.Request
        ) -> typing.AsyncGenerator[httpx.Request, httpx.Response]:
            request.stream = a_err_1
            response = yield request
            assert response.status_code == 401
            request.stream = a_err_2
            raise RuntimeError("async retry swap boom")

    async with httpx.AsyncClient(
        transport=_Unread401AsyncTransport(always_401=True),
        auth=_AsyncRetrySwapRaiseAuth(),
        trust_env=False,
    ) as ac:
        with pytest.raises(RuntimeError, match="async retry swap boom"):
            await ac.post("https://example.com/", content=a_err_init)
    assert a_err_init.closed == 1
    assert a_err_1.closed == 1
    assert a_err_2.closed == 1


@pytest.mark.anyio
async def test_pr70b_requires_request_body_no_double_close() -> None:
    # Critical invariant: when requires_request_body=True reads & closes initial_stream
    # into ByteStream, _send_handling_auth must NOT double-close initial_stream.
    class _BodyAuth(httpx.Auth):
        requires_request_body = True

        def auth_flow(
            self, request: httpx.Request
        ) -> typing.Generator[httpx.Request, httpx.Response, None]:
            assert request.content == b"body"
            yield request

    transport = httpx.MockTransport(lambda r: httpx.Response(200))

    s = _TrackedSyncStream(b"body")
    with httpx.Client(transport=transport, auth=_BodyAuth(), trust_env=False) as c:
        assert c.post("https://example.com/", content=s).status_code == 200
    assert s.closed == 1

    a = _TrackedAsyncStream(b"body")
    async with httpx.AsyncClient(
        transport=transport, auth=_BodyAuth(), trust_env=False
    ) as ac:
        assert (await ac.post("https://example.com/", content=a)).status_code == 200
    assert a.closed == 1
