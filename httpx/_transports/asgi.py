from __future__ import annotations

import collections.abc
import functools
import re
import typing

from .._content import (
    AsyncIteratorByteStream,
    ByteStream,
    UnattachedStream,
    _DualIteratorByteStream,
)
from .._exceptions import LocalProtocolError
from .._models import Headers, Request, Response, _shield_cancellation, _snapshot_bytes
from .._multipart import MultipartStream
from .._types import AsyncByteStream
from .base import AsyncBaseTransport
from .default import (
    _aclose_request_stream_on_error,
    _validate_outbound_method_and_headers,
)

if typing.TYPE_CHECKING:  # pragma: no cover
    import asyncio

    import trio

    Event = typing.Union[asyncio.Event, trio.Event]


_Message = typing.MutableMapping[str, typing.Any]
_Receive = typing.Callable[[], typing.Awaitable[_Message]]
_Send = typing.Callable[
    [typing.MutableMapping[str, typing.Any]], typing.Awaitable[None]
]
_ASGIApp = typing.Callable[
    [typing.MutableMapping[str, typing.Any], _Receive, _Send], typing.Awaitable[None]
]

__all__ = ["ASGITransport"]

_HEADER_NAME_TOKEN_MATCH = re.compile(rb"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+\Z").match
_HEADER_VALUE_FORBIDDEN_SEARCH = re.compile(rb"[\r\n\x00]").search


def _get_asgi_inner_aclose(
    stream: AsyncByteStream,
) -> typing.Callable[[], typing.Awaitable[typing.Any]] | None:
    async_stream: AsyncByteStream = (
        stream._async_stream if isinstance(stream, _DualIteratorByteStream) else stream
    )
    if (
        isinstance(async_stream, AsyncIteratorByteStream)
        and not async_stream._is_generator
        and async_stream._aread is None
        and isinstance(async_stream._stream, collections.abc.AsyncIterator)
    ):
        inner_aclose = getattr(async_stream._stream, "aclose", None)
        if callable(inner_aclose):
            return typing.cast(
                typing.Callable[[], typing.Awaitable[typing.Any]], inner_aclose
            )
    return None


def is_running_trio() -> bool:
    try:
        # sniffio is a dependency of trio.

        # See https://github.com/python-trio/trio/issues/2802
        import sniffio

        if sniffio.current_async_library() == "trio":
            return True
    except ImportError:  # pragma: nocover
        pass

    return False


def create_event() -> Event:
    if is_running_trio():
        import trio

        return trio.Event()

    import asyncio

    return asyncio.Event()


class ASGIResponseStream(AsyncByteStream):
    def __init__(self, body: list[bytes]) -> None:
        self._body = body

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        yield b"".join(self._body)


