from __future__ import annotations

import dataclasses
import gzip
import hashlib
import io
import re
import typing
import zlib
from urllib.request import parse_http_list

import brotli
import pytest
import zstandard

import httpx

# ---------------------------------------------------------------------------
# Stream lifecycle tracking & local dual-stack streaming transports
# ---------------------------------------------------------------------------


class StreamTracker:
    """Tracks stream creations and close/aclose invocations to prove zero leaks."""

    def __init__(self) -> None:
        self.created: int = 0
        self.closed: int = 0
        self.active_ids: set[int] = set()

    def register(self, stream_id: int) -> None:
        self.created += 1
        self.active_ids.add(stream_id)

    def mark_closed(self, stream_id: int) -> None:
        if stream_id in self.active_ids:
            self.active_ids.remove(stream_id)
            self.closed += 1

    @property
    def leaked(self) -> int:
        return len(self.active_ids)


class TrackedSyncStream(httpx.SyncByteStream):
    def __init__(
        self,
        chunks: list[bytes],
        tracker: StreamTracker,
        *,
        fail_after: int | None = None,
        fail_exc_factory: typing.Callable[[], Exception] | None = None,
    ) -> None:
        self._chunks = list(chunks)
        self._tracker = tracker
        self._fail_after = fail_after
        self._fail_exc_factory = fail_exc_factory
        self._tracker.register(id(self))

    def __iter__(self) -> typing.Iterator[bytes]:
        for idx, chunk in enumerate(self._chunks):
            if self._fail_after is not None and idx == self._fail_after:
                assert self._fail_exc_factory is not None
                raise self._fail_exc_factory()
            yield chunk

    def close(self) -> None:
        self._tracker.mark_closed(id(self))


class TrackedAsyncStream(httpx.AsyncByteStream):
    def __init__(
        self,
        chunks: list[bytes],
        tracker: StreamTracker,
        *,
        fail_after: int | None = None,
        fail_exc_factory: typing.Callable[[], Exception] | None = None,
    ) -> None:
        self._chunks = list(chunks)
        self._tracker = tracker
        self._fail_after = fail_after
        self._fail_exc_factory = fail_exc_factory
        self._tracker.register(id(self))

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        for idx, chunk in enumerate(self._chunks):
            if self._fail_after is not None and idx == self._fail_after:
                assert self._fail_exc_factory is not None
                raise self._fail_exc_factory()
            yield chunk

    async def aclose(self) -> None:
        self._tracker.mark_closed(id(self))


@dataclasses.dataclass(frozen=True)
class RecordedRequest:
    method: str
    url: str
    headers: list[tuple[str, str]]
    body: bytes


@dataclasses.dataclass(frozen=True)
class RouteResponse:
    status_code: int = 200
    headers: list[tuple[str, str]] = dataclasses.field(default_factory=list)
    chunks: list[bytes] = dataclasses.field(default_factory=list)
    fail_after: int | None = None
    fail_exc_factory: typing.Callable[[], Exception] | None = None


RouterFn = typing.Callable[[RecordedRequest, int], RouteResponse]


def _normalize_headers(
    headers: httpx.Headers,
    *,
    header_normalizer: typing.Callable[[str, str], str] | None = None,
) -> list[tuple[str, str]]:
    items: list[tuple[str, str]] = []
    for k, v in headers.multi_items():
        key = k.lower()
        val = header_normalizer(key, v) if header_normalizer is not None else v
        items.append((key, val))
    return items


def _snapshot_cookies(cookies: httpx.Cookies) -> list[tuple[str, str, str, str]]:
    return sorted(
        (cookie.domain, cookie.path, cookie.name, cookie.value or "")
        for cookie in cookies.jar
    )


class RecordingSyncTransport(httpx.BaseTransport):
    """Streaming sync transport consuming request.stream directly without buffering."""

    def __init__(
        self,
        router: RouterFn,
        tracker: StreamTracker,
        *,
        header_normalizer: typing.Callable[[str, str], str] | None = None,
    ) -> None:
        self._router = router
        self._tracker = tracker
        self._header_normalizer = header_normalizer
        self.recorded: list[RecordedRequest] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        assert isinstance(request.stream, httpx.SyncByteStream)
        body = b"".join(chunk for chunk in request.stream)
        raw_rec = RecordedRequest(
            method=request.method,
            url=str(request.url),
            headers=_normalize_headers(request.headers),
            body=body,
        )
        stored_rec = RecordedRequest(
            method=request.method,
            url=str(request.url),
            headers=_normalize_headers(
                request.headers, header_normalizer=self._header_normalizer
            ),
            body=body,
        )
        call_index = len(self.recorded)
        self.recorded.append(stored_rec)
        spec = self._router(raw_rec, call_index)
        stream = TrackedSyncStream(
            spec.chunks,
            self._tracker,
            fail_after=spec.fail_after,
            fail_exc_factory=spec.fail_exc_factory,
        )
        return httpx.Response(
            status_code=spec.status_code,
            headers=spec.headers,
            stream=stream,
        )


class RecordingAsyncTransport(httpx.AsyncBaseTransport):
    """Streaming async transport consuming request.stream directly."""

    def __init__(
        self,
        router: RouterFn,
        tracker: StreamTracker,
        *,
        header_normalizer: typing.Callable[[str, str], str] | None = None,
    ) -> None:
        self._router = router
        self._tracker = tracker
        self._header_normalizer = header_normalizer
        self.recorded: list[RecordedRequest] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        assert isinstance(request.stream, httpx.AsyncByteStream)
        parts: list[bytes] = []
        async for chunk in request.stream:
            parts.append(chunk)
        body = b"".join(parts)
        raw_rec = RecordedRequest(
            method=request.method,
            url=str(request.url),
            headers=_normalize_headers(request.headers),
            body=body,
        )
        stored_rec = RecordedRequest(
            method=request.method,
            url=str(request.url),
            headers=_normalize_headers(
                request.headers, header_normalizer=self._header_normalizer
            ),
            body=body,
        )
        call_index = len(self.recorded)
        self.recorded.append(stored_rec)
        spec = self._router(raw_rec, call_index)
        stream = TrackedAsyncStream(
            spec.chunks,
            self._tracker,
            fail_after=spec.fail_after,
            fail_exc_factory=spec.fail_exc_factory,
        )
        return httpx.Response(
            status_code=spec.status_code,
            headers=spec.headers,
            stream=stream,
        )


@dataclasses.dataclass(frozen=True)
class ParitySnapshot:
    ok: bool
    status_code: int | None
    final_url: str | None
    history: list[tuple[int, str, str]]
    headers: list[tuple[str, str]]
    content: bytes | None
    text: str | None
    iter_bytes: dict[int | None, list[bytes]]
    iter_raw: dict[int | None, list[bytes]]
    iter_text: dict[int | None, list[str]]
    iter_lines: list[str] | None
    response_cookies: list[tuple[str, str, str, str]]
    client_cookies: list[tuple[str, str, str, str]]
    num_bytes_downloaded: int | None
    next_request: tuple[str, str, list[tuple[str, str]]] | None
    exc_type: type[BaseException] | None
    exc_request: tuple[str, str] | None
    streams_created: int
    streams_closed: int
    leaked_streams: int
    recorded_requests: list[RecordedRequest]
    hook_events: list[str]


def _extract_exc_request(exc: BaseException) -> tuple[str, str] | None:
    if isinstance(exc, httpx.HTTPError):
        return (exc.request.method, str(exc.request.url))
    return None


def _extract_next_request(
    response: httpx.Response,
) -> tuple[str, str, list[tuple[str, str]]] | None:
    if response.next_request is None:
        return None
    nr = response.next_request
    return (nr.method, str(nr.url), _normalize_headers(nr.headers))


