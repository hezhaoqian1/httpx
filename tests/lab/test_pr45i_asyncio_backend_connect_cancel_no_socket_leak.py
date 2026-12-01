from __future__ import annotations

import asyncio
import gc
import socket
import typing
import warnings

import pytest

from httpx._transports._asyncio_backend import _AsyncIONetworkBackend


def test_pr45i_asyncio_backend_connect_tcp_cancel_no_socket_leak(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling connect_tcp right as sock_connect finishes must not leak sockets.

    CPython's ``asyncio.staggered.staggered_race`` (used when
    ``happy_eyeballs_delay`` is not None) discards ``winner_result`` without
    closing the already-connected ``socket.socket`` if cancellation arrives
    before ``staggered_race`` returns.
    """

    async def _run() -> list[warnings.WarningMessage]:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(16)
        port = srv.getsockname()[1]
        loop = asyncio.get_running_loop()
        backend = _AsyncIONetworkBackend()

        orig_sock_connect = loop.sock_connect
        active_task: list[asyncio.Task[typing.Any]] = []

        async def _cancelling_sock_connect(
            sock: socket.socket, address: typing.Any
        ) -> None:
            await orig_sock_connect(sock, address)
            active_task[0].cancel()

        monkeypatch.setattr(loop, "sock_connect", _cancelling_sock_connect)
        try:
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always", ResourceWarning)
                for _ in range(5):
                    task = asyncio.create_task(
                        backend.connect_tcp("127.0.0.1", port, timeout=5.0)
                    )
                    active_task[:] = [task]
                    with pytest.raises(asyncio.CancelledError):
                        await task
                    await asyncio.sleep(0)
                gc.collect()
                return [w for w in caught if issubclass(w.category, ResourceWarning)]
        finally:
            monkeypatch.setattr(loop, "sock_connect", orig_sock_connect)
            srv.close()

    rws = asyncio.run(_run())
    assert rws == [], [str(w.message) for w in rws]


def test_pr45i_asyncio_backend_connect_tcp_uses_no_staggered_race_and_aborts_on_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run() -> None:
        loop = asyncio.get_running_loop()
        backend = _AsyncIONetworkBackend()
        captured: list[dict[str, typing.Any]] = []
        closed_events: list[str] = []

        class _DummyTransport(asyncio.Transport):
            def get_extra_info(
                self, name: str, default: typing.Any = None
            ) -> typing.Any:
                return default

            def is_closing(self) -> bool:
                return bool(closed_events)

            def close(self) -> None:
                closed_events.append("close")

            def abort(self) -> None:
                closed_events.append("abort")

        # 1. Normal connect passes happy_eyeballs_delay=None
        async def _fake_create_connection(
            protocol_factory: typing.Callable[[], asyncio.Protocol],
            *args: typing.Any,
            **kwargs: typing.Any,
        ) -> tuple[asyncio.Transport, asyncio.Protocol]:
            captured.append(kwargs)
            return _DummyTransport(), protocol_factory()

        monkeypatch.setattr(loop, "create_connection", _fake_create_connection)
        stream = await backend.connect_tcp("example.com", 443, timeout=2.0)
        await stream.aclose()
        assert len(captured) == 1
        assert captured[0]["happy_eyeballs_delay"] is None
        assert closed_events == ["close"]

        # 2. If connect finishes right before outer task wakes up cancelled,
        #    _await_with_timeout's on_cancel_cleanup aborts the transport
        closed_events.clear()
        outer_holder: list[asyncio.Task[typing.Any]] = []

        async def _cancelling_create_connection(
            protocol_factory: typing.Callable[[], asyncio.Protocol],
            *args: typing.Any,
            **kwargs: typing.Any,
        ) -> tuple[asyncio.Transport, asyncio.Protocol]:
            loop.call_soon(outer_holder[0].cancel)
            return _DummyTransport(), protocol_factory()

        monkeypatch.setattr(loop, "create_connection", _cancelling_create_connection)
        outer = asyncio.create_task(
            backend.connect_tcp("example.com", 443, timeout=2.0)
        )
        outer_holder.append(outer)
        with pytest.raises(asyncio.CancelledError):
            await outer
        assert closed_events == ["abort"]

    asyncio.run(_run())
