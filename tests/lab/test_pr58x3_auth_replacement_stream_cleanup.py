from __future__ import annotations

import typing

import pytest

import httpx
from httpx._types import AsyncByteStream, SyncByteStream


class _TrackingSyncStream(SyncByteStream):
    def __init__(self, *, fail_read: bool = False) -> None:
        self._fail_read = fail_read
        self.close_count = 0

    def __iter__(self) -> typing.Iterator[bytes]:
        if self._fail_read:
            raise OSError("sync-read-boom")
        yield b"payload"

    def close(self) -> None:
        self.close_count += 1


class _TrackingAsyncStream(AsyncByteStream):
    def __init__(self, *, fail_read: bool = False) -> None:
        self._fail_read = fail_read
        self.close_count = 0

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        if self._fail_read:
            raise OSError("async-read-boom")
        yield b"payload"

    async def aclose(self) -> None:
        self.close_count += 1


class _ReplacingAuth(httpx.Auth):
    requires_request_body = True

    def __init__(self, replacement: SyncByteStream | AsyncByteStream) -> None:
        self._replacement = replacement

    def auth_flow(
        self, request: httpx.Request
    ) -> typing.Generator[httpx.Request, httpx.Response, None]:
        request.stream = self._replacement
        raise RuntimeError("auth-pre-yield-boom")
        yield request  # pragma: no cover


class _BodyRequiringAuth(httpx.Auth):
    requires_request_body = True

    def auth_flow(
        self, request: httpx.Request
    ) -> typing.Generator[httpx.Request, httpx.Response, None]:  # pragma: no cover
        yield request


@pytest.mark.anyio
async def test_pr58x3_auth_closes_replacement_stream_and_single_close() -> None:
    # 1. Sync: auth_flow replaces request.stream then raises before first yield
    sync_orig = _TrackingSyncStream()
    sync_repl = _TrackingSyncStream()
    with httpx.Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(200))
    ) as client:
        with pytest.raises(RuntimeError, match="auth-pre-yield-boom"):
            client.post(
                "https://example.com/",
                content=sync_orig,
                auth=_ReplacingAuth(sync_repl),
            )
    assert sync_orig.close_count == 1
    assert sync_repl.close_count == 1

    # 2. Sync: request.read() itself fails -> initial stream closed exactly once
    sync_fail = _TrackingSyncStream(fail_read=True)
    with httpx.Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(200))
    ) as client:
        with pytest.raises(OSError, match="sync-read-boom"):
            client.post(
                "https://example.com/",
                content=sync_fail,
                auth=_BodyRequiringAuth(),
            )
    assert sync_fail.close_count == 1

    # 3. Async: auth_flow replaces request.stream then raises before first yield
    async_orig = _TrackingAsyncStream()
    async_repl = _TrackingAsyncStream()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200))
    ) as aclient:
        with pytest.raises(RuntimeError, match="auth-pre-yield-boom"):
            await aclient.post(
                "https://example.com/",
                content=async_orig,
                auth=_ReplacingAuth(async_repl),
            )
    assert async_orig.close_count == 1
    assert async_repl.close_count == 1

    # 4. Async: request.aread() itself fails -> initial stream closed exactly once
    async_fail = _TrackingAsyncStream(fail_read=True)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200))
    ) as aclient:
        with pytest.raises(OSError, match="async-read-boom"):
            await aclient.post(
                "https://example.com/",
                content=async_fail,
                auth=_BodyRequiringAuth(),
            )
    assert async_fail.close_count == 1
