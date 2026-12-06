from __future__ import annotations

import collections
import io
import itertools
import re
import sys
import typing
import urllib.parse
from collections.abc import Iterable, Mapping

from .._content import ByteStream, IteratorByteStream, _DualIteratorByteStream
from .._exceptions import LocalProtocolError
from .._models import Request, Response, _snapshot_bytes
from .._types import SyncByteStream
from .base import BaseTransport
from .default import (
    _close_request_stream_on_error,
    _validate_outbound_method_and_headers,
)

if typing.TYPE_CHECKING:
    from _typeshed import OptExcInfo  # pragma: no cover
    from _typeshed.wsgi import WSGIApplication  # pragma: no cover


__all__ = ["WSGITransport"]

_HEADER_NAME_TOKEN_MATCH = re.compile(rb"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+\Z").match
_HEADER_VALUE_FORBIDDEN_SEARCH = re.compile(rb"[\r\n\x00]").search
_WSGI_STATUS_LINE_MATCH = re.compile(
    r"\A[1-9][0-9]{2}(?: [\t \x21-\x7e\x80-\xff]*)?\Z"
).match


def _get_wsgi_inner_close(
    stream: SyncByteStream,
) -> typing.Callable[[], typing.Any] | None:
    sync_stream: SyncByteStream = (
        stream._sync_stream if isinstance(stream, _DualIteratorByteStream) else stream
    )
    if (
        isinstance(sync_stream, IteratorByteStream)
        and not sync_stream._is_generator
        and sync_stream._read is None
        and isinstance(sync_stream._stream, collections.abc.Iterator)
    ):
        inner_close = getattr(sync_stream._stream, "close", None)
        if callable(inner_close):
            return typing.cast(typing.Callable[[], typing.Any], inner_close)
    return None


def _skip_leading_empty_chunks(
    body: typing.Iterable[bytes],
) -> typing.Iterable[bytes]:
    body = iter(body)
    for chunk in body:
        if type(chunk) is not bytes:
            chunk = _snapshot_bytes(chunk)
        if chunk:
            return itertools.chain([chunk], body)
    return []


def _parse_wsgi_status(status: object) -> int:
    if not isinstance(status, str):
        raise RuntimeError(
            "WSGI application passed a non-str 'status' to 'start_response'."
        )
    if _WSGI_STATUS_LINE_MATCH(status) is None:
        raise ValueError(f"Invalid WSGI status line: {status!r}")
    return int(status[:3])


def _parse_wsgi_response_headers(
    response_headers: object,
) -> list[tuple[bytes, bytes]]:
    if type(response_headers) is list:
        items: typing.Iterable[typing.Any] = response_headers
    elif (
        response_headers is None
        or isinstance(response_headers, (str, bytes, bytearray, memoryview, Mapping))
        or not isinstance(response_headers, Iterable)
    ):
        raise RuntimeError(
            "WSGI application passed invalid 'response_headers' to 'start_response'."
        )
    else:
        items = response_headers
    headers: list[tuple[bytes, bytes]] = []
    append = headers.append
    for item in items:
        if isinstance(item, tuple):
            if len(item) != 2:
                raise RuntimeError(
                    "WSGI application passed invalid header item in 'response_headers'."
                )
            key, value = item
        elif isinstance(
            item, (str, bytes, bytearray, memoryview, Mapping)
        ) or not isinstance(item, Iterable):
            raise RuntimeError(
                "WSGI application passed invalid header item in 'response_headers'."
            )
        else:
            pair = list(item)
            if len(pair) != 2:
                raise RuntimeError(
                    "WSGI application passed invalid header item in 'response_headers'."
                )
            key, value = pair
        if not isinstance(key, str) or not isinstance(value, str):
            raise RuntimeError(
                "WSGI application passed non-str header name or value in"
                " 'response_headers'."
            )
        encoded_key = key.encode("latin-1")
        encoded_value = value.encode("latin-1")
        if (
            _HEADER_NAME_TOKEN_MATCH(encoded_key) is None
            or _HEADER_VALUE_FORBIDDEN_SEARCH(encoded_value) is not None
        ):
            raise RuntimeError(
                "WSGI application passed invalid header name or value in"
                " 'response_headers'."
            )
        append((encoded_key, encoded_value))
    return headers


