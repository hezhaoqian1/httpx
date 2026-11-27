from __future__ import annotations

import contextlib
import gzip
import io
import socket
import socketserver
import sys
import threading
import typing

import anyio
import brotli
import pytest

import httpx
from httpx._transports._asyncio_backend import _AutoAsyncNetworkBackend

# ---------------------------------------------------------------------------
# Minimal Local HTTP/1.1 Loopback Server (for Risk #4 local_address parity)
# ---------------------------------------------------------------------------


class _LoopbackOkHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        server = self.server
        assert isinstance(server, _LoopbackOkServer)
        sock = self.request
        assert isinstance(sock, socket.socket)
        server.on_open()
        try:
            with contextlib.suppress(OSError):
                sock.settimeout(1.0)
                buf = b""
                while b"\r\n\r\n" not in buf:
                    chunk = sock.recv(4096)
                    assert chunk
                    buf += chunk
                body = b'{"ok":true}'
                resp = (
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: application/json\r\n"
                    b"Content-Length: " + str(len(body)).encode("ascii") + b"\r\n"
                    b"Connection: close\r\n"
                    b"\r\n" + body
                )
                sock.sendall(resp)
        finally:
            server.on_close()


class _LoopbackOkServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._active = 0
        super().__init__(("127.0.0.1", 0), _LoopbackOkHandler)
        self.base_url = f"http://127.0.0.1:{self.server_address[1]}"
        self._thread = threading.Thread(
            target=self.serve_forever,
            kwargs={"poll_interval": 0.01},
            name="httpx-lab-pr12-loopback",
            daemon=True,
        )

    def on_open(self) -> None:
        with self._cond:
            self._active += 1

    def on_close(self) -> None:
        with self._cond:
            self._active -= 1
            self._cond.notify_all()

    def wait_zero_sockets(self, timeout: float = 2.0) -> bool:
        with self._cond:
            return self._cond.wait_for(lambda: self._active == 0, timeout=timeout)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self.wait_zero_sockets(timeout=2.0)
        self.shutdown()
        self.server_close()
        self._thread.join(timeout=5.0)


@contextlib.contextmanager
def _loopback_ok_server() -> typing.Iterator[_LoopbackOkServer]:
    srv = _LoopbackOkServer()
    srv.start()
    try:
        yield srv
    finally:
        srv.stop()


# ---------------------------------------------------------------------------
# Risk #1: Cross-Origin Redirect Representation Metadata Stripping (Sync & Async)
# ---------------------------------------------------------------------------

_REPRESENTATION_HEADERS: tuple[str, ...] = (
    "content-type",
    "content-encoding",
    "content-language",
    "content-location",
    "content-length",
    "transfer-encoding",
)

_REDIRECT_META_CASES: list[tuple[str, int, bool]] = [
    ("POST", 303, True),
    ("PUT", 303, True),
    ("POST", 302, True),
    ("PUT", 302, True),
    ("POST", 301, True),
    ("POST", 307, False),
    ("PUT", 308, False),
]


def _make_redirect_meta_handler(
    status_code: int,
    seen: list[httpx.Request],
) -> typing.Callable[[httpx.Request], httpx.Response]:
    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.host == "origin-a.example":
            return httpx.Response(
                status_code,
                headers={"Location": "https://origin-b.example/target"},
            )
        return httpx.Response(200, text="done")

    return _handler


def _assert_redirect_meta_outcome(
    seen: list[httpx.Request],
    *,
    method: str,
    should_strip: bool,
) -> None:
    assert len(seen) == 2
    first_req, second_req = seen
    assert first_req.headers["content-type"].startswith(
        "multipart/form-data; boundary="
    )
    assert second_req.url == httpx.URL("https://origin-b.example/target")
    if should_strip:
        assert second_req.method == "GET"
        for hdr in _REPRESENTATION_HEADERS:
            assert hdr not in second_req.headers, f"Leaked header {hdr!r} on GET"
    else:
        assert second_req.method == method
        assert second_req.headers["content-type"] == first_req.headers["content-type"]
        assert second_req.headers["content-encoding"] == "identity"
        assert second_req.headers["content-language"] == "en-US"
        assert second_req.headers["content-location"] == "/uploads/secret.txt"
        assert "content-length" in second_req.headers


