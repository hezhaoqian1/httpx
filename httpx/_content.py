from __future__ import annotations

import inspect
import io
import warnings
from json import dumps as json_dumps
from typing import (
    TYPE_CHECKING,
    Any,
    AsyncGenerator,
    AsyncIterable,
    AsyncIterator,
    Callable,
    Generator,
    Iterable,
    Iterator,
    Mapping,
    cast,
)
from urllib.parse import urlencode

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
from ._utils import peek_filelike_length, primitive_value_to_str

if TYPE_CHECKING:  # pragma: no cover
    import anyio

__all__ = ["ByteStream"]

_SHIELDED_CLOSE_TIMEOUT = 5.0
_anyio: Any = None


def _shield_cancellation() -> anyio.CancelScope:
    global _anyio
    if _anyio is None:
        import anyio as anyio_mod

        _anyio = anyio_mod
    scope: anyio.CancelScope = _anyio.move_on_after(
        _SHIELDED_CLOSE_TIMEOUT, shield=True
    )
    return scope


async def _aclose_stream_iter(
    iterable: AsyncIterable[Any],
    iterator: AsyncIterator[Any],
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


class ByteStream(AsyncByteStream, SyncByteStream):
    def __init__(self, stream: bytes) -> None:
        self._stream = stream

    def __iter__(self) -> Iterator[bytes]:
        yield self._stream

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self._stream


class IteratorByteStream(SyncByteStream):
    CHUNK_SIZE = 65_536

    def __init__(self, stream: Iterable[bytes]) -> None:
        self._stream = stream
        self._is_stream_consumed = False
        self._is_generator = inspect.isgenerator(stream)
        self._iter_gen: Generator[bytes, None, None] | None = None
        self._closed = False
        self._rewind: tuple[Callable[[int], Any], int] | None = None
        if hasattr(stream, "read"):
            seekable = getattr(stream, "seekable", None)
            tell = getattr(stream, "tell", None)
            seek = getattr(stream, "seek", None)
            if callable(seek) and callable(tell):
                try:
                    if seekable is None or seekable():
                        self._rewind = (seek, tell())
                except (OSError, ValueError):
                    pass

    def __iter__(self) -> Iterator[bytes]:
        gen = self._iter()
        if not (
            self._is_stream_consumed
            and (
                self._is_generator
                or (hasattr(self._stream, "read") and self._rewind is None)
            )
        ):
            self._iter_gen = gen
        return gen

    def _iter(self) -> Generator[bytes, None, None]:
        if self._is_stream_consumed:
            if self._is_generator:
                raise StreamConsumed()
            if hasattr(self._stream, "read"):
                if self._rewind is None:
                    raise StreamConsumed()
                seek, offset = self._rewind
                seek(offset)

        self._is_stream_consumed = True
        if hasattr(self._stream, "read"):
            # File-like interfaces should use 'read' directly.
            try:
                chunk = self._stream.read(self.CHUNK_SIZE)
                while chunk:
                    yield chunk
                    chunk = self._stream.read(self.CHUNK_SIZE)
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
            if inspect.isgenerator(self._stream) and not self._stream.gi_running:
                self._stream.close()
            elif isinstance(self._stream, SyncByteStream) and not self._closed:
                self._closed = True
                self._stream.close()


class AsyncIteratorByteStream(AsyncByteStream):
    CHUNK_SIZE = 65_536

    def __init__(self, stream: AsyncIterable[bytes]) -> None:
        self._stream = stream
        self._is_stream_consumed = False
        self._is_generator = inspect.isasyncgen(stream)
        self._aiter_gen: AsyncGenerator[bytes, None] | None = None
        self._closed = False

    def __aiter__(self) -> AsyncIterator[bytes]:
        gen = self._aiter()
        if not (
            self._is_stream_consumed
            and (self._is_generator or hasattr(self._stream, "aread"))
        ):
            self._aiter_gen = gen
        return gen

    async def _aiter(self) -> AsyncGenerator[bytes, None]:
        if self._is_stream_consumed and (
            self._is_generator or hasattr(self._stream, "aread")
        ):
            raise StreamConsumed()

        self._is_stream_consumed = True
        if hasattr(self._stream, "aread"):
            # File-like interfaces should use 'aread' directly.
            try:
                chunk = await self._stream.aread(self.CHUNK_SIZE)
                while chunk:
                    yield chunk
                    chunk = await self._stream.aread(self.CHUNK_SIZE)
            finally:
                self._aiter_gen = None
        else:
            # Otherwise iterate.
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
            if inspect.isasyncgen(self._stream) and not self._stream.ag_running:
                with _shield_cancellation():
                    await self._stream.aclose()
            elif isinstance(self._stream, AsyncByteStream) and not self._closed:
                self._closed = True
                with _shield_cancellation():
                    await self._stream.aclose()


class _DualIteratorByteStream(SyncByteStream, AsyncByteStream):
    def __init__(self, stream: Iterable[bytes]) -> None:
        self._sync_stream = IteratorByteStream(stream)
        self._async_stream = AsyncIteratorByteStream(cast(AsyncIterable[bytes], stream))

    def __iter__(self) -> Iterator[bytes]:
        return iter(self._sync_stream)

    def close(self) -> None:
        self._sync_stream.close()

    def __aiter__(self) -> AsyncIterator[bytes]:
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

    if isinstance(content, io.TextIOBase) or isinstance(
        getattr(content, "file", None), io.TextIOBase
    ):
        raise TypeError(
            "Expected bytes or bytes-like object, or a binary file-like object, "
            "not a text-mode stream."
        )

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

    if isinstance(content, Iterable) and not isinstance(content, dict):
        # `not isinstance(content, dict)` is a bit oddly specific, but it
        # catches a case that's easy for users to make in error, and would
        # otherwise pass through here, like any other bytes-iterable,
        # because `dict` happens to be iterable. See issue #2491.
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


def encode_urlencoded_data(
    data: RequestData,
) -> tuple[dict[str, str], ByteStream]:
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
    body = text.encode("utf-8")
    content_length = str(len(body))
    content_type = "text/plain; charset=utf-8"
    headers = {"Content-Length": content_length, "Content-Type": content_type}
    return headers, ByteStream(body)


def encode_html(html: str) -> tuple[dict[str, str], ByteStream]:
    body = html.encode("utf-8")
    content_length = str(len(body))
    content_type = "text/html; charset=utf-8"
    headers = {"Content-Length": content_length, "Content-Type": content_type}
    return headers, ByteStream(body)


def encode_json(json: Any) -> tuple[dict[str, str], ByteStream]:
    body = json_dumps(
        json, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")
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
