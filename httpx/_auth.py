from __future__ import annotations

import hashlib
import inspect
import ipaddress
import os
import re
import threading
import time
import typing
from base64 import b64encode
from http.cookiejar import Cookie
from urllib.parse import quote_from_bytes

import idna

from ._exceptions import ProtocolError
from ._models import (
    _ASCII_COMPATIBLE_ENCODINGS,
    Cookies,
    Headers,
    Request,
    Response,
    _is_valid_cookie_domain,
    _StrictCookieJar,
    _StrictCookiePolicy,
)
from ._utils import canonical_host, to_bytes, to_str, unquote

if typing.TYPE_CHECKING:  # pragma: no cover
    from hashlib import _Hash

    from ._urls import URL


__all__ = ["Auth", "BasicAuth", "DigestAuth", "FunctionAuth", "NetRCAuth"]

_DEFAULT_PORTS = {"ftp": 21, "http": 80, "https": 443, "ws": 80, "wss": 443}
_TOKEN_RE = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")
_TOKEN68_RE = re.compile(r"[0-9A-Za-z\-._~+/]+=*")
_QUOTED_PAIR_RE = re.compile(r"\\(.)", re.DOTALL)
_RFC8187_ATTR_SAFE = b"!#$&+-.^_`|~"


def _validate_sync_auth_flow(
    flow: object, method_name: str
) -> typing.Generator[Request, Response, None]:
    if inspect.iscoroutine(flow):
        flow.close()
        raise TypeError(
            f"Auth.{method_name}() must return a generator, not a coroutine."
        )
    if not callable(getattr(flow, "__next__", None)) or not callable(
        getattr(flow, "send", None)
    ):
        raise TypeError(
            f"Auth.{method_name}() must return a generator, got {type(flow).__name__}."
        )
    return typing.cast(typing.Generator[Request, Response, None], flow)


def _validate_async_auth_flow(
    flow: object,
) -> typing.AsyncGenerator[Request, Response]:
    if inspect.iscoroutine(flow):
        flow.close()
        raise TypeError(
            "Auth.async_auth_flow() must return an async generator, not a coroutine."
        )
    if not callable(getattr(flow, "__anext__", None)) or not callable(
        getattr(flow, "asend", None)
    ):
        raise TypeError(
            "Auth.async_auth_flow() must return an async generator, "
            f"got {type(flow).__name__}."
        )
    return typing.cast(typing.AsyncGenerator[Request, Response], flow)


def _is_async_only_auth(auth: Auth) -> bool:
    return (
        getattr(auth.auth_flow, "__func__", None) is Auth.auth_flow
        and getattr(auth.async_auth_flow, "__func__", None) is not Auth.async_auth_flow
    )


def _is_sync_only_auth(auth: Auth) -> bool:
    return (
        getattr(auth.auth_flow, "__func__", None) is Auth.auth_flow
        and getattr(auth.sync_auth_flow, "__func__", None) is not Auth.sync_auth_flow
    )


def _url_origin(url: URL) -> tuple[str, bytes, int | None]:
    port = url.port if url.port is not None else _DEFAULT_PORTS.get(url.scheme)
    return (url.scheme, canonical_host(url.raw_host), port)


def _has_control_bytes(value: bytes) -> bool:
    return any(byte < 0x20 or byte == 0x7F for byte in value)


def _has_invalid_header_bytes(value: bytes) -> bool:
    return any(byte < 0x20 or byte >= 0x7F for byte in value)


def _resolve_digest_target(request: Request) -> bytes:
    target = request.extensions.get("target")
    if target is None:
        return request.url.raw_path
    if isinstance(target, bytes):
        path = target
    elif isinstance(target, str):
        try:
            path = target.encode("ascii")
        except UnicodeEncodeError as exc:
            raise ProtocolError(
                "Invalid character in Digest auth field", request=request
            ) from exc
    else:
        raise ProtocolError("Invalid character in Digest auth field", request=request)
    if not path or any(
        byte <= 0x20 or byte >= 0x7F or byte in (0x22, 0x5C) for byte in path
    ):
        raise ProtocolError("Invalid character in Digest auth field", request=request)
    return path


