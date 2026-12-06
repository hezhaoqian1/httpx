"""
Custom transports, with nicely configured defaults.

The following additional keyword arguments are currently supported by httpcore...

* uds: str
* local_address: str
* retries: int

Example usages...

# Disable HTTP/2 on a single specific domain.
mounts = {
    "all://": httpx.HTTPTransport(http2=True),
    "all://*example.org": httpx.HTTPTransport()
}

# Using advanced httpcore configuration, with connection retries.
transport = httpx.HTTPTransport(retries=1)
client = httpx.Client(transport=transport)

# Using advanced httpcore configuration, with unix domain sockets.
transport = httpx.HTTPTransport(uds="socket.uds")
client = httpx.Client(transport=transport)
"""

from __future__ import annotations

import inspect
import ipaddress
import math
import re
import sys
import typing
from collections.abc import (
    AsyncIterable,
    AsyncIterator,
    Iterable,
    Iterator,
    Mapping,
    Sized,
)
from types import TracebackType

if typing.TYPE_CHECKING:
    import ssl  # pragma: no cover

    import httpcore  # pragma: no cover

    import httpx  # pragma: no cover

    _SyncStreamBase = httpcore.NetworkStream  # pragma: no cover
    _SyncBackendBase = httpcore.NetworkBackend  # pragma: no cover
else:
    _SyncStreamBase = object
    _SyncBackendBase = object

from ..__version__ import __version__
from .._config import (
    _HTTP_TOKEN_BYTES,
    _VALID_HEADER_VALUE_BYTES,
    DEFAULT_LIMITS,
    Limits,
    Proxy,
    _validate_proxy_headers,
    create_ssl_context,
)
from .._content import (
    AsyncIteratorByteStream,
    ByteStream,
    IteratorByteStream,
    UnattachedStream,
)
from .._decoders import SUPPORTED_DECODERS
from .._exceptions import (
    ConnectError,
    ConnectTimeout,
    LocalProtocolError,
    NetworkError,
    PoolTimeout,
    ProtocolError,
    ProxyError,
    ReadError,
    ReadTimeout,
    RemoteProtocolError,
    TimeoutException,
    UnsupportedProtocol,
    WriteError,
    WriteTimeout,
)
from .._models import (
    Request,
    Response,
    _aclose_stream_iter,
    _close_stream_iter,
    _register_response_stream_fast_paths,
    _shield_cancellation,
)
from .._types import AsyncByteStream, CertTypes, ProxyTypes, SyncByteStream
from .._urls import URL
from .base import AsyncBaseTransport, BaseTransport

T = typing.TypeVar("T", bound="HTTPTransport")
A = typing.TypeVar("A", bound="AsyncHTTPTransport")

SOCKET_OPTION = typing.Union[
    typing.Tuple[int, int, int],
    typing.Tuple[int, int, typing.Union[bytes, bytearray]],
    typing.Tuple[int, int, None, int],
]

__all__ = ["AsyncHTTPTransport", "HTTPTransport"]

HTTPCORE_EXC_MAP: dict[type[Exception], type[httpx.HTTPError]] = {}
_DEFAULT_TIMEOUT_MESSAGES: dict[type[httpx.HTTPError], str] = {
    PoolTimeout: "Timed out waiting to acquire a connection from the pool.",
    ConnectTimeout: "Timed out while connecting to the host.",
    ReadTimeout: "Timed out while receiving data from the host.",
    WriteTimeout: "Timed out while sending data to the host.",
    TimeoutException: "Operation timed out.",
}


def _has_saturated_h2_connection(pool: typing.Any, req: typing.Any) -> bool:
    conns = getattr(pool, "_connections", None)
    if not conns:
        return False
    origin = getattr(getattr(req, "url", None), "origin", None)
    for conn in list(conns):
        can_handle = getattr(conn, "can_handle_request", None)
        if origin is not None and callable(can_handle) and not can_handle(origin):
            continue
        inner = getattr(conn, "_connection", conn)
        max_streams = getattr(inner, "_max_streams", None)
        events = getattr(inner, "_events", None)
        if (
            isinstance(max_streams, int)
            and max_streams > 0
            and isinstance(events, Sized)
            and len(events) >= max_streams
        ):
            return True
    return False


def _format_pool_timeout_message(
    request: Request,
    extensions: typing.Mapping[str, typing.Any],
    limits: Limits,
    *,
    http2: bool = False,
    h2_streams_saturated: bool = False,
) -> str:
    origin = (
        f"{request.url.scheme}://{request.url.netloc.decode('ascii')}"
        if request.url.scheme and request.url.raw_host
        else ""
    )
    details: list[str] = []
    if limits.max_connections is not None:
        details.append(f"max_connections={limits.max_connections}")
    timeout_ext = extensions.get("timeout")
    if isinstance(timeout_ext, Mapping):
        pool_timeout = timeout_ext.get("pool")
        if pool_timeout is not None:
            details.append(f"pool_timeout={pool_timeout}s")
    if h2_streams_saturated:
        details.append("HTTP/2 concurrent streams saturated")
    elif http2:
        details.append("http2=True")
    target = f" for {origin!r}" if origin else ""
    suffix = f" ({', '.join(details)})" if details else ""
    return f"Timed out waiting to acquire a connection from the pool{target}{suffix}."


def _load_httpcore_exceptions() -> dict[type[Exception], type[httpx.HTTPError]]:
    import httpcore

    return {
        httpcore.TimeoutException: TimeoutException,
        httpcore.ConnectTimeout: ConnectTimeout,
        httpcore.ReadTimeout: ReadTimeout,
        httpcore.WriteTimeout: WriteTimeout,
        httpcore.PoolTimeout: PoolTimeout,
        httpcore.NetworkError: NetworkError,
        httpcore.ConnectError: ConnectError,
        httpcore.ReadError: ReadError,
        httpcore.WriteError: WriteError,
        httpcore.ProxyError: ProxyError,
        httpcore.UnsupportedProtocol: UnsupportedProtocol,
        httpcore.ProtocolError: ProtocolError,
        httpcore.LocalProtocolError: LocalProtocolError,
        httpcore.RemoteProtocolError: RemoteProtocolError,
    }


class _MapHttpcoreExceptions:
    __slots__ = ()

    def __enter__(self) -> None:
        global HTTPCORE_EXC_MAP
        if not HTTPCORE_EXC_MAP:
            HTTPCORE_EXC_MAP = _load_httpcore_exceptions()

    def __exit__(
        self,
        exc_type: type[BaseException] | None = None,
        exc_value: BaseException | None = None,
        traceback: TracebackType | None = None,
    ) -> None:
        if exc_value is None or not isinstance(exc_value, Exception):
            return

        mapped_exc = None

        for from_exc, to_exc in HTTPCORE_EXC_MAP.items():
            if not isinstance(exc_value, from_exc):
                continue
            # We want to map to the most specific exception we can find.
            # Eg if `exc` is an `httpcore.ReadTimeout`, we want to map to
            # `httpx.ReadTimeout`, not just `httpx.TimeoutException`.
            if mapped_exc is None or issubclass(to_exc, mapped_exc):
                mapped_exc = to_exc

        if mapped_exc is None:
            return

        message = str(exc_value) or _DEFAULT_TIMEOUT_MESSAGES.get(mapped_exc, "")
        raise mapped_exc(message) from exc_value


