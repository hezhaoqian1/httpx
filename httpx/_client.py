from __future__ import annotations

import datetime
import enum
import inspect
import logging
import re
import time
import typing
import warnings
from collections.abc import AsyncIterator, Iterable, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from http.cookiejar import CookieJar
from types import TracebackType

from .__version__ import __version__
from ._auth import (
    Auth,
    BasicAuth,
    FunctionAuth,
    _is_async_only_auth,
    _is_sync_only_auth,
    _validate_async_auth_flow,
    _validate_sync_auth_flow,
)
from ._config import (
    DEFAULT_LIMITS,
    DEFAULT_MAX_REDIRECTS,
    DEFAULT_TIMEOUT_CONFIG,
    Limits,
    Proxy,
    Timeout,
)
from ._content import (
    AsyncIteratorByteStream,
    ByteStream,
    IteratorByteStream,
    _DualIteratorByteStream,
    _is_async_iterator,
    _is_sync_iterator,
    encode_request,
)
from ._decoders import SUPPORTED_DECODERS
from ._exceptions import (
    InvalidURL,
    RemoteProtocolError,
    RequestError,
    TooManyRedirects,
)
from ._models import (
    _ASCII_COMPATIBLE_ENCODINGS,
    _REDIRECT_STATUS_CODES,
    Cookies,
    Headers,
    Request,
    Response,
    _cookie_jar_is_empty,
    _filter_domainless_cookies,
    _register_bound_stream_fast_paths,
    _scope_cookies_for_url,
    _shield_cancellation,
    _StrictCookieJar,
    _validate_default_encoding,
)
from ._status_codes import codes
from ._transports.asgi import ASGITransport
from ._transports.base import AsyncBaseTransport, BaseTransport
from ._transports.default import (
    AsyncHTTPTransport,
    AsyncResponseStream,
    HTTPTransport,
    ResponseStream,
    _aclose_request_stream_on_error,
    _close_request_stream_on_error,
)
from ._transports.wsgi import WSGITransport
from ._types import (
    AsyncByteStream,
    AuthTypes,
    CertTypes,
    CookieTypes,
    HeaderTypes,
    ProxyTypes,
    QueryParamTypes,
    RequestContent,
    RequestData,
    RequestExtensions,
    RequestFiles,
    SyncByteStream,
    TimeoutTypes,
)
from ._urlparse import (
    _PATH_UNSAFE_SEARCH,
    MAX_URL_LENGTH,
    ParseResult,
    _check_url_length,
    _tuple_new,
    normalize_path,
)
from ._urls import URL, QueryParams, _encode_query_dict_fast
from ._utils import URLPattern, canonical_host, get_environment_proxies

_REQUEST_INIT = Request.__init__
_REQUEST_PREPARE = Request._prepare

if typing.TYPE_CHECKING:
    import ssl  # pragma: no cover

__all__ = ["USE_CLIENT_DEFAULT", "AsyncClient", "Client"]

# The type annotation for @classmethod and context managers here follows PEP 484
# https://www.python.org/dev/peps/pep-0484/#annotating-instance-and-class-methods
T = typing.TypeVar("T", bound="Client")
U = typing.TypeVar("U", bound="AsyncClient")
_TransportT = typing.TypeVar("_TransportT", BaseTransport, AsyncBaseTransport)


def _unique_transports(
    transports: typing.Iterable[_TransportT | None],
) -> list[_TransportT]:
    seen: set[int] = set()
    unique: list[_TransportT] = []
    for transport in transports:
        if transport is not None:
            transport_id = id(transport)
            if transport_id not in seen:
                seen.add(transport_id)
                unique.append(transport)
    return unique


def _is_https_redirect(url: URL, location: URL) -> bool:
    """
    Return 'True' if 'location' is a HTTPS upgrade of 'url'
    """
    if not url.raw_host or canonical_host(url.raw_host) != canonical_host(
        location.raw_host
    ):
        return False

    return (
        url.scheme == "http"
        and _port_or_default(url) == 80
        and location.scheme == "https"
        and _port_or_default(location) == 443
    )


def _port_or_default(url: URL) -> int | None:
    if url.port is not None:
        return url.port
    return {"http": 80, "https": 443}.get(url.scheme)


def _same_origin(url: URL, other: URL) -> bool:
    """
    Return 'True' if the given URLs share the same origin.
    """
    return (
        bool(url.raw_host)
        and url.scheme == other.scheme
        and canonical_host(url.raw_host) == canonical_host(other.raw_host)
        and _port_or_default(url) == _port_or_default(other)
    )


_AUTHORITY_RE = re.compile(r"^(?:(?:[a-zA-Z][a-zA-Z0-9+.-]*)?:)?//([^/?#]+)")


def _has_explicit_port(location: str) -> bool:
    authority_match = _AUTHORITY_RE.match(location)
    if authority_match is None:
        return False
    host_port = authority_match.group(1).rpartition("@")[2]
    if host_port.startswith("["):
        _, bracket, rest = host_port.partition("]")
        if not bracket:
            return False
        return rest.startswith(":") and len(rest) > 1
    _, sep, port = host_port.partition(":")
    return bool(sep and port)


def _validate_transport_and_mounts(
    transport: object,
    mounts: object,
    *,
    is_async: bool,
) -> None:
    if is_async:
        client_name = "AsyncClient"
        expected_type: type[BaseTransport] | type[AsyncBaseTransport] = (
            AsyncBaseTransport
        )
        opposite_type: type[BaseTransport] | type[AsyncBaseTransport] = BaseTransport
        expected_desc = "an AsyncBaseTransport"
        opposite_desc = "a BaseTransport"
    else:
        client_name = "Client"
        expected_type = BaseTransport
        opposite_type = AsyncBaseTransport
        expected_desc = "a BaseTransport"
        opposite_desc = "an AsyncBaseTransport"

    if transport is not None and not isinstance(transport, expected_type):
        if isinstance(transport, opposite_type):
            raise TypeError(
                f"{client_name} 'transport' must be {expected_desc}, "
                f"not {opposite_desc}."
            )
        raise TypeError(
            f"Invalid type for 'transport'. Expected {expected_type.__name__} "
            f"or None, got {type(transport).__name__}."
        )

    if mounts is not None:
        if not isinstance(mounts, Mapping):
            raise TypeError(
                "Invalid type for 'mounts'. Expected a mapping or None, "
                f"got {type(mounts).__name__}."
            )
        for pattern, mount_transport in mounts.items():
            if not isinstance(pattern, str):
                raise TypeError(
                    "Invalid type for mount pattern. Expected str, "
                    f"got {type(pattern).__name__}."
                )
            if mount_transport is not None and not isinstance(
                mount_transport, expected_type
            ):
                if isinstance(mount_transport, opposite_type):
                    raise TypeError(
                        f"{client_name} mount transport must be {expected_desc}, "
                        f"not {opposite_desc}."
                    )
                raise TypeError(
                    "Invalid type for mount transport. Expected "
                    f"{expected_type.__name__} or None, "
                    f"got {type(mount_transport).__name__}."
                )


def _close_sync_request_stream(
    stream: SyncByteStream | AsyncByteStream,
    *,
    suppress_errors: bool = False,
) -> None:
    if isinstance(stream, SyncByteStream):
        if suppress_errors:
            try:
                _close_request_stream_on_error(stream)
            except Exception:
                pass
        else:
            _close_request_stream_on_error(stream)


def _was_closed_by_request_read(request: Request, stream: object) -> bool:
    closed = getattr(request, "_read_closed_streams", None)
    return closed is not None and any(s is stream for s in closed)


def _close_sync_request_streams_on_error(
    request: Request, next_request: Request | None = None
) -> None:
    if not _was_closed_by_request_read(request, request.stream):
        _close_sync_request_stream(request.stream, suppress_errors=True)
    if (
        next_request is not None
        and next_request.stream is not request.stream
        and not _was_closed_by_request_read(next_request, next_request.stream)
    ):
        _close_sync_request_stream(next_request.stream, suppress_errors=True)


async def _aclose_async_request_stream(
    stream: SyncByteStream | AsyncByteStream,
    *,
    suppress_errors: bool = False,
) -> None:
    if isinstance(stream, AsyncByteStream):
        with _shield_cancellation():
            if suppress_errors:
                try:
                    await _aclose_request_stream_on_error(stream)
                except Exception:
                    pass
            else:
                await _aclose_request_stream_on_error(stream)
    elif isinstance(stream, SyncByteStream):
        _close_sync_request_stream(stream, suppress_errors=suppress_errors)


async def _aclose_async_request_streams_on_error(
    request: Request, next_request: Request | None = None
) -> None:
    if not _was_closed_by_request_read(request, request.stream):
        await _aclose_async_request_stream(request.stream, suppress_errors=True)
    if (
        next_request is not None
        and next_request.stream is not request.stream
        and not _was_closed_by_request_read(next_request, next_request.stream)
    ):
        await _aclose_async_request_stream(next_request.stream, suppress_errors=True)


def _close_sync_content_on_error(content: object, data: object = None) -> None:
    data_target = data if data is not None and not isinstance(data, Mapping) else None
    targets: list[object] = []
    if data_target is not None:
        targets.append(data_target)
    if content is not None and content is not data_target:
        targets.append(content)
    for target in targets:
        if isinstance(target, SyncByteStream):
            _close_sync_request_stream(target, suppress_errors=True)
        elif (
            inspect.isgenerator(target)
            and inspect.getgeneratorstate(target) == inspect.GEN_SUSPENDED
        ):
            try:
                target.close()
            except Exception:
                pass
        elif (
            isinstance(target, Iterator)
            and not inspect.isgenerator(target)
            and not callable(getattr(target, "read", None))
        ):
            inner_close = getattr(target, "close", None)
            if callable(inner_close):
                try:
                    inner_close()
                except Exception:
                    pass


async def _aclose_async_content_on_error(content: object, data: object = None) -> None:
    data_target = data if data is not None and not isinstance(data, Mapping) else None
    targets: list[object] = []
    if data_target is not None:
        targets.append(data_target)
    if content is not None and content is not data_target:
        targets.append(content)
    for target in targets:
        if isinstance(target, AsyncByteStream):
            await _aclose_async_request_stream(target, suppress_errors=True)
        elif isinstance(target, SyncByteStream):
            _close_sync_request_stream(target, suppress_errors=True)
        elif (
            inspect.isasyncgen(target)
            and inspect.getasyncgenstate(target) == inspect.AGEN_SUSPENDED
        ):
            with _shield_cancellation():
                try:
                    await target.aclose()
                except Exception:
                    pass
        elif isinstance(target, AsyncIterator) and not inspect.isasyncgen(target):
            if not callable(getattr(target, "aread", None)):
                inner_aclose = getattr(target, "aclose", None)
                if callable(inner_aclose):
                    with _shield_cancellation():
                        try:
                            await inner_aclose()
                        except Exception:
                            pass
        elif (
            inspect.isgenerator(target)
            and inspect.getgeneratorstate(target) == inspect.GEN_SUSPENDED
        ):
            try:
                target.close()
            except Exception:
                pass
        elif (
            isinstance(target, Iterator)
            and not inspect.isgenerator(target)
            and not callable(getattr(target, "read", None))
        ):
            inner_close = getattr(target, "close", None)
            if callable(inner_close):
                try:
                    inner_close()
                except Exception:
                    pass


def _validate_auth_yielded_request(value: object) -> Request:
    if isinstance(value, Request):
        return value
    if inspect.iscoroutine(value):
        value.close()
    raise TypeError(f"Auth flow must yield a Request, got {type(value).__name__}.")


def _normalize_event_hooks(
    event_hooks: typing.Mapping[str, typing.Iterable[EventHook]] | None,
) -> dict[str, list[EventHook]]:
    if event_hooks is None:
        return {"request": [], "response": []}
    if not isinstance(event_hooks, Mapping):
        raise TypeError(
            "Invalid type for 'event_hooks'. Expected a mapping or None, "
            f"got {type(event_hooks).__name__}."
        )
    normalized: dict[str, list[EventHook]] = {"request": [], "response": []}
    for key, hooks in event_hooks.items():
        if key not in normalized:
            raise ValueError(
                f"Unknown event hook key: {key!r}. Expected 'request' or 'response'."
            )
        if not isinstance(hooks, Iterable) or isinstance(
            hooks, (str, bytes, bytearray, memoryview, Mapping)
        ):
            raise TypeError(
                f"Event hooks for {key!r} must be an iterable of callables, "
                f"got {type(hooks).__name__}."
            )
        hook_list = list(hooks)
        for hook in hook_list:
            if not callable(hook):
                raise TypeError(
                    f"Event hook for {key!r} must be callable, "
                    f"got {type(hook).__name__}."
                )
        normalized[key] = hook_list
    return normalized


def _invoke_sync_event_hook(
    hook: typing.Callable[..., typing.Any], arg: Request | Response
) -> None:
    result = hook(arg)
    if inspect.isawaitable(result):
        if inspect.iscoroutine(result):
            result.close()
        raise TypeError("Cannot use an async event hook in a sync Client.")


async def _invoke_async_event_hook(
    hook: typing.Callable[..., typing.Any], arg: Request | Response
) -> None:
    result = hook(arg)
    if not inspect.isawaitable(result):
        raise TypeError("Cannot use a sync event hook in an AsyncClient.")
    await result


