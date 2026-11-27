from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import selectors
import socket
import socketserver
import ssl
import threading
import typing

import anyio
import h2.config
import h2.connection
import h2.events
import h11
import pytest
import trustme

import httpx

H2_STREAM_128K_BYTES: int = 128 * 1024
TUNNEL_STREAM_64K_BYTES: int = 64 * 1024


# ---------------------------------------------------------------------------
# Transport builder hook (single switch point for PR-10B opt-in backend)
# ---------------------------------------------------------------------------


def _make_async_transport(
    *,
    verify: ssl.SSLContext,
    http2: bool = False,
    limits: httpx.Limits | None = None,
    proxy: str | None = None,
) -> httpx.AsyncHTTPTransport:
    return httpx.AsyncHTTPTransport(
        verify=verify,
        http2=http2,
        limits=limits if limits is not None else httpx.Limits(),
        proxy=proxy,
        trust_env=False,
    )


# ---------------------------------------------------------------------------
# 1. Local Dual-Protocol TLS Origin Server (ALPN "h2" + "http/1.1")
# ---------------------------------------------------------------------------


def _serve_h2(conn_sock: socket.socket, server: _TlsOriginServer) -> None:
    h2_conn = h2.connection.H2Connection(
        config=h2.config.H2Configuration(client_side=False, header_encoding="utf-8")
    )
    h2_conn.initiate_connection()
    conn_sock.sendall(h2_conn.data_to_send())

    pending_streams: dict[int, tuple[bytes, int]] = {}

    def _drain_pending() -> None:
        for sid in list(pending_streams):
            data, off = pending_streams[sid]
            while off < len(data) and h2_conn.local_flow_control_window(sid) > 0:
                size = min(
                    h2_conn.local_flow_control_window(sid),
                    h2_conn.max_outbound_frame_size,
                    len(data) - off,
                )
                end = off + size >= len(data)
                h2_conn.send_data(sid, data[off : off + size], end_stream=end)
                off += size
            pending_streams[sid] = (data, off)
            if off >= len(data):
                del pending_streams[sid]
        out = h2_conn.data_to_send()
        if out:
            conn_sock.sendall(out)

    while True:
        raw = conn_sock.recv(65536)
        if not raw:
            return
        events = h2_conn.receive_data(raw)
        for event in events:
            if isinstance(event, h2.events.RequestReceived):
                hdr_map = {str(k).lower(): str(v) for k, v in event.headers}
                server.record_header_names(hdr_map.keys())
                path = hdr_map[":path"]
                if path.startswith("/h2-echo"):
                    body = json.dumps(
                        {"path": path, "stream_id": event.stream_id}, sort_keys=True
                    ).encode("utf-8")
                    h2_conn.send_headers(
                        event.stream_id,
                        [
                            (":status", "200"),
                            ("content-type", "application/json"),
                            ("content-length", str(len(body))),
                        ],
                    )
                    pending_streams[event.stream_id] = (body, 0)
                else:
                    assert path == "/h2-stream-128k"
                    h2_conn.send_headers(
                        event.stream_id,
                        [
                            (":status", "200"),
                            ("content-type", "application/octet-stream"),
                            ("content-length", str(len(server.stream_128k))),
                        ],
                    )
                    pending_streams[event.stream_id] = (server.stream_128k, 0)
        _drain_pending()


def _serve_h11(conn_sock: socket.socket, server: _TlsOriginServer) -> None:
    h11_conn = h11.Connection(h11.SERVER)
    req_target = ""
    while True:
        chunk = conn_sock.recv(65536)
        if not chunk:
            return
        h11_conn.receive_data(chunk)
        while True:
            event = h11_conn.next_event()
            if isinstance(event, h11.Request):
                req_target = event.target.decode("ascii")
                server.record_header_names(
                    k.decode("latin-1").lower() for k, _ in event.headers
                )
            elif isinstance(event, h11.EndOfMessage):
                if req_target == "/tunnel-ping":
                    body = json.dumps({"via": "tls-origin"}).encode("utf-8")
                    conn_sock.sendall(
                        h11_conn.send(
                            h11.Response(
                                status_code=200,
                                headers=[
                                    (b"content-type", b"application/json"),
                                    (
                                        b"content-length",
                                        str(len(body)).encode("ascii"),
                                    ),
                                ],
                            )
                        )
                    )
                    conn_sock.sendall(h11_conn.send(h11.Data(data=body)))
                    conn_sock.sendall(h11_conn.send(h11.EndOfMessage()))
                    h11_conn.start_next_cycle()
                else:
                    assert req_target == "/tunnel-64k"
                    payload = server.stream_64k
                    conn_sock.sendall(
                        h11_conn.send(
                            h11.Response(
                                status_code=200,
                                headers=[
                                    (b"content-type", b"application/octet-stream"),
                                    (
                                        b"content-length",
                                        str(len(payload)).encode("ascii"),
                                    ),
                                ],
                            )
                        )
                    )
                    for off in range(0, len(payload), 16384):
                        conn_sock.sendall(
                            h11_conn.send(h11.Data(data=payload[off : off + 16384]))
                        )
                    conn_sock.sendall(h11_conn.send(h11.EndOfMessage()))
                    h11_conn.start_next_cycle()
            else:
                break


