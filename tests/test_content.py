import io
import typing

import anyio
import pytest

import httpx
from httpx._content import (
    AsyncIteratorByteStream,
    ByteStream,
    IteratorByteStream,
    UnattachedStream,
    encode_content,
)

method = "POST"
url = "https://www.example.com"


@pytest.mark.anyio
async def test_empty_content():
    request = httpx.Request(method, url)
    assert isinstance(request.stream, httpx.SyncByteStream)
    assert isinstance(request.stream, httpx.AsyncByteStream)

    sync_content = b"".join(list(request.stream))
    async_content = b"".join([part async for part in request.stream])

    assert request.headers == {"Host": "www.example.com", "Content-Length": "0"}
    assert sync_content == b""
    assert async_content == b""


@pytest.mark.anyio
async def test_bytes_content():
    request = httpx.Request(method, url, content=b"Hello, world!")
    assert isinstance(request.stream, typing.Iterable)
    assert isinstance(request.stream, typing.AsyncIterable)

    sync_content = b"".join(list(request.stream))
    async_content = b"".join([part async for part in request.stream])

    assert request.headers == {"Host": "www.example.com", "Content-Length": "13"}
    assert sync_content == b"Hello, world!"
    assert async_content == b"Hello, world!"

    # Support 'data' for compat with requests.
    with pytest.warns(DeprecationWarning):
        request = httpx.Request(method, url, data=b"Hello, world!")  # type: ignore
    assert isinstance(request.stream, typing.Iterable)
    assert isinstance(request.stream, typing.AsyncIterable)

    sync_content = b"".join(list(request.stream))
    async_content = b"".join([part async for part in request.stream])

    assert request.headers == {"Host": "www.example.com", "Content-Length": "13"}
    assert sync_content == b"Hello, world!"
    assert async_content == b"Hello, world!"


@pytest.mark.anyio
async def test_bytesio_content():
    request = httpx.Request(method, url, content=io.BytesIO(b"Hello, world!"))
    assert isinstance(request.stream, typing.Iterable)
    assert not isinstance(request.stream, typing.AsyncIterable)

    content = b"".join(list(request.stream))

    assert request.headers == {"Host": "www.example.com", "Content-Length": "13"}
    assert content == b"Hello, world!"


@pytest.mark.anyio
async def test_async_bytesio_content():
    class AsyncBytesIO:
        def __init__(self, content: bytes) -> None:
            self._idx = 0
            self._content = content

        async def aread(self, chunk_size: int) -> bytes:
            chunk = self._content[self._idx : self._idx + chunk_size]
            self._idx = self._idx + chunk_size
            return chunk

        async def __aiter__(self):
            yield self._content  # pragma: no cover

    request = httpx.Request(method, url, content=AsyncBytesIO(b"Hello, world!"))
    assert not isinstance(request.stream, typing.Iterable)
    assert isinstance(request.stream, typing.AsyncIterable)

    content = b"".join([part async for part in request.stream])

    assert request.headers == {
        "Host": "www.example.com",
        "Transfer-Encoding": "chunked",
    }
    assert content == b"Hello, world!"


@pytest.mark.anyio
async def test_iterator_content():
    def hello_world() -> typing.Iterator[bytes]:
        yield b"Hello, "
        yield b"world!"

    request = httpx.Request(method, url, content=hello_world())
    assert isinstance(request.stream, typing.Iterable)
    assert not isinstance(request.stream, typing.AsyncIterable)

    content = b"".join(list(request.stream))

    assert request.headers == {
        "Host": "www.example.com",
        "Transfer-Encoding": "chunked",
    }
    assert content == b"Hello, world!"

    with pytest.raises(httpx.StreamConsumed):
        list(request.stream)

    # Support 'data' for compat with requests.
    with pytest.warns(DeprecationWarning):
        request = httpx.Request(method, url, data=hello_world())  # type: ignore
    assert isinstance(request.stream, typing.Iterable)
    assert not isinstance(request.stream, typing.AsyncIterable)

    content = b"".join(list(request.stream))

    assert request.headers == {
        "Host": "www.example.com",
        "Transfer-Encoding": "chunked",
    }
    assert content == b"Hello, world!"