def _assert_parity(sync_snap: ParitySnapshot, async_snap: ParitySnapshot) -> None:
    assert sync_snap.leaked_streams == 0, (
        f"Sync leaked {sync_snap.leaked_streams} streams"
    )
    assert async_snap.leaked_streams == 0, (
        f"Async leaked {async_snap.leaked_streams} streams"
    )
    assert sync_snap.streams_created == sync_snap.streams_closed
    assert async_snap.streams_created == async_snap.streams_closed
    assert sync_snap == async_snap


def _run_sync_buffered(
    *,
    router: RouterFn,
    method: str,
    url: str,
    client_kwargs: dict[str, typing.Any] | None = None,
    request_kwargs: dict[str, typing.Any] | None = None,
    header_normalizer: typing.Callable[[str, str], str] | None = None,
    hook_events: list[str] | None = None,
    post_read_chunk_sizes: tuple[int | None, ...] = (None, 13, 64),
) -> ParitySnapshot:
    tracker = StreamTracker()
    transport = RecordingSyncTransport(
        router, tracker, header_normalizer=header_normalizer
    )
    ck = dict(client_kwargs or {})
    rk = dict(request_kwargs or {})
    events = hook_events if hook_events is not None else []
    try:
        with httpx.Client(transport=transport, **ck) as client:
            response = client.request(method, url, **rk)
            client_cookies = _snapshot_cookies(client.cookies)
            iter_bytes_map = {
                cs: list(response.iter_bytes(chunk_size=cs))
                for cs in post_read_chunk_sizes
            }
            iter_text_map = {
                cs: list(response.iter_text(chunk_size=cs))
                for cs in post_read_chunk_sizes
            }
            return ParitySnapshot(
                ok=True,
                status_code=response.status_code,
                final_url=str(response.url),
                history=[
                    (h.status_code, str(h.url), h.request.method)
                    for h in response.history
                ],
                headers=_normalize_headers(response.headers),
                content=response.content,
                text=response.text,
                iter_bytes=iter_bytes_map,
                iter_raw={},
                iter_text=iter_text_map,
                iter_lines=list(response.iter_lines()),
                response_cookies=_snapshot_cookies(response.cookies),
                client_cookies=client_cookies,
                num_bytes_downloaded=response.num_bytes_downloaded,
                next_request=_extract_next_request(response),
                exc_type=None,
                exc_request=None,
                streams_created=tracker.created,
                streams_closed=tracker.closed,
                leaked_streams=tracker.leaked,
                recorded_requests=list(transport.recorded),
                hook_events=list(events),
            )
    except Exception as exc:
        return ParitySnapshot(
            ok=False,
            status_code=None,
            final_url=None,
            history=[],
            headers=[],
            content=None,
            text=None,
            iter_bytes={},
            iter_raw={},
            iter_text={},
            iter_lines=None,
            response_cookies=[],
            client_cookies=[],
            num_bytes_downloaded=None,
            next_request=None,
            exc_type=type(exc),
            exc_request=_extract_exc_request(exc),
            streams_created=tracker.created,
            streams_closed=tracker.closed,
            leaked_streams=tracker.leaked,
            recorded_requests=list(transport.recorded),
            hook_events=list(events),
        )


async def _run_async_buffered(
    *,
    router: RouterFn,
    method: str,
    url: str,
    client_kwargs: dict[str, typing.Any] | None = None,
    request_kwargs: dict[str, typing.Any] | None = None,
    header_normalizer: typing.Callable[[str, str], str] | None = None,
    hook_events: list[str] | None = None,
    post_read_chunk_sizes: tuple[int | None, ...] = (None, 13, 64),
) -> ParitySnapshot:
    tracker = StreamTracker()
    transport = RecordingAsyncTransport(
        router, tracker, header_normalizer=header_normalizer
    )
    ck = dict(client_kwargs or {})
    rk = dict(request_kwargs or {})
    events = hook_events if hook_events is not None else []
    try:
        async with httpx.AsyncClient(transport=transport, **ck) as client:
            response = await client.request(method, url, **rk)
            client_cookies = _snapshot_cookies(client.cookies)
            iter_bytes_map: dict[int | None, list[bytes]] = {}
            for cs in post_read_chunk_sizes:
                iter_bytes_map[cs] = [
                    chunk async for chunk in response.aiter_bytes(chunk_size=cs)
                ]
            iter_text_map: dict[int | None, list[str]] = {}
            for cs in post_read_chunk_sizes:
                iter_text_map[cs] = [
                    chunk async for chunk in response.aiter_text(chunk_size=cs)
                ]
            lines = [line async for line in response.aiter_lines()]
            return ParitySnapshot(
                ok=True,
                status_code=response.status_code,
                final_url=str(response.url),
                history=[
                    (h.status_code, str(h.url), h.request.method)
                    for h in response.history
                ],
                headers=_normalize_headers(response.headers),
                content=response.content,
                text=response.text,
                iter_bytes=iter_bytes_map,
                iter_raw={},
                iter_text=iter_text_map,
                iter_lines=lines,
                response_cookies=_snapshot_cookies(response.cookies),
                client_cookies=client_cookies,
                num_bytes_downloaded=response.num_bytes_downloaded,
                next_request=_extract_next_request(response),
                exc_type=None,
                exc_request=None,
                streams_created=tracker.created,
                streams_closed=tracker.closed,
                leaked_streams=tracker.leaked,
                recorded_requests=list(transport.recorded),
                hook_events=list(events),
            )
    except Exception as exc:
        return ParitySnapshot(
            ok=False,
            status_code=None,
            final_url=None,
            history=[],
            headers=[],
            content=None,
            text=None,
            iter_bytes={},
            iter_raw={},
            iter_text={},
            iter_lines=None,
            response_cookies=[],
            client_cookies=[],
            num_bytes_downloaded=None,
            next_request=None,
            exc_type=type(exc),
            exc_request=_extract_exc_request(exc),
            streams_created=tracker.created,
            streams_closed=tracker.closed,
            leaked_streams=tracker.leaked,
            recorded_requests=list(transport.recorded),
            hook_events=list(events),
        )


def _split_irregular(data: bytes, sizes: tuple[int, ...]) -> list[bytes]:
    chunks: list[bytes] = []
    pos = 0
    idx = 0
    while pos < len(data):
        step = sizes[idx % len(sizes)]
        chunks.append(data[pos : pos + step])
        pos += step
        idx += 1
    return chunks


# ---------------------------------------------------------------------------
# Scenario (a): Streaming large responses, compression, early close, mid-stream error
# ---------------------------------------------------------------------------


def _compress_payload(raw: bytes, encoding: str) -> bytes:
    if encoding == "identity":
        return raw
    if encoding == "gzip":
        return gzip.compress(raw, compresslevel=6)
    if encoding == "deflate":
        return zlib.compress(raw, level=6)
    if encoding == "deflate-raw":
        comp = zlib.compressobj(level=6, wbits=-zlib.MAX_WBITS)
        return comp.compress(raw) + comp.flush()
    if encoding == "br":
        return bytes(brotli.compress(raw, quality=4))
    if encoding == "zstd":
        return zstandard.ZstdCompressor(level=3).compress(raw)
    assert encoding == "gzip, br"
    return bytes(brotli.compress(gzip.compress(raw, compresslevel=5), quality=3))


