from __future__ import annotations

import gc
import typing
import warnings

import pytest

import httpx


class _ResponseSubclass(httpx.Response):
    marker = "sub-response"


class _CustomAwaitable:
    def __init__(self, value: object) -> None:
        self._value = value

    def __await__(self) -> typing.Generator[None, None, object]:
        async def _resolve() -> object:
            return self._value

        return _resolve().__await__()


class _TrackedSyncRequestStream(httpx.SyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks
        self.gen_closed: list[bool] = []
        self.close_count = 0

    def __iter__(self) -> typing.Iterator[bytes]:
        try:
            yield from self._chunks
        finally:
            self.gen_closed.append(True)

    def close(self) -> None:
        self.close_count += 1


class _TrackedAsyncRequestStream(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks
        self.gen_closed: list[bool] = []
        self.close_count = 0

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        try:
            for chunk in self._chunks:
                yield chunk
        finally:
            self.gen_closed.append(True)

    async def aclose(self) -> None:
        self.close_count += 1


# ---------------------------------------------------------------------------
# 1. Sync MockTransport.handle_request() & Client validation
# ---------------------------------------------------------------------------


def test_pr26e_sync_valid_response_and_subclass() -> None:
    def _plain(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=request.content)

    def _sub(request: httpx.Request) -> httpx.Response:
        return _ResponseSubclass(201, content=request.content)

    transport_plain = httpx.MockTransport(_plain)
    direct = transport_plain.handle_request(
        httpx.Request("POST", "https://example.com/p", content=b"hi")
    )
    assert direct.status_code == 200
    assert direct.content == b"hi"

    with httpx.Client(transport=httpx.MockTransport(_sub), trust_env=False) as client:
        resp = client.post("https://example.com/sub", content=b"body")
    assert isinstance(resp, _ResponseSubclass)
    assert resp.marker == "sub-response"
    assert resp.status_code == 201
    assert resp.content == b"body"


def test_pr26e_sync_rejects_async_and_awaitable_handlers_without_warning() -> None:
    async def _async_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200)  # pragma: no cover

    def _awaitable_handler(request: httpx.Request) -> httpx.Response:
        return _CustomAwaitable(httpx.Response(200))  # type: ignore[return-value]

    with warnings.catch_warnings():
        warnings.simplefilter("error", RuntimeWarning)
        transport = httpx.MockTransport(_async_handler)
        with pytest.raises(
            TypeError, match=r"^Cannot use an async handler in a sync Client$"
        ):
            transport.handle_request(httpx.Request("GET", "https://example.com/"))

        with httpx.Client(transport=transport, trust_env=False) as client:
            with pytest.raises(
                TypeError, match=r"^Cannot use an async handler in a sync Client$"
            ):
                client.get("https://example.com/")
        gc.collect()

    with httpx.Client(
        transport=httpx.MockTransport(_awaitable_handler), trust_env=False
    ) as client:
        with pytest.raises(
            TypeError, match=r"^Cannot use an async handler in a sync Client$"
        ):
            client.get("https://example.com/")


@pytest.mark.parametrize(
    ("bad_value", "expected_type"),
    [
        (None, "NoneType"),
        ({"ok": True}, "dict"),
        ("not a response", "str"),
        (200, "int"),
    ],
)
def test_pr26e_sync_rejects_non_response_with_clear_message(
    bad_value: object, expected_type: str
) -> None:
    def _bad_handler(request: httpx.Request) -> httpx.Response:
        return bad_value  # type: ignore[return-value]

    transport = httpx.MockTransport(_bad_handler)
    with pytest.raises(TypeError) as direct_exc:
        transport.handle_request(httpx.Request("GET", "https://example.com/"))
    msg = str(direct_exc.value)
    assert "MockTransport handler must return a Response" in msg
    assert expected_type in msg
    assert "async handler" not in msg

    with httpx.Client(transport=transport, trust_env=False) as client:
        with pytest.raises(TypeError) as client_exc:
            client.get("https://example.com/")
    assert str(client_exc.value) == msg


# ---------------------------------------------------------------------------
# 2. Async MockTransport.handle_async_request() & AsyncClient validation
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr26e_async_valid_sync_async_awaitable_and_subclass() -> None:
    def _sync_handler(request: httpx.Request) -> httpx.Response:
        return _ResponseSubclass(200, content=b"sync:" + request.content)

    async def _async_handler(request: httpx.Request) -> httpx.Response:
        return _ResponseSubclass(201, content=b"async:" + request.content)

    def _awaitable_handler(request: httpx.Request) -> httpx.Response:
        return _CustomAwaitable(  # type: ignore[return-value]
            _ResponseSubclass(202, content=b"awaitable:" + request.content)
        )

    for handler, expected_status, expected_body in (
        (_sync_handler, 200, b"sync:payload"),
        (_async_handler, 201, b"async:payload"),
        (_awaitable_handler, 202, b"awaitable:payload"),
    ):
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), trust_env=False
        ) as client:
            resp = await client.post("https://example.com/ok", content=b"payload")
        assert isinstance(resp, _ResponseSubclass)
        assert resp.marker == "sub-response"
        assert resp.status_code == expected_status
        assert resp.content == expected_body


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("bad_value", "expected_type"),
    [
        (None, "NoneType"),
        ({"ok": True}, "dict"),
        ("not a response", "str"),
        (200, "int"),
    ],
)
async def test_pr26e_async_rejects_non_response_sync_async_and_awaitable(
    bad_value: object, expected_type: str
) -> None:
    def _bad_sync(request: httpx.Request) -> httpx.Response:
        return bad_value  # type: ignore[return-value]

    async def _bad_async(request: httpx.Request) -> httpx.Response:
        return bad_value  # type: ignore[return-value]

    def _bad_awaitable(request: httpx.Request) -> httpx.Response:
        return _CustomAwaitable(bad_value)  # type: ignore[return-value]

    # Exact sync baseline message for 1:1 parity check
    with pytest.raises(TypeError) as sync_exc:
        httpx.MockTransport(_bad_sync).handle_request(
            httpx.Request("GET", "https://example.com/")
        )
    expected_msg = str(sync_exc.value)
    assert "MockTransport handler must return a Response" in expected_msg
    assert expected_type in expected_msg

    for handler in (_bad_sync, _bad_async, _bad_awaitable):
        transport = httpx.MockTransport(handler)
        with pytest.raises(TypeError) as direct_exc:
            await transport.handle_async_request(
                httpx.Request("GET", "https://example.com/")
            )
        assert str(direct_exc.value) == expected_msg

        async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
            with pytest.raises(TypeError) as client_exc:
                await client.get("https://example.com/")
        assert str(client_exc.value) == expected_msg


