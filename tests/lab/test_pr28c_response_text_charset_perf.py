from __future__ import annotations

import email.message
import typing

import pytest

import httpx
from httpx._decoders import TextDecoder
from httpx._models import _parse_content_type_charset


def _reference_parse_content_type_charset(content_type: str) -> str | None:
    """Pre-PR-28C exact email.message.Message oracle for differential testing."""
    msg = email.message.Message()
    msg["content-type"] = content_type
    try:
        charset = msg.get_content_charset(failobj=None)
    except ValueError:
        return None
    if charset is None:
        return None
    if len(charset) >= 2 and charset.startswith("'") and charset.endswith("'"):
        charset = charset[1:-1]
    charset = charset.strip(" \t")
    if (
        not charset
        or "'" in charset
        or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in charset)
    ):
        return None
    return charset


class _TrackingHeaders(httpx.Headers):
    def __init__(
        self,
        headers: httpx._types.HeaderTypes | None = None,
        encoding: str | None = None,
    ) -> None:
        super().__init__(headers, encoding=encoding)
        self.get_list_calls: list[str] = []

    def get_list(self, key: str, split_commas: bool = False) -> list[str]:
        self.get_list_calls.append(key)
        return super().get_list(key, split_commas=split_commas)


class _DummyAsyncStream(httpx.AsyncByteStream):
    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        yield b"unread"  # pragma: no cover


# ---------------------------------------------------------------------------
# 1. Differential Fuzzing: _parse_content_type_charset() vs email.message Oracle
# ---------------------------------------------------------------------------


def test_pr28c_differential_fuzz_parse_content_type_charset() -> None:
    cases: list[str] = [
        "",
        " ",
        "application/json",
        "text/html",
        "text/plain",
        "application/vnd.api+json",
        "multipart/form-data; boundary=----abc123",
        "text/plain; format=flowed",
        "text/plain; foo=bar; baz=qux",
        "charset=utf-8",
        "charset = utf-8",
        "CHARSET=ISO-8859-1",
        "charset*=utf-8''utf-8",
        "; charset=utf-8",
        "text/plain;;charset=utf-8",
        "text/plain; charset=utf-8",
        "text/plain; charset=UTF-8",
        "text/plain;charset=utf-8",
        "text/plain;\tcharset\t=\tutf-8\t",
        "text/plain; CHARSET = ISO-8859-1 ",
        'text/html; charset="UTF-8"',
        'text/html; charset=" utf-8 "',
        'text/html; charset="\tiso-8859-1\t"',
        "text/plain; charset='iso-8859-1'",
        "text/plain; charset='UTF-8'",
        "text/plain; charset=' iso-8859-1 '",
        "text/plain; charset='\tWINDOWS-1252\t'",
        "text/plain; charset='utf-8\"",
        "text/plain; charset=\"utf-8'",
        'text/plain; charset=""',
        'text/plain; charset="   "',
        "text/plain; charset=''",
        "text/plain; charset='   '",
        "text/plain; charset='\t '",
        "text/plain; charset='",
        "text/plain; charset='iso-8859-1",
        "text/plain; charset=iso-8859-1'",
        "text/plain; charset='''",
        "text/plain; charset=\"'utf-8'\"",
        "text/plain; charset='\"utf-8\"'",
        'text/plain; charset="utf-8\\"',
        'text/plain; charset="utf\\-8"',
        "text/plain; charset=utf-8 (comment)",
        "text/plain; (comment) charset=utf-8",
        "text/plain; charset=utf-8; foo=bar",
        "text/plain; foo=bar; charset=utf-8",
        'text/plain; foo="a; charset=latin-1"',
        'text/plain; foo="a;b"; charset=utf-8',
        "text/plain; charset=utf-8; charset=latin-1",
        'text/plain; charset="utf-8"; charset=latin-1',
        "text/plain; charset*=utf-8''iso-8859-1",
        "text/plain; charset*=utf-8%00''abc",
        "text/plain; charset*=utf-8''utf-8%00",
        "text/plain; charset*=utf-8''%27utf-8%00%27",
        "text/plain; charset*0*=utf-8%00''utf; charset*1=-8",
        "text/plain; charset*0=utf-; charset*1=8",
        "text/plain; charset=utf-8\x00",
        "text/plain; charset='utf-8\x00'",
        "text/plain; charset=utf-8\n",
        "text/plain; charset=utf-8\r\n",
        "text/plain; charset='utf-8\n'",
        "text/plain; charset='utf-8\x7f'",
        "text/plain; charset=utf-8\x7f",
        "text/plain; charset=utf-8\v",
        "text/plain; charset=utf-8\f",
        "text/plain; charset=café",
        "text/plain; charset=base64",
        "text/plain; charset='base64'",
        "text/plain; charset=hex",
        "text/plain; charset=idna",
        "text/plain; charset=utf-8-sig",
        "text/plain; charset=utf-16",
        "text/plain; charset=utf-16-le",
        "text/plain; charset=utf-32",
        "text/plain; charset=shift_jis",
        "text/plain; charset=cp1252",
        "text/plain; charset=us-ascii",
        "text/plain; charset=latin1",
        "text/plain; charset=utf8",
        "text/plain; charset=a:b+c.d_e-f",
        " text/plain; charset=utf-8",
        "text/plain; charset=utf-8; ",
        "text/plain; mycharset=utf-8",
        "text/plain; charset2=utf-8",
        "text/plain; x-charset=utf-8",
        "application/json; charset=",
        "application/json; charset= ",
        "application/json; charset==utf-8",
        "text/plain; charset=utf-8, text/html; charset=latin-1",
    ]

    sweep_chars = [chr(i) for i in range(32)] + [
        "\x7f",
        '"',
        "'",
        "\\",
        "(",
        ")",
        ";",
        ",",
        "=",
        "/",
        "?",
        " ",
        "\t",
        "%",
        "*",
    ]
    for ch in sweep_chars:
        cases.append(f"text/plain; charset=utf{ch}8")
        cases.append(f'text/plain; charset="utf{ch}8"')
        cases.append(f"text/plain; charset='utf{ch}8'")
        cases.append(f"text/plain; charset=utf-8{ch}")

    assert len(cases) >= 250
    for ct in cases:
        assert _parse_content_type_charset(ct) == _reference_parse_content_type_charset(
            ct
        ), ct


