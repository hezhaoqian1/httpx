from __future__ import annotations

import argparse
import asyncio
import collections
import contextlib
import cProfile
import dataclasses
import datetime
import gc
import gzip
import io
import json
import math
import os
import platform
import selectors
import socket
import statistics
import sys
import threading
import time
import types
import typing

import anyio
import h11

import httpx

LARGE_PAYLOAD_BYTES: int = 2 * 1024 * 1024  # 2 MiB (Host Resource Guard <= 2 MiB)
UPLOAD_FILE_BYTES: int = 256 * 1024  # 256 KiB
UPLOAD_FORM_FIELDS: int = 20


# ---------------------------------------------------------------------------
# Minimal in-process 127.0.0.1:0 h11 HTTP/1.1 server (zero-copy static bodies)
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class _ClientConn:
    sock: socket.socket
    h11_conn: h11.Connection
    out_chunks: collections.deque[bytes] = dataclasses.field(
        default_factory=collections.deque
    )
    out_offset: int = 0
    pending_target: str = ""
    upload_bytes: int = 0


def _build_large_plain_payload() -> bytes:
    """Build a deterministic 2 MiB JSONL payload with realistic ~3-4x gzip ratio."""
    vocab = (
        "alpha",
        "bravo",
        "charlie",
        "delta",
        "echo",
        "foxtrot",
        "golf",
        "hotel",
        "india",
        "juliet",
        "kilo",
        "lima",
        "mike",
        "november",
        "oscar",
        "papa",
    )
    parts: list[bytes] = []
    total = 0
    state = 0x12345678
    seq = 0
    while total < LARGE_PAYLOAD_BYTES:
        state = (state * 1103515245 + 12345) & 0x7FFFFFFF
        w0 = vocab[state & 15]
        w1 = vocab[(state >> 4) & 15]
        w2 = vocab[(state >> 8) & 15]
        token = f"{state:08x}{(state ^ (seq * 2654435761)) & 0xFFFFFFFF:08x}"
        line = (
            f'{{"seq":{seq},"svc":"{w0}-{w1}","tag":"{w2}",'
            f'"hash":"{token}","score":{(state >> 12) % 10000}}}\n'
        ).encode("ascii")
        parts.append(line)
        total += len(line)
        seq += 1
    return b"".join(parts)[:LARGE_PAYLOAD_BYTES]


