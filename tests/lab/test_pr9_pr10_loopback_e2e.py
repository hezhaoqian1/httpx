from __future__ import annotations

import contextlib
import gzip
import hashlib
import io
import json
import socket
import socketserver
import threading
import typing

import anyio
import h11
import pytest

import httpx

LARGE_E2E_BYTES: int = 256 * 1024  # 256 KiB (Host Resource Guard compliant)
UPLOAD_E2E_BYTES: int = 160 * 1024  # 160 KiB


def _build_large_text_payload() -> bytes:
    lines: list[bytes] = []
    total = 0
    idx = 0
    while total < LARGE_E2E_BYTES:
        line = f"row-{idx:05d}|café-日本語|payload-{(idx * 97) % 10000:04d}\r\n".encode(
            "utf-8"
        )
        lines.append(line)
        total += len(line)
        idx += 1
    raw = b"".join(lines)[:LARGE_E2E_BYTES]
    # Trim to clean UTF-8 boundary without splitting a multi-byte sequence
    return raw.decode("utf-8", errors="ignore").encode("utf-8")


class _H11RequestHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        server = self.server
        assert isinstance(server, _LoopbackE2EServer)
        sock = self.request
        assert isinstance(sock, socket.socket)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

        server.on_socket_open()
        h11_conn = h11.Connection(h11.SERVER)
        req_target = ""
        req_headers: list[tuple[bytes, bytes]] = []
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
                        req_headers = list(event.headers)
                        body_buf.clear()
                    elif isinstance(event, h11.Data):
                        body_buf.extend(event.data)
                    elif isinstance(event, h11.EndOfMessage):
                        status, resp_headers, resp_body = server.dispatch(
                            req_target, req_headers, bytes(body_buf)
                        )
                        sock.sendall(
                            h11_conn.send(
                                h11.Response(status_code=status, headers=resp_headers)
                            )
                        )
                        sock.sendall(h11_conn.send(h11.Data(data=resp_body)))
                        sock.sendall(h11_conn.send(h11.EndOfMessage()))
                        h11_conn.start_next_cycle()
                    else:
                        break
        finally:
            server.on_socket_close()


class _LoopbackE2EServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self) -> None:
        self.large_plain: bytes = _build_large_text_payload()
        self.large_gzip: bytes = gzip.compress(self.large_plain, compresslevel=6)
        self._cond = threading.Condition()
        self._active_sockets = 0
        self._total_accepted = 0
        super().__init__(("127.0.0.1", 0), _H11RequestHandler)
        self.port: int = self.server_address[1]
        self.base_url: str = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(
            target=self.serve_forever,
            kwargs={"poll_interval": 0.01},
            name="httpx-lab-e2e-h11",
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
        self.shutdown()
        self.server_close()
        self._thread.join(timeout=5.0)

    def dispatch(
        self,
        target: str,
        headers: list[tuple[bytes, bytes]],
        body: bytes,
    ) -> tuple[int, list[tuple[bytes, bytes]], bytes]:
        path = target.split("?", 1)[0]
        if path == "/set-cookie":
            resp_body = b"cookies-set"
            resp_headers = [
                (b"content-type", b"text/plain"),
                (b"set-cookie", b"sid=e2e-alpha; Path=/"),
                (b"Set-Cookie", b"theme=dark; Path=/"),
                (b"X-Multi", b"one"),
                (b"x-multi", b"two"),
                (b"content-length", str(len(resp_body)).encode("ascii")),
            ]
            return 200, resp_headers, resp_body

        if path == "/echo":
            header_map: dict[str, list[str]] = {}
            for k, v in headers:
                key = k.decode("latin-1").lower()
                header_map.setdefault(key, []).append(v.decode("latin-1"))
            payload = json.dumps(
                {
                    "target": target,
                    "cookie": header_map.get("cookie", []),
                    "x_req": header_map.get("x-req", []),
                    "x_worker": header_map.get("x-worker-id", []),
                    "x_seq": header_map.get("x-seq", []),
                },
                sort_keys=True,
            ).encode("utf-8")
            return (
                200,
                [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(payload)).encode("ascii")),
                ],
                payload,
            )

        if path == "/large-plain":
            return (
                200,
                [
                    (b"content-type", b"text/plain; charset=utf-8"),
                    (b"content-length", str(len(self.large_plain)).encode("ascii")),
                ],
                self.large_plain,
            )

        if path == "/large-gzip":
            return (
                200,
                [
                    (b"content-type", b"text/plain; charset=utf-8"),
                    (b"content-encoding", b"gzip"),
                    (b"content-length", str(len(self.large_gzip)).encode("ascii")),
                ],
                self.large_gzip,
            )

        assert path == "/upload"
        hdr_lookup = {
            k.decode("latin-1").lower(): v.decode("latin-1") for k, v in headers
        }
        cl_value = int(hdr_lookup["content-length"])
        ct_value = hdr_lookup["content-type"]
        boundary = ct_value.split("boundary=", 1)[1].encode("ascii")
        framing_valid = (
            body.startswith(b"--" + boundary + b"\r\n")
            and body.endswith(b"--" + boundary + b"--\r\n")
            and b"X-Part-Tag: e2e-multipart-160k\r\n" in body
        )
        result = json.dumps(
            {
                "length": len(body),
                "content_length_match": cl_value == len(body),
                "framing_valid": framing_valid,
                "sha256": hashlib.sha256(body).hexdigest(),
            },
            sort_keys=True,
        ).encode("utf-8")
        return (
            200,
            [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(result)).encode("ascii")),
            ],
            result,
        )


