"""PR-74B.2: Mixed IDNA-2003 punycode labels with Unicode separators/labels & R-LDH.

Specification grounding:
- WHATWG URL Standard §3.5.3 (Domain to ASCII) & UTS #46 §4: Domain label
  separators include ASCII '.' (U+002E), IDEOGRAPHIC FULL STOP '。' (U+3002),
  FULLWIDTH FULL STOP '．' (U+FF0E), and HALFWIDTH IDEOGRAPHIC FULL STOP '｡'
  (U+FF61). Valid IDNA-2003 punycode A-labels already accepted in ASCII hosts
  (e.g. ``xn--n3h`` for U+2603) must remain accepted when combined with Unicode
  label separators or valid IDNA-2008 Unicode labels (e.g. ``bücher``, ``ß``).
- RFC 5890 §2.3.1 & RFC 5891 §4.2.3.1 (R-LDH & LDH rules): Every ASCII label
  in an IDNA hostname must match LDH ``^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$``
  AND MUST NOT contain ``"--"`` in the 3rd and 4th positions unless it is a
  valid ``"xn--"`` A-label (closing the left-to-right order bypass where
  ``xn--n3h.ab--cd.*`` previously bypassed R-LDH checks while
  ``ab--cd.xn--n3h.*`` failed). Empty labels (other than a single trailing
  root dot) are forbidden, and the total encoded domain excluding an optional
  trailing dot must not exceed 253 octets (RFC 1035 / idna).
- RFC 5892 (IDNA-2008): Raw disallowed Unicode codepoints (e.g. ``☃`` U+2603,
  invalid CONTEXTJ/CONTEXTO, fullwidth letters ``Ａ``) remain strictly rejected.
"""

from __future__ import annotations

import pytest

import httpx


@pytest.mark.parametrize(
    "raw_host, expected_raw_host",
    [
        ("xn--n3h\u3002example", b"xn--n3h.example"),
        ("xn--n3h\uff0eexample", b"xn--n3h.example"),
        ("xn--n3h\uff61example", b"xn--n3h.example"),
        ("xn--n3h\uff0e", b"xn--n3h."),
        ("xn--n3h.b\u00fccher.example", b"xn--n3h.xn--bcher-kva.example"),
        ("b\u00fccher.xn--n3h.example", b"xn--bcher-kva.xn--n3h.example"),
        (
            "XN--N3H\u3002B\u00dcCHER\u3002EXAMPLE\u3002",
            b"xn--n3h.xn--bcher-kva.example.",
        ),
        ("xn--n3h.\u00df.example", b"xn--n3h.xn--zca.example"),
        (
            "xn--n3h.xn--bcher-kva.b\u00fccher.example",
            b"xn--n3h.xn--bcher-kva.xn--bcher-kva.example",
        ),
    ],
    ids=[
        "ideographic-full-stop",
        "fullwidth-full-stop",
        "halfwidth-ideographic-full-stop",
        "trailing-unicode-dot",
        "punycode-then-unicode-label",
        "unicode-label-then-punycode",
        "uppercase-mixed-with-trailing-unicode-dot",
        "punycode-with-sharp-s-idna2008",
        "mixed-idna2003-idna2008-punycode-and-unicode",
    ],
)
def test_pr74b2_mixed_idna2003_punycode_and_unicode_hosts_accepted(
    raw_host: str, expected_raw_host: bytes
) -> None:
    """WHATWG §3.5.3 / UTS #46: IDNA-2003 punycode labels combine cleanly with
    Unicode label separators and valid IDNA-2008 Unicode labels across URL(),
    copy_with(), sync Client.build_request(), and AsyncClient.build_request().
    """
    url = httpx.URL(f"https://{raw_host}/")
    assert url.raw_host == expected_raw_host
    assert url.copy_with(host=raw_host).raw_host == expected_raw_host

    with httpx.Client() as client:
        sync_req = client.build_request("GET", f"https://{raw_host}/")
    async_client = httpx.AsyncClient()
    async_req = async_client.build_request("GET", f"https://{raw_host}/")
    assert sync_req.url.raw_host == expected_raw_host
    assert async_req.url.raw_host == expected_raw_host


@pytest.mark.parametrize(
    "bad_host",
    [
        # RFC 5892: raw disallowed Unicode must still be rejected.
        "\u2603.example",
        "xn--n3h.\u2603.example",
        "xn--n3h.b\u00fccher\u200d.example",
        "xn--n3h.\uff21.example",
        # Empty labels with Unicode dots.
        "xn--n3h\u3002\u3002example",
        "xn--n3h\u3002\u3002",
        "\u3002xn--n3h",
        # RFC 5890 / RFC 5891 LDH & invalid punycode in mixed hosts.
        "xn--n3h.bad_label.b\u00fccher.example",
        "xn--n3h.-bad.b\u00fccher.example",
        "xn--n3h.xn--9999999999.b\u00fccher.example",
        "xn--n3h.xn--b\u00fccher.example",
        # RFC 5891 §4.2.3.1 R-LDH ('--' at positions 3-4) order symmetry:
        # both before AND after xn--n3h must be rejected in mixed AND ASCII hosts.
        "ab--cd.xn--n3h.b\u00fccher",
        "xn--n3h.ab--cd.b\u00fccher",
        "ab--cd\u3002xn--n3h.example",
        "xn--n3h.ab--cd\u3002example",
        "ab--cd.xn--n3h.example",
        "xn--n3h.ab--cd.example",
        # RFC 1035 / idna max encoded length: 147 Unicode chars -> 287 > 253 bytes.
        "xn--n3h." + ".".join(["b\u00fccher"] * 20),
    ],
    ids=[
        "raw-disallowed-unicode-only",
        "punycode-plus-raw-disallowed-unicode",
        "punycode-plus-invalid-contextj-zwj",
        "punycode-plus-fullwidth-latin",
        "empty-interior-unicode-dot-label",
        "double-trailing-unicode-dot",
        "leading-unicode-dot",
        "mixed-non-ldh-underscore-label",
        "mixed-leading-hyphen-label",
        "mixed-invalid-second-punycode-label",
        "mixed-non-ascii-xn-label",
        "rldh-before-punycode-mixed-unicode",
        "rldh-after-punycode-mixed-unicode",
        "rldh-before-punycode-unicode-dot",
        "rldh-after-punycode-unicode-dot",
        "rldh-before-punycode-ascii",
        "rldh-after-punycode-ascii",
        "mixed-punycode-expansion-over-253-bytes",
    ],
)
def test_pr74b2_mixed_idna_and_rldh_invalid_hosts_rejected(bad_host: str) -> None:
    """RFC 5891 §4.2.3.1 / RFC 5892: disallowed Unicode, non-LDH, R-LDH ('--'
    in positions 3-4 regardless of label order), empty labels, invalid punycode,
    and >253-byte expanded hosts must all raise InvalidURL.
    """
    with pytest.raises(httpx.InvalidURL, match="Invalid IDNA hostname"):
        httpx.URL(f"https://{bad_host}/")
    with pytest.raises(httpx.InvalidURL, match="Invalid IDNA hostname"):
        httpx.URL("https://example.com/").copy_with(host=bad_host)
