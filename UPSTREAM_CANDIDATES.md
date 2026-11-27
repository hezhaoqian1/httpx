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

> **Important**: The two performance bottlenecks below live in HTTPX's downstream I/O stack (`encode/httpcore` and `agronholm/anyio`), NOT in `encode/httpx` alone. They were diagnosed with full-stack `cProfile` + exact per-chunk suspension instrumentation on local `127.0.0.1:0` loopback sockets and validated via a local prototype (zero upstream pushes; documented here strictly as upstream issue/PR proposals).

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