class UseClientDefault:
    """
    For some parameters such as `auth=...` and `timeout=...` we need to be able
    to indicate the default "unset" state, in a way that is distinctly different
    to using `None`.

    The default "unset" state indicates that whatever default is set on the
    client should be used. This is different to setting `None`, which
    explicitly disables the parameter, possibly overriding a client default.

    For example we use `timeout=USE_CLIENT_DEFAULT` in the `request()` signature.
    Omitting the `timeout` parameter will send a request using whatever default
    timeout has been configured on the client. Including `timeout=None` will
    ensure no timeout is used.

    Note that user code shouldn't need to use the `USE_CLIENT_DEFAULT` constant,
    but it is used internally when a parameter is not included.
    """


USE_CLIENT_DEFAULT = UseClientDefault()
_DEFAULT_AUTH = Auth()
_DEFAULT_AUTH_FLOW = Auth.auth_flow
_DEFAULT_SYNC_AUTH_FLOW = Auth.sync_auth_flow
_DEFAULT_ASYNC_AUTH_FLOW = Auth.async_auth_flow
_MAX_INTERMEDIATE_BODY_SIZE = 65_536


logger = logging.getLogger("httpx")

USER_AGENT = f"python-httpx/{__version__}"
ACCEPT_ENCODING = ", ".join(
    [key for key in SUPPORTED_DECODERS.keys() if key != "identity"]
)


class ClientState(enum.Enum):
    # UNOPENED:
    #   The client has been instantiated, but has not been used to send a request,
    #   or been opened by entering the context of a `with` block.
    UNOPENED = 1
    # OPENED:
    #   The client has either sent a request, or is within a `with` block.
    OPENED = 2
    # CLOSED:
    #   The client has either exited the `with` block, or `close()` has
    #   been called explicitly.
    CLOSED = 3


class BoundSyncStream(SyncByteStream):
    """
    A byte stream that is bound to a given response instance, and that
    ensures the `response.elapsed` is set once the response is closed.
    """

    def __init__(
        self, stream: SyncByteStream, response: Response, start: float
    ) -> None:
        self._stream = stream
        self._response: Response | None = response
        self._start = start

    def __iter__(self) -> typing.Iterator[bytes]:
        return iter(self._stream)

    def close(self) -> None:
        response = self._response
        try:
            if response is not None:
                self._response = None
                elapsed = time.perf_counter() - self._start
                response.elapsed = datetime.timedelta(seconds=elapsed)
        finally:
            self._stream.close()


class BoundAsyncStream(AsyncByteStream):
    """
    An async byte stream that is bound to a given response instance, and that
    ensures the `response.elapsed` is set once the response is closed.
    """

    def __init__(
        self, stream: AsyncByteStream, response: Response, start: float
    ) -> None:
        self._stream = stream
        self._response: Response | None = response
        self._start = start

    def __aiter__(self) -> typing.AsyncIterator[bytes]:
        return self._stream.__aiter__()

    async def _aclose_unshielded(self) -> None:
        response = self._response
        try:
            if response is not None:
                self._response = None
                elapsed = time.perf_counter() - self._start
                response.elapsed = datetime.timedelta(seconds=elapsed)
        finally:
            stream = self._stream
            if (
                type(stream) is AsyncResponseStream
                and "aclose" not in stream.__dict__
                and "_aclose_unshielded" not in stream.__dict__
                and AsyncResponseStream.aclose
                is AsyncResponseStream._httpx_builtin_aclose
            ):
                await stream._aclose_unshielded()
            else:
                await stream.aclose()

    async def aclose(self) -> None:
        response = self._response
        try:
            if response is not None:
                self._response = None
                elapsed = time.perf_counter() - self._start
                response.elapsed = datetime.timedelta(seconds=elapsed)
        finally:
            await self._stream.aclose()

    _httpx_builtin_aclose = aclose


_register_bound_stream_fast_paths(BoundSyncStream, BoundAsyncStream)


EventHook = typing.Callable[..., typing.Any]


def _iter_unshadowed_proxies(
    proxy_map: dict[str, Proxy | None],
    user_mounts: typing.Mapping[URLPattern, typing.Any],
) -> list[tuple[URLPattern, Proxy | None]]:
    if any(not p.scheme and not p.host and p.port is None for p in user_mounts):
        return []
    user_scheme_catchalls = {
        p.scheme for p in user_mounts if p.scheme and not p.host and p.port is None
    }
    return [
        (pattern, proxy_obj)
        for pattern, proxy_obj in sorted(
            (URLPattern(key), proxy_obj) for key, proxy_obj in proxy_map.items()
        )
        if pattern not in user_mounts
        and not (pattern.scheme and pattern.scheme in user_scheme_catchalls)
    ]


_DIGEST_AUTH_HEADER_KEYS = frozenset((b"authorization", b"proxy-authorization"))


def _is_digest_authorization(value: str) -> bool:
    stripped = value.lstrip(" \t")
    if len(stripped) < 6 or stripped[:6].lower() != "digest":
        return False
    return len(stripped) == 6 or stripped[6] in " \t"


def _is_digest_authorization_ascii(value: bytes) -> bool:
    stripped = value.lstrip(b" \t")
    if len(stripped) < 6 or stripped[:6].lower() != b"digest":
        return False
    return len(stripped) == 6 or stripped[6:7] in (b" ", b"\t")


def _is_digest_authorization_bytes(value: bytes, encoding: str) -> bool:
    if _is_digest_authorization_ascii(value):
        return True
    try:
        decoded = value.decode(encoding)
    except UnicodeDecodeError:
        return False
    return _is_digest_authorization(decoded)


def _pop_header_case_insensitive(headers: Headers, name: str) -> None:
    try:
        del headers[name]
    except KeyError:
        pass
    if headers.encoding not in _ASCII_COMPATIBLE_ENCODINGS:
        ascii_lower = name.lower().encode("ascii")
        headers._list = [
            item for item in headers._list if item[0].lower() != ascii_lower
        ]


def _strip_body_headers(headers: Headers) -> None:
    _pop_header_case_insensitive(headers, "Content-Length")
    _pop_header_case_insensitive(headers, "Transfer-Encoding")
    _pop_header_case_insensitive(headers, "Content-Type")
    _pop_header_case_insensitive(headers, "Content-Encoding")
    _pop_header_case_insensitive(headers, "Content-Language")
    _pop_header_case_insensitive(headers, "Content-Location")
    _pop_header_case_insensitive(headers, "Content-Range")
    _pop_header_case_insensitive(headers, "Content-MD5")
    _pop_header_case_insensitive(headers, "Content-Digest")
    _pop_header_case_insensitive(headers, "Repr-Digest")
    _pop_header_case_insensitive(headers, "Digest")
    _pop_header_case_insensitive(headers, "Trailer")
    _pop_header_case_insensitive(headers, "Content-Disposition")
    _pop_header_case_insensitive(headers, "Last-Modified")
    _pop_header_case_insensitive(headers, "Expect")


def _build_client_cookies(cookies: CookieTypes | None, base_url: URL) -> Cookies:
    if cookies is not None and base_url.host:
        scoped = _scope_cookies_for_url(cookies, base_url)
        if isinstance(scoped, Cookies) and scoped is not cookies:
            return scoped
        return Cookies(scoped)
    return Cookies(cookies)


