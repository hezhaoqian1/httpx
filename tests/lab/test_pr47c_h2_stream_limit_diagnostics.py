from __future__ import annotations

import typing

import httpcore
import pytest

import httpx


class _FakeH2Inner:
    def __init__(self, max_streams: int, open_streams: int) -> None:
        self._max_streams = max_streams
        self._events: dict[int, list[object]] = {i: [] for i in range(open_streams)}


class _FakePooledConn:
    def __init__(self, inner: typing.Any, *, can_handle: bool = True) -> None:
        self._connection = inner
        self._can_handle = can_handle

    def can_handle_request(self, origin: typing.Any) -> bool:
        return self._can_handle


class _FakeSyncH2Pool:
    def __init__(self, exc: Exception, connections: list[typing.Any]) -> None:
        self._exc = exc
        self._connections = connections

    def handle_request(self, request: typing.Any) -> typing.Any:
        raise self._exc


class _FakeAsyncH2Pool:
    def __init__(self, exc: Exception, connections: list[typing.Any]) -> None:
        self._exc = exc
        self._connections = connections

    async def handle_async_request(self, request: typing.Any) -> typing.Any:
        raise self._exc


@pytest.mark.anyio
async def test_pr47c_h2_pool_timeout_reports_http2_and_saturated_streams() -> None:
    limits = httpx.Limits(max_connections=2, max_keepalive_connections=2)
    req = httpx.Request(
        "GET",
        "https://alice:secret@h2.example.com/api?token=hide",
        extensions={"timeout": {"pool": 0.1}},
    )

    # 1. PoolTimeout with http2=True and a saturated H2 connection in pool
    saturated_conns = [_FakePooledConn(_FakeH2Inner(max_streams=4, open_streams=4))]
    sync_t = httpx.HTTPTransport(http2=True, limits=limits, trust_env=False)
    sync_t._pool = typing.cast(
        typing.Any, _FakeSyncH2Pool(httpcore.PoolTimeout(), saturated_conns)
    )
    with pytest.raises(httpx.PoolTimeout) as sync_exc:
        sync_t.handle_request(req)
    sync_msg = str(sync_exc.value)
    assert "https://h2.example.com" in sync_msg
    assert "max_connections=2" in sync_msg
    assert "pool_timeout=0.1s" in sync_msg
    assert "HTTP/2 concurrent streams saturated" in sync_msg
    assert "alice" not in sync_msg
    assert "secret" not in sync_msg
    assert "hide" not in sync_msg
    assert sync_exc.value.request is req

    async_t = httpx.AsyncHTTPTransport(http2=True, limits=limits, trust_env=False)
    async_t._pool = typing.cast(
        typing.Any, _FakeAsyncH2Pool(httpcore.PoolTimeout(), saturated_conns)
    )
    with pytest.raises(httpx.PoolTimeout) as async_exc:
        await async_t.handle_async_request(req)
    assert str(async_exc.value) == sync_msg
    assert async_exc.value.request is req

    # 2. PoolTimeout with http2=True when no H2 connection is saturated (empty pool,
    # other origin, or below max_streams) notes http2=True without false saturation.
    sync_t._pool = typing.cast(typing.Any, _FakeSyncH2Pool(httpcore.PoolTimeout(), []))
    with pytest.raises(httpx.PoolTimeout) as empty_exc:
        sync_t.handle_request(req)
    assert "http2=True" in str(empty_exc.value)
    assert "saturated" not in str(empty_exc.value)

    non_saturated_conns = [
        _FakePooledConn(_FakeH2Inner(max_streams=4, open_streams=4), can_handle=False),
        _FakePooledConn(_FakeH2Inner(max_streams=4, open_streams=2), can_handle=True),
    ]
    sync_t._pool = typing.cast(
        typing.Any, _FakeSyncH2Pool(httpcore.PoolTimeout(), non_saturated_conns)
    )
    with pytest.raises(httpx.PoolTimeout) as non_sat_exc:
        sync_t.handle_request(req)
    non_sat_msg = str(non_sat_exc.value)
    assert "http2=True" in non_sat_msg
    assert "saturated" not in non_sat_msg

    # 3. Direct H2 connection object without wrapper (inner = conn) is also detected
    direct_sat = [_FakeH2Inner(max_streams=8, open_streams=8)]
    async_t._pool = typing.cast(
        typing.Any, _FakeAsyncH2Pool(httpcore.PoolTimeout(), direct_sat)
    )
    with pytest.raises(httpx.PoolTimeout) as direct_exc:
        await async_t.handle_async_request(req)
    assert "HTTP/2 concurrent streams saturated" in str(direct_exc.value)


@pytest.mark.anyio
async def test_pr47c_h2_max_outbound_streams_local_protocol_error_enriched() -> None:
    req = httpx.Request("GET", "https://h2.example.com/api")
    raw_err = httpcore.LocalProtocolError("Max outbound streams is 4, 4 open")

    sync_t = httpx.HTTPTransport(http2=True, trust_env=False)
    sync_t._pool = typing.cast(typing.Any, _FakeSyncH2Pool(raw_err, []))
    with pytest.raises(httpx.LocalProtocolError) as sync_exc:
        sync_t.handle_request(req)
    assert str(sync_exc.value) == (
        "Max outbound streams is 4, 4 open (HTTP/2 concurrent stream limit reached)."
    )
    assert sync_exc.value.request is req

    async_t = httpx.AsyncHTTPTransport(http2=True, trust_env=False)
    async_t._pool = typing.cast(typing.Any, _FakeAsyncH2Pool(raw_err, []))
    with pytest.raises(httpx.LocalProtocolError) as async_exc:
        await async_t.handle_async_request(req)
    assert str(async_exc.value) == str(sync_exc.value)
    assert async_exc.value.request is req

    # Unrelated LocalProtocolError passes through unchanged
    other_err = httpcore.LocalProtocolError("unrelated protocol error")
    sync_t._pool = typing.cast(typing.Any, _FakeSyncH2Pool(other_err, []))
    with pytest.raises(httpx.LocalProtocolError, match="^unrelated protocol error$"):
        sync_t.handle_request(req)
    async_t._pool = typing.cast(typing.Any, _FakeAsyncH2Pool(other_err, []))
    with pytest.raises(httpx.LocalProtocolError, match="^unrelated protocol error$"):
        await async_t.handle_async_request(req)
