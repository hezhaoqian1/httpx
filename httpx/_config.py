from __future__ import annotations

import math
import os
import sys
import typing

from ._models import Headers, _obfuscate_sensitive_headers
from ._types import CertTypes, HeaderTypes, TimeoutTypes
from ._urls import URL

if typing.TYPE_CHECKING:
    import ssl  # pragma: no cover

__all__ = ["Limits", "Proxy", "Timeout", "create_ssl_context"]


class UnsetType:
    pass  # pragma: no cover


UNSET = UnsetType()


def create_ssl_context(
    verify: ssl.SSLContext | str | bool = True,
    cert: CertTypes | None = None,
    trust_env: bool = True,
) -> ssl.SSLContext:
    import ssl
    import warnings

    import certifi

    def _create_client_ssl_context(
        *, cafile: str | None = None, capath: str | None = None
    ) -> ssl.SSLContext:
        if not trust_env and os.environ.get("SSLKEYLOGFILE"):
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.verify_mode = ssl.CERT_REQUIRED
            context.check_hostname = True
            if sys.version_info >= (3, 13):
                context.verify_flags |= getattr(
                    ssl, "VERIFY_X509_PARTIAL_CHAIN", 0
                ) | getattr(ssl, "VERIFY_X509_STRICT", 0)
            context.load_verify_locations(cafile=cafile, capath=capath)
            return context
        return ssl.create_default_context(cafile=cafile, capath=capath)

    if verify is True:
        cafile = os.environ.get("SSL_CERT_FILE") or None
        capath = os.environ.get("SSL_CERT_DIR") or None
        if trust_env and (cafile or capath):
            ctx = ssl.create_default_context(cafile=cafile, capath=capath)
        else:
            # Default case...
            ctx = _create_client_ssl_context(cafile=certifi.where())
    elif verify is False:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    elif isinstance(verify, str):
        message = (
            "`verify=<str>` is deprecated. "
            "Use `verify=ssl.create_default_context(cafile=...)` "
            "or `verify=ssl.create_default_context(capath=...)` instead."
        )
        warnings.warn(message, DeprecationWarning)
        if not verify:
            raise ValueError(
                "Invalid 'verify' path: expected a non-empty file or directory path."
            )
        if os.path.isdir(verify):
            ctx = _create_client_ssl_context(capath=verify)
        else:
            ctx = _create_client_ssl_context(cafile=verify)
    elif isinstance(verify, ssl.SSLContext):
        ctx = verify
    else:
        raise TypeError(
            "Invalid type for 'verify'. Expected bool, str, or ssl.SSLContext, "
            f"got {type(verify).__name__}."
        )

    if cert is not None:
        message = (
            "`cert=...` is deprecated. Use `verify=<ssl_context>` instead,"
            "with `.load_cert_chain()` to configure the certificate chain."
        )
        warnings.warn(message, DeprecationWarning)
        if isinstance(cert, str):
            if not cert:
                raise ValueError("Invalid 'cert' path: expected a non-empty file path.")
            ctx.load_cert_chain(cert)
        elif isinstance(cert, tuple):
            if not (1 <= len(cert) <= 3):
                raise ValueError(
                    "Invalid 'cert' tuple: expected 1 to 3 elements "
                    f"(certfile, keyfile, password), got length {len(cert)}."
                )
            if not isinstance(cert[0], str):
                raise TypeError(
                    "Invalid 'cert' tuple: first element must be str, "
                    f"got {type(cert[0]).__name__}."
                )
            if not cert[0]:
                raise ValueError("Invalid 'cert' path: expected a non-empty file path.")
            ctx.load_cert_chain(*cert)
        else:
            raise TypeError(
                "Invalid type for 'cert'. Expected str, tuple, or None, "
                f"got {type(cert).__name__}."
            )

    return ctx


def _validate_optional_number(
    name: str, value: object, *, allow_negative: bool = True
) -> None:
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(
            f"Invalid type for {name!r}. Expected float, int, or None, "
            f"got {type(value).__name__}."
        )
    if isinstance(value, float) and math.isnan(value):
        raise ValueError(f"{name!r} must not be NaN.")
    if not allow_negative and value < 0:
        raise ValueError(f"{name!r} must be non-negative.")


def _validate_non_negative_int(name: str, value: object) -> None:
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(
            f"Invalid type for {name!r}. Expected int or None, "
            f"got {type(value).__name__}."
        )
    if value < 0:
        raise ValueError(f"{name!r} must be non-negative.")


