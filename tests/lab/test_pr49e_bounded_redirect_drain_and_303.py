from __future__ import annotations

import asyncio
import contextlib
import gzip
import socket
import threading
import tracemalloc
import typing

import pytest

import httpx
from httpx._decoders import ContentDecoder, MultiDecoder


class _RedirectBombServer:
    """Minimal local HTTP/1.1 server for fat-body, chunked, gzip-bomb, and 401 tests."""

    def __init__(self) -> None:
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(64)
        self.port = self._sock.getsockname()[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._lock = threading.Lock()
        self.accept_count = 0
        self._fat_4m = b"R" * (4 * 1024 * 1024)
        part = b"C" * 32768
        frame = f"{len(part):x}\r\n".encode("ascii") + part + b"\r\n"
        self._chunked_fat = frame * 16 + b"0\r\n\r\n"
        self._gzip_bomb_16m = gzip.compress(
            b"\x00" * (16 * 1024 * 1024), compresslevel=9
        )
        self._gzip_small = gzip.compress(b"small-redirect-body")
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        with contextlib.suppress(OSError):
            self._sock.close()
        self._thread.join(timeout=5.0)

    def _accept_loop(self) -> None:
        while True:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                break
            with self._lock:
                self.accept_count += 1
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        conn.settimeout(10.0)
        try:
            buf = bytearray()
            while True:
                while b"\r\n\r\n" not in buf:
                    chunk = conn.recv(65536)
                    if not chunk:
                        return
                    buf.extend(chunk)
                hdr_end = buf.index(b"\r\n\r\n") + 4
                head = bytes(buf[:hdr_end]).decode("latin-1")
                del buf[:hdr_end]
                lines = head.split("\r\n")
                method, target = lines[0].split(" ", 2)[:2]
                headers: dict[str, str] = {}
                for line in lines[1:]:
                    if ":" in line:
                        k, v = line.split(":", 1)
                        headers[k.strip().lower()] = v.strip()

                if target.startswith("/fat/"):
                    idx = int(target.split("/")[-1])
                    if idx >= 10:
                        conn.sendall(
                            b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n"
                            b"Connection: keep-alive\r\n\r\ndone"
                        )
                    else:
                        loc = f"/fat/{idx + 1}"
                        conn.sendall(
                            f"HTTP/1.1 302 Found\r\nLocation: {loc}\r\n"
                            f"Content-Length: {len(self._fat_4m)}\r\n"
                            f"Connection: keep-alive\r\n\r\n".encode("ascii")
                        )
                        conn.sendall(self._fat_4m)
                elif target == "/chunked-fat":
                    conn.sendall(
                        b"HTTP/1.1 302 Found\r\nLocation: /ok\r\n"
                        b"Transfer-Encoding: chunked\r\n"
                        b"Connection: keep-alive\r\n\r\n"
                    )
                    conn.sendall(self._chunked_fat)
                elif target == "/gzip-bomb":
                    conn.sendall(
                        f"HTTP/1.1 302 Found\r\nLocation: /ok\r\n"
                        f"Content-Encoding: gzip\r\n"
                        f"Content-Length: {len(self._gzip_bomb_16m)}\r\n"
                        f"Connection: keep-alive\r\n\r\n".encode("ascii")
                    )
                    conn.sendall(self._gzip_bomb_16m)
                elif target == "/small-gzip":
                    conn.sendall(
                        f"HTTP/1.1 302 Found\r\nLocation: /ok\r\n"
                        f"Content-Encoding: gzip\r\n"
                        f"Content-Length: {len(self._gzip_small)}\r\n"
                        f"Connection: keep-alive\r\n\r\n".encode("ascii")
                    )
                    conn.sendall(self._gzip_small)
                elif target == "/head-large-cl":
                    conn.sendall(
                        b"HTTP/1.1 302 Found\r\nLocation: /ok\r\n"
                        b"Content-Length: 4194304\r\n"
                        b"Connection: keep-alive\r\n\r\n"
                    )
                elif target == "/digest-bomb":
                    if "authorization" in headers:
                        conn.sendall(
                            b"HTTP/1.1 200 OK\r\nContent-Length: 7\r\n"
                            b"Connection: keep-alive\r\n\r\nauthed!"
                        )
                    else:
                        conn.sendall(
                            b"HTTP/1.1 401 Unauthorized\r\n"
                            b'WWW-Authenticate: Digest realm="r", nonce="n1", '
                            b'qop="auth"\r\n'
                            b"Content-Encoding: gzip\r\n"
                            + (
                                f"Content-Length: {len(self._gzip_bomb_16m)}\r\n"
                                "Connection: keep-alive\r\n\r\n"
                            ).encode("ascii")
                        )
                        conn.sendall(self._gzip_bomb_16m)
                elif target == "/digest-small":
                    if "authorization" in headers:
                        conn.sendall(
                            b"HTTP/1.1 200 OK\r\nContent-Length: 7\r\n"
                            b"Connection: keep-alive\r\n\r\nauthed!"
                        )
                    else:
                        conn.sendall(
                            b"HTTP/1.1 401 Unauthorized\r\n"
                            b'WWW-Authenticate: Digest realm="r", nonce="n2", '
                            b'qop="auth"\r\n'
                            b"Content-Length: 12\r\n"
                            b"Connection: keep-alive\r\n\r\nunauthorized"
                        )
                else:
                    body = b"" if method == "HEAD" else b"ok"
                    conn.sendall(
                        b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n"
                        b"Connection: keep-alive\r\n\r\n" + body
                    )
        except OSError:
            return
        finally:
            with contextlib.suppress(OSError):
                conn.close()


def test_pr49e_bounded_redirect_and_401_drain_prevents_oom_sync_and_async() -> None:
    srv = _RedirectBombServer()
    srv.start()
    tracemalloc.start()
    try:
        # 1. Sync: 10 x 4 MiB fat redirect chain (40 MiB total) stays < 2 MiB delta peak
        with httpx.Client(follow_redirects=True, trust_env=False) as client:
            tracemalloc.reset_peak()
            cur0, _ = tracemalloc.get_traced_memory()
            r_fat = client.get(f"{srv.base_url}/fat/0")
            _, peak_fat = tracemalloc.get_traced_memory()
            assert r_fat.status_code == 200
            assert r_fat.content == b"done"
            assert len(r_fat.history) == 10
            assert peak_fat - cur0 < 2 * 1024 * 1024
            for h in r_fat.history:
                assert h.is_closed is True
                with pytest.raises(httpx.ResponseNotRead):
                    _ = h.content

            # Chunked 512 KiB redirect body also aborted early
            tracemalloc.reset_peak()
            cur0, _ = tracemalloc.get_traced_memory()
            r_chunk = client.get(f"{srv.base_url}/chunked-fat")
            _, peak_chunk = tracemalloc.get_traced_memory()
            assert r_chunk.status_code == 200
            assert peak_chunk - cur0 < 2 * 1024 * 1024
            assert r_chunk.history[0].is_closed is True
            with pytest.raises(httpx.ResponseNotRead):
                _ = r_chunk.history[0].content

            # 16 MiB gzip bomb on redirect under client.stream() stays < 2 MiB peak
            tracemalloc.reset_peak()
            cur0, _ = tracemalloc.get_traced_memory()
            with client.stream("GET", f"{srv.base_url}/gzip-bomb") as r_bomb:
                assert r_bomb.status_code == 200
                assert r_bomb.read() == b"ok"
                assert r_bomb.history[0].is_closed is True
                with pytest.raises(httpx.ResponseNotRead):
                    _ = r_bomb.history[0].content
            _, peak_bomb = tracemalloc.get_traced_memory()
            assert peak_bomb - cur0 < 2 * 1024 * 1024

            # Small gzip redirect (<= 64 KiB) preserves content & reuses connection
            accepts_before = srv.accept_count
            r_small = client.get(f"{srv.base_url}/small-gzip")
            assert r_small.status_code == 200
            assert r_small.history[0].content == b"small-redirect-body"
            assert srv.accept_count == accepts_before

            # HEAD redirect with Content-Length: 4 MiB drains 0 wire bytes cleanly
            r_head = client.head(f"{srv.base_url}/head-large-cl")
            assert r_head.status_code == 200
            assert r_head.history[0].content == b""

            # DigestAuth 401 with 16 MiB gzip bomb stays bounded; small 401 preserved
            tracemalloc.reset_peak()
            cur0, _ = tracemalloc.get_traced_memory()
            r_auth_bomb = client.get(
                f"{srv.base_url}/digest-bomb", auth=httpx.DigestAuth("u", "p")
            )
            _, peak_auth = tracemalloc.get_traced_memory()
            assert r_auth_bomb.status_code == 200
            assert r_auth_bomb.content == b"authed!"
            assert peak_auth - cur0 < 2 * 1024 * 1024
            with pytest.raises(httpx.ResponseNotRead):
                _ = r_auth_bomb.history[0].content

            r_auth_small = client.get(
                f"{srv.base_url}/digest-small", auth=httpx.DigestAuth("u", "p")
            )
            assert r_auth_small.status_code == 200
            assert r_auth_small.history[0].content == b"unauthorized"

        # 2. Async parity across fat chain, chunked, gzip bomb, small gzip, HEAD, Digest
        async def _run_async() -> None:
            async with httpx.AsyncClient(
                follow_redirects=True, trust_env=False
            ) as aclient:
                tracemalloc.reset_peak()
                cur0, _ = tracemalloc.get_traced_memory()
                r_fat = await aclient.get(f"{srv.base_url}/fat/0")
                _, peak_fat = tracemalloc.get_traced_memory()
                assert r_fat.status_code == 200
                assert len(r_fat.history) == 10
                assert peak_fat - cur0 < 2 * 1024 * 1024
                for h in r_fat.history:
                    assert h.is_closed is True
                    with pytest.raises(httpx.ResponseNotRead):
                        _ = h.content

                r_chunk = await aclient.get(f"{srv.base_url}/chunked-fat")
                assert r_chunk.status_code == 200
                with pytest.raises(httpx.ResponseNotRead):
                    _ = r_chunk.history[0].content

                tracemalloc.reset_peak()
                cur0, _ = tracemalloc.get_traced_memory()
                async with aclient.stream("GET", f"{srv.base_url}/gzip-bomb") as r_bomb:
                    assert r_bomb.status_code == 200
                    assert await r_bomb.aread() == b"ok"
                    with pytest.raises(httpx.ResponseNotRead):
                        _ = r_bomb.history[0].content
                _, peak_bomb = tracemalloc.get_traced_memory()
                assert peak_bomb - cur0 < 2 * 1024 * 1024

                r_small = await aclient.get(f"{srv.base_url}/small-gzip")
                assert r_small.status_code == 200
                assert r_small.history[0].content == b"small-redirect-body"

                r_head = await aclient.head(f"{srv.base_url}/head-large-cl")
                assert r_head.status_code == 200
                assert r_head.history[0].content == b""

                tracemalloc.reset_peak()
                cur0, _ = tracemalloc.get_traced_memory()
                r_auth_bomb = await aclient.get(
                    f"{srv.base_url}/digest-bomb", auth=httpx.DigestAuth("u", "p")
                )
                _, peak_auth = tracemalloc.get_traced_memory()
                assert r_auth_bomb.status_code == 200
                assert peak_auth - cur0 < 2 * 1024 * 1024
                with pytest.raises(httpx.ResponseNotRead):
                    _ = r_auth_bomb.history[0].content

                r_auth_small = await aclient.get(
                    f"{srv.base_url}/digest-small", auth=httpx.DigestAuth("u", "p")
                )
                assert r_auth_small.status_code == 200
                assert r_auth_small.history[0].content == b"unauthorized"

        asyncio.run(_run_async())
    finally:
        tracemalloc.stop()
        srv.stop()


@pytest.mark.anyio
async def test_pr49e_max_redirects_precheck_skips_unfollowable_hop_read_parity() -> (
    None
):
    class _UnreadSyncStream(httpx.SyncByteStream):
        def __init__(self) -> None:
            self.iterated = False
            self.closed = False

        def __iter__(self) -> typing.Iterator[bytes]:
            self.iterated = True  # pragma: no cover
            yield b"should-not-be-read"  # pragma: no cover

        def close(self) -> None:
            self.closed = True

    class _UnreadAsyncStream(httpx.AsyncByteStream):
        def __init__(self) -> None:
            self.iterated = False
            self.closed = False

        async def __aiter__(self) -> typing.AsyncIterator[bytes]:
            self.iterated = True  # pragma: no cover
            yield b"should-not-be-read"  # pragma: no cover

        async def aclose(self) -> None:
            self.closed = True

    for max_redir in (0, 2):
        sync_streams: list[_UnreadSyncStream] = []
        sync_hops = [0]

        def _sync_handler(
            request: httpx.Request,
            streams: list[_UnreadSyncStream] = sync_streams,
            hops: list[int] = sync_hops,
            limit: int = max_redir,
        ) -> httpx.Response:
            if hops[0] < limit:
                hops[0] += 1
                return httpx.Response(
                    302, headers={"Location": f"/hop/{hops[0]}"}, content=b"ok"
                )
            st = _UnreadSyncStream()
            streams.append(st)
            return httpx.Response(302, headers={"Location": "/never"}, stream=st)

        with httpx.Client(
            transport=httpx.MockTransport(_sync_handler),
            follow_redirects=True,
            max_redirects=max_redir,
            trust_env=False,
        ) as sc:
            with pytest.raises(httpx.TooManyRedirects):
                sc.get("https://example.test/start")
        assert len(sync_streams) == 1
        assert sync_streams[0].iterated is False
        assert sync_streams[0].closed is True

        async_streams: list[_UnreadAsyncStream] = []
        async_hops = [0]

        async def _async_handler(
            request: httpx.Request,
            streams: list[_UnreadAsyncStream] = async_streams,
            hops: list[int] = async_hops,
            limit: int = max_redir,
        ) -> httpx.Response:
            if hops[0] < limit:
                hops[0] += 1
                return httpx.Response(
                    302, headers={"Location": f"/hop/{hops[0]}"}, content=b"ok"
                )
            st = _UnreadAsyncStream()
            streams.append(st)
            return httpx.Response(302, headers={"Location": "/never"}, stream=st)

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_async_handler),
            follow_redirects=True,
            max_redirects=max_redir,
            trust_env=False,
        ) as ac:
            with pytest.raises(httpx.TooManyRedirects):
                await ac.get("https://example.test/start")
        assert len(async_streams) == 1
        assert async_streams[0].iterated is False
        assert async_streams[0].closed is True


