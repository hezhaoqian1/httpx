import io
import typing

import pytest

import httpx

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


def test_sync_transport_closes_abandoned_upload_stream_iterators() -> None:
    import httpcore

    class _EarlyRejectPool:
        def __init__(self, *, mode: str = "early_413") -> None:
            self.mode = mode
            self.resp_closed = False

        def handle_request(self, req: httpcore.Request) -> httpcore.Response:
            if self.mode == "no_iter":
                return httpcore.Response(413, content=b"rejected")
            if self.mode == "error":
                assert isinstance(req.stream, typing.Iterable)
                next(iter(req.stream))
                raise httpcore.WriteError("peer reset")
            if self.mode == "multi_iter":
                assert isinstance(req.stream, typing.Iterable)
                next(iter(req.stream))
                next(iter(req.stream))
                return httpcore.Response(413, content=b"rejected")
            if self.mode == "close_fails":
                assert isinstance(req.stream, typing.Iterable)
                next(iter(req.stream))
                resp = httpcore.Response(413, content=b"rejected")

                def _bad_close() -> None:
                    self.resp_closed = True
                    raise RuntimeError("pool close error")

                resp.close = _bad_close  # type: ignore[method-assign]
                return resp
            assert isinstance(req.stream, typing.Iterable)
            next(iter(req.stream))
            resp = httpcore.Response(413, content=b"rejected")
            orig_close = resp.close

            def _track_close() -> None:
                self.resp_closed = True
                orig_close()

            resp.close = _track_close  # type: ignore[method-assign]
            return resp

        def close(self) -> None:
            pass

    # 1. Early 413 closes suspended generator in custom SyncByteStream
    gen_closed = False

    class _GenStream(httpx.SyncByteStream):
        def __init__(self, *, raise_on_close: bool = False) -> None:
            self._raise_on_close = raise_on_close

        def __iter__(self) -> typing.Iterator[bytes]:
            nonlocal gen_closed
            try:
                yield b"chunk-1"
                yield b"chunk-2"  # pragma: no cover
            finally:
                gen_closed = True
                if self._raise_on_close:
                    raise RuntimeError("cleanup boom")

    transport = httpx.HTTPTransport(trust_env=False)
    pool = _EarlyRejectPool()
    transport._pool = pool  # type: ignore[assignment]
    req = httpx.Request("POST", "https://example.test/upload", stream=_GenStream())
    resp = transport.handle_request(req)
    assert resp.status_code == 413
    assert gen_closed is True

    # 2. ByteStream bypasses tracking cleanly (both normal and error paths)
    pool_ok = _EarlyRejectPool(mode="no_iter")
    transport._pool = pool_ok  # type: ignore[assignment]
    resp_bs = transport.handle_request(
        httpx.Request("POST", "https://example.test/upload", content=b"plain")
    )
    assert resp_bs.status_code == 413

    pool_err_bs = _EarlyRejectPool(mode="error")
    transport._pool = pool_err_bs  # type: ignore[assignment]
    with pytest.raises(httpx.WriteError):
        transport.handle_request(
            httpx.Request("POST", "https://example.test/upload", content=b"plain")
        )

    # 3. Never-iterated custom stream skips close_active_iters cleanly
    transport._pool = _EarlyRejectPool(mode="no_iter")  # type: ignore[assignment]
    assert (
        transport.handle_request(
            httpx.Request("POST", "https://example.test/upload", stream=_GenStream())
        ).status_code
        == 413
    )

    # 4. Mid-upload WriteError closes suspended generator
    gen_closed = False
    transport._pool = _EarlyRejectPool(mode="error")  # type: ignore[assignment]
    with pytest.raises(httpx.WriteError):
        transport.handle_request(
            httpx.Request("POST", "https://example.test/upload", stream=_GenStream())
        )
    assert gen_closed is True

    # 5. Iterator finally error closes httpcore response & preserves first exception
    pool_track = _EarlyRejectPool(mode="multi_iter")
    transport._pool = pool_track  # type: ignore[assignment]
    with pytest.raises(RuntimeError, match="cleanup boom"):
        transport.handle_request(
            httpx.Request(
                "POST",
                "https://example.test/upload",
                stream=_GenStream(raise_on_close=True),
            )
        )

    pool_close_err = _EarlyRejectPool(mode="close_fails")
    transport._pool = pool_close_err  # type: ignore[assignment]
    with pytest.raises(RuntimeError, match="cleanup boom"):
        transport.handle_request(
            httpx.Request(
                "POST",
                "https://example.test/upload",
                stream=_GenStream(raise_on_close=True),
            )
        )
    assert pool_close_err.resp_closed is True

    # 6. Self-iterable stream & plain iterator without close() are handled safely
    class _SelfIterStream(httpx.SyncByteStream):
        def __init__(self) -> None:
            self.closed = False

        def __iter__(self) -> typing.Iterator[bytes]:
            return self

        def __next__(self) -> bytes:
            return b"x"

        def close(self) -> None:
            self.closed = True  # pragma: no cover

    class _NoCloseIterStream(httpx.SyncByteStream):
        def __iter__(self) -> typing.Iterator[bytes]:
            return iter([b"x", b"y"])

    transport._pool = _EarlyRejectPool()  # type: ignore[assignment]
    self_stream = _SelfIterStream()
    assert (
        transport.handle_request(
            httpx.Request("POST", "https://example.test/upload", stream=self_stream)
        ).status_code
        == 413
    )
    assert self_stream.closed is False
    assert (
        transport.handle_request(
            httpx.Request(
                "POST", "https://example.test/upload", stream=_NoCloseIterStream()
            )
        ).status_code
        == 413
    )


