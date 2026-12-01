from __future__ import annotations

import asyncio
import typing

import anyio
import httpcore
import pytest

import httpx
from httpx._transports._asyncio_backend import (
    _AsyncIONetworkBackend,
    _AsyncIOProtocol,
    _AsyncIOStream,
    _await_with_timeout,
)
from httpx._types import AsyncByteStream


class _TrackedAsyncStream(AsyncByteStream):
    def __init__(self, chunks: list[bytes] | None = None) -> None:
        self._chunks = chunks or [b"payload"]
        self.closed = 0

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        for chunk in self._chunks:  # pragma: no cover
            yield chunk  # pragma: no cover

    async def aclose(self) -> None:
        await anyio.lowlevel.checkpoint()
        self.closed += 1


class _FakeTransport(asyncio.Transport):
    def __init__(self) -> None:
        self.written: list[bytes] = []

    def is_closing(self) -> bool:
        return False

    def write(self, data: bytes | bytearray | memoryview) -> None:
        self.written.append(bytes(data))


# ---------------------------------------------------------------------------
# Finding #4 (P1/P2): event_hooks validation, setter, mutation snapshot,
# and AsyncClient sync-hook rejection parity with PR-45D.
# ---------------------------------------------------------------------------


def test_pr50c_event_hooks_validation_and_setter_parity() -> None:
    def ok_hook(arg: typing.Any) -> None:
        return None  # pragma: no cover

    for client_cls in (httpx.Client, httpx.AsyncClient):
        # Unknown key rejected with ValueError
        with pytest.raises(ValueError, match="Unknown event hook key"):
            client_cls(event_hooks={"requests": [ok_hook]})

        # Non-mapping rejected with TypeError
        with pytest.raises(TypeError, match="mapping or None"):
            client_cls(event_hooks=[ok_hook])  # type: ignore[arg-type]

        # Non-iterable, buffer, or mapping hook value rejected with TypeError
        bad_vals: tuple[typing.Any, ...] = (
            "hook",
            b"hook",
            bytearray(b"hook"),
            memoryview(b""),
            {},
            123,
        )
        for bad_val in bad_vals:
            with pytest.raises(TypeError, match="iterable of callables"):
                client_cls(event_hooks={"request": bad_val})

        # Non-callable hook element rejected with TypeError
        with pytest.raises(TypeError, match="must be callable"):
            client_cls(event_hooks={"response": [123]})  # type: ignore[list-item]

        # Setter supports None reset, atomic validation, and tuple/generator inputs
        client = client_cls(event_hooks={"request": (ok_hook,)})  # type: ignore[dict-item]
        assert client.event_hooks == {"request": [ok_hook], "response": []}

        with pytest.raises(ValueError, match="Unknown event hook key"):
            client.event_hooks = {"bogus": []}
        assert client.event_hooks == {"request": [ok_hook], "response": []}

        with pytest.raises(TypeError, match="must be callable"):
            client.event_hooks = {"request": ["not-callable"]}  # type: ignore[list-item]
        assert client.event_hooks == {"request": [ok_hook], "response": []}

        client.event_hooks = {"response": (h for h in (ok_hook,))}  # type: ignore[dict-item]
        assert client.event_hooks == {"request": [], "response": [ok_hook]}

        client.event_hooks = None
        assert client.event_hooks == {"request": [], "response": []}

        if isinstance(client, httpx.Client):
            client.close()


@pytest.mark.anyio
async def test_pr50c_async_client_rejects_sync_event_hooks_and_preserves_wrappers() -> (
    None
):
    def sync_req_hook(request: httpx.Request) -> None:
        return None

    def sync_resp_hook(response: httpx.Response) -> None:
        return None

    dispatched = False

    async def never_handler(request: httpx.Request) -> httpx.Response:
        nonlocal dispatched  # pragma: no cover
        dispatched = True  # pragma: no cover
        return httpx.Response(200)  # pragma: no cover

    # 1. Sync request hook rejected with clear TypeError, stream closed, not dispatched
    req_stream = _TrackedAsyncStream()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(never_handler),
        event_hooks={"request": [sync_req_hook]},
        trust_env=False,
    ) as client:
        with pytest.raises(
            TypeError, match="Cannot use a sync event hook in an AsyncClient"
        ):
            await client.send(
                httpx.Request("POST", "https://example.org/a", stream=req_stream)
            )
    assert not dispatched
    assert req_stream.closed == 1

    # 2. Sync response hook rejected, closing BOTH response and request streams
    resp_stream = _TrackedAsyncStream([b"resp-body"])
    req_stream2 = _TrackedAsyncStream()

    class _StreamingAsyncTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, stream=resp_stream)

    async with httpx.AsyncClient(
        transport=_StreamingAsyncTransport(),
        event_hooks={"response": [sync_resp_hook]},
        trust_env=False,
    ) as client:
        with pytest.raises(
            TypeError, match="Cannot use a sync event hook in an AsyncClient"
        ):
            await client.send(
                httpx.Request("POST", "https://example.org/b", stream=req_stream2)
            )
    assert resp_stream.closed == 1
    assert req_stream2.closed == 1

    # 3. Sync wrapper returning a coroutine (lambda / def wrapper) still works!
    seen: list[str] = []

    async def _async_record(label: str) -> None:
        await anyio.lowlevel.checkpoint()
        seen.append(label)

    def req_wrapper(request: httpx.Request) -> typing.Awaitable[None]:
        return _async_record(f"req:{request.url.path}")

    async def ok_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(ok_handler),
        event_hooks={
            "request": [req_wrapper],
            "response": [lambda resp: _async_record(f"resp:{resp.status_code}")],
        },
        trust_env=False,
    ) as client:
        r = await client.get("https://example.org/wrapped")
        assert r.status_code == 200
    assert seen == ["req:/wrapped", "resp:200"]