class _LoopbackBenchServer:
    """Single-threaded non-blocking h11 HTTP/1.1 server on 127.0.0.1:0."""

    def __init__(self) -> None:
        self._small_body: bytes = (
            b'{"id":42,"status":"ok","items":["alpha","beta","gamma"]}'
        )
        self._small_headers: list[tuple[bytes, bytes]] = [
            (b"content-type", b"application/json; charset=utf-8"),
            (b"cache-control", b"no-cache, no-store"),
            (b"x-request-id", b"bench-req-0001"),
            (b"content-length", str(len(self._small_body)).encode("ascii")),
        ]

        self._large_plain: bytes = _build_large_plain_payload()
        self._large_plain_headers: list[tuple[bytes, bytes]] = [
            (b"content-type", b"application/octet-stream"),
            (b"content-length", str(len(self._large_plain)).encode("ascii")),
        ]

        self._large_gzip: bytes = gzip.compress(self._large_plain, compresslevel=6)
        self._large_gzip_headers: list[tuple[bytes, bytes]] = [
            (b"content-type", b"application/x-ndjson; charset=utf-8"),
            (b"content-encoding", b"gzip"),
            (b"content-length", str(len(self._large_gzip)).encode("ascii")),
        ]

        self._selector = selectors.DefaultSelector()
        self._listen_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listen_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._listen_sock.bind(("127.0.0.1", 0))
        self._listen_sock.listen(64)
        self._listen_sock.setblocking(False)
        self.port: int = self._listen_sock.getsockname()[1]
        self.base_url: str = f"http://127.0.0.1:{self.port}"

        self._selector.register(self._listen_sock, selectors.EVENT_READ, data=None)
        self._clients: dict[int, _ClientConn] = {}
        self._lock = threading.Lock()
        self._active_sockets = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._serve_loop, name="httpx-bench-h11-loopback", daemon=True
        )

    @property
    def active_sockets(self) -> int:
        with self._lock:
            return self._active_sockets

    @property
    def large_gzip_wire_bytes(self) -> int:
        return len(self._large_gzip)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5.0)
        for conn in list(self._clients.values()):
            self._close_client(conn)
        self._selector.unregister(self._listen_sock)
        self._listen_sock.close()
        self._selector.close()

    def _close_client(self, conn: _ClientConn) -> None:
        fd = conn.sock.fileno()
        if fd in self._clients:
            del self._clients[fd]
            with self._lock:
                self._active_sockets -= 1
            try:
                self._selector.unregister(conn.sock)
            except (KeyError, ValueError):
                pass
            conn.sock.close()

    def _flush_out(self, conn: _ClientConn) -> None:
        while conn.out_chunks:
            head = conn.out_chunks[0]
            view = memoryview(head)[conn.out_offset :]
            try:
                sent = conn.sock.send(view)
            except BlockingIOError:
                break
            except OSError:
                self._close_client(conn)
                return
            if sent == 0:
                self._close_client(conn)
                return
            conn.out_offset += sent
            if conn.out_offset >= len(head):
                conn.out_chunks.popleft()
                conn.out_offset = 0

        events = selectors.EVENT_READ | (
            selectors.EVENT_WRITE if conn.out_chunks else 0
        )
        try:
            self._selector.modify(conn.sock, events, data=conn)
        except (KeyError, ValueError):
            pass

    def _send_h11_events(self, conn: _ClientConn, events: list[h11.Event]) -> None:
        h = conn.h11_conn
        for event in events:
            chunk = h.send(event)
            if chunk:
                conn.out_chunks.append(chunk)
        if h.our_state is h11.DONE and h.their_state is h11.DONE:
            h.start_next_cycle()
        self._flush_out(conn)

    def _handle_request_complete(self, conn: _ClientConn) -> None:
        path = conn.pending_target.split("?", 1)[0]
        if path == "/small":
            self._send_h11_events(
                conn,
                [
                    h11.Response(status_code=200, headers=self._small_headers),
                    h11.Data(data=self._small_body),
                    h11.EndOfMessage(),
                ],
            )
        elif path == "/large-plain":
            self._send_h11_events(
                conn,
                [
                    h11.Response(status_code=200, headers=self._large_plain_headers),
                    h11.Data(data=self._large_plain),
                    h11.EndOfMessage(),
                ],
            )
        elif path == "/large-gzip":
            self._send_h11_events(
                conn,
                [
                    h11.Response(status_code=200, headers=self._large_gzip_headers),
                    h11.Data(data=self._large_gzip),
                    h11.EndOfMessage(),
                ],
            )
        elif path == "/upload":
            body = f'{{"received":{conn.upload_bytes}}}'.encode("ascii")
            conn.upload_bytes = 0
            headers = [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
            ]
            self._send_h11_events(
                conn,
                [
                    h11.Response(status_code=200, headers=headers),
                    h11.Data(data=body),
                    h11.EndOfMessage(),
                ],
            )
        else:
            not_found = b"not found"
            self._send_h11_events(
                conn,
                [
                    h11.Response(
                        status_code=404,
                        headers=[
                            (b"content-type", b"text/plain"),
                            (b"content-length", str(len(not_found)).encode("ascii")),
                        ],
                    ),
                    h11.Data(data=not_found),
                    h11.EndOfMessage(),
                ],
            )

    def _on_readable(self, conn: _ClientConn) -> None:
        try:
            chunk = conn.sock.recv(65536)
        except OSError:
            self._close_client(conn)
            return
        if not chunk:
            self._close_client(conn)
            return

        conn.h11_conn.receive_data(chunk)
        while True:
            try:
                event = conn.h11_conn.next_event()
            except h11.RemoteProtocolError:
                self._close_client(conn)
                return
            if isinstance(event, h11.Request):
                conn.pending_target = event.target.decode("ascii")
                conn.upload_bytes = 0
            elif isinstance(event, h11.Data):
                conn.upload_bytes += len(event.data)
            elif isinstance(event, h11.EndOfMessage):
                self._handle_request_complete(conn)
            elif event is h11.NEED_DATA or event is h11.PAUSED:
                break

    def _serve_loop(self) -> None:
        while not self._stop.is_set():
            ready = self._selector.select(timeout=0.01)
            for key, mask in ready:
                if key.data is None:
                    try:
                        client_sock, _addr = self._listen_sock.accept()
                    except OSError:
                        continue
                    client_sock.setblocking(False)
                    client_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    conn = _ClientConn(
                        sock=client_sock, h11_conn=h11.Connection(h11.SERVER)
                    )
                    self._clients[client_sock.fileno()] = conn
                    with self._lock:
                        self._active_sockets += 1
                    self._selector.register(
                        client_sock, selectors.EVENT_READ, data=conn
                    )
                else:
                    conn = key.data
                    if mask & selectors.EVENT_WRITE:
                        self._flush_out(conn)
                    if (
                        mask & selectors.EVENT_READ
                        and conn.sock.fileno() in self._clients
                    ):
                        self._on_readable(conn)