@contextlib.contextmanager
def _run_e2e_server() -> typing.Iterator[_LoopbackE2EServer]:
    server = _LoopbackE2EServer()
    server.start()
    try:
        yield server
    finally:
        server.stop()


# ---------------------------------------------------------------------------
# 1. Keep-Alive + Headers + Cookies + URL Merging E2E Parity
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_e2e_keepalive_headers_cookies_and_url_merge_parity() -> None:
    limits = httpx.Limits(max_connections=1, max_keepalive_connections=1)

    with _run_e2e_server() as server:
        # Sync client over 1 persistent keep-alive socket
        accepted_before_sync = server.total_accepted
        with httpx.Client(
            base_url=server.base_url,
            limits=limits,
            trust_env=False,
        ) as sc:
            sr0 = sc.get("/set-cookie")
            sr1 = sc.get("/echo?k=from-str")
            sr2 = sc.get(
                httpx.URL("/echo?mode=url-obj"),
                headers=[("X-Req", "a"), ("x-req", "b")],
            )
            sc.params = {"base": "1"}
            sr3 = sc.get("/echo", params={"p1": "v1", "p2": "café"})
            sync_cookies = dict(sc.cookies.items())

        assert server.total_accepted == accepted_before_sync + 1
        assert await anyio.to_thread.run_sync(server.wait_zero_sockets) is True

        # Async client (asyncio & trio) over 1 persistent keep-alive socket
        accepted_before_async = server.total_accepted
        async with httpx.AsyncClient(
            base_url=server.base_url,
            limits=limits,
            trust_env=False,
        ) as ac:
            ar0 = await ac.get("/set-cookie")
            ar1 = await ac.get("/echo?k=from-str")
            ar2 = await ac.get(
                httpx.URL("/echo?mode=url-obj"),
                headers=[("X-Req", "a"), ("x-req", "b")],
            )
            ac.params = {"base": "1"}
            ar3 = await ac.get("/echo", params={"p1": "v1", "p2": "café"})
            async_cookies = dict(ac.cookies.items())

        assert server.total_accepted == accepted_before_async + 1
        assert await anyio.to_thread.run_sync(server.wait_zero_sockets) is True
        assert server.active_sockets == 0

        # Exact byte-for-byte parity across Sync & Async
        assert (
            sr0.headers.get_list("x-multi")
            == ar0.headers.get_list("x-multi")
            == [
                "one",
                "two",
            ]
        )
        assert sync_cookies == async_cookies == {"sid": "e2e-alpha", "theme": "dark"}
        assert sr1.content == ar1.content
        assert sr2.content == ar2.content
        assert sr3.content == ar3.content

        echo1 = sr1.json()
        assert echo1["target"] == "/echo?k=from-str"
        assert "sid=e2e-alpha" in echo1["cookie"][0]
        assert "theme=dark" in echo1["cookie"][0]
        assert sr2.json()["x_req"] == ["a", "b"]
        assert sr2.json()["target"] == "/echo?mode=url-obj"
        assert sr3.json()["target"] == "/echo?base=1&p1=v1&p2=caf%C3%A9"


