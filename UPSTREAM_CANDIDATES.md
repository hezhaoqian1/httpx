# HTTPX Upstream PR Candidates

Curated, self-contained, 100%-covered, backwards-compatible security and reliability fixes verified on branch `ai-lab/httpx-hardening` (base: `encode/httpx@e347fb5`, v0.29.0) and ready for direct upstream submission to `encode/httpx`.

All candidates are **ordered strictly by severity** (`CRITICAL` → `HIGH` → `MEDIUM`). Each candidate includes root cause with exact `file:line` references, minimal deterministic local reproducers, fix summary, and backwards-compatibility guarantees.

## Severity Index

| # | Severity | Category | Title | Lab Commit | Files Touched | Coverage | Status |
|---:|:---:|:---:|---|---:|---|---:|:---:|
| 1 | **CRITICAL** | Security | `DigestAuth` cross-origin credential leak, redirect 401 hijack, header injection & state poisoning | `fc97ce2` | `_auth.py`, `_utils.py` | 100.0% | Ready |
| 2 | **HIGH** | Security | Multipart body-level MIME header CRLF injection, boundary smuggling/desync & caller mutation | `2edee08` | `_multipart.py` | 100.0% | Ready |
| 3 | **HIGH** | Security | Cross-origin & HTTP→HTTPS `Proxy-Authorization` leak, IPv6/IDNA/authority parsing bypasses & redirect crashes | `17ee981` | `_client.py`, `_urlparse.py`, `_urls.py`, `_multipart.py` | 100.0% | Ready |
| 4 | **HIGH** | Reliability | Sync/Async stream, mount & auth-generator leaks with bounded cancellation shielding + protocol parity | `4e506ad` | `_client.py`, `_models.py`, `_auth.py`, `_transports/default.py`, `_decoders.py` | 100.0% | Ready |
| 5 | **MEDIUM** | Security | `URLPattern` & `NO_PROXY` wildcard subdomain spoofing, explicit default port & CIDR/IPv6 matching | `76da83c` | `_utils.py` | 100.0% | Ready |
| 6 | **MEDIUM** | Security | URL password scrubbing in INFO logs, `Request.__repr__`, and `Response.raise_for_status()` | `d26c969` | `_urls.py`, `_client.py`, `_models.py` | 100.0% | Ready |
| 7 | **MEDIUM** | Reliability | `ASGITransport` bounded shielded cleanup, `Response.encoding` callable default & `Headers`/`stream()` parity | `d26c969` | `_transports/asgi.py`, `_models.py`, `_client.py` | 100.0% | Ready |
| 8 | **HIGH** | Performance | Core hot-path acceleration (`Cookies`, `Headers`, `MultipartStream` 64 KiB coalescing, `urlparse`/`URL`, streaming collapse, `Auth`/CM overhead) | `5341e32`, `481d6f5` | `_models.py`, `_client.py`, `_multipart.py`, `_urlparse.py`, `_urls.py`, `_decoders.py`, `_exceptions.py`, `_transports/default.py` | 100.0% | Ready |
| 9 | **HIGH** | Performance | Opt-in native `asyncio.Protocol` `AsyncNetworkBackend` (v1 opt-in verified; **recommended for default enablement** in v2 / `encode/httpcore`) | `94e8873` | `_transports/_asyncio_backend.py`, `_transports/default.py` | 100.0% | Ready (Opt-In v1 → Default Proposal) |
| D1 | **HIGH** | Perf (`encode/httpcore`) | Native `asyncio.Protocol` `AsyncIOBackend` + 256 KiB `AsyncHTTP11Connection.READ_NUM_BYTES` (closes 2x Async gap) | `94e8873` | `httpcore/_backends/`, `httpcore/_async/http11.py` | Verified | Downstream Proposal |
| D2 | **HIGH** | Perf (`agronholm/anyio`) | Watermarked read flow-control in `_asyncio.SocketStream.receive()` & non-generator `fail_after()` fast-path | *(Diagnosed)* | `anyio/_backends/_asyncio.py`, `anyio/_core/_tasks.py` | Diagnosed | Downstream Proposal |
| D3 | **HIGH** | Perf + Bug (`encode/httpcore`) | O(1) `AsyncConnectionPool` scheduling, O(N²) `L294` idle-eviction bug fix, lazy expiry & native `AsyncEvent` (cuts `pool=32` `3.1x`, `select()` `18.6x–90x`) | `httpcore_o1_connection_pool.patch` | `httpcore/_async/connection_pool.py`, `httpcore/_synchronization.py` | Verified (Patch + 6-Scenario + Full Suite) | Downstream Proposal + Patch |
| D4 | **HIGH** | Perf + HoL (`encode/httpcore`) | HTTP/2 O(N²) upload slicing fix (`11.9x` faster 4 MiB POST), `_read_lock` FIFO HoL fix (`-80%` tail), empty-write storm (`99.2%`), `SETTINGS` window/frame tuning & mux coalescing | *(Verified Prototype)* | `httpcore/_async/http2.py`, `httpcore/_sync/http2.py`, `httpcore/_synchronization.py` | Verified (Paired Loopback) | Downstream Proposal |
| D5 | **HIGH** | Perf (`python-hyper/h2`, `hyperframe`) | Eliminate eager `repr(frame)` in `H2Connection._receive_frame` (`connection.py:1543`) & O(N) `binascii.hexlify` in `_raw_data_repr` (`frame.py:913-919`) (`-12.0%` to `-13.9%` H2 stream) | `h2_lazy_trace_logging.patch`, `hyperframe_bounded_dataframe_repr.patch` | `h2/connection.py`, `hyperframe/frame.py` | 100.0% (`test_h2_and_hyperframe_patches.py`) | Downstream Proposal + Patches |

## Standalone `origin/master@e347fb5` PR Branches Ready for Upstream Submission (100/100 Approved Local Branches)

All approved branches below are cut directly on `encode/httpx@e347fb5` with zero lab docs, 100% modified-line coverage, `ruff` + `mypy --strict` green, upstream offline pytest green, and independent read-only `VERDICT: APPROVE`:

| # | Branch | Commit | Scope | Upstream Pytest | `github` Fork Status |
|---:|---|---|---|---|---|
| 1 | `upstream/harden-digest-auth` | `7d2405a` | `httpx/_auth.py`, `httpx/_utils.py`, `tests/client/test_auth.py` | 1,425 passed | Pushed |
| 2 | `upstream/harden-multipart-headers` | `2d120db` | `httpx/_multipart.py` (incl. `PR-63B` RFC 2046 70-byte cap & RFC 9110 `tchar` boundary set), `tests/test_multipart.py` | 109 targeted / 1,421 full (`mypy httpx tests` 60 files) | Local amended (pending GCM auth) |
| 3 | `upstream/harden-redirect-and-url-parsing` | `f70a790` | `httpx/_client.py`, `httpx/_urlparse.py` (incl. `PR-62A` authority backtracking & credential masking), `httpx/_urls.py`, `tests/client/test_redirects.py`, `tests/models/test_url.py` | 729 targeted / 1,435 full (`mypy httpx tests` 60 files) | Local amended (pending GCM auth) |
| 4 | `upstream/fix-mtls-cert-and-ssl-verify` | `5f6f2e1` | `httpx/_config.py`, `tests/test_config.py` | 1,412 passed | Local (pending GCM auth) |
| 5 | `upstream/fix-exception-pickling` | `1e68daa` | `httpx/_exceptions.py`, `tests/test_exceptions.py` | 1,613 passed | Local (pending GCM auth) |
| 6 | `upstream/fix-wsgi-write-and-protocol` | `b094e76` | `httpx/_transports/wsgi.py` (incl. `PR-66B` strict RFC 9112/PEP 3333 status-line regex), `tests/test_wsgi.py` | 39 targeted / 1,424 full (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 7 | `upstream/fix-asgi-protocol-validation` | `f179956` | `httpx/_transports/asgi.py`, `tests/test_asgi.py` | 1,417 passed | Local (pending GCM auth) |
| 8 | `upstream/fix-custom-bytestream-cleanup` | `93b28ed` | `httpx/_content.py`, `httpx/_models.py` (incl. `PR-44H` exact `ByteStream`), `tests/test_content.py` | 153 passed (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 9 | `upstream/fix-cli-query-and-no-verify` | `cbeb1d9` | `httpx/_main.py`, `tests/test_main.py` | 1,410 passed | Local (pending GCM auth) |
| 10 | `upstream/fix-cookies-delete-clear-idempotency` | `c8363ee` | `httpx/_models.py`, `tests/models/test_cookies.py` | 1,411 passed | Local (pending GCM auth) |
| 11 | `upstream/fix-transport-and-mount-validation` | `a85a60f` | `httpx/_client.py`, `tests/client/test_client.py` | 93 + 69 proxies passed | Local (pending GCM auth) |
| 12 | `upstream/fix-cookie-supercookie-and-secure-eviction` | `5688e1a` | `httpx/_models.py` (incl. `GA-1` expired `Set-Cookie`), `tests/models/test_cookies.py` | 1,019 passed | Local (pending GCM auth) |
| 13 | `upstream/fix-url-smuggling-and-cred-escaping` | `fab8d7c` | `httpx/_urlparse.py`, `httpx/_urls.py`, `tests/models/test_url.py` | 786 passed (563 WHATWG) | Local (pending GCM auth) |
| 14 | `upstream/fix-response-elapsed-closed` | `634941b` | `httpx/_client.py`, `tests/client/test_client.py` | 105 passed | Local (pending GCM auth) |
| 15 | `upstream/fix-response-cookies-pickle` | `5b5b042` | `httpx/_models.py`, `tests/models/test_responses.py` | 125 passed | Local (pending GCM auth) |
| 16 | `upstream/fix-limits-and-timeout-validation` | `3517a1c` | `httpx/_config.py`, `tests/test_config.py` | 54 passed | Local (pending GCM auth) |
| 17 | `upstream/fix-wsgi-pep3333-path-and-host` | `cdc0011` | `httpx/_transports/wsgi.py`, `tests/test_wsgi.py` | 19 passed | Local (pending GCM auth) |
| 18 | `upstream/fix-headers-non-encodable-lookup` | `64a9a9c` | `httpx/_models.py`, `tests/models/test_headers.py` | 33 passed | Local (pending GCM auth) |
| 19 | `upstream/fix-max-redirects-validation` | `1389681` | `httpx/_client.py`, `tests/client/test_redirects.py` | 49 passed | Local (pending GCM auth) |
| 20 | `upstream/fix-auth-request-timeout` | `c2be2f6` | `httpx/_client.py`, `tests/client/test_auth.py` | 82 passed, 1 skipped | Local (pending GCM auth) |
| 21 | `upstream/fix-redirect-count-with-auth` | `1a8dc2d` | `httpx/_client.py`, `tests/client/test_redirects.py` | 113 passed, 1 skipped | Local (pending GCM auth) |
| 22 | `upstream/fix-multipart-mutable-buffer-snapshot` | `904cc04` | `httpx/_multipart.py`, `tests/test_multipart.py` | 42 passed | Local (pending GCM auth) |
| 23 | `upstream/fix-headers-encoding-renormalization` | `5bc3082` | `httpx/_models.py`, `tests/models/test_headers.py` | 28 passed (832 models) | Local (pending GCM auth) |
| 24 | `upstream/fix-response-mutable-buffer-snapshot` | `74509cb` | `httpx/_models.py`, `tests/models/test_requests.py`, `tests/models/test_responses.py` | 136 passed | Local (pending GCM auth) |
| 25 | `upstream/fix-response-hook-history` | `106b719` | `httpx/_client.py`, `tests/client/test_event_hooks.py` | 11 passed | Local (pending GCM auth) |
| 26 | `upstream/fix-valueless-cookie-mapping` | `82cf350` | `httpx/_models.py`, `tests/models/test_cookies.py` | 11 passed (881 broader) | Local (pending GCM auth) |
| 27 | `upstream/fix-transport-retries-validation` | `28466a4` | `httpx/_transports/default.py`, `tests/test_config.py` | 41 passed (+66 proxies) | Local (pending GCM auth) |
| 28 | `upstream/fix-chunk-size-validation` | `ab51a66` | `httpx/_decoders.py`, `httpx/_models.py`, `tests/test_decoders.py`, `tests/models/test_responses.py` | 161 passed | Local (pending GCM auth) |
| 29 | `upstream/fix-asgi-receive-after-response-complete` | `bb199b9` | `httpx/_transports/asgi.py`, `tests/test_asgi.py` | 30 passed | Local (pending GCM auth) |
| 30 | `upstream/fix-encode-host-percent-case` | `37ee5ba` | `httpx/_urlparse.py`, `tests/models/test_url.py` | 663 passed (563 WHATWG) | Local (pending GCM auth) |
| 31 | `upstream/fix-nonseekable-gzip-upload-truncation` | `fe08b63` | `httpx/_utils.py` (incl. `PR-43M` wrapper depth cap & non-int `fileno` guard), `httpx/_multipart.py`, `tests/test_utils.py`, `tests/test_multipart.py`, `tests/test_content.py` | 124 targeted / 952 full (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 32 | `upstream/fix-cookiejar-thread-safety` | `945c06f` | `httpx/_models.py`, `tests/models/test_cookies.py` | 141 passed | Local (pending GCM auth) |
| 33 | `upstream/fix-bytestream-subclass-cleanup` | `8c04a7d` | `httpx/_models.py`, `tests/models/test_requests.py` | 296 passed, 1 skipped | Local (pending GCM auth) |
| 34 | `upstream/fix-cli-json-import-and-download-name` | `9562cd7` | `httpx/_main.py`, `tests/test_main.py` | 14 passed | Local (pending GCM auth) |
| 35 | `upstream/fix-auth-fail-closed-mode-mismatch` | `48124e2` | `httpx/_auth.py`, `httpx/_client.py`, `tests/client/test_auth.py` | 83 passed, 1 skipped | Local (pending GCM auth) |
| 36 | `upstream/fix-event-hooks-validation` | `cee1ed4` | `httpx/_client.py`, `tests/client/test_event_hooks.py` | 13 passed | Local (pending GCM auth) |
| 37 | `upstream/fix-manual-redirect-auth-isolation` | `1b6fb2f` | `httpx/_models.py`, `httpx/_client.py`, `tests/client/test_redirects.py` | 33 passed | Local (pending GCM auth) |
| 38 | `upstream/fix-cookies-type-and-presend-stream-cleanup` | `ae9a132` | `httpx/_types.py`, `httpx/_models.py`, `httpx/_client.py` (incl. `PR-58X1` & `PR-60B` suspended sync gen), `httpx/_api.py`, `tests/models/test_cookies.py`, `tests/client/test_client.py` | 45 targeted (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 39 | `upstream/fix-proxy-auth-and-sni-isolation` | `617487b` | `httpx/_transports/default.py`, `httpx/_utils.py`, `tests/client/test_proxies.py`, `tests/test_utils.py` | 112 passed (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 40 | `upstream/fix-basic-auth-memoryview-bypass-and-auth-validation` | `c5486b5` | `httpx/_auth.py`, `tests/client/test_auth.py` | 88 passed, 1 skipped (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 41 | `upstream/fix-lone-surrogates-and-queryparams-validation` | `6a83ae4` | `httpx/_urlparse.py`, `httpx/_urls.py`, `httpx/_client.py`, `tests/models/test_url.py`, `tests/models/test_queryparams.py` | 114 passed (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 42 | `upstream/fix-spooled-rollover-and-peek-filelike-length` | `f737326` | `httpx/_utils.py`, `tests/test_utils.py` | 121 passed (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 43 | `upstream/fix-request-response-constructor-validation` | `94e22fa` | `httpx/_models.py`, `httpx/_client.py`, `tests/models/test_requests.py`, `tests/models/test_responses.py`, `tests/client/test_client.py` | 169 passed (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 44 | `upstream/fix-transport-socket-options-timeout-and-mock` | `61f02d2` | `httpx/_transports/default.py`, `httpx/_transports/mock.py`, `httpx/_config.py`, `tests/test_config.py` | 100 passed (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 45 | `upstream/fix-bounded-redirect-drain-and-303` | `1fb9b51` | `httpx/_models.py`, `httpx/_client.py`, `tests/client/test_redirects.py` | 121 passed, 1 skipped (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 46 | `upstream/fix-bounded-streaming-decompression` | `3767862` | `httpx/_decoders.py` (incl. `PR-56A` & `PR-61B` iterative decode/flush + cycle guard), `httpx/_models.py`, `tests/test_decoders.py` | 65 targeted (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 47 | `upstream/fix-lazy-raw-text-line-streaming` | `011ce15` | `httpx/_decoders.py` (32 KiB windowed `splitlines()`), `httpx/_models.py`, `tests/test_decoders.py` | 149 passed (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 48 | `upstream/fix-early-reject-upload-stream-cleanup` | `9a16fc0` | `httpx/_transports/default.py`, `tests/test_content.py` | 133 passed (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 49 | `upstream/fix-asgi-wsgi-response-header-validation` | `c8544e9` | `httpx/_transports/asgi.py`, `httpx/_transports/wsgi.py`, `tests/test_asgi.py`, `tests/test_wsgi.py` | 39 passed (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 50 | `upstream/fix-transport-return-and-client-state` | `0a683d7` | `httpx/_client.py`, `tests/client/test_client.py`, `tests/client/test_async_client.py` | 90 passed (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 51 | `upstream/fix-outbound-and-proxy-header-smuggling` | `f52a353` | `httpx/_config.py`, `httpx/_transports/{default,wsgi,asgi}.py` (incl. `PR-67B` 4-way WSGI/ASGI validation), `tests/test_{config,wsgi,asgi}.py`, `tests/client/test_proxies.py` | 136 targeted / 184 full (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 52 | `upstream/fix-domainless-cookie-exfiltration-and-crlf` | `4030eab` | `httpx/_models.py`, `httpx/_client.py`, `httpx/_api.py`, `tests/models/test_cookies.py`, `tests/client/test_redirects.py` | 88 passed (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 53 | `upstream/fix-stream-mount-auth-leaks-and-shielding` | `abfdc03` | `httpx/_models.py` (incl. `PR-68B` `__slots__` `_closing_iter`/`_aclosing_iter`), `httpx/_client.py`, `httpx/_auth.py`, `httpx/_transports/{base,default}.py` | 201 targeted / 278 full (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 54 | `upstream/fix-compressed-eof-adler32-and-text-codecs` | `3a1de51` | `httpx/_decoders.py`, `httpx/_models.py` (incl. `PR-60C` & unread streaming `"utf-8"` fix), `tests/test_decoders.py`, `tests/models/test_responses.py` | 148 passed (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 55 | `upstream/fix-url-password-scrubbing` | `cd20c36` | `httpx/_urls.py`, `httpx/_models.py`, `httpx/_client.py`, `tests/models/test_{url,requests,responses}.py`, `tests/client/test_{client,async_client}.py` | 326 passed (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 56 | `upstream/fix-sslkeylogfile-and-proxy-trust-env` | `e96a2ba` | `httpx/_config.py`, `httpx/_transports/default.py`, `httpx/_client.py`, `tests/test_config.py`, `tests/client/test_proxies.py` | 99 passed (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 57 | `upstream/fix-urlpattern-and-noproxy-spoofing` | `39dcacc` | `httpx/_utils.py`, `tests/test_utils.py`, `tests/client/test_proxies.py` | 150 passed (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 58 | `upstream/fix-streaming-resume-after-close` | `acf87e9` | `httpx/_models.py`, `tests/models/test_responses.py` | 111 passed (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 59 | `upstream/fix-digest-auth-concurrency-and-redirect-isolation` | `120aeaf` | `httpx/_auth.py`, `httpx/_client.py`, `tests/client/test_auth.py`, `tests/client/test_redirects.py` | 123 passed, 1 skipped (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 60 | `upstream/fix-headers-validation-and-mapping-contract` | `591f1de` | `httpx/_models.py`, `tests/models/test_headers.py` | 46 passed (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 61 | `upstream/fix-multipart-and-content-validation` | `bab571b` | `httpx/_content.py`, `httpx/_multipart.py`, `tests/test_content.py`, `tests/test_multipart.py` | 100 passed, 1 deselected (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 62 | `upstream/fix-url-host-delimiters-and-cl-te-exclusion` | `f4d276d` | `httpx/_urlparse.py` (incl. `PR-62A` credential masking), `httpx/_models.py`, `tests/models/test_{url,requests,responses}.py` | 674 targeted / 251 core (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 63 | `upstream/fix-wsgi-header-spoofing-and-chunked-content-length` | `4f837af` | `httpx/_transports/wsgi.py`, `tests/test_wsgi.py` | 14 passed (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 64 | `upstream/fix-runtime-timeout-parity` | `b0062d9` | `httpx/_transports/default.py`, `tests/test_timeouts.py` | 91 passed, 7 deselected (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 65 | `upstream/fix-oneshot-and-nonseekable-stream-replay` | `de24a6e` | `httpx/_content.py`, `httpx/_multipart.py`, `tests/test_{content,multipart}.py` | 84 passed, 1 deselected (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 66 | `upstream/fix-sni-hostname-validation-parity` | `b1e4d44` | `httpx/_transports/default.py`, `tests/client/test_{client,async_client}.py` | 121 passed (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 67 | `upstream/fix-url-conflicting-kwargs-and-colon-smuggling` | `0df676e` | `httpx/_urlparse.py`, `httpx/_urls.py`, `tests/models/test_url.py` | 665 passed (563 WHATWG, `mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 68 | `upstream/fix-asgi-upload-errors-and-chunk-validation` | `c88578b` | `httpx/_transports/asgi.py`, `tests/test_asgi.py` | 50 passed (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 69 | `upstream/fix-cookies-and-headers-mapping-equality` | `67b107c` | `httpx/_models.py`, `tests/models/test_{cookies,headers,requests}.py` | 62 passed (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 70 | `upstream/fix-set-cookie-wire-order-and-bucket-pruning` | `76b6c36` | `httpx/_models.py` (RFC 6265 §5.3 wire order, bucket pruning, lockless/custom `CookieJar` guard), `tests/models/test_cookies.py` | 53 passed (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 71 | `upstream/fix-client-init-rollback-and-invalid-redirect-location` | `5180e6d` | `httpx/_client.py`, `tests/client/test_{client,redirects}.py` | 137 passed, 3 deselected (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 72 | `upstream/fix-transport-timeout-diagnostics-and-init-validation` | `9263954` | `httpx/_transports/default.py`, `tests/test_timeouts.py` | 40 passed, 4 deselected (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 73 | `upstream/fix-headers-encoding-update-and-multibyte-keys` | `f270e5b` | `httpx/_models.py` (incl. `PR-62B` `_validate_header_encoding` & `PR-40D` UTF-8 multipart boundary), `httpx/_client.py`, `tests/models/test_headers.py` | 83 targeted / 82 core (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 74 | `upstream/fix-text-stream-and-content-type-rejection` | `f47bc9e` | `httpx/_utils.py`, `httpx/_content.py`, `httpx/_multipart.py`, `tests/test_{content,multipart}.py` | 84 passed (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 75 | `upstream/fix-netrc-auth-host-normalization-and-guards` | `7082845` | `httpx/_auth.py` (incl. `PR-61C` hostless guard & `PR-66A` OS FD `file=` type guard), `tests/client/test_auth.py` | 82 passed, 1 skipped (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 76 | `upstream/fix-proxy-ssl-context-and-auth-dedup` | `910a06d` | `httpx/_config.py`, `httpx/_transports/default.py`, `httpx/_utils.py`, `tests/test_{config,utils}.py`, `tests/client/test_proxies.py` | 136 passed, 3 deselected (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 77 | `upstream/fix-wsgi-chunk-validation-and-snapshotting` | `b347457` | `httpx/_transports/wsgi.py`, `tests/test_wsgi.py` | 14 passed (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 78 | `upstream/fix-cli-security-and-input-hardening` | `254a351` | `httpx/_main.py` (incl. `PR-64C` `--content ""` POST default), `tests/test_main.py` | 12 passed, 1 deselected (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 79 | `upstream/fix-transport-post-pool-response-cleanup` | `e48dbbf` | `httpx/_transports/default.py`, `tests/client/test_client.py` | 90 passed (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 80 | `upstream/fix-digest-auth-target-extension` | `7879a33` | `httpx/_auth.py` (`PR-44R` `extensions["target"]`), `tests/client/test_auth.py` | 90 passed, 1 skipped (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 81 | `upstream/fix-cookie-relative-path-default-fallback` | `494443c` | `httpx/_models.py` (`PR-44S` RFC 6265 §5.1.4/§5.2.4 default-path fallback & `__Host-` guard), `tests/models/test_cookies.py` | 26 passed (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 82 | `upstream/fix-client-merge-url-query-and-fragment` | `cb3c940` | `httpx/_client.py` (`PR-44U` + `base_url` query/fragment preservation), `tests/client/test_client.py` | 103 passed (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 83 | `upstream/fix-rfc8288-link-header-parser` | `a8190d5` | `httpx/_models.py` (`PR-13` + `e85f8eb` RFC 8288 `_parse_header_links`), `tests/models/test_responses.py` | 107 passed (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 84 | `upstream/fix-url-component-credential-scrubbing` | `df966f9` | `httpx/_urlparse.py` (`PR-63A` reject `@` in kwargs + `_scrub_host_for_error`), `tests/models/test_url.py` | 654 passed (563 WHATWG, `mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 85 | `upstream/fix-cookies-set-domain-path-injection` | `6cb3329` | `httpx/_models.py` (`PR-64A v2` + `PR-65C` `Cookies.set`/`get`/`delete`/`clear` domain/path validation), `tests/models/test_cookies.py` | 27 passed (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 86 | `upstream/fix-transport-local-address-validation` | `6e0c19a` | `httpx/_transports/default.py` (`PR-45H` `_validate_local_address`), `tests/test_config.py` | 33 passed (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 87 | `upstream/fix-content-type-charset-rfc2231` | `109caa2` | `httpx/_models.py` (`PR-15B`+`PR-40` `_parse_content_type_charset` + `PR-23E` duplicate `Content-Type` `get_list`), `tests/models/test_responses.py` | 116 passed (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 88 | `upstream/fix-async-mismatched-sync-response-cleanup` | `e22a6c0` | `httpx/_client.py` (`PR-45E` Sync/Async `RuntimeError` polarity & `response.close()`), `tests/client/test_async_client.py` | 89 passed (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 89 | `upstream/fix-redirect-extensions-and-location-ows` | `ea574d6` | `httpx/_client.py` (`PR-32C`+`PR-32D`+`PR-65A` redirect extensions, hostless HTTP(S) scope & `Location` OWS), `tests/client/test_redirects.py` | 58 passed (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 90 | `upstream/fix-transport-request-stream-polarity` | `aa53449` | `httpx/_transports/default.py` (`PR-30A` `RuntimeError` request stream polarity under `-O`), `tests/client/test_client.py` | 90 passed (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 91 | `upstream/fix-auth-flow-yield-validation` | `6109a9c` | `httpx/_client.py` (`PR-45A` `_validate_auth_yielded_request` & unawaited coroutine close), `tests/client/test_auth.py` | 82 passed, 1 skipped (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 92 | `upstream/fix-redirect-method-switch-body-headers` | `ab7a2d4` | `httpx/_client.py` (`PR-28D` strip `Expect`/`Content-Range`/`Content-MD5`/`Content-Digest` on switch to GET), `tests/client/test_redirects.py` | 46 passed (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 93 | `upstream/fix-sync-response-stream-inner-gen-close` | `569c408` | `httpx/_transports/default.py` (`PR-26D` close active inner generator in sync `ResponseStream.close()`), `tests/client/test_client.py` | 37 passed (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 94 | `upstream/fix-asgi-unconsumed-custom-stream-cleanup` | `c2ee3aa` | `httpx/_transports/asgi.py` (`PR-35D` lazy `__aiter__` & deterministic close/detach of request streams), `tests/test_asgi.py` | 42 passed (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 95 | `upstream/fix-asgi-wsgi-transport-init-validation` | `f6342a2` | `httpx/_transports/asgi.py`, `httpx/_transports/wsgi.py` (`PR-66C` eager init validation), `tests/test_{asgi,wsgi}.py` | 68 passed (`mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 96 | `upstream/fix-mock-transport-return-validation` | `068508d` | `httpx/_transports/mock.py` (`PR-26E` Sync/Async `Response` return validation & coroutine close), `tests/client/test_{client,async_client}.py` | 90 passed (BEFORE `3 failed` → AFTER `3 passed`, `mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 97 | `upstream/fix-queryparams-hash-and-init-validation` | `6cd5777` | `httpx/_urls.py` (`QueryParams.__hash__` sorted multi_items + `TypeError` replacing bare `assert`), `tests/models/test_queryparams.py` | 15 passed (BEFORE `2 failed` → AFTER `2 passed`, `-O` `OPT_OK 2`, `mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 98 | `upstream/fix-proxy-repr-header-redaction` | `ff956a3` | `httpx/_config.py` (`Proxy.__repr__` `_obfuscate_sensitive_headers`), `tests/test_config.py` | 29 passed (BEFORE `1 failed` → AFTER `1 passed`, `mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 99 | `upstream/fix-digest-auth-sha512-256` | `be0701d` | `httpx/_auth.py` (`PR-67A` RFC 7616 `SHA-512-256` & `SHA-512-256-SESS`), `tests/client/test_auth.py` | 93 passed, 1 skipped (BEFORE `6 failed` → AFTER `6 passed`, `mypy httpx tests` 60 files) | Local (pending GCM auth) |
| 100 | `upstream/fix-response-decoder-setup-stream-leaks` | `1b048ca` | `httpx/_models.py` (`PR-68A` close Sync/Async stream if `_get_content_decoder`/`TextDecoder` fails), `tests/models/test_responses.py` | 109 passed (BEFORE `3 failed` → AFTER `3 passed`, `mypy httpx tests` 60 files) | Local (pending GCM auth) |

*(Additional high-value Wave 11–18 candidates verified on `ai-lab/httpx-hardening` ready to split into standalone `upstream/*` branches on demand: PR-35B/D/I request stream cleanup `2d70fc3`/`2482f53`/`7a25357`, PR-35F WSGI polarity `22fc17d`, PR-36F `TextDecoder` disallowed codecs `e76848c`, PR-36I CLI hardening `bf53560`, PR-34B `DigestAuth` thread safety `946373f`, PR-37A 4-way runtime `Timeout(inf/-1/0)` parity `d543b5d`, PR-37D symmetric IPv4-mapped IPv6 `URLPattern` `b888f5d`, PR-38A `_api` `Cookies`/`CookieJar` scoping `738fd9a`, PR-38B/C non-seekable `FileField` & one-shot iterator `StreamConsumed` `c3d3195`/`70bfbbb`, PR-38D `Headers.update` mojibake `0e89336`, PR-38I 4-way `sni_hostname` parity `811d7c4`, PR-38K `ASGITransport` upload error propagation `a27e44b`, PR-40B IPv6 host-only cookie `.local` & `Max-Age=0` revocation `db3ddb3`, PR-40C non-ASCII-compatible `Headers` key normalization `3fe01c6`, PR-40D non-ASCII `Headers` multipart boundary & Digest 401 `Set-Cookie` `9b49479`, PR-41A `ASGITransport.receive()` chunk snapshot/validation `9a3125f`, PR-41B 4-way `sni_hostname` upfront validation + ASCII fast path `e811bbb`/`98d9c5f`, PR-42B raw `extensions["timeout"]` `NaN`/type parity & coroutine cleanup `309c042`, PR-42C `URLPattern` host-bits CIDR priority `1b53a5a`, PR-42D leading-colon empty-scheme & RFC 3986 §4.2 relative-path colon serialization `4076561`.)*

---

## 1. [CRITICAL · Security] Harden `DigestAuth` Against Cross-Origin Leaks, Redirect Hijacking, Header Injection & State Poisoning

- **Lab Commit**: `fc97ce2`
- **Files**: `httpx/_auth.py`, `httpx/_utils.py`
- **Verification**: 100.0% coverage (`_auth.py` 310/310, `tests/lab/test_pr2_digest_auth.py` 40 tests / 421 lines)

### Problem & Impact
1. **Cross-origin / scheme-downgrade credential leak (`httpx/_auth.py:190-198`)**: `_last_challenge` had no origin binding. Reusing a `DigestAuth` instance after authenticating to `https://trusted.test` preemptively transmitted `Authorization: Digest` to `https://evil.test` or downgraded `http://trusted.test`.
2. **Cross-origin redirect 401 hijack (`httpx/_auth.py:199-222`)**: Following a cross-origin redirect to an attacker returning `401 WWW-Authenticate: Digest` caused `DigestAuth` to compute credentials with attacker-chosen algorithm/nonce and poison `_last_challenge`. On same-origin `302 -> 401`, Digest retried the pre-redirect URL with a mismatched `uri`.
3. **Header injection, uncaught parser crashes & permanent client state poisoning (`httpx/_auth.py:214-327`, `httpx/_utils.py:91-92`)**:
   - `_get_header_value` interpolated quoted fields without escaping `\`/`"` or rejecting C0/DEL/non-ASCII bytes (`UnicodeEncodeError` in `Headers.__setitem__`, plus permanent state poisoning because `_last_challenge` was mutated before header construction and algorithm/qop validation).
   - Malformed server challenges raised uncaught `ValueError` (`Digest bad`), `IndexError` (`Digest realm=` in `unquote("")`), or `KeyError` (`algorithm=UNKNOWN`) instead of `httpx.ProtocolError`.
   - Challenge parsing was case-sensitive on parameter keys and broke on multi-scheme headers (`Basic ..., Digest ...`), RFC 9110 empty list elements (`, Digest ...`), and trailing `token68` schemes (`Bearer /abc==`).
   - 401 `Set-Cookie` handling silently dropped new cookies when a `Cookie` header already existed (or risked clobbering duplicate-name path-scoped cookies).

### Minimal Reproducer
```python
import httpx

auth = httpx.DigestAuth("alice", "secret")
# 1. After authenticating against https://trusted.test, reusing `auth` against
#    https://evil.test or http://trusted.test preemptively leaks Authorization: Digest.
# 2. Malformed WWW-Authenticate headers crash instead of raising ProtocolError:
#    "Digest realm="                                -> IndexError
#    "Digest garbage"                               -> ValueError
#    'Digest realm="r", nonce="n", algorithm=BAD'   -> KeyError (+ poisons auth state)
#    'Digest realm="caf\xc3\xa9", nonce="n"'        -> UnicodeEncodeError (+ poisons auth state)
# 3. Quote breakout parameter injection:
#    'Digest realm="r", nonce="n", opaque="x\\", username=\\"admin"'
```

### Fix Summary
- Bind cached challenges to canonical `(scheme, raw_host, port_or_default)` origin; refuse cross-origin redirect 401 challenges and align same-origin redirect retries with the redirected target URI.
- Replace naive `parse_http_list`/`split("=")` with a linear O(N) RFC 9110 §11.6.1 challenge parser (case-insensitive keys, multi-scheme headers, empty list elements, `token68`, quoted-pair unescaping).
- Reject control/non-ASCII bytes (`<0x20` or `>=0x7F`) in emitted header fields (while keeping UTF-8 passwords supported), escape `\` and `"` per RFC 9110 §5.6.4, and commit cached challenge state only after building and validating the header.
- Merge 401 `Set-Cookie` headers without clobbering untouched duplicate-name cookies; guard `unquote()` for `len(value) >= 2`.

### Backwards Compatibility
**100% backwards compatible** with all upstream `tests/test_auth.py` and `tests/client/test_auth.py` tests (RFC 2069 & RFC 7616 vectors, exact quoting of `algorithm`/`qop`/`nc`, `_get_client_nonce` monkeypatch signature, 16-char `cnonce`, `qop="auth-int"` → `NotImplementedError`, `requires_request_body = False`).

---

## 2. [HIGH · Security] Prevent Multipart MIME Part Header CRLF Injection, Boundary Desync & Caller Dict Mutation

- **Lab Commit**: `2edee08`
- **Files**: `httpx/_multipart.py`
- **Verification**: 100.0% coverage (`_multipart.py` 178/178, `tests/lab/test_pr3_multipart_crlf.py` 92 tests)

### Problem & Impact
1. **Body-level MIME header CRLF injection & boundary smuggling (`httpx/_multipart.py:195-199, 238-241`)**: `FileField` interpolated 3rd-tuple `content_type` and 4th-tuple custom `headers` verbatim into `\r\n{name}: {value}`. Because multipart parts reside inside the HTTP body, `h11`/`httpcore` header validators cannot detect CRLF injection or smuggled `--boundary` form fields.
2. **Boundary parameter injection & client/server desync (`httpx/_multipart.py:56-67, 235-241`)**: Explicit or parsed `boundary` accepted `;`, whitespace, `"`, `\`, C0/DEL controls, non-ASCII bytes, and empty `b""` (e.g., `boundary=abc; evil=1` or unclosed `boundary="abc"`), enabling `Content-Type` header parameter injection or body/header boundary mismatch. Media-type detection was case-sensitive and matched prefixes like `multipart/form-data-extra`.
3. **Caller `Mapping` mutation, substring `Content-Type` bug & `# type: ignore` (`httpx/_multipart.py:143, 151-156`)**: 4-tuple `headers` was mutated in place (`TypeError` on `MappingProxyType`, silent mutation of caller dicts); `"content-type" in key.lower()` misclassified headers like `"X-Original-Content-Type"`; invalid tuple lengths relied on `# type: ignore`.

### Minimal Reproducer
```python
import types
import httpx

# 1. Body-level MIME CRLF / field smuggling (completely bypasses h11!)
req = httpx.Request(
    "POST",
    "https://example.com",
    files={"f": ("a.txt", b"x", "text/plain\r\nX-Injected: 1")},
)
assert b"\r\nX-Injected: 1\r\n" in req.read()

# 2. Boundary parameter injection / desync
httpx.Request(
    "POST",
    "https://example.com",
    headers={"Content-Type": "multipart/form-data; boundary=abc; evil=1"},
    files={"f": b"x"},
)

# 3. Caller MappingProxyType crash (or silent dict mutation)
httpx.Request(
    "POST",
    "https://example.com",
    files={"f": ("a.txt", b"x", "text/plain", types.MappingProxyType({"Expires": "0"}))},
)
```

### Fix Summary
- Validate MIME part header names with RFC 9110 §5.1 token regex (`fullmatch`) and values per RFC 9110 §5.5 (forbidding C0 controls except `\t`, and DEL).
- Reject empty, `<=0x20`, `>=0x7F`, `;`, `"`, and `\` bytes in explicit or parsed multipart boundaries; match `multipart/form-data` case-insensitively with exact media-type equality and OWS-only (`b" \t"`) trimming.
- Copy caller `headers` via `dict(raw_headers)`, check exact `key.lower() == "content-type"`, and validate 2/3/4-tuple lengths explicitly (eliminating `# type: ignore`).

### Backwards Compatibility
**100% backwards compatible** with all upstream `tests/test_multipart.py` and `tests/test_content.py` tests (preserves `_HTML5_FORM_ENCODING_REPLACEMENTS` unescaped `\x1b`, valid `boundary=+++`, exact part header ordering, 4th-tuple `Content-Type` precedence, and `str` file values).

---

## 3. [HIGH · Security] Harden Cross-Origin `Proxy-Authorization`, URL/IPv6/IDNA Parsing & Windows Multipart Check

- **Lab Commit**: `17ee981`
- **Files**: `httpx/_client.py`, `httpx/_urlparse.py`, `httpx/_urls.py`, `httpx/_multipart.py`
- **Verification**: 100.0% coverage across all 4 core files + `tests/lab/test_pr1_hardening.py` (58 tests)

### Problem & Impact
1. **Cross-origin & HTTP→HTTPS `Proxy-Authorization` leak (`httpx/_client.py:552-564`)**: `_redirect_headers()` stripped `Authorization` on cross-origin redirects but never stripped `Proxy-Authorization`. On HTTP→HTTPS upgrades, `Proxy-Authorization` could enter an HTTPS `CONNECT` tunnel and reach the origin server.
2. **Uncaught `InvalidURL` / `UnicodeEncodeError` / `idna.IDNAError` from remote `Location` headers (`httpx/_client.py:523-543`)**: `try ... except InvalidURL` only wrapped `URL(location)`, leaving `copy_with(host=...)`, `request.url.join(url)`, and fragment copying unguarded (`Location: http:relative`, `Location: https://xn--/`, `Location: https://[::1%ü]/`).
3. **IPv6, Authority, Port & IDNA parsing bypasses (`httpx/_urlparse.py:125-150, 241-252, 314-316, 374-445`)**:
   - `AUTHORITY_REGEX` (`:?(?P<port>.*)?` + `host` allowing `[` / `]`) silently parsed `http://[::1]8080` as `:8080`, backtracked `http://[abc]8080` into `%5B`/`%5D`, and `COMPONENT_REGEX["host"]` accepted `copy_with(host="foo]bar")`.
   - `ipaddress.IPv6Address` (Python 3.9+) accepted `%zone` IDs containing spaces or non-ASCII characters (`[::1%foo bar]`, `[::1%ü]`), injecting spaces into `Host` headers or crashing `.encode("ascii")`.
   - `copy_with(netloc=b"[::1]:8080")` failed because `netloc.partition(":")` split on the first IPv6 colon.
   - Uppercase scheme (`URL("HTTPS://example.com:443")`) failed to normalize default ports because `normalize_port()` received un-lowercased `scheme`; `normalize_port` accepted `-1`, `+80`, `8_0`, whitespace, and Unicode digits.
   - Multi-label IDNA hostnames (`www.中国.icom.museum`) were not decoded by `URL.host` (checked only `startswith("xn--")`); invalid ASCII punycode (`xn--`) bypassed `encode_host` and crashed on `.host`.
4. **Windows text-mode `TemporaryFile` bypass (`httpx/_multipart.py:162-167`)**: On Windows, `tempfile.TemporaryFile(mode="w")` returns `_TemporaryFileWrapper` wrapping `io.TextIOWrapper`, bypassing `isinstance(fileobj, io.TextIOBase)`.

### Minimal Reproducer
```python
import tempfile
import httpx

# 1. Uppercase scheme fails to normalize default port
assert httpx.URL("HTTPS://example.com:443").port == 443  # bug (expected None)
# 2. IPv6 zone-ID injects raw space / crashes ASCII encoding
httpx.URL("https://[::1%foo bar]/").netloc  # bug: b"[::1%foo bar]"
httpx.URL("https://[::1%ü]/").raw_host      # bug: UnicodeEncodeError
# 3. Bracket backtracking & IPv6 netloc copy_with failure
httpx.URL("http://[abc]8080")               # bug: URL('http://%5Babc%5D8080')
httpx.URL("https://example.com").copy_with(netloc=b"[::1]:8080")  # bug: InvalidURL
# 4. Windows text-mode TemporaryFile bypass
with tempfile.TemporaryFile(mode="w") as f:
    httpx.Request("POST", "https://example.com", files={"f": ("a.txt", f)})
```

### Fix Summary
- Strip `Proxy-Authorization` unconditionally on `not _same_origin` (including HTTP→HTTPS upgrades); compare canonical `raw_host` with empty-host guard; wrap full `_redirect_url()` resolution in `try/except InvalidURL` → `RemoteProtocolError`.
- Tighten `AUTHORITY_REGEX` & `COMPONENT_REGEX["host"]` against stray brackets and replace `assert` with `InvalidURL`; reject `%` zone IDs in IPv6 literals and lowercase IPv6 hex; properly split bracketed IPv6 `netloc`.
- Pass lowercased `parsed_scheme` to `normalize_port()` and require unsigned ASCII digits; validate & decode multi-label `xn--` labels while preserving WHATWG IDNA-2003 (`xn--n3h`) with empty/overlong label guards; unwrap `getattr(fileobj, "file", None)` for `io.TextIOBase`.

### Backwards Compatibility
**100% backwards compatible** across all upstream tests (including `tests/models/test_whatwg.py` 563/563, `tests/test_exceptions.py:43` `port=123456`, and `tests/models/test_url.py` dotted IPv4-mapped IPv6 `::ffff:192.168.0.1`). Zero new public symbols or dependencies.

---

## 4. [HIGH · Reliability] Eliminate Sync/Async Stream, Mount & Auth-Generator Leaks with Bounded Cancellation Shielding + Protocol Parity Fixes

- **Lab Commit**: `4e506ad`
- **Files**: `httpx/_client.py`, `httpx/_models.py`, `httpx/_auth.py`, `httpx/_transports/default.py`, `httpx/_decoders.py`
- **Verification**: 100.0% coverage on all added lines + `tests/lab/test_pr7_leaks_and_parity.py` (34 tests, 663/663) + `tests/lab/test_pr7_cancel_and_pool_soak.py` (9 tests, 393/393; 6,000-request real loopback `h11` pool soak + stuck-server cancel tests across Sync, `asyncio`, and `trio`)

### Problem & Impact
1. **Response iterator & mid-stream error/cancel leaks (`httpx/_models.py:896-1067`)**: `Response.iter_raw`/`aiter_raw` closed streams only after normal exhaustion (no `try/finally`), and `iter_bytes`/`aiter_bytes`/`iter_text`/`aiter_text`/`iter_lines`/`aiter_lines` left inner generators open on `DecodingError`, `ReadError`, cancellation, or early `break` — pinning `httpcore` connections out of the pool until GC.
2. **Unshielded Trio cancellation abort vs unbounded-shield deadlock (`httpx/_models.py:1077-1080`, `httpx/_client.py:2033-2089`)**: Under Trio / `anyio.CancelScope`, unshielded `await self.stream.aclose()` and `AsyncClient` teardown aborted at the first async checkpoint while marking `response.is_closed = True` and leaking mounted transports. Conversely, an unbounded `CancelScope(shield=True)` risks hanging cancellation forever if a close blocks on a stuck peer.
3. **Client lifecycle & post-transport leaks (`httpx/_client.py:936-1050, 1279-1343, 1683-1796, 2026-2090`; `httpx/_auth.py:254-296`)**:
   - `_send_single_request` leaked the response stream if `extract_cookies()` or `logger.info()` raised.
   - `_send_handling_auth` leaked the returned `response` if `auth_flow.close()`/`aclose()` raised or cancelled in the return window.
   - `Client.__enter__`/`AsyncClient.__aenter__` leaked already-entered transports on partial mount failure; `close()`/`aclose()`/`__exit__`/`__aexit__` stopped closing remaining mounts after the first exception.
   - `Auth.sync_auth_flow`/`async_auth_flow` did not deterministically call `flow.close()` on errors or early exit.
4. **Protocol parity defects**:
   - `Client(max_redirects=0, auth=DigestAuth(...))` raised `TooManyRedirects` on 0 redirects (`401 -> 200`); `302 -> 401 -> 200` dropped the `302` from `response.history`.
   - `HTTPTransport.close()`, `AsyncHTTPTransport.aclose()`, `ResponseStream.close()`, and `AsyncResponseStream.aclose()` leaked raw `httpcore` exceptions instead of mapping via `map_httpcore_exceptions()`.
   - `DeflateDecoder` failed on valid raw-deflate streams beginning with `b""` or a 1-byte chunk; `chunk_size <= 0` silently dropped streamed bodies or yielded corrupted slices.

### Minimal Reproducer
```python
import zlib
import httpx

# 1. Corrupt gzip DecodingError leaks response stream on read()/aread()
# 2. Trio CancelScope mid-stream cancel aborts unshielded stream.aclose() / mount.__aexit__()
# 3. Client(max_redirects=0, auth=httpx.DigestAuth("u", "p")) raises TooManyRedirects on 401->200
# 4. DeflateDecoder fails on leading b"" or 1-byte raw-deflate chunk:
comp = zlib.compressobj(level=6, wbits=-zlib.MAX_WBITS)
raw = comp.compress(b"hello world " * 20) + comp.flush()
d = httpx._decoders.DeflateDecoder()
d.decode(b"")
d.decode(raw)  # bug: DecodingError
# 5. Streamed Response.iter_bytes(chunk_size=-1) silently drops 100% of body
```

### Fix Summary
- Added lazy bounded `_shield_cancellation()` (`anyio.move_on_after(_SHIELDED_CLOSE_TIMEOUT, shield=True)`, default `1.0s`) around `Response.aclose()` and `AsyncClient` teardown so cancellation completes cleanup reliably without ever hanging on a stuck close.
- Wrapped `iter_raw`/`aiter_raw` in `try/finally` and outer iterators in `_closing_iter`/`_aclosing_iter`; closed streams on `_send_single_request` and `_send_handling_auth` return-window errors; added LIFO rollback in `__enter__`/`__aenter__` and resilient close-all in `close`/`aclose`/`__exit__`/`__aexit__`; added `try/finally: flow.close()` in `Auth`.
- Counted only `has_redirect_location` entries against `max_redirects` and preserved redirect history across auth retries; wrapped all 4 transport/stream `close`/`aclose` methods with `map_httpcore_exceptions()`; buffered 1-byte initial chunks in `DeflateDecoder` and validated `chunk_size > 0`.

### Backwards Compatibility
**100% backwards compatible** across plain `asyncio.run`, `anyio(asyncio)`, and `trio`; preserves lazy `anyio` and `httpcore` imports, mock transports returning `None` from `__enter__`/`__aenter__`, empty `b""` response yielding `[]` with `chunk_size=None`, and exact response event ordering.

---

## 5. [MEDIUM · Security] Harden `URLPattern` Priority, Explicit Default Port, CIDR/IPv6 Matching & `NO_PROXY` Parsing

- **Lab Commit**: `76da83c`
- **Files**: `httpx/_utils.py`
- **Verification**: 100.0% coverage on all modified lines + `tests/lab/test_pr4_proxy_and_scrubbing.py` (6/6 PR-4 tests passing) + 147/147 upstream proxy/client/utils tests

### Problem & Impact
1. **`NO_PROXY` `host:port` wildcard subdomain spoofing (`httpx/_utils.py:66-76, 229-243`)**: `NO_PROXY="127.0.0.1:8080,localhost:9000"` fell through `is_ipv4_hostname()` and `hostname.lower() == "localhost"`, turning into `all://*127.0.0.1:8080` and `all://*localhost:9000` (matching attacker-controlled domains like `evil.localhost:9000` and bypassing proxies unexpectedly).
2. **Explicit default port loss in `URLPattern` (`httpx/_utils.py:176-204`)**: `URLPattern("http://example.com:80")` lost its explicit port because `URL(...)` normalized `:80` to `None`, causing `URLPattern("http://example.com:80").matches(URL("http://example.com:8080"))` to wrongly return `True`. Conversely, `URLPattern("all://example.com:80")` failed to match implicit default-port `URL("http://example.com")`.
3. **Broken wildcard priority tie-breaking (`httpx/_utils.py:207-220`)**: `priority` ranked solely by `-len(self.host)`, causing longer wildcard patterns (`*.internal.example.com`) to outrank exact hosts (`api.example.com`), and mis-ranking `*.example.com` vs `*example.com` (leading `*` counted toward length).
4. **Missing IPv4/IPv6 CIDR & bracketed IPv6 `NO_PROXY` matching (`httpx/_utils.py:66-76, 174-205`)**: `NO_PROXY="192.168.0.0/16,fc00::/7,[::1]:8080"` failed to match hosts inside CIDR subnets or failed to parse bracketed IPv6 entries cleanly.

### Minimal Reproducer
```python
import httpx
from httpx._utils import URLPattern, get_environment_proxies

# 1. Explicit default port matches unrelated port :8080
assert URLPattern("http://example.com:80").matches(httpx.URL("http://example.com:8080"))  # bug!
# 2. All-scheme explicit :80 fails to match implicit default-port http://example.com
assert not URLPattern("all://example.com:80").matches(httpx.URL("http://example.com"))  # bug!
# 3. CIDR subnet in NO_PROXY never matches internal IPs
assert not URLPattern("all://192.168.0.0/16").matches(httpx.URL("http://192.168.1.42"))  # bug!
# 4. Wildcard outranks exact host due to string length
assert URLPattern("all://*.very-long-domain.test").priority < URLPattern("all://api.test").priority  # bug!
```

### Fix Summary
- Preserve explicit default ports in `URLPattern` (by inspecting `URL(f"all://{authority_and_rest}").port` when `url.scheme in _DEFAULT_PORTS`), and compare `self.port` against `other.port or _DEFAULT_PORTS.get(other.scheme)`.
- Parse IPv4/IPv6 addresses and CIDR networks (`ipaddress.ip_network(..., strict=False)`) inside `URLPattern`, handling bracketed IPv6 (`[::1]:8080`) and IPv6 CIDR (`fc00::/7`) cleanly in `get_environment_proxies()`.
- Handle `ip:port` in `is_ipv4_hostname()` and `localhost[:port]` via `_is_localhost_hostname()` so `NO_PROXY` never turns them into wildcard subdomain patterns.
- Introduce 4-tuple priority `(port_priority, host_tier, specificity, scheme_priority)` so exact hosts/IPs (`tier=0`) strictly outrank wildcards/CIDR (`tier=1`, ranked by `-len(host.lstrip("*"))` / `-prefixlen`), which outrank catch-all (`tier=2`).

### Backwards Compatibility
**100% backwards compatible** with all upstream `tests/test_utils.py`, `tests/client/test_proxies.py`, and `tests/client/test_client.py` tests (keeps `URLPattern.priority` comparable via standard tuple ordering and exact existing proxy mount routing semantics).

---

## 6. [MEDIUM · Security] Scrub Embedded URL Passwords from INFO Logs, `Request.__repr__`, and `Response.raise_for_status()`

- **Lab Commit**: `d26c969` (PR-5, Commit #10)
- **Files**: `httpx/_urls.py`, `httpx/_client.py`, `httpx/_models.py`
- **Verification**: 100.0% coverage on all modified lines + `tests/lab/test_pr4_proxy_and_scrubbing.py` (161/161 = 100.0%)

### Problem & Impact
1. **Plaintext URL credential leaks (`httpx/_client.py:1051, 1808`, `httpx/_models.py:561, 874-907`)**: While `URL.__repr__()` already masked passwords as `user:[secure]@`, `Client`/`AsyncClient` INFO logs (`HTTP Request: GET https://user:secret@...`), `Request.__repr__`, and `Response.raise_for_status()` (both request URL and 3xx redirect `Location` URLs) emitted passwords in plaintext into application logs and tracebacks.

### Minimal Reproducer
```python
import httpx

req = httpx.Request("GET", "https://alice:topsecret@api.example.com/v1")
assert "topsecret" in repr(req)  # bug: leaks password in Request.__repr__
resp = httpx.Response(
    302,
    headers={"Location": "https://bob:redirectsecret@other.example.com/"},
    request=req,
)
try:
    resp.raise_for_status()
except httpx.HTTPStatusError as exc:
    assert "topsecret" in str(exc) and "redirectsecret" in str(exc)  # bug
```

### Fix Summary
- Added private `URL._masked_str()` reusing the existing `user:[secure]@` masking logic (with fast-path when `":" not in userinfo`, handling passwords containing `:`, `@`, `%`, empty passwords, empty usernames, IPv6 hosts, and scheme-relative `//user:pass@host` URLs) while leaving `URL.__str__()` 100% untouched.
- Switched `URL.__repr__()`, `Request.__repr__()`, Sync/Async `_send_single_request()` INFO logs, and `Response.raise_for_status()` (both request URL and parsed redirect `Location` when containing a password) to `._masked_str()`.

### Backwards Compatibility
**100% backwards compatible** (`URL.__str__()` and wire request targets unchanged; relative/invalid `Location` headers preserved verbatim; all upstream `tests/models/test_url.py`, `test_requests.py`, `test_responses.py`, and `test_client.py` pass).

---

## 7. [MEDIUM · Reliability] `ASGITransport` Bounded Shielded Stream Cleanup, `Response.encoding` Callable Default & `Headers`/`stream()` Parity

- **Lab Commit**: `d26c969` (PR-8 + ASGI v2, Commit #10)
- **Files**: `httpx/_transports/asgi.py`, `httpx/_models.py`, `httpx/_client.py`
- **Verification**: 100.0% coverage on `httpx/_transports/asgi.py` (99/99) and all modified lines in `_models.py` / `_client.py` + `tests/lab/test_pr8_streaming_and_headers_edge.py` + `tests/test_asgi.py` (24/24)

### Problem & Impact
1. **`ASGITransport` request stream leak & unshielded cancellation (`httpx/_transports/asgi.py:124-205`)**: When an ASGI app returned early (e.g., `413 Payload Too Large`), raised an exception, or was cancelled under `trio`/`anyio` before draining `request.stream`, the async generator/stream was never deterministically `aclose()`d.
2. **Premature `Response.encoding` caching before body read (`httpx/_models.py:728-738`)**: Accessing `response.encoding` (e.g., inside a response hook or before `.read()`) on a streaming response with a callable `default_encoding` permanently cached `"utf-8"` and prevented `default_encoding(self._content)` from ever running after `read()`/`aread()`.
3. **`Headers` mutation/encoding & type-safety bugs (`httpx/_models.py:204-431, 1212-1231`)**: Mutating an auto-detected ASCII `Headers` with UTF-8 values failed to upgrade encoding; `Headers.__contains__(123)` crashed with `AttributeError` and `Headers() == None` / `Headers() == ""` wrongly returned `True` while `Headers() == 123` raised `TypeError`; `Client.stream()`/`AsyncClient.stream()` lacked the per-request `cookies` `DeprecationWarning` emitted by `request()`.

### Minimal Reproducer
```python
import httpx

# 1. Headers equality / membership bugs
assert (httpx.Headers() == None) is True   # bug: None constructs empty Headers()
assert (httpx.Headers() == "") is True     # bug: "" constructs empty Headers()
# httpx.Headers() == 123                   # bug: raises TypeError
# 123 in httpx.Headers()                   # bug: raises AttributeError

# 2. Callable default_encoding permanently skipped when .encoding read before .read()
r = httpx.Response(200, stream=httpx.ByteStream("café".encode("iso-8859-1")), default_encoding=lambda b: "iso-8859-1")
_ = r.encoding  # caches "utf-8" prematurely!
r.read()
assert r.encoding == "utf-8"  # bug: callable default_encoding never runs!
```

### Fix Summary
- Closed both `chunks` iterator and `request.stream` in `ASGITransport.handle_async_request` `finally:` under bounded `_shield_cancellation()` (zero unbounded `CancelScope(shield=True)` hangs, zero double-`aclose()` on self-iterable or wrapper streams).
- Avoided caching `self._encoding` when `callable(self.default_encoding)` and `not hasattr(self, "_content")`.
- Tracked `Headers._explicit_encoding` across `__init__`/`encoding.setter`/`__setitem__`/`update`/`__delitem__`/`copy()`, hardened `Headers.__contains__` and `Headers.__eq__`, aligned `stream()` per-request `cookies` deprecation warnings (`stacklevel=2`), and eliminated `# type: ignore` in `Cookies.set()`.

### Backwards Compatibility
**100% backwards compatible** across all 355 targeted upstream & lab tests (`asyncio` + `trio`, `tests/test_asgi.py`, `tests/models/*`, `tests/client/*`, `tests/test_exported_members.py`).

---

## 8. [HIGH · Performance] Core Hot-Path Acceleration (`Cookies`, `Headers`, `MultipartStream` 64 KiB Coalescing, `urlparse`/`URL`, Streaming Collapse & CM/Auth Overhead)

- **Lab Commits**: `5341e32` (PR-9 v3), `481d6f5` (PR-10A)
- **Files**: `httpx/_models.py`, `httpx/_client.py`, `httpx/_multipart.py`, `httpx/_urlparse.py`, `httpx/_urls.py`, `httpx/_decoders.py`, `httpx/_exceptions.py`, `httpx/_transports/default.py`
- **Verification**: 100.0% statement coverage on all modified lines, 0 `# type: ignore` added, red-team `APPROVE`d, verified by real-socket E2E benchmarks vs `requests 2.34.2` & `aiohttp 3.14.5`.

### Key Verified Gains (Real `127.0.0.1:0` Loopback Sockets & Micro-Benchmarks)
- `Cookies.extract_cookies(no Set-Cookie)`: **`7.50 → 0.281 us` (`-96.3%` / `26.7x` faster)**
- `sync_multipart_upload_256k`: **`10,308 → 2,417 us` (`-76.5%` / `4.26x` faster; `3.73x → 0.94x` beating `requests`!)**
- `async_multipart_upload_256k`: **`17,602 → 2,592 us` (`-85.3%` / `6.79x` faster; `7.89x → 1.36x` vs `aiohttp`!)**
- `async_stream_2mb_plain`: **`8,253 → 4,335 us` (`-47.5%` / `1.90x` faster; `2.65x → 1.41x` vs `aiohttp`!)**
- `sync_keepalive_small`: **`1,508 → 1,162 us` (`-22.9%`; `0.98x → 0.77x` beating `requests` by 23%!)**
- `Headers.update` (`-47.4%`), `Headers.__delitem__` (`-48.3%`), `URL(simple)` (`-38.5%`), `URL.copy_with` (`-35.2%`), `Request.__init__` (`-31.7%`).

### Backwards Compatibility
**100% backwards compatible** (preserves custom `Response`/`CookieJar`/`Auth` subclass hooks, explicit `utf-16`/`latin-1` `Headers` & `Request._prepare`, strict ASCII `Headers.update(dict)`, `hash(URL) == hash(str)`, `inspect.isasyncgenfunction(Response.aiter_bytes)`, lazy `import httpx`, and unconditional bounded `_shield_cancellation()`).

---

## 9. [HIGH · Performance | Proposal: Recommend Default Enablement After Opt-In Rollout] Native `asyncio.Protocol` `AsyncNetworkBackend` (`httpx/_transports/_asyncio_backend.py`)

- **Lab Commit**: `94e8873` (PR-10B v2) + `f86ff88` (`--backend` CLI) + `3f84d72` (`tests/lab/test_pr10b_asyncio_backend_parity.py`)
- **Files**: `httpx/_transports/_asyncio_backend.py` (337/337 = **100.0%** cov), `httpx/_transports/default.py` (explicit opt-in `network_backend: httpcore.AsyncNetworkBackend | None = None`, **default strictly `None`**)
- **Verification**:
  - **1,979 tests passed with ZERO backend failures** when running the entire `httpx` + `tests/lab` suite under `_AutoAsyncNetworkBackend()`.
  - Dedicated real-socket suites (all **100.0% coverage** across `asyncio` & `trio`): TLS 1.3 + ALPN `http/1.1` & `h2`, HTTP/2 8-way multiplexing + 128 KiB flow-controlled streaming, HTTP Proxy `CONNECT + start_tls` + `CONNECT -> HTTP/2` + `407 ProxyError`, deterministic stalled-peer `WriteTimeout`, `ReadTimeout`, `ConnectTimeout`/`ConnectError`, `PoolTimeout`, `anyio.CancelScope` mid-stream cancellation, HTTP/1.0 close-delimited EOF, stale keep-alive `is_readable`, TCP RST, 512 KiB slow-reader watermarked backpressure, 6,000-request real loopback pool soak, AND 5 red-team security/state-machine regressions (CVE-2011-0411 pre-TLS buffered plaintext rejection, `WriteError` during `pause_writing` + single monotonic deadline, external cancel vs timeout race, local `aclose()` vs peer EOF tick race, out-of-range port / Windows 16-bit wraparound guard).

### Verified Real-Socket Performance (Gold-Standard Paired Alternating A/B on Top of PR-10A, Same Process & Server)
- **Paired Alternating 5-Scenario A/B (`PR-10A default` → `PR-10A + PR-10B opt-in asyncio`, `trust_env=False`)**:
  - **Concurrent `pool=32`**: `3,005.5 → 2,191.2 us` (**`0.66x` / `-34.4%` latency, `1.52x` faster!** Same-minute vs `aiohttp`: **`4.64x → 2.61x`**)
  - **Concurrent `pool=8`**: `1,500.3 → 1,125.8 us` (**`0.75x` / `-25.0%` latency, `1.33x` faster!** Same-minute vs `aiohttp`: **`3.43x → 1.99x`**)
  - **Keep-alive small**: `1,140.6 → 967.4 us` (**`0.86x` / `-13.6%` latency**; Async/Sync **`1.47x → 1.30x`**; vs `aiohttp`: **`2.86x → 1.48x`**)
  - **256 KiB multipart upload**: `2,269.3 → 2,022.7 us` (**`0.93x` / `-6.9%` to `-15.3%`**; Async/Sync **`1.49x → 1.32x`**; vs `aiohttp`: **`1.35x → 1.04x`**, virtually tied!)
  - **2 MiB plain stream**: Async/Sync **`2.00x → 1.59x`** (**`-9.0%` median / `-9%` to `-31%` across 25-req paired rounds**; `anyio (+sniffio)` self-time **`34.61 → 4.56 ms` (`-86.8%`)**, `anyio SocketStream.receive` **`2.06 → 0.00/chunk`**). The remaining `~1.59x` gap vs Sync is caused by `httpcore`'s hardcoded `AsyncHTTP11Connection.READ_NUM_BYTES = 65536` (addressed by downstream proposal `D1` below).

### Rollout Proposal ("Recommended for Default Enablement")
- **v1 (Landed on Lab Branch)**: Strict explicit opt-in via `AsyncHTTPTransport(network_backend=_AutoAsyncNetworkBackend())` — default `AsyncHTTPTransport()` remains on `httpcore`'s original `AutoBackend` (`network_backend=None`) with 0% regression risk.
- **v2 / Upstream Recommendation**: Because `_AutoAsyncNetworkBackend` uses only public `httpcore.__all__` APIs, routes Trio transparently to `httpcore.TrioBackend()`, guards Python 3.10 HTTPS-proxy TLS-in-TLS, passes all 1,979 upstream + real-socket tests with 0 failures and 100.0% coverage, and eliminates `-86.8%` of `anyio` per-chunk overhead, we recommend adopting it upstream (either in `encode/httpcore` as `AsyncIOBackend` or as default in `encode/httpx` after an opt-in soak release).

---

# Part B — Downstream Dependency Performance Upstream Candidates

> **Important**: The five downstream performance and concurrency bottlenecks below live in HTTPX's downstream I/O and HTTP/2 stack (`encode/httpcore`, `agronholm/anyio`, `python-hyper/h2`, and `python-hyper/hyperframe`), NOT in `encode/httpx` alone. They were diagnosed with full-stack `cProfile`, syscall/frame instrumentation, and paired warm rounds on local `127.0.0.1:0` loopback sockets (zero upstream pushes; documented here strictly as upstream issue/PR proposals and isolated lab patches).

## D1. [HIGH · Performance | Target Upstream Repo: `encode/httpcore`] Add Native `asyncio.Protocol` `AsyncIOBackend` & Increase `READ_NUM_BYTES` (64 KiB → 256 KiB)

- **Target Upstream Project**: `encode/httpcore` (tested on `httpcore==1.0.9`)
- **Affected Files**: `httpcore/_backends/anyio.py:25-51`, `httpcore/_backends/auto.py`, `httpcore/_async/http11.py:28, 196-235`
- **Local Validation**: Prototype benchmarked against `benchmarks/lab/bench_e2e_loopback.py` (`127.0.0.1:0` `h11` server); safe `network_backend` integration planned for `httpx` PR-10B (`httpx/_transports/_asyncio_backend.py`) using only public `httpcore.__all__` APIs.

### Problem & Profiler Evidence (`20 × 2 MiB` Plain Streaming, Same Loopback Server)
- **Unprofiled Throughput**: Sync `httpx.Client` = `86.0 ms` (`487.4 MB/s`) vs Async `httpx.AsyncClient` = `157.9 ms` (`265.6 MB/s`) → **`1.83x` slower** despite identical chunk count (`32.1` vs `32.0` chunks/req, `64,927 B/chunk`).
- **6-Layer Full-Stack `cProfile` Breakdown (`20 × 2 MiB`, `641` chunks)**:
  - `httpx`: Sync `13.31 ms (7.4%)` vs Async `14.65 ms (5.3%)` (`+1.34 ms`)
  - `httpcore`: Sync `19.52 ms (10.8%)` vs Async `24.65 ms (8.8%)` (`+5.13 ms`)
  - **`anyio (+sniffio)`**: Sync `0.00 ms (0.0%)` vs Async **`35.77 ms (12.8%)`** (`+35.77 ms` = **36.7% of total async gap!**)
  - `h11`: Sync `39.41 ms (21.8%)` vs Async `41.07 ms (14.7%)` (`+1.66 ms`)
  - **`asyncio / OS socket`**: Sync `80.59 ms (44.5%)` vs Async **`113.90 ms (40.9%)`** (`+33.31 ms` = **34.1% of gap!**)
  - **`stdlib / other`** (`contextlib`, `builtins`): Sync `28.11 ms (15.5%)` vs Async **`48.59 ms (17.4%)`** (`+20.48 ms` = **21.0% of gap!**)
- **Exact Per-Chunk Async Overhead**: `8` chained `await` frames/chunk, **`1.50`–`1.68` event-loop `_run_once` turns/chunk**, **`1.09` `asyncio.TimerHandle` (`call_at`) scheduled & cancelled/chunk**, `0.54` `asyncio.Future`/chunk.
- **Root Cause**:
  1. `AutoBackend` delegates `asyncio` to `AnyIOBackend`. Every single `AnyIOStream.read()` and `write()` allocates `exc_map`, enters `@contextmanager map_exceptions` + `anyio.fail_after()` (`sniffio.current_async_library()` + `CancelScope` + `TimerHandle`), and suspends on every small write (`89` tiny fragments per 256 KiB multipart upload → `10.0 MB/s` vs `aiohttp` `117.6 MB/s`).
  2. `AsyncHTTP11Connection.READ_NUM_BYTES = 65536` forces `32.2` full 8-frame async-generator + `h11` + IOCP read passes per 2 MiB stream.

### Local Prototype Benchmark Results (Same Server, Same Run)
| Variant | 2 MiB Plain Stream | Keep-Alive Small | Concurrent `pool=32` | 256 KiB Multipart Upload |
|---|---:|---:|---:|---:|
| Sync `httpx.Client` (`64 KiB`) | `550.0 MB/s` (`32.1 ch`) | `1,170.5 us` | `-` | `26.5 MB/s` |
| Async `AnyIOBackend` (`64 KiB`, baseline) | `235.7 MB/s` (`32.2 ch`) | `2,361.9 us` | `6,404.2 us` | `10.0 MB/s` |
| **Proto-A: Native `asyncio.Protocol` (`64 KiB`)** | `236.0 MB/s` (`32.2 ch`) | `2,174.6 us` | **`3,497.9 us` (`1.83x`)** | **`109.9 MB/s` (`11.0x`!)** |
| **Proto-B: Native `asyncio.Protocol` + `256 KiB` `READ_NUM_BYTES`** | **`417.8 MB/s` (`16.1 ch`, `1.77x`!)** | **`1,531.7 us` (`1.54x`)** | **`2,363.6 us` (`2.71x`!)** | **`125.4 MB/s` (`12.5x`!)** |

### Proposed Upstream Fix & Compatibility Notes
- Ship a native `AsyncIOBackend` in `httpcore._backends.asyncio` selected by `AutoBackend` when running on `asyncio` (leaving `TrioBackend` untouched for Trio): zero-copy `collections.deque[bytes]` protocol buffer, watermarked read flow control (`512 KiB / 64 KiB`), independent `_read_waiter`/`_write_waiter` for HTTP/2 full-duplex & `WriteTimeout`, Python 3.10+ Future+`call_later` timers allocated **only** when blocking, `eof_received() -> False`, `is_readable` checking buffered/EOF/closed/error state before socket `select`, explicit `TCP_NODELAY` before user `socket_options`, `happy_eyeballs_delay=0.25`, `ssl_shutdown_timeout=0` on Python 3.11+, and `READ_NUM_BYTES = 262144` (or configurable). **100% backwards-compatible** with `AsyncNetworkBackend` / `AsyncNetworkStream` ABC.

---

## D2. [HIGH · Performance | Target Upstream Repo: `agronholm/anyio`] Eliminate Per-Read `pause_reading()`/`resume_reading()` IOCP Thrash & `fail_after()` Overhead on `asyncio`

- **Target Upstream Project**: `agronholm/anyio` (tested on `anyio==4.x` on Python 3.12 Windows `ProactorEventLoop`)
- **Affected Files**: `anyio/_backends/_asyncio.py:1419` (`SocketStream.receive` / `StreamProtocol.data_received`), `anyio/_core/_tasks.py:127-160` (`fail_after` / `fail_at`)

### Problem & Profiler Evidence
- During `20 × 2 MiB` streaming (`641` chunks):
  - `StreamProtocol.data_received()` pauses the transport after **every single chunk** and `SocketStream.receive()` calls `resume_reading()` on the next call, causing **`964` `_ProactorReadPipeTransport._loop_reading()` restarts (`1.50`/chunk)**, **`1,756` `GetQueuedCompletionStatus` calls (`2.74`/chunk)**, and **`2,028` `Handle._run` callbacks (`3.16`/chunk)**!
  - `anyio.fail_after(timeout)` runs `1,362` times (`41.6 ms` cum), invoking `sniffio.current_async_library()` (`2,243` calls) and scheduling/cancelling **`1.09` `asyncio.TimerHandle`s per chunk** even when buffered data is already ready in memory.

### Proposed Upstream Fix & Compatibility Notes
- Replace per-chunk `pause_reading()` in `StreamProtocol` with standard high/low watermarks (matching stdlib `asyncio.StreamReaderProtocol`, e.g., pause at `>= 256 KiB`–`512 KiB`, resume at `<= 64 KiB`), and optimize `fail_after()` to return a lightweight `CancelScope` directly without `@contextlib.contextmanager` overhead. **100% backwards-compatible** with `anyio.abc.ByteStream` and `CancelScope` semantics.

---

## D3. [HIGH · Performance & Correctness | Target Upstream Repo: `encode/httpcore`] O(1) `AsyncConnectionPool` Scheduling, O(N²) Idle-Eviction Bug Fix & Lazy Expiry

- **Target Upstream Project**: `encode/httpcore` (audited & verified against `httpcore==1.0.9`; **zero upstream push, no separate fork created**)
- **Affected Files**: `httpcore/_async/connection_pool.py`, `httpcore/_synchronization.py` *(changes in `_async/connection_pool.py` are purely stdlib and `scripts/unasync`-compatible, automatically accelerating sync `ConnectionPool` too)*
- **Ready-to-Apply Lab Patch**: `benchmarks/lab/patches/httpcore_o1_connection_pool.patch` (verified `git apply --check`, `ruff`, `mypy --strict`)
- **Benchmark & Proof Artifacts**: `benchmarks/lab/proto_httpcore_pool.py`, `tests/lab/test_proto_httpcore_pool_correctness.py`

### 1. Problem & Root Cause (`httpcore==1.0.9`)
Under concurrent HTTP/1.1 workloads (`pool=8`, `pool=32`, `conc=64/pool=32`), `httpx.AsyncClient` lagged `aiohttp` by `3.7x–5.4x` even after replacing `AnyIOBackend` with a native `asyncio.Protocol` backend (`4.00x` at `pool=32`). Line-by-line inspection and profiling of `httpcore/_async/connection_pool.py` exposed **five compounding pool-scheduling defects**:
1. **Literal O(N²) idle-eviction bug (`connection_pool.py:294`)**:
   ```python
   elif (
       connection.is_idle()
       and len([connection.is_idle() for connection in self._connections])
       > self._max_keepalive_connections
   ):
   ```
   The list comprehension omits `if connection.is_idle()`, so it constructs an `N`-element list of booleans (`len == len(self._connections)` — counting **active + idle** connections instead of idle connections!) for **every** idle connection visited inside the outer `for connection in list(self._connections):` loop. This makes `_assign_requests_to_connections()` **O(N²)** and erroneously evicts healthy idle connections whenever `active + idle > max_keepalive_connections >= idle`.
2. **O(N) `select.select()` syscall storm on every request enter AND close (`connection_pool.py:228, 288, 418` → `http11.py:274-286`)**:
   `_assign_requests_to_connections()` calls `connection.has_expired()` on **all `N` connections** twice per request. For every idle HTTP/1.1 connection, `has_expired()` calls `get_extra_info("is_readable")` → `select.select([sock], [], [], 0.0)`, generating up to `2 × N` `select.select()` syscalls per request across untouched connections (`17,394–20,866` syscalls per 640 requests at `pool=32`).
3. **O(R × N) nested scan + O(R) `list.remove` (`connection_pool.py:252, 302-338, 417`)**:
   Scans all active + queued requests into `queued_requests`, then runs two O(N) list comprehensions (`available_connections` and `idle_connections`) per queued request even when the pool is saturated (`R=64, N=32` → `4,096` wasted method calls/request), plus O(R) `self._requests.remove(pool_request)` on every completion/cancellation.
4. **Unconditional `AsyncEvent` + `sniffio` + `anyio.Event` allocation on immediate acquire (`connection_pool.py:21, 25, 34`)**:
   `assign_to_connection()` calls `self._connection_acquired.set()`, triggering `sniffio.current_async_library()` + `anyio.Event()` even when `wait_for_connection()` never blocks.
5. **3× unconditional `AsyncShieldCancellation()` (`anyio.CancelScope` + `sniffio`) per request even when `closing == []` (`connection_pool.py:229, 343, 412, 420`)**:
   `_close_connections(closing)` enters `with AsyncShieldCancellation():` before checking `if not closing:`. *(Secondary follow-up outside `connection_pool.py`: `connection.py:76` `_request_lock` and `http11.py:72, 239` `_state_lock` add 3× uncontended `anyio.Lock` acquires per keep-alive request — quantified separately below as `O(1) + FastLock`.)*

### 2. Formal 5-Round Profiler & Syscall Evidence (`benchmarks/lab/proto_httpcore_pool.py --rounds 5 --warmup 1 --profile`)
Measured on `127.0.0.1:0` `h11` loopback (same process, rotating paired rounds, `trust_env=False`, `httpcore 1.0.9`, `aiohttp 3.14.5`):

| Scenario (`conc/pool`, reqs/rnd) | `httpx_default` (vs `aiohttp`) | `PR-10B` (`opt-in asyncio`) | **`O(1) Pool Only`** | **`O(1) Pool + FastLock`** | `aiohttp` | `select.select` (`default → O(1)`) | `CancelScope` (`default → FastLock`) |
|---|---:|---:|---:|---:|---:|---:|---:|
| `keepalive_small` (`1/1`, 500) | `2,151 us` (`2.23x`) | `1,918 us` (`1.99x`) | `1,797 us` (`1.87x`) | **`1,630 us` (`1.69x`, `1.32x`↑)** | `962 us` | `1,499 → 1,000` | `5,500 → 500` |
| `concurrent_pool_8` (`8/8`, 400) | `3,771 us` (`3.73x`) | `2,728 us` (`2.70x`) | **`1,950 us` (`1.93x`, `1.93x`↑)** | **`1,807 us` (`1.79x`, `2.09x`↑)** | `1,010 us` | **`7,769 → 557` (`14x`↓)** | `5,047 → 400` |
| `concurrent_pool_32` (`32/32`, 640) | `5,087 us` (`5.38x`) | `3,780 us` (`4.00x`) | **`1,719 us` (`1.82x`, `2.96x`↑!)** | **`1,625 us` (`1.72x`, `3.12x`↑!)** | `946 us` | **`17,394 → 936` (`18.6x`↓)** | `8,426 → 640` |
| `saturated_conc64_pool32` (`64/32`, 640) | `3,796 us` (P95 `8,373 us`, `4.18x`) | `2,953 us` (`3.25x`) | **`1,568 us` (P95 `1,628 us` = `5.14x`↓, `1.73x`)** | `1,599 us` (`1.76x`, `2.38x`↑) | `907 us` | **`20,866 → 231` (`90x`↓!)** | `8,656 → 640` |

- `httpcore` CPU share dropped **`30.6% → 11.9%`** and `anyio` CPU share dropped **`15.9% → 1.5–2.1%`** (`anyio.Lock` calls `14,524 → 0` under `FastLock`).

### 3. Fix Summary (`benchmarks/lab/patches/httpcore_o1_connection_pool.patch`)
1. **O(1) Indexed Pool State (`httpcore/_async/connection_pool.py`)**:
   - Keep `self._connections` synced strictly on create/close (preserving `pool.connections` & `self._connections` API compatibility), while serving the hot path via `_conn_origins`, `_idle_by_origin: dict[Origin, deque]`, oldest-idle-first `_idle_order: dict[conn, tuple[Origin, float]]`, `_reusable_by_origin` (HTTP/2 shared multiplexing), and strict global FIFO `_queued_requests: dict[AsyncPoolRequest, None]`.
   - Fix `L294` by enforcing `while len(self._idle_order) > self._max_keepalive_connections:` in O(1).
   - Replace O(N) `has_expired()` scans with **lazy per-candidate expiry check on pop** + **amortized O(1) FIFO-head timestamp sweep** on `_idle_order` (zero `select.select()` on untouched sockets, bounded FD retention for cold origins).
   - Guard `if closing: await self._close_connections(closing)` and `if not closing: return` before entering `AsyncShieldCancellation()`, and make `AsyncPoolRequest._connection_acquired` lazy (`None` unless `wait_for_connection()` blocks).
   - Wrap `PoolByteStream.aclose()` stream close in `try/finally` so non-cancellation exceptions never leak pool slots; recover same-tick cancel/`PoolTimeout` handoff races cleanly.
2. **Native `asyncio.Future` `AsyncEvent` Fast Path (`httpcore/_synchronization.py`)**:
   - On `asyncio`, replace per-wait `anyio.Event` + `anyio.fail_after` with `asyncio.Future` + `loop.call_later(timeout, _expire_waiter, waiter)` → `PoolTimeout` (keeping `trio.Event` + `trio.fail_after` + Trio checkpoint semantics 100% untouched on Trio).

### 4. Concurrency Risks & Mitigations
| Risk | Failure Mode if Mishandled | Exact Mitigation in Patch |
|---|---|---|
| **Cross-origin FIFO starvation** | Direct same-origin handoff on release lets Origin A flood starve an older queued Origin B waiter indefinitely. | Release always peeks the **oldest global FIFO waiter** (`next(iter(self._queued_requests))`); direct handoff runs ONLY when `head.origin == origin`; otherwise evicts idle connection and creates a fresh connection for `head.origin`. |
| **HTTP/2 `CONNECTING` & `GOAWAY` states** | `AsyncHTTPConnection(http2=True)` returns `is_available() == True` while connecting (`_connection is None`); during `GOAWAY` draining it returns `is_available() == False, is_idle() == False, is_closed() == False`. | Register H2-capable connections in `_reusable_by_origin` on creation so concurrent requests share 1 TLS ALPN `h2` handshake (and fall back cleanly via `ConnectionNotAvailable` on ALPN `http/1.1`); keep draining H2 connections in `_connections`/`_conn_origins` until `is_closed() == True`. |
| **Same-tick cancel / `PoolTimeout` handoff leak** | Task A cancels/times out on the same tick Task B hands a connection to Task A, permanently leaking a `max_connections` slot. | `handle_async_request` `except BaseException:` marks `pool_request.cancelled = True` and, if `pool_request.connection is not None`, immediately returns it via `_release_connection()`. |
| **Non-cancellation error in `stream.aclose()`** | An `OSError`/`ProtocolError` during `stream.aclose()` skips releasing the connection slot. | `PoolByteStream.aclose()` executes `_release_connection()` inside `finally:`. |
| **`max_keepalive_connections == 0`** | Direct handoff reuses an idle connection even when keep-alive is explicitly disabled. | Check `if self._max_keepalive_connections == 0 or connection.has_expired():` before waiter handoff, closing the idle connection and opening a fresh one for the head waiter. |
| **Connect-failed `is_closed() and is_idle()`** | `AsyncHTTPConnection` with `_connect_failed=True` reports both `is_closed() == True` and `is_idle() == True`. | Always check `connection.is_closed()` strictly **before** `connection.is_idle()`. |
| **Cold-origin idle FD retention** | Purely lazy expiry never reclaims expired sockets on origins that stop receiving traffic. | Amortized O(1) FIFO-head timestamp sweep (`now - idle_since >= keepalive_expiry`) reclaims expired cold-origin sockets on subsequent traffic with zero `select.select()` syscalls. |
| **Trio & `scripts/unasync` compatibility** | Raw `asyncio` primitives in `_async/connection_pool.py` break Trio and sync codegen. | `_async/connection_pool.py` uses purely stdlib data structures + `AsyncEvent`/`AsyncShieldCancellation`/`AsyncThreadLock`; native `asyncio.Future` lives strictly inside `_synchronization.py` with full Trio fallback. |

### 5. Verification & 6-Scenario Correctness Proof
- Verified across all 6 concurrency scenarios in `tests/lab/test_proto_httpcore_pool_correctness.py` (**12/12 passed, 602/602 = 100.0% coverage**) AND by applying `benchmarks/lab/patches/httpcore_o1_connection_pool.patch` cleanly (`git apply --check`, `0 ruff`, `0 mypy`) to an isolated scratch copy of `httpcore 1.0.9` (zero edits to `venv/`) and running the **entire `httpx` + `tests/lab` offline suite: `2,056 passed, 0 failed, 1 skipped` in 60.94s** (7.0s faster than stock `httpcore` across `asyncio` + `trio`, TLS 1.3, HTTP/2 multiplexing, `RST_STREAM`/`GOAWAY`, Proxy `CONNECT`, and 6,000-req soak!):
  1. `max_connections` & `max_keepalive_connections` caps (including `active + idle > max_keepalive` `L294` regression & `max_keepalive_connections=0`);
  2. `keepalive_expiry` TTL expiration & peer-closed stale-socket reclamation;
  3. `PoolTimeout` enforcement with zero leaked slots or stolen handoffs;
  4. Mid-queue, mid-request, and mid-stream cancellation + non-cancellation `aclose()` error slot recovery;
  5. Real local TLS 1.3 + HTTP/2 shared-connection multiplexing (16 cold concurrent streams on 1 connection + `MAX_CONCURRENT_STREAMS` overflow + `GOAWAY` draining + errored-idle `ReadTimeout` recovery on `max_connections=1`);
  6. Same-origin exact FIFO ordering & adversarial cross-origin flood fairness (48 Origin A flood vs 10 Origin B -> zero starvation).

---

## D4. [HIGH · Performance & Head-of-Line Hardening | Target Upstream Repo: `encode/httpcore`] HTTP/2 Upload O(N²) Fix, `_read_lock` HoL Elimination, Empty-Write Storm & Settings/Lock Optimization

- **Target Upstream Project**: `encode/httpcore` (audited & verified against `httpcore==1.0.9`; **zero upstream push, no separate fork created**)
- **Affected Files**: `httpcore/_async/http2.py`, `httpcore/_sync/http2.py` *(exact 1:1 `scripts/unasync` parity)*
- **Ready-to-Apply Lab Patch**: [`benchmarks/lab/patches/httpcore_h2_upload_and_hol.patch`](benchmarks/lab/patches/httpcore_h2_upload_and_hol.patch) *(verified `git apply --whitespace=error --check`, `-R --check`, `ruff`, `mypy --strict`, zero overlap with `D3` `httpcore_o1_connection_pool.patch`)*
- **Verification Test Suite**: [`tests/lab/test_httpcore_h2_patch.py`](tests/lab/test_httpcore_h2_patch.py) (`8/8` passed, `711/711` stmts + `98/98` branches = **100.0%** coverage across `asyncio`, `trio`, and multithreaded Sync)

### 1. Problem & Root Cause (`httpcore==1.0.9`)
Line-by-line audit and profiling of `AsyncHTTP2Connection` (`httpcore/_async/http2.py`) and `HTTP2Connection` (`httpcore/_sync/http2.py`) exposed **six compounding HTTP/2 throughput, tail-latency, and wire-efficiency defects**:
1. **(M2) Quadratic `O(N²)` upload slicing + per-16 KiB write-lock flush (`httpcore/_async/http2.py:271-276` & `httpcore/_sync/http2.py:271-276`)**:
   ```python
   while data:
       max_flow = await self._wait_for_outgoing_flow(request, stream_id)
       chunk_size = min(len(data), max_flow)
       chunk, data = data[:chunk_size], data[chunk_size:]
       self._h2_state.send_data(stream_id, chunk)
       await self._write_outgoing_data(request)
   ```
   Repeatedly re-slicing `data = data[chunk_size:]` on `bytes` copies the shrinking remainder on every `16 KiB` (`max_outbound_frame_size`) frame: **`~128 MiB`** copied per `2 MiB` POST and **`~512 MiB`** copied per `4 MiB` POST (scaling quadratically with chunk size!). In addition, `_write_outgoing_data(request)` is awaited on every single `16 KiB` frame, acquiring `_write_lock` and emitting a separate TLS record / socket write instead of framing and flushing up to the available flow-control window.
2. **(M1) `_read_lock` FIFO Head-of-Line blocking across multiplexed streams (`httpcore/_async/http2.py:335-389, 441`)**:
   `_receive_stream_event()` calls `_receive_events(request, stream_id)` whenever `self._events.get(stream_id)` is empty, queuing every waiting stream in strict FIFO order on `self._read_lock` (`line 349`). When stream #1 reads a TLS record containing complete responses for fast streams (#3..#16) and releases `_read_lock`, slow stream #2 (already queued ahead of them on `_read_lock`) acquires `_read_lock` and blocks inside `await self._read_incoming_data(request)` (`line 364`) → `await self._network_stream.read(self.READ_NUM_BYTES, timeout)` (`line 441`). Fast streams #3..#16 remain stalled behind slow stream #2's network `read()` even though their complete `ResponseReceived` / `DataReceived` / `StreamEnded` events are **already buffered in `self._events[sid]`**!
3. **(C1) 99.2% empty `_write_outgoing_data()` lock storm (`httpcore/_async/http2.py:322, 388, 461-472`)**:
   `_receive_response_body()` (`line 322`, after every `DataReceived`) and `_receive_events()` (`line 388`, after every read) unconditionally call `await self._write_outgoing_data(request)`. Because `h2`'s `acknowledge_received_data()` only emits a `WINDOW_UPDATE` once a window threshold is reached, **`1,286 / 1,296` (99.2%)** calls have zero outbound bytes yet still acquire `self._write_lock` (`anyio.Lock`), call `data_to_send() -> b""`, and await `self._network_stream.write(b"", timeout)`.
4. **(C2) Per-stream 13 B `WINDOW_UPDATE` overhead (`httpcore/_async/http2.py:197-218, 250`)**:
   `_send_connection_init()` (`lines 197-207`) leaves `SETTINGS_INITIAL_WINDOW_SIZE` at the RFC default (`65,535 B`) and instead calls `self._h2_state.increment_flow_control_window(2**24, stream_id=stream_id)` inside `_send_request_headers()` (`line 250`) on **every single request**. On small GET requests this adds a separate 13-byte `WINDOW_UPDATE` frame per stream — **`+81%` extra wire bytes** and **2× server-side frames** to parse per request.
5. **(C3) Coupled `SETTINGS_MAX_FRAME_SIZE = 65536` + `READ_NUM_BYTES = 256 KiB` (`httpcore/_async/http2.py:43, 197-207`)**:
   `httpcore` does not advertise `SettingCodes.MAX_FRAME_SIZE` (defaulting to `16 KiB`, forcing `128` `DataFrame`s per `2 MiB` body instead of `32`) and hardcodes `READ_NUM_BYTES = 64 * 1024` (`65,536 B`, `line 43`). **Critical coupling**: a `64 KiB` (`65,536 B`) payload frame has a `9 B` HTTP/2 header = **`65,545 B`** on the wire. Raising `MAX_FRAME_SIZE` to `65536` *without* raising `READ_NUM_BYTES >= 65,545` (e.g. `256 KiB = 262,144 B`) splits every single `64 KiB` frame across 2 socket reads!
6. **(C4 / C5) `anyio.Lock`/`Semaphore` (`fast_acquire=False`) & mux write coalescing (`httpcore/_synchronization.py:68, 170`, `httpcore/_async/http2.py:96, 104`)**:
   `AsyncLock` (`_synchronization.py:68`) and `AsyncSemaphore` (`_synchronization.py:170`) instantiate `anyio.Lock()` / `anyio.Semaphore()` with default `fast_acquire=False`, forcing an async checkpoint yield on every uncontended lock/semaphore acquire (`_state_lock` at `line 96`, `_init_lock` at `line 104` — acquired on every request even after `_sent_connection_init` is `True` — `_max_streams_semaphore` at `line 131`, `_read_lock`, and `_write_lock`). Furthermore, concurrent multiplexed streams submitting `HEADERS` on the same event-loop tick each trigger a separate `_network_stream.write()` TLS record instead of coalescing queued outbound bytes.

### 2. Verified Warm Paired Evidence (Local TLS 1.3 + HTTP/2 Loopback)
| Workload | Baseline (`httpcore 1.0.9`) | Optimized (`D4` Prototype) | Delta / Speedup | Primary Bottleneck(s) Fixed |
|---|---:|---:|---:|---|
| **`POST 2 MiB` upload** | `112.9 ms` (`17.7 MB/s`) | **`19.4–19.8 ms` (`101.0–103.1 MB/s`)** | **`5.70x–5.82x` (`-82.5%` to `-82.8%`)** | M2 (`memoryview` offset + windowed flush) |
| **`POST 4 MiB` upload** | `403.3 ms` (`9.9 MB/s`) | **`33.8 ms` (`118.2 MB/s`)** | **`11.92x` (`-91.6%`)** | M2 (eliminates `~512 MiB` quadratic copy) |
| **Mixed slow + fast H2 tail** | `104.6 ms` (`3/16` fast stalled) | **`21.0 ms` (`0/16` stalled)** | **`-80%` tail latency** | M1 (reader/waiter decoupling off `_read_lock`) |
| **`mux_small` (`C1–C4`)** | baseline | **`-18.1%` latency** | **`1.22x` faster** | C1 + C2 + C3 + C4 (zero empty writes / `WINDOW_UPDATE` / lock churn) |
| **`mux_small` (`C1–C5`)** | baseline | **`-40.9%` latency** | **`1.69x` faster** | C1–C4 + C5 (mux write coalescing) |
| **`stream_2mb` (`16 KiB` real-world servers)** | baseline | **`-16.2%` latency** | **`1.19x` faster** | C1 + C3 (`256 KiB` reads) + C4 *(boosts to `-26.1%` with `D5`)* |
| **`stream_2mb` (`64 KiB`-capable servers)** | baseline | **`-35.2%` latency** | **`1.54x` faster** | C1 + C3 (`64 KiB` frames + `256 KiB` reads) + C4 *(boosts to `-42.5%` with `D5`)* |

### 3. Proposed Upstream Fix Summary
1. **M2 (`_send_stream_data`)**: Wrap `data` in `memoryview(data)` with an integer cursor `offset` (`offset < len(view)`) instead of slicing `data = data[chunk_size:]`; inside a single flow window, feed `send_data(stream_id, view[offset : offset + chunk_size])` across consecutive available frames (e.g. up to the current window or a bounded batch like `256 KiB`) before flushing `_write_outgoing_data()` once (automatically mirrors to `_sync/http2.py` via `scripts/unasync`).
2. **M1 (Event-driven reader coordinator replacing FIFO `_read_lock` queueing)**: Maintain a per-stream waiter event map plus a dedicated flow-control (`stream_id=None`) waiter list for `_wait_for_outgoing_flow()` (`httpcore/_async/http2.py:500`) alongside a single active-reader flag (`_reader_active`). Before waiting, a stream checks `self._events[sid]` (and `_connection_terminated` / `_read_exception`) without blocking behind an active reader; if another task is already reading, it awaits its waiter event (mapping any wait timeout cleanly to `httpcore.ReadTimeout`, NOT `AsyncEvent.wait`'s hardcoded `PoolTimeout`). As soon as the active reader dispatches inbound frames, it wakes matching `self._events[sid]` stream waiters AND wakes flow-control (`stream_id=None`) waiters on `WindowUpdated` / `RemoteSettingsChanged` frames so neither fast reads nor concurrent uploads stall.
3. **C1 (Empty-write fast path)**: Always check `if self._write_exception is not None: raise self._write_exception` first, and inside `async with self._write_lock:` skip calling `await self._network_stream.write(...)` when `data_to_send` is empty (paired with C4 `fast_acquire=True` to remove lock-yield overhead without depending on private `h2._data_to_send` or risking early-return races while another task is still flushing queued bytes; any unlocked pre-check must be scoped strictly to post-`acknowledge_received_data` calls where the caller does not require prior writes to have flushed).
4. **C2 + C3 (Coupled `SETTINGS` & `READ_NUM_BYTES`)**: Set bounded `SettingCodes.INITIAL_WINDOW_SIZE` (removing the per-stream `increment_flow_control_window(..., stream_id=stream_id)` at `line 250`) and `SettingCodes.MAX_FRAME_SIZE: 65536` in `_send_connection_init()` **strictly paired** with BOTH `READ_NUM_BYTES = 256 * 1024` (`262,144 >= 65,545`) AND explicit `self._h2_state.max_inbound_frame_size = 65536` (do **not** rely on `update_settings()` alone — see C3 Risk below).
5. **C4 + C5 (`_synchronization.py` & mux coalescing)**: Extend the `try / except BaseException: await self.aclose()` block (`lines 106-115`) through `line 129` (or initialize `_max_streams_semaphore` directly with `initial_value=1, max_value=local_settings_max_streams` to eliminate the 99-`await` drain loop), move `self._sent_connection_init = True` (`line 117`) strictly **after** `line 129`, and only then guard `if not self._sent_connection_init:` before acquiring `_init_lock`; adopt `fast_acquire=True` (or native `asyncio` uncontended fast path while preserving Trio checkpoints) for internal `httpcore` locks/semaphores; optionally coalesce same-tick multiplexed `HEADERS` writes behind a single flush pass.

### 4. Risks & Compatibility Matrix
| Change | Risk / Edge Case | Required Mitigation |
|---|---|---|
| **C1 (Empty-write skip)** | `h2.connection.H2Connection` exposes no public `has_data_to_send()` API (`self._data_to_send` is private); moreover, skipping `_write_lock` before checking `_data_to_send` lets Task A return early while Task B is still flushing Task A's drained bytes (or about to fail with `WriteError`), masking write completion / `_write_exception`. | Always check `if self._write_exception is not None: raise self._write_exception` first, and drain/skip `if not data_to_send: return` **inside** `async with self._write_lock:` (relying on C4 `fast_acquire=True` for zero-yield uncontended acquires); if an unlocked pre-check is ever used on post-`acknowledge_received_data`, request a public `h2` `has_data_to_send` API and restrict it strictly to non-flushing ACK paths. |
| **M1 (Reader/waiter decoupling)** | (1) `_wait_for_outgoing_flow()` (`http2.py:500`) calls `_receive_events(request, stream_id=None)` waiting for `WindowUpdated`/`RemoteSettingsChanged`, which never enter `self._events[sid]` — missing a `stream_id=None` wakeup deadlocks concurrent uploads; (2) `AsyncEvent.wait(timeout)` (`_synchronization.py:142, 148, 291`) hardcodes raising `PoolTimeout` instead of `ReadTimeout`; (3) if the sole active reader is cancelled or times out, waiting sibling streams could deadlock without a replacement reader. | Maintain a separate `stream_id=None` waiter list signaled on `WindowUpdated`/`RemoteSettingsChanged` (or every read cycle); translate wait timeouts explicitly to `httpcore.ReadTimeout`; wrap the active reader loop in `try / finally:` that clears `_reader_active`, wakes all waiters on `_read_exception`/`_connection_terminated`, and promotes one remaining waiter to become the next active reader on cancellation or timeout. |
| **C2 (`INITIAL_WINDOW_SIZE`)** | Per RFC 9113 §6.5.2 & §6.9.1, `SETTINGS_INITIAL_WINDOW_SIZE` controls **only** per-stream windows (the connection-level window stays capped at `65,535 + 2**24 ≈ 16 MiB` via stream-0 `WINDOW_UPDATE` at `http2.py:217`). Setting per-stream `INITIAL_WINDOW_SIZE` as large as the connection window lets one slow/unconsumed stream exhaust the shared `16 MiB` connection window and starve sibling streams. | Cap `SETTINGS_INITIAL_WINDOW_SIZE` conservatively below the connection window (e.g. `1 MiB`–`4 MiB` per stream vs `16 MiB` connection window) so a single unconsumed stream cannot starve siblings while still eliminating per-stream `WINDOW_UPDATE` frames on small requests. |
| **C3 (`MAX_FRAME_SIZE` + `READ_NUM_BYTES`)** | (1) Live-reproduced **`h2==4.4.1` `FrameTooLargeError` crash traps**: passing `MAX_FRAME_SIZE: 65536` to `h2.settings.Settings(client=True, initial_values={...})` creates a 1-element deque (`h2/settings.py:153`), so `local_settings.acknowledge()` (`h2/settings.py:167`) returns `{}` and `H2Connection._local_settings_acked()` (`h2/connection.py:2003-2005`) leaves `self.max_inbound_frame_size == 16384`; **even calling `update_settings()` after `initiate_connection()` still crashes live with `FrameTooLargeError`** on coalesced `SETTINGS ACK + 64 KiB DATA` reads because `h2/connection.py:1516` copies `self.max_inbound_frame_size` into `self.incoming_buffer.max_frame_size` only once before iterating frames (not mid-loop after `_local_settings_acked()`). (2) Raising `MAX_FRAME_SIZE = 65536` without raising `READ_NUM_BYTES >= 65,545` splits every `64 KiB` frame across 2 reads. | Set `self._h2_state.max_inbound_frame_size = 65536` explicitly alongside `Settings(initial_values=...)` (required — do not rely on `update_settings()` alone unless `h2/connection.py:2005` is also patched to refresh `incoming_buffer.max_frame_size`), and land `SETTINGS_MAX_FRAME_SIZE = 65536` and `READ_NUM_BYTES = 262144` atomically in the same commit with a unit assertion `READ_NUM_BYTES >= MAX_FRAME_SIZE + 9`. |
| **C4 (`_init_lock` double-check) & C5 (Fast locks / write coalescing)** | In `httpcore/_async/http2.py:106-129` and `_sync/http2.py:106-129`, `self._sent_connection_init = True` executes at `line 117` **before** `_max_streams_semaphore` is created (`line 126`) and drained across 99 `await` yields (`lines 128-129`), and the `try / except BaseException: await self.aclose()` guard ends at `line 115`. Guarding `_init_lock` without reordering lets concurrent async tasks steal semaphore permits (deadlocking the initializer inside `_init_lock`) and crashes multithreaded sync callers with `AttributeError`; cancelling mid-drain with `_sent_connection_init == False` would let the next caller re-send the HTTP/2 preface. Trio also requires explicit cancellation checkpoints. | Extend the `try / except BaseException: await self.aclose()` block through `line 129` (or initialize the semaphore directly with `initial_value=1, max_value=local_settings_max_streams`) and move `self._sent_connection_init = True` strictly **after** `line 129` before adding the fast-path check; keep Trio on Trio-native checkpointing (`trio.lowlevel.checkpoint_if_cancelled` / `trio.Lock`); coalesce writes only when multiple streams are active (zero extra tick on single-stream requests). |

### 5. Verification Status
- **Scope**: **Verified standalone `scripts/unasync`-identical lab patch + full correctness suite landed** ([`benchmarks/lab/patches/httpcore_h2_upload_and_hol.patch`](benchmarks/lab/patches/httpcore_h2_upload_and_hol.patch) & [`tests/lab/test_httpcore_h2_patch.py`](tests/lab/test_httpcore_h2_patch.py); composes cleanly with `D3` `httpcore_o1_connection_pool.patch`; zero `venv/` edits).
- **Evidence Basis**:
  - Dedicated isolated verification suite (`8/8` passed, `711/711` stmts + `98/98` branches = **100.0%** coverage, `ruff` + `mypy --strict` clean, `VERDICT: APPROVE`): verifies M2 `memoryview` windowed upload (`4.02x` fewer writes on 2 MiB, `3.71x` on 1 MiB Sync), C1 zero empty writes (`0` vs stock `>0`), C2 zero per-stream `WINDOW_UPDATE`, C3 coalesced `SETTINGS ACK + 65,536 B DATA` (`FrameTooLargeError` regression guard) + 5 MiB window replenishment, C4 init-failure cleanup (Async & Sync), and M1 non-HoL reader coordinator across `asyncio`, `trio`, and multithreaded Sync (including `_flow_epoch` multi-uploader baton handoff, `RST_STREAM` on flow-blocked upload via `_check_stream_reset`, atomic `_events` commit under `_read_coord_lock`, per-stream `ReadTimeout` isolation, active-reader cancel promotion, and graceful `GOAWAY` draining).
  - Full `httpx` + `tests/lab` offline suite on isolated D4-patched `httpcore 1.0.9` copy: **`2,548 passed, 0 failed, 1 skipped`** (plus stock `2,556 passed, 0 failed, 1 skipped`, `SHA256 venv` unchanged).
  - Section 2 paired throughput/tail measurements collected on local `127.0.0.1:0` TLS 1.3 + HTTP/2 loopback sockets (`httpcore==1.0.9`, `h2==4.4.1`, `OpenSSL 3.5.7`).

---

## D5. [HIGH · Performance | Target Upstream Repos: `python-hyper/h2` & `python-hyper/hyperframe`] Eliminate Eager `repr(frame)` & O(N) `binascii.hexlify` on Every HTTP/2 `DataFrame`

- **Target Upstream Projects**:
  - Primary: `python-hyper/h2` (audited & verified against `h2==4.4.1`; upstream repo layout `src/h2/connection.py`, installed package `h2/connection.py`)
  - Companion: `python-hyper/hyperframe` (audited & verified against `hyperframe==6.1.0`; upstream repo layout `src/hyperframe/frame.py`, installed package `hyperframe/frame.py`)
- **Ready-to-Apply Lab Patches** *(apply cleanly with `git apply --whitespace=error --check` against installed package copies, or `git apply --directory=src` against upstream `src/`-layout repos; zero edits to `venv/` or upstream pushes)*:
  - [`benchmarks/lab/patches/h2_lazy_trace_logging.patch`](benchmarks/lab/patches/h2_lazy_trace_logging.patch) (1-line fix in `h2/connection.py:1543`)
  - [`benchmarks/lab/patches/hyperframe_bounded_dataframe_repr.patch`](benchmarks/lab/patches/hyperframe_bounded_dataframe_repr.patch) (`-4/+3` O(1) fix in `hyperframe/frame.py:913-919`)
- **Verification Test Suite**: [`tests/lab/test_h2_and_hyperframe_patches.py`](tests/lab/test_h2_and_hyperframe_patches.py) (`100.0%` statement + branch coverage, `ruff` + `mypy --strict` clean)

### 1. Problem & Root Cause (`h2==4.4.1` + `hyperframe==6.1.0`)
During HTTP/2 response streaming, pure-Python `h2` / `hyperframe` consumed **`34–43%`** of client CPU. Function-level profiling exposed an astonishing hot-path waste on **every single inbound HTTP/2 frame** even when logging is completely disabled (`DummyLogger`, the default in `H2Configuration` and `httpcore`):
1. **Eager `repr(frame)` before `DummyLogger.trace()` no-op (`h2/connection.py:1543`)**:
   ```python
   # h2/connection.py:1543 (ONLY eager repr() in any logger call across all of h2!)
   self.config.logger.trace("Received frame: %s", repr(frame))
   ```
   Python evaluates `repr(frame)` **before** calling `DummyLogger.trace(*vargs, **kwargs)` (a no-op!) or `OutputLogger.trace()` (which checks `if self.trace_level:` before formatting). This directly contradicts:
   - **`h2/connection.py:1510-1512`** just 33 lines above in the exact same file, which already passes lazy `"%r"`:
     ```python
     self.config.logger.trace(
         "Process received data on connection. Received data: %r", data,
     )
     ```
   - **`h2/events.py:668-670`**, whose docstring explicitly warns:
     > *"This function [`binascii.hexlify`] is relatively expensive, so it should not be called on the mainline of the code. It's safe to use in things like object repr methods though."*
2. **Unbounded O(N) `binascii.hexlify(data)` truncated to 20 hex chars (`hyperframe/frame.py:913-919`)**:
   Because `DataFrame` inherits `Frame.__repr__` (`hyperframe/frame.py:78-86`), every `repr(DataFrame)` calls `Frame._body_repr()` → `_raw_data_repr(self.serialize_body())`:
   ```python
   def _raw_data_repr(data: bytes | None) -> str:
       if not data:
           return "None"
       r = binascii.hexlify(data).decode("ascii")
       if len(r) > 20:
           r = r[:20] + "..."
       return "<hex:" + r + ">"
   ```
   `_raw_data_repr()` hex-encodes and ASCII-decodes the **entire `16 KiB` (or `64 KiB` / `1 MiB`) payload** — allocating `4×` payload size in temporary `bytes` + `str` objects — **only to immediately discard everything after the first 20 hex characters (`10` bytes)!** On a `2 MiB` HTTP/2 download (`128 × 16 KiB` `DataFrame`s), `h2` + `hyperframe` eagerly hex-encodes all `2 MiB` (`8 MiB` of transient allocations) solely to pass the resulting string to `DummyLogger.trace()`, which throws it away.

### 2. Verified Warm 7-Round Paired TLS 1.3 HTTP/2 `2 MiB` Streaming Evidence
| Benchmark Setup (7 Warm Paired Rounds, TLS 1.3 + HTTP/2, `2 MiB` Stream) | Stock (`h2` + `hyperframe`) | Patched | Delta / Speedup | Patch Tested / Notes |
|---|---:|---:|---:|---|
| **`16 KiB`-capped preframed loopback server** (`asyncio` backend) | `22,381 us` | **`19,278 us`** | **`-13.9%` (`1.16x` faster)** | `h2` lazy-trace patch alone *(boosts `D4 + D5` from `-16.2% → -26.1%` on `16 KiB` servers and `-35.2% → -42.5%` on `64 KiB` servers)* |
| **Loopback `_TlsBenchServer` (`bench_h2_tls_loopback.py`, `default` backend)** | `31,296 us` (`63.9 MB/s`) | **`27,539 us` (`72.6 MB/s`)** | **`-12.0%` (`1.14x` faster)** | `h2` lazy-trace patch alone (zero edits to `httpx` or `httpcore`) |
| **Loopback `_TlsBenchServer` (`bench_h2_tls_loopback.py`, opt-in `asyncio` backend)** | `23,868 us` (`83.8 MB/s`) | **`22,379 us` (`89.4 MB/s`)** | **`-6.2%` (`1.07x` faster)** | `hyperframe` O(1) `_raw_data_repr` patch alone (eliminates full-frame `hexlify` even if `repr(frame)` is called or tracing is enabled) |

### 3. Exact Proposed Upstream Fixes
1. **`python-hyper/h2` (`benchmarks/lab/patches/h2_lazy_trace_logging.patch`, `-1/+1` line)**:
   ```diff
   --- a/h2/connection.py
   +++ b/h2/connection.py
   @@ -1540,7 +1540,7 @@ class H2Connection:
               Removed from the public API.
            """
            events: list[Event]
   -        self.config.logger.trace("Received frame: %s", repr(frame))
   +        self.config.logger.trace("Received frame: %r", frame)
            try:
                # I don't love using __class__ here, maybe reconsider it.
                frames, events = self._frame_dispatch_table[frame.__class__](frame)
   ```
2. **`python-hyper/hyperframe` (`benchmarks/lab/patches/hyperframe_bounded_dataframe_repr.patch`, `-4/+3` lines)**:
   ```diff
   --- a/hyperframe/frame.py
   +++ b/hyperframe/frame.py
   @@ -913,10 +913,9 @@ class ExtensionFrame(Frame):
    def _raw_data_repr(data: bytes | None) -> str:
        if not data:
            return "None"
   -    r = binascii.hexlify(data).decode("ascii")
   -    if len(r) > 20:
   -        r = r[:20] + "..."
   -    return "<hex:" + r + ">"
   +    if len(data) > 10:
   +        return "<hex:" + binascii.hexlify(data[:10]).decode("ascii") + "...>"
   +    return "<hex:" + binascii.hexlify(data).decode("ascii") + ">"


    _FRAME_CLASSES: list[type[Frame]] = [
   ```
   *(Note: Fixing `_raw_data_repr` centrally accelerates all 5 callers in `hyperframe/frame.py` — `DataFrame` via `Frame._body_repr`, `HeadersFrame`, `PushPromiseFrame`, `ContinuationFrame`, and `ExtensionFrame` — while preserving exact padded `DataFrame` `serialize_body()` formatting. As a minor optional follow-up for `hyperframe` maintainers, `DataFrame.serialize_body()` could also return `self.data` directly when unpadded to skip its `b"".join` copy during `repr(DataFrame)`.)*

### 4. Risks & Compatibility
- **Output parity (100% identical)**: Because Python's `"%r" % (frame,)` invokes `repr(frame)` identically to `"%s" % (repr(frame),)`, log output for `OutputLogger(trace_level=True)`, `logging.Logger`-style custom loggers, and direct `repr(frame)` calls is **100% byte-for-byte identical** across all frame types (`DataFrame` unpadded/padded, `HeadersFrame`, `SettingsFrame`, `ContinuationFrame`, `ExtensionFrame`, etc.) and all payload lengths (`None`, `0`, `1..10`, `11+`, `16 KiB`, `64 KiB`, `1 MiB`).
- **Subtle third-party test-mock caveat**: The only conceivable compatibility edge case is a custom third-party `logger.trace(fmt, *args)` mock in downstream unit tests that inspects raw `args[0]` and asserts `isinstance(args[0], str)` rather than formatting `fmt % args` or accepting `hyperframe.frame.Frame` objects. This is easy to document in `h2`'s release notes and is already inconsistent with `h2/connection.py:1510`, which passes raw `bytes`/`Buffer` to `logger.trace("... %r", data)`, and `h2/stream.py`, which passes `H2Stream` objects to `"%r"`.

### 5. Verification (`tests/lab/test_h2_and_hyperframe_patches.py`)
- Verified cleanly with `ruff format --diff`, `ruff check`, `mypy --strict`, and `100.0%` statement + branch coverage (`216/216` statements, `8/8` branches):
  1. Both patches pass `git apply --whitespace=error --check`, `git apply`, and reverse `git apply -R --check` on isolated `tmp_path` copies of `h2/connection.py` and `hyperframe/frame.py` (SHA-256 verified zero mutation to `venv/`).
  2. Real `H2Connection` frame exchange verifies `DataFrame.__repr__` is called **`0` times** under both default `DummyLogger()` and `OutputLogger(trace_level=False)` (vs once per `DataFrame` on stock `h2`), while `OutputLogger(file=buf, trace_level=True)` and custom lazy loggers produce **100% byte-for-byte identical** output to stock `h2`.
  3. Patched `hyperframe._raw_data_repr` matches stock output byte-for-byte across `None`, `b""`, `b"\x00"`, every length `1..12`, `16 KiB`, `64 KiB`, padded & unpadded `DataFrame`, `HeadersFrame`, `ContinuationFrame`, `PushPromiseFrame`, and `ExtensionFrame`, while provably passing at most **`10` bytes** to `binascii.hexlify()` even on a `1 MiB` payload.


