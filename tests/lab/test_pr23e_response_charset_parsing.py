from __future__ import annotations

import typing

import pytest

import httpx


class _ChunkedSyncStream(httpx.SyncByteStream):
    def __init__(self, chunks: typing.Sequence[bytes]) -> None:
        self._chunks = chunks

    def __iter__(self) -> typing.Iterator[bytes]:
        yield from self._chunks


class _ChunkedAsyncStream(httpx.AsyncByteStream):
    def __init__(self, chunks: typing.Sequence[bytes]) -> None:
        self._chunks = chunks

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk


# ---------------------------------------------------------------------------
# 1. Duplicate Content-Type Headers Must Not Corrupt charset_encoding
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "headers,expected_charset,raw_bytes,expected_text",
    [
        (
            [
                ("Content-Type", "text/html; charset=iso-8859-1"),
                ("Content-Type", "text/html; charset=iso-8859-1"),
            ],
            "iso-8859-1",
            b"caf\xe9",
            "café",
        ),
        (
            [
                ("Content-Type", "text/plain"),
                ("Content-Type", "text/plain; charset=iso-8859-1"),
            ],
            "iso-8859-1",
            b"caf\xe9",
            "café",
        ),
        (
            [
                ("Content-Type", "text/plain; charset=windows-1252"),
                ("Content-Type", "text/plain"),
            ],
            "windows-1252",
            b"price: \x8010",
            "price: €10",
        ),
        (
            [
                ("Content-Type", "text/plain; charset=''"),
                ("Content-Type", "text/plain; charset='iso-8859-1'"),
            ],
            "iso-8859-1",
            b"caf\xe9",
            "café",
        ),
        (
            [
                ("Content-Type", "text/plain; charset*=utf-8%00''abc"),
                ("Content-Type", "text/plain; charset=iso-8859-1"),
            ],
            "iso-8859-1",
            b"caf\xe9",
            "café",
        ),
    ],
    ids=[
        "duplicate-identical-iso-8859-1",
        "bare-then-charset",
        "charset-then-bare",
        "empty-single-quoted-then-single-quoted",
        "rfc2231-nul-then-valid-charset",
    ],
)
@pytest.mark.anyio
async def test_pr23e_duplicate_content_type_preserves_charset_sync_and_async(
    headers: list[tuple[str, str]],
    expected_charset: str,
    raw_bytes: bytes,
    expected_text: str,
) -> None:
    # Eager Response.text / charset_encoding / encoding
    resp = httpx.Response(200, headers=headers, content=raw_bytes)
    assert resp.charset_encoding == expected_charset
    assert resp.encoding == expected_charset
    assert resp.text == expected_text

    # Streaming Sync iter_text & Async aiter_text parity
    chunks = [raw_bytes[:2], raw_bytes[2:]]
    r_sync = httpx.Response(200, headers=headers, stream=_ChunkedSyncStream(chunks))
    assert r_sync.charset_encoding == expected_charset
    assert "".join(r_sync.iter_text()) == expected_text

    r_async = httpx.Response(200, headers=headers, stream=_ChunkedAsyncStream(chunks))
    assert r_async.charset_encoding == expected_charset
    assert "".join([part async for part in r_async.aiter_text()]) == expected_text


def test_pr23e_absent_or_charsetless_duplicate_content_type_returns_none() -> None:
    r_none = httpx.Response(200, content=b"hello")
    assert r_none.charset_encoding is None
    assert r_none.encoding == "utf-8"

    r_dup_bare = httpx.Response(
        200,
        headers=[("Content-Type", "text/plain"), ("Content-Type", "text/html")],
        content=b"hello",
    )
    assert r_dup_bare.charset_encoding is None
    assert r_dup_bare.encoding == "utf-8"


