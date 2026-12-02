from __future__ import annotations

import asyncio
import collections
import ipaddress
import math
import select
import socket
import ssl
import sys
import typing

import httpcore

SOCKET_OPTION = typing.Union[
    typing.Tuple[int, int, int],
    typing.Tuple[int, int, typing.Union[bytes, bytearray]],
    typing.Tuple[int, int, None, int],
]

_READ_HIGH_WATER: int = 2 * 1024 * 1024
_READ_LOW_WATER: int = 512 * 1024

_T = typing.TypeVar("_T")


def _wake_waiter(waiter: asyncio.Future[bool] | None, result: bool) -> None:
    if waiter is not None and not waiter.done():
        waiter.set_result(result)


def _normalize_timeout(timeout: float | None) -> float | None:
    if timeout is None:
        return None
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise TypeError(f"Invalid timeout value: {timeout!r}")
    if isinstance(timeout, float):
        if math.isnan(timeout):
            raise ValueError("Timeout must not be NaN.")
        if math.isinf(timeout):
            return None if timeout > 0 else timeout
        return timeout
    try:
        return float(timeout)
    except OverflowError:
        return None if timeout > 0 else float("-inf")


def _has_pending_write(transport: asyncio.Transport) -> bool:
    try:
        return transport.get_write_buffer_size() > 0
    except (NotImplementedError, AttributeError):
        return False


def _abort_transport(transport: asyncio.Transport) -> None:
    try:
        transport.abort()
    except NotImplementedError:
        if not transport.is_closing():
            transport.close()


async def _await_with_timeout(
    coro: typing.Coroutine[typing.Any, typing.Any, _T],
    timeout: float | None,
    loop: asyncio.AbstractEventLoop,
    on_cancel_cleanup: typing.Callable[[_T], None] | None = None,
) -> _T:
    if timeout is None:
        return await coro
    try:
        timeout = _normalize_timeout(timeout)
        if timeout is not None and timeout <= 0:
            raise TimeoutError()
    except BaseException:
        coro.close()
        raise
    if timeout is None:
        return await coro

    task = loop.create_task(coro)
    timed_out = False

    def _on_timeout() -> None:
        nonlocal timed_out
        if not task.done():
            timed_out = True
            task.cancel()

    timer = loop.call_later(timeout, _on_timeout)
    try:
        return await task
    except asyncio.CancelledError:
        cleaned = False

        def _cleanup_done(t: asyncio.Task[_T]) -> None:
            nonlocal cleaned
            if (
                not cleaned
                and on_cancel_cleanup is not None
                and not t.cancelled()
                and t.exception() is None
            ):
                cleaned = True
                on_cancel_cleanup(t.result())

        if not task.done():
            if on_cancel_cleanup is not None:
                task.add_done_callback(_cleanup_done)
            task.cancel()
            try:
                await task
            except BaseException:
                pass
            if task.done():
                _cleanup_done(task)
        else:
            _cleanup_done(task)
        cur = asyncio.current_task()
        external_cancel = (
            cur is not None and hasattr(cur, "cancelling") and cur.cancelling() > 0
        )
        if timed_out and not external_cancel:
            raise TimeoutError() from None
        raise
    finally:
        timer.cancel()


def _socket_is_readable(sock: typing.Any) -> bool:
    if sock is None:
        return False
    try:
        sock_fd = sock.fileno()
        if sock_fd < 0:
            raise ValueError("Invalid socket file descriptor.")
        poll_factory = (
            getattr(select, "poll", None) if sys.platform != "win32" else None
        )
        if poll_factory is not None:
            poller = poll_factory()
            poller.register(sock_fd, getattr(select, "POLLIN", 1))
            return bool(poller.poll(0))
        readable, _, _ = select.select([sock_fd], [], [], 0.0)
        return bool(readable)
    except (OSError, ValueError):
        return True