@contextlib.contextmanager
def _run_bench_server() -> typing.Iterator[_LoopbackBenchServer]:
    server = _LoopbackBenchServer()
    server.start()
    try:
        yield server
    finally:
        server.stop()


# ---------------------------------------------------------------------------
# Benchmark specifications & statistical reporting
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class E2EBenchmarkSpec:
    name: str
    category: str
    requests_per_round: int
    bytes_per_request: int
    run_suite: typing.Callable[[_LoopbackBenchServer, int, int, int], list[int]]


@dataclasses.dataclass(frozen=True)
class E2EBenchmarkResult:
    name: str
    category: str
    rounds: int
    requests_per_round: int
    bytes_per_request: int
    median_us: float
    p95_us: float
    min_us: float
    max_us: float
    req_per_sec: float
    mb_per_sec: float | None


def _percentile(sorted_values: list[float], pct: float) -> float:
    if not sorted_values:
        raise ValueError("Cannot compute percentile of empty sequence.")
    if len(sorted_values) == 1:
        return sorted_values[0]
    rank = (pct / 100.0) * (len(sorted_values) - 1)
    lo = math.floor(rank)
    hi = math.ceil(rank)
    if lo == hi:
        return sorted_values[lo]
    weight = rank - lo
    return sorted_values[lo] * (1.0 - weight) + sorted_values[hi] * weight


def _make_upload_fixtures() -> tuple[dict[str, str], bytes]:
    fields = {f"field_{i:02d}": f"value-{i:02d}-benchmark-payload" for i in range(20)}
    blob = bytes((i * 31) % 256 for i in range(UPLOAD_FILE_BYTES))
    return fields, blob


def _bench_sync_keepalive_small(
    server: _LoopbackBenchServer, warmup: int, rounds: int, count: int
) -> list[int]:
    limits = httpx.Limits(max_connections=1, max_keepalive_connections=1)
    params = {"page": "2", "sort": "desc"}
    headers = {"Accept": "application/json", "X-Client-Trace": "bench-sync"}
    timings_ns: list[int] = []
    with httpx.Client(
        base_url=server.base_url,
        limits=limits,
        headers=headers,
        trust_env=False,
    ) as client:
        for r_idx in range(warmup + rounds):
            gc.collect()
            start = time.perf_counter_ns()
            for _ in range(count):
                resp = client.get("/small", params=params)
                if resp.status_code != 200 or len(resp.content) == 0:
                    raise AssertionError(f"Unexpected response: {resp.status_code}")
            elapsed = time.perf_counter_ns() - start
            if r_idx >= warmup:
                timings_ns.append(elapsed)
    return timings_ns


def _bench_async_keepalive_small(
    server: _LoopbackBenchServer, warmup: int, rounds: int, count: int
) -> list[int]:
    async def _run() -> list[int]:
        limits = httpx.Limits(max_connections=1, max_keepalive_connections=1)
        params = {"page": "2", "sort": "desc"}
        headers = {"Accept": "application/json", "X-Client-Trace": "bench-async"}
        timings_ns: list[int] = []
        async with httpx.AsyncClient(
            base_url=server.base_url,
            limits=limits,
            headers=headers,
            trust_env=False,
        ) as client:
            for r_idx in range(warmup + rounds):
                gc.collect()
                start = time.perf_counter_ns()
                for _ in range(count):
                    resp = await client.get("/small", params=params)
                    if resp.status_code != 200 or len(resp.content) == 0:
                        raise AssertionError(f"Unexpected response: {resp.status_code}")
                elapsed = time.perf_counter_ns() - start
                if r_idx >= warmup:
                    timings_ns.append(elapsed)
        return timings_ns

    return asyncio.run(_run())


def _bench_async_concurrent_pool_8(
    server: _LoopbackBenchServer, warmup: int, rounds: int, count: int
) -> list[int]:
    concurrency = 8

    async def _run() -> list[int]:
        limits = httpx.Limits(
            max_connections=concurrency, max_keepalive_connections=concurrency
        )
        params = {"page": "2", "sort": "desc"}
        headers = {"Accept": "application/json", "X-Client-Trace": "bench-pool8"}
        timings_ns: list[int] = []
        async with httpx.AsyncClient(
            base_url=server.base_url,
            limits=limits,
            headers=headers,
            trust_env=False,
        ) as client:
            base_quota, rem = divmod(count, concurrency)
            worker_quotas = [
                base_quota + (1 if idx < rem else 0) for idx in range(concurrency)
            ]

            async def _worker(n_reqs: int) -> None:
                for _ in range(n_reqs):
                    resp = await client.get("/small", params=params)
                    if resp.status_code != 200 or len(resp.content) == 0:
                        raise AssertionError(f"Unexpected response: {resp.status_code}")

            for r_idx in range(warmup + rounds):
                gc.collect()
                start = time.perf_counter_ns()
                async with anyio.create_task_group() as tg:
                    for quota in worker_quotas:
                        if quota > 0:
                            tg.start_soon(_worker, quota)
                elapsed = time.perf_counter_ns() - start
                if r_idx >= warmup:
                    timings_ns.append(elapsed)
        return timings_ns

    return asyncio.run(_run())