@pytest.mark.parametrize(
    ("method", "status_code", "should_strip"), _REDIRECT_META_CASES
)
def test_pr12_risk1_sync_redirect_representation_metadata_stripping(
    method: str,
    status_code: int,
    should_strip: bool,
) -> None:
    seen: list[httpx.Request] = []
    extra_headers = {
        "Content-Encoding": "identity",
        "Content-Language": "en-US",
        "Content-Location": "/uploads/secret.txt",
    }
    with httpx.Client(
        transport=httpx.MockTransport(_make_redirect_meta_handler(status_code, seen)),
        follow_redirects=True,
        trust_env=False,
    ) as client:
        resp = client.request(
            method,
            "https://origin-a.example/upload",
            files={"doc": ("note.txt", b"payload-bytes", "text/plain")},
            headers=extra_headers,
        )
    assert resp.status_code == 200
    _assert_redirect_meta_outcome(seen, method=method, should_strip=should_strip)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("method", "status_code", "should_strip"), _REDIRECT_META_CASES
)
async def test_pr12_risk1_async_redirect_representation_metadata_stripping(
    method: str,
    status_code: int,
    should_strip: bool,
) -> None:
    seen: list[httpx.Request] = []
    extra_headers = {
        "Content-Encoding": "identity",
        "Content-Language": "en-US",
        "Content-Location": "/uploads/secret.txt",
    }
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_make_redirect_meta_handler(status_code, seen)),
        follow_redirects=True,
        trust_env=False,
    ) as client:
        resp = await client.request(
            method,
            "https://origin-a.example/upload",
            files={"doc": ("note.txt", b"payload-bytes", "text/plain")},
            headers=extra_headers,
        )
    assert resp.status_code == 200
    _assert_redirect_meta_outcome(seen, method=method, should_strip=should_strip)


# ---------------------------------------------------------------------------
# Risk #2: IPv6 Canonical Origin Parity + @ / Backslash Host Smuggling
# ---------------------------------------------------------------------------


def _make_ipv6_redirect_handler(
    target_url: str,
    seen: list[httpx.Request],
) -> typing.Callable[[httpx.Request], httpx.Response]:
    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/start":
            return httpx.Response(302, headers={"Location": target_url})
        return httpx.Response(200, text="ok")

    return _handler


def _make_ipv6_digest_handler(
    seen: list[httpx.Request],
    challenges: list[int],
) -> typing.Callable[[httpx.Request], httpx.Response]:
    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if "authorization" not in request.headers:
            challenges.append(1)
            return httpx.Response(
                401,
                headers={
                    "WWW-Authenticate": (
                        'Digest realm="ipv6-realm", nonce="nonce-xyz", qop="auth"'
                    )
                },
            )
        return httpx.Response(200, text="authed")

    return _handler