# ---------------------------------------------------------------------------
# 2. Concurrent pool=8 E2E Isolation (asyncio & trio)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_e2e_concurrent_pool_8_isolation_and_zero_leaks() -> None:
    concurrency = 8
    reqs_per_worker = 4
    limits = httpx.Limits(
        max_connections=concurrency, max_keepalive_connections=concurrency
    )

    with _run_e2e_server() as server:
        completed: list[tuple[int, int]] = []

        async with httpx.AsyncClient(
            base_url=server.base_url,
            limits=limits,
            trust_env=False,
        ) as client:

            async def _worker(worker_id: int) -> None:
                for seq in range(reqs_per_worker):
                    resp = await client.get(
                        "/echo",
                        params={"wid": str(worker_id), "seq": str(seq)},
                        headers={
                            "X-Worker-Id": f"w-{worker_id}",
                            "X-Seq": f"s-{seq}",
                        },
                    )
                    assert resp.status_code == 200
                    body = resp.json()
                    assert body["target"] == f"/echo?wid={worker_id}&seq={seq}"
                    assert body["x_worker"] == [f"w-{worker_id}"]
                    assert body["x_seq"] == [f"s-{seq}"]
                    completed.append((worker_id, seq))

            async with anyio.create_task_group() as tg:
                for wid in range(concurrency):
                    tg.start_soon(_worker, wid)

        assert len(completed) == concurrency * reqs_per_worker
        assert len(set(completed)) == concurrency * reqs_per_worker
        assert await anyio.to_thread.run_sync(server.wait_zero_sockets) is True
        assert server.active_sockets == 0