@pytest.mark.anyio
async def test_pr49e_read_bounded_edge_branches_zero_output_and_subclasses() -> None:
    # 1. Zero-output gzip FCOMMENT wire bomb (>64 KiB raw, 0 decoded bytes) aborts
    fcomment_gzip_chunks = [b"\x1f\x8b\x08\x10\x00\x00\x00\x00\x00\xff"] + [
        b"A" * 32768 for _ in range(4)
    ]

    class _SyncChunks(httpx.SyncByteStream):
        def __init__(self, parts: list[bytes]) -> None:
            self._parts = parts
            self.yielded = 0
            self.closed = False

        def __iter__(self) -> typing.Iterator[bytes]:
            for part in self._parts:
                self.yielded += 1
                yield part

        def close(self) -> None:
            self.closed = True

    class _AsyncChunks(httpx.AsyncByteStream):
        def __init__(self, parts: list[bytes]) -> None:
            self._parts = parts
            self.yielded = 0
            self.closed = False

        async def __aiter__(self) -> typing.AsyncIterator[bytes]:
            for part in self._parts:
                self.yielded += 1
                yield part

        async def aclose(self) -> None:
            self.closed = True

    st_fcomment_s = _SyncChunks(fcomment_gzip_chunks)
    r_fc_s = httpx.Response(
        302, headers={"Content-Encoding": "gzip"}, stream=st_fcomment_s
    )
    r_fc_s._read_bounded(65_536)
    assert r_fc_s.is_closed is True
    assert st_fcomment_s.closed is True
    assert st_fcomment_s.yielded < len(fcomment_gzip_chunks)
    with pytest.raises(httpx.ResponseNotRead):
        _ = r_fc_s.content

    st_fcomment_a = _AsyncChunks(fcomment_gzip_chunks)
    r_fc_a = httpx.Response(
        302, headers={"Content-Encoding": "gzip"}, stream=st_fcomment_a
    )
    await r_fc_a._aread_bounded(65_536)
    assert r_fc_a.is_closed is True
    assert st_fcomment_a.closed is True
    assert st_fcomment_a.yielded < len(fcomment_gzip_chunks)
    with pytest.raises(httpx.ResponseNotRead):
        _ = r_fc_a.content

    # 2. Streaming decoder flush overflow (payload exactly fills decode, flush exceeds)
    gz_flush = gzip.compress(b"x" * 20)
    r_fl_s = httpx.Response(
        302, headers={"Content-Encoding": "gzip"}, stream=_SyncChunks([gz_flush])
    )
    r_fl_s._read_bounded(10)
    assert r_fl_s.is_closed is True
    with pytest.raises(httpx.ResponseNotRead):
        _ = r_fl_s.content

    r_fl_a = httpx.Response(
        302, headers={"Content-Encoding": "gzip"}, stream=_AsyncChunks([gz_flush])
    )
    await r_fl_a._aread_bounded(10)
    assert r_fl_a.is_closed is True
    with pytest.raises(httpx.ResponseNotRead):
        _ = r_fl_a.content

    # Built-in streaming MultiDecoder emitting bytes inside _iter_flush (over & under)
    class _InnerFlushDecoder(ContentDecoder):
        def __init__(self, out_flush: bytes) -> None:
            self._out_flush = out_flush

        def decode(self, data: bytes) -> bytes:
            return b"1234"

        def flush(self) -> bytes:
            return self._out_flush

    class _FlushBombResp(httpx.Response):
        def __init__(
            self,
            out_flush: bytes,
            stream: httpx.SyncByteStream | httpx.AsyncByteStream,
        ) -> None:
            super().__init__(302, stream=stream)
            self._out_flush = out_flush

        def _get_content_decoder(self) -> ContentDecoder:
            return MultiDecoder([_InnerFlushDecoder(self._out_flush)])

    rfb_s = _FlushBombResp(b"567890", stream=_SyncChunks([b"in"]))
    rfb_s._read_bounded(5)
    assert rfb_s.is_closed is True
    with pytest.raises(httpx.ResponseNotRead):
        _ = rfb_s.content

    rfb_a = _FlushBombResp(b"567890", stream=_AsyncChunks([b"in"]))
    await rfb_a._aread_bounded(5)
    assert rfb_a.is_closed is True
    with pytest.raises(httpx.ResponseNotRead):
        _ = rfb_a.content

    rfb_ok_s = _FlushBombResp(b"56", stream=_SyncChunks([b"in"]))
    rfb_ok_s._read_bounded(10)
    assert rfb_ok_s.content == b"123456"

    rfb_ok_a = _FlushBombResp(b"56", stream=_AsyncChunks([b"in"]))
    await rfb_ok_a._aread_bounded(10)
    assert rfb_ok_a.content == b"123456"

    # 3. Custom non-streaming ContentDecoder subclass (ok / raw / decode / flush)
    class _CustomDecoder(ContentDecoder):
        def __init__(self, out_decode: bytes, out_flush: bytes) -> None:
            self._out_decode = out_decode
            self._out_flush = out_flush

        def decode(self, data: bytes) -> bytes:
            return self._out_decode

        def flush(self) -> bytes:
            return self._out_flush

    class _CustomDecoderResp(httpx.Response):
        def __init__(
            self,
            dec: ContentDecoder,
            stream: httpx.SyncByteStream | httpx.AsyncByteStream,
        ) -> None:
            super().__init__(302, stream=stream)
            self._custom_dec = dec

        def _get_content_decoder(self) -> ContentDecoder:
            return self._custom_dec

    # 3a. Under limit (empty & non-empty decode/flush combinations)
    c1_s = _CustomDecoderResp(_CustomDecoder(b"ab", b"cd"), _SyncChunks([b"x"]))
    c1_s._read_bounded(10)
    assert c1_s.content == b"abcd"
    c1_a = _CustomDecoderResp(_CustomDecoder(b"ab", b"cd"), _AsyncChunks([b"x"]))
    await c1_a._aread_bounded(10)
    assert c1_a.content == b"abcd"

    c2_s = _CustomDecoderResp(_CustomDecoder(b"", b""), _SyncChunks([b"x"]))
    c2_s._read_bounded(10)
    assert c2_s.content == b""
    c2_a = _CustomDecoderResp(_CustomDecoder(b"", b""), _AsyncChunks([b"x"]))
    await c2_a._aread_bounded(10)
    assert c2_a.content == b""

    # 3b. Raw bytes exceed limit
    c3_s = _CustomDecoderResp(_CustomDecoder(b"a", b""), _SyncChunks([b"x" * 20]))
    c3_s._read_bounded(10)
    with pytest.raises(httpx.ResponseNotRead):
        _ = c3_s.content
    c3_a = _CustomDecoderResp(_CustomDecoder(b"a", b""), _AsyncChunks([b"x" * 20]))
    await c3_a._aread_bounded(10)
    with pytest.raises(httpx.ResponseNotRead):
        _ = c3_a.content

    # 3c. Decoded bytes exceed limit in decode()
    c4_s = _CustomDecoderResp(_CustomDecoder(b"d" * 20, b""), _SyncChunks([b"x"]))
    c4_s._read_bounded(10)
    with pytest.raises(httpx.ResponseNotRead):
        _ = c4_s.content
    c4_a = _CustomDecoderResp(_CustomDecoder(b"d" * 20, b""), _AsyncChunks([b"x"]))
    await c4_a._aread_bounded(10)
    with pytest.raises(httpx.ResponseNotRead):
        _ = c4_a.content

    # 3d. Decoded bytes exceed limit in flush()
    c5_s = _CustomDecoderResp(_CustomDecoder(b"ab", b"f" * 20), _SyncChunks([b"x"]))
    c5_s._read_bounded(10)
    with pytest.raises(httpx.ResponseNotRead):
        _ = c5_s.content
    c5_a = _CustomDecoderResp(_CustomDecoder(b"ab", b"f" * 20), _AsyncChunks([b"x"]))
    await c5_a._aread_bounded(10)
    with pytest.raises(httpx.ResponseNotRead):
        _ = c5_a.content

    # 4. Response subclass overriding iter_bytes / aiter_bytes (under & over limit)
    class _OverrideIterResp(httpx.Response):
        def iter_bytes(self, chunk_size: int | None = None) -> typing.Iterator[bytes]:
            yield from super().iter_bytes(chunk_size=chunk_size)

        async def aiter_bytes(
            self, chunk_size: int | None = None
        ) -> typing.AsyncIterator[bytes]:
            async for chunk in super().aiter_bytes(chunk_size=chunk_size):
                yield chunk

    o_ok_s = _OverrideIterResp(302, stream=_SyncChunks([b"hi"]))
    o_ok_s._read_bounded(10)
    assert o_ok_s.content == b"hi"
    o_ok_a = _OverrideIterResp(302, stream=_AsyncChunks([b"hi"]))
    await o_ok_a._aread_bounded(10)
    assert o_ok_a.content == b"hi"

    o_big_s = _OverrideIterResp(302, stream=_SyncChunks([b"12345", b"678901"]))
    o_big_s._read_bounded(10)
    with pytest.raises(httpx.ResponseNotRead):
        _ = o_big_s.content
    o_big_a = _OverrideIterResp(302, stream=_AsyncChunks([b"12345", b"678901"]))
    await o_big_a._aread_bounded(10)
    with pytest.raises(httpx.ResponseNotRead):
        _ = o_big_a.content

    class _NoCloseOverrideResp(httpx.Response):
        def iter_bytes(self, chunk_size: int | None = None) -> typing.Iterator[bytes]:
            yield b"custom"

        async def aiter_bytes(
            self, chunk_size: int | None = None
        ) -> typing.AsyncIterator[bytes]:
            yield b"custom"

    nc_s_stream = _SyncChunks([b"x"])
    nc_s = _NoCloseOverrideResp(302, stream=nc_s_stream)
    nc_s._read_bounded(10)
    assert nc_s.content == b"custom"
    assert nc_s.is_closed is True
    assert nc_s_stream.closed is True

    nc_a_stream = _AsyncChunks([b"x"])
    nc_a = _NoCloseOverrideResp(302, stream=nc_a_stream)
    await nc_a._aread_bounded(10)
    assert nc_a.content == b"custom"
    assert nc_a.is_closed is True
    assert nc_a_stream.closed is True

    # 5. Malformed, leading-zero, comma-joined, huge & bodyless Content-Length
    r_badcl_s = httpx.Response(
        302, headers={"Content-Length": "invalid"}, stream=_SyncChunks([b"ok"])
    )
    r_badcl_s._read_bounded(10)
    assert r_badcl_s.content == b"ok"

    r_zeros_s = httpx.Response(
        302,
        headers={"Content-Length": "0" * 25},
        stream=_SyncChunks([]),
    )
    r_zeros_s._read_bounded(65_536)
    assert r_zeros_s.is_closed is True
    assert r_zeros_s.content == b""

    st_comma = _SyncChunks([b"never"])
    r_comma_s = httpx.Response(
        302,
        headers={"Content-Length": "4194304, 4194304"},
        stream=st_comma,
    )
    r_comma_s._read_bounded(65_536)
    assert r_comma_s.is_closed is True
    assert st_comma.yielded == 0
    assert st_comma.closed is True

    for bodyless_status in (102, 204, 304):
        r_bodyless = httpx.Response(
            bodyless_status,
            headers={"Content-Length": "4194304"},
            stream=_SyncChunks([]),
        )
        r_bodyless._read_bounded(65_536)
        assert r_bodyless.is_closed is True
        assert r_bodyless.content == b""

    st_huge = _SyncChunks([b"never"])
    r_huge_s = httpx.Response(
        302, headers={"Content-Length": "9" * 5000}, stream=st_huge
    )
    r_huge_s._read_bounded(65_536)
    assert r_huge_s.is_closed is True
    assert st_huge.yielded == 0
    assert st_huge.closed is True

    # 5b. _get_content_decoder() raising closes the stream cleanly (Sync & Async)
    class _BrokenDecoderResp(httpx.Response):
        def _get_content_decoder(self) -> ContentDecoder:
            raise RuntimeError("broken-decoder")

    st_broken_s = _SyncChunks([b"x"])
    r_broken_s = _BrokenDecoderResp(302, stream=st_broken_s)
    with pytest.raises(RuntimeError, match="broken-decoder"):
        r_broken_s._read_bounded(65_536)
    assert r_broken_s.is_closed is True
    assert st_broken_s.closed is True

    st_broken_a = _AsyncChunks([b"x"])
    r_broken_a = _BrokenDecoderResp(302, stream=st_broken_a)
    with pytest.raises(RuntimeError, match="broken-decoder"):
        await r_broken_a._aread_bounded(65_536)
    assert r_broken_a.is_closed is True
    assert st_broken_a.closed is True

    # 6. Pre-buffered _content on still-open response closes cleanly without clobbering
    st_pre_s = _SyncChunks([b"x"])
    r_pre_s = httpx.Response(302, stream=st_pre_s)
    r_pre_s._content = b"already"
    r_pre_s._read_bounded(10)
    assert r_pre_s.is_closed is True
    assert r_pre_s.content == b"already"

    st_pre_a = _AsyncChunks([b"x"])
    r_pre_a = httpx.Response(302, stream=st_pre_a)
    r_pre_a._content = b"already"
    await r_pre_a._aread_bounded(10)
    assert r_pre_a.is_closed is True
    assert r_pre_a.content == b"already"

    # 7. Custom Auth with requires_response_body=True preserves >64 KiB body
    class _BodyReadingAuth(httpx.Auth):
        requires_response_body = True

        def auth_flow(
            self, request: httpx.Request
        ) -> typing.Generator[httpx.Request, httpx.Response, None]:
            resp = yield request
            assert resp.status_code == 401
            assert len(resp.content) == 70_000
            request.headers["X-Authed"] = "yes"
            yield request

    def _auth_sync_handler(req: httpx.Request) -> httpx.Response:
        if "x-authed" not in req.headers:
            return httpx.Response(401, stream=_SyncChunks([b"B" * 70_000]))
        return httpx.Response(200, content=b"ok")

    async def _auth_async_handler(req: httpx.Request) -> httpx.Response:
        if "x-authed" not in req.headers:
            return httpx.Response(401, stream=_AsyncChunks([b"B" * 70_000]))
        return httpx.Response(200, content=b"ok")

    with httpx.Client(
        transport=httpx.MockTransport(_auth_sync_handler),
        auth=_BodyReadingAuth(),
        trust_env=False,
    ) as sc:
        r_body_s = sc.get("https://example.test/auth")
        assert r_body_s.status_code == 200
        assert len(r_body_s.history[0].content) == 70_000

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_auth_async_handler),
        auth=_BodyReadingAuth(),
        trust_env=False,
    ) as ac:
        r_body_a = await ac.get("https://example.test/auth")
        assert r_body_a.status_code == 200
        assert len(r_body_a.history[0].content) == 70_000


