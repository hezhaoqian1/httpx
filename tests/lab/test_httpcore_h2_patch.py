from __future__ import annotations

import collections
import gc
import hashlib
import importlib.util
import pathlib
import shutil
import subprocess
import sys
import threading
import time
import types
import typing

import anyio
import h2.config
import h2.connection
import h2.events
import h2.settings
import httpcore
import httpcore._async.http2
import httpcore._sync.http2
import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
PATCH_DIR = REPO_ROOT / "benchmarks" / "lab" / "patches"
D4_PATCH = PATCH_DIR / "httpcore_h2_upload_and_hol.patch"
D3_PATCH = PATCH_DIR / "httpcore_o1_connection_pool.patch"
HTTPCORE_PKG_DIR = pathlib.Path(httpcore.__file__).resolve().parent


def _sha256(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _run_git_apply(
    patch_path: pathlib.Path, cwd: pathlib.Path, *extra_args: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "apply", *extra_args, str(patch_path)],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )


def _apply_d4_to_isolated_copy(
    tmp_path: pathlib.Path,
) -> tuple[pathlib.Path, pathlib.Path]:
    for rel in ("_async/http2.py", "_sync/http2.py"):
        dst = tmp_path / "httpcore" / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(HTTPCORE_PKG_DIR / rel, dst)

    check_res = _run_git_apply(D4_PATCH, tmp_path, "--whitespace=error", "--check")
    assert check_res.returncode == 0, check_res.stderr

    apply_res = _run_git_apply(D4_PATCH, tmp_path)
    assert apply_res.returncode == 0, apply_res.stderr

    reverse_res = _run_git_apply(D4_PATCH, tmp_path, "-R", "--check")
    assert reverse_res.returncode == 0, reverse_res.stderr
    return (
        tmp_path / "httpcore" / "_async" / "http2.py",
        tmp_path / "httpcore" / "_sync" / "http2.py",
    )


