from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import typing
from pathlib import Path

import pytest

import httpx


class _TrackedSyncStream(httpx.SyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks
        self.iterated = 0
        self.closed = 0

    def __iter__(self) -> typing.Iterator[bytes]:
        self.iterated += 1
        yield from self._chunks

    def close(self) -> None:
        self.closed += 1


class _TrackedAsyncStream(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks
        self.iterated = 0
        self.closed = 0

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        self.iterated += 1
        for chunk in self._chunks:
            yield chunk

    async def aclose(self) -> None:
        self.closed += 1


def test_cookies_clear_path_without_domain_raises_value_error_and_preserves_jar() -> (
    None
):
    cookies = httpx.Cookies()
    cookies.set("trap", "keep-me", domain="/foo", path="/")
    cookies.set("site", "keep-site", domain="example.com", path="/foo")
    cookies.set("root", "keep-root", domain="", path="/foo")

    with pytest.raises(ValueError, match="Cannot specify 'path' without 'domain'."):
        cookies.clear(path="/foo")

    assert cookies.get("trap", domain="/foo") == "keep-me"
    assert cookies.get("site", domain="example.com", path="/foo") == "keep-site"
    assert cookies.get("root", domain="", path="/foo") == "keep-root"

    empty = httpx.Cookies()
    with pytest.raises(ValueError, match="Cannot specify 'path' without 'domain'."):
        empty.clear(path="/missing")

    # Explicit empty-string domain with path is valid and targets only domain=""
    cookies.clear(domain="", path="/foo")
    assert cookies.get("root", domain="", path="/foo") is None
    assert cookies.get("trap", domain="/foo") == "keep-me"
    assert cookies.get("site", domain="example.com", path="/foo") == "keep-site"

    # Case-normalized domain + path still clears matching entries only
    cookies.clear(domain="EXAMPLE.COM", path="/foo")
    assert cookies.get("site", domain="example.com", path="/foo") is None
    assert cookies.get("trap", domain="/foo") == "keep-me"

    # Domain-only clear and full clear continue working
    cookies.clear(domain="/foo")
    assert len(cookies) == 0

    cookies.set("a", "1", domain="example.com", path="/")
    cookies.set("b", "2", domain="other.test", path="/x")
    cookies.clear()
    assert len(cookies) == 0


@pytest.mark.anyio
async def test_request_read_on_async_stream_raises_without_consuming() -> None:
    started = False
    finished = False

    async def async_gen() -> typing.AsyncIterator[bytes]:
        nonlocal started, finished
        started = True
        try:
            yield b"async-"
            yield b"gen"
        finally:
            finished = True

    req_gen = httpx.Request("POST", "https://example.com/", content=async_gen())
    with pytest.raises(
        RuntimeError, match="Attempted to call a sync read on an async stream."
    ):
        req_gen.read()

    assert not started
    assert not finished
    assert not hasattr(req_gen, "_content")
    assert await req_gen.aread() == b"async-gen"
    assert started and finished
    assert req_gen.read() == b"async-gen"

    stream = _TrackedAsyncStream([b"async-", b"stream"])
    req_stream = httpx.Request("POST", "https://example.com/", stream=stream)
    with pytest.raises(
        RuntimeError, match="Attempted to call a sync read on an async stream."
    ):
        req_stream.read()

    assert stream.iterated == 0
    assert stream.closed == 0
    assert not hasattr(req_stream, "_content")
    assert await req_stream.aread() == b"async-stream"
    assert stream.iterated == 1
    assert stream.closed == 1
    assert req_stream.read() == b"async-stream"
    assert await req_stream.aread() == b"async-stream"


@pytest.mark.anyio
async def test_request_aread_on_sync_stream_raises_without_consuming() -> None:
    started = False
    finished = False

    def sync_gen() -> typing.Iterator[bytes]:
        nonlocal started, finished
        started = True
        try:
            yield b"sync-"
            yield b"gen"
        finally:
            finished = True

    req_gen = httpx.Request("POST", "https://example.com/", content=sync_gen())
    with pytest.raises(
        RuntimeError, match="Attempted to call an async read on a sync stream."
    ):
        await req_gen.aread()

    assert not started
    assert not finished
    assert not hasattr(req_gen, "_content")
    assert req_gen.read() == b"sync-gen"
    assert started and finished
    assert await req_gen.aread() == b"sync-gen"

    stream = _TrackedSyncStream([b"sync-", b"stream"])
    req_stream = httpx.Request("POST", "https://example.com/", stream=stream)
    with pytest.raises(
        RuntimeError, match="Attempted to call an async read on a sync stream."
    ):
        await req_stream.aread()

    assert stream.iterated == 0
    assert stream.closed == 0
    assert not hasattr(req_stream, "_content")
    assert req_stream.read() == b"sync-stream"
    assert stream.iterated == 1
    assert stream.closed == 1
    assert await req_stream.aread() == b"sync-stream"
    assert req_stream.read() == b"sync-stream"


@pytest.mark.anyio
async def test_request_explicit_bytestream_read_and_aread() -> None:
    req_sync = httpx.Request(
        "POST", "https://example.com/", stream=httpx.ByteStream(b"raw-sync")
    )
    assert not hasattr(req_sync, "_content")
    assert req_sync.read() == b"raw-sync"
    assert req_sync.read() == b"raw-sync"

    req_async = httpx.Request(
        "POST", "https://example.com/", stream=httpx.ByteStream(b"raw-async")
    )
    assert not hasattr(req_async, "_content")
    assert await req_async.aread() == b"raw-async"
    assert await req_async.aread() == b"raw-async"


def test_models_optimized_mode_subprocess_guards() -> None:
    httpx_file = Path(httpx.__file__).resolve()
    worktree_root = httpx_file.parent.parent

    script = textwrap.dedent(
        """
        from pathlib import Path
        import anyio
        import httpx

        if __debug__:
            raise SystemExit("Expected python -O (__debug__ is True)")

        expected = Path(__EXPECTED_HTTPX__).resolve()
        actual = Path(httpx.__file__).resolve()
        if actual != expected:
            raise SystemExit(f"Imported wrong httpx: {actual} != {expected}")

        # 1. Cookies.clear(path=...) without domain under -O must raise ValueError
        #    and MUST NOT delete cookies whose domain equals the path string.
        cookies = httpx.Cookies()
        cookies.set("trap", "keep-me", domain="/foo", path="/")
        cookies.set("site", "keep-site", domain="example.com", path="/foo")
        try:
            cookies.clear(path="/foo")
        except ValueError as exc:
            if "Cannot specify 'path' without 'domain'." not in str(exc):
                raise SystemExit(f"Unexpected ValueError message: {exc!r}")
        else:
            raise SystemExit("Cookies.clear(path='/foo') did not raise under -O")

        if cookies.get("trap", domain="/foo") != "keep-me":
            raise SystemExit("Cookies.clear(path='/foo') deleted domain='/foo'!")
        if cookies.get("site", domain="example.com", path="/foo") != "keep-site":
            raise SystemExit("Cookies.clear(path='/foo') corrupted unrelated cookie!")

        try:
            httpx.Cookies().clear(path="/missing")
        except ValueError as exc:
            if "Cannot specify 'path' without 'domain'." not in str(exc):
                raise SystemExit(f"Unexpected empty-jar ValueError: {exc!r}")
        else:
            raise SystemExit("Empty Cookies.clear(path='/missing') did not raise")

        # 2. Request.read() on async stream & Request.aread() on sync stream under -O
        class SyncOnly(httpx.SyncByteStream):
            def __init__(self) -> None:
                self.iterated = 0
                self.closed = 0

            def __iter__(self):
                self.iterated += 1
                yield b"sync-ok"

            def close(self) -> None:
                self.closed += 1

        class AsyncOnly(httpx.AsyncByteStream):
            def __init__(self) -> None:
                self.iterated = 0
                self.closed = 0

            async def __aiter__(self):
                self.iterated += 1
                yield b"async-ok"

            async def aclose(self) -> None:
                self.closed += 1

        async def _verify_backend() -> None:
            # Async stream rejected by sync read()
            a_stream = AsyncOnly()
            req_a = httpx.Request("POST", "https://example.com/", stream=a_stream)
            try:
                req_a.read()
            except RuntimeError as exc:
                if "Attempted to call a sync read on an async stream." not in str(exc):
                    raise SystemExit(f"Unexpected sync-read RuntimeError: {exc!r}")
            else:
                raise SystemExit("Request.read() on AsyncOnly did not raise under -O")

            if a_stream.iterated != 0 or a_stream.closed != 0:
                raise SystemExit("Request.read() touched async stream before failing")
            if await req_a.aread() != b"async-ok":
                raise SystemExit("Request.aread() failed after rejected sync read()")
            if a_stream.closed != 1:
                raise SystemExit(f"Expected a_stream.closed==1, got {a_stream.closed}")

            # Sync stream rejected by async aread()
            s_stream = SyncOnly()
            req_s = httpx.Request("POST", "https://example.com/", stream=s_stream)
            try:
                await req_s.aread()
            except RuntimeError as exc:
                if "Attempted to call an async read on a sync stream." not in str(exc):
                    raise SystemExit(f"Unexpected async-read RuntimeError: {exc!r}")
            else:
                raise SystemExit("Request.aread() on SyncOnly did not raise under -O")

            if s_stream.iterated != 0 or s_stream.closed != 0:
                raise SystemExit("Request.aread() touched sync stream before failing")
            if req_s.read() != b"sync-ok":
                raise SystemExit("Request.read() failed after rejected async aread()")
            if s_stream.closed != 1:
                raise SystemExit(f"Expected s_stream.closed==1, got {s_stream.closed}")

            # Generator-backed streams via content=
            async def agen():
                yield b"ag-ok"

            req_ag = httpx.Request("POST", "https://example.com/", content=agen())
            try:
                req_ag.read()
            except RuntimeError as exc:
                if "Attempted to call a sync read on an async stream." not in str(exc):
                    raise SystemExit(f"Unexpected agen sync-read RuntimeError: {exc!r}")
            else:
                raise SystemExit("Request.read() on async gen did not raise under -O")
            if await req_ag.aread() != b"ag-ok":
                raise SystemExit("aread() failed on async gen after rejected read()")

            def sgen():
                yield b"sg-ok"

            req_sg = httpx.Request("POST", "https://example.com/", content=sgen())
            try:
                await req_sg.aread()
            except RuntimeError as exc:
                if "Attempted to call an async read on a sync stream." not in str(exc):
                    raise SystemExit(f"Unexpected sgen aread RuntimeError: {exc!r}")
            else:
                raise SystemExit("Request.aread() on sync gen did not raise under -O")
            if req_sg.read() != b"sg-ok":
                raise SystemExit("read() failed on sync gen after rejected aread()")

        for backend in ("asyncio", "trio"):
            anyio.run(_verify_backend, backend=backend)

        print("OK")
        """
    ).replace("__EXPECTED_HTTPX__", repr(str(httpx_file)))

    env = os.environ.copy()
    existing_pythonpath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        f"{worktree_root}{os.pathsep}{existing_pythonpath}"
        if existing_pythonpath
        else str(worktree_root)
    )

    proc = subprocess.run(
        [sys.executable, "-O", "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
    assert proc.stdout.strip() == "OK"
