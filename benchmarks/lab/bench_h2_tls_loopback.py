"""Paired A/B TLS 1.3 + HTTP/2 & HTTP/1.1 loopback benchmark for HTTPX.

Compares ``default`` (httpcore AnyIOBackend) vs opt-in ``asyncio``
(``_AutoAsyncNetworkBackend``) in the SAME process using paired alternating
rounds to eliminate host CPU drift and thermal bias.

100% local (``127.0.0.1:0`` ephemeral port, ``trustme`` TLS 1.3 cert,
``trust_env=False``, strict ``finally:`` teardown, zero external traffic).

Usage:
    python benchmarks/lab/bench_h2_tls_loopback.py
    python benchmarks/lab/bench_h2_tls_loopback.py --rounds 5 --warmup 1
    python benchmarks/lab/bench_h2_tls_loopback.py --scale 0.05 --rounds 1 --json
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import cProfile
import dataclasses
import datetime as dt
import json
import math
import os
import pathlib
import platform
import socket
import socketserver
import ssl
import statistics
import sys
import threading
import time
import types
import typing

import h2.config
import h2.connection
import h2.events
import h2.exceptions
import h2.settings
import trustme

import httpx
from httpx._transports._asyncio_backend import _AutoAsyncNetworkBackend

SMALL_JSON_BODY: bytes = b'{"ok":true,"msg":"hello-h2"}'
LARGE_PAYLOAD_BYTES: int = 2 * 1024 * 1024
H2_MAX_CONCURRENT_STREAMS: int = 128


def _build_large_payload(target_bytes: int = LARGE_PAYLOAD_BYTES) -> bytes:
    """Deterministic varied 2 MiB payload for HTTP/2 streaming downloads."""
    chunks: list[bytes] = []
    state = 0x13579BDF
    total = 0
    idx = 0
    while total < target_bytes:
        state = (state * 1664525 + 1013904223) & 0xFFFFFFFF
        line = (
            f'{{"i":{idx},"k":"{state:08x}",'
            f'"v":"{(state ^ 0xA5A5A5A5):08x}","ok":true}}\n'
        ).encode("ascii")
        chunks.append(line)
        total += len(line)
        idx += 1
    return b"".join(chunks)[:target_bytes]


LARGE_BODY: bytes = _build_large_payload()
SMALL_H11_RESPONSE: bytes = (
    b"HTTP/1.1 200 OK\r\n"
    b"Content-Type: application/json\r\n"
    b"Content-Length: " + str(len(SMALL_JSON_BODY)).encode("ascii") + b"\r\n"
    b"Connection: keep-alive\r\n"
    b"\r\n" + SMALL_JSON_BODY
)


# ---------------------------------------------------------------------------
# Local TLS 1.3 Dual-Protocol Loopback Server (ALPN "h2" + "http/1.1")
# ---------------------------------------------------------------------------


def _serve_h2(conn_sock: ssl.SSLSocket, server: _TlsBenchServer) -> None:
    h2_conn = h2.connection.H2Connection(
        config=h2.config.H2Configuration(client_side=False, header_encoding="utf-8")
    )
    h2_conn.initiate_connection()
    h2_conn.update_settings(
        {h2.settings.SettingCodes.MAX_CONCURRENT_STREAMS: H2_MAX_CONCURRENT_STREAMS}
    )
    conn_sock.sendall(h2_conn.data_to_send())

    pending_streams: dict[int, tuple[bytes, int]] = {}
    small_headers = [
        (":status", "200"),
        ("content-type", "application/json"),
        ("content-length", str(len(SMALL_JSON_BODY))),
    ]
    stream_headers = [
        (":status", "200"),
        ("content-type", "application/octet-stream"),
        ("content-length", str(len(LARGE_BODY))),
    ]

    def _drain_pending() -> None:
        for sid in list(pending_streams):
            data, off = pending_streams[sid]
            while off < len(data) and h2_conn.local_flow_control_window(sid) > 0:
                size = min(
                    h2_conn.local_flow_control_window(sid),
                    h2_conn.max_outbound_frame_size,
                    len(data) - off,
                )
                end = off + size >= len(data)
                h2_conn.send_data(sid, data[off : off + size], end_stream=end)
                off += size
            if off >= len(data):
                del pending_streams[sid]
            else:
                pending_streams[sid] = (data, off)
        out = h2_conn.data_to_send()
        if out:
            conn_sock.sendall(out)

    while not server.stopping:
        raw = conn_sock.recv(65536)
        if not raw:
            return
        events = h2_conn.receive_data(raw)
        for event in events:
            if isinstance(event, h2.events.RequestReceived):
                path = ""
                for k, v in event.headers:
                    if str(k) == ":path":
                        path = str(v)
                        break
                if path == "/stream":
                    h2_conn.send_headers(event.stream_id, stream_headers)
                    pending_streams[event.stream_id] = (LARGE_BODY, 0)
                else:
                    h2_conn.send_headers(event.stream_id, small_headers)
                    pending_streams[event.stream_id] = (SMALL_JSON_BODY, 0)
            elif isinstance(event, h2.events.StreamReset):
                pending_streams.pop(event.stream_id, None)
            elif isinstance(event, h2.events.ConnectionTerminated):
                return
        _drain_pending()


def _serve_h11(conn_sock: ssl.SSLSocket, server: _TlsBenchServer) -> None:
    buf = b""
    while not server.stopping:
        chunk = conn_sock.recv(65536)
        if not chunk:
            return
        buf += chunk
        while True:
            end_idx = buf.find(b"\r\n\r\n")
            if end_idx == -1:
                break
            buf = buf[end_idx + 4 :]
            conn_sock.sendall(SMALL_H11_RESPONSE)


class _BenchHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        server = self.server
        assert isinstance(server, _TlsBenchServer)
        raw_sock = self.request
        assert isinstance(raw_sock, socket.socket)
        raw_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

        active_sock: socket.socket = raw_sock
        conn_sock: ssl.SSLSocket | None = None
        server.register_socket(active_sock)
        try:
            conn_sock = server.ssl_context.wrap_socket(raw_sock, server_side=True)
            server.swap_socket(raw_sock, conn_sock)
            active_sock = conn_sock
            tls_ver = conn_sock.version() or "unknown"
            alpn = conn_sock.selected_alpn_protocol() or "http/1.1"
            server.record_handshake(tls_ver, alpn)
            if alpn == "h2":
                _serve_h2(conn_sock, server)
            else:
                _serve_h11(conn_sock, server)
        except (OSError, h2.exceptions.ProtocolError):
            return
        finally:
            if conn_sock is not None:
                with contextlib.suppress(OSError):
                    conn_sock.close()
            server.unregister_socket(active_sock)


class _TlsBenchServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, *, ssl_context: ssl.SSLContext) -> None:
        self.ssl_context = ssl_context
        self.stopping = False
        self._lock = threading.Lock()
        self._open_sockets: set[socket.socket] = set()
        self._tls_versions: set[str] = set()
        self._alpn_protocols: set[str] = set()
        self._total_accepted = 0
        super().__init__(("127.0.0.1", 0), _BenchHandler)
        self.port: int = self.server_address[1]
        self.base_url: str = f"https://127.0.0.1:{self.port}"
        self._thread = threading.Thread(
            target=self.serve_forever,
            kwargs={"poll_interval": 0.01},
            name="httpx-bench-h2-tls",
            daemon=True,
        )

    def register_socket(self, sock: socket.socket) -> None:
        with self._lock:
            self._open_sockets.add(sock)
            self._total_accepted += 1

    def swap_socket(self, old: socket.socket, new: socket.socket) -> None:
        with self._lock:
            self._open_sockets.discard(old)
            self._open_sockets.add(new)

    def unregister_socket(self, sock: socket.socket) -> None:
        with self._lock:
            self._open_sockets.discard(sock)

    def record_handshake(self, tls_version: str, alpn: str) -> None:
        with self._lock:
            self._tls_versions.add(tls_version)
            self._alpn_protocols.add(alpn)

    @property
    def tls_versions(self) -> list[str]:
        with self._lock:
            return sorted(self._tls_versions)

    @property
    def alpn_protocols(self) -> list[str]:
        with self._lock:
            return sorted(self._alpn_protocols)

    @property
    def total_accepted(self) -> int:
        with self._lock:
            return self._total_accepted

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self.stopping = True
        with self._lock:
            sockets = list(self._open_sockets)
        for sock in sockets:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
            with contextlib.suppress(OSError):
                sock.close()
        self.shutdown()
        self.server_close()
        self._thread.join(timeout=5.0)


@contextlib.contextmanager
def _tls_bench_env() -> typing.Iterator[tuple[_TlsBenchServer, ssl.SSLContext]]:
    ca = trustme.CA()
    cert = ca.issue_cert("127.0.0.1", "localhost")

    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    cert.configure_cert(server_ctx)
    server_ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    server_ctx.set_alpn_protocols(["h2", "http/1.1"])

    client_ctx = ssl.create_default_context()
    ca.configure_trust(client_ctx)
    client_ctx.minimum_version = ssl.TLSVersion.TLSv1_3

    server = _TlsBenchServer(ssl_context=server_ctx)
    server.start()
    try:
        yield server, client_ctx
    finally:
        server.stop()


# ---------------------------------------------------------------------------
# Data Models & Statistics
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class BackendStats:
    backend: str
    median_us: float
    p95_us: float
    min_us: float
    max_us: float
    req_per_sec: float
    mb_per_sec: float | None
    round_us: list[float]


@dataclasses.dataclass(frozen=True)
class PairedScenarioResult:
    scenario: str
    protocol: str
    concurrency: int
    rounds: int
    requests_per_round: int
    bytes_per_request: int
    default: BackendStats
    asyncio: BackendStats
    speedup: float
    delta_pct: float


def _percentile(values: list[float], pct: float) -> float:
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    k = (len(ordered) - 1) * (pct / 100.0)
    lo = math.floor(k)
    hi = math.ceil(k)
    if lo == hi:
        return ordered[lo]
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (k - lo)


def _summarize(
    backend: str,
    round_us: list[float],
    bytes_per_request: int,
) -> BackendStats:
    med = statistics.median(round_us)
    p95 = _percentile(round_us, 95.0)
    req_s = 1_000_000.0 / med if med > 0 else 0.0
    mb_s = (
        (bytes_per_request * req_s) / (1024.0 * 1024.0)
        if bytes_per_request > 0
        else None
    )
    return BackendStats(
        backend=backend,
        median_us=round(med, 2),
        p95_us=round(p95, 2),
        min_us=round(min(round_us), 2),
        max_us=round(max(round_us), 2),
        req_per_sec=round(req_s, 1),
        mb_per_sec=round(mb_s, 1) if mb_s is not None else None,
        round_us=[round(x, 2) for x in round_us],
    )


# ---------------------------------------------------------------------------
# Workload Runners
# ---------------------------------------------------------------------------


def _make_client(
    *,
    backend: str,
    client_ctx: ssl.SSLContext,
    http2: bool,
    limits: httpx.Limits,
) -> httpx.AsyncClient:
    if backend == "asyncio":
        transport = httpx.AsyncHTTPTransport(
            verify=client_ctx,
            http2=http2,
            limits=limits,
            trust_env=False,
            network_backend=_AutoAsyncNetworkBackend(),
        )
    else:
        transport = httpx.AsyncHTTPTransport(
            verify=client_ctx,
            http2=http2,
            limits=limits,
            trust_env=False,
        )
    return httpx.AsyncClient(
        transport=transport,
        trust_env=False,
        timeout=httpx.Timeout(30.0),
    )


async def _run_h2_multiplex_small(
    client: httpx.AsyncClient,
    url: str,
    requests_per_round: int,
    concurrency: int,
) -> None:
    sem = asyncio.Semaphore(concurrency)

    async def _one() -> None:
        async with sem:
            resp = await client.get(url)
            if resp.status_code != 200 or resp.http_version != "HTTP/2":
                raise RuntimeError(
                    f"Unexpected H2 response: {resp.status_code} {resp.http_version}"
                )

    await asyncio.gather(*(_one() for _ in range(requests_per_round)))


async def _run_h2_stream_2mb(
    client: httpx.AsyncClient,
    url: str,
    requests_per_round: int,
) -> None:
    for _ in range(requests_per_round):
        total = 0
        async with client.stream("GET", url) as resp:
            if resp.status_code != 200 or resp.http_version != "HTTP/2":
                raise RuntimeError(
                    f"Unexpected H2 stream: {resp.status_code} {resp.http_version}"
                )
            async for chunk in resp.aiter_bytes():
                total += len(chunk)
        if total != LARGE_PAYLOAD_BYTES:
            raise RuntimeError(f"Expected {LARGE_PAYLOAD_BYTES} bytes, got {total}")


async def _run_h1_keepalive_small(
    client: httpx.AsyncClient,
    url: str,
    requests_per_round: int,
) -> None:
    for _ in range(requests_per_round):
        resp = await client.get(url)
        if resp.status_code != 200 or resp.http_version != "HTTP/1.1":
            raise RuntimeError(
                f"Unexpected H1.1 response: {resp.status_code} {resp.http_version}"
            )


@dataclasses.dataclass(frozen=True)
class ProfileLayer:
    layer: str
    self_ms: float
    share_pct: float
    calls: int


@dataclasses.dataclass(frozen=True)
class ProfileHotspot:
    layer: str
    func: str
    calls: int
    self_ms: float
    total_ms: float
    share_pct: float


@dataclasses.dataclass(frozen=True)
class ScenarioProfile:
    scenario: str
    backend: str
    total_cpu_ms: float
    layers: list[ProfileLayer]
    top_hotspots: list[ProfileHotspot]


_LAYER_ORDER: tuple[str, ...] = (
    "httpx",
    "httpcore",
    "h2 (+hpack/hyperframe)",
    "anyio (+sniffio)",
    "asyncio / TLS / OS socket",
    "stdlib / other",
)


def _classify_profile_layer(
    code: types.CodeType | str,
    *,
    httpx_prefix_norm: str,
) -> str:
    if not isinstance(code, types.CodeType):
        desc = code.lower()
        if any(
            tok in desc
            for tok in (
                "_socket.",
                "socket.",
                "_ssl.",
                "ssl.",
                "select.",
                "_overlapped.",
                "_asyncio.",
                "wsarecv",
                "wsasend",
                "getqueuedcompletionstatus",
            )
        ):
            return "asyncio / TLS / OS socket"
        return "stdlib / other"

    if code.co_filename.startswith("<"):
        return "stdlib / other"
    abs_norm = os.path.normcase(os.path.abspath(code.co_filename))
    if abs_norm.startswith(httpx_prefix_norm):
        return "httpx"

    posix = abs_norm.replace("\\", "/")
    if "/httpcore/" in posix:
        return "httpcore"
    if "/h2/" in posix or "/hpack/" in posix or "/hyperframe/" in posix:
        return "h2 (+hpack/hyperframe)"
    if "/anyio/" in posix or "/sniffio/" in posix:
        return "anyio (+sniffio)"
    if "/asyncio/" in posix or posix.endswith(
        ("/ssl.py", "/socket.py", "/selectors.py")
    ):
        return "asyncio / TLS / OS socket"
    return "stdlib / other"


def _format_code_name(code: types.CodeType | str) -> str:
    if isinstance(code, types.CodeType):
        fname = pathlib.Path(code.co_filename).name
        qual = getattr(code, "co_qualname", code.co_name)
        return f"{fname}:{code.co_firstlineno}({qual})"
    return str(code)


def _extract_profile(
    profiler: cProfile.Profile,
    *,
    scenario: str,
    backend: str,
    top_n: int = 12,
) -> ScenarioProfile:
    httpx_prefix_norm = (
        os.path.normcase(
            os.path.abspath(str(pathlib.Path(httpx.__file__).resolve().parent))
        )
        + os.sep
    )
    layer_self: dict[str, float] = {k: 0.0 for k in _LAYER_ORDER}
    layer_calls: dict[str, int] = {k: 0 for k in _LAYER_ORDER}
    hotspots_raw: list[tuple[float, str, str, int, float]] = []

    total_self = 0.0
    for entry in profiler.getstats():
        self_s = float(entry.inlinetime)
        total_s = float(entry.totaltime)
        calls = int(entry.callcount)
        layer = _classify_profile_layer(entry.code, httpx_prefix_norm=httpx_prefix_norm)
        layer_self[layer] += self_s
        layer_calls[layer] += calls
        total_self += self_s
        hotspots_raw.append(
            (self_s, layer, _format_code_name(entry.code), calls, total_s)
        )

    denom = total_self if total_self > 0 else 1.0
    layers = [
        ProfileLayer(
            layer=layer,
            self_ms=round(layer_self[layer] * 1000.0, 3),
            share_pct=round((layer_self[layer] / denom) * 100.0, 1),
            calls=layer_calls[layer],
        )
        for layer in _LAYER_ORDER
    ]
    hotspots_raw.sort(key=lambda item: item[0], reverse=True)
    top_hotspots = [
        ProfileHotspot(
            layer=layer,
            func=func,
            calls=calls,
            self_ms=round(self_s * 1000.0, 3),
            total_ms=round(tot_s * 1000.0, 3),
            share_pct=round((self_s / denom) * 100.0, 1),
        )
        for self_s, layer, func, calls, tot_s in hotspots_raw[:top_n]
    ]
    return ScenarioProfile(
        scenario=scenario,
        backend=backend,
        total_cpu_ms=round(total_self * 1000.0, 3),
        layers=layers,
        top_hotspots=top_hotspots,
    )


async def _run_paired_scenario(
    *,
    scenario: str,
    protocol: str,
    http2: bool,
    concurrency: int,
    requests_per_round: int,
    bytes_per_request: int,
    rounds: int,
    warmup: int,
    enable_profile: bool,
    client_ctx: ssl.SSLContext,
    runner: typing.Callable[[httpx.AsyncClient], typing.Awaitable[None]],
) -> tuple[PairedScenarioResult, list[ScenarioProfile]]:
    limits = httpx.Limits(
        max_connections=1,
        max_keepalive_connections=1,
    )
    default_client = _make_client(
        backend="default", client_ctx=client_ctx, http2=http2, limits=limits
    )
    asyncio_client = _make_client(
        backend="asyncio", client_ctx=client_ctx, http2=http2, limits=limits
    )
    clients = {"default": default_client, "asyncio": asyncio_client}

    default_samples: list[float] = []
    asyncio_samples: list[float] = []
    profiles: list[ScenarioProfile] = []

    try:
        # Warm up both persistent TLS 1.3 connections cleanly before timing.
        for _ in range(warmup):
            await runner(default_client)
            await runner(asyncio_client)

        # Paired alternating rounds to cancel host CPU frequency / thermal drift.
        for r in range(rounds):
            order = ("default", "asyncio") if r % 2 == 0 else ("asyncio", "default")
            for name in order:
                t0 = time.perf_counter()
                await runner(clients[name])
                dt_us = ((time.perf_counter() - t0) * 1_000_000.0) / requests_per_round
                if name == "default":
                    default_samples.append(dt_us)
                else:
                    asyncio_samples.append(dt_us)

        if enable_profile:
            for name in ("default", "asyncio"):
                prof = cProfile.Profile()
                prof.enable()
                try:
                    await runner(clients[name])
                finally:
                    prof.disable()
                profiles.append(_extract_profile(prof, scenario=scenario, backend=name))
    finally:
        try:
            await default_client.aclose()
        finally:
            await asyncio_client.aclose()

    def_stats = _summarize("default", default_samples, bytes_per_request)
    aio_stats = _summarize("asyncio", asyncio_samples, bytes_per_request)
    speedup = (
        def_stats.median_us / aio_stats.median_us if aio_stats.median_us > 0 else 0.0
    )
    delta_pct = (
        ((aio_stats.median_us - def_stats.median_us) / def_stats.median_us) * 100.0
        if def_stats.median_us > 0
        else 0.0
    )
    return (
        PairedScenarioResult(
            scenario=scenario,
            protocol=protocol,
            concurrency=concurrency,
            rounds=rounds,
            requests_per_round=requests_per_round,
            bytes_per_request=bytes_per_request,
            default=def_stats,
            asyncio=aio_stats,
            speedup=round(speedup, 3),
            delta_pct=round(delta_pct, 2),
        ),
        profiles,
    )


async def _run_all(
    *,
    rounds: int,
    warmup: int,
    scale: float,
    scenario_filter: str | None,
    enable_profile: bool,
) -> dict[str, typing.Any]:
    h2_mux_reqs = max(4, int(round(256 * scale)))
    h2_mux_conc = min(32, h2_mux_reqs)
    h2_stream_reqs = max(1, int(round(8 * scale)))
    h1_ka_reqs = max(4, int(round(256 * scale)))

    with _tls_bench_env() as (server, client_ctx):
        specs: list[
            tuple[
                str,
                str,
                bool,
                int,
                int,
                int,
                typing.Callable[[httpx.AsyncClient], typing.Awaitable[None]],
            ]
        ] = [
            (
                "tls_h2_multiplex_small",
                "TLS 1.3 + HTTP/2",
                True,
                h2_mux_conc,
                h2_mux_reqs,
                0,
                lambda c: _run_h2_multiplex_small(
                    c, f"{server.base_url}/small", h2_mux_reqs, h2_mux_conc
                ),
            ),
            (
                "tls_h2_stream_2mb",
                "TLS 1.3 + HTTP/2",
                True,
                1,
                h2_stream_reqs,
                LARGE_PAYLOAD_BYTES,
                lambda c: _run_h2_stream_2mb(
                    c, f"{server.base_url}/stream", h2_stream_reqs
                ),
            ),
            (
                "tls_h1_keepalive_small",
                "TLS 1.3 + HTTP/1.1",
                False,
                1,
                h1_ka_reqs,
                0,
                lambda c: _run_h1_keepalive_small(
                    c, f"{server.base_url}/small", h1_ka_reqs
                ),
            ),
        ]

        results: list[PairedScenarioResult] = []
        profiles: list[ScenarioProfile] = []
        for name, proto, use_h2, conc, reqs, bpr, runner in specs:
            if scenario_filter and scenario_filter not in name:
                continue
            res, scen_profiles = await _run_paired_scenario(
                scenario=name,
                protocol=proto,
                http2=use_h2,
                concurrency=conc,
                requests_per_round=reqs,
                bytes_per_request=bpr,
                rounds=rounds,
                warmup=warmup,
                enable_profile=enable_profile,
                client_ctx=client_ctx,
                runner=runner,
            )
            results.append(res)
            profiles.extend(scen_profiles)

        metadata = {
            "python_version": platform.python_version(),
            "platform": platform.platform(),
            "httpx_version": httpx.__version__,
            "openssl_version": ssl.OPENSSL_VERSION,
            "tls_versions_observed": server.tls_versions,
            "alpn_protocols_observed": server.alpn_protocols,
            "total_server_connections": server.total_accepted,
            "pairing": "alternating_same_process",
            "rounds": rounds,
            "warmup": warmup,
            "scale": scale,
            "profiled": enable_profile,
            "large_payload_bytes": LARGE_PAYLOAD_BYTES,
            "timestamp_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        }

    payload: dict[str, typing.Any] = {
        "metadata": metadata,
        "results": [dataclasses.asdict(r) for r in results],
    }
    if profiles:
        payload["profiles"] = [dataclasses.asdict(p) for p in profiles]
    return payload


def _format_markdown(report: dict[str, typing.Any]) -> str:
    meta = report["metadata"]
    lines = [
        (
            "## HTTPX TLS 1.3 + HTTP/2 & HTTP/1.1 Paired A/B Benchmark "
            f"(Python {meta['python_version']}, httpx {meta['httpx_version']}, "
            f"TLS={','.join(meta['tls_versions_observed'])})"
        ),
        "",
        (
            f"- OpenSSL: `{meta['openssl_version']}` | "
            f"ALPN observed: `{', '.join(meta['alpn_protocols_observed'])}` | "
            f"Rounds: `{meta['rounds']}` (alternating `default`/`asyncio`), "
            f"Warmup: `{meta['warmup']}`, Scale: `{meta['scale']}`"
        ),
        "",
        (
            "| Scenario | Protocol | Reqs/Rnd (Conc) | "
            "Default Med (us) | AsyncIO Med (us) | "
            "Default Rate | AsyncIO Rate | Speedup | Delta |"
        ),
        "|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for item in report["results"]:
        d = item["default"]
        a = item["asyncio"]
        if d["mb_per_sec"] is not None and a["mb_per_sec"] is not None:
            d_rate = f"{d['mb_per_sec']:.1f} MB/s"
            a_rate = f"{a['mb_per_sec']:.1f} MB/s"
        else:
            d_rate = f"{d['req_per_sec']:,.1f} req/s"
            a_rate = f"{a['req_per_sec']:,.1f} req/s"
        sign = "+" if item["delta_pct"] > 0 else ""
        lines.append(
            f"| `{item['scenario']}` | {item['protocol']} | "
            f"{item['requests_per_round']} ({item['concurrency']}) | "
            f"{d['median_us']:,.2f} | {a['median_us']:,.2f} | "
            f"{d_rate} | {a_rate} | "
            f"**{item['speedup']:.2f}x** | {sign}{item['delta_pct']:.1f}% |"
        )

    for prof in report.get("profiles", []):
        lines.extend(
            [
                "",
                (
                    f"### Profile: `{prof['scenario']}` (`backend={prof['backend']}`, "
                    f"total CPU `{prof['total_cpu_ms']:.2f} ms`)"
                ),
                "",
                "| Layer | Self (ms) | Share (%) | Calls |",
                "|---|---:|---:|---:|",
            ]
        )
        for layer in prof["layers"]:
            lines.append(
                f"| `{layer['layer']}` | {layer['self_ms']:.3f} | "
                f"{layer['share_pct']:.1f}% | {layer['calls']:,} |"
            )
        lines.extend(
            [
                "",
                "| Top Hotspot | Layer | Calls | Self (ms) | Total (ms) | Share (%) |",
                "|---|---|---:|---:|---:|---:|",
            ]
        )
        for hs in prof["top_hotspots"]:
            lines.append(
                f"| `{hs['func']}` | `{hs['layer']}` | {hs['calls']:,} | "
                f"{hs['self_ms']:.3f} | {hs['total_ms']:.3f} | {hs['share_pct']:.1f}% |"
            )
    return "\n".join(lines)


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Paired A/B TLS 1.3 + HTTP/2 & HTTP/1.1 loopback benchmark."
    )
    parser.add_argument(
        "--rounds",
        type=int,
        default=5,
        help="Paired alternating measurement rounds per scenario (default: 5).",
    )
    parser.add_argument(
        "--warmup",
        type=int,
        default=1,
        help="Warmup iterations per backend before measurement (default: 1).",
    )
    parser.add_argument(
        "--scale",
        type=float,
        default=1.0,
        help="Workload scale factor (default: 1.0; e.g. 0.05 for quick smoke).",
    )
    parser.add_argument(
        "--filter",
        type=str,
        default=None,
        help="Optional substring filter on scenario name.",
    )
    parser.add_argument(
        "--profile",
        action="store_true",
        help="Collect 6-layer cProfile + Top-12 hotspot attribution per backend.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit structured JSON output.",
    )
    parser.add_argument(
        "--output",
        type=pathlib.Path,
        default=None,
        help="Optional file path to write output.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    report = asyncio.run(
        _run_all(
            rounds=args.rounds,
            warmup=args.warmup,
            scale=args.scale,
            scenario_filter=args.filter,
            enable_profile=args.profile,
        )
    )
    text = json.dumps(report, indent=2) if args.as_json else _format_markdown(report)
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text + "\n", encoding="utf-8")
    sys.stdout.write(text + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
