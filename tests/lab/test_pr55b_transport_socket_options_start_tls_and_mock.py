from __future__ import annotations

import asyncio
import socket
import ssl
import threading
import typing

import httpcore
import pytest
import trustme

import httpx
from httpx._transports._asyncio_backend import _AsyncIONetworkBackend


def test_pr55b_transport_uds_and_socket_options_validation_and_reusability() -> None:
    # 1. One-shot generator socket_options must be materialized so every pool
    #    connection receives the same options (not exhausted after 1st connect).
    opt3 = (socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    opt4 = (socket.SOL_SOCKET, socket.SO_REUSEADDR, None, 4)

    sync_tr = httpx.HTTPTransport(
        socket_options=(opt for opt in (opt3, opt4)), trust_env=False
    )
    async_tr = httpx.AsyncHTTPTransport(
        socket_options=(opt for opt in (opt3, opt4)), trust_env=False
    )
    try:
        assert isinstance(sync_tr._pool, httpcore.ConnectionPool)
        assert isinstance(async_tr._pool, httpcore.AsyncConnectionPool)
        assert list(sync_tr._pool._socket_options or ()) == [opt3, opt4]
        assert list(sync_tr._pool._socket_options or ()) == [opt3, opt4]
        assert list(async_tr._pool._socket_options or ()) == [opt3, opt4]
        assert list(async_tr._pool._socket_options or ()) == [opt3, opt4]
    finally:
        sync_tr.close()

    # 2. Invalid socket_options container types raise TypeError eagerly
    bad_containers: list[typing.Any] = [
        123,
        "bad",
        b"bad",
        bytearray(b"bad"),
        memoryview(b"bad"),
        {"a": 1},
    ]
    for bad in bad_containers:
        with pytest.raises(TypeError, match="Invalid type for 'socket_options'"):
            httpx.HTTPTransport(socket_options=bad, trust_env=False)
        with pytest.raises(TypeError, match="Invalid type for 'socket_options'"):
            httpx.AsyncHTTPTransport(socket_options=bad, trust_env=False)

    # 3. Invalid socket_options item types & lengths raise TypeError / ValueError
    bad_item_types: list[typing.Any] = [[123], [[1, 2, 3]], ["abc"]]
    for bad_items in bad_item_types:
        with pytest.raises(TypeError, match="Invalid socket option item"):
            httpx.HTTPTransport(socket_options=bad_items, trust_env=False)
        with pytest.raises(TypeError, match="Invalid socket option item"):
            httpx.AsyncHTTPTransport(socket_options=bad_items, trust_env=False)

    bad_item_lens: list[typing.Any] = [[(1, 2)], [(1, 2, 3, 4, 5)]]
    for bad_len in bad_item_lens:
        with pytest.raises(ValueError, match="Expected a tuple of length 3 or 4"):
            httpx.HTTPTransport(socket_options=bad_len, trust_env=False)
        with pytest.raises(ValueError, match="Expected a tuple of length 3 or 4"):
            httpx.AsyncHTTPTransport(socket_options=bad_len, trust_env=False)

    # 4. Invalid uds types & NUL bytes raise TypeError / ValueError eagerly
    bad_uds_types: list[typing.Any] = [123, b"/tmp/a.sock", ["/tmp/a.sock"]]
    for bad_uds in bad_uds_types:
        with pytest.raises(TypeError, match="Invalid type for 'uds'"):
            httpx.HTTPTransport(uds=bad_uds, trust_env=False)
        with pytest.raises(TypeError, match="Invalid type for 'uds'"):
            httpx.AsyncHTTPTransport(uds=bad_uds, trust_env=False)

    with pytest.raises(ValueError, match="Invalid 'uds': must not contain NUL bytes"):
        httpx.HTTPTransport(uds="/tmp/a\x00b.sock", trust_env=False)
    with pytest.raises(ValueError, match="Invalid 'uds': must not contain NUL bytes"):
        httpx.AsyncHTTPTransport(uds="/tmp/a\x00b.sock", trust_env=False)


def test_pr55b_asyncio_start_tls_huge_int_timeout_and_edge_timeouts() -> None:
    ca = trustme.CA()
    server_cert = ca.issue_cert("localhost", "127.0.0.1")
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_cert.configure_cert(server_ctx)
    client_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ca.configure_trust(client_ctx)

    raw_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    raw_srv.bind(("127.0.0.1", 0))
    raw_srv.listen(16)
    port = raw_srv.getsockname()[1]
    raw_srv.settimeout(0.1)
    stop = threading.Event()

    def serve() -> None:
        while not stop.is_set():
            try:
                conn, _ = raw_srv.accept()
            except OSError:
                continue
            try:
                conn.settimeout(2.0)
                with server_ctx.wrap_socket(conn, server_side=True) as tls_conn:
                    tls_conn.recv(4096)
                    tls_conn.sendall(b"pong")
            except OSError:  # pragma: no cover
                pass
            finally:
                conn.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()

    async def _run() -> None:
        backend = _AsyncIONetworkBackend()

        # 1. Huge integer timeout (10**500) must NOT raise OverflowError
        stream_big = await backend.connect_tcp("127.0.0.1", port, timeout=10**500)
        tls_big = await stream_big.start_tls(
            client_ctx, server_hostname="localhost", timeout=10**500
        )
        await tls_big.write(b"ping", timeout=5.0)
        assert await tls_big.read(16, timeout=5.0) == b"pong"
        await tls_big.aclose()

        # 2. Finite positive timeout still works cleanly
        stream_ok = await backend.connect_tcp("127.0.0.1", port, timeout=5.0)
        tls_ok = await stream_ok.start_tls(
            client_ctx, server_hostname="localhost", timeout=5.0
        )
        await tls_ok.write(b"ping", timeout=5.0)
        assert await tls_ok.read(16, timeout=5.0) == b"pong"
        await tls_ok.aclose()

        # 3. Non-positive timeout raises ConnectTimeout and closes transport
        for non_pos in (0.0, -1.0):
            st = await backend.connect_tcp("127.0.0.1", port, timeout=5.0)
            with pytest.raises(httpcore.ConnectTimeout):
                await st.start_tls(
                    client_ctx, server_hostname="localhost", timeout=non_pos
                )

        # 4. NaN and non-numeric timeouts raise ValueError / TypeError and close
        st_nan = await backend.connect_tcp("127.0.0.1", port, timeout=5.0)
        with pytest.raises(ValueError, match="NaN"):
            await st_nan.start_tls(
                client_ctx, server_hostname="localhost", timeout=float("nan")
            )

        st_bad = await backend.connect_tcp("127.0.0.1", port, timeout=5.0)
        with pytest.raises(TypeError, match="Invalid timeout"):
            await st_bad.start_tls(
                client_ctx,
                server_hostname="localhost",
                timeout=typing.cast(typing.Any, "bad"),
            )

    try:
        asyncio.run(_run())
    finally:
        stop.set()
        raw_srv.close()
        thread.join(timeout=2.0)


def test_pr55b_mock_transport_validates_callable_handler() -> None:
    bad_handlers: list[typing.Any] = [123, None, "not-callable", {}]
    for bad in bad_handlers:
        with pytest.raises(TypeError, match="MockTransport handler must be callable"):
            httpx.MockTransport(bad)

    tr = httpx.MockTransport(lambda req: httpx.Response(200))
    resp = tr.handle_request(httpx.Request("GET", "https://example.com"))
    assert resp.status_code == 200
