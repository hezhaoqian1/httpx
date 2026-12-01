from __future__ import annotations

import asyncio
import contextlib
import socket
import ssl
import threading
import typing

import httpcore
import pytest
import trustme

import httpx
from httpx._transports._asyncio_backend import _AsyncIONetworkBackend
from httpx._transports.default import _normalize_request_extensions
from httpx._utils import get_environment_proxies


def _recv_http_head(conn: socket.socket) -> bytes:
    buf = bytearray()
    while b"\r\n\r\n" not in buf:
        chunk = conn.recv(65536)
        if not chunk:  # pragma: no cover
            break
        buf.extend(chunk)
    return bytes(buf)


class _RecordingHTTPServer:
    def __init__(self, *, ssl_context: ssl.SSLContext | None = None) -> None:
        self._ssl_context = ssl_context
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(64)
        self.port = self._sock.getsockname()[1]
        self.scheme = "https" if ssl_context is not None else "http"
        self.base_url = f"{self.scheme}://127.0.0.1:{self.port}"
        self._lock = threading.Lock()
        self.requests: list[dict[str, typing.Any]] = []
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
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, raw_conn: socket.socket) -> None:
        conn: socket.socket = raw_conn
        conn.settimeout(10.0)
        try:
            if self._ssl_context is not None:
                conn = self._ssl_context.wrap_socket(raw_conn, server_side=True)
            data = _recv_http_head(conn)
            hdr_end = data.index(b"\r\n\r\n") + 4
            lines = data[:hdr_end].decode("latin-1").split("\r\n")
            headers: list[tuple[str, str]] = []
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers.append((k.strip(), v.strip()))
            with self._lock:
                self.requests.append({"request_line": lines[0], "headers": headers})
            conn.sendall(
                b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok"
            )
        except (OSError, ssl.SSLError, ValueError):  # pragma: no cover
            return
        finally:
            with contextlib.suppress(OSError):
                conn.close()


class _RecordingProxyServer:
    def __init__(self, *, ssl_context: ssl.SSLContext | None = None) -> None:
        self._ssl_context = ssl_context
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(64)
        self.port = self._sock.getsockname()[1]
        self.scheme = "https" if ssl_context is not None else "http"
        self._lock = threading.Lock()
        self.connect_headers: list[list[tuple[str, str]]] = []
        self.forward_headers: list[list[tuple[str, str]]] = []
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
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _pipe(self, src: socket.socket, dst: socket.socket) -> None:
        try:
            while True:
                data = src.recv(65536)
                if not data:
                    break
                dst.sendall(data)
        except OSError:  # pragma: no cover
            pass
        finally:
            with contextlib.suppress(OSError):
                dst.shutdown(socket.SHUT_WR)

    def _serve(self, raw_conn: socket.socket) -> None:
        conn: socket.socket = raw_conn
        conn.settimeout(10.0)
        upstream: socket.socket | None = None
        try:
            if self._ssl_context is not None:
                conn = self._ssl_context.wrap_socket(raw_conn, server_side=True)
            data = _recv_http_head(conn)
            hdr_end = data.index(b"\r\n\r\n") + 4
            rest = data[hdr_end:]
            lines = data[:hdr_end].decode("latin-1").split("\r\n")
            method, target = lines[0].split(" ", 2)[:2]
            headers: list[tuple[str, str]] = []
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers.append((k.strip(), v.strip()))
            if method == "CONNECT":
                with self._lock:
                    self.connect_headers.append(headers)
                host, port_s = target.rsplit(":", 1)
                upstream = socket.create_connection((host, int(port_s)), timeout=5.0)
                conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                if rest:  # pragma: no cover
                    upstream.sendall(rest)
                t1 = threading.Thread(
                    target=self._pipe, args=(conn, upstream), daemon=True
                )
                t2 = threading.Thread(
                    target=self._pipe, args=(upstream, conn), daemon=True
                )
                t1.start()
                t2.start()
                t1.join(timeout=10.0)
                t2.join(timeout=10.0)
            else:
                with self._lock:
                    self.forward_headers.append(headers)
                u = httpx.URL(target)
                upstream = socket.create_connection((u.host, u.port or 80), timeout=5.0)
                fwd_lines = [f"{method} {u.raw_path.decode('ascii')} HTTP/1.1"]
                for k, v in headers:
                    if k.lower() in ("proxy-authorization", "proxy-connection"):
                        continue
                    fwd_lines.append(f"{k}: {v}")
                fwd_lines.append("Connection: close")
                upstream.sendall(
                    ("\r\n".join(fwd_lines) + "\r\n\r\n").encode("latin-1") + rest
                )
                while True:
                    chunk = upstream.recv(65536)
                    if not chunk:
                        break
                    conn.sendall(chunk)
        except (OSError, ssl.SSLError, ValueError):
            return
        finally:
            if upstream is not None:
                with contextlib.suppress(OSError):
                    upstream.close()
            with contextlib.suppress(OSError):
                conn.close()


