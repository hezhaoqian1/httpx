from __future__ import annotations

import collections.abc
import inspect
import re
import warnings
from json import JSONEncoder, dumps as json_dumps
from typing import (
    Any,
    AsyncGenerator,
    AsyncIterable,
    AsyncIterator,
    Awaitable,
    Callable,
    Generator,
    Iterable,
    Iterator,
    Mapping,
    cast,
)
from urllib.parse import quote_plus, urlencode

from ._exceptions import StreamClosed, StreamConsumed
from ._multipart import MultipartStream
from ._types import (
    AsyncByteStream,
    RequestContent,
    RequestData,
    RequestFiles,
    ResponseContent,
    SyncByteStream,
)
from ._utils import (
    _is_seekable_filelike,
    _is_text_mode_stream,
    peek_filelike_length,
    primitive_value_to_str,
)

__all__ = ["ByteStream"]


class ByteStream(AsyncByteStream, SyncByteStream):
    def __init__(self, stream: bytes) -> None:
        self._stream = stream

    def __iter__(self) -> Iterator[bytes]:
        yield self._stream

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self._stream


def _is_sync_iterator(obj: object) -> bool:
    return isinstance(obj, collections.abc.Iterator)


def _is_async_iterator(obj: object) -> bool:
    return isinstance(obj, collections.abc.AsyncIterator)


class IteratorByteStream(SyncByteStream):
    CHUNK_SIZE = 65_536

    def __init__(self, stream: Iterable[bytes]) -> None:
        self._stream = stream
        self._is_stream_consumed = False
        self._is_generator = inspect.isgenerator(stream)
        self._iter_gen: Generator[bytes, None, None] | None = None
        self._closed = False
        self._rewind: tuple[Callable[[int], Any], int] | None = None
        read_method = getattr(stream, "read", None)
        self._read: Callable[[int], bytes] | None = (
            read_method if callable(read_method) else None
        )
        if self._read is not None:
            tell = getattr(stream, "tell", None)
            seek = getattr(stream, "seek", None)
            if callable(seek) and callable(tell):
                try:
                    if _is_seekable_filelike(stream):
                        self._rewind = (seek, tell())
                except (OSError, ValueError):
                    pass
        self._is_one_shot = (
            self._rewind is None
            if self._read is not None
            else isinstance(stream, collections.abc.Iterator)
        )

    def __iter__(self) -> Iterator[bytes]:
        gen = self._iter()
        if not (self._is_stream_consumed and self._is_one_shot):
            self._iter_gen = gen
        return gen

    def _iter(self) -> Generator[bytes, None, None]:
        if self._is_stream_consumed:
            if self._is_one_shot:
                raise StreamConsumed()
            if self._rewind is not None:
                seek, offset = self._rewind
                seek(offset)

        self._is_stream_consumed = True
        if self._read is not None:
            # File-like interfaces should use 'read' directly.
            try:
                chunk = self._read(self.CHUNK_SIZE)
                while chunk:
                    yield chunk
                    chunk = self._read(self.CHUNK_SIZE)
            finally:
                self._iter_gen = None
        else:
            # Otherwise iterate.
            stream_iter = iter(self._stream)
            try:
                for part in stream_iter:
                    yield part
            finally:
                self._iter_gen = None
                if self._is_generator:
                    self.close()
                elif stream_iter is not self._stream and not isinstance(
                    stream_iter, SyncByteStream
                ):
                    close = getattr(stream_iter, "close", None)
                    if close is not None:
                        close()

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
            raw_stream: object = self._stream
            if inspect.isgenerator(raw_stream):
                if not raw_stream.gi_running:
                    raw_stream.close()
            elif not self._closed:
                if isinstance(raw_stream, SyncByteStream):
                    self._closed = True
                    raw_stream.close()
                elif self._read is None and _is_sync_iterator(raw_stream):
                    inner_close = getattr(raw_stream, "close", None)
                    if callable(inner_close):
                        self._closed = True
                        inner_close()