class _AsyncIOProtocol(asyncio.Protocol):
    __slots__ = (
        "transport",
        "chunks",
        "buffered_bytes",
        "reading_paused",
        "writing_paused",
        "eof",
        "is_tls",
        "closed",
        "closed_locally",
        "error",
        "read_waiter",
        "write_waiter",
    )

    def __init__(self) -> None:
        self.transport: asyncio.Transport | None = None
        self.chunks: collections.deque[bytes] = collections.deque()
        self.buffered_bytes: int = 0
        self.reading_paused: bool = False
        self.writing_paused: bool = False
        self.eof: bool = False
        self.is_tls: bool = False
        self.closed: bool = False
        self.closed_locally: bool = False
        self.error: BaseException | None = None
        self.read_waiter: asyncio.Future[bool] | None = None
        self.write_waiter: asyncio.Future[bool] | None = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        assert isinstance(transport, asyncio.Transport)
        self.transport = transport

    def data_received(self, data: bytes) -> None:
        if not data or self.closed:
            return
        self.chunks.append(data)
        self.buffered_bytes += len(data)
        if (
            not self.reading_paused
            and self.buffered_bytes >= _READ_HIGH_WATER
            and self.transport is not None
        ):
            self.reading_paused = True
            self.transport.pause_reading()
        _wake_waiter(self.read_waiter, True)

    def eof_received(self) -> bool:
        self.eof = True
        _wake_waiter(self.read_waiter, True)
        return (
            not self.is_tls
            and self.transport is not None
            and self.transport.get_extra_info("ssl_object") is None
        )

    def pause_writing(self) -> None:
        self.writing_paused = True

    def resume_writing(self) -> None:
        self.writing_paused = False
        _wake_waiter(self.write_waiter, True)

    def connection_lost(self, exc: BaseException | None) -> None:
        if exc is not None and self.error is None:
            self.error = exc
        self.eof = True
        self.closed = True
        self.writing_paused = False
        _wake_waiter(self.read_waiter, True)
        _wake_waiter(self.write_waiter, True)


