from __future__ import annotations

import pathlib
import ssl

import httpcore
import pytest
import trustme

import httpx


def _run_memory_tls_handshake(
    client_ctx: ssl.SSLContext,
    server_ctx: ssl.SSLContext,
) -> None:
    c_in, c_out = ssl.MemoryBIO(), ssl.MemoryBIO()
    s_in, s_out = ssl.MemoryBIO(), ssl.MemoryBIO()
    c_obj = client_ctx.wrap_bio(
        c_in, c_out, server_side=False, server_hostname="localhost"
    )
    s_obj = server_ctx.wrap_bio(s_in, s_out, server_side=True)
    for _ in range(32):  # pragma: no branch
        done = True
        for obj, out_bio, peer_in in ((c_obj, c_out, s_in), (s_obj, s_out, c_in)):
            try:
                obj.do_handshake()
            except ssl.SSLWantReadError:
                done = False
            peer_in.write(out_bio.read())
        if done:
            break


def test_pr44c_create_ssl_context_trust_env_false_never_opens_keylog(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ca = trustme.CA()
    server_cert = ca.issue_cert("localhost")
    ca_file = tmp_path / "ca.pem"
    ca.cert_pem.write_to_path(ca_file)
    ca_dir = tmp_path / "cadir"
    ca_dir.mkdir()

    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_cert.configure_cert(server_ctx)

    keylog_path = tmp_path / "env_keylog.txt"
    monkeypatch.setenv("SSLKEYLOGFILE", str(keylog_path))

    # 1. verify=True, trust_env=False -> file is NEVER created/touched on disk,
    #    and real TLS handshake writes zero secrets.
    ctx_no_env = httpx.create_ssl_context(verify=True, trust_env=False)
    assert ctx_no_env.keylog_filename is None
    assert not keylog_path.exists()
    ca.configure_trust(ctx_no_env)
    _run_memory_tls_handshake(ctx_no_env, server_ctx)
    assert not keylog_path.exists()

    # 2. verify=False, verify=<cafile>, verify=<capath>, verify="" with trust_env=False
    #    all leave keylog_path untouched on disk.
    ctx_noverify = httpx.create_ssl_context(verify=False, trust_env=False)
    assert ctx_noverify.keylog_filename is None

    with pytest.warns(DeprecationWarning):
        ctx_cafile_no_env = httpx.create_ssl_context(
            verify=str(ca_file), trust_env=False
        )
    assert ctx_cafile_no_env.keylog_filename is None

    with pytest.warns(DeprecationWarning):
        ctx_capath_no_env = httpx.create_ssl_context(
            verify=str(ca_dir), trust_env=False
        )
    assert ctx_capath_no_env.keylog_filename is None
    assert not keylog_path.exists()

    # 3. verify=True / <cafile> / <capath> with trust_env=True still honor SSLKEYLOGFILE
    ctx_env = httpx.create_ssl_context(verify=True, trust_env=True)
    assert ctx_env.keylog_filename == str(keylog_path)
    ca.configure_trust(ctx_env)
    _run_memory_tls_handshake(ctx_env, server_ctx)
    assert keylog_path.exists()
    assert b"CLIENT_" in keylog_path.read_bytes()

    with pytest.warns(DeprecationWarning):
        ctx_cafile_env = httpx.create_ssl_context(verify=str(ca_file), trust_env=True)
    assert ctx_cafile_env.keylog_filename == str(keylog_path)

    with pytest.warns(DeprecationWarning):
        ctx_capath_env = httpx.create_ssl_context(verify=str(ca_dir), trust_env=True)
    assert ctx_capath_env.keylog_filename == str(keylog_path)

    # 4. User-supplied SSLContext is NEVER clobbered even when trust_env=False
    user_keylog = str(tmp_path / "user_keylog.txt")
    custom_ctx = ssl.create_default_context()
    custom_ctx.keylog_filename = user_keylog
    returned_ctx = httpx.create_ssl_context(verify=custom_ctx, trust_env=False)
    assert returned_ctx is custom_ctx
    assert returned_ctx.keylog_filename == user_keylog


@pytest.mark.anyio
async def test_pr44c_nonexistent_sslkeylogfile_dir_does_not_fail_when_trust_env_false(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ca = trustme.CA()
    ca_file = tmp_path / "ca.pem"
    ca.cert_pem.write_to_path(ca_file)
    ca_dir = tmp_path / "cadir"
    ca_dir.mkdir()

    missing_dir = tmp_path / "nonexistent_dir"
    bad_keylog = missing_dir / "keylog.txt"
    monkeypatch.setenv("SSLKEYLOGFILE", str(bad_keylog))

    # None of these may raise FileNotFoundError or create missing_dir/bad_keylog
    ctx_true = httpx.create_ssl_context(verify=True, trust_env=False)
    assert ctx_true.keylog_filename is None

    with pytest.warns(DeprecationWarning):
        ctx_file = httpx.create_ssl_context(verify=str(ca_file), trust_env=False)
    assert ctx_file.keylog_filename is None

    with pytest.warns(DeprecationWarning):
        ctx_dir = httpx.create_ssl_context(verify=str(ca_dir), trust_env=False)
    assert ctx_dir.keylog_filename is None

    # Empty string verify="" exercises the load_default_certs fallback branch
    with pytest.warns(DeprecationWarning):
        ctx_empty = httpx.create_ssl_context(verify="", trust_env=False)
    assert ctx_empty.keylog_filename is None

    with httpx.HTTPTransport(trust_env=False) as sync_transport:
        assert isinstance(sync_transport._pool, httpcore.ConnectionPool)
        assert sync_transport._pool._ssl_context is not None
        assert sync_transport._pool._ssl_context.keylog_filename is None

    async with httpx.AsyncHTTPTransport(trust_env=False) as async_transport:
        assert isinstance(async_transport._pool, httpcore.AsyncConnectionPool)
        assert async_transport._pool._ssl_context is not None
        assert async_transport._pool._ssl_context.keylog_filename is None

    with httpx.HTTPTransport(
        proxy="https://127.0.0.1:8443", trust_env=False
    ) as sync_proxy:
        assert isinstance(sync_proxy._pool, httpcore.HTTPProxy)
        assert sync_proxy._pool._ssl_context is not None
        assert sync_proxy._pool._proxy_ssl_context is not None
        assert sync_proxy._pool._ssl_context.keylog_filename is None
        assert sync_proxy._pool._proxy_ssl_context.keylog_filename is None

    async with httpx.AsyncHTTPTransport(
        proxy="https://127.0.0.1:8443", trust_env=False
    ) as async_proxy:
        assert isinstance(async_proxy._pool, httpcore.AsyncHTTPProxy)
        assert async_proxy._pool._ssl_context is not None
        assert async_proxy._pool._proxy_ssl_context is not None
        assert async_proxy._pool._ssl_context.keylog_filename is None
        assert async_proxy._pool._proxy_ssl_context.keylog_filename is None

    assert not missing_dir.exists()
    assert not bad_keylog.exists()


@pytest.mark.anyio
async def test_pr44c_transports_and_https_proxy_respect_trust_env_for_keylog(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    keylog_path = tmp_path / "transport_keylog.txt"
    monkeypatch.setenv("SSLKEYLOGFILE", str(keylog_path))

    # Direct and HTTPS proxy transports with trust_env=False never create keylog_path
    with httpx.HTTPTransport(trust_env=False) as sync_no_env:
        assert isinstance(sync_no_env._pool, httpcore.ConnectionPool)
        assert sync_no_env._pool._ssl_context is not None
        assert sync_no_env._pool._ssl_context.keylog_filename is None

    async with httpx.AsyncHTTPTransport(trust_env=False) as async_no_env:
        assert isinstance(async_no_env._pool, httpcore.AsyncConnectionPool)
        assert async_no_env._pool._ssl_context is not None
        assert async_no_env._pool._ssl_context.keylog_filename is None

    with httpx.HTTPTransport(
        proxy="https://127.0.0.1:8443", trust_env=False
    ) as sync_proxy_no_env:
        assert isinstance(sync_proxy_no_env._pool, httpcore.HTTPProxy)
        assert sync_proxy_no_env._pool._ssl_context is not None
        assert sync_proxy_no_env._pool._proxy_ssl_context is not None
        assert sync_proxy_no_env._pool._ssl_context.keylog_filename is None
        assert sync_proxy_no_env._pool._proxy_ssl_context.keylog_filename is None

    async with httpx.AsyncHTTPTransport(
        proxy="https://127.0.0.1:8443", trust_env=False
    ) as async_proxy_no_env:
        assert isinstance(async_proxy_no_env._pool, httpcore.AsyncHTTPProxy)
        assert async_proxy_no_env._pool._ssl_context is not None
        assert async_proxy_no_env._pool._proxy_ssl_context is not None
        assert async_proxy_no_env._pool._ssl_context.keylog_filename is None
        assert async_proxy_no_env._pool._proxy_ssl_context.keylog_filename is None

    assert not keylog_path.exists()

    # trust_env=True still honors SSLKEYLOGFILE on direct & HTTPS proxy transports
    with httpx.HTTPTransport(trust_env=True) as sync_env:
        assert isinstance(sync_env._pool, httpcore.ConnectionPool)
        assert sync_env._pool._ssl_context is not None
        assert sync_env._pool._ssl_context.keylog_filename == str(keylog_path)

    async with httpx.AsyncHTTPTransport(trust_env=True) as async_env:
        assert isinstance(async_env._pool, httpcore.AsyncConnectionPool)
        assert async_env._pool._ssl_context is not None
        assert async_env._pool._ssl_context.keylog_filename == str(keylog_path)

    with httpx.HTTPTransport(
        proxy="https://127.0.0.1:8443", trust_env=True
    ) as sync_proxy_env:
        assert isinstance(sync_proxy_env._pool, httpcore.HTTPProxy)
        assert sync_proxy_env._pool._ssl_context is not None
        assert sync_proxy_env._pool._proxy_ssl_context is not None
        assert sync_proxy_env._pool._ssl_context.keylog_filename == str(keylog_path)
        assert sync_proxy_env._pool._proxy_ssl_context.keylog_filename == str(
            keylog_path
        )

    async with httpx.AsyncHTTPTransport(
        proxy="https://127.0.0.1:8443", trust_env=True
    ) as async_proxy_env:
        assert isinstance(async_proxy_env._pool, httpcore.AsyncHTTPProxy)
        assert async_proxy_env._pool._ssl_context is not None
        assert async_proxy_env._pool._proxy_ssl_context is not None
        assert async_proxy_env._pool._ssl_context.keylog_filename == str(keylog_path)
        assert async_proxy_env._pool._proxy_ssl_context.keylog_filename == str(
            keylog_path
        )

    # User-supplied proxy ssl_context is preserved even with trust_env=False
    user_proxy_keylog = str(tmp_path / "user_proxy_keylog.txt")
    user_proxy_ctx = ssl.create_default_context()
    user_proxy_ctx.keylog_filename = user_proxy_keylog
    proxy_obj = httpx.Proxy("https://127.0.0.1:8443", ssl_context=user_proxy_ctx)
    with httpx.HTTPTransport(proxy=proxy_obj, trust_env=False) as sync_custom_proxy:
        assert isinstance(sync_custom_proxy._pool, httpcore.HTTPProxy)
        assert sync_custom_proxy._pool._proxy_ssl_context is user_proxy_ctx
        assert (
            sync_custom_proxy._pool._proxy_ssl_context.keylog_filename
            == user_proxy_keylog
        )
