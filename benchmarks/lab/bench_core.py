from __future__ import annotations

import argparse
import dataclasses
import datetime
import gc
import gzip
import io
import json
import math
import platform
import statistics
import sys
import time
import typing
import zlib

import brotli
import zstandard

import httpx
from httpx._decoders import (
    BrotliDecoder,
    ByteChunker,
    DeflateDecoder,
    GZipDecoder,
    LineDecoder,
    TextChunker,
    ZStandardDecoder,
)
from httpx._multipart import MultipartStream


@dataclasses.dataclass(frozen=True)
class BenchmarkSpec:
    name: str
    category: str
    iterations: int
    run_round: typing.Callable[[int], int]


@dataclasses.dataclass(frozen=True)
class BenchmarkResult:
    name: str
    category: str
    rounds: int
    iterations: int
    median_us: float
    p95_us: float
    min_us: float
    max_us: float
    ops_per_sec: float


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


def _timed_loop(fn: typing.Callable[[], typing.Any]) -> typing.Callable[[int], int]:
    def _runner(iterations: int) -> int:
        start = time.perf_counter_ns()
        for _ in range(iterations):
            fn()
        return time.perf_counter_ns() - start

    return _runner


def _chunk_bytes(data: bytes, size: int) -> list[bytes]:
    return [data[i : i + size] for i in range(0, len(data), size)]


def _chunk_text(data: str, size: int) -> list[str]:
    return [data[i : i + size] for i in range(0, len(data), size)]


