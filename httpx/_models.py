from __future__ import annotations

import codecs
import contextlib
import datetime
import email.message
import http.cookiejar
import ipaddress
import json as jsonlib
import re
import threading
import time
import typing
import urllib.parse
import urllib.request
from collections.abc import Iterable, Mapping
from http.cookiejar import Cookie, CookieJar, CookiePolicy, DefaultCookiePolicy

import idna

from ._content import (
    AsyncIteratorByteStream,
    ByteStream,
    IteratorByteStream,
    UnattachedStream,
    _DualIteratorByteStream,
    _is_async_iterator,
    _is_sync_iterator,
    encode_request,
    encode_response,
)
from ._decoders import (
    _DEFAULT_DECODE_CHUNK_SIZE,
    _DISALLOWED_TEXT_ENCODINGS,
    SUPPORTED_DECODERS,
    ByteChunker,
    ContentDecoder,
    IdentityDecoder,
    LineDecoder,
    MultiDecoder,
    TextChunker,
    TextDecoder,
    _bound_decode_limit,
    _is_streaming_decoder,
    _iter_splitlines,
    _validate_chunk_size,
)
from ._exceptions import (
    CookieConflict,
    HTTPStatusError,
    InvalidURL,
    RequestError,
    RequestNotRead,
    ResponseNotRead,
    StreamClosed,
    StreamConsumed,
    request_context,
)
from ._multipart import get_multipart_boundary_from_content_type
from ._status_codes import codes
from ._types import (
    AsyncByteStream,
    CookieTypes,
    HeaderTypes,
    QueryParamTypes,
    RequestContent,
    RequestData,
    RequestExtensions,
    RequestFiles,
    ResponseContent,
    ResponseExtensions,
    SyncByteStream,
)
from ._urls import URL
from ._utils import canonical_host, to_bytes_or_str, to_str

if typing.TYPE_CHECKING:  # pragma: no cover
    from http.client import HTTPResponse

    import anyio

__all__ = ["Cookies", "Headers", "Request", "Response"]

SENSITIVE_HEADERS = {"authorization", "proxy-authorization"}
_REDIRECT_STATUS_CODES: frozenset[int] = frozenset(
    {
        codes.MOVED_PERMANENTLY,
        codes.FOUND,
        codes.SEE_OTHER,
        codes.TEMPORARY_REDIRECT,
        codes.PERMANENT_REDIRECT,
    }
)
_ASCII_COMPATIBLE_ENCODINGS = frozenset({"ascii", "utf-8", "iso-8859-1", "latin-1"})
_SET_COOKIE_HEADER_KEYS = frozenset((b"set-cookie", b"set-cookie2"))
_FAST_TEXT_ENCODINGS = frozenset(
    {
        "utf-8",
        "utf8",
        "utf_8",
        "ascii",
        "us-ascii",
        "iso-8859-1",
        "iso8859-1",
        "latin-1",
        "latin1",
    }
)
_SIMPLE_CONTENT_TYPE_CHARSET_RE = re.compile(
    r"^[A-Za-z0-9!#$%&*+\-.^_`|~]+/[A-Za-z0-9!#$%&*+\-.^_`|~]+"
    r"[ \t]*;[ \t]*[Cc][Hh][Aa][Rr][Ss][Ee][Tt][ \t]*=[ \t]*"
    r"(?:([A-Za-z0-9._+\-:]+)|([\"'])([ \t]*[A-Za-z0-9._+\-:]+[ \t]*)\2)"
    r"[ \t]*\Z"
)
_RESPONSE_FAST_INIT_BLOCKED_ATTRS = frozenset(
    {
        "read",
        "iter_bytes",
        "iter_raw",
        "close",
        "_get_content_decoder",
        "_content",
        "_decoder",
    }
)
_CONTENT_ENCODING_ALIASES = {"x-gzip": "gzip"}
_LINK_OWS = " \t\r\n"
_LINK_OWS_COMMA = _LINK_OWS + ","

_T = typing.TypeVar("_T")
_SHIELDED_CLOSE_TIMEOUT: float = 1.0
_anyio: typing.Any = None
_BUILTIN_IDENTITY_DECODER: typing.Any = IdentityDecoder
_IDENTITY_DECODER: ContentDecoder = IdentityDecoder()
_BYTESTREAM_BUILTIN_CLOSE = ByteStream.close
_BYTESTREAM_BUILTIN_ACLOSE = ByteStream.aclose
_BOUND_SYNC_STREAM_CLS: typing.Any = None
_BOUND_SYNC_STREAM_ITER: typing.Any = None
_BOUND_SYNC_STREAM_BUILTIN_CLOSE: typing.Any = None
_BOUND_ASYNC_STREAM_CLS: typing.Any = None
_BOUND_ASYNC_STREAM_AITER: typing.Any = None
_BOUND_ASYNC_STREAM_BUILTIN_ACLOSE: typing.Any = None
_BOUND_ASYNC_STREAM_UNSHIELDED: typing.Any = None
_RESPONSE_STREAM_CLS: typing.Any = None
_RESPONSE_STREAM_ITER: typing.Any = None
_RESPONSE_STREAM_INNER_ITER: typing.Any = None
_RESPONSE_STREAM_BUILTIN_CLOSE: typing.Any = None
_ASYNC_RESPONSE_STREAM_CLS: typing.Any = None
_ASYNC_RESPONSE_STREAM_AITER: typing.Any = None
_ASYNC_RESPONSE_STREAM_INNER_AITER: typing.Any = None
_ASYNC_RESPONSE_STREAM_BUILTIN_ACLOSE: typing.Any = None
_ASYNC_RESPONSE_STREAM_UNSHIELDED: typing.Any = None
_MAP_HTTPCORE_EXCEPTIONS_CM: contextlib.AbstractContextManager[None] | None = None


def _register_bound_stream_fast_paths(
    bound_sync_cls: typing.Any,
    bound_async_cls: typing.Any,
) -> None:
    global _BOUND_SYNC_STREAM_CLS, _BOUND_SYNC_STREAM_ITER
    global _BOUND_SYNC_STREAM_BUILTIN_CLOSE
    global _BOUND_ASYNC_STREAM_CLS, _BOUND_ASYNC_STREAM_AITER
    global _BOUND_ASYNC_STREAM_BUILTIN_ACLOSE, _BOUND_ASYNC_STREAM_UNSHIELDED
    _BOUND_SYNC_STREAM_CLS = bound_sync_cls
    _BOUND_SYNC_STREAM_ITER = bound_sync_cls.__iter__
    _BOUND_SYNC_STREAM_BUILTIN_CLOSE = bound_sync_cls.close
    _BOUND_ASYNC_STREAM_CLS = bound_async_cls
    _BOUND_ASYNC_STREAM_AITER = bound_async_cls.__aiter__
    _BOUND_ASYNC_STREAM_BUILTIN_ACLOSE = bound_async_cls._httpx_builtin_aclose
    _BOUND_ASYNC_STREAM_UNSHIELDED = bound_async_cls._aclose_unshielded


def _register_response_stream_fast_paths(
    sync_cls: typing.Any,
    async_cls: typing.Any,
    map_exc: contextlib.AbstractContextManager[None],
) -> None:
    global _RESPONSE_STREAM_CLS, _RESPONSE_STREAM_ITER, _RESPONSE_STREAM_INNER_ITER
    global _RESPONSE_STREAM_BUILTIN_CLOSE
    global _ASYNC_RESPONSE_STREAM_CLS, _ASYNC_RESPONSE_STREAM_AITER
    global _ASYNC_RESPONSE_STREAM_INNER_AITER, _MAP_HTTPCORE_EXCEPTIONS_CM
    global _ASYNC_RESPONSE_STREAM_BUILTIN_ACLOSE, _ASYNC_RESPONSE_STREAM_UNSHIELDED
    _RESPONSE_STREAM_CLS = sync_cls
    _RESPONSE_STREAM_ITER = sync_cls.__iter__
    _RESPONSE_STREAM_INNER_ITER = sync_cls._iter
    _RESPONSE_STREAM_BUILTIN_CLOSE = sync_cls.close
    _ASYNC_RESPONSE_STREAM_CLS = async_cls
    _ASYNC_RESPONSE_STREAM_AITER = async_cls.__aiter__
    _ASYNC_RESPONSE_STREAM_INNER_AITER = async_cls._aiter
    _ASYNC_RESPONSE_STREAM_BUILTIN_ACLOSE = async_cls._httpx_builtin_aclose
    _ASYNC_RESPONSE_STREAM_UNSHIELDED = async_cls._aclose_unshielded
    _MAP_HTTPCORE_EXCEPTIONS_CM = map_exc


def _shield_cancellation(
    timeout: float | None = None,
) -> anyio.CancelScope:
    global _anyio
    if _anyio is None:
        import anyio as anyio_mod

        _anyio = anyio_mod
    limit = _SHIELDED_CLOSE_TIMEOUT if timeout is None else timeout
    scope: anyio.CancelScope = _anyio.move_on_after(limit, shield=True)
    return scope


_DEFAULT_SHIELD_CANCELLATION = _shield_cancellation


class _closing_iter(typing.Generic[_T]):
    __slots__ = ("_iterator",)

    def __init__(self, iterator: typing.Iterator[_T]) -> None:
        self._iterator = iterator

    def __enter__(self) -> typing.Iterator[_T]:
        return self._iterator

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: typing.Any,
    ) -> None:
        iterator = self._iterator
        if getattr(iterator, "gi_frame", True) is not None and not getattr(
            iterator, "gi_running", False
        ):
            close = getattr(iterator, "close", None)
            if close is not None:
                close()


class _aclosing_iter(typing.Generic[_T]):
    __slots__ = ("_iterator",)

    def __init__(self, iterator: typing.AsyncIterator[_T]) -> None:
        self._iterator = iterator

    async def __aenter__(self) -> typing.AsyncIterator[_T]:
        return self._iterator

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: typing.Any,
    ) -> None:
        iterator = self._iterator
        if getattr(iterator, "ag_frame", True) is not None and not getattr(
            iterator, "ag_running", False
        ):
            aclose = getattr(iterator, "aclose", None)
            if aclose is not None:
                with _shield_cancellation():
                    await aclose()


def _close_stream_iter(
    iterable: typing.Iterable[typing.Any],
    iterator: typing.Iterator[typing.Any],
) -> None:
    if (
        iterator is not iterable
        and not isinstance(iterator, SyncByteStream)
        and getattr(iterator, "gi_frame", True) is not None
        and not getattr(iterator, "gi_running", False)
    ):
        close = getattr(iterator, "close", None)
        if close is not None:
            close()


async def _aclose_stream_iter(
    iterable: typing.AsyncIterable[typing.Any],
    iterator: typing.AsyncIterator[typing.Any],
) -> None:
    if (
        iterator is not iterable
        and not isinstance(iterator, AsyncByteStream)
        and getattr(iterator, "ag_frame", True) is not None
        and not getattr(iterator, "ag_running", False)
    ):
        aclose = getattr(iterator, "aclose", None)
        if aclose is not None:
            with _shield_cancellation():
                await aclose()


def _is_known_encoding(encoding: object) -> bool:
    """
    Return `True` if `encoding` is a known text codec usable with `TextDecoder`.
    """
    if not isinstance(encoding, str):
        return False
    try:
        codec_info = codecs.lookup(encoding)
    except (LookupError, ValueError):
        return False
    if not getattr(codec_info, "_is_text_encoding", True):
        return False
    if codec_info.name in _DISALLOWED_TEXT_ENCODINGS:
        return False
    return codec_info.incrementaldecoder is not None


def _mask_malformed_location_credentials(raw_location: str) -> str:
    lead_len = 0
    raw_len = len(raw_location)
    while lead_len < raw_len:
        ch = raw_location[lead_len]
        if ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F:
            lead_len += 1
        else:
            break
    stripped = raw_location[lead_len:]
    if stripped.startswith("//"):
        auth_start = lead_len + 2
    else:
        sep_idx = stripped.find("://")
        if sep_idx < 0 or any(ch in "/?#" for ch in stripped[:sep_idx]):
            return raw_location
        auth_start = lead_len + sep_idx + 3

    auth_end = len(raw_location)
    for delim in ("/", "?", "#"):
        idx = raw_location.find(delim, auth_start)
        if idx != -1 and idx < auth_end:
            auth_end = idx

    authority = raw_location[auth_start:auth_end]
    userinfo, at_sep, hostport = authority.rpartition("@")
    if not at_sep or ":" not in userinfo:
        return raw_location

    username, _, _ = userinfo.partition(":")
    return (
        f"{raw_location[:auth_start]}"
        f"{username}:[secure]@{hostport}"
        f"{raw_location[auth_end:]}"
    )


def _normalize_header_key(key: str | bytes, encoding: str | None = None) -> bytes:
    """
    Coerce str/bytes into a strictly byte-wise HTTP header key.
    """
    if isinstance(key, bytes):
        return key
    if not isinstance(key, str):
        raise TypeError(f"Header key must be str or bytes, not {type(key)}")
    return key.encode(encoding or "ascii")


def _normalize_header_value(value: str | bytes, encoding: str | None = None) -> bytes:
    """
    Coerce str/bytes into a strictly byte-wise HTTP header value.
    """
    if isinstance(value, bytes):
        return value
    if not isinstance(value, str):
        raise TypeError(f"Header value must be str or bytes, not {type(value)}")
    return value.encode(encoding or "ascii")


def _unpack_header_item(item: typing.Any) -> tuple[typing.Any, typing.Any]:
    if isinstance(item, (str, bytes, bytearray, memoryview, Mapping)) or not isinstance(
        item, Iterable
    ):
        raise TypeError(
            "Invalid header item. Expected a (name, value) pair, "
            f"got {type(item).__name__}."
        )
    pair = tuple(item)
    if len(pair) != 2:
        raise ValueError(
            f"Invalid header item. Expected a 2-tuple, got length {len(pair)}."
        )
    return pair[0], pair[1]


def _parse_content_type_charset(content_type: str) -> str | None:
    if "=" not in content_type:
        return None
    match = _SIMPLE_CONTENT_TYPE_CHARSET_RE.match(content_type)
    if match is not None:
        unquoted: str | None = match.group(1)
        if unquoted is not None:
            return unquoted.lower()
        quoted: str = match.group(3)
        return quoted.strip(" \t").lower()
    if "charset" not in content_type.lower():
        return None

    # We used to use `cgi.parse_header()` here, but `cgi` became a dead battery.
    # See: https://peps.python.org/pep-0594/#cgi
    msg = email.message.Message()
    msg["content-type"] = content_type
    try:
        charset = msg.get_content_charset(failobj=None)
    except ValueError:
        return None
    if charset is None:
        return None
    if len(charset) >= 2 and charset.startswith("'") and charset.endswith("'"):
        charset = charset[1:-1]
    charset = charset.strip(" \t")
    if (
        not charset
        or "'" in charset
        or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in charset)
    ):
        return None
    return charset


def _skip_link_ows(value: str, i: int) -> int:
    n = len(value)
    while i < n and value[i] in _LINK_OWS:
        i += 1
    return i


def _scan_link_until_delim(value: str, i: int) -> int:
    n = len(value)
    while i < n and value[i] not in ";,":
        i += 1
    return i


_SINGLE_OCCURRENCE_LINK_PARAMS = frozenset({"rel", "title", "title*", "type", "media"})


def _parse_header_links(value: str) -> list[dict[str, str]]:
    """
    Returns a list of parsed link headers, for more info see:
    https://developer.mozilla.org/en-US/docs/Web/HTTP/Headers/Link
    The generic syntax of those is:
    Link: < uri-reference >; param1=value1; param2="value2"
    So for instance:
    Link; '<http:/.../front.jpeg>; type="image/jpeg",<http://.../back.jpeg>;'
    would return
        [
            {"url": "http:/.../front.jpeg", "type": "image/jpeg"},
            {"url": "http://.../back.jpeg"},
        ]
    :param value: HTTP Link entity-header field
    :return: list of parsed link headers
    """
    links: list[dict[str, str]] = []
    n = len(value)
    i = 0

    while i < n:
        while i < n and value[i] in _LINK_OWS_COMMA:
            i += 1
        if i >= n:
            break

        has_brackets = value[i] == "<"
        if has_brackets:
            end = value.find(">", i + 1)
            url = (
                value[i + 1 :].strip(_LINK_OWS)
                if end == -1
                else value[i + 1 : end].strip(_LINK_OWS)
            )
            i = n if end == -1 else _scan_link_until_delim(value, end + 1)
        else:
            start = i
            i = _scan_link_until_delim(value, i)
            url = value[start:i].strip(_LINK_OWS)

        link: dict[str, str] = {"url": url}

        while i < n and value[i] == ";":
            i = _skip_link_ows(value, i + 1)
            if i >= n or value[i] in ";,":
                continue

            key_start = i
            while i < n and value[i] not in "=;,":
                i += 1
            key = value[key_start:i].strip(_LINK_OWS).lower()

            if i < n and value[i] == "=":
                i = _skip_link_ows(value, i + 1)
                if i < n and value[i] == '"':
                    i += 1
                    chars: list[str] = []
                    while i < n:
                        ch = value[i]
                        if ch == "\\" and i + 1 < n:
                            chars.append(value[i + 1])
                            i += 2
                        elif ch == '"':
                            i += 1
                            break
                        else:
                            chars.append(ch)
                            i += 1
                    param_value = "".join(chars)
                    i = _scan_link_until_delim(value, i)
                elif i < n and value[i] == "'":
                    end = value.find("'", i + 1)
                    param_value = value[i + 1 :] if end == -1 else value[i + 1 : end]
                    i = n if end == -1 else _scan_link_until_delim(value, end + 1)
                else:
                    val_start = i
                    i = _scan_link_until_delim(value, i)
                    param_value = value[val_start:i].strip(_LINK_OWS)
            else:
                param_value = ""

            if (
                key
                and key != "url"
                and (key not in _SINGLE_OCCURRENCE_LINK_PARAMS or key not in link)
            ):
                link[key] = param_value

        if has_brackets or url:
            links.append(link)

    return links


def _obfuscate_sensitive_headers(
    items: typing.Iterable[tuple[typing.AnyStr, typing.AnyStr]],
) -> typing.Iterator[tuple[typing.AnyStr, typing.AnyStr]]:
    for k, v in items:
        if to_str(k.lower()) in SENSITIVE_HEADERS:
            v = to_bytes_or_str("[secure]", match_type_of=v)
        yield k, v


def _validate_header_encoding(encoding: object) -> str:
    if not isinstance(encoding, str):
        raise TypeError(
            f"Invalid type for 'encoding'. Expected str, got {type(encoding).__name__}."
        )
    encoding_str = encoding if type(encoding) is str else str(encoding)
    if encoding_str in _ASCII_COMPATIBLE_ENCODINGS:
        return encoding_str
    codec_info = codecs.lookup(encoding_str)
    if (
        not getattr(codec_info, "_is_text_encoding", True)
        or codec_info.name in _DISALLOWED_TEXT_ENCODINGS
    ):
        raise LookupError(f"Encoding {encoding_str!r} is not a text encoding.")
    return encoding_str


_COMMON_LOWER_HEADER_BYTES: frozenset[bytes] = frozenset(
    (
        b"content-type",
        b"content-length",
        b"cache-control",
        b"date",
        b"server",
        b"connection",
        b"keep-alive",
        b"etag",
        b"last-modified",
        b"expires",
        b"vary",
        b"location",
        b"set-cookie",
        b"transfer-encoding",
        b"content-encoding",
        b"content-disposition",
        b"accept-ranges",
        b"age",
        b"via",
        b"x-request-id",
        b"x-powered-by",
        b"x-frame-options",
        b"x-content-type-options",
        b"strict-transport-security",
        b"access-control-allow-origin",
    )
)


