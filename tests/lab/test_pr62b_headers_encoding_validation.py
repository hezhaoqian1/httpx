from __future__ import annotations

import typing

import pytest

import httpx


@pytest.mark.parametrize(
    "empty_input",
    [None, {}, [], httpx.Headers(), ()],
)
@pytest.mark.parametrize(
    "bad_codec",
    ["not-a-codec-xyz", "hex", "bz2", "base64", "undefined", "idna", "punycode"],
)
def test_pr62b_empty_headers_init_rejects_unknown_and_non_text_codecs(
    empty_input: typing.Any, bad_codec: str
) -> None:
    with pytest.raises(LookupError):
        httpx.Headers(empty_input, encoding=bad_codec)


@pytest.mark.parametrize(
    "empty_input",
    [None, {}, [], httpx.Headers()],
)
@pytest.mark.parametrize("bad_type", [123, b"utf-8", ["utf-8"]])
def test_pr62b_empty_headers_init_rejects_non_str_encoding(
    empty_input: typing.Any, bad_type: typing.Any
) -> None:
    with pytest.raises(TypeError, match="Invalid type for 'encoding'"):
        httpx.Headers(empty_input, encoding=bad_type)


def test_pr62b_headers_init_rejects_nul_encoding() -> None:
    with pytest.raises(ValueError):
        httpx.Headers(encoding="utf-8\x00")


def test_pr62b_headers_encoding_setter_validates_atomically() -> None:
    # Empty Headers
    empty = httpx.Headers()
    assert empty.encoding == "ascii"
    for bad_codec in ("not-a-codec-xyz", "hex", "bz2", "undefined", "idna", "punycode"):
        with pytest.raises(LookupError):
            empty.encoding = bad_codec
        assert empty.encoding == "ascii"
    for bad_type in (123, None, b"utf-8"):
        with pytest.raises(TypeError, match="Invalid type for 'encoding'"):
            empty.encoding = typing.cast(str, bad_type)
        assert empty.encoding == "ascii"

    # Non-empty Headers retains encoding and raw entries on failure.
    populated = httpx.Headers({"X-Test": "ok"}, encoding="utf-8")
    raw_before = list(populated.raw)
    with pytest.raises(LookupError):
        populated.encoding = "hex"
    assert populated.encoding == "utf-8"
    assert populated.raw == raw_before

    with pytest.raises(TypeError, match="Invalid type for 'encoding'"):
        populated.encoding = typing.cast(str, 42)
    assert populated.encoding == "utf-8"
    assert populated.raw == raw_before


@pytest.mark.parametrize(
    "valid_codec",
    ["ascii", "utf-8", "iso-8859-1", "latin-1", "cp1252", "utf-16", "cp037"],
)
def test_pr62b_valid_text_encodings_accepted_on_empty_and_populated_headers(
    valid_codec: str,
) -> None:
    h_empty = httpx.Headers(encoding=valid_codec)
    assert h_empty.encoding == valid_codec
    h_empty["X-Key"] = "value"
    assert h_empty["x-key"] == "value"

    h_copied = httpx.Headers(httpx.Headers(), encoding=valid_codec)
    assert h_copied.encoding == valid_codec

    h_set = httpx.Headers()
    h_set.encoding = valid_codec
    assert h_set.encoding == valid_codec


def test_pr62b_unhashable_str_subclass_encoding_safe() -> None:
    class _UnhashableStr(str):
        __hash__ = None  # type: ignore[assignment]

    h = httpx.Headers({"X-A": "1"}, encoding=_UnhashableStr("utf-8"))
    assert h["x-a"] == "1"
