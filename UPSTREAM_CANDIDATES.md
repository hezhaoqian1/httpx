# HTTPX Upstream PR Candidates

Curated list of self-contained, 100%-covered, backwards-compatible security and reliability fixes developed and red-team-verified on branch `ai-lab/httpx-hardening` (based on `encode/httpx@e347fb5`, v0.29.0) that are ready for direct upstream submission to `encode/httpx`.

---

## Candidate 1: Harden Cross-Origin `Proxy-Authorization`, URL/IPv6/IDNA Parsing & Windows Multipart Check
- **Lab Commit**: `17ee981` | **Files**: `httpx/_client.py`, `httpx/_urlparse.py`, `httpx/_urls.py`, `httpx/_multipart.py` | **Coverage**: 100.0%
- **Problems**:
  1. **Cross-origin & HTTP→HTTPS `Proxy-Authorization` leak (`httpx/_client.py:552-564`)**: `_redirect_headers()` stripped `Authorization` on cross-origin redirects but never stripped `Proxy-Authorization`. Even on same-host HTTP→HTTPS upgrades, `Proxy-Authorization` could enter a `CONNECT` tunnel and reach the origin server.
  2. **Uncaught `InvalidURL` / `UnicodeEncodeError` / `idna.IDNAError` from remote `Location` headers (`httpx/_client.py:523-543`)**: `try ... except InvalidURL` only wrapped `URL(location)`, leaving `copy_with(host=...)`, `request.url.join(url)`, and fragment copying unguarded (`Location: http:relative` leaked `InvalidURL`; `Location: https://xn--/` leaked `idna.IDNAError`; `Location: https://[::1%ü]/` leaked `UnicodeEncodeError`).
  3. **IPv6 & Authority parsing bypasses (`httpx/_urlparse.py:125-150, 241-252, 314-316, 374-445`)**:
     - `AUTHORITY_REGEX` (`:?(?P<port>.*)?` + `host` allowing `[` / `]`) silently parsed `http://[::1]8080` as `:8080`, backtracked `http://[abc]8080` / `http://[foo]bar:80` into `%5B`/`%5D`, and `COMPONENT_REGEX["host"]` accepted `copy_with(host="foo]bar")`.
     - Python 3.9+ `ipaddress.IPv6Address("::1%ü")` and `"::1%foo bar"` accepted zone IDs with non-ASCII chars or spaces, injecting raw spaces into `Host` headers and crashing `.encode("ascii")`.
     - `copy_with(netloc=b"[::1]:8080")` failed because `netloc.partition(":")` split on the first IPv6 colon.
     - Uppercase scheme (`URL("HTTPS://example.com:443")`) failed to normalize default ports because `normalize_port(port, scheme)` received un-lowercased `scheme`; `normalize_port` accepted `-1`, `+80`, `8_0`, whitespace, and Unicode digits.
     - Multi-label IDNA hostnames (`www.中国.icom.museum`) were not decoded by `URL.host` (checked only `startswith("xn--")`); invalid ASCII punycode (`xn--`) bypassed `encode_host` and crashed on `.host`.
  4. **Windows text-mode `TemporaryFile` bypass (`httpx/_multipart.py:162-167`)**: `tempfile.TemporaryFile(mode="w")` returns `_TemporaryFileWrapper` wrapping `io.TextIOWrapper` on Windows, failing `isinstance(fileobj, io.TextIOBase)` and failing upstream `test_multipart_encode_files_raises_exception_with_text_mode_file`.