def _header_names_lower(headers: list[tuple[str, str]]) -> set[str]:
    return {k.lower() for k, _ in headers}


def test_pr49b_proxy_authorization_stripped_on_connect_direct_and_no_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ca = trustme.CA()
    cert = ca.issue_cert("127.0.0.1", "localhost")
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    cert.configure_cert(server_ctx)
    client_ctx = ssl.create_default_context()
    ca.configure_trust(client_ctx)

    srv_plain = _RecordingHTTPServer()
    srv_tls = _RecordingHTTPServer(ssl_context=server_ctx)
    proxy_http = _RecordingProxyServer()
    proxy_https = _RecordingProxyServer(ssl_context=server_ctx)

    for srv in (srv_plain, srv_tls, proxy_http, proxy_https):
        srv.start()

    try:
        leak_headers = {
            "Proxy-Authorization": "Basic Q0xJRU5UX0xFQUs=",
            "X-Keep": "present",
        }
        https_proxy = httpx.Proxy(
            f"https://puser:PSECRET@127.0.0.1:{proxy_https.port}",
            ssl_context=client_ctx,
        )

        # 1. Sync: HTTPProxy + HTTPS CONNECT strips request Proxy-Authorization
        #    while preserving Proxy(auth=...) on CONNECT and forward HTTP proxy.
        with httpx.Client(
            proxy=f"http://puser:PSECRET@127.0.0.1:{proxy_http.port}",
            headers=leak_headers,
            verify=client_ctx,
            trust_env=False,
        ) as client:
            req_tls = client.build_request("GET", f"{srv_tls.base_url}/sync-connect")
            r_tls = client.send(req_tls)
            assert r_tls.status_code == 200
            assert req_tls.headers["Proxy-Authorization"] == "Basic Q0xJRU5UX0xFQUs="
            assert "proxy-authorization" in _header_names_lower(
                proxy_http.connect_headers[-1]
            )
            assert "proxy-authorization" not in _header_names_lower(
                srv_tls.requests[-1]["headers"]
            )
            assert "x-keep" in _header_names_lower(srv_tls.requests[-1]["headers"])

            # Plain HTTP via HTTPProxy still forwards Proxy-Authorization to proxy
            r_fwd = client.get(f"{srv_plain.base_url}/sync-fwd")
            assert r_fwd.status_code == 200
            assert "proxy-authorization" in _header_names_lower(
                proxy_http.forward_headers[-1]
            )

        # 2. Sync: HTTPS proxy + HTTPS CONNECT also strips request Proxy-Authorization
        with httpx.Client(
            proxy=https_proxy,
            headers=leak_headers,
            verify=client_ctx,
            trust_env=False,
        ) as client:
            r_https_proxy = client.get(f"{srv_tls.base_url}/sync-https-proxy")
            assert r_https_proxy.status_code == 200
            assert "proxy-authorization" not in _header_names_lower(
                srv_tls.requests[-1]["headers"]
            )

        # 3. Sync: Direct HTTPS and Direct HTTP strip Proxy-Authorization
        with httpx.Client(
            headers=leak_headers, verify=client_ctx, trust_env=False
        ) as client:
            assert client.get(f"{srv_tls.base_url}/direct-tls").status_code == 200
            assert "proxy-authorization" not in _header_names_lower(
                srv_tls.requests[-1]["headers"]
            )
            assert client.get(f"{srv_plain.base_url}/direct-plain").status_code == 200
            assert "proxy-authorization" not in _header_names_lower(
                srv_plain.requests[-1]["headers"]
            )

        # 4. Sync: NO_PROXY bypass (host & "*") strips Proxy-Authorization
        monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{proxy_http.port}")
        monkeypatch.setenv("HTTPS_PROXY", f"http://127.0.0.1:{proxy_http.port}")
        monkeypatch.setenv("NO_PROXY", "127.0.0.1")
        with httpx.Client(
            headers=leak_headers, verify=client_ctx, trust_env=True
        ) as client:
            assert client.get(f"{srv_plain.base_url}/noproxy-http").status_code == 200
            assert "proxy-authorization" not in _header_names_lower(
                srv_plain.requests[-1]["headers"]
            )
            assert client.get(f"{srv_tls.base_url}/noproxy-https").status_code == 200
            assert "proxy-authorization" not in _header_names_lower(
                srv_tls.requests[-1]["headers"]
            )

        # 5. Async (AnyIO + native): CONNECT, direct HTTPS, and NO_PROXY bypass
        async def _run_async() -> None:
            for use_native in (False, True):
                backend = _AsyncIONetworkBackend() if use_native else None
                tr_proxy = httpx.AsyncHTTPTransport(
                    proxy=f"http://puser:PSECRET@127.0.0.1:{proxy_http.port}",
                    verify=client_ctx,
                    trust_env=False,
                    network_backend=backend,
                )
                async with httpx.AsyncClient(
                    transport=tr_proxy, headers=leak_headers, trust_env=False
                ) as aclient:
                    req = aclient.build_request(
                        "GET", f"{srv_tls.base_url}/async-connect"
                    )
                    resp = await aclient.send(req)
                    assert resp.status_code == 200
                    assert (
                        req.headers["Proxy-Authorization"] == "Basic Q0xJRU5UX0xFQUs="
                    )
                    assert "proxy-authorization" not in _header_names_lower(
                        srv_tls.requests[-1]["headers"]
                    )

                    resp_fwd = await aclient.get(f"{srv_plain.base_url}/async-fwd")
                    assert resp_fwd.status_code == 200
                    assert "proxy-authorization" in _header_names_lower(
                        proxy_http.forward_headers[-1]
                    )

                tr_direct = httpx.AsyncHTTPTransport(
                    verify=client_ctx,
                    trust_env=False,
                    network_backend=backend,
                )
                async with httpx.AsyncClient(
                    transport=tr_direct, headers=leak_headers, trust_env=False
                ) as aclient:
                    assert (
                        await aclient.get(f"{srv_tls.base_url}/async-direct-tls")
                    ).status_code == 200
                    assert "proxy-authorization" not in _header_names_lower(
                        srv_tls.requests[-1]["headers"]
                    )
                    assert (
                        await aclient.get(f"{srv_plain.base_url}/async-direct-http")
                    ).status_code == 200
                    assert "proxy-authorization" not in _header_names_lower(
                        srv_plain.requests[-1]["headers"]
                    )

            async with httpx.AsyncClient(
                headers=leak_headers, verify=client_ctx, trust_env=True
            ) as aclient:
                assert (
                    await aclient.get(f"{srv_plain.base_url}/async-noproxy-http")
                ).status_code == 200
                assert "proxy-authorization" not in _header_names_lower(
                    srv_plain.requests[-1]["headers"]
                )

        asyncio.run(_run_async())
    finally:
        for srv in (srv_plain, srv_tls, proxy_http, proxy_https):
            srv.stop()


