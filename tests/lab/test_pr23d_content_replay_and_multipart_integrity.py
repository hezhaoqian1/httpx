from __future__ import annotations

import io
import pathlib
import tempfile
import typing

import pytest

import httpx

# ---------------------------------------------------------------------------
# Finding #1 (P1): Seekable file-like replay on 307/308 redirects & 401
# DigestAuth retries; StreamConsumed on non-seekable file-like & async aread
# ---------------------------------------------------------------------------


class _ConsumingSyncTransport(httpx.BaseTransport):
    """Consumes request.stream directly and enforces Content-Length exact match."""

    def __init__(
        self, handler: typing.Callable[[httpx.Request, bytes], httpx.Response]
    ) -> None:
        self._handler = handler

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        assert isinstance(request.stream, httpx.SyncByteStream)
        body = b"".join(chunk for chunk in request.stream)
        if "Content-Length" in request.headers:
            assert len(body) == int(request.headers["Content-Length"])
        return self._handler(request, body)


class _ConsumingAsyncTransport(httpx.AsyncBaseTransport):
    """Consumes request.stream asynchronously and enforces Content-Length."""

    def __init__(
        self, handler: typing.Callable[[httpx.Request, bytes], httpx.Response]
    ) -> None:
        self._handler = handler

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        assert isinstance(request.stream, httpx.AsyncByteStream)
        chunks = [chunk async for chunk in request.stream]
        body = b"".join(chunks)
        if "Content-Length" in request.headers:
            assert len(body) == int(request.headers["Content-Length"])
        return self._handler(request, body)


def test_pr23d_seekable_filelike_replays_on_307_redirect_and_digest_auth(
    tmp_path: pathlib.Path,
) -> None:
    seen_bodies: list[tuple[str, bytes]] = []

    def redirect_handler(request: httpx.Request, body: bytes) -> httpx.Response:
        seen_bodies.append((request.url.path, body))
        if request.url.path == "/upload":
            return httpx.Response(307, headers={"Location": "/final"})
        return httpx.Response(200, content=body)

    # 1. BytesIO starting at offset 0 replays cleanly across 307 redirect
    bio0 = io.BytesIO(b"hello-world-payload")
    with httpx.Client(
        transport=_ConsumingSyncTransport(redirect_handler),
        follow_redirects=True,
        trust_env=False,
    ) as client:
        resp0 = client.post("https://example.test/upload", content=bio0)
    assert resp0.status_code == 200
    assert resp0.content == b"hello-world-payload"
    assert seen_bodies == [
        ("/upload", b"hello-world-payload"),
        ("/final", b"hello-world-payload"),
    ]
    assert bio0.closed is False

    # 2. BytesIO starting at a non-zero offset rewinds to exact starting offset
    seen_bodies.clear()
    bio_off = io.BytesIO(b"PREFIX_PAYLOAD")
    bio_off.seek(7)
    with httpx.Client(
        transport=_ConsumingSyncTransport(redirect_handler),
        follow_redirects=True,
        trust_env=False,
    ) as client:
        resp_off = client.post("https://example.test/upload", content=bio_off)
    assert resp_off.status_code == 200
    assert resp_off.content == b"PAYLOAD"
    assert seen_bodies == [("/upload", b"PAYLOAD"), ("/final", b"PAYLOAD")]

    # 3. Real binary file with 401 DigestAuth retry replays exact remaining bytes
    seen_bodies.clear()
    data_file = tmp_path / "payload.bin"
    data_file.write_bytes(b"HEAD:secret-upload-body")

    def digest_handler(request: httpx.Request, body: bytes) -> httpx.Response:
        seen_bodies.append((request.url.path, body))
        if "Authorization" not in request.headers:
            return httpx.Response(
                401,
                headers={
                    "WWW-Authenticate": (
                        'Digest realm="api", nonce="nonce123", qop="auth"'
                    )
                },
            )
        assert request.headers["Authorization"].startswith("Digest ")
        return httpx.Response(200, content=body)

    with open(data_file, "rb") as fh:
        fh.seek(5)
        with httpx.Client(
            transport=_ConsumingSyncTransport(digest_handler),
            auth=httpx.DigestAuth("alice", "s3cr3t"),
            trust_env=False,
        ) as client:
            resp_auth = client.post("https://example.test/digest", content=fh)
    assert resp_auth.status_code == 200
    assert resp_auth.content == b"secret-upload-body"
    assert seen_bodies == [
        ("/digest", b"secret-upload-body"),
        ("/digest", b"secret-upload-body"),
    ]

    # 4. Minimal seekable file-like without .seekable() method still rewinds
    class _MinimalSeekable:
        def __init__(self, payload: bytes) -> None:
            self._buf = io.BytesIO(payload)

        def read(self, size: int = -1) -> bytes:
            return self._buf.read(size)

        def tell(self) -> int:
            return self._buf.tell()

        def seek(self, offset: int, whence: int = 0) -> int:
            return self._buf.seek(offset, whence)

        def __iter__(self) -> typing.Iterator[bytes]:
            return iter(self._buf)  # pragma: no cover

    seen_bodies.clear()
    with httpx.Client(
        transport=_ConsumingSyncTransport(redirect_handler),
        follow_redirects=True,
        trust_env=False,
    ) as client:
        resp_min = client.post(
            "https://example.test/upload", content=_MinimalSeekable(b"minimal-ok")
        )
    assert resp_min.status_code == 200
    assert resp_min.content == b"minimal-ok"
    assert seen_bodies == [("/upload", b"minimal-ok"), ("/final", b"minimal-ok")]

    # 5. Reusable non-file iterable (list of chunks) continues to replay cleanly
    seen_bodies.clear()
    with httpx.Client(
        transport=_ConsumingSyncTransport(redirect_handler),
        follow_redirects=True,
        trust_env=False,
    ) as client:
        resp_list = client.post(
            "https://example.test/upload", content=[b"part-", b"two"]
        )
    assert resp_list.status_code == 200
    assert resp_list.content == b"part-two"
    assert seen_bodies == [("/upload", b"part-two"), ("/final", b"part-two")]