# ---------------------------------------------------------------------------
# 2. Single-Quoted Charsets & Malicious / Empty Single-Quoted Guards
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "content_type,expected_charset,raw_bytes,expected_text",
    [
        (
            "text/plain; charset='iso-8859-1'",
            "iso-8859-1",
            b"caf\xe9",
            "café",
        ),
        (
            "text/plain; charset='UTF-8'",
            "utf-8",
            "café".encode("utf-8"),
            "café",
        ),
        (
            "text/plain; charset=' iso-8859-1 '",
            "iso-8859-1",
            b"caf\xe9",
            "café",
        ),
        (
            "text/plain; charset='\tWINDOWS-1252\t'",
            "windows-1252",
            b"\x80",
            "€",
        ),
    ],
    ids=[
        "single-quoted-iso-8859-1",
        "single-quoted-utf-8",
        "single-quoted-space-padded",
        "single-quoted-tab-padded",
    ],
)
@pytest.mark.anyio
async def test_pr23e_single_quoted_charset_unquoted_sync_and_async(
    content_type: str,
    expected_charset: str,
    raw_bytes: bytes,
    expected_text: str,
) -> None:
    headers = {"Content-Type": content_type}
    resp = httpx.Response(200, headers=headers, content=raw_bytes)
    assert resp.charset_encoding == expected_charset
    assert resp.encoding == expected_charset
    assert resp.text == expected_text

    # End-to-end Sync Client & AsyncClient parity
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers=headers, content=raw_bytes)

    with httpx.Client(transport=httpx.MockTransport(handler)) as sc:
        sr = sc.get("https://charset.test/item")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as ac:
        ar = await ac.get("https://charset.test/item")

    assert sr.charset_encoding == ar.charset_encoding == expected_charset
    assert sr.encoding == ar.encoding == expected_charset
    assert sr.text == ar.text == expected_text

    # Streaming Sync iter_text & Async aiter_text parity
    r_sync = httpx.Response(
        200, headers=headers, stream=_ChunkedSyncStream([raw_bytes])
    )
    assert "".join(r_sync.iter_text()) == expected_text

    r_async = httpx.Response(
        200, headers=headers, stream=_ChunkedAsyncStream([raw_bytes])
    )
    assert "".join([part async for part in r_async.aiter_text()]) == expected_text


@pytest.mark.parametrize(
    "content_type,expected_charset_encoding",
    [
        # Empty / OWS-only quoted charsets normalize to None
        ("text/plain; charset=''", None),
        ("text/plain; charset='   '", None),
        ("text/plain; charset='\t '", None),
        ('text/plain; charset=""', None),
        ('text/plain; charset="   "', None),
        # Embedded NUL / control chars inside single quotes rejected to None
        ("text/plain; charset='utf-8\x00'", None),
        ("text/plain; charset*=utf-8''%27utf-8%00%27", None),
        ("text/plain; charset='utf-8\n'", None),
        ("text/plain; charset='utf-8\x7f'", None),
        # Non-text / disallowed codecs inside single quotes stripped but blocked
        ("text/plain; charset='base64'", "base64"),
        ("text/plain; charset='hex'", "hex"),
        ("text/plain; charset='bz2'", "bz2"),
        ("text/plain; charset='idna'", "idna"),
        # Unmatched single quotes are rejected to None and fall back safely
        ("text/plain; charset='", None),
        ("text/plain; charset='iso-8859-1", None),
        ("text/plain; charset=iso-8859-1'", None),
        ("text/plain; charset='''", None),
    ],
    ids=[
        "empty-single-quotes",
        "spaces-single-quotes",
        "tab-space-single-quotes",
        "empty-double-quotes",
        "spaces-double-quotes",
        "single-quoted-nul",
        "rfc2231-single-quoted-nul",
        "single-quoted-lf",
        "single-quoted-del",
        "single-quoted-base64",
        "single-quoted-hex",
        "single-quoted-bz2",
        "single-quoted-idna",
        "lone-single-quote",
        "unclosed-leading-single-quote",
        "unopened-trailing-single-quote",
        "triple-single-quote",
    ],
)
@pytest.mark.anyio
async def test_pr23e_empty_malicious_and_unmatched_single_quoted_charsets(
    content_type: str,
    expected_charset_encoding: str | None,
) -> None:
    headers = {"Content-Type": content_type}
    resp = httpx.Response(200, headers=headers, content=b"hello")
    assert resp.charset_encoding == expected_charset_encoding
    assert resp.encoding == "utf-8"
    assert resp.text == "hello"

    # Explicit valid default_encoding is honored on fallback
    resp_latin = httpx.Response(
        200, headers=headers, content=b"caf\xe9", default_encoding="latin-1"
    )
    assert resp_latin.encoding == "latin-1"
    assert resp_latin.text == "café"

    # Streaming sync/async fallback parity
    r_sync = httpx.Response(200, headers=headers, stream=_ChunkedSyncStream([b"hello"]))
    assert "".join(r_sync.iter_text()) == "hello"

    r_async = httpx.Response(
        200, headers=headers, stream=_ChunkedAsyncStream([b"hello"])
    )
    assert "".join([part async for part in r_async.aiter_text()]) == "hello"
