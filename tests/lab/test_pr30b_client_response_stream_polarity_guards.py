from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import typing
from pathlib import Path

import pytest

import httpx


class _AsyncOnlyResponseStream(httpx.AsyncByteStream):
    pass


class _SyncOnlyResponseStream(httpx.SyncByteStream):
    pass


class _TrackedSyncRequestStream(httpx.SyncByteStream):
    def __init__(self) -> None:
        self.closed = 0

    def close(self) -> None:
        self.closed += 1


class _TrackedAsyncRequestStream(httpx.AsyncByteStream):
    def __init__(self) -> None:
        self.closed = 0

    async def aclose(self) -> None:
        self.closed += 1


def test_sync_client_rejects_async_response_stream_and_cleans_request() -> None:
    gen_closed: list[bool] = []
    response_hooks_seen: list[httpx.Response] = []

    class _BadSyncTransport(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            if isinstance(request.stream, httpx._content.IteratorByteStream):
                assert next(iter(request.stream)) == b"chunk1"
            return httpx.Response(
                200,
                headers={"Set-Cookie": "leaked=1"},
                stream=_AsyncOnlyResponseStream(),
            )

    def sync_gen() -> typing.Iterator[bytes]:
        try:
            yield b"chunk1"
        finally:
            gen_closed.append(True)

    sync_msg = "Attempted to return an async response stream from a sync transport."

    with httpx.Client(
        transport=_BadSyncTransport(),
        event_hooks={"response": [response_hooks_seen.append]},
        trust_env=False,
    ) as client:
        with pytest.raises(RuntimeError, match=sync_msg):
            client.post("https://example.com/upload", content=sync_gen())

        assert gen_closed == [True]
        assert list(client.cookies.items()) == []
        assert response_hooks_seen == []

        tracked_req_stream = _TrackedSyncRequestStream()
        req = httpx.Request(
            "POST", "https://example.com/custom", stream=tracked_req_stream
        )
        with pytest.raises(RuntimeError, match=sync_msg):
            client.send(req)

        assert tracked_req_stream.closed == 1
        assert list(client.cookies.items()) == []
        assert response_hooks_seen == []

        # Streaming entry point must also fail immediately before yielding Response
        stream_ctx = client.stream("GET", "https://example.com/stream")
        with pytest.raises(RuntimeError, match=sync_msg):
            stream_ctx.__enter__()
        assert list(client.cookies.items()) == []
        assert response_hooks_seen == []

    # MockTransport returning async-stream Response in sync Client
    with httpx.Client(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, stream=_AsyncOnlyResponseStream())
        ),
        trust_env=False,
    ) as client:
        with pytest.raises(RuntimeError, match=sync_msg):
            client.get("https://example.com/mock")


@pytest.mark.anyio
async def test_async_client_rejects_sync_response_stream_and_cleans_request() -> None:
    gen_closed: list[bool] = []
    response_hooks_seen: list[httpx.Response] = []

    class _BadAsyncTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if isinstance(request.stream, httpx._content.AsyncIteratorByteStream):
                assert await anext(aiter(request.stream)) == b"chunk1"
            return httpx.Response(
                200,
                headers={"Set-Cookie": "leaked=1"},
                stream=_SyncOnlyResponseStream(),
            )

    async def async_gen() -> typing.AsyncIterator[bytes]:
        try:
            yield b"chunk1"
        finally:
            gen_closed.append(True)

    async_msg = "Attempted to return a sync response stream from an async transport."

    async with httpx.AsyncClient(
        transport=_BadAsyncTransport(),
        event_hooks={"response": [response_hooks_seen.append]},
        trust_env=False,
    ) as client:
        with pytest.raises(RuntimeError, match=async_msg):
            await client.post("https://example.com/upload", content=async_gen())

        assert gen_closed == [True]
        assert list(client.cookies.items()) == []
        assert response_hooks_seen == []

        tracked_req_stream = _TrackedAsyncRequestStream()
        req = httpx.Request(
            "POST", "https://example.com/custom", stream=tracked_req_stream
        )
        with pytest.raises(RuntimeError, match=async_msg):
            await client.send(req)

        assert tracked_req_stream.closed == 1
        assert list(client.cookies.items()) == []
        assert response_hooks_seen == []

        # Streaming entry point must also fail immediately before yielding Response
        stream_ctx = client.stream("GET", "https://example.com/stream")
        with pytest.raises(RuntimeError, match=async_msg):
            await stream_ctx.__aenter__()
        assert list(client.cookies.items()) == []
        assert response_hooks_seen == []

    # MockTransport returning sync-stream Response in AsyncClient
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, stream=_SyncOnlyResponseStream())
        ),
        trust_env=False,
    ) as client:
        with pytest.raises(RuntimeError, match=async_msg):
            await client.get("https://example.com/mock")


