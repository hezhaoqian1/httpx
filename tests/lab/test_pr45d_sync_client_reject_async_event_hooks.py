from __future__ import annotations

import gc
import typing
import warnings

import pytest

import httpx


class _TrackedSyncStream(httpx.SyncByteStream):
    def __init__(self, payload: bytes = b"body") -> None:
        self.payload = payload
        self.closed = 0

    def __iter__(self) -> typing.Iterator[bytes]:
        yield self.payload  # pragma: no cover

    def close(self) -> None:
        self.closed += 1


class _TrackedResponseStream(httpx.SyncByteStream):
    def __init__(self) -> None:
        self.closed = 0

    def __iter__(self) -> typing.Iterator[bytes]:
        yield b"resp"  # pragma: no cover

    def close(self) -> None:
        self.closed += 1


class _CustomAwaitable:
    def __await__(self) -> typing.Generator[None, None, None]:
        yield  # pragma: no cover


def test_pr45d_sync_client_rejects_async_request_and_response_event_hooks() -> None:
    async def async_request_hook(request: httpx.Request) -> None:
        request.headers["X-Hook"] = "ran"  # pragma: no cover

    async def async_response_hook(response: httpx.Response) -> None:
        response.headers["X-Hook"] = "ran"  # pragma: no cover

    def custom_awaitable_hook(request: httpx.Request) -> _CustomAwaitable:
        return _CustomAwaitable()

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", RuntimeWarning)

        # 1. Async request hook rejected before dispatch, request stream closed,
        #    coroutine closed with zero RuntimeWarning
        req_stream = _TrackedSyncStream()
        dispatched = False

        def handler_never_called(request: httpx.Request) -> httpx.Response:
            nonlocal dispatched  # pragma: no cover
            dispatched = True  # pragma: no cover
            return httpx.Response(200)  # pragma: no cover

        with httpx.Client(
            transport=httpx.MockTransport(handler_never_called),
            event_hooks={"request": [async_request_hook]},
            trust_env=False,
        ) as client:
            with pytest.raises(
                TypeError, match="Cannot use an async event hook in a sync Client"
            ):
                client.post("https://example.com/a", content=req_stream)
        assert not dispatched
        assert req_stream.closed == 1

        # 2. Custom non-coroutine awaitable request hook also rejected cleanly
        req_stream_aw = _TrackedSyncStream()
        with httpx.Client(
            transport=httpx.MockTransport(handler_never_called),
            event_hooks={"request": [custom_awaitable_hook]},
            trust_env=False,
        ) as client:
            with pytest.raises(
                TypeError, match="Cannot use an async event hook in a sync Client"
            ):
                client.post("https://example.com/aw", content=req_stream_aw)
        assert req_stream_aw.closed == 1

        # 3. Async response hook rejected, closing BOTH response and request streams
        resp_stream = _TrackedResponseStream()
        req_stream_resp = _TrackedSyncStream()

        class _StreamingTransport(httpx.BaseTransport):
            def handle_request(self, request: httpx.Request) -> httpx.Response:
                return httpx.Response(200, stream=resp_stream)

        with httpx.Client(
            transport=_StreamingTransport(),
            event_hooks={"response": [async_response_hook]},
            trust_env=False,
        ) as client:
            with pytest.raises(
                TypeError, match="Cannot use an async event hook in a sync Client"
            ):
                client.post("https://example.com/b", content=req_stream_resp)
        assert resp_stream.closed == 1
        assert req_stream_resp.closed == 1

        gc.collect()
    assert not [w for w in caught if issubclass(w.category, RuntimeWarning)]


def test_pr45d_sync_client_preserves_sync_event_hooks() -> None:
    events: list[str] = []

    def sync_req_hook(request: httpx.Request) -> None:
        events.append(f"req:{request.url.path}")

    def sync_resp_hook(response: httpx.Response) -> None:
        events.append(f"resp:{response.status_code}")

    with httpx.Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, text="ok")),
        event_hooks={"request": [sync_req_hook], "response": [sync_resp_hook]},
        trust_env=False,
    ) as client:
        resp = client.get("https://example.com/ok")
    assert resp.status_code == 200
    assert events == ["req:/ok", "resp:200"]