def _skip_ws(text: str, pos: int) -> int:
    while pos < len(text) and text[pos] in (" ", "\t"):
        pos += 1
    return pos


def _parse_quoted_string(text: str, pos: int) -> tuple[str, int]:
    """
    Parse an RFC 9110 quoted-string starting at `text[pos] == '"'`.
    Returns `(unescaped_value, next_pos)` or raises `ValueError` if unterminated.
    """
    start = pos
    pos += 1
    n = len(text)
    while pos < n:
        ch = text[pos]
        if ch == "\\":
            pos += 2
        elif ch == '"':
            raw = unquote(text[start : pos + 1])
            return _QUOTED_PAIR_RE.sub(r"\1", raw) if "\\" in raw else raw, pos + 1
        else:
            pos += 1
    raise ValueError("Unterminated quoted string")


def _extract_digest_challenges(header: str) -> list[dict[str, str]]:
    """
    Extract all Digest challenges' lowercased auth-params from a
    WWW-Authenticate header value in server preference order.
    Raises ValueError if a Digest challenge is malformed.
    """
    challenges: list[dict[str, str]] = []
    n = len(header)
    pos = 0
    while pos < n:
        while pos < n and header[pos] in (" ", "\t", ","):
            pos += 1
        if pos >= n:
            break
        scheme_match = _TOKEN_RE.match(header, pos)
        if scheme_match is None:
            break
        scheme = scheme_match.group(0).lower()
        pos = _skip_ws(header, scheme_match.end())

        if scheme == "digest":
            params, pos = _parse_digest_params(header, pos)
            challenges.append(params)
            continue

        # Skip non-Digest challenge until a comma that begins a new challenge.
        while pos < n:
            ch = header[pos]
            if ch == '"':
                try:
                    _, pos = _parse_quoted_string(header, pos)
                except ValueError:
                    return challenges
            elif ch == ",":
                next_pos = _skip_ws(header, pos + 1)
                tok = _TOKEN_RE.match(header, next_pos)
                if tok is not None:
                    after_tok = _skip_ws(header, tok.end())
                    if after_tok >= n or header[after_tok] != "=":
                        pos = next_pos
                        break
                pos = next_pos
            else:
                pos += 1

    return challenges


def _parse_digest_params(header: str, pos: int) -> tuple[dict[str, str], int]:
    """
    Parse RFC 9110/7616 Digest auth-params starting at `pos`.
    Stops cleanly if a subsequent challenge starts after a comma, returning
    `(params, next_pos)`. Raises ValueError on malformed syntax.
    """
    n = len(header)
    params: dict[str, str] = {}

    while pos < n:
        while pos < n and header[pos] in (" ", "\t", ","):
            pos += 1
        if pos >= n:
            break

        key_match = _TOKEN_RE.match(header, pos)
        if key_match is None:
            raise ValueError("Invalid Digest auth parameter key")
        key = key_match.group(0).lower()
        after_key = key_match.end()
        eq_pos = _skip_ws(header, after_key)

        if eq_pos >= n or header[eq_pos] != "=":
            # Stop if this begins a subsequent auth challenge after a comma.
            if params and (
                eq_pos >= n
                or header[eq_pos] == ","
                or (
                    eq_pos > after_key
                    and (
                        _TOKEN_RE.match(header, eq_pos) is not None
                        or _TOKEN68_RE.match(header, eq_pos) is not None
                    )
                )
            ):
                break
            raise ValueError("Missing '=' in Digest auth parameter")

        val_pos = _skip_ws(header, eq_pos + 1)
        if val_pos < n and header[val_pos] == '"':
            value, pos = _parse_quoted_string(header, val_pos)
        else:
            val_match = _TOKEN_RE.match(header, val_pos)
            if val_match is None:
                raise ValueError("Invalid Digest auth parameter value")
            value = val_match.group(0)
            pos = val_match.end()

        params[key] = value
        pos = _skip_ws(header, pos)
        if pos < n:
            if header[pos] != ",":
                raise ValueError("Expected ',' between Digest auth parameters")
            pos += 1

    return params, pos