def build_benchmarks() -> list[BenchmarkSpec]:
    # ------------------------------------------------------------------
    # URL fixtures
    # ------------------------------------------------------------------
    url_simple = "https://www.example.com/api/v1/users/profile"
    url_query = "https://api.example.com/search?q=httpx&page=2&sort=desc"
    url_params = {"filter": "active", "limit": "50", "cursor": "abc123"}
    url_percent = (
        "https://www.example.com/pa%20th/caf%C3%A9/items%2F42"
        "?q=hello%20world&tag=a%2Bb#sec%201"
    )
    url_idna = "https://müller.example.de/bücher/übersicht?lang=de"
    url_ipv6 = "https://[2001:db8:85a3::8a2e:370:7334]:8443/v1/status?ok=1"
    base_url = httpx.URL("https://api.example.com/v1/projects/42/items?sort=asc")

    # ------------------------------------------------------------------
    # Headers & Request fixtures
    # ------------------------------------------------------------------
    headers_dict: dict[str, str] = {
        "Host": "api.example.com",
        "User-Agent": "python-httpx/bench",
        "Accept": "application/json, text/plain;q=0.9, */*;q=0.8",
        "Accept-Encoding": "gzip, deflate, br, zstd",
        "Authorization": "Bearer token-1234567890",
        "Content-Type": "application/json; charset=utf-8",
        "X-Request-Id": "req-0001-0002-0003",
    }
    headers_list: list[tuple[bytes, bytes]] = [
        (b"Host", b"api.example.com"),
        (b"Set-Cookie", b"sid=abc; Path=/; HttpOnly"),
        (b"Set-Cookie", b"theme=dark; Path=/"),
        (b"Cache-Control", b"no-cache, no-store, must-revalidate"),
        (b"Content-Type", b"application/json"),
        (b"Accept-Encoding", b"gzip, deflate, br, zstd"),
        (b"X-Trace-Id", b"trace-xyz-999"),
    ]
    template_headers = httpx.Headers(headers_dict)
    multi_headers = httpx.Headers(headers_list)
    update_patch = {
        "User-Agent": "updated-agent/2.0",
        "X-Trace-Id": "trace-999",
        "X-Extra": "enabled",
    }

    def run_headers_update(iterations: int) -> int:
        targets = [httpx.Headers(template_headers) for _ in range(iterations)]
        start = time.perf_counter_ns()
        for h in targets:
            h.update(update_patch)
        return time.perf_counter_ns() - start

    def run_headers_setitem(iterations: int) -> int:
        targets = [httpx.Headers(template_headers) for _ in range(iterations)]
        start = time.perf_counter_ns()
        for h in targets:
            h["User-Agent"] = "bench-overwrite"
            h["X-New-Header"] = "bench-insert"
        return time.perf_counter_ns() - start

    def run_headers_delitem(iterations: int) -> int:
        targets = [httpx.Headers(multi_headers) for _ in range(iterations)]
        start = time.perf_counter_ns()
        for h in targets:
            del h["Set-Cookie"]
        return time.perf_counter_ns() - start

    def run_headers_contains() -> None:
        _ = "Accept-Encoding" in template_headers
        _ = "X-Missing-Header" in template_headers

    req_headers = {"X-Token": "abc123", "Accept": "application/json"}
    req_params = {"dry_run": "true", "limit": "25"}
    req_json = {"id": 42, "name": "httpx-bench", "tags": ["fast", "hardened"]}

    cookie_jar = httpx.Cookies()
    cookieless_resp = httpx.Response(
        200,
        headers={"Content-Type": "application/json", "Cache-Control": "no-cache"},
        request=httpx.Request("GET", "https://api.example.com/v1/items"),
    )

    # ------------------------------------------------------------------
    # MultipartStream fixtures (kept within 128KB-256KB for low memory)
    # ------------------------------------------------------------------
    form_20_fields: dict[str, str] = {
        f"field_{i:02d}": f"value-payload-{i:02d}-abcdefghij" for i in range(20)
    }
    binary_128k = (bytes(range(256)) * 512)[: 128 * 1024]
    binary_256k = binary_128k * 2
    mp_boundary = b"bench-fixed-boundary-001"

    def run_multipart_128k() -> None:
        stream = MultipartStream(
            data=form_20_fields,
            files={
                "upload": (
                    "payload_128k.bin",
                    io.BytesIO(binary_128k),
                    "application/octet-stream",
                )
            },
            boundary=mp_boundary,
        )
        _ = stream.get_headers()
        for _chunk in stream:
            pass

    def run_multipart_256k() -> None:
        stream = MultipartStream(
            data={},
            files={
                "blob": (
                    "payload_256k.bin",
                    io.BytesIO(binary_256k),
                    "application/octet-stream",
                )
            },
            boundary=mp_boundary,
        )
        _ = stream.get_headers()
        for _chunk in stream:
            pass

    # ------------------------------------------------------------------
    # Decoder fixtures (100KB payloads & 300 mixed CRLF/LF lines)
    # ------------------------------------------------------------------
    # Repetitive yet structured 100KB text/binary payload for realistic HTTP compression
    text_unit = (
        '{"id":1024,"status":"ok","msg":"The quick brown fox jumps over café 🚀"}\r\n'
    )
    payload_100k_bytes = (text_unit.encode("utf-8") * 1400)[: 100 * 1024]
    raw_chunks_100k = _chunk_bytes(payload_100k_bytes, 3072)

    payload_100k_text = (text_unit * 1400)[: 100 * 1024]
    text_chunks_100k = _chunk_text(payload_100k_text, 3072)

    mixed_lines_text = "".join(
        f"line-{i:04d}-payload-data-0123456789abcdef" + ("\r\n" if i % 2 == 0 else "\n")
        for i in range(300)
    )
    line_chunks = _chunk_text(mixed_lines_text, len(mixed_lines_text) // 12 + 1)

    gzip_chunks = _chunk_bytes(gzip.compress(payload_100k_bytes, compresslevel=6), 4096)
    deflate_chunks = _chunk_bytes(zlib.compress(payload_100k_bytes, level=6), 4096)
    brotli_chunks = _chunk_bytes(brotli.compress(payload_100k_bytes, quality=4), 4096)
    zstd_chunks = _chunk_bytes(
        zstandard.ZstdCompressor(level=3).compress(payload_100k_bytes), 4096
    )

    def run_byte_chunker() -> None:
        chunker = ByteChunker(chunk_size=4096)
        for part in raw_chunks_100k:
            chunker.decode(part)
        chunker.flush()

    def run_text_chunker() -> None:
        chunker = TextChunker(chunk_size=4096)
        for part in text_chunks_100k:
            chunker.decode(part)
        chunker.flush()

    def run_line_decoder() -> None:
        decoder = LineDecoder()
        for part in line_chunks:
            decoder.decode(part)
        decoder.flush()

    def run_gzip_decoder() -> None:
        decoder = GZipDecoder()
        for part in gzip_chunks:
            decoder.decode(part)
        decoder.flush()

    def run_deflate_decoder() -> None:
        decoder = DeflateDecoder()
        for part in deflate_chunks:
            decoder.decode(part)
        decoder.flush()

    def run_brotli_decoder() -> None:
        decoder = BrotliDecoder()
        for part in brotli_chunks:
            decoder.decode(part)
        decoder.flush()

    def run_zstd_decoder() -> None:
        decoder = ZStandardDecoder()
        for part in zstd_chunks:
            decoder.decode(part)
        decoder.flush()

    return [
        # URL
        BenchmarkSpec(
            "URL(simple)", "URL", 400, _timed_loop(lambda: httpx.URL(url_simple))
        ),
        BenchmarkSpec(
            "URL(query+params)",
            "URL",
            250,
            _timed_loop(lambda: httpx.URL(url_query, params=url_params)),
        ),
        BenchmarkSpec(
            "URL(percent-encoded)",
            "URL",
            250,
            _timed_loop(lambda: httpx.URL(url_percent)),
        ),
        BenchmarkSpec(
            "URL(idna)", "URL", 150, _timed_loop(lambda: httpx.URL(url_idna))
        ),
        BenchmarkSpec(
            "URL(ipv6)", "URL", 300, _timed_loop(lambda: httpx.URL(url_ipv6))
        ),
        BenchmarkSpec(
            "URL.copy_with",
            "URL",
            300,
            _timed_loop(
                lambda: base_url.copy_with(path="/v2/items", query=b"limit=100")
            ),
        ),
        BenchmarkSpec(
            "URL.join",
            "URL",
            250,
            _timed_loop(lambda: base_url.join("../v2/items?limit=100#top")),
        ),
        # Headers & Request
        BenchmarkSpec(
            "Headers.__init__(dict)",
            "Headers",
            1000,
            _timed_loop(lambda: httpx.Headers(headers_dict)),
        ),
        BenchmarkSpec(
            "Headers.__init__(list)",
            "Headers",
            1200,
            _timed_loop(lambda: httpx.Headers(headers_list)),
        ),
        BenchmarkSpec(
            "Headers.__init__(Headers copy)",
            "Headers",
            2500,
            _timed_loop(lambda: httpx.Headers(template_headers)),
        ),
        BenchmarkSpec(
            "Headers.__contains__",
            "Headers",
            2000,
            _timed_loop(run_headers_contains),
        ),
        BenchmarkSpec(
            "Headers.__getitem__",
            "Headers",
            2500,
            _timed_loop(lambda: template_headers["Content-Type"]),
        ),
        BenchmarkSpec(
            "Headers.get_list(raw)",
            "Headers",
            2000,
            _timed_loop(lambda: multi_headers.get_list("Set-Cookie")),
        ),
        BenchmarkSpec(
            "Headers.get_list(split_commas)",
            "Headers",
            1500,
            _timed_loop(
                lambda: multi_headers.get_list("Accept-Encoding", split_commas=True)
            ),
        ),
        BenchmarkSpec("Headers.update", "Headers", 500, run_headers_update),
        BenchmarkSpec("Headers.__setitem__", "Headers", 1000, run_headers_setitem),
        BenchmarkSpec("Headers.__delitem__", "Headers", 1200, run_headers_delitem),
        BenchmarkSpec(
            "Request.__init__",
            "Headers",
            200,
            _timed_loop(
                lambda: httpx.Request(
                    "POST",
                    "https://api.example.com/v1/items",
                    params=req_params,
                    headers=req_headers,
                    json=req_json,
                )
            ),
        ),
        BenchmarkSpec(
            "Cookies.extract_cookies(no Set-Cookie)",
            "Headers",
            500,
            _timed_loop(lambda: cookie_jar.extract_cookies(cookieless_resp)),
        ),
        # MultipartStream
        BenchmarkSpec(
            "MultipartStream(20 fields + 128KB)",
            "Multipart",
            80,
            _timed_loop(run_multipart_128k),
        ),
        BenchmarkSpec(
            "MultipartStream(256KB binary)",
            "Multipart",
            80,
            _timed_loop(run_multipart_256k),
        ),
        # Decoders
        BenchmarkSpec(
            "ByteChunker(100KB -> 4KB)",
            "Decoders",
            100,
            _timed_loop(run_byte_chunker),
        ),
        BenchmarkSpec(
            "TextChunker(100K chars -> 4K)",
            "Decoders",
            80,
            _timed_loop(run_text_chunker),
        ),
        BenchmarkSpec(
            "LineDecoder(300 mixed CRLF/LF)",
            "Decoders",
            300,
            _timed_loop(run_line_decoder),
        ),
        BenchmarkSpec(
            "GZipDecoder(100KB)",
            "Decoders",
            80,
            _timed_loop(run_gzip_decoder),
        ),
        BenchmarkSpec(
            "DeflateDecoder(100KB)",
            "Decoders",
            80,
            _timed_loop(run_deflate_decoder),
        ),
        BenchmarkSpec(
            "BrotliDecoder(100KB)",
            "Decoders",
            80,
            _timed_loop(run_brotli_decoder),
        ),
        BenchmarkSpec(
            "ZStandardDecoder(100KB)",
            "Decoders",
            120,
            _timed_loop(run_zstd_decoder),
        ),
    ]


def run_benchmark(
    spec: BenchmarkSpec, *, warmup: int, rounds: int, scale: float
) -> BenchmarkResult:
    iterations = max(1, int(round(spec.iterations * scale)))
    for _ in range(warmup):
        spec.run_round(iterations)

    samples_us: list[float] = []
    gc_was_enabled = gc.isenabled()
    try:
        for _ in range(rounds):
            gc.collect()
            gc.disable()
            try:
                elapsed_ns = spec.run_round(iterations)
            finally:
                if gc_was_enabled:
                    gc.enable()
            samples_us.append((elapsed_ns / 1_000.0) / iterations)
    finally:
        if gc_was_enabled and not gc.isenabled():
            gc.enable()

    sorted_samples = sorted(samples_us)
    median_us = statistics.median(sorted_samples)
    p95_us = _percentile(sorted_samples, 95.0)
    ops_per_sec = 1_000_000.0 / median_us if median_us > 0 else float("inf")
    return BenchmarkResult(
        name=spec.name,
        category=spec.category,
        rounds=rounds,
        iterations=iterations,
        median_us=round(median_us, 3),
        p95_us=round(p95_us, 3),
        min_us=round(sorted_samples[0], 3),
        max_us=round(sorted_samples[-1], 3),
        ops_per_sec=round(ops_per_sec, 1),
    )


def format_table(
    results: list[BenchmarkResult], metadata: dict[str, typing.Any]
) -> str:
    py_ver = metadata["python_version"]
    httpx_ver = metadata["httpx_version"]
    plat = metadata["platform"]
    warmup = metadata["warmup"]
    rounds = metadata["rounds"]
    header = (
        f"{'Benchmark':<38} {'Category':<10} "
        f"{'Median (us/op)':>15} {'p95 (us/op)':>13} {'Ops/s':>13}"
    )
    lines: list[str] = [
        "HTTPX Core Micro-Benchmark Suite",
        (
            f"Python {py_ver} | httpx {httpx_ver} | {plat} | "
            f"warmup={warmup} rounds={rounds}"
        ),
        "",
        header,
        "-" * 93,
    ]
    for r in results:
        row = (
            f"{r.name:<38} {r.category:<10} "
            f"{r.median_us:>15.3f} {r.p95_us:>13.3f} {r.ops_per_sec:>13,.1f}"
        )
        lines.append(row)
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Reproducible HTTPX core micro-benchmark suite."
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
        help="Multiplier for per-round iteration counts (default: 1.0).",
    )
    parser.add_argument(
        "--filter",
        type=str,
        default="",
        help="Optional substring filter on benchmark name or category.",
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

    specs = build_benchmarks()
    if args.filter:
        needle = args.filter.lower()
        specs = [
            s for s in specs if needle in s.name.lower() or needle in s.category.lower()
        ]

    metadata: dict[str, typing.Any] = {
        "python_version": platform.python_version(),
        "platform": platform.platform(),
        "httpx_version": httpx.__version__,
        "warmup": args.warmup,
        "rounds": args.rounds,
        "scale": args.scale,
        "timestamp_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }

    results = [
        run_benchmark(spec, warmup=args.warmup, rounds=args.rounds, scale=args.scale)
        for spec in specs
    ]

    if args.as_json:
        payload = {
            "metadata": metadata,
            "benchmarks": [dataclasses.asdict(r) for r in results],
        }
        print(json.dumps(payload, indent=2))
    else:
        print(format_table(results, metadata))

    return 0


if __name__ == "__main__":
    sys.exit(main())
