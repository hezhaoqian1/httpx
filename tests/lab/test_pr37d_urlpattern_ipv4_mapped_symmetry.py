from __future__ import annotations

import pytest

import httpx
import httpx._utils
from httpx._utils import URLPattern, get_environment_proxies


@pytest.mark.parametrize(
    ("pattern", "url"),
    [
        ("all://[::ffff:127.0.0.1]", "http://127.0.0.1/"),
        ("all://[::ffff:127.0.0.1]", "https://127.0.0.1/"),
        ("all://[::ffff:7f00:1]", "http://127.0.0.1/"),
        ("all://[::ffff:127.0.0.1]", "http://127.0.0.1./"),
        ("all://[::ffff:127.0.0.0]/104", "http://127.0.0.1/"),
        ("all://[::ffff:127.0.0.0]/104", "http://127.255.255.254/"),
        ("all://[::ffff:0:0]/96", "http://127.0.0.1/"),
        ("all://[::ffff:0:0]/96", "http://192.0.2.42/"),
        ("all://[::ffff:127.0.0.1]/128", "http://127.0.0.1/"),
        ("all://[::ffff:127.0.0.1]:8080", "http://127.0.0.1:8080/"),
        ("http://[::ffff:127.0.0.1]:80", "http://127.0.0.1/"),
        # Forward symmetry & IPv6-to-IPv6 remain intact.
        ("all://127.0.0.1", "http://[::ffff:127.0.0.1]/"),
        ("all://127.0.0.0/8", "http://[::ffff:127.0.0.1]/"),
        ("all://[::ffff:127.0.0.1]", "http://[::ffff:7f00:1]/"),
        ("all://[::ffff:127.0.0.0]/104", "http://[::ffff:127.0.0.1]/"),
    ],
)
def test_pr37d_urlpattern_ipv4_mapped_ipv6_matches_symmetrically(
    pattern: str,
    url: str,
) -> None:
    assert URLPattern(pattern).matches(httpx.URL(url)) is True


@pytest.mark.parametrize(
    ("pattern", "url"),
    [
        # Port and scheme mismatches must still reject.
        ("all://[::ffff:127.0.0.1]:8080", "http://127.0.0.1:8081/"),
        ("all://[::ffff:127.0.0.1]:8080", "http://127.0.0.1/"),
        ("https://[::ffff:127.0.0.1]", "http://127.0.0.1/"),
        # Non-matching IPv4 addresses must not match.
        ("all://[::ffff:127.0.0.1]", "http://10.0.0.1/"),
        ("all://[::ffff:127.0.0.0]/104", "http://10.0.0.1/"),
        ("all://[::ffff:127.0.0.1]/128", "http://127.0.0.2/"),
        # Security negatives: supernets of ::ffff:0:0/96 & non-mapped IPv6 MUST NOT
        # match plain IPv4 URLs.
        ("all://[::]/0", "http://127.0.0.1/"),
        ("all://[::]/64", "http://127.0.0.1/"),
        ("all://[::]/95", "http://127.0.0.1/"),
        ("all://[::fffe:0:0]/95", "http://127.0.0.1/"),
        ("all://[::]/96", "http://127.0.0.1/"),
        ("all://[::127.0.0.1]", "http://127.0.0.1/"),
        ("all://[::1]", "http://127.0.0.1/"),
        ("all://[2001:db8::]/32", "http://127.0.0.1/"),
        ("all://[64:ff9b::]/96", "http://127.0.0.1/"),
        # Hostname (non-IP) must not match IPv4-mapped IPv6 pattern.
        ("all://[::ffff:127.0.0.1]", "http://localhost/"),
    ],
)
def test_pr37d_urlpattern_ipv4_mapped_security_and_mismatch_negatives(
    pattern: str,
    url: str,
) -> None:
    assert URLPattern(pattern).matches(httpx.URL(url)) is False


@pytest.mark.parametrize(
    ("no_proxy_value", "expected_mount_key"),
    [
        ("[::ffff:127.0.0.1]", "all://[::ffff:127.0.0.1]"),
        ("::ffff:127.0.0.1", "all://[::ffff:127.0.0.1]"),
        ("::ffff:127.0.0.0/104", "all://[::ffff:127.0.0.0]/104"),
        ("[::ffff:127.0.0.0]/104", "all://[::ffff:127.0.0.0]/104"),
    ],
)
def test_pr37d_no_proxy_ipv4_mapped_ipv6_bypasses_proxy_for_ipv4(
    monkeypatch: pytest.MonkeyPatch,
    no_proxy_value: str,
    expected_mount_key: str,
) -> None:
    monkeypatch.setattr(
        httpx._utils,
        "getproxies",
        lambda: {
            "http": "http://proxy.internal:8080",
            "no": no_proxy_value,
        },
    )
    mounts = get_environment_proxies()
    assert mounts == {
        "http://": "http://proxy.internal:8080",
        expected_mount_key: None,
    }

    # Verify end-to-end Client mount selection: 127.0.0.1 bypasses proxy,
    # while 10.0.0.1 still routes through the proxy mount.
    with httpx.Client(trust_env=True) as client:
        assert client._transport_for_url(httpx.URL("http://127.0.0.1/")) is (
            client._transport
        )
        assert client._transport_for_url(httpx.URL("http://10.0.0.1/")) is not (
            client._transport
        )

    # Verify priority ordering: exact IPv4-mapped IPv6 outranks its CIDR, which
    # outranks scheme-only catch-all.
    p_exact = URLPattern("all://[::ffff:127.0.0.1]")
    p_cidr = URLPattern("all://[::ffff:127.0.0.0]/104")
    p_scheme = URLPattern("http://")
    assert p_exact < p_cidr < p_scheme