class _AsyncIOStream(httpcore.AsyncNetworkStream):
    __slots__ = ("_loop", "_transport", "_protocol")

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        transport: asyncio.Transport,
        protocol: _AsyncIOProtocol,
    ) -> None:
        self._loop = loop
        self._transport = transport
        self._protocol = protocol

    def _drain_buffer(self, max_bytes: int) -> bytes:
        proto = self._protocol
        chunks = proto.chunks
        head = chunks[0]
        head_len = len(head)

        if head_len > max_bytes:
            data = head[:max_bytes]
            chunks[0] = head[max_bytes:]
            proto.buffered_bytes -= max_bytes
        elif len(chunks) == 1 or head_len == max_bytes:
            data = chunks.popleft()
            proto.buffered_bytes -= head_len
        else:
            parts: list[bytes] = []
            total = 0
            while chunks:
                part = chunks[0]
                part_len = len(part)
                if total + part_len <= max_bytes:
                    parts.append(chunks.popleft())
                    total += part_len
                    if total == max_bytes:
                        break
                else:
                    need = max_bytes - total
                    parts.append(part[:need])
                    chunks[0] = part[need:]
                    total = max_bytes
                    break
            proto.buffered_bytes -= total
            data = parts[0] if len(parts) == 1 else b"".join(parts)

        if (
            proto.reading_paused
            and proto.buffered_bytes <= _READ_LOW_WATER
            and not proto.closed
            and not proto.eof
            and not self._transport.is_closing()
        ):
            proto.reading_paused = False
            self._transport.resume_reading()

        return data

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        if isinstance(max_bytes, bool) or not isinstance(max_bytes, int):
            raise TypeError(f"max_bytes must be int, got {type(max_bytes).__name__}.")
        timeout = _normalize_timeout(timeout)
        if max_bytes <= 0:
            raise ValueError("max_bytes must be a positive integer")
        proto = self._protocol
        while True:
            if proto.closed_locally:
                raise httpcore.ReadError("Stream is closed.")

            if not proto.chunks:
                if proto.error is not None:
                    raise httpcore.ReadError(str(proto.error)) from proto.error
                if not proto.eof and proto.closed:
                    raise httpcore.ReadError("Stream is closed.")

            if timeout is not None and timeout <= 0:
                raise httpcore.ReadTimeout("Read timed out.")

            if proto.chunks:
                return self._drain_buffer(max_bytes)

            if proto.eof:
                return b""

            if proto.read_waiter is not None:
                raise RuntimeError(
                    "Concurrent read() calls on the same stream are not supported."
                )
            waiter: asyncio.Future[bool] = self._loop.create_future()
            proto.read_waiter = waiter
            timer: asyncio.TimerHandle | None = None
            if timeout is not None:
                timer = self._loop.call_later(timeout, _wake_waiter, waiter, False)
            try:
                ok = await waiter
            finally:
                if timer is not None:
                    timer.cancel()
                if proto.read_waiter is waiter:
                    proto.read_waiter = None

            if not ok:
                raise httpcore.ReadTimeout("Read timed out.")

    async def _wait_write_ready(self, deadline: float | None) -> None:
        proto = self._protocol
        while proto.writing_paused:
            if proto.error is not None:
                raise httpcore.WriteError(str(proto.error)) from proto.error
            if proto.closed or proto.closed_locally or self._transport.is_closing():
                raise httpcore.WriteError("Connection closed while writing.")

            remaining: float | None = None
            if deadline is not None:
                remaining = deadline - self._loop.time()
                if remaining <= 0:
                    raise httpcore.WriteTimeout("Write timed out.")

            if proto.write_waiter is not None:
                raise RuntimeError(
                    "Concurrent write() calls on the same stream are not supported."
                )
            waiter: asyncio.Future[bool] = self._loop.create_future()
            proto.write_waiter = waiter
            timer: asyncio.TimerHandle | None = None
            if remaining is not None:
                timer = self._loop.call_later(remaining, _wake_waiter, waiter, False)
            try:
                ok = await waiter
            finally:
                if timer is not None:
                    timer.cancel()
                if proto.write_waiter is waiter:
                    proto.write_waiter = None

            if not ok:
                raise httpcore.WriteTimeout("Write timed out.")

        if proto.error is not None:
            raise httpcore.WriteError(str(proto.error)) from proto.error
        if proto.closed or proto.closed_locally or self._transport.is_closing():
            raise httpcore.WriteError("Connection closed while writing.")

    async def write(
        self, buffer: bytes | bytearray | memoryview, timeout: float | None = None
    ) -> None:
        if not isinstance(buffer, (bytes, bytearray, memoryview)):
            raise TypeError(
                "buffer must be bytes, bytearray, or memoryview, "
                f"got {type(buffer).__name__}."
            )
        timeout = _normalize_timeout(timeout)
        if not buffer:
            return

        proto = self._protocol
        if proto.error is not None:
            raise httpcore.WriteError(str(proto.error)) from proto.error
        if proto.closed or proto.closed_locally or self._transport.is_closing():
            raise httpcore.WriteError("Stream is closed.")

        if timeout is not None and timeout <= 0:
            raise httpcore.WriteTimeout("Write timed out.")

        deadline: float | None = (
            None if timeout is None else self._loop.time() + timeout
        )
        if proto.writing_paused:
            await self._wait_write_ready(deadline)

        try:
            self._transport.write(buffer)
        except OSError as exc:
            raise httpcore.WriteError(str(exc)) from exc

        if proto.error is not None:
            raise httpcore.WriteError(str(proto.error)) from proto.error
        if proto.closed or proto.closed_locally or self._transport.is_closing():
            raise httpcore.WriteError("Connection closed while writing.")

        if proto.writing_paused:
            await self._wait_write_ready(deadline)

    async def aclose(self) -> None:
        proto = self._protocol
        proto.closed_locally = True
        proto.chunks.clear()
        proto.buffered_bytes = 0
        if not proto.closed:
            needs_abort = (
                proto.writing_paused
                or proto.error is not None
                or _has_pending_write(self._transport)
            )
            proto.closed = True
            proto.writing_paused = False
            _wake_waiter(proto.read_waiter, True)
            _wake_waiter(proto.write_waiter, True)
            if needs_abort:
                _abort_transport(self._transport)
            elif not self._transport.is_closing():
                self._transport.close()

    async def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.AsyncNetworkStream:
        proto = self._protocol
        if (
            proto.chunks
            or proto.closed
            or proto.closed_locally
            or proto.eof
            or proto.error is not None
            or self._transport.is_closing()
        ):
            await self.aclose()
            raise httpcore.ConnectError(
                "Unexpected pre-TLS data or closed stream before TLS handshake."
            )

        if (
            sys.version_info < (3, 11)
            and self._transport.get_extra_info("ssl_object") is not None
        ):  # pragma: no cover
            await self.aclose()
            raise httpcore.ConnectError(
                "Nested TLS-in-TLS requires Python 3.11 or newer."
            )

        if not isinstance(ssl_context, ssl.SSLContext):
            await self.aclose()
            raise TypeError(
                "ssl_context is expected to be an instance of ssl.SSLContext, "
                f"got {ssl_context!r}"
            )
        if server_hostname is not None and not isinstance(
            server_hostname, (str, bytes)
        ):
            await self.aclose()
            raise TypeError(
                "server_hostname must be str, bytes, or None, "
                f"got {type(server_hostname).__name__}."
            )
        if ssl_context.check_hostname and not server_hostname:
            await self.aclose()
            raise ValueError("check_hostname requires server_hostname")
        if server_hostname is not None:
            if isinstance(server_hostname, str):
                is_leading_dot = server_hostname.startswith(".")
                has_nul = "\x00" in server_hostname
            else:
                is_leading_dot = server_hostname.startswith(b".")
                has_nul = b"\x00" in server_hostname
            if not server_hostname or is_leading_dot:
                await self.aclose()
                raise ValueError(
                    "server_hostname cannot be an empty string or start with a "
                    "leading dot."
                )
            if has_nul:
                await self.aclose()
                raise ValueError("server_hostname must not contain NUL bytes.")

        if proto.reading_paused:
            proto.reading_paused = False
            self._transport.resume_reading()

        try:
            normalized_timeout = _normalize_timeout(timeout)
            if normalized_timeout is not None and normalized_timeout <= 0:
                raise TimeoutError()
            tls_kwargs: dict[str, typing.Any] = {}
            if normalized_timeout is not None:
                tls_kwargs["ssl_handshake_timeout"] = normalized_timeout
            if sys.version_info >= (3, 11):
                tls_kwargs["ssl_shutdown_timeout"] = 1.0

            proto.is_tls = True
            coro = self._loop.start_tls(
                self._transport,
                proto,
                ssl_context,
                server_hostname=server_hostname,
                server_side=False,
                **tls_kwargs,
            )
            new_transport = await _await_with_timeout(
                coro,
                normalized_timeout,
                self._loop,
                on_cancel_cleanup=lambda tr: (
                    _abort_transport(tr) if tr is not None else None
                ),
            )
        except TimeoutError as exc:
            await self.aclose()
            raise httpcore.ConnectTimeout("TLS handshake timed out.") from exc
        except (OSError, ssl.SSLError, UnicodeError) as exc:
            await self.aclose()
            raise httpcore.ConnectError(str(exc)) from exc
        except BaseException:
            await self.aclose()
            raise

        if not isinstance(new_transport, asyncio.Transport):
            await self.aclose()
            raise httpcore.ConnectError("TLS handshake failed to return a transport.")

        if proto.closed_locally:
            _abort_transport(new_transport)
            await self.aclose()
            raise httpcore.ConnectError("Stream was closed during TLS handshake.")

        self._transport = new_transport
        proto.transport = new_transport
        return self

    def get_extra_info(self, info: str) -> typing.Any:
        if info == "ssl_object":
            return self._transport.get_extra_info("ssl_object")
        if info == "client_addr":
            return self._transport.get_extra_info("sockname")
        if info == "server_addr":
            return self._transport.get_extra_info("peername")
        if info == "socket":
            return self._transport.get_extra_info("socket")
        if info == "is_readable":
            proto = self._protocol
            if (
                proto.closed
                or proto.eof
                or proto.error is not None
                or proto.buffered_bytes > 0
                or self._transport.is_closing()
            ):
                return True
            return _socket_is_readable(self._transport.get_extra_info("socket"))
        return self._transport.get_extra_info(info)