def _cookie_path_matches(request_path: str, cookie_path: str) -> bool:
    if request_path == cookie_path:
        return True
    if not request_path.startswith(cookie_path):
        return False
    return cookie_path.endswith("/") or request_path[len(cookie_path)] == "/"


class _RevocationTrackingCookieJar(_StrictCookieJar):
    def __init__(
        self, request_host: str, request_path: str, *, is_secure: bool
    ) -> None:
        super().__init__(policy=_StrictCookiePolicy())
        self._request_host = request_host
        self._request_path = request_path
        self._is_secure = is_secure
        self.revoked_names: set[str] = set()

    def clear(
        self,
        domain: str | None = None,
        path: str | None = None,
        name: str | None = None,
    ) -> None:
        if domain is not None and path is not None and name is not None:
            lower_name = name.lower()
            if lower_name.startswith("__secure-"):
                prefix_ok = self._is_secure
            elif lower_name.startswith("__host-"):
                prefix_ok = (
                    self._is_secure and not domain.startswith(".") and path == "/"
                )
            else:
                prefix_ok = True
            domain_ok = (
                _is_valid_cookie_domain(self._request_host, domain)
                if domain.startswith(".")
                else True
            )
            if (
                prefix_ok
                and domain_ok
                and _cookie_path_matches(self._request_path, path)
            ):
                self.revoked_names.add(name)
        super().clear(domain, path, name)


def _extract_response_cookies_ordered(
    target_cookies: Cookies, response: Response, step_request: Request
) -> None:
    header_encoding = response.headers.encoding
    if header_encoding.lower() in _ASCII_COMPATIBLE_ENCODINGS:
        for raw_name, raw_val in response.headers.raw:
            if raw_name.lower() in (b"set-cookie", b"set-cookie2"):
                step_response = Response(
                    response.status_code,
                    headers=Headers(
                        [(raw_name, raw_val)],
                        encoding=header_encoding,
                    ),
                    request=step_request,
                )
                target_cookies.extract_cookies(step_response)
    else:
        for name, val in response.headers.multi_items():
            if name.lower() in ("set-cookie", "set-cookie2"):
                step_response = Response(
                    response.status_code,
                    headers=Headers([(name, val)], encoding="utf-8"),
                    request=step_request,
                )
                target_cookies.extract_cookies(step_response)