- **Minimal Reproducers**:
  ```python
  import tempfile, httpx
  # 1. Proxy-Authorization survives cross-origin / HTTP->HTTPS redirect
  # 2. Uppercase scheme default port not normalized
  assert httpx.URL("HTTPS://example.com:443").port == 443  # bug (should be None)
  # 3. IPv6 zone-ID injects space / crashes ascii encoding
  httpx.URL("https://[::1%foo bar]/").netloc  # bug: b"[::1%foo bar]"
  httpx.URL("https://[::1%ü]/").raw_host      # bug: UnicodeEncodeError
  # 4. Bracket backtracking & IPv6 netloc copy_with
  httpx.URL("http://[abc]8080")               # bug: URL('http://%5Babc%5D8080')
  httpx.URL("https://example.com").copy_with(netloc=b"[::1]:8080")  # bug: InvalidURL
  # 5. Windows text-mode TemporaryFile bypass
  with tempfile.TemporaryFile(mode="w") as f:
      httpx.Request("POST", "https://example.com", files={"f": ("a.txt", f)})  # bug on Windows
  ```
- **Fix Summary**: Strip `Proxy-Authorization` unconditionally on `not _same_origin` (including HTTP→HTTPS upgrades); compare canonical `raw_host` with empty-host guard; wrap full `_redirect_url` resolution in `try/except InvalidURL`; tighten `AUTHORITY_REGEX` & `COMPONENT_REGEX["host"]` against stray brackets and replace `assert` with `InvalidURL`; reject `%` in IPv6 literals and lowercase IPv6 hex; properly split bracketed IPv6 `netloc`; pass `parsed_scheme` to `normalize_port` and require unsigned ASCII digits; validate & decode multi-label `xn--` labels while preserving WHATWG IDNA-2003 `xn--n3h` with empty/overlong label guards; check `getattr(fileobj, "file", None)` for `io.TextIOBase`.
- **Compatibility Notes**: **100% backwards compatible** with all upstream tests (including `tests/models/test_whatwg.py` 563/563, `tests/test_exceptions.py:43` `port=123456`, and `tests/models/test_url.py` dotted IPv4-mapped IPv6 `::ffff:192.168.0.1`). Zero new public symbols or dependencies.

---

## Candidate 2: Harden `DigestAuth` Against Cross-Origin Leaks, Redirect Hijacking, Header Injection & State Poisoning
- **Lab Commit**: `fc97ce2` | **Files**: `httpx/_auth.py`, `httpx/_utils.py` | **Coverage**: 100.0% (`_auth.py` 310/310)
- **Problems**:
  1. **Cross-origin / scheme-downgrade credential leak (`httpx/_auth.py:190-198`)**: `_last_challenge` had no origin binding. Reusing a `DigestAuth` instance after authenticating to `https://trusted.test` preemptively sent `Authorization: Digest` to `https://evil.test` or `http://trusted.test`.
  2. **Cross-origin redirect 401 hijack (`httpx/_auth.py:199-222`)**: Following a cross-origin redirect to an attacker returning `401 WWW-Authenticate: Digest` caused `DigestAuth` to compute a response with attacker-chosen algorithm/nonce and poison `_last_challenge`. On same-origin `302 -> 401`, Digest retried the pre-redirect URL with a mismatched `uri`.
  3. **Header injection, uncaught crashes & permanent state poisoning (`httpx/_auth.py:214-327`, `httpx/_utils.py:91-92`)**:
     - `_get_header_value` interpolated quoted fields without escaping `\`/`"` or rejecting control/non-ASCII bytes (`UnicodeEncodeError` in `Headers.__setitem__`, plus permanent state poisoning because `_last_challenge` was mutated before header assignment and algorithm/qop validation).
     - Malformed challenges raised uncaught `ValueError` (`Digest bad`), `IndexError` (`Digest realm=` in `unquote("")`), or `KeyError` (`algorithm=UNKNOWN`) instead of `httpx.ProtocolError`.
     - Parser was case-sensitive on auth-param keys, failed on multi-scheme headers (`Basic ..., Digest ...`), empty RFC 9110 list elements (`, Digest ...`), and trailing `token68` challenges (`Bearer /abc==`).
     - 401 `Set-Cookie` handling silently dropped new cookies when a `Cookie` header already existed (or risked clobbering duplicate-name cookies).