class WSGIByteStream(SyncByteStream):
    def __init__(
        self,
        result: typing.Iterable[bytes],
        *,
        raise_app_exceptions: bool = True,
        written_chunks: typing.Iterable[bytes] = (),
    ) -> None:
        self._raise_app_exceptions = raise_app_exceptions
        self._close = getattr(result, "close", None)
        self._iterator_close: typing.Callable[[], typing.Any] | None = None
        try:
            self._written_chunks: collections.deque[bytes] = (
                written_chunks
                if isinstance(written_chunks, collections.deque)
                else collections.deque(
                    chunk if type(chunk) is bytes else _snapshot_bytes(chunk)
                    for chunk in written_chunks
                )
            )
            iterator = iter(result)
            if iterator is not result:
                self._iterator_close = getattr(iterator, "close", None)
            self._result = _skip_leading_empty_chunks(iterator)
        except BaseException:
            self.close()
            raise

    def __iter__(self) -> typing.Iterator[bytes]:
        try:
            while self._written_chunks:
                yield self._written_chunks.popleft()
            for part in self._result:
                while self._written_chunks:
                    yield self._written_chunks.popleft()
                if type(part) is not bytes:
                    part = _snapshot_bytes(part)
                yield part
            while self._written_chunks:
                yield self._written_chunks.popleft()
        except Exception:
            if self._raise_app_exceptions:
                raise
        finally:
            self.close()

    def close(self) -> None:
        first_exc: BaseException | None = None
        for attr in ("_iterator_close", "_close"):
            close = getattr(self, attr)
            if close is not None:
                setattr(self, attr, None)
                try:
                    close()
                except BaseException as exc:  # pragma: no cover
                    if first_exc is None:
                        first_exc = exc
        if first_exc is not None:  # pragma: no cover
            raise first_exc