def _make_sync_stream_runner(
    path: str,
) -> typing.Callable[[_LoopbackBenchServer, int, int, int], list[int]]:
    def _runner(
        server: _LoopbackBenchServer, warmup: int, rounds: int, count: int
    ) -> list[int]:
        limits = httpx.Limits(max_connections=1, max_keepalive_connections=1)
        timings_ns: list[int] = []
        with httpx.Client(
            base_url=server.base_url, limits=limits, trust_env=False
        ) as client:
            for r_idx in range(warmup + rounds):
                gc.collect()
                start = time.perf_counter_ns()
                for _ in range(count):
                    with client.stream("GET", path) as resp:
                        if resp.status_code != 200:
                            raise AssertionError(
                                f"Unexpected status: {resp.status_code}"
                            )
                        received = 0
                        for chunk in resp.iter_bytes():
                            received += len(chunk)
                        if received != LARGE_PAYLOAD_BYTES:
                            raise AssertionError(
                                f"Expected {LARGE_PAYLOAD_BYTES}, got {received}"
                            )
                elapsed = time.perf_counter_ns() - start
                if r_idx >= warmup:
                    timings_ns.append(elapsed)
        return timings_ns

    return _runner


def _make_async_stream_runner(
    path: str,
) -> typing.Callable[[_LoopbackBenchServer, int, int, int], list[int]]:
    def _runner(
        server: _LoopbackBenchServer, warmup: int, rounds: int, count: int
    ) -> list[int]:
        async def _run() -> list[int]:
            limits = httpx.Limits(max_connections=1, max_keepalive_connections=1)
            timings_ns: list[int] = []
            async with httpx.AsyncClient(
                base_url=server.base_url, limits=limits, trust_env=False
            ) as client:
                for r_idx in range(warmup + rounds):
                    gc.collect()
                    start = time.perf_counter_ns()
                    for _ in range(count):
                        async with client.stream("GET", path) as resp:
                            if resp.status_code != 200:
                                raise AssertionError(
                                    f"Unexpected status: {resp.status_code}"
                                )
                            received = 0
                            async for chunk in resp.aiter_bytes():
                                received += len(chunk)
                            if received != LARGE_PAYLOAD_BYTES:
                                raise AssertionError(
                                    f"Expected {LARGE_PAYLOAD_BYTES}, got {received}"
                                )
                    elapsed = time.perf_counter_ns() - start
                    if r_idx >= warmup:
                        timings_ns.append(elapsed)
            return timings_ns

        return asyncio.run(_run())

    return _runner


def _bench_sync_multipart_upload(
    server: _LoopbackBenchServer, warmup: int, rounds: int, count: int
) -> list[int]:
    fields, blob = _make_upload_fixtures()
    limits = httpx.Limits(max_connections=1, max_keepalive_connections=1)
    timings_ns: list[int] = []
    with httpx.Client(
        base_url=server.base_url, limits=limits, trust_env=False
    ) as client:
        for r_idx in range(warmup + rounds):
            gc.collect()
            start = time.perf_counter_ns()
            for _ in range(count):
                resp = client.post(
                    "/upload",
                    data=fields,
                    files={
                        "artifact": (
                            "payload.bin",
                            io.BytesIO(blob),
                            "application/octet-stream",
                        )
                    },
                )
                if resp.status_code != 200:
                    raise AssertionError(f"Unexpected status: {resp.status_code}")
                if int(resp.json()["received"]) <= UPLOAD_FILE_BYTES:
                    raise AssertionError("Multipart payload truncated on server.")
            elapsed = time.perf_counter_ns() - start
            if r_idx >= warmup:
                timings_ns.append(elapsed)
    return timings_ns


