from __future__ import annotations

import typing

import pytest

import httpx
import httpx._decoders
from httpx._content import (
    AsyncIteratorByteStream,
    IteratorByteStream,
    encode_content,
)


def test_pr11_codes_phrase_and_get_reason_phrase_contracts() -> None:
    phrase_attr = "phrase"
    ok_int: int = httpx.codes.OK
    not_found_int: int = httpx.codes.NOT_FOUND
    assert ok_int == 200
    assert getattr(httpx.codes.OK, phrase_attr) == "OK"
    assert httpx.codes.get_reason_phrase(200) == "OK"
    assert httpx.codes.get_reason_phrase(999) == ""
    assert isinstance(httpx.codes.NOT_FOUND, int)
    assert not_found_int == 404
    assert getattr(httpx.codes.NOT_FOUND, phrase_attr) == "Not Found"


@pytest.mark.anyio
async def test_pr11_encode_content_bytestream_sync_over_async_branch_order() -> None:
    """ByteStream inherits Sync & Async; encode_content MUST preserve Sync priority."""
    bs = httpx.ByteStream(b"abc")
    assert isinstance(bs, httpx.SyncByteStream)
    assert isinstance(bs, httpx.AsyncByteStream)

    _headers, stream = encode_content(bs)
    assert isinstance(stream, httpx.SyncByteStream)
    assert b"".join(stream) == b"abc"

    req = httpx.Request("POST", "https://example.com", content=httpx.ByteStream(b"abc"))
    assert req.read() == b"abc"

    # Sync iterator -> IteratorByteStream
    _sync_headers, sync_stream = encode_content(iter([b"a", b"b"]))
    assert isinstance(sync_stream, IteratorByteStream)
    assert b"".join(sync_stream) == b"ab"

    # Async generator -> AsyncIteratorByteStream
    async def _async_gen() -> typing.AsyncIterator[bytes]:
        yield b"x"
        yield b"y"

    _async_headers, async_stream = encode_content(_async_gen())
    assert isinstance(async_stream, AsyncIteratorByteStream)
    assert b"".join([c async for c in async_stream]) == b"xy"


def test_pr11_optional_zstandard_decoder_module_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert hasattr(httpx._decoders, "zstandard")
    monkeypatch.setattr(httpx._decoders, "zstandard", None)
    with pytest.raises(ImportError, match=r"(?i)zst(?:d|andard)"):
        httpx._decoders.ZStandardDecoder()


def test_pr11_top_level_main_export_and_module_contract() -> None:
    assert "main" in dir(httpx)
    assert "main" in httpx.__all__
    assert callable(httpx.main)
    assert httpx.URL.__module__ == "httpx"
    assert httpx.Client.__module__ == "httpx"
    assert httpx.AsyncClient.__module__ == "httpx"
    assert httpx.Response.__module__ == "httpx"