# ---------------------------------------------------------------------------
# 2. Response.charset_encoding Fast Path, Duplicate Headers & Fallback Contracts
# ---------------------------------------------------------------------------


def test_pr28c_charset_encoding_header_variants_and_subclasses() -> None:
    # No Content-Type header & bare Content-Type
    assert httpx.Response(200, content=b"plain").charset_encoding is None
    assert (
        httpx.Response(
            200, headers={"Content-Type": "application/json"}, content=b"{}"
        ).charset_encoding
        is None
    )

    # Duplicate Content-Type: bare then charset, invalid then valid
    r_dup = httpx.Response(
        200,
        headers=[
            ("Content-Type", "text/plain"),
            ("Content-Type", "text/plain; charset=''"),
            ("Content-Type", "text/plain; charset=iso-8859-1"),
        ],
        content=b"caf\xe9",
    )
    assert r_dup.charset_encoding == "iso-8859-1"
    assert r_dup.text == "café"

    # Non-ASCII raw Content-Type value (with and without valid charset)
    r_nonascii_hit = httpx.Response(
        200,
        headers=[(b"Content-Type", b"text/plain; name=caf\xe9; charset=iso-8859-1")],
        content=b"caf\xe9",
    )
    assert r_nonascii_hit.charset_encoding == "iso-8859-1"
    assert r_nonascii_hit.text == "café"

    r_nonascii_miss = httpx.Response(
        200,
        headers=[(b"Content-Type", b"text/plain; name=caf\xe9")],
        content=b"hello",
    )
    assert r_nonascii_miss.charset_encoding is None
    assert r_nonascii_miss.text == "hello"

    # Explicit ASCII-compatible encoding (utf-8) uses fast path cleanly
    r_exp_utf8 = httpx.Response(
        200,
        headers=httpx.Headers(
            {"Content-Type": "text/plain; charset=iso-8859-1"}, encoding="utf-8"
        ),
        content=b"caf\xe9",
    )
    assert r_exp_utf8.charset_encoding == "iso-8859-1"
    assert r_exp_utf8.text == "café"

    # Explicit non-ASCII encoding (utf-16) falls back cleanly (hit & miss)
    r_u16_hit = httpx.Response(
        200,
        headers=httpx.Headers(
            {"Content-Type": "text/plain; charset=iso-8859-1"}, encoding="utf-16"
        ),
        content=b"caf\xe9",
    )
    assert r_u16_hit.charset_encoding == "iso-8859-1"
    assert r_u16_hit.text == "café"

    r_u16_miss = httpx.Response(
        200,
        headers=httpx.Headers({"Content-Type": "application/json"}, encoding="utf-16"),
        content=b'{"ok":true}',
    )
    assert r_u16_miss.charset_encoding is None
    assert r_u16_miss.text == '{"ok":true}'

    # Custom Headers subclass falls back to headers.get_list("content-type")
    r_sub = httpx.Response(200, content=b"caf\xe9")
    tracked = _TrackingHeaders(
        [
            ("Content-Type", "text/plain"),
            ("Content-Type", "text/plain; charset=iso-8859-1"),
        ]
    )
    r_sub.headers = tracked
    assert r_sub.charset_encoding == "iso-8859-1"
    assert tracked.get_list_calls == ["content-type"]
    assert r_sub.text == "café"