@pytest.mark.anyio
async def test_pr26e_async_closes_nested_unawaited_coroutine_without_warning() -> None:
    async def _inner() -> httpx.Response:
        return httpx.Response(200)  # pragma: no cover

    async def _nested_coro_handler(request: httpx.Request) -> httpx.Response:
        return _inner()  # type: ignore[return-value]

    with warnings.catch_warnings():
        warnings.simplefilter("error", RuntimeWarning)
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_nested_coro_handler), trust_env=False
        ) as client:
            with pytest.raises(TypeError) as exc_info:
                await client.get("https://example.com/")
        gc.collect()

    assert "MockTransport handler must return a Response" in str(exc_info.value)
    assert "coroutine" in str(exc_info.value)


# ---------------------------------------------------------------------------
# 3. Request Stream Cleanup Parity on Invalid Handler Returns
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr26e_request_streams_closed_cleanly_on_invalid_handler_return() -> None:
    def _bad_sync(request: httpx.Request) -> httpx.Response:
        return None  # type: ignore[return-value]

    async def _bad_async(request: httpx.Request) -> httpx.Response:
        return {"bad": True}  # type: ignore[return-value]

    # Sync Client + SyncByteStream with non-Response return
    s_stream_1 = _TrackedSyncRequestStream([b"part-1", b"part-2"])
    with httpx.Client(transport=httpx.MockTransport(_bad_sync), trust_env=False) as sc:
        with pytest.raises(TypeError, match="MockTransport handler must return"):
            sc.send(
                httpx.Request("POST", "https://example.com/stream", stream=s_stream_1)
            )
    assert s_stream_1.gen_closed == [True]
    assert s_stream_1.close_count == 1

    # Sync Client + SyncByteStream with async handler
    s_stream_2 = _TrackedSyncRequestStream([b"part-a"])
    with warnings.catch_warnings():
        warnings.simplefilter("error", RuntimeWarning)
        with httpx.Client(
            transport=httpx.MockTransport(_bad_async), trust_env=False
        ) as sc:
            with pytest.raises(TypeError, match="Cannot use an async handler"):
                sc.send(
                    httpx.Request(
                        "POST", "https://example.com/stream", stream=s_stream_2
                    )
                )
        gc.collect()
    assert s_stream_2.gen_closed == [True]
    assert s_stream_2.close_count == 1

    # Async Client + AsyncByteStream with both bad sync and bad async handlers
    for handler in (_bad_sync, _bad_async):
        a_stream = _TrackedAsyncRequestStream([b"async-1", b"async-2"])
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), trust_env=False
        ) as ac:
            with pytest.raises(TypeError, match="MockTransport handler must return"):
                await ac.send(
                    httpx.Request(
                        "POST", "https://example.com/astream", stream=a_stream
                    )
                )
        assert a_stream.gen_closed == [True]
        assert a_stream.close_count == 1
