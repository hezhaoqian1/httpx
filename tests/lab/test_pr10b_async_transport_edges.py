from __future__ import annotations

import contextlib
import hashlib
import socket
import socketserver
import threading
import time
import typing

import anyio
import h11
import pytest

import httpx

HTTP10_PAYLOAD_BYTES: int = 96 * 1024  # 96 KiB close-delimited HTTP/1.0 body
DUPLEX_PAYLOAD_BYTES: int = 192 * 1024  # 192 KiB bidirectional streaming body


class _EdgeH11Handler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        server = self.server
        assert isinstance(server, _EdgeLoopbackServer)
        sock = self.request
        assert isinstance(sock, socket.socket)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

        server.on_socket_open()
        h11_conn = h11.Connection(h11.SERVER)
        req_target = ""
        body_buf = bytearray()
        try:
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    return
                h11_conn.receive_data(chunk)
                while True:
                    event = h11_conn.next_event()
                    if isinstance(event, h11.Request):
                        req_target = event.target.decode("ascii")
                        body_buf.clear()
                    elif isinstance(event, h11.Data):
                        body_buf.extend(event.data)
                    elif isinstance(event, h11.EndOfMessage):
                        if req_target == "/http10-eof":
                            sock.sendall(
                                b"HTTP/1.0 200 OK\r\n"
                                b"Content-Type: application/octet-stream\r\n\r\n"
                            )
                            step = len(server.http10_body) // 3
                            sock.sendall(server.http10_body[:step])
                            sock.sendall(server.http10_body[step : step * 2])
                            sock.sendall(server.http10_body[step * 2 :])
                            return

                        if req_target == "/keepalive-then-close":
                            sock.sendall(
                                h11_conn.send(
                                    h11.Response(
                                        status_code=200,
                                        headers=[(b"content-length", b"5")],
                                    )
                                )
                            )
                            sock.sendall(h11_conn.send(h11.Data(data=b"first")))
                            sock.sendall(h11_conn.send(h11.EndOfMessage()))
                            server.peer_close_gate.wait(timeout=2.0)
                            return

                        if req_target == "/ok":
                            sock.sendall(
                                h11_conn.send(
                                    h11.Response(
                                        status_code=200,
                                        headers=[(b"content-length", b"2")],
                                    )
                                )
                            )
                            sock.sendall(h11_conn.send(h11.Data(data=b"ok")))
                            sock.sendall(h11_conn.send(h11.EndOfMessage()))
                            h11_conn.start_next_cycle()
                        elif req_target == "/hang-headers":
                            # Hold connection open without sending response headers.
                            break
                        elif req_target == "/slow-stream":
                            sock.sendall(
                                h11_conn.send(
                                    h11.Response(
                                        status_code=200,
                                        headers=[(b"transfer-encoding", b"chunked")],
                                    )
                                )
                            )
                            sock.sendall(h11_conn.send(h11.Data(data=b"chunk-one\n")))
                            break
                        else:
                            assert req_target == "/echo-duplex"
                            upload_sha = hashlib.sha256(body_buf).hexdigest().encode()
                            upload_len = str(len(body_buf)).encode("ascii")
                            reply = server.duplex_reply
                            sock.sendall(
                                h11_conn.send(
                                    h11.Response(
                                        status_code=200,
                                        headers=[
                                            (
                                                b"content-length",
                                                str(len(reply)).encode("ascii"),
                                            ),
                                            (b"x-upload-sha256", upload_sha),
                                            (b"x-upload-len", upload_len),
                                        ],
                                    )
                                )
                            )
                            for offset in range(0, len(reply), 16384):
                                sock.sendall(
                                    h11_conn.send(
                                        h11.Data(data=reply[offset : offset + 16384])
                                    )
                                )
                            sock.sendall(h11_conn.send(h11.EndOfMessage()))
                            h11_conn.start_next_cycle()
                    else:
                        break
        finally:
            server.on_socket_close()