@pytest.mark.anyio
async def test_pr23d_non_seekable_filelike_and_async_aread_raise_stream_consumed() -> (
    None
):
    # 1. Non-seekable sync file-like (seekable() -> False) raises StreamConsumed
    class _NonSeekableFile:
        def __init__(self, chunks: list[bytes]) -> None:
            self._chunks = list(chunks)

        def seekable(self) -> bool:
            return False

        def tell(self) -> int:
            raise io.UnsupportedOperation("tell")  # pragma: no cover

        def seek(self, offset: int) -> int:
            raise io.UnsupportedOperation("seek")  # pragma: no cover

        def read(self, size: int = -1) -> bytes:
            return self._chunks.pop(0) if self._chunks else b""

        def __iter__(self) -> typing.Iterator[bytes]:
            raise AssertionError("should use read()")  # pragma: no cover

    req_ns = httpx.Request(
        "POST", "https://example.test/pipe", content=_NonSeekableFile([b"a", b"b"])
    )
    assert isinstance(req_ns.stream, httpx.SyncByteStream)
    it1 = iter(req_ns.stream)
    assert next(it1) == b"a"
    # Second iter while partially consumed raises StreamConsumed cleanly
    with pytest.raises(httpx.StreamConsumed):
        list(req_ns.stream)
    assert list(it1) == [b"b"]

    # 2. File-like whose tell() raises OSError falls back to single-use StreamConsumed
    class _BrokenTellFile:
        def __init__(self, payload: bytes) -> None:
            self._data = payload
            self._done = False

        def seekable(self) -> bool:
            return True

        def tell(self) -> int:
            raise OSError("ESPIPE")

        def seek(self, offset: int) -> int:
            raise OSError("ESPIPE")  # pragma: no cover

        def read(self, size: int = -1) -> bytes:
            if self._done:
                return b""
            self._done = True
            return self._data

        def __iter__(self) -> typing.Iterator[bytes]:
            raise AssertionError("should use read()")  # pragma: no cover

    req_bt = httpx.Request(
        "POST", "https://example.test/espipe", content=_BrokenTellFile(b"once")
    )
    assert isinstance(req_bt.stream, httpx.SyncByteStream)
    assert list(req_bt.stream) == [b"once"]
    with pytest.raises(httpx.StreamConsumed):
        list(req_bt.stream)

    # 3. Read-only file-like without seek/tell raises StreamConsumed on 307 redirect
    class _ReadOnlyFile:
        def __init__(self, payload: bytes) -> None:
            self._data = payload
            self._done = False

        def read(self, size: int = -1) -> bytes:
            if self._done:
                return b""
            self._done = True
            return self._data

        def __iter__(self) -> typing.Iterator[bytes]:
            raise AssertionError("should use read()")  # pragma: no cover

    def redir_handler(request: httpx.Request, body: bytes) -> httpx.Response:
        return httpx.Response(307, headers={"Location": "/next"})

    with httpx.Client(
        transport=_ConsumingSyncTransport(redir_handler),
        follow_redirects=True,
        trust_env=False,
    ) as client:
        with pytest.raises(httpx.StreamConsumed):
            client.post("https://example.test/ro", content=_ReadOnlyFile(b"once"))

    # 4. Async aread() file-like raises StreamConsumed on replay / 307 redirect
    class _AsyncFileLike:
        def __init__(self, chunks: list[bytes]) -> None:
            self._chunks = list(chunks)

        async def aread(self, size: int = -1) -> bytes:
            return self._chunks.pop(0) if self._chunks else b""

        async def __aiter__(self) -> typing.AsyncIterator[bytes]:
            yield b""  # pragma: no cover

    req_async = httpx.Request(
        "POST",
        "https://example.test/aread",
        content=_AsyncFileLike([b"part1", b"part2"]),
    )
    assert isinstance(req_async.stream, httpx.AsyncByteStream)
    ait = req_async.stream.__aiter__()
    assert await ait.__anext__() == b"part1"
    with pytest.raises(httpx.StreamConsumed):
        [chunk async for chunk in req_async.stream]
    assert [chunk async for chunk in ait] == [b"part2"]

    async with httpx.AsyncClient(
        transport=_ConsumingAsyncTransport(redir_handler),
        follow_redirects=True,
        trust_env=False,
    ) as aclient:
        with pytest.raises(httpx.StreamConsumed):
            await aclient.post(
                "https://example.test/aread-redir",
                content=_AsyncFileLike([b"once"]),
            )