@pytest.mark.anyio
@pytest.mark.parametrize(
    "encoding,header_encoding",
    [
        ("identity", "identity"),
        ("gzip", "gzip"),
        ("deflate", "deflate"),
        ("deflate-raw", "deflate"),
        ("br", "br"),
        ("zstd", "zstd"),
        ("gzip, br", "gzip, br"),
    ],
)
async def test_parity_streaming_large_and_compressed_responses(
    encoding: str,
    header_encoding: str,
) -> None:
    """Exact sync vs async symmetry across live raw/bytes/text/lines iterators."""
    # ~40KB mixed ASCII + multi-byte UTF-8 + mixed CRLF/LF/CR line endings
    line_block = (
        "line-alpha-café-日本語-🚀\r\n"
        "line-beta-naïve-über-✓\n"
        "line-gamma-trailing-cr\r"
        "line-delta-0123456789abcdef\r\n"
    )
    plain_text = line_block * 350
    plain_bytes = plain_text.encode("utf-8")
    wire_bytes = _compress_payload(plain_bytes, encoding)
    # Start with 7 bytes (> 2-byte zlib header) while still exercising 1-byte and 3-byte
    # splits across UTF-8 code points and compression blocks.
    wire_chunks = _split_irregular(wire_bytes, (7, 1, 3, 19, 127, 1021, 4093))

    def router(_req: RecordedRequest, _idx: int) -> RouteResponse:
        headers = [("Content-Type", "text/plain; charset=utf-8")]
        if header_encoding != "identity":
            headers.append(("Content-Encoding", header_encoding))
        return RouteResponse(status_code=200, headers=headers, chunks=wire_chunks)

    chunk_sizes: tuple[int | None, ...] = (None, 17, 257, 4096)

    # 1. Buffered mode + post-read iterators
    sync_buf = _run_sync_buffered(
        router=router,
        method="GET",
        url="https://stream.example.test/data",
        post_read_chunk_sizes=chunk_sizes,
    )
    async_buf = await _run_async_buffered(
        router=router,
        method="GET",
        url="https://stream.example.test/data",
        post_read_chunk_sizes=chunk_sizes,
    )
    _assert_parity(sync_buf, async_buf)
    assert sync_buf.content == plain_bytes
    assert sync_buf.text == plain_text
    assert sync_buf.num_bytes_downloaded == len(wire_bytes)

    # 2. Live streaming mode for iter_raw, iter_bytes, iter_text, iter_lines
    def run_sync_stream_suite() -> tuple[
        dict[int | None, list[bytes]],
        dict[int | None, list[bytes]],
        dict[int | None, list[str]],
        list[str],
        list[int],
        int,
        int,
    ]:
        tracker = StreamTracker()
        transport = RecordingSyncTransport(router, tracker)
        raw_map: dict[int | None, list[bytes]] = {}
        bytes_map: dict[int | None, list[bytes]] = {}
        text_map: dict[int | None, list[str]] = {}
        downloaded: list[int] = []
        with httpx.Client(transport=transport) as client:
            for cs in chunk_sizes:
                with client.stream("GET", "https://stream.example.test/raw") as r:
                    raw_map[cs] = list(r.iter_raw(chunk_size=cs))
                    downloaded.append(r.num_bytes_downloaded)
            for cs in chunk_sizes:
                with client.stream("GET", "https://stream.example.test/bytes") as r:
                    bytes_map[cs] = list(r.iter_bytes(chunk_size=cs))
                    downloaded.append(r.num_bytes_downloaded)
            for cs in chunk_sizes:
                with client.stream("GET", "https://stream.example.test/text") as r:
                    text_map[cs] = list(r.iter_text(chunk_size=cs))
                    downloaded.append(r.num_bytes_downloaded)
            with client.stream("GET", "https://stream.example.test/lines") as r:
                lines = list(r.iter_lines())
                downloaded.append(r.num_bytes_downloaded)
        assert tracker.leaked == 0
        return (
            raw_map,
            bytes_map,
            text_map,
            lines,
            downloaded,
            tracker.created,
            tracker.closed,
        )

    async def run_async_stream_suite() -> tuple[
        dict[int | None, list[bytes]],
        dict[int | None, list[bytes]],
        dict[int | None, list[str]],
        list[str],
        list[int],
        int,
        int,
    ]:
        tracker = StreamTracker()
        transport = RecordingAsyncTransport(router, tracker)
        raw_map: dict[int | None, list[bytes]] = {}
        bytes_map: dict[int | None, list[bytes]] = {}
        text_map: dict[int | None, list[str]] = {}
        downloaded: list[int] = []
        async with httpx.AsyncClient(transport=transport) as client:
            for cs in chunk_sizes:
                async with client.stream("GET", "https://stream.example.test/raw") as r:
                    raw_map[cs] = [c async for c in r.aiter_raw(chunk_size=cs)]
                    downloaded.append(r.num_bytes_downloaded)
            for cs in chunk_sizes:
                async with client.stream(
                    "GET", "https://stream.example.test/bytes"
                ) as r:
                    bytes_map[cs] = [c async for c in r.aiter_bytes(chunk_size=cs)]
                    downloaded.append(r.num_bytes_downloaded)
            for cs in chunk_sizes:
                async with client.stream(
                    "GET", "https://stream.example.test/text"
                ) as r:
                    text_map[cs] = [c async for c in r.aiter_text(chunk_size=cs)]
                    downloaded.append(r.num_bytes_downloaded)
            async with client.stream("GET", "https://stream.example.test/lines") as r:
                lines = [line async for line in r.aiter_lines()]
                downloaded.append(r.num_bytes_downloaded)
        assert tracker.leaked == 0
        return (
            raw_map,
            bytes_map,
            text_map,
            lines,
            downloaded,
            tracker.created,
            tracker.closed,
        )

    sync_res = run_sync_stream_suite()
    async_res = await run_async_stream_suite()
    assert sync_res == async_res
    assert b"".join(sync_res[0][None]) == wire_bytes
    assert b"".join(sync_res[1][257]) == plain_bytes
    assert "".join(sync_res[2][17]) == plain_text
    assert sync_res[3] == plain_text.splitlines()


@pytest.mark.anyio
async def test_parity_streaming_early_break_and_close() -> None:
    chunks = [f"chunk-{i:03d}-".encode("ascii") * 64 for i in range(20)]

    def router(_req: RecordedRequest, _idx: int) -> RouteResponse:
        return RouteResponse(status_code=200, chunks=chunks)

    sync_tracker = StreamTracker()
    sync_seen: list[bytes] = []
    with httpx.Client(
        transport=RecordingSyncTransport(router, sync_tracker)
    ) as sync_client:
        with sync_client.stream("GET", "https://stream.example.test/early") as resp:
            for chunk in resp.iter_bytes():
                sync_seen.append(chunk)
                if len(sync_seen) == 3:
                    break
            sync_downloaded = resp.num_bytes_downloaded
        assert resp.is_closed

    async_tracker = StreamTracker()
    async_seen: list[bytes] = []
    async with httpx.AsyncClient(
        transport=RecordingAsyncTransport(router, async_tracker)
    ) as async_client:
        async with async_client.stream(
            "GET", "https://stream.example.test/early"
        ) as resp:
            async for chunk in resp.aiter_bytes():
                async_seen.append(chunk)
                if len(async_seen) == 3:
                    break
            async_downloaded = resp.num_bytes_downloaded
        assert resp.is_closed

    assert sync_seen == async_seen == chunks[:3]
    assert sync_downloaded == async_downloaded == sum(len(c) for c in chunks[:3])
    assert sync_tracker.created == sync_tracker.closed == 1
    assert async_tracker.created == async_tracker.closed == 1
    assert sync_tracker.leaked == async_tracker.leaked == 0