class Headers(typing.MutableMapping[str, str]):
    """
    HTTP headers, as a case-insensitive multi-dict.
    """

    def __init__(
        self,
        headers: HeaderTypes | None = None,
        encoding: str | None = None,
    ) -> None:
        if encoding is not None:
            encoding = _validate_header_encoding(encoding)
        if headers is None:
            self._list: list[tuple[bytes, bytes, bytes]] = []
            self._encoding = encoding
            self._explicit_encoding = encoding is not None
            return

        if (encoding is None or encoding == "ascii") and type(headers) is list:
            header_list: list[tuple[bytes, bytes, bytes]] = []
            append = header_list.append
            common_lower = _COMMON_LOWER_HEADER_BYTES
            bytes_type = bytes
            str_type = str
            tuple_type = tuple
            has_non_ascii_key = False
            all_ascii = True
            for item in headers:
                if type(item) is tuple_type and len(item) == 2:
                    k, v = item
                else:
                    k, v = _unpack_header_item(item)
                if type(k) is bytes_type and type(v) is bytes_type:
                    if k in common_lower:
                        if not v.isascii():
                            all_ascii = False
                        append((k, k, v))
                    else:
                        if not k.isascii():
                            has_non_ascii_key = True
                            all_ascii = False
                        elif not v.isascii():
                            all_ascii = False
                        append((k, k.lower(), v))
                elif type(k) is str_type and type(v) is str_type:
                    bytes_key = k.encode("ascii")
                    append((bytes_key, bytes_key.lower(), v.encode("ascii")))
                else:
                    bytes_key = _normalize_header_key(k, encoding)
                    bytes_value = _normalize_header_value(v, encoding)
                    if not bytes_key.isascii():
                        has_non_ascii_key = True
                        all_ascii = False
                    elif not bytes_value.isascii():
                        all_ascii = False
                    append((bytes_key, bytes_key.lower(), bytes_value))
            self._list = header_list
            if encoding is None:
                self._encoding = "ascii" if all_ascii else None
                self._explicit_encoding = False
                if has_non_ascii_key:
                    _ = self.encoding
            else:
                self._encoding = "ascii"
                self._explicit_encoding = True
            return

        if (encoding is None or encoding == "ascii") and type(headers) is dict:
            header_list = []
            append = header_list.append
            has_non_ascii_key = False
            all_ascii = True
            for k, v in headers.items():
                if type(k) is str and type(v) is str:
                    bytes_key = k.encode("ascii")
                    append((bytes_key, bytes_key.lower(), v.encode("ascii")))
                else:
                    bytes_key = _normalize_header_key(k, encoding)
                    bytes_value = _normalize_header_value(v, encoding)
                    if not bytes_key.isascii():
                        has_non_ascii_key = True
                        all_ascii = False
                    elif not bytes_value.isascii():
                        all_ascii = False
                    append((bytes_key, bytes_key.lower(), bytes_value))
            self._list = header_list
            if encoding is None:
                self._encoding = "ascii" if all_ascii else None
                self._explicit_encoding = False
                if has_non_ascii_key:
                    _ = self.encoding
            else:
                self._encoding = "ascii"
                self._explicit_encoding = True
            return

        if type(headers) is Headers or isinstance(headers, Headers):
            self._list = list(headers._list)
            if encoding is None:
                self._encoding = headers._encoding
                self._explicit_encoding = headers._explicit_encoding
            else:
                self._encoding = encoding
                self._explicit_encoding = True
                if (
                    encoding != headers._encoding
                    and self._list
                    and (
                        encoding not in _ASCII_COMPATIBLE_ENCODINGS
                        or (
                            headers._encoding is not None
                            and headers._encoding not in _ASCII_COMPATIBLE_ENCODINGS
                        )
                        or any(not raw_k.isascii() for raw_k, _, _ in self._list)
                    )
                ):
                    self._normalize_non_ascii_keys(encoding)
            return

        self._list = []
        has_non_ascii_key = False
        if isinstance(headers, Mapping):
            for k, v in headers.items():
                bytes_key = _normalize_header_key(k, encoding)
                bytes_value = _normalize_header_value(v, encoding)
                if not bytes_key.isascii():
                    has_non_ascii_key = True
                self._list.append((bytes_key, bytes_key.lower(), bytes_value))
        else:
            if isinstance(
                headers, (str, bytes, bytearray, memoryview)
            ) or not isinstance(headers, Iterable):
                raise TypeError(
                    "Invalid type for 'headers'. Expected a mapping or iterable of "
                    f"(name, value) pairs, got {type(headers).__name__}."
                )
            for item in headers:
                if type(item) is tuple and len(item) == 2:
                    k, v = item
                else:
                    k, v = _unpack_header_item(item)
                bytes_key = _normalize_header_key(k, encoding)
                bytes_value = _normalize_header_value(v, encoding)
                if not bytes_key.isascii():
                    has_non_ascii_key = True
                self._list.append((bytes_key, bytes_key.lower(), bytes_value))

        self._encoding = encoding
        self._explicit_encoding = encoding is not None
        if encoding is None:
            if has_non_ascii_key:
                _ = self.encoding
        elif self._list and (
            has_non_ascii_key or encoding not in _ASCII_COMPATIBLE_ENCODINGS
        ):
            self._normalize_non_ascii_keys(encoding)

    def _normalize_non_ascii_keys(self, encoding: str) -> None:
        ascii_compat = encoding in _ASCII_COMPATIBLE_ENCODINGS
        normalized: list[tuple[bytes, bytes, bytes]] = []
        for raw_k, _, raw_v in self._list:
            if not ascii_compat or not raw_k.isascii():
                try:
                    lower_k = raw_k.decode(encoding).lower().encode(encoding)
                except UnicodeError:
                    lower_k = raw_k.lower()
            else:
                lower_k = raw_k.lower()
            normalized.append((raw_k, lower_k, raw_v))
        self._list = normalized

    @property
    def encoding(self) -> str:
        """
        Header encoding is mandated as ascii, but we allow fallbacks to utf-8
        or iso-8859-1.
        """
        if self._encoding is None:
            if all(
                raw_key.isascii() and value.isascii()
                for raw_key, _, value in self._list
            ):
                self._encoding = "ascii"
            else:
                for raw_key, _, value in self._list:
                    try:
                        raw_key.decode("utf-8")
                        value.decode("utf-8")
                    except UnicodeDecodeError:
                        self._encoding = "iso-8859-1"
                        break
                else:
                    self._encoding = "utf-8"
                if any(not raw_key.isascii() for raw_key, _, _ in self._list):
                    self._normalize_non_ascii_keys(self._encoding)
        return self._encoding

    @encoding.setter
    def encoding(self, value: str) -> None:
        value = _validate_header_encoding(value)
        prev_encoding = self._encoding
        if (
            value != prev_encoding
            and self._list
            and (
                value not in _ASCII_COMPATIBLE_ENCODINGS
                or (
                    prev_encoding is not None
                    and prev_encoding not in _ASCII_COMPATIBLE_ENCODINGS
                )
                or any(not raw_k.isascii() for raw_k, _, _ in self._list)
            )
        ):
            self._normalize_non_ascii_keys(value)
        self._encoding = value
        self._explicit_encoding = True

    @property
    def raw(self) -> list[tuple[bytes, bytes]]:
        """
        Returns a list of the raw header items, as byte pairs.
        """
        return [(raw_key, value) for raw_key, _, value in self._list]

    def keys(self) -> typing.KeysView[str]:
        encoding = self.encoding
        return {key.decode(encoding): None for _, key, _ in self._list}.keys()

    def values(self) -> typing.ValuesView[str]:
        encoding = self.encoding
        values_dict: dict[str, str] = {}
        for _, key, value in self._list:
            str_key = key.decode(encoding)
            str_value = value.decode(encoding)
            if str_key in values_dict:
                values_dict[str_key] += f", {str_value}"
            else:
                values_dict[str_key] = str_value
        return values_dict.values()

    def items(self) -> typing.ItemsView[str, str]:
        """
        Return `(key, value)` items of headers. Concatenate headers
        into a single comma separated value when a key occurs multiple times.
        """
        encoding = self.encoding
        values_dict: dict[str, str] = {}
        for _, key, value in self._list:
            str_key = key.decode(encoding)
            str_value = value.decode(encoding)
            if str_key in values_dict:
                values_dict[str_key] += f", {str_value}"
            else:
                values_dict[str_key] = str_value
        return values_dict.items()

    def multi_items(self) -> list[tuple[str, str]]:
        """
        Return a list of `(key, value)` pairs of headers. Allow multiple
        occurrences of the same key without concatenating into a single
        comma separated value.
        """
        encoding = self.encoding
        return [
            (key.decode(encoding), value.decode(encoding))
            for _, key, value in self._list
        ]

    def get(self, key: str, default: typing.Any = None) -> typing.Any:
        """
        Return a header value. If multiple occurrences of the header occur
        then concatenate them together with commas.
        """
        if (
            type(self) is not Headers
            and type(self).__getitem__ is not Headers.__getitem__
        ):
            try:
                return self[key]
            except KeyError:
                return default

        if not isinstance(key, str):
            return default

        ascii_compat = (
            not self._explicit_encoding or self._encoding in _ASCII_COMPATIBLE_ENCODINGS
        )
        if key.isascii() and ascii_compat:
            normalized_key = key.encode("ascii").lower()
        else:
            try:
                normalized_key = key.lower().encode(self.encoding)
            except UnicodeEncodeError:
                return default

        first_value: bytes | None = None
        items: list[bytes] | None = None
        for _, header_key, header_value in self._list:
            if header_key == normalized_key:
                if first_value is None:
                    first_value = header_value
                else:
                    if items is None:
                        items = [first_value]
                    items.append(header_value)

        if first_value is None:
            return default

        if items is None:
            if first_value.isascii() and ascii_compat:
                return first_value.decode("ascii")
            return first_value.decode(self.encoding)

        encoding = self.encoding
        return ", ".join(item.decode(encoding) for item in items)

    def get_list(self, key: str, split_commas: bool = False) -> list[str]:
        """
        Return a list of all header values for a given key.
        If `split_commas=True` is passed, then any comma separated header
        values are split into multiple return strings.
        """
        if not isinstance(key, str):
            return []
        if key.isascii() and (
            not self._explicit_encoding or self._encoding in _ASCII_COMPATIBLE_ENCODINGS
        ):
            get_header_key = key.lower().encode("ascii")
        else:
            try:
                get_header_key = key.lower().encode(self.encoding)
            except UnicodeEncodeError:
                return []

        raw_values = [
            item_value
            for _, item_key, item_value in self._list
            if item_key == get_header_key
        ]
        if not raw_values:
            return []

        encoding = self.encoding
        values = [item_value.decode(encoding) for item_value in raw_values]

        if not split_commas:
            return values

        split_values = []
        for value in values:
            split_values.extend([item.strip() for item in value.split(",")])
        return split_values

    def _update_ascii_dict(self, headers: dict[typing.Any, typing.Any]) -> bool:
        incoming: list[tuple[bytes, bytes, bytes]] = []
        update_keys: set[bytes] = set()
        try:
            for k, v in headers.items():
                if type(k) is not str or type(v) is not str:
                    return False
                raw_k = k.encode("ascii")
                lower_k = raw_k.lower()
                incoming.append((raw_k, lower_k, v.encode("ascii")))
                update_keys.add(lower_k)
        except UnicodeEncodeError:
            return False
        header_list = self._list
        has_collision = False
        for _, existing_key, _ in header_list:
            if existing_key in update_keys:
                has_collision = True
                break
        if has_collision:
            self._list = [item for item in header_list if item[1] not in update_keys]
            self._list.extend(incoming)
            if not self._explicit_encoding:
                self._encoding = None
        else:
            header_list.extend(incoming)
        return True

    def update(self, headers: HeaderTypes | None = None) -> None:  # type: ignore[override]
        if headers is None:
            return
        if type(headers) is dict:
            if not headers:
                return
            if (
                type(self) is Headers
                and (
                    not self._explicit_encoding
                    or self._encoding in _ASCII_COMPATIBLE_ENCODINGS
                )
                and self._update_ascii_dict(headers)
            ):
                return
        elif isinstance(headers, (str, bytes, bytearray, memoryview)) or not isinstance(
            headers, Iterable
        ):
            raise TypeError(
                "Invalid type for 'headers'. Expected a mapping or iterable of "
                f"(name, value) pairs, got {type(headers).__name__}."
            )
        elif not headers:
            return
        if not isinstance(headers, Headers):
            if self._explicit_encoding:
                headers = Headers(headers, encoding=self._encoding)
            elif self.encoding == "ascii":
                headers = Headers(headers, encoding=None)
            else:
                raw_input: typing.Any = (
                    headers
                    if isinstance(headers, (Mapping, list, tuple))
                    else list(headers)
                )
                try:
                    headers = Headers(raw_input, encoding=None)
                except UnicodeEncodeError:
                    headers = Headers(raw_input, encoding="utf-8")
        src_enc = headers.encoding
        dst_enc = self.encoding
        src_is_implicit_latin1 = (
            not headers._explicit_encoding and src_enc == "iso-8859-1"
        )
        if (
            (
                dst_enc == src_enc
                and (
                    self._explicit_encoding
                    or src_is_implicit_latin1
                    or dst_enc in ("ascii", "utf-8")
                )
            )
            or (
                not self._explicit_encoding
                and dst_enc == "ascii"
                and (src_enc == "utf-8" or src_is_implicit_latin1)
            )
            or (src_enc == "ascii" and dst_enc in _ASCII_COMPATIBLE_ENCODINGS)
        ):
            update_keys = {key for _, key, _ in headers._list}
            if self._list:
                self._list = [item for item in self._list if item[1] not in update_keys]
            self._list.extend(headers._list)
            if not self._explicit_encoding:
                self._encoding = None
            return

        target_enc = dst_enc if self._explicit_encoding else "utf-8"
        update_str_keys: set[str] = set()
        incoming: list[tuple[bytes, bytes, bytes]] = []
        for raw_k, _, v in headers._list:
            dec_k = raw_k.decode(src_enc)
            lower_k = dec_k.lower()
            update_str_keys.add(lower_k)
            incoming.append(
                (
                    dec_k.encode(target_enc),
                    lower_k.encode(target_enc),
                    v.decode(src_enc).encode(target_enc),
                )
            )
        if self._list:
            if not self._explicit_encoding and dst_enc != target_enc:
                reencoded: list[tuple[bytes, bytes, bytes]] = []
                for raw_k, _, v in self._list:
                    dec_k = raw_k.decode(dst_enc)
                    lower_k = dec_k.lower()
                    if lower_k not in update_str_keys:
                        reencoded.append(
                            (
                                dec_k.encode(target_enc),
                                lower_k.encode(target_enc),
                                v.decode(dst_enc).encode(target_enc),
                            )
                        )
                self._list = reencoded
            else:
                self._list = [
                    item
                    for item in self._list
                    if item[0].decode(dst_enc).lower() not in update_str_keys
                ]
        self._list.extend(incoming)
        if not self._explicit_encoding:
            self._encoding = None

    def copy(self) -> Headers:
        if type(self) is Headers:
            copied = Headers.__new__(Headers)
            copied._list = list(self._list)
            copied._encoding = self._encoding
            copied._explicit_encoding = self._explicit_encoding
            return copied
        return Headers(
            self, encoding=self._encoding if self._explicit_encoding else None
        )

    def __getitem__(self, key: str) -> str:
        """
        Return a single header value.

        If there are multiple headers with the same key, then we concatenate
        them with commas. See: https://tools.ietf.org/html/rfc7230#section-3.2.2
        """
        if not isinstance(key, str):
            raise KeyError(key)
        ascii_compat = (
            not self._explicit_encoding or self._encoding in _ASCII_COMPATIBLE_ENCODINGS
        )
        if key.isascii() and ascii_compat:
            normalized_key = key.lower().encode("ascii")
        else:
            try:
                normalized_key = key.lower().encode(self.encoding)
            except UnicodeEncodeError:
                raise KeyError(key) from None

        first_value: bytes | None = None
        items: list[bytes] | None = None
        for _, header_key, header_value in self._list:
            if header_key == normalized_key:
                if first_value is None:
                    first_value = header_value
                else:
                    if items is None:
                        items = [first_value]
                    items.append(header_value)

        if first_value is None:
            raise KeyError(key)

        if items is None:
            if first_value.isascii() and ascii_compat:
                return first_value.decode("ascii")
            return first_value.decode(self.encoding)

        encoding = self.encoding
        return ", ".join(item.decode(encoding) for item in items)

    def __setitem__(self, key: str, value: str) -> None:
        """
        Set the header `key` to `value`, removing any duplicate entries.
        Retains insertion order.
        """
        if not isinstance(key, str):
            raise TypeError(f"Header key must be str, not {type(key).__name__}")
        if not isinstance(value, str):
            raise TypeError(f"Header value must be str, not {type(value).__name__}")
        if not self._explicit_encoding:
            try:
                set_key = key.encode("ascii")
                set_value = value.encode("ascii")
            except UnicodeEncodeError:
                set_key = key.encode("utf-8")
                set_value = value.encode("utf-8")
                lookup_key = key.lower().encode("utf-8")
                if self.encoding == "iso-8859-1":
                    reencoded: list[tuple[bytes, bytes, bytes]] = []
                    for raw_k, _, v in self._list:
                        dec_k = raw_k.decode("iso-8859-1")
                        lower_k = dec_k.lower()
                        reencoded.append(
                            (
                                dec_k.encode("utf-8"),
                                lower_k.encode("utf-8"),
                                v.decode("iso-8859-1").encode("utf-8"),
                            )
                        )
                    self._list = reencoded
            else:
                lookup_key = set_key.lower()
                header_list = self._list
                found_indexes = [
                    i for i, item in enumerate(header_list) if item[1] == lookup_key
                ]
                if found_indexes:
                    header_list[found_indexes[0]] = (set_key, lookup_key, set_value)
                    if len(found_indexes) > 1:
                        for idx in reversed(found_indexes[1:]):
                            del header_list[idx]
                    if self._encoding != "ascii":
                        self._encoding = None
                else:
                    header_list.append((set_key, lookup_key, set_value))
                return
        else:
            encoding = self._encoding or "utf-8"
            set_key = key.encode(encoding)
            set_value = value.encode(encoding)
            lookup_key = key.lower().encode(encoding)

        header_list = self._list
        found_indexes = [
            i for i, item in enumerate(header_list) if item[1] == lookup_key
        ]
        if found_indexes:
            header_list[found_indexes[0]] = (set_key, lookup_key, set_value)
            if len(found_indexes) > 1:
                for idx in reversed(found_indexes[1:]):
                    del header_list[idx]
        else:
            header_list.append((set_key, lookup_key, set_value))
        if not self._explicit_encoding:
            self._encoding = None

    def __delitem__(self, key: str) -> None:
        """
        Remove the header `key`.
        """
        if not isinstance(key, str):
            raise KeyError(key)
        if key.isascii() and (
            not self._explicit_encoding or self._encoding in _ASCII_COMPATIBLE_ENCODINGS
        ):
            del_key = key.lower().encode("ascii")
        else:
            try:
                del_key = key.lower().encode(self.encoding)
            except UnicodeEncodeError:
                raise KeyError(key) from None

        pop_indexes = [
            idx
            for idx, (_, item_key, _) in enumerate(self._list)
            if item_key == del_key
        ]

        if not pop_indexes:
            raise KeyError(key)

        for idx in reversed(pop_indexes):
            del self._list[idx]

        if not self._explicit_encoding:
            self._encoding = None

    def __contains__(self, key: typing.Any) -> bool:
        if not isinstance(key, str):
            return False
        if key.isascii() and (
            not self._explicit_encoding or self._encoding in _ASCII_COMPATIBLE_ENCODINGS
        ):
            header_key = key.lower().encode("ascii")
        else:
            try:
                header_key = key.lower().encode(self.encoding)
            except UnicodeEncodeError:
                return False
        for _, item_key, _ in self._list:
            if item_key == header_key:
                return True
        return False

    def __iter__(self) -> typing.Iterator[typing.Any]:
        return iter(self.keys())

    def __len__(self) -> int:
        return len(self._list)

    def __eq__(self, other: typing.Any) -> bool:
        if other is None or isinstance(other, (str, bytes, bytearray, memoryview)):
            return False
        self_encoding = self.encoding
        if isinstance(other, Headers):
            other_headers = other
        else:
            try:
                other_headers = Headers(other, encoding=self_encoding)
            except (ValueError, TypeError):
                return False

        if self_encoding != other_headers.encoding:
            try:
                return sorted(self.multi_items()) == sorted(other_headers.multi_items())
            except UnicodeDecodeError:
                return False

        self_list = [(key, value) for _, key, value in self._list]
        other_list = [(key, value) for _, key, value in other_headers._list]
        return sorted(self_list) == sorted(other_list)

    def _obfuscated_items(self) -> list[tuple[str, str]]:
        encoding = self.encoding
        items: list[tuple[str, str]] = []
        for raw_key, key, value in self._list:
            raw_lower = raw_key.lower()
            if raw_lower.isascii():
                ascii_key = raw_lower.decode("ascii")
                if ascii_key in SENSITIVE_HEADERS:
                    items.append((ascii_key, "[secure]"))
                    continue
            try:
                key_str = key.decode(encoding)
            except UnicodeDecodeError:
                key_str = key.decode(encoding, errors="replace")
            if key_str.lower() in SENSITIVE_HEADERS:
                items.append((key_str, "[secure]"))
                continue
            try:
                value_str = value.decode(encoding)
            except UnicodeDecodeError:
                value_str = value.decode(encoding, errors="replace")
            items.append((key_str, value_str))
        return items

    def _obfuscated_dict(self) -> dict[str, str]:
        merged: dict[str, str] = {}
        for k, v in self._obfuscated_items():
            if k in merged:
                merged[k] = (
                    "[secure]"
                    if k.lower() in SENSITIVE_HEADERS
                    else f"{merged[k]}, {v}"
                )
            else:
                merged[k] = v
        return merged

    def __repr__(self) -> str:
        class_name = self.__class__.__name__

        encoding_str = ""
        if self.encoding != "ascii":
            encoding_str = f", encoding={self.encoding!r}"

        as_list = self._obfuscated_items()
        as_dict = dict(as_list)

        no_duplicate_keys = len(as_dict) == len(as_list)
        if no_duplicate_keys:
            return f"{class_name}({as_dict!r}{encoding_str})"
        return f"{class_name}({as_list!r}{encoding_str})"


def _normalize_extensions(
    extensions: typing.Mapping[str, typing.Any] | None,
) -> dict[str, typing.Any]:
    if extensions is None:
        return {}
    if type(extensions) is dict:
        return dict(extensions)
    if not isinstance(extensions, Mapping):
        raise TypeError(
            "Invalid type for 'extensions'. Expected a mapping or None, "
            f"got {type(extensions).__name__}."
        )
    return dict(extensions)


def _validate_default_encoding(
    default_encoding: str | typing.Callable[[bytes], str],
) -> str | typing.Callable[[bytes], str]:
    if type(default_encoding) is not str and not (
        isinstance(default_encoding, str) or callable(default_encoding)
    ):
        raise TypeError(
            "Invalid type for 'default_encoding'. Expected str or callable, "
            f"got {type(default_encoding).__name__}."
        )
    return default_encoding


_COMMON_UPPER_METHODS = frozenset(
    ("GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS")
)
_DEFAULT_ENCODE_REQUEST = encode_request
_STANDARD_PREPARED_HEADERS = frozenset(
    ("Content-Length", "Content-Type", "Transfer-Encoding")
)


