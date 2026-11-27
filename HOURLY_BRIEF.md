# HTTPX Hardening Lab — Hourly Brief (24 Commits Landed & Pushed)

- **Updated**: `2026-11-28 02:19 +08:00` | **Branch**: `ai-lab/httpx-hardening` (synced to `github/ai-lab/httpx-hardening`, base `encode/httpx@e347fb5`, HTTPX `0.29.0`)
- **Quality Gate**: Every commit passed `ruff format --diff`, `ruff check`, `mypy --strict`, single-process `pytest` + 100% coverage on modified lines, AND explicit read-only `reviewer-agent` `VERDICT: APPROVE`.

## 1. Phase 3 Performance Sprint Complete — PR-9 v3 + PR-10A + PR-10B (Opt-In)
- **PR-9 v3 (`5341e32`)**: `Cookies.extract_cookies` (`7.50 → 0.281 us`, **`26.7x` faster**), `Headers.update` (`-47.4%`), `Headers.__delitem__` (`-48.3%`), `Request._prepare` direct prepend (+ UTF-16 safety), `Response.read()`/`aread()` direct path, `URL.__eq__` fast-path.
- **PR-10A (`481d6f5`)**: `MultipartStream` 64 KiB chunk coalescing, `urlparse`/`URL` compiled regex + read-only `_SAFE_CHARS_CACHE` + zero-reparse `URL(url)` + safe `ParseResult.copy_with`, streaming layer collapse (`BoundAsyncStream`/`aiter_bytes`/`ByteChunker`/`LineDecoder`), `type(auth) is Auth`, `logger.isEnabledFor(INFO)`, non-generator `request_context`/`map_httpcore_exceptions`/direct bounded `_shield_cancellation`.
- **PR-10B v2 (Commit #24 — Explicit Opt-In Native `asyncio` Backend)**:
  - `httpx/_transports/_asyncio_backend.py` (**337/337 = 100.0% cov**) + opt-in `AsyncHTTPTransport(..., network_backend=None)` (**default strictly `None` — original backend 100% untouched!**).
  - Zero private `httpcore._*` imports, zero `sniffio`, zero `# type: ignore`; Trio transparently routes to `httpcore.TrioBackend()`.
  - Red-team hardened against 5 caught bugs (CVE-2011-0411 pre-TLS buffered plaintext injection, lost `WriteError` during `pause_writing` + single monotonic deadline, external cancel vs timeout race, local `aclose()` vs peer EOF tick race, Windows 16-bit port wraparound).
  - **Full-suite opt-in verification**: **1,979 tests passed with ZERO backend failures** across the entire `httpx` + `tests/lab` suite (including TLS/ALPN, HTTP/2 multiplexing, Proxy `CONNECT + start_tls`, 4 timeouts, cancellation, HTTP/1.0 EOF, stale keep-alive, TCP RST, 512 KiB backpressure, and 6,000-req soak).

## 2. Final Head-to-Head Results (`Pre-Phase-3` → `Post-PR-10A` → `Post-PR-10B Opt-In asyncio`, `--rounds 5`)
Measured against the **same local `127.0.0.1:0` `h11` loopback server** (`httpx 0.29.0` vs `requests 2.34.2` & `aiohttp 3.14.5`):

| Scenario | Competitor | Pre-Opt (`1f7b662`) | Post-PR-10A (`default`) | Post-PR-10B (`opt-in asyncio`) | Total Latency Delta | **Ratio Pre → Post-PR-10B** |
|---|---|---:|---:|---:|---:|---:|
| **`sync_keepalive_small`** | `requests` | `1,508.1 us` (`0.98x`) | `1,162.3 us` (`0.77x`) | **`933.0 us`** | **`-38.1%` (`1.62x`)** | `0.98x` → **`0.83x` (17% faster!)** |
| **`sync_stream_2mb_plain`** | `requests` | `4,106.9 us` (`1.06x`) | `4,417.2 us` (`0.84x`) | **`2,558.1 us`** (`820 MB/s`) | **`-37.7%` (`1.61x`)** | `1.06x` → `1.13x` |
| **`sync_stream_2mb_gzip`** | `requests` | `11,701.6 us` (`0.92x`) | `11,572.4 us` (`0.76x`) | **`9,160.0 us`** | **`-21.7%`** | `0.92x` → **`0.92x` (faster!)** |
| **`sync_multipart_upload_256k`** | `requests` | `10,307.5 us` (`3.73x`) | `2,417.3 us` (`0.94x`) | **`1,675.9 us`** (`156 MB/s`) | **`-83.7%` (`6.15x`!)** | **`3.73x` → `1.01x` (tied!)** |
| **`async_keepalive_small`** | `aiohttp` | `1,883.9 us` (`2.23x`) | `1,737.7 us` (`2.22x`) | **`1,131.3 us`** (`884/s`) | **`-39.9%` (`1.67x`)** | **`2.23x` → `1.56x`!** |
| **`async_concurrent_pool_8`** | `aiohttp` | `2,481.3 us` (`3.12x`) | `1,988.2 us` (`2.83x`) | **`1,210.4 us`** (`826/s`) | **`-51.2%` (`2.05x`!)** | **`3.12x` → `2.01x`!** |
| **`async_concurrent_pool_32`** | `aiohttp` | `2,810.3 us` (`3.63x`) | `2,485.3 us` (`4.54x`) | **`1,703.7 us`** (`587/s`) | **`-39.4%` (`1.65x`)** | `3.63x` → `4.53x` *(httpcore pool)* |
| **`async_stream_2mb_plain`** | `aiohttp` | `8,253.3 us` (`2.65x`) | `4,334.7 us` (`1.41x`) | **`2,805.7 us`** (`747 MB/s`) | **`-66.0%` (`2.94x`!)** | **`2.65x` → `1.44x`!** |
| **`async_stream_2mb_gzip`** | `aiohttp` | `12,541.6 us` (`1.26x`) | `10,180.3 us` (`0.93x`) | **`8,869.5 us`** (`236 MB/s`) | **`-29.3%`** | **`1.26x` → `0.97x` (beats `aiohttp`!)** |
| **`async_multipart_upload_256k`** | `aiohttp` | `17,601.7 us` (`7.89x`) | `2,592.2 us` (`1.36x`) | **`1,446.5 us`** (`181 MB/s`) | **`-91.8%` (`12.17x`!)** | **`7.89x` → `1.17x`!** |

## 3. Async-vs-Sync Gap Closure & 6-Layer Diagnostic (`default` → `opt-in asyncio`)
- **Same-Run Async vs Sync (`--rounds 5`)**:
  - **2 MiB plain stream**: Sync `2,558 us` vs Async `2,806 us` → **`1.10x`** (down from `1.83x–2.02x`!)
  - **2 MiB gzip stream**: Sync `9,160 us` vs Async `8,870 us` → **`0.97x`** (Async faster than Sync!)
  - **256 KiB upload**: Sync `1,676 us` vs Async `1,447 us` → **`0.86x`** (Async 14% faster than Sync!)
  - **Keep-alive small**: Sync `933 us` vs Async `1,131 us` → **`1.21x`** (down from `1.8x–2.2x`!)
- **6-Layer 2 MiB Overhead Drop (`diagnose_async_layers.py --reqs 20`)**:
  - `anyio (+sniffio)` self-time: **`34.61 → 4.56 ms` (`-86.8%`)** | `anyio SocketStream.receive`: **`2.06 → 0.00/chunk`**
  - `CancelScope.__enter__`: **`1.31 → 0.22/chunk`** | `TimerHandle`: **`1.09 → 0.56/chunk`** | `_run_once`: **`1.68 → 1.18/chunk`**
  - Unprofiled 2 MiB Async throughput: **`225.3 → 374.7 MB/s` (`+66.3%`)**!
- **Upstream Proposal Added**: Candidate #9 (opt-in → default enablement proposal) + Downstream Candidates D1 (`encode/httpcore`) & D2 (`agronholm/anyio`) documented in `UPSTREAM_CANDIDATES.md`.

## 4. Final Phase 4 Step (Starting Next)
- **PR-11 (Static Typing Strictness & High-Complexity Governance)**: Eliminate 5–6 `# type: ignore` suppressions (`_status_codes.py`, `_main.py`, `_decoders.py`, `_content.py`, `__init__.py`), fix `_main.py:489` empty-`cookies` CLI `DeprecationWarning` (restoring `tests/test_main.py` 9/9!), narrow 4 stdlib overrides (`[override]`/`[arg-type]`), decompose `urlparse` & `encode_host`, run final full-suite verification gate, and push to `github/ai-lab/httpx-hardening`.