class BaseClient:
    def __init__(
        self,
        *,
        auth: AuthTypes | None = None,
        params: QueryParamTypes | None = None,
        headers: HeaderTypes | None = None,
        cookies: CookieTypes | None = None,
        timeout: TimeoutTypes = DEFAULT_TIMEOUT_CONFIG,
        follow_redirects: bool = False,
        max_redirects: int = DEFAULT_MAX_REDIRECTS,
        event_hooks: None | (typing.Mapping[str, list[EventHook]]) = None,
        base_url: URL | str = "",
        trust_env: bool = True,
        default_encoding: str | typing.Callable[[bytes], str] = "utf-8",
    ) -> None:
        self._base_url = self._enforce_trailing_slash(URL(base_url))

        self._auth = self._build_auth(auth)
        self._params = QueryParams(params)
        self.headers = Headers(headers)
        self._cookies = _build_client_cookies(cookies, self._base_url)
        self._timeout = Timeout(timeout)
        self.follow_redirects = follow_redirects
        self.max_redirects = max_redirects
        self._event_hooks = _normalize_event_hooks(event_hooks)
        self._trust_env = trust_env
        self._default_encoding = _validate_default_encoding(default_encoding)
        self._state = ClientState.UNOPENED

    @property
    def is_closed(self) -> bool:
        """
        Check if the client being closed
        """
        return self._state == ClientState.CLOSED

    @property
    def trust_env(self) -> bool:
        return self._trust_env

    def _enforce_trailing_slash(self, url: URL) -> URL:
        raw_path, sep, raw_query = url.raw_path.partition(b"?")
        if raw_path.endswith(b"/"):
            return url
        return url.copy_with(raw_path=raw_path + b"/" + sep + raw_query)

    def _get_proxy_map(
        self, proxy: ProxyTypes | None, allow_env_proxies: bool
    ) -> dict[str, Proxy | None]:
        if proxy is None:
            if allow_env_proxies:
                return {
                    key: None if url is None else Proxy(url=url)
                    for key, url in get_environment_proxies().items()
                }
            return {}
        else:
            if isinstance(proxy, (str, URL)):
                proxy = Proxy(url=proxy)
            elif not isinstance(proxy, Proxy):
                raise TypeError(
                    "Invalid type for 'proxy'. "
                    f"Expected str, URL, or Proxy, got {type(proxy).__name__}."
                )
            return {"all://": proxy}

    @property
    def max_redirects(self) -> int:
        return self._max_redirects

    @max_redirects.setter
    def max_redirects(self, max_redirects: int) -> None:
        if isinstance(max_redirects, bool) or not isinstance(max_redirects, int):
            raise TypeError(
                f"'max_redirects' must be an int, got {type(max_redirects).__name__}."
            )
        self._max_redirects = max_redirects

    @property
    def timeout(self) -> Timeout:
        return self._timeout

    @timeout.setter
    def timeout(self, timeout: TimeoutTypes) -> None:
        self._timeout = Timeout(timeout)

    @property
    def event_hooks(self) -> dict[str, list[EventHook]]:
        return self._event_hooks

    @event_hooks.setter
    def event_hooks(
        self, event_hooks: typing.Mapping[str, list[EventHook]] | None
    ) -> None:
        self._event_hooks = _normalize_event_hooks(event_hooks)

    @property
    def auth(self) -> Auth | None:
        """
        Authentication class used when none is passed at the request-level.

        See also [Authentication][0].

        [0]: /quickstart/#authentication
        """
        return self._auth

    @auth.setter
    def auth(self, auth: AuthTypes) -> None:
        self._auth = self._build_auth(auth)

    @property
    def base_url(self) -> URL:
        """
        Base URL to use when sending requests with relative URLs.
        """
        return self._base_url

    @base_url.setter
    def base_url(self, url: URL | str) -> None:
        self._base_url = self._enforce_trailing_slash(URL(url))
        if self._base_url.host and self._cookies:
            self._cookies = _scope_cookies_for_url(self._cookies, self._base_url)

    @property
    def headers(self) -> Headers:
        """
        HTTP headers to include when sending requests.
        """
        return self._headers

    @headers.setter
    def headers(self, headers: HeaderTypes) -> None:
        if isinstance(headers, Headers) and headers._explicit_encoding:
            client_headers = Headers(
                {
                    "Accept": "*/*",
                    "Accept-Encoding": ACCEPT_ENCODING,
                    "Connection": "keep-alive",
                    "User-Agent": USER_AGENT,
                },
                encoding=headers.encoding,
            )
        else:
            client_headers = Headers(
                {
                    b"Accept": b"*/*",
                    b"Accept-Encoding": ACCEPT_ENCODING.encode("ascii"),
                    b"Connection": b"keep-alive",
                    b"User-Agent": USER_AGENT.encode("ascii"),
                }
            )
        client_headers.update(headers)
        self._headers = client_headers

    @property
    def cookies(self) -> Cookies:
        """
        Cookie values to include when sending requests.
        """
        return self._cookies

    @cookies.setter
    def cookies(self, cookies: CookieTypes) -> None:
        self._cookies = _build_client_cookies(cookies, self._base_url)

    @property
    def params(self) -> QueryParams:
        """
        Query parameters to include in the URL when sending requests.
        """
        return self._params

    @params.setter
    def params(self, params: QueryParamTypes) -> None:
        self._params = QueryParams(params)

    def build_request(
        self,
        method: str,
        url: URL | str,
        *,
        content: RequestContent | None = None,
        data: RequestData | None = None,
        files: RequestFiles | None = None,
        json: typing.Any | None = None,
        params: QueryParamTypes | None = None,
        headers: HeaderTypes | None = None,
        cookies: CookieTypes | None = None,
        timeout: TimeoutTypes | UseClientDefault = USE_CLIENT_DEFAULT,
        extensions: RequestExtensions | None = None,
    ) -> Request:
        """
        Build and return a request instance.

        * The `params`, `headers` and `cookies` arguments
        are merged with any values set on the client.
        * The `url` argument is merged with any `base_url` set on the client.

        See also: [Request instances][0]

        [0]: /advanced/clients/#request-instances
        """
        fast_url: URL | None = None
        if (
            type(url) is str
            and url.startswith("/")
            and not url.startswith("//")
            and "#" not in url
            and "/." not in url
            and "?" not in url
            and type(self)._merge_url is BaseClient._merge_url
            and type(self)._merge_queryparams is BaseClient._merge_queryparams
            and "_merge_url" not in self.__dict__
            and "_merge_queryparams" not in self.__dict__
        ):
            base_url = self.base_url
            if type(base_url) is URL:
                base_ref = base_url._uri_reference
                if base_ref.scheme and base_ref.host and base_ref.fragment is None:
                    merge_path = (base_ref.path or "/") + url.lstrip("/")
                    if (
                        len(merge_path) <= MAX_URL_LENGTH
                        and _PATH_UNSAFE_SEARCH(merge_path) is None
                    ):
                        parsed_path = (
                            normalize_path(merge_path)
                            if "/." in merge_path
                            else merge_path
                        )
                        client_params = self.params
                        if params is None and not client_params:
                            parsed_query = base_ref.query
                        else:
                            fast_query = (
                                _encode_query_dict_fast(params)
                                if params is not None
                                and not client_params
                                and type(params) is dict
                                else None
                            )
                            if fast_query is None:
                                merged_params = self._merge_queryparams(params)
                                fast_query = str(merged_params) if merged_params else ""
                            if len(fast_query) > MAX_URL_LENGTH:
                                raise InvalidURL("URL component 'query' too long")
                            parsed_query = fast_query or None
                            params = None
                        fast_url = URL.__new__(URL)
                        fast_url._uri_reference = _check_url_length(
                            _tuple_new(
                                ParseResult,
                                (
                                    base_ref.scheme,
                                    base_ref.userinfo,
                                    base_ref.host,
                                    base_ref.port,
                                    parsed_path,
                                    parsed_query,
                                    None,
                                ),
                            )
                        )

        if fast_url is not None:
            url = fast_url
        else:
            url = self._merge_url(url)
            fast_params_applied = False
            if (
                params is not None
                and type(params) is dict
                and type(url) is URL
                and type(self)._merge_queryparams is BaseClient._merge_queryparams
                and "_merge_queryparams" not in self.__dict__
                and not self.params
            ):
                fast_query = _encode_query_dict_fast(params)
                if fast_query is not None:
                    if len(fast_query) > MAX_URL_LENGTH:
                        raise InvalidURL("URL component 'query' too long")
                    ref = url._uri_reference
                    new_url = URL.__new__(URL)
                    new_url._uri_reference = _check_url_length(
                        _tuple_new(
                            ParseResult,
                            (
                                ref.scheme,
                                ref.userinfo,
                                ref.host,
                                ref.port,
                                ref.path,
                                fast_query or None,
                                ref.fragment,
                            ),
                        )
                    )
                    url = new_url
                    params = None
                    fast_params_applied = True
            if not fast_params_applied:
                params = self._merge_queryparams(params)
                if params is not None and type(url) is URL:
                    url = url.copy_with(params=params)
                    params = None
        self_cls = type(self)
        own_headers = (
            self_cls._merge_headers is _BASE_CLIENT_MERGE_HEADERS
            and "_merge_headers" not in self.__dict__
        )
        if (
            own_headers
            and headers is None
            and self_cls.headers is _BASE_CLIENT_HEADERS
            and type(self._headers) is Headers
        ):
            client_headers = self._headers
            merged_headers = Headers.__new__(Headers)
            merged_headers._list = client_headers._list.copy()
            merged_headers._encoding = client_headers._encoding
            merged_headers._explicit_encoding = client_headers._explicit_encoding
            headers = merged_headers
        else:
            headers = self._merge_headers(headers)
        if not (
            cookies is None
            and self_cls._merge_cookies is _BASE_CLIENT_MERGE_COOKIES
            and "_merge_cookies" not in self.__dict__
            and self_cls.cookies is _BASE_CLIENT_COOKIES
            and type(self._cookies) is Cookies
            and type(self._cookies.jar) is _StrictCookieJar
            and not self._cookies.jar.__dict__["_cookies"]
        ):
            cookies = self._merge_cookies(cookies)
        own_extensions = False
        if extensions is None:
            if (
                timeout is USE_CLIENT_DEFAULT
                and self_cls.timeout is _BASE_CLIENT_TIMEOUT
                and type(self._timeout) is Timeout
                and Timeout.as_dict is _TIMEOUT_BUILTIN_AS_DICT
            ):
                t = self._timeout
                extensions = {
                    "timeout": {
                        "connect": t.connect,
                        "read": t.read,
                        "write": t.write,
                        "pool": t.pool,
                    }
                }
            else:
                resolved_timeout = (
                    self.timeout
                    if timeout is USE_CLIENT_DEFAULT
                    or isinstance(timeout, UseClientDefault)
                    else Timeout(timeout)
                )
                extensions = {"timeout": resolved_timeout.as_dict()}
            own_extensions = True
        else:
            if type(extensions) is not dict and not isinstance(extensions, Mapping):
                raise TypeError(
                    "Invalid type for 'extensions'. Expected a mapping or None, "
                    f"got {type(extensions).__name__}."
                )
            if "timeout" not in extensions:
                resolved_timeout = (
                    self.timeout
                    if timeout is USE_CLIENT_DEFAULT
                    or isinstance(timeout, UseClientDefault)
                    else Timeout(timeout)
                )
                extensions = {**extensions, "timeout": resolved_timeout.as_dict()}
                own_extensions = True

        if (
            own_headers
            and own_extensions
            and type(headers) is Headers
            and type(url) is URL
            and type(method) is str
            and Request.__init__ is _REQUEST_INIT
            and Request._prepare is _REQUEST_PREPARE
            and files is None
            and params is None
            and (cookies is None or type(cookies) is Cookies)
        ):
            req = Request.__new__(Request)
            req.method = method.upper()
            req.url = url
            req.headers = headers
            req.extensions = typing.cast(dict[str, typing.Any], extensions)
            if cookies is not None and (
                bool(cookies.jar.__dict__["_cookies"])
                if type(cookies.jar) is _StrictCookieJar
                else bool(cookies)
            ):
                cookies.set_cookie_header(req)
            if content is None and data is None and json is None:
                req._prepare({})
                req.stream = ByteStream(b"")
                req._content = b""
            else:
                default_headers, stream = encode_request(
                    content=content,
                    data=data,
                    files=None,
                    json=json,
                    boundary=None,
                )
                req._prepare(default_headers)
                req.stream = stream
                if type(stream) is ByteStream:
                    req._content = stream._stream
            return req

        return Request(
            method,
            url,
            content=content,
            data=data,
            files=files,
            json=json,
            params=params,
            headers=headers,
            cookies=cookies,
            extensions=extensions,
        )

    def _merge_url(self, url: URL | str) -> URL:
        """
        Merge a URL argument together with any 'base_url' on the client,
        to create the URL used for the outgoing request.
        """
        if (
            type(url) is str
            and url.startswith("/")
            and not url.startswith("//")
            and "#" not in url
            and "/." not in url
        ):
            base_url = self.base_url
            if type(base_url) is URL:
                base_ref = base_url._uri_reference
                if base_ref.scheme and base_ref.host and base_ref.fragment is None:
                    base_path = base_ref.path or "/"
                    rel_path, rel_sep, rel_query = url.partition("?")
                    merge_raw_path = base_path + rel_path.lstrip("/")
                    if rel_sep:
                        merge_raw_path = f"{merge_raw_path}?{rel_query}"
                    elif base_ref.query is not None:
                        merge_raw_path = f"{merge_raw_path}?{base_ref.query}"
                    result = URL.__new__(URL)
                    result._uri_reference = base_ref._copy_with_raw_path(merge_raw_path)
                    return result

        merge_url = url if isinstance(url, URL) else URL(url)
        ref = merge_url._uri_reference
        if not (ref.scheme and ref.host):
            if ref.scheme:
                return merge_url
            base_url = self.base_url
            if ref.host:
                return merge_url.copy_with(scheme=base_url.scheme)
            if ref.port is not None or ref.userinfo:
                return merge_url
            # To merge URLs we always append to the base URL. To get this
            # behaviour correct we always ensure the base URL ends in a '/'
            # separator, and strip any leading '/' from the merge URL.
            #
            # So, eg...
            #
            # >>> client = Client(base_url="https://www.example.com/subpath")
            # >>> client.base_url
            # URL('https://www.example.com/subpath/')
            # >>> client.build_request("GET", "/path").url
            # URL('https://www.example.com/subpath/path')
            base_path_b, base_sep_b, base_query_b = base_url.raw_path.partition(b"?")
            rel_path_b, rel_sep_b, rel_query_b = merge_url.raw_path.partition(b"?")
            merge_raw_path_b = base_path_b + rel_path_b.lstrip(b"/")
            if rel_sep_b:
                merge_raw_path_b = merge_raw_path_b + b"?" + rel_query_b
            elif base_sep_b:
                merge_raw_path_b = merge_raw_path_b + b"?" + base_query_b
            fragment = ref.fragment
            if fragment is None and base_url._uri_reference.fragment is None:
                return base_url.copy_with(raw_path=merge_raw_path_b)
            return base_url.copy_with(raw_path=merge_raw_path_b, fragment=fragment)
        return merge_url

    def _merge_cookies(self, cookies: CookieTypes | None = None) -> CookieTypes | None:
        """
        Merge a cookies argument together with any cookies on the client,
        to create the cookies used for the outgoing request.
        """
        if cookies is not None:
            if cookies or not isinstance(
                cookies, (Cookies, CookieJar, dict, list, Mapping)
            ):
                merged_cookies = Cookies(self.cookies)
                merged_cookies.update(cookies)
                return merged_cookies
        client_cookies = self.cookies
        if type(client_cookies) is Cookies and type(client_cookies.jar) in (
            CookieJar,
            _StrictCookieJar,
        ):
            if not _cookie_jar_is_empty(client_cookies.jar):
                return client_cookies
            return cookies
        if client_cookies:
            return client_cookies
        return cookies

    def _merge_headers(self, headers: HeaderTypes | None = None) -> HeaderTypes | None:
        """
        Merge a headers argument together with any headers on the client,
        to create the headers used for the outgoing request.
        """
        client_headers = self.headers
        if type(client_headers) is Headers:
            merged_headers = Headers.__new__(Headers)
            merged_headers._list = list(client_headers._list)
            merged_headers._encoding = client_headers._encoding
            merged_headers._explicit_encoding = client_headers._explicit_encoding
        else:
            merged_headers = Headers(client_headers)
        if headers is not None:
            merged_headers.update(headers)
        return merged_headers

    def _merge_queryparams(
        self, params: QueryParamTypes | None = None
    ) -> QueryParamTypes | None:
        """
        Merge a queryparams argument together with any queryparams on the client,
        to create the queryparams used for the outgoing request.
        """
        client_params = self.params
        if not client_params:
            if params is None:
                return None
            if type(params) is QueryParams:
                return params
            if not params and isinstance(
                params, (dict, str, bytes, list, tuple, Mapping)
            ):
                return params
            return QueryParams(params)
        base_params = (
            client_params
            if type(client_params) is QueryParams
            else QueryParams(client_params)
        )
        if params is None:
            return base_params
        if not params and isinstance(
            params, (dict, QueryParams, str, bytes, list, tuple, Mapping)
        ):
            return base_params
        return base_params.merge(params)

    def _build_auth(self, auth: AuthTypes | None) -> Auth | None:
        if auth is None:
            return None
        elif isinstance(auth, tuple):
            if len(auth) != 2:
                raise ValueError(
                    "Auth tuple must be a 2-tuple of (username, password)."
                )
            return BasicAuth(username=auth[0], password=auth[1])
        elif isinstance(auth, Auth):
            return auth
        elif callable(auth):
            return FunctionAuth(func=auth)
        else:
            raise TypeError(f'Invalid "auth" argument: {auth!r}')

    def _build_request_auth(
        self,
        request: Request,
        auth: AuthTypes | UseClientDefault | None = USE_CLIENT_DEFAULT,
    ) -> Auth:
        if auth is USE_CLIENT_DEFAULT or isinstance(auth, UseClientDefault):
            resolved_auth = None if request._suppress_client_auth else self._auth
        else:
            resolved_auth = self._build_auth(auth)

        if resolved_auth is not None:
            return resolved_auth

        if not request._is_redirect and request.url._uri_reference.userinfo:
            username, password = request.url.username, request.url.password
            if username or password:
                return BasicAuth(username=username, password=password)

        return _DEFAULT_AUTH

    def _build_redirect_request(self, request: Request, response: Response) -> Request:
        """
        Given a request and a redirect response, return a new request that
        should be used to effect the redirect.
        """
        method = self._redirect_method(request, response)
        url = self._redirect_url(request, response)
        headers = self._redirect_headers(request, url, method)
        stream = self._redirect_stream(request, method)
        if (
            response.status_code == codes.SEE_OTHER
            and method in ("GET", "HEAD")
            and request.method == method
        ):
            # RFC 9110 §15.4.4: 303 See Other retrieves a different resource
            # with a fresh GET/HEAD, discarding any body/representation headers
            # even when the original request was already GET or HEAD.
            _strip_body_headers(headers)
            stream = None
        cross_origin = not _same_origin(url, request.url)
        https_upgrade = cross_origin and _is_https_redirect(request.url, url)
        suppress_domainless = request._suppress_domainless_cookies or (
            cross_origin and not https_upgrade
        )
        suppress_client_auth = request._suppress_client_auth or cross_origin
        cookies: Cookies | None = self.cookies if self.cookies else None
        if cookies is not None and suppress_domainless:
            cookies = _filter_domainless_cookies(cookies)
        extensions = dict(request.extensions)
        extensions.pop("target", None)
        if cross_origin and not https_upgrade:
            extensions.pop("sni_hostname", None)
        redirect_request = Request(
            method=method,
            url=url,
            headers=headers,
            cookies=cookies,
            stream=stream,
            extensions=extensions,
        )
        redirect_request._is_redirect = True
        if suppress_domainless:
            redirect_request._suppress_domainless_cookies = True
        if suppress_client_auth:
            redirect_request._suppress_client_auth = True
        return redirect_request

    def _redirect_method(self, request: Request, response: Response) -> str:
        """
        When being redirected we may want to change the method of the request
        based on certain specs or browser behavior.
        """
        method = request.method

        # https://tools.ietf.org/html/rfc7231#section-6.4.4
        if response.status_code == codes.SEE_OTHER and method != "HEAD":
            method = "GET"

        # Do what the browsers do, despite standards...
        # Turn 302s into GETs.
        if response.status_code == codes.FOUND and method != "HEAD":
            method = "GET"

        # If a POST is responded to with a 301, turn it into a GET.
        # This bizarre behaviour is explained in 'requests' issue 1704.
        if response.status_code == codes.MOVED_PERMANENTLY and method == "POST":
            method = "GET"

        return method

    def _redirect_url(self, request: Request, response: Response) -> URL:
        """
        Return the URL for the redirect to follow.
        """
        locations = [loc.strip(" \t") for loc in response.headers.get_list("location")]
        if len(locations) > 1 and len(set(locations)) > 1:
            raise RemoteProtocolError(
                "Multiple conflicting Location headers in redirect response.",
                request=request,
            )
        location = locations[0]

        try:
            url = URL(location)

            # Handle malformed 'Location' headers that are "absolute" form,
            # have no host. See: https://github.com/encode/httpx/issues/771
            if url.scheme in ("http", "https") and not url.host:
                if (
                    url.port is None
                    and url.scheme == request.url.scheme
                    and not _has_explicit_port(location)
                ):
                    url = url.copy_with(host=request.url.host, port=request.url.port)
                else:
                    url = url.copy_with(host=request.url.host)

            # Facilitate relative 'Location' headers, as allowed by RFC 7231.
            # (e.g. '/path/to/resource' instead of 'http://domain.tld/path/to/resource')
            if url.is_relative_url:
                url = request.url.join(url)

            # Attach previous fragment if needed (RFC 7231 7.1.2)
            if (
                request.url._uri_reference.fragment
                and url._uri_reference.fragment is None
            ):
                url = url.copy_with(fragment=request.url._uri_reference.fragment)
        except InvalidURL as exc:
            raise RemoteProtocolError(
                f"Invalid URL in location header: {exc}.", request=request
            ) from None

        return url

    def _redirect_headers(self, request: Request, url: URL, method: str) -> Headers:
        """
        Return the headers that should be used for the redirect request.
        """
        headers = Headers(request.headers)

        header_encoding = headers.encoding
        ascii_compat = header_encoding in _ASCII_COMPATIBLE_ENCODINGS

        if not _same_origin(url, request.url):
            if not _is_https_redirect(request.url, url):
                # Strip Authorization headers when responses are redirected
                # away from the origin. (Except for direct HTTP to HTTPS redirects.)
                _pop_header_case_insensitive(headers, "Authorization")

            # Always strip Proxy-Authorization headers when responses are redirected
            # away from the origin, including HTTP to HTTPS upgrades where a
            # different proxy or CONNECT tunnel may be used.
            _pop_header_case_insensitive(headers, "Proxy-Authorization")

            # Update the Host header.
            if not ascii_compat:
                _pop_header_case_insensitive(headers, "Host")
            headers["Host"] = url.netloc.decode("ascii")
        elif url.netloc != request.url.netloc:
            if ascii_compat:
                host_values = [item[2] for item in headers._list if item[1] == b"host"]
                should_update_host = (
                    bool(host_values) and b", ".join(host_values) == request.url.netloc
                )
            else:
                host_key = "host".encode(header_encoding)
                encoded_expected_host = request.url.netloc.decode("ascii").encode(
                    header_encoding
                )
                should_update_host = any(
                    (item[1] == host_key or item[0].lower() == b"host")
                    and item[2] in (request.url.netloc, encoded_expected_host)
                    for item in headers._list
                )
            if should_update_host:
                if not ascii_compat:
                    _pop_header_case_insensitive(headers, "Host")
                headers["Host"] = url.netloc.decode("ascii")

        # RFC 7616 §3.4.6: Digest credentials bind HA2 to (method, uri) and a
        # single-use (nonce, nc) pair, so they must never be replayed verbatim
        # on a redirected request (even same-origin or HTTP->HTTPS upgrades).
        if ascii_compat:
            if any(
                item[1] in _DIGEST_AUTH_HEADER_KEYS
                and _is_digest_authorization_ascii(item[2])
                for item in headers._list
            ):
                headers._list = [
                    item
                    for item in headers._list
                    if item[1] not in _DIGEST_AUTH_HEADER_KEYS
                    or not _is_digest_authorization_ascii(item[2])
                ]
                if not headers._explicit_encoding:
                    headers._encoding = None
        else:
            auth_keys = (
                "authorization".encode(header_encoding),
                "proxy-authorization".encode(header_encoding),
            )
            headers._list = [
                item
                for item in headers._list
                if not (
                    (
                        item[1] in auth_keys
                        or item[0].lower() in _DIGEST_AUTH_HEADER_KEYS
                    )
                    and _is_digest_authorization_bytes(item[2], header_encoding)
                )
            ]

        if method != request.method and method == "GET":
            # If we've switched to a 'GET' request, then strip any headers which
            # are only relevant to the request body.
            _strip_body_headers(headers)

        # We should use the client cookie store to determine any cookie header,
        # rather than whatever was on the original outgoing request.
        _pop_header_case_insensitive(headers, "Cookie")

        return headers

    def _redirect_stream(
        self, request: Request, method: str
    ) -> SyncByteStream | AsyncByteStream | None:
        """
        Return the body that should be used for the redirect request.
        """
        if method != request.method and method == "GET":
            return None

        return request.stream

    def _set_timeout(self, request: Request) -> None:
        if "timeout" not in request.extensions:
            timeout = self.timeout
            if type(timeout) is not Timeout:
                timeout = Timeout(timeout)
            request.extensions = {**request.extensions, "timeout": timeout.as_dict()}


