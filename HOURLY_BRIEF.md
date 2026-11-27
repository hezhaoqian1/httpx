# HTTPX Hardening Lab — Hourly Brief (18 Commits Landed & Pushed)

- **Updated**: `2026-11-27 22:36 +08:00` | **Branch**: `ai-lab/httpx-hardening` (synced to `github/ai-lab/httpx-hardening`, base `encode/httpx@e347fb5`, HTTPX `0.29.0`)
- **Quality Gate**: Every commit passed `ruff format --diff`, `ruff check`, `mypy --strict`, single-process `pytest` + coverage, AND explicit read-only `reviewer-agent` `VERDICT: APPROVE`.

## 1. Recent Commits Landed & Pushed (Commits #10–#18, All Synced to `github`)
- `d26c969` **PR-5 + PR-8 + ASGI v2**: URL password scrubbing (`_masked_str`), `ASGITransport` bounded shielded cleanup (`99/99 = 100%`), `Response.encoding`/`stream()`/`Headers`/`Cookies.set` (`# type: ignore` removed), `bench_e2e_loopback.py` v2 (7-stage profiler), `compare_e2e.py`, `test_pr11_api_and_typing_compat.py` (100% cov).
- `1f7b662` / `f4f206b` / `c6d0879` / `fb191cf` / `e23187a` / `0cf957b` / `0448b1a`: Real-socket wire-integrity & transport edge suites (`test_pr9_pr10_loopback_e2e.py`, `test_pr9_subclass_and_edge_contracts.py`, `test_pr10_multipart_and_urlparse_edges.py`, `test_pr10_client_auth_and_logging_contracts.py`, `test_pr10b_async_transport_edges.py`, `test_pr10b_tls_and_socket_edges.py` — all **100.0% genuine coverage** across Sync/`asyncio`/`trio`) + `bench_vs_competitors.py` + `bench_e2e_loopback.py --full-stack`.
- `5341e32` **PR-9 v3 (Core Hot-Path Speedup)**: `Cookies.extract_cookies` zero-alloc fast-path (**`7.50 → 0.355 us`, `21.1x` faster!**), `Headers.update` (**`-45.8%`**), `Headers.__delitem__` (**`-44.7%`**), zero-alloc `Headers.__contains__`/`__getitem__`, `Request._prepare` direct prepend (with UTF-16 fallback), `Response.read()`/`aread()` direct fast-path, `URL.__eq__` fast-path (`InvalidURL → False`, `hash(URL) == hash(str)` preserved).

## 2. Full-Stack Diagnosis: Why Async 2 MiB Download Is ~1.83x–2x Slower Than Sync
Measured on Commit `5341e32` (`20 × 2 MiB` plain streaming on local `127.0.0.1:0` `h11` server; unprofiled **Sync `86.0 ms` (`487.4 MB/s`) vs Async `157.9 ms` (`265.6 MB/s`) = `1.83x`**; chunk size identical at `64,927 B`, `32.0 chunks/req`):

| Layer | Sync Self (ms / %) | Async Self (ms / %) | Async − Sync Extra | Calls/Chunk (Sync → Async) |
|---|---:|---:|---:|---:|
| **`httpx`** | `13.31 ms` (`7.4%`) | `14.65 ms` (`5.3%`) | `+1.34 ms` (`1.4%` of gap) | `12.3 → 17.3` |
| **`httpcore`** | `19.52 ms` (`10.8%`) | `24.65 ms` (`8.8%`) | `+5.13 ms` (`5.3%` of gap) | `15.6 → 21.6` |
| **`anyio (+sniffio)`** | `0.00 ms` (`0.0%`) | **`35.77 ms` (`12.8%`)** | **`+35.77 ms` (`36.7%` of gap!)** | `0.0 → 33.6` |
| **`h11`** | `39.41 ms` (`21.8%`) | `41.07 ms` (`14.7%`) | `+1.66 ms` (`1.7%` of gap) | `37.2 → 37.2` |
| **`asyncio / OS socket`** | `80.59 ms` (`44.5%`) | **`113.90 ms` (`40.9%`)** | **`+33.31 ms` (`34.1%` of gap!)** | `2.6 → 91.9` |
| **`stdlib / other`** (`contextlib`, etc.) | `28.11 ms` (`15.5%`) | **`48.59 ms` (`17.4%`)** | **`+20.48 ms` (`21.0%` of gap!)** | `61.9 → 124.3` |

