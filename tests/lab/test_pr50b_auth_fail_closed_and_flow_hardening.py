from __future__ import annotations

import typing
import warnings

import anyio
import pytest

import httpx
from httpx._types import AsyncByteStream, SyncByteStream


class _TrackedSyncStream(SyncByteStream):
    def __init__(self) -> None:
        self.close_count = 0

    def __iter__(self) -> typing.Iterator[bytes]:
        yield b"body"  # pragma: no cover

    def close(self) -> None:
        self.close_count += 1


class _TrackedAsyncStream(AsyncByteStream):
    def __init__(self) -> None:
        self.close_count = 0

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        yield b"body"  # pragma: no cover

    async def aclose(self) -> None:
        await anyio.lowlevel.checkpoint()
        self.close_count += 1


# ---------------------------------------------------------------------------
# Finding #2 (P1): Async-only Auth in sync Client and sync-only Auth in
# AsyncClient must fail closed instead of sending unauthenticated requests.
# ---------------------------------------------------------------------------


def test_pr50b_async_only_auth_fails_closed_in_sync_client() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1  # pragma: no cover
        return httpx.Response(200)  # pragma: no cover

    class _AsyncOnlyAuth(httpx.Auth):
        async def async_auth_flow(
            self, request: httpx.Request
        ) -> typing.AsyncGenerator[httpx.Request, httpx.Response]:
            request.headers["Authorization"] = "Bearer async-token"  # pragma: no cover
            yield request  # pragma: no cover

    class _AsyncOnlyRequiresBodyAuth(_AsyncOnlyAuth):
        requires_request_body = True

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(RuntimeError, match="async-only Auth"):
            client.get("https://example.org/secret", auth=_AsyncOnlyAuth())

        stream = _TrackedSyncStream()
        with pytest.raises(RuntimeError, match="async-only Auth"):
            client.send(
                httpx.Request("POST", "https://example.org/secret", stream=stream),
                auth=_AsyncOnlyRequiresBodyAuth(),
            )
        assert stream.close_count == 1

    assert calls == 0


@pytest.mark.anyio
async def test_pr50b_sync_only_auth_fails_closed_in_async_client() -> None:
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1  # pragma: no cover
        return httpx.Response(200)  # pragma: no cover

    class _SyncOnlyAuth(httpx.Auth):
        def sync_auth_flow(
            self, request: httpx.Request
        ) -> typing.Generator[httpx.Request, httpx.Response, None]:
            request.headers["Authorization"] = "Bearer sync-token"  # pragma: no cover
            yield request  # pragma: no cover

    class _SyncOnlyRequiresBodyAuth(_SyncOnlyAuth):
        requires_request_body = True

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(RuntimeError, match="sync-only Auth"):
            await client.get("https://example.org/secret", auth=_SyncOnlyAuth())

        stream = _TrackedAsyncStream()
        with pytest.raises(RuntimeError, match="sync-only Auth"):
            await client.send(
                httpx.Request("POST", "https://example.org/secret", stream=stream),
                auth=_SyncOnlyRequiresBodyAuth(),
            )
        assert stream.close_count == 1

    assert calls == 0


@pytest.mark.anyio
async def test_pr50b_dual_and_default_auth_still_work() -> None:
    class _DualAuth(httpx.Auth):
        def sync_auth_flow(
            self, request: httpx.Request
        ) -> typing.Generator[httpx.Request, httpx.Response, None]:
            request.headers["Authorization"] = "Bearer sync"
            yield request

        async def async_auth_flow(
            self, request: httpx.Request
        ) -> typing.AsyncGenerator[httpx.Request, httpx.Response]:
            await anyio.lowlevel.checkpoint()
            request.headers["Authorization"] = "Bearer async"
            yield request

    def sync_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=request.headers.get("authorization", ""))

    async def async_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=request.headers.get("authorization", ""))

    with httpx.Client(transport=httpx.MockTransport(sync_handler)) as sc:
        assert sc.get("https://example.org/", auth=_DualAuth()).text == "Bearer sync"
        assert sc.get("https://example.org/", auth=httpx.Auth()).text == ""

    async with httpx.AsyncClient(transport=httpx.MockTransport(async_handler)) as ac:
        assert (
            await ac.get("https://example.org/", auth=_DualAuth())
        ).text == "Bearer async"
        assert (await ac.get("https://example.org/", auth=httpx.Auth())).text == ""


