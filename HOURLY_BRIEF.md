# HTTPX Hardening Lab — Hourly Brief (16:07 Snapshot)

- **Window**: `2026-11-27 13:34` – `16:07 +08:00` *(includes 13:57–15:58 HTTP 429 quota cooldown; now fully resumed)*
- **Branch**: `ai-lab/httpx-hardening` (Base: `e347fb5`, HTTPX `0.29.0`)
- **Commits Landed**: `0` (PR-1 underwent 2 strict red-team `REQUEST_CHANGES` cycles — catching bracket backtracking + IPv6 `%zone` crash + IDNA `xn--n3h..` bypass — and PR-1 v3 is finishing final `mypy` check for `APPROVE` & commit)

## 1. Diff, Test Suite & Micro-Benchmark Status
- **PR-1 v3 Core Diff (`git diff --stat httpx/`)**:
  `httpx/_client.py | 40`, `httpx/_multipart.py | 4`, `httpx/_urlparse.py | 67`, `httpx/_urls.py | 7` -> **4 files changed, 82 insertions(+), 36 deletions(-)**
- **Native Suite**: Baseline `1414 passed / 3 failed / 1 skipped`; targeted PR-1 suite passes `684+` including `563/563` WHATWG URL tests and previously failing Windows multipart test.
- **New Local Lab Suites (`MockTransport`/`ASGITransport`, Zero Network)**:
  - `tests/lab/test_sync_async_parity.py`: **122** Sync vs Async parity tests (`asyncio` + `trio`)
  - `tests/lab/test_security_fuzzer.py`: **71** deterministic seeded security/fuzzer tests
  - `tests/lab/test_pr1_hardening.py`: dedicated PR-1 v3 + RISK-1 Sync/Async regression & 100% coverage suite
- **Micro-Benchmark Baseline (`benchmarks/lab/bench_core.py`, 27 benchmarks, ~4s lightweight run)**:
  - `URL(simple)` `8.31 us/op` | `URL(idna)` `31.85 us/op` | `URL.join` `36.33 us/op`
  - `Headers.update` `5.21 us/op` | `Request.__init__` `34.87 us/op`
  - `MultipartStream(20f+128KB)` `34.47 us/op` | `ByteChunker(100KB->4KB)` `34.99 us/op` | `TextChunker` `60.58 us/op`
  *(Before/after speedup ratios will be measured against committed baseline in Phase 3.)*

## 2. Red-Team Defenses Caught & Top 5 Risks Under Execution
- **Caught & Fixed by Red-Team Gate (PR-1 v1 -> v3)**:
  1. `AUTHORITY_REGEX` & `COMPONENT_REGEX["host"]` bracket backtracking (`http://[abc]8080`, `http://[foo]bar:80`, `copy_with(host="foo]bar")`) + `assert authority_match` `AssertionError` trap (`httpx/_urlparse.py:132,150,314`).
  2. **RISK-1 (P0)**: IPv6 `%zone` (`https://[::1%ü]/`, `https://[::1%foo bar]/`) bypassing `IPv6Address` -> uncaught `UnicodeEncodeError` on `Location` redirect & `Host` space injection; `https://xn--n3h..icom.museum/` empty-label bypass (`httpx/_urlparse.py:374-409`).
  3. 10 dead lines in `tests/lab/` + 4 dead lines in `test_pr1_hardening.py` caught before coverage gate.
- **Next Blocking Risks Queued Immediately After PR-1 v3 Commit**:
  - **RISK-2 (P0 — PR-2)**: `DigestAuth` cross-origin challenge leak, cross-origin 401 hijack, quoted-string/CRLF injection, `ValueError`/`IndexError`/`KeyError` crashes & `_last_challenge` poisoning (`_auth.py:190-327`).
  - **RISK-4 (P0 — PR-3)**: `MultipartStream`/`FileField` body-level MIME header CRLF injection & boundary smuggling bypassing `h11`, caller `headers` dict mutation, `# type: ignore` removal (`_multipart.py:56-241`).
  - **RISK-3 & RISK-5 (P0/P1 — PR-7/PR-8)**: `_send_single_request` & `_send_handling_auth` return-window stream leaks, multi-mount `__enter__`/`__aenter__`/`close`/`aclose` leaks, `Auth` inner generator cleanup, `Transport.close()`/`ResponseStream.close()` `map_httpcore_exceptions()`, `max_redirects=0` + `DigestAuth` & `302->401` history, `DeflateDecoder` 0/1-byte raw-deflate fix, `chunk_size <= 0` validation.

## 3. Next Decision Forks (For Next Hourly Check-In)
1. **Cookie Redirect Scope**: Keep upstream `http.cookiejar` default policy (100% compat) vs hardening RFC 6265 host-only `Set-Cookie` subdomain isolation (`strict_ns_domain`) and domainless `Client(cookies=...)` cross-origin redirect handling?
2. **Header CRLF Boundary**: Enforce strict `\r`/`\n`/`\x00` rejection at `Request` outbound boundary (preserving lenient parsing of malformed server `Response` headers) vs inside `Headers.__init__`/`__setitem__` directly?
3. **Phase 3 Perf Priority**: Prioritize `Headers` + `Cookies.extract_cookies` + `Request._prepare` first (hits every single HTTPX request), or `URL`/`urlparse` + `ByteChunker`/`MultipartStream` first?
