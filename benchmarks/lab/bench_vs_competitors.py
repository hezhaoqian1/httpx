from __future__ import annotations

import argparse
import asyncio
import dataclasses
import datetime
import gc
import importlib
import io
import json
import pathlib
import platform
import statistics
import sys
import time
import typing

import httpx

try:
    from benchmarks.lab import bench_e2e_loopback as _e2e
except ModuleNotFoundError:
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))
    from benchmarks.lab import bench_e2e_loopback as _e2e


LARGE_PAYLOAD_BYTES: int = _e2e.LARGE_PAYLOAD_BYTES
UPLOAD_FILE_BYTES: int = _e2e.UPLOAD_FILE_BYTES


# ---------------------------------------------------------------------------
# Optional competitor loaders (strict mypy clean, zero # type: ignore)
# ---------------------------------------------------------------------------


def _load_optional_module(name: str) -> typing.Any | None:
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError:
        return None


def _module_version(mod: typing.Any | None) -> str | None:
    if mod is None:
        return None
    ver = getattr(mod, "__version__", None)
    return str(ver) if ver is not None else "unknown"


# ---------------------------------------------------------------------------
# Result models & statistics
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class SideResult:
    library: str
    median_us: float
    p95_us: float
    min_us: float
    max_us: float
    req_per_sec: float
    mb_per_sec: float | None


@dataclasses.dataclass(frozen=True)
class ComparisonResult:
    scenario: str
    category: str
    competitor: str
    rounds: int
    requests_per_round: int
    bytes_per_request: int
    httpx: SideResult
    other: SideResult | None
    latency_ratio: float | None


@dataclasses.dataclass(frozen=True)
class HeadToHeadSpec:
    scenario: str
    category: str
    competitor: str
    requests_per_round: int
    bytes_per_request: int
    run_httpx: typing.Callable[[_e2e._LoopbackBenchServer, int, int, int], list[int]]
    run_other: typing.Callable[
        [_e2e._LoopbackBenchServer, int, int, int, typing.Any], list[int]
    ]


def _summarize_side(
    library: str,
    timings_ns: list[int],
    *,
    req_count: int,
    bytes_per_request: int,
) -> SideResult:
    us_per_req = sorted((ns / 1_000.0) / req_count for ns in timings_ns)
    median_us = statistics.median(us_per_req)
    p95_us = _e2e._percentile(us_per_req, 95.0)
    req_per_sec = 1_000_000.0 / median_us if median_us > 0.0 else 0.0
    mb_per_sec: float | None = None
    if bytes_per_request > 0:
        mb_per_sec = (bytes_per_request * req_per_sec) / 1_000_000.0
    return SideResult(
        library=library,
        median_us=round(median_us, 3),
        p95_us=round(p95_us, 3),
        min_us=round(us_per_req[0], 3),
        max_us=round(us_per_req[-1], 3),
        req_per_sec=round(req_per_sec, 1),
        mb_per_sec=round(mb_per_sec, 2) if mb_per_sec is not None else None,
    )


# ---------------------------------------------------------------------------
# Sync Runners: httpx.Client vs requests.Session
# ---------------------------------------------------------------------------


def _httpx_sync_keepalive_small(
    server: _e2e._LoopbackBenchServer, warmup: int, rounds: int, count: int
) -> list[int]:
    limits = httpx.Limits(max_connections=1, max_keepalive_connections=1)
    params = {"page": "2", "sort": "desc"}
    headers = {"Accept": "application/json", "X-Client-Trace": "h2h-sync"}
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
                    raise AssertionError(f"Unexpected status: {resp.status_code}")
            elapsed = time.perf_counter_ns() - start
            if r_idx >= warmup:
                timings_ns.append(elapsed)
    return timings_ns