@pytest.mark.anyio
async def test_parity_streaming_mid_stream_exception() -> None:
    chunks = [b"part-1-", b"part-2-", b"part-3-", b"part-4-"]

    def router(_req: RecordedRequest, _idx: int) -> RouteResponse:
        return RouteResponse(
            status_code=200,
            chunks=chunks,
            fail_after=2,
            fail_exc_factory=lambda: httpx.ReadError("simulated mid-stream reset"),
        )

    # 1. Buffered send() catches ReadError, closes stream, attaches .request
    sync_buf = _run_sync_buffered(
        router=router, method="GET", url="https://stream.example.test/fail"
    )
    async_buf = await _run_async_buffered(
        router=router, method="GET", url="https://stream.example.test/fail"
    )
    _assert_parity(sync_buf, async_buf)
    assert not sync_buf.ok
    assert sync_buf.exc_type is httpx.ReadError
    assert sync_buf.exc_request == ("GET", "https://stream.example.test/fail")
    assert sync_buf.streams_created == sync_buf.streams_closed == 1

    # 2. Streaming context manager closes stream & attaches .request on error
    sync_tracker = StreamTracker()
    sync_partial: list[bytes] = []
    sync_exc_info: tuple[type[BaseException], tuple[str, str] | None] | None = None
    with httpx.Client(
        transport=RecordingSyncTransport(router, sync_tracker)
    ) as sync_client:
        try:
            with sync_client.stream("GET", "https://stream.example.test/fail") as resp:
                for chunk in resp.iter_bytes():
                    sync_partial.append(chunk)
        except httpx.ReadError as exc:
            sync_exc_info = (type(exc), _extract_exc_request(exc))

    async_tracker = StreamTracker()
    async_partial: list[bytes] = []
    async_exc_info: tuple[type[BaseException], tuple[str, str] | None] | None = None
    async with httpx.AsyncClient(
        transport=RecordingAsyncTransport(router, async_tracker)
    ) as async_client:
        try:
            async with async_client.stream(
                "GET", "https://stream.example.test/fail"
            ) as resp:
                async for chunk in resp.aiter_bytes():
                    async_partial.append(chunk)
        except httpx.ReadError as exc:
            async_exc_info = (type(exc), _extract_exc_request(exc))

    assert sync_partial == async_partial == [b"part-1-", b"part-2-"]
    assert (
        sync_exc_info
        == async_exc_info
        == (
            httpx.ReadError,
            ("GET", "https://stream.example.test/fail"),
        )
    )
    assert sync_tracker.leaked == async_tracker.leaked == 0
    assert sync_tracker.created == sync_tracker.closed == 1
    assert async_tracker.created == async_tracker.closed == 1


@pytest.mark.anyio
async def test_parity_corrupt_gzip_raises_decoding_error_and_closes_stream() -> None:
    def router(_req: RecordedRequest, _idx: int) -> RouteResponse:
        return RouteResponse(
            status_code=200,
            headers=[("Content-Encoding", "gzip")],
            chunks=[b"\x1f\x8b\x08\x00not-valid-gzip-payload"],
        )

    sync_snap = _run_sync_buffered(
        router=router, method="GET", url="https://stream.example.test/corrupt"
    )
    async_snap = await _run_async_buffered(
        router=router, method="GET", url="https://stream.example.test/corrupt"
    )
    _assert_parity(sync_snap, async_snap)
    assert sync_snap.exc_type is httpx.DecodingError
    assert sync_snap.exc_request == ("GET", "https://stream.example.test/corrupt")


# ---------------------------------------------------------------------------
# Scenario (b): Chunked request bodies & replayable vs non-replayable redirects
# ---------------------------------------------------------------------------


class ReplayableSyncBody:
    def __init__(self, parts: list[bytes]) -> None:
        self._parts = parts

    def __iter__(self) -> typing.Iterator[bytes]:
        yield from self._parts


class ReplayableAsyncBody:
    def __init__(self, parts: list[bytes]) -> None:
        self._parts = parts

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        for part in self._parts:
            yield part


def _sync_gen(parts: list[bytes]) -> typing.Iterator[bytes]:
    yield from parts


async def _async_gen(parts: list[bytes]) -> typing.AsyncIterator[bytes]:
    for part in parts:
        yield part


@pytest.mark.anyio
async def test_parity_chunked_request_body_basic() -> None:
    parts = [b"alpha-", b"beta-", b"gamma-" * 100]

    def router(req: RecordedRequest, _idx: int) -> RouteResponse:
        return RouteResponse(
            status_code=200,
            headers=[("X-Received-Len", str(len(req.body)))],
            chunks=[req.body],
        )

    sync_snap = _run_sync_buffered(
        router=router,
        method="POST",
        url="https://upload.example.test/chunked",
        request_kwargs={"content": _sync_gen(parts)},
    )
    async_snap = await _run_async_buffered(
        router=router,
        method="POST",
        url="https://upload.example.test/chunked",
        request_kwargs={"content": _async_gen(parts)},
    )
    _assert_parity(sync_snap, async_snap)
    assert sync_snap.content == b"".join(parts)
    assert ("transfer-encoding", "chunked") in sync_snap.recorded_requests[0].headers


@pytest.mark.anyio
@pytest.mark.parametrize("redirect_status", [307, 308])
async def test_parity_chunked_replayable_body_on_307_308(
    redirect_status: int,
) -> None:
    parts = [b"chunk-one-", b"chunk-two-", b"chunk-three"]

    def router(req: RecordedRequest, _idx: int) -> RouteResponse:
        if req.url.endswith("/step1"):
            return RouteResponse(
                status_code=redirect_status,
                headers=[("Location", "/step2")],
                chunks=[b"redirecting"],
            )
        return RouteResponse(status_code=200, chunks=[b"echo:", req.body])

    sync_snap = _run_sync_buffered(
        router=router,
        method="POST",
        url="https://upload.example.test/step1",
        client_kwargs={"follow_redirects": True},
        request_kwargs={"content": ReplayableSyncBody(parts)},
    )
    async_snap = await _run_async_buffered(
        router=router,
        method="POST",
        url="https://upload.example.test/step1",
        client_kwargs={"follow_redirects": True},
        request_kwargs={"content": ReplayableAsyncBody(parts)},
    )
    _assert_parity(sync_snap, async_snap)
    assert sync_snap.ok
    assert sync_snap.content == b"echo:" + b"".join(parts)
    assert sync_snap.history == [
        (redirect_status, "https://upload.example.test/step1", "POST")
    ]
    assert len(sync_snap.recorded_requests) == 2
    assert sync_snap.recorded_requests[0].body == b"".join(parts)
    assert sync_snap.recorded_requests[1].body == b"".join(parts)


@pytest.mark.anyio
@pytest.mark.parametrize("redirect_status", [307, 308])
async def test_parity_non_replayable_generator_raises_stream_consumed(
    redirect_status: int,
) -> None:
    parts = [b"one-shot-", b"payload"]

    def router(req: RecordedRequest, _idx: int) -> RouteResponse:
        assert req.url.endswith("/step1")
        return RouteResponse(
            status_code=redirect_status,
            headers=[("Location", "/step2")],
            chunks=[b"redirecting"],
        )

    sync_snap = _run_sync_buffered(
        router=router,
        method="POST",
        url="https://upload.example.test/step1",
        client_kwargs={"follow_redirects": True},
        request_kwargs={"content": _sync_gen(parts)},
    )
    async_snap = await _run_async_buffered(
        router=router,
        method="POST",
        url="https://upload.example.test/step1",
        client_kwargs={"follow_redirects": True},
        request_kwargs={"content": _async_gen(parts)},
    )
    _assert_parity(sync_snap, async_snap)
    assert not sync_snap.ok
    assert sync_snap.exc_type is httpx.StreamConsumed
    assert sync_snap.streams_created == sync_snap.streams_closed == 1


@pytest.mark.anyio
async def test_parity_non_replayable_generator_succeeds_on_303_to_get() -> None:
    parts = [b"one-shot-", b"dropped-on-303"]

    def router(req: RecordedRequest, _idx: int) -> RouteResponse:
        if req.url.endswith("/submit"):
            return RouteResponse(
                status_code=303,
                headers=[("Location", "/result")],
                chunks=[b"see other"],
            )
        return RouteResponse(
            status_code=200, chunks=[f"{req.method}:{len(req.body)}".encode("ascii")]
        )

    sync_snap = _run_sync_buffered(
        router=router,
        method="POST",
        url="https://upload.example.test/submit",
        client_kwargs={"follow_redirects": True},
        request_kwargs={"content": _sync_gen(parts)},
    )
    async_snap = await _run_async_buffered(
        router=router,
        method="POST",
        url="https://upload.example.test/submit",
        client_kwargs={"follow_redirects": True},
        request_kwargs={"content": _async_gen(parts)},
    )
    _assert_parity(sync_snap, async_snap)
    assert sync_snap.ok
    assert sync_snap.text == "GET:0"
    assert sync_snap.history == [(303, "https://upload.example.test/submit", "POST")]