@pytest.mark.anyio
@pytest.mark.parametrize(
    "location",
    ["/target", "https://other.example.test/target"],
    ids=["same-origin", "cross-origin"],
)
async def test_pr49e_303_see_other_strips_get_request_body_and_headers_parity(
    location: str,
) -> None:
    body_headers = {
        "Content-Type": "application/json",
        "Content-Encoding": "gzip",
        "Content-Language": "en",
        "Content-Location": "/orig",
        "Content-Range": "bytes 0-5/6",
        "Content-MD5": "Q2hlY2sgSW50ZWdyaXR5IQ==",
        "Content-Digest": "sha-256=:AAAA:",
        "Expect": "100-continue",
        "X-Keep": "present",
    }
    forbidden = (
        "content-length",
        "transfer-encoding",
        "content-type",
        "content-encoding",
        "content-language",
        "content-location",
        "content-range",
        "content-md5",
        "content-digest",
        "expect",
    )

    sync_seen: list[tuple[str, httpx.Headers, bytes]] = []

    def _sync_303(req: httpx.Request) -> httpx.Response:
        body = req.read()
        sync_seen.append((req.method, req.headers.copy(), body))
        if req.url.path == "/start":
            return httpx.Response(303, headers={"Location": location})
        return httpx.Response(200, content=b"ok")

    gen_closed_s = False

    def _sync_gen() -> typing.Iterator[bytes]:
        nonlocal gen_closed_s
        try:
            yield b"secret-get-body"
        finally:
            gen_closed_s = True

    with httpx.Client(
        transport=httpx.MockTransport(_sync_303),
        follow_redirects=True,
        trust_env=False,
    ) as sc:
        r_s = sc.request(
            "GET",
            "https://origin.example.test/start",
            content=b"secret-get-body",
            headers=body_headers,
        )
        assert r_s.status_code == 200
        # Also test streaming GET body -> 303 closes stream & sends empty body
        r_s_stream = sc.request(
            "GET",
            "https://origin.example.test/start",
            content=_sync_gen(),
            headers={"Content-Type": "text/plain"},
        )
        assert r_s_stream.status_code == 200
        assert gen_closed_s is True
        # HEAD -> 303 remains HEAD
        r_s_head = sc.head("https://origin.example.test/start")
        assert r_s_head.status_code == 200

    async_seen: list[tuple[str, httpx.Headers, bytes]] = []

    async def _async_303(req: httpx.Request) -> httpx.Response:
        body = await req.aread()
        async_seen.append((req.method, req.headers.copy(), body))
        if req.url.path == "/start":
            return httpx.Response(303, headers={"Location": location})
        return httpx.Response(200, content=b"ok")

    gen_closed_a = False

    async def _async_gen() -> typing.AsyncIterator[bytes]:
        nonlocal gen_closed_a
        try:
            yield b"secret-get-body"
        finally:
            gen_closed_a = True

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_async_303),
        follow_redirects=True,
        trust_env=False,
    ) as ac:
        r_a = await ac.request(
            "GET",
            "https://origin.example.test/start",
            content=b"secret-get-body",
            headers=body_headers,
        )
        assert r_a.status_code == 200
        r_a_stream = await ac.request(
            "GET",
            "https://origin.example.test/start",
            content=_async_gen(),
            headers={"Content-Type": "text/plain"},
        )
        assert r_a_stream.status_code == 200
        assert gen_closed_a is True
        r_a_head = await ac.head("https://origin.example.test/start")
        assert r_a_head.status_code == 200

    # Redirected GET hops (index 1 for bytes, index 3 for stream) strip body/headers
    for seen in (sync_seen, async_seen):
        for hop_idx in (1, 3):
            method, hdrs, body = seen[hop_idx]
            assert method == "GET"
            assert body == b""
            for h_name in forbidden:
                assert h_name not in hdrs
        assert seen[1][1]["x-keep"] == "present"
        assert seen[5][0] == "HEAD"
