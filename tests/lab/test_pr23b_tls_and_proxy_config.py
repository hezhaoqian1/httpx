from __future__ import annotations

import base64
import pathlib
import ssl
import typing

import certifi
import httpcore
import pytest
import trustme

import httpx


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


# ---------------------------------------------------------------------------
# Finding #1 (P1): create_ssl_context(verify=<str>, cert=...) must load cert
# chain (mTLS) and preserve SSLKEYLOGFILE for both cafile and capath directory
# ---------------------------------------------------------------------------


def test_pr23b_create_ssl_context_verify_str_loads_client_cert_mtls(
    tmp_path: pathlib.Path,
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
    combined_file = tmp_path / "client_combined.pem"
    client_cert.cert_chain_pems[0].write_to_path(cert_file)
    client_cert.private_key_pem.write_to_path(key_file)
    combined_file.write_bytes(
        client_cert.cert_chain_pems[0].bytes() + client_cert.private_key_pem.bytes()
    )

    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_cert.configure_cert(server_ctx)
    ca.configure_trust(server_ctx)
    server_ctx.verify_mode = ssl.CERT_REQUIRED

    keylog_path = str(tmp_path / "sslkeylog.txt")
    monkeypatch.setenv("SSLKEYLOGFILE", keylog_path)

    # 1. verify=<cafile> + cert=(cert_file, key_file) completes real mTLS handshake
    with pytest.warns(DeprecationWarning):
        ctx_tuple = httpx.create_ssl_context(
            verify=str(ca_file),
            cert=(str(cert_file), str(key_file)),
        )
    assert ctx_tuple.keylog_filename == keylog_path
    peer = _run_memory_tls_handshake(ctx_tuple, server_ctx)
    assert peer is not None
    assert ("DNS", "client.example") in peer["subjectAltName"]

    # 2. verify=<cafile> + cert=<single combined PEM path> completes real mTLS
    with pytest.warns(DeprecationWarning):
        ctx_single = httpx.create_ssl_context(
            verify=str(ca_file),
            cert=str(combined_file),
        )
    peer_single = _run_memory_tls_handshake(ctx_single, server_ctx)
    assert peer_single is not None
    assert ("DNS", "client.example") in peer_single["subjectAltName"]

    # 3. verify=<capath directory> + cert=(cert_file, key_file) loads client cert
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

    # 4. verify=<capath directory> with missing cert path raises (not skipped!)
    with pytest.warns(DeprecationWarning), pytest.raises(FileNotFoundError):
        httpx.create_ssl_context(
            verify=str(ca_dir),
            cert=str(tmp_path / "does-not-exist.pem"),
        )


# ---------------------------------------------------------------------------
# Finding #2 (P2): create_ssl_context(verify=True, trust_env=True) passes BOTH
# SSL_CERT_FILE and SSL_CERT_DIR when both are configured
# ---------------------------------------------------------------------------


def test_pr23b_create_ssl_context_loads_both_ssl_cert_file_and_dir(
    tmp_path: pathlib.Path,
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

    # Both SSL_CERT_FILE and SSL_CERT_DIR set -> BOTH forwarded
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


# ---------------------------------------------------------------------------
# Finding #3 (P2): Proxy explicit auth precedence, empty ':@' userinfo strip,
# and strict 2-tuple auth validation (with Sync & Async Client parity)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr23b_proxy_explicit_auth_empty_userinfo_and_tuple_validation() -> None:
    # 1. Explicit auth= MUST NOT be clobbered by URL userinfo, and URL is scrubbed
    proxy = httpx.Proxy(
        "http://urluser:urlpass@proxy.example:8080",
        auth=("explicit_u", "explicit_p"),
    )
    assert str(proxy.url) == "http://proxy.example:8080"
    assert proxy.auth == ("explicit_u", "explicit_p")
    assert proxy.raw_auth == (b"explicit_u", b"explicit_p")
    rendered = repr(proxy)
    assert (
        rendered
        == "Proxy('http://proxy.example:8080', auth=('explicit_u', '********'))"
    )
    assert "urluser" not in rendered
    assert "urlpass" not in rendered

    # 2. Empty ':@' userinfo MUST be stripped from self.url with auth=None
    empty_proxy = httpx.Proxy("http://:@proxy.example:8080")
    assert str(empty_proxy.url) == "http://proxy.example:8080"
    assert empty_proxy.auth is None
    assert empty_proxy.raw_auth is None
    assert repr(empty_proxy) == "Proxy('http://proxy.example:8080')"

    # Empty ':@' with explicit auth= keeps explicit auth and strips ':@'
    empty_with_auth = httpx.Proxy("http://:@proxy.example:8080", auth=("u", "p"))
    assert str(empty_with_auth.url) == "http://proxy.example:8080"
    assert empty_with_auth.auth == ("u", "p")

    # URL-only userinfo (user+pass, user-only, pass-only) still populates auth
    p_url = httpx.Proxy("http://urluser:urlpass@proxy.example:8080")
    assert str(p_url.url) == "http://proxy.example:8080"
    assert p_url.auth == ("urluser", "urlpass")

    p_pass_only = httpx.Proxy("http://:secret@proxy.example:8080")
    assert str(p_pass_only.url) == "http://proxy.example:8080"
    assert p_pass_only.auth == ("", "secret")

    # 3. Non-2-tuple auth values rejected in __init__
    for bad_auth in ((), ("only_user",), ("a", "b", "c"), "ab", ["u", "p"]):
        with pytest.raises(ValueError, match="2-tuple"):
            httpx.Proxy("http://proxy.example:8080", auth=bad_auth)  # type: ignore[arg-type]

    # 4. Sync & Async Client parity: proxy pool receives explicit auth & scrubbed URL
    expected_basic = b"Basic " + base64.b64encode(b"explicit_u:explicit_p")

    with httpx.Client(proxy=proxy, trust_env=False) as client:
        transport = client._transport_for_url(httpx.URL("http://target.example/"))
        assert isinstance(transport, httpx.HTTPTransport)
        assert isinstance(transport._pool, httpcore.HTTPProxy)
        assert transport._pool._proxy_url == httpcore.URL(
            scheme=b"http", host=b"proxy.example", port=8080, target=b"/"
        )
        assert (b"Proxy-Authorization", expected_basic) in (
            transport._pool._proxy_headers
        )

    async with httpx.AsyncClient(proxy=proxy, trust_env=False) as aclient:
        atransport = aclient._transport_for_url(httpx.URL("http://target.example/"))
        assert isinstance(atransport, httpx.AsyncHTTPTransport)
        assert isinstance(atransport._pool, httpcore.AsyncHTTPProxy)
        assert atransport._pool._proxy_url == httpcore.URL(
            scheme=b"http", host=b"proxy.example", port=8080, target=b"/"
        )
        assert (b"Proxy-Authorization", expected_basic) in (
            atransport._pool._proxy_headers
        )

    with httpx.Client(proxy=empty_proxy, trust_env=False) as empty_client:
        etr = empty_client._transport_for_url(httpx.URL("http://target.example/"))
        assert isinstance(etr, httpx.HTTPTransport)
        assert isinstance(etr._pool, httpcore.HTTPProxy)
        assert etr._pool._proxy_headers == []

    async with httpx.AsyncClient(proxy=empty_proxy, trust_env=False) as aempty_client:
        aetr = aempty_client._transport_for_url(httpx.URL("http://target.example/"))
        assert isinstance(aetr, httpx.AsyncHTTPTransport)
        assert isinstance(aetr._pool, httpcore.AsyncHTTPProxy)
        assert aetr._pool._proxy_headers == []
