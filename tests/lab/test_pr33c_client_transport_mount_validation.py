from __future__ import annotations

import types
import typing

import pytest

import httpx

if typing.TYPE_CHECKING:  # pragma: no cover
    from _typeshed.wsgi import StartResponse, WSGIEnvironment


class _CustomSyncTransport(httpx.BaseTransport):
    def handle_request(self, request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="custom-sync")


class _CustomAsyncTransport(httpx.AsyncBaseTransport):
    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="custom-async")


def _dummy_wsgi(
    environ: WSGIEnvironment, start_response: StartResponse
) -> typing.Iterable[bytes]:
    start_response("200 OK", [])  # pragma: no cover
    return [b""]  # pragma: no cover


async def _dummy_asgi(
    scope: typing.MutableMapping[str, typing.Any],
    receive: typing.Callable[
        [], typing.Awaitable[typing.MutableMapping[str, typing.Any]]
    ],
    send: typing.Callable[
        [typing.MutableMapping[str, typing.Any]], typing.Awaitable[None]
    ],
) -> None:
    return  # pragma: no cover


# ---------------------------------------------------------------------------
# 1. Opposite-polarity & non-transport `transport=` validation (Sync & Async)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr33c_client_transport_polarity_and_type_validation() -> None:
    # Opposite polarity in Client: AsyncHTTPTransport & ASGITransport
    async with httpx.AsyncHTTPTransport() as async_t:
        with pytest.raises(
            TypeError,
            match=(
                r"Client 'transport' must be a BaseTransport, "
                r"not an AsyncBaseTransport\."
            ),
        ):
            httpx.Client(transport=typing.cast(typing.Any, async_t), trust_env=False)

    asgi_t = httpx.ASGITransport(app=_dummy_asgi)
    with pytest.raises(
        TypeError,
        match=(
            r"Client 'transport' must be a BaseTransport, "
            r"not an AsyncBaseTransport\."
        ),
    ):
        httpx.Client(transport=typing.cast(typing.Any, asgi_t), trust_env=False)

    # Opposite polarity in AsyncClient: HTTPTransport & WSGITransport
    with httpx.HTTPTransport() as sync_t:
        with pytest.raises(
            TypeError,
            match=(
                r"AsyncClient 'transport' must be an AsyncBaseTransport, "
                r"not a BaseTransport\."
            ),
        ):
            httpx.AsyncClient(
                transport=typing.cast(typing.Any, sync_t), trust_env=False
            )

    wsgi_t = httpx.WSGITransport(app=_dummy_wsgi)
    with pytest.raises(
        TypeError,
        match=(
            r"AsyncClient 'transport' must be an AsyncBaseTransport, "
            r"not a BaseTransport\."
        ),
    ):
        httpx.AsyncClient(transport=typing.cast(typing.Any, wsgi_t), trust_env=False)

    # Non-transport types in Client & AsyncClient
    for bad_transport in (123, "http://example.test", object()):
        with pytest.raises(
            TypeError,
            match=r"Invalid type for 'transport'\. Expected BaseTransport or None",
        ):
            httpx.Client(
                transport=typing.cast(typing.Any, bad_transport), trust_env=False
            )

        with pytest.raises(
            TypeError,
            match=r"Invalid type for 'transport'\. Expected AsyncBaseTransport or None",
        ):
            httpx.AsyncClient(
                transport=typing.cast(typing.Any, bad_transport), trust_env=False
            )