_MAP_HTTPCORE_EXCEPTIONS = _MapHttpcoreExceptions()


def map_httpcore_exceptions() -> _MapHttpcoreExceptions:
    return _MAP_HTTPCORE_EXCEPTIONS


def _close_request_stream_on_error(stream: SyncByteStream) -> None:
    if isinstance(stream, IteratorByteStream):
        if (
            stream._is_stream_consumed
            or (
                inspect.isgenerator(stream._stream)
                and inspect.getgeneratorstate(stream._stream) == inspect.GEN_SUSPENDED
            )
            or (
                not stream._is_generator
                and stream._read is None
                and isinstance(stream._stream, Iterator)
            )
        ):
            stream.close()
    elif type(stream) not in (ByteStream, UnattachedStream):
        stream.close()


async def _aclose_request_stream_on_error(stream: AsyncByteStream) -> None:
    if isinstance(stream, AsyncIteratorByteStream):
        if (
            stream._is_stream_consumed
            or (
                inspect.isasyncgen(stream._stream)
                and inspect.getasyncgenstate(stream._stream) == inspect.AGEN_SUSPENDED
            )
            or (
                not stream._is_generator
                and stream._aread is None
                and isinstance(stream._stream, AsyncIterator)
            )
        ):
            with _shield_cancellation():
                await stream.aclose()
    elif type(stream) not in (ByteStream, UnattachedStream):
        with _shield_cancellation():
            await stream.aclose()


class _TrackedSyncRequestStream:
    __slots__ = ("_stream", "_active_iters")

    def __init__(self, stream: SyncByteStream) -> None:
        self._stream = stream
        self._active_iters: list[typing.Iterator[bytes]] = []

    def __iter__(self) -> typing.Iterator[bytes]:
        stream_iter = iter(self._stream)
        self._active_iters.append(stream_iter)
        return stream_iter

    def close_active_iters(self) -> None:
        if not self._active_iters:
            return
        iters = self._active_iters.copy()
        self._active_iters.clear()
        first_exc: BaseException | None = None
        for stream_iter in iters:
            try:
                _close_stream_iter(self._stream, stream_iter)
            except BaseException as exc:
                if first_exc is None:
                    first_exc = exc
        if first_exc is not None:
            raise first_exc


class _TrackedAsyncRequestStream:
    __slots__ = ("_stream", "_active_iters")

    def __init__(self, stream: AsyncByteStream) -> None:
        self._stream = stream
        self._active_iters: list[typing.AsyncIterator[bytes]] = []

    def __aiter__(self) -> typing.AsyncIterator[bytes]:
        stream_iter = aiter(self._stream)
        self._active_iters.append(stream_iter)
        return stream_iter

    async def aclose_active_iters(self) -> None:
        if not self._active_iters:
            return
        iters = self._active_iters.copy()
        self._active_iters.clear()
        first_exc: BaseException | None = None
        for stream_iter in iters:
            try:
                await _aclose_stream_iter(self._stream, stream_iter)
            except BaseException as exc:
                if first_exc is None:
                    first_exc = exc
        if first_exc is not None:
            raise first_exc