def _merge_response_cookies(request: Request, response: Response) -> None:
    """
    Merge any cookies set or revoked by a 401 response onto `request` without
    clobbering unrelated pre-existing Cookie headers or same-name cookies
    scoped to other paths or domains.
    """
    request_host = canonical_host(request.url.raw_host).decode("ascii").lower()
    step_request = response._request or request
    existing_cookies = request.headers.get_list("cookie")
    snapshot = request._cookie_header_snapshot
    if snapshot is not None and existing_cookies == [snapshot[0]]:
        request_domain = f"[{request_host}]" if ":" in request_host else request_host
        merged_jar = _StrictCookieJar(policy=_StrictCookiePolicy())
        for cookie in snapshot[1]:
            rest = dict(getattr(cookie, "_rest", {}))
            domain = cookie.domain
            domain_specified = cookie.domain_specified
            domain_initial_dot = cookie.domain_initial_dot
            if domain == "" and request_domain:
                domain = request_domain
                domain_specified = False
                domain_initial_dot = False
                rest["_httpx_host"] = request_host
            elif (
                not domain_specified
                and request_domain
                and "." not in request_domain
                and domain.lower() == f"{request_domain}.local"
            ):
                domain = request_domain
                rest["_httpx_host"] = request_host
            merged_jar.set_cookie(
                Cookie(
                    version=cookie.version,
                    name=cookie.name,
                    value=cookie.value,
                    port=cookie.port,
                    port_specified=cookie.port_specified,
                    domain=domain,
                    domain_specified=domain_specified,
                    domain_initial_dot=domain_initial_dot,
                    path=cookie.path,
                    path_specified=cookie.path_specified,
                    secure=cookie.secure,
                    expires=cookie.expires,
                    discard=cookie.discard,
                    comment=cookie.comment,
                    comment_url=cookie.comment_url,
                    rest=rest,
                    rfc2109=cookie.rfc2109,
                )
            )
        merged_cookies = Cookies(merged_jar)
        _extract_response_cookies_ordered(merged_cookies, response, step_request)
        probe_request = Request(request.method, request.url)
        merged_cookies.set_cookie_header(request=probe_request)
        merged_cookie_header = probe_request.headers.get("cookie")
        if merged_cookie_header is not None:
            request.headers["Cookie"] = merged_cookie_header
            request._cookie_header_snapshot = probe_request._cookie_header_snapshot
        else:
            request.headers.pop("cookie", None)
            request._cookie_header_snapshot = None
        return

    request_path = request.url.raw_path.partition(b"?")[0].decode("ascii")
    tracker_jar = _RevocationTrackingCookieJar(
        request_host,
        request_path,
        is_secure=request.url.scheme == "https",
    )
    tracker_cookies = Cookies(tracker_jar)
    _extract_response_cookies_ordered(tracker_cookies, response, step_request)

    if not existing_cookies:
        tracker_cookies.set_cookie_header(request=request)
        return

    probe_request = Request(request.method, request.url)
    tracker_cookies.set_cookie_header(request=probe_request)
    new_cookies = probe_request.headers.get_list("cookie")
    revoked_names = tracker_jar.revoked_names
    if not new_cookies and not revoked_names:
        return

    new_pairs: list[str] = []
    drop_names: set[str] = set(revoked_names)
    for header_val in new_cookies:
        for pair in header_val.split(";"):
            part = pair.strip()
            name, _, _ = part.partition("=")
            drop_names.add(name.strip())
            new_pairs.append(part)

    kept_pairs: list[str] = []
    for header_val in existing_cookies:
        for pair in header_val.split(";"):
            part = pair.strip()
            if part:
                name, _, _ = part.partition("=")
                if name.strip() not in drop_names:
                    kept_pairs.append(part)

    merged_pairs = [*kept_pairs, *new_pairs]
    if merged_pairs:
        request.headers["Cookie"] = "; ".join(merged_pairs)
    else:
        request.headers.pop("cookie", None)


class Auth:
    """
    Base class for all authentication schemes.

    To implement a custom authentication scheme, subclass `Auth` and override
    the `.auth_flow()` method.

    If the authentication scheme does I/O such as disk access or network calls, or uses
    synchronization primitives such as locks, you should override `.sync_auth_flow()`
    and/or `.async_auth_flow()` instead of `.auth_flow()` to provide specialized
    implementations that will be used by `Client` and `AsyncClient` respectively.
    """

    requires_request_body = False
    requires_response_body = False

    def auth_flow(self, request: Request) -> typing.Generator[Request, Response, None]:
        """
        Execute the authentication flow.

        To dispatch a request, `yield` it:

        ```
        yield request
        ```

        The client will `.send()` the response back into the flow generator. You can
        access it like so:

        ```
        response = yield request
        ```

        A `return` (or reaching the end of the generator) will result in the
        client returning the last response obtained from the server.

        You can dispatch as many requests as is necessary.
        """
        yield request

    def sync_auth_flow(
        self, request: Request
    ) -> typing.Generator[Request, Response, None]:
        """
        Execute the authentication flow synchronously.

        By default, this defers to `.auth_flow()`. You should override this method
        when the authentication scheme does I/O and/or uses concurrency primitives.
        """
        if _is_async_only_auth(self):
            raise RuntimeError(
                "Cannot use an async-only Auth class with a sync Client."
            )

        if self.requires_request_body:
            request.read()

        flow = _validate_sync_auth_flow(self.auth_flow(request), "auth_flow")
        try:
            try:
                request = next(flow)
            except StopIteration:
                raise RuntimeError(
                    "Auth flow must yield at least one Request."
                ) from None

            while True:
                response = yield request
                if self.requires_response_body:
                    response.read()

                try:
                    request = flow.send(response)
                except StopIteration:
                    break
        finally:
            close = getattr(flow, "close", None)
            if callable(close):
                close()

    async def async_auth_flow(
        self, request: Request
    ) -> typing.AsyncGenerator[Request, Response]:
        """
        Execute the authentication flow asynchronously.

        By default, this defers to `.auth_flow()`. You should override this method
        when the authentication scheme does I/O and/or uses concurrency primitives.
        """
        if _is_sync_only_auth(self):
            raise RuntimeError("Cannot use a sync-only Auth class with an AsyncClient.")

        if self.requires_request_body:
            await request.aread()

        flow = _validate_sync_auth_flow(self.auth_flow(request), "auth_flow")
        try:
            try:
                request = next(flow)
            except StopIteration:
                raise RuntimeError(
                    "Auth flow must yield at least one Request."
                ) from None

            while True:
                response = yield request
                if self.requires_response_body:
                    await response.aread()

                try:
                    request = flow.send(response)
                except StopIteration:
                    break
        finally:
            close = getattr(flow, "close", None)
            if callable(close):
                close()