def _bench_async_multipart_upload(
    server: _LoopbackBenchServer, warmup: int, rounds: int, count: int
) -> list[int]:
    fields, blob = _make_upload_fixtures()

    async def _run() -> list[int]:
        limits = httpx.Limits(max_connections=1, max_keepalive_connections=1)
        timings_ns: list[int] = []
        async with httpx.AsyncClient(
            base_url=server.base_url, limits=limits, trust_env=False
        ) as client:
            for r_idx in range(warmup + rounds):
                gc.collect()
                start = time.perf_counter_ns()
                for _ in range(count):
                    resp = await client.post(
                        "/upload",
                        data=fields,
                        files={
                            "artifact": (
                                "payload.bin",
                                io.BytesIO(blob),
                                "application/octet-stream",
                            )
                        },
                    )
                    if resp.status_code != 200:
                        raise AssertionError(f"Unexpected status: {resp.status_code}")
                    if int(resp.json()["received"]) <= UPLOAD_FILE_BYTES:
                        raise AssertionError("Multipart payload truncated on server.")
                elapsed = time.perf_counter_ns() - start
                if r_idx >= warmup:
                    timings_ns.append(elapsed)
        return timings_ns

    return asyncio.run(_run())


def build_e2e_benchmarks() -> list[E2EBenchmarkSpec]:
    return [
        E2EBenchmarkSpec(
            name="sync_keepalive_small",
            category="keepalive",
            requests_per_round=500,
            bytes_per_request=0,
            run_suite=_bench_sync_keepalive_small,
        ),
        E2EBenchmarkSpec(
            name="async_keepalive_small",
            category="keepalive",
            requests_per_round=500,
            bytes_per_request=0,
            run_suite=_bench_async_keepalive_small,
        ),
        E2EBenchmarkSpec(
            name="async_concurrent_pool_8",
            category="pool",
            requests_per_round=500,
            bytes_per_request=0,
            run_suite=_bench_async_concurrent_pool_8,
        ),
        E2EBenchmarkSpec(
            name="sync_stream_2mb_plain",
            category="stream",
            requests_per_round=10,
            bytes_per_request=LARGE_PAYLOAD_BYTES,
            run_suite=_make_sync_stream_runner("/large-plain"),
        ),
        E2EBenchmarkSpec(
            name="async_stream_2mb_plain",
            category="stream",
            requests_per_round=10,
            bytes_per_request=LARGE_PAYLOAD_BYTES,
            run_suite=_make_async_stream_runner("/large-plain"),
        ),
        E2EBenchmarkSpec(
            name="sync_stream_2mb_gzip",
            category="stream",
            requests_per_round=10,
            bytes_per_request=LARGE_PAYLOAD_BYTES,
            run_suite=_make_sync_stream_runner("/large-gzip"),
        ),
        E2EBenchmarkSpec(
            name="async_stream_2mb_gzip",
            category="stream",
            requests_per_round=10,
            bytes_per_request=LARGE_PAYLOAD_BYTES,
            run_suite=_make_async_stream_runner("/large-gzip"),
        ),
        E2EBenchmarkSpec(
            name="sync_multipart_upload_256k",
            category="multipart",
            requests_per_round=20,
            bytes_per_request=UPLOAD_FILE_BYTES,
            run_suite=_bench_sync_multipart_upload,
        ),
        E2EBenchmarkSpec(
            name="async_multipart_upload_256k",
            category="multipart",
            requests_per_round=20,
            bytes_per_request=UPLOAD_FILE_BYTES,
            run_suite=_bench_async_multipart_upload,
        ),
    ]


def run_e2e_benchmark(
    spec: E2EBenchmarkSpec,
    server: _LoopbackBenchServer,
    *,
    warmup: int,
    rounds: int,
    scale: float,
) -> E2EBenchmarkResult:
    req_count = max(1, int(round(spec.requests_per_round * scale)))
    timings_ns = spec.run_suite(server, warmup, rounds, req_count)
    us_per_req = sorted((ns / 1_000.0) / req_count for ns in timings_ns)

    median_us = statistics.median(us_per_req)
    p95_us = _percentile(us_per_req, 95.0)
    min_us = us_per_req[0]
    max_us = us_per_req[-1]
    req_per_sec = 1_000_000.0 / median_us if median_us > 0 else 0.0
    mb_per_sec: float | None = None
    if spec.bytes_per_request > 0:
        mb_per_sec = (spec.bytes_per_request * req_per_sec) / 1_000_000.0

    return E2EBenchmarkResult(
        name=spec.name,
        category=spec.category,
        rounds=rounds,
        requests_per_round=req_count,
        bytes_per_request=spec.bytes_per_request,
        median_us=round(median_us, 3),
        p95_us=round(p95_us, 3),
        min_us=round(min_us, 3),
        max_us=round(max_us, 3),
        req_per_sec=round(req_per_sec, 1),
        mb_per_sec=round(mb_per_sec, 2) if mb_per_sec is not None else None,
    )