def _close_httpcore_response_on_error(resp: typing.Any) -> None:
    close = getattr(resp, "close", None)
    if not callable(close):
        close = getattr(getattr(resp, "stream", None), "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


async def _aclose_httpcore_response_on_error(resp: typing.Any) -> None:
    aclose = getattr(resp, "aclose", None)
    if not callable(aclose):
        aclose = getattr(getattr(resp, "stream", None), "aclose", None)
    if callable(aclose):
        try:
            with _shield_cancellation():
                await aclose()
        except Exception:
            pass


# Signed 32-bit millisecond ceiling of poll(2) / Winsock timeval (2**31 - 1 ms);
# strictly below threading.TIMEOUT_MAX on all supported platforms.
_MAX_FINITE_TIMEOUT = 2_147_483.0


def _normalize_timeout_extension(
    extensions: typing.MutableMapping[str, typing.Any],
    *,
    clamp_negative: bool,
) -> typing.MutableMapping[str, typing.Any]:
    if not extensions or "timeout" not in extensions:
        return extensions
    timeout = extensions["timeout"]
    if type(timeout) is dict:
        for value in timeout.values():
            if not (type(value) is float and 0.0 <= value <= _MAX_FINITE_TIMEOUT):
                break
        else:
            return extensions
    elif timeout is None:
        normalized = dict(extensions)
        normalized.pop("timeout", None)
        return normalized
    elif not isinstance(timeout, Mapping):
        raise TypeError(
            "Invalid 'timeout' extension: expected a mapping or None, "
            f"got {type(timeout).__name__}."
        )

    updated: dict[str, typing.Any] | None = None
    for key, value in timeout.items():
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise TypeError(f"Invalid timeout value for {key!r}: {value!r}")
        if isinstance(value, float) and math.isnan(value):
            raise ValueError(f"Timeout value for {key!r} must not be NaN.")
        if value > _MAX_FINITE_TIMEOUT:
            if updated is None:
                updated = dict(timeout)
            updated[key] = None
        elif clamp_negative and value < 0:
            if updated is None:
                updated = dict(timeout)
            updated[key] = 0.0

    if updated is None:
        return extensions

    normalized = dict(extensions)
    normalized["timeout"] = updated
    return normalized


_ASCII_SNI_HOSTNAME_MATCH = re.compile(
    r"[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63})*\.?\Z",
    re.ASCII,
).match
_COMMON_HTTP_METHODS = frozenset(
    ("GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS")
)
_COMMON_METHOD_BYTES: dict[str, bytes] = {
    "GET": b"GET",
    "POST": b"POST",
    "PUT": b"PUT",
    "DELETE": b"DELETE",
    "PATCH": b"PATCH",
    "HEAD": b"HEAD",
    "OPTIONS": b"OPTIONS",
}
_HTTPCORE_FAST_REQ_CLS: typing.Any = None
_HTTPCORE_FAST_URL_CLS: typing.Any = None


def _ensure_httpcore_fast_ctor(req_cls: typing.Any, url_cls: typing.Any) -> bool:
    global _HTTPCORE_FAST_REQ_CLS, _HTTPCORE_FAST_URL_CLS
    if req_cls is _HTTPCORE_FAST_REQ_CLS and url_cls is _HTTPCORE_FAST_URL_CLS:
        return True
    try:
        probe_url = url_cls(scheme=b"http", host=b"a", port=None, target=b"/")
        probe_req = req_cls(
            method="GET",
            url=probe_url,
            headers=[],
            content=ByteStream(b""),
            extensions={},
        )
        ok = set(probe_url.__dict__) == {"scheme", "host", "port", "target"} and set(
            probe_req.__dict__
        ) == {"method", "url", "headers", "stream", "extensions"}
    except Exception:
        return False
    if ok:
        _HTTPCORE_FAST_REQ_CLS = req_cls
        _HTTPCORE_FAST_URL_CLS = url_cls
    return ok


def _build_httpcore_request(
    req_cls: typing.Any,
    url_cls: typing.Any,
    method: str,
    raw_scheme: bytes,
    raw_host: bytes,
    port: int | None,
    raw_path: bytes,
    raw_headers: list[tuple[bytes, bytes]],
    content: typing.Iterable[bytes] | typing.AsyncIterable[bytes],
    extensions: typing.MutableMapping[str, typing.Any],
) -> typing.Any:
    if (
        req_cls is _HTTPCORE_FAST_REQ_CLS
        and url_cls is _HTTPCORE_FAST_URL_CLS
        and type(method) is str
        and type(raw_scheme) is bytes
        and type(raw_host) is bytes
        and type(raw_path) is bytes
        and type(raw_headers) is list
        and type(extensions) is dict
    ):
        url_target: bytes | None
        if "target" in extensions:
            ext_target = extensions["target"]
            if type(ext_target) is bytes:
                url_target = ext_target
            elif type(ext_target) is str:
                url_target = ext_target.encode("ascii")
            else:
                url_target = None
        else:
            url_target = raw_path
        if url_target is not None:
            hc_url = url_cls.__new__(url_cls)
            hc_url.scheme = raw_scheme
            hc_url.host = raw_host
            hc_url.port = port
            hc_url.target = url_target
            hc_req = req_cls.__new__(req_cls)
            hc_req.method = _COMMON_METHOD_BYTES.get(method) or method.encode("ascii")
            hc_req.url = hc_url
            hc_req.headers = raw_headers
            hc_req.stream = content
            hc_req.extensions = extensions
            return hc_req
    return req_cls(
        method=method,
        url=url_cls(
            scheme=raw_scheme,
            host=raw_host,
            port=port,
            target=raw_path,
        ),
        headers=raw_headers,
        content=content,
        extensions=extensions,
    )


_HTTP_TOKEN_STR_MATCH = re.compile(
    r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+\Z",
    re.ASCII,
).match
_HTTP_TARGET_BYTES = bytes(range(0x21, 0x7F))
_VALID_HOST_BYTES = bytes(b for b in range(0x21, 0x7F) if b not in b"@/?#\\")
_DEFAULT_ACCEPT_ENCODING_BYTES = ", ".join(
    key for key in SUPPORTED_DECODERS if key != "identity"
).encode("ascii")
_DEFAULT_USER_AGENT_BYTES = f"python-httpx/{__version__}".encode("ascii")
_EMPTY_BYTES_SET: frozenset[bytes] = frozenset()
_ACCEPT_SAFE_VALUES: frozenset[bytes] = frozenset(
    (b"*/*", b"application/json", b"text/plain", b"text/html")
)
_ACCEPT_ENCODING_SAFE_VALUES: frozenset[bytes] = frozenset(
    (
        _DEFAULT_ACCEPT_ENCODING_BYTES,
        b"gzip, deflate",
        b"gzip, deflate, br",
        b"gzip, deflate, br, zstd",
        b"identity",
    )
)
_CONNECTION_SAFE_VALUES: frozenset[bytes] = frozenset((b"keep-alive", b"close"))
_USER_AGENT_SAFE_VALUES: frozenset[bytes] = frozenset((_DEFAULT_USER_AGENT_BYTES,))
_CONTENT_TYPE_SAFE_VALUES: frozenset[bytes] = frozenset(
    (
        b"application/json",
        b"application/json; charset=utf-8",
        b"application/x-www-form-urlencoded",
        b"text/plain",
        b"text/plain; charset=utf-8",
        b"application/octet-stream",
    )
)
_SAFE_HEADER_ALLOWED_VALUES: dict[bytes, frozenset[bytes]] = {
    b"Accept": _ACCEPT_SAFE_VALUES,
    b"accept": _ACCEPT_SAFE_VALUES,
    b"Accept-Encoding": _ACCEPT_ENCODING_SAFE_VALUES,
    b"accept-encoding": _ACCEPT_ENCODING_SAFE_VALUES,
    b"Connection": _CONNECTION_SAFE_VALUES,
    b"connection": _CONNECTION_SAFE_VALUES,
    b"User-Agent": _USER_AGENT_SAFE_VALUES,
    b"user-agent": _USER_AGENT_SAFE_VALUES,
    b"Content-Type": _CONTENT_TYPE_SAFE_VALUES,
    b"content-type": _CONTENT_TYPE_SAFE_VALUES,
    b"Authorization": _EMPTY_BYTES_SET,
    b"authorization": _EMPTY_BYTES_SET,
    b"Cookie": _EMPTY_BYTES_SET,
    b"cookie": _EMPTY_BYTES_SET,
}


def _validate_outbound_method_and_headers(
    method: str,
    raw_headers: list[tuple[bytes, bytes]],
) -> None:
    if method not in _COMMON_HTTP_METHODS and _HTTP_TOKEN_STR_MATCH(method) is None:
        raise LocalProtocolError(f"Invalid HTTP method: {method!r}")
    for name, value in raw_headers:
        if not name or name.translate(None, _HTTP_TOKEN_BYTES):
            raise LocalProtocolError(f"Invalid HTTP header name: {name!r}")
        if value and (
            value[0] <= 0x20
            or value[-1] <= 0x20
            or value.translate(None, _VALID_HEADER_VALUE_BYTES)
        ):
            raise LocalProtocolError(
                f"Invalid HTTP header value for {name!r}: {value!r}"
            )


def _validate_outbound_http_request(
    method: str,
    target: typing.Any,
    raw_headers: list[tuple[bytes, bytes]],
) -> bool:
    if method not in _COMMON_HTTP_METHODS and _HTTP_TOKEN_STR_MATCH(method) is None:
        raise LocalProtocolError(f"Invalid HTTP method: {method!r}")
    if type(target) is bytes:
        target_bytes = target
    elif isinstance(target, bytes):
        target_bytes = bytes.translate(target, None)
    elif isinstance(target, str):
        try:
            target_bytes = target.encode("ascii")
        except UnicodeEncodeError as exc:
            raise LocalProtocolError(
                f"Invalid HTTP request target: {target!r}"
            ) from exc
    else:
        raise LocalProtocolError(f"Invalid HTTP request target: {target!r}")
    if not target_bytes or target_bytes.translate(None, _HTTP_TARGET_BYTES):
        raise LocalProtocolError(f"Invalid HTTP request target: {target!r}")

    host_count = 0
    content_length: bytes | None = None
    has_transfer_encoding = False
    has_proxy_auth = False
    values: list[bytes] | None = None
    extra_names: list[bytes] | None = None
    safe_map = _SAFE_HEADER_ALLOWED_VALUES
    valid_host_bytes = _VALID_HOST_BYTES
    bytes_type = bytes
    for name, value in raw_headers:
        if type(name) is bytes_type and type(value) is bytes_type:
            if name in safe_map:
                if value in safe_map[name]:
                    continue
                if value:
                    if value[0] <= 0x20 or value[-1] <= 0x20:
                        raise LocalProtocolError(
                            f"Invalid HTTP header value for {name!r}: {value!r}"
                        )
                    if values is None:
                        values = [value]
                    else:
                        values.append(value)
                continue
            if name == b"Host" or name == b"host":
                host_count += 1
                if host_count > 1:
                    raise LocalProtocolError("Duplicate Host header.")
                if value and value.translate(None, valid_host_bytes):
                    raise LocalProtocolError(f"Invalid Host header value: {value!r}")
                continue
            if name == b"Content-Length" or name == b"content-length":
                if not value.isdigit():
                    if value and (value[0] <= 0x20 or value[-1] <= 0x20):
                        raise LocalProtocolError(
                            f"Invalid HTTP header value for {name!r}: {value!r}"
                        )
                    raise LocalProtocolError(
                        f"Invalid Content-Length header: {value!r}"
                    )
                if content_length is not None and value != content_length:
                    raise LocalProtocolError("Conflicting Content-Length headers.")
                content_length = value
                continue
        else:
            name = bytes_type.translate(name, None)
            value = bytes_type.translate(value, None)
        if not name:
            raise LocalProtocolError(f"Invalid HTTP header name: {name!r}")
        if extra_names is None:
            extra_names = [name]
        else:
            extra_names.append(name)
        if value:
            if value[0] <= 0x20 or value[-1] <= 0x20:
                raise LocalProtocolError(
                    f"Invalid HTTP header value for {name!r}: {value!r}"
                )
            if values is None:
                values = [value]
            else:
                values.append(value)
        name_len = len(name)
        if name_len == 4 or name_len == 14 or name_len == 17 or name_len == 19:
            lower_name = name.lower()
            if lower_name == b"host":
                host_count += 1
                if host_count > 1:
                    raise LocalProtocolError("Duplicate Host header.")
                if value and value.translate(None, valid_host_bytes):
                    raise LocalProtocolError(f"Invalid Host header value: {value!r}")
            elif lower_name == b"content-length":
                if not value.isdigit():
                    raise LocalProtocolError(
                        f"Invalid Content-Length header: {value!r}"
                    )
                if content_length is not None and value != content_length:
                    raise LocalProtocolError("Conflicting Content-Length headers.")
                content_length = value
            elif lower_name == b"transfer-encoding":
                has_transfer_encoding = True
            elif lower_name == b"proxy-authorization":
                has_proxy_auth = True
    if extra_names is not None and bytes_type.translate(
        extra_names[0] if len(extra_names) == 1 else b"".join(extra_names),
        None,
        _HTTP_TOKEN_BYTES,
    ):
        bad_names = [
            n for n in extra_names if bytes_type.translate(n, None, _HTTP_TOKEN_BYTES)
        ]
        raise LocalProtocolError(f"Invalid HTTP header name: {bad_names[0]!r}")
    if values is not None and bytes_type.translate(
        values[0] if len(values) == 1 else b"".join(values),
        None,
        _VALID_HEADER_VALUE_BYTES,
    ):
        bad_vals = [
            (n, v)
            for n, v in raw_headers
            if bytes_type.translate(v, None, _VALID_HEADER_VALUE_BYTES)
        ]
        bad_name, bad_val = bad_vals[0]
        raise LocalProtocolError(
            f"Invalid HTTP header value for {bad_name!r}: {bad_val!r}"
        )
    if host_count == 0:
        raise LocalProtocolError("Missing mandatory Host header.")
    if has_transfer_encoding and content_length is not None:
        raise LocalProtocolError(
            "Cannot send both Content-Length and Transfer-Encoding headers."
        )
    return has_proxy_auth


def _strip_proxy_authorization(
    raw_headers: list[tuple[bytes, bytes]],
) -> list[tuple[bytes, bytes]]:
    return [
        (k, v)
        for k, v in raw_headers
        if not (len(k) == 19 and k.lower() == b"proxy-authorization")
    ]


def _normalize_request_extensions(
    extensions: typing.MutableMapping[str, typing.Any],
    *,
    clamp_negative: bool,
    strip_sni_hostname: bool = False,
) -> typing.MutableMapping[str, typing.Any]:
    normalized = _normalize_timeout_extension(extensions, clamp_negative=clamp_negative)
    if not normalized or "sni_hostname" not in normalized:
        return normalized
    sni_hostname = normalized["sni_hostname"]
    if sni_hostname is None:
        if strip_sni_hostname:
            if normalized is extensions:
                normalized = dict(extensions)
            normalized.pop("sni_hostname", None)
        return normalized
    if isinstance(sni_hostname, (bytes, bytearray, memoryview)):
        try:
            decoded_sni = bytes(sni_hostname).decode("ascii")
        except UnicodeDecodeError as exc:
            raise ConnectError(f"Invalid sni_hostname: {exc}") from exc
        if not strip_sni_hostname:
            if normalized is extensions:
                normalized = dict(extensions)
            normalized["sni_hostname"] = decoded_sni
    elif isinstance(sni_hostname, str):
        decoded_sni = sni_hostname
    else:
        raise ConnectError(f"Invalid sni_hostname type: {type(sni_hostname).__name__}")
    if decoded_sni and not (
        len(decoded_sni) <= 255 and _ASCII_SNI_HOSTNAME_MATCH(decoded_sni) is not None
    ):
        if "\x00" in decoded_sni:
            raise ConnectError("Invalid sni_hostname: embedded null byte")
        if ":" in decoded_sni:
            ipv6_candidate = (
                decoded_sni[1:-1]
                if decoded_sni.startswith("[") and decoded_sni.endswith("]")
                else decoded_sni
            )
            try:
                ipv6 = ipaddress.IPv6Address(ipv6_candidate)
            except ValueError as exc:
                raise ConnectError(f"Invalid sni_hostname: {exc}") from exc
            if ipv6.scope_id is not None:
                raise ConnectError(
                    f"Invalid sni_hostname: scope ID not allowed ({decoded_sni!r})"
                )
        else:
            try:
                encoded_sni = decoded_sni.encode("idna")
            except UnicodeError as exc:
                raise ConnectError(f"Invalid sni_hostname: {exc}") from exc
            if len(encoded_sni) > 255:
                raise ConnectError(
                    "Invalid sni_hostname: encoded length exceeds 255 bytes"
                )
            if _ASCII_SNI_HOSTNAME_MATCH(encoded_sni.decode("ascii")) is None:
                raise ConnectError(f"Invalid sni_hostname: {decoded_sni!r}")
    if strip_sni_hostname:
        if normalized is extensions:
            normalized = dict(extensions)
        normalized.pop("sni_hostname", None)
    return normalized


class _TimeoutGuardedSyncStream(_SyncStreamBase):
    __slots__ = ("_stream",)

    def __init__(self, stream: httpcore.NetworkStream) -> None:
        self._stream = stream

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        if timeout is not None and timeout <= 0:
            import httpcore

            raise httpcore.ReadTimeout()
        return self._stream.read(max_bytes, timeout=timeout)

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        if not buffer:
            return
        if timeout is not None and timeout <= 0:
            import httpcore

            raise httpcore.WriteTimeout()
        self._stream.write(buffer, timeout=timeout)

    def close(self) -> None:
        self._stream.close()

    def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.NetworkStream:
        if timeout is not None and timeout <= 0:
            import httpcore

            self.close()
            raise httpcore.ConnectTimeout()
        tls_stream = self._stream.start_tls(
            ssl_context=ssl_context,
            server_hostname=server_hostname,
            timeout=timeout,
        )
        return _TimeoutGuardedSyncStream(tls_stream)

    def get_extra_info(self, info: str) -> typing.Any:
        return self._stream.get_extra_info(info)


class _TimeoutGuardedSyncBackend(_SyncBackendBase):
    __slots__ = ("_backend",)

    def __init__(self, backend: httpcore.NetworkBackend) -> None:
        self._backend = backend

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: typing.Iterable[SOCKET_OPTION] | None = None,
    ) -> httpcore.NetworkStream:
        if timeout is not None and timeout <= 0:
            import httpcore

            raise httpcore.ConnectTimeout()
        stream = self._backend.connect_tcp(
            host=host,
            port=port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )
        return _TimeoutGuardedSyncStream(stream)

    def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: typing.Iterable[SOCKET_OPTION] | None = None,
    ) -> httpcore.NetworkStream:
        if timeout is not None and timeout <= 0:
            import httpcore

            raise httpcore.ConnectTimeout()
        stream = self._backend.connect_unix_socket(
            path=path,
            timeout=timeout,
            socket_options=socket_options,
        )
        return _TimeoutGuardedSyncStream(stream)

    def sleep(self, seconds: float) -> None:
        self._backend.sleep(seconds)