# ---------------------------------------------------------------------------
# Finding #2 (P1): bytearray/memoryview content & FileField, TextIOBase
# rejection in encode_content, and dual sync+async stream preservation
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr23d_bytearray_memoryview_textio_and_dual_streams(
    tmp_path: pathlib.Path,
) -> None:
    def echo_handler(request: httpx.Request, body: bytes) -> httpx.Response:
        return httpx.Response(
            200,
            headers={
                "X-CL": request.headers.get("Content-Length", ""),
                "X-TE": request.headers.get("Transfer-Encoding", ""),
            },
            content=body,
        )

    # 1. bytearray & memoryview in Request and Response (snapshotted + exact CL)
    buf = bytearray(b"hello")
    req_ba = httpx.Request(
        "POST", "https://example.test/ba", content=typing.cast(typing.Any, buf)
    )
    buf[:] = b"XXXXX"
    assert req_ba.headers["Content-Length"] == "5"
    assert "Transfer-Encoding" not in req_ba.headers
    assert req_ba.content == b"hello"

    mv = memoryview(b"prefix-world")[7:]
    req_mv = httpx.Request(
        "POST", "https://example.test/mv", content=typing.cast(typing.Any, mv)
    )
    assert req_mv.headers["Content-Length"] == "5"
    assert req_mv.content == b"world"

    resp_ba = httpx.Response(
        200, content=typing.cast(typing.Any, bytearray(b"resp-ba"))
    )
    assert resp_ba.headers["Content-Length"] == "7"
    assert resp_ba.content == b"resp-ba"

    resp_mv = httpx.Response(
        200, content=typing.cast(typing.Any, memoryview(b"012345")[1:5])
    )
    assert resp_mv.headers["Content-Length"] == "4"
    assert resp_mv.content == b"1234"

    resp_empty_ba = httpx.Response(200, content=typing.cast(typing.Any, bytearray()))
    assert "Content-Length" not in resp_empty_ba.headers
    assert resp_empty_ba.content == b""

    with httpx.Client(
        transport=_ConsumingSyncTransport(echo_handler), trust_env=False
    ) as client:
        sr_ba = client.post(
            "https://example.test/ba",
            content=typing.cast(typing.Any, bytearray(b"sync-ba")),
        )
        sr_mv = client.post(
            "https://example.test/mv",
            content=typing.cast(typing.Any, memoryview(b"sync-mv")),
        )
    assert sr_ba.content == b"sync-ba" and sr_ba.headers["X-CL"] == "7"
    assert sr_mv.content == b"sync-mv" and sr_mv.headers["X-CL"] == "7"

    async with httpx.AsyncClient(
        transport=_ConsumingAsyncTransport(echo_handler), trust_env=False
    ) as aclient:
        ar_ba = await aclient.post(
            "https://example.test/ba",
            content=typing.cast(typing.Any, bytearray(b"async-ba")),
        )
        ar_mv = await aclient.post(
            "https://example.test/mv",
            content=typing.cast(typing.Any, memoryview(b"async-mv")),
        )
    assert ar_ba.content == b"async-ba" and ar_ba.headers["X-CL"] == "8"
    assert ar_mv.content == b"async-mv" and ar_mv.headers["X-CL"] == "8"

    # 2. bytearray & memoryview in multipart FileField (snapshotted + exact CL)
    mp_buf = bytearray(b"mp-bytes")
    mp_mv = memoryview(b"__slice__")[2:7]
    mp_files: typing.Any = {
        "f1": ("a.bin", mp_buf),
        "f2": ("b.bin", mp_mv),
        "f3": bytearray(b"bare-ba"),
    }
    mp_req = httpx.Request(
        "POST",
        "https://example.test/mp",
        headers={"Content-Type": "multipart/form-data; boundary=B23D"},
        files=mp_files,
    )
    mp_buf[:] = b"MUTATED!"
    assert "Content-Length" in mp_req.headers
    assert "Transfer-Encoding" not in mp_req.headers
    mp_body = mp_req.read()
    assert len(mp_body) == int(mp_req.headers["Content-Length"])
    assert b"\r\n\r\nmp-bytes\r\n" in mp_body
    assert b"\r\n\r\nslice\r\n" in mp_body
    assert b"\r\n\r\nbare-ba\r\n" in mp_body

    # 3. TextIOBase (StringIO, text open(), text TemporaryFile) rejected upfront
    text_path = tmp_path / "text.txt"
    text_path.write_text("café", encoding="utf-8")

    with pytest.raises(TypeError, match="text-mode"):
        httpx.Request("POST", "https://example.test/", content=io.StringIO("café"))  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="text-mode"):
        httpx.Response(200, content=io.StringIO("café"))  # type: ignore[arg-type]
    with open(text_path, encoding="utf-8") as text_fh:
        with pytest.raises(TypeError, match="text-mode"):
            httpx.Request("POST", "https://example.test/", content=text_fh)  # type: ignore[arg-type]
    with tempfile.TemporaryFile(mode="w+", encoding="utf-8") as tmp_text_fh:
        with pytest.raises(TypeError, match="text-mode"):
            httpx.Request("POST", "https://example.test/", content=tmp_text_fh)

    # 4. Dual streams work in BOTH Client and AsyncClient
    # (a) httpx.ByteStream (non-empty and empty)
    with httpx.Client(
        transport=_ConsumingSyncTransport(echo_handler), trust_env=False
    ) as client:
        sr_bs = client.post(
            "https://example.test/bs", content=httpx.ByteStream(b"hello")
        )
        sr_bs_empty = client.post(
            "https://example.test/bs0", content=httpx.ByteStream(b"")
        )
    assert sr_bs.content == b"hello" and sr_bs.headers["X-CL"] == "5"
    assert sr_bs_empty.content == b"" and sr_bs_empty.headers["X-CL"] == "0"

    async with httpx.AsyncClient(
        transport=_ConsumingAsyncTransport(echo_handler), trust_env=False
    ) as aclient:
        ar_bs = await aclient.post(
            "https://example.test/bs", content=httpx.ByteStream(b"hello")
        )
        ar_bs_empty = await aclient.post(
            "https://example.test/bs0", content=httpx.ByteStream(b"")
        )
    assert ar_bs.content == b"hello" and ar_bs.headers["X-CL"] == "5"
    assert ar_bs_empty.content == b"" and ar_bs_empty.headers["X-CL"] == "0"

    # (b) Custom dual SyncByteStream + AsyncByteStream
    class _DualByteStream(httpx.SyncByteStream, httpx.AsyncByteStream):
        def __init__(self, data: bytes) -> None:
            self._data = data
            self.closed = False
            self.aclosed = False

        def __iter__(self) -> typing.Iterator[bytes]:
            yield self._data

        def close(self) -> None:
            self.closed = True

        async def __aiter__(self) -> typing.AsyncIterator[bytes]:
            yield self._data

        async def aclose(self) -> None:
            self.aclosed = True

    sync_dual = _DualByteStream(b"dual-sync")
    async_dual = _DualByteStream(b"dual-async")
    with httpx.Client(
        transport=_ConsumingSyncTransport(echo_handler), trust_env=False
    ) as client:
        sr_d = client.post("https://example.test/dual", content=sync_dual)
    assert sr_d.content == b"dual-sync" and sr_d.headers["X-TE"] == "chunked"
    assert sr_d.request.stream is sync_dual
    sr_d.request.read()
    assert sync_dual.closed is True

    async with httpx.AsyncClient(
        transport=_ConsumingAsyncTransport(echo_handler), trust_env=False
    ) as aclient:
        ar_d = await aclient.post("https://example.test/dual", content=async_dual)
    assert ar_d.content == b"dual-async" and ar_d.headers["X-TE"] == "chunked"
    assert ar_d.request.stream is async_dual
    await ar_d.request.aread()
    assert async_dual.aclosed is True

    # (c) Custom dual Iterable + AsyncIterable (not ByteStream subclass)
    class _DualIterable:
        def __init__(self, data: bytes) -> None:
            self._data = data

        def __iter__(self) -> typing.Iterator[bytes]:
            yield self._data

        async def __aiter__(self) -> typing.AsyncIterator[bytes]:
            yield self._data

    with httpx.Client(
        transport=_ConsumingSyncTransport(echo_handler), trust_env=False
    ) as client:
        sr_di = client.post(
            "https://example.test/di", content=_DualIterable(b"iter-sync")
        )
    assert sr_di.content == b"iter-sync" and sr_di.headers["X-TE"] == "chunked"
    assert isinstance(sr_di.request.stream, httpx.SyncByteStream)
    sr_di.request.stream.close()

    async with httpx.AsyncClient(
        transport=_ConsumingAsyncTransport(echo_handler), trust_env=False
    ) as aclient:
        ar_di = await aclient.post(
            "https://example.test/di", content=_DualIterable(b"iter-async")
        )
    assert ar_di.content == b"iter-async" and ar_di.headers["X-TE"] == "chunked"
    assert isinstance(ar_di.request.stream, httpx.AsyncByteStream)
    await ar_di.request.stream.aclose()


