from __future__ import annotations

from collections import OrderedDict

import pytest

import httpx


def _assert_headers_equivalent(actual: httpx.Headers, expected: httpx.Headers) -> None:
    assert actual.encoding == expected.encoding
    assert actual.raw == expected.raw
    assert actual == expected
    assert list(actual.keys()) == list(expected.keys())
    assert list(actual.values()) == list(expected.values())
    assert list(actual.items()) == list(expected.items())
    assert actual.multi_items() == expected.multi_items()
    assert repr(actual) == repr(expected)


def test_pr36d_copy_init_with_explicit_encoding_renormalizes_non_ascii_keys() -> None:
    h1 = httpx.Headers(
        [(b"X-\xc3\x89", b"v"), (b"X-Ascii", b"a")], encoding="iso-8859-1"
    )
    h1_snapshot_raw = list(h1.raw)
    h1_snapshot_keys = list(h1.keys())

    h2 = httpx.Headers(h1, encoding="utf-8")
    expected = httpx.Headers(h1.raw, encoding="utf-8")

    _assert_headers_equivalent(h2, expected)
    assert "X-\u00c9" in h2
    assert "x-\u00e9" in h2
    assert h2["X-\u00c9"] == "v"
    assert h2["x-\u00e9"] == "v"
    assert h2.get("X-\u00c9") == "v"
    assert h2.get("x-\u00e9") == "v"
    assert h2.get_list("X-\u00c9") == ["v"]
    assert h2["x-ascii"] == "a"

    # Mutating h2 via __setitem__ and __delitem__ works case-insensitively under utf-8.
    h2["X-\u00c9"] = "v2"
    assert h2["x-\u00e9"] == "v2"
    assert len(h2) == 2
    del h2["x-\u00e9"]
    assert "X-\u00c9" not in h2
    assert list(h2.keys()) == ["x-ascii"]

    # Source Headers h1 must remain completely untouched.
    assert h1.encoding == "iso-8859-1"
    assert h1.raw == h1_snapshot_raw
    assert list(h1.keys()) == h1_snapshot_keys


def test_pr36d_encoding_setter_renormalizes_and_round_trips() -> None:
    raw = [(b"X-\xc3\x89", b"v"), (b"X-Ascii", b"a")]
    h = httpx.Headers(raw, encoding="iso-8859-1")

    h.encoding = "utf-8"
    _assert_headers_equivalent(h, httpx.Headers(raw, encoding="utf-8"))
    assert h["X-\u00c9"] == "v"
    assert h["x-\u00e9"] == "v"
    assert h.get("X-\u00c9") == "v"
    assert "X-\u00c9" in h
    assert "x-\u00e9" in h

    # Round-trip back to iso-8859-1.
    h.encoding = "iso-8859-1"
    _assert_headers_equivalent(h, httpx.Headers(raw, encoding="iso-8859-1"))
    assert h["X-\u00c3\x89"] == "v"
    assert h["x-\u00e3\x89"] == "v"

    # Switch back to utf-8 and mutate via __setitem__ / __delitem__.
    h.encoding = "utf-8"
    h["x-\u00e9"] = "updated"
    assert h["X-\u00c9"] == "updated"
    del h["X-\u00c9"]
    assert "x-\u00e9" not in h
    assert list(h.keys()) == ["x-ascii"]


def test_pr36d_case_variant_duplicates_collapse_after_encoding_switch() -> None:
    raw = [(b"X-\xc3\x89", b"v1"), (b"x-\xc3\xa9", b"v2")]
    h1 = httpx.Headers(raw, encoding="iso-8859-1")
    assert len(list(h1.keys())) == 2

    h2 = httpx.Headers(h1, encoding="utf-8")
    expected = httpx.Headers(raw, encoding="utf-8")
    _assert_headers_equivalent(h2, expected)
    assert h2["X-\u00c9"] == "v1, v2"
    assert h2.get("x-\u00e9") == "v1, v2"
    assert h2.get_list("X-\u00c9") == ["v1", "v2"]

    h2["X-\u00c9"] = "single"
    assert h2.multi_items() == [("x-\u00e9", "single")]
    del h2["x-\u00e9"]
    assert len(h2) == 0


