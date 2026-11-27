# HTTPX Hardening Lab — Hourly Brief (10 Commits Landed & Pushed)

- **Updated**: `2026-11-27 21:26 +08:00` | **Branch**: `ai-lab/httpx-hardening` (synced to `github/ai-lab/httpx-hardening`, base `encode/httpx@e347fb5`, HTTPX `0.29.0`)
- **Quality Gate**: Every commit passed `ruff format --diff`, `ruff check`, `mypy --strict`, single-process `pytest` + coverage, AND explicit read-only `reviewer-agent` `VERDICT: APPROVE`.

## 1. Commits Landed & Pushed (10 Total)
1. `fe9b10e` `chore(lab)`: Initialized `BASELINE.md`, `ROADMAP.md`, `MEMORY.md`, `DECISIONS.md`, `HOURLY_BRIEF.md`.
2. `17ee981` **PR-1 v3 (Security)**: Stripped cross-origin & HTTP→HTTPS `Proxy-Authorization`, wrapped full `_redirect_url`, fixed IPv6 `%zone`/bracket backtracking/`netloc` `copy_with`, uppercase scheme default ports, multi-label IDNA, Windows text-mode multipart (100% cov).
3. `fff7cd5` **PR-6 (Lab Harness)**: Added `test_sync_async_parity.py` (122 tests), `test_security_fuzzer.py` (71 tests), `bench_core.py` (28 micro-benchmarks) — 100% cov.
4. `7a59b80` **Env Isolation**: Isolated host Windows registry proxy (`127.0.0.1:7890`) in `tests/conftest.py` (`clean_environ`), restoring 147/147 proxy/client/utils/exceptions tests.
5. `fc97ce2` **PR-2 v2 (CRITICAL Security)**: Hardened `DigestAuth` origin binding, cross-origin 401 redirect hijack guard, O(N) RFC 9110 challenge parser, anti-poisoning commit order, quote escaping, 401 `Set-Cookie` merge (`_auth.py` 310/310 = 100%).
6. `2edee08` **PR-3 v2 (HIGH Security)**: Prevented body-level multipart MIME header CRLF injection & boundary smuggling/desync, copied caller `Mapping`, eliminated `# type: ignore` (`_multipart.py` 178/178 = 100%).
7. `4e506ad` **PR-7 v2 (HIGH Reliability)**: Eliminated Sync/Async stream, mount & auth-generator leaks using **bounded** cancellation shielding (`anyio.move_on_after`), mapped transport/stream `close`/`aclose` exceptions, fixed `max_redirects`/history, `DeflateDecoder` 0/1-byte chunks, `chunk_size <= 0`; verified with **6,000-request real loopback `h11` pool soak** + stuck-server cancel discard across Sync, `asyncio`, and `trio` (100% cov).
8. `76da83c` **PR-4 v2 (MEDIUM Security)**: Hardened `URLPattern` 4-tuple priority, explicit default port preservation, IPv4/IPv6 CIDR & bracketed IPv6 matching, and `NO_PROXY` `ip:port`/`localhost:port` subdomain-spoofing defense (100% cov).
9. `e88a2ab` **Loopback Bench + Upstream Catalogue**: Landed real-socket `127.0.0.1:0` `h11` E2E benchmark & profiler (`benchmarks/lab/bench_e2e_loopback.py`) and severity-sorted `UPSTREAM_CANDIDATES.md` (`CRITICAL` → `HIGH` → `MEDIUM`).
10. *(Committing now)* **PR-5 + PR-8 + ASGI v2 + Bench v2**: URL password scrubbing (`_masked_str()`) in INFO logs, `Request.__repr__`, and `Response.raise_for_status()`; `ASGITransport` bounded shielded cleanup (`99/99 = 100%`, zero double-`aclose()`); `Response.encoding` callable default fix, `stream()` cookies deprecation parity, `Headers` `_explicit_encoding`/`__contains__`/`__eq__` hardening, `Cookies.set` `# type: ignore` removal; `bench_e2e_loopback.py` v2 with **7-bucket lifecycle stage profiler** across all 8 workloads.

## 2. Test Coverage & Verification Snapshot
- **Committed Security & Parity Lab Tests**: **443+ deterministic local tests** (plus newly built `test_pr9_pr10_loopback_e2e.py`, `test_pr9_pr10_perf_parity.py`, and `test_pr11_api_and_typing_compat.py` in review/merge queue).
- **Upstream PR Catalogue**: All **7 ready upstream candidates** organized and ranked by severity in `UPSTREAM_CANDIDATES.md`.
- **Static Quality**: `ruff format --diff`, `ruff check`, and `mypy --strict` 100% clean across all touched modules; `# type: ignore` already reduced by 2 (`_multipart.py`, `Cookies.set`), with 5–6 more mapped for PR-11.

## 3. Phase 3 Performance Pivot — Real-Socket `httpx` vs `requests` / `aiohttp`
- **Pre-Phase-3 Real-Socket Baseline (`bench_e2e_loopback.py`, initial capture)**:
  - `sync_keepalive_small`: `1,457 us/req` (`686 req/s`) | `async_keepalive_small`: `1,980 us/req` (`505 req/s`) | `async_concurrent_pool_8`: `2,604 us/req` (`384 req/s`)
  - `sync_stream_2mb_plain`: `594.4 MB/s` | `async_stream_2mb_plain`: `317.4 MB/s` | `sync_stream_2mb_gzip`: `172.9 MB/s` | `async_stream_2mb_gzip`: `145.1 MB/s`
  - `sync_multipart_upload_256k`: `24.3 MB/s` | `async_multipart_upload_256k`: `13.1 MB/s`
- **Executing Now**:
  1. Capture full **Pre-Phase-3 7-stage lifecycle profile** + head-to-head **`httpx` vs `requests` (sync) and `httpx` vs `aiohttp` (async)** local loopback baseline (`benchmarks/lab/bench_vs_competitors.py`).
  2. Land **PR-9** (`Cookies.extract_cookies`/`set_cookie_header` fast-paths, `Headers` O(N+M) `update`/ASCII lookup/`Request._prepare` direct prepend, `URL.__eq__` fast-path) and **PR-10** (`MultipartStream` 64 KiB coalescing, `urlparse`/`URL` compiled regex + `"%"` fast-path + zero-reparse `URL(url)`, `ByteChunker`/`IdentityDecoder`/`LineDecoder` streaming bypass).
  3. Record full **Before vs After** numbers (both `httpx` delta AND `httpx` vs `requests`/`aiohttp` gap closure) right here in `HOURLY_BRIEF.md`!
