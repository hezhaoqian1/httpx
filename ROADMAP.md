# HTTPX Hardening & Evolution Roadmap

Branch: `ai-lab/httpx-hardening` | Base: `e347fb5` (`0.29.0`) | Gate: Full Tests + `mypy --strict` + `ruff` + `reviewer-agent` `VERDICT: APPROVE` before every commit.

## Phase 1 — P0/P1 HTTP Security & Protocol Boundary Hardening
- **PR-1 (`17ee981` — DONE, APPROVED, 100% cov)**: Redirect `Proxy-Authorization` cross-origin/upgrade stripping, `_redirect_url` full `InvalidURL` wrapping, `urlparse` uppercase-scheme default port, strict ASCII port validation, `AUTHORITY_REGEX` & `COMPONENT_REGEX["host"]` anti-backtracking (`[::1]8080`, `[abc]8080`, `foo]bar`), IPv6 `netloc` `copy_with` + lowercase + `%zone` rejection, multi-label IDNA decoding + invalid punycode + `xn--n3h..` empty/overlong label validation, and Windows `_TemporaryFileWrapper` text-mode multipart fix.
- **PR-2 (`fc97ce2` — DONE, APPROVED, 100% cov — P0 / RISK-2)**: `DigestAuth` comprehensive security hardening (`_auth.py`, `_utils.py`):
  - Origin-bound challenge caching (`scheme, raw_host, port_or_default`), cross-origin redirect 401 hijack guard, same-origin redirect target URI alignment, O(N) RFC 9110 `WWW-Authenticate` parser (empty list elements, `token68`, case-insensitive keys), non-ASCII/control-char `ProtocolError` + post-header anti-poisoning state commit, RFC 9110 quoted-string escaping, and duplicate-name-preserving 401 `Set-Cookie` merge.
- **PR-3 (`2edee08` — DONE, APPROVED, 100% cov — P0 / RISK-4)**: `MultipartStream` / `FileField` security & correctness (`_multipart.py`):
  - Strict RFC 9110 §5.1 header-name `token` & §5.5 header-value validation (C0/DEL blocked, `\t` preserved), strict boundary validation (`<=0x20`, `>=0x7F`, `;`, `"`, `\`), case-insensitive `multipart/form-data` & prefix-spoofing guard, caller `Mapping` copy (`MappingProxyType` safe), exact `key.lower() == "content-type"`, invalid tuple length check, `# type: ignore` eliminated.
- **PR-4 (`76da83c` — DONE, APPROVED, 100% cov, PUSHED — P1)**: `URLPattern` & `NO_PROXY` security hardening (`_utils.py`):
  - 4-tuple priority fixing wildcard inversion (`lstrip("*")`), IPv4/IPv6 CIDR matching inside `URLPattern`, bracketed `[::1]` / `::1/128` / `ip:port` / `localhost:port` `NO_PROXY` hardening, and explicit default port preservation (`http://example.com:80` vs `:8080`, `all://host:80`).
- **PR-5 (Commit #10 — DONE, APPROVED, 100% cov — P1)**: URL credential scrubbing (`URL._masked_str()`) in Sync/Async INFO logs, `Request.__repr__`, and `Response.raise_for_status()` (including redirect `Location`) without altering `URL.__str__()`.

## Phase 2 — Dual-Stack Sync/Async Symmetry & Resource Leak Elimination
- **PR-6 (`fff7cd5` — DONE, APPROVED, 100% cov)**: Built `tests/lab/test_sync_async_parity.py` (122 tests), `tests/lab/test_security_fuzzer.py` (71 tests), `tests/lab/test_pr1_hardening.py` (58 tests), and `benchmarks/lab/bench_core.py` (28 micro-benchmarks).
- **PR-7 (`4e506ad` — DONE, APPROVED, 100% cov, PUSHED — P0/P1 / RISK-3 & RISK-5)**: Eliminated Sync/Async stream/mount/auth-generator leaks with bounded cancellation shielding (`anyio.move_on_after`), deterministic `_closing_iter`/`_aclosing_iter` iterator teardown, `max_redirects` vs `history` fix, `Transport`/`ResponseStream` `close`/`aclose` `map_httpcore_exceptions()`, `DeflateDecoder` 0/1-byte raw-deflate fix, `chunk_size <= 0` validation, and 6,000-request real loopback `h11` pool soak (`test_pr7_cancel_and_pool_soak.py`).
- **PR-8 (Commit #10 — DONE, APPROVED, 100% cov on core — P1/P2)**:
  - `ASGITransport` bounded shielded request-stream cleanup with zero double-`aclose()` (`99/99 = 100%` cov).
  - `Response.encoding` unread callable `default_encoding` fix, `Client.stream()`/`AsyncClient.stream()` `cookies` deprecation parity, `Headers` `_explicit_encoding` + `__contains__`/`__eq__` safety, and `Cookies.set` `# type: ignore` elimination.

## Phase 3 — Measured Real-Socket & Hot-Path Performance Optimizations (NEXT)
- **Baseline Harness (`e88a2ab` + Commit #10 — DONE, APPROVED)**: `benchmarks/lab/bench_e2e_loopback.py` v2 (real `127.0.0.1:0` `h11` loopback server, 9 benchmarks + 8 `--profile` workloads with 7-bucket request lifecycle stage breakdown) + `benchmarks/lab/compare_e2e.py` + `tests/lab/test_pr9_pr10_perf_parity.py`.
- **PR-9 (In Flight Next — P1/P2)**: `Cookies`, `Headers`, `Request`, & `URL.__eq__` hot-path acceleration (`_models.py`, `_client.py`, `_urls.py`):
  - Zero-allocation fast-paths in `Cookies.extract_cookies()` (no `Set-Cookie`/`Set-Cookie2`) and `Cookies.set_cookie_header()` (empty jar), eliminating duplicate `CookieJar` copies.
  - O(N+M) byte-key `Headers.update()`, generator `__contains__`, direct `_list` `Headers.encoding` + `isascii()` + copy inheritance, safe ASCII lookup fast-path, direct `Request._prepare` prepend, and fast `URL.__eq__` catching `InvalidURL -> False` (keeping `URL.__hash__ = hash(str(self))`).
- **PR-10 (Queued — P2)**: `MultipartStream` coalescing + `urlparse`/`URL` + Streaming chunker acceleration (`_multipart.py`, `_urlparse.py`, `_urls.py`, `_models.py`, `_decoders.py`):
  - Coalesce small `MultipartStream` fragments up to 64 KiB while streaming large files incrementally.
  - Compiled `[\x00-\x1f\x7f]` regex in `urlparse`, `"%" not in string` fast-path in `quote()`, precomputed safe tables, zero-reparse `URL(existing_url)`.
  - Bypass `ByteChunker`/`TextChunker` when `chunk_size is None` (+ `IdentityDecoder` bypass), optimize fixed-size chunkers & `LineDecoder` in-place `lines[0]`.

## Phase 4 — Static Typing Strictness & Complexity Governance
- **PR-11 (Queued — P2)**: Eliminate 5–6 of the remaining 10 `# type: ignore` suppressions (`_status_codes.py`, `_main.py`, `_decoders.py`, `_content.py`, `__init__.py`), narrow the 4 strictly-required stdlib overrides (`[override]`/`[arg-type]`), decompose high-complexity `urlparse` (cc=50) & `encode_host` (cc=19), verified by `tests/lab/test_pr11_api_and_typing_compat.py` at 100% coverage.