def test_pr12_risk2_sync_ipv6_canonical_origin_redirect_and_digest_auth() -> None:
    auth_hdrs = {
        "Authorization": "Bearer secret-token",
        "Proxy-Authorization": "Basic cHJveHk6cGFzcw==",
    }

    # 1. Same canonical IPv6 origin preserves Authorization & Proxy-Authorization
    seen_same: list[httpx.Request] = []
    with httpx.Client(
        transport=httpx.MockTransport(
            _make_ipv6_redirect_handler("https://[2001:db8::1]/dest", seen_same)
        ),
        follow_redirects=True,
        trust_env=False,
    ) as client:
        r = client.get("https://[2001:0db8::1]/start", headers=auth_hdrs)
    assert r.status_code == 200
    assert seen_same[-1].headers.get("authorization") == "Bearer secret-token"
    assert seen_same[-1].headers.get("proxy-authorization") == "Basic cHJveHk6cGFzcw=="

    # 2. HTTP -> HTTPS upgrade across canonical ::1 preserves Auth, strips Proxy-Auth
    seen_upg: list[httpx.Request] = []
    with httpx.Client(
        transport=httpx.MockTransport(
            _make_ipv6_redirect_handler("https://[::1]/dest", seen_upg)
        ),
        follow_redirects=True,
        trust_env=False,
    ) as client:
        r_upg = client.get("http://[0:0:0:0:0:0:0:1]/start", headers=auth_hdrs)
    assert r_upg.status_code == 200
    assert seen_upg[-1].headers.get("authorization") == "Bearer secret-token"
    assert "proxy-authorization" not in seen_upg[-1].headers

    # 3. DigestAuth reuses cached challenge across canonical IPv6 representations
    seen_dig: list[httpx.Request] = []
    challenges: list[int] = []
    auth = httpx.DigestAuth("alice", "s3cr3t")
    with httpx.Client(
        transport=httpx.MockTransport(_make_ipv6_digest_handler(seen_dig, challenges)),
        auth=auth,
        trust_env=False,
    ) as client:
        d1 = client.get("https://[2001:0db8::1]/res")
        d2 = client.get("https://[2001:db8::1]/res")
    assert d1.status_code == 200
    assert d2.status_code == 200
    assert len(challenges) == 1
    assert len(seen_dig) == 3
    assert "nc=00000002" in seen_dig[-1].headers["authorization"]


@pytest.mark.anyio
async def test_pr12_risk2_async_ipv6_canonical_origin_redirect_and_digest_auth() -> (
    None
):
    auth_hdrs = {
        "Authorization": "Bearer secret-token",
        "Proxy-Authorization": "Basic cHJveHk6cGFzcw==",
    }

    # 1. Same canonical IPv6 origin preserves Authorization & Proxy-Authorization
    seen_same: list[httpx.Request] = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            _make_ipv6_redirect_handler("https://[2001:db8::1]/dest", seen_same)
        ),
        follow_redirects=True,
        trust_env=False,
    ) as client:
        r = await client.get("https://[2001:0db8::1]/start", headers=auth_hdrs)
    assert r.status_code == 200
    assert seen_same[-1].headers.get("authorization") == "Bearer secret-token"
    assert seen_same[-1].headers.get("proxy-authorization") == "Basic cHJveHk6cGFzcw=="

    # 2. HTTP -> HTTPS upgrade across canonical ::1 preserves Auth, strips Proxy-Auth
    seen_upg: list[httpx.Request] = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            _make_ipv6_redirect_handler("https://[::1]/dest", seen_upg)
        ),
        follow_redirects=True,
        trust_env=False,
    ) as client:
        r_upg = await client.get("http://[0:0:0:0:0:0:0:1]/start", headers=auth_hdrs)
    assert r_upg.status_code == 200
    assert seen_upg[-1].headers.get("authorization") == "Bearer secret-token"
    assert "proxy-authorization" not in seen_upg[-1].headers

    # 3. DigestAuth reuses cached challenge across canonical IPv6 representations
    seen_dig: list[httpx.Request] = []
    challenges: list[int] = []
    auth = httpx.DigestAuth("alice", "s3cr3t")
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_make_ipv6_digest_handler(seen_dig, challenges)),
        auth=auth,
        trust_env=False,
    ) as client:
        d1 = await client.get("https://[2001:0db8::1]/res")
        d2 = await client.get("https://[2001:db8::1]/res")
    assert d1.status_code == 200
    assert d2.status_code == 200
    assert len(challenges) == 1
    assert len(seen_dig) == 3
    assert "nc=00000002" in seen_dig[-1].headers["authorization"]


def test_pr12_risk2_host_and_netloc_at_sign_and_backslash_smuggling_rejected() -> None:
    base = httpx.URL("https://example.com/")
    with pytest.raises(httpx.InvalidURL):
        base.copy_with(host="user@evil.com")
    with pytest.raises(httpx.InvalidURL):
        base.copy_with(netloc=b"user@evil.com")
    with pytest.raises(httpx.InvalidURL):
        httpx.URL("https://xn--n3h.evil\\good.com/")
    with pytest.raises(httpx.InvalidURL):
        httpx.URL('https://xn--n3h.evil"good.com/')
    with pytest.raises(httpx.InvalidURL):
        httpx.URL("https://xn--n3h.evil|good.com/")


