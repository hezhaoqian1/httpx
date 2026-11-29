import ssl
import typing
from pathlib import Path

import certifi
import pytest
import trustme
from cryptography.hazmat.primitives.serialization import (
    BestAvailableEncryption,
    Encoding,
    PrivateFormat,
    load_pem_private_key,
)

import httpx


def test_load_ssl_config():
    context = httpx.create_ssl_context()
    assert context.verify_mode == ssl.VerifyMode.CERT_REQUIRED
    assert context.check_hostname is True


def test_load_ssl_config_verify_non_existing_file():
    with pytest.raises(IOError):
        context = httpx.create_ssl_context()
        context.load_verify_locations(cafile="/path/to/nowhere")


def test_load_ssl_with_keylog(monkeypatch: typing.Any) -> None:
    monkeypatch.setenv("SSLKEYLOGFILE", "test")
    context = httpx.create_ssl_context()
    assert context.keylog_filename == "test"


def test_load_ssl_config_verify_existing_file():
    context = httpx.create_ssl_context()
    context.load_verify_locations(capath=certifi.where())
    assert context.verify_mode == ssl.VerifyMode.CERT_REQUIRED
    assert context.check_hostname is True


def test_load_ssl_config_verify_directory():
    context = httpx.create_ssl_context()
    context.load_verify_locations(capath=Path(certifi.where()).parent)
    assert context.verify_mode == ssl.VerifyMode.CERT_REQUIRED
    assert context.check_hostname is True


def test_load_ssl_config_cert_and_key(cert_pem_file, cert_private_key_file):
    context = httpx.create_ssl_context()
    context.load_cert_chain(cert_pem_file, cert_private_key_file)
    assert context.verify_mode == ssl.VerifyMode.CERT_REQUIRED
    assert context.check_hostname is True


@pytest.mark.parametrize("password", [b"password", "password"])
def test_load_ssl_config_cert_and_encrypted_key(
    cert_pem_file, cert_encrypted_private_key_file, password
):
    context = httpx.create_ssl_context()
    context.load_cert_chain(cert_pem_file, cert_encrypted_private_key_file, password)
    assert context.verify_mode == ssl.VerifyMode.CERT_REQUIRED
    assert context.check_hostname is True


def test_load_ssl_config_cert_and_key_invalid_password(
    cert_pem_file, cert_encrypted_private_key_file
):
    with pytest.raises(ssl.SSLError):
        context = httpx.create_ssl_context()
        context.load_cert_chain(
            cert_pem_file, cert_encrypted_private_key_file, "password1"
        )


def test_load_ssl_config_cert_without_key_raises(cert_pem_file):
    with pytest.raises(ssl.SSLError):
        context = httpx.create_ssl_context()
        context.load_cert_chain(cert_pem_file)


def test_load_ssl_config_no_verify():
    context = httpx.create_ssl_context(verify=False)
    assert context.verify_mode == ssl.VerifyMode.CERT_NONE
    assert context.check_hostname is False


def test_SSLContext_with_get_request(server, cert_pem_file):
    context = httpx.create_ssl_context()
    context.load_verify_locations(cert_pem_file)
    response = httpx.get(server.url, verify=context)
    assert response.status_code == 200


def _run_memory_tls_handshake(
    client_ctx: ssl.SSLContext,
    server_ctx: ssl.SSLContext,
) -> dict[str, typing.Any] | None:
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
    return s_obj.getpeercert()