- **Exact Per-Chunk Async Overhead**: **`8` chained `await` frames/chunk** (`2.03–2.09` gen resumes/chunk), **`1.50`–`1.68` event-loop `_run_once` turns/chunk**, **`1.09` `asyncio.TimerHandle` (`call_at`) scheduled & cancelled/chunk** (`anyio.fail_after`), **`0.54` `Future`/chunk**, and **`1.50` Windows IOCP `_loop_reading()` restarts/chunk** (caused by `anyio`'s per-chunk `pause_reading()`/`resume_reading()`).
- **Verdict**: **~92% of the 2 MiB Async-vs-Sync gap sits in `anyio` + `asyncio/IOCP` + `contextlib` driven by `httpcore`'s `AnyIOBackend` & 64 KiB `READ_NUM_BYTES`** (documented as Downstream Candidates **D1 (`encode/httpcore`)** and **D2 (`agronholm/anyio`)** in `UPSTREAM_CANDIDATES.md`), while `httpx`'s own overhead dominates small keep-alive (`urlparse`/`Headers`/`Auth`/CMs) and multipart uploads (89 tiny fragments/upload).

## 3. Head-to-Head Baseline (`httpx` vs `requests 2.34.2` & `aiohttp 3.14.5`) + Prototype Validation
| Scenario | Competitor | Pre-Opt Ratio (`1f7b662`) | Post-PR-9 Ratio (`5341e32`) | Local Native-`asyncio` Prototype Impact (Same Server) |
|---|---|---:|---:|---|
| `sync_keepalive_small` | `requests` | `0.98x` | **`0.85x` (15% faster!)** | `headers_and_cookies` stage share `-67%` (`8.6% → 2.8%`) |
| `async_keepalive_small` | `aiohttp` | `2.23x` | **`2.05x`** | `Proto-B` (`NativeIO+256K`): `2,362 → 1,532 us` (**`1.54x` faster**) |
| `async_concurrent_pool_8` | `aiohttp` | `3.12x` | **`2.69x`** | PR-10A (`Auth`/CM/`urlparse`) + PR-10B (`NativeIO`) next |
| `async_concurrent_pool_32` | `aiohttp` | `3.63x` | `3.71x` | `Proto-A`: `6,404 → 3,498 us` (**`1.83x`**); `Proto-B`: **`2,364 us` (`2.71x`!)** |
| `async_stream_2mb_plain` | `aiohttp` | `2.65x` | `2.57x` | `Proto-A` (`64K`): `236 MB/s`; `Proto-B` (`256K`): **`417.8 MB/s` (`1.77x`!)** |
| `async_multipart_upload_256k` | `aiohttp` | `7.89x` | `6.58x` | `Proto-A` (`64K`): **`10.0 → 109.9 MB/s` (`11.0x`!)**; `Proto-B`: **`125.4 MB/s`** |
| `sync_multipart_upload_256k` | `requests` | `3.73x` | `4.16x` | **PR-10A** `MultipartStream` 64 KiB coalescing in flight now |

## 4. Immediate Execution Plan
1. **PR-10A (In Flight Now — `httpx-core-agent`)**: Fix every `httpx`-owned hotspot (`MultipartStream` 64 KiB coalescing, `urlparse`/`URL` compiled regex + zero-reparse, `BoundAsyncStream`/`aiter_bytes` layer collapse, `type(auth) is Auth`, `logger.isEnabledFor(INFO)`, non-generator `request_context`/`map_httpcore_exceptions`/`_shield_cancellation`) → measure & record Post-PR-10A table.
2. **PR-10B (Next — `httpx/_transports/_asyncio_backend.py`)**: Integrate our `reviewer-agent`-vetted 8-invariant zero-copy `deque` native `asyncio` `AsyncNetworkBackend` via `httpcore`'s public `network_backend` API (Trio stays 100% on `httpcore.TrioBackend()`, zero monkey-patching, gated by all 18 real-socket TLS/ALPN/RST/`WriteTimeout`/cancel/soak tests) → measure & record Post-PR-10B table vs `requests` & `aiohttp`.
3. **PR-11 (Final Phase 4)**: Eliminate 5–6 remaining `# type: ignore` suppressions, decompose `urlparse` (cc=50) & `encode_host` (cc=19), run final full-suite regression gate, and push to `github/ai-lab/httpx-hardening`.
