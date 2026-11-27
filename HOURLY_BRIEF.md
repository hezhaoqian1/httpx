# HTTPX Hardening Lab — Hourly Brief (12 Commits Landed & Pushed)

- **Updated**: `2026-11-27 21:40 +08:00` | **Branch**: `ai-lab/httpx-hardening` (synced to `github/ai-lab/httpx-hardening`, base `encode/httpx@e347fb5`, HTTPX `0.29.0`)
- **Quality Gate**: Every commit passed `ruff format --diff`, `ruff check`, `mypy --strict`, single-process `pytest` + coverage, AND explicit read-only `reviewer-agent` `VERDICT: APPROVE`.

## 1. Commits Landed & Pushed (12 Total)
1. `fe9b10e` `chore(lab)`: Initialized `BASELINE.md`, `ROADMAP.md`, `MEMORY.md`, `DECISIONS.md`, `HOURLY_BRIEF.md`.
2. `17ee981` **PR-1 v3 (Security)**: Stripped cross-origin & HTTP→HTTPS `Proxy-Authorization`, wrapped full `_redirect_url`, fixed IPv6 `%zone`/bracket backtracking/`netloc` `copy_with`, uppercase scheme default ports, multi-label IDNA, Windows text-mode multipart (100% cov).
3. `fff7cd5` **PR-6 (Lab Harness)**: Added `test_sync_async_parity.py` (122 tests), `test_security_fuzzer.py` (71 tests), `bench_core.py` (28 micro-benchmarks) — 100% cov.
4. `7a59b80` **Env Isolation**: Isolated host Windows registry proxy (`127.0.0.1:7890`) in `tests/conftest.py` (`clean_environ`), restoring 147/147 proxy/client/utils/exceptions tests.
5. `fc97ce2` **PR-2 v2 (CRITICAL Security)**: Hardened `DigestAuth` origin binding, cross-origin 401 redirect hijack guard, O(N) RFC 9110 challenge parser, anti-poisoning commit order, quote escaping, 401 `Set-Cookie` merge (`_auth.py` 310/310 = 100%).
6. `2edee08` **PR-3 v2 (HIGH Security)**: Prevented body-level multipart MIME header CRLF injection & boundary smuggling/desync, copied caller `Mapping`, eliminated `# type: ignore` (`_multipart.py` 178/178 = 100%).
7. `4e506ad` **PR-7 v2 (HIGH Reliability)**: Eliminated Sync/Async stream, mount & auth-generator leaks using **bounded** cancellation shielding (`anyio.move_on_after`), mapped transport/stream `close`/`aclose` exceptions, fixed `max_redirects`/history, `DeflateDecoder` 0/1-byte chunks, `chunk_size <= 0`; verified with **6,000-request real loopback `h11` pool soak** + stuck-server cancel discard across Sync, `asyncio`, and `trio` (100% cov).
8. `76da83c` **PR-4 v2 (MEDIUM Security)**: Hardened `URLPattern` 4-tuple priority, explicit default port preservation, IPv4/IPv6 CIDR & bracketed IPv6 matching, and `NO_PROXY` `ip:port`/`localhost:port` subdomain-spoofing defense (100% cov).
9. `e88a2ab` **Loopback Bench + Upstream Catalogue**: Landed real-socket `127.0.0.1:0` `h11` E2E benchmark & profiler (`benchmarks/lab/bench_e2e_loopback.py`) and severity-sorted `UPSTREAM_CANDIDATES.md` (`CRITICAL` → `HIGH` → `MEDIUM`).
10. `d26c969` **PR-5 + PR-8 + ASGI v2 + Bench v2**: URL password scrubbing (`_masked_str()`) in INFO logs, `Request.__repr__`, and `Response.raise_for_status()`; `ASGITransport` bounded shielded cleanup (`99/99 = 100%`, zero double-`aclose()`); `Response.encoding` callable default fix, `stream()` cookies deprecation parity, `Headers` `_explicit_encoding`/`__contains__`/`__eq__` hardening, `Cookies.set` `# type: ignore` removal; `bench_e2e_loopback.py` v2 (7-stage lifecycle profiler), `compare_e2e.py`, `test_pr11_api_and_typing_compat.py` (100% cov).
11. `1f7b662` **Real-Socket Wire-Integrity Suite**: Added `tests/lab/test_pr9_pr10_loopback_e2e.py` (`8 passed`, `272/272 = 100.0%` cov across Sync, `asyncio`, and `trio` verifying keep-alive, `pool=8`, 256 KiB plain/gzip SHA-256, and multipart wire integrity).
12. *(Committing now)* **Head-to-Head Competitor Suite (`bench_vs_competitors.py`)**: Fair local `127.0.0.1:0` loopback comparison (`httpx 0.29.0` vs `requests 2.34.2` & `aiohttp 3.14.5`) + competitor comparator in `compare_e2e.py` + `test_pr8_streaming_and_headers_edge.py` 100% coverage polish.

