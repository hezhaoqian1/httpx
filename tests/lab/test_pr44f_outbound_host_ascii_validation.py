from __future__ import annotations

import typing

import httpcore
import pytest

import httpx
from httpx._transports.default import _validate_outbound_http_request

_INVALID_HOST_VALUES: tuple[bytes, ...] = (
    b"example.com\x80",
    b"example.com\xff",
    "münchen.de".encode(),
    "bücher.example:8080".encode(),
)

_VALID_HOST_VALUES: tuple[bytes, ...] = (
    b"",
    b"example.com",
    b"example.com:8443",
    b"xn--mnchen-3ya.de",
    b"[::1]:8443",
    b"[2001:db8::1]",
)


class _TrackingSyncStream(httpx.SyncByteStream):
    def __init__(self) -> None:
        self.closed = False

    def __iter__(self) -> typing.Iterator[bytes]:
        yield b"x"  # pragma: no cover

    def close(self) -> None:
        self.closed = True


class _TrackingAsyncStream(httpx.AsyncByteStream):
    def __init__(self) -> None:
        self.closed = False

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        yield b"x"  # pragma: no cover

    async def aclose(self) -> None:
        self.closed = True


class _CapturingSyncPool:
    def __init__(self) -> None:
        self.requests: list[httpcore.Request] = []

    def handle_request(self, request: httpcore.Request) -> httpcore.Response:
        self.requests.append(request)
        return httpcore.Response(200, content=b"ok")

    def close(self) -> None:
        return None


class _CapturingAsyncPool:
    def __init__(self) -> None:
        self.requests: list[httpcore.Request] = []

    async def handle_async_request(
        self, request: httpcore.Request
    ) -> httpcore.Response:
        self.requests.append(request)
        return httpcore.Response(200, content=b"ok")

    async def aclose(self) -> None:
        return None


def _build_request(
    host_name: bytes,
    host_value: bytes,
    *,
    stream: httpx.SyncByteStream | httpx.AsyncByteStream | None = None,
) -> httpx.Request:
    req = httpx.Request("GET", "https://example.com/", stream=stream)
    req.headers = httpx.Headers([(host_name, host_value)], encoding="latin-1")
    return req


@pytest.mark.parametrize("host_name", [b"Host", b"host", b"HOST", b"hOsT"])
@pytest.mark.parametrize("host_value", _INVALID_HOST_VALUES)
def test_pr44f_validate_outbound_rejects_non_ascii_host_bytes(
    host_name: bytes, host_value: bytes
) -> None:
    with pytest.raises(httpx.LocalProtocolError, match="Invalid Host header value"):
        _validate_outbound_http_request("GET", b"/", [(host_name, host_value)])


@pytest.mark.parametrize("host_name", [b"Host", b"host", b"HOST"])
@pytest.mark.parametrize("host_value", _VALID_HOST_VALUES)
def test_pr44f_validate_outbound_accepts_valid_ascii_and_empty_host(
    host_name: bytes, host_value: bytes
) -> None:
    _validate_outbound_http_request("GET", b"/", [(host_name, host_value)])


def test_pr44f_sync_transport_rejects_non_ascii_host_and_allows_valid() -> None:
    transport = httpx.HTTPTransport(trust_env=False)
    pool = _CapturingSyncPool()
    transport._pool = typing.cast(httpcore.ConnectionPool, pool)
    try:
        for host_name in (b"Host", b"host", b"HOST"):
            for host_value in _INVALID_HOST_VALUES:
                stream = _TrackingSyncStream()
                req = _build_request(host_name, host_value, stream=stream)
                with pytest.raises(
                    httpx.LocalProtocolError, match="Invalid Host header value"
                ):
                    transport.handle_request(req)
                assert stream.closed is True
        assert pool.requests == []

        for host_value in _VALID_HOST_VALUES:
            req = _build_request(b"Host", host_value)
            resp = transport.handle_request(req)
            assert resp.status_code == 200
            resp.read()
        assert len(pool.requests) == len(_VALID_HOST_VALUES)
    finally:
        transport.close()


@pytest.mark.anyio
async def test_pr44f_async_transport_rejects_non_ascii_host_and_allows_valid() -> None:
    transport = httpx.AsyncHTTPTransport(trust_env=False)
    pool = _CapturingAsyncPool()
    transport._pool = typing.cast(httpcore.AsyncConnectionPool, pool)
    try:
        for host_name in (b"Host", b"host", b"HOST"):
            for host_value in _INVALID_HOST_VALUES:
                stream = _TrackingAsyncStream()
                req = _build_request(host_name, host_value, stream=stream)
                with pytest.raises(
                    httpx.LocalProtocolError, match="Invalid Host header value"
                ):
                    await transport.handle_async_request(req)
                assert stream.closed is True
        assert pool.requests == []

        for host_value in _VALID_HOST_VALUES:
            req = _build_request(b"Host", host_value)
            resp = await transport.handle_async_request(req)
            assert resp.status_code == 200
            await resp.aread()
        assert len(pool.requests) == len(_VALID_HOST_VALUES)
    finally:
        await transport.aclose()