class WSGITransport(BaseTransport):
    """
    A custom transport that handles sending requests directly to an WSGI app.
    The simplest way to use this functionality is to use the `app` argument.

    ```
    client = httpx.Client(app=app)
    ```

    Alternatively, you can setup the transport instance explicitly.
    This allows you to include any additional configuration arguments specific
    to the WSGITransport class:

    ```
    transport = httpx.WSGITransport(
        app=app,
        script_name="/submount",
        remote_addr="1.2.3.4"
    )
    client = httpx.Client(transport=transport)
    ```

    Arguments:

    * `app` - The WSGI application.
    * `raise_app_exceptions` - Boolean indicating if exceptions in the application
       should be raised. Default to `True`. Can be set to `False` for use cases
       such as testing the content of a client 500 response.
    * `script_name` - The root path on which the WSGI application should be mounted.
    * `remote_addr` - A string indicating the client IP of incoming requests.
    ```
    """

    def __init__(
        self,
        app: WSGIApplication,
        raise_app_exceptions: bool = True,
        script_name: str = "",
        remote_addr: str = "127.0.0.1",
        wsgi_errors: typing.TextIO | None = None,
    ) -> None:
        if not callable(app):
            raise TypeError(
                f"WSGITransport 'app' must be callable, got {type(app).__name__}."
            )
        if not isinstance(raise_app_exceptions, bool):
            raise TypeError(
                "WSGITransport 'raise_app_exceptions' must be bool,"
                f" got {type(raise_app_exceptions).__name__}."
            )
        if not isinstance(script_name, str):
            raise TypeError(
                "WSGITransport 'script_name' must be str,"
                f" got {type(script_name).__name__}."
            )
        if not isinstance(remote_addr, str):
            raise TypeError(
                "WSGITransport 'remote_addr' must be str,"
                f" got {type(remote_addr).__name__}."
            )
        self.app = app
        self.raise_app_exceptions = raise_app_exceptions
        self.script_name = script_name
        self.remote_addr = remote_addr
        self.wsgi_errors = wsgi_errors

    def handle_request(self, request: Request) -> Response:
        if not isinstance(request.stream, SyncByteStream):
            raise RuntimeError(
                "Attempted to send an async request with a WSGITransport instance."
            )

        try:
            _validate_outbound_method_and_headers(request.method, request.headers.raw)
        except LocalProtocolError:
            inner_close = _get_wsgi_inner_close(request.stream)
            try:
                _close_request_stream_on_error(request.stream)
            finally:
                if inner_close is not None:
                    try:
                        inner_close()
                    except Exception:
                        pass
            raise

        inner_close = _get_wsgi_inner_close(request.stream)
        read_failed = False
        try:
            request.read()
        except BaseException:
            read_failed = True
            raise
        finally:
            if inner_close is not None:
                if read_failed:
                    try:
                        inner_close()
                    except Exception:
                        pass
                else:
                    inner_close()
        wsgi_input = io.BytesIO(request.content)

        port = (
            str(request.url.port)
            if request.url.port is not None
            else {"http": "80", "https": "443"}.get(request.url.scheme, "80")
        )
        environ: dict[str, typing.Any] = {
            "wsgi.version": (1, 0),
            "wsgi.url_scheme": request.url.scheme,
            "wsgi.input": wsgi_input,
            "wsgi.errors": self.wsgi_errors or sys.stderr,
            "wsgi.multithread": True,
            "wsgi.multiprocess": False,
            "wsgi.run_once": False,
            "REQUEST_METHOD": request.method,
            "SCRIPT_NAME": self.script_name,
            "PATH_INFO": urllib.parse.unquote_to_bytes(
                request.url.raw_path.partition(b"?")[0]
            ).decode("latin-1"),
            "QUERY_STRING": request.url.query.decode("ascii"),
            "SERVER_NAME": request.url.raw_host.decode("ascii"),
            "SERVER_PORT": port,
            "SERVER_PROTOCOL": "HTTP/1.1",
            "REMOTE_ADDR": self.remote_addr,
        }
        transfer_encodings: list[str] | None = None
        literal_transfer_encodings: list[str] | None = None
        for header_key, header_value in request.headers.raw:
            lower_key = header_key.lower()
            value = header_value.decode("latin-1")
            if lower_key == b"content-type":
                environ["CONTENT_TYPE"] = value
            elif lower_key == b"content-length":
                environ["CONTENT_LENGTH"] = value
            elif lower_key == b"transfer-encoding":
                if transfer_encodings is None:
                    transfer_encodings = [value]
                else:
                    transfer_encodings.append(value)
            else:
                key = "HTTP_" + header_key.decode("latin-1").upper().replace("-", "_")
                if key == "HTTP_TRANSFER_ENCODING":
                    if literal_transfer_encodings is None:
                        literal_transfer_encodings = [value]
                    else:
                        literal_transfer_encodings.append(value)
                elif key in environ:
                    separator = "; " if key == "HTTP_COOKIE" else ", "
                    environ[key] = f"{environ[key]}{separator}{value}"
                else:
                    environ[key] = value

        stripped_chunked = False
        if transfer_encodings is not None or literal_transfer_encodings is not None:
            remaining_transfer_encodings: list[str] = []
            if transfer_encodings is not None:
                codings = [
                    part.strip()
                    for raw in transfer_encodings
                    for part in raw.split(",")
                    if part.strip()
                ]
                while codings and codings[-1].lower() == "chunked":
                    codings.pop()
                    stripped_chunked = True
                if codings:
                    remaining_transfer_encodings.append(", ".join(codings))

            if literal_transfer_encodings is not None:
                remaining_transfer_encodings.extend(literal_transfer_encodings)
            if remaining_transfer_encodings:
                environ["HTTP_TRANSFER_ENCODING"] = ", ".join(
                    remaining_transfer_encodings
                )

        if "CONTENT_LENGTH" not in environ and (stripped_chunked or request.content):
            environ["CONTENT_LENGTH"] = str(len(request.content))

        seen_status: str | None = None
        seen_response_headers: list[tuple[str, str]] | None = None
        seen_exc_info: OptExcInfo | None = None
        written_chunks: collections.deque[bytes] = collections.deque()
        start_response_called = False
        headers_sent = False

        def write(data: bytes) -> None:
            nonlocal headers_sent
            chunk = data if type(data) is bytes else _snapshot_bytes(data)
            headers_sent = True
            if chunk:
                written_chunks.append(chunk)

        def start_response(
            status: str,
            response_headers: list[tuple[str, str]],
            exc_info: OptExcInfo | None = None,
        ) -> typing.Callable[[bytes], typing.Any]:
            nonlocal seen_status, seen_response_headers, seen_exc_info
            nonlocal start_response_called
            if exc_info is not None and exc_info[1] is not None:
                if headers_sent:
                    raise exc_info[1].with_traceback(exc_info[2])
            elif start_response_called:
                raise RuntimeError(
                    "WSGI application called 'start_response' more than once"
                    " without 'exc_info'."
                )
            seen_status = status
            seen_response_headers = response_headers
            seen_exc_info = exc_info
            start_response_called = True
            return write

        try:
            result = self.app(environ, start_response)
            stream = WSGIByteStream(
                result,
                raise_app_exceptions=self.raise_app_exceptions,
                written_chunks=written_chunks,
            )
        except Exception:
            if self.raise_app_exceptions:
                raise
            return Response(500)

        try:
            if not start_response_called:
                raise RuntimeError(
                    "WSGI application returned without calling 'start_response'."
                )
            if (
                seen_exc_info
                and seen_exc_info[1] is not None
                and self.raise_app_exceptions
            ):
                raise seen_exc_info[1].with_traceback(seen_exc_info[2])

            status_code = _parse_wsgi_status(seen_status)
            headers = _parse_wsgi_response_headers(seen_response_headers)

            if request.method == "HEAD":
                stream.close()
                return Response(status_code, headers=headers, stream=ByteStream(b""))

            headers_sent = True
            return Response(status_code, headers=headers, stream=stream)
        except BaseException as exc:
            stream.close()
            if isinstance(exc, Exception) and not self.raise_app_exceptions:
                return Response(500)
            raise