def test_pr36d_non_decodable_raw_keys_match_fresh_construction() -> None:
    # ISO-8859-1 raw byte 0xe9 is invalid UTF-8: lower_k must match
    # Headers(raw, encoding="utf-8").
    raw_latin = [(b"X-\xe9", b"v"), (b"X-Ok", b"ok")]
    h1 = httpx.Headers(raw_latin, encoding="iso-8859-1")

    h_copy = httpx.Headers(h1, encoding="utf-8")
    h_fresh = httpx.Headers(raw_latin, encoding="utf-8")
    assert h_copy.raw == h_fresh.raw
    assert h_copy == h_fresh
    assert h_copy["x-ok"] == "ok"
    with pytest.raises(UnicodeDecodeError):
        list(h_copy.keys())

    h1.encoding = "utf-8"
    assert h1 == h_fresh
    assert h1["x-ok"] == "ok"

    # Stale iso-8859-1 lower_k (b"x-\xe3\x89") switched to strict ascii must reset
    # to raw_k.lower() (b"x-\xc3\x89"), matching Headers(raw, encoding="ascii").
    raw_utf8 = [(b"X-\xc3\x89", b"v"), (b"X-Ok", b"ok")]
    h_iso = httpx.Headers(raw_utf8, encoding="iso-8859-1")
    h_ascii_from_copy = httpx.Headers(h_iso, encoding="ascii")
    h_ascii_fresh = httpx.Headers(raw_utf8, encoding="ascii")
    assert h_ascii_from_copy == h_ascii_fresh
    assert h_ascii_from_copy["x-ok"] == "ok"

    h_iso.encoding = "ascii"
    assert h_iso == h_ascii_fresh
    assert h_iso["x-ok"] == "ok"


def test_pr36d_ascii_empty_same_encoding_copy_and_atomic_invalid_codec() -> None:
    # ASCII-only and empty headers skip non-ASCII re-normalization cleanly.
    h_empty = httpx.Headers()
    h_empty.encoding = "utf-8"
    assert h_empty.encoding == "utf-8"
    assert h_empty._explicit_encoding is True

    h_ascii = httpx.Headers({"Accept": "*/*", "X-Test": "1"})
    h_ascii_u8 = httpx.Headers(h_ascii, encoding="utf-8")
    assert h_ascii_u8.encoding == "utf-8"
    assert h_ascii_u8._explicit_encoding is True
    assert h_ascii_u8["accept"] == "*/*"
    h_ascii.encoding = "iso-8859-1"
    assert h_ascii.encoding == "iso-8859-1"
    assert h_ascii["x-test"] == "1"

    # Headers(h1) with encoding=None preserves encoding & _explicit_encoding.
    h_src = httpx.Headers([(b"X-\xc3\x89", b"v")], encoding="iso-8859-1")
    h_preserved = httpx.Headers(h_src)
    assert h_preserved.encoding == "iso-8859-1"
    assert h_preserved._explicit_encoding is True
    _assert_headers_equivalent(h_preserved, h_src)

    # Re-assigning the same encoding is a fast no-op and pins _explicit_encoding.
    h_same = httpx.Headers(h_src, encoding="iso-8859-1")
    _assert_headers_equivalent(h_same, h_src)

    h_auto_u8 = httpx.Headers([(b"X-\xc3\x89", b"v")])
    assert h_auto_u8.encoding == "utf-8"
    assert h_auto_u8._explicit_encoding is False
    h_auto_u8.encoding = "utf-8"
    assert h_auto_u8._explicit_encoding is True
    assert h_auto_u8["X-\u00c9"] == "v"

    # copy() preserves normalized keys and explicit encoding on Headers & subclasses.
    class _SubHeaders(httpx.Headers):
        pass

    h_copy = h_auto_u8.copy()
    _assert_headers_equivalent(h_copy, h_auto_u8)
    assert h_copy._explicit_encoding is True

    h_sub = _SubHeaders([(b"X-\xc3\x89", b"v")], encoding="utf-8")
    h_sub_copy = h_sub.copy()
    _assert_headers_equivalent(h_sub_copy, httpx.Headers(h_sub.raw, encoding="utf-8"))
    assert h_sub_copy._explicit_encoding is True

    # Invalid codec in encoding setter fails atomically without corrupting state.
    h_atomic = httpx.Headers([(b"X-\xc3\x89", b"v")], encoding="iso-8859-1")
    with pytest.raises(LookupError):
        h_atomic.encoding = "no-such-codec-pr36d"
    assert h_atomic.encoding == "iso-8859-1"
    assert h_atomic._explicit_encoding is True
    assert list(h_atomic.keys()) == ["x-\u00e3\x89"]