class _EdgeLoopbackServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self) -> None:
        self.http10_body: bytes = bytes(
            (i * 41) % 256 for i in range(HTTP10_PAYLOAD_BYTES)
        )
        self.duplex_reply: bytes = bytes(
            (i * 53 + 7) % 256 for i in range(DUPLEX_PAYLOAD_BYTES)
        )
        self.peer_close_gate = threading.Event()
        self._cond = threading.Condition()
        self._active_sockets = 0
        self._total_accepted = 0
        super().__init__(("127.0.0.1", 0), _EdgeH11Handler)
        self.port: int = self.server_address[1]
        self.base_url: str = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(
            target=self.serve_forever,
            kwargs={"poll_interval": 0.01},
            name="httpx-lab-pr10b-edge",
            daemon=True,
        )

    @property
    def active_sockets(self) -> int:
        with self._cond:
            return self._active_sockets

    @property
    def total_accepted(self) -> int:
        with self._cond:
            return self._total_accepted

    def on_socket_open(self) -> None:
        with self._cond:
            self._active_sockets += 1
            self._total_accepted += 1

    def on_socket_close(self) -> None:
        with self._cond:
            self._active_sockets -= 1
            self._cond.notify_all()

    def wait_zero_sockets(self, timeout: float = 2.0) -> bool:
        with self._cond:
            return self._cond.wait_for(
                lambda: self._active_sockets == 0, timeout=timeout
            )

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self.peer_close_gate.set()
        self.shutdown()
        self.server_close()
        self._thread.join(timeout=5.0)


@contextlib.contextmanager
def _run_edge_server() -> typing.Iterator[_EdgeLoopbackServer]:
    server = _EdgeLoopbackServer()
    server.start()
    try:
        yield server
    finally:
        server.stop()


# ---------------------------------------------------------------------------
# 1. HTTP/1.0 Close-Delimited Response (eof_received)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr10b_http10_close_delimited_eof_received() -> None:
    with _run_edge_server() as server:
        expected_sha = hashlib.sha256(server.http10_body).hexdigest()
        async with httpx.AsyncClient(
            base_url=server.base_url,
            trust_env=False,
        ) as client:
            resp = await client.get("/http10-eof")
            assert resp.status_code == 200
            assert resp.http_version == "HTTP/1.0"
            assert "content-length" not in resp.headers
            assert "transfer-encoding" not in resp.headers
            assert len(resp.content) == HTTP10_PAYLOAD_BYTES
            assert hashlib.sha256(resp.content).hexdigest() == expected_sha

        assert await anyio.to_thread.run_sync(server.wait_zero_sockets) is True
        assert server.active_sockets == 0


# ---------------------------------------------------------------------------
# 2. Stale Keep-Alive Peer-Close Recovery (is_readable)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr10b_stale_keepalive_peer_close_recovery() -> None:
    limits = httpx.Limits(max_connections=1, max_keepalive_connections=1)
    with _run_edge_server() as server:
        async with httpx.AsyncClient(
            base_url=server.base_url,
            limits=limits,
            trust_env=False,
        ) as client:
            r1 = await client.get("/keepalive-then-close")
            assert r1.status_code == 200
            assert r1.text == "first"
            accepted_after_r1 = server.total_accepted

            # Tell server to close the idle keep-alive socket cleanly
            server.peer_close_gate.set()
            assert await anyio.to_thread.run_sync(server.wait_zero_sockets) is True
            await anyio.sleep(0.01)

            # Request #2 MUST detect the closed idle socket and reconnect cleanly
            r2 = await client.get("/ok")
            assert r2.status_code == 200
            assert r2.text == "ok"
            assert server.total_accepted == accepted_after_r1 + 1

        assert await anyio.to_thread.run_sync(server.wait_zero_sockets) is True
        assert server.active_sockets == 0


