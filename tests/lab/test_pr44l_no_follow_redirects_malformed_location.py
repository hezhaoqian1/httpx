from __future__ import annotations

import typing

import pytest

import httpx


class _TrackedSyncResponseStream(httpx.SyncByteStream):
    def __init__(self, body: bytes) -> None:
        self._body = body
        self.closed = False

    def __iter__(self) -> typing.Iterator[bytes]:
        yield self._body

    def close(self) -> None:
        self.closed = True


class _TrackedAsyncResponseStream(httpx.AsyncByteStream):
    def __init__(self, body: bytes) -> None:
        self._body = body
        self.closed = False

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        yield self._body

    async def aclose(self) -> None:
        self.closed = True


class _TrackedSyncRequestStream(httpx.SyncByteStream):
    def __init__(self, body: bytes) -> None:
        self._body = body
        self.closed = False

    def __iter__(self) -> typing.Iterator[bytes]:
        yield self._body  # pragma: no cover

    def close(self) -> None:
        self.closed = True


class _TrackedAsyncRequestStream(httpx.AsyncByteStream):
    def __init__(self, body: bytes) -> None:
        self._body = body
        self.closed = False

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        yield self._body  # pragma: no cover

    async def aclose(self) -> None:
        self.closed = True


class _CustomSyncTransport(httpx.BaseTransport):
    def __init__(
        self, headers: list[tuple[str, str]], body: bytes = b"raw-302"
    ) -> None:
        self._headers = headers
        self._body = body
        self.last_response_stream: _TrackedSyncResponseStream | None = None

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        stream = _TrackedSyncResponseStream(self._body)
        self.last_response_stream = stream
        return httpx.Response(302, headers=self._headers, stream=stream)


class _CustomAsyncTransport(httpx.AsyncBaseTransport):
    def __init__(
        self, headers: list[tuple[str, str]], body: bytes = b"raw-302"
    ) -> None:
        self._headers = headers
        self._body = body
        self.last_response_stream: _TrackedAsyncResponseStream | None = None

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        stream = _TrackedAsyncResponseStream(self._body)
        self.last_response_stream = stream
        return httpx.Response(302, headers=self._headers, stream=stream)


_BAD_LOCATION_HEADERS: tuple[tuple[str, list[tuple[str, str]]], ...] = (
    ("malformed_ipv6", [("Location", "http://[bad")]),
    ("non_numeric_port", [("Location", "http://example.test:notaport/bad")]),
    ("conflicting_dup", [("Location", "/first"), ("Location", "/second")]),
)


@pytest.mark.parametrize(
    ("case_name", "bad_headers"),
    _BAD_LOCATION_HEADERS,
    ids=[name for name, _ in _BAD_LOCATION_HEADERS],
)
@pytest.mark.anyio
async def test_pr44l_follow_redirects_false_returns_raw_302_on_bad_location(
    case_name: str,
    bad_headers: list[tuple[str, str]],
) -> None:
    expected_locations = [v for _, v in bad_headers]

    # 1. Sync Client: follow_redirects=False returns raw 302 with next_request=None
    sync_transport = _CustomSyncTransport(bad_headers)
    with httpx.Client(
        transport=sync_transport, follow_redirects=False, trust_env=False
    ) as client:
        resp = client.get("https://example.test/start")
        assert resp.status_code == 302
        assert resp.next_request is None
        assert resp.content == b"raw-302"
        assert resp.headers.get_list("location") == expected_locations

        with client.stream("GET", "https://example.test/start") as sresp:
            assert sresp.status_code == 302
            assert sresp.next_request is None
            assert sresp.read() == b"raw-302"

    # 2. AsyncClient (asyncio & trio): exact 1:1 parity
    async_transport = _CustomAsyncTransport(bad_headers)
    async with httpx.AsyncClient(
        transport=async_transport, follow_redirects=False, trust_env=False
    ) as aclient:
        aresp = await aclient.get("https://example.test/start")
        assert aresp.status_code == 302
        assert aresp.next_request is None
        assert aresp.content == b"raw-302"
        assert aresp.headers.get_list("location") == expected_locations

        async with aclient.stream("GET", "https://example.test/start") as asresp:
            assert asresp.status_code == 302
            assert asresp.next_request is None
            assert await asresp.aread() == b"raw-302"


@pytest.mark.parametrize(
    ("case_name", "bad_headers"),
    _BAD_LOCATION_HEADERS,
    ids=[name for name, _ in _BAD_LOCATION_HEADERS],
)
@pytest.mark.anyio
async def test_pr44l_follow_redirects_true_still_raises_and_closes_streams(
    case_name: str,
    bad_headers: list[tuple[str, str]],
) -> None:
    # 1. Sync Client: follow_redirects=True raises RemoteProtocolError & closes streams
    sync_transport = _CustomSyncTransport(bad_headers)
    req_stream_sync = _TrackedSyncRequestStream(b"body")
    with httpx.Client(
        transport=sync_transport, follow_redirects=True, trust_env=False
    ) as client:
        with pytest.raises(httpx.RemoteProtocolError):
            client.send(
                httpx.Request(
                    "POST", "https://example.test/start", stream=req_stream_sync
                )
            )
    assert sync_transport.last_response_stream is not None
    assert sync_transport.last_response_stream.closed is True
    assert req_stream_sync.closed is True

    # 2. AsyncClient (asyncio & trio): exact 1:1 parity
    async_transport = _CustomAsyncTransport(bad_headers)
    req_stream_async = _TrackedAsyncRequestStream(b"body")
    async with httpx.AsyncClient(
        transport=async_transport, follow_redirects=True, trust_env=False
    ) as aclient:
        with pytest.raises(httpx.RemoteProtocolError):
            await aclient.send(
                httpx.Request(
                    "POST", "https://example.test/start", stream=req_stream_async
                )
            )
    assert async_transport.last_response_stream is not None
    assert async_transport.last_response_stream.closed is True
    assert req_stream_async.closed is True


@pytest.mark.anyio
async def test_pr44l_follow_redirects_false_still_populates_valid_next_request() -> (
    None
):
    valid_headers = [("Location", "/valid-next")]

    with httpx.Client(
        transport=_CustomSyncTransport(valid_headers),
        follow_redirects=False,
        trust_env=False,
    ) as client:
        resp = client.get("https://example.test/start")
    assert resp.status_code == 302
    assert resp.next_request is not None
    assert str(resp.next_request.url) == "https://example.test/valid-next"

    async with httpx.AsyncClient(
        transport=_CustomAsyncTransport(valid_headers),
        follow_redirects=False,
        trust_env=False,
    ) as aclient:
        aresp = await aclient.get("https://example.test/start")
    assert aresp.status_code == 302
    assert aresp.next_request is not None
    assert str(aresp.next_request.url) == "https://example.test/valid-next"