class Request:
    _cookie_header_snapshot: tuple[str, tuple[Cookie, ...]] | None = None
    _suppress_domainless_cookies: bool = False
    _is_redirect: bool = False
    _suppress_client_auth: bool = False

    def __init__(
        self,
        method: str,
        url: URL | str,
        *,
        params: QueryParamTypes | None = None,
        headers: HeaderTypes | None = None,
        cookies: CookieTypes | None = None,
        content: RequestContent | None = None,
        data: RequestData | None = None,
        files: RequestFiles | None = None,
        json: typing.Any | None = None,
        stream: SyncByteStream | AsyncByteStream | None = None,
        extensions: RequestExtensions | None = None,
    ) -> None:
        if type(method) is str:
            self.method = method if method in _COMMON_UPPER_METHODS else method.upper()
        elif isinstance(method, str):
            self.method = method.upper()
        else:
            raise TypeError(
                f"Invalid type for 'method'. Expected str, got {type(method).__name__}."
            )
        self.url = (
            url
            if params is None and (type(url) is URL or isinstance(url, URL))
            else (URL(url) if params is None else URL(url, params=params))
        )
        self.headers = Headers(headers)
        self.extensions = (
            {}
            if extensions is None
            else (
                extensions.copy()
                if type(extensions) is dict
                else _normalize_extensions(extensions)
            )
        )

        if cookies is not None:
            if cookies or not isinstance(
                cookies, (Cookies, CookieJar, dict, list, Mapping)
            ):
                cookie_jar = (
                    cookies if isinstance(cookies, Cookies) else Cookies(cookies)
                )
                cookie_jar.set_cookie_header(self)

        if stream is None:
            if (
                content is None
                and data is None
                and files is None
                and json is None
                and encode_request is _DEFAULT_ENCODE_REQUEST
            ):
                default_headers: dict[str, str] = {}
                stream = ByteStream(b"")
            else:
                boundary: bytes | None = None
                if files:
                    content_type: str | None = self.headers.get("content-type")
                    if content_type:
                        boundary = get_multipart_boundary_from_content_type(
                            content_type=content_type.encode("utf-8")
                        )
                default_headers, stream = encode_request(
                    content=content,
                    data=data,
                    files=files,
                    json=json,
                    boundary=boundary,
                )
            self._prepare(default_headers)
            self.stream = stream
            # Load the request body, except for streaming content.
            if type(stream) is ByteStream:
                self._content = stream._stream
        else:
            # There's an important distinction between `Request(content=...)`,
            # and `Request(stream=...)`.
            #
            # Using `content=...` implies automatically populated `Host` and content
            # headers, of either `Content-Length: ...` or `Transfer-Encoding: chunked`.
            #
            # Using `stream=...` will not automatically include *any*
            # auto-populated headers.
            #
            # As an end-user you don't really need `stream=...`. It's only
            # useful when:
            #
            # * Preserving the request stream when copying requests, eg for redirects.
            # * Creating request instances on the *server-side* of the transport API.
            self.stream = stream

    def _prepare(self, default_headers: dict[str, str]) -> None:
        if type(self.headers) is Headers and (
            not self.headers._explicit_encoding
            or self.headers._encoding in _ASCII_COMPATIBLE_ENCODINGS
        ):
            header_list = self.headers._list
            url = self.url
            if not default_headers and self.method not in ("POST", "PUT", "PATCH"):
                for _, existing_key, _ in header_list:
                    if existing_key == b"host":
                        return
                has_host = (
                    bool(url._uri_reference.host)
                    if type(url) is URL
                    else bool(url.host)
                )
                if has_host:
                    header_list.insert(0, (b"Host", b"host", url.netloc))
                return

            if type(default_headers) is dict and len(default_headers) <= 3:
                all_standard = True
                for k in default_headers:
                    if type(k) is not str or k not in _STANDARD_PREPARED_HEADERS:
                        all_standard = False
                        break
            else:
                all_standard = False
            if all_standard:
                has_host = False
                has_cl = False
                has_te = False
                has_ct = False
                for _, existing_key, _ in header_list:
                    if existing_key == b"host":
                        has_host = True
                    elif existing_key == b"content-length":
                        has_cl = True
                    elif existing_key == b"transfer-encoding":
                        has_te = True
                    elif existing_key == b"content-type":
                        has_ct = True
                if default_headers:
                    for key, value in default_headers.items():
                        if key == "Content-Length":
                            if not has_cl and not has_te:
                                header_list.append(
                                    (
                                        b"Content-Length",
                                        b"content-length",
                                        value.encode("utf-8"),
                                    )
                                )
                                has_cl = True
                        elif key == "Content-Type":
                            if not has_ct:
                                header_list.append(
                                    (
                                        b"Content-Type",
                                        b"content-type",
                                        value.encode("utf-8"),
                                    )
                                )
                                has_ct = True
                        else:
                            if not has_te and not has_cl:
                                header_list.append(
                                    (
                                        b"Transfer-Encoding",
                                        b"transfer-encoding",
                                        value.encode("utf-8"),
                                    )
                                )
                                has_te = True
                need_host = not has_host and (
                    bool(url._uri_reference.host)
                    if type(url) is URL
                    else bool(url.host)
                )
                need_zero_cl = (
                    not has_cl
                    and not has_te
                    and self.method in ("POST", "PUT", "PATCH")
                )
                if need_host and need_zero_cl:
                    header_list[:0] = [
                        (b"Host", b"host", url.netloc),
                        (b"Content-Length", b"content-length", b"0"),
                    ]
                elif need_host:
                    header_list.insert(0, (b"Host", b"host", url.netloc))
                elif need_zero_cl:
                    header_list.insert(0, (b"Content-Length", b"content-length", b"0"))
                return

            existing_keys = {key for _, key, _ in header_list}

            if default_headers:
                for key, value in default_headers.items():
                    lower_key = key.lower().encode("ascii")
                    # Ignore Transfer-Encoding if Content-Length is set explicitly,
                    # and ignore Content-Length if Transfer-Encoding is set explicitly
                    # (RFC 9112 §6.3).
                    if (
                        lower_key == b"transfer-encoding"
                        and b"content-length" in existing_keys
                    ) or (
                        lower_key == b"content-length"
                        and b"transfer-encoding" in existing_keys
                    ):
                        continue
                    if lower_key not in existing_keys:
                        raw_key = key.encode("ascii")
                        raw_value = value.encode("utf-8")
                        self.headers._list.append((raw_key, lower_key, raw_value))
                        existing_keys.add(lower_key)

            auto_headers: list[tuple[bytes, bytes, bytes]] = []

            if b"host" not in existing_keys and self.url.host:
                auto_headers.append((b"Host", b"host", self.url.netloc))
            if (
                b"content-length" not in existing_keys
                and b"transfer-encoding" not in existing_keys
                and self.method in ("POST", "PUT", "PATCH")
            ):
                auto_headers.append((b"Content-Length", b"content-length", b"0"))

            if auto_headers:
                self.headers._list[:0] = auto_headers
        else:
            for key, value in default_headers.items():
                lower_key_str = key.lower()
                if (
                    lower_key_str == "transfer-encoding"
                    and "content-length" in self.headers
                ) or (
                    lower_key_str == "content-length"
                    and "transfer-encoding" in self.headers
                ):
                    continue
                self.headers.setdefault(key, value)

            auto_str_headers: list[tuple[str, str]] = []
            if "host" not in self.headers and self.url.host:
                auto_str_headers.append(("Host", self.url.netloc.decode("ascii")))
            if (
                "content-length" not in self.headers
                and "transfer-encoding" not in self.headers
                and self.method in ("POST", "PUT", "PATCH")
            ):
                auto_str_headers.append(("Content-Length", "0"))

            if auto_str_headers:
                self.headers._list[:0] = Headers(
                    auto_str_headers, encoding=self.headers.encoding
                )._list

    @property
    def content(self) -> bytes:
        if not hasattr(self, "_content"):
            raise RequestNotRead()
        return self._content

    def _mark_stream_closed(self, stream: object) -> None:
        if type(stream) not in (ByteStream, UnattachedStream):
            closed = getattr(self, "_read_closed_streams", None)
            if closed is None:
                self._read_closed_streams: list[object] = [stream]
            elif not any(s is stream for s in closed):
                closed.append(stream)

    def read(self) -> bytes:
        """
        Read and return the request content.
        """
        if not hasattr(self, "_content"):
            if not isinstance(self.stream, SyncByteStream):
                raise RuntimeError("Attempted to call a sync read on an async stream.")
            stream = self.stream
            read_failed = False
            try:
                stream_iter = iter(stream)
                try:
                    self._content = b"".join(
                        chunk if type(chunk) is bytes else _snapshot_bytes(chunk)
                        for chunk in stream_iter
                    )
                finally:
                    _close_stream_iter(stream, stream_iter)
            except BaseException:
                read_failed = True
                raise
            finally:
                if type(stream) is not ByteStream:
                    try:
                        sync_inner: object = (
                            stream._sync_stream
                            if isinstance(stream, _DualIteratorByteStream)
                            else stream
                        )
                        if (
                            read_failed
                            and isinstance(sync_inner, IteratorByteStream)
                            and not sync_inner._is_generator
                            and sync_inner._read is None
                            and _is_sync_iterator(sync_inner._stream)
                        ):
                            try:
                                stream.close()
                            except Exception:
                                pass
                        else:
                            stream.close()
                    finally:
                        self._mark_stream_closed(stream)
            if type(stream) is not ByteStream:
                # If a streaming request has been read entirely into memory, then
                # we can replace the stream with a raw bytes implementation,
                # to ensure that any non-replayable streams can still be used.
                self.stream = ByteStream(self._content)
        return self._content

    async def aread(self) -> bytes:
        """
        Read and return the request content.
        """
        if not hasattr(self, "_content"):
            if not isinstance(self.stream, AsyncByteStream):
                raise RuntimeError("Attempted to call an async read on a sync stream.")
            stream = self.stream
            read_failed = False
            try:
                stream_iter = aiter(stream)
                try:
                    self._content = b"".join(
                        [
                            part if type(part) is bytes else _snapshot_bytes(part)
                            async for part in stream_iter
                        ]
                    )
                finally:
                    await _aclose_stream_iter(stream, stream_iter)
            except BaseException:
                read_failed = True
                raise
            finally:
                if type(stream) is not ByteStream:
                    try:
                        async_inner: object = (
                            stream._async_stream
                            if isinstance(stream, _DualIteratorByteStream)
                            else stream
                        )
                        if (
                            read_failed
                            and isinstance(async_inner, AsyncIteratorByteStream)
                            and not async_inner._is_generator
                            and async_inner._aread is None
                            and _is_async_iterator(async_inner._stream)
                        ):
                            with _shield_cancellation():
                                try:
                                    await stream.aclose()
                                except Exception:
                                    pass
                        else:
                            with _shield_cancellation():
                                await stream.aclose()
                    finally:
                        self._mark_stream_closed(stream)
            if type(stream) is not ByteStream:
                # If a streaming request has been read entirely into memory, then
                # we can replace the stream with a raw bytes implementation,
                # to ensure that any non-replayable streams can still be used.
                self.stream = ByteStream(self._content)
        return self._content

    def __repr__(self) -> str:
        class_name = self.__class__.__name__
        url = self.url._masked_str()
        return f"<{class_name}({self.method!r}, {url!r})>"

    def __getstate__(self) -> dict[str, typing.Any]:
        return {
            name: value
            for name, value in self.__dict__.items()
            if name not in ["extensions", "stream", "_read_closed_streams"]
        }

    def __setstate__(self, state: dict[str, typing.Any]) -> None:
        for name, value in state.items():
            setattr(self, name, value)
        self.extensions = {}
        self.stream = (
            ByteStream(self._content)
            if hasattr(self, "_content")
            else UnattachedStream()
        )


def _snapshot_bytes(chunk: typing.Any) -> bytes:
    if isinstance(chunk, (bytes, bytearray, memoryview)):
        return bytes(chunk)
    raise TypeError(
        f"Expected bytes, bytearray, or memoryview chunk, got {type(chunk).__name__}"
    )


