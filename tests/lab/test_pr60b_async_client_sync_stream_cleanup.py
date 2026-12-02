from __future__ import annotations

import inspect
import typing

import pytest

import httpx


class _TrackedSyncStream(httpx.SyncByteStream):
    def __init__(self, *, fail_close: bool = False) -> None:
        self.close_calls = 0
        self.fail_close = fail_close

    def __iter__(self) -> typing.Iterator[bytes]:
        yield b"payload"  # pragma: no cover

    def close(self) -> None:
        self.close_calls += 1
        if self.fail_close:
            raise RuntimeError("sync close boom")


class _FailingDualByteStream(httpx.ByteStream):
    def __init__(self) -> None:
        super().__init__(b"dual")
        self.close_calls = 0
        self.aclose_calls = 0

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        raise ValueError("dual aiter boom")
        yield b""  # pragma: no cover

    def close(self) -> None:
        self.close_calls += 1  # pragma: no cover

    async def aclose(self) -> None:
        self.aclose_calls += 1


def _make_suspended_sync_gen(
    *, fail_close: bool = False
) -> typing.Generator[bytes, None, None]:
    def _gen() -> typing.Generator[bytes, None, None]:
        try:
            yield b"chunk1"
            yield b"chunk2"  # pragma: no cover
        finally:
            if fail_close:
                raise RuntimeError("sync gen close boom")

    gen = _gen()
    assert next(gen) == b"chunk1"
    return gen


class _RequiresBodyAuth(httpx.Auth):
    requires_request_body = True

    def auth_flow(
        self, request: httpx.Request
    ) -> typing.Generator[httpx.Request, httpx.Response, None]:
        yield request  # pragma: no cover


class _FailingAuth(httpx.Auth):
    async def async_auth_flow(
        self, request: httpx.Request
    ) -> typing.AsyncGenerator[httpx.Request, httpx.Response]:
        raise ValueError("auth exploded")
        yield request  # pragma: no cover


@pytest.mark.anyio
async def test_pr60b_async_client_send_closes_sync_stream_across_all_error_paths() -> (
    None
):
    transport = httpx.MockTransport(lambda _r: httpx.Response(200))

    # 1. Closed AsyncClient
    closed_client = httpx.AsyncClient(transport=transport)
    await closed_client.aclose()
    s_closed = _TrackedSyncStream()
    with pytest.raises(RuntimeError, match="client has been closed"):
        await closed_client.send(
            httpx.Request("POST", "https://example.com/", stream=s_closed)
        )
    assert s_closed.close_calls == 1

    async with httpx.AsyncClient(transport=transport) as client:
        # 2. Invalid auth type in AsyncClient.send()
        s_bad_auth = _TrackedSyncStream(fail_close=True)
        with pytest.raises(TypeError):
            await client.send(
                httpx.Request("POST", "https://example.com/", stream=s_bad_auth),
                auth=typing.cast(typing.Any, 12345),
            )
        assert s_bad_auth.close_calls == 1

        # 3. requires_request_body Auth raises RuntimeError in Request.aread()
        s_req_body = _TrackedSyncStream()
        with pytest.raises(RuntimeError, match="async read on a sync stream"):
            await client.send(
                httpx.Request("POST", "https://example.com/", stream=s_req_body),
                auth=_RequiresBodyAuth(),
            )
        assert s_req_body.close_calls == 1

        # 4. Failing async_auth_flow before first yield
        s_fail_auth = _TrackedSyncStream()
        with pytest.raises(ValueError, match="auth exploded"):
            await client.send(
                httpx.Request("POST", "https://example.com/", stream=s_fail_auth),
                auth=_FailingAuth(),
            )
        assert s_fail_auth.close_calls == 1

        # 5. Dual-protocol ByteStream subclass with requires_request_body closes once
        #    via aclose() in Request.aread() and must NOT be double-closed via close().
        dual = _FailingDualByteStream()
        with pytest.raises(ValueError, match="dual aiter boom"):
            await client.send(
                httpx.Request("POST", "https://example.com/", stream=dual),
                auth=_RequiresBodyAuth(),
            )
        assert dual.aclose_calls == 1
        assert dual.close_calls == 0

    # 6. Failing async request hook in _send_handling_redirects()
    async def _boom_hook(request: httpx.Request) -> None:
        raise ValueError("request hook boom")

    class _TrackedAsyncStream(httpx.AsyncByteStream):
        def __init__(self) -> None:
            self.aclose_calls = 0

        async def __aiter__(self) -> typing.AsyncIterator[bytes]:
            yield b"async"  # pragma: no cover

        async def aclose(self) -> None:
            self.aclose_calls += 1

    async with httpx.AsyncClient(
        transport=transport, event_hooks={"request": [_boom_hook]}
    ) as hooked_client:
        s_hook = _TrackedSyncStream()
        with pytest.raises(ValueError, match="request hook boom"):
            await hooked_client.send(
                httpx.Request("POST", "https://example.com/", stream=s_hook)
            )
        assert s_hook.close_calls == 1

        a_hook = _TrackedAsyncStream()
        with pytest.raises(ValueError, match="request hook boom"):
            await hooked_client.send(
                httpx.Request("POST", "https://example.com/", stream=a_hook)
            )
        assert a_hook.aclose_calls == 1


@pytest.mark.anyio
async def test_pr60b_async_client_presend_closes_suspended_sync_generators() -> None:
    transport = httpx.MockTransport(lambda _r: httpx.Response(200))
    async with httpx.AsyncClient(transport=transport) as client:
        g1 = _make_suspended_sync_gen()
        with pytest.raises(DeprecationWarning):
            await client.post(
                "https://example.com/",
                content=g1,
                cookies=typing.cast(typing.Any, 123),
            )
        assert inspect.getgeneratorstate(g1) == inspect.GEN_CLOSED

        g2 = _make_suspended_sync_gen(fail_close=True)
        with pytest.raises(httpx.InvalidURL):
            await client.post("http://bad\nurl", data=typing.cast(typing.Any, g2))
        assert inspect.getgeneratorstate(g2) == inspect.GEN_CLOSED

        # Non-stream object fails cleanly without touching close helpers
        with pytest.raises(httpx.InvalidURL):
            await client.post("http://bad\nurl", content=b"plain")

        # Also verify non-stream object on request.stream hits non-SyncByteStream branch
        bad_req = httpx.Request("POST", "https://example.com/")
        bad_req.stream = typing.cast(typing.Any, object())
        with pytest.raises(TypeError):
            await client.send(bad_req, auth=typing.cast(typing.Any, 12345))
        with pytest.raises(ValueError, match="auth exploded"):
            await client.send(bad_req, auth=_FailingAuth())

    async def _boom_hook_obj(request: httpx.Request) -> None:
        raise ValueError("hook boom")

    async with httpx.AsyncClient(
        transport=transport, event_hooks={"request": [_boom_hook_obj]}
    ) as hooked:
        bad_req2 = httpx.Request("POST", "https://example.com/")
        bad_req2.stream = typing.cast(typing.Any, object())
        with pytest.raises(ValueError, match="hook boom"):
            await hooked.send(bad_req2)