class _OriginHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        server = self.server
        assert isinstance(server, _TlsOriginServer)
        raw_sock = self.request
        assert isinstance(raw_sock, socket.socket)
        raw_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

        server.on_socket_open()
        try:
            conn_sock = server.ssl_context.wrap_socket(raw_sock, server_side=True)
            if conn_sock.selected_alpn_protocol() == "h2":
                _serve_h2(conn_sock, server)
            else:
                _serve_h11(conn_sock, server)
        finally:
            server.on_socket_close()


class _TlsOriginServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, *, ssl_context: ssl.SSLContext) -> None:
        self.ssl_context = ssl_context
        self.stream_128k: bytes = bytes(
            (i * 47 + 3) % 256 for i in range(H2_STREAM_128K_BYTES)
        )
        self.stream_64k: bytes = bytes(
            (i * 59 + 9) % 256 for i in range(TUNNEL_STREAM_64K_BYTES)
        )
        self._cond = threading.Condition()
        self._active_sockets = 0
        self._total_accepted = 0
        self._header_names: set[str] = set()
        super().__init__(("127.0.0.1", 0), _OriginHandler)
        self.port: int = self.server_address[1]
        self.base_url: str = f"https://127.0.0.1:{self.port}"
        self._thread = threading.Thread(
            target=self.serve_forever,
            kwargs={"poll_interval": 0.01},
            name="httpx-lab-h2-origin",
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

    @property
    def header_names(self) -> set[str]:
        with self._cond:
            return set(self._header_names)

    def record_header_names(self, names: typing.Iterable[str]) -> None:
        with self._cond:
            self._header_names.update(names)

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
        self.shutdown()
        self.server_close()
        self._thread.join(timeout=5.0)


# ---------------------------------------------------------------------------
# 2. Local Plain-TCP HTTP CONNECT Forward Proxy Server
# ---------------------------------------------------------------------------


class _ConnectProxyHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        server = self.server
        assert isinstance(server, _ConnectProxyServer)
        client_sock = self.request
        assert isinstance(client_sock, socket.socket)
        client_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

        server.on_socket_open()
        upstream: socket.socket | None = None
        sel = selectors.DefaultSelector()
        try:
            buf = bytearray()
            while b"\r\n\r\n" not in buf:
                buf.extend(client_sock.recv(4096))

            head, trailing = bytes(buf).split(b"\r\n\r\n", 1)
            assert trailing == b""
            header_lines = head.decode("latin-1").split("\r\n")
            method, target, _version = header_lines[0].split(" ", 2)
            assert method == "CONNECT"

            headers: dict[str, str] = {}
            for line in header_lines[1:]:
                name, val = line.split(":", 1)
                headers[name.strip().lower()] = val.strip()

            proxy_auth = headers.get("proxy-authorization", "")
            server.record_auth(proxy_auth)
            if proxy_auth != server.expected_auth:
                client_sock.sendall(
                    b"HTTP/1.1 407 Proxy Authentication Required\r\n"
                    b'Proxy-Authenticate: Basic realm="lab"\r\n'
                    b"Content-Length: 0\r\n"
                    b"Connection: close\r\n\r\n"
                )
                return

            target_host, target_port_str = target.rsplit(":", 1)
            upstream = socket.create_connection(
                (target_host, int(target_port_str)), timeout=5.0
            )
            upstream.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            server.on_connect_established()
            client_sock.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")

            sel.register(client_sock, selectors.EVENT_READ, data=upstream)
            sel.register(upstream, selectors.EVENT_READ, data=client_sock)
            while True:
                for key, _mask in sel.select(timeout=0.5):
                    src = key.fileobj
                    dst = key.data
                    assert isinstance(src, socket.socket)
                    assert isinstance(dst, socket.socket)
                    relayed = src.recv(65536)
                    if not relayed:
                        return
                    dst.sendall(relayed)
        finally:
            sel.close()
            if upstream is not None:
                upstream.close()
            server.on_socket_close()


class _ConnectProxyServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, *, expected_auth: str) -> None:
        self.expected_auth = expected_auth
        self._cond = threading.Condition()
        self._active_sockets = 0
        self._connect_count = 0
        self._seen_auth: list[str] = []
        super().__init__(("127.0.0.1", 0), _ConnectProxyHandler)
        self.port: int = self.server_address[1]
        self._thread = threading.Thread(
            target=self.serve_forever,
            kwargs={"poll_interval": 0.01},
            name="httpx-lab-connect-proxy",
            daemon=True,
        )

    @property
    def active_sockets(self) -> int:
        with self._cond:
            return self._active_sockets

    @property
    def connect_count(self) -> int:
        with self._cond:
            return self._connect_count

    @property
    def seen_auth(self) -> list[str]:
        with self._cond:
            return list(self._seen_auth)

    def record_auth(self, value: str) -> None:
        with self._cond:
            self._seen_auth.append(value)

    def on_connect_established(self) -> None:
        with self._cond:
            self._connect_count += 1

    def on_socket_open(self) -> None:
        with self._cond:
            self._active_sockets += 1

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
        self.shutdown()
        self.server_close()
        self._thread.join(timeout=5.0)


