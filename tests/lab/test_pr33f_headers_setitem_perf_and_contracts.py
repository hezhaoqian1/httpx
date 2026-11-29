from __future__ import annotations

import random
import typing

import pytest

import httpx


class _StrSub(str):
    pass


class _OracleHeaders:
    """Reference oracle matching pre-PR-33F Headers.__setitem__ semantics."""

    def __init__(
        self,
        initial_raw: list[tuple[bytes, bytes]],
        *,
        explicit_encoding: str | None = None,
    ) -> None:
        self._explicit_encoding = explicit_encoding is not None
        self._encoding: str | None = explicit_encoding
        self._entries: list[tuple[bytes, bytes, bytes]] = []
        enc = explicit_encoding or "ascii"
        for k, v in initial_raw:
            if explicit_encoding is not None:
                lk = k.decode(enc).lower().encode(enc)
            else:
                lk = k.lower()
            self._entries.append((k, lk, v))
        if not self._explicit_encoding and any(
            not (k.isascii() and v.isascii()) for k, _, v in self._entries
        ):
            self._encoding = None
            inferred = self.encoding
            self._entries = [
                (k, k.decode(inferred).lower().encode(inferred), v)
                for k, _, v in self._entries
            ]

    @property
    def encoding(self) -> str:
        if self._encoding is None:
            for enc in ("ascii", "utf-8"):
                for k, _, v in self._entries:
                    try:
                        k.decode(enc)
                        v.decode(enc)
                    except UnicodeDecodeError:
                        break
                else:
                    self._encoding = enc
                    return enc
            self._encoding = "iso-8859-1"
        return self._encoding

    def setitem(self, key: str, value: str) -> None:
        if not self._explicit_encoding:
            if key.isascii() and value.isascii():
                sk = key.encode("ascii")
                sv = value.encode("ascii")
                lk = sk.lower()
                is_ascii = True
            else:
                sk = key.encode("utf-8")
                sv = value.encode("utf-8")
                lk = key.lower().encode("utf-8")
                if self.encoding == "iso-8859-1":
                    self._entries = [
                        (
                            rk.decode("iso-8859-1").encode("utf-8"),
                            rk.decode("iso-8859-1").lower().encode("utf-8"),
                            rv.decode("iso-8859-1").encode("utf-8"),
                        )
                        for rk, _, rv in self._entries
                    ]
                is_ascii = False
        else:
            enc = self._encoding or "utf-8"
            sk = key.encode(enc)
            sv = value.encode(enc)
            lk = key.lower().encode(enc)
            is_ascii = False

        matches = [i for i, (_, ik, _) in enumerate(self._entries) if ik == lk]
        if matches:
            self._entries[matches[0]] = (sk, lk, sv)
            for idx in reversed(matches[1:]):
                del self._entries[idx]
            if not self._explicit_encoding and (
                not is_ascii or self._encoding != "ascii"
            ):
                self._encoding = None
        else:
            self._entries.append((sk, lk, sv))
            if not self._explicit_encoding and not is_ascii:
                self._encoding = None

    @property
    def raw(self) -> list[tuple[bytes, bytes]]:
        return [(k, v) for k, _, v in self._entries]


# ---------------------------------------------------------------------------
# 1. 1,200-op Differential Fuzz Suite: Headers.__setitem__ vs Reference Oracle
# ---------------------------------------------------------------------------


def test_pr33f_headers_setitem_differential_fuzz_1200_ops() -> None:
    rng = random.Random(33001)
    ascii_keys = (
        "Accept",
        "accept",
        "X-Alpha",
        "x-alpha",
        "X-Beta",
        "User-Agent",
        "X-Dup",
        "x-dup",
    )
    unicode_keys = ("X-\u00dc", "x-\u00fc", "X-\u00c9", "x-\u00e9")
    ascii_vals = ("v1", "v2", "keep-alive", "application/json", "")
    latin1_vals = ("caf\u00e9", "na\u00efve", "\u00fcber")
    utf8_vals = ("caf\u00e9-\u2603", "\U0001f680", "\u65e5\u672c\u8a9e")

    total_ops = 0

    # (a) Implicit encoding scenarios: start from ASCII, duplicates, and ISO-8859-1
    initial_configs: tuple[list[tuple[bytes, bytes]], ...] = (
        [],
        [(b"Accept", b"*/*"), (b"X-Dup", b"1"), (b"x-dup", b"2"), (b"X-Dup", b"3")],
        [(b"X-\xc9", b"caf\xe9"), (b"X-Alpha", b"a"), (b"x-\xe9", b"dup")],
        [(b"X-A", b"caf\xe9")],
    )
    for seed_raw in initial_configs:
        for _trial in range(10):
            h = httpx.Headers(list(seed_raw))
            oracle = _OracleHeaders(list(seed_raw))
            for _step in range(25):
                pick = rng.random()
                if pick < 0.65:
                    k = rng.choice(ascii_keys)
                    v = rng.choice(ascii_vals)
                elif pick < 0.85:
                    k = rng.choice(ascii_keys + unicode_keys)
                    v = rng.choice(ascii_vals + latin1_vals)
                else:
                    k = rng.choice(ascii_keys + unicode_keys)
                    v = rng.choice(utf8_vals)
                h[k] = v
                oracle.setitem(k, v)
                total_ops += 1
                assert h.raw == oracle.raw
                assert h.encoding == oracle.encoding
                assert h[k] == v

    # (b) Explicit encoding scenarios (latin-1 & utf-8)
    for enc, val_pool in (
        ("iso-8859-1", ascii_vals + latin1_vals),
        ("utf-8", ascii_vals + latin1_vals + utf8_vals),
    ):
        for _trial in range(5):
            seed_exp = [
                (b"X-Dup", b"1"),
                (b"X-Mid", b"m"),
                (b"x-dup", b"2"),
            ]
            h_exp = httpx.Headers(seed_exp, encoding=enc)
            o_exp = _OracleHeaders(seed_exp, explicit_encoding=enc)
            for _step in range(25):
                k = rng.choice(ascii_keys + unicode_keys)
                v = rng.choice(val_pool)
                h_exp[k] = v
                o_exp.setitem(k, v)
                total_ops += 1
                assert h_exp.raw == o_exp.raw
                assert h_exp.encoding == enc
                assert h_exp._explicit_encoding is True
                assert h_exp[k] == v

    assert total_ops == 1250