class Timeout:
    """
    Timeout configuration.

    **Usage**:

    Timeout(None)               # No timeouts.
    Timeout(5.0)                # 5s timeout on all operations.
    Timeout(None, connect=5.0)  # 5s timeout on connect, no other timeouts.
    Timeout(5.0, connect=10.0)  # 10s timeout on connect. 5s timeout elsewhere.
    Timeout(5.0, pool=None)     # No timeout on acquiring connection from pool.
                                # 5s timeout elsewhere.
    """

    def __init__(
        self,
        timeout: TimeoutTypes | UnsetType = UNSET,
        *,
        connect: None | float | UnsetType = UNSET,
        read: None | float | UnsetType = UNSET,
        write: None | float | UnsetType = UNSET,
        pool: None | float | UnsetType = UNSET,
    ) -> None:
        if isinstance(timeout, Timeout):
            # Passed as a single explicit Timeout.
            if not (
                isinstance(connect, UnsetType)
                and isinstance(read, UnsetType)
                and isinstance(write, UnsetType)
                and isinstance(pool, UnsetType)
            ):
                raise ValueError(
                    "Cannot specify individual timeout parameters "
                    "alongside a Timeout instance."
                )
            self.connect = timeout.connect  # type: typing.Optional[float]
            self.read = timeout.read  # type: typing.Optional[float]
            self.write = timeout.write  # type: typing.Optional[float]
            self.pool = timeout.pool  # type: typing.Optional[float]
        elif isinstance(timeout, tuple):
            # Passed as a tuple.
            if not (
                isinstance(connect, UnsetType)
                and isinstance(read, UnsetType)
                and isinstance(write, UnsetType)
                and isinstance(pool, UnsetType)
            ):
                raise ValueError(
                    "Cannot specify individual timeout parameters "
                    "alongside a timeout tuple."
                )
            if len(timeout) < 2 or len(timeout) > 4:
                raise ValueError("Timeout tuple must contain 2, 3, or 4 elements.")
            self.connect = timeout[0]
            self.read = timeout[1]
            self.write = None if len(timeout) < 3 else timeout[2]
            self.pool = None if len(timeout) < 4 else timeout[3]
        elif not (
            isinstance(connect, UnsetType)
            or isinstance(read, UnsetType)
            or isinstance(write, UnsetType)
            or isinstance(pool, UnsetType)
        ):
            if not isinstance(timeout, UnsetType):
                _validate_optional_number("timeout", timeout)
            self.connect = connect
            self.read = read
            self.write = write
            self.pool = pool
        else:
            if isinstance(timeout, UnsetType):
                raise ValueError(
                    "httpx.Timeout must either include a default, or set all "
                    "four parameters explicitly."
                )
            self.connect = timeout if isinstance(connect, UnsetType) else connect
            self.read = timeout if isinstance(read, UnsetType) else read
            self.write = timeout if isinstance(write, UnsetType) else write
            self.pool = timeout if isinstance(pool, UnsetType) else pool

        for name, value in (
            ("connect", self.connect),
            ("read", self.read),
            ("write", self.write),
            ("pool", self.pool),
        ):
            _validate_optional_number(name, value)

    def as_dict(self) -> dict[str, float | None]:
        return {
            "connect": self.connect,
            "read": self.read,
            "write": self.write,
            "pool": self.pool,
        }

    def __eq__(self, other: typing.Any) -> bool:
        return (
            isinstance(other, self.__class__)
            and self.connect == other.connect
            and self.read == other.read
            and self.write == other.write
            and self.pool == other.pool
        )

    def __repr__(self) -> str:
        class_name = self.__class__.__name__
        if len({self.connect, self.read, self.write, self.pool}) == 1:
            return f"{class_name}(timeout={self.connect})"
        return (
            f"{class_name}(connect={self.connect}, "
            f"read={self.read}, write={self.write}, pool={self.pool})"
        )


class Limits:
    """
    Configuration for limits to various client behaviors.

    **Parameters:**

    * **max_connections** - The maximum number of concurrent connections that may be
            established.
    * **max_keepalive_connections** - Allow the connection pool to maintain
            keep-alive connections below this point. Should be less than or equal
            to `max_connections`.
    * **keepalive_expiry** - Time limit on idle keep-alive connections in seconds.
    """

    def __init__(
        self,
        *,
        max_connections: int | None = None,
        max_keepalive_connections: int | None = None,
        keepalive_expiry: float | None = 5.0,
    ) -> None:
        _validate_non_negative_int("max_connections", max_connections)
        _validate_non_negative_int(
            "max_keepalive_connections", max_keepalive_connections
        )
        _validate_optional_number(
            "keepalive_expiry", keepalive_expiry, allow_negative=False
        )
        self.max_connections = max_connections
        self.max_keepalive_connections = max_keepalive_connections
        self.keepalive_expiry = keepalive_expiry

    def __eq__(self, other: typing.Any) -> bool:
        return (
            isinstance(other, self.__class__)
            and self.max_connections == other.max_connections
            and self.max_keepalive_connections == other.max_keepalive_connections
            and self.keepalive_expiry == other.keepalive_expiry
        )

    def __repr__(self) -> str:
        class_name = self.__class__.__name__
        return (
            f"{class_name}(max_connections={self.max_connections}, "
            f"max_keepalive_connections={self.max_keepalive_connections}, "
            f"keepalive_expiry={self.keepalive_expiry})"
        )