class ASGITransport(AsyncBaseTransport):
    """
    A custom AsyncTransport that handles sending requests directly to an ASGI app.

    ```python
    transport = httpx.ASGITransport(
        app=app,
        root_path="/submount",
        client=("1.2.3.4", 123)
    )
    client = httpx.AsyncClient(transport=transport)
    ```

    Arguments:

    * `app` - The ASGI application.
    * `raise_app_exceptions` - Boolean indicating if exceptions in the application
       should be raised. Default to `True`. Can be set to `False` for use cases
       such as testing the content of a client 500 response.
    * `root_path` - The root path on which the ASGI application should be mounted.
    * `client` - A two-tuple indicating the client IP and port of incoming requests.
    ```
    """

    def __init__(
        self,
        app: _ASGIApp,
        raise_app_exceptions: bool = True,
        root_path: str = "",
        client: tuple[str, int] = ("127.0.0.1", 123),
    ) -> None:
        if not callable(app):
            raise TypeError(
                f"ASGITransport 'app' must be callable, got {type(app).__name__}."
            )
        if not isinstance(raise_app_exceptions, bool):
            raise TypeError(
                "ASGITransport 'raise_app_exceptions' must be bool,"
                f" got {type(raise_app_exceptions).__name__}."
            )
        if not isinstance(root_path, str):
            raise TypeError(
                "ASGITransport 'root_path' must be str,"
                f" got {type(root_path).__name__}."
            )
        if (
            not isinstance(client, tuple)
            or len(client) != 2
            or not isinstance(client[0], str)
            or isinstance(client[1], bool)
            or not isinstance(client[1], int)
        ):
            raise TypeError(
                "ASGITransport 'client' must be a (host, port) tuple of (str, int)."
            )
        if not (0 <= client[1] <= 65535):
            raise ValueError(
                "ASGITransport 'client' port must be between 0 and 65535,"
                f" got {client[1]!r}."
            )
        self.app = app
        self.raise_app_exceptions = raise_app_exceptions
        self.root_path = root_path
        self.client = client

    async def handle_async_request(
        self,
        request: Request,
    ) -> Response:
        if not isinstance(request.stream, AsyncByteStream):
            raise RuntimeError(
                "Attempted to send a sync request with an ASGITransport instance."
            )

        try:
            _validate_outbound_method_and_headers(request.method, request.headers.raw)
        except LocalProtocolError:
            inner_aclose = _get_asgi_inner_aclose(request.stream)
            try:
                with _shield_cancellation():
                    await _aclose_request_stream_on_error(request.stream)
            finally:
                if inner_aclose is not None:
                    with _shield_cancellation():
                        try:
                            await inner_aclose()
                        except Exception:
                            pass
            raise

        # ASGI scope.
        port = (
            request.url.port
            if request.url.port is not None
            else {"http": 80, "https": 443}.get(request.url.scheme)
        )
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": request.method,
            "headers": [(k.lower(), v) for (k, v) in request.headers.raw],
            "scheme": request.url.scheme,
            "path": request.url.path,
            "raw_path": request.url.raw_path.split(b"?")[0],
            "query_string": request.url.query,
            "server": (request.url.raw_host.decode("ascii"), port),
            "client": self.client,
            "root_path": self.root_path,
        }

        # Request.
        request_body_chunks: typing.AsyncIterator[bytes] | None = None
        request_complete = False
        body_read = False

        # Response.
        status_code: int | None = None
        response_headers: Headers | None = None
        body_parts: list[bytes] = []
        response_started = False
        response_complete = create_event()

        # ASGI send callable.

        async def send(message: typing.MutableMapping[str, typing.Any]) -> None:
            nonlocal status_code, response_headers, response_started

            if not isinstance(message, collections.abc.Mapping):
                raise RuntimeError("ASGI application sent non-mapping message.")
            msg_type = message.get("type")
            if not isinstance(msg_type, str):
                raise RuntimeError(
                    "ASGI application sent message with missing or non-str 'type'."
                )

            if msg_type == "http.response.start":
                if response_started:
                    raise RuntimeError(
                        "ASGI application sent duplicate 'http.response.start' message."
                    )

                if "status" not in message:
                    raise RuntimeError(
                        "ASGI 'http.response.start' message is missing 'status'."
                    )
                raw_status = message["status"]
                if not isinstance(raw_status, int) or isinstance(raw_status, bool):
                    raise RuntimeError(
                        "ASGI 'http.response.start' message 'status' must be an int."
                    )
                if raw_status < 100 or raw_status > 999:
                    raise RuntimeError(
                        "ASGI 'http.response.start' message 'status' must be between"
                        " 100 and 999."
                    )
                raw_headers = message.get("headers", [])
                if raw_headers is None:
                    raw_headers = []
                if not isinstance(raw_headers, collections.abc.Iterable) or isinstance(
                    raw_headers,
                    (str, bytes, bytearray, memoryview, collections.abc.Mapping),
                ):
                    raise TypeError(
                        "ASGI 'http.response.start' message 'headers' must be an"
                        " iterable of (name, value) pairs."
                    )
                header_items = list(raw_headers)
                for item in header_items:
                    if isinstance(
                        item,
                        (str, bytes, bytearray, memoryview, collections.abc.Mapping),
                    ):
                        raise TypeError(
                            "ASGI 'http.response.start' message 'headers' must be an"
                            " iterable of (name, value) pairs."
                        )
                validated_headers = Headers(header_items)
                for raw_key, raw_val in validated_headers.raw:
                    if (
                        _HEADER_NAME_TOKEN_MATCH(raw_key) is None
                        or _HEADER_VALUE_FORBIDDEN_SEARCH(raw_val) is not None
                    ):
                        raise RuntimeError(
                            "ASGI application sent invalid header name or value in"
                            " 'http.response.start'."
                        )

                status_code = raw_status
                response_headers = validated_headers
                response_started = True

            elif msg_type == "http.response.body":
                if not response_started:
                    raise RuntimeError(
                        "ASGI application sent 'http.response.body' before"
                        " 'http.response.start'."
                    )
                if response_complete.is_set():
                    raise RuntimeError(
                        "ASGI application sent 'http.response.body' after"
                        " response was completed."
                    )
                body = message.get("body", b"")
                if type(body) is not bytes:
                    if isinstance(body, (bytes, bytearray, memoryview)):
                        body = bytes(body)
                    else:
                        raise TypeError(
                            "ASGI 'http.response.body' message 'body' must be bytes."
                        )
                more_body = message.get("more_body", False)

                if body and request.method != "HEAD":
                    body_parts.append(body)

                if not more_body:
                    response_complete.set()

        failed = False
        request_stream_exc: Exception | None = None
        try:
            try:
                body_chunks = request.stream.__aiter__()
                request_body_chunks = body_chunks
            except BaseException:
                failed = True
                raise

            async def receive() -> dict[str, typing.Any]:
                nonlocal request_complete, body_read, request_stream_exc

                if response_complete.is_set():
                    return {"type": "http.disconnect"}

                if request_complete:
                    await response_complete.wait()
                    return {"type": "http.disconnect"}

                body_read = True
                try:
                    body = await body_chunks.__anext__()
                    if type(body) is not bytes:
                        body = _snapshot_bytes(body)
                except StopAsyncIteration:
                    request_complete = True
                    return {"type": "http.request", "body": b"", "more_body": False}
                except Exception as exc:
                    request_stream_exc = exc
                    raise
                return {"type": "http.request", "body": body, "more_body": True}

            try:
                await self.app(scope, receive, send)
                if status_code is None:
                    raise RuntimeError(
                        "ASGI application returned without starting a response."
                    )
                if not response_complete.is_set():
                    raise RuntimeError(
                        "ASGI application returned without completing the response."
                    )
            except Exception as exc:
                failed = True
                if self.raise_app_exceptions or exc is request_stream_exc:
                    raise

                response_complete.set()
                if status_code is None:
                    status_code = 500
                    response_headers = None
            except BaseException:
                failed = True
                raise
        finally:
            close_calls: list[typing.Callable[[], typing.Awaitable[typing.Any]]] = []
            chunks: object = request_body_chunks
            if (
                request_body_chunks is not None
                and chunks is not request.stream
                and not getattr(request_body_chunks, "ag_running", False)
            ):
                chunks_aclose = getattr(request_body_chunks, "aclose", None)
                if chunks_aclose is not None:
                    close_calls.append(chunks_aclose)

            preserve_unconsumed = (
                not failed
                and not body_read
                and (
                    status_code in (307, 308, 401, 407)
                    or (status_code == 301 and request.method != "POST")
                    or (status_code == 302 and request.method in ("GET", "HEAD"))
                )
            )
            is_discarded_redirect_body = (
                status_code == 303
                or (status_code == 302 and request.method not in ("GET", "HEAD"))
                or (status_code == 301 and request.method == "POST")
            )
            is_custom_stream = type(request.stream) not in (
                ByteStream,
                UnattachedStream,
                MultipartStream,
                _DualIteratorByteStream,
            ) and not isinstance(request.stream, AsyncIteratorByteStream)
            closed_custom_stream = False
            if (
                failed
                or request_stream_exc is not None
                or (not body_read and not preserve_unconsumed)
            ):
                close_calls.append(
                    functools.partial(_aclose_request_stream_on_error, request.stream)
                )
                closed_custom_stream = is_custom_stream
            elif body_read and (
                chunks is request.stream
                or (is_discarded_redirect_body and is_custom_stream)
                or (
                    isinstance(request.stream, AsyncIteratorByteStream)
                    and request.stream._is_generator
                    and request.stream._is_stream_consumed
                )
            ):
                close_calls.append(request.stream.aclose)
                closed_custom_stream = chunks is request.stream or (
                    is_discarded_redirect_body and is_custom_stream
                )

            if not preserve_unconsumed:
                inner_aclose = _get_asgi_inner_aclose(request.stream)
                if inner_aclose is not None:
                    close_calls.append(inner_aclose)

            first_exc: BaseException | None = None
            for close_call in close_calls:
                try:
                    with _shield_cancellation():
                        await close_call()
                except BaseException as exc:  # pragma: no cover
                    if first_exc is None:
                        first_exc = exc
            if closed_custom_stream:
                request.stream = UnattachedStream()
            if first_exc is not None:  # pragma: no cover
                raise first_exc

        stream = ASGIResponseStream(body_parts)

        return Response(status_code, headers=response_headers, stream=stream)