# ---------------------------------------------------------------------------
# Scenario (c): Multipart uploads (data, seekable, non-seekable, unicode, boundary)
# ---------------------------------------------------------------------------


class NonSeekableBinaryReader:
    """Minimal read-only binary stream with no seek() or fileno()."""

    def __init__(self, payload: bytes, step: int = 19) -> None:
        self._payload = payload
        self._step = step
        self._pos = 0

    def read(self, size: int = -1) -> bytes:
        if self._pos >= len(self._payload):
            return b""
        take = self._step if size < 0 else min(size, self._step)
        out = self._payload[self._pos : self._pos + take]
        self._pos += len(out)
        return out


@pytest.mark.anyio
async def test_parity_multipart_seekable_custom_boundary_and_unicode() -> None:
    def make_request_kwargs() -> dict[str, typing.Any]:
        seeked_bio = io.BytesIO(b"prefix-seekable-binary-content-\x00\xff\xfe")
        seeked_bio.seek(7)
        second_bio = io.BytesIO("héllo 世界 🌍".encode("utf-8"))
        return {
            "headers": {
                "Content-Type": "multipart/form-data; boundary=lab-fixed-boundary-001"
            },
            "data": {
                "title": "résumé",
                "tags": ["alpha", "beta"],
                "count": 42,
                "active": True,
                "empty": None,
            },
            "files": [
                (
                    "doc",
                    (
                        "résumé-日本語-🧪.bin",
                        seeked_bio,
                        "application/octet-stream",
                        {"X-Part-Meta": "part-1"},
                    ),
                ),
                ("note", ("notes-über.txt", second_bio, "text/plain; charset=utf-8")),
            ],
        }

    def router(req: RecordedRequest, _idx: int) -> RouteResponse:
        return RouteResponse(
            status_code=200,
            headers=[("Content-Type", "application/octet-stream")],
            chunks=[req.body],
        )

    sync_snap = _run_sync_buffered(
        router=router,
        method="POST",
        url="https://files.example.test/upload",
        request_kwargs=make_request_kwargs(),
    )
    async_snap = await _run_async_buffered(
        router=router,
        method="POST",
        url="https://files.example.test/upload",
        request_kwargs=make_request_kwargs(),
    )
    _assert_parity(sync_snap, async_snap)
    assert sync_snap.ok
    assert sync_snap.content is not None
    assert b"--lab-fixed-boundary-001\r\n" in sync_snap.content
    assert 'filename="résumé-日本語-🧪.bin"'.encode("utf-8") in sync_snap.content
    assert b"X-Part-Meta: part-1\r\n" in sync_snap.content
    assert b"prefix-seekable-binary-content-\x00\xff\xfe" in sync_snap.content
    assert (
        "content-length",
        str(len(sync_snap.content)),
    ) in sync_snap.recorded_requests[0].headers


@pytest.mark.anyio
async def test_parity_multipart_with_non_seekable_stream_uses_chunked() -> None:
    def make_request_kwargs() -> dict[str, typing.Any]:
        return {
            "headers": {
                "Content-Type": "multipart/form-data; boundary=lab-chunked-boundary-002"
            },
            "data": {"mode": "streamed"},
            "files": {
                "seekable": (
                    "first.bin",
                    io.BytesIO(b"AAAABBBB"),
                    "application/octet-stream",
                ),
                "live": (
                    "nonseek-日本語.dat",
                    NonSeekableBinaryReader(b"0123456789" * 25),
                    "application/octet-stream",
                ),
            },
        }

    def router(req: RecordedRequest, _idx: int) -> RouteResponse:
        return RouteResponse(status_code=200, chunks=[req.body])

    sync_snap = _run_sync_buffered(
        router=router,
        method="POST",
        url="https://files.example.test/upload-live",
        request_kwargs=make_request_kwargs(),
    )
    async_snap = await _run_async_buffered(
        router=router,
        method="POST",
        url="https://files.example.test/upload-live",
        request_kwargs=make_request_kwargs(),
    )
    _assert_parity(sync_snap, async_snap)
    assert sync_snap.ok
    assert ("transfer-encoding", "chunked") in sync_snap.recorded_requests[0].headers
    assert sync_snap.content is not None
    assert b"0123456789" * 25 in sync_snap.content


# ---------------------------------------------------------------------------
# Scenario (d): Auth flows (BasicAuth, DigestAuth, multi-challenge custom Auth,
#               auth + redirects, auth raising mid-flow)
# ---------------------------------------------------------------------------


def _verify_digest_auth(
    auth_header: str,
    *,
    method: str,
    uri: str,
    username: str,
    password: str,
    realm: str,
    nonce: str,
    algorithm: str = "SHA-256",
) -> bool:
    if not auth_header.startswith("Digest "):
        return False
    params: dict[str, str] = {}
    for item in parse_http_list(auth_header[len("Digest ") :]):
        k, _, v = item.strip().partition("=")
        params[k.strip()] = v.strip().strip('"')

    hash_fn = hashlib.sha256 if algorithm.upper() == "SHA-256" else hashlib.md5

    def h(data: str) -> str:
        return hash_fn(data.encode("utf-8")).hexdigest()

    ha1 = h(f"{username}:{realm}:{password}")
    ha2 = h(f"{method}:{uri}")
    expected = h(
        f"{ha1}:{nonce}:{params['nc']}:{params['cnonce']}:{params['qop']}:{ha2}"
    )
    return (
        params.get("username") == username
        and params.get("realm") == realm
        and params.get("nonce") == nonce
        and params.get("uri") == uri
        and params.get("response") == expected
    )


def _normalize_digest_header(key: str, val: str) -> str:
    if key != "authorization" or not val.startswith("Digest "):
        return val
    val = re.sub(r'cnonce="[^"]+"', 'cnonce="<cnonce>"', val)
    val = re.sub(r'response="[0-9a-f]+"', 'response="<digest>"', val)
    return val


@pytest.mark.anyio
async def test_parity_basic_auth_and_url_userinfo() -> None:
    def router(req: RecordedRequest, _idx: int) -> RouteResponse:
        auth_val = dict(req.headers).get("authorization", "")
        if auth_val == "Basic YWxpY2U6c2VjcmV0":
            return RouteResponse(status_code=200, chunks=[b"welcome-alice"])
        return RouteResponse(status_code=401, chunks=[b"denied"])

    # Explicit BasicAuth
    sync_snap = _run_sync_buffered(
        router=router,
        method="GET",
        url="https://auth.example.test/private",
        client_kwargs={"auth": httpx.BasicAuth("alice", "secret")},
    )
    async_snap = await _run_async_buffered(
        router=router,
        method="GET",
        url="https://auth.example.test/private",
        client_kwargs={"auth": httpx.BasicAuth("alice", "secret")},
    )
    _assert_parity(sync_snap, async_snap)
    assert sync_snap.status_code == 200
    assert sync_snap.text == "welcome-alice"

    # URL userinfo fallback
    sync_ui = _run_sync_buffered(
        router=router,
        method="GET",
        url="https://alice:secret@auth.example.test/private",
    )
    async_ui = await _run_async_buffered(
        router=router,
        method="GET",
        url="https://alice:secret@auth.example.test/private",
    )
    _assert_parity(sync_ui, async_ui)
    assert sync_ui.status_code == 200

    # Unauthenticated request returns 401 identically across sync & async
    sync_unauth = _run_sync_buffered(
        router=router,
        method="GET",
        url="https://auth.example.test/private",
    )
    async_unauth = await _run_async_buffered(
        router=router,
        method="GET",
        url="https://auth.example.test/private",
    )
    _assert_parity(sync_unauth, async_unauth)
    assert sync_unauth.status_code == 401
    assert sync_unauth.text == "denied"