_BASE_CLIENT_HEADERS: typing.Any = BaseClient.headers
_BASE_CLIENT_COOKIES: typing.Any = BaseClient.cookies
_BASE_CLIENT_TIMEOUT: typing.Any = BaseClient.timeout
_BASE_CLIENT_MERGE_HEADERS: typing.Any = BaseClient._merge_headers
_BASE_CLIENT_MERGE_COOKIES: typing.Any = BaseClient._merge_cookies
_BASE_CLIENT_SET_TIMEOUT: typing.Any = BaseClient._set_timeout
_TIMEOUT_BUILTIN_AS_DICT: typing.Any = Timeout.as_dict
_RESPONSE_BUILTIN_HAS_REDIRECT_LOCATION: typing.Any = Response.has_redirect_location


class Client(BaseClient):
    """
    An HTTP client, with connection pooling, HTTP/2, redirects, cookie persistence, etc.

    It can be shared between threads.

    Usage:

    ```python
    >>> client = httpx.Client()
    >>> response = client.get('https://example.org')
    ```

    **Parameters:**

    * **auth** - *(optional)* An authentication class to use when sending
    requests.
    * **params** - *(optional)* Query parameters to include in request URLs, as
    a string, dictionary, or sequence of two-tuples.
    * **headers** - *(optional)* Dictionary of HTTP headers to include when
    sending requests.
    * **cookies** - *(optional)* Dictionary of Cookie items to include when
    sending requests.
    * **verify** - *(optional)* Either `True` to use an SSL context with the
    default CA bundle, `False` to disable verification, or an instance of
    `ssl.SSLContext` to use a custom context.
    * **http2** - *(optional)* A boolean indicating if HTTP/2 support should be
    enabled. Defaults to `False`.
    * **proxy** - *(optional)* A proxy URL where all the traffic should be routed.
    * **timeout** - *(optional)* The timeout configuration to use when sending
    requests.
    * **limits** - *(optional)* The limits configuration to use.
    * **max_redirects** - *(optional)* The maximum number of redirect responses
    that should be followed.
    * **base_url** - *(optional)* A URL to use as the base when building
    request URLs.
    * **transport** - *(optional)* A transport class to use for sending requests
    over the network.
    * **trust_env** - *(optional)* Enables or disables usage of environment
    variables for configuration.
    * **default_encoding** - *(optional)* The default encoding to use for decoding
    response text, if no charset information is included in a response Content-Type
    header. Set to a callable for automatic character set detection. Default: "utf-8".
    """

    def __init__(
        self,
        *,
        auth: AuthTypes | None = None,
        params: QueryParamTypes | None = None,
        headers: HeaderTypes | None = None,
        cookies: CookieTypes | None = None,
        verify: ssl.SSLContext | str | bool = True,
        cert: CertTypes | None = None,
        trust_env: bool = True,
        http1: bool = True,
        http2: bool = False,
        proxy: ProxyTypes | None = None,
        mounts: None | (typing.Mapping[str, BaseTransport | None]) = None,
        timeout: TimeoutTypes = DEFAULT_TIMEOUT_CONFIG,
        follow_redirects: bool = False,
        limits: Limits = DEFAULT_LIMITS,
        max_redirects: int = DEFAULT_MAX_REDIRECTS,
        event_hooks: None | (typing.Mapping[str, list[EventHook]]) = None,
        base_url: URL | str = "",
        transport: BaseTransport | None = None,
        default_encoding: str | typing.Callable[[bytes], str] = "utf-8",
    ) -> None:
        super().__init__(
            auth=auth,
            params=params,
            headers=headers,
            cookies=cookies,
            timeout=timeout,
            follow_redirects=follow_redirects,
            max_redirects=max_redirects,
            event_hooks=event_hooks,
            base_url=base_url,
            trust_env=trust_env,
            default_encoding=default_encoding,
        )

        if http2:
            try:
                import h2  # noqa
            except ImportError:  # pragma: no cover
                raise ImportError(
                    "Using http2=True, but the 'h2' package is not installed. "
                    "Make sure to install httpx using `pip install httpx[http2]`."
                ) from None

        _validate_transport_and_mounts(transport, mounts, is_async=False)

        allow_env_proxies = trust_env and transport is None
        proxy_map = self._get_proxy_map(proxy, allow_env_proxies)

        user_mounts: dict[URLPattern, BaseTransport | None] = (
            dict(
                sorted(
                    (URLPattern(key), mount_transport)
                    for key, mount_transport in mounts.items()
                )
            )
            if mounts is not None
            else {}
        )
        unshadowed_proxies = _iter_unshadowed_proxies(proxy_map, user_mounts)

        owned_transports: list[BaseTransport] = []
        try:
            self._transport = self._init_transport(
                verify=verify,
                cert=cert,
                trust_env=trust_env,
                http1=http1,
                http2=http2,
                limits=limits,
                transport=transport,
            )
            if transport is None:
                owned_transports.append(self._transport)
            proxy_mounts: dict[URLPattern, BaseTransport | None] = {}
            for pattern, proxy_obj in unshadowed_proxies:
                if proxy_obj is None:
                    proxy_mounts[pattern] = None
                else:
                    proxy_transport = self._init_proxy_transport(
                        proxy_obj,
                        verify=verify,
                        cert=cert,
                        trust_env=trust_env,
                        http1=http1,
                        http2=http2,
                        limits=limits,
                    )
                    owned_transports.append(proxy_transport)
                    proxy_mounts[pattern] = proxy_transport
        except BaseException:
            for owned in reversed(owned_transports):
                try:
                    owned.close()
                except BaseException:
                    pass
            raise
        self._mounts: dict[URLPattern, BaseTransport | None] = {
            **user_mounts,
            **proxy_mounts,
        }

    def _init_transport(
        self,
        verify: ssl.SSLContext | str | bool = True,
        cert: CertTypes | None = None,
        trust_env: bool = True,
        http1: bool = True,
        http2: bool = False,
        limits: Limits = DEFAULT_LIMITS,
        transport: BaseTransport | None = None,
    ) -> BaseTransport:
        if transport is not None:
            return transport

        return HTTPTransport(
            verify=verify,
            cert=cert,
            trust_env=trust_env,
            http1=http1,
            http2=http2,
            limits=limits,
        )

    def _init_proxy_transport(
        self,
        proxy: Proxy,
        verify: ssl.SSLContext | str | bool = True,
        cert: CertTypes | None = None,
        trust_env: bool = True,
        http1: bool = True,
        http2: bool = False,
        limits: Limits = DEFAULT_LIMITS,
    ) -> BaseTransport:
        return HTTPTransport(
            verify=verify,
            cert=cert,
            trust_env=trust_env,
            http1=http1,
            http2=http2,
            limits=limits,
            proxy=proxy,
        )

    def _transport_for_url(self, url: URL) -> BaseTransport:
        """
        Returns the transport instance that should be used for a given URL.
        This will either be the standard connection pool, or a proxy.
        """
        if not self._mounts:
            return self._transport
        for pattern, transport in self._mounts.items():
            if pattern.matches(url):
                return self._transport if transport is None else transport

        return self._transport

    def request(
        self,
        method: str,
        url: URL | str,
        *,
        content: RequestContent | None = None,
        data: RequestData | None = None,
        files: RequestFiles | None = None,
        json: typing.Any | None = None,
        params: QueryParamTypes | None = None,
        headers: HeaderTypes | None = None,
        cookies: CookieTypes | None = None,
        auth: AuthTypes | UseClientDefault | None = USE_CLIENT_DEFAULT,
        follow_redirects: bool | UseClientDefault = USE_CLIENT_DEFAULT,
        timeout: TimeoutTypes | UseClientDefault = USE_CLIENT_DEFAULT,
        extensions: RequestExtensions | None = None,
    ) -> Response:
        """
        Build and send a request.

        Equivalent to:

        ```python
        request = client.build_request(...)
        response = client.send(request, ...)
        ```

        See `Client.build_request()`, `Client.send()` and
        [Merging of configuration][0] for how the various parameters
        are merged with client-level configuration.

        [0]: /advanced/clients/#merging-of-configuration
        """
        try:
            if cookies is not None:
                message = (
                    "Setting per-request cookies=<...> is being deprecated, because "
                    "the expected behaviour on cookie persistence is ambiguous. Set "
                    "cookies directly on the client instance instead."
                )
                warnings.warn(message, DeprecationWarning, stacklevel=2)

            request = self.build_request(
                method=method,
                url=url,
                content=content,
                data=data,
                files=files,
                json=json,
                params=params,
                headers=headers,
                cookies=cookies,
                timeout=timeout,
                extensions=extensions,
            )
        except BaseException:
            _close_sync_content_on_error(content, data)
            raise
        return self.send(request, auth=auth, follow_redirects=follow_redirects)

    @contextmanager
    def stream(
        self,
        method: str,
        url: URL | str,
        *,
        content: RequestContent | None = None,
        data: RequestData | None = None,
        files: RequestFiles | None = None,
        json: typing.Any | None = None,
        params: QueryParamTypes | None = None,
        headers: HeaderTypes | None = None,
        cookies: CookieTypes | None = None,
        auth: AuthTypes | UseClientDefault | None = USE_CLIENT_DEFAULT,
        follow_redirects: bool | UseClientDefault = USE_CLIENT_DEFAULT,
        timeout: TimeoutTypes | UseClientDefault = USE_CLIENT_DEFAULT,
        extensions: RequestExtensions | None = None,
    ) -> typing.Iterator[Response]:
        """
        Alternative to `httpx.request()` that streams the response body
        instead of loading it into memory at once.

        **Parameters**: See `httpx.request`.

        See also: [Streaming Responses][0]

        [0]: /quickstart#streaming-responses
        """
        try:
            if cookies is not None:
                message = (
                    "Setting per-request cookies=<...> is being deprecated, because "
                    "the expected behaviour on cookie persistence is ambiguous. Set "
                    "cookies directly on the client instance instead."
                )
                warnings.warn(message, DeprecationWarning, stacklevel=2)

            request = self.build_request(
                method=method,
                url=url,
                content=content,
                data=data,
                files=files,
                json=json,
                params=params,
                headers=headers,
                cookies=cookies,
                timeout=timeout,
                extensions=extensions,
            )
        except BaseException:
            _close_sync_content_on_error(content, data)
            raise
        response = self.send(
            request=request,
            auth=auth,
            follow_redirects=follow_redirects,
            stream=True,
        )
        try:
            yield response
        finally:
            response.close()

    def send(
        self,
        request: Request,
        *,
        stream: bool = False,
        auth: AuthTypes | UseClientDefault | None = USE_CLIENT_DEFAULT,
        follow_redirects: bool | UseClientDefault = USE_CLIENT_DEFAULT,
    ) -> Response:
        """
        Send a request.

        The request is sent as-is, unmodified.

        Typically you'll want to build one with `Client.build_request()`
        so that any client-level configuration is merged into the request,
        but passing an explicit `httpx.Request()` is supported as well.

        See also: [Request instances][0]

        [0]: /advanced/clients/#request-instances
        """
        if type(request) is not Request and not isinstance(request, Request):
            raise TypeError(
                "Invalid type for 'request'. Expected Request, "
                f"got {type(request).__name__}."
            )
        try:
            if self._state == ClientState.CLOSED:
                raise RuntimeError(
                    "Cannot send a request, as the client has been closed."
                )

            follow_redirects = (
                self.follow_redirects
                if follow_redirects is USE_CLIENT_DEFAULT
                or isinstance(follow_redirects, UseClientDefault)
                else follow_redirects
            )

            if (
                "timeout" not in request.extensions
                or type(self)._set_timeout is not _BASE_CLIENT_SET_TIMEOUT
                or "_set_timeout" in self.__dict__
            ):
                self._set_timeout(request)

            auth = self._build_request_auth(request, auth)
            self._state = ClientState.OPENED
        except BaseException:
            _close_sync_request_streams_on_error(request)
            raise

        response = self._send_handling_auth(
            request,
            auth=auth,
            follow_redirects=follow_redirects,
            history=[],
        )
        try:
            if not stream:
                response.read()

            return response

        except BaseException as exc:
            try:
                response.close()
            finally:
                active_request = (
                    response._request if response._request is not None else request
                )
                _close_sync_request_streams_on_error(active_request)
            raise exc

    def _send_handling_auth(
        self,
        request: Request,
        auth: Auth,
        follow_redirects: bool,
        history: list[Response],
    ) -> Response:
        if (
            auth is _DEFAULT_AUTH
            and Auth.auth_flow is _DEFAULT_AUTH_FLOW
            and Auth.sync_auth_flow is _DEFAULT_SYNC_AUTH_FLOW
            and not Auth.requires_request_body
            and not Auth.requires_response_body
        ):
            return self._send_handling_redirects(
                request,
                follow_redirects=follow_redirects,
                history=history,
            )

        auth_flow: typing.Generator[Request, Response, None] | None = None
        response: Response | None = None
        initial_request = request
        initial_stream = request.stream
        initial_stream_dispatched = False
        redirects_followed = [0]
        try:
            try:
                auth_flow = _validate_sync_auth_flow(
                    auth.sync_auth_flow(request), "sync_auth_flow"
                )
                try:
                    yielded_first = next(auth_flow)
                except StopIteration:
                    raise RuntimeError(
                        "Auth flow must yield at least one Request."
                    ) from None
                first_request = _validate_auth_yielded_request(yielded_first)
            except BaseException:
                if request.stream is initial_stream or _was_closed_by_request_read(
                    initial_request, initial_stream
                ):
                    initial_stream_dispatched = True
                if (
                    isinstance(request.stream, SyncByteStream)
                    and not _was_closed_by_request_read(request, request.stream)
                    and not (
                        request.stream is initial_stream
                        and auth.requires_request_body
                        and getattr(auth.sync_auth_flow, "__func__", None)
                        is _DEFAULT_SYNC_AUTH_FLOW
                        and not _is_async_only_auth(auth)
                    )
                ):
                    _close_request_stream_on_error(request.stream)
                raise

            request = first_request
            if first_request.stream is initial_stream or _was_closed_by_request_read(
                initial_request, initial_stream
            ):
                initial_stream_dispatched = True

            while True:
                response = self._send_handling_redirects(
                    request,
                    follow_redirects=follow_redirects,
                    history=history,
                    redirects_followed=redirects_followed,
                )
                request = (
                    response._request if response._request is not None else request
                )
                prev_request = request
                prev_stream = request.stream
                prev_stream_closed = False
                next_request: Request | None = None
                try:
                    try:
                        try:
                            yielded = auth_flow.send(response)
                        finally:
                            if (
                                not initial_stream_dispatched
                                and _was_closed_by_request_read(
                                    initial_request, initial_stream
                                )
                            ):
                                initial_stream_dispatched = True
                    except StopIteration:
                        return response

                    next_request = _validate_auth_yielded_request(yielded)
                    if next_request.stream is initial_stream:
                        initial_stream_dispatched = True
                    response._read_bounded(_MAX_INTERMEDIATE_BODY_SIZE)
                    request = next_request
                    history.append(response)
                    if next_request.stream is not prev_stream and not (
                        _was_closed_by_request_read(prev_request, prev_stream)
                    ):
                        prev_stream_closed = True
                        _close_sync_request_stream(prev_stream)

                except BaseException as exc:
                    try:
                        response.close()
                    finally:
                        try:
                            _close_sync_request_streams_on_error(request, next_request)
                        finally:
                            if (
                                not prev_stream_closed
                                and prev_stream is not request.stream
                                and (
                                    next_request is None
                                    or prev_stream is not next_request.stream
                                )
                                and not _was_closed_by_request_read(
                                    prev_request, prev_stream
                                )
                            ):
                                _close_sync_request_stream(
                                    prev_stream, suppress_errors=True
                                )
                        response = None
                    raise exc

                response = None
        finally:
            try:
                if auth_flow is not None:
                    close = getattr(auth_flow, "close", None)
                    if callable(close):
                        try:
                            close()
                        except BaseException:
                            if response is not None:
                                try:
                                    response.close()
                                finally:
                                    _close_sync_request_streams_on_error(request)
                            raise
            finally:
                if not initial_stream_dispatched:
                    _close_sync_request_stream(initial_stream, suppress_errors=True)

    def _send_handling_redirects(
        self,
        request: Request,
        follow_redirects: bool,
        history: list[Response],
        *,
        redirects_followed: list[int] | None = None,
    ) -> Response:
        if redirects_followed is not None:
            redirect_count = redirects_followed[0]
        elif history:
            redirect_count = sum(1 for r in history if r.has_redirect_location)
        else:
            redirect_count = 0
        while True:
            replaced_streams: list[SyncByteStream | AsyncByteStream] | None = None
            try:
                if (
                    "timeout" not in request.extensions
                    or type(self)._set_timeout is not BaseClient._set_timeout
                    or "_set_timeout" in self.__dict__
                ):
                    self._set_timeout(request)
                if self.max_redirects < 0 or redirect_count > self.max_redirects:
                    raise TooManyRedirects(
                        "Exceeded maximum allowed redirects.", request=request
                    )

                request_hooks = self._event_hooks["request"]
                if request_hooks:
                    for hook in list(request_hooks):
                        prev_stream = request.stream
                        try:
                            _invoke_sync_event_hook(hook, request)
                        finally:
                            if (
                                request.stream is not prev_stream
                                and not _was_closed_by_request_read(
                                    request, prev_stream
                                )
                            ):
                                if replaced_streams is None:
                                    replaced_streams = []
                                replaced_streams.append(prev_stream)
            except BaseException:
                try:
                    if isinstance(
                        request.stream, SyncByteStream
                    ) and not _was_closed_by_request_read(request, request.stream):
                        _close_request_stream_on_error(request.stream)
                finally:
                    if replaced_streams is not None:
                        seen_ids = {id(request.stream)}
                        for prev_stream in reversed(replaced_streams):
                            prev_id = id(prev_stream)
                            if (
                                prev_id not in seen_ids
                                and not _was_closed_by_request_read(
                                    request, prev_stream
                                )
                            ):
                                seen_ids.add(prev_id)
                                _close_sync_request_stream(
                                    prev_stream, suppress_errors=True
                                )
                raise

            response = self._send_single_request(request)
            next_request: Request | None = None
            try:
                if history:
                    response.history = list(history)
                elif response.history:
                    response.history = []
                response_hooks = self._event_hooks["response"]
                if response_hooks:
                    for hook in list(response_hooks):
                        _invoke_sync_event_hook(hook, response)

                if (
                    type(response) is Response
                    and Response.has_redirect_location
                    is _RESPONSE_BUILTIN_HAS_REDIRECT_LOCATION
                    and response.status_code not in _REDIRECT_STATUS_CODES
                ) or not response.has_redirect_location:
                    return response

                if follow_redirects:
                    next_request = self._build_redirect_request(request, response)
                    if redirect_count >= self.max_redirects:
                        self._set_timeout(next_request)
                        raise TooManyRedirects(
                            "Exceeded maximum allowed redirects.", request=next_request
                        )
                    response._read_bounded(_MAX_INTERMEDIATE_BODY_SIZE)
                    prev_stream = request.stream
                    request = next_request
                    history.append(response)
                    redirect_count += 1
                    if redirects_followed is not None:
                        redirects_followed[0] = redirect_count
                    if next_request.stream is not prev_stream:
                        _close_sync_request_stream(prev_stream)
                else:
                    try:
                        response.next_request = self._build_redirect_request(
                            request, response
                        )
                    except RemoteProtocolError:
                        response.next_request = None
                    return response

            except BaseException as exc:
                try:
                    response.close()
                finally:
                    _close_sync_request_streams_on_error(request, next_request)
                raise exc

    def _send_single_request(self, request: Request) -> Response:
        """
        Sends a single request, without handling any redirections.
        """
        try:
            transport = self._transport_for_url(request.url)
        except BaseException:
            _close_sync_request_stream(request.stream, suppress_errors=True)
            raise
        start = time.perf_counter()

        if type(request.stream) is not ByteStream and not isinstance(
            request.stream, SyncByteStream
        ):
            raise RuntimeError(
                "Attempted to send an async request with a sync Client instance."
            )

        try:
            response = transport.handle_request(request)
        except BaseException as exc:
            try:
                if isinstance(exc, RequestError):
                    exc.request = request
            finally:
                if getattr(transport.handle_request, "__func__", None) not in (
                    HTTPTransport.handle_request,
                    WSGITransport.handle_request,
                ) and not _was_closed_by_request_read(request, request.stream):
                    _close_request_stream_on_error(request.stream)
            raise

        if type(response) is not Response and not isinstance(response, Response):
            if inspect.iscoroutine(response):
                response.close()
            _close_sync_request_stream(request.stream, suppress_errors=True)
            raise TypeError(
                f"Transport must return a Response, got {type(response).__name__}."
            )

        if (
            type(response.stream) is not ResponseStream
            and type(response.stream) is not ByteStream
            and not isinstance(response.stream, SyncByteStream)
        ):
            _close_request_stream_on_error(request.stream)
            raise RuntimeError(
                "Attempted to return an async response stream from a sync transport."
            )

        response.request = request
        if response.is_closed:
            if not hasattr(response, "_elapsed"):
                elapsed = time.perf_counter() - start
                response.elapsed = datetime.timedelta(seconds=elapsed)
        else:
            response.stream = BoundSyncStream(
                response.stream, response=response, start=start
            )
        try:
            if type(request.stream) is not ByteStream:
                sync_inner: object = (
                    request.stream._sync_stream
                    if isinstance(request.stream, _DualIteratorByteStream)
                    else request.stream
                )
                if (
                    isinstance(sync_inner, IteratorByteStream)
                    and sync_inner._is_stream_consumed
                    and (
                        sync_inner._is_generator
                        or (
                            sync_inner._read is None
                            and _is_sync_iterator(sync_inner._stream)
                        )
                    )
                ):
                    request.stream.close()
            self.cookies.extract_cookies(response)
            response.default_encoding = self._default_encoding

            if logger.isEnabledFor(logging.INFO):
                logger.info(
                    'HTTP Request: %s %s "%s %d %s"',
                    request.method,
                    request.url._masked_str(),
                    response.http_version,
                    response.status_code,
                    response.reason_phrase,
                )
        except BaseException:
            try:
                response.close()
            finally:
                _close_sync_request_streams_on_error(request)
            raise

        return response

    def get(
        self,
        url: URL | str,
        *,
        params: QueryParamTypes | None = None,
        headers: HeaderTypes | None = None,
        cookies: CookieTypes | None = None,
        auth: AuthTypes | UseClientDefault | None = USE_CLIENT_DEFAULT,
        follow_redirects: bool | UseClientDefault = USE_CLIENT_DEFAULT,
        timeout: TimeoutTypes | UseClientDefault = USE_CLIENT_DEFAULT,
        extensions: RequestExtensions | None = None,
    ) -> Response:
        """
        Send a `GET` request.

        **Parameters**: See `httpx.request`.
        """
        return self.request(
            "GET",
            url,
            params=params,
            headers=headers,
            cookies=cookies,
            auth=auth,
            follow_redirects=follow_redirects,
            timeout=timeout,
            extensions=extensions,
        )

    def options(
        self,
        url: URL | str,
        *,
        params: QueryParamTypes | None = None,
        headers: HeaderTypes | None = None,
        cookies: CookieTypes | None = None,
        auth: AuthTypes | UseClientDefault = USE_CLIENT_DEFAULT,
        follow_redirects: bool | UseClientDefault = USE_CLIENT_DEFAULT,
        timeout: TimeoutTypes | UseClientDefault = USE_CLIENT_DEFAULT,
        extensions: RequestExtensions | None = None,
    ) -> Response:
        """
        Send an `OPTIONS` request.

        **Parameters**: See `httpx.request`.
        """
        return self.request(
            "OPTIONS",
            url,
            params=params,
            headers=headers,
            cookies=cookies,
            auth=auth,
            follow_redirects=follow_redirects,
            timeout=timeout,
            extensions=extensions,
        )

    def head(
        self,
        url: URL | str,
        *,
        params: QueryParamTypes | None = None,
        headers: HeaderTypes | None = None,
        cookies: CookieTypes | None = None,
        auth: AuthTypes | UseClientDefault = USE_CLIENT_DEFAULT,
        follow_redirects: bool | UseClientDefault = USE_CLIENT_DEFAULT,
        timeout: TimeoutTypes | UseClientDefault = USE_CLIENT_DEFAULT,
        extensions: RequestExtensions | None = None,
    ) -> Response:
        """
        Send a `HEAD` request.

        **Parameters**: See `httpx.request`.
        """
        return self.request(
            "HEAD",
            url,
            params=params,
            headers=headers,
            cookies=cookies,
            auth=auth,
            follow_redirects=follow_redirects,
            timeout=timeout,
            extensions=extensions,
        )

    def post(
        self,
        url: URL | str,
        *,
        content: RequestContent | None = None,
        data: RequestData | None = None,
        files: RequestFiles | None = None,
        json: typing.Any | None = None,
        params: QueryParamTypes | None = None,
        headers: HeaderTypes | None = None,
        cookies: CookieTypes | None = None,
        auth: AuthTypes | UseClientDefault = USE_CLIENT_DEFAULT,
        follow_redirects: bool | UseClientDefault = USE_CLIENT_DEFAULT,
        timeout: TimeoutTypes | UseClientDefault = USE_CLIENT_DEFAULT,
        extensions: RequestExtensions | None = None,
    ) -> Response:
        """
        Send a `POST` request.

        **Parameters**: See `httpx.request`.
        """
        return self.request(
            "POST",
            url,
            content=content,
            data=data,
            files=files,
            json=json,
            params=params,
            headers=headers,
            cookies=cookies,
            auth=auth,
            follow_redirects=follow_redirects,
            timeout=timeout,
            extensions=extensions,
        )

    def put(
        self,
        url: URL | str,
        *,
        content: RequestContent | None = None,
        data: RequestData | None = None,
        files: RequestFiles | None = None,
        json: typing.Any | None = None,
        params: QueryParamTypes | None = None,
        headers: HeaderTypes | None = None,
        cookies: CookieTypes | None = None,
        auth: AuthTypes | UseClientDefault = USE_CLIENT_DEFAULT,
        follow_redirects: bool | UseClientDefault = USE_CLIENT_DEFAULT,
        timeout: TimeoutTypes | UseClientDefault = USE_CLIENT_DEFAULT,
        extensions: RequestExtensions | None = None,
    ) -> Response:
        """
        Send a `PUT` request.

        **Parameters**: See `httpx.request`.
        """
        return self.request(
            "PUT",
            url,
            content=content,
            data=data,
            files=files,
            json=json,
            params=params,
            headers=headers,
            cookies=cookies,
            auth=auth,
            follow_redirects=follow_redirects,
            timeout=timeout,
            extensions=extensions,
        )

    def patch(
        self,
        url: URL | str,
        *,
        content: RequestContent | None = None,
        data: RequestData | None = None,
        files: RequestFiles | None = None,
        json: typing.Any | None = None,
        params: QueryParamTypes | None = None,
        headers: HeaderTypes | None = None,
        cookies: CookieTypes | None = None,
        auth: AuthTypes | UseClientDefault = USE_CLIENT_DEFAULT,
        follow_redirects: bool | UseClientDefault = USE_CLIENT_DEFAULT,
        timeout: TimeoutTypes | UseClientDefault = USE_CLIENT_DEFAULT,
        extensions: RequestExtensions | None = None,
    ) -> Response:
        """
        Send a `PATCH` request.

        **Parameters**: See `httpx.request`.
        """
        return self.request(
            "PATCH",
            url,
            content=content,
            data=data,
            files=files,
            json=json,
            params=params,
            headers=headers,
            cookies=cookies,
            auth=auth,
            follow_redirects=follow_redirects,
            timeout=timeout,
            extensions=extensions,
        )

    def delete(
        self,
        url: URL | str,
        *,
        params: QueryParamTypes | None = None,
        headers: HeaderTypes | None = None,
        cookies: CookieTypes | None = None,
        auth: AuthTypes | UseClientDefault = USE_CLIENT_DEFAULT,
        follow_redirects: bool | UseClientDefault = USE_CLIENT_DEFAULT,
        timeout: TimeoutTypes | UseClientDefault = USE_CLIENT_DEFAULT,
        extensions: RequestExtensions | None = None,
    ) -> Response:
        """
        Send a `DELETE` request.

        **Parameters**: See `httpx.request`.
        """
        return self.request(
            "DELETE",
            url,
            params=params,
            headers=headers,
            cookies=cookies,
            auth=auth,
            follow_redirects=follow_redirects,
            timeout=timeout,
            extensions=extensions,
        )

    def close(self) -> None:
        """
        Close transport and proxies.
        """
        if self._state != ClientState.CLOSED:
            self._state = ClientState.CLOSED

            first_exc: BaseException | None = None
            for transport in _unique_transports(
                (self._transport, *self._mounts.values())
            ):
                try:
                    transport.close()
                except BaseException as exc:
                    if first_exc is None:
                        first_exc = exc
            if first_exc is not None:
                raise first_exc

    def __enter__(self: T) -> T:
        if self._state != ClientState.UNOPENED:
            msg = {
                ClientState.OPENED: "Cannot open a client instance more than once.",
                ClientState.CLOSED: (
                    "Cannot reopen a client instance, once it has been closed."
                ),
            }[self._state]
            raise RuntimeError(msg)

        self._state = ClientState.OPENED

        entered: list[BaseTransport] = []
        try:
            for transport in _unique_transports(
                (self._transport, *self._mounts.values())
            ):
                transport.__enter__()
                entered.append(transport)
        except BaseException as exc:
            self._state = ClientState.CLOSED
            for transport in reversed(entered):
                try:
                    transport.__exit__(type(exc), exc, exc.__traceback__)
                except BaseException:
                    pass
            raise
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None = None,
        exc_value: BaseException | None = None,
        traceback: TracebackType | None = None,
    ) -> None:
        self._state = ClientState.CLOSED

        first_exc: BaseException | None = None
        for transport in _unique_transports((self._transport, *self._mounts.values())):
            try:
                transport.__exit__(exc_type, exc_value, traceback)
            except BaseException as exc:
                if first_exc is None:
                    first_exc = exc
        if first_exc is not None:
            raise first_exc


