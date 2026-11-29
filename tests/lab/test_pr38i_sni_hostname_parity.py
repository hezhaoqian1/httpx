from __future__ import annotations

import socket
import ssl
import threading
import typing

import anyio
import pytest
import trustme

import httpx
from httpx._transports._asyncio_backend import _AsyncIONetworkBackend
from httpx._transports.default import _normalize_request_extensions


class _OneShotTLSServer:
    def __init__(self) -> None:
        self.ca = trustme.CA()
        self.server_cert = self.ca.issue_cert("127.0.0.1")
        self.server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.server_cert.configure_cert(self.server_ctx)
        self.client_ctx = ssl.create_default_context()
        self.ca.configure_trust(self.client_ctx)
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.bind(("127.0.0.1", 0))
        self.port: int = self._sock.getsockname()[1]
        self._sock.listen(16)
        self._sock.settimeout(0.2)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def __enter__(self) -> _OneShotTLSServer:
        self._thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self._stop.set()
        self._sock.close()
        self._thread.join(timeout=2.0)

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except OSError:
                continue
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(2.0)
            with self.server_ctx.wrap_socket(conn, server_side=True) as tls_conn:
                tls_conn.recv(4096)
                tls_conn.sendall(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Length: 2\r\n"
                    b"Connection: close\r\n\r\n"
                    b"ok"
                )
        except OSError:  # pragma: no cover
            pass
        finally:
            conn.close()


def _assert_sync_matrix(server: _OneShotTLSServer) -> None:
    url = f"https://127.0.0.1:{server.port}/"
    with httpx.Client(verify=server.client_ctx, trust_env=False) as client:
        for bad_sni in ("bad\ud800host", "\u05d01a.com", b"\xff\xfe"):
            with pytest.raises(httpx.ConnectError):
                client.get(url, extensions={"sni_hostname": bad_sni})

        ext: dict[str, typing.Any] = {"sni_hostname": b"127.0.0.1"}
        resp = client.get(url, extensions=ext)
        assert resp.status_code == 200
        assert resp.content == b"ok"
        assert ext["sni_hostname"] == b"127.0.0.1"


async def _assert_async_matrix(
    server: _OneShotTLSServer,
    *,
    network_backend: typing.Any = None,
) -> None:
    url = f"https://127.0.0.1:{server.port}/"
    transport = httpx.AsyncHTTPTransport(
        verify=server.client_ctx,
        trust_env=False,
        network_backend=network_backend,
    )
    async with httpx.AsyncClient(transport=transport) as client:
        for bad_sni in ("bad\ud800host", "\u05d01a.com", b"\xff\xfe"):
            with pytest.raises(httpx.ConnectError):
                await client.get(url, extensions={"sni_hostname": bad_sni})

        ext: dict[str, typing.Any] = {"sni_hostname": b"127.0.0.1"}
        resp = await client.get(url, extensions=ext)
        assert resp.status_code == 200
        assert resp.content == b"ok"
        assert ext["sni_hostname"] == b"127.0.0.1"


def test_pr38i_four_way_sni_hostname_parity() -> None:
    with _OneShotTLSServer() as server:
        # Backend 1: Sync HTTPTransport
        _assert_sync_matrix(server)

        # Backend 2: Async default (AnyIOBackend under asyncio)
        anyio.run(_assert_async_matrix, server, backend="asyncio")

        # Backend 3: Async opt-in (_AsyncIONetworkBackend under asyncio)
        async def _run_opt_in() -> None:
            await _assert_async_matrix(server, network_backend=_AsyncIONetworkBackend())

        anyio.run(_run_opt_in, backend="asyncio")

        # Backend 4: Trio (TrioBackend under trio)
        anyio.run(_assert_async_matrix, server, backend="trio")


def test_pr38i_normalize_request_extensions_and_stream_error_preservation() -> None:
    # 1. Empty / str sni_hostname fast paths return exact original dict
    ext_empty: dict[str, typing.Any] = {}
    assert _normalize_request_extensions(ext_empty, clamp_negative=False) is ext_empty

    ext_str: dict[str, typing.Any] = {"sni_hostname": "example.com"}
    assert _normalize_request_extensions(ext_str, clamp_negative=True) is ext_str

    # 2. bytes / bytearray / memoryview sni_hostname decode without mutating caller dict
    for raw_sni in (b"127.0.0.1", bytearray(b"127.0.0.1"), memoryview(b"127.0.0.1")):
        orig: dict[str, typing.Any] = {"sni_hostname": raw_sni, "extra": 1}
        norm = _normalize_request_extensions(orig, clamp_negative=False)
        assert norm is not orig
        assert norm == {"sni_hostname": "127.0.0.1", "extra": 1}
        assert orig["sni_hostname"] is raw_sni

    # 3. Combined timeout + bytes sni_hostname reuses the already-copied dict
    ext_both: dict[str, typing.Any] = {
        "timeout": {"connect": float("inf")},
        "sni_hostname": b"example.com",
    }
    norm_both = _normalize_request_extensions(ext_both, clamp_negative=True)
    assert norm_both is not ext_both
    assert norm_both == {"timeout": {"connect": None}, "sni_hostname": "example.com"}
    assert ext_both["sni_hostname"] == b"example.com"

    # 4. Non-ASCII bytes raise ConnectError
    with pytest.raises(httpx.ConnectError, match="sni_hostname"):
        _normalize_request_extensions({"sni_hostname": b"\xff"}, clamp_negative=False)

    # 5. User-raised UnicodeEncodeError / UnicodeDecodeError in custom request streams
    #    must NOT be masked into ConnectError (sync & async).
    class _SyncBadUnicodeStream(httpx.SyncByteStream):
        def __iter__(self) -> typing.Iterator[bytes]:
            "café".encode("ascii")
            yield b""  # pragma: no cover

    class _AsyncBadUnicodeStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> typing.AsyncIterator[bytes]:
            b"\xff".decode("utf-8")
            yield b""  # pragma: no cover

    with _OneShotTLSServer() as server:
        url = f"https://127.0.0.1:{server.port}/"
        with httpx.Client(verify=server.client_ctx, trust_env=False) as client:
            with pytest.raises(UnicodeEncodeError):
                client.post(url, content=_SyncBadUnicodeStream())

        async def _check_async_unicode() -> None:
            async with httpx.AsyncClient(
                verify=server.client_ctx, trust_env=False
            ) as client:
                with pytest.raises(UnicodeDecodeError):
                    await client.post(url, content=_AsyncBadUnicodeStream())

        anyio.run(_check_async_unicode, backend="asyncio")
