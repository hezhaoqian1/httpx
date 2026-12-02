from __future__ import annotations

import typing
import warnings

import pytest

import httpx
from httpx._types import AsyncByteStream, SyncByteStream


class _TrackingSyncStream(SyncByteStream):
    def __init__(self) -> None:
        self.close_count = 0

    def __iter__(self) -> typing.Iterator[bytes]:
        yield b"payload"  # pragma: no cover

    def close(self) -> None:
        self.close_count += 1


class _TrackingAsyncStream(AsyncByteStream):
    def __init__(self) -> None:
        self.close_count = 0

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        yield b"payload"  # pragma: no cover

    async def aclose(self) -> None:
        self.close_count += 1


def _make_suspended_sync_gen(events: list[str]) -> typing.Generator[bytes, None, None]:
    def _gen() -> typing.Generator[bytes, None, None]:
        try:
            yield b"first"
            yield b"second"  # pragma: no cover
        finally:
            events.append("closed")

    g = _gen()
    assert next(g) == b"first"
    return g


async def _make_suspended_async_gen(
    events: list[str],
) -> typing.AsyncGenerator[bytes, None]:
    async def _gen() -> typing.AsyncGenerator[bytes, None]:
        try:
            yield b"first"
            yield b"second"  # pragma: no cover
        finally:
            events.append("closed")

    g = _gen()
    assert await anext(g) == b"first"
    return g


def test_pr58x1_early_error_closes_non_mapping_data_sync() -> None:
    s_req = _TrackingSyncStream()
    s_stream = _TrackingSyncStream()
    s_api_req = _TrackingSyncStream()
    s_api_stream = _TrackingSyncStream()
    gen_events: list[str] = []
    g_req = _make_suspended_sync_gen(gen_events)

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with httpx.Client() as client:
            with pytest.raises(httpx.InvalidURL):
                client.request(
                    "POST",
                    "https://example.com\n",
                    data=typing.cast(typing.Any, s_req),
                )
            with pytest.raises(httpx.InvalidURL):
                with client.stream(
                    "POST",
                    "https://example.com\n",
                    data=typing.cast(typing.Any, s_stream),
                ):
                    pass  # pragma: no cover
            with pytest.raises(httpx.InvalidURL):
                client.request(
                    "POST",
                    "https://example.com\n",
                    data=typing.cast(typing.Any, g_req),
                )
            with pytest.raises(httpx.InvalidURL):
                client.request("POST", "https://example.com\n", data={"k": "v"})

        with pytest.raises(TypeError):
            httpx.request(
                "POST",
                "https://example.com/",
                data=typing.cast(typing.Any, s_api_req),
                verify=typing.cast(typing.Any, 123),
            )
        with pytest.raises(TypeError):
            with httpx.stream(
                "POST",
                "https://example.com/",
                data=typing.cast(typing.Any, s_api_stream),
                verify=typing.cast(typing.Any, 123),
            ):
                pass  # pragma: no cover

    assert s_req.close_count == 1
    assert s_stream.close_count == 1
    assert s_api_req.close_count == 1
    assert s_api_stream.close_count == 1
    assert gen_events == ["closed"]


@pytest.mark.anyio
async def test_pr58x1_early_error_closes_non_mapping_data_async() -> None:
    a_req = _TrackingAsyncStream()
    a_stream = _TrackingAsyncStream()
    s_mismatch = _TrackingSyncStream()
    gen_events: list[str] = []
    ag_req = await _make_suspended_async_gen(gen_events)

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        async with httpx.AsyncClient() as client:
            with pytest.raises(httpx.InvalidURL):
                await client.request(
                    "POST",
                    "https://example.com\n",
                    data=typing.cast(typing.Any, a_req),
                )
            with pytest.raises(httpx.InvalidURL):
                async with client.stream(
                    "POST",
                    "https://example.com\n",
                    data=typing.cast(typing.Any, a_stream),
                ):
                    pass  # pragma: no cover
            with pytest.raises(httpx.InvalidURL):
                await client.request(
                    "POST",
                    "https://example.com\n",
                    data=typing.cast(typing.Any, ag_req),
                )
            with pytest.raises(httpx.InvalidURL):
                await client.request(
                    "POST",
                    "https://example.com\n",
                    data=typing.cast(typing.Any, s_mismatch),
                )
            with pytest.raises(httpx.InvalidURL):
                await client.request("POST", "https://example.com\n", data={"k": "v"})

    assert a_req.close_count == 1
    assert a_stream.close_count == 1
    assert s_mismatch.close_count == 1
    assert gen_events == ["closed"]
