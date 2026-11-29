# HTTPX Hardening Lab — Executive Overview & Hourly Brief

- **Updated**: `2026-11-29 10:02 +08:00` | **Branch**: `ai-lab/httpx-hardening` (base `encode/httpx@e347fb5`, HTTPX `0.29.0`; fork remote `github` pending local GCM re-auth for commits #31–#48)
- **Quality Gate**: Every commit passes `ruff format --diff`, `ruff check`, `mypy --strict` (**0 bare `# type: ignore`** in `httpx/`), single-process `pytest` + **100% coverage** on modified/lab lines, AND explicit read-only reviewer `VERDICT: APPROVE`.

> ## Executive Summary (Relative to Upstream `encode/httpx@e347fb5`)
> - **Protocol Security & Reliability Hardening (`PR-1..PR-8`, `PR-12..PR-14`)**: Eliminated P0/P1 vulnerabilities across `DigestAuth` (cross-origin leak/redirect hijack/injection/poisoning), `MultipartStream` (body-level MIME CRLF & boundary smuggling), cross-origin/upgrade `Proxy-Authorization` & `301/302/303 -> GET` body-metadata leaks, cookie origin/prefix/IP/redirect isolation (`_StrictCookiePolicy`, top-level `_api`/CLI scoping), direct+proxy port `>65535` wraparound (`ConnectError` 5-way parity), IPv6/IDNA/authority parsing & `NO_PROXY`/CIDR/`all://**` spoofing, URL password log scrubbing, Sync/Async stream/mount/ASGI/WSGI/upload-generator/pipe leaks (bounded cancellation shielding + 6,000-req loopback soak), RFC 8288 quote/bracket-aware `Link` parsing, and `gzip`/`deflate`/`zstd`/`brotli` integrity.
> - **Measured Real-Socket Performance (`PR-9`, `PR-10A`, `PR-10B` opt-in, `PR-14`)**:
>   - **Sync `Client` vs `requests`**: keep-alive **`17–26%` faster** (`0.74x–0.83x`), 256 KiB multipart upload **`-76.5%` / `4.3x` faster** (`3.73x → 0.94x`, tied/faster than `requests`).
>   - **Async `AsyncClient` (`PR-10A` + opt-in native `asyncio` `PR-10B`, default 100% unchanged)**: 256 KiB upload **`-91.8%` / `12.2x` faster** (`7.89x → 1.04x–1.17x` vs `aiohttp`, virtually tied!), keep-alive **`-13.6%`** (`2.86x → 1.48x` vs `aiohttp`), `pool=8` **`-25.0%`** (`3.43x → 1.99x`), `pool=32` **`-34.4%`** (`4.64x → 2.61x`), TLS 1.3 + HTTP/2 2 MiB stream **`+35.8%`** (`59.0 → 80.1 MB/s`, total CPU `-43.9%`); **1,987 passed / 0 failed** across the entire suite on the opt-in backend.
>   - **HTTP/2 Deep-Dive & Downstream Patches (`PR-14`, `D4`, `D5`)**: Tuned `_asyncio_backend.py` read watermarks (`512K/64K → 2M/512K`, cutting TLS 1.3 H2 2 MiB `pause_reading` `162 → 0` for **`-2.3%` to `-7.1%`** wall-time, Plain H1 2 MiB `-1.3%`); verified upstream patches for `python-hyper/h2` lazy trace (`-12.0%` to **`-13.9%` / `1.16x`**) & `hyperframe` O(1) `DataFrame.__repr__` (`-6.2%` standalone) in `benchmarks/lab/patches/`; diagnosed `encode/httpcore` H2 `O(N²)` upload slicing (**`5.7x–5.8x`** on 2 MiB, **`11.9x`** on 4 MiB) & `_read_lock` HoL (`-80%` tail latency) in `D4`.
>   - **Downstream `encode/httpcore` O(1) Pool Diagnosis & Verified Patch (`D3`)**: Exposed a literal **O(N²) idle-eviction bug** (`connection_pool.py:294`) and **`2×N` `select.select()` syscall storm**; local verified patch (`benchmarks/lab/patches/httpcore_o1_connection_pool.patch`) cuts `pool=32` **`3.12x` faster** (`5.38x → 1.72x` vs `aiohttp`), `saturated 64/32` P95 **`5.14x` lower**, and `select.select()` **`18.6x–90x` fewer syscalls**.
> - **Static Typing & Complexity (`PR-11`)**: Eliminated 5 of 10 `# type: ignore`s (**0 bare ignores** in `httpx/`), fixed CLI empty-`cookies` `DeprecationWarning` (`tests/test_main.py` 10/10 green), slashed `urlparse` cyclomatic complexity **`50 → 16 (-68%)`**.
> - **Decoder Exception-Swallowing Audit — Final Conclusion (CLOSED, 0 Remaining Paths)**: Exhaustive audit of `httpx/_decoders.py`, `httpx/_models.py`, and all 155 `except`/`errors=` sites across `httpx/` plus adversarial live probes (1-byte same/next-chunk trailing `0x00`/`0x06`/`0xff`, multi-member truncation, corrupt CRC/ISIZE/Adler-32/xxhash, Zstd skippable+garbage, split-chunk BOM-less UTF-16/32, non-text/disallowed codecs) confirmed **all discovered swallowing/silent-degradation paths are fixed and closed** across PR-15A (`86bba3a`), PR-15B (`131339b`), and PR-17B (`5e39b75`); every corrupt/truncated stream raises `DecodingError`/`LookupError` and closes the underlying stream deterministically.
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
- **Recent Landed Milestones (Commits #30–#47)**:
  - **PR-13 (`7594b80`) & HTTP/2 Upstream Patches (`7755924`)**: Landed O(N) quote/bracket-aware RFC 8288 `_parse_header_links`, `gzip`/`deflate` `eof` truncation checks, and RFC 9110 `x-gzip`/unsupported `Content-Encoding` fallback (`190 failed → 322 passed`, `2,378 passed`); plus verified `h2_lazy_trace_logging.patch` (`-12%..-13.9%`), `hyperframe_bounded_dataframe_repr.patch` (`-6.2%`), and `D4`/`D5` proposals in [UPSTREAM_CANDIDATES.md](file:///D:/oss-labs/httpx/UPSTREAM_CANDIDATES.md).
  - **PR-14 (`15bb8d4`)**: Fixed `_StrictCookiePolicy` host-only/IP/RFC 6265bis prefix isolation & `_api`/CLI cookie origin scoping, direct+proxy port `>65535` wraparound 5-way `ConnectError` parity, `NO_PROXY` IDN/`*.domain`/trailing-dot/IPv4-mapped CIDR/`all://**`, `[Async]IteratorByteStream` active-generator & double-iter cleanup (0 Trio `ResourceWarning`), `peek_filelike_length` pipe/seek handling, `ASGI`/`WSGI` parity, and `_asyncio_backend` `2M/512K` read buffer + double-cancel/poll/`WriteTimeout` hardening (`2,425 passed`, `280/280` modified lines = 100%).
  - **PR-15A (`86bba3a`) & PR-15B (`131339b`) (Decoder Exception-Swallowing & Charset Hardening)**: Eliminated `DeflateDecoder` trailing-garbage drop & Adler-32 raw-deflate bypass + chunk-boundary fallback buffer + consistent repeated `flush()`, `ZStandardDecoder` multi-frame chunk-boundary crash, `TextDecoder` BOM-less `utf-16`/`utf-32` (incl. `flush()` high-surrogate) crash, AND wire-deliverable RFC 2231 `%00` / non-text & disallowed codec crashes + stream leaks + callable `default_encoding` validation (`2,438 passed`, 100% stmt+branch on modified & lab lines).
  - **PR-16A (`7b46883`) & PR-16B (`b3f1948`) (`ASGI`/`WSGI` & `_asyncio_backend` Quality Audit Fixes)**: Fixed `_asyncio_backend` post-`WriteTimeout` FD/write-buffer leak via `_abort_transport()` (with `_SSLProtocolTransport` `AttributeError` guard), `timeout=float("nan")` hang (`ValueError`), `start_tls()` `UnicodeError -> ConnectError`, and sync `write()` closing/error detection; plus preserved replayable custom `AsyncByteStream` across `307`/`308` redirects in `ASGITransport` and deterministically closed inner WSGI iterable generators in `WSGIByteStream.close()` (`2,445 passed`, 100% stmt+branch on modified & lab lines).
  - **PR-17A (`e85f8eb`) & PR-17B (`5e39b75`) (Links/Fast-Paths/Atomic `Headers.update` & Final Decoder Edge Hardening)**: Enforced RFC 8288 §3.3/§3.4.1 case-insensitive link params, first-occurrence precedence (`rel`/`title`/`title*`/`type`/`media`), and per-header `Link` isolation; coerced single-chunk & `ByteChunker` `bytearray`/`memoryview` to immutable `bytes`; added exact-type & instance-shadowing guards to `Response` & `Cookies.extract_cookies`; made cross-encoding `Headers.update()` transcode atomically; restricted `Content-Encoding` whitespace to strict RFC 9110 OWS (`" \t"`); added `BrotliDecoder`/`ZStandardDecoder` post-`flush()` & `brotli < 1.2.1`/`brotlicffi` defense-in-depth; and rejected non-text codecs up front in `TextDecoder.__init__()` (`2,456 passed`, 100% stmt+branch — **all audited decoder exception-swallowing paths 100% closed**).
  - **PR-18A (`c0a42e6`) & PR-18B (`1be167b`) (`Client`/`URL`/`Proxy`/`DigestAuth`/`Multipart` Hardening)**: Updated auto-populated `Host` on canonical IPv6 same-origin redirects while preserving custom `Host`; gated default-auth fast path on `_DEFAULT_AUTH` sentinel + class guards; restored immediate `TooManyRedirects` for `max_redirects < 0`; closed both `URL.__eq__()` transitivity ambiguities (`//` and schemeless `:`); redacted sensitive headers (`Proxy-Authorization`/`Authorization`) in `Proxy.__repr__()`; made `DigestAuth._resolve_qop()` case-insensitive per RFC 7616; and replaced naive multipart boundary splitting with an O(N) quote-aware scanner preserving unclosed-quote rejection (`2,471 passed`, 100% stmt+branch).
  - **PR-19A (`bb62da4`) (`base_url`/Redirect Hardening & Proxy Option Forwarding)**: Fixed `_enforce_trailing_slash`/`_merge_url` so `base_url` query strings, `%2F` paths, raw percent-encoded `#fragments` (preserving `raw_path`-only fast path), and scheme-relative `//host` URLs merge cleanly without corruption; hardened `_redirect_url()` to reject conflicting duplicate `Location` headers and preserve `:port` on same-scheme hostless redirects; and wired `retries`/`local_address`/`uds` forwarding into `HTTPProxy`/`AsyncHTTPProxy`/`SOCKSProxy`/`AsyncSOCKSProxy` (`2,476 passed, 0 failed, 1 skipped`, 100% stmt+branch).
  - **PR-19B (`25e002b`) (Multipart Boundary Edge Hardening & Decoder Exception-Swallowing Re-Audit)**: Hardened `get_multipart_boundary_from_content_type()` to reject non-OWS trailing junk/CRLF/NUL/adjacent quotes after closing `"` (preserving raw malformed bytes so `MultipartStream` raises `ValueError`) and detect conflicting duplicate `boundary=` parameters across the full parameter scan (`boundary=first; boundary=second`, empty vs non-empty) while preserving identical duplicates and PR-3 single-empty-boundary contracts (`2,513 passed, 0 failed, 1 skipped`, 100% stmt+branch).
  - **PR-19C (`b1b01d8`) (`URL.copy_with` Credential Preservation & Punycode Fallback STD3/LDH Hardening)**: Extracted `_merge_userinfo_credentials()` + `_validate_component_text()` in `httpx/_urlparse.py` so updating only `username=` or only `password=` preserves the untouched sibling credential losslessly while rejecting control chars/oversized inputs before quoting; tightened `_encode_punycode_host()` IDNA-2003 fallback to strict STD3/LDH labels (`2,548 passed, 0 failed, 1 skipped`, 100% stmt+branch).
  - **Track B — `encode/httpcore` D4 Verified HTTP/2 Patch (`39048b3`, `benchmarks/lab/patches/httpcore_h2_upload_and_hol.patch` + `tests/lab/test_httpcore_h2_patch.py`, zero `httpx/`/`venv/` edits)**: Landed `scripts/unasync`-identical Sync/Async patch (`453/453` lines 1:1 parity, composes cleanly with D3 `httpcore_o1_connection_pool.patch`) implementing M2 `memoryview` windowed upload framing (`4.02x` fewer writes on 2 MiB), M1 non-HoL reader/waiter coordinator (`_flow_epoch` baton handoff, `RST_STREAM` flow-blocked upload unblocking via `_check_stream_reset`, atomic `_events` commit under `_read_coord_lock`, per-stream `ReadTimeout` isolation without poisoning siblings), C1 zero empty writes (`0` vs `>0`), C2+C3 coupled `READ_NUM_BYTES=256 KiB` + `MAX_FRAME_SIZE=65536` + explicit `max_inbound_frame_size=65536` (`FrameTooLargeError` guard) + `4 MiB` `INITIAL_WINDOW_SIZE` (zero per-stream `WINDOW_UPDATE`), and C4 `_sent_connection_init` ordering & fast-path guard. Verified `8/8` (`711/711` stmts + `98/98` branches = **100%** across `asyncio`, `trio`, and multithreaded Sync), stock full offline **`2,556 passed, 0 failed`**, isolated D4-patched full offline **`2,548 passed, 0 failed`** (`SHA256 venv` unchanged), `VERDICT: APPROVE`.
  - **PR-20A (`c8f0d7e`) (`QueryParams.__hash__`, `URL.join()` Hijack Guard & `Timeout`/`Limits` Validation)**: Fixed `QueryParams.__hash__()` to hash `tuple(sorted(self.multi_items()))` (restoring `a == b => hash(a) == hash(b)` across reordered keys/values); hardened `URL.join()` directly on `ParseResult` to block both schemeless colon-in-first-segment relative-path scheme hijacks (preserving `//` on Python 3.12 and single-segment relative bases) and schemed authority-less `//` host hijacks; and validated `Timeout`/`Limits` against `float("nan")`, malformed tuple lengths (`<2` or `>4`), mixed `Timeout`/tuple + kwarg overrides (`ValueError` safe under `python -O`), and negative `max_connections`/`max_keepalive_connections` (**`2,577 passed, 0 failed, 1 skipped`**, 100% stmt+branch on modified & lab lines, `VERDICT: APPROVE`).

## 5. Decoder Exception-Swallowing Audit — Final Conclusion (`CLOSED`)
- **Final Verdict**: **0 remaining exception-swallowing paths** across `httpx/_decoders.py`, `httpx/_models.py`, and all 155 `except`/`errors=` sites in `httpx/`.
- **All Found Paths Fixed & Covered by Minimal Reproducers**:
  - **PR-15A (`86bba3a`)** (`tests/lab/test_pr15a_decoders_integrity.py`): `DeflateDecoder` trailing-garbage drop, corrupt Adler-32 raw-deflate fallback bypass, chunk-boundary fallback buffer, repeated `flush()` on truncated stream; `ZStandardDecoder` chunk-boundary multi-frame/skippable `eof` reset; `TextDecoder` BOM-less `utf-16`/`utf-32` (including `flush()` high-surrogate) lossless replay with re-raise on all other `UnicodeError`s.
  - **PR-15B (`131339b`)** (`tests/lab/test_pr15b_charset_decoding.py`): `_parse_content_type_charset` RFC 2231 `%00` `ValueError` guard, `_is_known_encoding` rejection of non-text/disallowed codecs (`hex`, `base64`, `bz2`, `zlib`, `idna`, `punycode`, `undefined`), and `Response.encoding` validation of callable `default_encoding`.
  - **PR-17B (`5e39b75`)** (`tests/lab/test_pr17b_decoder_edge_hardening.py`): `BrotliDecoder` & `ZStandardDecoder` post-`flush()` rejection + `brotli < 1.2.1`/`brotlicffi` guards, `TextDecoder.__init__()` up-front `LookupError` on non-text codecs, strict RFC 9110 OWS (`" \t"`) in `Response._get_content_decoder()`, and immutable `bytes` coercion in `ByteChunker`.
- **Minimal Reproducer (Previously Swallowed on Upstream `e347fb5`, All Verified Rejected After PR-15A/15B/17B)**:
  ```python
  import brotli, zlib, httpx
  from httpx._decoders import BrotliDecoder, DeflateDecoder, TextDecoder

  # 1. Deflate trailing garbage & corrupt Adler-32 (previously swallowed / fell back to raw deflate)
  bad_adler = bytearray(zlib.compress(b"hello")); bad_adler[-1] ^= 0xFF
  for payload in (zlib.compress(b"hello") + b"TRAILING", bytes(bad_adler)):
      try:
          DeflateDecoder().decode(payload)
          raise AssertionError("expected DecodingError")
      except httpx.DecodingError:
          pass

  # 2. Truncated deflate repeated flush() (previously returned b"" on 2nd flush)
  dd = DeflateDecoder(); dd.decode(zlib.compress(b"hello")[:-2])
  for _ in range(2):
      try:
          dd.flush(); raise AssertionError("expected DecodingError")
      except httpx.DecodingError:
          pass

  # 3. Brotli post-flush decode & non-text TextDecoder codec (previously accepted / crashed late)
  bd = BrotliDecoder(); assert bd.decode(brotli.compress(b"hi")) + bd.flush() == b"hi"
  try:
      bd.decode(b"x"); raise AssertionError("expected DecodingError")
  except httpx.DecodingError:
      pass
  try:
      TextDecoder("hex"); raise AssertionError("expected LookupError")
  except LookupError:
      pass
  ```
- **Adversarial Verification**: Live probes across `Deflate`/`GZip`/`Brotli`/`Zstd`/`MultiDecoder`/`TextDecoder`/`Response.read()` (same-chunk & next-chunk 1-byte trailing `0x00`/`0x06`/`0xff`, multi-member truncation, corrupt CRC32/ISIZE/Adler-32/xxhash, Zstd skippable+garbage, split-chunk BOM-less UTF-16/32) confirmed every error raises `DecodingError`/`LookupError` and closes underlying streams deterministically (`2,577 passed, 0 failed, 1 skipped`).
- **Status**: Working tree clean; awaiting next user track or local Windows GCM re-auth to fast-forward push commits `#31–#48` to `github` fork.
