import socket
import ssl
import typing
import warnings
from pathlib import Path

import certifi
import httpcore
import pytest

import httpx
from httpx._transports.default import _normalize_timeout_extension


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


def test_proxy_auth_surrogate_and_cert_validation(
    cert_pem_file: str, cert_private_key_file: str
) -> None:
    with pytest.raises(ValueError, match="valid UTF-8"):
        httpx.Proxy("http://proxy.example:8080", auth=("u\ud800", "pass"))
    with pytest.raises(ValueError, match="valid UTF-8"):
        httpx.Proxy("http://proxy.example:8080", auth=("user", "p\udfff"))

    bad_cert_types: list[typing.Any] = [0, False, [], {}, 123, (123,)]
    for bad in bad_cert_types:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            with pytest.raises(TypeError, match="Invalid"):
                httpx.create_ssl_context(cert=bad, trust_env=False)

    bad_cert_values: list[typing.Any] = ["", (), ("",), ("a", "b", "c", "d")]
    for bad in bad_cert_values:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            with pytest.raises(ValueError, match="Invalid 'cert'"):
                httpx.create_ssl_context(cert=bad, trust_env=False)

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        ctx = httpx.create_ssl_context(
            cert=(cert_pem_file, cert_private_key_file), trust_env=False
        )
        assert ctx.verify_mode == ssl.VerifyMode.CERT_REQUIRED
        with pytest.raises(FileNotFoundError):
            httpx.create_ssl_context(cert="/path/to/missing-cert.pem", trust_env=False)


@pytest.mark.anyio
async def test_transport_uds_socket_options_timeout_ext_and_mock_validation() -> None:
    opt = (socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sync_tr = httpx.HTTPTransport(socket_options=(o for o in (opt,)), trust_env=False)
    async_tr = httpx.AsyncHTTPTransport(
        socket_options=(o for o in (opt,)), trust_env=False
    )
    try:
        assert isinstance(sync_tr._pool, httpcore.ConnectionPool)
        assert isinstance(async_tr._pool, httpcore.AsyncConnectionPool)
        assert list(sync_tr._pool._socket_options or ()) == [opt]
        assert list(sync_tr._pool._socket_options or ()) == [opt]
        assert list(async_tr._pool._socket_options or ()) == [opt]
        assert list(async_tr._pool._socket_options or ()) == [opt]
    finally:
        sync_tr.close()

    bad_opts_list: list[typing.Any] = [123, "bad", {"a": 1}]
    for bad_opts in bad_opts_list:
        with pytest.raises(TypeError, match="Invalid type for 'socket_options'"):
            httpx.HTTPTransport(socket_options=bad_opts, trust_env=False)
        with pytest.raises(TypeError, match="Invalid type for 'socket_options'"):
            httpx.AsyncHTTPTransport(socket_options=bad_opts, trust_env=False)

    bad_items_list: list[typing.Any] = [[123], [[1, 2, 3]]]
    for bad_item in bad_items_list:
        with pytest.raises(TypeError, match="Invalid socket option item"):
            httpx.HTTPTransport(socket_options=bad_item, trust_env=False)
    with pytest.raises(ValueError, match="Expected a tuple of length 3 or 4"):
        httpx.HTTPTransport(
            socket_options=typing.cast(typing.Any, [(1, 2)]), trust_env=False
        )

    with pytest.raises(TypeError, match="Invalid type for 'uds'"):
        httpx.HTTPTransport(uds=typing.cast(typing.Any, 123), trust_env=False)
    with pytest.raises(ValueError, match="must not contain NUL bytes"):
        httpx.HTTPTransport(uds="/tmp/a\x00b.sock", trust_env=False)
    tr_uds = httpx.HTTPTransport(uds="/tmp/valid.sock", trust_env=False)
    tr_uds.close()

    ext_empty: dict[str, typing.Any] = {}
    assert _normalize_timeout_extension(ext_empty) is ext_empty
    ext_none: dict[str, typing.Any] = {"timeout": None, "extra": 1}
    assert _normalize_timeout_extension(ext_none) == {"extra": 1}
    assert ext_none == {"timeout": None, "extra": 1}
    ext_map: dict[str, typing.Any] = {"timeout": {"read": 1.0}}
    assert _normalize_timeout_extension(ext_map) is ext_map

    with httpx.Client(trust_env=False) as client:
        with pytest.raises(TypeError, match="Invalid 'timeout' extension"):
            client.get("http://127.0.0.1:1/", extensions={"timeout": 5.0})
    async with httpx.AsyncClient(trust_env=False) as aclient:
        with pytest.raises(TypeError, match="Invalid 'timeout' extension"):
            await aclient.get("http://127.0.0.1:1/", extensions={"timeout": "bad"})

    bad_handlers: list[typing.Any] = [123, None, "bad"]
    for bad_handler in bad_handlers:
        with pytest.raises(TypeError, match="MockTransport handler must be callable"):
            httpx.MockTransport(bad_handler)
    assert callable(httpx.MockTransport(lambda req: httpx.Response(200)).handler)