# ---------------------------------------------------------------------------
# 2. `mounts=` validation & zero leaked proxy/default transports on failure
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr33c_client_and_async_client_mounts_validation_and_zero_leak() -> None:
    # (a) Non-mapping mounts=
    for bad_mounts in ("https://", [], [("https://", None)], 123):
        with pytest.raises(
            TypeError,
            match=r"Invalid type for 'mounts'\. Expected a mapping or None",
        ):
            httpx.Client(mounts=typing.cast(typing.Any, bad_mounts), trust_env=False)

        with pytest.raises(
            TypeError,
            match=r"Invalid type for 'mounts'\. Expected a mapping or None",
        ):
            httpx.AsyncClient(
                mounts=typing.cast(typing.Any, bad_mounts), trust_env=False
            )

    # (b) Non-str mount keys
    for bad_key in (123, b"https://", None):
        with pytest.raises(
            TypeError, match=r"Invalid type for mount pattern\. Expected str"
        ):
            httpx.Client(
                mounts=typing.cast(typing.Any, {bad_key: None}), trust_env=False
            )

        with pytest.raises(
            TypeError, match=r"Invalid type for mount pattern\. Expected str"
        ):
            httpx.AsyncClient(
                mounts=typing.cast(typing.Any, {bad_key: None}), trust_env=False
            )

    # (c) Opposite-polarity mount transport values
    async with httpx.AsyncHTTPTransport() as async_t:
        with pytest.raises(
            TypeError,
            match=(
                r"Client mount transport must be a BaseTransport, "
                r"not an AsyncBaseTransport\."
            ),
        ):
            httpx.Client(
                mounts=typing.cast(typing.Any, {"https://": async_t}), trust_env=False
            )

    with httpx.HTTPTransport() as sync_t:
        with pytest.raises(
            TypeError,
            match=(
                r"AsyncClient mount transport must be an AsyncBaseTransport, "
                r"not a BaseTransport\."
            ),
        ):
            httpx.AsyncClient(
                mounts=typing.cast(typing.Any, {"https://": sync_t}), trust_env=False
            )

    # (d) Non-transport mount values
    for bad_val in (123, "http://proxy.test"):
        with pytest.raises(
            TypeError,
            match=r"Invalid type for mount transport\. Expected BaseTransport or None",
        ):
            httpx.Client(
                mounts=typing.cast(typing.Any, {"https://": bad_val}), trust_env=False
            )

        with pytest.raises(
            TypeError,
            match=(
                r"Invalid type for mount transport\. "
                r"Expected AsyncBaseTransport or None"
            ),
        ):
            httpx.AsyncClient(
                mounts=typing.cast(typing.Any, {"https://": bad_val}), trust_env=False
            )

    # (e) Zero leaked transports when proxy= is paired with invalid mounts/transport
    sync_init_calls: list[str] = []

    class _TrackingClient(httpx.Client):
        def _init_transport(
            self, *args: typing.Any, **kwargs: typing.Any
        ) -> httpx.BaseTransport:
            sync_init_calls.append("transport")  # pragma: no cover
            return super()._init_transport(*args, **kwargs)  # pragma: no cover

        def _init_proxy_transport(
            self, *args: typing.Any, **kwargs: typing.Any
        ) -> httpx.BaseTransport:
            sync_init_calls.append("proxy")  # pragma: no cover
            return super()._init_proxy_transport(*args, **kwargs)  # pragma: no cover

    async_init_calls: list[str] = []

    class _TrackingAsyncClient(httpx.AsyncClient):
        def _init_transport(
            self, *args: typing.Any, **kwargs: typing.Any
        ) -> httpx.AsyncBaseTransport:
            async_init_calls.append("transport")  # pragma: no cover
            return super()._init_transport(*args, **kwargs)  # pragma: no cover

        def _init_proxy_transport(
            self, *args: typing.Any, **kwargs: typing.Any
        ) -> httpx.AsyncBaseTransport:
            async_init_calls.append("proxy")  # pragma: no cover
            return super()._init_proxy_transport(*args, **kwargs)  # pragma: no cover

    for bad_kwargs in (
        {"mounts": "invalid"},
        {"mounts": {123: None}},
        {"mounts": {"https://": 123}},
        {"transport": 123},
    ):
        with pytest.raises(TypeError):
            _TrackingClient(
                proxy="http://proxy.test:8080",
                trust_env=False,
                **typing.cast(typing.Any, bad_kwargs),
            )
        with pytest.raises(TypeError):
            _TrackingAsyncClient(
                proxy="http://proxy.test:8080",
                trust_env=False,
                **typing.cast(typing.Any, bad_kwargs),
            )

    assert sync_init_calls == []
    assert async_init_calls == []


# ---------------------------------------------------------------------------
# 3. Valid MockTransport, mounts={...None}, mounts={}, custom transports work
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr33c_valid_mock_none_empty_and_custom_transports_preserved() -> None:
    def _sync_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="mock-sync")

    async def _async_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="mock-async")

    # MockTransport works in both Client and AsyncClient (transport= and mounts=)
    mock_sync = httpx.MockTransport(_sync_handler)
    with httpx.Client(
        transport=mock_sync,
        mounts=types.MappingProxyType({"https://m.test": mock_sync, "http://": None}),
        trust_env=False,
    ) as client:
        assert client.get("https://m.test/").text == "mock-sync"
        assert client.get("http://other.test/").text == "mock-sync"

    mock_async = httpx.MockTransport(_async_handler)
    async with httpx.AsyncClient(
        transport=mock_async,
        mounts=types.MappingProxyType({"https://m.test": mock_async, "http://": None}),
        trust_env=False,
    ) as aclient:
        assert (await aclient.get("https://m.test/")).text == "mock-async"
        assert (await aclient.get("http://other.test/")).text == "mock-async"

    # Empty mounts={} and custom BaseTransport / AsyncBaseTransport subclasses work
    with httpx.Client(
        transport=_CustomSyncTransport(), mounts={}, trust_env=False
    ) as c_custom:
        assert c_custom.get("https://custom.test/").text == "custom-sync"

    async with httpx.AsyncClient(
        transport=_CustomAsyncTransport(), mounts={}, trust_env=False
    ) as ac_custom:
        assert (await ac_custom.get("https://custom.test/")).text == "custom-async"
