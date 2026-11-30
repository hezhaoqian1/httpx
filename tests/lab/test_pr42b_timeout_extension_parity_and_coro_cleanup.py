from __future__ import annotations

import asyncio
import gc
import math
import socket
import threading
import time
import typing
import warnings

import anyio
import pytest
import trio

import httpx
from httpx._transports._asyncio_backend import (
    _AsyncIONetworkBackend,
    _await_with_timeout,
)
from httpx._transports.default import _normalize_timeout_extension


def test_pr42b_four_way_pool_nan_and_non_numeric_timeout_extension_parity() -> None:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(16)
    port = srv.getsockname()[1]
    stop = threading.Event()
    srv.settimeout(0.1)

    def serve() -> None:
        while not stop.is_set():
            try:
                conn, _ = srv.accept()
            except OSError:
                continue

            def _handle(s: socket.socket) -> None:
                try:
                    s.settimeout(1.0)
                    s.recv(1024)
                    time.sleep(0.15)
                    s.sendall(
                        b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n"
                        b"Connection: close\r\n\r\nok"
                    )
                except OSError:  # pragma: no cover
                    pass
                finally:
                    s.close()

            threading.Thread(target=_handle, args=(conn,), daemon=True).start()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{port}/"
    nan_ext: dict[str, typing.Any] = {
        "timeout": {"connect": 5.0, "read": 5.0, "write": 5.0, "pool": math.nan}
    }
    bad_type_ext: dict[str, typing.Any] = {"timeout": {"connect": "bad"}}

    try:
        # 1. Sync HTTPTransport (exhausted pool -> ValueError, NOT PoolTimeout)
        with httpx.Client(
            transport=httpx.HTTPTransport(limits=httpx.Limits(max_connections=1)),
            trust_env=False,
        ) as client:
            with client.stream("GET", url):
                with pytest.raises(ValueError, match="NaN"):
                    client.send(httpx.Request("GET", url, extensions=nan_ext))
            with pytest.raises(TypeError, match="Invalid timeout value"):
                client.send(httpx.Request("GET", url, extensions=bad_type_ext))

        # 2-4. AnyIO asyncio, opt-in _AsyncIONetworkBackend, and Trio
        async def _check_async(nb: typing.Any = None) -> None:
            async with httpx.AsyncClient(
                transport=httpx.AsyncHTTPTransport(
                    limits=httpx.Limits(max_connections=1),
                    network_backend=nb,
                ),
                trust_env=False,
            ) as client:
                async with client.stream("GET", url):
                    with pytest.raises(ValueError, match="NaN"):
                        await client.send(httpx.Request("GET", url, extensions=nan_ext))
                with pytest.raises(TypeError, match="Invalid timeout value"):
                    await client.send(
                        httpx.Request("GET", url, extensions=bad_type_ext)
                    )

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            anyio.run(_check_async, None, backend="asyncio")
            asyncio.run(_check_async(_AsyncIONetworkBackend()))
            trio.run(_check_async, None)
            gc.collect()

        unawaited = [
            str(w.message) for w in caught if "was never awaited" in str(w.message)
        ]
        assert unawaited == []
    finally:
        stop.set()
        srv.close()
        thread.join(timeout=2.0)


def test_pr42b_normalize_timeout_extension_and_await_with_timeout_coro_close() -> None:
    # 1. Valid None / numeric timeouts pass through without copying
    ext_valid: dict[str, typing.Any] = {
        "timeout": {"connect": 1.0, "read": None, "write": 2, "pool": 0.5}
    }
    assert _normalize_timeout_extension(ext_valid, clamp_negative=True) is ext_valid

    # 2. NaN and bool / non-numeric values fail eagerly across all timeout keys
    for bad_val, exc_cls in (
        (math.nan, ValueError),
        (float("nan"), ValueError),
        ("bad", TypeError),
        (True, TypeError),
        (False, TypeError),
    ):
        orig: dict[str, typing.Any] = {"timeout": {"read": bad_val}}
        with pytest.raises(exc_cls):
            _normalize_timeout_extension(orig, clamp_negative=False)
        assert orig["timeout"]["read"] is bad_val

    # 3. Direct _await_with_timeout closes unawaited coroutine on invalid timeout types
    async def _run_direct() -> None:
        loop = asyncio.get_running_loop()

        async def _dummy() -> str:
            return "never"  # pragma: no cover

        for bad_to, exc_cls in (
            ("bad", TypeError),
            (True, TypeError),
            (math.nan, ValueError),
            (0.0, TimeoutError),
        ):
            coro = _dummy()
            with pytest.raises(exc_cls):
                await _await_with_timeout(coro, bad_to, loop)  # type: ignore[arg-type]

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        asyncio.run(_run_direct())
        gc.collect()

    unawaited = [
        str(w.message) for w in caught if "was never awaited" in str(w.message)
    ]
    assert unawaited == []