class ResponseStream(SyncByteStream):
    def __init__(self, httpcore_stream: typing.Iterable[bytes]) -> None:
        self._httpcore_stream = httpcore_stream
        self._iter_gen: typing.Generator[bytes, None, None] | None = None

    def __iter__(self) -> typing.Iterator[bytes]:
        gen = self._iter()
        self._iter_gen = gen
        return gen

    def _iter(self) -> typing.Generator[bytes, None, None]:
        with _MAP_HTTPCORE_EXCEPTIONS:
            stream_iter = iter(self._httpcore_stream)
            try:
                for part in stream_iter:
                    yield part
            finally:
                self._iter_gen = None
                _close_stream_iter(self._httpcore_stream, stream_iter)

    def close(self) -> None:
        iter_gen = self._iter_gen
        if iter_gen is not None and not getattr(iter_gen, "gi_running", False):
            self._iter_gen = None
        else:
            iter_gen = None
        try:
            if iter_gen is not None:
                iter_gen.close()
        finally:
            if hasattr(self._httpcore_stream, "close"):
                with _MAP_HTTPCORE_EXCEPTIONS:
                    self._httpcore_stream.close()


def _validate_retries(retries: int) -> int:
    if isinstance(retries, bool) or not isinstance(retries, int):
        raise TypeError(
            f"Invalid type for 'retries'. Expected int, got {type(retries).__name__}."
        )
    if retries < 0:
        raise ValueError("'retries' must be non-negative.")
    return retries


