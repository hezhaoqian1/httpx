from __future__ import annotations

import os
import subprocess
import sys
import typing

import pytest

import httpx
from httpx._models import _aclosing_iter, _closing_iter


def _run_python_snippet(code: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(httpx.__file__)))
    env["PYTHONPATH"] = repo_root
    return subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


def test_trio_cancel_aiter_bytes_no_finalization_runtime_error() -> None:
    snippet = """
import httpx, trio

closed = 0

async def check():
    class S(httpx.AsyncByteStream):
        async def __aiter__(self):
            try:
                yield b"hello\\nworld\\n"
                yield b"second\\nline\\n"
            finally:
                await trio.sleep(0.01)

        async def aclose(self):
            global closed
            await trio.sleep(0.01)
            closed += 1

    r = httpx.Response(200, stream=S())
    with trio.move_on_after(0.05):
        async for _ in r.aiter_bytes(chunk_size=2):
            await trio.sleep(10)

trio.run(check)
print("CLOSED=", closed)
"""
    proc = _run_python_snippet(snippet)
    assert proc.returncode == 0, f"stderr={proc.stderr!r}"
    assert "RuntimeError" not in proc.stderr, f"stderr={proc.stderr!r}"
    assert "Exception ignored" not in proc.stderr, f"stderr={proc.stderr!r}"
    assert "CLOSED= 1" in proc.stdout


def test_asyncio_cancel_and_shutdown_asyncgens_no_aclosing_iter_error() -> None:
    snippet = """
import asyncio, contextlib, httpx

closed = 0

class S(httpx.AsyncByteStream):
    async def __aiter__(self):
        try:
            yield b"hello\\nworld\\n"
            yield b"second\\nline\\n"
        finally:
            await asyncio.sleep(0.01)

    async def aclose(self):
        global closed
        await asyncio.sleep(0.01)
        closed += 1

async def main():
    # 1. Timeout cancellation with clean aclosing -> zero errors, stream closed.
    r1 = httpx.Response(200, stream=S())
    try:
        async with asyncio.timeout(0.05):
            async with contextlib.aclosing(r1.aiter_bytes(chunk_size=2)) as it1:
                async for _ in it1:
                    await asyncio.sleep(10)
    except TimeoutError:
        pass
    assert r1.is_closed

    # 2. Unclosed generator left for shutdown_asyncgens -> no _aclosing_iter error.
    r2 = httpx.Response(200, stream=S())
    it2 = r2.aiter_bytes(chunk_size=2)
    chunk = await anext(it2)
    assert chunk == b"he"
    return it2, r2

asyncio.run(main())
print("CLOSED=", closed)
"""
    proc = _run_python_snippet(snippet)
    assert proc.returncode == 0, f"stderr={proc.stderr!r}"
    assert "_aclosing_iter" not in proc.stderr, f"stderr={proc.stderr!r}"
    assert "athrow" not in proc.stderr, f"stderr={proc.stderr!r}"
    assert "CLOSED= 2" in proc.stdout


def test_closing_iter_handles_active_exhausted_running_and_plain_iterators() -> None:
    closed_events: list[str] = []

    def gen() -> typing.Generator[int, None, None]:
        try:
            yield 1
            yield 2  # pragma: no cover
        finally:
            closed_events.append("active_closed")

    with _closing_iter(gen()) as it:
        assert next(it) == 1
    assert closed_events == ["active_closed"]

    # Already-exhausted generator (gi_frame is None)
    def short_gen() -> typing.Generator[int, None, None]:
        yield 1

    with _closing_iter(short_gen()) as it2:
        assert list(it2) == [1]

    # Running generator (gi_running is True) must not raise ValueError on exit.
    holder: list[typing.Generator[int, None, None]] = []

    def reentrant_gen() -> typing.Generator[int, None, None]:
        with _closing_iter(holder[0]):
            yield 42

    g = reentrant_gen()
    holder.append(g)
    assert next(g) == 42
    g.close()

    # Plain iterator without .close()
    with _closing_iter(iter([10, 20])) as plain:
        assert list(plain) == [10, 20]


@pytest.mark.anyio
async def test_aclosing_iter_handles_active_exhausted_running_and_plain_iterators() -> (
    None
):
    closed_events: list[str] = []

    async def agen() -> typing.AsyncGenerator[int, None]:
        try:
            yield 1
            yield 2  # pragma: no cover
        finally:
            closed_events.append("active_aclosed")

    async with _aclosing_iter(agen()) as ait:
        assert await anext(ait) == 1
    assert closed_events == ["active_aclosed"]

    # Already-exhausted async generator (ag_frame is None)
    async def short_agen() -> typing.AsyncGenerator[int, None]:
        yield 1

    async with _aclosing_iter(short_agen()) as ait2:
        assert [x async for x in ait2] == [1]

    # Running async generator (ag_running is True) must not raise RuntimeError on exit.
    holder: list[typing.AsyncGenerator[int, None]] = []

    async def reentrant_agen() -> typing.AsyncGenerator[int, None]:
        async with _aclosing_iter(holder[0]):
            yield 42

    ag = reentrant_agen()
    holder.append(ag)
    assert await anext(ag) == 42
    await ag.aclose()

    # Plain async iterator without .aclose()
    class PlainAsyncIter:
        def __init__(self) -> None:
            self._done = False

        def __aiter__(self) -> PlainAsyncIter:
            return self

        async def __anext__(self) -> int:
            if self._done:
                raise StopAsyncIteration
            self._done = True
            return 7

    async with _aclosing_iter(PlainAsyncIter()) as aplain:
        assert [x async for x in aplain] == [7]