def test_pr49b_socks_proxy_strips_proxy_authorization_and_validates_crlf() -> None:
    captured_sync: list[httpcore.Request] = []
    captured_async: list[httpcore.Request] = []

    class _StubSyncPool:
        def handle_request(self, req: httpcore.Request) -> httpcore.Response:
            captured_sync.append(req)
            return httpcore.Response(200, content=b"ok")

        def close(self) -> None:
            pass

    class _StubAsyncPool:
        async def handle_async_request(
            self, req: httpcore.Request
        ) -> httpcore.Response:
            captured_async.append(req)
            return httpcore.Response(200, content=b"ok")

        async def aclose(self) -> None:
            pass

    for scheme in ("socks5", "socks5h"):
        sync_tr = httpx.HTTPTransport(
            proxy=f"{scheme}://127.0.0.1:1080", trust_env=False
        )
        sync_tr._pool = typing.cast(typing.Any, _StubSyncPool())
        for url in ("http://example.com/a", "https://example.com/b"):
            req = httpx.Request(
                "GET",
                url,
                headers=[
                    ("Proxy-Authorization", "Basic SECRET1"),
                    ("PROXY-AUTHORIZATION", "Basic SECRET2"),
                    ("X-Nineteen-Byte-Hdr", "keep-19"),
                    ("X-Custom", "1"),
                ],
            )
            resp = sync_tr.handle_request(req)
            assert resp.status_code == 200
            wire_names = [k.lower() for k, _ in captured_sync[-1].headers]
            assert b"proxy-authorization" not in wire_names
            assert b"x-nineteen-byte-hdr" in wire_names
            assert b"x-custom" in wire_names
            # Original Request headers stay untouched
            assert len(req.headers.get_list("proxy-authorization")) == 2

        # Request without Proxy-Authorization keeps a 19-byte header intact
        plain_req = httpx.Request(
            "GET",
            "https://example.com/plain",
            headers=[("X-Nineteen-Byte-Hdr", "keep-19")],
        )
        assert sync_tr.handle_request(plain_req).status_code == 200
        assert (b"X-Nineteen-Byte-Hdr", b"keep-19") in captured_sync[-1].headers

        # Malformed CRLF Proxy-Authorization still rejected before stripping
        bad_req = httpx.Request(
            "GET",
            "https://example.com/",
            headers=[(b"Proxy-Authorization", b"Basic a\r\nX-Injected: 1")],
        )
        with pytest.raises(httpx.LocalProtocolError):
            sync_tr.handle_request(bad_req)
        sync_tr.close()

        async def _run_async(s: str = scheme) -> None:
            async_tr = httpx.AsyncHTTPTransport(
                proxy=f"{s}://127.0.0.1:1080", trust_env=False
            )
            async_tr._pool = typing.cast(typing.Any, _StubAsyncPool())
            for url in ("http://example.com/a", "https://example.com/b"):
                req = httpx.Request(
                    "GET",
                    url,
                    headers=[
                        ("proxy-authorization", "Basic SECRET1"),
                        ("X-Custom", "1"),
                    ],
                )
                resp = await async_tr.handle_async_request(req)
                assert resp.status_code == 200
                wire_names = [k.lower() for k, _ in captured_async[-1].headers]
                assert b"proxy-authorization" not in wire_names
                assert b"x-custom" in wire_names
            bad_async_req = httpx.Request(
                "GET",
                "https://example.com/",
                headers=[(b"Proxy-Authorization", b"Basic a\r\nX-Injected: 1")],
            )
            with pytest.raises(httpx.LocalProtocolError):
                await async_tr.handle_async_request(bad_async_req)
            await async_tr.aclose()

        asyncio.run(_run_async())


