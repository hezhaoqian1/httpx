from __future__ import annotations

from collections import OrderedDict

import pytest

import httpx


class _PlainHeadersSub(httpx.Headers):
    pass


class _CustomGetItemHeaders(httpx.Headers):
    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]
        self.getitem_calls: list[str] = []

    def __getitem__(self, key: str) -> str:
        self.getitem_calls.append(key)
        return super().__getitem__(key)


# ---------------------------------------------------------------------------
# 1. Headers.__init__ Fast Paths, Unicode Case-Folding & Fallback Contracts
# ---------------------------------------------------------------------------


def test_pr29d_headers_init_dict_list_fallback_and_encodings() -> None:
    # None & Headers copy forms
    assert httpx.Headers(None).raw == []
    h_none_exp = httpx.Headers(None, encoding="utf-8")
    assert h_none_exp.encoding == "utf-8"
    assert h_none_exp._explicit_encoding is True

    h_src = httpx.Headers({"Accept": "*/*", "User-Agent": "httpx"})
    assert h_src.encoding == "ascii"
    assert h_src._explicit_encoding is False
    h_dup = httpx.Headers(h_src)
    assert h_dup == h_src
    h_dup_exp = httpx.Headers(h_src, encoding="utf-8")
    assert h_dup_exp.encoding == "utf-8"
    assert h_dup_exp._explicit_encoding is True

    # dict fast path (encoding=None): pure ASCII str, bytes, non-ASCII key/val, errors
    h_dict_ascii = httpx.Headers({"Accept": "*/*", "X-Req": "1"})
    assert h_dict_ascii.encoding == "ascii"
    assert h_dict_ascii["accept"] == "*/*"
    assert h_dict_ascii["x-req"] == "1"

    with pytest.raises(UnicodeEncodeError):
        httpx.Headers({"X-Foo": "café"})

    h_dict_bytes_ascii = httpx.Headers({b"X-A": b"1"})
    assert h_dict_bytes_ascii.encoding == "ascii"
    assert h_dict_bytes_ascii["x-a"] == "1"

    h_dict_bytes_nonascii_key = httpx.Headers({b"X-\xc9": b"1"})
    assert h_dict_bytes_nonascii_key.encoding == "iso-8859-1"
    assert h_dict_bytes_nonascii_key["X-é"] == "1"

    h_dict_bytes_nonascii_val = httpx.Headers({b"X-A": b"caf\xe9"})
    assert h_dict_bytes_nonascii_val.encoding == "iso-8859-1"
    assert h_dict_bytes_nonascii_val["x-a"] == "café"

    with pytest.raises(TypeError):
        httpx.Headers({"X-Bad": 123})  # type: ignore[arg-type]

    # list fast path (encoding=None): (bytes, bytes), (str, str), mixed, non-ASCII
    h_list_b_ascii = httpx.Headers([(b"Content-Type", b"application/json")])
    assert h_list_b_ascii.encoding == "ascii"
    assert h_list_b_ascii["content-type"] == "application/json"

    h_list_b_key = httpx.Headers([(b"X-\xc9", b"1"), (b"X-Ascii", b"ok")])
    assert h_list_b_key.encoding == "iso-8859-1"
    assert h_list_b_key["X-é"] == "1"
    assert h_list_b_key["x-ascii"] == "ok"

    h_list_b_val = httpx.Headers([(b"X-Val", "☃".encode())])
    assert h_list_b_val.encoding == "utf-8"
    assert h_list_b_val["x-val"] == "☃"

    h_list_str = httpx.Headers([("X-A", "1"), ("X-A", "2")])
    assert h_list_str.encoding == "ascii"
    assert h_list_str["x-a"] == "1, 2"

    with pytest.raises(UnicodeEncodeError):
        httpx.Headers([("X-Foo", "café")])

    h_list_mixed_ascii = httpx.Headers(
        [("X-A", b"1"), (b"X-B", "2")]  # type: ignore[arg-type]
    )
    assert h_list_mixed_ascii.encoding == "ascii"
    assert h_list_mixed_ascii["x-a"] == "1"
    assert h_list_mixed_ascii["x-b"] == "2"

    h_list_mixed_nonascii_key = httpx.Headers(
        [(b"X-\xc9", "1")]  # type: ignore[arg-type]
    )
    assert h_list_mixed_nonascii_key.encoding == "iso-8859-1"
    assert h_list_mixed_nonascii_key["X-é"] == "1"

    h_list_mixed_nonascii_val = httpx.Headers(
        [("X-A", b"\xff")]  # type: ignore[arg-type]
    )
    assert h_list_mixed_nonascii_val.encoding == "iso-8859-1"
    assert h_list_mixed_nonascii_val["x-a"] == "\xff"

    # General fallback: OrderedDict (Mapping), tuple-of-tuples, explicit encoding
    h_od = httpx.Headers(OrderedDict([("X-Od", "1")]))
    assert h_od["x-od"] == "1"

    h_od_u8 = httpx.Headers(OrderedDict([("X-É", "café")]), encoding="utf-8")
    assert h_od_u8["x-é"] == "café"
    assert h_od_u8.encoding == "utf-8"

    h_tup = httpx.Headers((("X-T", "1"),))
    assert h_tup["x-t"] == "1"

    h_tup_nonascii = httpx.Headers(((b"X-\xc9", b"1"),), encoding="iso-8859-1")
    assert h_tup_nonascii["x-é"] == "1"

    # _normalize_non_ascii_keys() tolerates undecodable raw bytes under explicit utf-8
    h_bad_raw = httpx.Headers([(b"X-\xff", b"1"), (b"X-Ok", b"2")], encoding="utf-8")
    assert h_bad_raw["x-ok"] == "2"

    # PR-9 contract: update({"X-Foo": "café"}) on ASCII Headers MUST still raise
    with pytest.raises(UnicodeEncodeError):
        h_dict_ascii.update({"X-Foo": "café"})