def format_benchmark_table(
    results: list[E2EBenchmarkResult], metadata: dict[str, typing.Any]
) -> str:
    header = (
        f"{'Benchmark':<28} {'Category':<10} "
        f"{'Median (us/req)':>15} {'p95 (us/req)':>13} "
        f"{'req/s':>11} {'MB/s':>10}"
    )
    lines = [
        f"HTTPX Real-Socket Loopback E2E Benchmarks "
        f"(Python {metadata['python_version']}, httpx {metadata['httpx_version']})",
        f"Warmup: {metadata['warmup']} | Rounds: {metadata['rounds']} | "
        f"Scale: {metadata['scale']} | 2MiB gzip wire: "
        f"{metadata['large_gzip_wire_bytes']:,} B",
        "",
        header,
        "-" * 92,
    ]
    for r in results:
        mb_col = f"{r.mb_per_sec:>10.2f}" if r.mb_per_sec is not None else f"{'-':>10}"
        lines.append(
            f"{r.name:<28} {r.category:<10} "
            f"{r.median_us:>15.3f} {r.p95_us:>13.3f} "
            f"{r.req_per_sec:>11,.1f} {mb_col}"
        )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Lightweight cProfile + pstats profiler focused on httpx/ hotspots
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class HotspotEntry:
    location: str
    ncalls: int
    tottime_ms: float
    cumtime_ms: float


@dataclasses.dataclass(frozen=True)
class ProfileReport:
    workload: str
    requests: int
    total_wall_ms: float
    httpx_self_ms: float
    httpx_self_pct: float
    top_cumtime: list[HotspotEntry]
    top_tottime: list[HotspotEntry]


def _extract_httpx_hotspots(
    profiler: cProfile.Profile,
    *,
    workload: str,
    requests: int,
    total_wall_ms: float,
    limit: int = 15,
) -> ProfileReport:
    httpx_dir = os.path.dirname(os.path.abspath(httpx.__file__))
    httpx_prefix = httpx_dir + os.sep

    entries: list[HotspotEntry] = []
    httpx_self_s = 0.0
    for stat in profiler.getstats():
        code = stat.code
        if not isinstance(code, types.CodeType):
            continue
        abs_path = os.path.abspath(code.co_filename)
        if not abs_path.startswith(httpx_prefix):
            continue
        rel_path = os.path.relpath(abs_path, httpx_dir).replace("\\", "/")
        httpx_self_s += stat.inlinetime
        entries.append(
            HotspotEntry(
                location=f"httpx/{rel_path}:{code.co_firstlineno}({code.co_qualname})",
                ncalls=stat.callcount,
                tottime_ms=round(stat.inlinetime * 1_000.0, 3),
                cumtime_ms=round(stat.totaltime * 1_000.0, 3),
            )
        )

    top_cumtime = sorted(entries, key=lambda e: e.cumtime_ms, reverse=True)[:limit]
    top_tottime = sorted(entries, key=lambda e: e.tottime_ms, reverse=True)[:limit]
    httpx_self_ms = round(httpx_self_s * 1_000.0, 3)
    httpx_self_pct = (
        round((httpx_self_ms / total_wall_ms) * 100.0, 1) if total_wall_ms > 0 else 0.0
    )

    return ProfileReport(
        workload=workload,
        requests=requests,
        total_wall_ms=round(total_wall_ms, 2),
        httpx_self_ms=httpx_self_ms,
        httpx_self_pct=httpx_self_pct,
        top_cumtime=top_cumtime,
        top_tottime=top_tottime,
    )


