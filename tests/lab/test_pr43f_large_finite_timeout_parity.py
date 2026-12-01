from __future__ import annotations

import math
import socket
import threading
import typing

import anyio
import pytest

import httpx
from httpx._transports._asyncio_backend import _AsyncIONetworkBackend
from httpx._transports.default import _normalize_timeout_extension


class _TinyLoopbackServer:
    def __init__(self) -> None:
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(16)
        self._sock.settimeout(0.2)
        self.port = self._sock.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}/ok"
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def __enter__(self) -> _TinyLoopbackServer:
        self._thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self._stop.set()
        self._sock.close()
        self._thread.join(timeout=2.0)

    def _serve(self) -> None:
        payload = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok"
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except OSError:
                continue
            with conn:
                conn.settimeout(1.0)
                try:
                    conn.recv(4096)
                    conn.sendall(payload)
                except OSError:  # pragma: no cover
                    pass


def test_pr43f_normalize_timeout_extension_overflow_and_huge_int() -> None:
    # At ceiling (2_147_483.0) -> fast path returns exact same dict
    ext_ok: dict[str, typing.Any] = {
        "timeout": {"connect": 2_147_483.0, "read": 5.0, "write": 1, "pool": None}
    }
    assert _normalize_timeout_extension(ext_ok, clamp_negative=False) is ext_ok

    # Above OS ceiling (2_147_484.0, 1e7, 1e308, 10**400, math.inf) -> None
    orig_timeout: dict[str, typing.Any] = {
        "connect": 1e308,
        "read": 10**400,
        "write": 2_147_484.0,
        "pool": math.inf,
    }
    ext_big: dict[str, typing.Any] = {"timeout": orig_timeout}
    norm = _normalize_timeout_extension(ext_big, clamp_negative=False)
    assert norm is not ext_big
    assert norm["timeout"] == {
        "connect": None,
        "read": None,
        "write": None,
        "pool": None,
    }
    assert orig_timeout["connect"] == 1e308

    # NaN still rejected; timeout=None is stripped cleanly without mutating caller dict
    with pytest.raises(ValueError, match="NaN"):
        _normalize_timeout_extension(
            {"timeout": {"connect": float("nan")}}, clamp_negative=False
        )
    ext_none: dict[str, typing.Any] = {"timeout": None}
    assert _normalize_timeout_extension(ext_none, clamp_negative=False) == {}
    assert ext_none == {"timeout": None}


def test_pr43f_four_way_large_finite_timeout_no_overflow_parity() -> None:
    timeouts: tuple[httpx.Timeout, ...] = (
        httpx.Timeout(1e308),
        httpx.Timeout(10**400),
        httpx.Timeout(1e7),
        httpx.Timeout(2_147_483.0),
        httpx.Timeout(5.0, pool=1e308),
    )

    async def _run_async(url: str, *, use_opt_in: bool = False) -> None:
        for t in timeouts:
            transport = (
                httpx.AsyncHTTPTransport(
                    trust_env=False,
                    network_backend=_AsyncIONetworkBackend(),
                )
                if use_opt_in
                else httpx.AsyncHTTPTransport(trust_env=False)
            )
            async with httpx.AsyncClient(
                transport=transport, timeout=t, trust_env=False
            ) as client:
                resp = await client.get(url)
                assert resp.status_code == 200
                assert resp.content == b"ok"

    with _TinyLoopbackServer() as server:
        # 1. Sync HTTPTransport
        for t in timeouts:
            with httpx.Client(timeout=t, trust_env=False) as client:
                resp = client.get(server.url)
                assert resp.status_code == 200
                assert resp.content == b"ok"

        # 2. Async default (AnyIO/asyncio)
        anyio.run(_run_async, server.url, backend="asyncio")

        # 3. Async opt-in native asyncio backend
        async def _run_opt_in() -> None:
            await _run_async(server.url, use_opt_in=True)

        anyio.run(_run_opt_in, backend="asyncio")

        # 4. Async Trio
        anyio.run(_run_async, server.url, backend="trio")
