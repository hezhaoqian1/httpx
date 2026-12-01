from __future__ import annotations

import httpx


def test_pr44q_headers_eq_non_ascii_and_multibyte_mappings_and_lists() -> None:
    # Explicit UTF-8 Headers compared with dict and list of str tuples
    h_utf8 = httpx.Headers({"X-Test": "caf\u00e9"}, encoding="utf-8")
    assert h_utf8 == {"X-Test": "caf\u00e9"}
    assert {"X-Test": "caf\u00e9"} == h_utf8
    assert h_utf8 == [("x-test", "caf\u00e9")]
    assert h_utf8 == [(b"x-test", "caf\u00e9".encode("utf-8"))]
    assert h_utf8 != {"X-Test": "other"}

    # Explicit UTF-16 Headers compared with dict, list, and ASCII Headers
    h_utf16 = httpx.Headers({"X-Test": "a"}, encoding="utf-16")
    assert h_utf16 == {"X-Test": "a"}
    assert {"X-Test": "a"} == h_utf16
    assert h_utf16 == [("x-test", "a")]
    assert h_utf16 == httpx.Headers({"X-Test": "a"})
    assert httpx.Headers({"X-Test": "a"}) == h_utf16

    # Implicitly inferred UTF-8 and ISO-8859-1 Headers compared with str dict
    h_imp_utf8 = httpx.Headers([(b"X-Test", "caf\u00e9".encode("utf-8"))])
    assert h_imp_utf8 == {"X-Test": "caf\u00e9"}
    h_imp_latin1 = httpx.Headers([(b"X-Test", b"caf\xe9")])
    assert h_imp_latin1 == {"X-Test": "caf\u00e9"}

    # Cross-encoding Headers equality (UTF-8 vs ISO-8859-1 vs UTF-16 vs UTF-8-SIG)
    h_latin1 = httpx.Headers({"X-Test": "caf\u00e9"}, encoding="iso-8859-1")
    h_sig = httpx.Headers({"X-Test": "caf\u00e9"}, encoding="utf-8-sig")
    assert h_utf8 == h_latin1
    assert h_latin1 == h_utf8
    assert h_utf8 == h_sig
    assert h_sig == h_utf8
    assert h_utf8 != httpx.Headers({"X-Test": "diff"}, encoding="iso-8859-1")

    # ASCII raw bytes list stays equal to ASCII Headers
    assert httpx.Headers([(b"x", b"1")]) == [(b"x", b"1")]


def test_pr44q_headers_eq_invalid_types_and_unencodable_or_undecodable_inputs() -> None:
    h_ascii = httpx.Headers({"X-Test": "a"})
    assert (h_ascii == None) is False  # noqa: E711
    assert (h_ascii == "X-Test: a") is False
    assert (h_ascii == b"X-Test: a") is False
    assert (h_ascii == 123) is False
    # Non-ASCII str dict cannot encode into ascii -> False (not UnicodeEncodeError)
    assert (h_ascii == {"X-Test": "caf\u00e9"}) is False

    # Cross-encoding comparison with undecodable raw bytes returns False safely
    h_bad_utf8 = httpx.Headers([(b"X-Bad", b"\xff\xfe")], encoding="utf-8")
    h_latin = httpx.Headers([(b"X-Bad", b"\xff\xfe")], encoding="iso-8859-1")
    assert (h_bad_utf8 == h_latin) is False
    assert (h_latin == h_bad_utf8) is False
    # Same-encoding undecodable raw bytes still compare equal by raw bytes
    assert h_bad_utf8 == httpx.Headers([(b"X-Bad", b"\xff\xfe")], encoding="utf-8")

    # Explicit encoding="ascii" fast path for dict/list matches raw-byte semantics
    h_exp_dict = httpx.Headers({"X-Test": "a"}, encoding="ascii")
    assert h_exp_dict.encoding == "ascii"
    assert h_exp_dict == {"x-test": "a"}
    assert h_exp_dict == [("x-test", "a")]
    h_exp_raw_dict = httpx.Headers({b"X-\xc9": b"v"}, encoding="ascii")
    assert h_exp_raw_dict.raw == [(b"X-\xc9", b"v")]
    h_exp_raw_list = httpx.Headers([(b"X-\xc9", b"v")], encoding="ascii")
    assert h_exp_raw_list == h_exp_raw_dict