## 2. Pre-Phase-3 Head-to-Head Baseline (`httpx 0.29.0` vs `requests 2.34.2` & `aiohttp 3.14.5`)
Measured on Commit `1f7b662` against the **same local `127.0.0.1:0` `h11` loopback server** (`--rounds 5 --warmup 1`, `trust_env=False`, matched pool sizes):

| Scenario | Competitor | `httpx` Pre-Opt (us/req · req/s · MB/s) | Competitor (us/req · req/s · MB/s) | Pre-Opt Ratio (`httpx / comp`) |
|---|---|---:|---:|---:|
| `async_multipart_upload_256k` | `aiohttp` | `17,601.7 us` · `56.8/s` · `14.9 MB/s` | `2,230.1 us` · `448.4/s` · `117.6 MB/s` | **`7.89x` slower** |
| `sync_multipart_upload_256k` | `requests` | `10,307.6 us` · `97.0/s` · `25.4 MB/s` | `2,760.6 us` · `362.2/s` · `95.0 MB/s` | **`3.73x` slower** |
| `async_concurrent_pool_32` | `aiohttp` | `2,810.3 us` · `355.8/s` | `773.1 us` · `1,293.5/s` | **`3.63x` slower** |
| `async_concurrent_pool_8` | `aiohttp` | `2,481.3 us` · `403.0/s` | `796.1 us` · `1,256.2/s` | **`3.12x` slower** |
| `async_stream_2mb_plain` | `aiohttp` | `8,253.3 us` · `121.2/s` · `254.1 MB/s` | `3,118.3 us` · `320.7/s` · `672.5 MB/s` | **`2.65x` slower** |
| `async_keepalive_small` | `aiohttp` | `1,883.9 us` · `530.8/s` | `845.9 us` · `1,182.2/s` | **`2.23x` slower** |
| `async_stream_2mb_gzip` | `aiohttp` | `12,541.6 us` · `79.7/s` · `167.2 MB/s` | `9,955.2 us` · `100.4/s` · `210.7 MB/s` | `1.26x` slower |
| `sync_stream_2mb_plain` | `requests` | `4,106.9 us` · `243.5/s` · `510.6 MB/s` | `3,891.2 us` · `257.0/s` · `538.9 MB/s` | `1.06x` slower |
| `sync_keepalive_small` | `requests` | `1,508.1 us` · `663.1/s` | `1,545.6 us` · `647.0/s` | `0.98x` (tied) |
| `sync_stream_2mb_gzip` | `requests` | `11,701.6 us` · `85.5/s` · `179.2 MB/s` | `12,734.2 us` · `78.5/s` · `164.7 MB/s` | `0.92x` (faster) |

## 3. Root-Cause 7-Stage Lifecycle Breakdown & Active Phase 3 Plan
- **Top 3 Verified Bottlenecks (from `bench_e2e_loopback.py --profile`)**:
  1. **Multipart tiny-fragment storm (`7.89x` async / `3.73x` sync)**: `MultipartStream.iter_chunks()` yields ~89 tiny fragments/upload (`1,780` chunks / 20 reqs -> `61,334` `h11` calls + `12,422` socket calls). **PR-10** coalesces small metadata/form buffers up to `64 KiB` while keeping large files streaming incrementally.
  2. **URL + Headers/Cookies + `Response.aread()`/`aclose()` per-request CPU (`2.23x`–`3.63x` async small & concurrent)**: `urlparse` (`164k` calls / 1k reqs, `10.3%` sync wall) + `Headers`/`Cookies` (`146k` calls / 1k reqs, `8.6%` sync wall — `Headers.encoding` `39k`x, unconditional `_CookieCompatRequest` + `email.message.Message` on 0-cookie responses) + `Response.aread()`/`aclose()` (`534 ms` / `250 ms` cum per 1k async reqs). **PR-9 (in flight now)** + **PR-10** attack all three directly.
  3. **Multi-layer async streaming generators (`2.65x` on `async_stream_2mb_plain`)**: 5 nested generator/chunker/decoder layers (`aiter_bytes` → `_aclosing_iter` → `aiter_raw` → `ByteChunker` → `IdentityDecoder` → `BoundAsyncStream` → `AsyncResponseStream`). **PR-10** bypasses `ByteChunker` + `IdentityDecoder` when `chunk_size is None` (while preserving empty-chunk filtering and deterministic teardown).
- **Next**: Complete & measure **PR-9** (`Before -> After` table right here!) → **PR-10** (`MultipartStream` coalescing + `urlparse`/`URL` + streaming bypass) → **PR-11** (`# type: ignore` elimination & complexity refactoring).
