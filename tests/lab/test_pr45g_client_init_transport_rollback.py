from __future__ import annotations

import typing

import pytest

import httpx


class _TrackedSyncTransport(httpx.BaseTransport):
    def __init__(
        self,
        label: str,
        closed_order: list[str],
        *,
        fail_close: bool = False,
    ) -> None:
        self.label = label
        self._closed_order = closed_order
        self._fail_close = fail_close

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        return httpx.Response(200)  # pragma: no cover

    def close(self) -> None:
        self._closed_order.append(self.label)
        if self._fail_close:
            raise OSError(f"close failed for {self.label}")


def test_pr45g_invalid_mount_pattern_avoids_transport_allocation_sync_and_async(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sync_init_calls = 0
    async_init_calls = 0

    def spy_sync_init(*args: typing.Any, **kwargs: typing.Any) -> httpx.BaseTransport:
        nonlocal sync_init_calls  # pragma: no cover
        sync_init_calls += 1  # pragma: no cover
        return httpx.MockTransport(lambda req: httpx.Response(200))  # pragma: no cover

    def spy_async_init(
        *args: typing.Any, **kwargs: typing.Any
    ) -> httpx.AsyncBaseTransport:
        nonlocal async_init_calls  # pragma: no cover
        async_init_calls += 1  # pragma: no cover
        return httpx.MockTransport(lambda req: httpx.Response(200))  # pragma: no cover

    monkeypatch.setattr(httpx.Client, "_init_transport", spy_sync_init)
    monkeypatch.setattr(httpx.AsyncClient, "_init_transport", spy_async_init)

    with pytest.raises(ValueError):
        httpx.Client(
            mounts={"invalid-pattern-without-scheme": None},
            trust_env=False,
        )
    assert sync_init_calls == 0

    with pytest.raises(ValueError):
        httpx.AsyncClient(
            mounts={"invalid-pattern-without-scheme": None},
            trust_env=False,
        )
    assert async_init_calls == 0


def test_pr45g_sync_client_init_rolls_back_owned_transports_on_proxy_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Default transport + 1st proxy transport created, 2nd proxy transport fails ->
    #    both owned transports closed in LIFO order, secondary close error suppressed,
    #    caller mount transport NOT closed.
    closed_order: list[str] = []
    caller_mount_closed: list[str] = []
    caller_mount = _TrackedSyncTransport("caller-mount", caller_mount_closed)

    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:8080")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:8081")
    monkeypatch.setenv("NO_PROXY", "bypass.example")

    def fake_init_transport(
        self: httpx.Client, *args: typing.Any, **kwargs: typing.Any
    ) -> httpx.BaseTransport:
        return _TrackedSyncTransport("default", closed_order)

    proxy_calls = 0

    def fake_init_proxy_transport(
        self: httpx.Client,
        proxy: httpx.Proxy,
        *args: typing.Any,
        **kwargs: typing.Any,
    ) -> httpx.BaseTransport:
        nonlocal proxy_calls
        proxy_calls += 1
        if proxy_calls == 1:
            return _TrackedSyncTransport("proxy-1", closed_order, fail_close=True)
        raise RuntimeError("proxy-2 init failed")

    monkeypatch.setattr(httpx.Client, "_init_transport", fake_init_transport)
    monkeypatch.setattr(
        httpx.Client, "_init_proxy_transport", fake_init_proxy_transport
    )

    with pytest.raises(RuntimeError, match="proxy-2 init failed"):
        httpx.Client(
            mounts={"https://custom.example": caller_mount},
            trust_env=True,
        )

    assert closed_order == ["proxy-1", "default"]
    assert caller_mount_closed == []

    # 2. Caller-supplied transport is NOT closed if proxy transport init fails
    monkeypatch.undo()
    caller_transport_closed: list[str] = []
    caller_transport = _TrackedSyncTransport(
        "caller-transport", caller_transport_closed
    )

    def fail_proxy_always(
        self: httpx.Client, *args: typing.Any, **kwargs: typing.Any
    ) -> httpx.BaseTransport:
        raise RuntimeError("proxy init boom")

    monkeypatch.setattr(httpx.Client, "_init_proxy_transport", fail_proxy_always)
    with pytest.raises(RuntimeError, match="proxy init boom"):
        httpx.Client(
            transport=caller_transport,
            proxy="http://127.0.0.1:8080",
            trust_env=False,
        )
    assert caller_transport_closed == []


@pytest.mark.anyio
async def test_pr45g_normal_client_init_with_mounts_and_no_proxy_sync_and_async(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:8080")
    monkeypatch.setenv("NO_PROXY", "bypass.example")

    sync_mount = httpx.MockTransport(lambda req: httpx.Response(200))
    with httpx.Client(
        mounts={"https://custom.example": sync_mount}, trust_env=True
    ) as client:
        assert client._transport is not None
        assert len(client._mounts) >= 2

    async_mount = httpx.MockTransport(lambda req: httpx.Response(200))
    async with httpx.AsyncClient(
        mounts={"https://custom.example": async_mount}, trust_env=True
    ) as aclient:
        assert aclient._transport is not None
        assert len(aclient._mounts) >= 2
