from __future__ import annotations

import contextlib
import hashlib
import socket
import socketserver
import ssl
import struct
import sys
import threading
import time
import typing

import anyio
import h11
import pytest
import trustme

import httpx

STREAM_128K_BYTES: int = 128 * 1024
STREAM_512K_BYTES: int = 512 * 1024


class _TlsAndSocketHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        server = self.server
        assert isinstance(server, _TlsAndSocketServer)
        raw_sock = self.request
        assert isinstance(raw_sock, socket.socket)
        raw_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        peer_ip: str = str(self.client_address[0])

        server.on_socket_open()
        h11_conn = h11.Connection(h11.SERVER)
        req_target = ""
        try:
            if server.stall_reads:
                raw_sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
                server.release_event.wait(timeout=5.0)
                return
            conn_sock: socket.socket = (
                server.ssl_context.wrap_socket(raw_sock, server_side=True)
                if server.ssl_context is not None
                else raw_sock
            )
            while True:
                chunk = conn_sock.recv(65536)
                if not chunk:
                    return
                h11_conn.receive_data(chunk)
                while True:
                    event = h11_conn.next_event()
                    if isinstance(event, h11.Request):
                        req_target = event.target.decode("ascii")
                    elif isinstance(event, h11.EndOfMessage):
                        if req_target == "/ping":
                            body = f"peer={peer_ip}".encode("ascii")
                            conn_sock.sendall(
                                h11_conn.send(
                                    h11.Response(
                                        status_code=200,
                                        headers=[
                                            (
                                                b"content-length",
                                                str(len(body)).encode("ascii"),
                                            )
                                        ],
                                    )
                                )
                            )
                            conn_sock.sendall(h11_conn.send(h11.Data(data=body)))
                            conn_sock.sendall(h11_conn.send(h11.EndOfMessage()))
                            h11_conn.start_next_cycle()
                        elif req_target == "/stream-128k":
                            payload = server.stream_128k
                            conn_sock.sendall(
                                h11_conn.send(
                                    h11.Response(
                                        status_code=200,
                                        headers=[
                                            (
                                                b"content-length",
                                                str(len(payload)).encode("ascii"),
                                            )
                                        ],
                                    )
                                )
                            )
                            for off in range(0, len(payload), 16384):
                                conn_sock.sendall(
                                    h11_conn.send(
                                        h11.Data(data=payload[off : off + 16384])
                                    )
                                )
                            conn_sock.sendall(h11_conn.send(h11.EndOfMessage()))
                            h11_conn.start_next_cycle()
                        elif req_target == "/rst-mid-body":
                            conn_sock.sendall(
                                b"HTTP/1.1 200 OK\r\n"
                                b"Content-Length: 65536\r\n\r\n" + (b"A" * 1024)
                            )
                            linger = struct.pack(
                                "HH" if sys.platform == "win32" else "ii", 1, 0
                            )
                            conn_sock.setsockopt(
                                socket.SOL_SOCKET, socket.SO_LINGER, linger
                            )
                            conn_sock.close()
                            return
                        else:
                            assert req_target == "/stream-512k"
                            payload_big = server.stream_512k
                            conn_sock.sendall(
                                h11_conn.send(
                                    h11.Response(
                                        status_code=200,
                                        headers=[
                                            (
                                                b"content-length",
                                                str(len(payload_big)).encode("ascii"),
                                            )
                                        ],
                                    )
                                )
                            )
                            for off in range(0, len(payload_big), 32768):
                                conn_sock.sendall(
                                    h11_conn.send(
                                        h11.Data(data=payload_big[off : off + 32768])
                                    )
                                )
                            conn_sock.sendall(h11_conn.send(h11.EndOfMessage()))
                            h11_conn.start_next_cycle()
                    else:
                        break
        except (ssl.SSLError, OSError):
            return
        finally:
            server.on_socket_close()