@pytest.mark.anyio
async def test_aiterator_content():
    async def hello_world() -> typing.AsyncIterator[bytes]:
        yield b"Hello, "
        yield b"world!"

    request = httpx.Request(method, url, content=hello_world())
    assert not isinstance(request.stream, typing.Iterable)
    assert isinstance(request.stream, typing.AsyncIterable)

    content = b"".join([part async for part in request.stream])

    assert request.headers == {
        "Host": "www.example.com",
        "Transfer-Encoding": "chunked",
    }
    assert content == b"Hello, world!"

    with pytest.raises(httpx.StreamConsumed):
        [part async for part in request.stream]

    # Support 'data' for compat with requests.
    with pytest.warns(DeprecationWarning):
        request = httpx.Request(method, url, data=hello_world())  # type: ignore
    assert not isinstance(request.stream, typing.Iterable)
    assert isinstance(request.stream, typing.AsyncIterable)

    content = b"".join([part async for part in request.stream])

    assert request.headers == {
        "Host": "www.example.com",
        "Transfer-Encoding": "chunked",
    }
    assert content == b"Hello, world!"


@pytest.mark.anyio
async def test_json_content():
    request = httpx.Request(method, url, json={"Hello": "world!"})
    assert isinstance(request.stream, typing.Iterable)
    assert isinstance(request.stream, typing.AsyncIterable)

    sync_content = b"".join(list(request.stream))
    async_content = b"".join([part async for part in request.stream])

    assert request.headers == {
        "Host": "www.example.com",
        "Content-Length": "18",
        "Content-Type": "application/json",
    }
    assert sync_content == b'{"Hello":"world!"}'
    assert async_content == b'{"Hello":"world!"}'


@pytest.mark.anyio
async def test_urlencoded_content():
    request = httpx.Request(method, url, data={"Hello": "world!"})
    assert isinstance(request.stream, typing.Iterable)
    assert isinstance(request.stream, typing.AsyncIterable)

    sync_content = b"".join(list(request.stream))
    async_content = b"".join([part async for part in request.stream])

    assert request.headers == {
        "Host": "www.example.com",
        "Content-Length": "14",
        "Content-Type": "application/x-www-form-urlencoded",
    }
    assert sync_content == b"Hello=world%21"
    assert async_content == b"Hello=world%21"


@pytest.mark.anyio
async def test_urlencoded_boolean():
    request = httpx.Request(method, url, data={"example": True})
    assert isinstance(request.stream, typing.Iterable)
    assert isinstance(request.stream, typing.AsyncIterable)

    sync_content = b"".join(list(request.stream))
    async_content = b"".join([part async for part in request.stream])

    assert request.headers == {
        "Host": "www.example.com",
        "Content-Length": "12",
        "Content-Type": "application/x-www-form-urlencoded",
    }
    assert sync_content == b"example=true"
    assert async_content == b"example=true"


@pytest.mark.anyio
async def test_urlencoded_none():
    request = httpx.Request(method, url, data={"example": None})
    assert isinstance(request.stream, typing.Iterable)
    assert isinstance(request.stream, typing.AsyncIterable)

    sync_content = b"".join(list(request.stream))
    async_content = b"".join([part async for part in request.stream])

    assert request.headers == {
        "Host": "www.example.com",
        "Content-Length": "8",
        "Content-Type": "application/x-www-form-urlencoded",
    }
    assert sync_content == b"example="
    assert async_content == b"example="


@pytest.mark.anyio
async def test_urlencoded_list():
    request = httpx.Request(method, url, data={"example": ["a", 1, True]})
    assert isinstance(request.stream, typing.Iterable)
    assert isinstance(request.stream, typing.AsyncIterable)

    sync_content = b"".join(list(request.stream))
    async_content = b"".join([part async for part in request.stream])

    assert request.headers == {
        "Host": "www.example.com",
        "Content-Length": "32",
        "Content-Type": "application/x-www-form-urlencoded",
    }
    assert sync_content == b"example=a&example=1&example=true"
    assert async_content == b"example=a&example=1&example=true"