# ---------------------------------------------------------------------------
# 3. Response.text, Response.encoding, BOM / Codec / Callable / Parity Contracts
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr28c_response_text_encoding_bom_codecs_and_parity() -> None:
    # Fast text encodings (lowercase & uppercase) match TextDecoder with invalid bytes
    raw_bad_utf8 = b"ok-\xff-\xfe-\xe2\x82-end"
    for enc in (
        "utf-8",
        "utf8",
        "utf_8",
        "ascii",
        "us-ascii",
        "iso-8859-1",
        "iso8859-1",
        "latin-1",
        "latin1",
    ):
        td = TextDecoder(enc)
        expected = td.decode(raw_bad_utf8) + td.flush()

        r_lower = httpx.Response(
            200,
            headers={"Content-Type": f"text/plain; charset={enc}"},
            content=raw_bad_utf8,
        )
        assert r_lower.text == expected
        assert list(r_lower.iter_lines()) == expected.splitlines()
        assert [line async for line in r_lower.aiter_lines()] == expected.splitlines()

        r_upper = httpx.Response(200, content=raw_bad_utf8)
        r_upper.encoding = enc.upper()
        assert list(r_upper.iter_lines()) == expected.splitlines()
        assert r_upper.text == expected

    # utf-8-sig MUST strip BOM (never bypassed!)
    r_bom = httpx.Response(
        200,
        headers={"Content-Type": "text/plain; charset=utf-8-sig"},
        content=b"\xef\xbb\xbfhello\nworld",
    )
    assert r_bom.encoding == "utf-8-sig"
    assert list(r_bom.iter_lines()) == ["hello", "world"]
    assert [line async for line in r_bom.aiter_lines()] == ["hello", "world"]
    assert r_bom.text == "hello\nworld"
    assert r_bom.text == "hello\nworld"  # cached _text path

    # BOM-less UTF-16 & UTF-32 fallback via TextDecoder (never bypassed!)
    r_u16 = httpx.Response(
        200,
        headers={"Content-Type": "text/plain; charset=utf-16"},
        content="hi\nworld".encode("utf-16-le"),
    )
    assert r_u16.encoding == "utf-16"
    assert list(r_u16.iter_lines()) == ["hi", "world"]
    assert [line async for line in r_u16.aiter_lines()] == ["hi", "world"]
    assert r_u16.text == "hi\nworld"

    r_u32 = httpx.Response(
        200,
        headers={"Content-Type": "text/plain; charset=utf-32"},
        content="a\nb".encode("utf-32-le"),
    )
    assert r_u32.encoding == "utf-32"
    assert r_u32.text == "a\nb"

    # Explicit non-text codec raises LookupError via TextDecoder (never bypassed!)
    r_bad_codec = httpx.Response(200, content=b"hello")
    r_bad_codec.encoding = "base64"
    with pytest.raises(LookupError):
        _ = r_bad_codec.text
    with pytest.raises(LookupError):
        list(r_bad_codec.iter_lines())
    with pytest.raises(LookupError):
        _ = [line async for line in r_bad_codec.aiter_lines()]

    # Callable default_encoding: fast encoding, non-fast valid, invalid, unread stream
    r_det_fast = httpx.Response(
        200, content=b"caf\xe9", default_encoding=lambda _b: "latin-1"
    )
    assert r_det_fast.encoding == "latin-1"
    assert r_det_fast.text == "café"

    r_det_win = httpx.Response(
        200, content=b"\x80", default_encoding=lambda _b: "windows-1252"
    )
    assert r_det_win.encoding == "windows-1252"
    assert r_det_win.text == "€"

    r_det_bad = httpx.Response(
        200, content=b"hello", default_encoding=lambda _b: "base64"
    )
    assert r_det_bad.encoding == "utf-8"
    assert r_det_bad.text == "hello"

    r_unread = httpx.Response(
        200, stream=_DummyAsyncStream(), default_encoding=lambda _b: "latin-1"
    )
    assert r_unread.encoding == "utf-8"
    with pytest.raises(httpx.ResponseNotRead):
        _ = r_unread.text

    # Empty content returns "" immediately
    r_empty = httpx.Response(
        200, headers={"Content-Type": "application/json; charset=utf-8"}, content=b""
    )
    assert r_empty.text == ""
    assert list(r_empty.iter_lines()) == []
    assert [line async for line in r_empty.aiter_lines()] == []
