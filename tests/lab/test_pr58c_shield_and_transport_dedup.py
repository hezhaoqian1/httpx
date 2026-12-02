from __future__ import annotations

import asyncio
import time
import typing

import anyio
import httpcore
import pytest

import httpx
import httpx._models as _models
from httpx._client import BoundAsyncStream
from httpx._transports.default import (
    AsyncResponseStream,
    _strip_proxy_authorization,
    _validate_outbound_http_request,
)


@pytest.mark.anyio
async def test_pr58c_response_aclose_direct_hop_single_scope_and_guards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Ensure _anyio is loaded
    with _models._shield_cancellation():
        pass

    scope_count = 0
    orig_move_on_after = _models._anyio.move_on_after

    def _count_move_on_after(delay: float, shield: bool = False) -> typing.Any:
        nonlocal scope_count
        scope_count += 1
        return orig_move_on_after(delay, shield=shield)

    monkeypatch.setattr(_models._anyio, "move_on_after", _count_move_on_after)

    # 1. Response -> BoundAsyncStream -> AsyncResponseStream uses only 1 CancelScope,
    #    sets response.elapsed, and still shields async cleanup under cancellation.
    finished_cleanup = False

    class _SlowCloseAsyncStream:
        async def __aiter__(self) -> typing.AsyncIterator[bytes]:
            yield b"chunk1"  # pragma: no cover

        async def aclose(self) -> None:
            nonlocal finished_cleanup
            await anyio.sleep(0.02)
            finished_cleanup = True

    inner = AsyncResponseStream(typing.cast(typing.Any, _SlowCloseAsyncStream()))
    resp = httpx.Response(200, stream=inner)
    resp.stream = BoundAsyncStream(inner, response=resp, start=time.perf_counter())

    with anyio.CancelScope() as outer:
        outer.cancel()
        await resp.aclose()
    assert finished_cleanup is True
    assert scope_count == 1
    assert hasattr(resp, "_elapsed")

    # 1b. Primed AsyncResponseStream._aiter_gen is also closed inside _aclose_unshielded
    primed_closed = False

    class _PrimedAsyncStream:
        async def __aiter__(self) -> typing.AsyncIterator[bytes]:
            yield b"chunk1"
            yield b"chunk2"  # pragma: no cover

        async def aclose(self) -> None:
            nonlocal primed_closed
            primed_closed = True

    inner_primed = AsyncResponseStream(typing.cast(typing.Any, _PrimedAsyncStream()))
    resp_primed = httpx.Response(200, stream=inner_primed)
    gen = aiter(inner_primed)
    assert await anext(gen) == b"chunk1"
    await resp_primed.aclose()
    assert primed_closed is True

    # 2. AsyncResponseStream without aclose attribute on underlying httpcore stream
    class _NoAcloseStream:
        async def __aiter__(self) -> typing.AsyncIterator[bytes]:
            yield b"x"  # pragma: no cover

    scope_count = 0
    resp_no_aclose = httpx.Response(
        200,
        stream=AsyncResponseStream(typing.cast(typing.Any, _NoAcloseStream())),
    )
    await resp_no_aclose.aclose()
    assert scope_count == 1

    # 3. BoundAsyncStream wrapping a custom AsyncByteStream calls stream.aclose()
    custom_closed = False

    class _CustomAsyncStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> typing.AsyncIterator[bytes]:
            yield b"c"  # pragma: no cover

        async def aclose(self) -> None:
            nonlocal custom_closed
            custom_closed = True

    custom_stream = _CustomAsyncStream()
    resp_custom = httpx.Response(200, stream=custom_stream)
    resp_custom.stream = BoundAsyncStream(
        custom_stream,
        response=resp_custom,
        start=time.perf_counter(),
    )
    await resp_custom.aclose()
    assert custom_closed is True

    # 4. Instance-level aclose override falls back to the overridden method
    override_called = False
    inner_override = AsyncResponseStream(typing.cast(typing.Any, _NoAcloseStream()))
    resp_override = httpx.Response(200, stream=inner_override)

    async def _custom_aclose() -> None:
        nonlocal override_called
        override_called = True

    inner_override.__dict__["aclose"] = _custom_aclose
    await resp_override.aclose()
    assert override_called is True

    # 5. Hanging inner aclose() is still bounded by _SHIELDED_CLOSE_TIMEOUT
    monkeypatch.setattr(_models, "_SHIELDED_CLOSE_TIMEOUT", 0.03)

    class _HangingCloseAsyncStream:
        async def __aiter__(self) -> typing.AsyncIterator[bytes]:
            yield b"chunk"  # pragma: no cover

        async def aclose(self) -> None:
            await anyio.sleep(10.0)  # pragma: no cover

    resp_hang = httpx.Response(
        200,
        stream=AsyncResponseStream(typing.cast(typing.Any, _HangingCloseAsyncStream())),
    )
    await resp_hang.aclose()

    # 6. Direct unnested AsyncResponseStream.aclose() still shields cleanly
    direct_done = False

    class _DirectAsyncStream:
        async def __aiter__(self) -> typing.AsyncIterator[bytes]:
            yield b"chunk"  # pragma: no cover

        async def aclose(self) -> None:
            nonlocal direct_done
            await anyio.sleep(0.01)
            direct_done = True

    monkeypatch.setattr(_models, "_SHIELDED_CLOSE_TIMEOUT", 1.0)
    direct_stream = AsyncResponseStream(typing.cast(typing.Any, _DirectAsyncStream()))
    with anyio.CancelScope() as outer2:
        outer2.cancel()
        await direct_stream.aclose()
    assert direct_done is True

    # Direct BoundAsyncStream.aclose() sets response.elapsed and closes inner stream
    direct_bound_done = False

    class _DirectBoundStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> typing.AsyncIterator[bytes]:
            yield b"x"  # pragma: no cover

        async def aclose(self) -> None:
            nonlocal direct_bound_done
            direct_bound_done = True

    resp_db = httpx.Response(200)
    bs = BoundAsyncStream(
        _DirectBoundStream(), response=resp_db, start=time.perf_counter()
    )
    await bs.aclose()
    assert direct_bound_done is True
    assert hasattr(resp_db, "_elapsed")