class Response:
    def __init__(
        self,
        status_code: int,
        *,
        headers: HeaderTypes | None = None,
        content: ResponseContent | None = None,
        text: str | None = None,
        html: str | None = None,
        json: typing.Any = None,
        stream: SyncByteStream | AsyncByteStream | None = None,
        request: Request | None = None,
        extensions: ResponseExtensions | None = None,
        history: list[Response] | None = None,
        default_encoding: str | typing.Callable[[bytes], str] = "utf-8",
    ) -> None:
        if type(status_code) is not int and (
            isinstance(status_code, bool) or not isinstance(status_code, int)
        ):
            raise TypeError(
                "Invalid type for 'status_code'. Expected int, "
                f"got {type(status_code).__name__}."
            )
        self.status_code = status_code
        self.headers = Headers(headers)

        self._request: Request | None = request

        # When follow_redirects=False and a redirect is received,
        # the client will set `response.next_request`.
        self.next_request: Request | None = None

        self.extensions = (
            {}
            if extensions is None
            else (
                extensions.copy()
                if type(extensions) is dict
                else _normalize_extensions(extensions)
            )
        )
        if history is None:
            self.history: list[Response] = []
        elif type(history) is list:
            self.history = history.copy()
        elif isinstance(
            history, (str, bytes, bytearray, memoryview, Mapping)
        ) or not isinstance(history, Iterable):
            raise TypeError(
                "Invalid type for 'history'. Expected an iterable of Response "
                f"instances or None, got {type(history).__name__}."
            )
        else:
            self.history = list(history)

        self.is_closed = False
        self.is_stream_consumed = False

        self.default_encoding = (
            default_encoding
            if type(default_encoding) is str
            else _validate_default_encoding(default_encoding)
        )
        self._active_stream_iter: typing.Iterator[bytes] | None = None
        self._active_stream_aiter: typing.AsyncIterator[bytes] | None = None
        self._stream_eof = False

        if stream is None:
            has_input_headers = headers is not None
            default_headers, stream = encode_response(content, text, html, json)
            self._prepare(default_headers)
            self.stream = stream
            if type(stream) is ByteStream:
                # Load the response body, except for streaming content.
                can_fast_read = type(stream._stream) is bytes
                if can_fast_read and type(self) is not Response:
                    cls = type(self)
                    can_fast_read = (
                        cls.read is Response.read
                        and cls.iter_bytes is Response.iter_bytes
                        and cls.iter_raw is Response.iter_raw
                        and cls.close is Response.close
                        and cls._get_content_decoder is Response._get_content_decoder
                        and not (
                            self.__dict__.keys() & _RESPONSE_FAST_INIT_BLOCKED_ATTRS
                        )
                    )
                if can_fast_read and (has_input_headers or type(self) is not Response):
                    if type(self.headers) is Headers and (
                        not self.headers._explicit_encoding
                        or self.headers._encoding in _ASCII_COMPATIBLE_ENCODINGS
                    ):
                        for _, header_key, _ in self.headers._list:
                            if header_key == b"content-encoding":
                                can_fast_read = False
                                break
                    elif "content-encoding" in self.headers:
                        can_fast_read = False
                if can_fast_read:
                    self._content = stream._stream
                    self.is_stream_consumed = True
                    self.is_closed = True
                else:
                    self.read()
        else:
            # There's an important distinction between `Response(content=...)`,
            # and `Response(stream=...)`.
            #
            # Using `content=...` implies automatically populated content headers,
            # of either `Content-Length: ...` or `Transfer-Encoding: chunked`.
            #
            # Using `stream=...` will not automatically include any content headers.
            #
            # As an end-user you don't really need `stream=...`. It's only
            # useful when creating response instances having received a stream
            # from the transport API.
            self.stream = stream

        self._num_bytes_downloaded = 0

    def _prepare(self, default_headers: dict[str, str]) -> None:
        if not default_headers:
            return

        if type(self.headers) is Headers and (
            not self.headers._explicit_encoding
            or self.headers._encoding in _ASCII_COMPATIBLE_ENCODINGS
        ):
            header_list = self.headers._list
            existing_keys = {key for _, key, _ in header_list}
            for key, value in default_headers.items():
                raw_key = key.encode("ascii")
                lower_key = raw_key.lower()
                # Ignore Transfer-Encoding if Content-Length is set explicitly,
                # and ignore Content-Length if Transfer-Encoding is set explicitly
                # (RFC 9112 §6.3).
                if (
                    lower_key == b"transfer-encoding"
                    and b"content-length" in existing_keys
                ) or (
                    lower_key == b"content-length"
                    and b"transfer-encoding" in existing_keys
                ):
                    continue
                if lower_key not in existing_keys:
                    header_list.append((raw_key, lower_key, value.encode("utf-8")))
                    existing_keys.add(lower_key)
        else:
            for key, value in default_headers.items():
                # Ignore Transfer-Encoding if Content-Length is set explicitly,
                # and ignore Content-Length if Transfer-Encoding is set explicitly
                # (RFC 9112 §6.3).
                lower_key_str = key.lower()
                if (
                    lower_key_str == "transfer-encoding"
                    and "content-length" in self.headers
                ) or (
                    lower_key_str == "content-length"
                    and "transfer-encoding" in self.headers
                ):
                    continue
                self.headers.setdefault(key, value)

    @property
    def elapsed(self) -> datetime.timedelta:
        """
        Returns the time taken for the complete request/response
        cycle to complete.
        """
        if not hasattr(self, "_elapsed"):
            raise RuntimeError(
                "'.elapsed' may only be accessed after the response "
                "has been read or closed."
            )
        return self._elapsed

    @elapsed.setter
    def elapsed(self, elapsed: datetime.timedelta) -> None:
        self._elapsed = elapsed

    @property
    def request(self) -> Request:
        """
        Returns the request instance associated to the current response.
        """
        if self._request is None:
            raise RuntimeError(
                "The request instance has not been set on this response."
            )
        return self._request

    @request.setter
    def request(self, value: Request) -> None:
        self._request = value

    @property
    def http_version(self) -> str:
        try:
            http_version: bytes = self.extensions["http_version"]
        except KeyError:
            return "HTTP/1.1"
        else:
            return http_version.decode("ascii", errors="ignore")

    @property
    def reason_phrase(self) -> str:
        try:
            reason_phrase: bytes = self.extensions["reason_phrase"]
        except KeyError:
            return codes.get_reason_phrase(self.status_code)
        else:
            return reason_phrase.decode("ascii", errors="ignore")

    @property
    def url(self) -> URL:
        """
        Returns the URL for which the request was made.
        """
        return self.request.url

    @property
    def content(self) -> bytes:
        if not hasattr(self, "_content"):
            raise ResponseNotRead()
        return self._content

    @property
    def text(self) -> str:
        if not hasattr(self, "_text"):
            self._text = self._decode_text(self.content)
        return self._text

    @property
    def encoding(self) -> str | None:
        """
        Return an encoding to use for decoding the byte content into text.
        The priority for determining this is given by...

        * `.encoding = <>` has been set explicitly.
        * The encoding as specified by the charset parameter in the Content-Type header.
        * The encoding as determined by `default_encoding`, which may either be
          a string like "utf-8" indicating the encoding to use, or may be a callable
          which enables charset autodetection.
        """
        if not hasattr(self, "_encoding"):
            encoding = self.charset_encoding
            if encoding is None or (
                encoding not in _FAST_TEXT_ENCODINGS
                and not _is_known_encoding(encoding)
            ):
                if isinstance(self.default_encoding, str):
                    encoding = self.default_encoding
                elif hasattr(self, "_content"):
                    detected = self.default_encoding(self._content)
                    encoding = (
                        detected
                        if isinstance(detected, str)
                        and detected
                        and (
                            detected in _FAST_TEXT_ENCODINGS
                            or _is_known_encoding(detected)
                        )
                        else None
                    )
                else:
                    return "utf-8"
            self._encoding = encoding or "utf-8"
        return self._encoding

    @encoding.setter
    def encoding(self, value: str) -> None:
        """
        Set the encoding to use for decoding the byte content into text.

        If the `text` attribute has been accessed, attempting to set the
        encoding will throw a ValueError.
        """
        if hasattr(self, "_text"):
            raise ValueError(
                "Setting encoding after `text` has been accessed is not allowed."
            )
        if not isinstance(value, str):
            raise TypeError(
                "Invalid type for 'encoding'. Expected str, "
                f"got {type(value).__name__}."
            )
        self._encoding = value

    @property
    def charset_encoding(self) -> str | None:
        """
        Return the encoding, as specified by the Content-Type header.
        """
        headers = self.headers
        if type(headers) is Headers and (
            not headers._explicit_encoding
            or headers._encoding in _ASCII_COMPATIBLE_ENCODINGS
        ):
            for _, header_key, header_value in headers._list:
                if header_key == b"content-type":
                    if header_value.isascii():
                        if b"=" not in header_value:
                            continue
                        content_type = header_value.decode("ascii")
                    else:
                        content_type = header_value.decode(headers.encoding)
                    charset = _parse_content_type_charset(content_type)
                    if charset is not None:
                        return charset
            return None

        for content_type in headers.get_list("content-type"):
            charset = _parse_content_type_charset(content_type)
            if charset is not None:
                return charset
        return None

    def _get_content_decoder(self) -> ContentDecoder:
        """
        Returns a decoder instance which can be used to decode the raw byte
        content, depending on the Content-Encoding used in the response.
        """
        if not hasattr(self, "_decoder"):
            headers = self.headers
            if type(headers) is Headers and (
                not headers._explicit_encoding
                or headers._encoding in _ASCII_COMPATIBLE_ENCODINGS
            ):
                for _, header_key, _ in headers._list:
                    if header_key == b"content-encoding":
                        break
                else:
                    self._decoder: ContentDecoder = (
                        _IDENTITY_DECODER
                        if IdentityDecoder is _BUILTIN_IDENTITY_DECODER
                        else IdentityDecoder()
                    )
                    return self._decoder
            elif "content-encoding" not in headers:
                self._decoder = (
                    _IDENTITY_DECODER
                    if IdentityDecoder is _BUILTIN_IDENTITY_DECODER
                    else IdentityDecoder()
                )
                return self._decoder

            decoders: list[ContentDecoder] = []
            for header in self.headers.get_list("content-encoding"):
                for raw_value in header.split(","):
                    value = raw_value.strip(" \t").lower()
                    if not value:
                        continue
                    value = _CONTENT_ENCODING_ALIASES.get(value, value)
                    decoder_cls = SUPPORTED_DECODERS.get(value)
                    if decoder_cls is None:
                        decoders.clear()
                        break
                    if decoder_cls is not IdentityDecoder:
                        decoders.append(decoder_cls())
                else:
                    continue
                break

            if len(decoders) == 1:
                self._decoder = decoders[0]
            elif len(decoders) > 1:
                self._decoder = MultiDecoder(children=decoders)
            else:
                self._decoder = (
                    _IDENTITY_DECODER
                    if IdentityDecoder is _BUILTIN_IDENTITY_DECODER
                    else IdentityDecoder()
                )

        return self._decoder

    @property
    def is_informational(self) -> bool:
        """
        A property which is `True` for 1xx status codes, `False` otherwise.
        """
        return codes.is_informational(self.status_code)

    @property
    def is_success(self) -> bool:
        """
        A property which is `True` for 2xx status codes, `False` otherwise.
        """
        return codes.is_success(self.status_code)

    @property
    def is_redirect(self) -> bool:
        """
        A property which is `True` for 3xx status codes, `False` otherwise.

        Note that not all responses with a 3xx status code indicate a URL redirect.

        Use `response.has_redirect_location` to determine responses with a properly
        formed URL redirection.
        """
        return codes.is_redirect(self.status_code)

    @property
    def is_client_error(self) -> bool:
        """
        A property which is `True` for 4xx status codes, `False` otherwise.
        """
        return codes.is_client_error(self.status_code)

    @property
    def is_server_error(self) -> bool:
        """
        A property which is `True` for 5xx status codes, `False` otherwise.
        """
        return codes.is_server_error(self.status_code)

    @property
    def is_error(self) -> bool:
        """
        A property which is `True` for 4xx and 5xx status codes, `False` otherwise.
        """
        return codes.is_error(self.status_code)

    @property
    def has_redirect_location(self) -> bool:
        """
        Returns True for 3xx responses with a properly formed URL redirection,
        `False` otherwise.
        """
        return self.status_code in _REDIRECT_STATUS_CODES and "Location" in self.headers

    def raise_for_status(self) -> Response:
        """
        Raise the `HTTPStatusError` if one occurred.
        """
        request = self._request
        if request is None:
            raise RuntimeError(
                "Cannot call `raise_for_status` as the request "
                "instance has not been set on this response."
            )

        if self.is_success:
            return self

        if self.has_redirect_location:
            masked_locations: list[str] = []
            for raw_location in self.headers.get_list("location"):
                masked_location = raw_location
                try:
                    parsed_location = URL(raw_location.strip())
                except InvalidURL:
                    masked_location = _mask_malformed_location_credentials(raw_location)
                else:
                    if ":" in parsed_location._uri_reference.userinfo:
                        masked_location = parsed_location._masked_str()
                masked_locations.append(masked_location)
            location = ", ".join(masked_locations)
            message = (
                "{error_type} '{0.status_code} {0.reason_phrase}' for url '{url}'\n"
                "Redirect location: '{location}'\n"
                "For more information check: https://developer.mozilla.org/en-US/docs/Web/HTTP/Status/{0.status_code}"
            )
        else:
            location = ""
            message = (
                "{error_type} '{0.status_code} {0.reason_phrase}' for url '{url}'\n"
                "For more information check: https://developer.mozilla.org/en-US/docs/Web/HTTP/Status/{0.status_code}"
            )

        status_class = self.status_code // 100
        error_types = {
            1: "Informational response",
            3: "Redirect response",
            4: "Client error",
            5: "Server error",
        }
        error_type = error_types.get(status_class, "Invalid status code")
        message = message.format(
            self, error_type=error_type, url=self.url._masked_str(), location=location
        )
        raise HTTPStatusError(message, request=request, response=self)

    def json(self, **kwargs: typing.Any) -> typing.Any:
        return jsonlib.loads(self.content, **kwargs)

    @property
    def cookies(self) -> Cookies:
        if not hasattr(self, "_cookies"):
            self._cookies = Cookies()
            self._cookies.extract_cookies(self)
        return self._cookies

    @property
    def links(self) -> dict[str | None, dict[str, str]]:
        """
        Returns the parsed header links of the response, if any
        """
        header_values = self.headers.get_list("link")
        if not header_values:
            return {}

        resolved: dict[str | None, dict[str, str]] = {}
        for header in header_values:
            for link in _parse_header_links(header):
                resolved[link.get("rel") or link.get("url")] = link
        return resolved

    @property
    def num_bytes_downloaded(self) -> int:
        return self._num_bytes_downloaded

    def __repr__(self) -> str:
        return f"<Response [{self.status_code} {self.reason_phrase}]>"

    def __getstate__(self) -> dict[str, typing.Any]:
        return {
            name: value
            for name, value in self.__dict__.items()
            if name
            not in [
                "extensions",
                "stream",
                "is_closed",
                "_cookies",
                "_decoder",
                "_active_stream_iter",
                "_active_stream_aiter",
                "_stream_eof",
            ]
        }

    def __setstate__(self, state: dict[str, typing.Any]) -> None:
        for name, value in state.items():
            setattr(self, name, value)
        self.is_closed = True
        self.extensions = {}
        self.stream = UnattachedStream()
        self._active_stream_iter = None
        self._active_stream_aiter = None
        self._stream_eof = False

    def _content_length_exceeds(self, max_bytes: int) -> bool:
        request = self._request
        if (
            (request is not None and request.method == "HEAD")
            or 100 <= self.status_code < 200
            or self.status_code in (204, 304)
        ):
            return False
        values = self.headers.get_list("content-length", split_commas=True)
        if not values:
            return False
        for raw_val in values:
            stripped = raw_val.strip()
            if stripped.isascii() and stripped.isdigit():
                trimmed = stripped.lstrip("0")
                if len(trimmed) > 18 or (trimmed and int(trimmed) > max_bytes):
                    return True
        return False

    def _read_bounded(self, max_bytes: int) -> None:
        """
        Drain up to `max_bytes` of raw and decoded response content so small
        intermediate responses (redirects / auth challenges) can reuse the
        connection and populate `response.content`, while oversized or
        compression-bomb bodies abort early and close the connection.
        """
        if hasattr(self, "_content"):
            if not self.is_closed:
                self.close()
            return
        if self.is_closed or self.is_stream_consumed:
            if not self.is_closed:
                self.close()
            return
        try:
            exceeds = self._content_length_exceeds(max_bytes)
        except BaseException:
            self.close()
            raise
        if exceeds:
            self.close()
            return
        chunks: list[bytes] = []
        total = 0
        exceeded = False
        if (
            type(self).iter_bytes is Response.iter_bytes
            and "iter_bytes" not in self.__dict__
        ):
            try:
                decoder = self._get_content_decoder()
                with request_context(request=self._request):
                    if type(decoder) is IdentityDecoder:
                        with _closing_iter(self.iter_raw()) as raw_stream:
                            for raw_bytes in raw_stream:
                                total += len(raw_bytes)
                                if (
                                    total > max_bytes
                                    or self._num_bytes_downloaded > max_bytes
                                ):
                                    exceeded = True
                                    break
                                chunks.append(raw_bytes)
                    elif _is_streaming_decoder(decoder):
                        decode_limit = min(
                            max(max_bytes, 1), _DEFAULT_DECODE_CHUNK_SIZE
                        )
                        with _closing_iter(self.iter_raw()) as raw_stream:
                            for raw_bytes in raw_stream:
                                if self._num_bytes_downloaded > max_bytes:
                                    exceeded = True
                                    break
                                for decoded in decoder._iter_decode(
                                    raw_bytes, decode_limit
                                ):
                                    decoded_chunk = (
                                        decoded
                                        if type(decoded) is bytes
                                        else _snapshot_bytes(decoded)
                                    )
                                    total += len(decoded_chunk)
                                    if total > max_bytes:
                                        exceeded = True
                                        break
                                    chunks.append(decoded_chunk)
                                if exceeded:
                                    break
                        if not exceeded:
                            for decoded in decoder._iter_flush(decode_limit):
                                decoded_chunk = (
                                    decoded
                                    if type(decoded) is bytes
                                    else _snapshot_bytes(decoded)
                                )
                                total += len(decoded_chunk)
                                if total > max_bytes:
                                    exceeded = True
                                    break
                                chunks.append(decoded_chunk)
                    else:
                        with _closing_iter(self.iter_raw()) as raw_stream:
                            for raw_bytes in raw_stream:
                                if self._num_bytes_downloaded > max_bytes:
                                    exceeded = True
                                    break
                                decoded = decoder.decode(raw_bytes)
                                decoded_chunk = (
                                    decoded
                                    if type(decoded) is bytes
                                    else _snapshot_bytes(decoded)
                                )
                                if decoded_chunk:
                                    total += len(decoded_chunk)
                                    if total > max_bytes:
                                        exceeded = True
                                        break
                                    chunks.append(decoded_chunk)
                        if not exceeded:
                            flushed = decoder.flush()
                            flushed_chunk = (
                                flushed
                                if type(flushed) is bytes
                                else _snapshot_bytes(flushed)
                            )
                            if flushed_chunk:
                                total += len(flushed_chunk)
                                if total > max_bytes:
                                    exceeded = True
                                else:
                                    chunks.append(flushed_chunk)
            finally:
                if not self.is_closed:
                    self.close()
        else:
            try:
                with _closing_iter(self.iter_bytes()) as byte_stream:
                    for chunk in byte_stream:
                        total += len(chunk)
                        if total > max_bytes or self._num_bytes_downloaded > max_bytes:
                            exceeded = True
                            break
                        chunks.append(chunk)
            finally:
                if not self.is_closed:
                    self.close()
        if not exceeded:
            self._content = (
                chunks[0]
                if len(chunks) == 1 and type(chunks[0]) is bytes
                else b"".join(chunks)
            )

    def read(self) -> bytes:
        """
        Read and return the response content.
        """
        if not hasattr(self, "_content"):
            if (
                not self.is_stream_consumed
                and not self.is_closed
                and type(self).iter_bytes is Response.iter_bytes
                and type(self).iter_raw is Response.iter_raw
                and "iter_bytes" not in self.__dict__
                and "iter_raw" not in self.__dict__
                and (
                    type(self.stream) is _BOUND_SYNC_STREAM_CLS
                    or type(self.stream) is _RESPONSE_STREAM_CLS
                    or type(self.stream) is ByteStream
                    or isinstance(self.stream, SyncByteStream)
                )
            ):
                chunks: list[bytes] = []
                try:
                    decoder = self._get_content_decoder()
                    self.is_stream_consumed = True
                    self._num_bytes_downloaded = 0
                    req_ctx = self._request
                    try:
                        bound_stream: typing.Any = None
                        stream_obj: typing.Any = self.stream
                        if (
                            type(stream_obj) is _BOUND_SYNC_STREAM_CLS
                            and _BOUND_SYNC_STREAM_CLS.__iter__
                            is _BOUND_SYNC_STREAM_ITER
                            and "__iter__" not in stream_obj.__dict__
                        ):
                            bound_stream = stream_obj
                            stream_obj = stream_obj._stream
                        if (
                            type(stream_obj) is _RESPONSE_STREAM_CLS
                            and _RESPONSE_STREAM_CLS.__iter__ is _RESPONSE_STREAM_ITER
                            and _RESPONSE_STREAM_CLS._iter
                            is _RESPONSE_STREAM_INNER_ITER
                            and "__iter__" not in stream_obj.__dict__
                            and "_iter" not in stream_obj.__dict__
                            and _MAP_HTTPCORE_EXCEPTIONS_CM is not None
                        ):
                            iter_target: typing.Iterable[bytes] = (
                                stream_obj._httpcore_stream
                            )
                            with _MAP_HTTPCORE_EXCEPTIONS_CM:
                                stream_iter = iter(iter_target)
                                try:
                                    if type(decoder) is IdentityDecoder:
                                        for raw_stream_bytes in stream_iter:
                                            raw_chunk = (
                                                raw_stream_bytes
                                                if type(raw_stream_bytes) is bytes
                                                else _snapshot_bytes(raw_stream_bytes)
                                            )
                                            self._num_bytes_downloaded += len(raw_chunk)
                                            if raw_chunk:
                                                chunks.append(raw_chunk)
                                    else:
                                        for raw_stream_bytes in stream_iter:
                                            raw_chunk = (
                                                raw_stream_bytes
                                                if type(raw_stream_bytes) is bytes
                                                else _snapshot_bytes(raw_stream_bytes)
                                            )
                                            self._num_bytes_downloaded += len(raw_chunk)
                                            if raw_chunk:
                                                decoded = decoder.decode(raw_chunk)
                                                decoded_chunk = (
                                                    decoded
                                                    if type(decoded) is bytes
                                                    else _snapshot_bytes(decoded)
                                                )
                                                if decoded_chunk:
                                                    chunks.append(decoded_chunk)
                                        flushed = decoder.flush()
                                        flushed_chunk = (
                                            flushed
                                            if type(flushed) is bytes
                                            else _snapshot_bytes(flushed)
                                        )
                                        if flushed_chunk:
                                            chunks.append(flushed_chunk)
                                finally:
                                    _close_stream_iter(iter_target, stream_iter)
                                bound_resp: typing.Any = None
                                expected_stream = (
                                    bound_stream
                                    if bound_stream is not None
                                    else stream_obj
                                )
                                if (
                                    not self.is_closed
                                    and self._active_stream_iter is None
                                    and self.stream is expected_stream
                                    and type(self).close is _RESPONSE_BUILTIN_CLOSE
                                    and "close" not in self.__dict__
                                    and _RESPONSE_STREAM_CLS.close
                                    is _RESPONSE_STREAM_BUILTIN_CLOSE
                                    and "close" not in stream_obj.__dict__
                                    and stream_obj._iter_gen is None
                                    and stream_obj._httpcore_stream is iter_target
                                    and (
                                        bound_stream is None
                                        or (
                                            bound_stream._stream is stream_obj
                                            and _BOUND_SYNC_STREAM_CLS.close
                                            is _BOUND_SYNC_STREAM_BUILTIN_CLOSE
                                            and "close" not in bound_stream.__dict__
                                            and type(
                                                bound_resp := bound_stream._response
                                            )
                                            is Response
                                            and Response.elapsed
                                            is _RESPONSE_BUILTIN_ELAPSED
                                        )
                                    )
                                ):
                                    self.is_closed = True
                                    if bound_resp is not None:
                                        bound_stream._response = None
                                        bound_resp._elapsed = datetime.timedelta(
                                            seconds=time.perf_counter()
                                            - bound_stream._start
                                        )
                                    close_fn = getattr(
                                        iter_target, "close", _MISSING_ATTR
                                    )
                                    if close_fn is not _MISSING_ATTR:
                                        close_fn()
                        else:
                            stream_iter = iter(self.stream)
                            try:
                                if type(decoder) is IdentityDecoder:
                                    for raw_stream_bytes in stream_iter:
                                        raw_chunk = (
                                            raw_stream_bytes
                                            if type(raw_stream_bytes) is bytes
                                            else _snapshot_bytes(raw_stream_bytes)
                                        )
                                        self._num_bytes_downloaded += len(raw_chunk)
                                        if raw_chunk:
                                            chunks.append(raw_chunk)
                                else:
                                    for raw_stream_bytes in stream_iter:
                                        raw_chunk = (
                                            raw_stream_bytes
                                            if type(raw_stream_bytes) is bytes
                                            else _snapshot_bytes(raw_stream_bytes)
                                        )
                                        self._num_bytes_downloaded += len(raw_chunk)
                                        if raw_chunk:
                                            decoded = decoder.decode(raw_chunk)
                                            decoded_chunk = (
                                                decoded
                                                if type(decoded) is bytes
                                                else _snapshot_bytes(decoded)
                                            )
                                            if decoded_chunk:
                                                chunks.append(decoded_chunk)
                                    flushed = decoder.flush()
                                    flushed_chunk = (
                                        flushed
                                        if type(flushed) is bytes
                                        else _snapshot_bytes(flushed)
                                    )
                                    if flushed_chunk:
                                        chunks.append(flushed_chunk)
                            finally:
                                _close_stream_iter(self.stream, stream_iter)
                    except RequestError as exc:
                        if req_ctx is not None:
                            exc.request = req_ctx
                        raise
                finally:
                    if not self.is_closed:
                        self.close()
                self._content = (
                    chunks[0]
                    if len(chunks) == 1 and type(chunks[0]) is bytes
                    else b"".join(chunks)
                )
            else:
                with _closing_iter(self.iter_bytes()) as byte_stream:
                    self._content = b"".join(byte_stream)
        return self._content

    def _raise_if_closed_during_sync_iter(self) -> None:
        if (
            self._active_stream_iter is None
            and not self._stream_eof
            and not hasattr(self, "_content")
        ):
            raise StreamClosed()

    def _raise_if_closed_during_async_iter(self) -> None:
        if (
            self._active_stream_aiter is None
            and not self._stream_eof
            and not hasattr(self, "_content")
        ):
            raise StreamClosed()

    def iter_bytes(self, chunk_size: int | None = None) -> typing.Iterator[bytes]:
        """
        A byte-iterator over the decoded response content.
        This allows us to handle gzip, deflate, brotli, and zstd encoded responses.
        """
        _validate_chunk_size(chunk_size)
        if hasattr(self, "_content"):
            chunk_size = len(self._content) if chunk_size is None else chunk_size
            for i in range(0, len(self._content), max(chunk_size, 1)):
                yield self._content[i : i + chunk_size]
        else:
            try:
                decoder = self._get_content_decoder()
            except BaseException:
                if not self.is_closed and isinstance(self.stream, SyncByteStream):
                    self.close()
                raise
            if (
                chunk_size is None
                and type(decoder) is IdentityDecoder
                and not self.is_stream_consumed
                and not self.is_closed
                and type(self).iter_raw is Response.iter_raw
                and "iter_raw" not in self.__dict__
                and (
                    type(self.stream) is _BOUND_SYNC_STREAM_CLS
                    or type(self.stream) is _RESPONSE_STREAM_CLS
                    or type(self.stream) is ByteStream
                    or isinstance(self.stream, SyncByteStream)
                )
            ):
                self.is_stream_consumed = True
                self._num_bytes_downloaded = 0
                try:
                    with request_context(request=self._request):
                        stream_iter = iter(self.stream)
                        self._active_stream_iter = stream_iter
                        try:
                            for raw_stream_bytes in stream_iter:
                                raw_chunk = (
                                    raw_stream_bytes
                                    if type(raw_stream_bytes) is bytes
                                    else _snapshot_bytes(raw_stream_bytes)
                                )
                                self._num_bytes_downloaded += len(raw_chunk)
                                if raw_chunk:
                                    yield raw_chunk
                                    if self.is_closed:
                                        self._raise_if_closed_during_sync_iter()
                        finally:
                            if self._active_stream_iter is stream_iter:
                                self._active_stream_iter = None
                                _close_stream_iter(self.stream, stream_iter)
                    self._stream_eof = True
                finally:
                    self.close()
                return

            if chunk_size is None:
                with request_context(request=self._request):
                    if _is_streaming_decoder(decoder):
                        with _closing_iter(self.iter_raw()) as raw_stream:
                            for raw_bytes in raw_stream:
                                for decoded in decoder._iter_decode(
                                    raw_bytes, _DEFAULT_DECODE_CHUNK_SIZE
                                ):
                                    yield (
                                        decoded
                                        if type(decoded) is bytes
                                        else _snapshot_bytes(decoded)
                                    )
                                    if self.is_closed:
                                        self._raise_if_closed_during_sync_iter()
                        self._stream_eof = True
                        for decoded in decoder._iter_flush(_DEFAULT_DECODE_CHUNK_SIZE):
                            yield (
                                decoded
                                if type(decoded) is bytes
                                else _snapshot_bytes(decoded)
                            )
                    else:
                        with _closing_iter(self.iter_raw()) as raw_stream:
                            for raw_bytes in raw_stream:
                                decoded = decoder.decode(raw_bytes)
                                decoded_chunk = (
                                    decoded
                                    if type(decoded) is bytes
                                    else _snapshot_bytes(decoded)
                                )
                                if decoded_chunk:
                                    yield decoded_chunk
                                    if self.is_closed:
                                        self._raise_if_closed_during_sync_iter()
                        self._stream_eof = True
                        decoded = decoder.flush()
                        flushed_chunk = (
                            decoded
                            if type(decoded) is bytes
                            else _snapshot_bytes(decoded)
                        )
                        if flushed_chunk:
                            yield flushed_chunk
            else:
                chunker = ByteChunker(chunk_size=chunk_size)
                with request_context(request=self._request):
                    if _is_streaming_decoder(decoder):
                        decode_limit = _bound_decode_limit(
                            max(chunk_size, _DEFAULT_DECODE_CHUNK_SIZE)
                        )
                        with _closing_iter(self.iter_raw()) as raw_stream:
                            for raw_bytes in raw_stream:
                                for decoded in decoder._iter_decode(
                                    raw_bytes, decode_limit
                                ):
                                    decoded_chunk = (
                                        decoded
                                        if type(decoded) is bytes
                                        else _snapshot_bytes(decoded)
                                    )
                                    for chunk in chunker._iter_decode(decoded_chunk):
                                        yield chunk
                                        if self.is_closed:
                                            self._raise_if_closed_during_sync_iter()
                        self._stream_eof = True
                        for decoded in decoder._iter_flush(decode_limit):
                            flushed_chunk = (
                                decoded
                                if type(decoded) is bytes
                                else _snapshot_bytes(decoded)
                            )
                            yield from chunker._iter_decode(flushed_chunk)
                    else:
                        with _closing_iter(self.iter_raw()) as raw_stream:
                            for raw_bytes in raw_stream:
                                decoded = decoder.decode(raw_bytes)
                                decoded_chunk = (
                                    decoded
                                    if type(decoded) is bytes
                                    else _snapshot_bytes(decoded)
                                )
                                for chunk in chunker._iter_decode(decoded_chunk):
                                    yield chunk
                                    if self.is_closed:
                                        self._raise_if_closed_during_sync_iter()
                        self._stream_eof = True
                        decoded = decoder.flush()
                        flushed_chunk = (
                            decoded
                            if type(decoded) is bytes
                            else _snapshot_bytes(decoded)
                        )
                        yield from chunker._iter_decode(flushed_chunk)
                    yield from chunker.flush()

    def iter_text(self, chunk_size: int | None = None) -> typing.Iterator[str]:
        """
        A str-iterator over the decoded response content
        that handles both gzip, deflate, etc but also detects the content's
        string encoding.
        """
        _validate_chunk_size(chunk_size)
        if (
            hasattr(self, "_content")
            and type(self).iter_bytes is Response.iter_bytes
            and type(self).iter_raw is Response.iter_raw
            and "iter_bytes" not in self.__dict__
            and "iter_raw" not in self.__dict__
        ):
            with request_context(request=self._request):
                text = self._decode_buffered_text()
                if text:
                    if chunk_size is None:
                        yield text
                    else:
                        for i in range(0, len(text), chunk_size):
                            yield text[i : i + chunk_size]
            return

        try:
            decoder = TextDecoder(encoding=self.encoding or "utf-8")
        except BaseException:
            if not self.is_closed and isinstance(self.stream, SyncByteStream):
                self.close()
            raise
        chunker = None if chunk_size is None else TextChunker(chunk_size=chunk_size)
        with request_context(request=self._request):
            with _closing_iter(self.iter_bytes()) as byte_stream:
                if chunker is None:
                    for byte_content in byte_stream:
                        text_content = decoder.decode(byte_content)
                        if text_content:
                            yield text_content
                            if self.is_closed:
                                self._raise_if_closed_during_sync_iter()
                else:
                    for byte_content in byte_stream:
                        text_content = decoder.decode(byte_content)
                        for chunk in chunker._iter_decode(text_content):
                            yield chunk
                            if self.is_closed:
                                self._raise_if_closed_during_sync_iter()
            text_content = decoder.flush()
            if chunker is None:
                if text_content:
                    yield text_content  # pragma: no cover
            else:
                yield from chunker._iter_decode(text_content)
                yield from chunker.flush()

    def _decode_buffered_text(self) -> str:
        if hasattr(self, "_text"):
            return self._text
        return self._decode_text(self._content)

    def _decode_text(self, content: bytes) -> str:
        encoding = self.encoding or "utf-8"
        if encoding in _FAST_TEXT_ENCODINGS or encoding.lower() in _FAST_TEXT_ENCODINGS:
            return content.decode(encoding, errors="replace") if content else ""
        decoder = TextDecoder(encoding=encoding)
        if not content:
            return decoder.flush()
        return decoder.decode(content) + decoder.flush()

    def iter_lines(self) -> typing.Iterator[str]:
        if (
            hasattr(self, "_content")
            and type(self).iter_text is Response.iter_text
            and type(self).iter_bytes is Response.iter_bytes
            and type(self).iter_raw is Response.iter_raw
            and "iter_text" not in self.__dict__
            and "iter_bytes" not in self.__dict__
            and "iter_raw" not in self.__dict__
        ):
            with request_context(request=self._request):
                text = self._decode_buffered_text()
                if text:
                    yield from _iter_splitlines(text)
            return

        decoder = LineDecoder()
        with request_context(request=self._request):
            with _closing_iter(self.iter_text()) as text_stream:
                for text in text_stream:
                    for line in decoder._iter_decode(text):
                        yield line
                        if self.is_closed:
                            self._raise_if_closed_during_sync_iter()
            yield from decoder.flush()

    def iter_raw(self, chunk_size: int | None = None) -> typing.Iterator[bytes]:
        """
        A byte-iterator over the raw response content.
        """
        _validate_chunk_size(chunk_size)
        if self.is_stream_consumed:
            raise StreamConsumed()
        if self.is_closed:
            raise StreamClosed()
        if not isinstance(self.stream, SyncByteStream):
            raise RuntimeError("Attempted to call a sync iterator on an async stream.")

        chunker = None if chunk_size is None else ByteChunker(chunk_size=chunk_size)
        self.is_stream_consumed = True
        self._num_bytes_downloaded = 0

        try:
            with request_context(request=self._request):
                stream_iter = iter(self.stream)
                self._active_stream_iter = stream_iter
                try:
                    if chunker is None:
                        for raw_stream_bytes in stream_iter:
                            raw_chunk = (
                                raw_stream_bytes
                                if type(raw_stream_bytes) is bytes
                                else _snapshot_bytes(raw_stream_bytes)
                            )
                            self._num_bytes_downloaded += len(raw_chunk)
                            if raw_chunk:
                                yield raw_chunk
                                if self.is_closed:
                                    self._raise_if_closed_during_sync_iter()
                    else:
                        for raw_stream_bytes in stream_iter:
                            raw_chunk = (
                                raw_stream_bytes
                                if type(raw_stream_bytes) is bytes
                                else _snapshot_bytes(raw_stream_bytes)
                            )
                            self._num_bytes_downloaded += len(raw_chunk)
                            for chunk in chunker._iter_decode(raw_chunk):
                                yield chunk
                                if self.is_closed:
                                    self._raise_if_closed_during_sync_iter()
                finally:
                    if self._active_stream_iter is stream_iter:
                        self._active_stream_iter = None
                        _close_stream_iter(self.stream, stream_iter)

            if chunker is not None:
                for chunk in chunker.flush():
                    yield chunk
                    if self.is_closed:
                        self._raise_if_closed_during_sync_iter()
            self._stream_eof = True
        finally:
            self.close()

    def close(self) -> None:
        """
        Close the response and release the connection.
        Automatically called if the response body is read to completion.
        """
        stream: typing.Any = self.stream
        stream_type = type(stream)
        if (
            stream_type is not _BOUND_SYNC_STREAM_CLS
            and stream_type is not _RESPONSE_STREAM_CLS
            and stream_type is not ByteStream
            and not isinstance(stream, SyncByteStream)
        ):
            raise RuntimeError("Attempted to call a sync close on an async stream.")

        if not self.is_closed:
            self.is_closed = True
            active_iter = self._active_stream_iter
            if active_iter is not None and not getattr(
                active_iter, "gi_running", False
            ):
                self._active_stream_iter = None
            else:
                active_iter = None
            if active_iter is None:
                if (
                    stream_type is ByteStream
                    and ByteStream.close is _BYTESTREAM_BUILTIN_CLOSE
                    and "close" not in stream.__dict__
                ):
                    return
                if (
                    stream_type is _BOUND_SYNC_STREAM_CLS
                    and _BOUND_SYNC_STREAM_CLS.close is _BOUND_SYNC_STREAM_BUILTIN_CLOSE
                    and "close" not in stream.__dict__
                    and type(bound_resp := stream._response) is Response
                    and Response.elapsed is _RESPONSE_BUILTIN_ELAPSED
                ):
                    inner_stream: typing.Any = stream._stream
                    inner_type = type(inner_stream)
                    if (
                        inner_type is ByteStream
                        and ByteStream.close is _BYTESTREAM_BUILTIN_CLOSE
                        and "close" not in inner_stream.__dict__
                    ):
                        stream._response = None
                        bound_resp._elapsed = datetime.timedelta(
                            seconds=time.perf_counter() - stream._start
                        )
                        return
                    if (
                        inner_type is _RESPONSE_STREAM_CLS
                        and _RESPONSE_STREAM_CLS.close is _RESPONSE_STREAM_BUILTIN_CLOSE
                        and "close" not in inner_stream.__dict__
                        and inner_stream._iter_gen is None
                        and _MAP_HTTPCORE_EXCEPTIONS_CM is not None
                    ):
                        stream._response = None
                        bound_resp._elapsed = datetime.timedelta(
                            seconds=time.perf_counter() - stream._start
                        )
                        close_fn = getattr(
                            inner_stream._httpcore_stream, "close", _MISSING_ATTR
                        )
                        if close_fn is not _MISSING_ATTR:
                            req_ctx = self._request
                            try:
                                with _MAP_HTTPCORE_EXCEPTIONS_CM:
                                    close_fn()
                            except RequestError as exc:
                                if req_ctx is not None:
                                    exc.request = req_ctx
                                raise
                        return
            with request_context(request=self._request):
                try:
                    if active_iter is not None:
                        _close_stream_iter(stream, active_iter)
                finally:
                    stream.close()

    async def _aread_bounded(self, max_bytes: int) -> None:
        """
        Async counterpart to `_read_bounded()`: drain up to `max_bytes` of raw
        and decoded response content, aborting early and closing the connection
        on oversized or compression-bomb intermediate responses.
        """
        if hasattr(self, "_content"):
            if not self.is_closed:
                await self.aclose()
            return
        if self.is_closed or self.is_stream_consumed:
            if not self.is_closed:
                await self.aclose()
            return
        try:
            exceeds = self._content_length_exceeds(max_bytes)
        except BaseException:
            await self.aclose()
            raise
        if exceeds:
            await self.aclose()
            return
        chunks: list[bytes] = []
        total = 0
        exceeded = False
        if (
            type(self).aiter_bytes is Response.aiter_bytes
            and "aiter_bytes" not in self.__dict__
        ):
            try:
                decoder = self._get_content_decoder()
                with request_context(request=self._request):
                    if type(decoder) is IdentityDecoder:
                        async with _aclosing_iter(self.aiter_raw()) as raw_stream:
                            async for raw_bytes in raw_stream:
                                total += len(raw_bytes)
                                if (
                                    total > max_bytes
                                    or self._num_bytes_downloaded > max_bytes
                                ):
                                    exceeded = True
                                    break
                                chunks.append(raw_bytes)
                    elif _is_streaming_decoder(decoder):
                        decode_limit = min(
                            max(max_bytes, 1), _DEFAULT_DECODE_CHUNK_SIZE
                        )
                        async with _aclosing_iter(self.aiter_raw()) as raw_stream:
                            async for raw_bytes in raw_stream:
                                if self._num_bytes_downloaded > max_bytes:
                                    exceeded = True
                                    break
                                for decoded in decoder._iter_decode(
                                    raw_bytes, decode_limit
                                ):
                                    decoded_chunk = (
                                        decoded
                                        if type(decoded) is bytes
                                        else _snapshot_bytes(decoded)
                                    )
                                    total += len(decoded_chunk)
                                    if total > max_bytes:
                                        exceeded = True
                                        break
                                    chunks.append(decoded_chunk)
                                if exceeded:
                                    break
                        if not exceeded:
                            for decoded in decoder._iter_flush(decode_limit):
                                decoded_chunk = (
                                    decoded
                                    if type(decoded) is bytes
                                    else _snapshot_bytes(decoded)
                                )
                                total += len(decoded_chunk)
                                if total > max_bytes:
                                    exceeded = True
                                    break
                                chunks.append(decoded_chunk)
                    else:
                        async with _aclosing_iter(self.aiter_raw()) as raw_stream:
                            async for raw_bytes in raw_stream:
                                if self._num_bytes_downloaded > max_bytes:
                                    exceeded = True
                                    break
                                decoded = decoder.decode(raw_bytes)
                                decoded_chunk = (
                                    decoded
                                    if type(decoded) is bytes
                                    else _snapshot_bytes(decoded)
                                )
                                if decoded_chunk:
                                    total += len(decoded_chunk)
                                    if total > max_bytes:
                                        exceeded = True
                                        break
                                    chunks.append(decoded_chunk)
                        if not exceeded:
                            flushed = decoder.flush()
                            flushed_chunk = (
                                flushed
                                if type(flushed) is bytes
                                else _snapshot_bytes(flushed)
                            )
                            if flushed_chunk:
                                total += len(flushed_chunk)
                                if total > max_bytes:
                                    exceeded = True
                                else:
                                    chunks.append(flushed_chunk)
            finally:
                if not self.is_closed:
                    await self.aclose()
        else:
            try:
                async with _aclosing_iter(self.aiter_bytes()) as byte_stream:
                    async for chunk in byte_stream:
                        total += len(chunk)
                        if total > max_bytes or self._num_bytes_downloaded > max_bytes:
                            exceeded = True
                            break
                        chunks.append(chunk)
            finally:
                if not self.is_closed:
                    await self.aclose()
        if not exceeded:
            self._content = (
                chunks[0]
                if len(chunks) == 1 and type(chunks[0]) is bytes
                else b"".join(chunks)
            )

    async def aread(self) -> bytes:
        """
        Read and return the response content.
        """
        if not hasattr(self, "_content"):
            if (
                not self.is_stream_consumed
                and not self.is_closed
                and type(self).aiter_bytes is Response.aiter_bytes
                and type(self).aiter_raw is Response.aiter_raw
                and "aiter_bytes" not in self.__dict__
                and "aiter_raw" not in self.__dict__
                and (
                    type(self.stream) is _BOUND_ASYNC_STREAM_CLS
                    or type(self.stream) is _ASYNC_RESPONSE_STREAM_CLS
                    or type(self.stream) is ByteStream
                    or isinstance(self.stream, AsyncByteStream)
                )
            ):
                chunks: list[bytes] = []
                try:
                    decoder = self._get_content_decoder()
                    self.is_stream_consumed = True
                    self._num_bytes_downloaded = 0
                    req_ctx = self._request
                    try:
                        stream_obj_async: typing.Any = self.stream
                        if (
                            type(stream_obj_async) is _BOUND_ASYNC_STREAM_CLS
                            and _BOUND_ASYNC_STREAM_CLS.__aiter__
                            is _BOUND_ASYNC_STREAM_AITER
                            and "__aiter__" not in stream_obj_async.__dict__
                        ):
                            stream_obj_async = stream_obj_async._stream
                        if (
                            type(stream_obj_async) is _ASYNC_RESPONSE_STREAM_CLS
                            and _ASYNC_RESPONSE_STREAM_CLS.__aiter__
                            is _ASYNC_RESPONSE_STREAM_AITER
                            and _ASYNC_RESPONSE_STREAM_CLS._aiter
                            is _ASYNC_RESPONSE_STREAM_INNER_AITER
                            and "__aiter__" not in stream_obj_async.__dict__
                            and "_aiter" not in stream_obj_async.__dict__
                            and _MAP_HTTPCORE_EXCEPTIONS_CM is not None
                        ):
                            iter_target_async: typing.AsyncIterable[bytes] = (
                                stream_obj_async._httpcore_stream
                            )
                            with _MAP_HTTPCORE_EXCEPTIONS_CM:
                                stream_iter = aiter(iter_target_async)
                                try:
                                    if type(decoder) is IdentityDecoder:
                                        async for raw_stream_bytes in stream_iter:
                                            raw_chunk = (
                                                raw_stream_bytes
                                                if type(raw_stream_bytes) is bytes
                                                else _snapshot_bytes(raw_stream_bytes)
                                            )
                                            self._num_bytes_downloaded += len(raw_chunk)
                                            if raw_chunk:
                                                chunks.append(raw_chunk)
                                    else:
                                        async for raw_stream_bytes in stream_iter:
                                            raw_chunk = (
                                                raw_stream_bytes
                                                if type(raw_stream_bytes) is bytes
                                                else _snapshot_bytes(raw_stream_bytes)
                                            )
                                            self._num_bytes_downloaded += len(raw_chunk)
                                            if raw_chunk:
                                                decoded = decoder.decode(raw_chunk)
                                                decoded_chunk = (
                                                    decoded
                                                    if type(decoded) is bytes
                                                    else _snapshot_bytes(decoded)
                                                )
                                                if decoded_chunk:
                                                    chunks.append(decoded_chunk)
                                        flushed = decoder.flush()
                                        flushed_chunk = (
                                            flushed
                                            if type(flushed) is bytes
                                            else _snapshot_bytes(flushed)
                                        )
                                        if flushed_chunk:
                                            chunks.append(flushed_chunk)
                                finally:
                                    await _aclose_stream_iter(
                                        iter_target_async, stream_iter
                                    )
                        else:
                            stream_iter = aiter(self.stream)
                            try:
                                if type(decoder) is IdentityDecoder:
                                    async for raw_stream_bytes in stream_iter:
                                        raw_chunk = (
                                            raw_stream_bytes
                                            if type(raw_stream_bytes) is bytes
                                            else _snapshot_bytes(raw_stream_bytes)
                                        )
                                        self._num_bytes_downloaded += len(raw_chunk)
                                        if raw_chunk:
                                            chunks.append(raw_chunk)
                                else:
                                    async for raw_stream_bytes in stream_iter:
                                        raw_chunk = (
                                            raw_stream_bytes
                                            if type(raw_stream_bytes) is bytes
                                            else _snapshot_bytes(raw_stream_bytes)
                                        )
                                        self._num_bytes_downloaded += len(raw_chunk)
                                        if raw_chunk:
                                            decoded = decoder.decode(raw_chunk)
                                            decoded_chunk = (
                                                decoded
                                                if type(decoded) is bytes
                                                else _snapshot_bytes(decoded)
                                            )
                                            if decoded_chunk:
                                                chunks.append(decoded_chunk)
                                    flushed = decoder.flush()
                                    flushed_chunk = (
                                        flushed
                                        if type(flushed) is bytes
                                        else _snapshot_bytes(flushed)
                                    )
                                    if flushed_chunk:
                                        chunks.append(flushed_chunk)
                            finally:
                                await _aclose_stream_iter(self.stream, stream_iter)
                    except RequestError as exc:
                        if req_ctx is not None:
                            exc.request = req_ctx
                        raise
                finally:
                    await self.aclose()
                self._content = (
                    chunks[0]
                    if len(chunks) == 1 and type(chunks[0]) is bytes
                    else b"".join(chunks)
                )
            else:
                async with _aclosing_iter(self.aiter_bytes()) as byte_stream:
                    self._content = b"".join([part async for part in byte_stream])
        return self._content

    async def aiter_bytes(
        self, chunk_size: int | None = None
    ) -> typing.AsyncIterator[bytes]:
        """
        A byte-iterator over the decoded response content.
        This allows us to handle gzip, deflate, brotli, and zstd encoded responses.
        """
        _validate_chunk_size(chunk_size)
        if hasattr(self, "_content"):
            chunk_size = len(self._content) if chunk_size is None else chunk_size
            for i in range(0, len(self._content), max(chunk_size, 1)):
                yield self._content[i : i + chunk_size]
        else:
            try:
                decoder = self._get_content_decoder()
            except BaseException:
                if not self.is_closed and isinstance(self.stream, AsyncByteStream):
                    await self.aclose()
                raise
            if (
                chunk_size is None
                and type(decoder) is IdentityDecoder
                and not self.is_stream_consumed
                and not self.is_closed
                and type(self).aiter_raw is Response.aiter_raw
                and "aiter_raw" not in self.__dict__
                and (
                    type(self.stream) is _BOUND_ASYNC_STREAM_CLS
                    or type(self.stream) is _ASYNC_RESPONSE_STREAM_CLS
                    or type(self.stream) is ByteStream
                    or isinstance(self.stream, AsyncByteStream)
                )
            ):
                self.is_stream_consumed = True
                self._num_bytes_downloaded = 0
                try:
                    with request_context(request=self._request):
                        stream_iter = aiter(self.stream)
                        self._active_stream_aiter = stream_iter
                        try:
                            async for raw_stream_bytes in stream_iter:
                                raw_chunk = (
                                    raw_stream_bytes
                                    if type(raw_stream_bytes) is bytes
                                    else _snapshot_bytes(raw_stream_bytes)
                                )
                                self._num_bytes_downloaded += len(raw_chunk)
                                if raw_chunk:
                                    yield raw_chunk
                                    if self.is_closed:
                                        self._raise_if_closed_during_async_iter()
                        finally:
                            if self._active_stream_aiter is stream_iter:
                                self._active_stream_aiter = None
                                await _aclose_stream_iter(self.stream, stream_iter)
                    self._stream_eof = True
                finally:
                    await self.aclose()
                return

            if chunk_size is None:
                with request_context(request=self._request):
                    if _is_streaming_decoder(decoder):
                        async with _aclosing_iter(self.aiter_raw()) as raw_stream:
                            async for raw_bytes in raw_stream:
                                for decoded in decoder._iter_decode(
                                    raw_bytes, _DEFAULT_DECODE_CHUNK_SIZE
                                ):
                                    yield (
                                        decoded
                                        if type(decoded) is bytes
                                        else _snapshot_bytes(decoded)
                                    )
                                    if self.is_closed:
                                        self._raise_if_closed_during_async_iter()
                        self._stream_eof = True
                        for decoded in decoder._iter_flush(_DEFAULT_DECODE_CHUNK_SIZE):
                            yield (
                                decoded
                                if type(decoded) is bytes
                                else _snapshot_bytes(decoded)
                            )
                    else:
                        async with _aclosing_iter(self.aiter_raw()) as raw_stream:
                            async for raw_bytes in raw_stream:
                                decoded = decoder.decode(raw_bytes)
                                decoded_chunk = (
                                    decoded
                                    if type(decoded) is bytes
                                    else _snapshot_bytes(decoded)
                                )
                                if decoded_chunk:
                                    yield decoded_chunk
                                    if self.is_closed:
                                        self._raise_if_closed_during_async_iter()
                        self._stream_eof = True
                        decoded = decoder.flush()
                        flushed_chunk = (
                            decoded
                            if type(decoded) is bytes
                            else _snapshot_bytes(decoded)
                        )
                        if flushed_chunk:
                            yield flushed_chunk
            else:
                chunker = ByteChunker(chunk_size=chunk_size)
                with request_context(request=self._request):
                    if _is_streaming_decoder(decoder):
                        decode_limit = _bound_decode_limit(
                            max(chunk_size, _DEFAULT_DECODE_CHUNK_SIZE)
                        )
                        async with _aclosing_iter(self.aiter_raw()) as raw_stream:
                            async for raw_bytes in raw_stream:
                                for decoded in decoder._iter_decode(
                                    raw_bytes, decode_limit
                                ):
                                    decoded_chunk = (
                                        decoded
                                        if type(decoded) is bytes
                                        else _snapshot_bytes(decoded)
                                    )
                                    for chunk in chunker._iter_decode(decoded_chunk):
                                        yield chunk
                                        if self.is_closed:
                                            self._raise_if_closed_during_async_iter()
                        self._stream_eof = True
                        for decoded in decoder._iter_flush(decode_limit):
                            flushed_chunk = (
                                decoded
                                if type(decoded) is bytes
                                else _snapshot_bytes(decoded)
                            )
                            for chunk in chunker._iter_decode(flushed_chunk):
                                yield chunk
                    else:
                        async with _aclosing_iter(self.aiter_raw()) as raw_stream:
                            async for raw_bytes in raw_stream:
                                decoded = decoder.decode(raw_bytes)
                                decoded_chunk = (
                                    decoded
                                    if type(decoded) is bytes
                                    else _snapshot_bytes(decoded)
                                )
                                for chunk in chunker._iter_decode(decoded_chunk):
                                    yield chunk
                                    if self.is_closed:
                                        self._raise_if_closed_during_async_iter()
                        self._stream_eof = True
                        decoded = decoder.flush()
                        flushed_chunk = (
                            decoded
                            if type(decoded) is bytes
                            else _snapshot_bytes(decoded)
                        )
                        for chunk in chunker._iter_decode(flushed_chunk):
                            yield chunk
                    for chunk in chunker.flush():
                        yield chunk

    async def aiter_text(
        self, chunk_size: int | None = None
    ) -> typing.AsyncIterator[str]:
        """
        A str-iterator over the decoded response content
        that handles both gzip, deflate, etc but also detects the content's
        string encoding.
        """
        _validate_chunk_size(chunk_size)
        if (
            hasattr(self, "_content")
            and type(self).aiter_bytes is Response.aiter_bytes
            and type(self).aiter_raw is Response.aiter_raw
            and "aiter_bytes" not in self.__dict__
            and "aiter_raw" not in self.__dict__
        ):
            with request_context(request=self._request):
                text = self._decode_buffered_text()
                if text:
                    if chunk_size is None:
                        yield text
                    else:
                        for i in range(0, len(text), chunk_size):
                            yield text[i : i + chunk_size]
            return

        try:
            decoder = TextDecoder(encoding=self.encoding or "utf-8")
        except BaseException:
            if not self.is_closed and isinstance(self.stream, AsyncByteStream):
                await self.aclose()
            raise
        chunker = None if chunk_size is None else TextChunker(chunk_size=chunk_size)
        with request_context(request=self._request):
            async with _aclosing_iter(self.aiter_bytes()) as byte_stream:
                if chunker is None:
                    async for byte_content in byte_stream:
                        text_content = decoder.decode(byte_content)
                        if text_content:
                            yield text_content
                            if self.is_closed:
                                self._raise_if_closed_during_async_iter()
                else:
                    async for byte_content in byte_stream:
                        text_content = decoder.decode(byte_content)
                        for chunk in chunker._iter_decode(text_content):
                            yield chunk
                            if self.is_closed:
                                self._raise_if_closed_during_async_iter()
            text_content = decoder.flush()
            if chunker is None:
                if text_content:
                    yield text_content  # pragma: no cover
            else:
                for chunk in chunker._iter_decode(text_content):
                    yield chunk
                for chunk in chunker.flush():
                    yield chunk

    async def aiter_lines(self) -> typing.AsyncIterator[str]:
        if (
            hasattr(self, "_content")
            and type(self).aiter_text is Response.aiter_text
            and type(self).aiter_bytes is Response.aiter_bytes
            and type(self).aiter_raw is Response.aiter_raw
            and "aiter_text" not in self.__dict__
            and "aiter_bytes" not in self.__dict__
            and "aiter_raw" not in self.__dict__
        ):
            with request_context(request=self._request):
                text = self._decode_buffered_text()
                if text:
                    for line in _iter_splitlines(text):
                        yield line
            return

        decoder = LineDecoder()
        with request_context(request=self._request):
            async with _aclosing_iter(self.aiter_text()) as text_stream:
                async for text in text_stream:
                    for line in decoder._iter_decode(text):
                        yield line
                        if self.is_closed:
                            self._raise_if_closed_during_async_iter()
            for line in decoder.flush():
                yield line

    async def aiter_raw(
        self, chunk_size: int | None = None
    ) -> typing.AsyncIterator[bytes]:
        """
        A byte-iterator over the raw response content.
        """
        _validate_chunk_size(chunk_size)
        if self.is_stream_consumed:
            raise StreamConsumed()
        if self.is_closed:
            raise StreamClosed()
        if not isinstance(self.stream, AsyncByteStream):
            raise RuntimeError("Attempted to call an async iterator on a sync stream.")

        chunker = None if chunk_size is None else ByteChunker(chunk_size=chunk_size)
        self.is_stream_consumed = True
        self._num_bytes_downloaded = 0

        try:
            with request_context(request=self._request):
                stream_iter = aiter(self.stream)
                self._active_stream_aiter = stream_iter
                try:
                    if chunker is None:
                        async for raw_stream_bytes in stream_iter:
                            raw_chunk = (
                                raw_stream_bytes
                                if type(raw_stream_bytes) is bytes
                                else _snapshot_bytes(raw_stream_bytes)
                            )
                            self._num_bytes_downloaded += len(raw_chunk)
                            if raw_chunk:
                                yield raw_chunk
                                if self.is_closed:
                                    self._raise_if_closed_during_async_iter()
                    else:
                        async for raw_stream_bytes in stream_iter:
                            raw_chunk = (
                                raw_stream_bytes
                                if type(raw_stream_bytes) is bytes
                                else _snapshot_bytes(raw_stream_bytes)
                            )
                            self._num_bytes_downloaded += len(raw_chunk)
                            for chunk in chunker._iter_decode(raw_chunk):
                                yield chunk
                                if self.is_closed:
                                    self._raise_if_closed_during_async_iter()
                finally:
                    if self._active_stream_aiter is stream_iter:
                        self._active_stream_aiter = None
                        await _aclose_stream_iter(self.stream, stream_iter)

            if chunker is not None:
                for chunk in chunker.flush():
                    yield chunk
                    if self.is_closed:
                        self._raise_if_closed_during_async_iter()
            self._stream_eof = True
        finally:
            await self.aclose()

    async def aclose(self) -> None:
        """
        Close the response and release the connection.
        Automatically called if the response body is read to completion.
        """
        stream: typing.Any = self.stream
        stream_cls = type(stream)
        if (
            stream_cls is not _BOUND_ASYNC_STREAM_CLS
            and stream_cls is not _ASYNC_RESPONSE_STREAM_CLS
            and stream_cls is not ByteStream
            and not isinstance(stream, AsyncByteStream)
        ):
            raise RuntimeError("Attempted to call an async close on a sync stream.")

        if not self.is_closed:
            self.is_closed = True
            active_iter = self._active_stream_aiter
            if active_iter is not None and not getattr(
                active_iter, "ag_running", False
            ):
                self._active_stream_aiter = None
            else:
                active_iter = None
            if (
                active_iter is None
                and _shield_cancellation is _DEFAULT_SHIELD_CANCELLATION
            ):
                if (
                    stream_cls is ByteStream
                    and ByteStream.aclose is _BYTESTREAM_BUILTIN_ACLOSE
                    and "aclose" not in stream.__dict__
                ):
                    return
                if (
                    stream_cls is _BOUND_ASYNC_STREAM_CLS
                    and _BOUND_ASYNC_STREAM_CLS.aclose
                    is _BOUND_ASYNC_STREAM_BUILTIN_ACLOSE
                    and _BOUND_ASYNC_STREAM_CLS._aclose_unshielded
                    is _BOUND_ASYNC_STREAM_UNSHIELDED
                    and "aclose" not in stream.__dict__
                    and "_aclose_unshielded" not in stream.__dict__
                ):
                    inner: typing.Any = stream._stream
                    inner_cls = type(inner)
                    if (
                        inner_cls is ByteStream
                        and ByteStream.aclose is _BYTESTREAM_BUILTIN_ACLOSE
                        and "aclose" not in inner.__dict__
                    ):
                        bound_resp = stream._response
                        if bound_resp is not None:
                            stream._response = None
                            elapsed = time.perf_counter() - stream._start
                            bound_resp.elapsed = datetime.timedelta(seconds=elapsed)
                        return
                    if (
                        inner_cls is _ASYNC_RESPONSE_STREAM_CLS
                        and _ASYNC_RESPONSE_STREAM_CLS.aclose
                        is _ASYNC_RESPONSE_STREAM_BUILTIN_ACLOSE
                        and _ASYNC_RESPONSE_STREAM_CLS._aclose_unshielded
                        is _ASYNC_RESPONSE_STREAM_UNSHIELDED
                        and "aclose" not in inner.__dict__
                        and "_aclose_unshielded" not in inner.__dict__
                        and _MAP_HTTPCORE_EXCEPTIONS_CM is not None
                    ):
                        bound_resp = stream._response
                        aiter_gen = inner._aiter_gen
                        if aiter_gen is not None and not getattr(
                            aiter_gen, "ag_running", False
                        ):
                            inner._aiter_gen = None
                        else:
                            aiter_gen = None
                        httpcore_stream = inner._httpcore_stream
                        aclose_fn = getattr(httpcore_stream, "aclose", _MISSING_ATTR)
                        req_ctx = self._request
                        try:
                            if bound_resp is not None:
                                stream._response = None
                                elapsed = time.perf_counter() - stream._start
                                bound_resp.elapsed = datetime.timedelta(seconds=elapsed)
                        finally:
                            if aiter_gen is not None or aclose_fn is not _MISSING_ATTR:
                                try:
                                    try:
                                        if aiter_gen is not None:
                                            with _shield_cancellation():
                                                await aiter_gen.aclose()
                                    finally:
                                        if aclose_fn is not _MISSING_ATTR:
                                            with _MAP_HTTPCORE_EXCEPTIONS_CM:
                                                with _shield_cancellation():
                                                    await aclose_fn()
                                except RequestError as exc:
                                    if req_ctx is not None:
                                        exc.request = req_ctx
                                    raise
                        return
            with request_context(request=self._request):
                try:
                    if active_iter is not None:
                        await _aclose_stream_iter(stream, active_iter)
                finally:
                    with _shield_cancellation():
                        unshielded = getattr(stream_cls, "_aclose_unshielded", None)
                        if (
                            unshielded is not None
                            and "aclose" not in stream.__dict__
                            and "_aclose_unshielded" not in stream.__dict__
                            and getattr(stream_cls, "_httpx_builtin_aclose", None)
                            is stream_cls.aclose
                        ):
                            await unshielded(stream)
                        else:
                            await stream.aclose()


