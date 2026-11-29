import math
import ssl
import typing
from pathlib import Path

import certifi
import pytest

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


@pytest.mark.parametrize("field", ["max_connections", "max_keepalive_connections"])
@pytest.mark.parametrize(
    "bad_value",
    [True, False, 1.5, float("nan"), math.inf, "10"],
)
def test_limits_int_fields_reject_non_int_types(
    field: str, bad_value: typing.Any
) -> None:
    with pytest.raises(TypeError, match=f"Invalid type for {field!r}"):
        httpx.Limits(**{field: bad_value})


@pytest.mark.parametrize("field", ["max_connections", "max_keepalive_connections"])
def test_limits_int_fields_reject_negative(field: str) -> None:
    with pytest.raises(ValueError, match=f"{field!r} must be non-negative"):
        httpx.Limits(**{field: -1})


@pytest.mark.parametrize("bad_value", [True, False, "5.0"])
def test_limits_keepalive_expiry_rejects_non_number(bad_value: typing.Any) -> None:
    with pytest.raises(TypeError, match="Invalid type for 'keepalive_expiry'"):
        httpx.Limits(keepalive_expiry=bad_value)


@pytest.mark.parametrize(
    ("bad_value", "match"),
    [
        (float("nan"), "'keepalive_expiry' must not be NaN"),
        (-1, "'keepalive_expiry' must be non-negative"),
        (-0.5, "'keepalive_expiry' must be non-negative"),
        (-math.inf, "'keepalive_expiry' must be non-negative"),
    ],
)
def test_limits_keepalive_expiry_rejects_nan_and_negative(
    bad_value: float, match: str
) -> None:
    with pytest.raises(ValueError, match=match):
        httpx.Limits(keepalive_expiry=bad_value)


def test_limits_valid_boundary_values() -> None:
    limits_zero = httpx.Limits(
        max_connections=0, max_keepalive_connections=0, keepalive_expiry=0
    )
    assert limits_zero.max_connections == 0
    assert limits_zero.max_keepalive_connections == 0
    assert limits_zero.keepalive_expiry == 0

    limits_none = httpx.Limits(
        max_connections=None, max_keepalive_connections=None, keepalive_expiry=None
    )
    assert limits_none.max_connections is None
    assert limits_none.max_keepalive_connections is None
    assert limits_none.keepalive_expiry is None

    limits_inf = httpx.Limits(keepalive_expiry=math.inf)
    assert limits_inf.keepalive_expiry == math.inf


@pytest.mark.parametrize("bad_value", [True, False, "5.0"])
def test_timeout_rejects_non_number_types(bad_value: typing.Any) -> None:
    with pytest.raises(TypeError, match="Invalid type for 'connect'"):
        httpx.Timeout(bad_value)
    with pytest.raises(TypeError, match="Invalid type for 'read'"):
        httpx.Timeout(5.0, read=bad_value)
    with pytest.raises(TypeError, match="Invalid type for 'write'"):
        httpx.Timeout((5.0, 5.0, bad_value, 5.0))


def test_timeout_rejects_nan() -> None:
    with pytest.raises(ValueError, match="'connect' must not be NaN"):
        httpx.Timeout(float("nan"))
    with pytest.raises(ValueError, match="'read' must not be NaN"):
        httpx.Timeout(5.0, read=float("nan"))
    with pytest.raises(ValueError, match="'write' must not be NaN"):
        httpx.Timeout(5.0, write=float("nan"))
    with pytest.raises(ValueError, match="'pool' must not be NaN"):
        httpx.Timeout((5.0, 5.0, 5.0, float("nan")))


def test_timeout_preserves_valid_edge_values() -> None:
    t = httpx.Timeout(connect=0, read=0.0, write=-1.0, pool=math.inf)
    assert t.as_dict() == {
        "connect": 0,
        "read": 0.0,
        "write": -1.0,
        "pool": math.inf,
    }
    assert httpx.Timeout(t) == t
    assert httpx.Timeout((None, 0.0, -2.5, math.inf)).as_dict() == {
        "connect": None,
        "read": 0.0,
        "write": -2.5,
        "pool": math.inf,
    }