# ---------------------------------------------------------------------------
# 3. Large Streaming (Plain + Gzip) + chunk_size E2E SHA-256 Parity
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_e2e_large_streaming_plain_and_gzip_sha256_parity() -> None:
    limits = httpx.Limits(max_connections=1, max_keepalive_connections=1)

    with _run_e2e_server() as server:
        expected_plain_sha = hashlib.sha256(server.large_plain).hexdigest()
        expected_gzip_sha = hashlib.sha256(server.large_gzip).hexdigest()
        expected_lines = server.large_plain.decode("utf-8").splitlines()

        # Sync client streaming reads
        with httpx.Client(
            base_url=server.base_url, limits=limits, trust_env=False
        ) as sc:
            for path, expected_wire_len in (
                ("/large-plain", len(server.large_plain)),
                ("/large-gzip", len(server.large_gzip)),
            ):
                with sc.stream("GET", path) as r_none:
                    h_none = hashlib.sha256()
                    for chunk in r_none.iter_bytes(chunk_size=None):
                        h_none.update(chunk)
                    assert h_none.hexdigest() == expected_plain_sha
                    assert r_none.num_bytes_downloaded == expected_wire_len

                with sc.stream("GET", path) as r_4k:
                    h_4k = hashlib.sha256()
                    for chunk in r_4k.iter_bytes(chunk_size=4096):
                        assert 0 < len(chunk) <= 4096
                        h_4k.update(chunk)
                    assert h_4k.hexdigest() == expected_plain_sha
                    assert r_4k.num_bytes_downloaded == expected_wire_len

            with sc.stream("GET", "/large-gzip") as r_raw:
                h_raw = hashlib.sha256()
                for chunk in r_raw.iter_raw(chunk_size=None):
                    h_raw.update(chunk)
                assert h_raw.hexdigest() == expected_gzip_sha
                assert r_raw.num_bytes_downloaded == len(server.large_gzip)

            with sc.stream("GET", "/large-gzip") as r_lines:
                assert list(r_lines.iter_lines()) == expected_lines
                assert r_lines.num_bytes_downloaded == len(server.large_gzip)

        assert await anyio.to_thread.run_sync(server.wait_zero_sockets) is True

        # Async client streaming reads (asyncio & trio)
        async with httpx.AsyncClient(
            base_url=server.base_url, limits=limits, trust_env=False
        ) as ac:
            for path, expected_wire_len in (
                ("/large-plain", len(server.large_plain)),
                ("/large-gzip", len(server.large_gzip)),
            ):
                async with ac.stream("GET", path) as ar_none:
                    ah_none = hashlib.sha256()
                    async for chunk in ar_none.aiter_bytes(chunk_size=None):
                        ah_none.update(chunk)
                    assert ah_none.hexdigest() == expected_plain_sha
                    assert ar_none.num_bytes_downloaded == expected_wire_len

                async with ac.stream("GET", path) as ar_4k:
                    ah_4k = hashlib.sha256()
                    async for chunk in ar_4k.aiter_bytes(chunk_size=4096):
                        assert 0 < len(chunk) <= 4096
                        ah_4k.update(chunk)
                    assert ah_4k.hexdigest() == expected_plain_sha
                    assert ar_4k.num_bytes_downloaded == expected_wire_len

            async with ac.stream("GET", "/large-gzip") as ar_raw:
                ah_raw = hashlib.sha256()
                async for chunk in ar_raw.aiter_raw(chunk_size=None):
                    ah_raw.update(chunk)
                assert ah_raw.hexdigest() == expected_gzip_sha
                assert ar_raw.num_bytes_downloaded == len(server.large_gzip)

            async with ac.stream("GET", "/large-gzip") as ar_lines:
                assert [line async for line in ar_lines.aiter_lines()] == expected_lines
                assert ar_lines.num_bytes_downloaded == len(server.large_gzip)

        assert await anyio.to_thread.run_sync(server.wait_zero_sockets) is True
        assert server.active_sockets == 0


# ---------------------------------------------------------------------------
# 4. Multipart Coalescing Real-Socket Wire Integrity (Sync, asyncio & trio)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_e2e_multipart_coalescing_wire_integrity_sync_and_async() -> None:
    boundary = "e2e-multipart-boundary-999"
    ct_header = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
    form_data = {f"field_{i:02d}": f"val-{i:02d}-café-日本語" for i in range(24)}
    blob = bytes((i * 37) % 256 for i in range(UPLOAD_E2E_BYTES))

    with _run_e2e_server() as server:
        with httpx.Client(base_url=server.base_url, trust_env=False) as sc:
            sr = sc.post(
                "/upload",
                headers=ct_header,
                data=form_data,
                files={
                    "artifact": (
                        "payload.bin",
                        io.BytesIO(blob),
                        "application/octet-stream",
                        {"X-Part-Tag": "e2e-multipart-160k"},
                    )
                },
            )
            assert sr.status_code == 200
            sync_info = sr.json()

        assert await anyio.to_thread.run_sync(server.wait_zero_sockets) is True

        async with httpx.AsyncClient(base_url=server.base_url, trust_env=False) as ac:
            ar = await ac.post(
                "/upload",
                headers=ct_header,
                data=form_data,
                files={
                    "artifact": (
                        "payload.bin",
                        io.BytesIO(blob),
                        "application/octet-stream",
                        {"X-Part-Tag": "e2e-multipart-160k"},
                    )
                },
            )
            assert ar.status_code == 200
            async_info = ar.json()

        assert await anyio.to_thread.run_sync(server.wait_zero_sockets) is True
        assert server.active_sockets == 0

        assert sync_info["content_length_match"] is True
        assert sync_info["framing_valid"] is True
        assert sync_info["length"] > UPLOAD_E2E_BYTES
        assert sync_info == async_info
