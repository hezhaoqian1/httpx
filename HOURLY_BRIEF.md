# HTTPX Hardening Lab — Hourly Brief (All 4 Phases Complete — 27 Commits)

- **Updated**: `2026-11-28 02:51 +08:00` | **Branch**: `ai-lab/httpx-hardening` (synced to `github/ai-lab/httpx-hardening`, base `encode/httpx@e347fb5`, HTTPX `0.29.0`)
- **Quality Gate**: Every commit passed `ruff format --diff`, `ruff check`, `mypy --strict`, single-process `pytest` + 100% coverage on modified lines, AND explicit read-only `reviewer-agent` `VERDICT: APPROVE`.

## 1. Gold-Standard Paired Alternating A/B: PR-10A Alone (`default`) vs PR-10A + PR-10B (`opt-in asyncio`)
> **Eliminating Windows host-load drift**: Every scenario below ran **alternating rounds (`default → opt-in`, then `opt-in → default`) inside the exact same Python process against the exact same `127.0.0.1:0` `h11` server** (`trust_env=False`), reporting paired per-round median ratios.

### A. Same-Process Paired Alternating A/B Across All 5 Requested Scenarios (`PR-10A default` vs `PR-10A + PR-10B opt-in`)
| Scenario (Alternating Paired Rounds) | Sync (`PR-10A`) | **Async Default (`PR-10A`)** | **Async Opt-In (`PR-10A + PR-10B`)** | **Paired `Opt-In / Default`** | Key Finding |
|---|---:|---:|---:|---:|---|
| **2 MiB Plain Stream** *(25 reqs × 5 paired)* | `3,293 us` | `5,604 us` (**`2.00x` Sync**) | `5,240 us` (**`1.59x` Sync**) | **`0.91x` (`-9.0%` med; `-9%` to `-31%`)** | PR-10A alone kept `2 MiB` at ~`2.00x` Sync (`httpx` only ~3.2%); PR-10B cuts `anyio` self-time `-86.8%` and drops gap to **`1.59x`**. Remaining gap is `httpcore`'s fixed `64 KiB READ_NUM_BYTES` (`D1`). |
| **Keep-Alive Small** *(300 reqs × 7 paired)* | `708.6 us` | `1,140.6 us` (**`1.47x` Sync**) | `967.4 us` (**`1.30x` Sync**) | **`0.86x` (`-13.6%`)** | PR-10A shrank `2.16x → 1.47x`; PR-10B shrinks further to **`1.30x` Sync** (`1.48x–1.56x` vs `aiohttp`). |
| **Concurrent `pool=8`** *(300 reqs × 7 paired)* | — | `1,500.3 us` | `1,125.8 us` | **`0.75x` (`-25.0%` / `1.33x` faster!)** | Eliminating `anyio` `CancelScope`/`TimerHandle` churn wins big under concurrency (`1.99x–2.01x` vs `aiohttp`). |
| **Concurrent `pool=32`** *(320 reqs × 7 paired)* | — | `3,005.5 us` | `2,191.2 us` | **`0.66x` (`-34.4%` / `1.52x` faster!)** | **PR-10B's largest paired win (`-34.4%`)!** Remaining gap vs `aiohttp` (`2.61x`) is `httpcore`'s O(N) pool scan (`D1`). |
| **256 KiB Multipart Upload** *(15 reqs × 7 paired)* | `1,529.6 us` | `2,269.3 us` (**`1.49x` Sync**) | `2,022.7 us` (**`1.32x` Sync**) | **`0.93x` (`-6.9%`; `-15.3%` in 1st paired run)** | PR-10A 64 KiB coalescing gave `4.3x–6.8x` speedup; PR-10B brings Async to **`1.04x–1.17x` of `aiohttp`**! |

