from __future__ import annotations

import asyncio
import io
import pathlib
import ssl
import tempfile
import typing

import httpcore
import pytest

import httpx
from httpx._transports._asyncio_backend import _AsyncIOProtocol, _AsyncIOStream


class _FakeTransport(asyncio.Transport):
    def __init__(self, *, closing: bool = False) -> None:
        super().__init__()
        self._closing = closing
        self.closed = False
        self.aborted = False

    def is_closing(self) -> bool:
        return self._closing

    def close(self) -> None:
        self._closing = True
        self.closed = True

    def abort(self) -> None:
        self._closing = True
        self.aborted = True

    def get_write_buffer_size(self) -> int:
        return 0


class _FakeStartTLSLoop:
    def __init__(
        self,
        real_loop: asyncio.AbstractEventLoop,
        start_tls_impl: typing.Callable[
            ..., typing.Coroutine[typing.Any, typing.Any, typing.Any]
        ],
    ) -> None:
        self._real_loop = real_loop
        self._start_tls_impl = start_tls_impl

    def start_tls(self, *args: typing.Any, **kwargs: typing.Any) -> typing.Any:
        return self._start_tls_impl(*args, **kwargs)

    def create_task(self, coro: typing.Any) -> asyncio.Task[typing.Any]:
        return self._real_loop.create_task(coro)

    def call_later(
        self,
        delay: float,
        callback: typing.Callable[..., typing.Any],
        *args: typing.Any,
    ) -> asyncio.TimerHandle:
        return self._real_loop.call_later(delay, callback, *args)


def test_pr57c_start_tls_concurrent_aclose_and_closing_transport_abort() -> None:
    ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ssl_ctx.check_hostname = False
    ssl_ctx.verify_mode = ssl.CERT_NONE

    async def _run() -> None:
        real_loop = asyncio.get_running_loop()

        # 1. Concurrent aclose() while loop.start_tls() is in flight
        started = asyncio.Event()
        release = asyncio.Event()
        new_tr_race = _FakeTransport()

        async def _slow_start_tls(
            *_args: typing.Any, **_kwargs: typing.Any
        ) -> asyncio.Transport:
            started.set()
            await release.wait()
            return new_tr_race

        old_tr_race = _FakeTransport()
        proto_race = _AsyncIOProtocol()
        proto_race.connection_made(old_tr_race)
        stream_race = _AsyncIOStream(
            typing.cast(
                asyncio.AbstractEventLoop, _FakeStartTLSLoop(real_loop, _slow_start_tls)
            ),
            old_tr_race,
            proto_race,
        )

        tls_task = asyncio.create_task(
            stream_race.start_tls(ssl_ctx, server_hostname="example.com", timeout=5.0)
        )
        await started.wait()
        await stream_race.aclose()
        release.set()

        with pytest.raises(
            httpcore.ConnectError, match="Stream was closed during TLS handshake"
        ):
            await tls_task

        assert new_tr_race.aborted is True
        assert old_tr_race.closed is True
        assert proto_race.closed is True
        assert proto_race.closed_locally is True
        assert stream_race._transport is old_tr_race

        # 2. Peer immediate close_notify (clean remote EOF, NOT local aclose)
        #    must still return the stream so callers can read EOF cleanly.
        eof_tr = _FakeTransport(closing=True)
        old_tr_eof = _FakeTransport()
        proto_eof = _AsyncIOProtocol()
        proto_eof.connection_made(old_tr_eof)

        async def _peer_eof_start_tls(
            *_args: typing.Any, **_kwargs: typing.Any
        ) -> asyncio.Transport:
            proto_eof.eof_received()
            proto_eof.connection_lost(None)
            return eof_tr

        stream_eof = _AsyncIOStream(
            typing.cast(
                asyncio.AbstractEventLoop,
                _FakeStartTLSLoop(real_loop, _peer_eof_start_tls),
            ),
            old_tr_eof,
            proto_eof,
        )

        eof_result = await stream_eof.start_tls(ssl_ctx, server_hostname="example.com")
        assert eof_result is stream_eof
        assert stream_eof._transport is eof_tr
        assert eof_tr.aborted is False
        assert await stream_eof.read(16) == b""
        await stream_eof.aclose()

        # 3. Normal open new_transport succeeds and installs new_transport
        ok_tr = _FakeTransport()

        async def _ok_start_tls(
            *_args: typing.Any, **_kwargs: typing.Any
        ) -> asyncio.Transport:
            return ok_tr

        old_tr_ok = _FakeTransport()
        proto_ok = _AsyncIOProtocol()
        proto_ok.connection_made(old_tr_ok)
        stream_ok = _AsyncIOStream(
            typing.cast(
                asyncio.AbstractEventLoop, _FakeStartTLSLoop(real_loop, _ok_start_tls)
            ),
            old_tr_ok,
            proto_ok,
        )

        result = await stream_ok.start_tls(ssl_ctx, server_hostname="example.com")
        assert result is stream_ok
        assert stream_ok._transport is ok_tr
        assert proto_ok.transport is ok_tr
        assert ok_tr.aborted is False
        await stream_ok.aclose()
        assert ok_tr.closed is True

    asyncio.run(_run())


