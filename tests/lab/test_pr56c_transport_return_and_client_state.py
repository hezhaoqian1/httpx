from __future__ import annotations

import typing

import pytest

import httpx


async def _dummy_coro() -> httpx.Response:
    return httpx.Response(200)  # pragma: no cover


def test_pr56c_sync_transport_non_response_closes_stream() -> None:
    class _BadSyncTransport(httpx.BaseTransport):
        def __init__(self, factory: typing.Callable[[], object]) -> None:
            self._factory = factory

        def handle_request(self, request: httpx.Request) -> httpx.Response:
            assert isinstance(request.stream, httpx.SyncByteStream)
            next(iter(request.stream))
            return typing.cast(httpx.Response, self._factory())

    for factory in (
        lambda: None,
        lambda: "not-a-response",
        lambda: _dummy_coro(),
    ):
        gen_closed = False

        def _body() -> typing.Iterator[bytes]:
            nonlocal gen_closed
            try:
                yield b"chunk-1"
            finally:
                gen_closed = True

        with httpx.Client(
            transport=_BadSyncTransport(factory),
            trust_env=False,
        ) as client:
            with pytest.raises(TypeError, match="Transport must return a Response"):
                client.post("https://example.test/upload", content=_body())

        assert gen_closed is True


@pytest.mark.anyio
async def test_pr56c_async_transport_non_response_closes_stream() -> None:
    class _BadAsyncTransport(httpx.AsyncBaseTransport):
        def __init__(self, factory: typing.Callable[[], object]) -> None:
            self._factory = factory

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            assert isinstance(request.stream, httpx.AsyncByteStream)
            await anext(aiter(request.stream))
            return typing.cast(httpx.Response, self._factory())

    for factory in (
        lambda: None,
        lambda: 123,
        lambda: _dummy_coro(),
    ):
        agen_closed = False

        async def _abody() -> typing.AsyncIterator[bytes]:
            nonlocal agen_closed
            try:
                yield b"chunk-1"
            finally:
                agen_closed = True

        async with httpx.AsyncClient(
            transport=_BadAsyncTransport(factory),
            trust_env=False,
        ) as client:
            with pytest.raises(TypeError, match="Transport must return a Response"):
                await client.post("https://example.test/upload", content=_abody())

        assert agen_closed is True


def test_pr56c_sync_send_validation_error_preserves_unopened_state() -> None:
    client = httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, text="ok")),
        trust_env=False,
    )
    gen_closed = False

    def _body() -> typing.Iterator[bytes]:
        nonlocal gen_closed
        try:
            yield b"a"
        finally:
            gen_closed = True

    gen = _body()
    assert next(gen) == b"a"

    with pytest.raises(TypeError):
        client.send(
            httpx.Request("POST", "https://example.test/x", content=gen),
            auth=typing.cast(httpx.Auth, 123),
        )
    assert gen_closed is True

    # Client must still be UNOPENED and usable via `with client:`.
    with client:
        resp = client.get("https://example.test/ok")
        assert resp.status_code == 200
        assert resp.text == "ok"


@pytest.mark.anyio
async def test_pr56c_async_send_validation_error_preserves_unopened_state() -> None:
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, text="ok")),
        trust_env=False,
    )
    agen_closed = False

    async def _abody() -> typing.AsyncIterator[bytes]:
        nonlocal agen_closed
        try:
            yield b"a"
        finally:
            agen_closed = True

    agen = _abody()
    assert await anext(agen) == b"a"

    with pytest.raises(TypeError):
        await client.send(
            httpx.Request("POST", "https://example.test/x", content=agen),
            auth=typing.cast(httpx.Auth, 123),
        )
    assert agen_closed is True

    # Client must still be UNOPENED and usable via `async with client:`.
    async with client:
        resp = await client.get("https://example.test/ok")
        assert resp.status_code == 200
        assert resp.text == "ok"
