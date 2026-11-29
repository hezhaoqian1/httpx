from __future__ import annotations

import io
import os
import socket
import tempfile
import typing

import pytest

import httpx
from httpx._multipart import FileField, MultipartStream


class _SeeklessReader:
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = list(chunks)
        self._index = 0

    def read(self, size: int = -1) -> bytes:
        if self._index >= len(self._chunks):
            return b""
        chunk = self._chunks[self._index]
        self._index += 1
        return chunk


class _UnseekableReader:
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = list(chunks)
        self._index = 0

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        raise io.UnsupportedOperation("not seekable")

    def read(self, size: int = -1) -> bytes:
        if self._index >= len(self._chunks):
            return b""
        chunk = self._chunks[self._index]
        self._index += 1
        return chunk


class _FlakySeekReader:
    """Seekable on read 1, raises OSError on subsequent seeks."""

    def __init__(self, data: bytes) -> None:
        self._data = data
        self._seeks = 0
        self._done = False

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        self._seeks += 1
        if self._seeks > 1:
            raise OSError("underlying stream became unseekable")
        self._done = False
        return offset

    def read(self, size: int = -1) -> bytes:
        if self._done:
            return b""
        self._done = True
        return self._data


class _NonSeekableFlagReader:
    """Reports seekable() == False even though a no-op seek() attribute exists."""

    seek = staticmethod(int)

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = list(chunks)
        self._index = 0

    def seekable(self) -> bool:
        return False

    def read(self, size: int = -1) -> bytes:
        if self._index >= len(self._chunks):
            return b""
        chunk = self._chunks[self._index]
        self._index += 1
        return chunk


def _consume_sync_request_stream(request: httpx.Request) -> bytes:
    return b"".join(typing.cast(httpx.SyncByteStream, request.stream))


async def _consume_async_request_stream(request: httpx.Request) -> bytes:
    return b"".join(
        [c async for c in typing.cast(httpx.AsyncByteStream, request.stream)]
    )


class _StreamingSyncTransport(httpx.BaseTransport):
    def __init__(
        self, handler: typing.Callable[[httpx.Request], httpx.Response]
    ) -> None:
        self._handler = handler

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        return self._handler(request)


class _StreamingAsyncTransport(httpx.AsyncBaseTransport):
    def __init__(
        self,
        handler: typing.Callable[[httpx.Request], typing.Awaitable[httpx.Response]],
    ) -> None:
        self._handler = handler

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return await self._handler(request)


@pytest.mark.anyio
async def test_pr38b_nonseekable_multipart_raises_stream_consumed() -> None:
    # 1. FileField preserves __slots__ (no __dict__)
    ff_slot = FileField("f", ("a.bin", b"ok"))
    assert not hasattr(ff_slot, "__dict__")

    # 2. Direct FileField.render_data() & MultipartStream sync/async replay
    reader_classes: tuple[type[typing.Any], ...] = (
        _SeeklessReader,
        _UnseekableReader,
        _NonSeekableFlagReader,
    )
    for reader_cls in reader_classes:
        ff = FileField(
            "f",
            (
                "data.bin",
                typing.cast(typing.Any, reader_cls([b"hello-", b"world"])),
                "application/octet-stream",
            ),
        )
        assert list(ff.render_data()) == [b"hello-", b"world"]
        with pytest.raises(httpx.StreamConsumed):
            list(ff.render_data())

        stream_sync = MultipartStream(
            data={},
            files={
                "f": (
                    "data.bin",
                    typing.cast(typing.Any, reader_cls([b"hello-", b"world"])),
                    "application/octet-stream",
                )
            },
            boundary=b"PR38B",
        )
        assert stream_sync.get_content_length() is None
        first_sync = b"".join(stream_sync)
        assert b"\r\n\r\nhello-world\r\n" in first_sync
        with pytest.raises(httpx.StreamConsumed):
            b"".join(stream_sync)

        stream_async = MultipartStream(
            data={},
            files={
                "f": (
                    "data.bin",
                    typing.cast(typing.Any, reader_cls([b"hello-", b"world"])),
                    "application/octet-stream",
                )
            },
            boundary=b"PR38B",
        )
        first_async = b"".join([c async for c in stream_async])
        assert b"\r\n\r\nhello-world\r\n" in first_async
        with pytest.raises(httpx.StreamConsumed):
            _ = [c async for c in stream_async]

    # 3. Reader seekable on read 1 that raises OSError on read 2 raises StreamConsumed
    ff_flaky = FileField(
        "f",
        (
            "flaky.bin",
            typing.cast(typing.Any, _FlakySeekReader(b"once")),
            "application/octet-stream",
        ),
    )
    assert list(ff_flaky.render_data()) == [b"once"]
    with pytest.raises(httpx.StreamConsumed):
        list(ff_flaky.render_data())

    # 4. Real OS pipe (os.pipe) & socket.makefile("rb") raise StreamConsumed on replay
    r_fd, w_fd = os.pipe()
    os.write(w_fd, b"pipe-payload")
    os.close(w_fd)
    with os.fdopen(r_fd, "rb") as pipe_file:
        pipe_stream = MultipartStream(
            data={},
            files={"f": ("pipe.bin", pipe_file, "application/octet-stream")},
            boundary=b"PIPE38B",
        )
        assert b"\r\n\r\npipe-payload\r\n" in b"".join(pipe_stream)
        with pytest.raises(httpx.StreamConsumed):
            b"".join(pipe_stream)

    s1, s2 = socket.socketpair()
    try:
        s2.sendall(b"sock-payload")
        s2.close()
        with s1.makefile("rb") as sock_file:
            sock_stream = MultipartStream(
                data={},
                files={"f": ("sock.bin", sock_file, "application/octet-stream")},
                boundary=b"SOCK38B",
            )
            assert b"\r\n\r\nsock-payload\r\n" in b"".join(sock_stream)
            with pytest.raises(httpx.StreamConsumed):
                b"".join(sock_stream)
    finally:
        s1.close()