def test_pr36d_lazy_reinference_and_general_mapping_init_renormalize() -> None:
    # Deleting, overwriting, or updating the only non-UTF-8 byte triggers lazy
    # re-inference from iso-8859-1 to utf-8; keys must re-normalize cleanly
    # including direct __eq__ checks BEFORE accessing .encoding.
    h_del = httpx.Headers([(b"X-\xc3\x89", b"v"), (b"X-Bin", b"\xff")])
    assert h_del.encoding == "iso-8859-1"
    del h_del["X-Bin"]
    assert h_del._encoding is None
    assert h_del.copy() == httpx.Headers(h_del.raw)
    assert httpx.Headers(h_del.raw) == h_del.copy()
    assert h_del == httpx.Headers(h_del.raw)
    assert h_del.encoding == "utf-8"
    assert list(h_del.keys()) == ["x-\u00e9"]
    assert h_del["X-\u00c9"] == "v"

    h_set = httpx.Headers([(b"X-\xc3\x89", b"v"), (b"X-Bin", b"\xff")])
    h_set["X-Bin"] = "ascii"
    assert h_set._encoding is None
    assert h_set.copy() == httpx.Headers(h_set.raw)
    assert httpx.Headers(h_set.raw) == h_set.copy()
    assert h_set == httpx.Headers(h_set.raw)
    assert h_set.encoding == "utf-8"
    assert list(h_set.keys()) == ["x-\u00e9", "x-bin"]
    assert h_set["X-\u00c9"] == "v"

    h_upd = httpx.Headers([(b"X-\xc3\x89", b"v"), (b"X-Bin", b"\xff")])
    h_upd.update({"X-Bin": "ascii"})
    assert h_upd._encoding is None
    assert h_upd.copy() == httpx.Headers(h_upd.raw)
    assert httpx.Headers(h_upd.raw) == h_upd.copy()
    assert h_upd == httpx.Headers(h_upd.raw)
    assert h_upd.encoding == "utf-8"
    assert list(h_upd.keys()) == ["x-\u00e9", "x-bin"]
    assert h_upd["X-\u00c9"] == "v"

    # Passing a Headers whose _encoding is currently None to Headers(h, encoding=...).
    h_pending = httpx.Headers([(b"X-\xc3\x89", b"v"), (b"X-Bin", b"\xff")])
    del h_pending["X-Bin"]
    assert h_pending._encoding is None
    h_explicit = httpx.Headers(h_pending, encoding="utf-8")
    assert h_explicit.encoding == "utf-8"
    assert list(h_explicit.keys()) == ["x-\u00e9"]

    # General Mapping fallback (OrderedDict) with encoding=None and non-ASCII bytes key.
    h_od = httpx.Headers(OrderedDict([(b"X-\xc3\x89", b"v")]))
    assert h_od.encoding == "utf-8"
    assert h_od["X-\u00c9"] == "v"
    assert list(h_od.keys()) == ["x-\u00e9"]