- **Minimal Reproducers**:
  ```python
  import httpx
  auth = httpx.DigestAuth("alice", "secret")
  # 1. Cross-origin preemptive leak after authenticating to https://trusted.test -> https://evil.test
  # 2. Malformed challenge crashes instead of ProtocolError:
  #    WWW-Authenticate: Digest realm=             -> IndexError
  #    WWW-Authenticate: Digest garbage            -> ValueError
  #    WWW-Authenticate: Digest realm="r", nonce="n", algorithm=UNKNOWN -> KeyError + poisons auth
  #    WWW-Authenticate: Digest realm="caf\xc3\xa9", nonce="n"          -> UnicodeEncodeError + poisons auth
  # 3. Quote breakout injection:
  #    WWW-Authenticate: Digest realm="r", nonce="n", opaque="x\", username=\"admin"
  ```
- **Fix Summary**: Bind cached challenges to canonical `(scheme, raw_host, port_or_default)` origin; refuse cross-origin redirect 401 challenges and align same-origin redirect retry target; replace naive `parse_http_list`/`split("=")` with a linear O(N) RFC 9110 §11.6.1 challenge parser (case-insensitive keys, multi-scheme, empty list elements, `token68`, quoted-pair unescaping); reject control/non-ASCII bytes (`<0x20 or >=0x7F`) in emitted header fields (keeping UTF-8 passwords supported) and commit cached challenge state only after building and setting `Authorization`; escape `\` and `"` per RFC 9110 §5.6.4 (without escaping `/`); merge 401 `Set-Cookie` preserving untouched duplicate-name cookies and scoping via `CookieJar`; guard `unquote` for `len(value) >= 2`.
- **Compatibility Notes**: **100% backwards compatible** with all upstream `tests/test_auth.py` and `tests/client/test_auth.py` assertions (RFC 2069 & RFC 7616 vectors, exact quoting of `algorithm`/`qop`/`nc`, `_get_client_nonce` monkeypatch signature, 16-char `cnonce`, `qop="auth-int"` → `NotImplementedError`, `requires_request_body = False`).

---

## Candidate 3: Prevent Multipart MIME Part Header CRLF Injection, Boundary Desync & Caller Dict Mutation
- **Lab Commit**: `2edee08` | **Files**: `httpx/_multipart.py` | **Coverage**: 100.0% (`_multipart.py` 178/178)
- **Problems**:
  1. **Body-level MIME header CRLF injection & boundary smuggling (`httpx/_multipart.py:195-199, 238-241`)**: `FileField` interpolated 3rd-tuple `content_type` and 4th-tuple custom `headers` directly into `\r\n{name}: {value}` without validation. Because multipart payloads live inside the HTTP body, `h11`/`httpcore` cannot intercept CRLF injection or fake `--boundary` field smuggling.
  2. **Boundary parameter injection & client/server desync (`httpx/_multipart.py:56-67, 235-241`)**: Explicit or parsed `boundary` allowed `;`, whitespace, `"`, `\`, C0/DEL controls, non-ASCII bytes, and empty `b""` (e.g. `boundary=abc; injected=1` or unclosed `boundary="abc`), causing `Content-Type` header parameter injection or body/header boundary mismatch. Media-type matching was case-sensitive and matched prefixes like `multipart/form-data-extra`.
  3. **Caller `Mapping` mutation, substring `Content-Type` bug & `# type: ignore` (`httpx/_multipart.py:143, 151-156`)**: 4-tuple `headers` was mutated in place (`TypeError` on `MappingProxyType`, silent mutation of caller `dict`); `"content-type" in key.lower()` misclassified `"X-Original-Content-Type"`; invalid tuple lengths fell through with `# type: ignore`.