class AsyncClient(BaseClient):
    """
    An asynchronous HTTP client, with connection pooling, HTTP/2, redirects,
    cookie persistence, etc.

    It can be shared between tasks.

    Usage:

    ```python
    >>> async with httpx.AsyncClient() as client:
    >>>     response = await client.get('https://example.org')
    ```

    **Parameters:**

    * **auth** - *(optional)* An authentication class to use when sending
    requests.
    * **params** - *(optional)* Query parameters to include in request URLs, as
    a string, dictionary, or sequence of two-tuples.
    * **headers** - *(optional)* Dictionary of HTTP headers to include when
    sending requests.
    * **cookies** - *(optional)* Dictionary of Cookie items to include when
    sending requests.
    * **verify** - *(optional)* Either `True` to use an SSL context with the
    default CA bundle, `False` to disable verification, or an instance of
    `ssl.SSLContext` to use a custom context.
    * **http2** - *(optional)* A boolean indicating if HTTP/2 support should be
    enabled. Defaults to `False`.
    * **proxy** - *(optional)* A proxy URL where all the traffic should be routed.
    * **timeout** - *(optional)* The timeout configuration to use when sending
    requests.
    * **limits** - *(optional)* The limits configuration to use.
    * **max_redirects** - *(optional)* The maximum number of redirect responses
    that should be followed.
    * **base_url** - *(optional)* A URL to use as the base when building
    request URLs.
    * **transport** - *(optional)* A transport class to use for sending requests
    over the network.
    * **trust_env** - *(optional)* Enables or disables usage of environment
    variables for configuration.
    * **default_encoding** - *(optional)* The default encoding to use for decoding
    response text, if no charset information is included in a response Content-Type
    header. Set to a callable for automatic character set detection. Default: "utf-8".
    """

    def __init__(
        self,
        *,
        auth: AuthTypes | None = None,
        params: QueryParamTypes | None = None,
        headers: HeaderTypes | None = None,
        cookies: CookieTypes | None = None,
        verify: ssl.SSLContext | str | bool = True,
        cert: CertTypes | None = None,
        http1: bool = True,
        http2: bool = False,
        proxy: ProxyTypes | None = None,
        mounts: None | (typing.Mapping[str, AsyncBaseTransport | None]) = None,
        timeout: TimeoutTypes = DEFAULT_TIMEOUT_CONFIG,
        follow_redirects: bool = False,
        limits: Limits = DEFAULT_LIMITS,
        max_redirects: int = DEFAULT_MAX_REDIRECTS,
        event_hooks: None | (typing.Mapping[str, list[EventHook]]) = None,
        base_url: URL | str = "",
        transport: AsyncBaseTransport | None = None,
        trust_env: bool = True,
        default_encoding: str | typing.Callable[[bytes], str] = "utf-8",
    ) -> None:
        super().__init__(
            auth=auth,
            params=params,
            headers=headers,
            cookies=cookies,
            timeout=timeout,
            follow_redirects=follow_redirects,
            max_redirects=max_redirects,
            event_hooks=event_hooks,
            base_url=base_url,
            trust_env=trust_env,
            default_encoding=default_encoding,
        )

        if http2:
            try:
                import h2  # noqa
            except ImportError:  # pragma: no cover
                raise ImportError(
                    "Using http2=True, but the 'h2' package is not installed. "
                    "Make sure to install httpx using `pip install httpx[http2]`."
                ) from None

        _validate_transport_and_mounts(transport, mounts, is_async=True)

        allow_env_proxies = trust_env and transport is None
        proxy_map = self._get_proxy_map(proxy, allow_env_proxies)

        user_mounts: dict[URLPattern, AsyncBaseTransport | None] = (
            dict(
                sorted(
                    (URLPattern(key), mount_transport)
                    for key, mount_transport in mounts.items()
                )
            )
            if mounts is not None
            else {}
        )
        unshadowed_proxies = _iter_unshadowed_proxies(proxy_map, user_mounts)

        self._transport = self._init_transport(
            verify=verify,
            cert=cert,
            trust_env=trust_env,
            http1=http1,
            http2=http2,
            limits=limits,
            transport=transport,
        )
        proxy_mounts: dict[URLPattern, AsyncBaseTransport | None] = {
            pattern: None
            if proxy_obj is None
            else self._init_proxy_transport(
                proxy_obj,
                verify=verify,
                cert=cert,
                trust_env=trust_env,
                http1=http1,
                http2=http2,
                limits=limits,
            )
            for pattern, proxy_obj in unshadowed_proxies
        }
        self._mounts: dict[URLPattern, AsyncBaseTransport | None] = {
            **user_mounts,
            **proxy_mounts,
        }

    def _init_transport(
        self,
        verify: ssl.SSLContext | str | bool = True,
        cert: CertTypes | None = None,
        trust_env: bool = True,
        http1: bool = True,
        http2: bool = False,
        limits: Limits = DEFAULT_LIMITS,
        transport: AsyncBaseTransport | None = None,
    ) -> AsyncBaseTransport:
        if transport is not None:
            return transport

        return AsyncHTTPTransport(
            verify=verify,
            cert=cert,
            trust_env=trust_env,
            http1=http1,
            http2=http2,
            limits=limits,
        )

    def _init_proxy_transport(
        self,
        proxy: Proxy,
        verify: ssl.SSLContext | str | bool = True,
        cert: CertTypes | None = None,
        trust_env: bool = True,
        http1: bool = True,
        http2: bool = False,
        limits: Limits = DEFAULT_LIMITS,
    ) -> AsyncBaseTransport:
        return AsyncHTTPTransport(
            verify=verify,
            cert=cert,
            trust_env=trust_env,
            http1=http1,
            http2=http2,
            limits=limits,
            proxy=proxy,
        )

    def _transport_for_url(self, url: URL) -> AsyncBaseTransport:
        """
        Returns the transport instance that should be used for a given URL.
        This will either be the standard connection pool, or a proxy.
        """
        if not self._mounts:
            return self._transport
        for pattern, transport in self._mounts.items():
            if pattern.matches(url):
                return self._transport if transport is None else transport

        return self._transport

    async def request(
        self,
        method: str,
        url: URL | str,
        *,
        content: RequestContent | None = None,
        data: RequestData | None = None,
        files: RequestFiles | None = None,
        json: typing.Any | None = None,
        params: QueryParamTypes | None = None,
        headers: HeaderTypes | None = None,
        cookies: CookieTypes | None = None,
        auth: AuthTypes | UseClientDefault | None = USE_CLIENT_DEFAULT,
        follow_redirects: bool | UseClientDefault = USE_CLIENT_DEFAULT,
        timeout: TimeoutTypes | UseClientDefault = USE_CLIENT_DEFAULT,
        extensions: RequestExtensions | None = None,
    ) -> Response:
        """
        Build and send a request.

        Equivalent to:

        ```python
        request = client.build_request(...)
        response = await client.send(request, ...)
        ```

        See `AsyncClient.build_request()`, `AsyncClient.send()`
        and [Merging of configuration][0] for how the various parameters
        are merged with client-level configuration.

        [0]: /advanced/clients/#merging-of-configuration
        """

        try:
            if cookies is not None:
                message = (
                    "Setting per-request cookies=<...> is being deprecated, because "
                    "the expected behaviour on cookie persistence is ambiguous. Set "
                    "cookies directly on the client instance instead."
                )
                warnings.warn(message, DeprecationWarning, stacklevel=2)

            request = self.build_request(
                method=method,
                url=url,
                content=content,
                data=data,
                files=files,
                json=json,
                params=params,
                headers=headers,
                cookies=cookies,
                timeout=timeout,
                extensions=extensions,
            )
        except BaseException:
            await _aclose_async_content_on_error(content, data)
            raise
        return await self.send(request, auth=auth, follow_redirects=follow_redirects)

    @asynccontextmanager
    async def stream(
        self,
        method: str,
        url: URL | str,
        *,
        content: RequestContent | None = None,
        data: RequestData | None = None,
        files: RequestFiles | None = None,
        json: typing.Any | None = None,
        params: QueryParamTypes | None = None,
        headers: HeaderTypes | None = None,
        cookies: CookieTypes | None = None,
        auth: AuthTypes | UseClientDefault | None = USE_CLIENT_DEFAULT,
        follow_redirects: bool | UseClientDefault = USE_CLIENT_DEFAULT,
        timeout: TimeoutTypes | UseClientDefault = USE_CLIENT_DEFAULT,
        extensions: RequestExtensions | None = None,
    ) -> typing.AsyncIterator[Response]:
        """
        Alternative to `httpx.request()` that streams the response body
        instead of loading it into memory at once.

        **Parameters**: See `httpx.request`.

        See also: [Streaming Responses][0]

        [0]: /quickstart#streaming-responses
        """
        try:
            if cookies is not None:
                message = (
                    "Setting per-request cookies=<...> is being deprecated, because "
                    "the expected behaviour on cookie persistence is ambiguous. Set "
                    "cookies directly on the client instance instead."
                )
                warnings.warn(message, DeprecationWarning, stacklevel=2)

            request = self.build_request(
                method=method,
                url=url,
                content=content,
                data=data,
                files=files,
                json=json,
                params=params,
                headers=headers,
                cookies=cookies,
                timeout=timeout,
                extensions=extensions,
            )
        except BaseException:
            await _aclose_async_content_on_error(content, data)
            raise
        response = await self.send(
            request=request,
            auth=auth,
            follow_redirects=follow_redirects,
            stream=True,
        )
        try:
            yield response
        finally:
            with _shield_cancellation():
                await response.aclose()

    async def send(
        self,
        request: Request,
        *,
        stream: bool = False,
        auth: AuthTypes | UseClientDefault | None = USE_CLIENT_DEFAULT,
        follow_redirects: bool | UseClientDefault = USE_CLIENT_DEFAULT,
    ) -> Response:
        """
        Send a request.

        The request is sent as-is, unmodified.

        Typically you'll want to build one with `AsyncClient.build_request()`
        so that any client-level configuration is merged into the request,
        but passing an explicit `httpx.Request()` is supported as well.

        See also: [Request instances][0]

        [0]: /advanced/clients/#request-instances
        """
        if type(request) is not Request and not isinstance(request, Request):
            raise TypeError(
                "Invalid type for 'request'. Expected Request, "
                f"got {type(request).__name__}."
            )
        try:
            if self._state == ClientState.CLOSED:
                raise RuntimeError(
                    "Cannot send a request, as the client has been closed."
                )

            follow_redirects = (
                self.follow_redirects
                if follow_redirects is USE_CLIENT_DEFAULT
                or isinstance(follow_redirects, UseClientDefault)
                else follow_redirects
            )

            if (
                "timeout" not in request.extensions
                or type(self)._set_timeout is not _BASE_CLIENT_SET_TIMEOUT
                or "_set_timeout" in self.__dict__
            ):
                self._set_timeout(request)

            auth = self._build_request_auth(request, auth)
            self._state = ClientState.OPENED
        except BaseException:
            await _aclose_async_request_streams_on_error(request)
            raise

        response = await self._send_handling_auth(
            request,
            auth=auth,
            follow_redirects=follow_redirects,
            history=[],
        )
        try:
            if not stream:
                await response.aread()

            return response

        except BaseException as exc:
            try:
                with _shield_cancellation():
                    await response.aclose()
            finally:
                active_request = (
                    response._request if response._request is not None else request
                )
                await _aclose_async_request_streams_on_error(active_request)
            raise exc

    async def _send_handling_auth(
        self,
        request: Request,
        auth: Auth,
        follow_redirects: bool,
        history: list[Response],
    ) -> Response:
        if (
            auth is _DEFAULT_AUTH
            and Auth.auth_flow is _DEFAULT_AUTH_FLOW
            and Auth.async_auth_flow is _DEFAULT_ASYNC_AUTH_FLOW
            and not Auth.requires_request_body
            and not Auth.requires_response_body
        ):
            return await self._send_handling_redirects(
                request,
                follow_redirects=follow_redirects,
                history=history,
            )

        auth_flow: typing.AsyncGenerator[Request, Response] | None = None
        response: Response | None = None
        initial_request = request
        initial_stream = request.stream
        initial_stream_dispatched = False
        redirects_followed = [0]
        try:
            try:
                auth_flow = _validate_async_auth_flow(auth.async_auth_flow(request))
                try:
                    yielded_first = await auth_flow.__anext__()
                except StopAsyncIteration:
                    raise RuntimeError(
                        "Auth flow must yield at least one Request."
                    ) from None
                first_request = _validate_auth_yielded_request(yielded_first)
            except BaseException:
                if request.stream is initial_stream or _was_closed_by_request_read(
                    initial_request, initial_stream
                ):
                    initial_stream_dispatched = True
                if not _was_closed_by_request_read(request, request.stream):
                    if isinstance(request.stream, AsyncByteStream):
                        if not (
                            request.stream is initial_stream
                            and auth.requires_request_body
                            and getattr(auth.async_auth_flow, "__func__", None)
                            is _DEFAULT_ASYNC_AUTH_FLOW
                            and not _is_sync_only_auth(auth)
                        ):
                            await _aclose_request_stream_on_error(request.stream)
                    elif isinstance(request.stream, SyncByteStream):
                        _close_sync_request_stream(request.stream, suppress_errors=True)
                raise

            request = first_request
            if first_request.stream is initial_stream or _was_closed_by_request_read(
                initial_request, initial_stream
            ):
                initial_stream_dispatched = True

            while True:
                response = await self._send_handling_redirects(
                    request,
                    follow_redirects=follow_redirects,
                    history=history,
                    redirects_followed=redirects_followed,
                )
                request = (
                    response._request if response._request is not None else request
                )
                prev_request = request
                prev_stream = request.stream
                prev_stream_closed = False
                next_request: Request | None = None
                try:
                    try:
                        try:
                            yielded = await auth_flow.asend(response)
                        finally:
                            if (
                                not initial_stream_dispatched
                                and _was_closed_by_request_read(
                                    initial_request, initial_stream
                                )
                            ):
                                initial_stream_dispatched = True
                    except StopAsyncIteration:
                        return response

                    next_request = _validate_auth_yielded_request(yielded)
                    if next_request.stream is initial_stream:
                        initial_stream_dispatched = True
                    await response._aread_bounded(_MAX_INTERMEDIATE_BODY_SIZE)
                    request = next_request
                    history.append(response)
                    if next_request.stream is not prev_stream and not (
                        _was_closed_by_request_read(prev_request, prev_stream)
                    ):
                        prev_stream_closed = True
                        await _aclose_async_request_stream(prev_stream)

                except BaseException as exc:
                    try:
                        with _shield_cancellation():
                            await response.aclose()
                    finally:
                        try:
                            await _aclose_async_request_streams_on_error(
                                request, next_request
                            )
                        finally:
                            if (
                                not prev_stream_closed
                                and prev_stream is not request.stream
                                and (
                                    next_request is None
                                    or prev_stream is not next_request.stream
                                )
                                and not _was_closed_by_request_read(
                                    prev_request, prev_stream
                                )
                            ):
                                await _aclose_async_request_stream(
                                    prev_stream, suppress_errors=True
                                )
                        response = None
                    raise exc

                response = None
        finally:
            try:
                if auth_flow is not None:
                    aclose = getattr(auth_flow, "aclose", None)
                    if callable(aclose):
                        try:
                            with _shield_cancellation():
                                await aclose()
                        except BaseException:
                            if response is not None:
                                try:
                                    with _shield_cancellation():
                                        await response.aclose()
                                finally:
                                    await _aclose_async_request_streams_on_error(
                                        request
                                    )
                            raise
            finally:
                if not initial_stream_dispatched:
                    await _aclose_async_request_stream(
                        initial_stream, suppress_errors=True
                    )

    async def _send_handling_redirects(
        self,
        request: Request,
        follow_redirects: bool,
        history: list[Response],
        *,
        redirects_followed: list[int] | None = None,
    ) -> Response:
        if redirects_followed is not None:
            redirect_count = redirects_followed[0]
        elif history:
            redirect_count = sum(1 for r in history if r.has_redirect_location)
        else:
            redirect_count = 0
        while True:
            replaced_streams: list[SyncByteStream | AsyncByteStream] | None = None
            try:
                if (
                    "timeout" not in request.extensions
                    or type(self)._set_timeout is not BaseClient._set_timeout
                    or "_set_timeout" in self.__dict__
                ):
                    self._set_timeout(request)
                if self.max_redirects < 0 or redirect_count > self.max_redirects:
                    raise TooManyRedirects(
                        "Exceeded maximum allowed redirects.", request=request
                    )

                request_hooks = self._event_hooks["request"]
                if request_hooks:
                    for hook in list(request_hooks):
                        prev_stream = request.stream
                        try:
                            await _invoke_async_event_hook(hook, request)
                        finally:
                            if (
                                request.stream is not prev_stream
                                and not _was_closed_by_request_read(
                                    request, prev_stream
                                )
                            ):
                                if replaced_streams is None:
                                    replaced_streams = []
                                replaced_streams.append(prev_stream)
            except BaseException:
                try:
                    if not _was_closed_by_request_read(request, request.stream):
                        if isinstance(request.stream, AsyncByteStream):
                            with _shield_cancellation():
                                await _aclose_request_stream_on_error(request.stream)
                        elif isinstance(request.stream, SyncByteStream):
                            _close_sync_request_stream(
                                request.stream, suppress_errors=True
                            )
                finally:
                    if replaced_streams is not None:
                        seen_ids = {id(request.stream)}
                        for prev_stream in reversed(replaced_streams):
                            prev_id = id(prev_stream)
                            if (
                                prev_id not in seen_ids
                                and not _was_closed_by_request_read(
                                    request, prev_stream
                                )
                            ):
                                seen_ids.add(prev_id)
                                await _aclose_async_request_stream(
                                    prev_stream, suppress_errors=True
                                )
                raise

            response = await self._send_single_request(request)
            next_request: Request | None = None
            try:
                if history:
                    response.history = list(history)
                elif response.history:
                    response.history = []
                response_hooks = self._event_hooks["response"]
                if response_hooks:
                    for hook in list(response_hooks):
                        await _invoke_async_event_hook(hook, response)

                if (
                    type(response) is Response
                    and Response.has_redirect_location
                    is _RESPONSE_BUILTIN_HAS_REDIRECT_LOCATION
                    and response.status_code not in _REDIRECT_STATUS_CODES
                ) or not response.has_redirect_location:
                    return response

                if follow_redirects:
                    next_request = self._build_redirect_request(request, response)
                    if redirect_count >= self.max_redirects:
                        self._set_timeout(next_request)
                        raise TooManyRedirects(
                            "Exceeded maximum allowed redirects.", request=next_request
                        )
                    await response._aread_bounded(_MAX_INTERMEDIATE_BODY_SIZE)
                    prev_stream = request.stream
                    request = next_request
                    history.append(response)
                    redirect_count += 1
                    if redirects_followed is not None:
                        redirects_followed[0] = redirect_count
                    if next_request.stream is not prev_stream:
                        await _aclose_async_request_stream(prev_stream)
                else:
                    try:
                        response.next_request = self._build_redirect_request(
                            request, response
                        )
                    except RemoteProtocolError:
                        response.next_request = None
                    return response

            except BaseException as exc:
                try:
                    with _shield_cancellation():
                        await response.aclose()
                finally:
                    await _aclose_async_request_streams_on_error(request, next_request)
                raise exc

    async def _send_single_request(self, request: Request) -> Response:
        """
        Sends a single request, without handling any redirections.
        """
        try:
            transport = self._transport_for_url(request.url)
        except BaseException:
            await _aclose_async_request_stream(request.stream, suppress_errors=True)
            raise
        start = time.perf_counter()

        if type(request.stream) is not ByteStream and not isinstance(
            request.stream, AsyncByteStream
        ):
            _close_sync_request_stream(request.stream, suppress_errors=True)
            raise RuntimeError(
                "Attempted to send a sync request with an AsyncClient instance."
            )

        try:
            response = await transport.handle_async_request(request)
        except BaseException as exc:
            try:
                if isinstance(exc, RequestError):
                    exc.request = request
            finally:
                if getattr(transport.handle_async_request, "__func__", None) not in (
                    AsyncHTTPTransport.handle_async_request,
                    ASGITransport.handle_async_request,
                ) and not _was_closed_by_request_read(request, request.stream):
                    await _aclose_request_stream_on_error(request.stream)
            raise

        if type(response) is not Response and not isinstance(response, Response):
            if inspect.iscoroutine(response):
                response.close()
            await _aclose_async_request_stream(request.stream, suppress_errors=True)
            raise TypeError(
                f"Transport must return a Response, got {type(response).__name__}."
            )

        if (
            type(response.stream) is not AsyncResponseStream
            and type(response.stream) is not ByteStream
            and not isinstance(response.stream, AsyncByteStream)
        ):
            try:
                if isinstance(response.stream, SyncByteStream):
                    try:
                        response.close()
                    except Exception:
                        pass
            finally:
                await _aclose_request_stream_on_error(request.stream)
            raise RuntimeError(
                "Attempted to return a sync response stream from an async transport."
            )
        response.request = request
        if response.is_closed:
            if not hasattr(response, "_elapsed"):
                elapsed = time.perf_counter() - start
                response.elapsed = datetime.timedelta(seconds=elapsed)
        else:
            response.stream = BoundAsyncStream(
                response.stream, response=response, start=start
            )
        try:
            if type(request.stream) is not ByteStream:
                async_inner: object = (
                    request.stream._async_stream
                    if isinstance(request.stream, _DualIteratorByteStream)
                    else request.stream
                )
                if (
                    isinstance(async_inner, AsyncIteratorByteStream)
                    and async_inner._is_stream_consumed
                    and (
                        async_inner._is_generator
                        or (
                            async_inner._aread is None
                            and _is_async_iterator(async_inner._stream)
                        )
                    )
                ):
                    with _shield_cancellation():
                        await request.stream.aclose()
            self.cookies.extract_cookies(response)
            response.default_encoding = self._default_encoding

            if logger.isEnabledFor(logging.INFO):
                logger.info(
                    'HTTP Request: %s %s "%s %d %s"',
                    request.method,
                    request.url._masked_str(),
                    response.http_version,
                    response.status_code,
                    response.reason_phrase,
                )
        except BaseException:
            try:
                with _shield_cancellation():
                    await response.aclose()
            finally:
                await _aclose_async_request_streams_on_error(request)
            raise

        return response

    async def get(
        self,
        url: URL | str,
        *,
        params: QueryParamTypes | None = None,
        headers: HeaderTypes | None = None,
        cookies: CookieTypes | None = None,
        auth: AuthTypes | UseClientDefault | None = USE_CLIENT_DEFAULT,
        follow_redirects: bool | UseClientDefault = USE_CLIENT_DEFAULT,
        timeout: TimeoutTypes | UseClientDefault = USE_CLIENT_DEFAULT,
        extensions: RequestExtensions | None = None,
    ) -> Response:
        """
        Send a `GET` request.

        **Parameters**: See `httpx.request`.
        """
        return await self.request(
            "GET",
            url,
            params=params,
            headers=headers,
            cookies=cookies,
            auth=auth,
            follow_redirects=follow_redirects,
            timeout=timeout,
            extensions=extensions,
        )

    async def options(
        self,
        url: URL | str,
        *,
        params: QueryParamTypes | None = None,
        headers: HeaderTypes | None = None,
        cookies: CookieTypes | None = None,
        auth: AuthTypes | UseClientDefault = USE_CLIENT_DEFAULT,
        follow_redirects: bool | UseClientDefault = USE_CLIENT_DEFAULT,
        timeout: TimeoutTypes | UseClientDefault = USE_CLIENT_DEFAULT,
        extensions: RequestExtensions | None = None,
    ) -> Response:
        """
        Send an `OPTIONS` request.

        **Parameters**: See `httpx.request`.
        """
        return await self.request(
            "OPTIONS",
            url,
            params=params,
            headers=headers,
            cookies=cookies,
            auth=auth,
            follow_redirects=follow_redirects,
            timeout=timeout,
            extensions=extensions,
        )

    async def head(
        self,
        url: URL | str,
        *,
        params: QueryParamTypes | None = None,
        headers: HeaderTypes | None = None,
        cookies: CookieTypes | None = None,
        auth: AuthTypes | UseClientDefault = USE_CLIENT_DEFAULT,
        follow_redirects: bool | UseClientDefault = USE_CLIENT_DEFAULT,
        timeout: TimeoutTypes | UseClientDefault = USE_CLIENT_DEFAULT,
        extensions: RequestExtensions | None = None,
    ) -> Response:
        """
        Send a `HEAD` request.

        **Parameters**: See `httpx.request`.
        """
        return await self.request(
            "HEAD",
            url,
            params=params,
            headers=headers,
            cookies=cookies,
            auth=auth,
            follow_redirects=follow_redirects,
            timeout=timeout,
            extensions=extensions,
        )

    async def post(
        self,
        url: URL | str,
        *,
        content: RequestContent | None = None,
        data: RequestData | None = None,
        files: RequestFiles | None = None,
        json: typing.Any | None = None,
        params: QueryParamTypes | None = None,
        headers: HeaderTypes | None = None,
        cookies: CookieTypes | None = None,
        auth: AuthTypes | UseClientDefault = USE_CLIENT_DEFAULT,
        follow_redirects: bool | UseClientDefault = USE_CLIENT_DEFAULT,
        timeout: TimeoutTypes | UseClientDefault = USE_CLIENT_DEFAULT,
        extensions: RequestExtensions | None = None,
    ) -> Response:
        """
        Send a `POST` request.

        **Parameters**: See `httpx.request`.
        """
        return await self.request(
            "POST",
            url,
            content=content,
            data=data,
            files=files,
            json=json,
            params=params,
            headers=headers,
            cookies=cookies,
            auth=auth,
            follow_redirects=follow_redirects,
            timeout=timeout,
            extensions=extensions,
        )

    async def put(
        self,
        url: URL | str,
        *,
        content: RequestContent | None = None,
        data: RequestData | None = None,
        files: RequestFiles | None = None,
        json: typing.Any | None = None,
        params: QueryParamTypes | None = None,
        headers: HeaderTypes | None = None,
        cookies: CookieTypes | None = None,
        auth: AuthTypes | UseClientDefault = USE_CLIENT_DEFAULT,
        follow_redirects: bool | UseClientDefault = USE_CLIENT_DEFAULT,
        timeout: TimeoutTypes | UseClientDefault = USE_CLIENT_DEFAULT,
        extensions: RequestExtensions | None = None,
    ) -> Response:
        """
        Send a `PUT` request.

        **Parameters**: See `httpx.request`.
        """
        return await self.request(
            "PUT",
            url,
            content=content,
            data=data,
            files=files,
            json=json,
            params=params,
            headers=headers,
            cookies=cookies,
            auth=auth,
            follow_redirects=follow_redirects,
            timeout=timeout,
            extensions=extensions,
        )

    async def patch(
        self,
        url: URL | str,
        *,
        content: RequestContent | None = None,
        data: RequestData | None = None,
        files: RequestFiles | None = None,
        json: typing.Any | None = None,
        params: QueryParamTypes | None = None,
        headers: HeaderTypes | None = None,
        cookies: CookieTypes | None = None,
        auth: AuthTypes | UseClientDefault = USE_CLIENT_DEFAULT,
        follow_redirects: bool | UseClientDefault = USE_CLIENT_DEFAULT,
        timeout: TimeoutTypes | UseClientDefault = USE_CLIENT_DEFAULT,
        extensions: RequestExtensions | None = None,
    ) -> Response:
        """
        Send a `PATCH` request.

        **Parameters**: See `httpx.request`.
        """
        return await self.request(
            "PATCH",
            url,
            content=content,
            data=data,
            files=files,
            json=json,
            params=params,
            headers=headers,
            cookies=cookies,
            auth=auth,
            follow_redirects=follow_redirects,
            timeout=timeout,
            extensions=extensions,
        )

    async def delete(
        self,
        url: URL | str,
        *,
        params: QueryParamTypes | None = None,
        headers: HeaderTypes | None = None,
        cookies: CookieTypes | None = None,
        auth: AuthTypes | UseClientDefault = USE_CLIENT_DEFAULT,
        follow_redirects: bool | UseClientDefault = USE_CLIENT_DEFAULT,
        timeout: TimeoutTypes | UseClientDefault = USE_CLIENT_DEFAULT,
        extensions: RequestExtensions | None = None,
    ) -> Response:
        """
        Send a `DELETE` request.

        **Parameters**: See `httpx.request`.
        """
        return await self.request(
            "DELETE",
            url,
            params=params,
            headers=headers,
            cookies=cookies,
            auth=auth,
            follow_redirects=follow_redirects,
            timeout=timeout,
            extensions=extensions,
        )

    async def aclose(self) -> None:
        """
        Close transport and proxies.
        """
        if self._state != ClientState.CLOSED:
            self._state = ClientState.CLOSED

            first_exc: BaseException | None = None
            for proxy in _unique_transports((self._transport, *self._mounts.values())):
                try:
                    with _shield_cancellation():
                        await proxy.aclose()
                except BaseException as exc:
                    if first_exc is None:
                        first_exc = exc
            if first_exc is not None:
                raise first_exc

    async def __aenter__(self: U) -> U:
        if self._state != ClientState.UNOPENED:
            msg = {
                ClientState.OPENED: "Cannot open a client instance more than once.",
                ClientState.CLOSED: (
                    "Cannot reopen a client instance, once it has been closed."
                ),
            }[self._state]
            raise RuntimeError(msg)

        self._state = ClientState.OPENED

        entered: list[AsyncBaseTransport] = []
        try:
            for proxy in _unique_transports((self._transport, *self._mounts.values())):
                await proxy.__aenter__()
                entered.append(proxy)
        except BaseException as exc:
            self._state = ClientState.CLOSED
            for proxy in reversed(entered):
                try:
                    with _shield_cancellation():
                        await proxy.__aexit__(type(exc), exc, exc.__traceback__)
                except BaseException:
                    pass
            raise
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None = None,
        exc_value: BaseException | None = None,
        traceback: TracebackType | None = None,
    ) -> None:
        self._state = ClientState.CLOSED

        first_exc: BaseException | None = None
        for proxy in _unique_transports((self._transport, *self._mounts.values())):
            try:
                with _shield_cancellation():
                    await proxy.__aexit__(exc_type, exc_value, traceback)
            except BaseException as exc:
                if first_exc is None:
                    first_exc = exc
        if first_exc is not None:
            raise first_exc