def _validate_proxy(proxy: ProxyTypes | None) -> Proxy | None:
    if proxy is None:
        return None
    if isinstance(proxy, (str, URL)):
        return Proxy(url=proxy)
    if not isinstance(proxy, Proxy):
        raise TypeError(
            "Invalid type for 'proxy'. Expected str, URL, or Proxy,"
            f" got {type(proxy).__name__}."
        )
    return proxy


def _validate_http_versions(http1: bool, http2: bool) -> None:
    if not http1 and not http2:
        raise ValueError("At least one of 'http1' or 'http2' must be enabled.")
    if http2:
        try:
            import h2  # noqa
        except ImportError:
            raise ImportError(
                "Using http2=True, but the 'h2' package is not installed. "
                "Make sure to install httpx using `pip install httpx[http2]`."
            ) from None


def _validate_limits(limits: Limits) -> Limits:
    if not isinstance(limits, Limits):
        raise TypeError(
            f"Invalid type for 'limits'. Expected Limits, got {type(limits).__name__}."
        )
    return limits


def _validate_local_address(local_address: str | None) -> str | None:
    if local_address is None:
        return None
    if not isinstance(local_address, str):
        raise TypeError(
            "Invalid type for 'local_address'. Expected str,"
            f" got {type(local_address).__name__}."
        )
    if "\x00" in local_address:
        raise ValueError("Invalid 'local_address': must not contain NUL bytes.")
    return local_address


def _validate_uds(uds: str | None) -> str | None:
    if uds is None:
        return None
    if not isinstance(uds, str):
        raise TypeError(
            f"Invalid type for 'uds'. Expected str, got {type(uds).__name__}."
        )
    if "\x00" in uds:
        raise ValueError("Invalid 'uds': must not contain NUL bytes.")
    return uds


def _normalize_socket_options(
    socket_options: typing.Iterable[SOCKET_OPTION] | None,
) -> tuple[SOCKET_OPTION, ...] | None:
    if socket_options is None:
        return None
    if isinstance(
        socket_options, (str, bytes, bytearray, memoryview, Mapping)
    ) or not isinstance(socket_options, Iterable):
        raise TypeError(
            "Invalid type for 'socket_options'. Expected an iterable of socket "
            f"option tuples or None, got {type(socket_options).__name__}."
        )
    normalized: list[SOCKET_OPTION] = []
    for item in socket_options:
        if not isinstance(item, tuple):
            raise TypeError(
                "Invalid socket option item. Expected a tuple of length 3 or 4, "
                f"got {type(item).__name__}."
            )
        if len(item) not in (3, 4):
            raise ValueError(
                "Invalid socket option item. Expected a tuple of length 3 or 4, "
                f"got length {len(item)}."
            )
        normalized.append(item)
    return tuple(normalized)


_COMMON_SCHEME_BYTES: dict[str, bytes] = {
    "http": b"http",
    "https": b"https",
    "ws": b"ws",
    "wss": b"wss",
}