def _run_profiles(server: _LoopbackBenchServer, *, scale: float) -> list[ProfileReport]:
    small_n = max(10, int(round(1000 * scale)))
    stream_n = max(2, int(round(20 * scale)))
    reports: list[ProfileReport] = []

    # (a) Sync keep-alive small requests
    with httpx.Client(
        base_url=server.base_url,
        limits=httpx.Limits(max_connections=1, max_keepalive_connections=1),
        headers={"Accept": "application/json", "X-Client-Trace": "profile-sync"},
        trust_env=False,
    ) as client:
        for _ in range(10):
            client.get("/small", params={"page": "2", "sort": "desc"})
        gc.collect()
        pr = cProfile.Profile()
        t0 = time.perf_counter_ns()
        pr.enable()
        for _ in range(small_n):
            r = client.get("/small", params={"page": "2", "sort": "desc"})
            assert r.status_code == 200
        pr.disable()
        wall_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
    reports.append(
        _extract_httpx_hotspots(
            pr,
            workload="sync_keepalive_small",
            requests=small_n,
            total_wall_ms=wall_ms,
        )
    )

    # (b) Async keep-alive small requests
    async def _profile_async_small() -> tuple[cProfile.Profile, float]:
        async with httpx.AsyncClient(
            base_url=server.base_url,
            limits=httpx.Limits(max_connections=1, max_keepalive_connections=1),
            headers={"Accept": "application/json", "X-Client-Trace": "profile-async"},
            trust_env=False,
        ) as aclient:
            for _ in range(10):
                await aclient.get("/small", params={"page": "2", "sort": "desc"})
            gc.collect()
            apr = cProfile.Profile()
            t0_a = time.perf_counter_ns()
            apr.enable()
            for _ in range(small_n):
                r = await aclient.get("/small", params={"page": "2", "sort": "desc"})
                assert r.status_code == 200
            apr.disable()
            return apr, (time.perf_counter_ns() - t0_a) / 1_000_000.0

    apr_small, wall_async_small = asyncio.run(_profile_async_small())
    reports.append(
        _extract_httpx_hotspots(
            apr_small,
            workload="async_keepalive_small",
            requests=small_n,
            total_wall_ms=wall_async_small,
        )
    )

    # (c) Sync 2MiB streaming reads (plain & gzip)
    for label, path in (
        ("sync_stream_2mb_plain", "/large-plain"),
        ("sync_stream_2mb_gzip", "/large-gzip"),
    ):
        with httpx.Client(
            base_url=server.base_url,
            limits=httpx.Limits(max_connections=1, max_keepalive_connections=1),
            trust_env=False,
        ) as sclient:
            with sclient.stream("GET", path) as warm:
                warm.read()
            gc.collect()
            spr = cProfile.Profile()
            t0_s = time.perf_counter_ns()
            spr.enable()
            for _ in range(stream_n):
                with sclient.stream("GET", path) as resp:
                    total = 0
                    for chunk in resp.iter_bytes():
                        total += len(chunk)
                    assert total == LARGE_PAYLOAD_BYTES
            spr.disable()
            wall_s = (time.perf_counter_ns() - t0_s) / 1_000_000.0
        reports.append(
            _extract_httpx_hotspots(
                spr,
                workload=label,
                requests=stream_n,
                total_wall_ms=wall_s,
            )
        )

    # (d) Async 2MiB gzip streaming reads
    async def _profile_async_stream_gzip() -> tuple[cProfile.Profile, float]:
        async with httpx.AsyncClient(
            base_url=server.base_url,
            limits=httpx.Limits(max_connections=1, max_keepalive_connections=1),
            trust_env=False,
        ) as aclient:
            async with aclient.stream("GET", "/large-gzip") as warm:
                await warm.aread()
            gc.collect()
            gpr = cProfile.Profile()
            t0_g = time.perf_counter_ns()
            gpr.enable()
            for _ in range(stream_n):
                async with aclient.stream("GET", "/large-gzip") as resp:
                    total = 0
                    async for chunk in resp.aiter_bytes():
                        total += len(chunk)
                    assert total == LARGE_PAYLOAD_BYTES
            gpr.disable()
            return gpr, (time.perf_counter_ns() - t0_g) / 1_000_000.0

    gpr_async, wall_async_gzip = asyncio.run(_profile_async_stream_gzip())
    reports.append(
        _extract_httpx_hotspots(
            gpr_async,
            workload="async_stream_2mb_gzip",
            requests=stream_n,
            total_wall_ms=wall_async_gzip,
        )
    )

    # (e) Sync 256KiB multipart streaming uploads
    fields, blob = _make_upload_fixtures()
    upload_n = max(2, int(round(20 * scale)))
    with httpx.Client(
        base_url=server.base_url,
        limits=httpx.Limits(max_connections=1, max_keepalive_connections=1),
        trust_env=False,
    ) as uclient:
        uclient.post(
            "/upload",
            data=fields,
            files={
                "artifact": (
                    "payload.bin",
                    io.BytesIO(blob),
                    "application/octet-stream",
                )
            },
        )
        gc.collect()
        upr = cProfile.Profile()
        t0_u = time.perf_counter_ns()
        upr.enable()
        for _ in range(upload_n):
            ur = uclient.post(
                "/upload",
                data=fields,
                files={
                    "artifact": (
                        "payload.bin",
                        io.BytesIO(blob),
                        "application/octet-stream",
                    )
                },
            )
            assert ur.status_code == 200
        upr.disable()
        wall_u = (time.perf_counter_ns() - t0_u) / 1_000_000.0
    reports.append(
        _extract_httpx_hotspots(
            upr,
            workload="sync_multipart_upload_256k",
            requests=upload_n,
            total_wall_ms=wall_u,
        )
    )

    return reports


