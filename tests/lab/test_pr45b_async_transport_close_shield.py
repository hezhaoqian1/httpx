from __future__ import annotations

import typing
from types import TracebackType

import anyio
import httpcore
import pytest

import httpx


class _CheckpointingAsyncPool:
    def __init__(self, *, fail_on_close: bool = False) -> None:
        self._fail_on_close = fail_on_close
        self.entered = False
        self.exited = False
        self.closed = False

    async def __aenter__(self) -> _CheckpointingAsyncPool:
        self.entered = True
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None = None,
        exc_value: BaseException | None = None,
        traceback: TracebackType | None = None,
    ) -> None:
        await anyio.lowlevel.checkpoint()
        if self._fail_on_close:
            raise httpcore.NetworkError("pool-aexit-boom")
        self.exited = True

    async def aclose(self) -> None:
        await anyio.lowlevel.checkpoint()
        if self._fail_on_close:
            raise httpcore.NetworkError("pool-aclose-boom")
        self.closed = True


class _CheckpointingAsyncTransport(httpx.AsyncBaseTransport):
    def __init__(self) -> None:
        self.closed = False

    async def aclose(self) -> None:
        await anyio.lowlevel.checkpoint()
        self.closed = True


@pytest.mark.anyio
async def test_pr45b_async_http_transport_aexit_shielded_under_cancel() -> None:
    pool = _CheckpointingAsyncPool()
    transport = httpx.AsyncHTTPTransport(trust_env=False)
    transport._pool = typing.cast(httpcore.AsyncConnectionPool, pool)

    with anyio.CancelScope() as scope:
        async with transport:
            assert pool.entered is True
            scope.cancel()
            await anyio.lowlevel.checkpoint()

    assert scope.cancelled_caught is True
    assert pool.exited is True


@pytest.mark.anyio
async def test_pr45b_async_http_transport_aclose_shielded_under_cancel() -> None:
    pool = _CheckpointingAsyncPool()
    transport = httpx.AsyncHTTPTransport(trust_env=False)
    transport._pool = typing.cast(httpcore.AsyncConnectionPool, pool)

    with anyio.CancelScope() as scope:
        scope.cancel()
        await transport.aclose()

    assert pool.closed is True


@pytest.mark.anyio
async def test_pr45b_async_base_transport_aexit_shielded_under_cancel() -> None:
    transport = _CheckpointingAsyncTransport()

    with anyio.CancelScope() as scope:
        async with transport:
            scope.cancel()
            await anyio.lowlevel.checkpoint()

    assert scope.cancelled_caught is True
    assert transport.closed is True


@pytest.mark.anyio
async def test_pr45b_async_http_transport_close_still_maps_httpcore_errors() -> None:
    pool_exit = _CheckpointingAsyncPool(fail_on_close=True)
    t_exit = httpx.AsyncHTTPTransport(trust_env=False)
    t_exit._pool = typing.cast(httpcore.AsyncConnectionPool, pool_exit)
    with pytest.raises(httpx.NetworkError, match="pool-aexit-boom"):
        async with t_exit:
            pass

    pool_close = _CheckpointingAsyncPool(fail_on_close=True)
    t_close = httpx.AsyncHTTPTransport(trust_env=False)
    t_close._pool = typing.cast(httpcore.AsyncConnectionPool, pool_close)
    with pytest.raises(httpx.NetworkError, match="pool-aclose-boom"):
        await t_close.aclose()
