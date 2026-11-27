from __future__ import annotations

import argparse
import asyncio
import cProfile
import dataclasses
import datetime
import gc
import json
import os
import pathlib
import platform
import sys
import time
import types
import typing

import httpx

try:
    from benchmarks.lab import bench_e2e_loopback as _e2e
except ModuleNotFoundError:
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))
    from benchmarks.lab import bench_e2e_loopback as _e2e


LARGE_PAYLOAD_BYTES: int = _e2e.LARGE_PAYLOAD_BYTES

LAYERS: tuple[str, ...] = (
    "httpx",
    "httpcore",
    "anyio (+sniffio)",
    "h11",
    "asyncio / OS socket",
    "stdlib / other",
)


@dataclasses.dataclass(frozen=True)
class LayerStats:
    layer: str
    self_ms: float
    self_pct: float
    calls: int
    calls_per_chunk: float


@dataclasses.dataclass(frozen=True)
class AsyncChunkCounters:
    requests: int
    total_chunks: int
    chunks_per_req: float
    avg_chunk_bytes: float
    backend_reads: int
    backend_reads_per_chunk: float
    anyio_receives: int
    anyio_receives_per_chunk: float
    loop_run_once: int
    loop_run_once_per_chunk: float
    futures_created: int
    futures_created_per_chunk: float
    timer_handles: int
    timer_handles_per_chunk: float
    cancel_scopes_entered: int
    cancel_scopes_per_chunk: float


@dataclasses.dataclass(frozen=True)
class DiagnosticReport:
    requests: int
    payload_bytes_per_req: int
    sync_wall_ms: float
    sync_mb_per_sec: float
    sync_chunks: int
    async_wall_ms: float
    async_mb_per_sec: float
    async_chunks: int
    async_vs_sync_ratio: float
    sync_layers: list[LayerStats]
    async_layers: list[LayerStats]
    async_counters: AsyncChunkCounters


def _classify_layer(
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
                "select.",
                "_overlapped.",
                "_asyncio.",
                "wsarecv",
                "wsasend",
                "getqueuedcompletionstatus",
            )
        ):
            return "asyncio / OS socket"
        return "stdlib / other"

    abs_norm = os.path.normcase(os.path.abspath(code.co_filename))
    if abs_norm.startswith(httpx_prefix_norm):
        return "httpx"

    posix = abs_norm.replace("\\", "/")
    if "/httpcore/" in posix:
        return "httpcore"
    if "/anyio/" in posix or "/sniffio/" in posix:
        return "anyio (+sniffio)"
    if "/h11/" in posix:
        return "h11"
    if "/asyncio/" in posix or posix.endswith(
        ("/socket.py", "/selectors.py", "/ssl.py")
    ):
        return "asyncio / OS socket"
    return "stdlib / other"


def _summarize_layers(
    profiler: cProfile.Profile,
    *,
    total_chunks: int,
    httpx_prefix_norm: str,
) -> list[LayerStats]:
    layer_time_s: dict[str, float] = {layer: 0.0 for layer in LAYERS}
    layer_calls: dict[str, int] = {layer: 0 for layer in LAYERS}
    total_s = 0.0

    for stat in profiler.getstats():
        layer = _classify_layer(stat.code, httpx_prefix_norm=httpx_prefix_norm)
        layer_time_s[layer] += stat.inlinetime
        layer_calls[layer] += stat.callcount
        total_s += stat.inlinetime

    denom_chunks = max(total_chunks, 1)
    return [
        LayerStats(
            layer=layer,
            self_ms=round(layer_time_s[layer] * 1_000.0, 3),
            self_pct=(
                round((layer_time_s[layer] / total_s) * 100.0, 1)
                if total_s > 0.0
                else 0.0
            ),
            calls=layer_calls[layer],
            calls_per_chunk=round(layer_calls[layer] / denom_chunks, 2),
        )
        for layer in LAYERS
    ]


