from __future__ import annotations

import typing

import httpcore
import pytest

import httpx


@pytest.mark.anyio
async def test_pr58x4_sync_async_negative_timeout_pool_timeout_parity() -> None:
    with pytest.raises(httpx.PoolTimeout) as sync_exc:
        with httpx.Client(
            limits=httpx.Limits(max_connections=0),
            timeout=httpx.Timeout(-1.0),
            trust_env=False,
        ) as client:
            client.get("http://127.0.0.1:1/")

    with pytest.raises(httpx.PoolTimeout) as async_exc:
        async with httpx.AsyncClient(
            limits=httpx.Limits(max_connections=0),
            timeout=httpx.Timeout(-1.0),
            trust_env=False,
        ) as aclient:
            await aclient.get("http://127.0.0.1:1/")

    assert str(sync_exc.value) == str(async_exc.value)
    assert "pool_timeout=0.0s" in str(sync_exc.value)


@pytest.mark.anyio
async def test_pr58x4_sync_async_transport_forwarded_negative_timeout_parity() -> None:
    seen_sync: list[typing.Mapping[str, typing.Any]] = []
    seen_async: list[typing.Mapping[str, typing.Any]] = []

    class _SyncCapturePool:
        def handle_request(self, req: httpcore.Request) -> httpcore.Response:
            seen_sync.append(req.extensions)
            return httpcore.Response(200, content=b"ok")

        def __enter__(self) -> _SyncCapturePool:
            return self

        def __exit__(self, *args: object) -> None:
            pass

    class _AsyncCapturePool:
        async def handle_async_request(
            self, req: httpcore.Request
        ) -> httpcore.Response:
            seen_async.append(req.extensions)
            return httpcore.Response(200, content=b"ok")

        async def __aenter__(self) -> _AsyncCapturePool:
            return self

        async def __aexit__(self, *args: object) -> None:
            pass

    sync_transport = httpx.HTTPTransport()
    sync_transport._pool = typing.cast(typing.Any, _SyncCapturePool())
    async_transport = httpx.AsyncHTTPTransport()
    async_transport._pool = typing.cast(typing.Any, _AsyncCapturePool())

    neg_timeout = httpx.Timeout(connect=-2.5, read=-1.0, write=-0.5, pool=-3.0)
    with httpx.Client(transport=sync_transport, timeout=neg_timeout) as client:
        r_sync = client.get("http://example.com/")
    async with httpx.AsyncClient(
        transport=async_transport, timeout=neg_timeout
    ) as aclient:
        r_async = await aclient.get("http://example.com/")

    assert r_sync.status_code == 200
    assert r_async.status_code == 200
    assert seen_sync == seen_async
    assert seen_sync[0]["timeout"] == {
        "connect": 0.0,
        "read": 0.0,
        "write": 0.0,
        "pool": 0.0,
    }
