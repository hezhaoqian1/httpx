# HTTPX Hardening Lab — Persistent Agent Memory & State

- **Workspace**: `D:\oss-labs\httpx`
- **Branch**: `ai-lab/httpx-hardening` (Base: `e347fb5`, HTTPX `0.29.0`)
- **Python Toolchain**: `venv\Scripts\python.exe` (CPython 3.12.14), `venv\Scripts\pytest.exe`, `venv\Scripts\mypy.exe`, `venv\Scripts\ruff.exe`, `venv\Scripts\coverage.exe`
- **Heartbeat Task**: `b49efedc-9fc6-4493-991b-722e904626f1/task-3` (`*/5 * * * *`, `IsDaemon: true`)

## Persistent Subagent Roster (NEVER destroy/recreate; reuse via `send_message`)

| Slot | Type | Role | `conversationId` | Ownership | Current Status |
|---|---|---|---|---|---|
| **Slot 1** | `httpx-core-agent` | Core Security & URL Engineer | `1c5d10f0-c863-42ec-94dc-570392384e5d` | `httpx/` ONLY | Round 2: Implementing PR-2 (RISK-2: `DigestAuth` RFC 9110/7616 hardening) |
| **Slot 2** | `httpx-fuzz-bench-agent` | Parity, Fuzz & Bench Engineer | `223f71bb-d4d8-423a-b211-46b5ea1388b2` | `tests/lab/`, `benchmarks/lab/` ONLY | Round 2B: Building `tests/lab/test_pr2_digest_auth.py` |
| **Slot 3** | `reviewer-agent` | Security & Parity Auditor (Read-Only) | `afa73618-9f58-41e9-9440-67db628c608d` | Read-only (ZERO writes) | Approved PR-1 v3 + Lab Suites; standing by for PR-2 red-team review |

## Key Audit Findings Index (From `reviewer-agent` Round 1 Audit)

- **P0-1** `DigestAuth` (`_auth.py:190-328`, `_utils.py:91-92`): Cross-origin challenge reuse, cross-origin 401 hijack, quoted-string/CRLF injection, uncaught `ValueError`/`IndexError`/`KeyError`, permanent `_last_challenge` state poisoning, case-sensitive auth-params, `Cookie` header overwrite.
- **P0-2** Redirect `Proxy-Authorization` (`_client.py:552-560`): Not stripped on cross-origin OR HTTP->HTTPS upgrade (leaks into CONNECT tunnel to origin).
- **P0-3** `MultipartStream`/`FileField` (`_multipart.py:56-67, 134-201, 235-241`): Body-level MIME header CRLF injection / boundary smuggling (bypasses `h11`), in-place mutation of caller `headers` dict, `"content-type" in key.lower()` substring bug, boundary CRLF/case bug + Windows `_TemporaryFileWrapper` text-mode bypass (`_multipart.py:162`).
- **P0-4** `_send_single_request` (`_client.py:1013-1034, 1729-1749`): Response/connection leak if `extract_cookies` or `logger.info` raises.
- **P0-5** `Client`/`AsyncClient` lifecycle (`_client.py:1263-1305, 1978-2019`): Partial mount failure leak in `__enter__`/`__aenter__`, first-exception skips remaining mounts in `close`/`aclose`/`__exit__`/`__aexit__`.
- **P1-1** URL & Redirect Parsing (`_urlparse.py`, `_urls.py`, `_client.py:521-544`): Uppercase scheme skips default port normalization, `AUTHORITY_REGEX` `:?(?P<port>...)` accepts `[::1]8080`, `normalize_port` accepts `-80`/`99999`/`8_0`/`+80`, IPv6 `netloc` `copy_with` crash, IPv6 case normalization, multi-label IDNA decode + invalid punycode `IDNAError` crash, `_redirect_url` leaks `InvalidURL` from `copy_with`/`join`.
- **P1-2** `URLPattern`/`NO_PROXY` (`_utils.py:63-76, 172-224`): Wildcard priority inversion, IPv4 CIDR dropped as URL path, IPv6 CIDR/`[::1]` crash, `all://host:80` port mismatch.
- **P1-3** Credential log leakage (`_client.py:1025, 1740`, `_models.py:496, 808`): URL password printed plaintext in INFO logs, `Request.__repr__`, and `raise_for_status`.
- **P1-4/5/6/7/8** Dual-Stack Lifecycle & Streaming: `_send_handling_auth` return-window leak, `Auth` inner generator unclosed, `max_redirects=0` breaks `DigestAuth` & `302->401` loses redirect history, `HTTPTransport.close()`/`ResponseStream.close()` missing `map_httpcore_exceptions()`, `chunk_size <= 0` data corruption, `IteratorByteStream` silent empty body on redirect, `stream()` missing `cookies` deprecation warning.
- **Perf Hotspots**: `Headers.update` O(N*M) + encoding bug, `Headers.__contains__` list alloc & redundant `.lower()`, `Cookies.extract_cookies` unconditional `email.message.Message` allocation when no `Set-Cookie`, `urlparse` char loop & `quote()` regex on non-`%` strings, `ByteChunker`/`TextChunker`/`LineDecoder` buffer copies.

## Commits Landed on `ai-lab/httpx-hardening`
1. `fe9b10e` `chore(lab): initialize baseline, roadmap, decisions, and agent registry`
2. `17ee981` `fix(security): harden cross-origin Proxy-Authorization, URL/IPv6/IDNA parsing, and Windows multipart validation` (PR-1 v3 + RISK-1; `VERDICT: APPROVE`; 100% cov on all modified files)
3. `fff7cd5` `test(lab): add deterministic Sync/Async parity harness, security fuzzer, and core micro-benchmarks` (251 lab tests, 28 benchmarks; `VERDICT: APPROVE`; 100% cov on `tests/lab/*`)

## Environment Notes
- Windows PowerShell 5.1: do NOT use `&&` separator; use `; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }`.
- `venv` installed cleanly via Aliyun PyPI mirror; all 44 pinned test/lint/type packages installed.
- Native test caveats on Windows: `test_download` hits `click 8.5.1` deprecation warning under `filterwarnings=["error"]`; `test_write_timeout[asyncio]` is Windows ProactorEventLoop loopback timing (`[trio]` passes). Never modify/weaken upstream tests!
- **HOST RESOURCE GUARD (2026-11-27 13:06, Mandatory)**: Host is at ~93% RAM / 100% CPU across 10 projects. Strictly single-process `pytest` (no xdist), max 1 heavy task (full pytest / mypy / coverage / benchmark) at a time queued through Director, small-scale benchmark parameters only, zero watchers/servers.
