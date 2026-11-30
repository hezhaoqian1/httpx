from __future__ import annotations

import pytest

import httpx


@pytest.mark.parametrize(
    ("encoding", "key", "lookup_key", "expected_lower"),
    [
        # 'あ' (U+3042) encodes in utf-16-le as b"B0" (all-ASCII bytes!)
        ("utf-16-le", "あ", "あ", "あ"),
        ("utf-16-be", "䈰", "䈰", "䈰"),
        ("utf-16", "あ", "あ", "あ"),
        ("utf-32-le", "あ", "あ", "あ"),
        ("utf-32-be", "あ", "あ", "あ"),
        # Mixed ASCII uppercase + BMP char whose bytes are all-ASCII in utf-16-le
        ("utf-16-le", "X-あ-Test", "x-あ-test", "x-あ-test"),
        # ASCII-armored encodings where 100% of encoded bytes pass .isascii()
        ("utf-7", "X-Café", "x-café", "x-café"),
        ("iso-2022-jp", "X-あ", "x-あ", "x-あ"),
        ("hz", "X-汉", "x-汉", "x-汉"),
        # BOM & EBCDIC encodings
        ("utf-8-sig", "X-Test", "x-test", "x-test"),
        ("cp500", "X-Test", "x-test", "x-test"),
    ],
)
def test_pr40c_headers_non_ascii_compatible_encoding_key_normalization(
    encoding: str, key: str, lookup_key: str, expected_lower: str
) -> None:
    # Dict input
    h_dict = httpx.Headers({key: "val"}, encoding=encoding)
    assert list(h_dict.keys()) == [expected_lower]
    assert list(h_dict.items()) == [(expected_lower, "val")]
    assert h_dict.multi_items() == [(expected_lower, "val")]
    assert lookup_key in h_dict
    assert h_dict[lookup_key] == "val"
    assert h_dict.get(lookup_key) == "val"
    assert h_dict.get_list(lookup_key) == ["val"]
    assert expected_lower in repr(h_dict)

    # Sequence of str tuples input
    h_seq = httpx.Headers([(key, "val")], encoding=encoding)
    assert h_seq == h_dict
    assert list(h_seq.keys()) == [expected_lower]
    assert h_seq[lookup_key] == "val"

    # Sequence of pre-encoded raw bytes input
    raw_k = key.encode(encoding)
    raw_v = "val".encode(encoding)
    h_raw = httpx.Headers([(raw_k, raw_v)], encoding=encoding)
    assert h_raw == h_dict
    assert list(h_raw.keys()) == [expected_lower]
    assert h_raw[lookup_key] == "val"

    # Mutation & deletion preserve normalized lookup
    h_raw[key] = "updated"
    assert h_raw[lookup_key] == "updated"
    assert len(h_raw) == 1
    del h_raw[lookup_key]
    assert len(h_raw) == 0


def test_pr40c_headers_encoding_switch_and_copy_renormalization() -> None:
    # Raw bytes b"B0" look like pure ASCII initially, then reinterpreted as utf-16-le
    raw_pair = [(b"B0", "1".encode("utf-16-le"))]

    # 1. Switching via encoding setter: ascii -> utf-16-le -> ascii
    h = httpx.Headers(raw_pair)
    assert h.encoding == "ascii"
    assert list(h.keys()) == ["b0"]

    h.encoding = "utf-16-le"
    assert list(h.keys()) == ["あ"]
    assert h["あ"] == "1"
    assert "あ" in h

    h.encoding = "ascii"
    assert list(h.keys()) == ["b0"]
    assert h["B0"] == "1\x00"
    assert "b0" in h

    # 2. Switching via Headers(existing, encoding=...) constructor
    h_ascii = httpx.Headers(raw_pair)
    h_u16 = httpx.Headers(h_ascii, encoding="utf-16-le")
    assert list(h_u16.keys()) == ["あ"]
    assert h_u16["あ"] == "1"

    h_back = httpx.Headers(h_u16, encoding="ascii")
    assert list(h_back.keys()) == ["b0"]
    assert h_back["B0"] == "1\x00"

    # Same encoding re-wrap keeps normalized key intact
    h_same = httpx.Headers(h_u16, encoding="utf-16-le")
    assert list(h_same.keys()) == ["あ"]
    assert h_same["あ"] == "1"

    # 3. Empty headers with non-ASCII encoding and invalid bytes/codec fallback
    h_empty = httpx.Headers({}, encoding="utf-16-le")
    assert list(h_empty.keys()) == []
    h_empty.encoding = "ascii"
    assert h_empty.encoding == "ascii"

    # Invalid byte sequence for utf-16-le falls back cleanly during init/setter
    h_bad_bytes = httpx.Headers([(b"X", b"1")], encoding="utf-16-le")
    assert h_bad_bytes.raw == [(b"X", b"1")]
    with pytest.raises(UnicodeDecodeError):
        _ = list(h_bad_bytes.keys())

    # Unknown codec name fails atomically on non-empty headers without corrupting state
    h_unknown = httpx.Headers([(b"X", b"1")])
    with pytest.raises(LookupError):
        h_unknown.encoding = "nonexistent-test-codec-xyz"
    assert h_unknown.encoding == "ascii"
    assert h_unknown["x"] == "1"
