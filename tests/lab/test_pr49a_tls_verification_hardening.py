from __future__ import annotations

import asyncio
import pathlib
import ssl
import sys
import threading
import typing

import pytest
import trustme

import httpx
from httpx._transports._asyncio_backend import _AsyncIONetworkBackend, _AsyncIOStream


def _start_tls_echo_server(
    server_ctx: ssl.SSLContext,
) -> tuple[int, threading.Event, threading.Thread]:
    import socket

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    srv.settimeout(0.1)
    port = srv.getsockname()[1]
    stop = threading.Event()

    def _serve() -> None:
        try:
            while not stop.is_set():
                try:
                    conn, _ = srv.accept()
                except TimeoutError:
                    continue
                except OSError:  # pragma: no cover
                    break
                try:
                    conn.settimeout(2.0)
                    tls_conn = server_ctx.wrap_socket(conn, server_side=True)
                    try:
                        tls_conn.recv(1024)
                    except OSError:  # pragma: no cover
                        pass
                    finally:
                        tls_conn.close()
                except OSError:
                    conn.close()
        finally:
            srv.close()

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    return port, stop, thread


def test_pr49a_asyncio_start_tls_rejects_empty_or_none_server_hostname() -> None:
    ca = trustme.CA()
    evil_cert = ca.issue_cert("evil.example")

    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    evil_cert.configure_cert(server_ctx)

    client_ctx = ssl.create_default_context()
    ca.configure_trust(client_ctx)
    assert client_ctx.check_hostname is True
    assert client_ctx.verify_mode == ssl.CERT_REQUIRED

    no_verify_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    no_verify_ctx.check_hostname = False
    no_verify_ctx.verify_mode = ssl.CERT_NONE

    port, stop, thread = _start_tls_echo_server(server_ctx)

    async def _run() -> None:
        backend = _AsyncIONetworkBackend()

        # 1. check_hostname=True + server_hostname="" MUST fail closed (not bypass!)
        s1 = await backend.connect_tcp("127.0.0.1", port, timeout=2.0)
        assert isinstance(s1, _AsyncIOStream)
        with pytest.raises(ValueError, match="check_hostname requires server_hostname"):
            await s1.start_tls(client_ctx, server_hostname="", timeout=2.0)
        assert s1._protocol.closed is True
        assert s1._transport.is_closing() is True
        assert s1._protocol.is_tls is False

        # 2. check_hostname=True + server_hostname=None MUST fail closed (not bypass!)
        s2 = await backend.connect_tcp("127.0.0.1", port, timeout=2.0)
        assert isinstance(s2, _AsyncIOStream)
        with pytest.raises(ValueError, match="check_hostname requires server_hostname"):
            await s2.start_tls(client_ctx, server_hostname=None, timeout=2.0)
        assert s2._protocol.closed is True
        assert s2._transport.is_closing() is True
        assert s2._protocol.is_tls is False

        # 3. check_hostname=False + server_hostname="" MUST fail closed
        #    (matches CPython wrap_socket).
        s3 = await backend.connect_tcp("127.0.0.1", port, timeout=2.0)
        assert isinstance(s3, _AsyncIOStream)
        with pytest.raises(ValueError, match="empty string"):
            await s3.start_tls(no_verify_ctx, server_hostname="", timeout=2.0)
        assert s3._protocol.closed is True
        assert s3._transport.is_closing() is True
        assert s3._protocol.is_tls is False

        # 3b. check_hostname=False + server_hostname=b"" MUST fail closed
        #     (must not be silently rewritten to None).
        s3b = await backend.connect_tcp("127.0.0.1", port, timeout=2.0)
        assert isinstance(s3b, _AsyncIOStream)
        with pytest.raises(ValueError, match="empty string"):
            await s3b.start_tls(
                no_verify_ctx,
                server_hostname=typing.cast(typing.Any, b""),
                timeout=2.0,
            )
        assert s3b._protocol.closed is True
        assert s3b._transport.is_closing() is True
        assert s3b._protocol.is_tls is False

        # 3c. Non-str/bytes server_hostname MUST raise TypeError and close stream
        s3c = await backend.connect_tcp("127.0.0.1", port, timeout=2.0)
        assert isinstance(s3c, _AsyncIOStream)
        with pytest.raises(TypeError, match="server_hostname"):
            await s3c.start_tls(
                no_verify_ctx,
                server_hostname=typing.cast(typing.Any, 0),
                timeout=2.0,
            )
        assert s3c._protocol.closed is True
        assert s3c._transport.is_closing() is True
        assert s3c._protocol.is_tls is False

        # 3d. Non-SSLContext ssl_context MUST raise TypeError and close stream
        s3d = await backend.connect_tcp("127.0.0.1", port, timeout=2.0)
        assert isinstance(s3d, _AsyncIOStream)
        with pytest.raises(TypeError, match="ssl_context"):
            await s3d.start_tls(
                typing.cast(typing.Any, None),
                server_hostname="evil.example",
                timeout=2.0,
            )
        assert s3d._protocol.closed is True
        assert s3d._transport.is_closing() is True
        assert s3d._protocol.is_tls is False

        # 3e. Invalid NaN timeout raising ValueError MUST still close stream
        s3e = await backend.connect_tcp("127.0.0.1", port, timeout=2.0)
        assert isinstance(s3e, _AsyncIOStream)
        with pytest.raises(ValueError, match="NaN"):
            await s3e.start_tls(
                client_ctx,
                server_hostname="evil.example",
                timeout=float("nan"),
            )
        assert s3e._protocol.closed is True
        assert s3e._transport.is_closing() is True
        assert s3e._protocol.is_tls is False

        # 4. check_hostname=False + server_hostname=None succeeds cleanly
        s4 = await backend.connect_tcp("127.0.0.1", port, timeout=2.0)
        tls_s4 = await s4.start_tls(no_verify_ctx, server_hostname=None, timeout=2.0)
        assert tls_s4.get_extra_info("ssl_object") is not None
        await tls_s4.aclose()

        # 5. Matching server_hostname succeeds cleanly with check_hostname=True
        s5 = await backend.connect_tcp("127.0.0.1", port, timeout=2.0)
        tls_s5 = await s5.start_tls(
            client_ctx, server_hostname="evil.example", timeout=2.0
        )
        assert tls_s5.get_extra_info("ssl_object") is not None
        await tls_s5.aclose()

    try:
        asyncio.run(_run())
    finally:
        stop.set()
        thread.join(timeout=3.0)