def _load_isolated_http2_module(
    module_name: str, file_path: pathlib.Path
) -> types.ModuleType:
    spec = importlib.util.spec_from_file_location(module_name, file_path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(module_name, None)
    return module


class _AsyncByteIter:
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk


class _SyncByteIter:
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    def __iter__(self) -> typing.Iterator[bytes]:
        yield from self._chunks


class _EchoH2ServerCore:
    """In-memory RFC 9113 HTTP/2 server state machine for deterministic tests."""

    def __init__(
        self,
        *,
        auto_reply: bool = True,
        send_64k_body: int = 0,
        hold_window_updates: bool = False,
    ) -> None:
        self.conn = h2.connection.H2Connection(
            config=h2.config.H2Configuration(client_side=False)
        )
        self.conn.initiate_connection()
        self.auto_reply = auto_reply
        self.send_64k_body = send_64k_body
        self.hold_window_updates = hold_window_updates
        self.received_bodies: dict[int, bytearray] = {}
        self.stream_by_path: dict[bytes, int] = {}
        self.stream_window_updates: list[int] = []
        self.ended_streams: list[int] = []
        self.pending_outbound: collections.deque[bytes] = collections.deque()
        self.pending_outbound.append(self.conn.data_to_send())

    def feed_client_bytes(self, data: bytes) -> list[h2.events.Event]:
        events = self.conn.receive_data(data)
        for ev in events:
            if isinstance(ev, h2.events.RequestReceived):
                self.received_bodies[ev.stream_id] = bytearray()
                for k, v in ev.headers:
                    if k == b":path":
                        self.stream_by_path[v] = ev.stream_id
            elif isinstance(ev, h2.events.WindowUpdated) and ev.stream_id != 0:
                self.stream_window_updates.append(ev.stream_id)
            elif isinstance(ev, h2.events.DataReceived):
                self.received_bodies[ev.stream_id].extend(ev.data)
                if not self.hold_window_updates:
                    self.conn.acknowledge_received_data(
                        ev.flow_controlled_length, ev.stream_id
                    )
            elif isinstance(ev, h2.events.StreamEnded):
                self.ended_streams.append(ev.stream_id)
                if self.auto_reply:
                    self._queue_default_response(ev.stream_id)
        out = self.conn.data_to_send()
        if out:
            self.pending_outbound.append(out)
        return events

    def _queue_default_response(self, stream_id: int) -> None:
        if self.send_64k_body > 0:
            payload = b"Z" * self.send_64k_body
            self.conn.send_headers(
                stream_id,
                [(b":status", b"200"), (b"content-length", str(len(payload)).encode())],
            )
            self._send_flow_controlled(stream_id, payload)
        else:
            body_len = len(self.received_bodies.get(stream_id, b""))
            reply = f"ok:{stream_id}:{body_len}".encode("ascii")
            self.conn.send_headers(
                stream_id,
                [(b":status", b"200"), (b"content-length", str(len(reply)).encode())],
            )
            self.conn.send_data(stream_id, reply, end_stream=True)

    def _send_flow_controlled(self, stream_id: int, payload: bytes) -> None:
        view = memoryview(payload)
        off = 0
        total = len(view)
        while off < total:
            win = self.conn.local_flow_control_window(stream_id)
            mfs = self.conn.max_outbound_frame_size
            step = min(total - off, win, mfs)
            if step == 0:
                self._unsent: tuple[int, bytes] | None = (
                    stream_id,
                    view[off:].tobytes(),
                )
                return
            end = off + step == total
            self.conn.send_data(
                stream_id, view[off : off + step].tobytes(), end_stream=end
            )
            off += step

    def flush_unsent_if_any(self) -> None:
        unsent = getattr(self, "_unsent", None)
        if unsent is None:
            return
        sid, remaining = unsent
        self._unsent = None
        self._send_flow_controlled(sid, remaining)
        out = self.conn.data_to_send()
        if out:
            self.pending_outbound.append(out)


def _drain_outbound(pending: collections.deque[bytes], max_bytes: int) -> bytes:
    buf = bytearray()
    while pending and len(buf) < max_bytes:
        head = pending.popleft()
        need = max_bytes - len(buf)
        if len(head) <= need:
            buf.extend(head)
        else:
            buf.extend(head[:need])
            pending.appendleft(head[need:])
    return bytes(buf)


class _InMemoryAsyncH2Stream(httpcore.AsyncNetworkStream):
    def __init__(self, server: _EchoH2ServerCore) -> None:
        self.server = server
        self.write_calls = 0
        self.empty_write_calls = 0
        self.closed = False
        self._eof = False
        self._wake = anyio.Event()
        self._wake.set()

    def push_server_bytes(self, data: bytes) -> None:
        assert data
        self.server.pending_outbound.append(data)
        self._wake.set()

    def push_eof(self) -> None:
        self._eof = True
        self._wake.set()

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        while not self.server.pending_outbound and not self._eof:
            self._wake = anyio.Event()
            try:
                with anyio.fail_after(timeout):
                    await self._wake.wait()
            except TimeoutError:
                raise httpcore.ReadTimeout("in-memory read timeout") from None
        if not self.server.pending_outbound:
            return b""
        return _drain_outbound(self.server.pending_outbound, max_bytes)

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        _ = timeout
        self.write_calls += 1
        if not buffer:
            self.empty_write_calls += 1
            return
        self.server.feed_client_bytes(buffer)
        self.server.flush_unsent_if_any()
        if self.server.pending_outbound:
            self._wake.set()

    async def aclose(self) -> None:
        self.closed = True
        self.push_eof()


class _InMemorySyncH2Stream(httpcore.NetworkStream):
    def __init__(self, server: _EchoH2ServerCore) -> None:
        self.server = server
        self.write_calls = 0
        self.empty_write_calls = 0
        self.closed = False

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        _ = timeout
        if not self.server.pending_outbound:
            return b""
        return _drain_outbound(self.server.pending_outbound, max_bytes)

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        _ = timeout
        self.write_calls += 1
        if not buffer:
            self.empty_write_calls += 1
            return
        self.server.feed_client_bytes(buffer)
        self.server.flush_unsent_if_any()

    def close(self) -> None:
        self.closed = True


def test_d4_patch_applies_cleanly_composes_with_d3_and_preserves_venv(
    tmp_path: pathlib.Path,
) -> None:
    assert D4_PATCH.is_file()
    assert D3_PATCH.is_file()

    async_src = HTTPCORE_PKG_DIR / "_async" / "http2.py"
    sync_src = HTTPCORE_PKG_DIR / "_sync" / "http2.py"
    async_before = _sha256(async_src)
    sync_before = _sha256(sync_src)

    patched_async, patched_sync = _apply_d4_to_isolated_copy(tmp_path / "d4")
    async_mod = _load_isolated_http2_module(
        "httpcore._async._lab_d4_check", patched_async
    )
    sync_mod = _load_isolated_http2_module("httpcore._sync._lab_d4_check", patched_sync)

    for cls in (async_mod.AsyncHTTP2Connection, sync_mod.HTTP2Connection):
        assert cls.READ_NUM_BYTES == 256 * 1024
        assert cls.MAX_INBOUND_FRAME_SIZE == 65536
        assert cls.READ_NUM_BYTES >= cls.MAX_INBOUND_FRAME_SIZE + 9
        assert cls.INITIAL_STREAM_WINDOW_SIZE == 4 * 1024 * 1024
        assert cls.INITIAL_STREAM_WINDOW_SIZE < 2**24

    # Verify D4 composes cleanly with D3 (zero overlap on isolated package copy)
    composed_root = tmp_path / "composed"
    shutil.copytree(HTTPCORE_PKG_DIR, composed_root / "httpcore")
    assert _run_git_apply(D3_PATCH, composed_root, "--check").returncode == 0
    assert _run_git_apply(D3_PATCH, composed_root).returncode == 0
    assert _run_git_apply(D4_PATCH, composed_root, "--check").returncode == 0
    assert _run_git_apply(D4_PATCH, composed_root).returncode == 0

    assert _sha256(async_src) == async_before
    assert _sha256(sync_src) == sync_before


@pytest.mark.anyio
async def test_d4_upload_m2_zero_empty_writes_c1_and_no_per_stream_wu_c2(
    tmp_path: pathlib.Path,
) -> None:
    patched_async, patched_sync = _apply_d4_to_isolated_copy(tmp_path)
    async_mod = _load_isolated_http2_module(
        "httpcore._async._lab_d4_upload", patched_async
    )
    sync_mod = _load_isolated_http2_module(
        "httpcore._sync._lab_d4_upload", patched_sync
    )
    origin = httpcore.Origin(b"https", b"example.test", 443)
    payload_2mb = bytes((i * 17) % 256 for i in range(2 * 1024 * 1024))

    async def _run_async_upload(
        conn_cls: type[typing.Any], body: bytes
    ) -> tuple[float, int, int, list[int]]:
        server = _EchoH2ServerCore()
        stream = _InMemoryAsyncH2Stream(server)
        conn = conn_cls(origin=origin, stream=stream)
        # GET first to verify C2 zero per-stream WINDOW_UPDATE
        get_req = httpcore.Request(
            b"GET", b"https://example.test/ping", headers=[(b"host", b"example.test")]
        )
        get_resp = await conn.handle_async_request(get_req)
        assert await get_resp.aread() == b"ok:1:0"

        post_req = httpcore.Request(
            b"POST",
            b"https://example.test/upload",
            headers=[
                (b"host", b"example.test"),
                (b"content-length", str(len(body)).encode()),
            ],
            content=_AsyncByteIter([b"", body]),
        )
        t0 = time.perf_counter()
        post_resp = await conn.handle_async_request(post_req)
        reply = await post_resp.aread()
        elapsed = time.perf_counter() - t0
        assert reply == f"ok:3:{len(body)}".encode("ascii")
        assert bytes(server.received_bodies[3]) == body
        await conn.aclose()
        return (
            elapsed,
            stream.write_calls,
            stream.empty_write_calls,
            server.stream_window_updates,
        )

    gc.collect()
    stock_t, stock_writes, stock_empty, stock_wu = await _run_async_upload(
        httpcore._async.http2.AsyncHTTP2Connection, payload_2mb
    )
    gc.collect()
    patch_t, patch_writes, patch_empty, patch_wu = await _run_async_upload(
        async_mod.AsyncHTTP2Connection, payload_2mb
    )
    assert stock_empty > 0
    assert patch_empty == 0
    assert patch_writes * 4 <= stock_writes
    assert 1 in stock_wu and 1 not in patch_wu
    assert patch_t < stock_t

    # Sync HTTP2Connection parity (stock vs patched: GET + 1 MiB POST + EOF)
    payload_1mb = payload_2mb[: 1024 * 1024]

    def _run_sync_upload(conn_cls: type[typing.Any]) -> tuple[int, int, list[int]]:
        s_srv = _EchoH2ServerCore()
        s_st = _InMemorySyncH2Stream(s_srv)
        s_conn = conn_cls(origin=origin, stream=s_st)
        s_get = s_conn.handle_request(
            httpcore.Request(
                b"GET",
                b"https://example.test/ping",
                headers=[(b"host", b"example.test")],
            )
        )
        assert s_get.read() == b"ok:1:0"
        s_post = s_conn.handle_request(
            httpcore.Request(
                b"POST",
                b"https://example.test/up",
                headers=[
                    (b"host", b"example.test"),
                    (b"content-length", str(len(payload_1mb)).encode()),
                ],
                content=_SyncByteIter([b"", payload_1mb]),
            )
        )
        assert s_post.read() == f"ok:3:{len(payload_1mb)}".encode("ascii")
        assert bytes(s_srv.received_bodies[3]) == payload_1mb
        s_conn.close()
        return s_st.write_calls, s_st.empty_write_calls, s_srv.stream_window_updates

    stock_sw, stock_se, stock_swu = _run_sync_upload(
        httpcore._sync.http2.HTTP2Connection
    )
    patch_sw, patch_se, patch_swu = _run_sync_upload(sync_mod.HTTP2Connection)
    assert stock_se > 0 and patch_se == 0
    assert patch_sw * 3 <= stock_sw
    assert 1 in stock_swu and 1 not in patch_swu

    eof_srv = _EchoH2ServerCore(auto_reply=False)
    eof_conn = sync_mod.HTTP2Connection(
        origin=origin, stream=_InMemorySyncH2Stream(eof_srv)
    )
    with pytest.raises(httpcore.RemoteProtocolError):
        eof_conn.handle_request(
            httpcore.Request(
                b"GET",
                b"https://example.test/eof",
                headers=[(b"host", b"example.test")],
            )
        )
    eof_conn.close()


@pytest.mark.anyio
async def test_d4_64k_inbound_frame_and_multi_mb_window_replenishment_c3(
    tmp_path: pathlib.Path,
) -> None:
    patched_async, patched_sync = _apply_d4_to_isolated_copy(tmp_path)
    async_mod = _load_isolated_http2_module("httpcore._async._lab_d4_c3", patched_async)
    sync_mod = _load_isolated_http2_module("httpcore._sync._lab_d4_c3", patched_sync)
    origin = httpcore.Origin(b"https", b"example.test", 443)

    # 1. Coalesced SETTINGS ACK + 65,536-byte DATA frame (FrameTooLargeError guard)
    server_64k = _EchoH2ServerCore(send_64k_body=65536)
    stream_64k = _InMemoryAsyncH2Stream(server_64k)
    conn_64k = async_mod.AsyncHTTP2Connection(origin=origin, stream=stream_64k)
    resp = await conn_64k.handle_async_request(
        httpcore.Request(
            b"GET", b"https://example.test/64k", headers=[(b"host", b"example.test")]
        )
    )
    data = await resp.aread()
    assert data == b"Z" * 65536
    assert server_64k.conn.max_outbound_frame_size == 65536
    await conn_64k.aclose()

    # 2. 5 MiB download (> 4 MiB INITIAL_STREAM_WINDOW_SIZE) triggers WINDOW_UPDATE
    size_5mb = 5 * 1024 * 1024
    server_5m = _EchoH2ServerCore(send_64k_body=size_5mb)
    stream_5m = _InMemoryAsyncH2Stream(server_5m)
    conn_5m = async_mod.AsyncHTTP2Connection(origin=origin, stream=stream_5m)
    resp_5m = await conn_5m.handle_async_request(
        httpcore.Request(
            b"GET", b"https://example.test/5m", headers=[(b"host", b"example.test")]
        )
    )
    body_5m = await resp_5m.aread()
    assert len(body_5m) == size_5mb
    assert stream_5m.empty_write_calls == 0
    await conn_5m.aclose()

    # 3. Sync 64 KiB frame parity
    sync_64k = _EchoH2ServerCore(send_64k_body=65536)
    sync_conn = sync_mod.HTTP2Connection(
        origin=origin, stream=_InMemorySyncH2Stream(sync_64k)
    )
    s_resp = sync_conn.handle_request(
        httpcore.Request(
            b"GET", b"https://example.test/64k", headers=[(b"host", b"example.test")]
        )
    )
    assert s_resp.read() == b"Z" * 65536
    sync_conn.close()


@pytest.mark.anyio
async def test_d4_reader_coordinator_hol_timeout_cancel_flow_goaway_and_rst_m1(
    tmp_path: pathlib.Path,
) -> None:
    patched_async, _ = _apply_d4_to_isolated_copy(tmp_path)
    async_mod = _load_isolated_http2_module("httpcore._async._lab_d4_m1", patched_async)
    origin = httpcore.Origin(b"https", b"example.test", 443)

    # --- (a) HoL elimination + (b) per-stream ReadTimeout isolation ---
    srv = _EchoH2ServerCore(auto_reply=False)
    st = _InMemoryAsyncH2Stream(srv)
    conn = async_mod.AsyncHTTP2Connection(origin=origin, stream=st)

    # Warm up connection & apply remote MAX_CONCURRENT_STREAMS=100
    warm_req = httpcore.Request(
        b"GET", b"https://example.test/warm", headers=[(b"host", b"example.test")]
    )

    async def _warm() -> None:
        while 1 not in srv.ended_streams:
            await anyio.sleep(0.002)
        srv.conn.send_headers(1, [(b":status", b"200")])
        srv.conn.send_data(1, b"warm", end_stream=True)
        st.push_server_bytes(srv.conn.data_to_send())

    async with anyio.create_task_group() as tg:
        tg.start_soon(_warm)
        r_warm = await conn.handle_async_request(warm_req)
        assert await r_warm.aread() == b"warm"

    # --- (a) HoL elimination: fast stream finishes while slow stream stays pending ---
    order: list[str] = []
    release_slow = anyio.Event()

    async def _run_req(
        tag: str, path: bytes, read_timeout: float | None = 5.0
    ) -> bytes:
        req = httpcore.Request(
            b"GET",
            b"https://example.test" + path,
            headers=[(b"host", b"example.test")],
            extensions={"timeout": {"read": read_timeout}},
        )
        resp = await conn.handle_async_request(req)
        body: bytes = await resp.aread()
        order.append(tag)
        return body

    results: dict[str, bytes] = {}

    async def _drive_hol() -> None:
        while not ({b"/slow", b"/fast"} <= set(srv.stream_by_path)) or not (
            {srv.stream_by_path[b"/slow"], srv.stream_by_path[b"/fast"]}
            <= set(srv.ended_streams)
        ):
            await anyio.sleep(0.002)
        fast_sid = srv.stream_by_path[b"/fast"]
        slow_sid = srv.stream_by_path[b"/slow"]
        # Deliver ONLY fast stream while slow stream stays pending!
        srv.conn.send_headers(fast_sid, [(b":status", b"200")])
        srv.conn.send_data(fast_sid, b"fast-5", end_stream=True)
        st.push_server_bytes(srv.conn.data_to_send())
        await release_slow.wait()
        srv.conn.send_headers(slow_sid, [(b":status", b"200")])
        srv.conn.send_data(slow_sid, b"slow-3", end_stream=True)
        st.push_server_bytes(srv.conn.data_to_send())

    async def _task_slow() -> None:
        results["slow"] = await _run_req("slow", b"/slow", read_timeout=5.0)

    async def _task_fast() -> None:
        results["fast"] = await _run_req("fast", b"/fast", read_timeout=5.0)
        # Fast stream MUST finish while slow stream is still blocked!
        assert "slow" not in results
        release_slow.set()

    async with anyio.create_task_group() as tg:
        tg.start_soon(_drive_hol)
        tg.start_soon(_task_slow)
        tg.start_soon(_task_fast)

    assert results == {"fast": b"fast-5", "slow": b"slow-3"}
    assert order == ["fast", "slow"]

    # --- (b) Waiter per-stream ReadTimeout isolation (no PoolTimeout, no poison) ---
    timeout_exc: BaseException | None = None
    long_body = b""
    release_long = anyio.Event()

    async def _task_long_reader() -> None:
        nonlocal long_body
        long_body = await _run_req("long", b"/long", read_timeout=5.0)

    async def _task_short_waiter() -> None:
        nonlocal timeout_exc
        # Ensure /long is already the active reader before /short waits
        while (
            b"/long" not in srv.stream_by_path
            or srv.stream_by_path[b"/long"] not in srv.ended_streams
            or not conn._reader_active
        ):
            await anyio.sleep(0.002)
        try:
            await _run_req("short", b"/short", read_timeout=0.03)
        except BaseException as exc:
            timeout_exc = exc
        finally:
            release_long.set()

    async def _drive_timeout_isolation() -> None:
        await release_long.wait()
        long_sid = srv.stream_by_path[b"/long"]
        srv.conn.send_headers(long_sid, [(b":status", b"200")])
        srv.conn.send_data(long_sid, b"long-7", end_stream=True)
        st.push_server_bytes(srv.conn.data_to_send())

    async with anyio.create_task_group() as tg:
        tg.start_soon(_drive_timeout_isolation)
        tg.start_soon(_task_long_reader)
        tg.start_soon(_task_short_waiter)

    assert isinstance(timeout_exc, httpcore.ReadTimeout)
    assert long_body == b"long-7"

    # --- (c) Active reader cancellation promotes waiting sibling ---
    cancel_scope = anyio.CancelScope()
    promoted_body: bytes = b""

    async def _reader_to_cancel() -> None:
        with cancel_scope:
            await _run_req("cancel-me", b"/cancel", read_timeout=5.0)

    async def _waiting_sibling() -> None:
        nonlocal promoted_body
        # Ensure /cancel is already active reader before /promoted waits
        while (
            b"/cancel" not in srv.stream_by_path
            or srv.stream_by_path[b"/cancel"] not in srv.ended_streams
            or not conn._reader_active
        ):
            await anyio.sleep(0.002)
        promoted_body = await _run_req("promoted", b"/promoted", read_timeout=5.0)

    async def _drive_cancel() -> None:
        while (
            b"/promoted" not in srv.stream_by_path
            or srv.stream_by_path[b"/promoted"] not in conn._stream_waiters
        ):
            await anyio.sleep(0.002)
        cancel_scope.cancel()
        prom_sid = srv.stream_by_path[b"/promoted"]
        while prom_sid in conn._stream_waiters:
            await anyio.sleep(0.002)
        srv.conn.send_headers(prom_sid, [(b":status", b"200")])
        srv.conn.send_data(prom_sid, b"promoted-ok", end_stream=True)
        st.push_server_bytes(srv.conn.data_to_send())

    async with anyio.create_task_group() as tg:
        tg.start_soon(_drive_cancel)
        tg.start_soon(_reader_to_cancel)
        tg.start_soon(_waiting_sibling)

    assert promoted_body == b"promoted-ok"

    # --- (d) Concurrent flow-controlled upload (_flow_waiters) + sibling GET ---
    srv.hold_window_updates = True
    big_up = b"U" * 100_000  # > 65,535 default server stream window
    flow_results: dict[str, bytes] = {}

    async def _task_upload() -> None:
        req = httpcore.Request(
            b"POST",
            b"https://example.test/flow",
            headers=[
                (b"host", b"example.test"),
                (b"content-length", str(len(big_up)).encode()),
            ],
            content=_AsyncByteIter([big_up]),
            extensions={"timeout": {"read": 5.0}},
        )
        resp = await conn.handle_async_request(req)
        flow_results["up"] = await resp.aread()

    async def _task_sib_get() -> None:
        flow_results["get"] = await _run_req("sib-get", b"/sib", read_timeout=5.0)

    async def _drive_flow() -> None:
        while (
            not ({b"/flow", b"/sib"} <= set(srv.stream_by_path))
            or len(srv.received_bodies.get(srv.stream_by_path[b"/flow"], b"")) < 65535
            or srv.stream_by_path[b"/sib"] not in srv.ended_streams
            or not conn._reader_active
        ):
            await anyio.sleep(0.002)
        up_sid = srv.stream_by_path[b"/flow"]
        sib_sid = srv.stream_by_path[b"/sib"]
        # Reply to sibling GET + release flow-control WINDOW_UPDATE for upload
        srv.hold_window_updates = False
        srv.conn.acknowledge_received_data(len(srv.received_bodies[up_sid]), up_sid)
        srv.conn.send_headers(sib_sid, [(b":status", b"200")])
        srv.conn.send_data(sib_sid, b"sib-ok", end_stream=True)
        st.push_server_bytes(srv.conn.data_to_send())
        while up_sid not in srv.ended_streams:
            await anyio.sleep(0.002)
        srv.conn.send_headers(up_sid, [(b":status", b"200")])
        srv.conn.send_data(up_sid, b"up-ok", end_stream=True)
        st.push_server_bytes(srv.conn.data_to_send())

    async with anyio.create_task_group() as tg:
        tg.start_soon(_drive_flow)
        tg.start_soon(_task_upload)
        tg.start_soon(_task_sib_get)

    assert flow_results == {"get": b"sib-ok", "up": b"up-ok"}
    assert len(srv.received_bodies[srv.stream_by_path[b"/flow"]]) == len(big_up)

    # --- (d2) Findings #1 & #2: RST_STREAM on flow-blocked upload + 2nd uploader ---
    # Ensures reset uploader raises RemoteProtocolError immediately without poisoning
    # healthy sibling GET or stranding a second flow-blocked uploader in _flow_waiters.
    srv.hold_window_updates = True
    rst_up_exc: BaseException | None = None
    d2_results: dict[str, bytes] = {}

    async def _task_slow_get2() -> None:
        d2_results["slow2"] = await _run_req("slow2", b"/slow2", read_timeout=1.5)

    async def _task_rst_upload() -> None:
        nonlocal rst_up_exc
        while (
            b"/slow2" not in srv.stream_by_path
            or srv.stream_by_path[b"/slow2"] not in srv.ended_streams
            or not conn._reader_active
        ):
            await anyio.sleep(0.002)
        req = httpcore.Request(
            b"POST",
            b"https://example.test/rstup",
            headers=[
                (b"host", b"example.test"),
                (b"content-length", str(len(big_up)).encode()),
            ],
            content=_AsyncByteIter([big_up]),
            extensions={"timeout": {"read": 0.25}},
        )
        try:
            await conn.handle_async_request(req)
        except BaseException as exc:
            rst_up_exc = exc

    async def _task_second_upload() -> None:
        while len(conn._flow_waiters) < 1:
            await anyio.sleep(0.002)
        req = httpcore.Request(
            b"POST",
            b"https://example.test/up2",
            headers=[
                (b"host", b"example.test"),
                (b"content-length", str(len(big_up)).encode()),
            ],
            content=_AsyncByteIter([big_up]),
            extensions={"timeout": {"read": 5.0}},
        )
        resp = await conn.handle_async_request(req)
        d2_results["up2"] = await resp.aread()

    async def _drive_d2() -> None:
        while len(conn._flow_waiters) < 2:
            await anyio.sleep(0.002)
        rst_up_sid = srv.stream_by_path[b"/rstup"]
        up2_sid = srv.stream_by_path[b"/up2"]
        slow2_sid = srv.stream_by_path[b"/slow2"]
        # First reply ONLY to /slow2 (woke_flow=False): promotes 1st flow waiter
        # without dropping the reader baton (Finding #1).
        srv.conn.send_headers(slow2_sid, [(b":status", b"200")])
        srv.conn.send_data(slow2_sid, b"slow2-ok", end_stream=True)
        st.push_server_bytes(srv.conn.data_to_send())
        while "slow2" not in d2_results:
            await anyio.sleep(0.002)
        # Now send RST_STREAM for /rstup (no WINDOW_UPDATE for /rstup!) and
        # replenish window for /up2 (Finding #2).
        srv.hold_window_updates = False
        srv.conn.reset_stream(rst_up_sid)
        srv.conn.acknowledge_received_data(len(srv.received_bodies[up2_sid]), up2_sid)
        st.push_server_bytes(srv.conn.data_to_send())
        while up2_sid not in srv.ended_streams:
            await anyio.sleep(0.002)
        srv.conn.send_headers(up2_sid, [(b":status", b"200")])
        srv.conn.send_data(up2_sid, b"up2-ok", end_stream=True)
        st.push_server_bytes(srv.conn.data_to_send())

    async with anyio.create_task_group() as tg:
        tg.start_soon(_drive_d2)
        tg.start_soon(_task_slow_get2)
        tg.start_soon(_task_rst_upload)
        tg.start_soon(_task_second_upload)

    assert isinstance(rst_up_exc, httpcore.RemoteProtocolError)
    assert d2_results == {"slow2": b"slow2-ok", "up2": b"up2-ok"}
    assert len(srv.received_bodies[srv.stream_by_path[b"/up2"]]) == len(big_up)

    # --- (e) RST_STREAM on one stream leaves sibling healthy ---
    rst_exc: BaseException | None = None
    rst_sib_body = b""

    async def _task_rst() -> None:
        nonlocal rst_exc
        try:
            await _run_req("rst", b"/rst", read_timeout=5.0)
        except BaseException as exc:
            rst_exc = exc

    async def _task_rst_sib() -> None:
        nonlocal rst_sib_body
        rst_sib_body = await _run_req("rst-sib", b"/rst-sib", read_timeout=5.0)

    async def _drive_rst() -> None:
        while not ({b"/rst", b"/rst-sib"} <= set(srv.stream_by_path)) or not (
            {srv.stream_by_path[b"/rst"], srv.stream_by_path[b"/rst-sib"]}
            <= set(srv.ended_streams)
        ):
            await anyio.sleep(0.002)
        rst_sid = srv.stream_by_path[b"/rst"]
        sib_sid = srv.stream_by_path[b"/rst-sib"]
        srv.conn.reset_stream(rst_sid)
        srv.conn.send_headers(sib_sid, [(b":status", b"200")])
        srv.conn.send_data(sib_sid, b"after-rst", end_stream=True)
        st.push_server_bytes(srv.conn.data_to_send())

    async with anyio.create_task_group() as tg:
        tg.start_soon(_drive_rst)
        tg.start_soon(_task_rst)
        tg.start_soon(_task_rst_sib)

    assert isinstance(rst_exc, httpcore.RemoteProtocolError)
    assert rst_sib_body == b"after-rst"

    # --- (f) Graceful GOAWAY: <= last_stream_id finishes, > raises Unavailable ---
    goaway_ok = b""
    goaway_rejected: BaseException | None = None

    async def _task_ga_ok() -> None:
        nonlocal goaway_ok
        goaway_ok = await _run_req("ga-ok", b"/ga-ok", read_timeout=5.0)

    async def _task_ga_rej() -> None:
        nonlocal goaway_rejected
        # Ensure /ga-ok receives the lower stream_id before /ga-rej
        while (
            b"/ga-ok" not in srv.stream_by_path
            or srv.stream_by_path[b"/ga-ok"] not in srv.ended_streams
        ):
            await anyio.sleep(0.002)
        try:
            await _run_req("ga-rej", b"/ga-rej", read_timeout=5.0)
        except BaseException as exc:
            goaway_rejected = exc

    async def _drive_goaway() -> None:
        while (
            b"/ga-rej" not in srv.stream_by_path
            or srv.stream_by_path[b"/ga-rej"] not in srv.ended_streams
        ):
            await anyio.sleep(0.002)
        ok_sid = srv.stream_by_path[b"/ga-ok"]
        srv.conn.send_headers(ok_sid, [(b":status", b"200")])
        srv.conn.send_data(ok_sid, b"graceful-23", end_stream=True)
        srv.conn.close_connection(error_code=0, last_stream_id=ok_sid)
        st.push_server_bytes(srv.conn.data_to_send())

    async with anyio.create_task_group() as tg:
        tg.start_soon(_drive_goaway)
        tg.start_soon(_task_ga_ok)
        tg.start_soon(_task_ga_rej)

    assert goaway_ok == b"graceful-23"
    assert isinstance(goaway_rejected, httpcore.ConnectionNotAvailable)

    # --- (g) Active-reader EOF (_read_exception) wakes all waiting streams ---
    srv2 = _EchoH2ServerCore(auto_reply=False)
    st2 = _InMemoryAsyncH2Stream(srv2)
    conn2 = async_mod.AsyncHTTP2Connection(origin=origin, stream=st2)

    async def _warm2() -> None:
        while 1 not in srv2.ended_streams:
            await anyio.sleep(0.002)
        srv2.conn.send_headers(1, [(b":status", b"200")])
        srv2.conn.send_data(1, b"ok", end_stream=True)
        st2.push_server_bytes(srv2.conn.data_to_send())

    async with anyio.create_task_group() as tg:
        tg.start_soon(_warm2)
        rw = await conn2.handle_async_request(warm_req)
        assert await rw.aread() == b"ok"

    eof_excs: list[BaseException] = []

    async def _wait_eof(path: bytes) -> None:
        req = httpcore.Request(
            b"GET", b"https://example.test" + path, headers=[(b"host", b"example.test")]
        )
        try:
            await conn2.handle_async_request(req)
        except BaseException as exc:
            eof_excs.append(exc)

    async def _trigger_eof() -> None:
        while not conn2._stream_waiters:
            await anyio.sleep(0.002)
        st2.push_eof()

    async with anyio.create_task_group() as tg:
        tg.start_soon(_trigger_eof)
        tg.start_soon(_wait_eof, b"/e1")
        tg.start_soon(_wait_eof, b"/e2")

    assert len(eof_excs) == 2
    assert all(isinstance(e, httpcore.RemoteProtocolError) for e in eof_excs)
    await conn2.aclose()

    # --- (h) Active-reader ReadTimeout propagates cleanly and marks errored ---
    srv3 = _EchoH2ServerCore(auto_reply=False)
    st3 = _InMemoryAsyncH2Stream(srv3)
    conn3 = async_mod.AsyncHTTP2Connection(origin=origin, stream=st3)
    with pytest.raises(httpcore.ReadTimeout):
        await conn3.handle_async_request(
            httpcore.Request(
                b"GET",
                b"https://example.test/hang",
                headers=[(b"host", b"example.test")],
                extensions={"timeout": {"read": 0.02}},
            )
        )
    assert not conn3.is_available()
    await conn3.aclose()

    # --- (i) C4 init-failure closes conn and keeps _sent_connection_init=False ---
    class _FailingInitAsyncStream(httpcore.AsyncNetworkStream):
        def __init__(self) -> None:
            self.closed = False

        async def write(self, buffer: bytes, timeout: float | None = None) -> None:
            _ = (buffer, timeout)
            raise httpcore.WriteError("init write failed")

        async def aclose(self) -> None:
            self.closed = True

    fail_st = _FailingInitAsyncStream()
    fail_conn = async_mod.AsyncHTTP2Connection(origin=origin, stream=fail_st)
    with pytest.raises(httpcore.WriteError):
        await fail_conn.handle_async_request(warm_req)
    assert fail_st.closed is True
    assert fail_conn._sent_connection_init is False


class _BlockingSyncH2Stream(httpcore.NetworkStream):
    """Thread-safe blocking in-memory stream for Sync multithreaded HTTP/2 tests."""

    def __init__(self, server: _EchoH2ServerCore) -> None:
        self.server = server
        self._cond = threading.Condition()
        self.closed = False

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        with self._cond:
            deadline = None if timeout is None else time.monotonic() + timeout
            while not self.server.pending_outbound:
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    raise httpcore.ReadTimeout("sync read timeout")
                self._cond.wait(timeout=remaining)
            return _drain_outbound(self.server.pending_outbound, max_bytes)

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        _ = timeout
        with self._cond:
            self.server.feed_client_bytes(buffer)
            self.server.flush_unsent_if_any()
            if self.server.pending_outbound:
                self._cond.notify_all()

    def close(self) -> None:
        with self._cond:
            self.closed = True
            self._cond.notify_all()


def test_d4_sync_multithreaded_hol_timeout_rst_flow_and_init_cleanup(
    tmp_path: pathlib.Path,
) -> None:
    _, patched_sync = _apply_d4_to_isolated_copy(tmp_path)
    sync_mod = _load_isolated_http2_module("httpcore._sync._lab_d4_mt", patched_sync)
    origin = httpcore.Origin(b"https", b"example.test", 443)

    # 1. C4 Sync init-failure cleanup
    class _FailingInitSyncStream(httpcore.NetworkStream):
        def __init__(self) -> None:
            self.closed = False

        def write(self, buffer: bytes, timeout: float | None = None) -> None:
            _ = (buffer, timeout)
            raise httpcore.WriteError("sync init failed")

        def close(self) -> None:
            self.closed = True

    fail_st = _FailingInitSyncStream()
    fail_conn = sync_mod.HTTP2Connection(origin=origin, stream=fail_st)
    with pytest.raises(httpcore.WriteError):
        fail_conn.handle_request(
            httpcore.Request(
                b"GET", b"https://example.test/x", headers=[(b"host", b"example.test")]
            )
        )
    assert fail_st.closed is True
    assert fail_conn._sent_connection_init is False

    # 2. Multithreaded HoL elimination + waiter ReadTimeout + RST_STREAM on upload
    srv = _EchoH2ServerCore(auto_reply=False)
    st = _BlockingSyncH2Stream(srv)
    conn = sync_mod.HTTP2Connection(origin=origin, stream=st)

    def _wait_until(pred: typing.Callable[[], bool]) -> None:
        deadline = time.monotonic() + 5.0
        while not pred():
            assert time.monotonic() < deadline
            time.sleep(0.002)

    # Warm up connection & remote MAX_CONCURRENT_STREAMS=100
    warm_done: list[bytes] = []

    def _run_warm() -> None:
        resp = conn.handle_request(
            httpcore.Request(
                b"GET",
                b"https://example.test/warm",
                headers=[(b"host", b"example.test")],
            )
        )
        warm_done.append(resp.read())

    tw = threading.Thread(target=_run_warm)
    tw.start()
    _wait_until(lambda: 1 in srv.ended_streams)
    with st._cond:
        srv.conn.send_headers(1, [(b":status", b"200")])
        srv.conn.send_data(1, b"sync-warm", end_stream=True)
        srv.pending_outbound.append(srv.conn.data_to_send())
        st._cond.notify_all()
    tw.join(timeout=5.0)
    assert warm_done == [b"sync-warm"]

    # (a) HoL elimination + (b) waiter ReadTimeout isolation + (c) RST_STREAM upload
    results: dict[str, bytes] = {}
    errors: dict[str, BaseException] = {}
    fast_done = threading.Event()
    srv.hold_window_updates = True
    big_up = b"S" * 100_000

    def _do_get(tag: str, path: bytes, read_timeout: float) -> None:
        try:
            resp = conn.handle_request(
                httpcore.Request(
                    b"GET",
                    b"https://example.test" + path,
                    headers=[(b"host", b"example.test")],
                    extensions={"timeout": {"read": read_timeout}},
                )
            )
            results[tag] = resp.read()
            if tag == "fast":
                fast_done.set()
        except BaseException as exc:
            errors[tag] = exc

    def _do_rst_upload() -> None:
        try:
            conn.handle_request(
                httpcore.Request(
                    b"POST",
                    b"https://example.test/sync-rst-up",
                    headers=[
                        (b"host", b"example.test"),
                        (b"content-length", str(len(big_up)).encode()),
                    ],
                    content=_SyncByteIter([big_up]),
                    extensions={"timeout": {"read": 0.25}},
                )
            )
        except BaseException as exc:
            errors["rst_up"] = exc

    t_slow = threading.Thread(target=_do_get, args=("slow", b"/s-slow", 5.0))
    t_slow.start()
    _wait_until(
        lambda: b"/s-slow" in srv.stream_by_path
        and srv.stream_by_path[b"/s-slow"] in srv.ended_streams
        and conn._reader_active
    )

    t_fast = threading.Thread(target=_do_get, args=("fast", b"/s-fast", 5.0))
    t_short = threading.Thread(target=_do_get, args=("short", b"/s-short", 0.04))
    t_up = threading.Thread(target=_do_rst_upload)
    t_fast.start()
    t_short.start()
    t_up.start()

    _wait_until(
        lambda: b"/s-fast" in srv.stream_by_path
        and srv.stream_by_path[b"/s-fast"] in conn._stream_waiters
        and len(conn._flow_waiters) >= 1
    )
    # Wait for short waiter to time out cleanly with ReadTimeout without poisoning
    t_short.join(timeout=5.0)
    assert isinstance(errors.get("short"), httpcore.ReadTimeout)

    # Deliver fast reply + RST_STREAM for flow-blocked upload while slow waits
    with st._cond:
        fast_sid = srv.stream_by_path[b"/s-fast"]
        up_sid = srv.stream_by_path[b"/sync-rst-up"]
        srv.conn.send_headers(fast_sid, [(b":status", b"200")])
        srv.conn.send_data(fast_sid, b"sync-fast", end_stream=True)
        srv.conn.reset_stream(up_sid)
        srv.pending_outbound.append(srv.conn.data_to_send())
        st._cond.notify_all()

    _wait_until(fast_done.is_set)
    assert "slow" not in results
    t_up.join(timeout=5.0)
    assert isinstance(errors.get("rst_up"), httpcore.RemoteProtocolError)

    # Finally release slow GET
    with st._cond:
        slow_sid = srv.stream_by_path[b"/s-slow"]
        srv.conn.send_headers(slow_sid, [(b":status", b"200")])
        srv.conn.send_data(slow_sid, b"sync-slow", end_stream=True)
        srv.pending_outbound.append(srv.conn.data_to_send())
        st._cond.notify_all()

    t_fast.join(timeout=5.0)
    t_slow.join(timeout=5.0)
    assert results == {"fast": b"sync-fast", "slow": b"sync-slow"}
    conn.close()

    # 3. Sync active-reader ReadTimeout marks connection unavailable
    hang_srv = _EchoH2ServerCore(auto_reply=False)
    hang_conn = sync_mod.HTTP2Connection(
        origin=origin, stream=_BlockingSyncH2Stream(hang_srv)
    )
    with pytest.raises(httpcore.ReadTimeout):
        hang_conn.handle_request(
            httpcore.Request(
                b"GET",
                b"https://example.test/hang",
                headers=[(b"host", b"example.test")],
                extensions={"timeout": {"read": 0.02}},
            )
        )
    assert not hang_conn.is_available()
    hang_conn.close()