def test_client_response_stream_polarity_guards_in_optimized_mode_subprocess() -> None:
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

        class AsyncOnlyResp(httpx.AsyncByteStream):
            pass

        class SyncOnlyResp(httpx.SyncByteStream):
            pass

        class TrackedSyncReq(httpx.SyncByteStream):
            def __init__(self) -> None:
                self.closed = 0

            def close(self) -> None:
                self.closed += 1

        class TrackedAsyncReq(httpx.AsyncByteStream):
            def __init__(self) -> None:
                self.closed = 0

            async def aclose(self) -> None:
                self.closed += 1

        sync_msg = (
            "Attempted to return an async response stream from a sync transport."
        )
        async_msg = (
            "Attempted to return a sync response stream from an async transport."
        )

        # 1. Sync Client under -O
        sync_gen_closed = []

        class BadSyncTransport(httpx.BaseTransport):
            def handle_request(self, request: httpx.Request) -> httpx.Response:
                if isinstance(request.stream, httpx._content.IteratorByteStream):
                    chunk = next(iter(request.stream))
                    if chunk != b"s1":
                        raise SystemExit(f"Unexpected sync chunk: {chunk!r}")
                return httpx.Response(
                    200,
                    headers={"Set-Cookie": "bad=1"},
                    stream=AsyncOnlyResp(),
                )

        def sgen():
            try:
                yield b"s1"
            finally:
                sync_gen_closed.append(True)

        with httpx.Client(transport=BadSyncTransport(), trust_env=False) as sc:
            try:
                sc.post("https://example.com/a", content=sgen())
            except RuntimeError as exc:
                if sync_msg not in str(exc):
                    raise SystemExit(f"Unexpected sync RuntimeError: {exc!r}")
            else:
                raise SystemExit("Sync Client.post did not raise under -O")

            if sync_gen_closed != [True]:
                raise SystemExit("Sync request generator was not closed under -O")
            if list(sc.cookies.items()):
                raise SystemExit("Sync Client extracted cookies from bad response!")

            s_req_stream = TrackedSyncReq()
            try:
                sc.send(
                    httpx.Request("POST", "https://example.com/b", stream=s_req_stream)
                )
            except RuntimeError as exc:
                if sync_msg not in str(exc):
                    raise SystemExit(f"Unexpected sync send RuntimeError: {exc!r}")
            else:
                raise SystemExit("Sync Client.send did not raise under -O")
            if s_req_stream.closed != 1:
                raise SystemExit(f"Expected closed==1, got {s_req_stream.closed}")

            try:
                with sc.stream("GET", "https://example.com/c"):
                    raise SystemExit("Sync Client.stream yielded bad Response!")
            except RuntimeError as exc:
                if sync_msg not in str(exc):
                    raise SystemExit(f"Unexpected sync stream RuntimeError: {exc!r}")

        # 2. AsyncClient under -O across BOTH asyncio and trio
        async def _verify_async() -> None:
            async_gen_closed = []

            class BadAsyncTransport(httpx.AsyncBaseTransport):
                async def handle_async_request(
                    self, request: httpx.Request
                ) -> httpx.Response:
                    if isinstance(
                        request.stream, httpx._content.AsyncIteratorByteStream
                    ):
                        chunk = await anext(aiter(request.stream))
                        if chunk != b"a1":
                            raise SystemExit(f"Unexpected async chunk: {chunk!r}")
                    return httpx.Response(
                        200,
                        headers={"Set-Cookie": "bad=1"},
                        stream=SyncOnlyResp(),
                    )

            async def agen():
                try:
                    yield b"a1"
                finally:
                    async_gen_closed.append(True)

            async with httpx.AsyncClient(
                transport=BadAsyncTransport(), trust_env=False
            ) as ac:
                try:
                    await ac.post("https://example.com/a", content=agen())
                except RuntimeError as exc:
                    if async_msg not in str(exc):
                        raise SystemExit(f"Unexpected async RuntimeError: {exc!r}")
                else:
                    raise SystemExit("AsyncClient.post did not raise under -O")

                if async_gen_closed != [True]:
                    raise SystemExit("Async request generator was not closed under -O")
                if list(ac.cookies.items()):
                    raise SystemExit("AsyncClient extracted cookies from bad response!")

                a_req_stream = TrackedAsyncReq()
                try:
                    await ac.send(
                        httpx.Request(
                            "POST", "https://example.com/b", stream=a_req_stream
                        )
                    )
                except RuntimeError as exc:
                    if async_msg not in str(exc):
                        raise SystemExit(f"Unexpected async send RuntimeError: {exc!r}")
                else:
                    raise SystemExit("AsyncClient.send did not raise under -O")
                if a_req_stream.closed != 1:
                    raise SystemExit(f"Expected closed==1, got {a_req_stream.closed}")

                try:
                    async with ac.stream("GET", "https://example.com/c"):
                        raise SystemExit("AsyncClient.stream yielded bad Response!")
                except RuntimeError as exc:
                    if async_msg not in str(exc):
                        raise SystemExit(
                            f"Unexpected async stream RuntimeError: {exc!r}"
                        )

        for backend in ("asyncio", "trio"):
            anyio.run(_verify_async, backend=backend)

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
