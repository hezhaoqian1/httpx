from __future__ import annotations

import codecs
import encodings
import encodings.aliases
import pkgutil
import typing

import pytest

import httpx
import httpx._decoders as decoders_mod
import httpx._models as models_mod
from httpx._decoders import TextDecoder


class _TrackedEmptySyncStream(httpx.SyncByteStream):
    def __init__(self) -> None:
        self.iterated = False

    def __iter__(self) -> typing.Iterator[bytes]:
        self.iterated = True
        return iter(())


class _TrackedEmptyAsyncStream(httpx.AsyncByteStream):
    def __init__(self) -> None:
        self.iterated = False

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        self.iterated = True
        if False:  # pragma: no cover
            yield b""


class _ChunksSyncStream(httpx.SyncByteStream):
    def __init__(self, chunks: tuple[bytes, ...]) -> None:
        self._chunks = chunks

    def __iter__(self) -> typing.Iterator[bytes]:
        yield from self._chunks


class _ChunksAsyncStream(httpx.AsyncByteStream):
    def __init__(self, chunks: tuple[bytes, ...]) -> None:
        self._chunks = chunks

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk


@pytest.mark.anyio
async def test_pr36f_text_decoder_rejects_disallowed_transform_codecs_eagerly() -> None:
    # Single source of truth shared between _decoders and _models
    assert (
        models_mod.__dict__["_DISALLOWED_TEXT_ENCODINGS"]
        is decoders_mod._DISALLOWED_TEXT_ENCODINGS
    )
    assert decoders_mod._DISALLOWED_TEXT_ENCODINGS == frozenset(
        {"idna", "punycode", "undefined"}
    )

    variants = (
        "idna",
        "IDNA",
        "Idna",
        "punycode",
        "PUNYCODE",
        "Punycode",
        "undefined",
        "UNDEFINED",
        "Undefined",
    )
    for enc in variants:
        with pytest.raises(LookupError, match="unknown text encoding"):
            TextDecoder(enc)

        # Explicitly set r.encoding must raise LookupError (never corrupt punycode
        # into U+35C1.. or raise late UnicodeError)
        r = httpx.Response(200, content=b"hello")
        r.encoding = enc
        with pytest.raises(LookupError):
            _ = r.text
        with pytest.raises(LookupError):
            list(r.iter_text())
        with pytest.raises(LookupError):
            list(r.iter_text(chunk_size=2))
        with pytest.raises(LookupError):
            _ = [c async for c in r.aiter_text()]
        with pytest.raises(LookupError):
            _ = [c async for c in r.aiter_text(chunk_size=2)]
        with pytest.raises(LookupError):
            list(r.iter_lines())
        with pytest.raises(LookupError):
            _ = [line async for line in r.aiter_lines()]


@pytest.mark.anyio
async def test_pr36f_empty_body_parity_across_text_iter_and_aiter() -> None:
    bad_encodings = ("bogus", "hex", "idna", "punycode", "undefined")
    for enc in bad_encodings:
        # 1. Buffered empty body with default_encoding=enc
        r_buf = httpx.Response(200, content=b"", default_encoding=enc)
        with pytest.raises(LookupError):
            _ = r_buf.text
        for chunk_size in (None, 4):
            with pytest.raises(LookupError):
                list(r_buf.iter_text(chunk_size=chunk_size))
            with pytest.raises(LookupError):
                _ = [c async for c in r_buf.aiter_text(chunk_size=chunk_size)]
        with pytest.raises(LookupError):
            list(r_buf.iter_lines())
        with pytest.raises(LookupError):
            _ = [line async for line in r_buf.aiter_lines()]

        # 2. Streaming empty body with ByteStream(b"") and custom streams
        r_bs = httpx.Response(200, stream=httpx.ByteStream(b""), default_encoding=enc)
        for chunk_size in (None, 4):
            with pytest.raises(LookupError):
                list(r_bs.iter_text(chunk_size=chunk_size))
            with pytest.raises(LookupError):
                _ = [c async for c in r_bs.aiter_text(chunk_size=chunk_size)]

        sync_empty = _TrackedEmptySyncStream()
        r_sync = httpx.Response(200, stream=sync_empty, default_encoding=enc)
        with pytest.raises(LookupError):
            list(r_sync.iter_text())
        assert sync_empty.iterated is False

        async_empty = _TrackedEmptyAsyncStream()
        r_async = httpx.Response(200, stream=async_empty, default_encoding=enc)
        with pytest.raises(LookupError):
            _ = [c async for c in r_async.aiter_text()]
        assert async_empty.iterated is False

    # 3. Wire-delivered invalid Content-Type charset on empty body falls back safely
    for enc in bad_encodings:
        headers = {"Content-Type": f"text/plain; charset={enc}"}
        r_wire = httpx.Response(200, headers=headers, content=b"")
        assert r_wire.encoding == "utf-8"
        assert r_wire.text == ""
        for chunk_size in (None, 4):
            assert list(r_wire.iter_text(chunk_size=chunk_size)) == []
            assert [c async for c in r_wire.aiter_text(chunk_size=chunk_size)] == []

        sync_wire_stream = _TrackedEmptySyncStream()
        r_wire_s = httpx.Response(200, headers=headers, stream=sync_wire_stream)
        assert list(r_wire_s.iter_text()) == []
        assert sync_wire_stream.iterated is True

        async_wire_stream = _TrackedEmptyAsyncStream()
        r_wire_a = httpx.Response(200, headers=headers, stream=async_wire_stream)
        assert [c async for c in r_wire_a.aiter_text()] == []
        assert async_wire_stream.iterated is True

    # 4. Valid non-fast text codecs on empty body return "" / [] and cache _text
    for valid_enc in ("utf-8", "shift_jis", "utf-8-sig", "utf-16", "utf-32"):
        r_ok = httpx.Response(200, content=b"", default_encoding=valid_enc)
        assert list(r_ok.iter_text()) == []
        assert [c async for c in r_ok.aiter_text()] == []
        assert r_ok.text == ""
        assert hasattr(r_ok, "_text")
        assert list(r_ok.iter_text(chunk_size=4)) == []
        assert [c async for c in r_ok.aiter_text(chunk_size=4)] == []