- **Minimal Reproducers**:
  ```python
  import types, httpx
  # 1. Body-level MIME CRLF / field smuggling (bypasses h11!)
  req = httpx.Request("POST", "https://example.com", files={"f": ("a.txt", b"x", "text/plain\r\nX-Injected: 1")})
  assert b"\r\nX-Injected: 1\r\n" in req.read()
  # 2. Boundary parameter injection / desync
  httpx.Request("POST", "https://example.com", headers={"Content-Type": "multipart/form-data; boundary=abc; evil=1"}, files={"f": b"x"})
  # 3. Caller MappingProxyType crash / dict mutation & substring Content-Type bug
  httpx.Request("POST", "https://example.com", files={"f": ("a.txt", b"x", "text/plain", types.MappingProxyType({"Expires": "0"}))})
  ```
- **Fix Summary**: Validate MIME part header names with RFC 9110 §5.1 token regex (`fullmatch`) and values per RFC 9110 §5.5 (forbidding C0 controls except `\t` and DEL); validate explicit/parsed boundaries against empty, `<=0x20`, `>=0x7F`, `;`, `"`, `\`; parse `multipart/form-data` media type case-insensitively with exact media-type check and OWS-only (`b" \t"`) stripping; copy caller `headers` via `dict(raw_headers)`, match exact `key.lower() == "content-type"`, validate 2/3/4-tuple lengths explicitly (eliminating `# type: ignore`).
- **Compatibility Notes**: **100% backwards compatible** with all upstream `tests/test_multipart.py` and `tests/test_content.py` (preserves `_HTML5_FORM_ENCODING_REPLACEMENTS` unescaped `\x1b`, valid `boundary=+++`, exact part header order `Expires` before `Content-Type`, 4th-tuple `Content-Type` precedence, and `str` file contents).

---

---

## Candidate 4: Eliminate Sync/Async Stream, Mount & Auth-Generator Leaks with Bounded Cancellation Shielding + Protocol Parity Fixes
- **Lab Commit**: `4e506ad` | **Files**: `httpx/_client.py`, `httpx/_models.py`, `httpx/_auth.py`, `httpx/_transports/default.py`, `httpx/_decoders.py` | **Coverage**: 100.0% on all added lines + `test_pr7_leaks_and_parity.py` (663/663) + `test_pr7_cancel_and_pool_soak.py` (393/393)
- **Problems**:
  1. **Response iterator & mid-stream error/cancel leaks (`httpx/_models.py:896-1067`)**: `Response.iter_raw`/`aiter_raw` called `close()`/`aclose()` only after normal loop completion (no `try/finally`), and `iter_bytes`/`aiter_bytes`/`iter_text`/`aiter_text`/`iter_lines`/`aiter_lines` never closed inner raw generators on `DecodingError`, `ReadError`, cancellation, or early `break` — holding `httpcore` connections checked out of the pool until GC.
  2. **Unshielded level-triggered `trio.Cancelled` teardown abort (`httpx/_models.py:1077-1080`, `httpx/_client.py:2033-2089`)**: Under Trio / `anyio.CancelScope`, unshielded `await self.stream.aclose()` and `AsyncClient` teardown `aclose()`/`__aexit__` aborted at the first async checkpoint while marking `response.is_closed = True` and leaking mounted transports. Conversely, unbounded `CancelScope(shield=True)` risks hanging forever if a stuck close blocks indefinitely.
  3. **Client lifecycle & post-transport leaks (`httpx/_client.py:936-1050, 1279-1343, 1683-1796, 2026-2090`; `httpx/_auth.py:254-296`)**:
     - `_send_single_request` leaked the response stream if `extract_cookies()` or `logger.info()` raised.
     - `_send_handling_auth` leaked the returned `response` if `auth_flow.close()`/`aclose()` raised or was cancelled in the return window.
     - `Client.__enter__`/`AsyncClient.__aenter__` leaked already-entered transports on partial mount failure; `close()`/`aclose()`/`__exit__`/`__aexit__` stopped closing remaining mounts after the first exception.
     - `Auth.sync_auth_flow`/`async_auth_flow` did not deterministically call `flow.close()` on error/early exit.
  4. **Auth/Redirect `max_redirects` & `history` coupling, Transport `close()` exception mapping, `DeflateDecoder`, `chunk_size <= 0`**:
     - `Client(max_redirects=0, auth=DigestAuth(...))` raised `TooManyRedirects` on 0 redirects (`401 -> 200`); `302 -> 401 -> 200` dropped the `302` from `response.history`.
     - `HTTPTransport.close()`, `AsyncHTTPTransport.aclose()`, `ResponseStream.close()`, and `AsyncResponseStream.aclose()` leaked raw `httpcore` exceptions instead of mapping via `map_httpcore_exceptions()`.
     - `DeflateDecoder` failed on valid raw-deflate streams starting with `b""` or a 1-byte chunk; `chunk_size <= 0` silently dropped streaming response bodies or yielded corrupted slices.