class HTTPTransport(BaseTransport):
    def __init__(
        self,
        verify: ssl.SSLContext | str | bool = True,
        cert: CertTypes | None = None,
        trust_env: bool = True,
        http1: bool = True,
        http2: bool = False,
        limits: Limits = DEFAULT_LIMITS,
        proxy: ProxyTypes | None = None,
        uds: str | None = None,
        local_address: str | None = None,
        retries: int = 0,
        socket_options: typing.Iterable[SOCKET_OPTION] | None = None,
    ) -> None:
        retries = _validate_retries(retries)
        _validate_http_versions(http1, http2)
        limits = _validate_limits(limits)
        proxy = _validate_proxy(proxy)
        uds = _validate_uds(uds)
        local_address = _validate_local_address(local_address)
        socket_options = _normalize_socket_options(socket_options)

        import httpcore

        self._httpcore_request = httpcore.Request
        self._httpcore_url = httpcore.URL
        _ensure_httpcore_fast_ctor(httpcore.Request, httpcore.URL)

        ssl_context = create_ssl_context(verify=verify, cert=cert, trust_env=trust_env)

        self._limits = limits
        self._http2 = http2
        self._proxy_scheme: str | None = proxy.url.scheme if proxy is not None else None
        self._proxy_port: int | None = proxy.url.port if proxy is not None else None
        sync_network_backend = _TimeoutGuardedSyncBackend(httpcore.SyncBackend())
        if proxy is None:
            self._pool = httpcore.ConnectionPool(
                ssl_context=ssl_context,
                max_connections=limits.max_connections,
                max_keepalive_connections=limits.max_keepalive_connections,
                keepalive_expiry=limits.keepalive_expiry,
                http1=http1,
                http2=http2,
                uds=uds,
                local_address=local_address,
                retries=retries,
                socket_options=socket_options,
                network_backend=sync_network_backend,
            )
        elif proxy.url.scheme in ("http", "https"):
            proxy_ssl_context = (
                create_ssl_context(verify=True, trust_env=trust_env)
                if proxy.url.scheme == "https" and proxy.ssl_context is None
                else proxy.ssl_context
            )
            proxy_headers = _validate_proxy_headers(proxy.headers.raw)
            proxy_auth = (
                None if "proxy-authorization" in proxy.headers else proxy.raw_auth
            )
            self._pool = httpcore.HTTPProxy(
                proxy_url=httpcore.URL(
                    scheme=proxy.url.raw_scheme,
                    host=proxy.url.raw_host,
                    port=proxy.url.port,
                    target=proxy.url.raw_path,
                ),
                proxy_auth=proxy_auth,
                proxy_headers=proxy_headers,
                ssl_context=ssl_context,
                proxy_ssl_context=proxy_ssl_context,
                max_connections=limits.max_connections,
                max_keepalive_connections=limits.max_keepalive_connections,
                keepalive_expiry=limits.keepalive_expiry,
                http1=http1,
                http2=http2,
                uds=uds,
                local_address=local_address,
                retries=retries,
                socket_options=socket_options,
                network_backend=sync_network_backend,
            )
        elif proxy.url.scheme in ("socks5", "socks5h"):
            try:
                import socksio  # noqa
            except ImportError:  # pragma: no cover
                raise ImportError(
                    "Using SOCKS proxy, but the 'socksio' package is not installed. "
                    "Make sure to install httpx using `pip install httpx[socks]`."
                ) from None

            self._pool = httpcore.SOCKSProxy(
                proxy_url=httpcore.URL(
                    scheme=proxy.url.raw_scheme,
                    host=proxy.url.raw_host,
                    port=proxy.url.port,
                    target=proxy.url.raw_path,
                ),
                proxy_auth=proxy.raw_auth,
                ssl_context=ssl_context,
                max_connections=limits.max_connections,
                max_keepalive_connections=limits.max_keepalive_connections,
                keepalive_expiry=limits.keepalive_expiry,
                http1=http1,
                http2=http2,
                retries=retries,
                network_backend=sync_network_backend,
            )
        else:  # pragma: no cover
            raise ValueError(
                "Proxy protocol must be either 'http', 'https', 'socks5', or 'socks5h',"
                f" but got {proxy.url.scheme!r}."
            )

    def __enter__(self: T) -> T:  # Use generics for subclass support.
        self._pool.__enter__()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None = None,
        exc_value: BaseException | None = None,
        traceback: TracebackType | None = None,
    ) -> None:
        with _MAP_HTTPCORE_EXCEPTIONS:
            self._pool.__exit__(exc_type, exc_value, traceback)

    def handle_request(
        self,
        request: Request,
    ) -> Response:
        if type(request.stream) is not ByteStream and not isinstance(
            request.stream, SyncByteStream
        ):
            raise RuntimeError(
                "Attempted to send an async request with an HTTPTransport instance."
            )
        req_stream = request.stream
        is_bytestream = type(req_stream) is ByteStream

        extensions: typing.Mapping[str, typing.Any] = request.extensions
        req: typing.Any = None
        tracked_stream: _TrackedSyncRequestStream | None = None
        try:
            url = request.url
            if type(url) is URL:
                ref: typing.Any = url._uri_reference
                raw_scheme = _COMMON_SCHEME_BYTES.get(ref.scheme) or ref.scheme.encode(
                    "ascii"
                )
                raw_host = ref.host.encode("ascii")
                port = ref.port
            else:
                ref = None
                raw_scheme = url.raw_scheme
                raw_host = url.raw_host
                port = url.port
            if raw_scheme in (b"http", b"https", b"ws", b"wss") and not raw_host:
                raise LocalProtocolError("Request URL is missing a host.")
            if port is not None and not (0 <= port <= 65535):
                raise ConnectError(f"Invalid port: {port}")
            if self._proxy_port is not None and not (0 <= self._proxy_port <= 65535):
                raise ConnectError(f"Invalid proxy port: {self._proxy_port}")
            extensions = _normalize_request_extensions(
                request.extensions,
                clamp_negative=True,
                strip_sni_hostname=self._proxy_scheme == "https",
            )
            raw_headers = request.headers.raw
            if ref is not None:
                raw_path_str = ref.path or "/"
                if ref.query is not None:
                    raw_path_str = f"{raw_path_str}?{ref.query}"
                raw_path = raw_path_str.encode("ascii")
            else:
                raw_path = url.raw_path
            target = extensions["target"] if "target" in extensions else raw_path
            has_proxy_auth = _validate_outbound_http_request(
                request.method, target, raw_headers
            )
            if has_proxy_auth and not (
                self._proxy_scheme in ("http", "https") and raw_scheme == b"http"
            ):
                raw_headers = _strip_proxy_authorization(raw_headers)
            req_content: typing.Iterable[bytes]
            if is_bytestream:
                req_content = req_stream
            else:
                tracked_stream = _TrackedSyncRequestStream(req_stream)
                req_content = tracked_stream
            req = _build_httpcore_request(
                self._httpcore_request,
                self._httpcore_url,
                request.method,
                raw_scheme,
                raw_host,
                port,
                raw_path,
                raw_headers,
                req_content,
                extensions,
            )
            with _MAP_HTTPCORE_EXCEPTIONS:
                resp = self._pool.handle_request(req)
        except BaseException as exc:
            try:
                if tracked_stream is not None:
                    tracked_stream.close_active_iters()
            finally:
                try:
                    _close_request_stream_on_error(request.stream)
                finally:
                    request._mark_stream_closed(request.stream)
            if isinstance(exc, PoolTimeout):
                cause = exc.__cause__
                if cause is not None and not str(cause):
                    h2_saturated = self._http2 and _has_saturated_h2_connection(
                        self._pool, req
                    )
                    raise PoolTimeout(
                        _format_pool_timeout_message(
                            request,
                            extensions,
                            self._limits,
                            http2=self._http2,
                            h2_streams_saturated=h2_saturated,
                        ),
                        request=request,
                    ) from cause
                exc._request = request
            elif (
                self._http2
                and isinstance(exc, LocalProtocolError)
                and exc.__cause__ is not None
                and "max outbound streams" in str(exc).lower()
            ):
                raise LocalProtocolError(
                    f"{exc} (HTTP/2 concurrent stream limit reached).",
                    request=request,
                ) from exc.__cause__
            if isinstance(exc, UnicodeError) and not isinstance(
                exc, (UnicodeEncodeError, UnicodeDecodeError)
            ):
                raise ConnectError(str(exc)) from exc
            raise

        try:
            if tracked_stream is not None:
                tracked_stream.close_active_iters()
            resp_stream = resp.stream
            resp_stream_type = type(resp_stream)
            if (
                type(resp_stream_type) is not type
                or getattr(resp_stream_type, "__iter__", None) is None
            ) and not isinstance(resp_stream, Iterable):
                raise RuntimeError(
                    "Expected a sync iterable response stream from pool."
                )
            return Response(
                status_code=resp.status,
                headers=resp.headers,
                stream=ResponseStream(typing.cast(typing.Iterable[bytes], resp_stream)),
                extensions=resp.extensions,
            )
        except BaseException:
            try:
                _close_httpcore_response_on_error(resp)
            finally:
                try:
                    _close_request_stream_on_error(request.stream)
                finally:
                    request._mark_stream_closed(request.stream)
            raise

    def close(self) -> None:
        with _MAP_HTTPCORE_EXCEPTIONS:
            self._pool.close()


