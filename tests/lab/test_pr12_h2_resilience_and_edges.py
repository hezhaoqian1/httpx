from __future__ import annotations

import contextlib
import json
import socket
import socketserver
import ssl
import threading
import time
import typing

import anyio
import h2.config
import h2.connection
import h2.errors
import h2.events
import h2.exceptions
import h2.settings
import pytest
import trustme

import httpx
from httpx._transports._asyncio_backend import _AutoAsyncNetworkBackend


def _make_transport(
    *,
    verify: ssl.SSLContext,
    backend_mode: str,
    limits: httpx.Limits | None = None,
) -> httpx.AsyncHTTPTransport:
    resolved_limits = limits if limits is not None else httpx.Limits()
    if backend_mode == "auto":
        return httpx.AsyncHTTPTransport(
            verify=verify,
            http2=True,
            limits=resolved_limits,
            trust_env=False,
            network_backend=_AutoAsyncNetworkBackend(),
        )
    return httpx.AsyncHTTPTransport(
        verify=verify,
        http2=True,
        limits=resolved_limits,
        trust_env=False,
    )


# ---------------------------------------------------------------------------
# Local TLS 1.3 + HTTP/2 Resilience Test Server (127.0.0.1:0)
# ---------------------------------------------------------------------------


def _send_json_response(
    h2_conn: h2.connection.H2Connection,
    stream_id: int,
    payload: dict[str, typing.Any],
) -> None:
    body = json.dumps(payload, sort_keys=True).encode("utf-8")
    h2_conn.send_headers(
        stream_id,
        [
            (":status", "200"),
            ("content-type", "application/json"),
            ("content-length", str(len(body))),
        ],
    )
    h2_conn.send_data(stream_id, body, end_stream=True)


def _serve_h2(conn_sock: ssl.SSLSocket, server: _H2ResilienceServer) -> None:
    conn_sock.settimeout(0.01)
    h2_conn = h2.connection.H2Connection(
        config=h2.config.H2Configuration(client_side=False, header_encoding="utf-8")
    )
    h2_conn.initiate_connection()
    h2_conn.update_settings({h2.settings.SettingCodes.MAX_CONCURRENT_STREAMS: 64})
    conn_sock.sendall(h2_conn.data_to_send())

    delayed_rst: list[tuple[float, int]] = []
    delayed_ok: list[tuple[float, int, str]] = []
    slow_streams: list[tuple[float, int, int]] = []

    while not server.stopping:
        now = time.monotonic()

        remaining_rst: list[tuple[float, int]] = []
        for due, sid in delayed_rst:
            if now >= due:
                h2_conn.reset_stream(
                    sid, error_code=h2.errors.ErrorCodes.INTERNAL_ERROR
                )
            else:
                remaining_rst.append((due, sid))
        delayed_rst = remaining_rst

        remaining_ok: list[tuple[float, int, str]] = []
        for due, sid, path in delayed_ok:
            if now >= due:
                _send_json_response(h2_conn, sid, {"path": path, "stream_id": sid})
            else:
                remaining_ok.append((due, sid, path))
        delayed_ok = remaining_ok

        remaining_slow: list[tuple[float, int, int]] = []
        for due, sid, seq in slow_streams:
            if now >= due:
                is_last = seq >= 3
                h2_conn.send_data(
                    sid, f"chunk-{seq}\n".encode("ascii"), end_stream=is_last
                )
                if not is_last:
                    remaining_slow.append((now + 0.03, sid, seq + 1))
            else:
                remaining_slow.append((due, sid, seq))
        slow_streams = remaining_slow

        out = h2_conn.data_to_send()
        if out:
            conn_sock.sendall(out)

        try:
            raw = conn_sock.recv(65536)
        except TimeoutError:
            continue
        if not raw:
            return

        for event in h2_conn.receive_data(raw):
            if isinstance(event, h2.events.RequestReceived):
                hdr_map = {str(k).lower(): str(v) for k, v in event.headers}
                path = hdr_map[":path"]
                sid = event.stream_id
                if path.startswith("/ok"):
                    _send_json_response(h2_conn, sid, {"path": path, "stream_id": sid})
                elif path.startswith("/delayed"):
                    delayed_ok.append((time.monotonic() + 0.06, sid, path))
                elif path == "/rst-mid":
                    h2_conn.send_headers(
                        sid,
                        [
                            (":status", "200"),
                            ("content-type", "application/octet-stream"),
                        ],
                    )
                    h2_conn.send_data(sid, b"x" * 1024, end_stream=False)
                    delayed_rst.append((time.monotonic() + 0.02, sid))
                elif path == "/goaway-after":
                    _send_json_response(h2_conn, sid, {"path": path, "stream_id": sid})
                    h2_conn.close_connection(
                        error_code=h2.errors.ErrorCodes.NO_ERROR,
                        last_stream_id=sid,
                    )
                    conn_sock.sendall(h2_conn.data_to_send())
                elif path == "/slow-stream":
                    h2_conn.send_headers(
                        sid,
                        [
                            (":status", "200"),
                            ("content-type", "text/plain"),
                        ],
                    )
                    h2_conn.send_data(sid, b"chunk-0\n", end_stream=False)
                    slow_streams.append((time.monotonic() + 0.03, sid, 1))
                else:
                    assert path == "/stall"


