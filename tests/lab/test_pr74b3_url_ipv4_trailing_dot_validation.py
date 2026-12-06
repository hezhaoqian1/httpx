"""PR-74B.3: Trailing-dot IPv4 literal validation (ASCII and post-IDNA).

Specification grounding:
- RFC 3986 §3.2.2 (IPv4address): ``IPv4address = dec-octet "." dec-octet "."
  dec-octet "." dec-octet``, where each ``dec-octet`` is an integer 0..255 with
  no leading zeros (forbidding octal ambiguity such as ``0177.0.0.1`` and
  out-of-range quads such as ``999.999.999.999`` or ``256.0.0.1``).
- WHATWG URL Standard §3.5.5 (IPv4 parser): When a 4-part decimal IPv4-style
  hostname ends with a single trailing dot (whether ASCII ``'.'`` or a Unicode
  full stop ``U+3002``/``U+FF0E``/``U+FF61`` normalized by IDNA), the trailing
  dot is stripped for IPv4 validation and MUST NOT allow invalid/octal quads to
  fall through as unvalidated ``reg-name`` hostnames.
- Preserved HTTPX contracts: valid trailing-dot IPv4 literals (``127.0.0.1.``,
  ``0.0.0.0.``, ``127。0。0。1。``) remain accepted with their trailing dot
  preserved (``b"127.0.0.1."``, matching ``NO_PROXY``/``URLPattern`` in
  ``test_pr22a1``), and double-dot ``127.0.0.1..`` remains outside single-dot
  IPv4 literal matching (``test_pr22a1``).
"""

from __future__ import annotations

import pytest

import httpx


@pytest.mark.parametrize(
    "bad_ipv4_host",
    [
        "999.999.999.999.",
        "256.0.0.1.",
        "0177.0.0.1.",
        "127.0.0.01.",
        "999\u3002999\u3002999\u3002999\u3002",
        "0177\u30020\u30020\u30021\u3002",
        "256\uff0e0\uff0e0\uff0e1\uff0e",
    ],
    ids=[
        "ascii-overflow-trailing-dot",
        "ascii-256-trailing-dot",
        "ascii-octal-leading-zero-trailing-dot",
        "ascii-last-octet-leading-zero-trailing-dot",
        "idna-dot-overflow-trailing-dot",
        "idna-dot-octal-leading-zero-trailing-dot",
        "idna-fullwidth-dot-256-trailing-dot",
    ],
)
def test_pr74b3_invalid_ipv4_with_trailing_dot_rejected(bad_ipv4_host: str) -> None:
    """RFC 3986 §3.2.2 & WHATWG §3.5.5: overflow and leading-zero IPv4 literals
    with a single trailing dot (ASCII or IDNA-normalized) must raise InvalidURL
    across URL(), copy_with(), sync Client.build_request(), and AsyncClient.
    """
    with pytest.raises(httpx.InvalidURL, match="Invalid IPv4 address"):
        httpx.URL(f"http://{bad_ipv4_host}/")
    with pytest.raises(httpx.InvalidURL, match="Invalid IPv4 address"):
        httpx.URL("http://example.com/").copy_with(host=bad_ipv4_host)

    with httpx.Client() as client:
        with pytest.raises(httpx.InvalidURL, match="Invalid IPv4 address"):
            client.build_request("GET", f"http://{bad_ipv4_host}/")
    async_client = httpx.AsyncClient()
    with pytest.raises(httpx.InvalidURL, match="Invalid IPv4 address"):
        async_client.build_request("GET", f"http://{bad_ipv4_host}/")


@pytest.mark.parametrize(
    "valid_host, expected_raw_host",
    [
        ("127.0.0.1.", b"127.0.0.1."),
        ("0.0.0.0.", b"0.0.0.0."),
        ("127\u30020\u30020\u30021\u3002", b"127.0.0.1."),
        ("127.0.0.1..", b"127.0.0.1.."),
    ],
    ids=[
        "valid-ascii-trailing-dot",
        "valid-zero-trailing-dot",
        "valid-idna-trailing-dot",
        "double-dot-legacy-contract",
    ],
)
def test_pr74b3_valid_trailing_dot_ipv4_preserved(
    valid_host: str, expected_raw_host: bytes
) -> None:
    """Valid trailing-dot IPv4 hosts (and double-dot legacy contract) stay
    accepted with their trailing dot intact.
    """
    url = httpx.URL(f"http://{valid_host}/")
    assert url.raw_host == expected_raw_host
    assert url.copy_with(host=valid_host).raw_host == expected_raw_host