def _extract_async_counters(
    profiler: cProfile.Profile,
    *,
    requests: int,
    total_chunks: int,
    httpx_prefix_norm: str,
) -> AsyncChunkCounters:
    backend_reads = 0
    anyio_receives = 0
    loop_run_once = 0
    futures_created = 0
    timer_handles = 0
    cancel_scopes_entered = 0

    for stat in profiler.getstats():
        code = stat.code
        if not isinstance(code, types.CodeType):
            desc = code.lower()
            if "create_future" in desc:
                futures_created += stat.callcount
            continue

        abs_norm = os.path.normcase(os.path.abspath(code.co_filename))
        posix = abs_norm.replace("\\", "/")
        qual = code.co_qualname

        if (
            "/httpcore/_backends/" in posix or abs_norm.startswith(httpx_prefix_norm)
        ) and (qual.endswith(".read") and "Stream" in qual):
            backend_reads += stat.callcount
        if "/anyio/" in posix and qual.endswith("SocketStream.receive"):
            anyio_receives += stat.callcount
        if "/anyio/" in posix and qual.endswith("CancelScope.__enter__"):
            cancel_scopes_entered += stat.callcount
        if "/asyncio/" in posix:
            if qual.endswith("BaseEventLoop._run_once"):
                loop_run_once += stat.callcount
            elif qual.endswith("BaseEventLoop.create_future"):
                futures_created += stat.callcount
            elif qual.endswith("TimerHandle.__init__"):
                timer_handles += stat.callcount

    denom_chunks = max(total_chunks, 1)
    total_bytes = LARGE_PAYLOAD_BYTES * requests
    return AsyncChunkCounters(
        requests=requests,
        total_chunks=total_chunks,
        chunks_per_req=round(total_chunks / max(requests, 1), 2),
        avg_chunk_bytes=round(total_bytes / denom_chunks, 1),
        backend_reads=backend_reads,
        backend_reads_per_chunk=round(backend_reads / denom_chunks, 2),
        anyio_receives=anyio_receives,
        anyio_receives_per_chunk=round(anyio_receives / denom_chunks, 2),
        loop_run_once=loop_run_once,
        loop_run_once_per_chunk=round(loop_run_once / denom_chunks, 2),
        futures_created=futures_created,
        futures_created_per_chunk=round(futures_created / denom_chunks, 2),
        timer_handles=timer_handles,
        timer_handles_per_chunk=round(timer_handles / denom_chunks, 2),
        cancel_scopes_entered=cancel_scopes_entered,
        cancel_scopes_per_chunk=round(cancel_scopes_entered / denom_chunks, 2),
    )


def _measure_sync_download(
    server: _e2e._LoopbackBenchServer,
    *,
    warmup: int,
    reqs: int,
    profile: bool,
) -> tuple[float, int, cProfile.Profile | None]:
    limits = httpx.Limits(max_connections=1, max_keepalive_connections=1)
    with httpx.Client(
        base_url=server.base_url, limits=limits, trust_env=False
    ) as client:
        for _ in range(warmup):
            with client.stream("GET", "/large-plain") as w:
                w.read()
        gc.collect()
        pr = cProfile.Profile() if profile else None
        chunks = 0
        t0 = time.perf_counter_ns()
        if pr is not None:
            pr.enable()
        for _ in range(reqs):
            with client.stream("GET", "/large-plain") as resp:
                if resp.status_code != 200:
                    raise AssertionError(f"Unexpected status: {resp.status_code}")
                total = 0
                for chunk in resp.iter_bytes():
                    chunks += 1
                    total += len(chunk)
                if total != LARGE_PAYLOAD_BYTES:
                    raise AssertionError(f"Expected {LARGE_PAYLOAD_BYTES}, got {total}")
        if pr is not None:
            pr.disable()
        wall_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
    return wall_ms, chunks, pr


def _measure_async_download(
    server: _e2e._LoopbackBenchServer,
    *,
    warmup: int,
    reqs: int,
    profile: bool,
    backend: str = "default",
) -> tuple[float, int, cProfile.Profile | None]:
    async def _run() -> tuple[float, int, cProfile.Profile | None]:
        limits = httpx.Limits(max_connections=1, max_keepalive_connections=1)
        transport = _e2e.make_async_transport(backend, limits=limits)
        async with httpx.AsyncClient(
            transport=transport, base_url=server.base_url, trust_env=False
        ) as client:
            for _ in range(warmup):
                async with client.stream("GET", "/large-plain") as w:
                    await w.aread()
            gc.collect()
            pr = cProfile.Profile() if profile else None
            chunks = 0
            t0 = time.perf_counter_ns()
            if pr is not None:
                pr.enable()
            for _ in range(reqs):
                async with client.stream("GET", "/large-plain") as resp:
                    if resp.status_code != 200:
                        raise AssertionError(f"Unexpected status: {resp.status_code}")
                    total = 0
                    async for chunk in resp.aiter_bytes():
                        chunks += 1
                        total += len(chunk)
                    if total != LARGE_PAYLOAD_BYTES:
                        raise AssertionError(
                            f"Expected {LARGE_PAYLOAD_BYTES}, got {total}"
                        )
            if pr is not None:
                pr.disable()
            wall_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
        return wall_ms, chunks, pr

    return asyncio.run(_run())


