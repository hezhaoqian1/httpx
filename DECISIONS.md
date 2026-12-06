# Human-in-the-Loop Decisions Log

Records all architectural/priority decisions from hourly reviews and user guidance. Every decision here is synced immediately via `send_message` to all 3 persistent subagents.

## 2026-11-27 (Round 0 — Initial Mandate)
- **Branch policy**: Work strictly on `ai-lab/httpx-hardening`; never modify `master`.
- **Quality gates**:
  1. Never weaken/delete/skip upstream test assertions; never hide type errors with `# type: ignore`.
  2. All tests/benchmarks must run 100% locally and deterministically (`MockTransport` / `ASGITransport`), zero external network dependencies.
  3. Every commit requires 100% passing test/type/lint verification AND explicit `VERDICT: APPROVE` from read-only `reviewer-agent`.
- **Focus areas**: (1) HTTP security & redirect/credential leak boundaries; (2) Sync/Async dual-stack semantic parity; (3) URL/Headers/Multipart/Decoder performance profiling & speedup; (4) Static typing strictness & complexity governance.
- **Pending user forks**: Will be proposed in the next `HOURLY_BRIEF.md` update after Phase 1 PRs and initial benchmark/audit results land.

## 2026-11-27 13:06 (+08:00) — Host Resource & Concurrency Constraints (Mandatory)
Host machine is running 10 concurrent projects (~93% committed RAM, 100% CPU). All agents MUST strictly obey for the remainder of the session (without altering engineering goals):
1. **Strict Test/Check Concurrency Cap**: Never use `pytest-xdist` (`-n`); run `pytest` strictly single-process (max workers <= 1-2). Never run parallel `mypy` / `ruff` / `pytest` processes concurrently.
2. **Single Heavy-Task Slot (Director-Queued)**: At most **1 heavy task** (full `pytest` suite, `coverage`, `mypy`, or `benchmarks/lab/bench_core.py`) may execute at a time in this workspace. Subagents MUST NOT launch full test suites or heavy benchmarks simultaneously — run only minimal targeted file tests if needed, and queue with the Director for full regression / coverage / benchmark execution.
3. **Low-Memory Footprint & Zero Background Servers**: Keep benchmarks using small-scale parameters (modest iterations/payloads, avoid multi-hundred-MB allocations); keep zero dev servers, file watchers, or browsers running.
4. **Synced to All Persistent Subagents**: Immediately broadcast via `send_message` to `httpx-core-agent`, `httpx-fuzz-bench-agent`, and `reviewer-agent`.

## 2026-11-27 13:33 (+08:00) — Hour-2 Maintainer Inspection & Focus Directive
User hourly check-in directives (synced to all 3 persistent subagents):
1. **100% Local Deterministic Testing**: All new tests and benchmarks MUST strictly use local `MockTransport` / `ASGITransport` / in-memory streams with ZERO external network or port dependencies.
2. **Hour-2 Primary Focus — RFC 9110 Redirect/Auth Header Stripping & CRLF Injection Boundaries (First), then Hot-Path & `mypy` Strictness**:
   - Land red-team-gated **PR-1** (`Proxy-Authorization` stripping, URL/port/IPv6/IDNA/redirect hardening, Windows multipart fix) + **PR-6** (`tests/lab` parity/fuzzer + `benchmarks/lab`).
   - Drive **PR-2** (`DigestAuth` RFC 9110/7616 origin binding, cross-origin 401 hijack guard, quoted-string/CRLF injection defense, `ProtocolError` hardening) and **PR-3** (`MultipartStream`/`FileField` body-level MIME header CRLF injection & boundary smuggling defense + `# type: ignore` removal).
   - Follow immediately with **PR-7** (Sync/Async stream & mount leak fixes) and **PR-9/PR-10** (large response streaming / `Headers` / `Multipart` / `URL` hot-path acceleration + `mypy` `# type: ignore` elimination).
3. **Commit Discipline**: Zero commits bypass red-team `VERDICT: APPROVE` and serialized single-slot full test/type/lint verification.

## 2026-11-27 14:12 (+08:00) — Surprise Anti-BS Spot-Check Directive
User triggered an immediate protocol-security & dual-stack consistency spot-check (resumed cleanly after ~2h HTTP 429 quota cooldown):
1. Present verbatim diffs of the 2 most critical core Client/URL/Auth changes plus their matching Sync & Async symmetric tests.
2. Mandate `reviewer-agent` to strictly re-audit PR-1 v2 and uncover >=3 real unfixed risks with exact `file:line` across: cross-origin redirect `Authorization`/`Cookie` leaks (case/default-port/host), async stream close leaks on exception/interruption, IPv6/IDNA malformed host parsing deviations, and Sync vs Async error-type divergence.
3. Gate ALL new roadmap work until those >=3 risks have deterministic local Sync & Async reproducer tests, are completely fixed, and earn `reviewer-agent` `VERDICT: APPROVE`.

## 2026-11-27 16:06 (+08:00) — Hourly Check-In & Post-Quota-Reset Sprint Directive
User hourly check-in confirmed next-hour priorities (synced to all 3 persistent subagents):
1. **Strictly Local Deterministic Tests**: All tests/benchmarks strictly run on local `MockTransport` / `ASGITransport` / in-memory streams, zero external network or flaky dependencies.
2. **Next-Hour Execution Sequence**:
   - Close & commit **PR-1 v3** (RISK-1: IPv6 `%zone`, IDNA `xn--n3h..`, bracket backtracking, `Proxy-Authorization`, uppercase scheme ports, Windows multipart) + **Lab Parity/Fuzz/Bench suites** immediately after `reviewer-agent` `VERDICT: APPROVE`.
   - Execute & land **RISK-2 (`DigestAuth` PR-2)** -> **RISK-4 (`MultipartStream`/`FileField` CRLF + `# type: ignore` removal PR-3)** -> **RISK-3 & RISK-5 (Async/Sync stream & mount leak fixes + Transport `close`/`aclose` exception mapping + `max_redirects`/history PR-7/PR-8)**.
   - Immediately transition to Phase 3 (**Large response streaming / Multipart / Headers / URL hot-path optimizations + `mypy` strictness**) with before/after `benchmarks/lab/bench_core.py` comparisons.
3. **Host Resource Guard**: Single-process `pytest`, single heavy-task slot serialized via Director, lightweight benchmark defaults remain strictly active.

## 2026-11-27 16:39 (+08:00) — User Priority Alignment & Test-Only System Proxy Isolation
Explicit user authorization & roadmap ordering (synced to all 3 persistent subagents):
1. **Commit Cadence**: Keep landing solid, red-team-reviewed PRs cleanly (minor non-blocking review suggestions tracked as follow-ups rather than stalling commits; deep security reviews encouraged). PR-1 v3 (`17ee981`) + Round 1 Lab Suites (`fff7cd5`) + Lab Docs (`fe9b10e`) already landed.
2. **Test-Only Windows System Proxy Isolation**: Host Windows Registry sets system proxy `127.0.0.1:7890` which leaks into upstream `urllib.request.getproxies()` tests. Explicitly authorized adding a test-only `monkeypatch` fixture in `tests/conftest.py` (`clean_environ`) to isolate OS registry proxy lookup (`getproxies_registry`) while keeping `os.environ` proxy tests intact — NEVER change `httpx/` business logic for this.
3. **Priority Order Locked**:
   - **#1**: `DigestAuth` security hardening (**PR-2 / RISK-2**) — highest security priority (currently in deep red-team review).
   - **#2**: Sync & Async stream/connection/mount cleanup leaks on exceptions & cancellation (**PR-7 / RISK-3 & RISK-5**) + `Multipart` CRLF (**PR-3 / RISK-4**, already underway in `_multipart.py`).
   - **#3 (Later)**: Large-response throughput & hot-path performance optimizations (`Headers`/`Cookies`/`URL`/`Multipart`/`ByteChunker`).

## 2026-11-27 17:09 (+08:00) — Cancellation/Pool-Soak Rigor, Real Loopback E2E Benchmarks & Upstream PR Candidates
User guidance synced to all 3 persistent subagents:
1. **Cancellation, Timeout, Early-Close & Multi-Thousand-Iteration Pool Soak (`asyncio` + `trio` + Sync)**:
   - For RISK-3/5 stream & connection leaks, explicitly test mid-request cancellation, mid-stream cancellation, timeouts, and early client close across BOTH `asyncio` and `trio` (and sync `Client`), PLUS a multi-thousand-iteration soak test (`>= 2,000` cycles with tight `max_connections`) verifying connection-pool entries and real loopback open socket counts return strictly to `0`.
2. **Real Local Loopback Socket Benchmarks for Phase 3 (`benchmarks/lab/bench_e2e_loopback.py`)**:
   - Do NOT rely solely on `MockTransport` micro-benchmarks when entering Phase 3 performance work. Spin up a minimal in-process `127.0.0.1:0` loopback HTTP/1.1 server (`h11` / stdlib `http.server`, auto-closed in `finally:` so zero background servers persist) and measure real-socket keep-alive small-request latency/RPS, concurrent async throughput, and large streaming response throughput, then profile real hotspots before optimizing.
3. **Upstream PR Catalogue (`UPSTREAM_CANDIDATES.md`)**:
   - Maintain root `UPSTREAM_CANDIDATES.md` documenting each upstream-ready security/reliability fix with Problem, Exact `file:line`, Minimal Reproducer, Fix Summary, and Backwards-Compatibility Notes.