_HTTP_TOKEN_BYTES = (
    b"!#$%&'*+-.^_`|~0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
)
_VALID_HEADER_VALUE_BYTES = bytes(
    b for b in range(256) if not (0x00 <= b <= 0x08 or 0x0A <= b <= 0x1F or b == 0x7F)
)
_FORBIDDEN_PROXY_HEADER_NAMES = frozenset(
    (b"host", b"content-length", b"transfer-encoding")
)


def _validate_proxy_headers(
    raw_headers: list[tuple[bytes, bytes]],
) -> list[tuple[bytes, bytes]]:
    for name, value in raw_headers:
        if not name or name.translate(None, _HTTP_TOKEN_BYTES):
            raise ValueError(f"Invalid proxy header name: {name!r}.")
        if name.lower() in _FORBIDDEN_PROXY_HEADER_NAMES:
            raise ValueError(f"Proxy header {name.decode('ascii')!r} is not allowed.")
        if value and (
            value[0] <= 0x20
            or value[-1] <= 0x20
            or value.translate(None, _VALID_HEADER_VALUE_BYTES)
        ):
            raise ValueError(
                f"Invalid proxy header value for {name.decode('ascii')!r}."
            )
    return list(raw_headers)


class Proxy:
    def __init__(
        self,
        url: URL | str,
        *,
        ssl_context: ssl.SSLContext | None = None,
        auth: tuple[str, str] | None = None,
        headers: HeaderTypes | None = None,
    ) -> None:
        url = URL(url)
        headers = Headers(headers)

        if url.scheme not in ("http", "https", "socks5", "socks5h"):
            raise ValueError(
                f"Unknown scheme for proxy URL {url.copy_with(userinfo=None)!r}"
            )

        if not url.raw_host:
            raise ValueError(
                f"Missing host for proxy URL {url.copy_with(userinfo=None)!r}"
            )

        if ssl_context is not None:
            import ssl

            if not isinstance(ssl_context, ssl.SSLContext):
                raise TypeError(
                    "Proxy 'ssl_context' must be an ssl.SSLContext instance or None, "
                    f"got {type(ssl_context).__name__}."
                )
            if url.scheme != "https":
                raise ValueError(
                    "Proxy 'ssl_context' is only supported for 'https' proxies, "
                    f"not '{url.scheme}'."
                )

        if url.scheme in ("http", "https"):
            _validate_proxy_headers(headers.raw)

        has_proxy_auth_header = url.scheme in ("http", "https") and (
            "proxy-authorization" in headers
            or any(k.lower() == b"proxy-authorization" for k, _ in headers.raw)
        )

        if auth is not None:
            if not isinstance(auth, tuple) or len(auth) != 2:
                raise ValueError(
                    "Proxy auth must be a 2-tuple of (username, password)."
                )
            if not isinstance(auth[0], str) or not isinstance(auth[1], str):
                raise TypeError(
                    "Proxy 'auth' credentials must be a 2-tuple of strings."
                )
            if has_proxy_auth_header:
                raise ValueError(
                    "Cannot specify both proxy 'auth' and a 'Proxy-Authorization'"
                    " header."
                )

        if url._uri_reference.userinfo:
            # Remove any auth credentials from the URL.
            if (
                auth is None
                and not has_proxy_auth_header
                and (url.username or url.password)
            ):
                auth = (url.username, url.password)
            url = url.copy_with(userinfo=None)

        if auth is not None:
            if url.scheme in ("http", "https") and ":" in auth[0]:
                raise ValueError("Proxy auth username must not contain ':'.")
            try:
                auth[0].encode("utf-8")
                auth[1].encode("utf-8")
            except UnicodeEncodeError as exc:
                raise ValueError(
                    f"Proxy auth credentials must be valid UTF-8: {exc}"
                ) from None

        self.url = url
        self.auth = auth
        self.headers = headers
        self.ssl_context = ssl_context

    @property
    def raw_auth(self) -> tuple[bytes, bytes] | None:
        # The proxy authentication as raw bytes.
        return (
            None
            if self.auth is None
            else (self.auth[0].encode("utf-8"), self.auth[1].encode("utf-8"))
        )

    def __repr__(self) -> str:
        # The authentication is represented with the password component masked.
        auth = (self.auth[0], "********") if self.auth else None

        # Build a nice concise representation.
        url_str = f"{str(self.url)!r}"
        auth_str = f", auth={auth!r}" if auth else ""
        headers_str = (
            f", headers={dict(_obfuscate_sensitive_headers(self.headers.items()))!r}"
            if self.headers
            else ""
        )
        return f"Proxy({url_str}{auth_str}{headers_str})"


DEFAULT_TIMEOUT_CONFIG = Timeout(timeout=5.0)
DEFAULT_LIMITS = Limits(max_connections=100, max_keepalive_connections=20)
DEFAULT_MAX_REDIRECTS = 20