@pytest.mark.anyio
@pytest.mark.parametrize("algorithm", ["MD5", "SHA-256"])
async def test_parity_digest_auth_with_cookie_and_redirect(algorithm: str) -> None:
    realm = "lab-realm"
    nonce = "fixed-server-nonce-42"

    def router(req: RecordedRequest, _idx: int) -> RouteResponse:
        headers_dict = dict(req.headers)
        if req.url.endswith("/secret"):
            auth_val = headers_dict.get("authorization", "")
            if _verify_digest_auth(
                auth_val,
                method=req.method,
                uri="/secret",
                username="mufasa",
                password="circle-of-life",
                realm=realm,
                nonce=nonce,
                algorithm=algorithm,
            ):
                cookie = headers_dict.get("cookie", "")
                return RouteResponse(
                    status_code=302,
                    headers=[
                        ("Location", "/landing"),
                        ("Set-Cookie", "authed=yes; Path=/"),
                    ],
                    chunks=[f"cookie={cookie}".encode("ascii")],
                )
            return RouteResponse(
                status_code=401,
                headers=[
                    (
                        "WWW-Authenticate",
                        f'Digest realm="{realm}", qop="auth", algorithm={algorithm}, '
                        f'nonce="{nonce}", opaque="op123"',
                    ),
                    ("Set-Cookie", "preauth=chal1; Path=/"),
                ],
                chunks=[b"challenge"],
            )
        return RouteResponse(
            status_code=200,
            chunks=[f"landed:{headers_dict.get('cookie', '')}".encode("ascii")],
        )

    sync_snap = _run_sync_buffered(
        router=router,
        method="GET",
        url="https://digest.example.test/secret",
        client_kwargs={
            "auth": httpx.DigestAuth("mufasa", "circle-of-life"),
            "follow_redirects": True,
        },
        header_normalizer=_normalize_digest_header,
    )
    async_snap = await _run_async_buffered(
        router=router,
        method="GET",
        url="https://digest.example.test/secret",
        client_kwargs={
            "auth": httpx.DigestAuth("mufasa", "circle-of-life"),
            "follow_redirects": True,
        },
        header_normalizer=_normalize_digest_header,
    )
    _assert_parity(sync_snap, async_snap)
    assert sync_snap.status_code == 200
    assert sync_snap.final_url == "https://digest.example.test/landing"
    assert sync_snap.history == [
        (401, "https://digest.example.test/secret", "GET"),
        (302, "https://digest.example.test/secret", "GET"),
    ]
    assert sync_snap.streams_created == sync_snap.streams_closed == 3


@pytest.mark.anyio
async def test_parity_redirect_then_digest_challenge() -> None:
    """Verify sync/async parity when a 302 redirect leads to a 401 Digest challenge."""
    realm = "redir-realm"
    nonce = "redir-nonce-99"

    def router(req: RecordedRequest, _idx: int) -> RouteResponse:
        headers_dict = dict(req.headers)
        if req.url.endswith("/entry"):
            return RouteResponse(
                status_code=302,
                headers=[("Location", "/protected")],
                chunks=[b"redir"],
            )
        auth_val = headers_dict.get("authorization", "")
        # TODO(PR-2): DigestAuth currently re-submits the original /entry request with
        # Digest computed for /entry; update if PR-2 changes redirect+auth URI handling.
        if _verify_digest_auth(
            auth_val,
            method=req.method,
            uri="/entry",
            username="bob",
            password="pw",
            realm=realm,
            nonce=nonce,
            algorithm="MD5",
        ):
            return RouteResponse(status_code=200, chunks=[b"unlocked-via-entry"])
        return RouteResponse(
            status_code=401,
            headers=[
                (
                    "WWW-Authenticate",
                    (
                        f'Digest realm="{realm}", qop="auth", '
                        f'algorithm=MD5, nonce="{nonce}"'
                    ),
                )
            ],
            chunks=[b"need-auth"],
        )

    sync_snap = _run_sync_buffered(
        router=router,
        method="GET",
        url="https://digest.example.test/entry",
        client_kwargs={
            "auth": httpx.DigestAuth("bob", "pw"),
            "follow_redirects": True,
        },
        header_normalizer=_normalize_digest_header,
    )
    async_snap = await _run_async_buffered(
        router=router,
        method="GET",
        url="https://digest.example.test/entry",
        client_kwargs={
            "auth": httpx.DigestAuth("bob", "pw"),
            "follow_redirects": True,
        },
        header_normalizer=_normalize_digest_header,
    )
    _assert_parity(sync_snap, async_snap)
    assert sync_snap.status_code == 200
    assert sync_snap.streams_created == sync_snap.streams_closed == 4


class MultiStepBodySigningAuth(httpx.Auth):
    """Custom multi-challenge Auth requiring both request and response bodies."""

    requires_request_body = True
    requires_response_body = True

    def __init__(self, secret: str) -> None:
        self._secret = secret

    def auth_flow(
        self, request: httpx.Request
    ) -> typing.Generator[httpx.Request, httpx.Response, None]:
        body_hash = hashlib.sha256(request.content).hexdigest()[:12]
        request.headers["X-Body-Hash"] = body_hash
        response = yield request

        if response.status_code == 401:
            chal_1 = response.text
            request.headers["X-Step-1"] = f"{self._secret}:{chal_1}:{body_hash}"
            response = yield request

        if response.status_code == 401:
            chal_2 = response.text
            request.headers["X-Step-2"] = f"{self._secret}:{chal_2}:{body_hash}"
            yield request


@pytest.mark.anyio
async def test_parity_multi_challenge_custom_auth_with_body_requirements() -> None:
    payload_parts = [b"signed-", b"stream-", b"payload-123"]

    def router(req: RecordedRequest, _idx: int) -> RouteResponse:
        h = dict(req.headers)
        if "x-step-1" not in h:
            return RouteResponse(status_code=401, chunks=[b"challenge-one"])
        if "x-step-2" not in h:
            return RouteResponse(status_code=401, chunks=[b"challenge-two"])
        return RouteResponse(
            status_code=200,
            chunks=[
                f"{h['x-step-1']}|{h['x-step-2']}|".encode("ascii"),
                req.body,
            ],
        )

    sync_snap = _run_sync_buffered(
        router=router,
        method="POST",
        url="https://sign.example.test/submit",
        client_kwargs={"auth": MultiStepBodySigningAuth("k9")},
        request_kwargs={"content": _sync_gen(payload_parts)},
    )
    async_snap = await _run_async_buffered(
        router=router,
        method="POST",
        url="https://sign.example.test/submit",
        client_kwargs={"auth": MultiStepBodySigningAuth("k9")},
        request_kwargs={"content": _async_gen(payload_parts)},
    )
    _assert_parity(sync_snap, async_snap)
    assert sync_snap.status_code == 200
    assert len(sync_snap.history) == 2
    assert sync_snap.history == [
        (401, "https://sign.example.test/submit", "POST"),
        (401, "https://sign.example.test/submit", "POST"),
    ]
    assert sync_snap.streams_created == sync_snap.streams_closed == 3
    assert all(r.body == b"".join(payload_parts) for r in sync_snap.recorded_requests)


class CustomAuthError(RuntimeError):
    pass


class ExplodingAuth(httpx.Auth):
    requires_response_body = False

    def auth_flow(
        self, request: httpx.Request
    ) -> typing.Generator[httpx.Request, httpx.Response, None]:
        response = yield request
        if response.status_code == 401:
            raise CustomAuthError("token exchange failed")


@pytest.mark.anyio
async def test_parity_auth_raising_mid_flow_closes_challenge_stream() -> None:
    def router(_req: RecordedRequest, _idx: int) -> RouteResponse:
        return RouteResponse(status_code=401, chunks=[b"unconsumed-challenge-body"])

    sync_snap = _run_sync_buffered(
        router=router,
        method="GET",
        url="https://auth.example.test/explode",
        client_kwargs={"auth": ExplodingAuth()},
    )
    async_snap = await _run_async_buffered(
        router=router,
        method="GET",
        url="https://auth.example.test/explode",
        client_kwargs={"auth": ExplodingAuth()},
    )
    _assert_parity(sync_snap, async_snap)
    assert not sync_snap.ok
    assert sync_snap.exc_type is CustomAuthError
    assert sync_snap.streams_created == sync_snap.streams_closed == 1