class AsyncIteratorByteStream(AsyncByteStream):
    CHUNK_SIZE = 65_536

    def __init__(self, stream: AsyncIterable[bytes]) -> None:
        self._stream = stream
        self._is_stream_consumed = False
        self._is_generator = inspect.isasyncgen(stream)
        aread_method = getattr(stream, "aread", None)
        self._aread: Callable[[int], Awaitable[bytes]] | None = (
            aread_method if callable(aread_method) else None
        )
        self._is_one_shot = self._aread is not None or isinstance(
            stream, collections.abc.AsyncIterator
        )
        self._aiter_gen: AsyncGenerator[bytes, None] | None = None
        self._closed = False

    def __aiter__(self) -> AsyncIterator[bytes]:
        gen = self._aiter()
        if not (self._is_stream_consumed and self._is_one_shot):
            self._aiter_gen = gen
        return gen

    async def _aiter(self) -> AsyncGenerator[bytes, None]:
        if self._is_stream_consumed and self._is_one_shot:
            raise StreamConsumed()

        self._is_stream_consumed = True
        if self._aread is not None:
            # File-like interfaces should use 'aread' directly.
            try:
                chunk = await self._aread(self.CHUNK_SIZE)
                while chunk:
                    yield chunk
                    chunk = await self._aread(self.CHUNK_SIZE)
            finally:
                self._aiter_gen = None
        else:
            # Otherwise iterate.
            from ._models import _aclose_stream_iter, _shield_cancellation

            stream_iter = aiter(self._stream)
            try:
                async for part in stream_iter:
                    yield part
            finally:
                self._aiter_gen = None
                if self._is_generator:
                    with _shield_cancellation():
                        await self.aclose()
                else:
                    await _aclose_stream_iter(self._stream, stream_iter)

    async def aclose(self) -> None:
        from ._models import _shield_cancellation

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
            raw_stream: object = self._stream
            if inspect.isasyncgen(raw_stream):
                if not raw_stream.ag_running:
                    with _shield_cancellation():
                        await raw_stream.aclose()
            elif not self._closed:
                if isinstance(raw_stream, AsyncByteStream):
                    self._closed = True
                    with _shield_cancellation():
                        await raw_stream.aclose()
                elif self._aread is None and _is_async_iterator(raw_stream):
                    inner_aclose = getattr(raw_stream, "aclose", None)
                    if callable(inner_aclose):
                        self._closed = True
                        with _shield_cancellation():
                            await inner_aclose()


class _DualIteratorByteStream(SyncByteStream, AsyncByteStream):
    def __init__(self, stream: Iterable[bytes]) -> None:
        self._sync_stream = IteratorByteStream(stream)
        self._async_stream = AsyncIteratorByteStream(cast(AsyncIterable[bytes], stream))

    def __iter__(self) -> Iterator[bytes]:
        if self._sync_stream._is_one_shot and self._async_stream._is_stream_consumed:
            self._sync_stream._is_stream_consumed = True
        return iter(self._sync_stream)

    def close(self) -> None:
        self._sync_stream.close()

    def __aiter__(self) -> AsyncIterator[bytes]:
        if self._async_stream._is_one_shot and self._sync_stream._is_stream_consumed:
            self._async_stream._is_stream_consumed = True
        return aiter(self._async_stream)

    async def aclose(self) -> None:
        await self._async_stream.aclose()


class UnattachedStream(AsyncByteStream, SyncByteStream):
    """
    If a request or response is serialized using pickle, then it is no longer
    attached to a stream for I/O purposes. Any stream operations should result
    in `httpx.StreamClosed`.
    """

    def __iter__(self) -> Iterator[bytes]:
        raise StreamClosed()

    async def __aiter__(self) -> AsyncIterator[bytes]:
        raise StreamClosed()
        yield b""  # pragma: no cover