def test_pr49b_https_proxy_strips_sni_hostname_blocking_proxy_mitm() -> None:
    ca = trustme.CA()
    cert_legit = ca.issue_cert("127.0.0.1", "localhost")
    cert_attacker = ca.issue_cert("attacker.example")

    srv_ctx_legit = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    cert_legit.configure_cert(srv_ctx_legit)
    srv_ctx_attacker = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    cert_attacker.configure_cert(srv_ctx_attacker)

    client_ctx = ssl.create_default_context()
    ca.configure_trust(client_ctx)

    srv_plain = _RecordingHTTPServer()
    srv_tls = _RecordingHTTPServer(ssl_context=srv_ctx_legit)
    proxy_legit = _RecordingProxyServer(ssl_context=srv_ctx_legit)
    proxy_mitm = _RecordingProxyServer(ssl_context=srv_ctx_attacker)

    for srv in (srv_plain, srv_tls, proxy_legit, proxy_mitm):
        srv.start()

    try:
        mitm_proxy = httpx.Proxy(
            f"https://puser:SUPERSECRET@127.0.0.1:{proxy_mitm.port}",
            ssl_context=client_ctx,
        )
        legit_proxy = httpx.Proxy(
            f"https://puser:SUPERSECRET@127.0.0.1:{proxy_legit.port}",
            ssl_context=client_ctx,
        )

        # 1. Sync: MITM HTTPS proxy with attacker.example cert MUST be rejected
        #    even when caller passes extensions={"sni_hostname": "attacker.example"}.
        with httpx.Client(
            proxy=mitm_proxy, verify=client_ctx, trust_env=False
        ) as client:
            for url in (f"{srv_plain.base_url}/fwd", f"{srv_tls.base_url}/tunnel"):
                for sni in ("attacker.example", b"attacker.example"):
                    ext: dict[str, typing.Any] = {"sni_hostname": sni}
                    with pytest.raises(httpx.ConnectError):
                        client.get(url, extensions=ext)
                    assert ext["sni_hostname"] == sni
            assert proxy_mitm.forward_headers == []
            assert proxy_mitm.connect_headers == []

        # 2. Sync: Legit HTTPS proxy succeeds (verifies against 127.0.0.1) and
        #    invalid sni_hostname still raises ConnectError upfront.
        with httpx.Client(
            proxy=legit_proxy, verify=client_ctx, trust_env=False
        ) as client:
            ext_legit: dict[str, typing.Any] = {"sni_hostname": "attacker.example"}
            assert (
                client.get(f"{srv_plain.base_url}/ok", extensions=ext_legit).status_code
                == 200
            )
            assert (
                client.get(f"{srv_tls.base_url}/ok", extensions=ext_legit).status_code
                == 200
            )
            assert ext_legit == {"sni_hostname": "attacker.example"}
            with pytest.raises(httpx.ConnectError, match="Invalid sni_hostname"):
                client.get(
                    f"{srv_plain.base_url}/bad",
                    extensions={"sni_hostname": "bad\x00host"},
                )

        # 3. Async (AnyIO + native): same MITM rejection & legit pass
        async def _run_async() -> None:
            for use_native in (False, True):
                backend = _AsyncIONetworkBackend() if use_native else None
                tr_mitm = httpx.AsyncHTTPTransport(
                    proxy=mitm_proxy,
                    verify=client_ctx,
                    trust_env=False,
                    network_backend=backend,
                )
                async with httpx.AsyncClient(
                    transport=tr_mitm, trust_env=False
                ) as aclient:
                    for url in (
                        f"{srv_plain.base_url}/afwd",
                        f"{srv_tls.base_url}/atunnel",
                    ):
                        with pytest.raises(httpx.ConnectError):
                            await aclient.get(
                                url, extensions={"sni_hostname": "attacker.example"}
                            )
                assert proxy_mitm.forward_headers == []
                assert proxy_mitm.connect_headers == []

                tr_legit = httpx.AsyncHTTPTransport(
                    proxy=legit_proxy,
                    verify=client_ctx,
                    trust_env=False,
                    network_backend=backend,
                )
                async with httpx.AsyncClient(
                    transport=tr_legit, trust_env=False
                ) as aclient:
                    assert (
                        await aclient.get(
                            f"{srv_plain.base_url}/aok",
                            extensions={"sni_hostname": "attacker.example"},
                        )
                    ).status_code == 200
                    assert (
                        await aclient.get(
                            f"{srv_tls.base_url}/aok-tls",
                            extensions={"sni_hostname": b"attacker.example"},
                        )
                    ).status_code == 200

        asyncio.run(_run_async())
    finally:
        for srv in (srv_plain, srv_tls, proxy_legit, proxy_mitm):
            srv.stop()