# ---------------------------------------------------------------------------
# 2. Headers.get() Fast Path, Multi-Value, Encodings & Subclass Contracts
# ---------------------------------------------------------------------------


def test_pr29d_headers_get_hits_misses_multi_encodings_and_subclasses() -> None:
    h = httpx.Headers(
        [
            ("Content-Type", "application/json"),
            ("X-Multi", "a"),
            ("X-Multi", "b"),
            ("X-Multi", "c"),
        ]
    )
    assert h.get("content-type") == "application/json"
    assert h.get("CONTENT-TYPE") == "application/json"
    assert h.get("x-multi") == "a, b, c"
    assert h.get("location") is None
    assert h.get("location", "fallback") == "fallback"

    # Non-ASCII single value & non-ASCII key
    h_u8 = httpx.Headers({"X-É": "café"}, encoding="utf-8")
    assert h_u8.get("x-é") == "café"
    assert h_u8.get("x-ü", "missing") == "missing"

    h_lat = httpx.Headers([(b"X-Bin", b"\xff")])
    assert h_lat.get("x-bin") == "\xff"

    # Explicit non-ASCII encoding (utf-16): single hit, multi hit, miss
    h_u16 = httpx.Headers(
        [("X-A", "1"), ("X-M", "v1"), ("X-M", "v2")], encoding="utf-16"
    )
    assert h_u16.get("x-a") == "1"
    assert h_u16.get("x-m") == "v1, v2"
    assert h_u16.get("x-miss", "none") == "none"

    # Plain Headers subclass (inherits Headers.__getitem__) works cleanly
    h_plain_sub = _PlainHeadersSub({"X-A": "1"})
    assert h_plain_sub.get("x-a") == "1"
    assert h_plain_sub.get("x-none", "d") == "d"

    # Headers subclass overriding __getitem__ MUST be invoked by get()
    h_custom = _CustomGetItemHeaders({"X-A": "1"})
    assert h_custom.get("x-a") == "1"
    assert h_custom.get("x-missing", "default-val") == "default-val"
    assert h_custom.getitem_calls == ["x-a", "x-missing"]