# ---------------------------------------------------------------------------
# Risk #3: WSGITransport PEP 3333 .close() + Sync/Async Upload Generator Close
# ---------------------------------------------------------------------------


def test_pr12_risk3_wsgi_transport_pep3333_close_on_exc_info_and_mid_iteration() -> (
    None
):
    # (a) PEP 3333 closable iterable closed when start_response receives exc_info
    closed_exc_info = False

    class _ClosableWSGIResult:
        def __iter__(self) -> typing.Iterator[bytes]:
            return iter(())  # covered via direct check below

        def close(self) -> None:
            nonlocal closed_exc_info
            closed_exc_info = True

    def _app_exc_info(
        environ: dict[str, typing.Any],
        start_response: typing.Callable[..., typing.Any],
    ) -> typing.Iterable[bytes]:
        exc = RuntimeError("wsgi-exc-info-boom")
        start_response(
            "500 Internal Server Error",
            [("Content-Type", "text/plain")],
            (RuntimeError, exc, None),
        )
        body = _ClosableWSGIResult()
        assert list(body) == []
        return body

    with httpx.Client(
        transport=httpx.WSGITransport(app=_app_exc_info, raise_app_exceptions=True),
        trust_env=False,
    ) as client:
        with pytest.raises(RuntimeError, match="wsgi-exc-info-boom"):
            client.get("http://testserver/exc")
    assert closed_exc_info is True

    # (b) Generator closed when raising mid-iteration
    closed_mid_iter = False

    def _app_mid_iter(
        environ: dict[str, typing.Any],
        start_response: typing.Callable[..., typing.Any],
    ) -> typing.Iterable[bytes]:
        start_response("200 OK", [("Content-Type", "text/plain")])

        def _body() -> typing.Iterator[bytes]:
            nonlocal closed_mid_iter
            try:
                yield b"chunk-1"
                raise RuntimeError("wsgi-mid-iter-boom")
            finally:
                closed_mid_iter = True

        return _body()

    with httpx.Client(
        transport=httpx.WSGITransport(app=_app_mid_iter, raise_app_exceptions=True),
        trust_env=False,
    ) as client:
        with pytest.raises(RuntimeError, match="wsgi-mid-iter-boom"):
            client.get("http://testserver/mid")
    assert closed_mid_iter is True