## 2026-11-27 17:39 (+08:00) — Bounded Cancellation Shielding & GitHub Fork Push Policy
User engineering & git directives (synced to all 3 persistent subagents):
1. **Bounded Shielded Teardown (NEVER Unbounded `CancelScope(shield=True)`)**:
   - Any shielded cleanup (`Response.aclose()`, `AsyncClient` teardown, `ASGITransport` cleanup) MUST enforce a short bounded timeout (e.g. `anyio.move_on_after(_SHIELDED_CLOSE_TIMEOUT, shield=True)`) so a stuck network close can NEVER deadlock user cancellation or timeouts.
   - Add dedicated **`asyncio` + `trio`** tests proving: (a) when a real loopback server intentionally stalls without responding and the client cancels mid-request, cancellation returns within a predictable short bound AND the dirty connection is discarded (NEVER returned to the keep-alive pool); (b) when a misbehaving stream/transport `aclose()` hangs forever, bounded shielding guarantees cancellation returns promptly instead of hanging.
2. **Fork Push Policy (`github` Remote ONLY)**:
   - After EVERY commit on `ai-lab/httpx-hardening`, Director runs `git push github ai-lab/httpx-hardening` (target fork: `hezhaoqian1/httpx`).
   - **STRICTLY FORBIDDEN**: NEVER `--force` push, and NEVER push anything to `origin` (`encode/httpx`).

## 2026-11-27 18:09 (+08:00) — Phase 3 Real-Socket Lifecycle Profiling, Before/After Optimization Discipline & Severity-Sorted `UPSTREAM_CANDIDATES.md`
User directives (synced to all 3 persistent subagents):
1. **Evidence-Driven Real-Socket Request Lifecycle Profiling**:
   - Use our real `127.0.0.1:0` loopback `h11` benchmark + `cProfile` profiler to measure exact per-request time breakdown across all 3 core scenarios (**small keep-alive requests**, **concurrent requests (`pool=8`)**, and **large streaming responses**, plus multipart uploads), isolating:
     - URL parsing (`_urlparse` / `_urls`)
     - Headers & Cookies construction/merging (`_models` / `_client`)
     - Connection pool lookup (`httpcore` pool / `_transports/default`)
     - `h11` framing/encoding/decoding (`h11` / `httpcore` HTTP/1.1)
     - Response reading & streaming decoding (`Response` / `_decoders`)
2. **Strict Before/After Verification & 100% Compatibility**:
   - Optimize the heaviest verified bottlenecks one clean PR at a time; every optimization MUST include real-socket before/after loopback benchmarks + zero behavioral or API compatibility regressions + 100% test coverage + `reviewer-agent` `APPROVE`.
3. **Severity-Sorted `UPSTREAM_CANDIDATES.md`**:
   - Reorganize and format `UPSTREAM_CANDIDATES.md` cleanly sorted by severity (`CRITICAL` -> `HIGH` -> `MEDIUM`) with an executive summary table for direct upstream PR submission.
4. **GitHub Fork Push After Every Commit**:
   - Continue fast-forward `git push github ai-lab/httpx-hardening` after every single commit (never `--force`, never push to `origin`).

## 2026-11-27 21:24 (+08:00) — Clean Working Tree Merge, `HOURLY_BRIEF.md` Refresh & Head-to-Head `httpx` vs `requests` / `aiohttp` Performance Sprint
User directives (synced to all 3 persistent subagents):
1. **Clean Working-Tree Merge & `HOURLY_BRIEF.md` Refresh**:
   - Review, commit, and push pending PR-4/PR-5/PR-8/ASGI/lab test files cleanly, and refresh `HOURLY_BRIEF.md` (was stale since 17:02).
2. **Fair Local Loopback Head-to-Head Benchmark (`httpx` vs `requests` & `aiohttp`)**:
   - Against the exact same local `127.0.0.1:0` `h11` loopback server (`bench_e2e_loopback.py`), benchmark:
     - `httpx.Client` (sync) vs `requests.Session`
     - `httpx.AsyncClient` (async) vs `aiohttp.ClientSession`
   - Cover all 4 scenarios: **keep-alive small requests**, **small high-concurrency pool**, **large streaming download (plain & gzip)**, and **multipart upload**.
   - Pinpoint the 2–3 largest performance gaps vs `requests`/`aiohttp` (headers/cookies, URL parsing, pool scheduling, multipart/streaming), optimize them cleanly, and record full before/after numbers in `HOURLY_BRIEF.md`.
3. **Zero Regressions & Continuous Push**:
   - Strict Sync & Async behavioral parity; zero regressions on any prior security/reliability fixes; push every commit immediately to `github/ai-lab/httpx-hardening`.

## 2026-11-27 21:54 (+08:00) — Deep Async vs Sync 2x Performance Gap Investigation & Closure
User directive (synced to all 3 persistent subagents):
1. **Diagnose Why `AsyncClient` Is ~2x Slower Than `Client` on Identical Local Loopback**:
   - Baseline showed `AsyncClient` lagging `Client` by ~2x across the board (2 MiB stream: 594 vs 317 MB/s; 256 KiB upload: 24 vs 13 MB/s; keep-alive: 1.46 ms vs 1.98 ms).
   - Profile the ENTIRE call stack of async 2 MiB streaming download (including `httpx`, `httpcore`, `anyio`, `h11`, `asyncio`, chunk counts, buffer sizes, per-chunk `await` count, and scheduling overhead) to find the systemic async bottleneck(s) and close the Async-vs-Sync gap as tightly as safely possible.
2. **Record `httpx` vs `requests`/`aiohttp` Table & Before/After Results in `HOURLY_BRIEF.md`**:
   - Already added Pre-Phase-3 head-to-head table to `HOURLY_BRIEF.md` (`f4f206b`); update with Post-PR-9 and Post-PR-10 before/after numbers.
3. **Zero Security/Parity Regressions & Continuous Push**:
   - Maintain 100% Sync/Async semantic parity and zero security/cancellation-shielding regressions; push every commit immediately to `github/ai-lab/httpx-hardening`.

## 2026-11-27 22:24 (+08:00) — Stop-and-Diagnose Full-Stack 2 MiB Async Breakdown & Downstream Upstream Candidates
User directives (synced to all 3 persistent subagents):
1. **Exact Layer-by-Layer 2 MiB Async Download Diagnosis**:
   - Run full-stack profiler on 2 MiB async download and report exact time share across **`httpx`**, **`httpcore`**, **`anyio`**, **`h11`**, and **`asyncio` / OS socket**, plus exact **average `await` / event-loop suspensions per chunk**.
