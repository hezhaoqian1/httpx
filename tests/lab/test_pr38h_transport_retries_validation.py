from __future__ import annotations

import math
import typing

import pytest

import httpx


@pytest.mark.parametrize(
    "bad_retries",
    [
        float("nan"),
        math.inf,
        -math.inf,
        1.5,
        0.0,
        True,
        False,
        "1",
        None,
    ],
)
def test_pr38h_rejects_non_int_retries_sync_and_async(
    bad_retries: typing.Any,
) -> None:
    with pytest.raises(TypeError, match="retries"):
        httpx.HTTPTransport(retries=bad_retries, trust_env=False)
    with pytest.raises(TypeError, match="retries"):
        httpx.AsyncHTTPTransport(retries=bad_retries, trust_env=False)


@pytest.mark.parametrize("bad_retries", [-1, -10])
def test_pr38h_rejects_negative_retries_sync_and_async(bad_retries: int) -> None:
    with pytest.raises(ValueError, match="non-negative"):
        httpx.HTTPTransport(retries=bad_retries, trust_env=False)
    with pytest.raises(ValueError, match="non-negative"):
        httpx.AsyncHTTPTransport(retries=bad_retries, trust_env=False)


def test_pr38h_rejects_invalid_retries_with_proxy_and_accepts_valid_ints() -> None:
    # Fails fast before SSLContext / proxy pool setup
    with pytest.raises(TypeError, match="retries"):
        httpx.HTTPTransport(
            proxy="http://127.0.0.1:8080",
            retries=typing.cast(int, float("nan")),
            trust_env=False,
        )
    with pytest.raises(ValueError, match="non-negative"):
        httpx.AsyncHTTPTransport(
            proxy="socks5://127.0.0.1:1080",
            retries=-1,
            trust_env=False,
        )

    # Valid non-negative ints work across direct and proxy transports
    for valid in (0, 1, 3):
        with httpx.HTTPTransport(retries=valid, trust_env=False) as t_sync:
            assert t_sync._pool._retries == valid
        t_async = httpx.AsyncHTTPTransport(retries=valid, trust_env=False)
        assert t_async._pool._retries == valid