def encode_content(
    content: str | bytes | Iterable[bytes] | AsyncIterable[bytes],
) -> tuple[dict[str, str], SyncByteStream | AsyncByteStream]:
    if isinstance(content, (bytes, bytearray, memoryview, str)):
        if isinstance(content, str):
            body = content.encode("utf-8")
        elif isinstance(content, (bytearray, memoryview)):
            body = bytes(content)
        else:
            body = content
        content_length = len(body)
        headers = {"Content-Length": str(content_length)} if body else {}
        return headers, ByteStream(body)

    if type(content) is ByteStream:
        headers = (
            {"Content-Length": str(len(content._stream))} if content._stream else {}
        )
        return headers, content

    if isinstance(content, (SyncByteStream, AsyncByteStream)):
        content_length_or_none = (
            peek_filelike_length(content)
            if isinstance(content, SyncByteStream)
            else None
        )
        if content_length_or_none is None:
            headers = {"Transfer-Encoding": "chunked"}
        else:
            headers = {"Content-Length": str(content_length_or_none)}
        return headers, content

    if _is_text_mode_stream(content):
        raise TypeError(
            "Expected bytes or bytes-like object, or a binary file-like object, "
            "not a text-mode stream."
        )

    if isinstance(content, Iterable) and not isinstance(content, Mapping):
        # `not isinstance(content, Mapping)` catches a case that's easy for
        # users to make in error, and would otherwise pass through here like
        # any other bytes-iterable, because mappings happen to be iterable.
        # See issue #2491.
        content_length_or_none = peek_filelike_length(content)

        if content_length_or_none is None:
            headers = {"Transfer-Encoding": "chunked"}
        else:
            headers = {"Content-Length": str(content_length_or_none)}
        if isinstance(content, AsyncIterable):
            return headers, _DualIteratorByteStream(cast(Iterable[bytes], content))
        return headers, IteratorByteStream(cast(Iterable[bytes], content))

    if isinstance(content, AsyncIterable):
        headers = {"Transfer-Encoding": "chunked"}
        return headers, AsyncIteratorByteStream(content)

    raise TypeError(f"Unexpected type for 'content', {type(content)!r}")


_URLENCODED_SAFE_FULLMATCH = re.compile(r"[A-Za-z0-9._~-]*").fullmatch


def _encode_urlencoded_value(value: Any) -> str:
    value_type = type(value)
    if value_type is str:
        return (
            value
            if _URLENCODED_SAFE_FULLMATCH(value) is not None
            else quote_plus(value)
        )
    if value is True:
        return "true"
    if value is False:
        return "false"
    if value is None:
        return ""
    if value_type is int:
        return str(value)
    str_value = str(value)
    return (
        str_value
        if _URLENCODED_SAFE_FULLMATCH(str_value) is not None
        else quote_plus(str_value)
    )


def encode_urlencoded_data(
    data: RequestData,
) -> tuple[dict[str, str], ByteStream]:
    if type(data) is dict:
        parts: list[str] = []
        safe_fullmatch = _URLENCODED_SAFE_FULLMATCH
        for key, value in data.items():
            value_type = type(value)
            if value_type is str:
                encoded_key = (
                    (key if safe_fullmatch(key) is not None else quote_plus(key))
                    if type(key) is str
                    else urlencode(((key, ""),))[:-1]
                )
                encoded_value = (
                    value if safe_fullmatch(value) is not None else quote_plus(value)
                )
                parts.append(f"{encoded_key}={encoded_value}")
            elif (
                value_type is list
                or value_type is tuple
                or isinstance(value, (list, tuple))
            ):
                seq_key: str | None = None
                for item in value:
                    if seq_key is None:
                        seq_key = (
                            (
                                key
                                if safe_fullmatch(key) is not None
                                else quote_plus(key)
                            )
                            if type(key) is str
                            else urlencode(((key, ""),))[:-1]
                        )
                    parts.append(f"{seq_key}={_encode_urlencoded_value(item)}")
            else:
                encoded_key = (
                    (key if safe_fullmatch(key) is not None else quote_plus(key))
                    if type(key) is str
                    else urlencode(((key, ""),))[:-1]
                )
                if value_type is int:
                    parts.append(f"{encoded_key}={value}")
                elif value is True:
                    parts.append(f"{encoded_key}=true")
                elif value is False:
                    parts.append(f"{encoded_key}=false")
                elif value is None:
                    parts.append(f"{encoded_key}=")
                else:
                    parts.append(f"{encoded_key}={_encode_urlencoded_value(value)}")
        body = "&".join(parts).encode("ascii")
        return {
            "Content-Length": str(len(body)),
            "Content-Type": "application/x-www-form-urlencoded",
        }, ByteStream(body)

    plain_data = []
    for key, value in data.items():
        if isinstance(value, (list, tuple)):
            plain_data.extend([(key, primitive_value_to_str(item)) for item in value])
        else:
            plain_data.append((key, primitive_value_to_str(value)))
    body = urlencode(plain_data, doseq=True).encode("utf-8")
    content_length = str(len(body))
    content_type = "application/x-www-form-urlencoded"
    headers = {"Content-Length": content_length, "Content-Type": content_type}
    return headers, ByteStream(body)


