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