_MISSING_ATTR: typing.Any = object()
_RESPONSE_BUILTIN_CLOSE: typing.Any = Response.close
_RESPONSE_BUILTIN_ELAPSED: typing.Any = Response.elapsed


def _normalize_cookie_host(host: str) -> str:
    normalized = host.lower().lstrip(".")
    if normalized.endswith(".local") and "." not in normalized[:-6]:
        normalized = normalized[:-6]
    return normalized.strip("[]")


def _parse_cookie_ip(
    host: str,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    if not host or (
        ":" not in host and not (host[-1].isascii() and host[-1].isdigit())
    ):
        return None
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


def _raw_request_cookie_host(request: urllib.request.Request) -> str:
    cached: str | None = getattr(request, "_httpx_raw_host", None)
    if cached is not None:
        return cached
    hostname = urllib.parse.urlsplit(request.get_full_url()).hostname
    return (hostname or request.host or "").lower().strip("[]")


def _cookie_jar_lock(jar: CookieJar) -> contextlib.AbstractContextManager[typing.Any]:
    lock: contextlib.AbstractContextManager[typing.Any] | None = getattr(
        jar, "_cookies_lock", None
    )
    return lock if lock is not None else contextlib.nullcontext()


def _cookie_jar_is_empty(jar: CookieJar) -> bool:
    cookies_by_domain: dict[str, dict[str, dict[str, Cookie]]] = jar.__dict__[
        "_cookies"
    ]
    if not cookies_by_domain:
        return True
    with _cookie_jar_lock(jar):
        for paths in cookies_by_domain.values():
            for cookies_by_name in paths.values():
                if cookies_by_name:
                    return False
    return True


def _normalize_cookie_domain(domain: str) -> str:
    if not isinstance(domain, str):
        raise TypeError(f"Cookie domain must be str, got {type(domain).__name__}.")
    lowered = domain.lower()
    initial_dot = "." if lowered.startswith(".") else ""
    bare = lowered[1:] if initial_dot else lowered
    if ":" in bare:
        candidate = bare[1:-1] if bare.startswith("[") and bare.endswith("]") else bare
        try:
            ip = ipaddress.IPv6Address(candidate)
        except ValueError:
            return lowered
        return f"{initial_dot}[{ip.compressed}]"
    if not bare.isascii():
        try:
            encoded = idna.encode(bare).decode("ascii")
        except idna.IDNAError:
            return lowered
        return f"{initial_dot}{encoded}"
    return lowered


def _cookie_domain_matches(raw_req_host: str, cookie_domain: str) -> bool:
    req_ip = _parse_cookie_ip(raw_req_host)
    cookie_ip = _parse_cookie_ip(_normalize_cookie_host(cookie_domain))
    if req_ip is not None or cookie_ip is not None:
        return req_ip == cookie_ip
    domain = cookie_domain.lower().lstrip(".")
    if not domain:
        return False
    return raw_req_host == domain or raw_req_host.endswith(f".{domain}")


_COOKIE_CC_SLDS: frozenset[str] = frozenset(
    {
        "co",
        "ac",
        "com",
        "edu",
        "org",
        "net",
        "gov",
        "mil",
        "int",
        "aero",
        "biz",
        "cat",
        "coop",
        "info",
        "jobs",
        "mobi",
        "museum",
        "name",
        "pro",
        "travel",
        "eu",
    }
)


def _is_cc_sld(bare: str) -> bool:
    if bare.count(".") != 1:
        return False
    sld, tld = bare.split(".")
    return sld in _COOKIE_CC_SLDS and len(tld) == 2


def _is_valid_cookie_domain(raw_req_host: str, cookie_domain: str) -> bool:
    if cookie_domain.startswith("..") or not _cookie_domain_matches(
        raw_req_host, cookie_domain
    ):
        return False
    if _parse_cookie_ip(_normalize_cookie_host(cookie_domain)) is not None:
        return True
    domain = cookie_domain.lower().lstrip(".")
    bare = domain.rstrip(".")
    if "." not in bare:
        return (
            bare == "localhost"
            and raw_req_host == "localhost"
            and not domain.endswith(".")
        )
    return not _is_cc_sld(bare)


def _cookie_path_matches(request_path: str, cookie_path: str) -> bool:
    if request_path == cookie_path:
        return True
    if not request_path.startswith(cookie_path):
        return False
    return cookie_path.endswith("/") or request_path[len(cookie_path)] == "/"


def _cookie_default_path(request_path: str) -> str:
    if not request_path or not request_path.startswith("/"):
        return "/"
    last_slash = request_path.rfind("/")
    if last_slash <= 0:
        return "/"
    return request_path[:last_slash]


class _StrictCookiePolicy(DefaultCookiePolicy):
    """
    Hardened cookie policy enforcing host-only isolation, exact IP literal
    matching, single-label vs `.local` isolation, trailing-dot / TLD
    supercookie rejection, and RFC 6265bis `Secure` / `__Secure-` / `__Host-`
    protections.
    """

    def return_ok(self, cookie: Cookie, request: urllib.request.Request) -> bool:
        ok = super().return_ok(cookie, request)
        if ok and isinstance(request, Cookies._CookieCompatRequest):
            request._matched_cookies.append(cookie)
        return ok

    def return_ok_domain(self, cookie: Cookie, request: urllib.request.Request) -> bool:
        if cookie.domain == "":
            return super().return_ok_domain(cookie, request)
        raw_req_host = _raw_request_cookie_host(request)
        req_ip = _parse_cookie_ip(raw_req_host)
        cookie_ip = _parse_cookie_ip(_normalize_cookie_host(cookie.domain))
        if req_ip is not None or cookie_ip is not None:
            return req_ip == cookie_ip
        if not cookie.domain_specified:
            origin_host = cookie.get_nonstandard_attr("_httpx_host")
            if origin_host is not None:
                return origin_host == raw_req_host
            return cookie.domain.lower().lstrip(".") == raw_req_host
        domain = cookie.domain.lower().lstrip(".")
        bare = domain.rstrip(".")
        if "." not in bare:
            if bare == "localhost" and not domain.endswith("."):
                return _cookie_domain_matches(raw_req_host, cookie.domain)
            return raw_req_host == domain
        if "." not in raw_req_host or _is_cc_sld(bare):
            return False
        return super().return_ok_domain(cookie, request) and _cookie_domain_matches(
            raw_req_host, cookie.domain
        )

    def set_ok_domain(self, cookie: Cookie, request: urllib.request.Request) -> bool:
        ok = super().set_ok_domain(cookie, request)
        if not ok or not cookie.domain_specified:
            return ok
        return _is_valid_cookie_domain(_raw_request_cookie_host(request), cookie.domain)

    def set_ok(self, cookie: Cookie, request: urllib.request.Request) -> bool:
        if not super().set_ok(cookie, request):
            return False
        if cookie.secure and request.type != "https":
            return False
        lower_name = cookie.name.lower()
        if lower_name.startswith("__secure-"):
            ok = request.type == "https" and bool(cookie.secure)
        elif lower_name.startswith("__host-"):
            ok = (
                request.type == "https"
                and bool(cookie.secure)
                and not cookie.domain_specified
                and cookie.path_specified
                and cookie.path == "/"
            )
        else:
            ok = True
        if ok and not cookie.domain_specified:
            raw_req_host = _raw_request_cookie_host(request)
            cookie.set_nonstandard_attr("_httpx_host", raw_req_host)
            expected_host = f"[{raw_req_host}]" if ":" in raw_req_host else raw_req_host
            if (
                "." not in expected_host
                and cookie.domain.lower() == f"{expected_host}.local"
            ):
                cookie.domain = expected_host
        return ok


_STDLIB_COOKIE_FROM_TUPLE: typing.Callable[
    [
        CookieJar,
        tuple[str, str | None, dict[str, typing.Any], dict[str, typing.Any]],
        urllib.request.Request,
    ],
    Cookie | None,
] = CookieJar.__dict__["_cookie_from_cookie_tuple"]
_STDLIB_COOKIES_FOR_REQUEST: typing.Callable[
    [CookieJar, urllib.request.Request],
    list[Cookie],
] = CookieJar.__dict__["_cookies_for_request"]
_STDLIB_COOKIE_ATTRS: typing.Callable[
    [CookieJar, list[Cookie]],
    list[str],
] = CookieJar.__dict__["_cookie_attrs"]


def _is_blocked_by_secure_cookie(
    cookies_by_domain: dict[str, dict[str, dict[str, Cookie]]], cookie: Cookie
) -> bool:
    if not cookies_by_domain:
        return False
    new_host = _normalize_cookie_host(cookie.domain)
    for existing_domain, paths in cookies_by_domain.items():
        existing_host = _normalize_cookie_host(existing_domain)
        new_matches_existing = _cookie_domain_matches(new_host, existing_domain)
        existing_matches_new = cookie.domain_specified and _cookie_domain_matches(
            existing_host, cookie.domain
        )
        if not (new_matches_existing or existing_matches_new):
            continue
        for existing_path, by_name in paths.items():
            existing = by_name.get(cookie.name)
            if (
                existing is not None
                and existing.secure
                and not existing.is_expired()
                and (
                    new_host == existing_host
                    or (existing.domain_specified and new_matches_existing)
                    or existing_matches_new
                )
                and (
                    _cookie_path_matches(cookie.path, existing_path)
                    or _cookie_path_matches(existing_path, cookie.path)
                )
            ):
                return True
    return False


def _extract_cookies_ordered_stdlib(
    jar: CookieJar,
    response: HTTPResponse,
    request: urllib.request.Request,
    *,
    extract_fn: typing.Callable[[HTTPResponse, urllib.request.Request], None],
) -> None:
    headers = response.info()
    ns_hdrs = headers.get_all("Set-Cookie", []) or []
    raw_sc2_hdrs = headers.get_all("Set-Cookie2", []) or []
    rfc2965_enabled = bool(getattr(jar.__dict__.get("_policy"), "rfc2965", False))
    rfc2965_hdrs = raw_sc2_hdrs if rfc2965_enabled else []

    if not rfc2965_hdrs:
        if len(ns_hdrs) > 1:
            with _cookie_jar_lock(jar):
                for hdr in ns_hdrs:
                    extract_fn(
                        typing.cast(
                            "HTTPResponse",
                            _FastCookieCompatResponse(_CookieHeadersInfo([hdr], [])),
                        ),
                        request,
                    )
            return
        if not rfc2965_enabled and raw_sc2_hdrs:
            if ns_hdrs:
                extract_fn(
                    typing.cast(
                        "HTTPResponse",
                        _FastCookieCompatResponse(
                            _CookieHeadersInfo(list(ns_hdrs), [])
                        ),
                    ),
                    request,
                )
            return
        extract_fn(response, request)
        return

    with _cookie_jar_lock(jar):
        for hdr in ns_hdrs:
            extract_fn(
                typing.cast(
                    "HTTPResponse",
                    _FastCookieCompatResponse(_CookieHeadersInfo([hdr], [])),
                ),
                request,
            )
        for hdr in rfc2965_hdrs:
            sc2_items = [hdr]
            if "," in hdr:
                parts = _STDLIB_SPLIT_HEADER_WORDS([hdr])
                if len(parts) > 1:
                    sc2_items = [_STDLIB_JOIN_HEADER_WORDS([part]) for part in parts]
            for item in sc2_items:
                extract_fn(
                    typing.cast(
                        "HTTPResponse",
                        _FastCookieCompatResponse(_CookieHeadersInfo([], [item])),
                    ),
                    request,
                )


class _StrictCookieJar(CookieJar):
    def __init__(self, policy: CookiePolicy | None = None) -> None:
        super().__init__(policy=policy)
        self._extracting_host_local: threading.local | None = None
        self._next_expiry: float | None = None

    @property
    def _extracting_host(self) -> threading.local:
        local = self._extracting_host_local
        if local is not None:
            return local
        with _cookie_jar_lock(self):
            local = self._extracting_host_local or threading.local()
            self._extracting_host_local = local
            return local

    def _cookie_from_cookie_tuple(
        self,
        tup: tuple[str, str | None, dict[str, typing.Any], dict[str, typing.Any]],
        request: urllib.request.Request,
    ) -> Cookie | None:
        name, value, standard, rest = tup
        lower_name = name.lower()
        expires = standard.get("expires")
        now: int = self.__dict__["_now"]
        if isinstance(expires, (int, float)) and expires <= now:
            is_https = request.type == "https"
            is_secure_attr = bool(standard.get("secure", False))
            if is_secure_attr and not is_https:
                return None
            domain_attr: str | None = standard.get("domain")
            if lower_name.startswith("__secure-"):
                if not (is_https and is_secure_attr):
                    return None
            elif lower_name.startswith("__host-"):
                if not (
                    is_https
                    and is_secure_attr
                    and domain_attr is None
                    and standard.get("path") == "/"
                ):
                    return None
            if domain_attr is not None and not _is_valid_cookie_domain(
                _raw_request_cookie_host(request), domain_attr
            ):
                return None

        path_attr: str | None = standard.get("path")
        if path_attr is not None and not path_attr.startswith("/"):
            if lower_name.startswith("__host-"):
                return None
            req_path = urllib.parse.urlsplit(request.get_full_url()).path
            standard = dict(standard)
            standard["path"] = _cookie_default_path(req_path)
            cookie = _STDLIB_COOKIE_FROM_TUPLE(
                self, (name, value, standard, rest), request
            )
            if cookie is not None:
                cookie.path_specified = False
            return cookie

        return _STDLIB_COOKIE_FROM_TUPLE(self, tup, request)

    def extract_cookies(
        self, response: HTTPResponse, request: urllib.request.Request
    ) -> None:
        raw_host = _raw_request_cookie_host(request)
        is_secure = request.type == "https"
        extracting_host = self._extracting_host
        prev_host: str | None = getattr(extracting_host, "host", None)
        prev_secure: bool | None = getattr(extracting_host, "is_secure", None)
        extracting_host.host = raw_host
        extracting_host.is_secure = is_secure
        try:
            if (
                type(self).make_cookies is _STDLIB_MAKE_COOKIES
                and "make_cookies" not in self.__dict__
            ):
                _extract_cookies_ordered_stdlib(
                    self,
                    response,
                    request,
                    extract_fn=super().extract_cookies,
                )
                return
            super().extract_cookies(response, request)
        finally:
            extracting_host.host = prev_host
            extracting_host.is_secure = prev_secure

    def set_cookie(self, cookie: Cookie) -> None:
        with _cookie_jar_lock(self):
            extracting_host = self._extracting_host_local
            if (
                extracting_host is not None
                and getattr(extracting_host, "is_secure", None) is False
                and _is_blocked_by_secure_cookie(self.__dict__["_cookies"], cookie)
            ):
                return
            if (
                type(self) is _STRICT_COOKIE_JAR_CLS
                and CookieJar.set_cookie is _STDLIB_COOKIEJAR_SET_COOKIE
            ):
                cookies_by_domain: dict[str, dict[str, dict[str, Cookie]]] = (
                    self.__dict__["_cookies"]
                )
                by_path = cookies_by_domain.get(cookie.domain)
                if by_path is None:
                    by_path = {}
                    cookies_by_domain[cookie.domain] = by_path
                by_name = by_path.get(cookie.path)
                if by_name is None:
                    by_name = {}
                    by_path[cookie.path] = by_name
                by_name[cookie.name] = cookie
            else:
                super().set_cookie(cookie)
            if type(cookie) is not Cookie or "is_expired" in cookie.__dict__:
                self._next_expiry = float("-inf")
            else:
                expires = cookie.expires
                if expires is not None and (
                    self._next_expiry is None or expires < self._next_expiry
                ):
                    self._next_expiry = expires

    def clear_expired_cookies(self) -> None:
        with _cookie_jar_lock(self):
            now = time.time()
            cookies_by_domain: dict[str, dict[str, dict[str, Cookie]]] = self.__dict__[
                "_cookies"
            ]
            expired: list[tuple[str, str, str]] = []
            next_expiry: float | None = None
            for domain, paths in cookies_by_domain.items():
                for path, by_name in paths.items():
                    for name, cookie in by_name.items():
                        exp = cookie.expires
                        is_custom = (
                            type(cookie) is not Cookie
                            or "is_expired" in cookie.__dict__
                        )
                        is_exp = (
                            bool(typing.cast(typing.Any, cookie).is_expired(now))
                            if is_custom
                            else (exp is not None and exp <= now)
                        )
                        if is_exp:
                            expired.append((domain, path, name))
                        elif is_custom:
                            next_expiry = float("-inf")
                        elif exp is not None and (
                            next_expiry is None or exp < next_expiry
                        ):
                            next_expiry = exp
            for domain, path, name in expired:
                super().clear(domain, path, name)
                by_path = cookies_by_domain[domain]
                if not by_path[path]:
                    del by_path[path]
                    if not by_path:
                        del cookies_by_domain[domain]
            self._next_expiry = next_expiry

    def clear(
        self,
        domain: str | None = None,
        path: str | None = None,
        name: str | None = None,
    ) -> None:
        with _cookie_jar_lock(self):
            extracting_local = self._extracting_host_local
            extracting_host: str | None = (
                getattr(extracting_local, "host", None)
                if extracting_local is not None
                else None
            )
            if extracting_host is not None and domain is not None:
                expected_host = (
                    f"[{extracting_host}]"
                    if ":" in extracting_host
                    else extracting_host
                )
                if (
                    "." not in expected_host
                    and domain.lower() == f"{expected_host}.local"
                ):
                    domain = expected_host
                elif domain.startswith(".") and not _is_valid_cookie_domain(
                    extracting_host, domain
                ):
                    return
                if (
                    extracting_local is not None
                    and getattr(extracting_local, "is_secure", None) is False
                    and path is not None
                    and name is not None
                ):
                    if name.lower().startswith(("__host-", "__secure-")):
                        return
                    cookies_by_domain: dict[str, dict[str, dict[str, Cookie]]] = (
                        self.__dict__["_cookies"]
                    )
                    existing = cookies_by_domain.get(domain, {}).get(path, {}).get(name)
                    if existing is not None and existing.secure:
                        return
            super().clear(domain, path, name)
            cookies_by_domain_after: dict[str, dict[str, dict[str, Cookie]]] = (
                self.__dict__["_cookies"]
            )
            if domain is not None and path is not None:
                by_path = cookies_by_domain_after[domain]
                if name is not None and not by_path[path]:
                    del by_path[path]
                if not by_path:
                    del cookies_by_domain_after[domain]
            if not cookies_by_domain_after:
                self._next_expiry = None


_STDLIB_COOKIE = Cookie
_STDLIB_COOKIE_INIT = Cookie.__init__
_STDLIB_COOKIEJAR_SET_COOKIE = CookieJar.set_cookie
_STDLIB_COOKIEJAR_EXTRACT_COOKIES = CookieJar.extract_cookies
_STDLIB_SPLIT_HEADER_WORDS: typing.Callable[
    [typing.Sequence[str]], list[list[tuple[str, str | None]]]
] = http.cookiejar.__dict__["split_header_words"]
_STDLIB_JOIN_HEADER_WORDS: typing.Callable[
    [typing.Sequence[typing.Sequence[tuple[str, str | None]]]], str
] = http.cookiejar.__dict__["join_header_words"]
_STRICT_COOKIE_JAR_CLS = _StrictCookieJar
_STRICT_POLICY_RETURN_OK = _StrictCookiePolicy.return_ok
_STRICT_POLICY_RETURN_OK_DOMAIN = _StrictCookiePolicy.return_ok_domain
_STRICT_POLICY_SET_OK = _StrictCookiePolicy.set_ok
_STRICT_POLICY_SET_OK_DOMAIN = _StrictCookiePolicy.set_ok_domain
_STRICT_JAR_ADD_COOKIE_HEADER = _StrictCookieJar.add_cookie_header
_STRICT_JAR_CLEAR_EXPIRED = _StrictCookieJar.clear_expired_cookies
_STRICT_JAR_EXTRACT_COOKIES = _StrictCookieJar.extract_cookies
_STRICT_JAR_COOKIE_FROM_TUPLE = _StrictCookieJar._cookie_from_cookie_tuple
_STRICT_JAR_SET_COOKIE = _StrictCookieJar.set_cookie
_STRICT_JAR_CLEAR = _StrictCookieJar.clear
_STDLIB_MAKE_COOKIES = CookieJar.make_cookies
_JAR_METHOD_OVERRIDES = frozenset(
    {
        "add_cookie_header",
        "_cookies_for_request",
        "_cookies_for_domain",
        "_cookie_attrs",
        "clear_expired_cookies",
    }
)
_JAR_EXTRACT_OVERRIDES = frozenset(
    {
        "extract_cookies",
        "make_cookies",
        "_cookies_from_attrs_set",
        "_normalized_cookie_tuples",
        "_cookie_from_cookie_tuple",
        "set_cookie",
        "clear",
    }
)
_DEFAULT_POLICY_ATTRS = frozenset(
    {
        "netscape",
        "rfc2965",
        "rfc2109_as_netscape",
        "hide_cookie2",
        "strict_domain",
        "strict_rfc2965_unverifiable",
        "strict_ns_unverifiable",
        "strict_ns_domain",
        "strict_ns_set_initial_dollar",
        "strict_ns_set_path",
        "secure_protocols",
        "_blocked_domains",
        "_allowed_domains",
        "_now",
    }
)
_COOKIE_PATH_UNSAFE_SEARCH = re.compile(r"[^A-Za-z0-9._\-/;:@&=+$,!~*'()]").search
_STDLIB_ESCAPE_PATH: typing.Callable[[str], str] = http.cookiejar.__dict__[
    "escape_path"
]
_STDLIB_HTTP2TIME: typing.Callable[[str], int | None] = http.cookiejar.__dict__[
    "http2time"
]


def _cookie_scope_for_url(url: URL | str) -> tuple[str, str, bool]:
    parsed_url = url if isinstance(url, URL) else URL(url)
    raw_host = canonical_host(parsed_url.raw_host).decode("ascii").lower()
    if not raw_host:
        domain = ""
    elif ":" in raw_host:
        domain = f"[{raw_host}]"
    else:
        domain = raw_host
    return raw_host, domain, parsed_url.scheme == "https"


_COOKIE_NAME_MATCH = re.compile(
    r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+\Z",
    re.ASCII,
).match
_COOKIE_VALUE_FORBIDDEN_SEARCH = re.compile(r"[\x00-\x1f\x7f;]").search
_COOKIE_DOMAIN_FORBIDDEN_SEARCH = re.compile(r"[\x00-\x20\x7f;]").search


def _validate_cookie_name_value(name: str, value: str) -> None:
    if type(name) is not str and not isinstance(name, str):
        raise TypeError(f"Cookie name must be str, got {type(name).__name__}.")
    if _COOKIE_NAME_MATCH(name) is None:
        raise ValueError(f"Invalid cookie name: {name!r}.")
    if type(value) is not str and not isinstance(value, str):
        raise TypeError(f"Cookie value must be str, got {type(value).__name__}.")
    if _COOKIE_VALUE_FORBIDDEN_SEARCH(value) is not None:
        raise ValueError(f"Invalid cookie value for {name!r}.")


def _make_fast_cookie(
    name: str,
    value: str,
    domain: str,
    domain_specified: bool,
    domain_initial_dot: bool,
    path: str,
    path_specified: bool,
    secure: bool,
    rest: dict[str, typing.Any],
) -> Cookie:
    if Cookie is _STDLIB_COOKIE and Cookie.__init__ is _STDLIB_COOKIE_INIT:
        cookie = object.__new__(Cookie)
        cookie.__dict__ = {
            "version": 0,
            "name": name,
            "value": value,
            "port": None,
            "port_specified": False,
            "domain": domain,
            "domain_specified": domain_specified,
            "domain_initial_dot": domain_initial_dot,
            "path": path,
            "path_specified": path_specified,
            "secure": secure,
            "expires": None,
            "discard": True,
            "comment": None,
            "comment_url": None,
            "rfc2109": False,
            "_rest": rest,
        }
        return cookie
    return Cookie(
        version=0,
        name=name,
        value=value,
        port=None,
        port_specified=False,
        domain=domain,
        domain_specified=domain_specified,
        domain_initial_dot=domain_initial_dot,
        path=path,
        path_specified=path_specified,
        secure=secure,
        expires=None,
        discard=True,
        comment=None,
        comment_url=None,
        rest=rest,
        rfc2109=False,
    )


@typing.overload
def _scope_cookies_for_url(cookies: Cookies, url: URL | str) -> Cookies: ...


@typing.overload
def _scope_cookies_for_url(
    cookies: CookieTypes | None, url: URL | str
) -> CookieTypes | None: ...


def _scope_cookies_for_url(
    cookies: CookieTypes | None, url: URL | str
) -> CookieTypes | None:
    if not cookies:
        return cookies
    items: typing.Iterable[tuple[typing.Any, typing.Any]]
    if isinstance(cookies, dict):
        items = cookies.items()
    elif isinstance(cookies, (Cookies, CookieJar)):
        source_jar = cookies.jar if isinstance(cookies, Cookies) else cookies
        with _cookie_jar_lock(source_jar):
            source_cookies = list(source_jar)
        if not any(cookie.domain == "" for cookie in source_cookies):
            return cookies
        raw_host, domain, secure = _cookie_scope_for_url(url)
        policy = getattr(source_jar, "_policy", None)
        use_strict_policy = (
            policy is None
            or type(policy) is DefaultCookiePolicy
            or isinstance(policy, _StrictCookiePolicy)
        )
        if policy is None:
            scoped = Cookies()
        elif type(policy) is DefaultCookiePolicy:
            strict_policy = _StrictCookiePolicy()
            strict_policy.__dict__.update(policy.__dict__)
            scoped = Cookies(_StrictCookieJar(policy=strict_policy))
        else:
            jar_cls = _StrictCookieJar if use_strict_policy else CookieJar
            scoped = Cookies(jar_cls(policy=policy))
        if not use_strict_policy and domain and "." not in domain:
            domain = f"{domain}.local"
        for cookie in source_cookies:
            if cookie.domain == "":
                rest = dict(getattr(cookie, "_rest", {}))
                if raw_host:
                    rest["_httpx_host"] = raw_host
                scoped.jar.set_cookie(
                    Cookie(
                        version=cookie.version,
                        name=cookie.name,
                        value=cookie.value,
                        port=cookie.port,
                        port_specified=cookie.port_specified,
                        domain=domain,
                        domain_specified=False,
                        domain_initial_dot=False,
                        path=cookie.path,
                        path_specified=cookie.path_specified,
                        secure=cookie.secure or secure,
                        expires=cookie.expires,
                        discard=cookie.discard,
                        comment=cookie.comment,
                        comment_url=cookie.comment_url,
                        rest=rest,
                        rfc2109=cookie.rfc2109,
                    )
                )
            else:
                scoped.jar.set_cookie(cookie)
        return scoped
    elif isinstance(cookies, Mapping):
        items = cookies.items()
    elif isinstance(cookies, list):
        items = (
            item
            if type(item) is tuple and len(item) == 2
            else _unpack_cookie_item(item)
            for item in cookies
        )
    else:
        return cookies

    raw_host, domain, secure = _cookie_scope_for_url(url)
    scoped = Cookies()
    if (
        type(scoped.jar) is _STRICT_COOKIE_JAR_CLS
        and _StrictCookieJar.set_cookie is _STRICT_JAR_SET_COOKIE
        and CookieJar.set_cookie is _STDLIB_COOKIEJAR_SET_COOKIE
    ):
        by_name: dict[str, Cookie] = {}
        for name, value in items:
            _validate_cookie_name_value(name, value)
            rest = (
                {"HttpOnly": "", "_httpx_host": raw_host}
                if raw_host
                else {"HttpOnly": ""}
            )
            by_name[name] = _make_fast_cookie(
                name, value, domain, False, False, "/", True, secure, rest
            )
        if by_name:
            scoped.jar.__dict__["_cookies"][domain] = {"/": by_name}
        return scoped
    for name, value in items:
        _validate_cookie_name_value(name, value)
        rest = (
            {"HttpOnly": "", "_httpx_host": raw_host} if raw_host else {"HttpOnly": ""}
        )
        scoped.jar.set_cookie(
            _make_fast_cookie(
                name, value, domain, False, False, "/", True, secure, rest
            )
        )
    return scoped


def _unpack_cookie_item(item: typing.Any) -> tuple[typing.Any, typing.Any]:
    if isinstance(item, (str, bytes, bytearray, memoryview, Mapping)) or not isinstance(
        item, Iterable
    ):
        raise TypeError(
            "Invalid cookie item. Expected a (name, value) pair, "
            f"got {type(item).__name__}."
        )
    pair = tuple(item)
    if len(pair) != 2:
        raise ValueError(
            f"Invalid cookie item. Expected a 2-tuple, got length {len(pair)}."
        )
    return pair[0], pair[1]


def _filter_domainless_cookies(cookies: Cookies) -> Cookies | None:
    source_jar = cookies.jar
    with _cookie_jar_lock(source_jar):
        source_cookies = list(source_jar)
    if not any(cookie.domain == "" for cookie in source_cookies):
        return cookies
    scoped_cookies = [cookie for cookie in source_cookies if cookie.domain != ""]
    if not scoped_cookies:
        return None
    policy = getattr(source_jar, "_policy", None)
    effective_policy = policy if policy is not None else _StrictCookiePolicy()
    jar_cls = (
        _StrictCookieJar
        if isinstance(effective_policy, _StrictCookiePolicy)
        else CookieJar
    )
    filtered = Cookies(jar_cls(policy=effective_policy))
    for cookie in scoped_cookies:
        filtered.jar.set_cookie(cookie)
    return filtered


class _CookieHeadersInfo:
    __slots__ = ("_set_cookie", "_set_cookie2")

    def __init__(self, set_cookie: list[str], set_cookie2: list[str]) -> None:
        self._set_cookie = set_cookie
        self._set_cookie2 = set_cookie2

    def get_all(self, name: str, failobj: typing.Any = None) -> typing.Any:
        lower = name.lower()
        if lower == "set-cookie":
            return self._set_cookie if self._set_cookie else failobj
        if lower == "set-cookie2":
            return self._set_cookie2 if self._set_cookie2 else failobj
        return failobj


class _FastCookieCompatResponse:
    __slots__ = ("_info",)

    def __init__(self, info: _CookieHeadersInfo) -> None:
        self._info = info

    def info(self) -> _CookieHeadersInfo:
        return self._info


class Cookies(typing.MutableMapping[str, str]):
    """
    HTTP Cookies, as a mutable mapping.
    """

    def __init__(self, cookies: CookieTypes | None = None) -> None:
        if cookies is None:
            self.jar: CookieJar = _StrictCookieJar(policy=_StrictCookiePolicy())
        elif type(cookies) is dict or (
            not isinstance(cookies, (Cookies, CookieJar))
            and isinstance(cookies, Mapping)
        ):
            self.jar = _StrictCookieJar(policy=_StrictCookiePolicy())
            if (
                type(self) is Cookies
                and type(self).set is _COOKIES_SET
                and "set" not in self.__dict__
                and type(self.jar) is _STRICT_COOKIE_JAR_CLS
                and _StrictCookieJar.set_cookie is _STRICT_JAR_SET_COOKIE
                and CookieJar.set_cookie is _STDLIB_COOKIEJAR_SET_COOKIE
            ):
                by_name: dict[str, Cookie] = {}
                for key, value in cookies.items():
                    _validate_cookie_name_value(key, value)
                    by_name[key] = _make_fast_cookie(
                        key, value, "", False, False, "/", True, False, {"HttpOnly": ""}
                    )
                if by_name:
                    self.jar.__dict__["_cookies"][""] = {"/": by_name}
            else:
                for key, value in cookies.items():
                    self.set(key, value)
        elif isinstance(cookies, Cookies):
            policy = getattr(cookies.jar, "_policy", None)
            effective_policy = policy if policy is not None else _StrictCookiePolicy()
            jar_cls = (
                _StrictCookieJar
                if isinstance(effective_policy, _StrictCookiePolicy)
                else CookieJar
            )
            self.jar = jar_cls(policy=effective_policy)
            with _cookie_jar_lock(cookies.jar):
                copied_cookies = list(cookies.jar)
            for cookie in copied_cookies:
                self.jar.set_cookie(cookie)
        elif isinstance(cookies, CookieJar):
            self.jar = cookies
        elif isinstance(cookies, list):
            self.jar = _StrictCookieJar(policy=_StrictCookiePolicy())
            if (
                type(self) is Cookies
                and type(self).set is _COOKIES_SET
                and "set" not in self.__dict__
                and type(self.jar) is _STRICT_COOKIE_JAR_CLS
                and _StrictCookieJar.set_cookie is _STRICT_JAR_SET_COOKIE
                and CookieJar.set_cookie is _STDLIB_COOKIEJAR_SET_COOKIE
            ):
                by_name = {}
                for item in cookies:
                    if type(item) is tuple and len(item) == 2:
                        key, value = item
                    else:
                        key, value = _unpack_cookie_item(item)
                    _validate_cookie_name_value(key, value)
                    by_name[key] = _make_fast_cookie(
                        key, value, "", False, False, "/", True, False, {"HttpOnly": ""}
                    )
                if by_name:
                    self.jar.__dict__["_cookies"][""] = {"/": by_name}
            else:
                for item in cookies:
                    if type(item) is tuple and len(item) == 2:
                        key, value = item
                    else:
                        key, value = _unpack_cookie_item(item)
                    self.set(key, value)
        else:
            raise TypeError(
                "Invalid type for 'cookies'. Expected Cookies, CookieJar, "
                "mapping, list of (name, value) tuples, or None, "
                f"got {type(cookies).__name__}."
            )

    def extract_cookies(self, response: Response) -> None:
        """
        Loads any cookies based on the response `Set-Cookie` headers.
        """
        urllib_response: _FastCookieCompatResponse | Cookies._CookieCompatResponse
        jar = self.jar
        jar_type = type(jar)
        headers = response.headers
        if (
            (jar_type is _StrictCookieJar or jar_type is CookieJar)
            and type(headers) is Headers
            and response._request is not None
            and (
                not headers._explicit_encoding
                or headers._encoding in _ASCII_COMPATIBLE_ENCODINGS
            )
            and "multi_items" not in headers.__dict__
            and "extract_cookies" not in jar.__dict__
            and "make_cookies" not in jar.__dict__
            and type(self)._CookieCompatResponse is _COOKIES_COMPAT_RESPONSE
            and "_CookieCompatResponse" not in self.__dict__
        ):
            raw_set_cookie: list[bytes] | None = None
            raw_set_cookie2: list[bytes] | None = None
            set_cookie_keys = _SET_COOKIE_HEADER_KEYS
            for _, key, value in headers._list:
                if key in set_cookie_keys:
                    if key == b"set-cookie":
                        if raw_set_cookie is None:
                            raw_set_cookie = [value]
                        else:
                            raw_set_cookie.append(value)
                    else:
                        if raw_set_cookie2 is None:
                            raw_set_cookie2 = [value]
                        else:
                            raw_set_cookie2.append(value)
            if raw_set_cookie is None and raw_set_cookie2 is None:
                return
            request = response.request
            if not request.url.scheme or not request.url.raw_host:
                return
            set_cookies = raw_set_cookie if raw_set_cookie is not None else []
            if (
                type(jar) is _StrictCookieJar
                and (
                    raw_set_cookie2 is None
                    or not getattr(jar.__dict__.get("_policy"), "rfc2965", False)
                )
                and self._try_extract_strict_cookies(request, jar, set_cookies)
            ):
                return
            encoding = headers.encoding
            set_cookies2 = raw_set_cookie2 if raw_set_cookie2 is not None else []
            urllib_response = _FastCookieCompatResponse(
                _CookieHeadersInfo(
                    [v.decode(encoding) for v in set_cookies],
                    [v.decode(encoding) for v in set_cookies2],
                )
            )
        else:
            request = response.request
            if not request.url.scheme or not request.url.raw_host:
                return
            urllib_response = self._CookieCompatResponse(response)

        urllib_request = self._CookieCompatRequest(request)

        jar_cls = type(self.jar)
        if (
            getattr(jar_cls, "extract_cookies", None)
            is _STDLIB_COOKIEJAR_EXTRACT_COOKIES
            and getattr(jar_cls, "make_cookies", None) is _STDLIB_MAKE_COOKIES
            and "extract_cookies" not in self.jar.__dict__
            and "make_cookies" not in self.jar.__dict__
        ):
            _extract_cookies_ordered_stdlib(
                self.jar,
                typing.cast("HTTPResponse", urllib_response),
                urllib_request,
                extract_fn=self.jar.extract_cookies,
            )
        else:
            self.jar.extract_cookies(urllib_response, urllib_request)  # type: ignore[arg-type]

    def _try_extract_strict_cookies(
        self,
        request: Request,
        jar: _StrictCookieJar,
        raw_set_cookie: list[bytes],
    ) -> bool:
        if (
            _StrictCookieJar.extract_cookies is not _STRICT_JAR_EXTRACT_COOKIES
            or _StrictCookieJar.make_cookies is not _STDLIB_MAKE_COOKIES
            or _StrictCookieJar._cookie_from_cookie_tuple
            is not _STRICT_JAR_COOKIE_FROM_TUPLE
            or _StrictCookieJar.set_cookie is not _STRICT_JAR_SET_COOKIE
            or _StrictCookieJar.clear is not _STRICT_JAR_CLEAR
            or not jar.__dict__.keys().isdisjoint(_JAR_EXTRACT_OVERRIDES)
            or type(self)._CookieCompatRequest is not _COOKIES_COMPAT_REQUEST
            or "_CookieCompatRequest" in self.__dict__
        ):
            return False

        policy = jar.__dict__.get("_policy")
        if type(policy) is not _StrictCookiePolicy:
            return False
        policy_dict = policy.__dict__
        if (
            _StrictCookiePolicy.set_ok is not _STRICT_POLICY_SET_OK
            or _StrictCookiePolicy.set_ok_domain is not _STRICT_POLICY_SET_OK_DOMAIN
            or _StrictCookiePolicy.set_ok_version
            is not DefaultCookiePolicy.set_ok_version
            or _StrictCookiePolicy.set_ok_verifiability
            is not DefaultCookiePolicy.set_ok_verifiability
            or _StrictCookiePolicy.set_ok_name is not DefaultCookiePolicy.set_ok_name
            or _StrictCookiePolicy.set_ok_path is not DefaultCookiePolicy.set_ok_path
            or _StrictCookiePolicy.set_ok_port is not DefaultCookiePolicy.set_ok_port
            or not (policy_dict.keys() <= _DEFAULT_POLICY_ATTRS)
            or not policy_dict["netscape"]
            or policy_dict["rfc2965"]
            or policy_dict["strict_domain"]
            or policy_dict["strict_ns_domain"]
            or policy_dict["strict_ns_set_initial_dollar"]
            or policy_dict["strict_ns_set_path"]
            or policy_dict["strict_ns_unverifiable"]
            or policy_dict["_blocked_domains"]
            or policy_dict["_allowed_domains"] is not None
            or policy_dict["secure_protocols"] != ("https", "wss")
        ):
            return False

        url = request.url
        if type(url) is not URL:
            return False
        ref = url._uri_reference
        scheme = ref.scheme
        raw_host_orig = ref.host
        if (
            scheme not in ("http", "https")
            or ":" in raw_host_orig
            or "%" in raw_host_orig
            or raw_host_orig[0] == "."
        ):
            return False

        raw_host = raw_host_orig.lower()
        erhn = raw_host if "." in raw_host else f"{raw_host}.local"
        is_https = scheme == "https"
        default_path: str | None = None
        now = int(time.time())

        ops: list[tuple[str, str, str] | Cookie] = []

        for raw_header in raw_set_cookie:
            try:
                header = raw_header.decode("ascii")
            except UnicodeDecodeError:
                return False

            parts = header.split(";")
            first = parts[0].strip()
            name, sep, val_raw = first.partition("=")
            name = name.strip()
            if not name:
                continue
            value: str | None = val_raw.strip() if sep else None

            domain_attr: str | None = None
            path_attr: str | None = None
            expires: int | None = None
            expires_seen = False
            max_age_seen = False
            secure = False
            secure_seen = False
            discard = False
            discard_seen = False
            rest: dict[str, typing.Any] = {}
            bad_cookie = False

            for param in parts[1:]:
                param = param.strip()
                k, asep, av = param.partition("=")
                k = k.strip()
                if not k:
                    continue
                v: str | None = av.strip() if asep else None
                lc = k.lower()
                if lc == "path":
                    if path_attr is not None:
                        continue
                    if v is None:
                        bad_cookie = True
                        break
                    if not v.startswith("/"):
                        return False
                    path_attr = v
                elif lc == "domain":
                    if domain_attr is not None:
                        continue
                    if v is None:
                        bad_cookie = True
                        break
                    if not v:
                        return False
                    domain_attr = v.lower()
                elif lc == "secure":
                    if secure_seen:
                        continue
                    if v is not None:
                        return False
                    secure = True
                    secure_seen = True
                elif lc == "discard":
                    if discard_seen:
                        continue
                    if v is not None:
                        return False
                    discard = True
                    discard_seen = True
                elif lc == "max-age":
                    if v is None or max_age_seen:
                        return False
                    try:
                        delta = int(v)
                    except ValueError:
                        bad_cookie = True
                        break
                    expires = now + delta
                    expires_seen = True
                    max_age_seen = True
                elif lc == "expires":
                    if expires_seen or max_age_seen or v is None:
                        continue
                    if '"' in v:
                        return False
                    parsed_exp = _STDLIB_HTTP2TIME(v)
                    if parsed_exp is not None:
                        expires = parsed_exp
                        expires_seen = True
                elif lc in ("version", "port", "comment", "commenturl"):
                    return False
                else:
                    rest[k] = v

            if bad_cookie:
                continue

            if path_attr is not None:
                path_specified = True
                path = (
                    _STDLIB_ESCAPE_PATH(path_attr)
                    if _COOKIE_PATH_UNSAFE_SEARCH(path_attr) is not None
                    else path_attr
                )
            else:
                path_specified = False
                if default_path is None:
                    raw_req_path = ref.path
                    if not raw_req_path:
                        default_path = "/"
                    else:
                        escaped_req_path = (
                            _STDLIB_ESCAPE_PATH(raw_req_path)
                            if _COOKIE_PATH_UNSAFE_SEARCH(raw_req_path) is not None
                            else raw_req_path
                        )
                        last_slash = escaped_req_path.rfind("/")
                        default_path = (
                            escaped_req_path[:last_slash] if last_slash > 0 else "/"
                        )
                path = default_path

            lower_name = name.lower()

            if expires is not None and expires <= now:
                if secure and not is_https:
                    continue
                if lower_name.startswith("__secure-"):
                    if not (is_https and secure):
                        continue
                elif lower_name.startswith("__host-"):
                    if not (
                        is_https and secure and domain_attr is None and path_attr == "/"
                    ):
                        continue
                if domain_attr is not None:
                    if not _is_valid_cookie_domain(raw_host, domain_attr):
                        continue
                    clear_domain = (
                        domain_attr
                        if domain_attr.startswith(".")
                        else f".{domain_attr}"
                    )
                else:
                    clear_domain = raw_host
                ops.append((clear_domain, path, name))
                continue

            if domain_attr is not None:
                domain_specified = True
                domain_initial_dot = domain_attr.startswith(".")
                domain = domain_attr if domain_initial_dot else f".{domain_attr}"
                undotted = domain[1:]
                if "." not in undotted and not erhn.endswith(".local"):
                    continue
                if not (
                    erhn.endswith((domain, f"{undotted}.local"))
                    or f".{erhn}".endswith(domain)
                ):
                    continue
                if not _is_valid_cookie_domain(raw_host, domain):
                    continue
            else:
                domain_specified = False
                domain_initial_dot = False
                domain = raw_host

            if secure and not is_https:
                continue
            if lower_name.startswith("__secure-"):
                if not (is_https and secure):
                    continue
            elif lower_name.startswith("__host-"):
                if not (
                    is_https
                    and secure
                    and not domain_specified
                    and path_specified
                    and path == "/"
                ):
                    continue

            if not domain_specified:
                rest["_httpx_host"] = raw_host

            ops.append(
                Cookie(
                    0,
                    name,
                    value,
                    None,
                    False,
                    domain,
                    domain_specified,
                    domain_initial_dot,
                    path,
                    path_specified,
                    secure,
                    expires,
                    discard if expires is not None else True,
                    None,
                    None,
                    rest,
                )
            )

        with _cookie_jar_lock(jar):
            policy_dict["_now"] = jar.__dict__["_now"] = now
            cookies_by_domain: dict[str, dict[str, dict[str, Cookie]]] = jar.__dict__[
                "_cookies"
            ]
            for op in ops:
                if isinstance(op, Cookie):
                    if not is_https and _is_blocked_by_secure_cookie(
                        cookies_by_domain, op
                    ):
                        continue
                    by_path = cookies_by_domain.get(op.domain)
                    if by_path is None:
                        cookies_by_domain[op.domain] = {op.path: {op.name: op}}
                    else:
                        by_name = by_path.get(op.path)
                        if by_name is None:
                            by_path[op.path] = {op.name: op}
                        else:
                            by_name[op.name] = op
                    exp = op.expires
                    if exp is not None and (
                        jar._next_expiry is None or exp < jar._next_expiry
                    ):
                        jar._next_expiry = exp
                else:
                    clear_domain, clear_path, clear_name = op
                    by_path = cookies_by_domain.get(clear_domain)
                    if by_path is None:
                        continue
                    by_name = by_path.get(clear_path)
                    if by_name is None:
                        continue
                    if not is_https:
                        existing = by_name.get(clear_name)
                        if existing is not None and existing.secure:
                            continue
                    if by_name.pop(clear_name, None) is not None and not by_name:
                        del by_path[clear_path]
                        if not by_path:
                            del cookies_by_domain[clear_domain]
            if not cookies_by_domain:
                jar._next_expiry = None

        return True

    def _try_set_strict_cookie_header(
        self, request: Request, jar: _StrictCookieJar
    ) -> bool:
        if (
            _StrictCookieJar.add_cookie_header is not _STRICT_JAR_ADD_COOKIE_HEADER
            or _StrictCookieJar.clear_expired_cookies is not _STRICT_JAR_CLEAR_EXPIRED
            or not jar.__dict__.keys().isdisjoint(_JAR_METHOD_OVERRIDES)
            or type(self)._CookieCompatRequest is not _COOKIES_COMPAT_REQUEST
            or "_CookieCompatRequest" in self.__dict__
        ):
            return False

        policy = jar.__dict__.get("_policy")
        if type(policy) is not _StrictCookiePolicy:
            return False
        policy_dict = policy.__dict__
        if (
            _StrictCookiePolicy.return_ok is not _STRICT_POLICY_RETURN_OK
            or _StrictCookiePolicy.return_ok_domain
            is not _STRICT_POLICY_RETURN_OK_DOMAIN
            or _StrictCookiePolicy.domain_return_ok
            is not DefaultCookiePolicy.domain_return_ok
            or _StrictCookiePolicy.path_return_ok
            is not DefaultCookiePolicy.path_return_ok
            or not (policy_dict.keys() <= _DEFAULT_POLICY_ATTRS)
            or not policy_dict["netscape"]
            or policy_dict["rfc2965"]
            or policy_dict["_blocked_domains"]
            or policy_dict["_allowed_domains"] is not None
            or (
                policy_dict["strict_ns_domain"]
                & DefaultCookiePolicy.DomainStrictNonDomain
            )
            or policy_dict["secure_protocols"] != ("https", "wss")
        ):
            return False

        url = request.url
        headers = request.headers
        if (
            type(url) is not URL
            or type(headers) is not Headers
            or "__setitem__" in headers.__dict__
            or (
                headers._explicit_encoding
                and headers._encoding not in _ASCII_COMPATIBLE_ENCODINGS
            )
        ):
            return False

        ref = url._uri_reference
        scheme = ref.scheme
        raw_host_orig = ref.host
        if scheme not in ("http", "https") or ":" in raw_host_orig:
            return False

        for _, key, _ in headers._list:
            if key == b"cookie":
                return False

        raw_host = raw_host_orig.lower()
        dot_req_host = raw_host if raw_host[0] == "." else f".{raw_host}"
        dot_erhn = dot_req_host if "." in raw_host else f".{raw_host}.local"
        is_https = scheme == "https"
        req_ip = _parse_cookie_ip(raw_host)

        raw_path = ref.path
        if not raw_path:
            req_path = "/"
        elif _COOKIE_PATH_UNSAFE_SEARCH(raw_path) is not None:
            req_path = _STDLIB_ESCAPE_PATH(raw_path)
        else:
            req_path = raw_path

        now_float = time.time()
        now = int(now_float)
        matched: list[Cookie] = []
        saw_expired = False

        with _cookie_jar_lock(jar):
            policy_dict["_now"] = jar.__dict__["_now"] = now
            cookies_by_domain: dict[str, dict[str, dict[str, Cookie]]] = jar.__dict__[
                "_cookies"
            ]
            for domain, paths in cookies_by_domain.items():
                dot_dom = domain if (not domain or domain[0] == ".") else f".{domain}"
                if not (dot_req_host.endswith(dot_dom) or dot_erhn.endswith(dot_dom)):
                    continue
                bucket_ip = (
                    _parse_cookie_ip(_normalize_cookie_host(domain)) if domain else None
                )
                for path, by_name in paths.items():
                    if not _cookie_path_matches(req_path, path):
                        continue
                    for cookie in by_name.values():
                        if (
                            type(cookie) is not Cookie
                            or "is_expired" in cookie.__dict__
                            or cookie.version != 0
                            or cookie.port is not None
                        ):
                            return False
                        if cookie.secure and not is_https:
                            continue
                        if cookie.expires is not None and cookie.expires <= now:
                            saw_expired = True
                            continue
                        cookie_domain = cookie.domain
                        if cookie_domain:
                            cookie_ip = (
                                bucket_ip
                                if cookie_domain == domain
                                else _parse_cookie_ip(
                                    _normalize_cookie_host(cookie_domain)
                                )
                            )
                            if req_ip is not None or cookie_ip is not None:
                                if req_ip != cookie_ip:
                                    continue
                            elif not cookie.domain_specified:
                                origin_host = cookie.__dict__["_rest"].get(
                                    "_httpx_host"
                                )
                                if origin_host is not None:
                                    if origin_host != raw_host:
                                        continue
                                elif cookie_domain.lower().lstrip(".") != raw_host:
                                    continue
                            else:
                                dom_l = cookie_domain.lower().lstrip(".")
                                bare = dom_l.rstrip(".")
                                if "." not in bare:
                                    if bare == "localhost" and not dom_l.endswith("."):
                                        if not _cookie_domain_matches(
                                            raw_host, cookie_domain
                                        ):
                                            continue
                                    elif raw_host != dom_l:
                                        continue
                                else:
                                    if "." not in raw_host or _is_cc_sld(bare):
                                        continue
                                    dot_cookie_dom = (
                                        cookie_domain
                                        if cookie_domain[0] == "."
                                        else f".{cookie_domain}"
                                    )
                                    if not dot_erhn.endswith(dot_cookie_dom) or not (
                                        raw_host == dom_l
                                        or raw_host.endswith(f".{dom_l}")
                                    ):
                                        continue
                        matched.append(cookie)

        if saw_expired or (
            jar._next_expiry is not None and jar._next_expiry <= now_float
        ):
            jar.clear_expired_cookies()

        if matched:
            snapshot_cookies = tuple(matched)
            if len(matched) == 1:
                c = matched[0]
                header_val = c.name if c.value is None else f"{c.name}={c.value}"
            else:
                matched.sort(key=lambda c: len(c.path), reverse=True)
                header_val = "; ".join(
                    c.name if c.value is None else f"{c.name}={c.value}"
                    for c in matched
                )
            try:
                headers._list.append((b"Cookie", b"cookie", header_val.encode("ascii")))
            except UnicodeEncodeError:
                headers["Cookie"] = header_val
            request._cookie_header_snapshot = (header_val, snapshot_cookies)

        return True

    def set_cookie_header(self, request: Request) -> None:
        """
        Sets an appropriate 'Cookie:' HTTP header on the `Request`.
        """
        if not request.url.scheme or not request.url.raw_host:
            return
        jar = self.jar
        if type(jar) is _StrictCookieJar:
            if not jar.__dict__["_cookies"]:
                return
            if self._try_set_strict_cookie_header(request, jar):
                return
            if _cookie_jar_is_empty(jar):
                return
        elif type(jar) is CookieJar and _cookie_jar_is_empty(jar):
            return

        urllib_request = self._CookieCompatRequest(request)
        if type(self.jar) is CookieJar and not isinstance(
            getattr(self.jar, "_policy", None), _StrictCookiePolicy
        ):
            with _cookie_jar_lock(self.jar):
                policy = self.jar.__dict__["_policy"]
                policy._now = self.jar.__dict__["_now"] = int(time.time())
                matched = list(_STDLIB_COOKIES_FOR_REQUEST(self.jar, urllib_request))
                attrs = _STDLIB_COOKIE_ATTRS(self.jar, matched)
                if attrs and not urllib_request.has_header("Cookie"):
                    urllib_request.add_unredirected_header("Cookie", "; ".join(attrs))
                if (
                    policy.rfc2965
                    and not policy.hide_cookie2
                    and not urllib_request.has_header("Cookie2")
                    and any(cookie.version != 1 for cookie in matched)
                ):
                    urllib_request.add_unredirected_header("Cookie2", '$Version="1"')
            self.jar.clear_expired_cookies()
            cookie_header = urllib_request._cookie_header_value
            if cookie_header is not None and matched:
                request._cookie_header_snapshot = (cookie_header, tuple(matched))
            return

        self.jar.add_cookie_header(urllib_request)
        cookie_header = urllib_request._cookie_header_value
        if cookie_header is not None and urllib_request._matched_cookies:
            request._cookie_header_snapshot = (
                cookie_header,
                tuple(urllib_request._matched_cookies),
            )

    def set(self, name: str, value: str, domain: str = "", path: str = "/") -> None:
        """
        Set a cookie value by name. May optionally include domain and path.
        """
        _validate_cookie_name_value(name, value)
        if type(domain) is not str or domain:
            domain = _normalize_cookie_domain(domain)
            if _COOKIE_DOMAIN_FORBIDDEN_SEARCH(domain) is not None:
                raise ValueError(f"Invalid cookie domain: {domain!r}.")
        if type(path) is not str or path != "/":
            if not isinstance(path, str):
                raise TypeError(f"Cookie path must be str, got {type(path).__name__}.")
            if _COOKIE_VALUE_FORBIDDEN_SEARCH(path) is not None:
                raise ValueError(f"Invalid cookie path: {path!r}.")
        cookie = _make_fast_cookie(
            name,
            value,
            domain,
            bool(domain),
            domain.startswith("."),
            path,
            bool(path),
            False,
            {"HttpOnly": ""},
        )
        self.jar.set_cookie(cookie)

    def get(  # type: ignore[override]
        self,
        name: str,
        default: str | None = None,
        domain: str | None = None,
        path: str | None = None,
    ) -> str | None:
        """
        Get a cookie by name. May optionally include domain and path
        in order to specify exactly which cookie to retrieve.
        """
        normalized_domain = None if domain is None else _normalize_cookie_domain(domain)
        if path is not None and not isinstance(path, str):
            raise TypeError(f"Cookie path must be str, got {type(path).__name__}.")
        value: str | None = None
        with _cookie_jar_lock(self.jar):
            for cookie in self.jar:
                if cookie.name == name:
                    if normalized_domain is None or cookie.domain == normalized_domain:
                        if path is None or cookie.path == path:
                            if value is not None:
                                message = f"Multiple cookies exist with name={name}"
                                raise CookieConflict(message)
                            value = "" if cookie.value is None else cookie.value

        if value is None:
            return default
        return value

    def delete(
        self,
        name: str,
        domain: str | None = None,
        path: str | None = None,
    ) -> None:
        """
        Delete a cookie by name. May optionally include domain and path
        in order to specify exactly which cookie to delete.
        """
        normalized_domain = None if domain is None else _normalize_cookie_domain(domain)
        if path is not None and not isinstance(path, str):
            raise TypeError(f"Cookie path must be str, got {type(path).__name__}.")
        with _cookie_jar_lock(self.jar):
            if normalized_domain is not None and path is not None:
                try:
                    self.jar.clear(normalized_domain, path, name)
                except KeyError:
                    pass
                return

            remove = [
                cookie
                for cookie in self.jar
                if cookie.name == name
                and (normalized_domain is None or cookie.domain == normalized_domain)
                and (path is None or cookie.path == path)
            ]

            for cookie in remove:
                try:
                    self.jar.clear(cookie.domain, cookie.path, cookie.name)
                except KeyError:
                    pass

    def clear(self, domain: str | None = None, path: str | None = None) -> None:
        """
        Delete all cookies. Optionally include a domain and path in
        order to only delete a subset of all the cookies.
        """
        args = []
        if domain is not None:
            args.append(_normalize_cookie_domain(domain))
        if path is not None:
            if not isinstance(path, str):
                raise TypeError(f"Cookie path must be str, got {type(path).__name__}.")
            if domain is None:
                raise ValueError("Cannot specify 'path' without 'domain'.")
            args.append(path)
        with _cookie_jar_lock(self.jar):
            try:
                self.jar.clear(*args)
            except KeyError:
                pass

    def update(self, cookies: CookieTypes | None = None) -> None:  # type: ignore[override]
        cookies = Cookies(cookies)
        with _cookie_jar_lock(cookies.jar):
            incoming = list(cookies.jar)
        for cookie in incoming:
            self.jar.set_cookie(cookie)

    def __setitem__(self, name: str, value: str) -> None:
        return self.set(name, value)

    def __getitem__(self, name: str) -> str:
        value = self.get(name)
        if value is None:
            raise KeyError(name)
        return value

    def __delitem__(self, name: str) -> None:
        return self.delete(name)

    def __contains__(self, name: object) -> bool:
        if not isinstance(name, str):
            return False
        if type(self.jar) in (CookieJar, _StrictCookieJar):
            with _cookie_jar_lock(self.jar):
                for domains in self.jar.__dict__["_cookies"].values():
                    for cookies in domains.values():
                        if name in cookies:
                            return True
            return False
        with _cookie_jar_lock(self.jar):
            for cookie in self.jar:
                if cookie.name == name:
                    return True
        return False

    def __len__(self) -> int:
        with _cookie_jar_lock(self.jar):
            return len(self.jar)

    def __iter__(self) -> typing.Iterator[str]:
        with _cookie_jar_lock(self.jar):
            names = [cookie.name for cookie in self.jar]
        return iter(names)

    def __bool__(self) -> bool:
        if type(self.jar) in (CookieJar, _StrictCookieJar):
            return not _cookie_jar_is_empty(self.jar)
        with _cookie_jar_lock(self.jar):
            for _ in self.jar:
                return True
        return False

    def __eq__(self, other: object) -> bool:
        if self is other:
            return True
        if isinstance(other, Cookies):
            with _cookie_jar_lock(self.jar):
                self_items = [(c.domain, c.path, c.name, c.value) for c in self.jar]
            with _cookie_jar_lock(other.jar):
                other_items = [(c.domain, c.path, c.name, c.value) for c in other.jar]
            return len(self_items) == len(other_items) and set(self_items) == set(
                other_items
            )
        if isinstance(other, Mapping):
            with _cookie_jar_lock(self.jar):
                self_cookies = list(self.jar)
            if len(self_cookies) != len(other):
                return False
            self_map: dict[str, str] = {}
            for cookie in self_cookies:
                if cookie.name in self_map:
                    return False
                self_map[cookie.name] = "" if cookie.value is None else cookie.value
            return self_map == dict(other)
        return NotImplemented

    def __repr__(self) -> str:
        with _cookie_jar_lock(self.jar):
            cookies_repr = ", ".join(
                [
                    f"<Cookie {cookie.name}={cookie.value} for {cookie.domain} />"
                    for cookie in self.jar
                ]
            )

        return f"<Cookies[{cookies_repr}]>"

    class _CookieCompatRequest(urllib.request.Request):
        """
        Wraps a `Request` instance up in a compatibility interface suitable
        for use with `CookieJar` operations.
        """

        def __init__(self, request: Request) -> None:
            self.request = request
            self._removed_headers: set[str] | None = None
            self._matched_cookies: list[Cookie] = []
            self._cookie_header_value: str | None = None
            compat_url = request.url
            if compat_url._uri_reference.userinfo:
                compat_url = compat_url.copy_with(userinfo=None)
            raw_host = compat_url._uri_reference.host
            if ":" in raw_host:
                canon_host = canonical_host(raw_host.encode("ascii")).decode("ascii")
                if canon_host != raw_host:
                    compat_url = compat_url.copy_with(host=canon_host)
                    raw_host = canon_host
            raw_host_str = raw_host.lower()
            self._httpx_raw_host = raw_host_str
            ref = compat_url._uri_reference
            if type(compat_url) is URL and ref.scheme and ref.host:
                scheme = ref.scheme
                netloc = ref.netloc
                raw_target = (
                    f"{ref.path}?{ref.query}" if ref.query is not None else ref.path
                )
                d = self.__dict__
                d["_full_url"] = f"{scheme}://{netloc}{raw_target}"
                d["_data"] = None
                d["_tunnel_host"] = None
                self.type = scheme
                self.host = urllib.parse.unquote(netloc) if "%" in netloc else netloc
                self.selector = (
                    f"/{raw_target}"
                    if raw_target and raw_target[0] != "/"
                    else raw_target
                )
                self.fragment = ref.fragment
                self.headers = {}
                self.unredirected_hdrs = {}
                self.origin_req_host = (
                    f"[{raw_host_str}]" if ":" in raw_host_str else raw_host_str
                )
                self.unverifiable = False
                if request.method:
                    self.method = request.method
            else:
                origin_req_host: str | None = (
                    (f"[{raw_host_str}]" if ":" in raw_host_str else raw_host_str)
                    if raw_host_str
                    else None
                )
                super().__init__(
                    url=str(compat_url),
                    origin_req_host=origin_req_host,
                    method=request.method,
                )

        def has_header(self, header_name: str) -> bool:
            if self.headers or self.unredirected_hdrs:
                cap_name = header_name.capitalize()
                if (
                    cap_name in self.headers
                    or header_name in self.headers
                    or cap_name in self.unredirected_hdrs
                    or header_name in self.unredirected_hdrs
                ):
                    return True
            if (
                self._removed_headers is not None
                and header_name.capitalize() in self._removed_headers
            ):
                return False
            return header_name in self.request.headers

        def get_header(
            self, header_name: str, default: typing.Any = None
        ) -> typing.Any:
            if self.headers or self.unredirected_hdrs:
                cap_name = header_name.capitalize()
                for mapping in (self.headers, self.unredirected_hdrs):
                    if cap_name in mapping:
                        return mapping[cap_name]
                    if header_name in mapping:
                        return mapping[header_name]
            if (
                self._removed_headers is not None
                and header_name.capitalize() in self._removed_headers
            ):
                return default
            return self.request.headers.get(header_name, default)

        def add_header(self, key: str, val: str) -> None:
            if self._removed_headers is not None:
                self._removed_headers.discard(key.capitalize())
            super().add_header(key, val)

        def add_unredirected_header(self, key: str, value: str) -> None:
            if self._removed_headers is not None:
                self._removed_headers.discard(key.capitalize())
            super().add_unredirected_header(key, value)
            if key == "Cookie":
                self._cookie_header_value = value
            self.request.headers[key] = value

        def remove_header(self, header_name: str) -> None:
            cap_name = header_name.capitalize()
            self.headers.pop(header_name, None)
            self.headers.pop(cap_name, None)
            self.unredirected_hdrs.pop(header_name, None)
            self.unredirected_hdrs.pop(cap_name, None)
            if self._removed_headers is None:
                self._removed_headers = set()
            self._removed_headers.add(cap_name)

        def header_items(self) -> list[tuple[str, str]]:
            removed = self._removed_headers
            hdrs = {
                k.capitalize(): v
                for k, v in self.request.headers.items()
                if removed is None or k.capitalize() not in removed
            }
            hdrs.update(self.unredirected_hdrs)
            hdrs.update(self.headers)
            return list(hdrs.items())

    class _CookieCompatResponse:
        """
        Wraps a `Request` instance up in a compatibility interface suitable
        for use with `CookieJar` operations.
        """

        def __init__(self, response: Response) -> None:
            self.response = response

        def info(self) -> email.message.Message:
            info = email.message.Message()
            for key, value in self.response.headers.multi_items():
                # Note that setting `info[key]` here is an "append" operation,
                # not a "replace" operation.
                # https://docs.python.org/3/library/email.compat32-message.html#email.message.Message.__setitem__
                info[key] = value
            return info


_COOKIES_SET = Cookies.set
_COOKIES_COMPAT_REQUEST = Cookies._CookieCompatRequest
_COOKIES_COMPAT_RESPONSE = Cookies._CookieCompatResponse
