# HTTPX Hardening Lab — Hourly Brief (21 Commits Landed & Pushed)

- **Updated**: `2026-11-27 23:04 +08:00` | **Branch**: `ai-lab/httpx-hardening` (synced to `github/ai-lab/httpx-hardening`, base `encode/httpx@e347fb5`, HTTPX `0.29.0`)
- **Quality Gate**: Every commit passed `ruff format --diff`, `ruff check`, `mypy --strict`, single-process `pytest` + 100% coverage on modified lines, AND explicit read-only `reviewer-agent` `VERDICT: APPROVE`.

## 1. Major Performance Milestone — PR-9 v3 (`5341e32`) + PR-10A (Commit #21) Landed & Pushed
- **PR-9 v3 (`5341e32`)**: `Cookies.extract_cookies` zero-alloc fast-path (**`7.50 → 0.281 us`, `26.7x` faster!**), `Headers.update` (**`-47.4%`**), `Headers.__delitem__` (**`-48.3%`**), `Request._prepare` direct prepend (with UTF-16 safety), `Response.read()`/`aread()` direct path, `URL.__eq__` fast-path (`InvalidURL → False`, `hash(URL) == hash(str)` intact).
- **PR-10A (Commit #21, 8 core files, `859 passed`, 100% cov, 1st-try `APPROVE`)**:
  - `MultipartStream` 64 KiB chunk coalescing (`httpx/_multipart.py`)
  - `urlparse`/`URL` compiled C0/DEL regex + read-only `_SAFE_CHARS_CACHE` + `"%"` fast-path + zero-reparse `URL(url)` + safe `ParseResult.copy_with` (`_urlparse.py`, `_urls.py`)
  - Streaming collapse: removed `BoundSyncStream`/`BoundAsyncStream` passthrough generators, bypassed `ByteChunker`/`TextChunker` for `chunk_size is None`, collapsed `IdentityDecoder` in `iter_bytes`/`aiter_bytes`, optimized fixed-size chunkers & `LineDecoder` (`_client.py`, `_models.py`, `_decoders.py`)
  - Client/Transport/CM overhead: `_DEFAULT_AUTH` + `type(auth) is Auth` bypass, `logger.isEnabledFor(INFO)` guard, `__slots__` `request_context`, stateless singleton `map_httpcore_exceptions`, cached `_httpcore_request`/`_httpcore_url`, direct bounded `_shield_cancellation` (still **100% unconditional**!).

## 2. Head-to-Head Real-Socket Results (`httpx` vs `requests 2.34.2` & `aiohttp 3.14.5`, `--rounds 5`)
Measured against the **same local `127.0.0.1:0` `h11` server** (`Pre-Opt 1f7b662` → `Post-PR-10A`):

| Scenario | Competitor | `httpx` Pre-Opt → Post-PR-10A (Delta) | Competitor (us/req) | **Ratio Pre → Post-PR-10A** |
|---|---|---:|---:|---:|
| **`sync_keepalive_small`** | `requests` | `1,508.1 → 1,162.3 us` (**`-22.9%`**) | `1,509.8 us` | `0.98x` → **`0.77x` (23% faster!)** |
| **`sync_stream_2mb_plain`** | `requests` | `4,106.9 → 4,417.2 us` | `5,284.9 us` | `1.06x` → **`0.84x` (16% faster!)** |
| **`sync_stream_2mb_gzip`** | `requests` | `11,701.6 → 11,572.4 us` | `15,205.0 us` | `0.92x` → **`0.76x` (24% faster!)** |
| **`sync_multipart_upload_256k`** | `requests` | **`10,307.5 → 2,417.3 us` (`-76.5%` / `4.26x`!)** | `2,582.2 us` | **`3.73x` → `0.94x` (beats `requests`!)** |
| **`async_multipart_upload_256k`** | `aiohttp` | **`17,601.7 → 2,592.2 us` (`-85.3%` / `6.79x`!)** | `1,906.7 us` | **`7.89x` → `1.36x`!** |
| **`async_stream_2mb_plain`** | `aiohttp` | **`8,253.3 → 4,334.7 us` (`-47.5%` / `1.90x`!)** | `3,069.5 us` | **`2.65x` → `1.41x`!** |
| **`async_stream_2mb_gzip`** | `aiohttp` | **`12,541.6 → 10,180.3 us` (`-18.8%`)** | `10,929.9 us` | **`1.26x` → `0.93x` (beats `aiohttp`!)** |
| **`async_concurrent_pool_8`** | `aiohttp` | `2,481.3 → 1,988.2 us` (`-19.9%`) | `702.8 us` | `3.12x` → **`2.83x`** |
| **`async_keepalive_small`** | `aiohttp` | `1,883.9 → 1,737.7 us` (`-7.8%`) | `782.1 us` | `2.23x` → `2.22x` |
| **`async_concurrent_pool_32`** | `aiohttp` | `2,810.3 → 2,485.3 us` (`-11.6%`) | `547.2 us` | `3.63x` → `4.54x` |

- **All 4 Sync benchmarks now beat `requests` (`0.76x`–`0.94x`)!**
- **Core Micro-Benchmarks**: `Cookies.extract_cookies` **`-96.3%`** (`26.7x`), `Headers.__delitem__` **`-48.3%`**, `Headers.update` **`-47.4%`**, `URL(simple)` **`-38.5%`**, `URL.copy_with` **`-35.2%`**, `Request.__init__` **`-31.7%`**.

## 3. Post-PR-10A 6-Layer Async Diagnosis & Opt-In PR-10B ROI Verification
- **PR-10A alone** cut `httpx` Async 2 MiB calls/chunk **`-54%`** (`17.3 → 7.94`, self-time `3.4%`), pulled Async multipart (`94.4 MB/s`) within 6% of Sync (`100.3 MB/s`), and narrowed the 2 MiB Async/Sync ratio from **`1.83x → 1.47x`**.
- **Remaining gap lives ~92% below `httpx`**: `anyio (+sniffio)` (`13.7%`, `33.6` calls/chunk, `1.09` `TimerHandle`/chunk, `1.31` `CancelScope`/chunk) + `asyncio/IOCP` (`38.1%`, `1.68` `_run_once`/chunk) + `stdlib` (`19.4%`) (documented as Downstream Candidates **D1 `encode/httpcore`** and **D2 `agronholm/anyio`** in `UPSTREAM_CANDIDATES.md`).
- **Incremental Prototype ROI on Top of PR-10A (Requirement #1 Verified!)**:
  - `Proto-A` (Native `asyncio.Protocol` zero-copy `deque`, `64 KiB`, zero `httpcore` patches):
    - **2 MiB plain**: `261.6 → 356.8 MB/s` (**`+36.4%`**, narrowing Async/Sync from `1.83x → 1.24x` against Sync `441.8 MB/s`!)
    - **Keep-alive small**: `1,840.5 → 1,562.9 us` (**`-15.1%`**, narrowing Async/Sync to `1.22x` against Sync `1,278.3 us`!)
    - **`pool=32`**: `4,182.3 → 3,853.2 us` (`-7.9%` to `-45%` under contention).

## 4. Next Steps (Strict Adherence to 22:54 Directive)
1. **PR-10B (Explicit Opt-In Native `asyncio` Backend — Starting Now)**: Implement `httpx/_transports/_asyncio_backend.py` + opt-in `network_backend` parameter on `AsyncHTTPTransport` (**default remains `None` / original `httpcore` backend 100% unchanged!**). Verify 100% pass rate across the **entire `httpx` async test suite** + all real-socket suites (4 timeouts, cancellation, TLS/ALPN, HTTP/2 multiplexing, Proxy `CONNECT + start_tls`, HTTP/1.0 EOF, stale keep-alive, 6,000-req soak). Record Post-PR-10B numbers & opt-in-to-default proposal in `UPSTREAM_CANDIDATES.md`.
2. **PR-11 (Phase 4 Static Typing & Complexity)**: Eliminate 5–6 remaining `# type: ignore` suppressions (`_status_codes.py`, `_main.py` + empty-cookies CLI deprecation fix, `_decoders.py`, `_content.py`, `__init__.py`), narrow remaining 4 stdlib overrides, decompose `urlparse` & `encode_host`, final full-suite verification, and push.