class FunctionAuth(Auth):
    """
    Allows the 'auth' argument to be passed as a simple callable function,
    that takes the request, and returns a new, modified request.
    """

    def __init__(self, func: typing.Callable[[Request], Request]) -> None:
        if not callable(func):
            raise TypeError(
                "Invalid type for 'func'. Expected a callable, "
                f"got {type(func).__name__}."
            )
        self._func = func

    def auth_flow(self, request: Request) -> typing.Generator[Request, Response, None]:
        yield self._func(request)


def _to_credential_bytes(name: str, value: str | bytes) -> bytes:
    if not isinstance(value, (str, bytes)):
        raise TypeError(
            f"Invalid type for {name!r}. Expected str or bytes, "
            f"got {type(value).__name__}."
        )
    return to_bytes(value)


def _build_basic_auth_header(username: str | bytes, password: str | bytes) -> str:
    user_bytes = _to_credential_bytes("username", username)
    pass_bytes = _to_credential_bytes("password", password)
    if b":" in user_bytes:
        raise ValueError("Basic auth username must not contain ':'.")
    userpass = b":".join((user_bytes, pass_bytes))
    token = b64encode(userpass).decode()
    return f"Basic {token}"


def _normalize_netrc_host(host: str) -> str:
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    normalized = host.removesuffix(".").lower()
    if ":" in normalized:
        try:
            return ipaddress.IPv6Address(normalized).compressed
        except ValueError:
            return normalized
    if not normalized.isascii():
        try:
            return idna.encode(normalized).decode("ascii").lower()
        except idna.IDNAError:
            return normalized
    return normalized


class BasicAuth(Auth):
    """
    Allows the 'auth' argument to be passed as a (username, password) pair,
    and uses HTTP Basic authentication.
    """

    def __init__(self, username: str | bytes, password: str | bytes) -> None:
        self._auth_header = self._build_auth_header(username, password)

    def auth_flow(self, request: Request) -> typing.Generator[Request, Response, None]:
        request.headers["Authorization"] = self._auth_header
        yield request

    def _build_auth_header(self, username: str | bytes, password: str | bytes) -> str:
        return _build_basic_auth_header(username, password)