@pytest.mark.anyio
async def test_pr58c_inner_cancelled_scope_inside_outer_shield_still_shields() -> None:
    # Regression guard for Repro 3B: an inner cancelled CancelScope inside an outer
    # _shield_cancellation() must NEVER disable shielding for resp.aclose().
    cleanup_done = False

    class _SlowCloseAsyncStream:
        async def __aiter__(self) -> typing.AsyncIterator[bytes]:
            yield b"x"  # pragma: no cover

        async def aclose(self) -> None:
            nonlocal cleanup_done
            await anyio.sleep(0.02)
            cleanup_done = True

    resp = httpx.Response(
        200,
        stream=AsyncResponseStream(typing.cast(typing.Any, _SlowCloseAsyncStream())),
    )
    with _models._shield_cancellation():
        with anyio.CancelScope() as inner:
            inner.cancel()
            await resp.aclose()
    assert cleanup_done is True


def test_pr58c_spawned_child_task_inside_shield_still_shields() -> None:
    # Regression guard for Repro 3A: a child asyncio.Task spawned inside an outer
    # _shield_cancellation() must STILL shield its own resp.aclose() calls.
    async def _run() -> bool:
        child_cleanup_done = False

        class _SlowCloseAsyncStream:
            async def __aiter__(self) -> typing.AsyncIterator[bytes]:
                yield b"x"  # pragma: no cover

            async def aclose(self) -> None:
                nonlocal child_cleanup_done
                await anyio.sleep(0.02)
                child_cleanup_done = True

        async def _child() -> None:
            resp = httpx.Response(
                200,
                stream=AsyncResponseStream(
                    typing.cast(typing.Any, _SlowCloseAsyncStream())
                ),
            )
            with anyio.CancelScope() as scope:
                scope.cancel()
                await resp.aclose()

        with _models._shield_cancellation():
            task = asyncio.create_task(_child())
        await task
        return child_cleanup_done

    assert asyncio.run(_run()) is True


def test_pr58c_validate_outbound_proxy_auth_flag_and_strip() -> None:
    hdrs_plain = [
        (b"Host", b"example.com"),
        (b"X-Custom-19-HeaderX", b"val"),
    ]
    assert _validate_outbound_http_request("GET", b"/", hdrs_plain) is False
    assert _strip_proxy_authorization(hdrs_plain) == hdrs_plain

    hdrs_proxy = [
        (b"Host", b"example.com"),
        (b"PrOxY-AuThOrIzAtIoN", b"Basic secret"),
    ]
    assert _validate_outbound_http_request("GET", b"/", hdrs_proxy) is True
    assert _strip_proxy_authorization(hdrs_proxy) == [(b"Host", b"example.com")]


