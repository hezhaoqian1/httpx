from __future__ import annotations

import pytest

import httpx


@pytest.mark.parametrize("src_encoding", ["latin-1", "iso-8859-1"])
def test_pr38d_implicit_ascii_update_with_latin1_prevents_mojibake(
    src_encoding: str,
) -> None:
    # "\u00c3\u00a9" ("Ã©") encodes in latin-1/iso-8859-1 to b"\xc3\xa9",
    # which is valid UTF-8 for "é". Copying raw bytes without transcoding
    # causes Headers.encoding to infer UTF-8 and silently corrupt both key & value.
    dst = httpx.Headers({"a": "1", "x": "old"})
    src = httpx.Headers(
        {
            "x": "\u00c3\u00a9",
            "\u00c3\u00a9": "ok",
        },
        encoding=src_encoding,
    )
    src_raw_before = list(src.raw)

    dst.update(src)

    assert dst["a"] == "1"
    assert dst["x"] == "\u00c3\u00a9"
    assert dst["\u00c3\u00a9"] == "ok"
    assert dst["\u00e3\u00a9"] == "ok"
    assert dst.encoding == "utf-8"
    assert len(dst) == 3

    # Source Headers must remain untouched.
    assert src.encoding == src_encoding
    assert src.raw == src_raw_before

    # Non-UTF-8 latin-1/iso-8859-1 codepoints ("\u00e9") also transcode cleanly.
    dst_non_utf8 = httpx.Headers({"a": "1"})
    dst_non_utf8.update(httpx.Headers({"y": "\u00e9"}, encoding=src_encoding))
    assert dst_non_utf8["y"] == "\u00e9"
    assert dst_non_utf8.encoding == "utf-8"


def test_pr38d_implicit_iso8859_1_update_with_iso8859_1_prevents_mojibake() -> None:
    # Overwriting the only non-UTF-8 byte (b"\xff") with an iso-8859-1 Headers
    # containing b"\xc3\xa9" ("Ã©") must NOT allow re-inference to UTF-8 mojibake.
    dst = httpx.Headers([(b"x-drop", b"\xff"), (b"x-keep", b"plain")])
    assert dst.encoding == "iso-8859-1"
    src = httpx.Headers(
        {"x-drop": "replaced", "x-latin": "\u00c3\u00a9"},
        encoding="iso-8859-1",
    )

    dst.update(src)

    assert dst["x-drop"] == "replaced"
    assert dst["x-keep"] == "plain"
    assert dst["x-latin"] == "\u00c3\u00a9"
    assert dst.encoding == "utf-8"

    # Non-ASCII iso-8859-1 survivor (b"caf\xe9") is also preserved across transcode.
    dst_survivor = httpx.Headers([(b"x-drop", b"\xff"), (b"x-keep", b"caf\xe9")])
    dst_survivor.update(
        httpx.Headers(
            {"x-drop": "replaced", "x-latin": "\u00c3\u00a9"},
            encoding="iso-8859-1",
        )
    )
    assert dst_survivor["x-keep"] == "caf\u00e9"
    assert dst_survivor["x-latin"] == "\u00c3\u00a9"
    assert dst_survivor.encoding == "utf-8"

    # Empty implicit Headers updated with latin-1 Headers also avoids mojibake.
    empty = httpx.Headers()
    empty.update(httpx.Headers({"x": "\u00c3\u00a9"}, encoding="latin-1"))
    assert empty["x"] == "\u00c3\u00a9"
    assert empty.encoding == "utf-8"

    # Raw-bytes-initialized Headers (lazy _encoding=None) updated with latin-1.
    raw_dst = httpx.Headers([(b"x-bin", b"\xff")])
    assert raw_dst._encoding is None
    raw_dst.update(httpx.Headers({"x-bin": "\u00c3\u00a9"}, encoding="latin-1"))
    assert raw_dst["x-bin"] == "\u00c3\u00a9"
    assert raw_dst.encoding == "utf-8"