# ---------------------------------------------------------------------------
# 3. Headers.copy() & Headers.__setitem__() Single-Pass & Encoding Contracts
# ---------------------------------------------------------------------------


def test_pr29d_headers_copy_and_setitem_contracts() -> None:
    # Exact Headers.copy() creates an independent copy preserving encoding state
    h = httpx.Headers({"Accept": "*/*", "User-Agent": "ua1"})
    h_copy = h.copy()
    assert h_copy is not h
    assert h_copy._list is not h._list
    h_copy["User-Agent"] = "ua2"
    h_copy["X-New"] = "val"
    assert h_copy["user-agent"] == "ua2"
    assert h_copy["x-new"] == "val"
    assert h_copy.encoding == "ascii"
    assert h["user-agent"] == "ua1"
    assert "x-new" not in h

    # Subclass copy() fallback (implicit & explicit encoding)
    h_sub = _PlainHeadersSub({"X-A": "1"})
    assert h_sub.copy() == httpx.Headers({"X-A": "1"})
    h_sub_exp = _PlainHeadersSub({"X-A": "1"}, encoding="utf-8")
    h_sub_exp_copy = h_sub_exp.copy()
    assert h_sub_exp_copy.encoding == "utf-8"
    assert h_sub_exp_copy._explicit_encoding is True

    # Overwriting 3 duplicate entries collapses all duplicates in place, keeps order
    h_dups = httpx.Headers([("X-A", "1"), ("X-Keep", "k"), ("X-a", "2"), ("x-A", "3")])
    h_dups["X-A"] = "replaced"
    assert h_dups.multi_items() == [("x-a", "replaced"), ("x-keep", "k")]
    assert h_dups.encoding == "ascii"

    # Overwriting duplicates where a deleted duplicate held the only non-ASCII byte
    # MUST reset encoding back to "ascii"
    h_dup_nonascii = httpx.Headers([(b"X-A", b"plain"), (b"X-A", b"\xff")])
    assert h_dup_nonascii.encoding == "iso-8859-1"
    h_dup_nonascii["X-A"] = "still-ascii"
    assert h_dup_nonascii.multi_items() == [("x-a", "still-ascii")]
    assert h_dup_nonascii.encoding == "ascii"

    # Appending ASCII to ISO-8859-1 keeps ISO-8859-1; appending non-ASCII transcodes
    h_lat = httpx.Headers([(b"X-Bin", b"\xff")])
    assert h_lat.encoding == "iso-8859-1"
    h_lat["X-Plain"] = "ok"
    assert h_lat.encoding == "iso-8859-1"
    h_lat["X-Text"] = "café"
    assert h_lat.encoding == "utf-8"
    assert h_lat["x-bin"] == "\xff"
    assert h_lat["x-plain"] == "ok"
    assert h_lat["x-text"] == "café"

    # Overwriting existing ASCII key with non-ASCII value updates encoding to utf-8
    h_promote = httpx.Headers({"X-A": "plain"})
    assert h_promote.encoding == "ascii"
    h_promote["X-A"] = "café"
    assert h_promote.encoding == "utf-8"
    assert h_promote["x-a"] == "café"

    # Atomic failure on unencodable surrogate leaves ISO-8859-1 Headers untouched
    h_atomic = httpx.Headers([(b"X-Bin", b"\xff")])
    with pytest.raises(UnicodeEncodeError):
        h_atomic["X-Bad"] = "\ud800"
    assert h_atomic.raw == [(b"X-Bin", b"\xff")]
    assert h_atomic.encoding == "iso-8859-1"

    # Explicit encoding (utf-16 & iso-8859-1) preserved across insert & overwrite
    h_u16 = httpx.Headers({"X-A": "1"}, encoding="utf-16")
    h_u16["X-A"] = "2"
    h_u16["X-B"] = "café"
    assert h_u16.encoding == "utf-16"
    assert h_u16._explicit_encoding is True
    assert h_u16["x-a"] == "2"
    assert h_u16["x-b"] == "café"