- **Minimal Reproducers**:
  ```python
  import zlib, httpx
  # 1. Corrupt gzip DecodingError leaks stream on aread() / read()
  # 2. Trio CancelScope mid-stream cancel aborts unshielded stream.aclose() / mount.__aexit__()
  # 3. Client(max_redirects=0, auth=httpx.DigestAuth("u", "p")) raises TooManyRedirects on 401->200
  # 4. DeflateDecoder fails on leading b"" or 1-byte chunk before raw-deflate payload
  comp = zlib.compressobj(level=6, wbits=-zlib.MAX_WBITS)
  raw = comp.compress(b"hello world " * 20) + comp.flush()
  d = httpx._decoders.DeflateDecoder(); d.decode(b""); d.decode(raw)  # bug: DecodingError
  # 5. Streamed Response.iter_bytes(chunk_size=-1) silently drops 100% of body
  ```
- **Fix Summary**: Added lazy bounded `_shield_cancellation()` (`anyio.move_on_after(_SHIELDED_CLOSE_TIMEOUT, shield=True)`, default `1.0s`) protecting `Response.aclose()` and `AsyncClient` teardown without ever hanging cancellation on stuck closes; wrapped `iter_raw`/`aiter_raw` in `try/finally` and inner iterators in `_closing_iter`/`_aclosing_iter`; closed streams on `_send_single_request` and `_send_handling_auth` return-window errors; added LIFO rollback in `__enter__`/`__aenter__` and resilient close-all in `close`/`aclose`/`__exit__`/`__aexit__`; added `try/finally: flow.close()` in `Auth`; counted only `has_redirect_location` entries against `max_redirects` and appended `history` in place; wrapped all 4 transport/stream `close`/`aclose` methods with `map_httpcore_exceptions()`; buffered 1-byte initial chunks in `DeflateDecoder` and validated `chunk_size > 0`. Verified via a 6,000-request real loopback `h11` socket pool soak (`Limits(max_connections=2)`) + stuck-server cancel dirty-connection-discard tests across Sync, `asyncio`, and `trio`.
- **Compatibility Notes**: **100% backwards compatible** across all upstream tests (`497 passed` targeted suite, plain `asyncio.run`, `anyio(asyncio)`, and `trio`; preserves lazy `anyio` and `httpcore` imports, mock transports returning `None` from `__enter__`/`__aenter__`, empty `b""` response yielding `[]` with `chunk_size=None`, and exact event ordering).

---

*Upcoming candidates to append once red-team `APPROVE`d and committed:*
- **Candidate 5 (In Progress — PR-4)**: `URLPattern` & `NO_PROXY` wildcard priority fix, explicit default port preservation, `host:port` `NO_PROXY` hardening, IPv4/IPv6 CIDR matching, and bracketed IPv6 support.
- **Candidate 6 (Queued — PR-5)**: URL password scrubbing in INFO logs, `Request.__repr__`, and `Response.raise_for_status()`.
- **Candidate 7 (In Progress — PR-8)**: `ASGITransport` early-return shielded request stream cleanup, `Response.encoding` callable `default_encoding` fix, `stream()` `cookies` deprecation parity, and `Headers` encoding/type safety.
