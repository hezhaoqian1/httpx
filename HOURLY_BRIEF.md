# HTTPX Hardening Lab — Hourly Brief (6 Commits Landed)

- **Window**: `2026-11-27 16:07` – `17:02 +08:00`
- **Branch**: `ai-lab/httpx-hardening` (Base: `e347fb5`, HTTPX `0.29.0`)
- **Commits Landed**: **6 red-team-`APPROVE`d commits** (cumulative `git diff --stat e347fb5..HEAD`: **19 files changed, 6001 insertions(+), 87 deletions(-)**)

## 1. Commits Landed & Diff Summary
1. `fe9b10e` `chore(lab): initialize baseline, roadmap, decisions, and agent registry` (`+212`)
2. `17ee981` `fix(security): harden cross-origin Proxy-Authorization, URL/IPv6/IDNA parsing, and Windows multipart validation` (`+584/-36`) — **PR-1 v3 / RISK-1**
3. `fff7cd5` `test(lab): add deterministic Sync/Async parity harness, security fuzzer, and core micro-benchmarks` (`+3519`) — **251 local lab tests + 28 benchmarks**
4. `7a59b80` `test(env): isolate OS registry system proxies in clean_environ fixture` (`+27/-8`) — **restored 147/147 proxy/client/utils/exceptions tests to green**
5. `fc97ce2` `fix(security): harden DigestAuth origin isolation, RFC 9110 parsing, and anti-poisoning` (`+1276/-56`) — **PR-2 v2 / RISK-2**
6. `2edee08` `fix(security): harden multipart MIME headers and boundary validation` (`+404/-8`) — **PR-3 v2 / RISK-4** (eliminated `# type: ignore` in `httpx/_multipart.py`)

## 2. Test Counts, Coverage & Micro-Benchmarks (100% Local `MockTransport`/`ASGITransport`)
- **Committed Lab Tests**: **383 deterministic local tests** (`122` Sync/Async parity + `71` security fuzzer + `58` PR-1 hardening + `40` PR-2 DigestAuth + `92` PR-3 Multipart CRLF), **0 skips**, **0 `# type: ignore`**.
- **In-Flight TDD Suites**: `tests/lab/test_pr7_leaks_and_parity.py` (**24/24** Sync+Async RISK-3/5 leak reproducers confirmed failing pre-fix) + `tests/lab/test_pr4_proxy_and_scrubbing.py` (PR-4/PR-5 reproducers).
- **Coverage on All Hardened Modules & Lab Suites**: **100.0%** (`httpx/_client.py`, `_urlparse.py`, `_urls.py`, `_auth.py` 310/310, `_multipart.py` 178/178, and every committed file in `tests/lab/*` at 100%).
- **Micro-Benchmarks**: 28-benchmark baseline locked in `benchmarks/lab/bench_core.py` (including `Cookies.extract_cookies` no-cookie `13.49 us/op`); Phase 3 speedups intentionally queued after Sync/Async stream leak & remaining P1 security commits per `DECISIONS.md`.

## 3. Real Defects Caught & Eliminated by Red-Team Gate (`reviewer-agent`)
- **PR-1 (`REQUEST_CHANGES` x2 -> `APPROVE`)**: `AUTHORITY_REGEX` & `COMPONENT_REGEX["host"]` bracket backtracking (`[abc]8080`, `foo]bar`), `assert authority_match` crash, IPv6 `%zone` (`[::1%ü]` `UnicodeEncodeError` & `[::1%foo bar]` `Host` space injection), IDNA `xn--n3h..` empty-label bypass.
- **PR-2 (`REQUEST_CHANGES` x1 -> `APPROVE`)**: Non-ASCII `WWW-Authenticate` causing `UnicodeEncodeError` + permanent `DigestAuth` state poisoning, RFC 9110 empty list elements (`, Digest ...`) & `token68` (`Bearer /abc123==`), `_merge_response_cookies` dropping duplicate-name path-scoped cookies.
- **PR-3 (`REQUEST_CHANGES` x1 -> `APPROVE`)**: Boundary `;`/space/quote/C0/DEL parameter injection & desync (`boundary=abc; injected=1`, `boundary="abc`), non-ASCII/Unicode-separator MIME part header names (`\u2028`, `\u0085`), C0/DEL header values (`\x0b`, `\x7f`).

## 4. Active Work & Next Decision Forks
- **In Progress Now**: **PR-7 (Sync/Async stream/mount/auth-generator cleanup leaks + Transport `close`/`aclose` mapping + `max_redirects`/history + `DeflateDecoder` + `chunk_size`)** (`httpx-core-agent`), followed immediately by **PR-4 (`URLPattern`/`NO_PROXY` CIDR) + PR-5 (URL password log scrubbing)**, then Phase 3 hot-path optimizations.
- **Decision Forks for Next Check-In**:
  1. **After PR-7 (Stream Leaks)**: Land **PR-4 (`URLPattern`/`NO_PROXY` CIDR) + PR-5 (URL password log/repr scrubbing)** first (Recommended — completes all P0/P1 security hardening before perf), or jump straight into Phase 3 hot-path speedups (`Headers`/`Cookies`/`URL`/`Multipart`/`ByteChunker`)?
  2. **Cookie Subdomain/Cross-Origin Policy**: Keep stdlib `CookieJar` default (`strict_ns_domain=0`) for 100% upstream compat, or enforce RFC 6265 host-only subdomain isolation?
  3. **Outbound `Request` Header CRLF**: Add defense-in-depth CRLF/NUL validation at `Request` outbound boundary (keeping lenient `Response` header parsing)?