@pytest.mark.anyio
async def test_async_transport_closes_abandoned_upload_stream_iterators() -> None:
    import httpcore

    class _EarlyRejectAsyncPool:
        def __init__(self, *, mode: str = "early_413") -> None:
            self.mode = mode
            self.resp_closed = False

        async def handle_async_request(
            self, req: httpcore.Request
        ) -> httpcore.Response:
            if self.mode == "no_iter":
                return httpcore.Response(413, content=b"rejected")
            if self.mode == "error":
                assert isinstance(req.stream, typing.AsyncIterable)
                await anext(aiter(req.stream))
                raise httpcore.WriteError("peer reset")
            if self.mode == "multi_iter":
                assert isinstance(req.stream, typing.AsyncIterable)
                await anext(aiter(req.stream))
                await anext(aiter(req.stream))
                return httpcore.Response(413, content=b"rejected")
            if self.mode == "close_fails":
                assert isinstance(req.stream, typing.AsyncIterable)
                await anext(aiter(req.stream))
                resp = httpcore.Response(413, content=b"rejected")

                async def _bad_aclose() -> None:
                    self.resp_closed = True
                    raise RuntimeError("pool aclose error")

                resp.aclose = _bad_aclose  # type: ignore[method-assign]
                return resp
            assert isinstance(req.stream, typing.AsyncIterable)
            await anext(aiter(req.stream))
            return httpcore.Response(413, content=b"rejected")

        async def aclose(self) -> None:
            pass

    agen_closed = False

    class _AGenStream(httpx.AsyncByteStream):
        def __init__(self, *, raise_on_close: bool = False) -> None:
            self._raise_on_close = raise_on_close

        async def __aiter__(self) -> typing.AsyncIterator[bytes]:
            nonlocal agen_closed
            try:
                yield b"chunk-1"
                yield b"chunk-2"  # pragma: no cover
            finally:
                agen_closed = True
                if self._raise_on_close:
                    raise RuntimeError("async cleanup boom")

    transport = httpx.AsyncHTTPTransport(trust_env=False)
    transport._pool = _EarlyRejectAsyncPool()  # type: ignore[assignment]
    resp = await transport.handle_async_request(
        httpx.Request("POST", "https://example.test/upload", stream=_AGenStream())
    )
    assert resp.status_code == 413
    assert agen_closed is True

    # ByteStream bypasses tracking cleanly (both normal and error paths)
    transport._pool = _EarlyRejectAsyncPool(mode="no_iter")  # type: ignore[assignment]
    assert (
        await transport.handle_async_request(
            httpx.Request("POST", "https://example.test/upload", content=b"plain")
        )
    ).status_code == 413

    transport._pool = _EarlyRejectAsyncPool(mode="error")  # type: ignore[assignment]
    with pytest.raises(httpx.WriteError):
        await transport.handle_async_request(
            httpx.Request("POST", "https://example.test/upload", content=b"plain")
        )

    # Never-iterated custom stream skips aclose_active_iters cleanly
    transport._pool = _EarlyRejectAsyncPool(mode="no_iter")  # type: ignore[assignment]
    assert (
        await transport.handle_async_request(
            httpx.Request("POST", "https://example.test/upload", stream=_AGenStream())
        )
    ).status_code == 413

    # Mid-upload WriteError closes suspended async generator
    agen_closed = False
    transport._pool = _EarlyRejectAsyncPool(mode="error")  # type: ignore[assignment]
    with pytest.raises(httpx.WriteError):
        await transport.handle_async_request(
            httpx.Request("POST", "https://example.test/upload", stream=_AGenStream())
        )
    assert agen_closed is True

    # Multiple active iterators raising in finally close httpcore response cleanly
    transport._pool = _EarlyRejectAsyncPool(mode="multi_iter")  # type: ignore[assignment]
    with pytest.raises(RuntimeError, match="async cleanup boom"):
        await transport.handle_async_request(
            httpx.Request(
                "POST",
                "https://example.test/upload",
                stream=_AGenStream(raise_on_close=True),
            )
        )

    pool_close_err = _EarlyRejectAsyncPool(mode="close_fails")
    transport._pool = pool_close_err  # type: ignore[assignment]
    with pytest.raises(RuntimeError, match="async cleanup boom"):
        await transport.handle_async_request(
            httpx.Request(
                "POST",
                "https://example.test/upload",
                stream=_AGenStream(raise_on_close=True),
            )
        )
    assert pool_close_err.resp_closed is True

    # Self-iterable AsyncByteStream & async iterator without aclose() handled safely
    class _SelfAIterStream(httpx.AsyncByteStream):
        def __init__(self) -> None:
            self.closed = False

        def __aiter__(self) -> typing.AsyncIterator[bytes]:
            return self

        async def __anext__(self) -> bytes:
            return b"x"

        async def aclose(self) -> None:
            self.closed = True  # pragma: no cover

    class _NoACloseIter:
        def __aiter__(self) -> typing.AsyncIterator[bytes]:
            return self

        async def __anext__(self) -> bytes:
            return b"x"

    class _NoACloseStream(httpx.AsyncByteStream):
        def __aiter__(self) -> typing.AsyncIterator[bytes]:
            return _NoACloseIter()

    transport._pool = _EarlyRejectAsyncPool()  # type: ignore[assignment]
    self_astream = _SelfAIterStream()
    assert (
        await transport.handle_async_request(
            httpx.Request("POST", "https://example.test/upload", stream=self_astream)
        )
    ).status_code == 413
    assert self_astream.closed is False
    assert (
        await transport.handle_async_request(
            httpx.Request(
                "POST", "https://example.test/upload", stream=_NoACloseStream()
            )
        )
    ).status_code == 413