# ---------------------------------------------------------------------------
# 3. ReadTimeout & ConnectError Mapping + Dirty Socket Cleanup
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr10b_read_timeout_and_connect_error_mapping() -> None:
    with _run_edge_server() as server:
        async with httpx.AsyncClient(
            base_url=server.base_url,
            timeout=httpx.Timeout(5.0, read=0.15),
            trust_env=False,
        ) as client:
            t0 = time.monotonic()
            with pytest.raises(httpx.ReadTimeout):
                await client.get("/hang-headers")
            elapsed = time.monotonic() - t0
            assert elapsed < 1.0

            # Dirty timed-out socket MUST be closed immediately
            assert await anyio.to_thread.run_sync(server.wait_zero_sockets) is True
            assert server.active_sockets == 0

            # Follow-up healthy request succeeds
            r_ok = await client.get("/ok")
            assert r_ok.status_code == 200 and r_ok.text == "ok"

        assert await anyio.to_thread.run_sync(server.wait_zero_sockets) is True
        assert server.active_sockets == 0

    # Connecting to a closed/unbound ephemeral loopback port raises ConnectError
    probe_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe_sock.bind(("127.0.0.1", 0))
    unused_port = probe_sock.getsockname()[1]
    probe_sock.close()

    async with httpx.AsyncClient(
        timeout=httpx.Timeout(5.0, connect=5.0),
        trust_env=False,
    ) as err_client:
        with pytest.raises(httpx.ConnectError):
            await err_client.get(f"http://127.0.0.1:{unused_port}/unreachable")


# ---------------------------------------------------------------------------
# 4. Mid-Stream anyio.CancelScope Cancellation & Recovery
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr10b_mid_stream_cancel_and_subsequent_recovery() -> None:
    limits = httpx.Limits(max_connections=1, max_keepalive_connections=1)
    with _run_edge_server() as server:
        async with httpx.AsyncClient(
            base_url=server.base_url,
            limits=limits,
            timeout=httpx.Timeout(5.0, read=5.0, pool=1.0),
            trust_env=False,
        ) as client:
            t0 = time.monotonic()
            with anyio.CancelScope() as scope:
                async with client.stream("GET", "/slow-stream") as resp:
                    ait = resp.aiter_bytes()
                    assert isinstance(ait, typing.AsyncGenerator)
                    async with contextlib.aclosing(ait) as gen:
                        assert await gen.__anext__() == b"chunk-one\n"

                        async def _cancel_soon() -> None:
                            await anyio.sleep(0.01)
                            scope.cancel()

                        async with anyio.create_task_group() as tg:
                            tg.start_soon(_cancel_soon)
                            await gen.__anext__()
            elapsed = time.monotonic() - t0
            assert scope.cancelled_caught is True
            assert elapsed < 0.5

            # Dirty cancelled socket MUST be discarded BEFORE follow-up
            assert await anyio.to_thread.run_sync(server.wait_zero_sockets) is True
            assert server.active_sockets == 0

            # Follow-up request on the SAME AsyncClient succeeds cleanly
            r_next = await client.get("/ok")
            assert r_next.status_code == 200 and r_next.text == "ok"

        assert await anyio.to_thread.run_sync(server.wait_zero_sockets) is True
        assert server.active_sockets == 0


# ---------------------------------------------------------------------------
# 5. Bidirectional Streaming Backpressure (192 KiB upload + 192 KiB download)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr10b_bidirectional_streaming_backpressure_sha256() -> None:
    upload_blob = bytes((i * 29 + 3) % 256 for i in range(DUPLEX_PAYLOAD_BYTES))
    expected_upload_sha = hashlib.sha256(upload_blob).hexdigest()

    async def _upload_stream() -> typing.AsyncIterator[bytes]:
        for offset in range(0, len(upload_blob), 16384):
            yield upload_blob[offset : offset + 16384]

    limits = httpx.Limits(max_connections=1, max_keepalive_connections=1)
    with _run_edge_server() as server:
        expected_download_sha = hashlib.sha256(server.duplex_reply).hexdigest()
        async with httpx.AsyncClient(
            base_url=server.base_url,
            limits=limits,
            trust_env=False,
        ) as client:
            async with client.stream(
                "POST",
                "/echo-duplex",
                content=_upload_stream(),
                headers={"Content-Length": str(len(upload_blob))},
            ) as resp:
                assert resp.status_code == 200
                assert resp.headers["x-upload-sha256"] == expected_upload_sha
                assert int(resp.headers["x-upload-len"]) == DUPLEX_PAYLOAD_BYTES

                dl_hasher = hashlib.sha256()
                dl_bytes = 0
                async for chunk in resp.aiter_bytes():
                    dl_hasher.update(chunk)
                    dl_bytes += len(chunk)

                assert dl_bytes == DUPLEX_PAYLOAD_BYTES
                assert dl_hasher.hexdigest() == expected_download_sha

        assert await anyio.to_thread.run_sync(server.wait_zero_sockets) is True
        assert server.active_sockets == 0
