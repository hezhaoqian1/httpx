from __future__ import annotations

import typing

import pytest

import httpx


def test_pr43j_implicit_non_ascii_headers_update_accepts_unicode_and_generators() -> (
    None
):
    # 1. Implicit UTF-8 Headers via __setitem__ accepts dict/list/generator updates
    h = httpx.Headers({"a": "1"})
    h["b"] = "café"
    assert h.encoding == "utf-8"

    h.update({"c": "naïve"})
    assert h["a"] == "1"
    assert h["b"] == "café"
    assert h["c"] == "naïve"
    assert h.encoding == "utf-8"

    # Single-use generator with non-ASCII item must NOT drop leading items
    h.update(
        typing.cast(typing.Any, (pair for pair in [("d", "ascii-ok"), ("e", "résumé")]))
    )
    assert h["d"] == "ascii-ok"
    assert h["e"] == "résumé"

    # Raw ISO-8859-1 bytes merged into implicit UTF-8 transcode cleanly (no mojibake)
    h.update([(b"x-latin1", b"caf\xe9")])
    assert h["x-latin1"] == "café"
    assert h["b"] == "café"
    assert h.encoding == "utf-8"

    # 2. Implicit ISO-8859-1 Headers updated with Unicode promotes cleanly to UTF-8
    h_l1 = httpx.Headers([(b"x-orig", b"caf\xe9")])
    assert h_l1.encoding == "iso-8859-1"
    h_l1.update({"x-uni": "naïve ☃"})
    assert h_l1["x-orig"] == "café"
    assert h_l1["x-uni"] == "naïve ☃"
    assert h_l1.encoding == "utf-8"

    # 3. Unencodable surrogate leaves implicit UTF-8 Headers untouched (atomic)
    before = list(h.raw)
    with pytest.raises(UnicodeEncodeError):
        h.update({"x-bad": "\ud800"})
    assert h.raw == before


def test_pr43j_strict_ascii_contracts_remain_enforced() -> None:
    # Implicit ASCII Headers still rejects non-ASCII str dict on update()
    h_ascii = httpx.Headers({"a": "1"})
    with pytest.raises(UnicodeEncodeError):
        h_ascii.update({"b": "café"})
    assert dict(h_ascii) == {"a": "1"}

    # Explicit ASCII Headers still rejects non-ASCII str dict & UTF-8 Headers
    h_explicit_ascii = httpx.Headers({"a": "1"}, encoding="ascii")
    with pytest.raises(UnicodeEncodeError):
        h_explicit_ascii.update({"b": "café"})
    assert dict(h_explicit_ascii) == {"a": "1"}
    assert h_explicit_ascii.encoding == "ascii"


@pytest.mark.anyio
async def test_pr43j_client_preserves_explicit_and_implicit_utf8_header_encoding() -> (
    None
):
    seen: list[tuple[str, str, str]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append(
            (
                request.headers["X-A"],
                request.headers["X-B"],
                request.headers.encoding,
            )
        )
        return httpx.Response(200)

    # 1. Explicit UTF-8 client headers (both with non-ASCII & ASCII-only initial values)
    for initial in ({"X-A": "café"}, {"X-A": "ascii-only"}):
        with httpx.Client(
            transport=httpx.MockTransport(_handler),
            headers=httpx.Headers(initial, encoding="utf-8"),
            trust_env=False,
        ) as client:
            assert client.headers.encoding == "utf-8"
            assert client.headers._explicit_encoding is True
            resp = client.get("https://example.com/u8", headers={"X-B": "naïve"})
            assert resp.status_code == 200

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_handler),
            headers=httpx.Headers(initial, encoding="utf-8"),
            trust_env=False,
        ) as aclient:
            assert aclient.headers.encoding == "utf-8"
            assert aclient.headers._explicit_encoding is True
            aresp = await aclient.get(
                "https://example.com/u8", headers={"X-B": "naïve"}
            )
            assert aresp.status_code == 200

    assert seen == [
        ("café", "naïve", "utf-8"),
        ("café", "naïve", "utf-8"),
        ("ascii-only", "naïve", "utf-8"),
        ("ascii-only", "naïve", "utf-8"),
    ]

    # 2. Explicit latin-1 client headers preserve latin-1 encoding
    with httpx.Client(
        transport=httpx.MockTransport(_handler),
        headers=httpx.Headers({"X-A": "café"}, encoding="latin-1"),
        trust_env=False,
    ) as client_l1:
        assert client_l1.headers.encoding == "latin-1"
        req = client_l1.build_request(
            "GET", "https://example.com/l1", headers={"X-B": "naïve"}
        )
        assert req.headers.encoding == "latin-1"
        assert req.headers["X-A"] == "café"
        assert req.headers["X-B"] == "naïve"

    # 3. Implicit UTF-8 client headers allow non-ASCII per-request dict headers
    with httpx.Client(
        headers=httpx.Headers([(b"X-A", "café".encode("utf-8"))]),
        trust_env=False,
    ) as client_imp:
        req_imp = client_imp.build_request(
            "GET", "https://example.com/imp", headers={"X-B": "naïve"}
        )
        assert req_imp.headers["X-A"] == "café"
        assert req_imp.headers["X-B"] == "naïve"

    # 4. Explicit ASCII client headers still reject non-ASCII per-request dict headers
    with httpx.Client(
        headers=httpx.Headers({"X-A": "1"}, encoding="ascii"),
        trust_env=False,
    ) as client_ascii:
        with pytest.raises(UnicodeEncodeError):
            client_ascii.build_request(
                "GET", "https://example.com/ascii", headers={"X-B": "café"}
            )
