from __future__ import annotations

import asyncio

import httpcore
import pytest

from httpx._transports._asyncio_backend import _AsyncIONetworkBackend


@pytest.mark.parametrize("bad_host", [123, b"127.0.0.1", None, ["127.0.0.1"]])
def test_pr65b_connect_tcp_rejects_non_str_host(bad_host: object) -> None:
    async def _run() -> None:
        backend = _AsyncIONetworkBackend()
        with pytest.raises(TypeError, match="host must be str"):
            await backend.connect_tcp(
                host=bad_host,  # type: ignore[arg-type]
                port=80,
                timeout=0.05,
            )

    asyncio.run(_run())


@pytest.mark.parametrize("bad_local", [123, b"127.0.0.1", ["127.0.0.1"]])
def test_pr65b_connect_tcp_rejects_non_str_local_address(bad_local: object) -> None:
    async def _run() -> None:
        backend = _AsyncIONetworkBackend()
        with pytest.raises(TypeError, match="local_address must be str"):
            await backend.connect_tcp(
                host="127.0.0.1",
                port=80,
                local_address=bad_local,  # type: ignore[arg-type]
                timeout=0.05,
            )

    asyncio.run(_run())


@pytest.mark.parametrize("bad_path", [123, b"/tmp/x.sock", None])
def test_pr65b_connect_unix_socket_rejects_non_str_path(bad_path: object) -> None:
    async def _run() -> None:
        backend = _AsyncIONetworkBackend()
        with pytest.raises(TypeError, match="path must be str"):
            await backend.connect_unix_socket(
                path=bad_path,  # type: ignore[arg-type]
                timeout=0.05,
            )

    asyncio.run(_run())


def test_pr65b_connect_unix_socket_rejects_nul_path() -> None:
    async def _run() -> None:
        backend = _AsyncIONetworkBackend()
        with pytest.raises(httpcore.ConnectError, match="Invalid host"):
            await backend.connect_tcp(host="127.0.0.1\x00", port=80, timeout=0.05)
        with pytest.raises(httpcore.ConnectError, match="Invalid local_address"):
            await backend.connect_tcp(
                host="127.0.0.1",
                port=80,
                local_address="127.0.0.1\x00",
                timeout=0.05,
            )
        with pytest.raises(httpcore.ConnectError, match="Invalid unix socket path"):
            await backend.connect_unix_socket(path="/tmp/bad\x00.sock", timeout=0.05)

    asyncio.run(_run())