class NetRCAuth(Auth):
    """
    Use a 'netrc' file to lookup basic auth credentials based on the url host.
    """

    def __init__(self, file: str | os.PathLike[str] | None = None) -> None:
        if file is not None and type(file) is not str:
            if isinstance(file, os.PathLike):
                file = os.fspath(file)
            if not isinstance(file, str):
                raise TypeError(
                    "Invalid type for 'file'. Expected str, os.PathLike[str], or None,"
                    f" got {type(file).__name__}."
                )
        # Lazily import 'netrc'.
        # There's no need for us to load this module unless 'NetRCAuth' is being used.
        import netrc

        self._netrc_info = netrc.netrc(file)
        self._hosts: dict[str, tuple[str, str | None, str | None]] = {
            normalized: auth_tuple
            for host, auth_tuple in self._netrc_info.hosts.items()
            if host != "default" and (normalized := _normalize_netrc_host(host))
        }

    def auth_flow(self, request: Request) -> typing.Generator[Request, Response, None]:
        host = (
            canonical_host(request.url.raw_host)
            .decode("ascii")
            .removesuffix(".")
            .lower()
        )
        if not host:
            yield request
            return
        auth_info = self._hosts.get(host)
        if auth_info is None:
            auth_info = self._netrc_info.hosts.get("default")
        if auth_info is None or not auth_info[2]:
            # The netrc file did not have authentication credentials for this host.
            yield request
        else:
            # Build a basic auth header with credentials from the netrc file.
            request.headers["Authorization"] = self._build_auth_header(
                username=auth_info[0], password=auth_info[2]
            )
            yield request

    def _build_auth_header(self, username: str | bytes, password: str | bytes) -> str:
        return _build_basic_auth_header(username, password)


def _sha512_256(data: bytes) -> _Hash:
    return hashlib.new("sha512_256", data)


def _default_digest_algorithms() -> dict[str, typing.Callable[[bytes], _Hash]]:
    algorithms: dict[str, typing.Callable[[bytes], _Hash]] = {
        "MD5": hashlib.md5,
        "MD5-SESS": hashlib.md5,
        "SHA": hashlib.sha1,
        "SHA-SESS": hashlib.sha1,
        "SHA-256": hashlib.sha256,
        "SHA-256-SESS": hashlib.sha256,
        "SHA-512": hashlib.sha512,
        "SHA-512-SESS": hashlib.sha512,
    }
    if "sha512_256" in hashlib.algorithms_available:
        algorithms["SHA-512-256"] = _sha512_256
        algorithms["SHA-512-256-SESS"] = _sha512_256
    return algorithms