@pytest.mark.anyio
async def test_pr38b_redirect_and_digest_auth_replay_nonseekable_vs_seekable() -> None:
    # 1. 307 / 308 redirects with consumed non-seekable file raise StreamConsumed
    for status_code in (307, 308):
        for reader_cls in (_SeeklessReader, _UnseekableReader):
            seen_sync: list[bytes] = []

            def sync_redirect(
                request: httpx.Request,
                _code: int = status_code,
                _seen: list[bytes] = seen_sync,
            ) -> httpx.Response:
                _seen.append(_consume_sync_request_stream(request))
                return httpx.Response(_code, headers={"Location": "/hop2"})

            with httpx.Client(
                transport=_StreamingSyncTransport(sync_redirect),
                follow_redirects=True,
                trust_env=False,
            ) as client:
                with pytest.raises(httpx.StreamConsumed):
                    client.post(
                        "https://upload.test/hop1",
                        files={
                            "f": (
                                "a.bin",
                                typing.cast(typing.Any, reader_cls([b"secret-data"])),
                                "application/octet-stream",
                            )
                        },
                    )
            assert len(seen_sync) == 1
            assert b"\r\n\r\nsecret-data\r\n" in seen_sync[0]

            seen_async: list[bytes] = []

            async def async_redirect(
                request: httpx.Request,
                _code: int = status_code,
                _seen: list[bytes] = seen_async,
            ) -> httpx.Response:
                _seen.append(await _consume_async_request_stream(request))
                return httpx.Response(_code, headers={"Location": "/hop2"})

            async with httpx.AsyncClient(
                transport=_StreamingAsyncTransport(async_redirect),
                follow_redirects=True,
                trust_env=False,
            ) as aclient:
                with pytest.raises(httpx.StreamConsumed):
                    await aclient.post(
                        "https://upload.test/hop1",
                        files={
                            "f": (
                                "a.bin",
                                typing.cast(typing.Any, reader_cls([b"secret-data"])),
                                "application/octet-stream",
                            )
                        },
                    )
            assert len(seen_async) == 1
            assert b"\r\n\r\nsecret-data\r\n" in seen_async[0]

    # 2. DigestAuth 401 retry after consuming non-seekable file raises StreamConsumed
    def sync_digest(request: httpx.Request) -> httpx.Response:
        _consume_sync_request_stream(request)
        return httpx.Response(
            401,
            headers={"WWW-Authenticate": 'Digest realm="r", nonce="n1", qop="auth"'},
        )

    with httpx.Client(
        transport=_StreamingSyncTransport(sync_digest),
        auth=httpx.DigestAuth("u", "p"),
        trust_env=False,
    ) as client:
        with pytest.raises(httpx.StreamConsumed):
            client.post(
                "https://upload.test/auth",
                files={
                    "f": (
                        "a.bin",
                        typing.cast(typing.Any, _UnseekableReader([b"auth-body"])),
                        "application/octet-stream",
                    )
                },
            )

    async def async_digest(request: httpx.Request) -> httpx.Response:
        await _consume_async_request_stream(request)
        return httpx.Response(
            401,
            headers={"WWW-Authenticate": 'Digest realm="r", nonce="n1", qop="auth"'},
        )

    async with httpx.AsyncClient(
        transport=_StreamingAsyncTransport(async_digest),
        auth=httpx.DigestAuth("u", "p"),
        trust_env=False,
    ) as aclient:
        with pytest.raises(httpx.StreamConsumed):
            await aclient.post(
                "https://upload.test/auth",
                files={
                    "f": (
                        "a.bin",
                        typing.cast(typing.Any, _UnseekableReader([b"auth-body"])),
                        "application/octet-stream",
                    )
                },
            )

    # 3. ASGITransport: skip-receive 307 preserves unconsumed non-seekable file,
    #    while reading receive() on hop 1 raises StreamConsumed on hop 2.
    async def asgi_app(
        scope: typing.MutableMapping[str, typing.Any],
        receive: typing.Callable[
            [], typing.Awaitable[typing.MutableMapping[str, typing.Any]]
        ],
        send: typing.Callable[
            [typing.MutableMapping[str, typing.Any]], typing.Awaitable[None]
        ],
    ) -> None:
        path = scope["path"]
        if path == "/skip-307":
            await send(
                {
                    "type": "http.response.start",
                    "status": 307,
                    "headers": [(b"location", b"/final")],
                }
            )
            await send({"type": "http.response.body", "body": b""})
            return
        body = bytearray()
        while True:
            msg = await receive()
            body.extend(msg.get("body", b""))
            if not msg.get("more_body", False):
                break
        if path == "/read-307":
            await send(
                {
                    "type": "http.response.start",
                    "status": 307,
                    "headers": [(b"location", b"/final")],
                }
            )
            await send({"type": "http.response.body", "body": b""})
            return
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": bytes(body)})

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=asgi_app),
        follow_redirects=True,
        trust_env=False,
    ) as aclient:
        large_prefix = b"x" * 70000
        r_skip = await aclient.post(
            "http://asgi.test/skip-307",
            files={
                "f": (
                    "a.bin",
                    typing.cast(
                        typing.Any,
                        _UnseekableReader([large_prefix, b"unconsumed-ok"]),
                    ),
                    "application/octet-stream",
                )
            },
        )
        assert r_skip.status_code == 200
        assert (b"\r\n\r\n" + large_prefix + b"unconsumed-ok\r\n") in r_skip.content

        with pytest.raises(httpx.StreamConsumed):
            await aclient.post(
                "http://asgi.test/read-307",
                files={
                    "f": (
                        "a.bin",
                        typing.cast(typing.Any, _UnseekableReader([b"consumed-fail"])),
                        "application/octet-stream",
                    )
                },
            )

    # 4. Seekable TemporaryFile, BytesIO, bytes, and str STILL replay cleanly on 307
    def sync_echo_307(request: httpx.Request) -> httpx.Response:
        body = _consume_sync_request_stream(request)
        if request.url.path == "/hop1":
            return httpx.Response(307, headers={"Location": "/hop2"})
        return httpx.Response(200, content=body)

    async def async_echo_307(request: httpx.Request) -> httpx.Response:
        body = await _consume_async_request_stream(request)
        if request.url.path == "/hop1":
            return httpx.Response(307, headers={"Location": "/hop2"})
        return httpx.Response(200, content=body)

    with tempfile.TemporaryFile() as tmpf:
        tmpf.write(b"disk-replay")
        with httpx.Client(
            transport=_StreamingSyncTransport(sync_echo_307),
            follow_redirects=True,
            trust_env=False,
        ) as client:
            r_ok = client.post(
                "https://upload.test/hop1",
                files={
                    "disk": ("d.bin", tmpf, "application/octet-stream"),
                    "bio": ("b.bin", io.BytesIO(b"bio-replay")),
                    "raw": ("r.bin", b"raw-replay"),
                    "txt": ("t.txt", "str-replay"),
                },
            )
        assert r_ok.status_code == 200
        assert b"\r\n\r\ndisk-replay\r\n" in r_ok.content
        assert b"\r\n\r\nbio-replay\r\n" in r_ok.content
        assert b"\r\n\r\nraw-replay\r\n" in r_ok.content
        assert b"\r\n\r\nstr-replay\r\n" in r_ok.content

        async with httpx.AsyncClient(
            transport=_StreamingAsyncTransport(async_echo_307),
            follow_redirects=True,
            trust_env=False,
        ) as aclient:
            ar_ok = await aclient.post(
                "https://upload.test/hop1",
                files={
                    "disk": ("d.bin", tmpf, "application/octet-stream"),
                    "bio": ("b.bin", io.BytesIO(b"bio-replay")),
                    "raw": ("r.bin", b"raw-replay"),
                    "txt": ("t.txt", "str-replay"),
                },
            )
        assert ar_ok.status_code == 200
        assert b"\r\n\r\ndisk-replay\r\n" in ar_ok.content
        assert b"\r\n\r\nbio-replay\r\n" in ar_ok.content

    # Closed BytesIO still raises ValueError (not swallowed)
    closed_bio = io.BytesIO(b"abc")
    bio_stream = MultipartStream(
        data={}, files={"f": ("c.bin", closed_bio)}, boundary=b"CL38B"
    )
    closed_bio.close()
    with pytest.raises(ValueError, match="closed"):
        b"".join(bio_stream)
