from __future__ import annotations

import asyncio
import math

import anyio
import httpcore
import pytest

from httpx._transports._asyncio_backend import (
    _AsyncIONetworkBackend,
    _AutoAsyncNetworkBackend,
)

_NEGATIVE_DURATIONS: tuple[float, ...] = (-1, -0.001, -math.inf)
_VALID_FINITE_DURATIONS: tuple[float, ...] = (0, 0.0, -0.0, 0.001)


def test_pr35g_asyncio_backend_sleep_validation_and_anyio_parity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run() -> None:
        backend = _AsyncIONetworkBackend()
        anyio_backend = httpcore.AnyIOBackend()

        # 1. Negative durations rejected with ValueError (parity with AnyIOBackend)
        for seconds in _NEGATIVE_DURATIONS:
            with pytest.raises(
                ValueError,
                match=r"^Sleep duration must be a non-negative number\.$",
            ):
                await backend.sleep(seconds)
            with pytest.raises(ValueError):
                await anyio_backend.sleep(seconds)

        # 2. NaN rejected with ValueError (preserves NaN diagnostic & AnyIO parity)
        with pytest.raises(ValueError, match=r"^Sleep duration must not be NaN\.$"):
            await backend.sleep(float("nan"))
        with pytest.raises(ValueError):
            await anyio_backend.sleep(float("nan"))

        # 3. Valid non-negative finite durations (incl. 0, 0.0, -0.0, 0.001) succeed
        for seconds in _VALID_FINITE_DURATIONS:
            await backend.sleep(seconds)
            await anyio_backend.sleep(seconds)

        # 4. Positive infinity waits cleanly until cancelled/timed out
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(backend.sleep(math.inf), timeout=0.01)
        with pytest.raises(TimeoutError):
            with anyio.fail_after(0.01):
                await anyio_backend.sleep(math.inf)

        # 5. Invalid durations fail fast BEFORE calling asyncio.sleep()
        async def _forbid_sleep(delay: float) -> None:
            raise AssertionError(delay)  # pragma: no cover

        monkeypatch.setattr(asyncio, "sleep", _forbid_sleep)
        for bad_seconds in (*_NEGATIVE_DURATIONS, float("nan")):
            with pytest.raises(ValueError):
                await backend.sleep(bad_seconds)

    asyncio.run(_run())


@pytest.mark.anyio
async def test_pr35g_auto_backend_sleep_parity_with_anyio() -> None:
    auto_backend = _AutoAsyncNetworkBackend()
    anyio_backend = httpcore.AnyIOBackend()

    # 1. Negative durations and NaN raise ValueError on both asyncio and trio
    for bad_seconds in (*_NEGATIVE_DURATIONS, float("nan")):
        with pytest.raises(ValueError):
            await auto_backend.sleep(bad_seconds)
        with pytest.raises(ValueError):
            await anyio_backend.sleep(bad_seconds)

    # 2. Zero, -0.0, and positive finite durations succeed identically
    for seconds in _VALID_FINITE_DURATIONS:
        await auto_backend.sleep(seconds)
        await anyio_backend.sleep(seconds)

    # 3. Positive infinity waits cleanly until cancelled/timed out
    with pytest.raises(TimeoutError):
        with anyio.fail_after(0.01):
            await auto_backend.sleep(math.inf)
    with pytest.raises(TimeoutError):
        with anyio.fail_after(0.01):
            await anyio_backend.sleep(math.inf)