@pytest.mark.anyio
async def test_multipart_files_content():
    files = {"file": io.BytesIO(b"<file content>")}
    headers = {"Content-Type": "multipart/form-data; boundary=+++"}
    request = httpx.Request(
        method,
        url,
        files=files,
        headers=headers,
    )
    assert isinstance(request.stream, typing.Iterable)
    assert isinstance(request.stream, typing.AsyncIterable)

    sync_content = b"".join(list(request.stream))
    async_content = b"".join([part async for part in request.stream])

    assert request.headers == {
        "Host": "www.example.com",
        "Content-Length": "138",
        "Content-Type": "multipart/form-data; boundary=+++",
    }
    assert sync_content == b"".join(
        [
            b"--+++\r\n",
            b'Content-Disposition: form-data; name="file"; filename="upload"\r\n',
            b"Content-Type: application/octet-stream\r\n",
            b"\r\n",
            b"<file content>\r\n",
            b"--+++--\r\n",
        ]
    )
    assert async_content == b"".join(
        [
            b"--+++\r\n",
            b'Content-Disposition: form-data; name="file"; filename="upload"\r\n',
            b"Content-Type: application/octet-stream\r\n",
            b"\r\n",
            b"<file content>\r\n",
            b"--+++--\r\n",
        ]
    )


@pytest.mark.anyio
async def test_multipart_data_and_files_content():
    data = {"message": "Hello, world!"}
    files = {"file": io.BytesIO(b"<file content>")}
    headers = {"Content-Type": "multipart/form-data; boundary=+++"}
    request = httpx.Request(method, url, data=data, files=files, headers=headers)
    assert isinstance(request.stream, typing.Iterable)
    assert isinstance(request.stream, typing.AsyncIterable)

    sync_content = b"".join(list(request.stream))
    async_content = b"".join([part async for part in request.stream])

    assert request.headers == {
        "Host": "www.example.com",
        "Content-Length": "210",
        "Content-Type": "multipart/form-data; boundary=+++",
    }
    assert sync_content == b"".join(
        [
            b"--+++\r\n",
            b'Content-Disposition: form-data; name="message"\r\n',
            b"\r\n",
            b"Hello, world!\r\n",
            b"--+++\r\n",
            b'Content-Disposition: form-data; name="file"; filename="upload"\r\n',
            b"Content-Type: application/octet-stream\r\n",
            b"\r\n",
            b"<file content>\r\n",
            b"--+++--\r\n",
        ]
    )
    assert async_content == b"".join(
        [
            b"--+++\r\n",
            b'Content-Disposition: form-data; name="message"\r\n',
            b"\r\n",
            b"Hello, world!\r\n",
            b"--+++\r\n",
            b'Content-Disposition: form-data; name="file"; filename="upload"\r\n',
            b"Content-Type: application/octet-stream\r\n",
            b"\r\n",
            b"<file content>\r\n",
            b"--+++--\r\n",
        ]
    )


@pytest.mark.anyio
async def test_empty_request():
    request = httpx.Request(method, url, data={}, files={})
    assert isinstance(request.stream, typing.Iterable)
    assert isinstance(request.stream, typing.AsyncIterable)

    sync_content = b"".join(list(request.stream))
    async_content = b"".join([part async for part in request.stream])

    assert request.headers == {"Host": "www.example.com", "Content-Length": "0"}
    assert sync_content == b""
    assert async_content == b""


def test_invalid_argument():
    with pytest.raises(TypeError):
        httpx.Request(method, url, content=123)  # type: ignore

    with pytest.raises(TypeError):
        httpx.Request(method, url, content={"a": "b"})  # type: ignore


