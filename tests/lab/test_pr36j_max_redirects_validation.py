from __future__ import annotations

import math
import typing

import pytest

import httpx

_INVALID_MAX_REDIRECTS: list[typing.Any] = [
    float("nan"),
    float("inf"),
    float("-inf"),
    1.5,
    True,
    False,
    "5",
    None,
]


def _make_redirect_loop_handler(
    max_hops: int,
) -> tuple[list[int], typing.Callable[[httpx.Request], httpx.Response]]:
    hops = [0]

    def _handler(request: httpx.Request) -> httpx.Response:
        hops[0] += 1
        if hops[0] <= max_hops:
            return httpx.Response(302, headers={"Location": f"/hop-{hops[0]}"})
        return httpx.Response(200, text="done")

    return hops, _handler


@pytest.mark.parametrize("bad_value", _INVALID_MAX_REDIRECTS)
@pytest.mark.anyio
async def test_pr36j_invalid_max_redirects_rejected_at_init_and_reassignment(
    bad_value: typing.Any,
) -> None:
    # 1. Sync Client init rejects invalid max_redirects eagerly before transport setup
    init_calls = 0

    class _TrackingClient(httpx.Client):
        def _init_transport(
            self, *args: typing.Any, **kwargs: typing.Any
        ) -> typing.Any:
            nonlocal init_calls
            init_calls += 1  # pragma: no cover
            return super()._init_transport(*args, **kwargs)  # pragma: no cover

    with pytest.raises(TypeError, match="'max_redirects' must be an int"):
        _TrackingClient(max_redirects=bad_value, trust_env=False)
    assert init_calls == 0

    # 2. AsyncClient init rejects invalid max_redirects eagerly before transport setup
    async_init_calls = 0

    class _TrackingAsyncClient(httpx.AsyncClient):
        def _init_transport(
            self, *args: typing.Any, **kwargs: typing.Any
        ) -> typing.Any:
            nonlocal async_init_calls
            async_init_calls += 1  # pragma: no cover
            return super()._init_transport(*args, **kwargs)  # pragma: no cover

    with pytest.raises(TypeError, match="'max_redirects' must be an int"):
        _TrackingAsyncClient(max_redirects=bad_value, trust_env=False)
    assert async_init_calls == 0

    # 3. Attribute reassignment client.max_redirects = ... rejects & preserves prior int
    with httpx.Client(max_redirects=3, trust_env=False) as client:
        with pytest.raises(TypeError, match="'max_redirects' must be an int"):
            client.max_redirects = bad_value
        assert client.max_redirects == 3

    async with httpx.AsyncClient(max_redirects=3, trust_env=False) as aclient:
        with pytest.raises(TypeError, match="'max_redirects' must be an int"):
            aclient.max_redirects = bad_value
        assert aclient.max_redirects == 3


@pytest.mark.anyio
async def test_pr36j_valid_int_max_redirects_sync_async_parity() -> None:
    # 1. max_redirects=-1 raises TooManyRedirects immediately (0 hops sent)
    hops_s, handler_s = _make_redirect_loop_handler(5)
    with httpx.Client(
        transport=httpx.MockTransport(handler_s),
        follow_redirects=True,
        max_redirects=-1,
        trust_env=False,
    ) as client:
        assert client.max_redirects == -1
        with pytest.raises(httpx.TooManyRedirects):
            client.get("https://example.test/start")
    assert hops_s[0] == 0

    hops_a, handler_a = _make_redirect_loop_handler(5)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler_a),
        follow_redirects=True,
        max_redirects=-1,
        trust_env=False,
    ) as aclient:
        assert aclient.max_redirects == -1
        with pytest.raises(httpx.TooManyRedirects):
            await aclient.get("https://example.test/start")
    assert hops_a[0] == 0

    # 2. max_redirects=0 sends initial request then raises TooManyRedirects on redirect
    hops_s0, handler_s0 = _make_redirect_loop_handler(5)
    with httpx.Client(
        transport=httpx.MockTransport(handler_s0),
        follow_redirects=True,
        max_redirects=0,
        trust_env=False,
    ) as client:
        with pytest.raises(httpx.TooManyRedirects):
            client.get("https://example.test/start")
    assert hops_s0[0] == 1

    hops_a0, handler_a0 = _make_redirect_loop_handler(5)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler_a0),
        follow_redirects=True,
        max_redirects=0,
        trust_env=False,
    ) as aclient:
        with pytest.raises(httpx.TooManyRedirects):
            await aclient.get("https://example.test/start")
    assert hops_a0[0] == 1

    # 3. max_redirects=1 allows 1 redirect hop and stops on 2nd; reassignment works
    hops_s1, handler_s1 = _make_redirect_loop_handler(1)
    with httpx.Client(
        transport=httpx.MockTransport(handler_s1),
        follow_redirects=True,
        max_redirects=1,
        trust_env=False,
    ) as client:
        r = client.get("https://example.test/start")
        assert r.status_code == 200
        assert r.text == "done"
        client.max_redirects = 20
        assert client.max_redirects == 20
    assert hops_s1[0] == 2

    hops_a1, handler_a1 = _make_redirect_loop_handler(1)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler_a1),
        follow_redirects=True,
        max_redirects=1,
        trust_env=False,
    ) as aclient:
        ar = await aclient.get("https://example.test/start")
        assert ar.status_code == 200
        assert ar.text == "done"
        aclient.max_redirects = 20
        assert aclient.max_redirects == 20
    assert hops_a1[0] == 2

    # 4. Explicit NaN guard check via math.nan
    with pytest.raises(TypeError, match="'max_redirects' must be an int"):
        httpx.Client(max_redirects=typing.cast(typing.Any, math.nan), trust_env=False)
    with pytest.raises(TypeError, match="'max_redirects' must be an int"):
        httpx.AsyncClient(
            max_redirects=typing.cast(typing.Any, math.nan), trust_env=False
        )