def test_pr49a_asyncio_start_tls_forwards_positive_finite_handshake_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_kwargs: list[dict[str, typing.Any]] = []

    async def _run() -> None:
        loop = asyncio.get_running_loop()

        async def _accept(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            try:
                await reader.read(1)
            finally:
                writer.close()

        srv = await asyncio.start_server(_accept, "127.0.0.1", 0)
        port = srv.sockets[0].getsockname()[1]
        backend = _AsyncIONetworkBackend()
        ssl_ctx = ssl.create_default_context()

        async def _fake_start_tls(
            transport: asyncio.BaseTransport,
            protocol: asyncio.BaseProtocol,
            sslcontext: ssl.SSLContext,
            **kwargs: typing.Any,
        ) -> asyncio.BaseTransport:
            seen_kwargs.append(dict(kwargs))
            return transport

        monkeypatch.setattr(loop, "start_tls", _fake_start_tls)

        try:
            # Finite positive timeout (>60s) forwarded as ssl_handshake_timeout
            s1 = await backend.connect_tcp("127.0.0.1", port, timeout=2.0)
            await s1.start_tls(ssl_ctx, server_hostname="example.com", timeout=90.0)
            await s1.aclose()

            # timeout=None omits ssl_handshake_timeout
            s2 = await backend.connect_tcp("127.0.0.1", port, timeout=2.0)
            await s2.start_tls(ssl_ctx, server_hostname="example.com", timeout=None)
            await s2.aclose()

            # Non-finite timeout omits ssl_handshake_timeout
            s3 = await backend.connect_tcp("127.0.0.1", port, timeout=2.0)
            await s3.start_tls(
                ssl_ctx, server_hostname="example.com", timeout=float("inf")
            )
            await s3.aclose()
        finally:
            srv.close()
            await srv.wait_closed()

    asyncio.run(_run())
    assert seen_kwargs[0]["ssl_handshake_timeout"] == 90.0
    assert "ssl_handshake_timeout" not in seen_kwargs[1]
    assert "ssl_handshake_timeout" not in seen_kwargs[2]


def test_pr49a_create_ssl_context_rejects_empty_verify_str(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SSLKEYLOGFILE", raising=False)
    with (
        pytest.warns(DeprecationWarning),
        pytest.raises(ValueError, match="non-empty"),
    ):
        httpx.create_ssl_context(verify="", trust_env=False)

    with (
        pytest.warns(DeprecationWarning),
        pytest.raises(ValueError, match="non-empty"),
    ):
        httpx.create_ssl_context(verify="", trust_env=True)


def test_pr49a_create_ssl_context_preserves_x509_strict_flags_with_keylog_env(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    keylog_file = tmp_path / "should_not_exist.keylog"
    monkeypatch.delenv("SSLKEYLOGFILE", raising=False)
    baseline = httpx.create_ssl_context(verify=True, trust_env=False)

    monkeypatch.setenv("SSLKEYLOGFILE", str(keylog_file))
    ctx = httpx.create_ssl_context(verify=True, trust_env=False)
    assert ctx.verify_mode == baseline.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname is baseline.check_hostname is True
    assert ctx.verify_flags == baseline.verify_flags
    assert ctx.options == baseline.options
    assert ctx.minimum_version == baseline.minimum_version
    assert ctx.keylog_filename is None
    assert not keylog_file.exists()

    monkeypatch.setattr(sys, "version_info", (3, 12, 0, "final", 0))
    ctx_312 = httpx.create_ssl_context(verify=True, trust_env=False)
    assert ctx_312.keylog_filename is None
    assert ctx_312.verify_mode == ssl.CERT_REQUIRED
    assert ctx_312.check_hostname is True

    monkeypatch.setattr(sys, "version_info", (3, 13, 0, "final", 0))
    ctx_313 = httpx.create_ssl_context(verify=True, trust_env=False)
    expected_flags = getattr(ssl, "VERIFY_X509_PARTIAL_CHAIN", 0) | getattr(
        ssl, "VERIFY_X509_STRICT", 0
    )
    assert (ctx_313.verify_flags & expected_flags) == expected_flags
    assert ctx_313.keylog_filename is None
    assert not keylog_file.exists()
