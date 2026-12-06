from __future__ import annotations

import enum
import typing

import httpcore
import pytest

import httpx
from httpx._transports.default import (
    _build_httpcore_request,
    _ensure_httpcore_fast_ctor,
)


class _BytesSub(bytes):
    pass


class _HeadersSub(httpx.Headers):
    pass


class _StubSyncPool:
    def __init__(self, stream_factory: typing.Callable[[], typing.Any]) -> None:
        self.requests: list[httpcore.Request] = []
        self._stream_factory = stream_factory

    def __enter__(self) -> _StubSyncPool:
        return self

    def __exit__(self, *args: typing.Any) -> None:
        self.close()

    def handle_request(self, request: httpcore.Request) -> typing.Any:
        self.requests.append(request)
        stream = self._stream_factory()
        if not isinstance(stream, _SyncBody):
            return type(
                "_FakeResp",
                (),
                {"status": 200, "headers": [], "stream": stream, "extensions": {}},
            )()
        return httpcore.Response(
            status=200,
            headers=[(b"content-type", b"application/json"), (b"x-test", b"ok")],
            content=stream,
        )

    def close(self) -> None:
        pass


class _StubAsyncPool:
    def __init__(self, stream_factory: typing.Callable[[], typing.Any]) -> None:
        self.requests: list[httpcore.Request] = []
        self._stream_factory = stream_factory

    async def __aenter__(self) -> _StubAsyncPool:
        return self

    async def __aexit__(self, *args: typing.Any) -> None:
        await self.aclose()

    async def handle_async_request(self, request: httpcore.Request) -> typing.Any:
        self.requests.append(request)
        stream = self._stream_factory()
        if not isinstance(stream, _AsyncBody):
            return type(
                "_FakeResp",
                (),
                {"status": 200, "headers": [], "stream": stream, "extensions": {}},
            )()
        return httpcore.Response(
            status=200,
            headers=[(b"content-type", b"application/json"), (b"x-test", b"ok")],
            content=stream,
        )

    async def aclose(self) -> None:
        pass


class _SyncBody:
    def __iter__(self) -> typing.Iterator[bytes]:
        yield b'{"ok":true}'

    def close(self) -> None:
        pass


class _AsyncBody:
    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        yield b'{"ok":true}'

    async def aclose(self) -> None:
        pass


def test_ensure_httpcore_fast_ctor_guards() -> None:
    assert _ensure_httpcore_fast_ctor(httpcore.Request, httpcore.URL) is True
    # Cached hit path.
    assert _ensure_httpcore_fast_ctor(httpcore.Request, httpcore.URL) is True

    # Layout mismatch returns False safely.
    class _WeirdURL(httpcore.URL):
        def __init__(self, *args: typing.Any, **kwargs: typing.Any) -> None:
            super().__init__(*args, **kwargs)
            self.extra_attr = True

    assert _ensure_httpcore_fast_ctor(httpcore.Request, _WeirdURL) is False

    # Constructor exception returns False safely.
    class _BrokenReq:
        def __init__(self, *args: typing.Any, **kwargs: typing.Any) -> None:
            raise RuntimeError("boom")

    assert _ensure_httpcore_fast_ctor(_BrokenReq, httpcore.URL) is False


@pytest.mark.anyio
async def test_fast_httpcore_request_matches_stdlib_ctor_sync_and_async() -> None:
    sync_pool = _StubSyncPool(_SyncBody)
    async_pool = _StubAsyncPool(_AsyncBody)

    sync_transport = httpx.HTTPTransport()
    sync_transport._pool = typing.cast(typing.Any, sync_pool)
    async_transport = httpx.AsyncHTTPTransport()
    async_transport._pool = typing.cast(typing.Any, async_pool)

    cases: list[tuple[str, str, dict[str, typing.Any]]] = [
        ("GET", "https://example.com/items?a=1", {}),
        ("MKCOL", "https://example.com:8443/dir", {}),
        ("GET", "https://example.com/orig", {"target": b"/custom-bytes"}),
        ("GET", "https://example.com/orig", {"target": "/custom-str"}),
        ("GET", "https://example.com/orig", {"target": _BytesSub(b"/sub-bytes")}),
    ]

    with httpx.Client(transport=sync_transport, trust_env=False) as sc:
        async with httpx.AsyncClient(transport=async_transport, trust_env=False) as ac:
            for method, url, ext in cases:
                sr = sc.request(
                    method,
                    url,
                    headers={"Proxy-Authorization": "Basic leak", "X-A": "1"},
                    extensions=ext,
                )
                ar = await ac.request(
                    method,
                    url,
                    headers={"Proxy-Authorization": "Basic leak", "X-A": "1"},
                    extensions=ext,
                )
                assert sr.status_code == 200 and ar.status_code == 200
                assert sr.content == b'{"ok":true}'
                assert ar.content == b'{"ok":true}'

    assert len(sync_pool.requests) == len(cases)
    assert len(async_pool.requests) == len(cases)

    for sreq, areq in zip(sync_pool.requests, async_pool.requests, strict=True):
        assert type(sreq) is httpcore.Request
        assert type(areq) is httpcore.Request
        assert type(sreq.url) is httpcore.URL
        assert type(areq.url) is httpcore.URL
        assert sreq.method == areq.method
        assert sreq.url == areq.url
        assert sreq.headers == areq.headers
        assert all(k.lower() != b"proxy-authorization" for k, _ in sreq.headers)
        assert set(sreq.__dict__) == {
            "method",
            "url",
            "headers",
            "stream",
            "extensions",
        }

    assert sync_pool.requests[1].method == b"MKCOL"
    assert sync_pool.requests[2].url.target == b"/custom-bytes"
    assert sync_pool.requests[3].url.target == b"/custom-str"
    assert sync_pool.requests[4].url.target == b"/sub-bytes"


