from __future__ import annotations

import typing

import pytest

import httpx
from httpx._types import SyncByteStream


class _TrackingSyncStream(SyncByteStream):
    def __init__(self) -> None:
        self.close_count = 0

    def __iter__(self) -> typing.Iterator[bytes]:
        yield b"payload"  # pragma: no cover

    def close(self) -> None:
        self.close_count += 1


class _FailingCloseSyncStream(SyncByteStream):
    def __iter__(self) -> typing.Iterator[bytes]:
        yield b"payload"  # pragma: no cover

    def close(self) -> None:
        raise OSError("close failed")


@pytest.mark.anyio
async def test_pr58x2_async_client_closes_mismatched_sync_request_stream() -> None:
    # 1. AsyncClient._send_single_request closes mismatched SyncByteStream
    s_client = _TrackingSyncStream()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200))
    ) as client:
        with pytest.raises(RuntimeError, match="AsyncClient"):
            await client.post("https://example.com/", content=s_client)
    assert s_client.close_count == 1

    # 2. Failing SyncByteStream.close() must not mask the mismatch RuntimeError
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200))
    ) as client2:
        with pytest.raises(RuntimeError, match="AsyncClient"):
            await client2.post(
                "https://example.com/", content=_FailingCloseSyncStream()
            )

    # 3. Non-SyncByteStream object raises RuntimeError cleanly without crashing
    req_bad = httpx.Request("POST", "https://example.com/")
    req_bad.stream = typing.cast(typing.Any, object())
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200))
    ) as client3:
        with pytest.raises(RuntimeError, match="AsyncClient"):
            await client3.send(req_bad)
