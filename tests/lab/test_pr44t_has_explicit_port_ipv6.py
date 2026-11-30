from __future__ import annotations

import pytest

from httpx._client import _has_explicit_port


@pytest.mark.parametrize(
    ("location", "expected"),
    [
        # Portless bracketed IPv6 literals must return False
        ("http://[::1]/path", False),
        ("https://[2001:db8::1]/path", False),
        ("http://user:pass@[::1]/path", False),
        ("//[::1]/path", False),
        ("http://[::1]:/path", False),
        ("http://[::1", False),
        # Explicit ports on bracketed IPv6 literals must return True
        ("http://[::1]:80/path", True),
        ("https://[2001:db8::1]:443/path", True),
        ("http://user:pass@[::1]:8080/path", True),
        ("//[::1]:8080/path", True),
        # Non-IPv6 hosts & hostless redirects
        ("http://example.com/path", False),
        ("http://example.com:/path", False),
        ("http://example.com:80/path", True),
        ("http://:80/path", True),
        ("https://:443/path", True),
        ("http:///path", False),
        ("/relative/path", False),
    ],
)
def test_pr44t_has_explicit_port_handles_bracketed_ipv6(
    location: str, expected: bool
) -> None:
    assert _has_explicit_port(location) is expected