@contextlib.contextmanager
def _run_tls_origin(
    *, alpn_protocols: list[str]
) -> typing.Iterator[tuple[_TlsOriginServer, ssl.SSLContext]]:
    ca = trustme.CA()
    cert = ca.issue_cert("127.0.0.1")

    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    cert.configure_cert(server_ctx)
    server_ctx.set_alpn_protocols(alpn_protocols)

    client_ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH)
    ca.configure_trust(client_ctx)
    client_ctx.set_alpn_protocols(alpn_protocols)

    server = _TlsOriginServer(ssl_context=server_ctx)
    server.start()
    try:
        yield server, client_ctx
    finally:
        server.stop()


@contextlib.contextmanager
def _run_connect_proxy(*, expected_auth: str) -> typing.Iterator[_ConnectProxyServer]:
    proxy = _ConnectProxyServer(expected_auth=expected_auth)
    proxy.start()
    try:
        yield proxy
    finally:
        proxy.stop()


# ---------------------------------------------------------------------------
# Tests: HTTP/2 Multiplexing + Proxy CONNECT + start_tls (asyncio & trio)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr10b_h2_tls_multiplexing_and_flow_controlled_stream() -> None:
    limits = httpx.Limits(max_connections=1, max_keepalive_connections=1)
    with _run_tls_origin(alpn_protocols=["h2", "http/1.1"]) as (origin, client_ctx):
        expected_sha = hashlib.sha256(origin.stream_128k).hexdigest()
        transport = _make_async_transport(verify=client_ctx, http2=True, limits=limits)
        async with httpx.AsyncClient(
            transport=transport,
            base_url=origin.base_url,
            trust_env=False,
        ) as client:
            # 8 concurrent multiplexed HTTP/2 requests over 1 single TCP+TLS socket
            results: dict[int, tuple[str, str, str | None]] = {}

            async def _fetch(idx: int) -> None:
                resp = await client.get(f"/h2-echo?id={idx}")
                assert resp.status_code == 200
                data = resp.json()
                ssl_obj = resp.extensions["network_stream"].get_extra_info("ssl_object")
                assert ssl_obj is not None
                results[idx] = (
                    resp.http_version,
                    str(data["path"]),
                    ssl_obj.selected_alpn_protocol(),
                )

            async with anyio.create_task_group() as tg:
                for i in range(8):
                    tg.start_soon(_fetch, i)

            assert len(results) == 8
            for i in range(8):
                assert results[i] == ("HTTP/2", f"/h2-echo?id={i}", "h2")
            assert origin.total_accepted == 1

            # 128 KiB flow-controlled HTTP/2 streaming download on the SAME socket
            async with client.stream("GET", "/h2-stream-128k") as s_resp:
                assert s_resp.status_code == 200
                assert s_resp.http_version == "HTTP/2"
                hasher = hashlib.sha256()
                total = 0
                async for chunk in s_resp.aiter_bytes():
                    hasher.update(chunk)
                    total += len(chunk)
                assert total == H2_STREAM_128K_BYTES
                assert hasher.hexdigest() == expected_sha

            assert origin.total_accepted == 1

        assert await anyio.to_thread.run_sync(origin.wait_zero_sockets) is True
        assert origin.active_sockets == 0