@pytest.mark.anyio
async def test_multipart_multiple_files_single_input_content():
    files = [
        ("file", io.BytesIO(b"<file content 1>")),
        ("file", io.BytesIO(b"<file content 2>")),
    ]
    headers = {"Content-Type": "multipart/form-data; boundary=+++"}
    request = httpx.Request(method, url, files=files, headers=headers)
    assert isinstance(request.stream, typing.Iterable)
    assert isinstance(request.stream, typing.AsyncIterable)

    sync_content = b"".join(list(request.stream))
    async_content = b"".join([part async for part in request.stream])

    assert request.headers == {
        "Host": "www.example.com",
        "Content-Length": "271",
        "Content-Type": "multipart/form-data; boundary=+++",
    }
    assert sync_content == b"".join(
        [
            b"--+++\r\n",
            b'Content-Disposition: form-data; name="file"; filename="upload"\r\n',
            b"Content-Type: application/octet-stream\r\n",
            b"\r\n",
            b"<file content 1>\r\n",
            b"--+++\r\n",
            b'Content-Disposition: form-data; name="file"; filename="upload"\r\n',
            b"Content-Type: application/octet-stream\r\n",
            b"\r\n",
            b"<file content 2>\r\n",
            b"--+++--\r\n",
        ]
    )
    assert async_content == b"".join(
        [
            b"--+++\r\n",
            b'Content-Disposition: form-data; name="file"; filename="upload"\r\n',
            b"Content-Type: application/octet-stream\r\n",
            b"\r\n",
            b"<file content 1>\r\n",
            b"--+++\r\n",
            b'Content-Disposition: form-data; name="file"; filename="upload"\r\n',
            b"Content-Type: application/octet-stream\r\n",
            b"\r\n",
            b"<file content 2>\r\n",
            b"--+++--\r\n",
        ]
    )


@pytest.mark.anyio
async def test_response_empty_content():
    response = httpx.Response(200)
    assert isinstance(response.stream, typing.Iterable)
    assert isinstance(response.stream, typing.AsyncIterable)

    sync_content = b"".join(list(response.stream))
    async_content = b"".join([part async for part in response.stream])

    assert response.headers == {}
    assert sync_content == b""
    assert async_content == b""


@pytest.mark.anyio
async def test_response_bytes_content():
    response = httpx.Response(200, content=b"Hello, world!")
    assert isinstance(response.stream, typing.Iterable)
    assert isinstance(response.stream, typing.AsyncIterable)

    sync_content = b"".join(list(response.stream))
    async_content = b"".join([part async for part in response.stream])

    assert response.headers == {"Content-Length": "13"}
    assert sync_content == b"Hello, world!"
    assert async_content == b"Hello, world!"


@pytest.mark.anyio
async def test_response_iterator_content():
    def hello_world() -> typing.Iterator[bytes]:
        yield b"Hello, "
        yield b"world!"

    response = httpx.Response(200, content=hello_world())
    assert isinstance(response.stream, typing.Iterable)
    assert not isinstance(response.stream, typing.AsyncIterable)

    content = b"".join(list(response.stream))

    assert response.headers == {"Transfer-Encoding": "chunked"}
    assert content == b"Hello, world!"

    with pytest.raises(httpx.StreamConsumed):
        list(response.stream)


@pytest.mark.anyio
async def test_response_aiterator_content():
    async def hello_world() -> typing.AsyncIterator[bytes]:
        yield b"Hello, "
        yield b"world!"

    response = httpx.Response(200, content=hello_world())
    assert not isinstance(response.stream, typing.Iterable)
    assert isinstance(response.stream, typing.AsyncIterable)

    content = b"".join([part async for part in response.stream])

    assert response.headers == {"Transfer-Encoding": "chunked"}
    assert content == b"Hello, world!"

    with pytest.raises(httpx.StreamConsumed):
        [part async for part in response.stream]


def test_response_invalid_argument():
    with pytest.raises(TypeError):
        httpx.Response(200, content=123)  # type: ignore