def test_pr38d_utf8_explicit_and_collision_contracts_preserved() -> None:
    # 1. No-op empty update.
    h_noop = httpx.Headers({"a": "1"})
    h_noop.update(None)
    h_noop.update({})
    assert dict(h_noop) == {"a": "1"}

    # 2. Implicit ASCII updated with UTF-8 uses fast path cleanly.
    h_u8 = httpx.Headers({"a": "1"})
    h_u8.update(httpx.Headers({"x": "caf\u00e9", "a": "2"}, encoding="utf-8"))
    assert h_u8.encoding == "utf-8"
    assert dict(h_u8) == {"a": "2", "x": "caf\u00e9"}

    # Empty implicit Headers updated with ASCII/UTF-8 fast path.
    h_empty_fast = httpx.Headers()
    h_empty_fast.update({"a": "1"})
    assert dict(h_empty_fast) == {"a": "1"}

    # 3. Explicit ASCII rejects unencodable latin-1/utf-8 atomically.
    h_strict_ascii = httpx.Headers({"a": "1"}, encoding="ascii")
    with pytest.raises(UnicodeEncodeError):
        h_strict_ascii.update(
            httpx.Headers({"a": "\u00c3\u00a9", "b": "2"}, encoding="latin-1")
        )
    assert dict(h_strict_ascii) == {"a": "1"}
    assert h_strict_ascii.encoding == "ascii"

    with pytest.raises(UnicodeEncodeError):
        h_strict_ascii.update(httpx.Headers({"a": "caf\u00e9"}, encoding="utf-8"))
    assert dict(h_strict_ascii) == {"a": "1"}

    # 4. Explicit latin-1 updated with latin-1 (fast path) and iso-8859-1 (transcode).
    h_exp_l1 = httpx.Headers({"a": "1", "x": "old"}, encoding="latin-1")
    h_exp_l1.update(httpx.Headers({"x": "\u00c3\u00a9"}, encoding="latin-1"))
    assert h_exp_l1.encoding == "latin-1"
    assert h_exp_l1._explicit_encoding is True
    assert dict(h_exp_l1) == {"a": "1", "x": "\u00c3\u00a9"}

    h_exp_l1.update(httpx.Headers({"y": "\u00c3\u00a9"}, encoding="iso-8859-1"))
    assert h_exp_l1.encoding == "latin-1"
    assert h_exp_l1._explicit_encoding is True
    assert dict(h_exp_l1) == {"a": "1", "x": "\u00c3\u00a9", "y": "\u00c3\u00a9"}

    # 5. Case-insensitive non-ASCII key collision across utf-8 and latin-1.
    h_collide = httpx.Headers()
    h_collide["X-\u00c3\u00a9"] = "old"
    h_collide["X-Keep"] = "stay"
    assert h_collide.encoding == "utf-8"
    h_collide.update(httpx.Headers({"x-\u00e3\u00a9": "new"}, encoding="latin-1"))
    assert len(h_collide) == 2
    assert h_collide["X-\u00c3\u00a9"] == "new"
    assert h_collide["x-keep"] == "stay"

    # 6. Implicit raw-bytes iso-8859-1 preserves wire bytes without mojibake
    #    when merged into implicit ASCII or implicit iso-8859-1 Headers.
    raw_latin1 = httpx.Headers([(b"X-Req-Latin1", "caf\u00e9".encode("latin-1"))])
    assert raw_latin1._explicit_encoding is False
    assert raw_latin1.encoding == "iso-8859-1"

    h_from_ascii = httpx.Headers({"a": "1"})
    h_from_ascii.update(raw_latin1)
    assert h_from_ascii.encoding == "iso-8859-1"
    assert h_from_ascii["X-Req-Latin1"] == "caf\u00e9"
    assert (b"X-Req-Latin1", b"caf\xe9") in h_from_ascii.raw

    h_from_l1 = httpx.Headers([(b"X-Other", b"\xfe")])
    assert h_from_l1.encoding == "iso-8859-1"
    h_from_l1.update(raw_latin1)
    assert h_from_l1.encoding == "iso-8859-1"
    assert h_from_l1["X-Req-Latin1"] == "caf\u00e9"
    assert (b"X-Req-Latin1", b"caf\xe9") in h_from_l1.raw