# ---------------------------------------------------------------------------
# 2. Targeted Contract & Branch Coverage Tests for Headers.__setitem__
# ---------------------------------------------------------------------------


def test_pr33f_headers_setitem_encoding_duplicates_and_errors() -> None:
    # (a) ASCII fast path: insert, overwrite preserving order, collapse 5 duplicates
    h_ascii = httpx.Headers(
        [
            ("X-First", "1"),
            ("X-Dup", "d1"),
            ("X-Mid", "m"),
            ("x-dup", "d2"),
            ("X-DUP", "d3"),
            ("X-Dup", "d4"),
            ("x-dup", "d5"),
            ("X-Last", "z"),
        ]
    )
    assert h_ascii.encoding == "ascii"
    h_ascii["X-Dup"] = "collapsed"
    assert h_ascii.raw == [
        (b"X-First", b"1"),
        (b"X-Dup", b"collapsed"),
        (b"X-Mid", b"m"),
        (b"X-Last", b"z"),
    ]
    assert h_ascii._encoding == "ascii"

    h_ascii["X-Mid"] = "m2"
    h_ascii["X-New"] = "n1"
    assert h_ascii.raw == [
        (b"X-First", b"1"),
        (b"X-Dup", b"collapsed"),
        (b"X-Mid", b"m2"),
        (b"X-Last", b"z"),
        (b"X-New", b"n1"),
    ]
    assert h_ascii._encoding == "ascii"

    # (b) ASCII overwrite on non-ASCII Headers resets _encoding -> re-infers "ascii"
    h_nonascii = httpx.Headers([(b"X-Only", b"caf\xe9")])
    assert h_nonascii.encoding == "iso-8859-1"
    h_nonascii["X-Extra"] = "ascii"  # insert keeps iso-8859-1
    assert h_nonascii.encoding == "iso-8859-1"
    h_nonascii["X-Only"] = "now-ascii"
    assert h_nonascii._encoding is None
    assert h_nonascii.encoding == "ascii"

    # (c) Implicit non-ASCII write on ASCII headers (no ISO-8859-1 transcode needed)
    h_u8 = httpx.Headers([("X-A", "1"), ("X-B", "2"), ("x-a", "3")])
    h_u8["X-A"] = "caf\u00e9"
    assert h_u8.encoding == "utf-8"
    assert h_u8.raw == [(b"X-A", "caf\u00e9".encode()), (b"X-B", b"2")]
    h_u8["X-\u00dc"] = "u1"
    h_u8["x-\u00fc"] = "u2"
    assert h_u8["X-\u00dc"] == "u2"
    assert h_u8.get_list("x-\u00fc") == ["u2"]

    # (d) Atomic ISO-8859-1 -> UTF-8 transcoding + duplicate collapse on Unicode key
    h_iso = httpx.Headers(
        [
            (b"X-\xc9", b"caf\xe9"),
            (b"X-Keep", b"na\xefve"),
            (b"x-\xe9", b"dup"),
        ]
    )
    assert h_iso.encoding == "iso-8859-1"
    h_iso["X-\u00c9"] = "new-\u2603"
    assert h_iso.encoding == "utf-8"
    assert h_iso["x-\u00e9"] == "new-\u2603"
    assert h_iso["X-Keep"] == "na\u00efve"
    assert h_iso.raw == [
        ("X-\u00c9".encode(), "new-\u2603".encode()),
        (b"X-Keep", "na\u00efve".encode()),
    ]

    # (e) Explicit encoding preserves _encoding, handles duplicates & raises on bad char
    h_exp = httpx.Headers(
        [(b"X-A", b"1"), (b"X-B", b"2"), (b"x-a", b"3")], encoding="iso-8859-1"
    )
    h_exp["X-A"] = "caf\u00e9"
    assert h_exp.encoding == "iso-8859-1"
    assert h_exp._explicit_encoding is True
    assert h_exp.raw == [(b"X-A", b"caf\xe9"), (b"X-B", b"2")]
    h_exp["X-C"] = "ok"
    assert h_exp["x-c"] == "ok"
    with pytest.raises(UnicodeEncodeError):
        h_exp["X-Bad"] = "\u2603"

    # (f) str subclasses work cleanly; non-str raises AttributeError (not misrouted)
    h_sub = httpx.Headers({"X-A": "1"})
    h_sub[_StrSub("X-A")] = _StrSub("2")
    h_sub[_StrSub("X-\u00dc")] = _StrSub("caf\u00e9")
    assert h_sub["x-a"] == "2"
    assert h_sub["x-\u00fc"] == "caf\u00e9"

    with pytest.raises(AttributeError):
        h_sub[typing.cast(typing.Any, 123)] = "v"
    with pytest.raises(AttributeError):
        h_sub["X-A"] = typing.cast(typing.Any, 123)