def test_ensure_ascii_false_with_french_characters():
    data = {"greeting": "Bonjour, ça va ?"}
    response = httpx.Response(200, json=data)
    assert "ça va" in response.text, (
        "ensure_ascii=False should preserve French accented characters"
    )
    assert response.headers["Content-Type"] == "application/json"


def test_separators_for_compact_json():
    data = {"clé": "valeur", "liste": [1, 2, 3]}
    response = httpx.Response(200, json=data)
    assert response.text == '{"clé":"valeur","liste":[1,2,3]}', (
        "separators=(',', ':') should produce a compact representation"
    )
    assert response.headers["Content-Type"] == "application/json"


def test_allow_nan_false():
    data_with_nan = {"nombre": float("nan")}
    data_with_inf = {"nombre": float("inf")}

    with pytest.raises(
        ValueError, match="Out of range float values are not JSON compliant"
    ):
        httpx.Response(200, json=data_with_nan)
    with pytest.raises(
        ValueError, match="Out of range float values are not JSON compliant"
    ):
        httpx.Response(200, json=data_with_inf)


class _TrackedSyncStream(httpx.SyncByteStream):
    def __init__(self, chunks: tuple[bytes, ...] = (b"hello-", b"sync")) -> None:
        self._chunks = chunks
        self.close_count = 0

    def __iter__(self) -> typing.Iterator[bytes]:
        yield from self._chunks

    def close(self) -> None:
        self.close_count += 1


class _TrackedAsyncStream(httpx.AsyncByteStream):
    def __init__(
        self,
        chunks: tuple[bytes, ...] = (b"hello-", b"async"),
        *,
        checkpoint_on_aclose: bool = False,
    ) -> None:
        self._chunks = chunks
        self._checkpoint_on_aclose = checkpoint_on_aclose
        self.close_count = 0

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk

    async def aclose(self) -> None:
        if self._checkpoint_on_aclose:
            await anyio.lowlevel.checkpoint()
        self.close_count += 1


class _SeekableSyncStream(httpx.SyncByteStream):
    def __init__(self, payload: bytes) -> None:
        self._buf = io.BytesIO(payload)
        self.close_count = 0

    def tell(self) -> int:
        return self._buf.tell()

    def seek(self, offset: int, whence: int = 0) -> int:
        return self._buf.seek(offset, whence)

    def __iter__(self) -> typing.Iterator[bytes]:
        self._buf.seek(0)
        yield self._buf.read()

    def close(self) -> None:
        self.close_count += 1
        self._buf.close()


class _DualTrackedStream(httpx.SyncByteStream, httpx.AsyncByteStream):
    def __init__(self, payload: bytes = b"dual") -> None:
        self._payload = payload
        self.sync_closes = 0
        self.async_closes = 0

    def __iter__(self) -> typing.Iterator[bytes]:
        yield self._payload

    def close(self) -> None:
        self.sync_closes += 1

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        yield self._payload

    async def aclose(self) -> None:
        self.async_closes += 1


class _DualIterableOnly:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload
        self.sync_gen_closed = 0
        self.async_gen_closed = 0

    def __iter__(self) -> typing.Iterator[bytes]:
        try:
            yield self._payload
        finally:
            self.sync_gen_closed += 1

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        try:
            yield self._payload
        finally:
            self.async_gen_closed += 1


class _ClosableSyncIterable:
    def __init__(self, chunks: tuple[bytes, ...]) -> None:
        self._chunks = chunks
        self.gen_closed = 0

    def __iter__(self) -> typing.Iterator[bytes]:
        try:
            yield from self._chunks
        finally:
            self.gen_closed += 1


class _ClosableAsyncIterable:
    def __init__(self, chunks: tuple[bytes, ...]) -> None:
        self._chunks = chunks
        self.gen_closed = 0

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        try:
            for chunk in self._chunks:
                yield chunk
        finally:
            self.gen_closed += 1