@pytest.mark.anyio
async def test_pr50c_event_hooks_mid_dispatch_mutation_does_not_skip_siblings() -> None:
    sync_order: list[str] = []

    def sync_req_1(request: httpx.Request) -> None:
        sync_order.append("req1")
        sc.event_hooks["request"].clear()

    def sync_req_2(request: httpx.Request) -> None:
        sync_order.append("req2")

    def sync_resp_1(response: httpx.Response) -> None:
        sync_order.append("resp1")
        sc.event_hooks["response"].clear()

    def sync_resp_2(response: httpx.Response) -> None:
        sync_order.append("resp2")

    with httpx.Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(200)),
        event_hooks={
            "request": [sync_req_1, sync_req_2],
            "response": [sync_resp_1, sync_resp_2],
        },
        trust_env=False,
    ) as sc:
        assert sc.get("https://example.org/").status_code == 200
    assert sync_order == ["req1", "req2", "resp1", "resp2"]

    async_order: list[str] = []

    async def async_req_1(request: httpx.Request) -> None:
        async_order.append("req1")
        ac.event_hooks["request"].clear()

    async def async_req_2(request: httpx.Request) -> None:
        async_order.append("req2")

    async def async_resp_1(response: httpx.Response) -> None:
        async_order.append("resp1")
        ac.event_hooks["response"].clear()

    async def async_resp_2(response: httpx.Response) -> None:
        async_order.append("resp2")

    async def ok_async(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(ok_async),
        event_hooks={
            "request": [async_req_1, async_req_2],
            "response": [async_resp_1, async_resp_2],
        },
        trust_env=False,
    ) as ac:
        assert (await ac.get("https://example.org/")).status_code == 200
    assert async_order == ["req1", "req2", "resp1", "resp2"]


# ---------------------------------------------------------------------------
# Finding #8 (P2): _asyncio_backend timeout & sleep input validation parity
# (reject bool/non-numeric, handle NaN and huge ints without OverflowError).
# ---------------------------------------------------------------------------


def test_pr50c_asyncio_backend_timeout_and_sleep_validation() -> None:
    async def _run() -> None:
        loop = asyncio.get_running_loop()
        transport = _FakeTransport()
        proto = _AsyncIOProtocol()
        proto.connection_made(transport)
        stream = _AsyncIOStream(loop=loop, transport=transport, protocol=proto)
        backend = _AsyncIONetworkBackend()

        # 1. read() & write() reject bool and non-numeric timeouts with TypeError
        for bad_timeout in (False, True, "1.0"):
            with pytest.raises(TypeError, match="Invalid timeout"):
                await stream.read(16, timeout=bad_timeout)  # type: ignore[arg-type]
            with pytest.raises(TypeError, match="Invalid timeout"):
                await stream.write(b"x", timeout=bad_timeout)  # type: ignore[arg-type]

        # NaN rejected with ValueError
        with pytest.raises(ValueError, match="NaN"):
            await stream.read(16, timeout=float("nan"))
        with pytest.raises(ValueError, match="NaN"):
            await stream.write(b"x", timeout=float("nan"))

        # Finite int, huge int & +inf work on active waits without OverflowError
        loop.call_later(0.005, proto.data_received, b"w1")
        assert await stream.read(16, timeout=1) == b"w1"
        loop.call_later(0.005, proto.data_received, b"hi")
        assert await stream.read(16, timeout=10**400) == b"hi"
        proto.data_received(b"ok")
        assert await stream.read(16, timeout=float("inf")) == b"ok"

        proto.pause_writing()
        loop.call_later(0.005, proto.resume_writing)
        await stream.write(b"ab", timeout=10**400)
        proto.pause_writing()
        loop.call_later(0.005, proto.resume_writing)
        await stream.write(b"cd", timeout=1)
        await stream.write(b"ef", timeout=float("inf"))
        assert transport.written == [b"ab", b"cd", b"ef"]

        # Negative huge int & -inf raise ReadTimeout / WriteTimeout cleanly
        for neg_timeout in (-(10**400), float("-inf")):
            with pytest.raises(httpcore.ReadTimeout):
                await stream.read(16, timeout=neg_timeout)
            with pytest.raises(httpcore.WriteTimeout):
                await stream.write(b"x", timeout=neg_timeout)

        # 2. _await_with_timeout handles int/huge int/inf/-inf/bool/NaN cleanly
        async def _val() -> int:
            return 42

        assert await _await_with_timeout(_val(), 1, loop) == 42
        assert await _await_with_timeout(_val(), 10**400, loop) == 42
        assert await _await_with_timeout(_val(), float("inf"), loop) == 42

        with pytest.raises(TimeoutError):
            await _await_with_timeout(_val(), -(10**400), loop)
        with pytest.raises(TimeoutError):
            await _await_with_timeout(_val(), float("-inf"), loop)
        with pytest.raises(TypeError, match="Invalid timeout"):
            await _await_with_timeout(_val(), False, loop)
        with pytest.raises(ValueError, match="NaN"):
            await _await_with_timeout(_val(), float("nan"), loop)

        # 3. sleep() rejects bool/non-numeric/NaN/negative, handles huge int cleanly
        for bad_sleep in (False, True, "0.1"):
            with pytest.raises(TypeError, match="Invalid sleep duration"):
                await backend.sleep(bad_sleep)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="NaN"):
            await backend.sleep(float("nan"))
        with pytest.raises(ValueError, match="non-negative"):
            await backend.sleep(-1)
        with pytest.raises(ValueError, match="non-negative"):
            await backend.sleep(-(10**400))

        await backend.sleep(0)
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(backend.sleep(10**400), timeout=0.01)

    asyncio.run(_run())