def _requests_sync_keepalive_small(
    server: _e2e._LoopbackBenchServer,
    warmup: int,
    rounds: int,
    count: int,
    requests_mod: typing.Any,
) -> list[int]:
    adapters_mod = importlib.import_module("requests.adapters")
    url = f"{server.base_url}/small"
    params = {"page": "2", "sort": "desc"}
    headers = {"Accept": "application/json", "X-Client-Trace": "h2h-sync"}
    timings_ns: list[int] = []
    with requests_mod.Session() as session:
        session.trust_env = False
        session.headers.update(headers)
        adapter = adapters_mod.HTTPAdapter(pool_connections=1, pool_maxsize=1)
        session.mount("http://", adapter)
        for r_idx in range(warmup + rounds):
            gc.collect()
            start = time.perf_counter_ns()
            for _ in range(count):
                resp = session.get(url, params=params)
                if resp.status_code != 200 or len(resp.content) == 0:
                    raise AssertionError(f"Unexpected status: {resp.status_code}")
            elapsed = time.perf_counter_ns() - start
            if r_idx >= warmup:
                timings_ns.append(elapsed)
    return timings_ns


def _make_httpx_sync_stream(
    path: str,
) -> typing.Callable[[_e2e._LoopbackBenchServer, int, int, int], list[int]]:
    def _runner(
        server: _e2e._LoopbackBenchServer, warmup: int, rounds: int, count: int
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


def _make_requests_sync_stream(
    path: str,
) -> typing.Callable[[_e2e._LoopbackBenchServer, int, int, int, typing.Any], list[int]]:
    def _runner(
        server: _e2e._LoopbackBenchServer,
        warmup: int,
        rounds: int,
        count: int,
        requests_mod: typing.Any,
    ) -> list[int]:
        adapters_mod = importlib.import_module("requests.adapters")
        url = f"{server.base_url}{path}"
        timings_ns: list[int] = []
        with requests_mod.Session() as session:
            session.trust_env = False
            adapter = adapters_mod.HTTPAdapter(pool_connections=1, pool_maxsize=1)
            session.mount("http://", adapter)
            for r_idx in range(warmup + rounds):
                gc.collect()
                start = time.perf_counter_ns()
                for _ in range(count):
                    with session.get(url, stream=True) as resp:
                        if resp.status_code != 200:
                            raise AssertionError(
                                f"Unexpected status: {resp.status_code}"
                            )
                        received = 0
                        for chunk in resp.iter_content(chunk_size=65536):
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


def _httpx_sync_multipart_upload(
    server: _e2e._LoopbackBenchServer, warmup: int, rounds: int, count: int
) -> list[int]:
    fields, blob = _e2e._make_upload_fixtures()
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


def _requests_sync_multipart_upload(
    server: _e2e._LoopbackBenchServer,
    warmup: int,
    rounds: int,
    count: int,
    requests_mod: typing.Any,
) -> list[int]:
    adapters_mod = importlib.import_module("requests.adapters")
    fields, blob = _e2e._make_upload_fixtures()
    url = f"{server.base_url}/upload"
    timings_ns: list[int] = []
    with requests_mod.Session() as session:
        session.trust_env = False
        adapter = adapters_mod.HTTPAdapter(pool_connections=1, pool_maxsize=1)
        session.mount("http://", adapter)
        for r_idx in range(warmup + rounds):
            gc.collect()
            start = time.perf_counter_ns()
            for _ in range(count):
                resp = session.post(
                    url,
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


# ---------------------------------------------------------------------------
# Async Runners: httpx.AsyncClient vs aiohttp.ClientSession (native asyncio)
# ---------------------------------------------------------------------------


def _make_httpx_async_small(
    concurrency: int,
    *,
    backend: str = "default",
) -> typing.Callable[[_e2e._LoopbackBenchServer, int, int, int], list[int]]:
    def _runner(
        server: _e2e._LoopbackBenchServer, warmup: int, rounds: int, count: int
    ) -> list[int]:
        async def _run() -> list[int]:
            limits = httpx.Limits(
                max_connections=concurrency, max_keepalive_connections=concurrency
            )
            params = {"page": "2", "sort": "desc"}
            headers = {
                "Accept": "application/json",
                "X-Client-Trace": f"h2h-async-{concurrency}",
            }
            base_quota, rem = divmod(count, concurrency)
            quotas = [
                base_quota + (1 if idx < rem else 0) for idx in range(concurrency)
            ]
            timings_ns: list[int] = []
            transport = _e2e.make_async_transport(backend, limits=limits)
            async with httpx.AsyncClient(
                transport=transport,
                base_url=server.base_url,
                headers=headers,
                trust_env=False,
            ) as client:

                async def _worker(n_reqs: int) -> None:
                    for _ in range(n_reqs):
                        resp = await client.get("/small", params=params)
                        if resp.status_code != 200 or len(resp.content) == 0:
                            raise AssertionError(
                                f"Unexpected status: {resp.status_code}"
                            )

                for r_idx in range(warmup + rounds):
                    gc.collect()
                    start = time.perf_counter_ns()
                    if concurrency == 1:
                        await _worker(count)
                    else:
                        async with asyncio.TaskGroup() as tg:
                            for quota in quotas:
                                if quota > 0:
                                    tg.create_task(_worker(quota))
                    elapsed = time.perf_counter_ns() - start
                    if r_idx >= warmup:
                        timings_ns.append(elapsed)
            return timings_ns

        return asyncio.run(_run())

    return _runner


def _make_aiohttp_async_small(
    concurrency: int,
) -> typing.Callable[[_e2e._LoopbackBenchServer, int, int, int, typing.Any], list[int]]:
    def _runner(
        server: _e2e._LoopbackBenchServer,
        warmup: int,
        rounds: int,
        count: int,
        aiohttp_mod: typing.Any,
    ) -> list[int]:
        async def _run() -> list[int]:
            connector = aiohttp_mod.TCPConnector(
                limit=concurrency, limit_per_host=concurrency
            )
            params = {"page": "2", "sort": "desc"}
            headers = {
                "Accept": "application/json",
                "X-Client-Trace": f"h2h-async-{concurrency}",
            }
            base_quota, rem = divmod(count, concurrency)
            quotas = [
                base_quota + (1 if idx < rem else 0) for idx in range(concurrency)
            ]
            timings_ns: list[int] = []
            async with aiohttp_mod.ClientSession(
                base_url=server.base_url,
                connector=connector,
                headers=headers,
                trust_env=False,
            ) as session:

                async def _worker(n_reqs: int) -> None:
                    for _ in range(n_reqs):
                        async with session.get("/small", params=params) as resp:
                            body = await resp.read()
                            if resp.status != 200 or len(body) == 0:
                                raise AssertionError(
                                    f"Unexpected status: {resp.status}"
                                )

                for r_idx in range(warmup + rounds):
                    gc.collect()
                    start = time.perf_counter_ns()
                    if concurrency == 1:
                        await _worker(count)
                    else:
                        async with asyncio.TaskGroup() as tg:
                            for quota in quotas:
                                if quota > 0:
                                    tg.create_task(_worker(quota))
                    elapsed = time.perf_counter_ns() - start
                    if r_idx >= warmup:
                        timings_ns.append(elapsed)
            return timings_ns

        return asyncio.run(_run())

    return _runner


def _make_httpx_async_stream(
    path: str,
    *,
    backend: str = "default",
) -> typing.Callable[[_e2e._LoopbackBenchServer, int, int, int], list[int]]:
    def _runner(
        server: _e2e._LoopbackBenchServer, warmup: int, rounds: int, count: int
    ) -> list[int]:
        async def _run() -> list[int]:
            limits = httpx.Limits(max_connections=1, max_keepalive_connections=1)
            timings_ns: list[int] = []
            transport = _e2e.make_async_transport(backend, limits=limits)
            async with httpx.AsyncClient(
                transport=transport, base_url=server.base_url, trust_env=False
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


def _make_aiohttp_async_stream(
    path: str,
) -> typing.Callable[[_e2e._LoopbackBenchServer, int, int, int, typing.Any], list[int]]:
    def _runner(
        server: _e2e._LoopbackBenchServer,
        warmup: int,
        rounds: int,
        count: int,
        aiohttp_mod: typing.Any,
    ) -> list[int]:
        async def _run() -> list[int]:
            connector = aiohttp_mod.TCPConnector(limit=1, limit_per_host=1)
            timings_ns: list[int] = []
            async with aiohttp_mod.ClientSession(
                base_url=server.base_url,
                connector=connector,
                trust_env=False,
                auto_decompress=True,
            ) as session:
                for r_idx in range(warmup + rounds):
                    gc.collect()
                    start = time.perf_counter_ns()
                    for _ in range(count):
                        async with session.get(path) as resp:
                            if resp.status != 200:
                                raise AssertionError(
                                    f"Unexpected status: {resp.status}"
                                )
                            received = 0
                            async for chunk in resp.content.iter_any():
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


def _make_httpx_async_multipart_upload(
    *, backend: str = "default"
) -> typing.Callable[[_e2e._LoopbackBenchServer, int, int, int], list[int]]:
    def _runner(
        server: _e2e._LoopbackBenchServer, warmup: int, rounds: int, count: int
    ) -> list[int]:
        fields, blob = _e2e._make_upload_fixtures()

        async def _run() -> list[int]:
            limits = httpx.Limits(max_connections=1, max_keepalive_connections=1)
            timings_ns: list[int] = []
            transport = _e2e.make_async_transport(backend, limits=limits)
            async with httpx.AsyncClient(
                transport=transport, base_url=server.base_url, trust_env=False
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
                            raise AssertionError(
                                f"Unexpected status: {resp.status_code}"
                            )
                        if int(resp.json()["received"]) <= UPLOAD_FILE_BYTES:
                            raise AssertionError(
                                "Multipart payload truncated on server."
                            )
                    elapsed = time.perf_counter_ns() - start
                    if r_idx >= warmup:
                        timings_ns.append(elapsed)
            return timings_ns

        return asyncio.run(_run())

    return _runner


def _aiohttp_async_multipart_upload(
    server: _e2e._LoopbackBenchServer,
    warmup: int,
    rounds: int,
    count: int,
    aiohttp_mod: typing.Any,
) -> list[int]:
    fields, blob = _e2e._make_upload_fixtures()

    async def _run() -> list[int]:
        connector = aiohttp_mod.TCPConnector(limit=1, limit_per_host=1)
        timings_ns: list[int] = []
        async with aiohttp_mod.ClientSession(
            base_url=server.base_url,
            connector=connector,
            trust_env=False,
        ) as session:
            for r_idx in range(warmup + rounds):
                gc.collect()
                start = time.perf_counter_ns()
                for _ in range(count):
                    form = aiohttp_mod.FormData()
                    for k, v in fields.items():
                        form.add_field(k, v)
                    form.add_field(
                        "artifact",
                        io.BytesIO(blob),
                        filename="payload.bin",
                        content_type="application/octet-stream",
                    )
                    async with session.post("/upload", data=form) as resp:
                        if resp.status != 200:
                            raise AssertionError(f"Unexpected status: {resp.status}")
                        payload = await resp.json()
                        if int(payload["received"]) <= UPLOAD_FILE_BYTES:
                            raise AssertionError(
                                "Multipart payload truncated on server."
                            )
                elapsed = time.perf_counter_ns() - start
                if r_idx >= warmup:
                    timings_ns.append(elapsed)
        return timings_ns

    return asyncio.run(_run())


# ---------------------------------------------------------------------------
# Suite assembly & formatting
# ---------------------------------------------------------------------------


def build_head_to_head_specs(*, backend: str = "default") -> list[HeadToHeadSpec]:
    return [
        # Sync: httpx.Client vs requests.Session
        HeadToHeadSpec(
            scenario="sync_keepalive_small",
            category="sync",
            competitor="requests",
            requests_per_round=500,
            bytes_per_request=0,
            run_httpx=_httpx_sync_keepalive_small,
            run_other=_requests_sync_keepalive_small,
        ),
        HeadToHeadSpec(
            scenario="sync_stream_2mb_plain",
            category="sync",
            competitor="requests",
            requests_per_round=10,
            bytes_per_request=LARGE_PAYLOAD_BYTES,
            run_httpx=_make_httpx_sync_stream("/large-plain"),
            run_other=_make_requests_sync_stream("/large-plain"),
        ),
        HeadToHeadSpec(
            scenario="sync_stream_2mb_gzip",
            category="sync",
            competitor="requests",
            requests_per_round=10,
            bytes_per_request=LARGE_PAYLOAD_BYTES,
            run_httpx=_make_httpx_sync_stream("/large-gzip"),
            run_other=_make_requests_sync_stream("/large-gzip"),
        ),
        HeadToHeadSpec(
            scenario="sync_multipart_upload_256k",
            category="sync",
            competitor="requests",
            requests_per_round=20,
            bytes_per_request=UPLOAD_FILE_BYTES,
            run_httpx=_httpx_sync_multipart_upload,
            run_other=_requests_sync_multipart_upload,
        ),
        # Async: httpx.AsyncClient vs aiohttp.ClientSession
        HeadToHeadSpec(
            scenario="async_keepalive_small",
            category="async",
            competitor="aiohttp",
            requests_per_round=500,
            bytes_per_request=0,
            run_httpx=_make_httpx_async_small(1, backend=backend),
            run_other=_make_aiohttp_async_small(1),
        ),
        HeadToHeadSpec(
            scenario="async_concurrent_pool_8",
            category="async",
            competitor="aiohttp",
            requests_per_round=500,
            bytes_per_request=0,
            run_httpx=_make_httpx_async_small(8, backend=backend),
            run_other=_make_aiohttp_async_small(8),
        ),
        HeadToHeadSpec(
            scenario="async_concurrent_pool_32",
            category="async",
            competitor="aiohttp",
            requests_per_round=640,
            bytes_per_request=0,
            run_httpx=_make_httpx_async_small(32, backend=backend),
            run_other=_make_aiohttp_async_small(32),
        ),
        HeadToHeadSpec(
            scenario="async_stream_2mb_plain",
            category="async",
            competitor="aiohttp",
            requests_per_round=10,
            bytes_per_request=LARGE_PAYLOAD_BYTES,
            run_httpx=_make_httpx_async_stream("/large-plain", backend=backend),
            run_other=_make_aiohttp_async_stream("/large-plain"),
        ),
        HeadToHeadSpec(
            scenario="async_stream_2mb_gzip",
            category="async",
            competitor="aiohttp",
            requests_per_round=10,
            bytes_per_request=LARGE_PAYLOAD_BYTES,
            run_httpx=_make_httpx_async_stream("/large-gzip", backend=backend),
            run_other=_make_aiohttp_async_stream("/large-gzip"),
        ),
        HeadToHeadSpec(
            scenario="async_multipart_upload_256k",
            category="async",
            competitor="aiohttp",
            requests_per_round=20,
            bytes_per_request=UPLOAD_FILE_BYTES,
            run_httpx=_make_httpx_async_multipart_upload(backend=backend),
            run_other=_aiohttp_async_multipart_upload,
        ),
    ]


def run_comparison(
    spec: HeadToHeadSpec,
    server: _e2e._LoopbackBenchServer,
    *,
    warmup: int,
    rounds: int,
    scale: float,
    competitor_mods: dict[str, typing.Any | None],
) -> ComparisonResult:
    req_count = max(1, int(round(spec.requests_per_round * scale)))

    httpx_ns = spec.run_httpx(server, warmup, rounds, req_count)
    httpx_side = _summarize_side(
        "httpx",
        httpx_ns,
        req_count=req_count,
        bytes_per_request=spec.bytes_per_request,
    )

    comp_mod = competitor_mods.get(spec.competitor)
    other_side: SideResult | None = None
    ratio: float | None = None
    if comp_mod is not None:
        other_ns = spec.run_other(server, warmup, rounds, req_count, comp_mod)
        other_side = _summarize_side(
            spec.competitor,
            other_ns,
            req_count=req_count,
            bytes_per_request=spec.bytes_per_request,
        )
        if other_side.median_us > 0.0:
            ratio = round(httpx_side.median_us / other_side.median_us, 2)

    return ComparisonResult(
        scenario=spec.scenario,
        category=spec.category,
        competitor=spec.competitor,
        rounds=rounds,
        requests_per_round=req_count,
        bytes_per_request=spec.bytes_per_request,
        httpx=httpx_side,
        other=other_side,
        latency_ratio=ratio,
    )


def _fmt_side_cell(side: SideResult | None) -> str:
    if side is None:
        return "n/a (not installed)"
    mb = f"{side.mb_per_sec:.1f} MB/s" if side.mb_per_sec is not None else "-"
    return f"{side.median_us:,.1f} us / {side.req_per_sec:,.1f}/s / {mb}"


def format_comparison_table(
    results: list[ComparisonResult], metadata: dict[str, typing.Any]
) -> str:
    lines = [
        (
            f"## HTTPX vs Competitors Real-Socket Loopback Benchmark "
            f"(Python {metadata['python_version']})"
        ),
        "",
        (
            f"- **Versions**: `httpx {metadata['httpx_version']}` | "
            f"`requests {metadata['requests_version'] or 'not installed'}` | "
            f"`aiohttp {metadata['aiohttp_version'] or 'not installed'}`"
        ),
        (
            f"- **Config**: warmup={metadata['warmup']} | "
            f"rounds={metadata['rounds']} | scale={metadata['scale']} | "
            f"backend={metadata.get('backend', 'default')} | "
            f"2MiB gzip wire={metadata['large_gzip_wire_bytes']:,} B"
        ),
        (
            "- **Ratio**: `httpx_us / comp_us` "
            "(`> 1.00x` = httpx slower; `< 1.00x` = httpx faster)"
        ),
        "",
        (
            "| Scenario | Competitor | httpx (us/req / req/s / MB/s) | "
            "Competitor (us/req / req/s / MB/s) | Ratio (httpx vs comp) |"
        ),
        "|---|---|---:|---:|---:|",
    ]
    for r in results:
        ratio_col = (
            f"**{r.latency_ratio:.2f}x**" if r.latency_ratio is not None else "-"
        )
        lines.append(
            f"| `{r.scenario}` | `{r.competitor}` | "
            f"{_fmt_side_cell(r.httpx)} | {_fmt_side_cell(r.other)} | {ratio_col} |"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Head-to-head real-socket loopback benchmark: "
            "httpx vs requests (sync) and aiohttp (async)."
        )
    )
    parser.add_argument(
        "--rounds",
        type=int,
        default=5,
        help="Number of timed measurement rounds per scenario (default: 5).",
    )
    parser.add_argument(
        "--warmup",
        type=int,
        default=1,
        help="Number of discarded warmup rounds per scenario (default: 1).",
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
        help="Optional substring filter on scenario, category, or competitor.",
    )
    parser.add_argument(
        "--backend",
        choices=("default", "asyncio"),
        default="default",
        help="Async network backend for httpx: 'default' or 'asyncio' (opt-in).",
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

    requests_mod = _load_optional_module("requests")
    aiohttp_mod = _load_optional_module("aiohttp")
    competitor_mods: dict[str, typing.Any | None] = {
        "requests": requests_mod,
        "aiohttp": aiohttp_mod,
    }

    specs = build_head_to_head_specs(backend=args.backend)
    if args.filter:
        needle = args.filter.lower()
        specs = [
            s
            for s in specs
            if needle in s.scenario.lower()
            or needle in s.category.lower()
            or needle in s.competitor.lower()
        ]

    with _e2e._run_bench_server() as server:
        metadata: dict[str, typing.Any] = {
            "python_version": platform.python_version(),
            "platform": platform.platform(),
            "httpx_version": httpx.__version__,
            "backend": args.backend,
            "requests_version": _module_version(requests_mod),
            "aiohttp_version": _module_version(aiohttp_mod),
            "warmup": args.warmup,
            "rounds": args.rounds,
            "scale": args.scale,
            "large_payload_bytes": LARGE_PAYLOAD_BYTES,
            "large_gzip_wire_bytes": server.large_gzip_wire_bytes,
            "upload_file_bytes": UPLOAD_FILE_BYTES,
            "timestamp_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        }

        results = [
            run_comparison(
                spec,
                server,
                warmup=args.warmup,
                rounds=args.rounds,
                scale=args.scale,
                competitor_mods=competitor_mods,
            )
            for spec in specs
        ]

        if args.as_json:
            print(
                json.dumps(
                    {
                        "metadata": metadata,
                        "comparisons": [dataclasses.asdict(r) for r in results],
                    },
                    indent=2,
                )
            )
        else:
            print(format_comparison_table(results, metadata))

    return 0


if __name__ == "__main__":
    sys.exit(main())