class _NoAcloseAsyncIterator:
    def __init__(self, chunks: tuple[bytes, ...]) -> None:
        self._chunks = chunks
        self._idx = 0

    def __aiter__(self) -> "_NoAcloseAsyncIterator":
        return self

    async def __anext__(self) -> bytes:
        if self._idx >= len(self._chunks):
            raise StopAsyncIteration
        chunk = self._chunks[self._idx]
        self._idx += 1
        return chunk


class _NoAcloseAsyncIterable:
    def __init__(self, chunks: tuple[bytes, ...]) -> None:
        self._chunks = chunks

    def __aiter__(self) -> typing.AsyncIterator[bytes]:
        return _NoAcloseAsyncIterator(self._chunks)


@pytest.mark.anyio
async def test_encode_content_preserves_custom_bytestreams_and_snapshots_buffers() -> (
    None
):
    # Custom SyncByteStream, AsyncByteStream, seekable SyncByteStream, dual ByteStream
    sync_s = _TrackedSyncStream()
    headers_s, stream_s = encode_content(sync_s)
    assert stream_s is sync_s
    assert headers_s == {"Transfer-Encoding": "chunked"}

    req_s = httpx.Request("POST", url, content=sync_s)
    assert req_s.stream is sync_s
    assert isinstance(req_s.stream, httpx.SyncByteStream)
    assert b"".join(req_s.stream) == b"hello-sync"
    req_s.stream.close()
    assert sync_s.close_count == 1

    resp_sync_s = _TrackedSyncStream()
    resp_s = httpx.Response(200, content=resp_sync_s)
    assert resp_s.stream is resp_sync_s
    assert resp_s.read() == b"hello-sync"
    assert resp_sync_s.close_count == 1

    async_s = _TrackedAsyncStream()
    headers_a, stream_a = encode_content(async_s)
    assert stream_a is async_s
    assert headers_a == {"Transfer-Encoding": "chunked"}

    req_a = httpx.Request("POST", url, content=async_s)
    assert req_a.stream is async_s
    assert isinstance(req_a.stream, httpx.AsyncByteStream)
    assert b"".join([c async for c in req_a.stream]) == b"hello-async"
    await req_a.stream.aclose()
    assert async_s.close_count == 1

    resp_async_s = _TrackedAsyncStream()
    resp_a = httpx.Response(200, content=resp_async_s)
    assert resp_a.stream is resp_async_s
    assert await resp_a.aread() == b"hello-async"
    assert resp_async_s.close_count == 1

    seek_s = _SeekableSyncStream(b"12345")
    headers_f, stream_f = encode_content(seek_s)
    assert stream_f is seek_s
    assert headers_f == {"Content-Length": "5"}
    resp_f = httpx.Response(200, content=seek_s)
    assert resp_f.read() == b"12345"
    assert seek_s.close_count == 1

    dual_s = _DualTrackedStream()
    headers_d, stream_d = encode_content(dual_s)
    assert stream_d is dual_s
    assert headers_d == {"Transfer-Encoding": "chunked"}
    assert b"".join(dual_s) == b"dual"
    assert b"".join([c async for c in dual_s]) == b"dual"
    dual_s.close()
    await dual_s.aclose()
    assert (dual_s.sync_closes, dual_s.async_closes) == (1, 1)

    # ByteStream passthrough (empty and non-empty)
    bs_full = ByteStream(b"abc")
    h_full, s_full = encode_content(bs_full)
    assert s_full is bs_full
    assert h_full == {"Content-Length": "3"}

    bs_empty = ByteStream(b"")
    h_empty, s_empty = encode_content(bs_empty)
    assert s_empty is bs_empty
    assert h_empty == {}

    # ByteStream subclass stays streaming (no fake Content-Length, no eager read())
    class _StreamingByteStreamSub(ByteStream):
        def __init__(self) -> None:
            pass

        def __iter__(self) -> typing.Iterator[bytes]:
            yield b"sub-sync"

        async def __aiter__(self) -> typing.AsyncIterator[bytes]:
            yield b"sub-async"

    sub_sync = _StreamingByteStreamSub()
    h_sub, s_sub = encode_content(sub_sync)
    assert s_sub is sub_sync
    assert h_sub == {"Transfer-Encoding": "chunked"}

    resp_sub_sync = httpx.Response(200, content=_StreamingByteStreamSub())
    assert resp_sub_sync.is_stream_consumed is False
    assert resp_sub_sync.read() == b"sub-sync"

    resp_sub_async = httpx.Response(200, content=_StreamingByteStreamSub())
    assert resp_sub_async.is_stream_consumed is False
    assert await resp_sub_async.aread() == b"sub-async"

    # str, bytearray, and memoryview encoding / snapshot safety
    assert httpx.Request("POST", url, content="hello").read() == b"hello"
    assert httpx.Response(200, text="hi").content == b"hi"
    assert httpx.Response(200, html="<p>hi</p>").content == b"<p>hi</p>"

    buf = bytearray(b"snapshot")
    req_ba = httpx.Request("POST", url, content=typing.cast(typing.Any, buf))
    buf[:] = b"XXXXXXXX"
    assert req_ba.read() == b"snapshot"

    mv_backing = bytearray(b"memview!")
    req_mv = httpx.Request("POST", url, content=memoryview(mv_backing))
    mv_backing[:] = b"YYYYYYYY"
    assert req_mv.read() == b"memview!"

    # Text-mode streams (io.StringIO & wrapper with .file=TextIOBase) rejected eagerly
    with pytest.raises(TypeError, match="not a text-mode stream"):
        httpx.Request("POST", url, content=typing.cast(typing.Any, io.StringIO("text")))

    class _WrappedTextFile:
        def __init__(self) -> None:
            self.file = io.StringIO("wrapped")

    with pytest.raises(TypeError, match="not a text-mode stream"):
        httpx.Request("POST", url, content=typing.cast(typing.Any, _WrappedTextFile()))

    # Dual Iterable + AsyncIterable (non-ByteStream) wrapped in _DualIteratorByteStream
    dual_iter = _DualIterableOnly(b"both")
    h_di, s_di = encode_content(dual_iter)
    assert h_di == {"Transfer-Encoding": "chunked"}
    assert isinstance(s_di, httpx.SyncByteStream)
    assert isinstance(s_di, httpx.AsyncByteStream)
    assert b"".join(s_di) == b"both"
    assert b"".join([c async for c in s_di]) == b"both"
    s_di.close()
    await s_di.aclose()
    assert (dual_iter.sync_gen_closed, dual_iter.async_gen_closed) == (1, 1)