def test_pr12_risk3_sync_upload_generator_closed_on_transport_error() -> None:
    gen_closed = False

    def _upload_gen() -> typing.Iterator[bytes]:
        nonlocal gen_closed
        try:
            for chunk in (b"part-1", b"part-2"):
                yield chunk
        finally:
            gen_closed = True

    class _FailAfterFirstChunkTransport(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            assert isinstance(request.stream, httpx.SyncByteStream)
            it = iter(request.stream)
            assert next(it) == b"part-1"
            raise httpx.WriteError("sync-transport-write-boom")

    with httpx.Client(
        transport=_FailAfterFirstChunkTransport(),
        trust_env=False,
    ) as client:
        with pytest.raises(httpx.WriteError, match="sync-transport-write-boom"):
            client.post("https://example.com/upload", content=_upload_gen())
    assert gen_closed is True


@pytest.mark.anyio
async def test_pr12_risk3_async_upload_generator_closed_on_error_and_cancel() -> None:
    # (a) Transport error mid-upload closes async generator deterministically
    err_gen_closed = False

    async def _err_upload_gen() -> typing.AsyncIterator[bytes]:
        nonlocal err_gen_closed
        try:
            for chunk in (b"async-part-1", b"async-part-2"):
                yield chunk
        finally:
            err_gen_closed = True

    class _AsyncFailTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            assert isinstance(request.stream, httpx.AsyncByteStream)
            ait = request.stream.__aiter__()
            assert await anext(ait) == b"async-part-1"
            raise httpx.WriteError("async-transport-write-boom")

    async with httpx.AsyncClient(
        transport=_AsyncFailTransport(),
        trust_env=False,
    ) as client:
        with pytest.raises(httpx.WriteError, match="async-transport-write-boom"):
            await client.post("https://example.com/upload", content=_err_upload_gen())
    assert err_gen_closed is True

    # (b) CancelScope cancellation mid-upload closes async generator deterministically
    cancel_gen_closed = False
    chunk_seen = anyio.Event()

    async def _cancel_upload_gen() -> typing.AsyncIterator[bytes]:
        nonlocal cancel_gen_closed
        try:
            for chunk in (b"cancel-part-1", b"cancel-part-2"):
                yield chunk
        finally:
            cancel_gen_closed = True

    class _AsyncStallTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            assert isinstance(request.stream, httpx.AsyncByteStream)
            ait = request.stream.__aiter__()
            assert await anext(ait) == b"cancel-part-1"
            chunk_seen.set()
            while True:
                await anyio.sleep(5.0)

    async with httpx.AsyncClient(
        transport=_AsyncStallTransport(),
        trust_env=False,
    ) as client:
        with anyio.CancelScope() as scope:

            async def _do_post() -> None:
                await client.post(
                    "https://example.com/upload", content=_cancel_upload_gen()
                )

            async def _trigger_cancel() -> None:
                await chunk_seen.wait()
                scope.cancel()

            async with anyio.create_task_group() as tg:
                tg.start_soon(_do_post)
                tg.start_soon(_trigger_cancel)

    assert scope.cancelled_caught is True
    assert cancel_gen_closed is True


def test_pr12_risk3_sync_caller_bytesio_and_unstarted_generator_preserved() -> None:
    # 1. Caller-owned io.BytesIO stays open after ConnectError AND Response.read()
    buf = io.BytesIO(b"payload")

    class _ConnectFailOnceTransport(httpx.BaseTransport):
        def __init__(self) -> None:
            self.calls = 0

        def handle_request(self, request: httpx.Request) -> httpx.Response:
            self.calls += 1
            if self.calls <= 2:
                raise httpx.ConnectError("pre-read-connect-error")
            assert isinstance(request.stream, httpx.SyncByteStream)
            return httpx.Response(200, content=b"".join(request.stream))

    transport = _ConnectFailOnceTransport()
    with httpx.Client(transport=transport, trust_env=False) as client:
        with pytest.raises(httpx.ConnectError, match="pre-read-connect-error"):
            client.post("https://example.com/upload", content=buf)
        assert not buf.closed
        assert buf.getvalue() == b"payload"

        resp_buf = httpx.Response(200, content=buf)
        assert resp_buf.read() == b"payload"
        assert not buf.closed

        # 2. Unstarted Sync generator stays open on pre-read ConnectError (retryable!)
        closed = False

        def _sync_gen() -> typing.Iterator[bytes]:
            nonlocal closed
            try:
                yield b"retry-sync"
            finally:
                closed = True

        gen = _sync_gen()
        with pytest.raises(httpx.ConnectError, match="pre-read-connect-error"):
            client.post("https://example.com/upload", content=gen)
        assert closed is False

        ok = client.post("https://example.com/upload", content=gen)
        assert ok.status_code == 200
        assert ok.content == b"retry-sync"
        assert closed is True


@pytest.mark.anyio
async def test_pr12_risk3_async_unstarted_generator_preserved_for_retry() -> None:
    closed = False

    async def _async_gen() -> typing.AsyncIterator[bytes]:
        nonlocal closed
        try:
            yield b"retry-async"
        finally:
            closed = True

    class _AsyncFailFirstTransport(httpx.AsyncBaseTransport):
        def __init__(self) -> None:
            self.calls = 0

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            self.calls += 1
            if self.calls == 1:
                raise httpx.ConnectError("pre-read-async-connect-error")
            assert isinstance(request.stream, httpx.AsyncByteStream)
            body = b"".join([chunk async for chunk in request.stream])
            return httpx.Response(200, content=body)

    agen = _async_gen()
    async with httpx.AsyncClient(
        transport=_AsyncFailFirstTransport(), trust_env=False
    ) as client:
        with pytest.raises(httpx.ConnectError, match="pre-read-async-connect-error"):
            await client.post("https://example.com/upload", content=agen)
        assert closed is False

        ok = await client.post("https://example.com/upload", content=agen)
        assert ok.status_code == 200
        assert ok.content == b"retry-async"
        assert closed is True


# ---------------------------------------------------------------------------
# Risk #4: local_address="localhost", >63-char DNS Label, Windows UDS Parity
# ---------------------------------------------------------------------------


def test_pr12_risk4_sync_local_address_localhost_long_dns_label_and_windows_uds() -> (
    None
):
    with _loopback_ok_server() as srv:
        with httpx.Client(
            transport=httpx.HTTPTransport(local_address="localhost"),
            trust_env=False,
            timeout=httpx.Timeout(2.0),
        ) as client:
            resp = client.get(f"{srv.base_url}/ok")
        assert resp.status_code == 200
        assert resp.json() == {"ok": True}
        assert srv.wait_zero_sockets()

    long_url = f"http://{'a' * 64}.invalid/"
    with httpx.Client(trust_env=False, timeout=httpx.Timeout(2.0)) as client:
        with pytest.raises(httpx.ConnectError):
            client.get(long_url)

    expected_uds_exc: type[Exception] = (
        RuntimeError if sys.platform == "win32" else httpx.ConnectError
    )
    with httpx.Client(
        transport=httpx.HTTPTransport(uds="/tmp/httpx-pr12-nonexistent.sock"),
        trust_env=False,
        timeout=httpx.Timeout(2.0),
    ) as uds_client:
        with pytest.raises(expected_uds_exc):
            uds_client.get("http://localhost/")


@pytest.mark.anyio
@pytest.mark.parametrize("backend_mode", ["default", "auto"])
async def test_pr12_risk4_async_local_address_localhost_long_dns_and_windows_uds(
    backend_mode: str,
    anyio_backend_name: str,
) -> None:
    def _make_transport(
        *,
        local_address: str | None = None,
        uds: str | None = None,
    ) -> httpx.AsyncHTTPTransport:
        if backend_mode == "auto":
            return httpx.AsyncHTTPTransport(
                local_address=local_address,
                uds=uds,
                trust_env=False,
                network_backend=_AutoAsyncNetworkBackend(),
            )
        return httpx.AsyncHTTPTransport(
            local_address=local_address,
            uds=uds,
            trust_env=False,
        )

    local_addr = (
        "127.0.0.1"
        if anyio_backend_name == "asyncio" and backend_mode == "default"
        else "localhost"
    )
    with _loopback_ok_server() as srv:
        async with httpx.AsyncClient(
            transport=_make_transport(local_address=local_addr),
            trust_env=False,
            timeout=httpx.Timeout(2.0),
        ) as client:
            resp = await client.get(f"{srv.base_url}/ok")
        assert resp.status_code == 200
        assert resp.json() == {"ok": True}
        assert srv.wait_zero_sockets()

    long_url = f"http://{'a' * 64}.invalid/"
    async with httpx.AsyncClient(
        transport=_make_transport(),
        trust_env=False,
        timeout=httpx.Timeout(2.0),
    ) as client:
        with pytest.raises(httpx.ConnectError):
            await client.get(long_url)

    expected_uds_exc: type[Exception] = (
        RuntimeError if sys.platform == "win32" else httpx.ConnectError
    )
    async with httpx.AsyncClient(
        transport=_make_transport(uds="/tmp/httpx-pr12-nonexistent.sock"),
        trust_env=False,
        timeout=httpx.Timeout(2.0),
    ) as uds_client:
        with pytest.raises(expected_uds_exc):
            await uds_client.get("http://localhost/")


# ---------------------------------------------------------------------------
# Risk #5: Content-Encoding Decoders (Multi-Member Gzip, Empty Multi, Truncated Brotli)
# ---------------------------------------------------------------------------


class _ChunkedSyncStream(httpx.SyncByteStream):
    def __init__(self, payload: bytes, step: int = 7) -> None:
        self._payload = payload
        self._step = step

    def __iter__(self) -> typing.Iterator[bytes]:
        for i in range(0, len(self._payload), self._step):
            yield self._payload[i : i + self._step]


class _ChunkedAsyncStream(httpx.AsyncByteStream):
    def __init__(self, payload: bytes, step: int = 7) -> None:
        self._payload = payload
        self._step = step

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        for i in range(0, len(self._payload), self._step):
            yield self._payload[i : i + self._step]


def _build_decoder_fixtures() -> tuple[bytes, bytes]:
    multi_gzip = gzip.compress(b"hello ") + gzip.compress(b"world")
    full_br = brotli.compress(b"the quick brown fox jumps over the lazy dog " * 8)
    truncated_br = full_br[:-8]
    return multi_gzip, truncated_br


def test_pr12_risk5_sync_decoders_multi_gzip_empty_multi_and_truncated_brotli() -> None:
    multi_gzip, truncated_br = _build_decoder_fixtures()

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/multi-gzip":
            return httpx.Response(
                200,
                headers={"Content-Encoding": "gzip"},
                stream=_ChunkedSyncStream(multi_gzip, step=7),
            )
        if request.url.path == "/empty-multi":
            return httpx.Response(
                200,
                headers={"Content-Encoding": "zstd, gzip"},
                content=b"",
            )
        assert request.url.path == "/truncated-br"
        return httpx.Response(
            200,
            headers={"Content-Encoding": "br"},
            stream=_ChunkedSyncStream(truncated_br, step=11),
        )

    with httpx.Client(
        transport=httpx.MockTransport(_handler),
        trust_env=False,
    ) as client:
        # 1. Multi-member gzip (one-shot + streaming iter_bytes)
        assert client.get("https://example.com/multi-gzip").content == b"hello world"
        with client.stream("GET", "https://example.com/multi-gzip") as s_resp:
            assert b"".join(s_resp.iter_bytes()) == b"hello world"

        # 2. Empty body with Content-Encoding: zstd, gzip -> b"" (no DecodingError)
        assert client.get("https://example.com/empty-multi").content == b""

        # 3. Truncated brotli raises DecodingError (one-shot + streaming)
        with pytest.raises(httpx.DecodingError):
            client.get("https://example.com/truncated-br")
        with pytest.raises(httpx.DecodingError):
            with client.stream("GET", "https://example.com/truncated-br") as br_resp:
                b"".join(br_resp.iter_bytes())


@pytest.mark.anyio
async def test_pr12_risk5_async_decoders_multi_gzip_empty_multi_and_truncated_br() -> (
    None
):
    multi_gzip, truncated_br = _build_decoder_fixtures()

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/multi-gzip":
            return httpx.Response(
                200,
                headers={"Content-Encoding": "gzip"},
                stream=_ChunkedAsyncStream(multi_gzip, step=7),
            )
        if request.url.path == "/empty-multi":
            return httpx.Response(
                200,
                headers={"Content-Encoding": "zstd, gzip"},
                content=b"",
            )
        assert request.url.path == "/truncated-br"
        return httpx.Response(
            200,
            headers={"Content-Encoding": "br"},
            stream=_ChunkedAsyncStream(truncated_br, step=11),
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_handler),
        trust_env=False,
    ) as client:
        # 1. Multi-member gzip (one-shot + streaming aiter_bytes)
        r_gz = await client.get("https://example.com/multi-gzip")
        assert r_gz.content == b"hello world"
        async with client.stream("GET", "https://example.com/multi-gzip") as s_resp:
            chunks = [c async for c in s_resp.aiter_bytes()]
            assert b"".join(chunks) == b"hello world"

        # 2. Empty body with Content-Encoding: zstd, gzip -> b"" (no DecodingError)
        r_empty = await client.get("https://example.com/empty-multi")
        assert r_empty.content == b""

        # 3. Truncated brotli raises DecodingError (one-shot + streaming)
        with pytest.raises(httpx.DecodingError):
            await client.get("https://example.com/truncated-br")
        with pytest.raises(httpx.DecodingError):
            async with client.stream(
                "GET", "https://example.com/truncated-br"
            ) as br_resp:
                [c async for c in br_resp.aiter_bytes()]