@pytest.mark.anyio
async def test_pr10b_proxy_connect_start_tls_http11_auth_and_407_error() -> None:
    expected_basic = "Basic " + base64.b64encode(b"proxyuser:proxypass").decode("ascii")
    limits = httpx.Limits(max_connections=1, max_keepalive_connections=1)

    with (
        _run_tls_origin(alpn_protocols=["http/1.1"]) as (origin, client_ctx),
        _run_connect_proxy(expected_auth=expected_basic) as proxy,
    ):
        expected_64k_sha = hashlib.sha256(origin.stream_64k).hexdigest()
        good_proxy_url = f"http://proxyuser:proxypass@127.0.0.1:{proxy.port}"

        # 2 sequential HTTPS requests reusing 1 CONNECT + start_tls tunnel
        transport = _make_async_transport(
            verify=client_ctx, http2=False, limits=limits, proxy=good_proxy_url
        )
        async with httpx.AsyncClient(
            transport=transport,
            base_url=origin.base_url,
            trust_env=False,
        ) as client:
            r1 = await client.get("/tunnel-ping")
            assert r1.status_code == 200
            assert r1.http_version == "HTTP/1.1"
            assert r1.json() == {"via": "tls-origin"}
            assert (
                r1.extensions["network_stream"].get_extra_info("ssl_object") is not None
            )

            async with client.stream("GET", "/tunnel-64k") as r2:
                assert r2.status_code == 200
                hasher = hashlib.sha256()
                total = 0
                async for chunk in r2.aiter_bytes():
                    hasher.update(chunk)
                    total += len(chunk)
                assert total == TUNNEL_STREAM_64K_BYTES
                assert hasher.hexdigest() == expected_64k_sha

            assert proxy.connect_count == 1
            assert origin.total_accepted == 1
            assert proxy.seen_auth == [expected_basic]
            assert "proxy-authorization" not in origin.header_names

        assert await anyio.to_thread.run_sync(proxy.wait_zero_sockets) is True
        assert await anyio.to_thread.run_sync(origin.wait_zero_sockets) is True
        assert proxy.active_sockets == 0
        assert origin.active_sockets == 0

        # Bad proxy credentials -> 407 MUST map to httpx.ProxyError
        bad_proxy_url = f"http://wrong:creds@127.0.0.1:{proxy.port}"
        bad_transport = _make_async_transport(
            verify=client_ctx, http2=False, limits=limits, proxy=bad_proxy_url
        )
        async with httpx.AsyncClient(
            transport=bad_transport,
            base_url=origin.base_url,
            trust_env=False,
        ) as bad_client:
            with pytest.raises(httpx.ProxyError):
                await bad_client.get("/tunnel-ping")

        assert await anyio.to_thread.run_sync(proxy.wait_zero_sockets) is True
        assert proxy.active_sockets == 0
        assert origin.active_sockets == 0


@pytest.mark.anyio
async def test_pr10b_proxy_connect_start_tls_h2_upgrade() -> None:
    expected_basic = "Basic " + base64.b64encode(b"h2user:h2pass").decode("ascii")
    limits = httpx.Limits(max_connections=1, max_keepalive_connections=1)

    with (
        _run_tls_origin(alpn_protocols=["h2", "http/1.1"]) as (origin, client_ctx),
        _run_connect_proxy(expected_auth=expected_basic) as proxy,
    ):
        proxy_url = f"http://h2user:h2pass@127.0.0.1:{proxy.port}"
        transport = _make_async_transport(
            verify=client_ctx, http2=True, limits=limits, proxy=proxy_url
        )
        async with httpx.AsyncClient(
            transport=transport,
            base_url=origin.base_url,
            trust_env=False,
        ) as client:
            resp = await client.get("/h2-echo?id=tunnel")
            assert resp.status_code == 200
            assert resp.http_version == "HTTP/2"
            assert resp.json()["path"] == "/h2-echo?id=tunnel"
            ssl_obj = resp.extensions["network_stream"].get_extra_info("ssl_object")
            assert ssl_obj is not None
            assert ssl_obj.selected_alpn_protocol() == "h2"
            assert proxy.connect_count == 1
            assert origin.total_accepted == 1
            assert "proxy-authorization" not in origin.header_names

        assert await anyio.to_thread.run_sync(proxy.wait_zero_sockets) is True
        assert await anyio.to_thread.run_sync(origin.wait_zero_sockets) is True
        assert proxy.active_sockets == 0
        assert origin.active_sockets == 0
