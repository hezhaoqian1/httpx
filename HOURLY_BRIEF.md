# HTTPX Hardening Lab — Executive Overview & Hourly Brief

- **Updated**: `2026-11-29 01:00 +08:00` | **Branch**: `ai-lab/httpx-hardening` (base `encode/httpx@e347fb5`, HTTPX `0.29.0`; fork remote `github` pending local GCM re-auth for commits #31–#35)
- **Quality Gate**: Every commit passes `ruff format --diff`, `ruff check`, `mypy --strict` (**0 bare `# type: ignore`** in `httpx/`), single-process `pytest` + **100% coverage** on modified/lab lines, AND explicit read-only reviewer `VERDICT: APPROVE`.

> ## Executive Summary (Relative to Upstream `encode/httpx@e347fb5`)
> - **Protocol Security & Reliability Hardening (`PR-1..PR-8`, `PR-12..PR-14`)**: Eliminated P0/P1 vulnerabilities across `DigestAuth` (cross-origin leak/redirect hijack/injection/poisoning), `MultipartStream` (body-level MIME CRLF & boundary smuggling), cross-origin/upgrade `Proxy-Authorization` & `301/302/303 -> GET` body-metadata leaks, cookie origin/prefix/IP/redirect isolation (`_StrictCookiePolicy`, top-level `_api`/CLI scoping), direct+proxy port `>65535` wraparound (`ConnectError` 5-way parity), IPv6/IDNA/authority parsing & `NO_PROXY`/CIDR/`all://**` spoofing, URL password log scrubbing, Sync/Async stream/mount/ASGI/WSGI/upload-generator/pipe leaks (bounded cancellation shielding + 6,000-req loopback soak), RFC 8288 quote/bracket-aware `Link` parsing, and `gzip`/`deflate`/`zstd`/`brotli` integrity.
> - **Measured Real-Socket Performance (`PR-9`, `PR-10A`, `PR-10B` opt-in, `PR-14`)**:
>   - **Sync `Client` vs `requests`**: keep-alive **`17–26%` faster** (`0.74x–0.83x`), 256 KiB multipart upload **`-76.5%` / `4.3x` faster** (`3.73x → 0.94x`, tied/faster than `requests`).
>   - **Async `AsyncClient` (`PR-10A` + opt-in native `asyncio` `PR-10B`, default 100% unchanged)**: 256 KiB upload **`-91.8%` / `12.2x` faster** (`7.89x → 1.04x–1.17x` vs `aiohttp`, virtually tied!), keep-alive **`-13.6%`** (`2.86x → 1.48x` vs `aiohttp`), `pool=8` **`-25.0%`** (`3.43x → 1.99x`), `pool=32` **`-34.4%`** (`4.64x → 2.61x`), TLS 1.3 + HTTP/2 2 MiB stream **`+35.8%`** (`59.0 → 80.1 MB/s`, total CPU `-43.9%`); **1,987 passed / 0 failed** across the entire suite on the opt-in backend.
>   - **HTTP/2 Deep-Dive & Downstream Patches (`PR-14`, `D4`, `D5`)**: Tuned `_asyncio_backend.py` read watermarks (`512K/64K → 2M/512K`, cutting TLS 1.3 H2 2 MiB `pause_reading` `162 → 0` for **`-2.3%` to `-7.1%`** wall-time, Plain H1 2 MiB `-1.3%`); verified upstream patches for `python-hyper/h2` lazy trace (`-12.0%` to **`-13.9%` / `1.16x`**) & `hyperframe` O(1) `DataFrame.__repr__` (`-6.2%` standalone) in `benchmarks/lab/patches/`; diagnosed `encode/httpcore` H2 `O(N²)` upload slicing (**`5.7x–5.8x`** on 2 MiB, **`11.9x`** on 4 MiB) & `_read_lock` HoL (`-80%` tail latency) in `D4`.
>   - **Downstream `encode/httpcore` O(1) Pool Diagnosis & Verified Patch (`D3`)**: Exposed a literal **O(N²) idle-eviction bug** (`connection_pool.py:294`) and **`2×N` `select.select()` syscall storm**; local verified patch (`benchmarks/lab/patches/httpcore_o1_connection_pool.patch`) cuts `pool=32` **`3.12x` faster** (`5.38x → 1.72x` vs `aiohttp`), `saturated 64/32` P95 **`5.14x` lower**, and `select.select()` **`18.6x–90x` fewer syscalls**.
> - **Static Typing & Complexity (`PR-11`)**: Eliminated 5 of 10 `# type: ignore`s (**0 bare ignores** in `httpx/`), fixed CLI empty-`cookies` `DeprecationWarning` (`tests/test_main.py` 10/10 green), slashed `urlparse` cyclomatic complexity **`50 → 16 (-68%)`**.
> - **Ready to Submit Upstream Right Now**:
>   - **3 standalone, zero-conflict `encode/httpx` PR branches pushed to `github` fork**: `upstream/harden-digest-auth` (`7d2405a`), `upstream/harden-multipart-headers` (`c9a1e27`), `upstream/harden-redirect-and-url-parsing` (`a06eb70`).
>   - **Full upstream candidate catalogue + `encode/httpcore` unified patch (`D3`) & `agronholm/anyio` proposal (`D2`)**: documented with reproducers, risk matrices, and benchmarks in [UPSTREAM_CANDIDATES.md](file:///D:/oss-labs/httpx/UPSTREAM_CANDIDATES.md).

## 1. Standalone Upstream PR Branches Pushed to `github` Fork (Ready for `encode/httpx` PRs)
All 3 branches are cut directly from latest upstream `origin/master` (`e347fb5`), have **zero file overlap** with each other, contain zero lab docs, passed `ruff`, `mypy`, 100% modified-line coverage, full upstream offline pytest, and `reviewer-agent` `VERDICT: APPROVE` (pushed strictly to `github` remote, never `origin`):

| Branch (`github`) | Commit | Scope | Upstream Offline Pytest |
|---|---|---|---|
| `upstream/harden-digest-auth` | `7d2405a` | `httpx/_auth.py` (`310/310 = 100%`), `httpx/_utils.py`, `tests/client/test_auth.py` | **1,425 passed** |
| `upstream/harden-multipart-headers` | `c9a1e27` | `httpx/_multipart.py`, `tests/test_multipart.py` | **1,421 passed** |
| `upstream/harden-redirect-and-url-parsing` | `a06eb70` | `httpx/_client.py`, `httpx/_urlparse.py` (`216/216 = 100%`), `httpx/_urls.py`, `tests/client/test_redirects.py`, `tests/models/test_url.py` | **1,435 passed** |

## 2. Formal 5-Round `httpcore` O(1) `AsyncConnectionPool` Prototype Proof (`proto_httpcore_pool.py --rounds 5 --profile`)
Rotating paired same-process rounds against `127.0.0.1:0` `h11` loopback (`httpcore 1.0.9`, `aiohttp 3.14.5`, `trust_env=False`, zero edits to `venv/` or `httpx/`):

| Scenario (`conc/pool`, reqs/rnd) | `httpx_default` (vs `aiohttp`) | `httpx_optin_asyncio` (PR-10B) | **`httpx_o1_pool` (O(1) Pool Only)** | **`httpx_o1_pool_fastlock` (O(1) + FastLock)** | `aiohttp` | `select.select` (`default → o1`) |
|---|---:|---:|---:|---:|---:|---:|
| **`keepalive_small`** (`1/1`, 500) | `2,151 us` (`2.23x`) | `1,918 us` (`1.99x`) | `1,797 us` (`1.87x`) | **`1,630 us` (`1.69x`, `1.32x` faster)** | `962 us` | `1,499 → 1,000` |
| **`concurrent_pool_8`** (`8/8`, 400) | `3,771 us` (`3.73x`) | `2,728 us` (`2.70x`) | **`1,950 us` (`1.93x`, `1.93x` faster)** | **`1,807 us` (`1.79x`, `2.09x` faster)** | `1,010 us` | **`7,769 → 557` (`14x`↓)** |
| **`concurrent_pool_32`** (`32/32`, 640) | `5,087 us` (**`5.38x`**) | `3,780 us` (`4.00x`) | **`1,719 us` (`1.82x`, `2.96x` faster!)** | **`1,625 us` (`1.72x`, `3.12x` faster!)** | `946 us` | **`17,394 → 936` (`18.6x`↓)** |
| **`saturated_conc64_pool32`** (`64/32`, 640) | `3,796 us` (`4.18x`, P95 **`8,373 us`**) | `2,953 us` (`3.25x`) | **`1,568 us` (`1.73x`, P95 `1,628 us` = `5.14x`↓!)** | `1,599 us` (`1.76x`, `2.38x` faster) | `907 us` | **`20,866 → 231` (`90x`↓!)** |

- **Root Cause Confirmed in `encode/httpcore` (`httpcore/_async/connection_pool.py`)**:
  1. Literal **O(N²) idle-eviction bug (`L294`)**: `len([c.is_idle() for c in self._connections]) > self._max_keepalive_connections` omits `if c.is_idle()` (counts total connections & runs O(N²) per acquire/release!).
  2. **O(N) `select.select()` syscall storm (`L288`)**: calls `has_expired()` on every connection on every acquire + release (`17,394–20,866` syscalls per 640 requests → cut **`18.6x–90x`** via O(1) lazy-expiry pop + direct waiter handoff!).
  3. **O(R × N) nested scan (`L302-338`) + 3× unconditional `AsyncShieldCancellation()` + 3× `anyio.Lock`**: `CancelScope.__enter__` slashed `8,656 → 640`, `anyio.Lock` `14,524 → 0`, `httpcore` CPU `30.6% → 11.9%`, `anyio` CPU `15.9% → 1.5–2.1%`.

## 3. Formal 5-Round TLS 1.3 + HTTP/2 & HTTP/1.1 Loopback Benchmark & 6-Layer Profile (`bench_h2_tls_loopback.py --rounds 5 --profile`)
Local `trustme` TLS 1.3 (`OpenSSL 3.5.7`, ALPN `h2, http/1.1`, `127.0.0.1:0`, alternating paired same-process rounds, `trust_env=False`):

| Scenario | Protocol | Reqs/Rnd (Conc) | `default` Med | `opt-in asyncio` Med | Rate (`default → opt-in`) | Speedup / Delta | `httpx` CPU Share | Dominant Layer (`opt-in`) |
|---|---|---:|---:|---:|---:|---:|---:|---|
| **`tls_h2_multiplex_small`** | TLS 1.3 + HTTP/2 | 256 (32) | `1,620.4 us` | `1,595.8 us` | `617 → 627 req/s` | `1.01x` (`-1.5%`) | **`7.5–8.5%`** | `h2/hpack` (**`35.4%`**), `TLS/socket` (`20.5%`), `anyio` `-44.7%` (`108 → 60 ms`) |
| **`tls_h2_stream_2mb`** | TLS 1.3 + HTTP/2 | 8 (1) | `33,905.9 us` | **`24,961.5 us`** | **`59.0 → 80.1 MB/s`** | **`1.36x` (`-26.4%`!)** | **`1.4–2.6%`** | `h2/hpack` (**`43.0%`**, `H2Connection._prepare_for_sending` `15.5%`), `anyio` **`-75.3%`** (`84.2 → 20.8 ms`) |
| **`tls_h1_keepalive_small`** | TLS 1.3 + HTTP/1.1 | 256 (1) | `1,082.3 us` | **`1,001.2 us`** | **`924 → 999 req/s`** | **`1.08x` (`-7.5%`)** | `9.6–12.1%` | `TLS/socket` (`32.7%`), `anyio` **`-60.4%`** (`85.6 → 33.9 ms`) |

- **HTTP/2 Hotspot Diagnosis**: **`httpx`'s own HTTP/2 layer has ZERO major bottlenecks (`1.4–2.6%` CPU on 2 MiB H2 stream, `7.5–8.5%` on 32-way H2 multiplex)**. Pure-Python `h2` + `hpack` + `hyperframe` consumes **`34–43%`** of CPU (`H2Connection._prepare_for_sending`, `hpack.Encoder`/`Decoder`, `FrameBuffer.__next__`, `_reject_illegal_characters`), while opt-in `asyncio` slashes total H2 2 MiB CPU by **`-43.9%`** (`533.3 → 299.1 ms`) and boosts throughput **`+35.8%`** (`59.0 → 80.1 MB/s`).

## 4. Red-Team Spot-Check Gate (PR-12) & Phase 5 Proof Complete (Commits #28–#29)
- **PR-12 (5 Verified P1 Red-Team Spot-Check Fixes — `reviewer-agent` `VERDICT: APPROVE`)**:
  1. `httpx/_client.py`: Strip `Content-Type` (incl. multipart boundary), `Content-Encoding`, `Content-Language`, `Content-Location` on `301/302/303 -> GET` redirects (preserving `307`/`308`).
  2. `httpx/_utils.py`, `_client.py`, `_auth.py`, `_urlparse.py`: IPv6 canonical host comparison (`[2001:0db8::1]` == `[2001:db8::1]`, `[0:0:0:0:0:0:0:1]` -> `[::1]`) + reject `@` in `copy_with(host=/netloc=)` + reject raw `\`/`"`/`|` delimiters in `_encode_punycode_host` fallback.
  3. `httpx/_transports/wsgi.py`, `_content.py`, `_transports/default.py`, `_client.py`: Idempotent PEP 3333 `WSGIByteStream.close()` on exception; deterministic mid-upload generator close (`if self._is_generator and _is_stream_consumed`) with bounded `_shield_cancellation()` in Async while preserving caller-owned `io.BytesIO` and unstarted generators on `ConnectError`.
  4. `httpx/_transports/_asyncio_backend.py`, `_transports/default.py`: Dual-stack `local_address="localhost"` on PR-10B, 5-way `>63-char` ASCII DNS label `ConnectError` parity, and 5-way Windows `uds` `RuntimeError` parity.
  5. `httpx/_decoders.py`: RFC 1952 multi-member `GZipDecoder` loop, `ZStandardDecoder.decode(b"")` empty-body fix + `flush()` `ZstdError -> DecodingError`, CPython `BrotliDecoder.flush()` `is_finished()` truncation guard.
- **Full-Suite & Patched-`httpcore` Proof**:
  - Lab suites (all 100.0% genuine coverage, `0 ruff`, `0 mypy`): `test_pr12_security_and_parity_gate.py` (**434/434**), `test_proto_httpcore_pool_correctness.py` (**602/602**, all 6 concurrency/H2/FIFO scenarios), `test_pr12_h2_resilience_and_edges.py` (**274/274**), `test_pr10b_asyncio_backend_parity.py` (**519/519**).
  - **Stock `httpcore 1.0.9` full offline suite**: **`2,056 passed, 0 failed, 1 skipped`** (67.99s).
  - **Patched `httpcore 1.0.9` (`benchmarks/lab/patches/httpcore_o1_connection_pool.patch` v2 on isolated scratch copy, zero `venv/` edits)**: **`2,056 passed, 0 failed, 1 skipped`** (60.94s — 7.0s faster across `asyncio` + `trio`, H1 + H2, Proxy CONNECT, 6,000-req soak!).
- **Recent Landed Milestones (Commits #30–#35)**:
  - **PR-13 (`7594b80`) & HTTP/2 Upstream Patches (`7755924`)**: Landed O(N) quote/bracket-aware RFC 8288 `_parse_header_links`, `gzip`/`deflate` `eof` truncation checks, and RFC 9110 `x-gzip`/unsupported `Content-Encoding` fallback (`190 failed → 322 passed`, `2,378 passed`); plus verified `h2_lazy_trace_logging.patch` (`-12%..-13.9%`), `hyperframe_bounded_dataframe_repr.patch` (`-6.2%`), and `D4`/`D5` proposals in [UPSTREAM_CANDIDATES.md](file:///D:/oss-labs/httpx/UPSTREAM_CANDIDATES.md).
  - **PR-14 (`15bb8d4`)**: Fixed `_StrictCookiePolicy` host-only/IP/RFC 6265bis prefix isolation & `_api`/CLI cookie origin scoping, direct+proxy port `>65535` wraparound 5-way `ConnectError` parity, `NO_PROXY` IDN/`*.domain`/trailing-dot/IPv4-mapped CIDR/`all://**`, `[Async]IteratorByteStream` active-generator & double-iter cleanup (0 Trio `ResourceWarning`), `peek_filelike_length` pipe/seek handling, `ASGI`/`WSGI` parity, and `_asyncio_backend` `2M/512K` read buffer + double-cancel/poll/`WriteTimeout` hardening (`2,425 passed`, `280/280` modified lines = 100%).
  - **PR-15A (`86bba3a`) & PR-15B (`131339b`) (Decoder Exception-Swallowing & Charset Hardening)**: Eliminated `DeflateDecoder` trailing-garbage drop & Adler-32 raw-deflate bypass + chunk-boundary fallback buffer + consistent repeated `flush()`, `ZStandardDecoder` multi-frame chunk-boundary crash, `TextDecoder` BOM-less `utf-16`/`utf-32` (incl. `flush()` high-surrogate) crash, AND wire-deliverable RFC 2231 `%00` / non-text & disallowed codec crashes + stream leaks + callable `default_encoding` validation (`2,438 passed`, 100% stmt+branch on modified & lab lines).
  - **PR-16A (`_asyncio_backend.py` Quality Audit P1s)**: Fixed post-`WriteTimeout` FD/write-buffer leak via `_abort_transport()` (with `_SSLProtocolTransport` `AttributeError` guard), `timeout=float("nan")` infinite hang (`ValueError` across `connect_tcp`/`start_tls`/`read`/`write`/`sleep`), `start_tls()` `UnicodeError -> ConnectError`, and synchronous `write()` `is_closing()`/`proto.error` detection (**`2,442 passed, 0 failed, 1 skipped`**, `31/31` modified lines + `183/183` test stmts = **100%**).
- **Next Small-Batch Focus (PR-16B — `ASGI`/`WSGI` Stream Lifecycle P1/P2)**: Preserve replayable custom `AsyncByteStream` across `307`/`308` redirects & `401` auth retries in `ASGITransport` and deterministically close inner WSGI iterable generators in `WSGIByteStream.close()`.
