from __future__ import annotations

import datetime
import typing

import pytest

import httpx
from httpx._content import ByteStream

if typing.TYPE_CHECKING:  # pragma: no cover
    from _typeshed.wsgi import StartResponse, WSGIEnvironment


class _SyncStream(httpx.SyncByteStream):
    def __iter__(self) -> typing.Iterator[bytes]:
        yield b"stream-sync"


class _AsyncStream(httpx.AsyncByteStream):
    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        yield b"stream-async"


# ---------------------------------------------------------------------------
# 1. MockTransport pre-buffered responses (Sync & Async, .get() & .stream())
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr33a_mock_transport_prebuffered_response_elapsed_parity() -> None:
    factories: tuple[typing.Callable[[], httpx.Response], ...] = (
        lambda: httpx.Response(200),
        lambda: httpx.Response(200, content=b"raw-bytes"),
        lambda: httpx.Response(200, text="hello-text"),
        lambda: httpx.Response(200, json={"ok": True}),
    )

    for make_response in factories:
        sync_hook_elapsed: list[datetime.timedelta] = []

        def _sync_handler(
            request: httpx.Request,
            *,
            factory: typing.Callable[[], httpx.Response] = make_response,
        ) -> httpx.Response:
            return factory()

        def _sync_hook(
            response: httpx.Response,
            *,
            sink: list[datetime.timedelta] = sync_hook_elapsed,
        ) -> None:
            sink.append(response.elapsed)

        with httpx.Client(
            transport=httpx.MockTransport(_sync_handler),
            event_hooks={"response": [_sync_hook]},
            trust_env=False,
        ) as client:
            r_get = client.get("https://elapsed.test/get")
            assert isinstance(r_get.elapsed, datetime.timedelta)
            assert r_get.elapsed >= datetime.timedelta(0)
            assert type(r_get.stream) is ByteStream

            with client.stream("GET", "https://elapsed.test/stream") as r_stream:
                assert isinstance(r_stream.elapsed, datetime.timedelta)
                assert r_stream.elapsed >= datetime.timedelta(0)
                assert type(r_stream.stream) is ByteStream
                r_stream.read()
            assert isinstance(r_stream.elapsed, datetime.timedelta)

        assert len(sync_hook_elapsed) == 2
        assert all(e >= datetime.timedelta(0) for e in sync_hook_elapsed)

        async_hook_elapsed: list[datetime.timedelta] = []

        async def _async_handler(
            request: httpx.Request,
            *,
            factory: typing.Callable[[], httpx.Response] = make_response,
        ) -> httpx.Response:
            return factory()

        async def _async_hook(
            response: httpx.Response,
            *,
            sink: list[datetime.timedelta] = async_hook_elapsed,
        ) -> None:
            sink.append(response.elapsed)

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_async_handler),
            event_hooks={"response": [_async_hook]},
            trust_env=False,
        ) as aclient:
            ar_get = await aclient.get("https://elapsed.test/get")
            assert isinstance(ar_get.elapsed, datetime.timedelta)
            assert ar_get.elapsed >= datetime.timedelta(0)
            assert type(ar_get.stream) is ByteStream

            async with aclient.stream(
                "GET", "https://elapsed.test/stream"
            ) as ar_stream:
                assert isinstance(ar_stream.elapsed, datetime.timedelta)
                assert ar_stream.elapsed >= datetime.timedelta(0)
                assert type(ar_stream.stream) is ByteStream
                await ar_stream.aread()
            assert isinstance(ar_stream.elapsed, datetime.timedelta)

        assert len(async_hook_elapsed) == 2
        assert all(e >= datetime.timedelta(0) for e in async_hook_elapsed)