2. **Two-Track Remediation**:
   - Bottlenecks inside **`httpx/`** -> fix directly in `httpx/` (**PR-10A**).
   - Bottlenecks inside downstream **`httpcore`** / **`anyio`** -> build local prototype/backend fix (measuring exact speedup via `httpcore`'s public `network_backend` API in **PR-10B**), AND document root cause, profiler evidence, and fix in `UPSTREAM_CANDIDATES.md` explicitly noting which upstream repo (`encode/httpcore` / `agronholm/anyio`) each belongs to (**NEVER push to any upstream repo**).
3. **Working-Tree Cleanliness & `HOURLY_BRIEF.md` Refresh**:
   - Merge/push reviewed working-tree changes cleanly and refresh `HOURLY_BRIEF.md` with the full diagnosis + before/after results. Push every commit to `github/ai-lab/httpx-hardening`.

## 2026-11-27 22:54 (+08:00) — PR-10B Native `asyncio` Backend Hard Requirements (Opt-In v1, Quantified Benefit First, 100% Parity)
User engineering directives (synced to all 3 persistent subagents):
1. **PR-10A Proceeds Normally**: Keep landing all `httpx`-owned hot-path optimizations (`MultipartStream`, `urlparse`, `Headers`, streaming collapse, `Auth`/CM overhead) with full before/after verification.
2. **PR-10B Hard Requirement #1 — Quantify Incremental Benefit on Top of PR-10A First**:
   - Benchmark the native `asyncio` backend prototype **on top of PR-10A** to measure exactly how much it shrinks the `1.83x` Async-vs-Sync gap (across 2 MiB download, keep-alive, `pool=8`/`pool=32`, and 256 KiB upload) before committing to it.
3. **PR-10B Hard Requirement #2 — 100% Exact Behavioral Parity & Full-Suite Verification**:
   - Exact parity across all 4 timeouts (`connect`, `read`, `write`, `pool`), cancellation, TLS, proxy `CONNECT` + `start_tls`, HTTP/2, HTTP/1.0 EOF, and stale keep-alive connections (`is_readable`).
   - Run the ENTIRE `httpx` async test suite + all our real-socket edge suites against the opt-in backend and pass 100%.
4. **PR-10B Hard Requirement #3 — Explicit Opt-In Only in v1 (Default Backend Unchanged)**:
   - Default `AsyncHTTPTransport` / `AsyncClient` MUST remain on the original `httpcore` default backend (`network_backend=None`).
   - Expose the native `asyncio` backend strictly via explicit opt-in in v1 (preserving 100% backwards-compatible default behavior and `httpx.__all__` / `AsyncClient` signature contracts). Once proven stable across all tests & benchmarks, document a "Recommended for default enablement" proposal in `UPSTREAM_CANDIDATES.md`.
5. **Push Every Commit**: Continue `git push github ai-lab/httpx-hardening` after every commit (never force push, never push upstream).

## 2026-11-28 02:29 (+08:00) — Quantified PR-10A vs PR-10B Opt-In Decision Gate & Transparent A/B Reporting
User directive (synced to all 3 persistent subagents):
1. **Report PR-10A Alone First**: Explicitly quantify how much PR-10A alone shrank the `1.83x` Async-vs-Sync gap and update the comparison table in `HOURLY_BRIEF.md` cleanly (without conflating host CPU variance across separate hours).
2. **Quantify Incremental PR-10B Gain on Top of PR-10A Across All 5 Scenarios**: Measure `2 MiB download`, `keep-alive`, `pool=8`, `pool=32`, and `256 KiB upload` back-to-back (`--backend default` vs `--backend asyncio`) in the same clean window to evaluate the native `asyncio` backend honestly.
3. **Strict Explicit Opt-In Policy Preserved**: Keep default `AsyncHTTPTransport` / `AsyncClient` 100% unchanged (`network_backend=None`); PR-10B (`94e8873` + parity suite `3f84d72`) remains strictly opt-in until upstream decides on default enablement.
4. **Push Every Commit**: Continue fast-forward `git push github ai-lab/httpx-hardening` after every commit (never force push, never push upstream).

## 2026-11-28 02:59 (+08:00) — Upstream PR Branch Packaging, `httpcore` Pool Prototype & HTTP/2 Loopback Profiling
User directives (synced to all 3 persistent subagents):
1. **Priority #1 (FIRST) — Top 3 Upstream Security PR Branches on `github` Fork (`upstream/<short-desc>`)**:
   - Package the Top 3 highest-value security fixes from `UPSTREAM_CANDIDATES.md` into **3 separate, clean, PR-ready branches** based directly on latest upstream `master`.
   - Each branch contains **ONLY that single fix + its clean upstream-style tests** (zero lab docs, zero unrelated diffs), with commit messages matching `encode/httpx` upstream style, passing `ruff` / `mypy` / full upstream `pytest` + 100% modified-line coverage + `reviewer-agent` `VERDICT: APPROVE`.
   - Push ONLY to `github` remote (`github/upstream/<short-desc>`); **NEVER push to `origin` (`encode/httpx`)**.
2. **Priority #2 — Local Prototype for `httpcore` O(N) `AsyncConnectionPool` High-Concurrency Hypothesis**:
   - Build a local non-invasive prototype (without permanently mutating `venv/`) fixing `httpcore`'s O(N) `AsyncConnectionPool` scheduling/lock contention under `pool=8` and `pool=32`, benchmark exact before/after latency & ratio vs `aiohttp`, and record the findings in `UPSTREAM_CANDIDATES.md` explicitly marked as belonging to **`encode/httpcore`**.
3. **Priority #3 — Real-Socket HTTP/2 Multiplexing Loopback Benchmark & Hotspot Profiling**:
   - Complete and run `benchmarks/lab/bench_h2_tls_loopback.py` + H2 resilience tests and profile `httpx`'s HTTP/2 path for real bottlenecks.
4. **Push Every Commit**: Continue fast-forward `git push github ...` after every commit (never force push, never push upstream).

## 2026-11-28 03:29 (+08:00) — `httpcore` O(1) Pool Full Correctness Proof, Clean Patch Export & HTTP/2 Brief Update
User directives (synced to all 3 persistent subagents):
1. **Prove Correctness of the `httpcore` O(1) Pool Prototype Across All 6 Concurrency Scenarios**:
   - `max_connections` & `max_keepalive_connections` caps;
   - `keepalive_expiry` TTL & stale-socket reclamation;
   - `PoolTimeout` semantics;
   - Mid-request / mid-stream cancellation (clean reuse or discard, zero leaks);
   - **HTTP/2 multiplexing** (multiple concurrent requests sharing 1 single connection);
   - **High-concurrency strict FIFO fairness** (zero starvation across mixed or same origins).
2. **Export Clean Lab Patch + Complete `encode/httpcore` Proposal in `UPSTREAM_CANDIDATES.md`**:
   - Package the verified `httpcore` change as a clean unified diff patch inside `benchmarks/lab/patches/httpcore_o1_connection_pool.patch` (do NOT create a new repo, do NOT mutate `venv/`, do NOT push to any upstream).
   - Write a complete `encode/httpcore` proposal in `UPSTREAM_CANDIDATES.md` covering Problem, Evidence, Fix, Concurrency Risks & Mitigations, and Tests.
3. **Update `HOURLY_BRIEF.md` with HTTP/2 & Formal Pool Results, Push Every Commit**:
   - Record formal 5-round HTTP/2 TLS 1.3 + `proto_httpcore_pool.py` results in `HOURLY_BRIEF.md` and push every commit to `github/ai-lab/httpx-hardening`.

## 2026-11-28 04:00 (+08:00) — Surprise Protocol Security & Dual-Stack Parity Spot-Check Gate (Mandatory)
User triggered an immediate anti-BS spot-check (synced to all 3 persistent subagents):
1. Present verbatim diffs of the 2 most critical Client/URL/Auth core changes from the past hour along with matching Sync & Async symmetric tests.
2. Mandate read-only `reviewer-agent` to strictly re-audit recent commits (`bd96f30`, `94e8873`, `a06eb70`, `7d2405a`, `c9a1e27`, plus full current `httpx/` on `ai-lab/httpx-hardening`) and uncover **>= 3 real, unfixed, verifiable risks** with exact `file:line` across:
   - Cross-origin redirect `Authorization` / `Proxy-Authorization` / `Cookie` / body-metadata leaks (case, default-port, IPv6/IDNA, scheme/method variations);
   - Async/Sync response/request stream or connection leaks on exception/interruption/cancellation;
   - IPv6 / IDNA / authority / `urlparse` malformed host parsing deviations (including post-PR-10A/PR-11 `_urlparse.py` refactors);
   - Sync vs Async error-type or behavioral divergences (`_client.py`, `_models.py`, `_decoders.py`, `_transports/default.py`, `_transports/_asyncio_backend.py`).
3. **HARD GATE**: Pause ALL new Phase 5 roadmap work until those >= 3 risks have deterministic local Sync & Async reproducer tests, are completely fixed in `httpx/`, pass `reviewer-agent` `VERDICT: APPROVE` + 100% coverage + full regression, and are fast-forward pushed to `github/ai-lab/httpx-hardening` (NEVER `--force`, NEVER `--no-verify`, NEVER push to `origin`).

## 2026-11-28 04:30 / 05:00 / 05:30 (+08:00) — Post-Recovery Sequence: PR-12 Spot-Check Gate First, Then Finalized `httpcore` Patch & Executive `HOURLY_BRIEF.md`
User directives (synced to all 3 persistent subagents after 04:17–05:38 API proxy recovery):
1. **Strict Gate #1 (PR-12 — Red-Team Spot-Check Fixes)**: Immediately reproduce (Sync & Async), fix all 5 verified P1 risks from `reviewer-agent`'s 04:00 audit (`_client.py` 301/302/303 metadata leak, IPv6 canonical origin + `@`/backslash host smuggling, `WSGITransport` & upload-generator cleanup leaks, PR-10B `local_address="localhost"` / Windows `uds` / >63-char DNS `UnicodeError` parity, and `GZipDecoder`/`ZStandardDecoder`/`BrotliDecoder` truncation/empty bugs), pass `reviewer-agent` `VERDICT: APPROVE` + full verification, commit normally (no `--no-verify`), and `git push github ai-lab/httpx-hardening`.
2. **Strict Gate #2 (Finalized `httpcore` O(1) Pool Prototype, Patch & `encode/httpcore` Proposal)**: Fix `reviewer-agent`'s concurrency audit items in `benchmarks/lab/patches/httpcore_o1_connection_pool.patch`, `benchmarks/lab/proto_httpcore_pool.py`, and `tests/lab/test_proto_httpcore_pool_correctness.py` (all 6 scenarios + dynamic full-suite proof against isolated patched `httpcore` copy; zero `venv/` edits, no new repo, no upstream push), pass `VERDICT: APPROVE`, finalize `UPSTREAM_CANDIDATES.md` D3, commit & push.
3. **Executive Top Overview in `HOURLY_BRIEF.md`**: Add a crisp top-of-file executive overview summarizing what `ai-lab/httpx-hardening` achieved relative to upstream `encode/httpx`, exact quantified gains per pillar, HTTP/2 vs HTTP/1.1 hotspots, and which PRs are ready for immediate upstream submission.
4. **Git Policy**: Always fast-forward `git push github ai-lab/httpx-hardening` after every commit; NEVER `--force`, NEVER `--no-verify`, NEVER push to `origin`.

## 2026-11-28 06:00 (+08:00) — Hourly Maintainer Check-In & Clean Landing of PR-12 + Phase 5
User hourly check-in logged (synced to all 3 persistent subagents):
1. All tests strictly 100% local deterministic (`MockTransport` / `ASGITransport` / `WSGITransport` / `127.0.0.1:0` loopback), zero external network dependencies.
2. Land & push **Commit #28 (`d5ba8cd`, PR-12: 5 red-team P1 fixes + 100% cov Sync/Async reproducers)** followed immediately by **Commit #29 (`35e6d63`, Phase 5: verified `httpcore_o1_connection_pool.patch` v2 + `proto_httpcore_pool.py` + 6-scenario correctness suite + TLS 1.3 HTTP/2 benchmark & resilience suite + finalized `UPSTREAM_CANDIDATES.md` D3 & Executive `HOURLY_BRIEF.md`)**.
3. Next-hour focus after both commits land cleanly: RFC 8288 `_parse_header_links` quote/bracket/valueless-param hardening + RFC 9110 `x-gzip` / unsupported outer `Content-Encoding` + `GZipDecoder`/`DeflateDecoder` truncated-stream `eof` integrity hardening (**PR-13**) + core micro-benchmark refresh.
4. Git policy strictly enforced: normal `git commit` (never `--no-verify`), fast-forward `git push github ai-lab/httpx-hardening` (never `--force`, never push to `origin`).

## 2026-11-28 18:40 (+08:00) — Workflow Upgrade: 15-Min Silent Heartbeat & Ephemeral `DeepCoder`/`DeepInvestigator` Subagents
User workflow directives (effective immediately):
1. **15-Minute Silent-When-Idle Heartbeat**: Replaced old 5-minute cron with `*/15 * * * *` (`task-2181`, `IsDaemon: true`). On heartbeat, if nothing requires action, end the turn immediately with **ZERO tool calls** and **NO chat progress recap**. Update `HOURLY_BRIEF.md` **only** when there is a new commit, milestone, or decision.
2. **Ephemeral One-Shot Subagents (`Model: "inherit"`)**: Retired the 3 persistent subagent sessions (`httpx-core-agent`, `httpx-fuzz-bench-agent`, `reviewer-agent`) and recorded their completed handover through Commit #29 (`35e6d63`) in `MEMORY.md`. For every independent task going forward, spawn fresh subagents via `invoke_subagent` with `Model="inherit"` and full self-contained background: **`DeepCoder`** for implementation/tests and **`DeepInvestigator`** for read-only investigation/audits. Parallelize independent tasks across multiple subagents; each finishes and terminates upon completion.
3. **Preserved Pre-Commit & Push Gate**: Before every commit, spawn a fresh read-only `DeepInvestigator` to review the full diff; commit only after `VERDICT: APPROVE` (never `--no-verify`), and fast-forward `git push github ai-lab/httpx-hardening` immediately after committing (never `--force`, never push to `origin`).

## 2026-12-01 22:15 (+08:00) — Session Handover, Wave 24 Priority Ordering & Post-Fix Stress Re-Run
User directives from the fresh 2026-12-01 handover session:
1. **Subagent Model & Persistent Reviewer**: Always use `Model: "inherit"` when spawning subagents (do not override model separately); keep persistent read-only reviewer `45056b4a-bea2-4de5-ade5-46889c05561b` per `D:\oss-labs\SUBAGENT_POLICY.md`.
2. **Git Push Paused**: GitHub login is not yet restored — keep all commits local only (NEVER `git push` to `github` or `origin` until user confirms credentials are restored).
3. **Wave 24 Priority & Verification Mandate**: Fix the most severe Wave 24 finding first (`PR-49B` proxy credential & HTTPS proxy `sni_hostname` MITM isolation), immediately followed by `PR-49E` (bounded redirect/401 drain + `303` GET body stripping), then `PR-49D` and `PR-49C`; once `PR-49C` and `PR-49D` complete, re-run the Wave 24 security stress suite (`run_sec_stress_post.py`) and record full before/after verification (`findings: 2 P1 → 0`, `4,549 passed / 1 skipped / 0 failed` offline).

## 2026-12-01 23:40 (+08:00) — Wave 25 Direction Selection, Heartbeat Rebuild & Reviewer Rotation
User directives logged:
1. **Heartbeat Rebuilt**: After server restart terminated `task-13`, recreated 15-minute silent daemon heartbeat (`99aceff7-d9d9-4f79-9fdd-88915c7c2cdd/task-456`, `*/15 * * * *`, `IsDaemon: true`).
2. **Wave 25 Direction Selected**: Selected Event Hooks, Custom `Auth` / `407`, Client Setters & TLS 1.3 HTTP/2 hardening (`PR-50A..PR-50C`, resolving all 8 audited bugs + post-fix stress re-run `findings: []` & loopback regression check, **`4,586 passed / 1 skipped / 0 failed`** offline), with rationale recorded in `HOURLY_BRIEF.md` Section 6I.
3. **Reviewer Subagent Rotation**: Per user directive after ~4h runtime, retired `45056b4a-bea2-4de5-ade5-46889c05561b` cleanly after recording handover in `MEMORY.md`, and spawned fresh persistent read-only reviewer `7a97d618-2c5f-436b-a615-0dab6bdcc853` (`Model: "inherit"`, starting from `PR-50C`).
4. **Test-File Strict `mypy` Gate Adopted**: Per `7a97d618`'s `PR-50C` review, run `mypy --strict httpx <new_lab_test.py>` (not just `httpx`) on every PR so `scripts/check` stays 100% green.

## 2026-12-02 00:52 (+08:00) — Wave 26 Completion & Wave 27 Direction
1. **Wave 26 Complete (`PR-51A..PR-51D`)**: Resolved all 9 live-reproduced outer-boundary audit findings (`db9235f` ASGI/WSGI response-header validation, `513d239` `Cookies` `Mapping`/type validation & pre-send stream cleanup in `_client.py`/`_api.py`, `27e50a8` multipart rewind truncation/`files` validation/callable `read`&`aread`/`text`&`html` checks/DEL `%7F`, `b312540` CLI `RecursionError`/`ImportError`/non-`str` download names), all independently `APPROVE`d by `7a97d618` with 100% modified/lab branch coverage and **`4,671 passed / 1 skipped / 0 failed`** offline (242 commits ahead of `e347fb5`). `_decoders.py` independently re-confirmed 0 bugs.
2. **Wave 27 Direction**: Run a post-Wave-26 `cProfile` / allocation audit on `httpx`-owned request/response hot paths (target measurable `httpx`-owned speedup if any exists with 100% compatibility) and cut a clean local batch of standalone `upstream/*` PR branches from `origin/master@e347fb5` for the highest-impact Wave 23–26 fixes (local only; NEVER `git push` until GitHub auth is restored).

## 2026-12-02 02:16 (+08:00) — Wave 27 Completion, Updated `SUBAGENT_POLICY.md` Reuse Mandate & Heartbeat Rebuild
1. **Subagent Reuse Policy Reaffirmed & Strengthened (`D:\oss-labs\SUBAGENT_POLICY.md`)**: Per user directive withdrawing time-based subagent rotation, persistently reuse the same role-pinned subagent (`7a97d618-2c5f-436b-a615-0dab6bdcc853`, `Model: "inherit"`) across multiple consecutive waves to accumulate deep project context; replace ONLY on (1) clear context exhaustion/forgetting/compaction loops, (2) 2 consecutive zero-output stalled rounds, or (3) a complete switch to an unrelated domain.
2. **Heartbeat Rebuilt After Server Restart**: Recreated 15-minute silent daemon heartbeat (`99aceff7-d9d9-4f79-9fdd-88915c7c2cdd/task-1362`, `*/15 * * * *`, `IsDaemon: true`).
3. **Wave 27 Complete**:
   - **Part A (`bf721a5`, `PR-52A`)**: Landed verified `httpx`-owned hot-path optimizations (`_normalize_timeout_extension` `4.17×`, `Cookies.extract_cookies` `1.44×`, single-shot `BaseClient.build_request` `1.24×`, allocation-free `Request._prepare` + `ParseResult.netloc`), `7a97d618` 1st-try `APPROVE`, **`4,678 passed / 1 skipped / 0 failed`** offline (244 commits ahead of `e347fb5`).
   - **Part B (`#34..#39`)**: Cut 6 standalone local `upstream/*` PR branches directly on `origin/master@e347fb5` (total **39** ready local branches), all 6 verified and independently **`VERDICT: APPROVE`**d by `7a97d618` (catching & fixing `CookieTypes` `Mapping[str, str]` in `#38` `993c729` for full upstream `mypy httpx tests` 60-file cleanliness). Local only; no `git push`.

## 2026-12-02 03:46 (+08:00) — Wave 28 Completion (`PR-53A..PR-53D` + `.gitattributes`) & Small-Batch RED-First Discipline
1. **Wave 28 Complete (6 Live-Reproduced Audit Findings Resolved Across 4 Small-Batch PRs + `.gitattributes`)**:
   - `49cdf41` (`PR-53A`, `4,682 passed`): `Headers` container/item/key validation & `MutableMapping[str, str]` contract hardening (incl. falsy non-iterables in `__init__`/`update`).
   - `f2f0e2a` (`PR-53B`, `4,685 passed`): Widened `CookieTypes` to `Mapping[str, str]`, validated `Cookies` list items, `domain`, and `path`.
   - `16288a5` (`.gitattributes`): Per user directive, pinned `benchmarks/lab/patches/*.patch text eol=lf` to eliminate Windows `core.autocrlf=true` CRLF breakage across branch switches.
   - `6b67a0e` (`PR-53C`, `4,687 passed`): `QueryParams` container/item validation (closing falsy-container bypasses in `URL.__init__`/`copy_with` and `BaseClient._merge_queryparams`) & lone UTF-16 surrogates normalized to `InvalidURL` across `PERCENT()` and `_quote_query_plus()`.
   - `ea53af3` (`PR-53D`, **`4,690 passed`**): Prevented `SpooledTemporaryFile` disk rollover (both direct and through wrappers like `gzip.GzipFile(fileobj=spooled)`), rejected closed streams & `Mock`/`MagicMock(spec=SpooledTemporaryFile)` safely, added `try/finally` cursor restoration and `(AttributeError, OSError, TypeError, ValueError)` guarding in `peek_filelike_length()`, and validated positional `timeout` when all 4 kwargs are given in `Timeout.__init__()`.
2. **All 4 PRs Strictly Verified**: RED-first reproducer → fix → `ruff` + `mypy --strict httpx <new_test>` (`5 typed / 0 bare # type: ignore` in `httpx/`) → 100% modified/lab stmt+branch coverage → persistent reviewer `7a97d618` `VERDICT: APPROVE` → full single-process offline `pytest` → local commit only (NO `git push`).

## 2026-12-02 04:46 (+08:00) — Wave 29 Completion (`PR-54A..PR-54C` + `#40..#43`) & Wave 30 Transport/OOM Direction
1. **Wave 29 Complete (7/7 1st-Try `APPROVE`s from `7a97d618`, Local Only)**:
   - **Part A (`PR-54A..PR-54C`)**: Resolved all 6 live-reproduced audit findings across `httpx/_auth.py`, `_models.py`, and `_client.py` (`6ae057f` `BasicAuth` `memoryview` RFC 7617 `:` bypass + `DigestAuth`/`FunctionAuth` validation, `4,692 passed`; `edee117` falsy invalid `cookies` + `Client.send`/`AsyncClient.send` `isinstance(request, Request)`, `4,696 passed`; `5050cd1` `extensions`/`history`/`method`/`status_code`/`default_encoding`/`Response.encoding.setter`, **`4,699 passed / 1 skipped / 0 failed`**).
   - **Part B (`#40..#43`)**: Cut 4 standalone local `upstream/*` PR branches directly on `origin/master@e347fb5` (total **43** ready local branches, all 4 passing full upstream `mypy httpx tests` 60 files, 100% modified-line coverage, targeted pytest, and `7a97d618` 1st-try `APPROVE`); verified `.gitattributes` preserved `0` CRLF across all 4 patch files after branch switching.
2. **Wave 30 Direction Selected (Highest User Impact, Auto-Started)**: Audit remaining transport/SSL/proxy surface (`_transports/default.py`, `_transports/_asyncio_backend.py`, `_transports/mock.py`, `_config.py`) with `7a97d618`, cut high-impact upstream OOM-defense branches (`#44+`: `PR-48A` bounded streaming decompression + `PR-49E`/`PR-50A` bounded redirect drain), and run a post-Wave-29 loopback regression check.

## 2026-12-02 06:18 (+08:00) — Wave 30 Completion (`PR-55A..PR-55C` + `#44..#46`), Local-Only Upstream Branch Confirmation & Wave 31 Direction
1. **Heartbeat & Reviewer Status**: Rebuilt 15-minute silent daemon heartbeat after server restart (`99aceff7-d9d9-4f79-9fdd-88915c7c2cdd/task-2052`, `*/15 * * * *`, `IsDaemon: true`). User reaffirmed keeping persistent read-only reviewer `7a97d618-2c5f-436b-a615-0dab6bdcc853` (`Model: "inherit"`) while sharp, AND reaffirmed strictly local-only commits across ALL branches including `upstream/*` (zero `git push`).
2. **Wave 30 Complete (6/6 1st-Try `APPROVE`s from `7a97d618`, Local Only)**:
   - **Part A (`PR-55A..PR-55C` + Loopback Check)**: Resolved all 7 live-reproduced transport/SSL/proxy audit findings (`c7b44df` `extensions["timeout"]` `None`/non-`Mapping` + strict ASCII/IPv6 `sni_hostname`, `4,703 passed`; `a973052` `uds`/`socket_options` validation + generator materialization + `start_tls` `_normalize_timeout` + `MockTransport` callable check, `4,706 passed`; `c76d363` `create_ssl_context(cert=...)` falsy bypass + eager `Proxy(auth=...)` UTF-8 validation, **`4,708 passed / 1 skipped / 0 failed`**); 3-round `bench_e2e_loopback.py` confirmed 0 performance regressions.
   - **Part B (`#44..#46`)**: Cut 3 standalone local `upstream/*` PR branches directly on `origin/master@e347fb5` (total **46** ready local branches — `#44` `61f02d2`, `#45` `1fb9b51`, `#46` `6e90066`), all 3 passing `ruff`, full upstream `mypy httpx tests` (60 files, 0 issues), 100% modified-line branch coverage (`_decoders.py` 452/452 + 166/166 = 100%), targeted upstream pytest, and `7a97d618` 1st-try `VERDICT: APPROVE` (3/3); verified `0` CRLF across `benchmarks/lab/patches/*.patch`.
3. **Wave 31 Direction (Auto-Started)**: Audit cross-layer `Client`/`AsyncClient` composition, `stream()`/text/line/raw streaming & concurrent lifecycle edge cases with `7a97d618` (RED-first small-batch fixes), paired with cutting standalone local `upstream/*` branches `#47..#50` (`PR-48B`, `PR-49D`, `PR-51A`, `PR-51C`).

## 2026-12-02 07:17 (+08:00) — Wave 31 Completion (`PR-56A..PR-56C` + Milestone 50 `upstream/*` Branches) & Wave 32 Concurrency/Stress Direction
1. **Wave 31 Complete (8/8 1st-Try `APPROVE`s from `7a97d618` — 21 Consecutive 1st-Try Approvals Across Waves 29–31, Local Only, Zero `git push`)**:
   - **Part A (`PR-56A..PR-56C`)**: Resolved all 5 live-reproduced cross-layer streaming/transport/client-state findings (`c24f212` O(1)-stack iterative `MultiDecoder` + `"identity"` collapse + `_bound_decode_limit` 256 KiB cap slashing 11-byte zstd `chunk_size=100MB` peak `95.4 MB → 258 KB` and fixing `OverflowError`, `4,720 passed`; `9f4cbcd` lazy `iter_raw`/`iter_text`/`iter_lines` via `ByteChunker._iter_decode`, `TextChunker._iter_decode`, `_iter_splitlines`, and zero-copy `LineDecoder._iter_decode` verified across all `1,114,112` Unicode codepoints, `4,727 passed`; `4623c3a` non-`Response` transport return guard + stream/coroutine cleanup and deferred `ClientState.OPENED` in Sync/Async `send()`, **`4,733 passed / 1 skipped / 0 failed`**).
   - **Part B (Updated `#46` + `#47..#50` = Milestone 50 Standalone Local `upstream/*` PR Branches)**: Amended `#46` (`51787bc`) with `PR-56A` and cut `#47` (`356bde3`), `#48` (`9a16fc0`), `#49` (`c8544e9`), `#50` (`0a683d7`) directly on `origin/master@e347fb5`, all 5 passing `ruff`, full upstream `mypy httpx tests` (60 files, 0 issues), 100% modified-line branch coverage, targeted pytest, and `7a97d618` 1st-try `VERDICT: APPROVE` (5/5); verified `0` CRLF across `benchmarks/lab/patches/*.patch`.
2. **Wave 32 Direction (Auto-Started)**: Run real-socket multi-protocol concurrency & failure-mode stress testing (multi-threaded Sync `Client` + concurrent `asyncio`/`trio` `AsyncClient` on AnyIO & native `_AsyncIONetworkBackend`, HTTP/1.1 & TLS 1.3 HTTP/2) plus a focused thread-safety/concurrency audit (`7a97d618`), fix any newly surfaced bugs RED-first, and cut high-impact local `upstream/*` branches `#51+` (`PR-49D`, `PR-51C`).

## 2026-12-02 10:18 (+08:00) — Strict Local-Only Push Pause Reaffirmed, Wave 32 Complete (`PR-57A..PR-57F` + `#51..#54`) & Wave 33 Hot-Path + Upstream Direction
1. **Strict Local-Only Push Pause (09:15 & 09:46 & 10:16 User Directive, Mandatory)**: GitHub auth is not yet fixed — NEVER run `git push` on ANY branch (`ai-lab/httpx-hardening`, `upstream/*`, or `origin`) until the user explicitly confirms login is restored and requests pushing.
2. **Heartbeat & Persistent Subagents**: Active 15-minute daemon heartbeat is `99aceff7-d9d9-4f79-9fdd-88915c7c2cdd/task-2821` (`*/15 * * * *`, `IsDaemon: true`). Persistently reusing `7a97d618-2c5f-436b-a615-0dab6bdcc853` (Read-Only Code Reviewer & Protocol Auditor, `Model: inherit`) and `30e37cb1-dc9a-4f9d-baac-a0e55524f34a` (Perf & Upstream Impact Analyst, `Model: inherit`).
3. **Wave 32 Complete (`PR-57A..PR-57F` + 3-Round Loopback Check + Amended `#47` & `#51..#54`, Total 54 Local `upstream/*` Branches)**:
   - **Part A (`PR-57A..PR-57F`)**: `7843660` (`DigestAuth` monotonic `nc` & stable `-sess` `cnonce`), `5228275` (8-iterator `StreamClosed` resume-after-close), `a4e626a` (`start_tls` concurrent `aclose()` race via `proto.closed_locally` + closed `io.BytesIO` parity), `9fd92c3` (`PR-57D` 32 KiB windowed `splitlines()` `4.0–20.3×` speedup, `< 1 MiB` early-break peak), `95158a8` (`PR-57E` cookie fast path `6.31×` header / `2.29–2.50×` E2E), `c679636` (`PR-57F` `Headers`/`URL`/`build_request` fast paths `2.3–4.2×`, **combined `PR-57E+F` `3.06–3.16×` cookie E2E**, local commit only), **`4,752 passed / 1 skipped / 0 failed`** offline, 3-round loopback regression clean.
   - **Part B (5/5 `7a97d618` `VERDICT: APPROVE`, Local Only)**: Amended `#47` (`011ce15`) with `PR-57D` and cut `#51` (`05e7761`), `#52` (`4030eab`), `#53` (`b6e48c4`), `#54` (`bf8aa9c`, fixed `e347fb5` `get_list(..., split_commas=True)` non-OWS whitespace bug caught by `7a97d618`), all passing `ruff` + `mypy httpx tests` (60 files, 0 issues) + 100% modified-line branch coverage; `0` CRLF across `benchmarks/lab/patches/*.patch`.
4. **Wave 33 Direction (Auto-Started, Strictly Local Commits Only)**:
   - **Part A (`PR-58A..PR-58C`)**: `Cookies.extract_cookies` guarded `_StrictCookieJar` fast path (`8×` prototype), `build_request` cookies/body zero-double-copy + `_try_set_strict_cookie_header` bucket IP hoist + `collections.abc` `isinstance` cleanup, and `ContextVar` re-entrant `_shield_cancellation()` deduplication (eliminating 27% Async `HTTPTransport` E2E double `CancelScope` penalty) + transport URL/Proxy-Auth single-pass dedup.
   - **Part B (`#55..#59`)**: Standalone local `upstream/*` PRs on `origin/master@e347fb5` (`fix-url-password-scrubbing`, `fix-sslkeylogfile-and-proxy-trust-env`, `fix-urlpattern-and-noproxy-spoofing`, `fix-streaming-resume-after-close`, `fix-digest-auth-concurrency-and-redirect-isolation`).

## 2026-12-02 16:08 (+08:00) — Wave 33 Completion (`PR-58A..D`, `PR-58X1..X4`, `#55..#59` = 59 Standalone Branches), Heartbeat Rebuild & Wave 34 Direction
1. **Strict Local-Only Push Pause Maintained**: Zero `git push` executed across `ai-lab/httpx-hardening`, `upstream/*`, or `origin`; all commits stay strictly local until the user explicitly confirms GitHub auth is restored and asks to push.
2. **Heartbeat & Persistent Subagents**: Rebuilt 15-minute silent daemon heartbeat after server restart (`99aceff7-d9d9-4f79-9fdd-88915c7c2cdd/task-4238`, `*/15 * * * *`, `IsDaemon: true`). Persistently reusing `7a97d618-2c5f-436b-a615-0dab6bdcc853` (Read-Only Code Reviewer & Protocol Auditor, `Model: inherit`) and `30e37cb1-dc9a-4f9d-baac-a0e55524f34a` (Perf & Upstream Impact Analyst, `Model: inherit`).
3. **Spot-Check RED→GREEN Evidence & 4-Category Audit (`21738dcb`)**: Verified verbatim isolated-worktree BEFORE→AFTER test proof for `95158a8`, `d8bbe79`, and `5228275`; independent 4-category audit confirmed **0 cross-origin redirect auth/cookie leaks** and uncovered **4 real stream-cleanup/parity bugs**, each fixed RED-first 1-bug-per-commit (`5335239` `PR-58X1`, `f657f7c` `PR-58X2`, `f779ccb` `PR-58X3`, `c7806ca` `PR-58X4`).
4. **Wave 33 Complete (13/13 `7a97d618` `VERDICT: APPROVE`, `4,785 passed / 1 skipped / 0 failed` Offline, 59 Standalone `upstream/*` Branches)**:
   - **Part A (`PR-58A..D` + `PR-58X1..X4`)**: `d8bbe79` (`Cookies.extract_cookies` `3.50–4.84×`, Sync/Async E2E `2.05–2.56×`), `5335239`/`f657f7c`/`f779ccb`/`c7806ca` (4 audit fixes), `eb1f221` (`build_request` bodies + `Headers.update` `2.32×` + `POST` `1.76–2.63×` + 0 remaining `isinstance(..., typing.*)`), `a8fd0ed` (direct guarded `_aclose_unshielded()` hops — abandoning `ContextVar` after `7a97d618` proved child-task & inner-cancel soundness flaws — achieving `Response.aclose()` `1.67× / -40.2%` & transport stub `1.13–1.20×`, plus clean 3-round loopback check), and `ebe8aa5` (`PR-58D` `_stream_eof` EOF-flush false `StreamClosed` + `chunker.flush()` close fix caught while porting `#58`).
   - **Part B (`#55..#59`, 5/5 1st-Try `APPROVE`)**: Cut & verified `#55` (`cd20c36`), `#56` (`e96a2ba`), `#57` (`39dcacc`), `#58` (`acf87e9`), and `#59` (`120aeaf`) directly on `origin/master@e347fb5` (all passing `ruff`, `mypy httpx tests` 60 files, 100% modified-line stmt+branch coverage, targeted pytest, `0` CRLF across `benchmarks/lab/patches/*.patch`).
5. **Wave 34 Direction (Auto-Started, Strictly Local Commits Only)**: Scout remaining `httpx`-owned perf hotspots on `ebe8aa5` via `30e37cb1` (`URL.__init__` / `Response.__init__` / `MultipartStream` / transport response wrapping) and cut next standalone local `upstream/*` PR batch `#60..#64`.

## 2026-12-02 18:07 (+08:00) — Wave 34 Completion (`PR-59A..PR-59B` + `#60..#64` & Amended `#38`/`#53` = 64 Standalone Branches) & Wave 35 Direction
1. **Strict Local-Only Push Pause Maintained**: Zero `git push` executed across `ai-lab/httpx-hardening`, `upstream/*`, or `origin`; all commits stay strictly local until the user explicitly confirms GitHub auth is fixed and requests pushing.
2. **Wave 34 Complete (9/9 `7a97d618` `VERDICT: APPROVE`, `4,794 passed / 1 skipped / 0 failed` Offline, 64 Standalone `upstream/*` Branches)**:
   - **Part A (`PR-59A..PR-59B` + Loopback Check)**: `a23c554` (`encode_urlencoded_data` `1.59–2.24×`, Sync/Async `POST(data=...)` `1.17–1.43×`, 5/5 rounds), `27706ca` (`Cookies` init/scope/set + lazy thread-safe `@property _extracting_host` `1.89–2.76×`, 3/3 isolated-worktree rounds, `294 passed` across 27 cookie/redirect suites, **`4,794 passed / 1 skipped / 0 failed`**); 3-round `bench_e2e_loopback.py` confirmed 0 regressions.
   - **Part B (`#60..#64` + Amended `#38`/`#53`, 7/7 1st-Try `APPROVE`)**: Cut & verified `#60` (`591f1de`), `#61` (`bab571b`), `#62` (`6349927`), `#63` (`4f837af`), `#64` (`b0062d9`) directly on `origin/master@e347fb5`, and folded `PR-58X1` into `#38` (`753a96c`) and `PR-58X2` into `#53` (`b63a55c`), all passing `ruff`, `mypy httpx tests` (60 files, 0 issues), 100% modified-line branch coverage, targeted pytest, and `0` CRLF across `benchmarks/lab/patches/*.patch`.
3. **Wave 35 Direction (Auto-Started from `30e37cb1` Live-Reproduced Audit, Strictly Local Commits Only)**:
   - **Part A (`PR-60A..PR-60C`)**: Fix all 4 live-reproduced bugs on `27706ca` RED-first (`PR-60A`: same-response `Set-Cookie` set-then-revoke order reversal + empty nested dict leak in `_try_extract_strict_cookies`; `PR-60B`: mismatched `SyncByteStream` & suspended sync-generator leaks across `AsyncClient` / `ASGITransport` / `AsyncHTTPTransport`; `PR-60C`: non-`str` return from callable `Response.default_encoding`).
   - **Part B (`#65..#69`)**: Cut 5 new disjoint standalone local `upstream/*` branches on `origin/master@e347fb5` (`fix-oneshot-and-nonseekable-stream-replay`, `fix-sni-hostname-validation-parity`, `fix-url-conflicting-kwargs-and-colon-smuggling`, `fix-asgi-upload-errors-and-chunk-validation`, `fix-cookies-and-headers-mapping-equality`).

## 2026-12-02 20:02 (+08:00) — Wave 35 Completion (`PR-60A..PR-60C` + `#65..#69` = 69 Standalone Branches), Heartbeat Rebuild & Wave 36 Direction
1. **Strict Local-Only Push Pause Maintained & Heartbeat Rebuilt**: Zero `git push` executed across `ai-lab/httpx-hardening`, `upstream/*`, or `origin`; rebuilt 15-minute silent daemon heartbeat (`99aceff7-d9d9-4f79-9fdd-88915c7c2cdd/task-5015`, `*/15 * * * *`, `IsDaemon: true`) after server restart.
2. **Wave 35 Complete (8/8 `7a97d618` `VERDICT: APPROVE`, `4,828 passed / 1 skipped / 0 failed` Offline, 69 Standalone `upstream/*` Branches)**:
   - **Part A (`PR-60A..PR-60C`)**: `470891e` (RFC 6265 §5.3 same-response `Set-Cookie` wire order + empty nested dict pruning & `_next_expiry` reset, `4,810 passed`), `98c7cb2` (`AsyncClient` mismatched `SyncByteStream` & suspended sync-generator cleanup preserving `PR-30A`/`PR-35F` transport polarity symmetry & dual-protocol `ByteStream` single-close, strengthening 3 older lab assertions in `test_pr21b`/`test_pr23c`/`test_pr35b`, `4,814 passed`), `032f0be` (`Response.encoding` / `_is_known_encoding` non-`str` & unhashable callable `default_encoding` guard, **`4,828 passed / 1 skipped / 0 failed`**).
   - **Part B (`#65..#69`, 5/5 `APPROVE`)**: Cut & verified `#65` (`de24a6e`, added Windows `os.pipe()` `S_ISREG` guard caught by `7a97d618`), `#66` (`b1e4d44`), `#67` (`0df676e`, 665 passed incl. 563 WHATWG, `_urlparse.py` 100%), `#68` (`c88578b`), and `#69` (`67b107c`, added `bytearray`/`memoryview` `Headers.__eq__` guard caught by `7a97d618`) directly on `origin/master@e347fb5`, all passing `ruff`, `mypy httpx tests` (60 files, 0 issues), 100% modified-line branch coverage, and `0` CRLF across `benchmarks/lab/patches/*.patch`.
3. **Wave 36 Direction (Auto-Started from `30e37cb1` Live-Reproduced Audit, Strictly Local Commits Only)**:
   - **Part A (`PR-61A..PR-61C`)**: Fix all 3 live-reproduced bugs on `032f0be` RED-first (`PR-61A`: close all 3 remaining same-response `Set-Cookie` wire-order bypasses incl. ignored `Set-Cookie2`, `rfc2965=True`, and plain `CookieJar()`; `PR-61B`: iterative `_flatten_multi_children` in `MultiDecoder.decode()`/`flush()`; `PR-61C`: `NetRCAuth` skip `.netrc` `default` credentials on hostless/relative URLs).
   - **Part B (`#70..#74` + Folds)**: Cut `#70..#74` (`fix-set-cookie-wire-order-and-bucket-pruning`, `fix-client-init-rollback-and-invalid-redirect-location`, `fix-transport-timeout-diagnostics-and-init-validation`, `fix-headers-encoding-update-and-multibyte-keys`, `fix-text-stream-and-content-type-rejection`) and fold `PR-60B`/`PR-60C`/`PR-61B` cleanly into `#38`/`#46`/`#53`/`#54`.

## 2026-12-03 00:10 (+08:00) — Wave 36 10/10 Finalized & Wave 37 100% Complete (`PR-62A..C` + `#75..#79` & 3 Folds = 79/79 Approved Standalone Branches)
1. **Strict Local-Only Push Pause Maintained**: Zero `git push` executed across `ai-lab/httpx-hardening`, `upstream/*`, or `origin`; all commits remain strictly local until the user confirms GitHub auth is fixed and explicitly asks to push.
2. **Wave 36 Part B 10/10 Approved (74/74 Milestone)**: Resolved all 3 minor `7a97d618` `REQUEST_CHANGES` cleanly (`#70` `76b6c36` lockless/custom `CookieJar` guard, `#54` `3a1de51` unread streaming `return "utf-8"` + widened `_is_known_encoding`, `#53` `9a9cef7` `initial_stream` double-`aclose` guard), all receiving v2 `VERDICT: APPROVE`.
3. **Wave 37 Part A Complete (`4,926 passed / 1 skipped / 0 failed` Offline)**:
   - `7943370` (`PR-62A`): Tightened `AUTHORITY_REGEX` `port=r"[^@\[\]]*"`, added `_HOSTPORT_REGEX` + `_mask_authority_credentials()`, and deterministic `rpartition("@")` in `_parse_authority()` eliminating plaintext password leaks on malformed authorities across `URL`, `Proxy`, and Sync/Async redirects (`7a97d618` 1st-try `APPROVE`).
   - `23c838e` (`PR-62B`): Added `_validate_header_encoding(encoding: object) -> str` (rejecting non-`str`, unknown/non-text/`_DISALLOWED_TEXT_ENCODINGS`, and NUL while normalizing `str` subclasses to exact `str` for unhashable subclass safety) upfront in `Headers.__init__` and `Headers.encoding.setter` (`7a97d618` v2 `APPROVE`).
   - `3997001` (`PR-62C`): Validated `chunk_size` upfront as line 1 of `Response.iter_raw()` and `Response.aiter_raw()` for 100% 6-iterator Sync/Async parity (`7a97d618` 1st-try `APPROVE`).
   - **Explicit Contract Decision (`PR-62D` Skipped)**: Kept `URL(..., port=True/False)` raising `httpx.InvalidURL` (rather than `TypeError`) because `test_pr1_hardening.py:334`, `test_pr44j_url_port_and_bytes_validation.py:37`, and `#67` explicitly lock in that backwards-compatible contract.
4. **Wave 37 Part B Complete (`8/8` 1st-Try `VERDICT: APPROVE`, 79/79 Approved Standalone Local Branches)**:
   - Cut & verified `#75` (`b942df3` netrc), `#76` (`910a06d` proxy ssl/auth dedup), `#77` (`b347457` WSGI chunk validation/snapshotting), `#78` (`20fd86c` CLI security/input hardening), and `#79` (`e48dbbf` transport post-pool response & request stream cleanup) directly on `origin/master@e347fb5`.
   - Folded `PR-62A` into `#3` (`f70a790`) and `#62` (`f4d276d`), and folded `PR-62B` into `#73` (`af8ff4d`); verified `#28` (`ab51a66`) already had `PR-62C` upfront validation. All 8 passed `ruff`, `mypy httpx tests` (60 files, 0 issues), 100% modified-line branch coverage, `7a97d618` 1st-try `APPROVE`, and `PATCH_CRLF_COUNT=0`.
5. **Wave 38 Auto-Started**: Read-only scout `30e37cb1` actively hunting 3 live-reproduced findings on `3997001` (`PR-63A..C`) + `#80..#84` disjoint upstream candidates.

## 2026-12-03 01:34 (+08:00) — Wave 38 100% Complete (`PR-63A..C` Breaking 5,002 Offline Tests + `#80..#84` & Amended `#2` = 84/84 Approved Standalone Branches)
1. **Strict Local-Only Push Pause Maintained & Heartbeat Rebuilt**: Zero `git push` executed across `ai-lab/httpx-hardening`, `upstream/*`, or `origin`; rebuilt 15-minute silent daemon heartbeat (`99aceff7-d9d9-4f79-9fdd-88915c7c2cdd/task-6315`, `*/15 * * * *`, `IsDaemon: true`) after server restart.
2. **Wave 38 Part A Complete (`5,002 passed / 1 skipped / 0 failed` Offline)**:
   - `d043716` (`PR-63A`): Disallowed `@` inside `[...]` across URL regexes, rejected `@` upfront in `netloc`/`host`/`port` kwargs, and scrubbed direct `encode_host()`/`_encode_punycode_host()` errors via `_scrub_host_for_error()` (`7a97d618` 1st-try `APPROVE`, `4,946 passed`).
   - `18e8f29` (`PR-63B`): Enforced RFC 2046 §5.1.1 70-byte boundary limit and RFC 9110 §5.6.2 77-byte `tchar` boundary set in `MultipartStream.__init__()` and aligned old `PR-33D` translate-equivalence lab test (`7a97d618` v2 `APPROVE`, `4,980 passed`).
   - `d42430c` (`PR-63C`): Validated leading-dot and NUL-byte `server_hostname` (`str` & `bytes`) upfront in `_AsyncIOStream.start_tls()` before `proto.is_tls = True` / `loop.start_tls()`, closing the stream and raising `ValueError` consistently (`7a97d618` 1st-try `APPROVE`, **`5,002 passed / 1 skipped / 0 failed`**).
3. **Wave 38 Part B Complete (`6/6` 1st-Try `VERDICT: APPROVE`, 84/84 Approved Standalone Local Branches)**:
   - Cut & verified `#80` (`7879a33` DigestAuth `extensions["target"]`), `#81` (`494443c` RFC 6265 relative `Set-Cookie Path` default-path fallback), `#82` (`cb3c940` `BaseClient._enforce_trailing_slash` & `_merge_url` query/fragment preservation), `#83` (`a8190d5` RFC 8288 `_parse_header_links` hardening), and `#84` (`df966f9` URL component `@` rejection & `encode_host` scrubbing) directly on `origin/master@e347fb5`, and folded `PR-63B` into `#2` (`2d120db`). All 6 passed `ruff`, `mypy httpx tests` (60/60), 100% modified-line branch coverage, `7a97d618` 1st-try `APPROVE`, and `PATCH_CRLF_COUNT=0`.
4. **Wave 39 Auto-Started**: Read-only scout `30e37cb1` running fast audit on `d42430c` for `PR-64A..C` + `#85..#89`.

## 2026-12-03 02:46 (+08:00) — Wave 39 100% Complete (`PR-64A..C`, `5,041` Offline Tests + `#85..#88` & Amended `#73`/`#78` = 88/88 Strictly Disjoint Approved Standalone Branches)
1. **Strict Local-Only Push Pause Maintained**: Zero `git push` executed across `ai-lab/httpx-hardening`, `upstream/*`, or `origin`.
2. **Wave 39 Part A Complete (`5,041 passed / 1 skipped / 0 failed` Offline)**:
   - `0cafa7e` (`PR-64A`): Validated `Cookies.set()` `domain` & `path` with symmetric exact-`str` fast-path guards (`type(...) is not str`) and regex rejection of ASCII CTLs, whitespace (domain), and `;`, blocking `MozillaCookieJar.save()` line/tab injection (`7a97d618` v2 `APPROVE`, `5,022 passed`).
   - `ffe176b` (`PR-64B`): Added upfront `bool`/non-`int` and bytes-like `TypeError` guards in `_AsyncIOStream.read()`, `_AsyncIOStream.write()` (widened contravariantly to `bytes | bytearray | memoryview`), and `_AsyncIONetworkBackend.connect_tcp()` (`7a97d618` 1st-try `APPROVE`, `5,038 passed`).
   - `cdeeb4f` (`PR-64C`): Fixed `httpx/_main.py:546` (`content is not None`) so `--content ""` defaults to `POST` matching `--json '""'` (`7a97d618` 1st-try `APPROVE`, **`5,041 passed / 1 skipped / 0 failed`**).
3. **Wave 39 Part B Complete (88/88 Strictly Disjoint Approved Standalone Local Branches)**:
   - Cut & verified `#85` (`2f368d4` cookies set domain/path injection), `#86` (`6e0c19a` transport `local_address` validation), `#87` (`d995f22` `Content-Type` charset RFC 2231), `#88` (`e22a6c0` async mismatched sync response cleanup), and folded `PR-40D` into `#73` (`f270e5b`) and `PR-64C` into `#78` (`254a351`). Dropped temporary `fix-content-reject-mapping-subclasses` after `7a97d618` flagged overlap with `#74` (`f47bc9e`) to preserve 100% disjointness (`PATCH_CRLF_COUNT=0`).
4. **Wave 40 Auto-Started (`PR-65A..C` + `#89..#93`)**: Starting RED-first with `PR-65A` (`Location` HTTP OWS stripping in `BaseClient._redirect_url()`), `PR-65B` (`_AsyncIONetworkBackend` `host`/`local_address`/`path` `str` guards), and `PR-65C` (`Cookies.get`/`delete`/`clear` `path` `TypeError` symmetry).

## 2026-12-03 03:54 (+08:00) — Wave 40 100% Complete (`PR-65A..C`, `5,081` Offline Tests + `#89..#91` & Amended `#85` = 91/91 Strictly Disjoint Approved Standalone Branches)
1. **Strict Local-Only Push Pause Maintained**: Zero `git push` executed across `ai-lab/httpx-hardening`, `upstream/*`, or `origin`.
2. **Wave 40 Part A Complete (`5,081 passed / 1 skipped / 0 failed` Offline)**:
   - `2927f84` (`PR-65A`): Stripped strict RFC 9110 HTTP OWS (`" \t"`) from `Location` headers in `BaseClient._redirect_url()`, preventing OWS-padded absolute URLs from resolving as same-origin relative paths with leaked `Authorization` (`7a97d618` 1st-try `APPROVE`, `5,063 passed`).
   - `e59d038` (`PR-65B`): Added upfront `isinstance(..., str)` guards for `host`/`local_address`/`path` (and NUL-byte `httpcore.ConnectError`) in `_AsyncIONetworkBackend` (`7a97d618` 1st-try `APPROVE`, `5,074 passed`).
   - `0e8dc3d` (`PR-65C`): Added `path` `str` `TypeError` symmetry across `Cookies.get`/`delete`/`clear` while preserving `Mapping.get(non_str_key) is None` (`7a97d618` 1st-try `APPROVE`, **`5,081 passed / 1 skipped / 0 failed`**).
3. **Wave 40 Part B Complete (`4/4` 1st-Try `VERDICT: APPROVE`, 91/91 Strictly Disjoint Approved Standalone Local Branches)**:
   - Cut & verified `#89` (`ea574d6` redirect extensions/hostless HTTP(S)/Location OWS), `#90` (`aa53449` transport request stream polarity without `assert`), `#91` (`6109a9c` auth flow yielded `Request` validation & coroutine close), and folded `PR-65C` (`domain` + `path` symmetry) into `#85` (`6cb3329`). All 4 passed `ruff`, `mypy httpx tests` (60/60), 100% modified-line branch coverage, `7a97d618` 1st-try `APPROVE`, and `PATCH_CRLF_COUNT=0`.
4. **Wave 41 Auto-Started (`PR-66A..C` + `#92..#95`)**: Starting RED-first with `PR-66A` (`NetRCAuth(file=...)` OS FD hijack rejection), `PR-66B` (`WSGITransport._parse_wsgi_status` strict RFC 9112/PEP 3333 validation), and `PR-66C` (`ASGITransport`/`WSGITransport` eager init validation).

## 2026-12-06 05:09 (+08:00) — Wave 41 100% Complete (`PR-66A..C`, `5,178` Offline Tests + `#92..#95` & Amended `#6`/`#31`/`#75` = 95/95 Strictly Disjoint Approved Standalone Branches)
1. **Strict Local-Only Push Pause Maintained & Heartbeat Rebuilt**: Zero `git push` executed across `ai-lab/httpx-hardening`, `upstream/*`, or `origin`; rebuilt 15-minute daemon heartbeat (`task-6959`) after server restart.
2. **Wave 41 Part A Complete (`5,178 passed / 1 skipped / 0 failed` Offline)**:
   - `5ccb80f` (`PR-66A`): Rejects `int`/`bool`/`bytes`/`os.PathLike[bytes]` in `NetRCAuth(file=...)` via exact-`str` fast path + `os.fspath()` before `netrc.netrc` opens/closes arbitrary OS FDs (`7a97d618` 1st-try `APPROVE`, `5,101 passed`).
   - `b7e2ac6` (`PR-66B`): Enforces strict RFC 9112 §4 / PEP 3333 status-line regex in `WSGITransport._parse_wsgi_status()` rejecting CRLF/NUL/CTL/DEL/non-latin-1/leading whitespace while preserving bare 3-digit codes (`7a97d618` 1st-try `APPROVE`, `5,142 passed`).
   - `422a133` (`PR-66C`): Eagerly validates `app`/`raise_app_exceptions`/`root_path`/`client`/`script_name`/`remote_addr` in `ASGITransport.__init__` and `WSGITransport.__init__`, eliminating fake `500` masking (`7a97d618` 1st-try `APPROVE`, **`5,178 passed / 1 skipped / 0 failed`**).
3. **Wave 41 Part B Complete (`7/7` 1st-Try `VERDICT: APPROVE`, 95/95 Strictly Disjoint Approved Standalone Local Branches)**:
   - Cut & verified `#92` (`ab7a2d4` redirect method-switch `Expect`/`Content-Range`/`Content-MD5`/`Content-Digest` stripping with 1:1 Sync+Async 5-status coverage), `#93` (`569c408` sync `ResponseStream.close()` inner generator cleanup), `#94` (`c2ee3aa` ASGI lazy `__aiter__` & deterministic custom/asyncgen stream cleanup), `#95` (`f6342a2` ASGI/WSGI eager init validation), plus clean folds into `#75` (`7082845`, `PR-66A`), `#6` (`b094e76`, `PR-66B`), and `#31` (`fe08b63`, `PR-43M`). All passed `ruff`, `mypy httpx tests` (60/60), 100% modified-line branch coverage, `7a97d618` `APPROVE`, and `PATCH_CRLF_COUNT=0`.
4. **Wave 42 Auto-Started (`PR-67A..C` + `#96..#100` -> 100/100 Milestone)**: Prioritizing highest user-visible impact: `PR-67A` (`DigestAuth` RFC 7616 `SHA-512-256` & `SHA-512-256-SESS`), `PR-67B` (`WSGITransport`/`ASGITransport` outbound method & header smuggling parity with `HTTPTransport`/`AsyncHTTPTransport`), and `PR-67C` (`Cookies.extract_cookies()` zero-alloc fast skip + `BaseClient.build_request()` absolute-URL `dict` `params=` fast path with paired BEFORE→AFTER benchmarks).

## 2026-12-06 08:15 (+08:00) — Wave 42 & 100/100 Standalone Upstream Branch Milestone COMPLETE (`PR-67A..C`, `PR-68A..B`, `5,261` Offline Tests, `100/100` Strictly Disjoint Approved Local Branches)
1. **Strict Local-Only Push Pause Maintained**: Zero `git push` executed across `ai-lab/httpx-hardening`, `upstream/*`, or `origin`.
2. **4-Category Adversarial Audit (`c8683cd5`) & Immediate Remediation (`PR-68A`, `PR-68B`)**:
   - Category 1 (cross-origin redirect auth/header leaks): **0 remaining live bugs**.
   - Category 2 (unclosed streams on exceptions/cancellation): Fixed both `HIGH` live bugs RED-first (`6abf0cd` `PR-68A` guarding `_content_length_exceeds`/`_get_content_decoder`/`TextDecoder` setup; `4774a34` `PR-68B` replacing `@[async]contextmanager` `_closing_iter`/`_aclosing_iter` with `__slots__` classes fixing Trio `CancelScope` / asyncio `athrow`).
   - Optional MEDIUM backlog logged for post-milestone consideration: `AsyncClient.__init__` partial-mount rollback symmetry, ASGI Unicode vs WSGI punycode `SERVER_NAME`, `QueryParams.get(1)` vs `get_list(1)` (IPv6 non-compression intentionally kept locked per upstream tests).
3. **`PR-67C` (`3cf9fdb`) Paired Idle-CPU Benchmarks Verified**: 7-round rotating isolated `python -I` run on idle CPU confirmed `extract_cookies_no_cookie` `-17.6%` (`1.21x`), `build_request_abs_params` `-19.4%` (`1.24x`), `sync_client_get_abs_params` `-10.4%` (`1.12x`), `async_client_get_abs_params` `-2.6%` (`1.03x`), with zero regression on non-target guards (`build_request_abs_noparams` `-1.2%`); full offline **`5,261 passed / 1 skipped / 8 deselected / 0 failed`**.
4. **100/100 Strictly Disjoint Approved Standalone `upstream/*` Branches (`#96..#100` + Amended `#51`/`#53`/`#87`)**:
   - Pre-cut hunk audit caught `URL.join` & sibling-credential overlap with `#13` (`fab8d7c`)/`#3` (`f70a790`), replacing them with 100% disjoint Wave 42 fixes (`#99` `PR-67A` SHA-512-256 and `#100` `PR-68A` response decoder setup stream-leak guards).
   - Verified independent isolated BEFORE (`origin/master@e347fb5`) → AFTER (`branch SHA`) failure-to-pass proof for each of `#96..#100` individually (`#96` `3 failed→3 passed`, `#97` `2 failed→2 passed`, `#98` `1 failed→1 passed`, `#99` `6 failed→6 passed`, `#100` `3 failed→3 passed`).
   - All 8 Wave 42 Part B commits (`#96..#100` + `#51`/`#53`/`#87`) passed `ruff`, `mypy httpx tests` (60/60), 100% modified-line coverage, `UPSTREAM_BRANCH_COUNT=100`, `NON_SINGLE_PARENT_COUNT=0`, `PATCH_CRLF_COUNT=0`, and `7a97d618` 1st-try `VERDICT: APPROVE`.












