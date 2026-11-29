from __future__ import annotations

import hashlib
import ipaddress
import os
import re
import time
import typing
from base64 import b64encode

import idna

from ._exceptions import ProtocolError
from ._models import (
    Cookies,
    Headers,
    Request,
    Response,
    _cookie_domain_matches,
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


def _url_origin(url: URL) -> tuple[str, bytes, int | None]:
    port = url.port if url.port is not None else _DEFAULT_PORTS.get(url.scheme)
    return (url.scheme, canonical_host(url.raw_host), port)


def _has_invalid_header_bytes(value: bytes) -> bool:
    return any(byte < 0x20 or byte >= 0x7F for byte in value)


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


def _extract_digest_params(header: str) -> dict[str, str] | None:
    """
    Extract the first Digest challenge's lowercased auth-params from a
    WWW-Authenticate header value, or return None if no Digest challenge
    is present. Raises ValueError if a Digest challenge is malformed.
    """
    n = len(header)
    pos = 0
    while pos < n:
        while pos < n and header[pos] in (" ", "\t", ","):
            pos += 1
        scheme_match = _TOKEN_RE.match(header, pos)
        if scheme_match is None:
            return None
        scheme = scheme_match.group(0).lower()
        pos = _skip_ws(header, scheme_match.end())

        if scheme == "digest":
            return _parse_digest_params(header, pos)

        # Skip non-Digest challenge until a comma that begins a new challenge.
        while pos < n:
            ch = header[pos]
            if ch == '"':
                try:
                    _, pos = _parse_quoted_string(header, pos)
                except ValueError:
                    return None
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

    return None


def _parse_digest_params(header: str, pos: int) -> dict[str, str]:
    """
    Parse RFC 9110/7616 Digest auth-params starting at `pos`.
    Stops cleanly if a subsequent challenge starts after a comma.
    Raises ValueError on malformed syntax.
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

    return params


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
        assert domain is not None and path is not None and name is not None
        lower_name = name.lower()
        if lower_name.startswith("__secure-"):
            prefix_ok = self._is_secure
        elif lower_name.startswith("__host-"):
            prefix_ok = self._is_secure and not domain.startswith(".") and path == "/"
        else:
            prefix_ok = True
        domain_ok = (
            _cookie_domain_matches(self._request_host, domain)
            if domain.startswith(".")
            else True
        )
        if prefix_ok and domain_ok and _cookie_path_matches(self._request_path, path):
            self.revoked_names.add(name)
        super().clear(domain, path, name)


def _merge_response_cookies(request: Request, response: Response) -> None:
    """
    Merge any cookies set or revoked by a 401 response onto `request` without
    clobbering unrelated pre-existing Cookie headers.
    """
    request_host = canonical_host(request.url.raw_host).decode("ascii").lower()
    request_path = request.url.raw_path.partition(b"?")[0].decode("ascii")
    tracker_jar = _RevocationTrackingCookieJar(
        request_host,
        request_path,
        is_secure=request.url.scheme == "https",
    )
    tracker_cookies = Cookies(tracker_jar)
    step_request = response._request or request
    for raw_name, raw_val in response.headers.raw:
        if raw_name.lower() in (b"set-cookie", b"set-cookie2"):
            step_response = Response(
                response.status_code,
                headers=Headers(
                    [(raw_name, raw_val)],
                    encoding=response.headers.encoding,
                ),
                request=step_request,
            )
            tracker_cookies.extract_cookies(step_response)

    existing_cookies = request.headers.get_list("cookie")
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
        if self.requires_request_body:
            request.read()

        flow = self.auth_flow(request)
        try:
            request = next(flow)

            while True:
                response = yield request
                if self.requires_response_body:
                    response.read()

                try:
                    request = flow.send(response)
                except StopIteration:
                    break
        finally:
            flow.close()

    async def async_auth_flow(
        self, request: Request
    ) -> typing.AsyncGenerator[Request, Response]:
        """
        Execute the authentication flow asynchronously.

        By default, this defers to `.auth_flow()`. You should override this method
        when the authentication scheme does I/O and/or uses concurrency primitives.
        """
        if self.requires_request_body:
            await request.aread()

        flow = self.auth_flow(request)
        try:
            request = next(flow)

            while True:
                response = yield request
                if self.requires_response_body:
                    await response.aread()

                try:
                    request = flow.send(response)
                except StopIteration:
                    break
        finally:
            flow.close()


class FunctionAuth(Auth):
    """
    Allows the 'auth' argument to be passed as a simple callable function,
    that takes the request, and returns a new, modified request.
    """

    def __init__(self, func: typing.Callable[[Request], Request]) -> None:
        self._func = func

    def auth_flow(self, request: Request) -> typing.Generator[Request, Response, None]:
        yield self._func(request)


def _build_basic_auth_header(username: str | bytes, password: str | bytes) -> str:
    user_bytes = to_bytes(username)
    if b":" in user_bytes:
        raise ValueError("Basic auth username must not contain ':'.")
    userpass = b":".join((user_bytes, to_bytes(password)))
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

    def __init__(self, file: str | None = None) -> None:
        # Lazily import 'netrc'.
        # There's no need for us to load this module unless 'NetRCAuth' is being used.
        import netrc

        self._netrc_info = netrc.netrc(file)
        self._hosts: dict[str, tuple[str, str | None, str | None]] = {
            _normalize_netrc_host(host): auth_tuple
            for host, auth_tuple in self._netrc_info.hosts.items()
            if host != "default"
        }

    def auth_flow(self, request: Request) -> typing.Generator[Request, Response, None]:
        host = (
            canonical_host(request.url.raw_host)
            .decode("ascii")
            .removesuffix(".")
            .lower()
        )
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


class DigestAuth(Auth):
    _ALGORITHM_TO_HASH_FUNCTION: dict[str, typing.Callable[[bytes], _Hash]] = {
        "MD5": hashlib.md5,
        "MD5-SESS": hashlib.md5,
        "SHA": hashlib.sha1,
        "SHA-SESS": hashlib.sha1,
        "SHA-256": hashlib.sha256,
        "SHA-256-SESS": hashlib.sha256,
        "SHA-512": hashlib.sha512,
        "SHA-512-SESS": hashlib.sha512,
    }

    def __init__(self, username: str | bytes, password: str | bytes) -> None:
        self._username = to_bytes(username)
        self._password = to_bytes(password)
        self._last_challenge: _DigestAuthChallenge | None = None
        self._last_challenge_origin: tuple[str, bytes, int | None] | None = None
        self._nonce_count = 1

    def auth_flow(self, request: Request) -> typing.Generator[Request, Response, None]:
        request_origin = _url_origin(request.url)
        if (
            self._last_challenge is not None
            and request.url.raw_host
            and request_origin == self._last_challenge_origin
        ):
            authorization = self._build_auth_header(
                request, self._last_challenge, self._nonce_count
            )
            request.headers["Authorization"] = authorization
            self._nonce_count += 1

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

        header_dict: dict[str, str] | None = None
        for auth_header in response.headers.get_list("www-authenticate"):
            try:
                header_dict = _extract_digest_params(auth_header)
            except ValueError as exc:
                raise ProtocolError(
                    "Malformed Digest WWW-Authenticate header", request=target_request
                ) from exc
            if header_dict is not None:
                break
        else:
            # If the response does not include a 'WWW-Authenticate: Digest ...'
            # header, then we don't need to build an authenticated request.
            return

        challenge = self._parse_challenge(target_request, header_dict)
        authorization = self._build_auth_header(
            target_request, challenge, nonce_count=1
        )

        # Assign header and commit challenge state only after parsing,
        # validation, and Authorization header construction all succeed.
        target_request.headers["Authorization"] = authorization
        self._last_challenge = challenge
        self._last_challenge_origin = target_origin
        self._nonce_count = 2

        if "set-cookie" in response.headers or "set-cookie2" in response.headers:
            _merge_response_cookies(target_request, response)
        yield target_request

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
        except KeyError as exc:
            message = "Malformed Digest WWW-Authenticate header"
            raise ProtocolError(message, request=request) from exc

        if algorithm.upper() not in self._ALGORITHM_TO_HASH_FUNCTION:
            message = f"Unsupported Digest auth algorithm: {algorithm!r}"
            raise ProtocolError(message, request=request)

        return _DigestAuthChallenge(
            realm=realm, nonce=nonce, algorithm=algorithm, opaque=opaque, qop=qop
        )

    def _build_auth_header(
        self, request: Request, challenge: _DigestAuthChallenge, nonce_count: int
    ) -> str:
        hash_func = self._ALGORITHM_TO_HASH_FUNCTION[challenge.algorithm.upper()]

        def digest(data: bytes) -> bytes:
            return hash_func(data).hexdigest().encode()

        path = request.url.raw_path
        if any(
            _has_invalid_header_bytes(field)
            for field in (
                self._username,
                challenge.realm,
                challenge.nonce,
                path,
                challenge.algorithm.encode(),
                challenge.opaque or b"",
                challenge.qop or b"",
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

        HA1 = digest(A1)
        if challenge.algorithm.lower().endswith("-sess"):
            HA1 = digest(b":".join((HA1, challenge.nonce, cnonce)))

        qop = self._resolve_qop(challenge.qop, request=request)
        if qop is None:
            # Following RFC 2069
            digest_data = [HA1, challenge.nonce, HA2]
        else:
            # Following RFC 2617/7616
            digest_data = [HA1, challenge.nonce, nc_value, cnonce, qop, HA2]

        format_args = {
            "username": self._username,
            "realm": challenge.realm,
            "nonce": challenge.nonce,
            "uri": path,
            "response": digest(b":".join(digest_data)),
            "algorithm": challenge.algorithm.encode(),
        }
        if challenge.opaque:
            format_args["opaque"] = challenge.opaque
        if qop:
            format_args["qop"] = b"auth"
            format_args["nc"] = nc_value
            format_args["cnonce"] = cnonce

        return "Digest " + self._get_header_value(format_args)

    def _get_client_nonce(self, nonce_count: int, nonce: bytes) -> bytes:
        s = str(nonce_count).encode()
        s += nonce
        s += time.ctime().encode()
        s += os.urandom(8)

        return hashlib.sha1(s).hexdigest()[:16].encode()

    def _get_header_value(self, header_fields: dict[str, bytes]) -> str:
        NON_QUOTED_FIELDS = ("algorithm", "qop", "nc")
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
        qops = [item.strip().lower() for item in qop.split(b",")]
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