# ---------------------------------------------------------------------------
# Scenario (e): Redirect matrix (301/302/303/307/308, relative/protocol-rel/
#               fragment preservation, follow_redirects=False, max_redirects)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("status_code", [301, 302, 303, 307, 308])
@pytest.mark.parametrize("method", ["GET", "POST", "PUT", "HEAD", "DELETE"])
async def test_parity_redirect_status_and_method_matrix(
    status_code: int, method: str
) -> None:
    body = b"request-payload" if method in ("POST", "PUT") else b""

    def router(req: RecordedRequest, _idx: int) -> RouteResponse:
        if req.url.endswith("/origin"):
            return RouteResponse(
                status_code=status_code,
                headers=[
                    ("Location", "/target"),
                    ("Set-Cookie", "hop=1; Path=/"),
                ],
                chunks=[] if req.method == "HEAD" else [b"redirect"],
            )
        return RouteResponse(
            status_code=200,
            headers=[("X-Final-Method", req.method)],
            chunks=[]
            if req.method == "HEAD"
            else [f"{req.method}:".encode("ascii"), req.body],
        )

    req_kwargs: dict[str, typing.Any] = {"content": body} if body else {}
    sync_snap = _run_sync_buffered(
        router=router,
        method=method,
        url="https://redir.example.test/origin",
        client_kwargs={"follow_redirects": True},
        request_kwargs=req_kwargs,
    )
    async_snap = await _run_async_buffered(
        router=router,
        method=method,
        url="https://redir.example.test/origin",
        client_kwargs={"follow_redirects": True},
        request_kwargs=req_kwargs,
    )
    _assert_parity(sync_snap, async_snap)
    assert sync_snap.status_code == 200
    assert sync_snap.history == [
        (status_code, "https://redir.example.test/origin", method)
    ]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "start_url,location,expected_final_url",
    [
        (
            "https://site.example.test/a/b/c#keep",
            "../d?x=1",
            "https://site.example.test/a/d?x=1#keep",
        ),
        (
            "https://site.example.test/a/b#old",
            "/override#new",
            "https://site.example.test/override#new",
        ),
        (
            "https://site.example.test/start#frag",
            "//cdn.example.test/assets/app.js",
            "https://cdn.example.test/assets/app.js#frag",
        ),
        (
            "https://site.example.test/dir/page?a=1#h1",
            "?b=2",
            "https://site.example.test/dir/page?b=2#h1",
        ),
    ],
)
async def test_parity_redirect_url_resolution_and_fragments(
    start_url: str, location: str, expected_final_url: str
) -> None:
    def router(_req: RecordedRequest, idx: int) -> RouteResponse:
        if idx == 0:
            return RouteResponse(
                status_code=302,
                headers=[("Location", location)],
                chunks=[b"go"],
            )
        return RouteResponse(status_code=200, chunks=[b"arrived"])

    sync_snap = _run_sync_buffered(
        router=router,
        method="GET",
        url=start_url,
        client_kwargs={"follow_redirects": True},
    )
    async_snap = await _run_async_buffered(
        router=router,
        method="GET",
        url=start_url,
        client_kwargs={"follow_redirects": True},
    )
    _assert_parity(sync_snap, async_snap)
    assert sync_snap.final_url == expected_final_url


@pytest.mark.anyio
async def test_parity_follow_redirects_false_next_request() -> None:
    def router(_req: RecordedRequest, _idx: int) -> RouteResponse:
        return RouteResponse(
            status_code=302,
            headers=[("Location", "https://other.example.test/dest")],
            chunks=[b"not followed"],
        )

    sync_snap = _run_sync_buffered(
        router=router,
        method="POST",
        url="https://origin.example.test/start#sec",
        client_kwargs={"follow_redirects": False},
        request_kwargs={
            "headers": {"Authorization": "Bearer secret-tok"},
            "content": b"payload",
        },
    )
    async_snap = await _run_async_buffered(
        router=router,
        method="POST",
        url="https://origin.example.test/start#sec",
        client_kwargs={"follow_redirects": False},
        request_kwargs={
            "headers": {"Authorization": "Bearer secret-tok"},
            "content": b"payload",
        },
    )
    _assert_parity(sync_snap, async_snap)
    assert sync_snap.status_code == 302
    assert sync_snap.next_request is not None
    next_method, next_url, next_headers = sync_snap.next_request
    assert next_method == "GET"
    assert next_url == "https://other.example.test/dest#sec"
    assert "authorization" not in dict(next_headers)


@pytest.mark.anyio
@pytest.mark.parametrize("hops,max_redirects,expect_ok", [(3, 3, True), (4, 3, False)])
async def test_parity_max_redirects_boundary(
    hops: int, max_redirects: int, expect_ok: bool
) -> None:
    def router(_req: RecordedRequest, idx: int) -> RouteResponse:
        if idx < hops:
            return RouteResponse(
                status_code=302,
                headers=[("Location", f"/hop-{idx + 1}")],
                chunks=[f"hop-{idx}".encode("ascii")],
            )
        return RouteResponse(status_code=200, chunks=[b"finished"])

    sync_snap = _run_sync_buffered(
        router=router,
        method="GET",
        url="https://loop.example.test/hop-0",
        client_kwargs={"follow_redirects": True, "max_redirects": max_redirects},
    )
    async_snap = await _run_async_buffered(
        router=router,
        method="GET",
        url="https://loop.example.test/hop-0",
        client_kwargs={"follow_redirects": True, "max_redirects": max_redirects},
    )
    _assert_parity(sync_snap, async_snap)
    if expect_ok:
        assert sync_snap.ok
        assert sync_snap.status_code == 200
        assert len(sync_snap.history) == hops
        assert sync_snap.streams_created == sync_snap.streams_closed == hops + 1
    else:
        assert not sync_snap.ok
        assert sync_snap.exc_type is httpx.TooManyRedirects
        assert sync_snap.exc_request == (
            "GET",
            f"https://loop.example.test/hop-{max_redirects + 1}",
        )
        assert (
            sync_snap.streams_created == sync_snap.streams_closed == max_redirects + 1
        )


# ---------------------------------------------------------------------------
# Scenario (f): Event hooks & error propagation (guaranteed stream cleanup)
# ---------------------------------------------------------------------------


class HookBoom(RuntimeError):
    pass


