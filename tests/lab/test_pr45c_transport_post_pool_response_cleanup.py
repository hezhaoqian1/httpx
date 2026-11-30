from __future__ import annotations

import typing

import anyio
import httpcore
import pytest

import httpx


class _TrackedSyncRequestStream(httpx.SyncByteStream):
    def __init__(self) -> None:
        self.closed = False

    def __iter__(self) -> typing.Iterator[bytes]:
        yield b"req"  # pragma: no cover

    def close(self) -> None:
        self.closed = True


class _TrackedAsyncRequestStream(httpx.AsyncByteStream):
    def __init__(self) -> None:
        self.closed = False

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        yield b"req"  # pragma: no cover

    async def aclose(self) -> None:
        await anyio.lowlevel.checkpoint()
        self.closed = True


class _TrackedSyncRespStream:
    def __init__(self, *, fail_close: bool = False) -> None:
        self._fail_close = fail_close
        self.closed = False

    def __iter__(self) -> typing.Iterator[bytes]:
        yield b"resp"  # pragma: no cover

    def close(self) -> None:
        self.closed = True
        if self._fail_close:
            raise RuntimeError("secondary-sync-close-boom")


class _TrackedAsyncRespStream:
    def __init__(self, *, fail_close: bool = False) -> None:
        self._fail_close = fail_close
        self.closed = False

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        yield b"resp"  # pragma: no cover

    async def aclose(self) -> None:
        await anyio.lowlevel.checkpoint()
        self.closed = True
        if self._fail_close:
            raise RuntimeError("secondary-async-close-boom")


class _StreamOnlyResponse:
    """Pool response lacking top-level close()/aclose(), only stream.close/aclose."""

    def __init__(self, *, headers: typing.Any, stream: typing.Any) -> None:
        self.status = 200
        self.headers = headers
        self.stream = stream
        self.extensions: dict[str, typing.Any] = {}


class _StaticSyncPool:
    def __init__(self, response: typing.Any) -> None:
        self._response = response

    def handle_request(self, request: httpcore.Request) -> typing.Any:
        return self._response


class _StaticAsyncPool:
    def __init__(self, response: typing.Any) -> None:
        self._response = response

    async def handle_async_request(self, request: httpcore.Request) -> typing.Any:
        return self._response


def test_pr45c_sync_post_pool_failure_closes_response_and_request_streams() -> None:
    # 1. httpcore.Response with bad headers -> resp.close() & req stream close()
    resp_stream_1 = _TrackedSyncRespStream()
    hc_resp_1 = httpcore.Response(200, content=resp_stream_1)
    hc_resp_1.headers = typing.cast(typing.Any, [(123, 456)])
    req_stream_1 = _TrackedSyncRequestStream()
    transport_1 = httpx.HTTPTransport(trust_env=False)
    transport_1._pool = typing.cast(httpcore.ConnectionPool, _StaticSyncPool(hc_resp_1))
    with pytest.raises(AttributeError):
        transport_1.handle_request(
            httpx.Request(
                "POST",
                "https://example.test/",
                headers={"Host": "example.test"},
                stream=req_stream_1,
            )
        )
    assert resp_stream_1.closed is True
    assert req_stream_1.closed is True

    # 2. Stream-only pool response (no resp.close) falls back to resp.stream.close()
    resp_stream_2 = _TrackedSyncRespStream()
    raw_resp_2 = _StreamOnlyResponse(headers=[(123, 456)], stream=resp_stream_2)
    req_stream_2 = _TrackedSyncRequestStream()
    transport_2 = httpx.HTTPTransport(trust_env=False)
    transport_2._pool = typing.cast(
        httpcore.ConnectionPool, _StaticSyncPool(raw_resp_2)
    )
    with pytest.raises(AttributeError):
        transport_2.handle_request(
            httpx.Request(
                "POST",
                "https://example.test/",
                headers={"Host": "example.test"},
                stream=req_stream_2,
            )
        )
    assert resp_stream_2.closed is True
    assert req_stream_2.closed is True

    # 3. Non-iterable resp.stream (and unclosable) -> RuntimeError + closes req stream
    raw_resp_3 = _StreamOnlyResponse(headers=[], stream=object())
    req_stream_3 = _TrackedSyncRequestStream()
    transport_3 = httpx.HTTPTransport(trust_env=False)
    transport_3._pool = typing.cast(
        httpcore.ConnectionPool, _StaticSyncPool(raw_resp_3)
    )
    with pytest.raises(RuntimeError, match="sync iterable"):
        transport_3.handle_request(
            httpx.Request(
                "POST",
                "https://example.test/",
                headers={"Host": "example.test"},
                stream=req_stream_3,
            )
        )
    assert req_stream_3.closed is True

    # 4. Secondary close() error is suppressed so original TypeError surfaces
    resp_stream_4 = _TrackedSyncRespStream(fail_close=True)
    hc_resp_4 = httpcore.Response(200, content=resp_stream_4)
    hc_resp_4.headers = typing.cast(typing.Any, [(123, 456)])
    req_stream_4 = _TrackedSyncRequestStream()
    transport_4 = httpx.HTTPTransport(trust_env=False)
    transport_4._pool = typing.cast(httpcore.ConnectionPool, _StaticSyncPool(hc_resp_4))
    with pytest.raises(AttributeError):
        transport_4.handle_request(
            httpx.Request(
                "POST",
                "https://example.test/",
                headers={"Host": "example.test"},
                stream=req_stream_4,
            )
        )
    assert resp_stream_4.closed is True
    assert req_stream_4.closed is True