def encode_multipart_data(
    data: RequestData, files: RequestFiles, boundary: bytes | None
) -> tuple[dict[str, str], MultipartStream]:
    multipart = MultipartStream(data=data, files=files, boundary=boundary)
    headers = multipart.get_headers()
    return headers, multipart


def encode_text(text: str) -> tuple[dict[str, str], ByteStream]:
    if not isinstance(text, str):
        raise TypeError(f"Expected str for 'text', got {type(text).__name__}.")
    body = text.encode("utf-8")
    content_length = str(len(body))
    content_type = "text/plain; charset=utf-8"
    headers = {"Content-Length": content_length, "Content-Type": content_type}
    return headers, ByteStream(body)


def encode_html(html: str) -> tuple[dict[str, str], ByteStream]:
    if not isinstance(html, str):
        raise TypeError(f"Expected str for 'html', got {type(html).__name__}.")
    body = html.encode("utf-8")
    content_length = str(len(body))
    content_type = "text/html; charset=utf-8"
    headers = {"Content-Length": content_length, "Content-Type": content_type}
    return headers, ByteStream(body)


_DEFAULT_JSON_DUMPS = json_dumps
_COMPACT_JSON_ENCODE = JSONEncoder(
    ensure_ascii=False, separators=(",", ":"), allow_nan=False
).encode


def encode_json(json: Any) -> tuple[dict[str, str], ByteStream]:
    encoded = (
        _COMPACT_JSON_ENCODE(json)
        if json_dumps is _DEFAULT_JSON_DUMPS
        else json_dumps(
            json, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        )
    )
    body = encoded.encode("utf-8")
    content_length = str(len(body))
    content_type = "application/json"
    headers = {"Content-Length": content_length, "Content-Type": content_type}
    return headers, ByteStream(body)


def encode_request(
    content: RequestContent | None = None,
    data: RequestData | None = None,
    files: RequestFiles | None = None,
    json: Any | None = None,
    boundary: bytes | None = None,
) -> tuple[dict[str, str], SyncByteStream | AsyncByteStream]:
    """
    Handles encoding the given `content`, `data`, `files`, and `json`,
    returning a two-tuple of (<headers>, <stream>).
    """
    if data is not None and not isinstance(data, Mapping):
        # We prefer to separate `content=<bytes|str|byte iterator|bytes aiterator>`
        # for raw request content, and `data=<form data>` for url encoded or
        # multipart form content.
        #
        # However for compat with requests, we *do* still support
        # `data=<bytes...>` usages. We deal with that case here, treating it
        # as if `content=<...>` had been supplied instead.
        message = "Use 'content=<...>' to upload raw bytes/text content."
        warnings.warn(message, DeprecationWarning, stacklevel=2)
        return encode_content(data)

    if content is not None:
        return encode_content(content)
    elif files:
        return encode_multipart_data(data or {}, files, boundary)
    elif data:
        return encode_urlencoded_data(data)
    elif json is not None:
        return encode_json(json)

    return {}, ByteStream(b"")


def encode_response(
    content: ResponseContent | None = None,
    text: str | None = None,
    html: str | None = None,
    json: Any | None = None,
) -> tuple[dict[str, str], SyncByteStream | AsyncByteStream]:
    """
    Handles encoding the given `content`, returning a two-tuple of
    (<headers>, <stream>).
    """
    if content is not None:
        return encode_content(content)
    elif text is not None:
        return encode_text(text)
    elif html is not None:
        return encode_html(html)
    elif json is not None:
        return encode_json(json)

    return {}, ByteStream(b"")
