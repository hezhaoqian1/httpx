from __future__ import annotations

import asyncio
import typing

import httpcore
import pytest

import httpx
from httpx._transports._asyncio_backend import _AsyncIONetworkBackend


@pytest.mark.parametrize(
    "bad_local_address",
    [123, b"127.0.0.1", ("127.0.0.1", 0), object(), True],
)
def test_pr45h_non_str_local_address_raises_type_error_before_ssl(
    bad_local_address: typing.Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom_ssl(*args: typing.Any, **kwargs: typing.Any) -> typing.NoReturn:
        raise AssertionError(
            "create_ssl_context should not be called"
        )  # pragma: no cover

    monkeypatch.setattr("httpx._transports.default.create_ssl_context", _boom_ssl)

    with pytest.raises(TypeError, match="Invalid type for 'local_address'"):
        httpx.HTTPTransport(local_address=bad_local_address, trust_env=False)

    with pytest.raises(TypeError, match="Invalid type for 'local_address'"):
        httpx.AsyncHTTPTransport(local_address=bad_local_address, trust_env=False)


@pytest.mark.parametrize(
    "nul_local_address",
    ["127.0.0.1\x00", "\x00", "[::1]\x00"],
)
def test_pr45h_nul_local_address_raises_value_error_before_ssl(
    nul_local_address: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom_ssl(*args: typing.Any, **kwargs: typing.Any) -> typing.NoReturn:
        raise AssertionError(
            "create_ssl_context should not be called"
        )  # pragma: no cover

    monkeypatch.setattr("httpx._transports.default.create_ssl_context", _boom_ssl)

    with pytest.raises(ValueError, match="must not contain NUL bytes"):
        httpx.HTTPTransport(local_address=nul_local_address, trust_env=False)

    with pytest.raises(ValueError, match="must not contain NUL bytes"):
        httpx.AsyncHTTPTransport(local_address=nul_local_address, trust_env=False)


@pytest.mark.anyio
@pytest.mark.parametrize("valid_local_address", [None, "127.0.0.1", "::1", "[::1]"])
async def test_pr45h_valid_local_address_accepted_sync_and_async(
    valid_local_address: str | None,
) -> None:
    with httpx.HTTPTransport(
        local_address=valid_local_address, trust_env=False
    ) as sync_transport:
        assert sync_transport._pool is not None

    async with httpx.AsyncHTTPTransport(
        local_address=valid_local_address, trust_env=False
    ) as async_transport:
        assert async_transport._pool is not None


def test_pr45h_asyncio_backend_connect_tcp_nul_host_and_local_address() -> None:
    async def _run() -> None:
        backend = _AsyncIONetworkBackend()

        with pytest.raises(httpcore.ConnectError, match="Invalid host"):
            await backend.connect_tcp("127.0.0.1\x00", 80, timeout=1.0)

        with pytest.raises(httpcore.ConnectError, match="Invalid local_address"):
            await backend.connect_tcp(
                "127.0.0.1", 80, timeout=1.0, local_address="127.0.0.1\x00"
            )

        # NaN timeout validation on valid host/local_address stays ValueError
        with pytest.raises(ValueError, match="NaN"):
            await backend.connect_tcp(
                "127.0.0.1", 80, timeout=float("nan"), local_address="127.0.0.1"
            )

    asyncio.run(_run())