class _H2ResilienceHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        server = self.server
        assert isinstance(server, _H2ResilienceServer)
        raw_sock = self.request
        assert isinstance(raw_sock, socket.socket)
        raw_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

        server.on_socket_open()
        try:
            with contextlib.suppress(OSError, h2.exceptions.ProtocolError):
                with server.ssl_context.wrap_socket(
                    raw_sock, server_side=True
                ) as conn_sock:
                    assert conn_sock.selected_alpn_protocol() == "h2"
                    _serve_h2(conn_sock, server)
        finally:
            server.on_socket_close()


class _H2ResilienceServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, *, ssl_context: ssl.SSLContext) -> None:
        self.ssl_context = ssl_context
        self.stopping = False
        self._cond = threading.Condition()
        self._active_sockets = 0
        self._total_accepted = 0
        super().__init__(("127.0.0.1", 0), _H2ResilienceHandler)
        self.port: int = self.server_address[1]
        self.base_url: str = f"https://127.0.0.1:{self.port}"
        self._thread = threading.Thread(
            target=self.serve_forever,
            kwargs={"poll_interval": 0.01},
            name="httpx-lab-h2-resilience",
            daemon=True,
        )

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

    def wait_zero_sockets(self, timeout: float = 3.0) -> bool:
        with self._cond:
            return self._cond.wait_for(
                lambda: self._active_sockets == 0, timeout=timeout
            )

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self.stopping = True
        self.wait_zero_sockets(timeout=2.0)
        self.shutdown()
        self.server_close()
        self._thread.join(timeout=5.0)


@contextlib.contextmanager
def _h2_resilience_env() -> typing.Iterator[tuple[_H2ResilienceServer, ssl.SSLContext]]:
    ca = trustme.CA()
    cert = ca.issue_cert("127.0.0.1", "localhost")

    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    cert.configure_cert(server_ctx)
    server_ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    server_ctx.set_alpn_protocols(["h2"])

    client_ctx = ssl.create_default_context()
    ca.configure_trust(client_ctx)
    client_ctx.minimum_version = ssl.TLSVersion.TLSv1_3

    server = _H2ResilienceServer(ssl_context=server_ctx)
    server.start()
    try:
        yield server, client_ctx
    finally:
        server.stop()


# ---------------------------------------------------------------------------
# 1. Mid-Response RST_STREAM Maps to RemoteProtocolError Without Corrupting Siblings
# ---------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("backend_mode", ["default", "auto"])
async def test_pr12_h2_rst_stream_mid_response_preserves_sibling_streams(
    backend_mode: str,
) -> None:
    with _h2_resilience_env() as (server, client_ctx):
        transport = _make_transport(
            verify=client_ctx,
            backend_mode=backend_mode,
            limits=httpx.Limits(max_connections=1, max_keepalive_connections=1),
        )
        async with httpx.AsyncClient(
            transport=transport,
            trust_env=False,
            timeout=httpx.Timeout(5.0),
        ) as client:
            # Establish the single H2 connection before multiplexing.
            warm = await client.get(f"{server.base_url}/ok?i=warm")
            assert warm.status_code == 200
            assert warm.http_version == "HTTP/2"
            assert server.total_accepted == 1

            rst_errors: list[httpx.RemoteProtocolError] = []
            sibling_results: dict[int, dict[str, typing.Any]] = {}

            async def _fetch_rst() -> None:
                with pytest.raises(httpx.RemoteProtocolError) as exc_info:
                    await client.get(f"{server.base_url}/rst-mid")
                rst_errors.append(exc_info.value)

            async def _fetch_sibling(idx: int) -> None:
                resp = await client.get(f"{server.base_url}/delayed?i={idx}")
                assert resp.status_code == 200
                assert resp.http_version == "HTTP/2"
                sibling_results[idx] = resp.json()

            async with anyio.create_task_group() as tg:
                tg.start_soon(_fetch_rst)
                for idx in range(3):
                    tg.start_soon(_fetch_sibling, idx)

            assert len(rst_errors) == 1
            assert set(sibling_results.keys()) == {0, 1, 2}
            for idx in range(3):
                assert sibling_results[idx]["path"] == f"/delayed?i={idx}"

            # Connection remains healthy & reusable on follow-up request.
            after = await client.get(f"{server.base_url}/ok?i=after-rst")
            assert after.status_code == 200
            assert after.http_version == "HTTP/2"
            assert server.total_accepted == 1

        assert server.wait_zero_sockets()