@pytest.mark.anyio
async def test_pr58c_sync_async_transport_single_pass_url_and_proxy_auth() -> None:
    class _CountingURL(httpx.URL):
        def __init__(self, url: str) -> None:
            super().__init__(url)
            self.counts: dict[str, int] = {
                "raw_scheme": 0,
                "raw_host": 0,
                "port": 0,
                "raw_path": 0,
            }

        @property
        def raw_scheme(self) -> bytes:
            self.counts["raw_scheme"] += 1
            return super().raw_scheme

        @property
        def raw_host(self) -> bytes:
            self.counts["raw_host"] += 1
            return super().raw_host

        @property
        def port(self) -> int | None:
            self.counts["port"] += 1
            return super().port

        @property
        def raw_path(self) -> bytes:
            self.counts["raw_path"] += 1
            return super().raw_path

    seen_sync: list[list[tuple[bytes, bytes]]] = []
    seen_async: list[list[tuple[bytes, bytes]]] = []

    class _SyncCapturePool:
        def handle_request(self, req: httpcore.Request) -> httpcore.Response:
            seen_sync.append(list(req.headers))
            return httpcore.Response(200, content=b"ok")

        def __enter__(self) -> _SyncCapturePool:
            return self

        def __exit__(self, *args: object) -> None:
            pass

    class _AsyncCapturePool:
        async def handle_async_request(
            self, req: httpcore.Request
        ) -> httpcore.Response:
            seen_async.append(list(req.headers))
            return httpcore.Response(200, content=b"ok")

        async def __aenter__(self) -> _AsyncCapturePool:
            return self

        async def __aexit__(self, *args: object) -> None:
            pass

    st = httpx.HTTPTransport()
    st._pool = typing.cast(typing.Any, _SyncCapturePool())
    at = httpx.AsyncHTTPTransport()
    at._pool = typing.cast(typing.Any, _AsyncCapturePool())

    # 1. Single-pass URL component reads (exact count == 1) + Proxy-Auth stripped
    sync_url = _CountingURL("https://example.com:8443/v1?x=1")
    sync_req = httpx.Request(
        "GET",
        "https://example.com:8443/v1?x=1",
        headers={"Proxy-Authorization": "Basic sec"},
    )
    sync_req.url = sync_url
    with st:
        r_sync = st.handle_request(sync_req)
        r_sync.read()

    async_url = _CountingURL("https://example.com:8443/v1?x=1")
    async_req = httpx.Request(
        "GET",
        "https://example.com:8443/v1?x=1",
        headers={"Proxy-Authorization": "Basic sec"},
    )
    async_req.url = async_url
    async with at:
        r_async = await at.handle_async_request(async_req)
        await r_async.aread()

    assert sync_url.counts == {"raw_scheme": 1, "raw_host": 1, "port": 1, "raw_path": 1}
    assert async_url.counts == sync_url.counts
    assert seen_sync == seen_async
    assert all(k.lower() != b"proxy-authorization" for k, _ in seen_sync[0])

    # 2. HTTP forward proxy + HTTP target preserves Proxy-Authorization (Sync/Async)
    st_proxy = httpx.HTTPTransport(proxy="http://proxy.local:8080")
    st_proxy._pool = typing.cast(typing.Any, _SyncCapturePool())
    at_proxy = httpx.AsyncHTTPTransport(proxy="http://proxy.local:8080")
    at_proxy._pool = typing.cast(typing.Any, _AsyncCapturePool())

    seen_sync.clear()
    seen_async.clear()
    req_http_s = httpx.Request(
        "GET",
        "http://example.com/v1",
        headers={"Proxy-Authorization": "Basic keepme"},
    )
    req_http_a = httpx.Request(
        "GET",
        "http://example.com/v1",
        headers={"Proxy-Authorization": "Basic keepme"},
    )
    with st_proxy:
        st_proxy.handle_request(req_http_s).read()
    async with at_proxy:
        await (await at_proxy.handle_async_request(req_http_a)).aread()

    assert seen_sync == seen_async
    assert (b"Proxy-Authorization", b"Basic keepme") in seen_sync[0]