def test_load_ssl_config_verify_str_loads_client_cert_and_keylog(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ca = trustme.CA()
    server_cert = ca.issue_cert("localhost")
    client_cert = ca.issue_cert("client.example")

    ca_file = tmp_path / "ca.pem"
    ca.cert_pem.write_to_path(ca_file)
    ca_dir = tmp_path / "cadir"
    ca_dir.mkdir()

    cert_file = tmp_path / "client.pem"
    key_file = tmp_path / "client.key"
    enc_key_file = tmp_path / "client_encrypted.key"
    combined_file = tmp_path / "client_combined.pem"
    client_cert.cert_chain_pems[0].write_to_path(cert_file)
    client_cert.private_key_pem.write_to_path(key_file)
    private_key = load_pem_private_key(client_cert.private_key_pem.bytes(), None)
    enc_key_file.write_bytes(
        private_key.private_bytes(
            Encoding.PEM,
            PrivateFormat.TraditionalOpenSSL,
            BestAvailableEncryption(b"secret"),
        )
    )
    combined_file.write_bytes(
        client_cert.cert_chain_pems[0].bytes() + client_cert.private_key_pem.bytes()
    )

    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_cert.configure_cert(server_ctx)
    ca.configure_trust(server_ctx)
    server_ctx.verify_mode = ssl.CERT_REQUIRED

    keylog_path = str(tmp_path / "sslkeylog.txt")
    monkeypatch.setenv("SSLKEYLOGFILE", keylog_path)

    # 1. verify=<cafile> + 2-tuple cert=(cert_file, key_file)
    with pytest.warns(DeprecationWarning):
        ctx_tuple = httpx.create_ssl_context(
            verify=str(ca_file),
            cert=(str(cert_file), str(key_file)),
        )
    assert ctx_tuple.keylog_filename == keylog_path
    peer = _run_memory_tls_handshake(ctx_tuple, server_ctx)
    assert peer is not None
    assert ("DNS", "client.example") in peer["subjectAltName"]

    # 2. verify=<cafile> + single combined PEM cert
    with pytest.warns(DeprecationWarning):
        ctx_single = httpx.create_ssl_context(
            verify=str(ca_file),
            cert=str(combined_file),
        )
    assert ctx_single.keylog_filename == keylog_path
    peer_single = _run_memory_tls_handshake(ctx_single, server_ctx)
    assert peer_single is not None
    assert ("DNS", "client.example") in peer_single["subjectAltName"]

    # 3. verify=<cafile> + 3-tuple cert=(cert_file, encrypted_key, password)
    with pytest.warns(DeprecationWarning):
        ctx_encrypted = httpx.create_ssl_context(
            verify=str(ca_file),
            cert=(str(cert_file), str(enc_key_file), "secret"),
        )
    assert ctx_encrypted.keylog_filename == keylog_path
    peer_encrypted = _run_memory_tls_handshake(ctx_encrypted, server_ctx)
    assert peer_encrypted is not None
    assert ("DNS", "client.example") in peer_encrypted["subjectAltName"]

    # 4. verify=<capath directory> + cert=(cert_file, key_file)
    with pytest.warns(DeprecationWarning):
        ctx_dir = httpx.create_ssl_context(
            verify=str(ca_dir),
            cert=(str(cert_file), str(key_file)),
        )
    assert ctx_dir.keylog_filename == keylog_path
    ctx_dir.load_verify_locations(cafile=str(ca_file))
    peer_dir = _run_memory_tls_handshake(ctx_dir, server_ctx)
    assert peer_dir is not None
    assert ("DNS", "client.example") in peer_dir["subjectAltName"]

    # 5. verify=<capath directory> with missing cert path raises (never skipped)
    with pytest.warns(DeprecationWarning), pytest.raises(FileNotFoundError):
        httpx.create_ssl_context(
            verify=str(ca_dir),
            cert=str(tmp_path / "missing-client.pem"),
        )


def test_load_ssl_config_env_cert_file_and_dir_combined(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ca = trustme.CA()
    ca_file = tmp_path / "ca.pem"
    ca.cert_pem.write_to_path(ca_file)
    ca_dir = tmp_path / "cadir"
    ca_dir.mkdir()

    calls: list[tuple[str | None, str | None]] = []
    real_create_default_context = ssl.create_default_context

    def spy_create_default_context(
        purpose: ssl.Purpose = ssl.Purpose.SERVER_AUTH,
        *,
        cafile: str | None = None,
        capath: str | None = None,
        cadata: str | bytes | None = None,
    ) -> ssl.SSLContext:
        calls.append((cafile, capath))
        return real_create_default_context(
            purpose=purpose, cafile=cafile, capath=capath, cadata=cadata
        )

    monkeypatch.setattr(ssl, "create_default_context", spy_create_default_context)

    # Both SSL_CERT_FILE and SSL_CERT_DIR set -> both forwarded together
    monkeypatch.setenv("SSL_CERT_FILE", str(ca_file))
    monkeypatch.setenv("SSL_CERT_DIR", str(ca_dir))
    httpx.create_ssl_context(verify=True, trust_env=True)
    assert calls[-1] == (str(ca_file), str(ca_dir))

    # Only SSL_CERT_FILE set
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    httpx.create_ssl_context(verify=True, trust_env=True)
    assert calls[-1] == (str(ca_file), None)

    # Only SSL_CERT_DIR set (SSL_CERT_FILE empty)
    monkeypatch.setenv("SSL_CERT_FILE", "")
    monkeypatch.setenv("SSL_CERT_DIR", str(ca_dir))
    httpx.create_ssl_context(verify=True, trust_env=True)
    assert calls[-1] == (None, str(ca_dir))

    # Neither set -> certifi bundle
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    httpx.create_ssl_context(verify=True, trust_env=True)
    assert calls[-1] == (certifi.where(), None)

    # trust_env=False ignores both env vars -> certifi bundle
    monkeypatch.setenv("SSL_CERT_FILE", str(ca_file))
    monkeypatch.setenv("SSL_CERT_DIR", str(ca_dir))
    httpx.create_ssl_context(verify=True, trust_env=False)
    assert calls[-1] == (certifi.where(), None)


@pytest.mark.anyio
async def test_load_ssl_config_verify_invalid_type_and_subclass() -> None:
    invalid_values: tuple[typing.Any, ...] = (
        None,
        0,
        1,
        Path("/ca.pem"),
        b"/ca.pem",
        object(),
        {},
    )
    for bad_verify in invalid_values:
        expected = (
            "Invalid type for 'verify'. Expected bool, str, or ssl.SSLContext, "
            f"got {type(bad_verify).__name__}."
        )
        for trust_env in (True, False):
            with pytest.raises(TypeError, match=expected):
                httpx.create_ssl_context(verify=bad_verify, trust_env=trust_env)

    none_msg = (
        "Invalid type for 'verify'. Expected bool, str, or ssl.SSLContext, "
        "got NoneType."
    )
    with pytest.raises(TypeError, match=none_msg):
        httpx.HTTPTransport(verify=None, trust_env=False)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match=none_msg):
        httpx.AsyncHTTPTransport(verify=None, trust_env=False)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match=none_msg):
        httpx.Client(verify=None, trust_env=False)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match=none_msg):
        httpx.AsyncClient(verify=None, trust_env=False)  # type: ignore[arg-type]

    class _CustomSSLContext(ssl.SSLContext):
        pass

    existing = ssl.create_default_context()
    assert httpx.create_ssl_context(verify=existing) is existing

    sub_ctx = _CustomSSLContext(ssl.PROTOCOL_TLS_CLIENT)
    assert httpx.create_ssl_context(verify=sub_ctx) is sub_ctx
    with httpx.Client(verify=sub_ctx, trust_env=False) as client:
        assert isinstance(client._transport, httpx.HTTPTransport)
    async with httpx.AsyncClient(verify=sub_ctx, trust_env=False) as aclient:
        assert isinstance(aclient._transport, httpx.AsyncHTTPTransport)


