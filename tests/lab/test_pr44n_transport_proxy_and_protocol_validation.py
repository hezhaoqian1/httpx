from __future__ import annotations

import typing

import pytest

import httpx


@pytest.mark.parametrize(
    "bad_proxy",
    [123, {}, ["http://127.0.0.1:8080"], b"http://127.0.0.1:8080", object(), True],
)
def test_pr44n_invalid_proxy_type_rejected_before_ssl_context(
    bad_proxy: typing.Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom_ssl(*args: typing.Any, **kwargs: typing.Any) -> typing.NoReturn:
        raise AssertionError(
            "create_ssl_context should not be called"
        )  # pragma: no cover

    monkeypatch.setattr("httpx._transports.default.create_ssl_context", _boom_ssl)

    with pytest.raises(TypeError, match="Invalid type for 'proxy'"):
        httpx.HTTPTransport(proxy=bad_proxy, trust_env=False)

    with pytest.raises(TypeError, match="Invalid type for 'proxy'"):
        httpx.AsyncHTTPTransport(proxy=bad_proxy, trust_env=False)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "valid_proxy",
    [
        None,
        "http://127.0.0.1:8080",
        httpx.URL("http://127.0.0.1:8080"),
        httpx.Proxy("http://127.0.0.1:8080"),
    ],
)
async def test_pr44n_valid_proxy_types_accepted_sync_and_async(
    valid_proxy: str | httpx.URL | httpx.Proxy | None,
) -> None:
    with httpx.HTTPTransport(proxy=valid_proxy, trust_env=False) as sync_transport:
        assert sync_transport._pool is not None

    async with httpx.AsyncHTTPTransport(
        proxy=valid_proxy, trust_env=False
    ) as async_transport:
        assert async_transport._pool is not None


def test_pr44n_http1_false_and_http2_false_rejected_before_ssl_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom_ssl(*args: typing.Any, **kwargs: typing.Any) -> typing.NoReturn:
        raise AssertionError(
            "create_ssl_context should not be called"
        )  # pragma: no cover

    monkeypatch.setattr("httpx._transports.default.create_ssl_context", _boom_ssl)

    with pytest.raises(
        ValueError, match="At least one of 'http1' or 'http2' must be enabled"
    ):
        httpx.HTTPTransport(http1=False, http2=False, trust_env=False)

    with pytest.raises(
        ValueError, match="At least one of 'http1' or 'http2' must be enabled"
    ):
        httpx.AsyncHTTPTransport(http1=False, http2=False, trust_env=False)

    with pytest.raises(
        ValueError, match="At least one of 'http1' or 'http2' must be enabled"
    ):
        httpx.Client(http1=False, http2=False, trust_env=False)

    with pytest.raises(
        ValueError, match="At least one of 'http1' or 'http2' must be enabled"
    ):
        httpx.AsyncClient(http1=False, http2=False, trust_env=False)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("http1", "http2"),
    [(True, False), (False, True), (True, True)],
)
async def test_pr44n_valid_http_protocol_combinations_accepted(
    http1: bool, http2: bool
) -> None:
    with httpx.HTTPTransport(
        http1=http1, http2=http2, trust_env=False
    ) as sync_transport:
        assert sync_transport._pool is not None

    async with httpx.AsyncHTTPTransport(
        http1=http1, http2=http2, trust_env=False
    ) as async_transport:
        assert async_transport._pool is not None