def _apply_socket_options(
    transport: asyncio.Transport,
    socket_options: typing.Iterable[SOCKET_OPTION] | None,
    *,
    set_nodelay: bool,
) -> None:
    sock: socket.socket | None = transport.get_extra_info("socket")
    if sock is None:
        return
    if set_nodelay:
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:  # pragma: no cover
            pass
    if socket_options is not None:
        for option in socket_options:
            sock.setsockopt(*option)


class _AsyncIONetworkBackend(httpcore.AsyncNetworkBackend):
    _is_httpx_asyncio_backend: typing.ClassVar[bool] = True

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: typing.Iterable[SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        loop = asyncio.get_running_loop()

        if not isinstance(host, str):
            raise TypeError(f"host must be str, got {type(host).__name__}.")
        if isinstance(port, bool) or not isinstance(port, int):
            raise TypeError(f"port must be int, got {type(port).__name__}.")
        if not (0 <= port <= 65535):
            raise httpcore.ConnectError(f"Invalid port: {port!r}")
        if "\x00" in host:
            raise httpcore.ConnectError(f"Invalid host: {host!r}")
        if local_address is not None:
            if not isinstance(local_address, str):
                raise TypeError(
                    f"local_address must be str, got {type(local_address).__name__}."
                )
            if "\x00" in local_address:
                raise httpcore.ConnectError(f"Invalid local_address: {local_address!r}")

        family = 0
        local_addr: tuple[str, int] | None = None
        if local_address is not None:
            if local_address.startswith("[") and local_address.endswith("]"):
                candidate = local_address[1:-1]
                try:
                    ipaddress.IPv6Address(candidate)
                except ValueError:
                    pass
                else:
                    local_address = candidate
                    family = socket.AF_INET6
            else:
                try:
                    parsed_ip = ipaddress.ip_address(local_address)
                except ValueError:
                    pass
                else:
                    family = (
                        socket.AF_INET6 if parsed_ip.version == 6 else socket.AF_INET
                    )
            local_addr = (local_address, 0)

        # Keep happy_eyeballs_delay=None (matching AnyIO's AsyncIOBackend):
        # CPython's asyncio.staggered.staggered_race discards winner_result
        # without closing the already-connected socket if cancelled before
        # returning.
        coro = loop.create_connection(
            _AsyncIOProtocol,
            host=host,
            port=port,
            family=family,
            local_addr=local_addr,
            happy_eyeballs_delay=None,
        )
        try:
            transport, protocol = await _await_with_timeout(
                coro,
                timeout,
                loop,
                on_cancel_cleanup=lambda pair: _abort_transport(pair[0]),
            )
        except TimeoutError as exc:
            raise httpcore.ConnectTimeout("Timed out connecting to host.") from exc
        except (OSError, OverflowError, UnicodeError) as exc:
            raise httpcore.ConnectError(str(exc)) from exc

        assert isinstance(transport, asyncio.Transport)
        assert isinstance(protocol, _AsyncIOProtocol)

        try:
            _apply_socket_options(transport, socket_options, set_nodelay=True)
        except OSError as exc:
            transport.close()
            raise httpcore.ConnectError(str(exc)) from exc
        except BaseException:
            transport.close()
            raise

        return _AsyncIOStream(loop=loop, transport=transport, protocol=protocol)

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: typing.Iterable[SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        if not isinstance(path, str):
            raise TypeError(f"path must be str, got {type(path).__name__}.")
        if "\x00" in path:
            raise httpcore.ConnectError(f"Invalid unix socket path: {path!r}")
        if sys.platform == "win32":
            raise RuntimeError(
                "Attempted to connect to a UNIX socket on a Windows system."
            )

        loop = asyncio.get_running_loop()  # pragma: no cover
        coro = loop.create_unix_connection(  # pragma: no cover
            _AsyncIOProtocol, path=path
        )
        try:  # pragma: no cover
            transport, protocol = await _await_with_timeout(
                coro,
                timeout,
                loop,
                on_cancel_cleanup=lambda pair: _abort_transport(pair[0]),
            )
        except TimeoutError as exc:  # pragma: no cover
            raise httpcore.ConnectTimeout(
                "Timed out connecting to Unix socket."
            ) from exc
        except OSError as exc:  # pragma: no cover
            raise httpcore.ConnectError(str(exc)) from exc

        assert isinstance(transport, asyncio.Transport)  # pragma: no cover
        assert isinstance(protocol, _AsyncIOProtocol)  # pragma: no cover

        try:  # pragma: no cover
            _apply_socket_options(transport, socket_options, set_nodelay=False)
        except OSError as exc:  # pragma: no cover
            transport.close()
            raise httpcore.ConnectError(str(exc)) from exc
        except BaseException:  # pragma: no cover
            transport.close()
            raise

        return _AsyncIOStream(  # pragma: no cover
            loop=loop, transport=transport, protocol=protocol
        )

    async def sleep(self, seconds: float) -> None:
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
            raise TypeError(f"Invalid sleep duration: {seconds!r}")
        if isinstance(seconds, float) and math.isnan(seconds):
            raise ValueError("Sleep duration must not be NaN.")
        if seconds < 0:
            raise ValueError("Sleep duration must be a non-negative number.")
        try:
            delay = float(seconds)
        except OverflowError:
            delay = float("inf")
        await asyncio.sleep(delay)


class _AutoAsyncNetworkBackend(httpcore.AsyncNetworkBackend):
    _is_httpx_asyncio_backend: typing.ClassVar[bool] = True

    def __init__(self) -> None:
        self._backend: httpcore.AsyncNetworkBackend | None = None

    def _resolve_backend(self) -> httpcore.AsyncNetworkBackend:
        if self._backend is not None:
            return self._backend

        if "trio" in sys.modules:
            try:
                import trio

                trio.lowlevel.current_task()
            except RuntimeError:
                pass
            else:
                self._backend = httpcore.TrioBackend()
                return self._backend

        try:
            asyncio.get_running_loop()
        except RuntimeError:  # pragma: no cover
            self._backend = httpcore.AnyIOBackend()
        else:
            self._backend = _AsyncIONetworkBackend()
        return self._backend

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: typing.Iterable[SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        return await self._resolve_backend().connect_tcp(
            host=host,
            port=port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: typing.Iterable[SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        return await self._resolve_backend().connect_unix_socket(
            path=path,
            timeout=timeout,
            socket_options=socket_options,
        )

    async def sleep(self, seconds: float) -> None:
        await self._resolve_backend().sleep(seconds)