class _TlsAndSocketServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        *,
        ssl_context: ssl.SSLContext | None = None,
        stall_reads: bool = False,
    ) -> None:
        self.ssl_context = ssl_context
        self.stall_reads = stall_reads
        self.release_event = threading.Event()
        self.stream_128k: bytes = bytes(
            (i * 43 + 5) % 256 for i in range(STREAM_128K_BYTES)
        )
        self.stream_512k: bytes = bytes(
            (i * 61 + 11) % 256 for i in range(STREAM_512K_BYTES)
        )
        self._cond = threading.Condition()
        self._active_sockets = 0
        self._total_accepted = 0
        super().__init__(("127.0.0.1", 0), _TlsAndSocketHandler)
        self.port: int = self.server_address[1]
        scheme = "https" if ssl_context is not None else "http"
        self.base_url: str = f"{scheme}://127.0.0.1:{self.port}"
        self._thread = threading.Thread(
            target=self.serve_forever,
            kwargs={"poll_interval": 0.01},
            name="httpx-lab-pr10b-tls",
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
        self.release_event.set()
        self.shutdown()
        self.server_close()
        self._thread.join(timeout=5.0)


@contextlib.contextmanager
def _run_server(
    *,
    ssl_context: ssl.SSLContext | None = None,
    stall_reads: bool = False,
) -> typing.Iterator[_TlsAndSocketServer]:
    server = _TlsAndSocketServer(ssl_context=ssl_context, stall_reads=stall_reads)
    server.start()
    try:
        yield server
    finally:
        server.stop()


# ---------------------------------------------------------------------------
# 1. Real Local HTTPS TLS Handshake, Keep-Alive, Streaming & Untrusted CA
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr10b_tls_handshake_keepalive_streaming_and_untrusted_ca() -> None:
    ca = trustme.CA()
    server_cert = ca.issue_cert("127.0.0.1")

    server_ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_cert.configure_cert(server_ssl_ctx)
    server_ssl_ctx.set_alpn_protocols(["http/1.1"])

    trusted_client_ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH)
    ca.configure_trust(trusted_client_ctx)
    trusted_client_ctx.set_alpn_protocols(["http/1.1"])

    untrusted_ca = trustme.CA()
    untrusted_client_ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH)
    untrusted_ca.configure_trust(untrusted_client_ctx)

    limits = httpx.Limits(max_connections=1, max_keepalive_connections=1)

    with _run_server(ssl_context=server_ssl_ctx) as server:
        expected_128k_sha = hashlib.sha256(server.stream_128k).hexdigest()

        # Trusted CA: keep-alive reuse + 128 KiB streaming + ssl_object & ALPN
        async with httpx.AsyncClient(
            base_url=server.base_url,
            verify=trusted_client_ctx,
            limits=limits,
            trust_env=False,
        ) as client:
            r1 = await client.get("/ping")
            assert r1.status_code == 200
            assert r1.text == "peer=127.0.0.1"
            net_stream1 = r1.extensions["network_stream"]
            ssl_obj1 = net_stream1.get_extra_info("ssl_object")
            assert ssl_obj1 is not None
            assert ssl_obj1.selected_alpn_protocol() == "http/1.1"

            async with client.stream("GET", "/stream-128k") as r2:
                assert r2.status_code == 200
                net_stream2 = r2.extensions["network_stream"]
                assert net_stream2.get_extra_info("ssl_object") is not None
                hasher = hashlib.sha256()
                total = 0
                async for chunk in r2.aiter_bytes():
                    hasher.update(chunk)
                    total += len(chunk)
                assert total == STREAM_128K_BYTES
                assert hasher.hexdigest() == expected_128k_sha

            # Both TLS requests reused 1 keep-alive connection
            assert server.total_accepted == 1

        assert await anyio.to_thread.run_sync(server.wait_zero_sockets) is True
        assert server.active_sockets == 0

        # Untrusted CA: MUST map to httpx.ConnectError (NOT raw ssl.SSLError)
        async with httpx.AsyncClient(
            base_url=server.base_url,
            verify=untrusted_client_ctx,
            trust_env=False,
        ) as untrusted_client:
            with pytest.raises(httpx.ConnectError):
                await untrusted_client.get("/ping")

        assert await anyio.to_thread.run_sync(server.wait_zero_sockets) is True
        assert server.active_sockets == 0


