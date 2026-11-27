# HTTPX Hardening & Evolution Roadmap

Branch: `ai-lab/httpx-hardening` | Base: `e347fb5` (`0.29.0`) | Gate: Full Tests + `mypy --strict` + `ruff` + `reviewer-agent` `VERDICT: APPROVE` before every commit.

## Phase 1 — P0/P1 HTTP Security & Protocol Boundary Hardening
- **PR-1 (`17ee981` — DONE, APPROVED, 100% cov)**: Redirect `Proxy-Authorization` cross-origin/upgrade stripping, `_redirect_url` full `InvalidURL` wrapping, `urlparse` uppercase-scheme default port, strict ASCII port validation, `AUTHORITY_REGEX` & `COMPONENT_REGEX["host"]` anti-backtracking (`[::1]8080`, `[abc]8080`, `foo]bar`), IPv6 `netloc` `copy_with` + lowercase + `%zone` rejection, multi-label IDNA decoding + invalid punycode + `xn--n3h..` empty/overlong label validation, and Windows `_TemporaryFileWrapper` text-mode multipart fix.
- **PR-2 (In Progress — Slot 1 & Slot 2 — P0 / RISK-2)**: `DigestAuth` comprehensive security hardening (`_auth.py`, `_utils.py`):
  - Origin-bound challenge caching (`scheme, host, port`) so credentials/nonces never leak across origins or HTTP downgrades.
  - Cross-origin redirect 401 guard (refuse to sign attacker-controlled cross-origin 401 challenges; handle same-origin redirect target URL properly).
  - Quoted-string escaping & CRLF/control-char rejection; case-insensitive RFC 7616 auth-param keys.
  - Convert malformed challenge `ValueError`/`IndexError`/`KeyError` to `ProtocolError`; validate before committing `_last_challenge` (zero state poisoning); preserve existing `Cookie` headers when merging 401 `Set-Cookie`.
- **PR-3 (Queued — P0)**: `MultipartStream` / `FileField` security & correctness (`_multipart.py`):
  - Reject `\r`/`\n`/`\x00` in `FileField` `content_type`, custom header names/values, and explicit `boundary`.
  - Copy caller `headers` dict (stop mutating `Mapping`), fix exact `key.lower() == "content-type"` check, case-insensitive `multipart/form-data` boundary parsing, reject invalid tuple lengths and eliminate `# type: ignore` at line 143.
- **PR-4 (Queued — P1)**: `URLPattern` & `NO_PROXY` security hardening (`_utils.py`):
  - Fix wildcard priority inversion (`-len(host)` counting `*`), support IPv4/IPv6 CIDR matching inside `URLPattern`, handle bracketed `[::1]` / `::1/128` in `NO_PROXY` without crashing, and fix `all://host:80` default port matching.
- **PR-5 (Queued — P1)**: URL credential scrubbing in INFO logs, `Request.__repr__`, and `Response.raise_for_status()` (`_urls.py`, `_client.py`, `_models.py`) without altering `URL.__str__()`.

## Phase 2 — Dual-Stack Sync/Async Symmetry & Resource Leak Elimination
- **PR-6 (`fff7cd5` — DONE, APPROVED, 100% cov)**: Built `tests/lab/test_sync_async_parity.py` (122 tests), `tests/lab/test_security_fuzzer.py` (71 tests), `tests/lab/test_pr1_hardening.py` (58 tests), and `benchmarks/lab/bench_core.py` (28 micro-benchmarks).
- **PR-7 (Queued — P0/P1)**: Eliminate Sync/Async connection, transport, and generator leaks (`_client.py`, `_auth.py`, `_transports/default.py`):
  - Wrap post-transport `extract_cookies`/`logger.info` in `_send_single_request` with close-on-error.
  - Use rollback/stack cleanup in `Client.__enter__`/`__aenter__` and resilient close-all in `close`/`aclose`/`__exit__`/`__aexit__`.
  - Guard `_send_handling_auth` return window against `auth_flow.aclose()`/`close()` cancellation/error leaking `response`.
  - Wrap inner `auth_flow` generator in `try ... finally: flow.close()` inside `Auth.sync_auth_flow`/`async_auth_flow`.
  - Separate redirect count from auth retry count (`max_redirects=0` + `DigestAuth`) and preserve redirect `history` across `302 -> 401 -> 200`.
  - Wrap `HTTPTransport.close()`, `AsyncHTTPTransport.aclose()`, `ResponseStream.close()`, `AsyncResponseStream.aclose()` with `map_httpcore_exceptions()`.
- **PR-8 (Queued — P1/P2)**: Streaming & chunking parity fixes (`_models.py`, `_decoders.py`, `_content.py`, `_client.py`):
  - Validate `chunk_size <= 0` consistently across `Response.iter_bytes`/`aiter_bytes`/`iter_raw`/`aiter_raw`/`ByteChunker`/`TextChunker`.
  - Fix `DeflateDecoder` raw-deflate fallback when first chunk is empty (`b""`) or 1 byte (`raw[:1]`) (discovered by parity harness!).
  - Align `Client.stream()`/`AsyncClient.stream()` `cookies` deprecation warning & `AsyncClient` coverage.
  - Fix `ASGITransport` early-return request stream cleanup and `Response.encoding` premature caching before body read when `default_encoding` is callable.

## Phase 3 — Measured Hot-Path Performance Optimizations
- **PR-9 (Queued — P1/P2)**: `Headers` & `Cookies` hot-path acceleration (`_models.py`, `_client.py`):
  - O(N+M) byte-key `Headers.update()`, remove redundant `.lower()` in `get_list`/`__delitem__`, generator in `__contains__`, local `encoding` caching, consistent `Headers.__setitem__` encoding, fix `Headers.__eq__` (`Headers() == 123` `TypeError`) & `Headers.__contains__` non-str/non-encodable safety, avoid full re-normalization in `Request._prepare`.
  - Zero-allocation fast path in `Cookies.extract_cookies()` when response has no `Set-Cookie`/`Set-Cookie2` headers.
- **PR-10 (Queued — P2)**: `urlparse` / `URL` & Decoder/Multipart hot-path acceleration (`_urlparse.py`, `_urls.py`, `_decoders.py`, `_multipart.py`):
  - Compiled C-level regex for ASCII control-char check, `"%" not in string` fast-path in `quote()`, precomputed safe sets/tables in `percent_encoded()`, fast `URL.__eq__` without raising `InvalidURL` on invalid string comparisons.
  - Reduce copies in `ByteChunker`, `TextChunker`, `LineDecoder`, and double UTF-8 encoding in `FileField`.

## Phase 4 — Static Typing Strictness & Complexity Governance
- **PR-11 (Queued — P2)**: Eliminate avoidable `# type: ignore` suppressions (`_models.py:1140` `Cookie(...)`, `_multipart.py:143`, add exact error codes where stdlib/Mapping overrides require them), fix `# noqa: PIE-786` in `_transports/asgi.py:171`, and decompose complex helpers in `_urlparse.py` / `_client.py` / `_models.py` at 100% coverage.