@pytest.mark.anyio
async def test_parity_event_hooks_ordering_and_mutation() -> None:
    def router(req: RecordedRequest, idx: int) -> RouteResponse:
        if idx == 0:
            return RouteResponse(
                status_code=302,
                headers=[("Location", "/final"), ("X-Hop", "1")],
                chunks=[b"hop"],
            )
        return RouteResponse(
            status_code=200,
            headers=[("X-Hop", "2")],
            chunks=[dict(req.headers).get("x-hook-trace", "").encode("ascii")],
        )

    sync_events: list[str] = []

    def sync_req_1(req: httpx.Request) -> None:
        sync_events.append(f"req1:{req.url.path}")
        req.headers["X-Hook-Trace"] = "h1"

    def sync_req_2(req: httpx.Request) -> None:
        sync_events.append(f"req2:{req.url.path}")
        req.headers["X-Hook-Trace"] = req.headers["X-Hook-Trace"] + "+h2"

    def sync_resp_1(resp: httpx.Response) -> None:
        sync_events.append(f"resp1:{resp.status_code}:{resp.headers.get('x-hop')}")

    def sync_resp_2(resp: httpx.Response) -> None:
        sync_events.append(f"resp2:{resp.status_code}:{resp.headers.get('x-hop')}")

    async_events: list[str] = []

    async def async_req_1(req: httpx.Request) -> None:
        async_events.append(f"req1:{req.url.path}")
        req.headers["X-Hook-Trace"] = "h1"

    async def async_req_2(req: httpx.Request) -> None:
        async_events.append(f"req2:{req.url.path}")
        req.headers["X-Hook-Trace"] = req.headers["X-Hook-Trace"] + "+h2"

    async def async_resp_1(resp: httpx.Response) -> None:
        async_events.append(f"resp1:{resp.status_code}:{resp.headers.get('x-hop')}")

    async def async_resp_2(resp: httpx.Response) -> None:
        async_events.append(f"resp2:{resp.status_code}:{resp.headers.get('x-hop')}")

    sync_snap = _run_sync_buffered(
        router=router,
        method="GET",
        url="https://hooks.example.test/start",
        client_kwargs={
            "follow_redirects": True,
            "event_hooks": {
                "request": [sync_req_1, sync_req_2],
                "response": [sync_resp_1, sync_resp_2],
            },
        },
        hook_events=sync_events,
    )
    async_snap = await _run_async_buffered(
        router=router,
        method="GET",
        url="https://hooks.example.test/start",
        client_kwargs={
            "follow_redirects": True,
            "event_hooks": {
                "request": [async_req_1, async_req_2],
                "response": [async_resp_1, async_resp_2],
            },
        },
        hook_events=async_events,
    )
    _assert_parity(sync_snap, async_snap)
    assert sync_snap.text == "h1+h2"
    assert sync_snap.hook_events == [
        "req1:/start",
        "req2:/start",
        "resp1:302:1",
        "resp2:302:1",
        "req1:/final",
        "req2:/final",
        "resp1:200:2",
        "resp2:200:2",
    ]


@pytest.mark.anyio
@pytest.mark.parametrize("fail_on_hop", [1, 2])
async def test_parity_response_hook_exception_closes_stream(fail_on_hop: int) -> None:
    def router(_req: RecordedRequest, idx: int) -> RouteResponse:
        if idx == 0:
            return RouteResponse(
                status_code=302,
                headers=[("Location", "/hop2")],
                chunks=[b"hop-1-body"],
            )
        return RouteResponse(status_code=200, chunks=[b"hop-2-body"])

    sync_seen = 0

    def sync_bad_hook(_resp: httpx.Response) -> None:
        nonlocal sync_seen
        sync_seen += 1
        if sync_seen == fail_on_hop:
            raise HookBoom("response hook failed")

    async_seen = 0

    async def async_bad_hook(_resp: httpx.Response) -> None:
        nonlocal async_seen
        async_seen += 1
        if async_seen == fail_on_hop:
            raise HookBoom("response hook failed")

    sync_snap = _run_sync_buffered(
        router=router,
        method="GET",
        url="https://hooks.example.test/hop1",
        client_kwargs={
            "follow_redirects": True,
            "event_hooks": {"response": [sync_bad_hook]},
        },
    )
    async_snap = await _run_async_buffered(
        router=router,
        method="GET",
        url="https://hooks.example.test/hop1",
        client_kwargs={
            "follow_redirects": True,
            "event_hooks": {"response": [async_bad_hook]},
        },
    )
    _assert_parity(sync_snap, async_snap)
    assert not sync_snap.ok
    assert sync_snap.exc_type is HookBoom
    assert sync_snap.streams_created == sync_snap.streams_closed == fail_on_hop


@pytest.mark.anyio
async def test_parity_request_hook_exception_prevents_dispatch() -> None:
    def router(_req: RecordedRequest, _idx: int) -> RouteResponse:
        raise AssertionError("router should not be called")  # pragma: no cover

    def sync_req_boom(_req: httpx.Request) -> None:
        raise HookBoom("request hook failed")

    async def async_req_boom(_req: httpx.Request) -> None:
        raise HookBoom("request hook failed")

    sync_snap = _run_sync_buffered(
        router=router,
        method="GET",
        url="https://hooks.example.test/blocked",
        client_kwargs={"event_hooks": {"request": [sync_req_boom]}},
    )
    async_snap = await _run_async_buffered(
        router=router,
        method="GET",
        url="https://hooks.example.test/blocked",
        client_kwargs={"event_hooks": {"request": [async_req_boom]}},
    )
    _assert_parity(sync_snap, async_snap)
    assert sync_snap.exc_type is HookBoom
    assert sync_snap.streams_created == 0
    assert sync_snap.recorded_requests == []


# ---------------------------------------------------------------------------
# Standard MockTransport & ASGITransport / WSGITransport parity verification
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_parity_mock_transport_and_asgi_wsgi_roundtrip() -> None:
    def mock_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/bounce":
            return httpx.Response(
                302,
                headers={"Location": "/echo", "Set-Cookie": "mt=1; Path=/"},
                text="bouncing",
            )
        return httpx.Response(
            200,
            headers={"X-Method": request.method, "X-Query": request.url.query.decode()},
            content=request.content,
        )

    with httpx.Client(
        transport=httpx.MockTransport(mock_handler), follow_redirects=True
    ) as sync_client:
        sync_resp = sync_client.post(
            "https://mock.example.test/bounce?k=v", content=b"hello-mock"
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(mock_handler), follow_redirects=True
    ) as async_client:
        async_resp = await async_client.post(
            "https://mock.example.test/bounce?k=v", content=b"hello-mock"
        )

    assert sync_resp.status_code == async_resp.status_code == 200
    assert str(sync_resp.url) == str(async_resp.url) == "https://mock.example.test/echo"
    assert [
        (h.status_code, str(h.url), h.request.method) for h in sync_resp.history
    ] == [(h.status_code, str(h.url), h.request.method) for h in async_resp.history]
    assert sync_resp.content == async_resp.content == b""
    assert _snapshot_cookies(sync_resp.cookies) == _snapshot_cookies(async_resp.cookies)

    # ASGI (AsyncClient) vs WSGI (Client) parity on streaming echo + headers
    async def asgi_app(
        scope: typing.MutableMapping[str, typing.Any],
        receive: typing.Callable[
            [], typing.Awaitable[typing.MutableMapping[str, typing.Any]]
        ],
        send: typing.Callable[
            [typing.MutableMapping[str, typing.Any]], typing.Awaitable[None]
        ],
    ) -> None:
        chunks: list[bytes] = []
        more = True
        while more:
            msg = await receive()
            chunks.append(msg.get("body", b""))
            more = bool(msg.get("more_body", False))
        body = b"".join(chunks)
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"content-type", b"application/octet-stream"),
                    (b"x-path", scope["path"].encode("ascii")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body, "more_body": False})

    def wsgi_app(
        environ: dict[str, typing.Any],
        start_response: typing.Callable[
            [str, list[tuple[str, str]]], typing.Callable[[bytes], typing.Any]
        ],
    ) -> list[bytes]:
        body: bytes = environ["wsgi.input"].read()
        start_response(
            "200 OK",
            [
                ("content-type", "application/octet-stream"),
                ("x-path", environ["PATH_INFO"]),
            ],
        )
        return [body]

    payload = b"asgi-wsgi-parity-bytes-\x00\x01\xff" * 64
    with httpx.Client(transport=httpx.WSGITransport(app=wsgi_app)) as wsgi_client:
        wsgi_resp = wsgi_client.post(
            "https://app.example.test/v1/echo", content=payload
        )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=asgi_app)
    ) as asgi_client:
        asgi_resp = await asgi_client.post(
            "https://app.example.test/v1/echo", content=payload
        )

    assert wsgi_resp.status_code == asgi_resp.status_code == 200
    assert wsgi_resp.headers["x-path"] == asgi_resp.headers["x-path"] == "/v1/echo"
    assert wsgi_resp.content == asgi_resp.content == payload
    assert (
        wsgi_resp.num_bytes_downloaded == asgi_resp.num_bytes_downloaded == len(payload)
    )