@pytest.mark.anyio
async def test_pr45c_async_post_pool_failure_closes_response_and_request_streams(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. httpcore.Response with malformed headers -> resp.aclose() & req stream aclose()
    resp_stream_1 = _TrackedAsyncRespStream()
    hc_resp_1 = httpcore.Response(200, content=resp_stream_1)
    hc_resp_1.headers = typing.cast(typing.Any, [(123, 456)])
    req_stream_1 = _TrackedAsyncRequestStream()
    transport_1 = httpx.AsyncHTTPTransport(trust_env=False)
    transport_1._pool = typing.cast(
        httpcore.AsyncConnectionPool, _StaticAsyncPool(hc_resp_1)
    )
    with pytest.raises(AttributeError):
        await transport_1.handle_async_request(
            httpx.Request(
                "POST",
                "https://example.test/",
                headers={"Host": "example.test"},
                stream=req_stream_1,
            )
        )
    assert resp_stream_1.closed is True
    assert req_stream_1.closed is True

    # 2. Stream-only pool response falls back to resp.stream.aclose()
    resp_stream_2 = _TrackedAsyncRespStream()
    raw_resp_2 = _StreamOnlyResponse(headers=[(123, 456)], stream=resp_stream_2)
    req_stream_2 = _TrackedAsyncRequestStream()
    transport_2 = httpx.AsyncHTTPTransport(trust_env=False)
    transport_2._pool = typing.cast(
        httpcore.AsyncConnectionPool, _StaticAsyncPool(raw_resp_2)
    )
    with pytest.raises(AttributeError):
        await transport_2.handle_async_request(
            httpx.Request(
                "POST",
                "https://example.test/",
                headers={"Host": "example.test"},
                stream=req_stream_2,
            )
        )
    assert resp_stream_2.closed is True
    assert req_stream_2.closed is True

    # 3. Non-async-iterable resp.stream (unclosable) -> RuntimeError + closes req stream
    raw_resp_3 = _StreamOnlyResponse(headers=[], stream=object())
    req_stream_3 = _TrackedAsyncRequestStream()
    transport_3 = httpx.AsyncHTTPTransport(trust_env=False)
    transport_3._pool = typing.cast(
        httpcore.AsyncConnectionPool, _StaticAsyncPool(raw_resp_3)
    )
    with pytest.raises(RuntimeError, match="async iterable"):
        await transport_3.handle_async_request(
            httpx.Request(
                "POST",
                "https://example.test/",
                headers={"Host": "example.test"},
                stream=req_stream_3,
            )
        )
    assert req_stream_3.closed is True

    # 4. Secondary aclose() error is suppressed so original TypeError surfaces
    resp_stream_4 = _TrackedAsyncRespStream(fail_close=True)
    hc_resp_4 = httpcore.Response(200, content=resp_stream_4)
    hc_resp_4.headers = typing.cast(typing.Any, [(123, 456)])
    req_stream_4 = _TrackedAsyncRequestStream()
    transport_4 = httpx.AsyncHTTPTransport(trust_env=False)
    transport_4._pool = typing.cast(
        httpcore.AsyncConnectionPool, _StaticAsyncPool(hc_resp_4)
    )
    with pytest.raises(AttributeError):
        await transport_4.handle_async_request(
            httpx.Request(
                "POST",
                "https://example.test/",
                headers={"Host": "example.test"},
                stream=req_stream_4,
            )
        )
    assert resp_stream_4.closed is True
    assert req_stream_4.closed is True

    # 5. Cancellation during post-pool Response construction shields BOTH aclose() calls
    resp_stream_5 = _TrackedAsyncRespStream()
    hc_resp_5 = httpcore.Response(200, headers=[], content=resp_stream_5)
    req_stream_5 = _TrackedAsyncRequestStream()
    transport_5 = httpx.AsyncHTTPTransport(trust_env=False)
    transport_5._pool = typing.cast(
        httpcore.AsyncConnectionPool, _StaticAsyncPool(hc_resp_5)
    )

    with anyio.CancelScope() as scope:

        def _cancel_in_response(*args: typing.Any, **kwargs: typing.Any) -> typing.Any:
            scope.cancel()
            raise RuntimeError("boom-under-cancel")

        monkeypatch.setattr("httpx._transports.default.Response", _cancel_in_response)
        with pytest.raises(RuntimeError, match="boom-under-cancel"):
            await transport_5.handle_async_request(
                httpx.Request(
                    "POST",
                    "https://example.test/",
                    headers={"Host": "example.test"},
                    stream=req_stream_5,
                )
            )

    assert resp_stream_5.closed is True
    assert req_stream_5.closed is True