@pytest.mark.anyio
async def test_pr50b_instance_level_auth_flow_overrides() -> None:
    async def _inst_async(
        request: httpx.Request,
    ) -> typing.AsyncGenerator[httpx.Request, httpx.Response]:
        yield request  # pragma: no cover

    def _inst_sync(
        request: httpx.Request,
    ) -> typing.Generator[httpx.Request, httpx.Response, None]:
        request.headers["Authorization"] = "Bearer inst-sync"
        yield request

    class _AsyncOnlyAuth(httpx.Auth):
        async def async_auth_flow(
            self, request: httpx.Request
        ) -> typing.AsyncGenerator[httpx.Request, httpx.Response]:
            yield request  # pragma: no cover

    def sync_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=request.headers.get("authorization", ""))

    async def async_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=request.headers.get("authorization", ""))

    # Instance-assigned async_auth_flow fails closed in sync Client
    inst_async_only = httpx.Auth()
    inst_async_only.requires_request_body = True
    inst_async_only.async_auth_flow = _inst_async  # type: ignore[method-assign]
    with httpx.Client(transport=httpx.MockTransport(sync_handler)) as sc:
        stream = _TrackedSyncStream()
        with pytest.raises(RuntimeError, match="async-only Auth"):
            sc.send(
                httpx.Request("POST", "https://example.org/", stream=stream),
                auth=inst_async_only,
            )
        assert stream.close_count == 1

        # Instance-assigned auth_flow on _AsyncOnlyAuth succeeds in sync Client
        override_ok = _AsyncOnlyAuth()
        override_ok.auth_flow = _inst_sync  # type: ignore[method-assign]
        assert (
            sc.get("https://example.org/", auth=override_ok).text == "Bearer inst-sync"
        )

    # Instance-assigned sync_auth_flow fails closed in AsyncClient
    inst_sync_only = httpx.Auth()
    inst_sync_only.requires_request_body = True
    inst_sync_only.sync_auth_flow = _inst_sync  # type: ignore[method-assign]
    async with httpx.AsyncClient(transport=httpx.MockTransport(async_handler)) as ac:
        a_stream = _TrackedAsyncStream()
        with pytest.raises(RuntimeError, match="sync-only Auth"):
            await ac.send(
                httpx.Request("POST", "https://example.org/", stream=a_stream),
                auth=inst_sync_only,
            )
        assert a_stream.close_count == 1

        # Instance-assigned auth_flow succeeds in AsyncClient too
        inst_sync_only.auth_flow = _inst_sync  # type: ignore[method-assign]
        assert (
            await ac.get("https://example.org/", auth=inst_sync_only)
        ).text == "Bearer inst-sync"


# ---------------------------------------------------------------------------
# Finding #5 (P2): Misbehaving Auth flows (non-generator, coroutine without
# yield, empty flow, minimal flow without close/aclose).
# ---------------------------------------------------------------------------


def test_pr50b_sync_misbehaving_auth_flows_type_error_and_no_warning() -> None:
    def never(request: httpx.Request) -> httpx.Response:
        raise AssertionError("transport must not run")  # pragma: no cover

    class _ReturnRequestAuthFlow(httpx.Auth):
        def auth_flow(self, request: httpx.Request) -> typing.Any:
            return request

    class _CoroAuthFlow(httpx.Auth):
        async def auth_flow(self, request: httpx.Request) -> typing.Any:  # type: ignore[override]
            return request  # pragma: no cover

    class _ReturnRequestSyncFlow(httpx.Auth):
        def sync_auth_flow(self, request: httpx.Request) -> typing.Any:
            return request

    class _CoroSyncFlow(httpx.Auth):
        async def sync_auth_flow(self, request: httpx.Request) -> typing.Any:  # type: ignore[override]
            return request  # pragma: no cover

    class _EmptyAuthFlow(httpx.Auth):
        def auth_flow(
            self, request: httpx.Request
        ) -> typing.Generator[httpx.Request, httpx.Response, None]:
            if False:  # pragma: no cover
                yield request

    class _EmptySyncFlow(httpx.Auth):
        def sync_auth_flow(
            self, request: httpx.Request
        ) -> typing.Generator[httpx.Request, httpx.Response, None]:
            if False:  # pragma: no cover
                yield request

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", RuntimeWarning)
        with httpx.Client(transport=httpx.MockTransport(never)) as client:
            for bad_auth in (
                _ReturnRequestAuthFlow(),
                _CoroAuthFlow(),
                _ReturnRequestSyncFlow(),
                _CoroSyncFlow(),
            ):
                stream = _TrackedSyncStream()
                with pytest.raises(TypeError, match="generator"):
                    client.send(
                        httpx.Request("POST", "https://example.org/", stream=stream),
                        auth=bad_auth,
                    )
                assert stream.close_count == 1

            for empty_auth in (_EmptyAuthFlow(), _EmptySyncFlow()):
                stream = _TrackedSyncStream()
                with pytest.raises(RuntimeError, match="at least one Request"):
                    client.send(
                        httpx.Request("POST", "https://example.org/", stream=stream),
                        auth=empty_auth,
                    )
                assert stream.close_count == 1

                with pytest.raises(RuntimeError, match="at least one Request"):
                    with client.stream("GET", "https://example.org/", auth=empty_auth):
                        pass  # pragma: no cover

    assert not [w for w in caught if issubclass(w.category, RuntimeWarning)]