# ---------------------------------------------------------------------------
# Finding #3 (P2): FileField 4-tuple rejects Content-Disposition override and
# case-colliding duplicate part headers
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr23d_multipart_rejects_duplicate_and_content_disposition_headers() -> (
    None
):
    bad_header_cases = [
        {"Content-Disposition": 'form-data; name="evil"'},
        {"content-disposition": 'form-data; name="evil"'},
        {"content-type": "image/png", "Content-Type": "text/html"},
        {"X-Meta": "1", "x-meta": "2"},
    ]

    def echo_handler(request: httpx.Request, body: bytes) -> httpx.Response:
        return httpx.Response(200, content=body)

    with httpx.Client(
        transport=_ConsumingSyncTransport(echo_handler), trust_env=False
    ) as client:
        for bad_headers in bad_header_cases:
            with pytest.raises(ValueError):
                client.post(
                    "https://example.test/upload",
                    files={"f": ("a.png", b"data", "image/png", bad_headers)},
                )

        # Valid single custom Content-Type override + distinct headers remain allowed
        ok_sync = client.post(
            "https://example.test/upload",
            headers={"Content-Type": "multipart/form-data; boundary=BOK"},
            files={
                "f": (
                    "a.txt",
                    b"data",
                    "text/plain",
                    {"content-type": "image/png", "X-One": "1", "X-Two": "2"},
                )
            },
        )
    assert b"\r\ncontent-type: image/png\r\n" in ok_sync.content
    assert b"\r\nX-One: 1\r\nX-Two: 2\r\n" in ok_sync.content
    assert b"text/plain" not in ok_sync.content

    async with httpx.AsyncClient(
        transport=_ConsumingAsyncTransport(echo_handler), trust_env=False
    ) as aclient:
        for bad_headers in bad_header_cases:
            with pytest.raises(ValueError):
                await aclient.post(
                    "https://example.test/upload",
                    files={"f": ("a.png", b"data", "image/png", bad_headers)},
                )

        ok_async = await aclient.post(
            "https://example.test/upload",
            headers={"Content-Type": "multipart/form-data; boundary=BOK"},
            files={
                "f": (
                    "a.txt",
                    b"data",
                    "text/plain",
                    {"content-type": "image/png", "X-One": "1", "X-Two": "2"},
                )
            },
        )
    assert ok_async.content == ok_sync.content
