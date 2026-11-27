"""Local non-invasive prototype benchmark for O(1) httpcore AsyncConnectionPool.

ZERO edits to ``venv/`` or ``httpx/``: prototypes two local subclasses of
``httpcore.AsyncConnectionPool`` directly inside this benchmark script to
measure the exact incremental impact of fixing httpcore 1.0.9's pool and lock
bottlenecks on top of HTTPX's opt-in native asyncio backend (PR-10B):

1. ``httpx_default``: stock ``httpcore.AsyncConnectionPool`` + ``AnyIOBackend``
2. ``httpx_optin_asyncio``: stock ``httpcore.AsyncConnectionPool`` +
   ``_AutoAsyncNetworkBackend`` (PR-10B)
3. ``httpx_o1_pool``: ``OptimizedAsyncConnectionPool`` +
   ``_AutoAsyncNetworkBackend`` fixing:
   - O(N^2) idle eviction bug (``len([c.is_idle() for c in ...])`` missing ``if``)
   - O(N) ``select.select()`` storm (lazy O(1) ``has_expired()`` on pop only)
   - O(R * N) nested scan + O(R) ``list.remove`` (O(1) origin idle dicts +
     O(1) ``asyncio.Future`` waiter deque with direct handoff)
   - Unconditional empty ``AsyncShieldCancellation()`` on every enter & close
4. ``httpx_o1_pool_fastlock``: ``OptimizedAsyncConnectionPool`` + native
   zero-``anyio`` ``_FastAsyncioLock`` eliminating the 3x redundant uncontended
   ``anyio.Lock`` acquires per HTTP/1.1 keep-alive request
5. ``aiohttp``: ``aiohttp.ClientSession`` with matching ``TCPConnector(limit)``

All tests and benchmarks run 100% locally on ``127.0.0.1:0`` with
``trust_env=False`` and strict ``finally:`` teardown.

Usage:
    python benchmarks/lab/proto_httpcore_pool.py
    python benchmarks/lab/proto_httpcore_pool.py --rounds 5 --warmup 1 --profile
    python benchmarks/lab/proto_httpcore_pool.py --scale 0.1 --rounds 1 --json
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import contextlib
import cProfile
import dataclasses
import datetime as dt
import json
import math
import os
import pathlib
import platform
import statistics
import sys
import time
import types
import typing

import aiohttp
import httpcore
from httpcore._async.connection import AsyncHTTPConnection
from httpcore._async.http11 import AsyncHTTP11Connection
from httpcore._async.interfaces import AsyncConnectionInterface
from httpcore._exceptions import (
    ConnectionNotAvailable,
    PoolTimeout,
    UnsupportedProtocol,
)
from httpcore._models import Origin, Request, Response
from httpcore._synchronization import AsyncLock, AsyncShieldCancellation

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from bench_e2e_loopback import _LoopbackBenchServer  # noqa: E402

import httpx  # noqa: E402
from httpx._transports._asyncio_backend import _AutoAsyncNetworkBackend  # noqa: E402

# ---------------------------------------------------------------------------
# 1. Native Zero-AnyIO Fast Lock (for Variant 4)
# ---------------------------------------------------------------------------


class _FastAsyncioLock(AsyncLock):
    """Zero-anyio asyncio lock with synchronous uncontended fast path."""

    def __init__(self) -> None:
        self._locked: bool = False
        self._waiters: collections.deque[asyncio.Future[None]] = collections.deque()

    async def __aenter__(self) -> _FastAsyncioLock:
        if not self._locked:
            self._locked = True
            return self
        fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._waiters.append(fut)
        try:
            await fut
        except BaseException:
            if fut.done() and not fut.cancelled() and fut.exception() is None:
                self._release()
            raise
        return self

    def _release(self) -> None:
        while self._waiters:
            fut = self._waiters.popleft()
            if not fut.done():
                fut.set_result(None)
                return
        self._locked = False

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None = None,
        exc_value: BaseException | None = None,
        traceback: types.TracebackType | None = None,
    ) -> None:
        self._release()


class _FastLockAsyncHTTPConnection(AsyncHTTPConnection):
    """AsyncHTTPConnection eliminating uncontended anyio.Lock overhead on asyncio."""

    def __init__(self, *args: typing.Any, **kwargs: typing.Any) -> None:
        super().__init__(*args, **kwargs)
        self._fast_connect_lock = _FastAsyncioLock()

    async def handle_async_request(self, request: Request) -> Response:
        if not self.can_handle_request(request.url.origin):
            raise RuntimeError(
                f"Attempted to send request to {request.url.origin} "
                f"on connection to {self._origin}"
            )

        conn = self._connection
        if conn is not None:
            return await conn.handle_async_request(request)

        try:
            async with self._fast_connect_lock:
                if self._connection is None:
                    stream = await self._connect(request)
                    ssl_object = stream.get_extra_info("ssl_object")
                    http2_negotiated = (
                        ssl_object is not None
                        and ssl_object.selected_alpn_protocol() == "h2"
                    )
                    if http2_negotiated or (self._http2 and not self._http1):
                        from httpcore._async.http2 import AsyncHTTP2Connection

                        self._connection = AsyncHTTP2Connection(
                            origin=self._origin,
                            stream=stream,
                            keepalive_expiry=self._keepalive_expiry,
                        )
                    else:
                        h11_conn = AsyncHTTP11Connection(
                            origin=self._origin,
                            stream=stream,
                            keepalive_expiry=self._keepalive_expiry,
                        )
                        h11_conn._state_lock = _FastAsyncioLock()
                        self._connection = h11_conn
        except BaseException as exc:
            self._connect_failed = True
            raise exc

        return await self._connection.handle_async_request(request)


# ---------------------------------------------------------------------------
# 2. O(1) OptimizedAsyncConnectionPool Prototype (Non-Invasive Subclass)
# ---------------------------------------------------------------------------


OriginKey = tuple[bytes, bytes, int]


def _origin_key(origin: Origin) -> OriginKey:
    return (origin.scheme, origin.host, origin.port)


class _PoolWaiter:
    __slots__ = ("origin", "origin_key", "future", "cancelled", "timed_out")

    def __init__(
        self,
        origin: Origin,
        origin_key: OriginKey,
        future: asyncio.Future[AsyncConnectionInterface],
    ) -> None:
        self.origin = origin
        self.origin_key = origin_key
        self.future = future
        self.cancelled = False
        self.timed_out = False


def _on_waiter_timeout(
    waiters: dict[_PoolWaiter, None],
    waiter: _PoolWaiter,
) -> None:
    waiters.pop(waiter, None)
    if not waiter.future.done():
        waiter.timed_out = True
        waiter.cancelled = True
        waiter.future.set_exception(PoolTimeout("Timed out waiting for a connection."))


class _OptimizedPoolByteStream:
    __slots__ = ("_stream", "_connection", "_origin_key", "_pool", "_closed")

    def __init__(
        self,
        stream: typing.AsyncIterable[bytes],
        connection: AsyncConnectionInterface,
        origin_key: OriginKey,
        pool: OptimizedAsyncConnectionPool,
    ) -> None:
        self._stream = stream
        self._connection = connection
        self._origin_key = origin_key
        self._pool = pool
        self._closed = False

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        try:
            async for part in self._stream:
                yield part
        except BaseException as exc:
            await self.aclose()
            raise exc from None

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True

        stream_aclose = getattr(self._stream, "aclose", None)
        cur = asyncio.current_task()
        cancelling = getattr(cur, "cancelling", None)
        is_cancelling = callable(cancelling) and bool(cancelling())

        if is_cancelling:
            with AsyncShieldCancellation():
                try:
                    if stream_aclose is not None:
                        await stream_aclose()
                finally:
                    await self._pool._release_connection(
                        self._connection, self._origin_key
                    )
        else:
            released = False
            try:
                if stream_aclose is not None:
                    await stream_aclose()
            except asyncio.CancelledError:
                with AsyncShieldCancellation():
                    try:
                        if stream_aclose is not None:
                            await stream_aclose()
                    finally:
                        released = True
                        await self._pool._release_connection(
                            self._connection, self._origin_key
                        )
                raise
            finally:
                if not released:
                    await self._pool._release_connection(
                        self._connection, self._origin_key
                    )


class OptimizedAsyncConnectionPool(httpcore.AsyncConnectionPool):
    """O(1) prototype AsyncConnectionPool fixing httpcore 1.0.9 pool bottlenecks.

    Supports both HTTP/1.1 keep-alive and HTTP/2 shared-connection multiplexing
    with strict O(1) global FIFO waiter fairness (zero cross-origin starvation).
    """

    def __init__(self, *args: typing.Any, **kwargs: typing.Any) -> None:
        super().__init__(*args, **kwargs)
        self._all_conns: set[AsyncConnectionInterface] = set()
        self._idle_by_origin: dict[OriginKey, dict[AsyncConnectionInterface, None]] = {}
        self._idle_order: dict[AsyncConnectionInterface, OriginKey] = {}
        self._reusable_by_origin: dict[
            OriginKey, dict[AsyncConnectionInterface, None]
        ] = {}
        self._waiters: dict[_PoolWaiter, None] = {}

    @property
    def connections(self) -> list[AsyncConnectionInterface]:
        return list(self._all_conns)

    def _add_idle(self, conn: AsyncConnectionInterface, key: OriginKey) -> None:
        origin_bucket = self._idle_by_origin.get(key)
        if origin_bucket is None:
            origin_bucket = {}
            self._idle_by_origin[key] = origin_bucket
        origin_bucket[conn] = None
        self._idle_order[conn] = key

    def _remove_idle(self, conn: AsyncConnectionInterface) -> None:
        key = self._idle_order.pop(conn, None)
        if key is not None:
            bucket = self._idle_by_origin.get(key)
            if bucket is not None:
                bucket.pop(conn, None)
                if not bucket:
                    del self._idle_by_origin[key]

    def _add_reusable(self, conn: AsyncConnectionInterface, key: OriginKey) -> None:
        bucket = self._reusable_by_origin.get(key)
        if bucket is None:
            bucket = {}
            self._reusable_by_origin[key] = bucket
        bucket[conn] = None

    def _remove_reusable(self, conn: AsyncConnectionInterface, key: OriginKey) -> None:
        bucket = self._reusable_by_origin.get(key)
        if bucket is not None:
            bucket.pop(conn, None)
            if not bucket:
                del self._reusable_by_origin[key]

    def _remove_conn(self, conn: AsyncConnectionInterface, key: OriginKey) -> None:
        self._all_conns.discard(conn)
        self._remove_idle(conn)
        self._remove_reusable(conn, key)

    def _pop_oldest_idle(self) -> AsyncConnectionInterface:
        oldest_conn, oldest_key = next(iter(self._idle_order.items()))
        self._remove_idle(oldest_conn)
        self._remove_reusable(oldest_conn, oldest_key)
        return oldest_conn

    def _is_multiplex_candidate(self, conn: AsyncConnectionInterface) -> bool:
        if not self._http2 or not conn.is_available():
            return False
        inner = getattr(conn, "_connection", None)
        return not isinstance(inner, AsyncHTTP11Connection)

    def _create_and_register(
        self, origin: Origin, key: OriginKey
    ) -> AsyncConnectionInterface:
        conn = self.create_connection(origin)
        self._all_conns.add(conn)
        if self._is_multiplex_candidate(conn):
            self._add_reusable(conn, key)
        return conn

    def _pop_live_waiter(self) -> _PoolWaiter | None:
        while self._waiters:
            waiter = next(iter(self._waiters))
            del self._waiters[waiter]
            if not waiter.cancelled and not waiter.future.done():
                return waiter
        return None

    def _peek_live_waiter(self) -> _PoolWaiter | None:
        while self._waiters:
            waiter = next(iter(self._waiters))
            if not waiter.cancelled and not waiter.future.done():
                return waiter
            del self._waiters[waiter]
        return None

    async def _close_if_any(self, closing: list[AsyncConnectionInterface]) -> None:
        if not closing:
            return
        with AsyncShieldCancellation():
            for conn in closing:
                await conn.aclose()

    async def _acquire_connection(
        self,
        origin: Origin,
        key: OriginKey,
        timeout: float | None,
    ) -> AsyncConnectionInterface:
        closing: list[AsyncConnectionInterface] = []

        # 0. HTTP/2 shared-connection multiplexing fast path: reuse an active or
        # connecting H2-capable connection for this origin when is_available()
        # and no earlier waiters are queued (preserves strict global FIFO).
        if self._http2 and not self._waiters:
            reusable_bucket = self._reusable_by_origin.get(key)
            if reusable_bucket:
                for conn in list(reusable_bucket):
                    if conn.is_closed() or conn.has_expired():
                        self._remove_conn(conn, key)
                        if not conn.is_closed():
                            closing.append(conn)
                        continue
                    if conn.is_available():
                        self._remove_idle(conn)
                        if closing:
                            await self._close_if_any(closing)
                        return conn
                    # Prune connections that are no longer available for sharing
                    # (e.g. negotiated HTTP/1.1 or GOAWAY draining), while keeping
                    # them in _all_conns until they finish and close!
                    self._remove_reusable(conn, key)

        # 1. O(1) pop warmest idle connection for this origin with lazy expiry check.
        origin_bucket = self._idle_by_origin.get(key)
        while origin_bucket:
            conn, _ = origin_bucket.popitem()
            del self._idle_order[conn]
            if not origin_bucket:
                del self._idle_by_origin[key]
                origin_bucket = None
            if conn.is_closed() or conn.has_expired() or not conn.is_available():
                self._remove_conn(conn, key)
                if not conn.is_closed():
                    closing.append(conn)
                continue
            if self._is_multiplex_candidate(conn):
                self._add_reusable(conn, key)
            if closing:
                await self._close_if_any(closing)
            return conn

        # 2. Create a new connection if under max_connections.
        if len(self._all_conns) < self._max_connections:
            conn = self._create_and_register(origin, key)
            if closing:
                await self._close_if_any(closing)
            return conn

        # 3. At max_connections with another origin idle -> evict oldest idle in O(1).
        if self._idle_order:
            evicted = self._pop_oldest_idle()
            self._all_conns.discard(evicted)
            closing.append(evicted)
            conn = self._create_and_register(origin, key)
            await self._close_if_any(closing)
            return conn

        if closing:
            await self._close_if_any(closing)

        # 4. Saturated -> enqueue O(1) global FIFO native asyncio.Future waiter.
        if timeout is not None and timeout <= 0:
            raise PoolTimeout("Timed out waiting for a connection.")

        loop = asyncio.get_running_loop()
        fut: asyncio.Future[AsyncConnectionInterface] = loop.create_future()
        waiter = _PoolWaiter(origin=origin, origin_key=key, future=fut)
        self._waiters[waiter] = None
        timer: asyncio.TimerHandle | None = None
        if timeout is not None:
            timer = loop.call_later(timeout, _on_waiter_timeout, self._waiters, waiter)

        try:
            return await fut
        except BaseException:
            waiter.cancelled = True
            self._waiters.pop(waiter, None)
            # Guard the handoff-vs-cancel race: if a releaser already handed us
            # a connection before CancelledError ran, return it cleanly!
            if fut.done() and not fut.cancelled() and fut.exception() is None:
                handed = fut.result()
                with AsyncShieldCancellation():
                    await self._release_connection(handed, key)
            raise
        finally:
            if timer is not None:
                timer.cancel()

    async def _release_connection(
        self,
        conn: AsyncConnectionInterface,
        key: OriginKey,
        *,
        owner_still_active: bool = False,
    ) -> None:
        # Invariant #4: ALWAYS check is_closed() BEFORE is_idle()!
        # AsyncHTTPConnection with _connect_failed=True reports BOTH True.
        if conn.is_closed():
            self._remove_conn(conn, key)
            if len(self._all_conns) < self._max_connections:
                waiter = self._pop_live_waiter()
                if waiter is not None:
                    new_conn = self._create_and_register(
                        waiter.origin, waiter.origin_key
                    )
                    waiter.future.set_result(new_conn)
            return

        if conn.is_idle():
            # Invariant #3 + errored-idle H2 guard: close idle connections when
            # max_keepalive_connections == 0 OR conn is unavailable (e.g. H2
            # errored-idle after ReadTimeout) instead of reusing or caching!
            if self._max_keepalive_connections <= 0 or not conn.is_available():
                self._remove_conn(conn, key)
                if len(self._all_conns) < self._max_connections:
                    waiter = self._pop_live_waiter()
                    if waiter is not None:
                        new_conn = self._create_and_register(
                            waiter.origin, waiter.origin_key
                        )
                        waiter.future.set_result(new_conn)
                await self._close_if_any([conn])
                return

            # Strict global FIFO fairness: always serve the oldest global waiter
            # first so a same-origin flood can NEVER starve another origin!
            waiter = self._pop_live_waiter()
            if waiter is not None:
                if waiter.origin_key == key:
                    if self._is_multiplex_candidate(conn):
                        self._add_reusable(conn, key)
                    waiter.future.set_result(conn)
                    return
                self._remove_conn(conn, key)
                new_conn = self._create_and_register(waiter.origin, waiter.origin_key)
                waiter.future.set_result(new_conn)
                await self._close_if_any([conn])
                return

            # No waiters: return to idle pool and enforce max_keepalive in O(1).
            self._add_idle(conn, key)
            if self._is_multiplex_candidate(conn):
                self._add_reusable(conn, key)
            else:
                self._remove_reusable(conn, key)
            evicted_list: list[AsyncConnectionInterface] = []
            while len(self._idle_order) > self._max_keepalive_connections:
                evicted = self._pop_oldest_idle()
                self._all_conns.discard(evicted)
                evicted_list.append(evicted)

            if evicted_list:
                await self._close_if_any(evicted_list)
            return

        # Connection is neither closed nor idle:
        # (a) Active HTTP/2 connection still serving sibling streams (or GOAWAY
        #     draining), OR (b) active HTTP/1.1 connection after a sibling hit
        #     ConnectionNotAvailable during ALPN negotiation.
        if owner_still_active:
            if not conn.is_available():
                self._remove_reusable(conn, key)
            return

        is_h2_conn = self._http2 and not isinstance(
            getattr(conn, "_connection", None), AsyncHTTP11Connection
        )
        if is_h2_conn:
            if conn.is_available():
                self._add_reusable(conn, key)
                head = self._peek_live_waiter()
                if head is not None and head.origin_key == key:
                    self._waiters.pop(head, None)
                    head.future.set_result(conn)
            else:
                # GOAWAY draining (or at H2 stream cap): prune from reusable
                # but KEEP in _all_conns (consuming its max_connections slot)
                # until the remaining streams finish and conn.is_closed()!
                self._remove_reusable(conn, key)
            return

        # Non-H2 connection that exited without returning to idle -> discard & close.
        self._remove_conn(conn, key)
        if len(self._all_conns) < self._max_connections:
            waiter = self._pop_live_waiter()
            if waiter is not None:
                new_conn = self._create_and_register(waiter.origin, waiter.origin_key)
                waiter.future.set_result(new_conn)
        await self._close_if_any([conn])

    async def handle_async_request(self, request: Request) -> Response:
        scheme = request.url.scheme.decode()
        if scheme == "":
            raise UnsupportedProtocol(
                "Request URL is missing an 'http://' or 'https://' protocol."
            )
        if scheme not in ("http", "https", "ws", "wss"):
            raise UnsupportedProtocol(
                f"Request URL has an unsupported protocol '{scheme}://'."
            )

        timeouts = request.extensions.get("timeout", {})
        pool_timeout = timeouts.get("pool", None)
        origin = request.url.origin
        key = _origin_key(origin)

        while True:
            conn = await self._acquire_connection(origin, key, pool_timeout)
            try:
                response = await conn.handle_async_request(request)
            except ConnectionNotAvailable:
                await self._release_connection(conn, key, owner_still_active=True)
                continue
            except BaseException:
                with AsyncShieldCancellation():
                    await self._release_connection(conn, key)
                raise
            break

        assert isinstance(response.stream, typing.AsyncIterable)
        return Response(
            status=response.status,
            headers=response.headers,
            content=_OptimizedPoolByteStream(
                stream=response.stream,
                connection=conn,
                origin_key=key,
                pool=self,
            ),
            extensions=response.extensions,
        )

    async def aclose(self) -> None:
        closing = list(self._all_conns)
        self._all_conns.clear()
        self._idle_by_origin.clear()
        self._idle_order.clear()
        self._reusable_by_origin.clear()
        waiters = list(self._waiters)
        self._waiters.clear()
        for waiter in waiters:
            waiter.cancelled = True
            if not waiter.future.done():
                waiter.future.cancel()
        await self._close_if_any(closing)


class FastLockOptimizedAsyncConnectionPool(OptimizedAsyncConnectionPool):
    """O(1) pool + zero-anyio fast lock on AsyncHTTPConnection/AsyncHTTP11Connection."""

    def create_connection(self, origin: Origin) -> AsyncConnectionInterface:
        return _FastLockAsyncHTTPConnection(
            origin=origin,
            ssl_context=self._ssl_context,
            keepalive_expiry=self._keepalive_expiry,
            http1=self._http1,
            http2=self._http2,
            retries=self._retries,
            local_address=self._local_address,
            uds=self._uds,
            network_backend=self._network_backend,
            socket_options=self._socket_options,
        )


# ---------------------------------------------------------------------------
# 3. Functional Parity Self-Checks
# ---------------------------------------------------------------------------


def _build_httpx_client(
    variant: str,
    *,
    max_connections: int,
    max_keepalive_connections: int,
    timeout: httpx.Timeout | None = None,
) -> tuple[httpx.AsyncClient, httpcore.AsyncConnectionPool]:
    limits = httpx.Limits(
        max_connections=max_connections,
        max_keepalive_connections=max_keepalive_connections,
        keepalive_expiry=30.0,
    )
    if variant == "httpx_default":
        transport = httpx.AsyncHTTPTransport(limits=limits, trust_env=False)
    elif variant == "httpx_optin_asyncio":
        transport = httpx.AsyncHTTPTransport(
            limits=limits,
            trust_env=False,
            network_backend=_AutoAsyncNetworkBackend(),
        )
    elif variant == "httpx_o1_pool":
        backend = _AutoAsyncNetworkBackend()
        transport = httpx.AsyncHTTPTransport(
            limits=limits,
            trust_env=False,
            network_backend=backend,
        )
        transport._pool = OptimizedAsyncConnectionPool(
            max_connections=max_connections,
            max_keepalive_connections=max_keepalive_connections,
            keepalive_expiry=30.0,
            network_backend=backend,
        )
    elif variant == "httpx_o1_pool_fastlock":
        backend = _AutoAsyncNetworkBackend()
        transport = httpx.AsyncHTTPTransport(
            limits=limits,
            trust_env=False,
            network_backend=backend,
        )
        transport._pool = FastLockOptimizedAsyncConnectionPool(
            max_connections=max_connections,
            max_keepalive_connections=max_keepalive_connections,
            keepalive_expiry=30.0,
            network_backend=backend,
        )
    else:
        raise ValueError(f"Unknown httpx variant: {variant}")

    client = httpx.AsyncClient(
        transport=transport,
        trust_env=False,
        timeout=timeout if timeout is not None else httpx.Timeout(30.0),
    )
    return client, transport._pool


async def _wait_server_sockets_zero(
    server: _LoopbackBenchServer, timeout: float = 2.0
) -> None:
    deadline = time.monotonic() + timeout
    while server.active_sockets > 0:
        if time.monotonic() >= deadline:
            raise AssertionError(
                f"Expected active_sockets == 0, still {server.active_sockets}"
            )
        await asyncio.sleep(0.01)


async def _run_parity_self_checks(server: _LoopbackBenchServer) -> dict[str, str]:
    """Verify 100% pool contract parity on both prototype pools before benchmarking."""
    results: dict[str, str] = {}
    url = f"{server.base_url}/small"

    for variant in ("httpx_o1_pool", "httpx_o1_pool_fastlock"):
        client, pool = _build_httpx_client(
            variant,
            max_connections=2,
            max_keepalive_connections=1,
            timeout=httpx.Timeout(connect=2.0, read=2.0, write=2.0, pool=2.0),
        )
        assert isinstance(pool, OptimizedAsyncConnectionPool)
        try:
            # 1. Hold 2 streams open -> exact max_connections=2 cap enforced.
            async with client.stream("GET", url) as r1:
                assert r1.status_code == 200
                async with client.stream("GET", url) as r2:
                    assert r2.status_code == 200
                    assert len(pool.connections) == 2
                    assert server.active_sockets == 2

                    # 2. Saturated 3rd request MUST raise PoolTimeout promptly.
                    t0 = time.monotonic()
                    timed_out = False
                    try:
                        await client.get(
                            url,
                            timeout=httpx.Timeout(
                                connect=2.0, read=2.0, write=2.0, pool=0.06
                            ),
                        )
                    except httpx.PoolTimeout:
                        timed_out = True
                    assert timed_out, f"{variant}: PoolTimeout did not fire!"
                    assert time.monotonic() - t0 < 1.0

                    # 3. Cancelled queued waiter MUST NOT leak a pool slot.
                    waiter_task = asyncio.create_task(client.get(url))
                    await asyncio.sleep(0.01)
                    assert len(pool._waiters) == 1
                    waiter_task.cancel()
                    try:
                        await waiter_task
                    except asyncio.CancelledError:
                        pass

                    # 4. Handoff-vs-cancel race: second waiter still completes cleanly!
                    w_cancel = asyncio.create_task(client.get(url))
                    w_keep = asyncio.create_task(client.get(url))
                    await asyncio.sleep(0.01)
                    await r2.aread()
                # r2 just released its connection; cancel w_cancel on same tick!
                w_cancel.cancel()
                try:
                    await w_cancel
                except asyncio.CancelledError:
                    pass
                resp_keep = await w_keep
                assert resp_keep.status_code == 200
                await r1.aread()

            # 5. After both streams close, max_keepalive_connections=1 MUST hold!
            assert len(pool.connections) == 1, (
                f"{variant}: expected 1 keepalive conn, got {len(pool.connections)}"
            )
            assert len(pool._idle_order) == 1

            # 6. Follow-up request reuses that single idle connection cleanly.
            r_reuse = await client.get(url)
            assert r_reuse.status_code == 200
            assert len(pool.connections) == 1
        finally:
            await client.aclose()

        # 7. Zero socket leaks on server after client close.
        await _wait_server_sockets_zero(server)
        results[variant] = "PASS (cap=2, keepalive=1, PoolTimeout, cancel-race, 0-leak)"

    return results


# ---------------------------------------------------------------------------
# 4. Profiling & Statistics Helpers
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class ImplStats:
    impl: str
    median_us: float
    p95_us: float
    min_us: float
    max_us: float
    req_per_sec: float
    ratio_vs_default: float
    ratio_vs_aiohttp: float
    round_us: list[float]


@dataclasses.dataclass(frozen=True)
class ScenarioResult:
    scenario: str
    concurrency: int
    pool_limit: int
    rounds: int
    requests_per_round: int
    implementations: dict[str, ImplStats]


@dataclasses.dataclass(frozen=True)
class ProfileSummary:
    scenario: str
    impl: str
    total_cpu_ms: float
    select_calls: int
    cancel_scope_enters: int
    anyio_lock_acquires: int
    layers: list[dict[str, typing.Any]]
    top_hotspots: list[dict[str, typing.Any]]


_LAYER_ORDER: tuple[str, ...] = (
    "httpx",
    "httpcore (+proto_pool)",
    "anyio (+sniffio)",
    "h11",
    "asyncio / OS socket",
    "stdlib / other",
)


def _percentile(values: list[float], pct: float) -> float:
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    k = (len(ordered) - 1) * (pct / 100.0)
    lo = math.floor(k)
    hi = math.ceil(k)
    if lo == hi:
        return ordered[lo]
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (k - lo)


def _classify_layer(
    code: types.CodeType | str,
    *,
    httpx_prefix_norm: str,
    proto_file_norm: str,
) -> str:
    if not isinstance(code, types.CodeType):
        desc = code.lower()
        if any(
            tok in desc
            for tok in (
                "_socket.",
                "socket.",
                "select.",
                "_overlapped.",
                "_asyncio.",
                "wsarecv",
                "wsasend",
                "getqueuedcompletionstatus",
            )
        ):
            return "asyncio / OS socket"
        return "stdlib / other"

    if code.co_filename.startswith("<"):
        return "stdlib / other"
    abs_norm = os.path.normcase(os.path.abspath(code.co_filename))
    if abs_norm == proto_file_norm:
        return "httpcore (+proto_pool)"
    if abs_norm.startswith(httpx_prefix_norm):
        return "httpx"

    posix = abs_norm.replace("\\", "/")
    if "/httpcore/" in posix:
        return "httpcore (+proto_pool)"
    if "/anyio/" in posix or "/sniffio/" in posix:
        return "anyio (+sniffio)"
    if "/h11/" in posix:
        return "h11"
    if "/asyncio/" in posix or posix.endswith(("/socket.py", "/selectors.py")):
        return "asyncio / OS socket"
    return "stdlib / other"


def _format_code(code: types.CodeType | str) -> str:
    if isinstance(code, types.CodeType):
        fname = pathlib.Path(code.co_filename).name
        qual = getattr(code, "co_qualname", code.co_name)
        return f"{fname}:{code.co_firstlineno}({qual})"
    return str(code)


def _extract_profile(
    prof: cProfile.Profile,
    *,
    scenario: str,
    impl: str,
    top_n: int = 10,
) -> ProfileSummary:
    httpx_prefix_norm = (
        os.path.normcase(
            os.path.abspath(str(pathlib.Path(httpx.__file__).resolve().parent))
        )
        + os.sep
    )
    proto_file_norm = os.path.normcase(os.path.abspath(__file__))
    layer_self: dict[str, float] = {k: 0.0 for k in _LAYER_ORDER}
    layer_calls: dict[str, int] = {k: 0 for k in _LAYER_ORDER}
    hotspots_raw: list[tuple[float, str, str, int, float]] = []

    select_calls = 0
    cancel_scope_enters = 0
    anyio_lock_acquires = 0
    total_self = 0.0

    for entry in prof.getstats():
        self_s = float(entry.inlinetime)
        tot_s = float(entry.totaltime)
        calls = int(entry.callcount)
        code = entry.code
        layer = _classify_layer(
            code,
            httpx_prefix_norm=httpx_prefix_norm,
            proto_file_norm=proto_file_norm,
        )
        layer_self[layer] += self_s
        layer_calls[layer] += calls
        total_self += self_s

        name = _format_code(code)
        if "select.select" in name:
            select_calls += calls
        if isinstance(code, types.CodeType):
            qual = getattr(code, "co_qualname", code.co_name)
            posix = code.co_filename.replace("\\", "/")
            if "/anyio/" in posix and qual == "CancelScope.__enter__":
                cancel_scope_enters += calls
            if "/anyio/" in posix and qual in ("Lock.acquire", "Lock.acquire_nowait"):
                anyio_lock_acquires += calls

        hotspots_raw.append((self_s, layer, name, calls, tot_s))

    denom = total_self if total_self > 0 else 1.0
    layers = [
        {
            "layer": k,
            "self_ms": round(layer_self[k] * 1000.0, 3),
            "share_pct": round((layer_self[k] / denom) * 100.0, 1),
            "calls": layer_calls[k],
        }
        for k in _LAYER_ORDER
    ]
    hotspots_raw.sort(key=lambda item: item[0], reverse=True)
    top_hotspots = [
        {
            "func": func,
            "layer": layer,
            "calls": calls,
            "self_ms": round(self_s * 1000.0, 3),
            "total_ms": round(tot_s * 1000.0, 3),
            "share_pct": round((self_s / denom) * 100.0, 1),
        }
        for self_s, layer, func, calls, tot_s in hotspots_raw[:top_n]
    ]
    return ProfileSummary(
        scenario=scenario,
        impl=impl,
        total_cpu_ms=round(total_self * 1000.0, 3),
        select_calls=select_calls,
        cancel_scope_enters=cancel_scope_enters,
        anyio_lock_acquires=anyio_lock_acquires,
        layers=layers,
        top_hotspots=top_hotspots,
    )


# ---------------------------------------------------------------------------
# 5. Benchmark Execution Engine
# ---------------------------------------------------------------------------

IMPL_ORDER: tuple[str, ...] = (
    "httpx_default",
    "httpx_optin_asyncio",
    "httpx_o1_pool",
    "httpx_o1_pool_fastlock",
    "aiohttp",
)


async def _run_httpx_workload(
    client: httpx.AsyncClient,
    url: str,
    requests_per_round: int,
    concurrency: int,
) -> None:
    if concurrency <= 1:
        for _ in range(requests_per_round):
            resp = await client.get(url)
            if resp.status_code != 200:
                raise RuntimeError(f"Unexpected status {resp.status_code}")
        return

    sem = asyncio.Semaphore(concurrency)

    async def _one() -> None:
        async with sem:
            resp = await client.get(url)
            if resp.status_code != 200:
                raise RuntimeError(f"Unexpected status {resp.status_code}")

    await asyncio.gather(*(_one() for _ in range(requests_per_round)))


async def _run_aiohttp_workload(
    session: aiohttp.ClientSession,
    url: str,
    requests_per_round: int,
    concurrency: int,
) -> None:
    if concurrency <= 1:
        for _ in range(requests_per_round):
            async with session.get(url) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"Unexpected aiohttp status {resp.status}")
                await resp.read()
        return

    sem = asyncio.Semaphore(concurrency)

    async def _one() -> None:
        async with sem:
            async with session.get(url) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"Unexpected aiohttp status {resp.status}")
                await resp.read()

    await asyncio.gather(*(_one() for _ in range(requests_per_round)))


async def _run_scenario(
    *,
    scenario: str,
    concurrency: int,
    pool_limit: int,
    requests_per_round: int,
    rounds: int,
    warmup: int,
    enable_profile: bool,
    server: _LoopbackBenchServer,
) -> tuple[ScenarioResult, list[ProfileSummary]]:
    url = f"{server.base_url}/small"

    async with contextlib.AsyncExitStack() as stack:
        httpx_clients: dict[str, httpx.AsyncClient] = {}
        for variant in IMPL_ORDER[:-1]:
            client, _ = _build_httpx_client(
                variant,
                max_connections=pool_limit,
                max_keepalive_connections=pool_limit,
            )
            httpx_clients[variant] = await stack.enter_async_context(client)

        aiohttp_session = await stack.enter_async_context(
            aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(limit=pool_limit, force_close=False),
                trust_env=False,
            )
        )

        async def _exec(impl: str) -> None:
            if impl == "aiohttp":
                await _run_aiohttp_workload(
                    aiohttp_session, url, requests_per_round, concurrency
                )
            else:
                await _run_httpx_workload(
                    httpx_clients[impl], url, requests_per_round, concurrency
                )

        samples: dict[str, list[float]] = {impl: [] for impl in IMPL_ORDER}
        profiles: list[ProfileSummary] = []

        # Warm up every client pool cleanly before timed measurement rounds.
        for _ in range(warmup):
            for impl in IMPL_ORDER:
                await _exec(impl)

        # Paired rotating rounds to cancel host CPU frequency / thermal drift.
        for r in range(rounds):
            shift = r % len(IMPL_ORDER)
            order = list(IMPL_ORDER[shift:] + IMPL_ORDER[:shift])
            if r % 2 == 1:
                order.reverse()
            for impl in order:
                t0 = time.perf_counter()
                await _exec(impl)
                dt_us = ((time.perf_counter() - t0) * 1_000_000.0) / requests_per_round
                samples[impl].append(dt_us)

        if enable_profile:
            for impl in IMPL_ORDER[:-1]:
                prof = cProfile.Profile()
                prof.enable()
                try:
                    await _exec(impl)
                finally:
                    prof.disable()
                profiles.append(_extract_profile(prof, scenario=scenario, impl=impl))

    await _wait_server_sockets_zero(server)

    medians = {impl: statistics.median(samples[impl]) for impl in IMPL_ORDER}
    def_med = medians["httpx_default"]
    aio_med = medians["aiohttp"]

    impl_stats: dict[str, ImplStats] = {}
    for impl in IMPL_ORDER:
        med = medians[impl]
        p95 = _percentile(samples[impl], 95.0)
        req_s = 1_000_000.0 / med if med > 0 else 0.0
        impl_stats[impl] = ImplStats(
            impl=impl,
            median_us=round(med, 2),
            p95_us=round(p95, 2),
            min_us=round(min(samples[impl]), 2),
            max_us=round(max(samples[impl]), 2),
            req_per_sec=round(req_s, 1),
            ratio_vs_default=round(med / def_med, 3) if def_med > 0 else 0.0,
            ratio_vs_aiohttp=round(med / aio_med, 3) if aio_med > 0 else 0.0,
            round_us=[round(v, 2) for v in samples[impl]],
        )

    return (
        ScenarioResult(
            scenario=scenario,
            concurrency=concurrency,
            pool_limit=pool_limit,
            rounds=rounds,
            requests_per_round=requests_per_round,
            implementations=impl_stats,
        ),
        profiles,
    )


async def _run_all(
    *,
    rounds: int,
    warmup: int,
    scale: float,
    scenario_filter: str | None,
    enable_profile: bool,
) -> dict[str, typing.Any]:
    server = _LoopbackBenchServer()
    server.start()
    try:
        parity = await _run_parity_self_checks(server)

        specs: list[tuple[str, int, int, int]] = [
            ("keepalive_small", 1, 1, max(10, int(round(500 * scale)))),
            ("concurrent_pool_8", 8, 8, max(16, int(round(400 * scale)))),
            ("concurrent_pool_32", 32, 32, max(32, int(round(640 * scale)))),
            ("saturated_conc64_pool32", 64, 32, max(64, int(round(640 * scale)))),
        ]

        results: list[ScenarioResult] = []
        profiles: list[ProfileSummary] = []
        for name, conc, pool_lim, reqs in specs:
            if scenario_filter and scenario_filter not in name:
                continue
            res, scen_profiles = await _run_scenario(
                scenario=name,
                concurrency=conc,
                pool_limit=pool_lim,
                requests_per_round=reqs,
                rounds=rounds,
                warmup=warmup,
                enable_profile=enable_profile,
                server=server,
            )
            results.append(res)
            profiles.extend(scen_profiles)

        metadata = {
            "python_version": platform.python_version(),
            "platform": platform.platform(),
            "httpx_version": httpx.__version__,
            "httpcore_version": httpcore.__version__,
            "aiohttp_version": aiohttp.__version__,
            "pairing": "rotating_alternating_same_process",
            "rounds": rounds,
            "warmup": warmup,
            "scale": scale,
            "profiled": enable_profile,
            "timestamp_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        }
    finally:
        server.stop()

    payload: dict[str, typing.Any] = {
        "metadata": metadata,
        "parity_checks": parity,
        "results": [dataclasses.asdict(r) for r in results],
    }
    if profiles:
        payload["profiles"] = [dataclasses.asdict(p) for p in profiles]
    return payload


def _format_markdown(report: dict[str, typing.Any]) -> str:
    meta = report["metadata"]
    lines = [
        (
            "## HTTPX / httpcore O(1) AsyncConnectionPool Prototype Benchmark "
            f"(Python {meta['python_version']}, httpx {meta['httpx_version']}, "
            f"httpcore {meta['httpcore_version']}, aiohttp {meta['aiohttp_version']})"
        ),
        "",
        (
            f"- Rounds: `{meta['rounds']}` (rotating paired same-process), "
            f"Warmup: `{meta['warmup']}`, Scale: `{meta['scale']}`"
        ),
        "- Parity Self-Checks:",
    ]
    for k, v in report["parity_checks"].items():
        lines.append(f"  - `{k}`: **{v}**")

    for res in report["results"]:
        lines.extend(
            [
                "",
                (
                    f"### `{res['scenario']}` "
                    f"(conc=`{res['concurrency']}`, pool=`{res['pool_limit']}`, "
                    f"reqs/rnd=`{res['requests_per_round']}`)"
                ),
                "",
                (
                    "| Variant | Median (us/req) | P95 (us) | Req/s | "
                    "vs `httpx_default` | vs `aiohttp` |"
                ),
                "|---|---:|---:|---:|---:|---:|",
            ]
        )
        for impl in IMPL_ORDER:
            s = res["implementations"][impl]
            speedup = 1.0 / s["ratio_vs_default"] if s["ratio_vs_default"] > 0 else 0.0
            lines.append(
                f"| `{impl}` | {s['median_us']:,.2f} | {s['p95_us']:,.2f} | "
                f"{s['req_per_sec']:,.1f} | "
                f"{s['ratio_vs_default']:.2f}x ({speedup:.2f}x faster) | "
                f"**{s['ratio_vs_aiohttp']:.2f}x** |"
            )

    if report.get("profiles"):
        lines.extend(
            [
                "",
                "### Profile Counters (`select.select`, `CancelScope`, `anyio.Lock`)",
                "",
                (
                    "| Scenario | Variant | Total CPU (ms) | `select.select` | "
                    "`CancelScope.__enter__` | `anyio.Lock` | "
                    "`httpcore` % | `anyio` % |"
                ),
                "|---|---|---:|---:|---:|---:|---:|---:|",
            ]
        )
        for p in report["profiles"]:
            layer_map = {item["layer"]: item["share_pct"] for item in p["layers"]}
            lines.append(
                f"| `{p['scenario']}` | `{p['impl']}` | {p['total_cpu_ms']:.2f} | "
                f"{p['select_calls']:,} | {p['cancel_scope_enters']:,} | "
                f"{p['anyio_lock_acquires']:,} | "
                f"{layer_map.get('httpcore (+proto_pool)', 0.0):.1f}% | "
                f"{layer_map.get('anyio (+sniffio)', 0.0):.1f}% |"
            )
    return "\n".join(lines)


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Local non-invasive O(1) httpcore AsyncConnectionPool prototype."
    )
    parser.add_argument(
        "--rounds",
        type=int,
        default=5,
        help="Rotating paired measurement rounds per scenario (default: 5).",
    )
    parser.add_argument(
        "--warmup",
        type=int,
        default=1,
        help="Warmup iterations per implementation (default: 1).",
    )
    parser.add_argument(
        "--scale",
        type=float,
        default=1.0,
        help="Workload scale factor (default: 1.0; e.g. 0.1 for smoke).",
    )
    parser.add_argument(
        "--filter",
        type=str,
        default=None,
        help="Optional substring filter on scenario name.",
    )
    parser.add_argument(
        "--profile",
        action="store_true",
        help="Collect cProfile layer & syscall/lock counters for httpx variants.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit structured JSON output.",
    )
    parser.add_argument(
        "--output",
        type=pathlib.Path,
        default=None,
        help="Optional output file path.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    report = asyncio.run(
        _run_all(
            rounds=args.rounds,
            warmup=args.warmup,
            scale=args.scale,
            scenario_filter=args.filter,
            enable_profile=args.profile,
        )
    )
    text = json.dumps(report, indent=2) if args.as_json else _format_markdown(report)
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text + "\n", encoding="utf-8")
    sys.stdout.write(text + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