@pytest.mark.anyio
async def test_custom_httpcore_request_fallback_and_non_iterable_stream_guard() -> None:
    calls: list[typing.Any] = []

    def _custom_req(**kwargs: typing.Any) -> httpcore.Request:
        calls.append(kwargs)
        return httpcore.Request(**kwargs)

    built = _build_httpcore_request(
        _custom_req,
        httpcore.URL,
        "GET",
        b"https",
        b"example.com",
        None,
        b"/",
        [(b"host", b"example.com")],
        httpx.ByteStream(b""),
        {},
    )
    assert type(built) is httpcore.Request
    assert len(calls) == 1

    # Non-iterable response stream still raises RuntimeError in Sync and Async.
    bad_sync_pool = _StubSyncPool(lambda: 12345)
    bad_sync_transport = httpx.HTTPTransport()
    bad_sync_transport._pool = typing.cast(typing.Any, bad_sync_pool)
    with pytest.raises(RuntimeError, match="sync iterable"):
        bad_sync_transport.handle_request(httpx.Request("GET", "https://example.com/"))

    bad_async_pool = _StubAsyncPool(lambda: 12345)
    bad_async_transport = httpx.AsyncHTTPTransport()
    bad_async_transport._pool = typing.cast(typing.Any, bad_async_pool)
    with pytest.raises(RuntimeError, match="async iterable"):
        await bad_async_transport.handle_async_request(
            httpx.Request("GET", "https://example.com/")
        )

    # Non-iterable objects whose metaclass defines __iter__ / __aiter__ must still fail!
    class _Color(enum.Enum):
        RED = 1

    enum_sync_transport = httpx.HTTPTransport()
    enum_sync_transport._pool = typing.cast(
        typing.Any, _StubSyncPool(lambda: _Color.RED)
    )
    with pytest.raises(RuntimeError, match="sync iterable"):
        enum_sync_transport.handle_request(httpx.Request("GET", "https://example.com/"))

    class _AsyncIterMeta(type):
        def __aiter__(cls) -> typing.AsyncIterator[bytes]:
            raise AssertionError(
                "metaclass __aiter__ must not be called"
            )  # pragma: no cover

    class _NotAsyncIterable(metaclass=_AsyncIterMeta):
        pass

    meta_async_transport = httpx.AsyncHTTPTransport()
    meta_async_transport._pool = typing.cast(
        typing.Any, _StubAsyncPool(lambda: _NotAsyncIterable())
    )
    with pytest.raises(RuntimeError, match="async iterable"):
        await meta_async_transport.handle_async_request(
            httpx.Request("GET", "https://example.com/")
        )


def test_headers_exact_type_first_dispatch_preserves_all_semantics() -> None:
    # Exact list of bytes tuples (wire path) & str tuples & dict & Headers & subclass.
    h_list = httpx.Headers([(b"Content-Type", b"application/json"), (b"X-A", b"1")])
    assert h_list["content-type"] == "application/json"
    assert h_list.encoding == "ascii"

    h_dict = httpx.Headers({"Content-Type": "application/json", "X-A": "1"})
    assert h_dict == h_list

    h_copy = httpx.Headers(h_list)
    assert h_copy == h_list

    h_sub = httpx.Headers(_HeadersSub({"X-Sub": "ok"}))
    assert h_sub["x-sub"] == "ok"

    h_utf8 = httpx.Headers([(b"x-note", "café".encode())], encoding="utf-8")
    assert h_utf8["x-note"] == "café"
    assert h_utf8.encoding == "utf-8"