@pytest.mark.anyio
async def test_pr50b_async_misbehaving_auth_flows_type_error_and_no_warning() -> None:
    async def never(request: httpx.Request) -> httpx.Response:
        raise AssertionError("transport must not run")  # pragma: no cover

    class _ReturnRequestAuthFlow(httpx.Auth):
        def auth_flow(self, request: httpx.Request) -> typing.Any:
            return request

    class _CoroAuthFlow(httpx.Auth):
        async def auth_flow(self, request: httpx.Request) -> typing.Any:  # type: ignore[override]
            return request  # pragma: no cover

    class _ReturnRequestAsyncFlow(httpx.Auth):
        def async_auth_flow(self, request: httpx.Request) -> typing.Any:
            return request

    class _CoroAsyncFlow(httpx.Auth):
        async def async_auth_flow(self, request: httpx.Request) -> typing.Any:  # type: ignore[override]
            return request  # pragma: no cover

    class _EmptyAuthFlow(httpx.Auth):
        def auth_flow(
            self, request: httpx.Request
        ) -> typing.Generator[httpx.Request, httpx.Response, None]:
            if False:  # pragma: no cover
                yield request

    class _EmptyAsyncFlow(httpx.Auth):
        async def async_auth_flow(
            self, request: httpx.Request
        ) -> typing.AsyncGenerator[httpx.Request, httpx.Response]:
            if False:  # pragma: no cover
                yield request

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", RuntimeWarning)
        async with httpx.AsyncClient(transport=httpx.MockTransport(never)) as client:
            for bad_auth in (
                _ReturnRequestAuthFlow(),
                _CoroAuthFlow(),
                _ReturnRequestAsyncFlow(),
                _CoroAsyncFlow(),
            ):
                stream = _TrackedAsyncStream()
                with pytest.raises(TypeError, match="generator"):
                    await client.send(
                        httpx.Request("POST", "https://example.org/", stream=stream),
                        auth=bad_auth,
                    )
                assert stream.close_count == 1

            for empty_auth in (_EmptyAuthFlow(), _EmptyAsyncFlow()):
                stream = _TrackedAsyncStream()
                with pytest.raises(RuntimeError, match="at least one Request"):
                    await client.send(
                        httpx.Request("POST", "https://example.org/", stream=stream),
                        auth=empty_auth,
                    )
                assert stream.close_count == 1

                with pytest.raises(RuntimeError, match="at least one Request"):
                    async with client.stream(
                        "GET", "https://example.org/", auth=empty_auth
                    ):
                        pass  # pragma: no cover

    assert not [w for w in caught if issubclass(w.category, RuntimeWarning)]


@pytest.mark.anyio
async def test_pr50b_minimal_custom_flow_without_close_or_aclose() -> None:
    class _MinimalSyncFlow:
        def __init__(self, request: httpx.Request) -> None:
            self._request = request
            self._done = False

        def __next__(self) -> httpx.Request:
            self._request.headers["X-Flow"] = "sync"
            return self._request

        def send(self, response: httpx.Response) -> httpx.Request:
            raise StopIteration

    class _MinimalAsyncFlow:
        def __init__(self, request: httpx.Request) -> None:
            self._request = request

        async def __anext__(self) -> httpx.Request:
            await anyio.lowlevel.checkpoint()
            self._request.headers["X-Flow"] = "async"
            return self._request

        async def asend(self, response: httpx.Response) -> httpx.Request:
            raise StopAsyncIteration

    class _MinimalAuthFlowAuth(httpx.Auth):
        def auth_flow(self, request: httpx.Request) -> typing.Any:
            return _MinimalSyncFlow(request)

    class _MinimalDirectAuth(httpx.Auth):
        def sync_auth_flow(self, request: httpx.Request) -> typing.Any:
            return _MinimalSyncFlow(request)

        def async_auth_flow(self, request: httpx.Request) -> typing.Any:
            return _MinimalAsyncFlow(request)

    def sync_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=request.headers.get("x-flow", ""))

    async def async_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=request.headers.get("x-flow", ""))

    with httpx.Client(transport=httpx.MockTransport(sync_handler)) as sc:
        assert (
            sc.get("https://example.org/", auth=_MinimalAuthFlowAuth()).text == "sync"
        )
        assert sc.get("https://example.org/", auth=_MinimalDirectAuth()).text == "sync"

    async with httpx.AsyncClient(transport=httpx.MockTransport(async_handler)) as ac:
        assert (
            await ac.get("https://example.org/", auth=_MinimalAuthFlowAuth())
        ).text == "sync"
        assert (
            await ac.get("https://example.org/", auth=_MinimalDirectAuth())
        ).text == "async"