def test_pr49b_normalize_request_extensions_strip_sni_branches() -> None:
    # strip_sni_hostname=True with None value (uncopied & pre-copied timeout)
    ext_none: dict[str, typing.Any] = {"sni_hostname": None, "extra": 1}
    res_none = _normalize_request_extensions(
        ext_none, clamp_negative=False, strip_sni_hostname=True
    )
    assert res_none == {"extra": 1}
    assert ext_none == {"sni_hostname": None, "extra": 1}

    ext_none_to: dict[str, typing.Any] = {
        "timeout": {"connect": -1.0},
        "sni_hostname": None,
    }
    res_none_to = _normalize_request_extensions(
        ext_none_to, clamp_negative=True, strip_sni_hostname=True
    )
    assert res_none_to == {"timeout": {"connect": 0.0}}
    assert "sni_hostname" in ext_none_to

    # strip_sni_hostname=True with str/bytes + pre-copied timeout
    ext_str_to: dict[str, typing.Any] = {
        "timeout": {"connect": -1.0},
        "sni_hostname": "attacker.example",
    }
    res_str_to = _normalize_request_extensions(
        ext_str_to, clamp_negative=True, strip_sni_hostname=True
    )
    assert res_str_to == {"timeout": {"connect": 0.0}}
    assert ext_str_to["sni_hostname"] == "attacker.example"

    ext_bytes: dict[str, typing.Any] = {"sni_hostname": b"attacker.example"}
    res_bytes = _normalize_request_extensions(
        ext_bytes, clamp_negative=False, strip_sni_hostname=True
    )
    assert res_bytes == {}
    assert ext_bytes == {"sni_hostname": b"attacker.example"}