class AsyncResponseStream(AsyncByteStream):
    def __init__(self, httpcore_stream: typing.AsyncIterable[bytes]) -> None:
        self._httpcore_stream = httpcore_stream
        self._aiter_gen: typing.AsyncGenerator[bytes, None] | None = None

    def __aiter__(self) -> typing.AsyncIterator[bytes]:
        gen = self._aiter()
        self._aiter_gen = gen
        return gen

    async def _aiter(self) -> typing.AsyncGenerator[bytes, None]:
        with _MAP_HTTPCORE_EXCEPTIONS:
            stream_iter = aiter(self._httpcore_stream)
            try:
                async for part in stream_iter:
                    yield part
            finally:
                self._aiter_gen = None
                await _aclose_stream_iter(self._httpcore_stream, stream_iter)

    async def _aclose_unshielded(self) -> None:
        aiter_gen = self._aiter_gen
        if aiter_gen is not None and not getattr(aiter_gen, "ag_running", False):
            self._aiter_gen = None
        else:
            aiter_gen = None
        if aiter_gen is not None:
            try:
                with _shield_cancellation():
                    await aiter_gen.aclose()
            finally:
                if hasattr(self._httpcore_stream, "aclose"):
                    with _MAP_HTTPCORE_EXCEPTIONS:
                        with _shield_cancellation():
                            await self._httpcore_stream.aclose()
        elif hasattr(self._httpcore_stream, "aclose"):
            with _MAP_HTTPCORE_EXCEPTIONS:
                await self._httpcore_stream.aclose()

    async def aclose(self) -> None:
        aiter_gen = self._aiter_gen
        if aiter_gen is not None and not getattr(aiter_gen, "ag_running", False):
            self._aiter_gen = None
        else:
            aiter_gen = None
        try:
            if aiter_gen is not None:
                with _shield_cancellation():
                    await aiter_gen.aclose()
        finally:
            if hasattr(self._httpcore_stream, "aclose"):
                with _MAP_HTTPCORE_EXCEPTIONS:
                    with _shield_cancellation():
                        await self._httpcore_stream.aclose()

    _httpx_builtin_aclose = aclose


_register_response_stream_fast_paths(
    ResponseStream, AsyncResponseStream, _MAP_HTTPCORE_EXCEPTIONS
)