def format_profile_reports(
    reports: list[ProfileReport], metadata: dict[str, typing.Any]
) -> str:
    lines = [
        f"HTTPX Real-Socket Loopback cProfile Hotspots (httpx/ only) "
        f"(Python {metadata['python_version']}, httpx {metadata['httpx_version']})",
    ]
    for rep in reports:
        lines.extend(
            [
                "",
                f"=== {rep.workload} ({rep.requests} reqs | "
                f"wall={rep.total_wall_ms:.2f} ms | "
                f"httpx self={rep.httpx_self_ms:.2f} ms "
                f"[{rep.httpx_self_pct:.1f}%]) ===",
                "-- Top 15 Cumulative Time (httpx/) --",
                f"{'Function':<58} {'Calls':>9} {'Self(ms)':>10} {'Cum(ms)':>10}",
                "-" * 91,
            ]
        )
        for e in rep.top_cumtime:
            lines.append(
                f"{e.location:<58} {e.ncalls:>9,} "
                f"{e.tottime_ms:>10.3f} {e.cumtime_ms:>10.3f}"
            )
        lines.extend(
            [
                "-- Top 15 Self Time (httpx/) --",
                f"{'Function':<58} {'Calls':>9} {'Self(ms)':>10} {'Cum(ms)':>10}",
                "-" * 91,
            ]
        )
        for e in rep.top_tottime:
            lines.append(
                f"{e.location:<58} {e.ncalls:>9,} "
                f"{e.tottime_ms:>10.3f} {e.cumtime_ms:>10.3f}"
            )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Real-socket 127.0.0.1:0 h11 HTTP/1.1 E2E benchmark & profiler."
    )
    parser.add_argument(
        "--rounds",
        type=int,
        default=5,
        help="Number of timed measurement rounds per benchmark (default: 5).",
    )
    parser.add_argument(
        "--warmup",
        type=int,
        default=1,
        help="Number of discarded warmup rounds per benchmark (default: 1).",
    )
    parser.add_argument(
        "--scale",
        type=float,
        default=1.0,
        help="Multiplier for per-round request counts (default: 1.0).",
    )
    parser.add_argument(
        "--filter",
        type=str,
        default="",
        help="Optional substring filter on benchmark name or category.",
    )
    parser.add_argument(
        "--profile",
        action="store_true",
        help="Run cProfile + pstats Top-15 httpx/ hotspot profiler.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON output.",
    )
    args = parser.parse_args(argv)

    if args.rounds < 1:
        parser.error("--rounds must be at least 1.")
    if args.warmup < 1:
        parser.error("--warmup must be at least 1.")
    if args.scale <= 0:
        parser.error("--scale must be positive.")

    with _run_bench_server() as server:
        metadata: dict[str, typing.Any] = {
            "python_version": platform.python_version(),
            "platform": platform.platform(),
            "httpx_version": httpx.__version__,
            "warmup": args.warmup,
            "rounds": args.rounds,
            "scale": args.scale,
            "large_payload_bytes": LARGE_PAYLOAD_BYTES,
            "large_gzip_wire_bytes": server.large_gzip_wire_bytes,
            "upload_file_bytes": UPLOAD_FILE_BYTES,
            "timestamp_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        }

        if args.profile:
            reports = _run_profiles(server, scale=args.scale)
            if args.as_json:
                print(
                    json.dumps(
                        {
                            "metadata": metadata,
                            "profiles": [dataclasses.asdict(r) for r in reports],
                        },
                        indent=2,
                    )
                )
            else:
                print(format_profile_reports(reports, metadata))
            return 0

        specs = build_e2e_benchmarks()
        if args.filter:
            needle = args.filter.lower()
            specs = [
                s
                for s in specs
                if needle in s.name.lower() or needle in s.category.lower()
            ]

        results = [
            run_e2e_benchmark(
                spec,
                server,
                warmup=args.warmup,
                rounds=args.rounds,
                scale=args.scale,
            )
            for spec in specs
        ]

        if args.as_json:
            print(
                json.dumps(
                    {
                        "metadata": metadata,
                        "benchmarks": [dataclasses.asdict(r) for r in results],
                    },
                    indent=2,
                )
            )
        else:
            print(format_benchmark_table(results, metadata))

    return 0


if __name__ == "__main__":
    sys.exit(main())