# ---------------------------------------------------------------------------
# 2. WSGITransport 500, Redirect chains, & Pre-set elapsed preservation
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr33a_wsgi_500_redirects_and_preset_elapsed_preservation() -> None:
    # (a) WSGITransport(raise_app_exceptions=False) returning Response(500)
    def _boom_wsgi(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        raise RuntimeError("wsgi-boom")

    with httpx.Client(
        transport=httpx.WSGITransport(app=_boom_wsgi, raise_app_exceptions=False),
        trust_env=False,
    ) as client:
        r_500 = client.get("http://wsgi.test/boom")
    assert r_500.status_code == 500
    assert isinstance(r_500.elapsed, datetime.timedelta)
    assert r_500.elapsed >= datetime.timedelta(0)

    # (b) Redirect chains with pre-buffered 302 -> 200 (Sync & Async)
    def _redirect_sync(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/start":
            return httpx.Response(302, headers={"Location": "/end"})
        return httpx.Response(200, text="done")

    async def _redirect_async(request: httpx.Request) -> httpx.Response:
        return _redirect_sync(request)

    with httpx.Client(
        transport=httpx.MockTransport(_redirect_sync),
        follow_redirects=True,
        trust_env=False,
    ) as client:
        r_redir = client.get("https://elapsed.test/start")
    assert r_redir.status_code == 200
    assert len(r_redir.history) == 1
    assert isinstance(r_redir.history[0].elapsed, datetime.timedelta)
    assert r_redir.history[0].elapsed >= datetime.timedelta(0)
    assert isinstance(r_redir.elapsed, datetime.timedelta)
    assert r_redir.elapsed >= datetime.timedelta(0)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_redirect_async),
        follow_redirects=True,
        trust_env=False,
    ) as aclient:
        ar_redir = await aclient.get("https://elapsed.test/start")
    assert ar_redir.status_code == 200
    assert len(ar_redir.history) == 1
    assert isinstance(ar_redir.history[0].elapsed, datetime.timedelta)
    assert ar_redir.history[0].elapsed >= datetime.timedelta(0)
    assert isinstance(ar_redir.elapsed, datetime.timedelta)
    assert ar_redir.elapsed >= datetime.timedelta(0)

    # (c) Pre-set response.elapsed on closed response MUST be preserved untouched
    preset = datetime.timedelta(seconds=12.5)

    def _preset_sync(request: httpx.Request) -> httpx.Response:
        resp = httpx.Response(200, content=b"cached")
        resp.elapsed = preset
        return resp

    async def _preset_async(request: httpx.Request) -> httpx.Response:
        return _preset_sync(request)

    with httpx.Client(
        transport=httpx.MockTransport(_preset_sync), trust_env=False
    ) as client:
        r_preset = client.get("https://elapsed.test/preset")
    assert r_preset.elapsed == preset

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_preset_async), trust_env=False
    ) as aclient:
        ar_preset = await aclient.get("https://elapsed.test/preset")
    assert ar_preset.elapsed == preset


# ---------------------------------------------------------------------------
# 3. Streaming unclosed responses & standalone Response contract preservation
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr33a_streaming_and_standalone_response_elapsed_contracts() -> None:
    def _stream_sync(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=_SyncStream())

    async def _stream_async(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=_AsyncStream())

    with httpx.Client(
        transport=httpx.MockTransport(_stream_sync), trust_env=False
    ) as client:
        with client.stream("GET", "https://elapsed.test/s") as r_s:
            with pytest.raises(RuntimeError, match=r"'\.elapsed'"):
                _ = r_s.elapsed
            assert r_s.read() == b"stream-sync"
        assert isinstance(r_s.elapsed, datetime.timedelta)
        assert r_s.elapsed >= datetime.timedelta(0)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_stream_async), trust_env=False
    ) as aclient:
        async with aclient.stream("GET", "https://elapsed.test/a") as r_a:
            with pytest.raises(RuntimeError, match=r"'\.elapsed'"):
                _ = r_a.elapsed
            assert await r_a.aread() == b"stream-async"
        assert isinstance(r_a.elapsed, datetime.timedelta)
        assert r_a.elapsed >= datetime.timedelta(0)

    # Standalone pre-buffered Response outside a client MUST still raise RuntimeError
    standalone = httpx.Response(200, content=b"standalone")
    with pytest.raises(RuntimeError, match=r"'\.elapsed'"):
        _ = standalone.elapsed