def run_diagnostic(
    *, reqs: int, warmup: int, backend: str = "default"
) -> DiagnosticReport:
    httpx_dir_norm = os.path.normcase(os.path.dirname(os.path.abspath(httpx.__file__)))
    httpx_prefix_norm = httpx_dir_norm + os.sep

    with _e2e._run_bench_server() as server:
        # 1. Unprofiled wall time & throughput (zero cProfile overhead)
        sync_wall_ms, sync_chunks, _ = _measure_sync_download(
            server, warmup=warmup, reqs=reqs, profile=False
        )
        async_wall_ms, async_chunks, _ = _measure_async_download(
            server, warmup=warmup, reqs=reqs, profile=False, backend=backend
        )

        # 2. Profiled runs for 6-layer attribution & per-chunk async counters
        _, sync_prof_chunks, sync_pr = _measure_sync_download(
            server, warmup=1, reqs=reqs, profile=True
        )
        _, async_prof_chunks, async_pr = _measure_async_download(
            server, warmup=1, reqs=reqs, profile=True, backend=backend
        )

    assert sync_pr is not None and async_pr is not None
    total_mb = (LARGE_PAYLOAD_BYTES * reqs) / 1_000_000.0
    sync_mb_s = total_mb / (sync_wall_ms / 1_000.0) if sync_wall_ms > 0.0 else 0.0
    async_mb_s = total_mb / (async_wall_ms / 1_000.0) if async_wall_ms > 0.0 else 0.0
    ratio = async_wall_ms / sync_wall_ms if sync_wall_ms > 0.0 else 0.0

    sync_layers = _summarize_layers(
        sync_pr, total_chunks=sync_prof_chunks, httpx_prefix_norm=httpx_prefix_norm
    )
    async_layers = _summarize_layers(
        async_pr, total_chunks=async_prof_chunks, httpx_prefix_norm=httpx_prefix_norm
    )
    async_counters = _extract_async_counters(
        async_pr,
        requests=reqs,
        total_chunks=async_prof_chunks,
        httpx_prefix_norm=httpx_prefix_norm,
    )

    return DiagnosticReport(
        requests=reqs,
        payload_bytes_per_req=LARGE_PAYLOAD_BYTES,
        sync_wall_ms=round(sync_wall_ms, 2),
        sync_mb_per_sec=round(sync_mb_s, 1),
        sync_chunks=sync_chunks,
        async_wall_ms=round(async_wall_ms, 2),
        async_mb_per_sec=round(async_mb_s, 1),
        async_chunks=async_chunks,
        async_vs_sync_ratio=round(ratio, 2),
        sync_layers=sync_layers,
        async_layers=async_layers,
        async_counters=async_counters,
    )


