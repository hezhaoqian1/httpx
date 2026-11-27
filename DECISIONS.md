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












