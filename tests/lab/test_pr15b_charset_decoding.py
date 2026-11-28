from __future__ import annotations

import typing

import pytest

import httpx


class _TrackedSyncStream(httpx.SyncByteStream):
    def __init__(self, chunks: typing.Sequence[bytes]) -> None:
        self._chunks = chunks
        self.closed = False

    def __iter__(self) -> typing.Iterator[bytes]:
        yield from self._chunks

    def close(self) -> None:
        self.closed = True


class _TrackedAsyncStream(httpx.AsyncByteStream):
    def __init__(self, chunks: typing.Sequence[bytes]) -> None:
        self._chunks = chunks
        self.closed = False

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk

    async def aclose(self) -> None:
        self.closed = True


_BAD_CHARSET_HEADERS: tuple[str, ...] = (
    # Wire-deliverable RFC 2231 embedded NUL in parameter charset & value
    "text/plain; charset*=utf-8%00''abc",
    "text/plain; charset*=utf-8''utf-8%00",
    "text/plain; charset*0*=utf-8%00''utf; charset*1=-8",
    # Non-text stdlib transform codecs
    "text/plain; charset=hex",
    "text/plain; charset=base64",
    "text/plain; charset=bz2",
    "text/plain; charset=zlib",
    "text/plain; charset=zip",
    "text/plain; charset=quopri",
    "text/plain; charset=uu",
    "text/plain; charset=rot_13",
    # Non-HTTP / incompatible text codecs
    "text/plain; charset=idna",
    "text/plain; charset=punycode",
    "text/plain; charset=undefined",
)


def test_pr15b_d3_sync_wire_rfc2231_nul_and_non_text_codecs_fallback_and_close() -> (
    None
):
    for ct in _BAD_CHARSET_HEADERS:
        # Eager .text & .encoding fall back safely to utf-8 (or explicit default)
        resp = httpx.Response(
            200, headers={"Content-Type": ct}, content=b"hello\nworld"
        )
        assert resp.encoding == "utf-8", ct
        assert resp.text == "hello\nworld", ct

        # Explicit valid string default_encoding is honored when charset is rejected
        resp_latin = httpx.Response(
            200,
            headers={"Content-Type": ct},
            content=b"caf\xe9",
            default_encoding="latin-1",
        )
        assert resp_latin.encoding == "latin-1", ct
        assert resp_latin.text == "café", ct

        # Streaming iter_text & iter_lines succeed and close stream cleanly
        st_text = _TrackedSyncStream([b"hello", b" world"])
        r_text = httpx.Response(200, headers={"Content-Type": ct}, stream=st_text)
        assert "".join(r_text.iter_text()) == "hello world", ct
        assert st_text.closed is True, ct

        st_lines = _TrackedSyncStream([b"a\n", b"b"])
        r_lines = httpx.Response(200, headers={"Content-Type": ct}, stream=st_lines)
        assert list(r_lines.iter_lines()) == ["a", "b"], ct
        assert st_lines.closed is True, ct

        # Empty-body streaming iter_lines does not crash or leak stream
        st_empty = _TrackedSyncStream([])
        r_empty = httpx.Response(200, headers={"Content-Type": ct}, stream=st_empty)
        assert list(r_empty.iter_lines()) == [], ct
        assert st_empty.closed is True, ct

    # Direct NUL charset in _parse_content_type_charset returns None cleanly
    r_nul = httpx.Response(
        200,
        headers={"Content-Type": "text/plain; charset*=utf-8%00''abc"},
        content=b"ok",
    )
    assert r_nul.charset_encoding is None
    assert r_nul.encoding == "utf-8"


@pytest.mark.anyio
async def test_pr15b_d3_async_wire_rfc2231_nul_and_non_text_codecs_parity() -> None:
    for ct in _BAD_CHARSET_HEADERS:
        st_text = _TrackedAsyncStream([b"hello", b" async"])
        r_text = httpx.Response(200, headers={"Content-Type": ct}, stream=st_text)
        assert "".join([p async for p in r_text.aiter_text()]) == "hello async", ct
        assert st_text.closed is True, ct

        st_lines = _TrackedAsyncStream([b"x\n", b"y"])
        r_lines = httpx.Response(200, headers={"Content-Type": ct}, stream=st_lines)
        assert [line async for line in r_lines.aiter_lines()] == ["x", "y"], ct
        assert st_lines.closed is True, ct

        st_empty = _TrackedAsyncStream([])
        r_empty = httpx.Response(200, headers={"Content-Type": ct}, stream=st_empty)
        assert [line async for line in r_empty.aiter_lines()] == [], ct
        assert st_empty.closed is True, ct


def test_pr15b_d3_callable_default_encoding_validated_and_valid_preserved() -> None:
    def _make_detector(enc: str) -> typing.Callable[[bytes], str]:
        return lambda _data: enc

    # Unknown, non-text, disallowed, NUL, and empty callable outputs fall back to utf-8
    for detected in ("EUC-TW", "hex", "bz2", "idna", "utf-8\x00", ""):
        resp = httpx.Response(
            200,
            content=b"hello",
            default_encoding=_make_detector(detected),
        )
        assert resp.encoding == "utf-8", detected
        assert resp.text == "hello", detected

    # Valid detected text encoding is preserved
    resp_valid = httpx.Response(
        200,
        content=b"caf\xe9",
        default_encoding=_make_detector("latin-1"),
    )
    assert resp_valid.encoding == "latin-1"
    assert resp_valid.text == "café"