@pytest.mark.anyio
async def test_pr36f_differential_all_stdlib_codecs_text_iter_aiter_parity() -> None:
    candidate_names: set[str] = {
        mod.name
        for mod in pkgutil.iter_modules(encodings.__path__)
        if mod.name not in ("aliases", "__init__")
    }
    candidate_names.update(encodings.aliases.aliases.keys())
    candidate_names.update(encodings.aliases.aliases.values())

    allowed_codecs: set[str] = set()
    disallowed_codecs: set[str] = set()
    for name in sorted(candidate_names):
        try:
            info = codecs.lookup(name)
        except LookupError:  # pragma: no cover
            continue
        if (
            not getattr(info, "_is_text_encoding", True)
            or info.name in decoders_mod._DISALLOWED_TEXT_ENCODINGS
            or info.incrementaldecoder is None
        ):
            disallowed_codecs.add(info.name)
        else:
            allowed_codecs.add(info.name)

    assert {"idna", "punycode", "undefined"}.issubset(disallowed_codecs)
    assert len(allowed_codecs) >= 90

    for bad_codec in sorted(disallowed_codecs):
        with pytest.raises(LookupError):
            TextDecoder(bad_codec)
        for payload in (b"", b"hello"):
            r_bad = httpx.Response(200, content=payload, default_encoding=bad_codec)
            with pytest.raises(LookupError):
                _ = r_bad.text
            with pytest.raises(LookupError):
                list(r_bad.iter_text())
            with pytest.raises(LookupError):
                _ = [c async for c in r_bad.aiter_text()]

    for ok_codec in sorted(allowed_codecs):
        for payload in (b"", b"hello"):
            r_buf = httpx.Response(200, content=payload, default_encoding=ok_codec)
            text_val = r_buf.text
            iter_all = "".join(r_buf.iter_text())
            iter_chunked = "".join(r_buf.iter_text(chunk_size=2))
            aiter_all = "".join([c async for c in r_buf.aiter_text()])
            aiter_chunked = "".join([c async for c in r_buf.aiter_text(chunk_size=2)])
            assert iter_all == text_val, ok_codec
            assert iter_chunked == text_val, ok_codec
            assert aiter_all == text_val, ok_codec
            assert aiter_chunked == text_val, ok_codec

    # Verify streaming vs buffered parity on representative codecs incl. BOM-less UTF
    for ok_codec, chunks in (
        ("utf-8", (b"hel", b"lo")),
        ("utf-8-sig", (b"\xef\xbb", b"\xbfhi")),
        ("utf-16", (b"a\x00", b"b\x00")),
        ("utf-32", (b"x\x00\x00", b"\x00")),
        (
            "shift_jis",
            (
                "\u65e5\u672c".encode("shift_jis")[:2],
                "\u65e5\u672c".encode("shift_jis")[2:],
            ),
        ),
    ):
        raw = b"".join(chunks)
        r_buf = httpx.Response(200, content=raw, default_encoding=ok_codec)
        r_s = httpx.Response(
            200, stream=_ChunksSyncStream(chunks), default_encoding=ok_codec
        )
        r_a = httpx.Response(
            200, stream=_ChunksAsyncStream(chunks), default_encoding=ok_codec
        )
        assert "".join(r_s.iter_text(chunk_size=2)) == r_buf.text
        assert "".join([c async for c in r_a.aiter_text(chunk_size=2)]) == r_buf.text


@pytest.mark.anyio
async def test_pr36f_callable_default_encoding_empty_body_parity() -> None:
    for detected in ("utf-8", "idna", None):
        r = httpx.Response(
            200,
            content=b"",
            default_encoding=lambda _data, enc=detected: enc,  # type: ignore[misc]
        )
        assert r.text == ""
        assert list(r.iter_text()) == []
        assert [c async for c in r.aiter_text()] == []
        assert r.encoding == "utf-8"