def test_limits_repr():
    limits = httpx.Limits(max_connections=100)
    expected = (
        "Limits(max_connections=100, max_keepalive_connections=None,"
        " keepalive_expiry=5.0)"
    )
    assert repr(limits) == expected


def test_limits_eq():
    limits = httpx.Limits(max_connections=100)
    assert limits == httpx.Limits(max_connections=100)


def test_timeout_eq():
    timeout = httpx.Timeout(timeout=5.0)
    assert timeout == httpx.Timeout(timeout=5.0)


def test_timeout_all_parameters_set():
    timeout = httpx.Timeout(connect=5.0, read=5.0, write=5.0, pool=5.0)
    assert timeout == httpx.Timeout(timeout=5.0)


def test_timeout_from_nothing():
    timeout = httpx.Timeout(None)
    assert timeout.connect is None
    assert timeout.read is None
    assert timeout.write is None
    assert timeout.pool is None


def test_timeout_from_none():
    timeout = httpx.Timeout(timeout=None)
    assert timeout == httpx.Timeout(None)


def test_timeout_from_one_none_value():
    timeout = httpx.Timeout(None, read=None)
    assert timeout == httpx.Timeout(None)


def test_timeout_from_one_value():
    timeout = httpx.Timeout(None, read=5.0)
    assert timeout == httpx.Timeout(timeout=(None, 5.0, None, None))


def test_timeout_from_one_value_and_default():
    timeout = httpx.Timeout(5.0, pool=60.0)
    assert timeout == httpx.Timeout(timeout=(5.0, 5.0, 5.0, 60.0))


def test_timeout_missing_default():
    with pytest.raises(ValueError):
        httpx.Timeout(pool=60.0)


def test_timeout_from_tuple():
    timeout = httpx.Timeout(timeout=(5.0, 5.0, 5.0, 5.0))
    assert timeout == httpx.Timeout(timeout=5.0)


def test_timeout_from_config_instance():
    timeout = httpx.Timeout(timeout=5.0)
    assert httpx.Timeout(timeout) == httpx.Timeout(timeout=5.0)


def test_timeout_repr():
    timeout = httpx.Timeout(timeout=5.0)
    assert repr(timeout) == "Timeout(timeout=5.0)"

    timeout = httpx.Timeout(None, read=5.0)
    assert repr(timeout) == "Timeout(connect=None, read=5.0, write=None, pool=None)"


def test_proxy_from_url():
    proxy = httpx.Proxy("https://example.com")

    assert str(proxy.url) == "https://example.com"
    assert proxy.auth is None
    assert proxy.headers == {}
    assert repr(proxy) == "Proxy('https://example.com')"


def test_proxy_with_auth_from_url():
    proxy = httpx.Proxy("https://username:password@example.com")

    assert str(proxy.url) == "https://example.com"
    assert proxy.auth == ("username", "password")
    assert proxy.headers == {}
    assert repr(proxy) == "Proxy('https://example.com', auth=('username', '********'))"


def test_invalid_proxy_scheme():
    with pytest.raises(ValueError):
        httpx.Proxy("invalid://example.com")
