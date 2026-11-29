from __future__ import annotations

import inspect
import os
import subprocess
import sys
import typing

import pytest

import httpx


class _TrackedSyncStream(httpx.SyncByteStream):
    def __init__(self) -> None:
        self.iterated = False
        self.closed = False

    def __iter__(self) -> typing.Iterator[bytes]:
        self.iterated = True  # pragma: no cover
        yield b"sync"  # pragma: no cover

    def close(self) -> None:
        self.closed = True


class _TrackedAsyncStream(httpx.AsyncByteStream):
    def __init__(self) -> None:
        self.iterated = False
        self.closed = False

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        self.iterated = True  # pragma: no cover
        yield b"async"  # pragma: no cover

    async def aclose(self) -> None:
        self.closed = True


def test_pr30a_http_transport_rejects_async_and_invalid_streams_without_consuming() -> (
    None
):
    with httpx.HTTPTransport() as transport:
        # 1. Explicit AsyncByteStream fails fast BEFORE URL/pool handling & close
        async_stream = _TrackedAsyncStream()
        req_async = httpx.Request("POST", "http://", stream=async_stream)
        with pytest.raises(
            RuntimeError,
            match=(
                r"Attempted to send an async request with an HTTPTransport instance\."
            ),
        ):
            transport.handle_request(req_async)
        assert async_stream.iterated is False
        assert async_stream.closed is False

        # 2. Async generator body (AsyncIteratorByteStream) remains unstarted
        async def _agen() -> typing.AsyncGenerator[bytes, None]:
            yield b"chunk"  # pragma: no cover

        agen = _agen()
        req_agen = httpx.Request("POST", "http://example.test/", content=agen)
        with pytest.raises(
            RuntimeError,
            match=(
                r"Attempted to send an async request with an HTTPTransport instance\."
            ),
        ):
            transport.handle_request(req_agen)
        assert inspect.getasyncgenstate(agen) == inspect.AGEN_CREATED

        # 3. Arbitrary non-SyncByteStream object fails fast with RuntimeError
        req_invalid = httpx.Request("GET", "http://example.test/")
        req_invalid.stream = typing.cast(typing.Any, object())
        with pytest.raises(
            RuntimeError,
            match=(
                r"Attempted to send an async request with an HTTPTransport instance\."
            ),
        ):
            transport.handle_request(req_invalid)

        # 4. Valid SyncByteStream passes the polarity guard (reaches URL check)
        valid_sync = _TrackedSyncStream()
        req_valid = httpx.Request("POST", "http://", stream=valid_sync)
        with pytest.raises(httpx.LocalProtocolError, match="missing a host"):
            transport.handle_request(req_valid)
        assert valid_sync.iterated is False
        assert valid_sync.closed is True


@pytest.mark.anyio
async def test_pr30a_async_http_transport_rejects_sync_and_invalid_streams() -> None:
    async with httpx.AsyncHTTPTransport() as transport:
        # 1. Explicit SyncByteStream fails fast BEFORE URL/pool handling & close
        sync_stream = _TrackedSyncStream()
        req_sync = httpx.Request("POST", "http://", stream=sync_stream)
        with pytest.raises(
            RuntimeError,
            match=(
                r"Attempted to send a sync request with an AsyncHTTPTransport"
                r" instance\."
            ),
        ):
            await transport.handle_async_request(req_sync)
        assert sync_stream.iterated is False
        assert sync_stream.closed is False

        # 2. Sync generator body (IteratorByteStream) remains unstarted
        def _sgen() -> typing.Generator[bytes, None, None]:
            yield b"chunk"  # pragma: no cover

        sgen = _sgen()
        try:
            req_sgen = httpx.Request("POST", "http://example.test/", content=sgen)
            with pytest.raises(
                RuntimeError,
                match=(
                    r"Attempted to send a sync request with an AsyncHTTPTransport"
                    r" instance\."
                ),
            ):
                await transport.handle_async_request(req_sgen)
            assert inspect.getgeneratorstate(sgen) == inspect.GEN_CREATED
        finally:
            sgen.close()

        # 3. Arbitrary non-AsyncByteStream object fails fast with RuntimeError
        req_invalid = httpx.Request("GET", "http://example.test/")
        req_invalid.stream = typing.cast(typing.Any, object())
        with pytest.raises(
            RuntimeError,
            match=(
                r"Attempted to send a sync request with an AsyncHTTPTransport"
                r" instance\."
            ),
        ):
            await transport.handle_async_request(req_invalid)

        # 4. Valid AsyncByteStream passes the polarity guard (reaches URL check)
        valid_async = _TrackedAsyncStream()
        req_valid = httpx.Request("POST", "http://", stream=valid_async)
        with pytest.raises(httpx.LocalProtocolError, match="missing a host"):
            await transport.handle_async_request(req_valid)
        assert valid_async.iterated is False
        assert valid_async.closed is True


def test_pr30a_python_optimized_mode_enforces_transport_stream_polarity() -> None:
    """Under `python -O`, HTTPTransport/AsyncHTTPTransport MUST enforce polarity."""
    script = """
import anyio
import httpx

class TrackedSync(httpx.SyncByteStream):
    def __init__(self):
        self.iterated = False
        self.closed = False

    def __iter__(self):
        self.iterated = True
        yield b"s"

    def close(self):
        self.closed = True

class TrackedAsync(httpx.AsyncByteStream):
    def __init__(self):
        self.iterated = False
        self.closed = False

    async def __aiter__(self):
        self.iterated = True
        yield b"a"

    async def aclose(self):
        self.closed = True

if __debug__:
    raise SystemExit("Expected python -O (__debug__ must be False)")

with httpx.HTTPTransport() as sync_transport:
    a_stream = TrackedAsync()
    req = httpx.Request("POST", "http://", stream=a_stream)
    try:
        sync_transport.handle_request(req)
    except RuntimeError as exc:
        if "async request with an HTTPTransport instance" not in str(exc):
            raise SystemExit(f"Unexpected sync message: {exc!r}")
    else:
        raise SystemExit("Expected RuntimeError for HTTPTransport with AsyncByteStream")
    if a_stream.iterated or a_stream.closed:
        raise SystemExit("AsyncByteStream was consumed or closed on polarity error")

async def check_async():
    async with httpx.AsyncHTTPTransport() as async_transport:
        s_stream = TrackedSync()
        req = httpx.Request("POST", "http://", stream=s_stream)
        try:
            await async_transport.handle_async_request(req)
        except RuntimeError as exc:
            if "sync request with an AsyncHTTPTransport instance" not in str(exc):
                raise SystemExit(f"Unexpected async message: {exc!r}")
        else:
            raise SystemExit(
                "Expected RuntimeError for AsyncHTTPTransport with SyncByteStream"
            )
        if s_stream.iterated or s_stream.closed:
            raise SystemExit("SyncByteStream was consumed or closed on polarity error")

for backend in ("asyncio", "trio"):
    anyio.run(check_async, backend=backend)

print("PYTHON_O_TRANSPORT_POLARITY_OK")
"""
    env = os.environ.copy()
    env["PYTHONPATH"] = os.path.dirname(
        os.path.dirname(os.path.abspath(httpx.__file__))
    )
    proc = subprocess.run(
        [sys.executable, "-O", "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r}\nstdout={proc.stdout!r}"
    assert proc.stdout.strip() == "PYTHON_O_TRANSPORT_POLARITY_OK"