def test_pr49b_no_proxy_uppercase_scheme_normalization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:8080")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:8443")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:9000")

    monkeypatch.setenv("NO_PROXY", "HTTP://")
    env_http = get_environment_proxies()
    assert env_http["http://"] is None
    assert "HTTP://" not in env_http
    for client_cls in (httpx.Client, httpx.AsyncClient):
        client = client_cls(trust_env=True)
        assert client._transport_for_url(httpx.URL("http://example.com")) is (
            client._transport
        )
        assert client._transport_for_url(httpx.URL("https://example.com")) is not (
            client._transport
        )

    monkeypatch.setenv("NO_PROXY", "HTTPS://")
    env_https = get_environment_proxies()
    assert env_https["https://"] is None
    assert "HTTPS://" not in env_https
    for client_cls in (httpx.Client, httpx.AsyncClient):
        client = client_cls(trust_env=True)
        assert client._transport_for_url(httpx.URL("https://example.com")) is (
            client._transport
        )
        assert client._transport_for_url(httpx.URL("http://example.com")) is not (
            client._transport
        )

    monkeypatch.delenv("HTTP_PROXY", raising=False)
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    monkeypatch.setenv("NO_PROXY", "ALL://")
    env_all = get_environment_proxies()
    assert env_all == {"all://": None}
    for client_cls in (httpx.Client, httpx.AsyncClient):
        client = client_cls(trust_env=True)
        assert client._transport_for_url(httpx.URL("http://example.com")) is (
            client._transport
        )
        assert client._transport_for_url(httpx.URL("https://example.com")) is (
            client._transport
        )

    monkeypatch.setenv("NO_PROXY", "HTTP://*")
    env_http_star = get_environment_proxies()
    assert env_http_star["http://"] is None
    assert "http://*" not in env_http_star
    assert "HTTP://*" not in env_http_star

    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:8080")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:8443")
    monkeypatch.setenv("NO_PROXY", "Http://example.com,HTTPS://127.0.0.1:8443")
    env_hosts = get_environment_proxies()
    assert env_hosts["http://example.com"] is None
    assert env_hosts["https://127.0.0.1:8443"] is None
    assert "Http://example.com" not in env_hosts
    assert "HTTPS://127.0.0.1:8443" not in env_hosts
    for client_cls in (httpx.Client, httpx.AsyncClient):
        client = client_cls(trust_env=True)
        assert client._transport_for_url(httpx.URL("http://example.com/a")) is (
            client._transport
        )
        assert client._transport_for_url(httpx.URL("https://127.0.0.1:8443/b")) is (
            client._transport
        )