def test_pr57c_closed_bytesio_multipart_parity_sync_and_async(
    tmp_path: pathlib.Path,
) -> None:
    # Closed file parity baseline: regular file & SpooledTemporaryFile
    sample_path = tmp_path / "sample.bin"
    sample_path.write_bytes(b"payload")
    closed_file = sample_path.open("rb")
    closed_file.close()

    closed_spooled = tempfile.SpooledTemporaryFile(max_size=64, mode="w+b")
    closed_spooled.write(b"payload")
    closed_spooled.close()

    closed_bio = io.BytesIO(b"payload")
    closed_bio.close()

    for stream in (closed_file, closed_spooled, closed_bio):
        req = httpx.Request(
            "POST",
            "https://example.com/upload",
            files={"f": ("a.bin", stream)},
        )
        assert req.headers.get("transfer-encoding") == "chunked"
        assert "content-length" not in req.headers

    # Sync & Async Client.build_request parity with closed BytesIO
    closed_bio_sync = io.BytesIO(b"sync-body")
    closed_bio_sync.close()
    closed_bio_async = io.BytesIO(b"async-body")
    closed_bio_async.close()

    with httpx.Client(trust_env=False) as sync_client:
        sync_req = sync_client.build_request(
            "POST",
            "https://example.com/upload",
            files={"f": ("a.bin", closed_bio_sync)},
        )
        assert sync_req.headers.get("transfer-encoding") == "chunked"
        assert "content-length" not in sync_req.headers
        assert isinstance(sync_req.stream, httpx.SyncByteStream)
        with pytest.raises(ValueError, match="closed file"):
            sync_req.read()
        with pytest.raises(httpx.StreamConsumed):
            list(sync_req.stream)

    async def _run_async() -> None:
        async with httpx.AsyncClient(trust_env=False) as async_client:
            async_req = async_client.build_request(
                "POST",
                "https://example.com/upload",
                files={"f": ("a.bin", closed_bio_async)},
            )
            assert async_req.headers.get("transfer-encoding") == "chunked"
            assert "content-length" not in async_req.headers
            assert isinstance(async_req.stream, httpx.AsyncByteStream)
            with pytest.raises(ValueError, match="closed file"):
                await async_req.aread()
            with pytest.raises(httpx.StreamConsumed):
                _ = [chunk async for chunk in async_req.stream]

        # Open BytesIO fast path still computes Content-Length without moving cursor
        # and remains replayable in both Sync and Async streaming.
        open_bio = io.BytesIO(b"0123456789")
        open_bio.seek(4)
        open_req = httpx.Request(
            "POST",
            "https://example.com/upload",
            files={"f": ("a.bin", open_bio)},
        )
        assert open_bio.tell() == 4
        assert "content-length" in open_req.headers
        expected_len = int(open_req.headers["content-length"])
        assert isinstance(open_req.stream, httpx.SyncByteStream)
        assert isinstance(open_req.stream, httpx.AsyncByteStream)
        first_sync = b"".join(open_req.stream)
        second_async = b"".join([chunk async for chunk in open_req.stream])
        assert len(first_sync) == expected_len
        assert second_async == first_sync
        assert b"0123456789" in first_sync

    asyncio.run(_run_async())