class AsyncHTTPTransport(AsyncBaseTransport):
    def __init__(
        self,
        verify: ssl.SSLContext | str | bool = True,
        cert: CertTypes | None = None,
        trust_env: bool = True,
        http1: bool = True,
        http2: bool = False,
        limits: Limits = DEFAULT_LIMITS,
        proxy: ProxyTypes | None = None,
        uds: str | None = None,
        local_address: str | None = None,
        retries: int = 0,
        socket_options: typing.Iterable[SOCKET_OPTION] | None = None,
        network_backend: httpcore.AsyncNetworkBackend | None = None,
    ) -> None:
        retries = _validate_retries(retries)
        _validate_http_versions(http1, http2)
        limits = _validate_limits(limits)
        proxy = _validate_proxy(proxy)
        uds = _validate_uds(uds)
        local_address = _validate_local_address(local_address)
        socket_options = _normalize_socket_options(socket_options)

        import httpcore

        self._httpcore_request = httpcore.Request
        self._httpcore_url = httpcore.URL
        _ensure_httpcore_fast_ctor(httpcore.Request, httpcore.URL)

        ssl_context = create_ssl_context(verify=verify, cert=cert, trust_env=trust_env)
        self._uds = (
            uds if proxy is None or proxy.url.scheme in ("http", "https") else None
        )
        self._limits = limits
        self._http2 = http2
        self._proxy_scheme: str | None = proxy.url.scheme if proxy is not None else None
        self._proxy_port: int | None = proxy.url.port if proxy is not None else None

        if proxy is None:
            self._pool = httpcore.AsyncConnectionPool(
                ssl_context=ssl_context,
                max_connections=limits.max_connections,
                max_keepalive_connections=limits.max_keepalive_connections,
                keepalive_expiry=limits.keepalive_expiry,
                http1=http1,
                http2=http2,
                uds=uds,
                local_address=local_address,
                retries=retries,
                socket_options=socket_options,
                network_backend=network_backend,
            )
        elif proxy.url.scheme in ("http", "https"):
            proxy_ssl_context = (
                create_ssl_context(verify=True, trust_env=trust_env)
                if proxy.url.scheme == "https" and proxy.ssl_context is None
                else proxy.ssl_context
            )
            proxy_network_backend = (
                None
                if proxy.url.scheme == "https"
                and sys.version_info < (3, 11)
                and getattr(network_backend, "_is_httpx_asyncio_backend", False)
                else network_backend
            )
            proxy_headers = _validate_proxy_headers(proxy.headers.raw)
            proxy_auth = (
                None if "proxy-authorization" in proxy.headers else proxy.raw_auth
            )
            self._pool = httpcore.AsyncHTTPProxy(
                proxy_url=httpcore.URL(
                    scheme=proxy.url.raw_scheme,
                    host=proxy.url.raw_host,
                    port=proxy.url.port,
                    target=proxy.url.raw_path,
                ),
                proxy_auth=proxy_auth,
                proxy_headers=proxy_headers,
                proxy_ssl_context=proxy_ssl_context,
                ssl_context=ssl_context,
                max_connections=limits.max_connections,
                max_keepalive_connections=limits.max_keepalive_connections,
                keepalive_expiry=limits.keepalive_expiry,
                http1=http1,
                http2=http2,
                uds=uds,
                local_address=local_address,
                retries=retries,
                socket_options=socket_options,
                network_backend=proxy_network_backend,
            )
        elif proxy.url.scheme in ("socks5", "socks5h"):
            try:
                import socksio  # noqa
            except ImportError:  # pragma: no cover
                raise ImportError(
                    "Using SOCKS proxy, but the 'socksio' package is not installed. "
                    "Make sure to install httpx using `pip install httpx[socks]`."
                ) from None

            self._pool = httpcore.AsyncSOCKSProxy(
                proxy_url=httpcore.URL(
                    scheme=proxy.url.raw_scheme,
                    host=proxy.url.raw_host,
                    port=proxy.url.port,
                    target=proxy.url.raw_path,
                ),
                proxy_auth=proxy.raw_auth,
                ssl_context=ssl_context,
                max_connections=limits.max_connections,
                max_keepalive_connections=limits.max_keepalive_connections,
                keepalive_expiry=limits.keepalive_expiry,
                http1=http1,
                http2=http2,
                retries=retries,
                network_backend=network_backend,
            )
        else:  # pragma: no cover
            raise ValueError(
                "Proxy protocol must be either 'http', 'https', 'socks5', or 'socks5h',"
                f" but got {proxy.url.scheme!r}."
            )

    async def __aenter__(self: A) -> A:  # Use generics for subclass support.
        await self._pool.__aenter__()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None = None,
        exc_value: BaseException | None = None,
        traceback: TracebackType | None = None,
    ) -> None:
        with _shield_cancellation(), _MAP_HTTPCORE_EXCEPTIONS:
            await self._pool.__aexit__(exc_type, exc_value, traceback)

    async def handle_async_request(
        self,
        request: Request,
    ) -> Response:
        if type(request.stream) is not ByteStream and not isinstance(
            request.stream, AsyncByteStream
        ):
            raise RuntimeError(
                "Attempted to send a sync request with an AsyncHTTPTransport instance."
            )
        req_stream = request.stream
        is_bytestream = type(req_stream) is ByteStream

        extensions: typing.Mapping[str, typing.Any] = request.extensions
        req: typing.Any = None
        tracked_stream: _TrackedAsyncRequestStream | None = None
        try:
            url = request.url
            if type(url) is URL:
                ref: typing.Any = url._uri_reference
                raw_scheme = _COMMON_SCHEME_BYTES.get(ref.scheme) or ref.scheme.encode(
                    "ascii"
                )
                raw_host = ref.host.encode("ascii")
                port = ref.port
            else:
                ref = None
                raw_scheme = url.raw_scheme
                raw_host = url.raw_host
                port = url.port
            if raw_scheme in (b"http", b"https", b"ws", b"wss") and not raw_host:
                raise LocalProtocolError("Request URL is missing a host.")
            if port is not None and not (0 <= port <= 65535):
                raise ConnectError(f"Invalid port: {port}")
            if self._proxy_port is not None and not (0 <= self._proxy_port <= 65535):
                raise ConnectError(f"Invalid proxy port: {self._proxy_port}")
            extensions = _normalize_request_extensions(
                request.extensions,
                clamp_negative=True,
                strip_sni_hostname=self._proxy_scheme == "https",
            )
            raw_headers = request.headers.raw
            if ref is not None:
                raw_path_str = ref.path or "/"
                if ref.query is not None:
                    raw_path_str = f"{raw_path_str}?{ref.query}"
                raw_path = raw_path_str.encode("ascii")
            else:
                raw_path = url.raw_path
            target = extensions["target"] if "target" in extensions else raw_path
            has_proxy_auth = _validate_outbound_http_request(
                request.method, target, raw_headers
            )
            if has_proxy_auth and not (
                self._proxy_scheme in ("http", "https") and raw_scheme == b"http"
            ):
                raw_headers = _strip_proxy_authorization(raw_headers)
            req_content: typing.AsyncIterable[bytes]
            if is_bytestream:
                req_content = req_stream
            else:
                tracked_stream = _TrackedAsyncRequestStream(req_stream)
                req_content = tracked_stream
            req = _build_httpcore_request(
                self._httpcore_request,
                self._httpcore_url,
                request.method,
                raw_scheme,
                raw_host,
                port,
                raw_path,
                raw_headers,
                req_content,
                extensions,
            )
            with _MAP_HTTPCORE_EXCEPTIONS:
                resp = await self._pool.handle_async_request(req)
        except BaseException as exc:
            try:
                if tracked_stream is not None:
                    await tracked_stream.aclose_active_iters()
            finally:
                try:
                    await _aclose_request_stream_on_error(request.stream)
                finally:
                    request._mark_stream_closed(request.stream)
            if isinstance(exc, PoolTimeout):
                cause = exc.__cause__
                if cause is not None and not str(cause):
                    h2_saturated = self._http2 and _has_saturated_h2_connection(
                        self._pool, req
                    )
                    raise PoolTimeout(
                        _format_pool_timeout_message(
                            request,
                            extensions,
                            self._limits,
                            http2=self._http2,
                            h2_streams_saturated=h2_saturated,
                        ),
                        request=request,
                    ) from cause
                exc._request = request
            elif (
                self._http2
                and isinstance(exc, LocalProtocolError)
                and exc.__cause__ is not None
                and "max outbound streams" in str(exc).lower()
            ):
                raise LocalProtocolError(
                    f"{exc} (HTTP/2 concurrent stream limit reached).",
                    request=request,
                ) from exc.__cause__
            if isinstance(exc, UnicodeError) and not isinstance(
                exc, (UnicodeEncodeError, UnicodeDecodeError)
            ):
                raise ConnectError(str(exc)) from exc
            if (
                isinstance(exc, AttributeError)
                and self._uds is not None
                and sys.platform == "win32"
                and "AF_UNIX" in str(exc)
            ):
                raise RuntimeError(
                    "Attempted to connect to a UNIX socket on a Windows system."
                ) from exc
            raise

        try:
            if tracked_stream is not None:
                await tracked_stream.aclose_active_iters()
            resp_stream = resp.stream
            resp_stream_type = type(resp_stream)
            if (
                type(resp_stream_type) is not type
                or getattr(resp_stream_type, "__aiter__", None) is None
            ) and not isinstance(resp_stream, AsyncIterable):
                raise RuntimeError(
                    "Expected an async iterable response stream from pool."
                )
            return Response(
                status_code=resp.status,
                headers=resp.headers,
                stream=AsyncResponseStream(
                    typing.cast(typing.AsyncIterable[bytes], resp_stream)
                ),
                extensions=resp.extensions,
            )
        except BaseException:
            try:
                await _aclose_httpcore_response_on_error(resp)
            finally:
                try:
                    await _aclose_request_stream_on_error(request.stream)
                finally:
                    request._mark_stream_closed(request.stream)
            raise

    async def aclose(self) -> None:
        with _shield_cancellation(), _MAP_HTTPCORE_EXCEPTIONS:
            await self._pool.aclose()