# ---------------------------------------------------------------------------
# 2. Server GOAWAY Graceful Completion & Clean Reconnect on Next Request
# ---------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("backend_mode", ["default", "auto"])
async def test_pr12_h2_goaway_graceful_completion_and_clean_reconnect(
    backend_mode: str,
) -> None:
    with _h2_resilience_env() as (server, client_ctx):
        transport = _make_transport(
            verify=client_ctx,
            backend_mode=backend_mode,
        )
        async with httpx.AsyncClient(
            transport=transport,
            trust_env=False,
            timeout=httpx.Timeout(5.0),
        ) as client:
            r1 = await client.get(f"{server.base_url}/goaway-after")
            assert r1.status_code == 200
            assert r1.http_version == "HTTP/2"
            assert r1.json()["path"] == "/goaway-after"
            assert server.total_accepted == 1

            r2 = await client.get(f"{server.base_url}/ok?i=after-goaway")
            assert r2.status_code == 200
            assert r2.http_version == "HTTP/2"
            assert r2.json()["path"] == "/ok?i=after-goaway"
            assert server.total_accepted == 2

        assert server.wait_zero_sockets()


# ---------------------------------------------------------------------------
# 3. Mid-Stream Cancellation of 1 Multiplexed Stream Preserves Siblings (Zero Leaks)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("backend_mode", ["default", "auto"])
async def test_pr12_h2_mid_stream_cancel_preserves_siblings_with_zero_leaks(
    backend_mode: str,
) -> None:
    with _h2_resilience_env() as (server, client_ctx):
        transport = _make_transport(
            verify=client_ctx,
            backend_mode=backend_mode,
            limits=httpx.Limits(max_connections=1, max_keepalive_connections=1),
        )
        async with httpx.AsyncClient(
            transport=transport,
            trust_env=False,
            timeout=httpx.Timeout(5.0),
        ) as client:
            warm = await client.get(f"{server.base_url}/ok?i=warm")
            assert warm.status_code == 200
            assert warm.http_version == "HTTP/2"
            assert server.total_accepted == 1

            first_chunks: list[bytes] = []
            cancel_caught: list[bool] = []
            sibling_results: dict[int, dict[str, typing.Any]] = {}

            async def _cancel_mid_stream() -> None:
                with anyio.CancelScope() as scope:
                    async with client.stream(
                        "GET", f"{server.base_url}/slow-stream"
                    ) as resp:
                        assert resp.status_code == 200
                        assert resp.http_version == "HTTP/2"
                        async for chunk in resp.aiter_bytes():
                            first_chunks.append(chunk)
                            scope.cancel()
                cancel_caught.append(scope.cancelled_caught)

            async def _fetch_sibling(idx: int) -> None:
                resp = await client.get(f"{server.base_url}/delayed?i={idx}")
                assert resp.status_code == 200
                assert resp.http_version == "HTTP/2"
                sibling_results[idx] = resp.json()

            async with anyio.create_task_group() as tg:
                tg.start_soon(_cancel_mid_stream)
                tg.start_soon(_fetch_sibling, 1)
                tg.start_soon(_fetch_sibling, 2)

            assert first_chunks == [b"chunk-0\n"]
            assert cancel_caught == [True]
            assert set(sibling_results.keys()) == {1, 2}
            assert sibling_results[1]["path"] == "/delayed?i=1"
            assert sibling_results[2]["path"] == "/delayed?i=2"
            assert server.total_accepted == 1

            # Verify zero leaked stream entries on the multiplexed H2 connection.
            conns = transport._pool.connections
            assert len(conns) == 1
            h2_inner = getattr(conns[0], "_connection", None)
            assert getattr(h2_inner, "_events", None) == {}

            # Follow-up request reuses the exact same clean H2 connection.
            after = await client.get(f"{server.base_url}/ok?i=post-cancel")
            assert after.status_code == 200
            assert after.http_version == "HTTP/2"
            assert server.total_accepted == 1

        assert server.wait_zero_sockets()


# ---------------------------------------------------------------------------
# 4. ReadTimeout on Stalled H2 Stream & Clean Recovery
# ---------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("backend_mode", ["default", "auto"])
async def test_pr12_h2_read_timeout_on_stalled_stream_and_recovery(
    backend_mode: str,
) -> None:
    with _h2_resilience_env() as (server, client_ctx):
        transport = _make_transport(
            verify=client_ctx,
            backend_mode=backend_mode,
        )
        async with httpx.AsyncClient(
            transport=transport,
            trust_env=False,
            timeout=httpx.Timeout(connect=2.0, read=0.15, write=2.0, pool=2.0),
        ) as client:
            warm = await client.get(f"{server.base_url}/ok?i=warm")
            assert warm.status_code == 200
            assert warm.http_version == "HTTP/2"

            t0 = time.monotonic()
            with pytest.raises(httpx.ReadTimeout):
                await client.get(f"{server.base_url}/stall")
            elapsed = time.monotonic() - t0
            assert elapsed < 1.5

            # Subsequent request recovers cleanly with HTTP/2.
            after = await client.get(f"{server.base_url}/ok?i=after-timeout")
            assert after.status_code == 200
            assert after.http_version == "HTTP/2"
            assert after.json()["path"] == "/ok?i=after-timeout"

        assert server.wait_zero_sockets()