@pytest.mark.anyio
async def test_iterator_bytestream_rewind_cleanup_and_reentrant_guards() -> None:
    # 1. Seekable BytesIO with non-zero initial offset rewinds cleanly on replay
    bio = io.BytesIO(b"prefix-payload")
    bio.seek(7)
    w_bio = IteratorByteStream(bio)
    assert b"".join(w_bio) == b"payload"
    assert b"".join(w_bio) == b"payload"
    w_bio.close()
    assert bio.closed is False

    # 2. Non-seekable file-like (seekable() -> False, missing seek, OSError on tell)
    class _UnseekableReader:
        def __init__(self, *, mode: str) -> None:
            self._mode = mode
            self._done = False

        def read(self, size: int = -1) -> bytes:
            if self._done:
                return b""
            self._done = True
            return b"once"

        def seekable(self) -> bool:
            if self._mode == "oserror":
                raise OSError("unseekable")
            return False

        def tell(self) -> int:
            return 0  # pragma: no cover

        def seek(self, offset: int) -> int:
            return 0  # pragma: no cover

        def __iter__(self) -> typing.Iterator[bytes]:
            yield b"unused"  # pragma: no cover

    class _ReadOnlyNoSeek:
        def __init__(self) -> None:
            self._done = False

        def read(self, size: int = -1) -> bytes:
            if self._done:
                return b""
            self._done = True
            return b"once"

        def __iter__(self) -> typing.Iterator[bytes]:
            yield b"unused"  # pragma: no cover

    for reader in (
        _UnseekableReader(mode="false"),
        _UnseekableReader(mode="oserror"),
        _ReadOnlyNoSeek(),
    ):
        w_unseek = IteratorByteStream(reader)
        assert list(w_unseek) == [b"once"]
        with pytest.raises(httpx.StreamConsumed):
            list(w_unseek)

    # 3. Direct IteratorByteStream wrapping custom SyncByteStream delegates close once
    sync_inner = _TrackedSyncStream((b"a", b"b"))
    w_sync = IteratorByteStream(sync_inner)
    it_sync = iter(w_sync)
    assert next(it_sync) == b"a"
    w_sync.close()
    w_sync.close()
    assert sync_inner.close_count == 1

    # 4. Closable & non-closable distinct sync iterators + re-entrant running generator
    closable_s = _ClosableSyncIterable((b"c1", b"c2"))
    w_closable = IteratorByteStream(closable_s)
    assert list(w_closable) == [b"c1", b"c2"]
    assert closable_s.gen_closed == 1

    w_list = IteratorByteStream([b"l1", b"l2"])
    assert list(w_list) == [b"l1", b"l2"]
    assert list(w_list) == [b"l1", b"l2"]
    w_list.close()

    w_self_iter = IteratorByteStream(iter([b"s1"]))
    assert list(w_self_iter) == [b"s1"]

    reentrant_holder: list[IteratorByteStream] = []

    def _reentrant_gen() -> typing.Generator[bytes, None, None]:
        reentrant_holder[0].close()
        yield b"ok"

    w_reentrant = IteratorByteStream(_reentrant_gen())
    reentrant_holder.append(w_reentrant)
    assert list(w_reentrant) == [b"ok"]

    # 5. AsyncIteratorByteStream: aread StreamConsumed, custom aclose shielding,
    #    distinct closable/non-closable iterators, and re-entrant running async gen
    class _AsyncReader:
        def __init__(self) -> None:
            self._done = False

        async def aread(self, size: int) -> bytes:
            if self._done:
                return b""
            self._done = True
            return b"async-once"

        async def __aiter__(self) -> typing.AsyncIterator[bytes]:
            yield b"unused"  # pragma: no cover

    w_aread = AsyncIteratorByteStream(_AsyncReader())
    assert [c async for c in w_aread] == [b"async-once"]
    with pytest.raises(httpx.StreamConsumed):
        _ = [c async for c in w_aread]

    async_inner = _TrackedAsyncStream((b"a", b"b"), checkpoint_on_aclose=True)
    w_async = AsyncIteratorByteStream(async_inner)
    ait_async = aiter(w_async)
    assert await anext(ait_async) == b"a"
    with anyio.CancelScope() as scope:
        scope.cancel()
        await w_async.aclose()
    await w_async.aclose()
    assert async_inner.close_count == 1

    closable_a = _ClosableAsyncIterable((b"a1", b"a2"))
    w_ca = AsyncIteratorByteStream(closable_a)
    assert [c async for c in w_ca] == [b"a1", b"a2"]
    assert closable_a.gen_closed == 1

    w_no_aclose = AsyncIteratorByteStream(_NoAcloseAsyncIterable((b"n1",)))
    assert [c async for c in w_no_aclose] == [b"n1"]
    await w_no_aclose.aclose()

    reentrant_async_holder: list[AsyncIteratorByteStream] = []

    async def _reentrant_agen() -> typing.AsyncGenerator[bytes, None]:
        await reentrant_async_holder[0].aclose()
        yield b"aok"

    w_reentrant_a = AsyncIteratorByteStream(_reentrant_agen())
    reentrant_async_holder.append(w_reentrant_a)
    assert [c async for c in w_reentrant_a] == [b"aok"]

    # 6. UnattachedStream raises StreamClosed on sync and async iteration
    unattached = UnattachedStream()
    with pytest.raises(httpx.StreamClosed):
        list(unattached)
    with pytest.raises(httpx.StreamClosed):
        _ = [c async for c in unattached]
