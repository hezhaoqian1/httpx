from __future__ import annotations

import inspect
import io
import typing

import pytest

import httpx


class _TrackedSyncStream(httpx.SyncByteStream):
    def __init__(self) -> None:
        self.closed = 0

    def __iter__(self) -> typing.Iterator[bytes]:
        yield b"sync"  # pragma: no cover

    def close(self) -> None:
        self.closed += 1


class _TrackedAsyncStream(httpx.AsyncByteStream):
    def __init__(self) -> None:
        self.closed = 0

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        yield b"async"  # pragma: no cover

    async def aclose(self) -> None:
        self.closed += 1


def test_pr45f_sync_client_send_closes_stream_on_pre_dispatch_error() -> None:
    # 1. Invalid auth closes custom SyncByteStream
    s_bad_auth = _TrackedSyncStream()
    with httpx.Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(200)),
        trust_env=False,
    ) as client:
        # Normal default & explicit follow_redirects sanity check
        assert client.get("https://example.com/ok").status_code == 200
        assert (
            client.get("https://example.com/ok", follow_redirects=True).status_code
            == 200
        )

        with pytest.raises(TypeError, match='Invalid "auth" argument'):
            client.post(
                "https://example.com/upload",
                content=s_bad_auth,
                auth=typing.cast(typing.Any, 123),
            )
    assert s_bad_auth.closed == 1

    # 2. Sending on a closed Client closes custom SyncByteStream
    s_closed = _TrackedSyncStream()
    with pytest.raises(RuntimeError, match="client has been closed"):
        client.post("https://example.com/upload", content=s_closed)
    assert s_closed.closed == 1

    # 3. Unstarted sync generator & caller io.BytesIO remain open (PR-12/PR-35B)
    def unstarted_gen() -> typing.Generator[bytes, None, None]:
        yield b"chunk"  # pragma: no cover

    gen = unstarted_gen()
    bio = io.BytesIO(b"keep-open")
    with pytest.raises(RuntimeError, match="client has been closed"):
        client.post("https://example.com/gen", content=gen)
    with pytest.raises(RuntimeError, match="client has been closed"):
        client.post("https://example.com/bio", content=bio)
    assert inspect.getgeneratorstate(gen) == inspect.GEN_CREATED
    assert not bio.closed
    gen.close()


@pytest.mark.anyio
async def test_pr45f_async_client_send_closes_stream_on_pre_dispatch_error() -> None:
    # 1. Invalid auth closes custom AsyncByteStream
    s_bad_auth = _TrackedAsyncStream()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200)),
        trust_env=False,
    ) as client:
        assert (await client.get("https://example.com/ok")).status_code == 200
        assert (
            await client.get("https://example.com/ok", follow_redirects=True)
        ).status_code == 200

        with pytest.raises(TypeError, match='Invalid "auth" argument'):
            await client.post(
                "https://example.com/upload",
                content=s_bad_auth,
                auth=typing.cast(typing.Any, 123),
            )
    assert s_bad_auth.closed == 1

    # 2. Sending on a closed AsyncClient closes custom AsyncByteStream
    s_closed = _TrackedAsyncStream()
    with pytest.raises(RuntimeError, match="client has been closed"):
        await client.post("https://example.com/upload", content=s_closed)
    assert s_closed.closed == 1

    # 3. Unstarted async generator remains GEN_CREATED (PR-12/PR-35B)
    async def unstarted_agen() -> typing.AsyncGenerator[bytes, None]:
        yield b"chunk"  # pragma: no cover

    agen = unstarted_agen()
    with pytest.raises(RuntimeError, match="client has been closed"):
        await client.post("https://example.com/agen", content=agen)
    assert inspect.getasyncgenstate(agen) == inspect.AGEN_CREATED
    await agen.aclose()