class DigestAuth(Auth):
    _ALGORITHM_TO_HASH_FUNCTION: dict[str, typing.Callable[[bytes], _Hash]] = (
        _default_digest_algorithms()
    )

    def __init__(self, username: str | bytes, password: str | bytes) -> None:
        self._username = _to_credential_bytes("username", username)
        self._password = _to_credential_bytes("password", password)
        self._last_challenge: _DigestAuthChallenge | None = None
        self._last_challenge_origin: tuple[str, bytes, int | None] | None = None
        self._nonce_count = 1
        self._lock = threading.Lock()

    def auth_flow(self, request: Request) -> typing.Generator[Request, Response, None]:
        request_origin = _url_origin(request.url)
        cached_challenge: _DigestAuthChallenge | None = None
        nonce_count = 1
        with self._lock:
            if (
                self._last_challenge is not None
                and request.url.raw_host
                and request_origin == self._last_challenge_origin
            ):
                cached_challenge = self._last_challenge
                nonce_count = self._nonce_count
                self._nonce_count += 1

        if cached_challenge is not None:
            authorization = self._build_auth_header(
                request, cached_challenge, nonce_count
            )
            request.headers["Authorization"] = authorization

        response = yield request

        if response.status_code != 401 or "www-authenticate" not in response.headers:
            # If the response is not a 401 then we don't
            # need to build an authenticated request.
            return

        target_request = request
        target_origin = request_origin
        if response._request is not None:
            response_origin = _url_origin(response._request.url)
            if not request.url.raw_host or response_origin != request_origin:
                # Never answer or cache Digest challenges received after a
                # cross-origin redirect.
                return
            target_request = response._request
            target_origin = response_origin
        if any(
            hist._request is None or _url_origin(hist._request.url) != request_origin
            for hist in response.history
        ):
            # Never answer or cache Digest challenges if any intermediate
            # redirect hop crossed origins or lacks an attributable request.
            return

        challenges: list[dict[str, str]] = []
        for auth_header in response.headers.get_list("www-authenticate"):
            try:
                challenges.extend(_extract_digest_challenges(auth_header))
            except ValueError as exc:
                raise ProtocolError(
                    "Malformed Digest WWW-Authenticate header", request=target_request
                ) from exc
        if not challenges:
            # If the response does not include a 'WWW-Authenticate: Digest ...'
            # header, then we don't need to build an authenticated request.
            return

        errors: list[ProtocolError | NotImplementedError] = []
        for header_dict in challenges:
            try:
                challenge = self._parse_challenge(target_request, header_dict)
                authorization, cnonce = self._build_auth_header_with_cnonce(
                    target_request, challenge, nonce_count=1
                )
            except (ProtocolError, NotImplementedError) as exc:
                errors.append(exc)
            else:
                # Assign header and commit challenge state only after parsing,
                # validation, and Authorization header construction all succeed.
                reused_challenge: _DigestAuthChallenge | None = None
                allocated_nc = 1
                with self._lock:
                    if (
                        self._last_challenge is not None
                        and self._last_challenge_origin == target_origin
                        and self._last_challenge._replace(session_cnonce=None)
                        == challenge
                    ):
                        reused_challenge = self._last_challenge
                        allocated_nc = self._nonce_count
                        self._nonce_count += 1
                    else:
                        self._last_challenge = challenge._replace(session_cnonce=cnonce)
                        self._last_challenge_origin = target_origin
                        self._nonce_count = 2

                if reused_challenge is not None:
                    authorization = self._build_auth_header(
                        target_request, reused_challenge, allocated_nc
                    )

                target_request.headers["Authorization"] = authorization

                if (
                    "set-cookie" in response.headers
                    or "set-cookie2" in response.headers
                ):
                    _merge_response_cookies(target_request, response)
                yield target_request
                return

        raise errors[0]

    def _parse_challenge(
        self, request: Request, header_dict: dict[str, str]
    ) -> _DigestAuthChallenge:
        """
        Build and validate a challenge from parsed Digest WWW-Authenticate
        parameters.
        """
        try:
            realm = header_dict["realm"].encode()
            nonce = header_dict["nonce"].encode()
            algorithm = header_dict.get("algorithm", "MD5")
            opaque = header_dict["opaque"].encode() if "opaque" in header_dict else None
            qop = header_dict["qop"].encode() if "qop" in header_dict else None
            charset = (
                header_dict["charset"].lower() if "charset" in header_dict else None
            )
        except KeyError as exc:
            message = "Malformed Digest WWW-Authenticate header"
            raise ProtocolError(message, request=request) from exc

        if algorithm.upper() not in self._ALGORITHM_TO_HASH_FUNCTION:
            message = f"Unsupported Digest auth algorithm: {algorithm!r}"
            raise ProtocolError(message, request=request)

        return _DigestAuthChallenge(
            realm=realm,
            nonce=nonce,
            algorithm=algorithm,
            opaque=opaque,
            qop=qop,
            charset=charset,
        )

    def _build_auth_header(
        self, request: Request, challenge: _DigestAuthChallenge, nonce_count: int
    ) -> str:
        authorization, _ = self._build_auth_header_with_cnonce(
            request, challenge, nonce_count
        )
        return authorization

    def _build_auth_header_with_cnonce(
        self, request: Request, challenge: _DigestAuthChallenge, nonce_count: int
    ) -> tuple[str, bytes]:
        hash_func = self._ALGORITHM_TO_HASH_FUNCTION[challenge.algorithm.upper()]

        def digest(data: bytes) -> bytes:
            return hash_func(data).hexdigest().encode()

        path = _resolve_digest_target(request)
        use_username_star = False
        if _has_invalid_header_bytes(self._username):
            if challenge.charset == "utf-8" and not _has_control_bytes(self._username):
                try:
                    self._username.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise ProtocolError(
                        "Invalid character in Digest auth field", request=request
                    ) from exc
                use_username_star = True
            else:
                raise ProtocolError(
                    "Invalid character in Digest auth field", request=request
                )

        if any(
            _has_invalid_header_bytes(field)
            for field in (
                challenge.realm,
                challenge.nonce,
                path,
                challenge.algorithm.encode(),
                challenge.opaque or b"",
            )
        ):
            raise ProtocolError(
                "Invalid character in Digest auth field", request=request
            )

        A1 = b":".join((self._username, challenge.realm, self._password))

        A2 = b":".join((request.method.encode(), path))
        # TODO: implement auth-int
        HA2 = digest(A2)

        nc_value = b"%08x" % nonce_count
        cnonce = self._get_client_nonce(nonce_count, challenge.nonce)
        is_sess = challenge.algorithm.lower().endswith("-sess")

        HA1 = digest(A1)
        ha1_cnonce = cnonce
        if is_sess:
            if challenge.session_cnonce is not None:
                ha1_cnonce = challenge.session_cnonce
            HA1 = digest(b":".join((HA1, challenge.nonce, ha1_cnonce)))

        qop = self._resolve_qop(challenge.qop, request=request)
        if qop is None:
            # Following RFC 2069
            digest_data = [HA1, challenge.nonce, HA2]
        else:
            # Following RFC 2617/7616
            digest_data = [HA1, challenge.nonce, nc_value, cnonce, qop, HA2]

        format_args: dict[str, bytes] = {}
        if use_username_star:
            encoded_user = quote_from_bytes(
                self._username, safe=_RFC8187_ATTR_SAFE
            ).encode("ascii")
            format_args["username*"] = b"UTF-8''" + encoded_user
        else:
            format_args["username"] = self._username
        format_args["realm"] = challenge.realm
        format_args["nonce"] = challenge.nonce
        format_args["uri"] = path
        format_args["response"] = digest(b":".join(digest_data))
        format_args["algorithm"] = challenge.algorithm.encode()
        if challenge.opaque is not None:
            format_args["opaque"] = challenge.opaque
        if qop:
            format_args["qop"] = b"auth"
            format_args["nc"] = nc_value
            format_args["cnonce"] = cnonce
        elif is_sess:
            format_args["cnonce"] = ha1_cnonce

        return "Digest " + self._get_header_value(format_args), cnonce

    def _get_client_nonce(self, nonce_count: int, nonce: bytes) -> bytes:
        s = str(nonce_count).encode()
        s += nonce
        s += time.ctime().encode()
        s += os.urandom(8)

        return hashlib.sha1(s).hexdigest()[:16].encode()

    def _get_header_value(self, header_fields: dict[str, bytes]) -> str:
        NON_QUOTED_FIELDS = ("algorithm", "qop", "nc", "username*")
        QUOTED_TEMPLATE = '{}="{}"'
        NON_QUOTED_TEMPLATE = "{}={}"

        header_value = ""
        for i, (field, value) in enumerate(header_fields.items()):
            if i > 0:
                header_value += ", "
            str_value = to_str(value)
            if field not in NON_QUOTED_FIELDS:
                str_value = str_value.replace("\\", "\\\\").replace('"', '\\"')
                header_value += QUOTED_TEMPLATE.format(field, str_value)
            else:
                header_value += NON_QUOTED_TEMPLATE.format(field, str_value)

        return header_value

    def _resolve_qop(self, qop: bytes | None, request: Request) -> bytes | None:
        if qop is None:
            return None
        if any((byte < 0x20 and byte != 0x09) or byte >= 0x7F for byte in qop):
            raise ProtocolError(
                "Invalid character in Digest auth field", request=request
            )
        qops = [item.strip(b" \t").lower() for item in qop.split(b",")]
        if b"auth" in qops:
            return b"auth"

        if qops == [b"auth-int"]:
            raise NotImplementedError("Digest auth-int support is not yet implemented")

        message = f'Unexpected qop value "{qop!r}" in digest auth'
        raise ProtocolError(message, request=request)


class _DigestAuthChallenge(typing.NamedTuple):
    realm: bytes
    nonce: bytes
    algorithm: str
    opaque: bytes | None
    qop: bytes | None
    charset: str | None = None
    session_cnonce: bytes | None = None