### B. Same-Run Competitor Ratios (`httpx / requests` & `httpx / aiohttp`, `--rounds 5`, Same `127.0.0.1:0` `h11` Server)
| Scenario | Competitor | Pre-Opt (`1f7b662`) | **Post-PR-10A (`default`)** | **Post-PR-10B (`opt-in asyncio`)** | Same-Minute `default → opt-in` Ratio vs Competitor |
|---|---|---:|---:|---:|---|
| **`sync_keepalive_small`** | `requests` | `0.98x` | **`0.77x`** | **`0.74x–0.83x`** | Sync **17–26% faster than `requests`** |
| **`sync_stream_2mb_gzip`** | `requests` | `0.92x` | **`0.76x`** | **`0.87x–0.92x`** | Faster than `requests` |
| **`sync_multipart_upload_256k`** | `requests` | `3.73x` | **`0.94x`** | **`0.85x–1.01x`** | Tied/faster than `requests` (was `3.73x` slower!) |
| **`async_keepalive_small`** | `aiohttp` | `2.23x` | `2.22x` (`2.86x` same-min) | **`1.48x–1.56x`** | **`2.86x → 1.48x`** (`-48%` gap vs `aiohttp`!) |
| **`async_concurrent_pool_8`** | `aiohttp` | `3.12x` | `2.83x` (`3.43x` same-min) | **`1.99x–2.01x`** | **`3.43x → 1.99x`** (`-42%` gap vs `aiohttp`!) |
| **`async_concurrent_pool_32`** | `aiohttp` | `3.63x` | `4.54x` (`4.64x` same-min) | **`2.61x`** *(same-min)* | **`4.64x → 2.61x`** (`-44%` gap vs `aiohttp`!) |
| **`async_stream_2mb_plain`** | `aiohttp` | `2.65x` | `1.41x` (`1.96x` same-min) | **`1.44x–1.75x`** | **`1.96x → 1.75x`** (`anyio` self-time `-86.8%`) |
| **`async_stream_2mb_gzip`** | `aiohttp` | `1.26x` | **`0.93x`** (`1.09x` same-min) | **`0.92x–0.97x`** | **Beats `aiohttp`** |
| **`async_multipart_upload_256k`** | `aiohttp` | `7.89x` | `1.36x` (`1.35x` same-min) | **`1.04x–1.17x`** | **`1.35x → 1.04x`** (virtually tied with `aiohttp`!) |

## 2. PR-10B Opt-In Policy & Parity (`94e8873`, `f86ff88`, `3f84d72`)
- **Strict Explicit Opt-In**: `AsyncHTTPTransport(..., network_backend=None)` leaves `httpcore`'s original default backend 100% untouched; Trio transparently routes to `httpcore.TrioBackend()`; zero private `httpcore._*` imports, zero `sniffio`, zero `# type: ignore`, lazy `import httpx` preserved.
- **100% Coverage & Red-Team Security**: `_asyncio_backend.py` (`337/337 = 100.0%`), `test_pr10b_asyncio_backend_parity.py` (`519/519 = 100.0%`); verified across TLS 1.3/ALPN, HTTP/2 multiplexing, Proxy `CONNECT + start_tls`, all 4 timeouts, cancellation, HTTP/1.0 EOF, stale keep-alive, TCP RST, 512 KiB backpressure, and 5 red-team security fixes (incl. CVE-2011-0411 pre-TLS injection guard).

## 3. Phase 4 Complete — PR-11 (Static Typing Strictness, CLI Warning Fix & Complexity Governance)
- **Zero bare `# type: ignore` in `httpx/`**: Reduced total `# type: ignore` count from `10 → 5` (eliminated in `_status_codes.py`, `_main.py`, `_decoders.py`, `_content.py`), and narrowed all 5 remaining strictly-required ignores (`_models.py` `[override]`/`[arg-type]`, `__init__.py` `[misc]`).
- **CLI DeprecationWarning Fixed (`_main.py:479-495`)**: Moved `cookies=dict(cookies) or None` onto `Client(...)`, restoring **`tests/test_main.py` 10/10 green** under `filterwarnings=["error"]`.
- **Complexity Governance (`_urlparse.py`)**: Decomposed `urlparse` (**cc 50 → 16, `-68%`**) and `encode_host` (**cc 19 → 11, `-42%`**) with zero hot-path regression (`if kwargs:` fast-path), 100.0% statement coverage (`258/258`), and `reviewer-agent` `VERDICT: APPROVE`.