def format_report(report: DiagnosticReport, metadata: dict[str, typing.Any]) -> str:
    c = report.async_counters
    lines = [
        (
            f"## HTTPX Async vs Sync 2 MiB Download Layer Diagnostic "
            f"(Python {metadata['python_version']}, httpx {metadata['httpx_version']}, "
            f"backend={metadata.get('backend', 'default')})"
        ),
        "",
        "### 1. Unprofiled Wall Time & Throughput",
        "",
        "| Mode | Requests | Total MB | Wall (ms) | Throughput (MB/s) | Chunks |",
        "|---|---:|---:|---:|---:|---:|",
        (
            f"| Sync (`Client`) | {report.requests} | "
            f"{(report.payload_bytes_per_req * report.requests) / 1e6:.2f} | "
            f"{report.sync_wall_ms:.2f} | {report.sync_mb_per_sec:.1f} | "
            f"{report.sync_chunks:,} |"
        ),
        (
            f"| Async (`AsyncClient`) | {report.requests} | "
            f"{(report.payload_bytes_per_req * report.requests) / 1e6:.2f} | "
            f"{report.async_wall_ms:.2f} | {report.async_mb_per_sec:.1f} | "
            f"{report.async_chunks:,} |"
        ),
        "",
        f"- **Async / Sync Wall Ratio**: **{report.async_vs_sync_ratio:.2f}x**",
        "",
        "### 2. Exact 6-Layer `cProfile` Attribution",
        "",
        "#### Async (`AsyncClient`)",
        "",
        "| Layer | Self (ms) | Share (%) | Calls | Calls/Chunk |",
        "|---|---:|---:|---:|---:|",
    ]
    for st in report.async_layers:
        lines.append(
            f"| `{st.layer}` | {st.self_ms:.3f} | {st.self_pct:.1f}% | "
            f"{st.calls:,} | {st.calls_per_chunk:.2f} |"
        )
    lines.extend(
        [
            "",
            "#### Sync (`Client`)",
            "",
            "| Layer | Self (ms) | Share (%) | Calls | Calls/Chunk |",
            "|---|---:|---:|---:|---:|",
        ]
    )
    for st in report.sync_layers:
        lines.append(
            f"| `{st.layer}` | {st.self_ms:.3f} | {st.self_pct:.1f}% | "
            f"{st.calls:,} | {st.calls_per_chunk:.2f} |"
        )
    lines.extend(
        [
            "",
            "### 3. Per-Chunk Async Overhead Counters",
            "",
            "| Metric | Total | Per Chunk |",
            "|---|---:|---:|",
            (
                f"| Chunks yielded (`{c.chunks_per_req:.2f}/req`, "
                f"avg `{c.avg_chunk_bytes:,.1f} B`) | {c.total_chunks:,} | 1.00 |"
            ),
            (
                f"| Backend stream `read()` | {c.backend_reads:,} | "
                f"{c.backend_reads_per_chunk:.2f} |"
            ),
            (
                f"| `anyio` `SocketStream.receive()` | {c.anyio_receives:,} | "
                f"{c.anyio_receives_per_chunk:.2f} |"
            ),
            (
                f"| `anyio` `CancelScope.__enter__()` | "
                f"{c.cancel_scopes_entered:,} | {c.cancel_scopes_per_chunk:.2f} |"
            ),
            (
                f"| `asyncio` `_run_once()` turns | {c.loop_run_once:,} | "
                f"{c.loop_run_once_per_chunk:.2f} |"
            ),
            (
                f"| `asyncio.Future` created (`create_future`) | "
                f"{c.futures_created:,} | {c.futures_created_per_chunk:.2f} |"
            ),
            (
                f"| `asyncio.TimerHandle` scheduled | {c.timer_handles:,} | "
                f"{c.timer_handles_per_chunk:.2f} |"
            ),
        ]
    )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Layer-by-layer Async vs Sync 2 MiB download diagnostic "
            "(wall throughput, 6-layer cProfile attribution, per-chunk async counters)."
        )
    )
    parser.add_argument(
        "--reqs",
        type=int,
        default=20,
        help="Number of 2 MiB downloads per mode (default: 20).",
    )
    parser.add_argument(
        "--warmup",
        type=int,
        default=2,
        help="Number of warmup downloads before timing (default: 2).",
    )
    parser.add_argument(
        "--backend",
        choices=("default", "asyncio"),
        default="default",
        help="Async network backend: 'default' (httpcore) or 'asyncio' (opt-in).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON output.",
    )
    args = parser.parse_args(argv)

    if args.reqs < 1:
        parser.error("--reqs must be at least 1.")
    if args.warmup < 1:
        parser.error("--warmup must be at least 1.")

    metadata: dict[str, typing.Any] = {
        "python_version": platform.python_version(),
        "platform": platform.platform(),
        "httpx_version": httpx.__version__,
        "backend": args.backend,
        "reqs": args.reqs,
        "warmup": args.warmup,
        "timestamp_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }

    report = run_diagnostic(reqs=args.reqs, warmup=args.warmup, backend=args.backend)
    if args.as_json:
        print(
            json.dumps(
                {
                    "metadata": metadata,
                    "diagnostic": dataclasses.asdict(report),
                },
                indent=2,
            )
        )
    else:
        print(format_report(report, metadata))

    return 0


if __name__ == "__main__":
    sys.exit(main())