# ---------------------------------------------------------------------------
# 2. local_address="127.0.0.1", socket_options, & Mid-Response TCP RST
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr10b_local_address_socket_options_and_mid_body_tcp_rst() -> None:
    with _run_server() as server:
        transport = httpx.AsyncHTTPTransport(
            local_address="127.0.0.1",
            socket_options=[(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)],
            trust_env=False,
        )
        async with httpx.AsyncClient(
            transport=transport,
            base_url=server.base_url,
            trust_env=False,
        ) as client:
            r_ok = await client.get("/ping")
            assert r_ok.status_code == 200
            assert r_ok.text == "peer=127.0.0.1"

            t0 = time.monotonic()
            with pytest.raises((httpx.ReadError, httpx.RemoteProtocolError)):
                await client.get("/rst-mid-body")
            assert (time.monotonic() - t0) < 1.0

        assert await anyio.to_thread.run_sync(server.wait_zero_sockets) is True
        assert server.active_sockets == 0


# ---------------------------------------------------------------------------
# 3. Slow-Reader Watermarked Backpressure (512 KiB Streaming Response)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr10b_slow_reader_watermarked_backpressure_512k() -> None:
    with _run_server() as server:
        expected_512k_sha = hashlib.sha256(server.stream_512k).hexdigest()
        async with httpx.AsyncClient(
            base_url=server.base_url,
            trust_env=False,
        ) as client:
            async with client.stream("GET", "/stream-512k") as resp:
                assert resp.status_code == 200
                ait = resp.aiter_bytes()
                assert isinstance(ait, typing.AsyncGenerator)
                async with contextlib.aclosing(ait) as gen:
                    hasher = hashlib.sha256()
                    first = await gen.__anext__()
                    assert len(first) > 0
                    hasher.update(first)
                    total = len(first)

                    # Pause reading briefly so server hits transport watermarks
                    await anyio.sleep(0.05)

                    async for chunk in gen:
                        hasher.update(chunk)
                        total += len(chunk)

                assert total == STREAM_512K_BYTES
                assert hasher.hexdigest() == expected_512k_sha

        assert await anyio.to_thread.run_sync(server.wait_zero_sockets) is True
        assert server.active_sockets == 0


# ---------------------------------------------------------------------------
# 4. Stalled-Peer WriteTimeout (asyncio & trio)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr10b_stalled_peer_write_timeout_and_cleanup() -> None:
    """Streaming to a peer that never reads MUST raise WriteTimeout promptly."""

    async def _bounded_chunks() -> typing.AsyncIterator[bytes]:
        chunk = b"W" * 65536
        for _ in range(64):
            yield chunk

    with _run_server(stall_reads=True) as server:
        transport = httpx.AsyncHTTPTransport(
            socket_options=[(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)],
            trust_env=False,
        )
        async with httpx.AsyncClient(
            transport=transport,
            base_url=server.base_url,
            timeout=httpx.Timeout(5.0, write=0.1),
            trust_env=False,
        ) as client:
            t0 = time.monotonic()
            with pytest.raises(httpx.WriteTimeout):
                await client.post(
                    "/stalled",
                    content=_bounded_chunks(),
                    headers={"Content-Length": str(64 * 65536)},
                )
            assert (time.monotonic() - t0) < 2.0

        server.release_event.set()
        assert await anyio.to_thread.run_sync(server.wait_zero_sockets) is True
        assert server.active_sockets == 0
