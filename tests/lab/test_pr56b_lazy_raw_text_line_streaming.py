from __future__ import annotations

import tracemalloc
import typing

import pytest

import httpx
from httpx._decoders import LineDecoder, TextChunker


async def _aiter_chunks(chunks: typing.Iterable[bytes]) -> typing.AsyncIterator[bytes]:
    for chunk in chunks:
        yield chunk


@pytest.mark.anyio
async def test_pr56b_iter_raw_lazy_memory_and_parity() -> None:
    payload = b"ABCD" * (1024 * 1024)  # 4 MiB single wire chunk

    tracemalloc.start()
    try:
        r_sync = httpx.Response(200, stream=httpx.ByteStream(payload))
        first_sync = next(r_sync.iter_raw(chunk_size=4))
        _, peak_sync = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert first_sync == b"ABCD"
    assert peak_sync < 1024 * 1024

    tracemalloc.start()
    try:
        r_async = httpx.Response(200, content=_aiter_chunks([payload]))
        first_async = await anext(r_async.aiter_raw(chunk_size=4))
        await r_async.aclose()
        _, peak_async = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert first_async == b"ABCD"
    assert peak_async < 1024 * 1024

    # Full consumption parity across unaligned chunks
    r_full_s = httpx.Response(200, content=iter([b"ab", b"cdefg", b"hi"]))
    assert list(r_full_s.iter_raw(chunk_size=3)) == [b"abc", b"def", b"ghi"]
    r_full_a = httpx.Response(200, content=_aiter_chunks([b"ab", b"cdefg", b"hi"]))
    assert [c async for c in r_full_a.aiter_raw(chunk_size=3)] == [
        b"abc",
        b"def",
        b"ghi",
    ]


@pytest.mark.anyio
async def test_pr56b_iter_text_lazy_memory_and_flush_parity() -> None:
    payload = b"ABCD" * (1024 * 1024)  # 4 MiB ASCII chunk

    tracemalloc.start()
    try:
        r_sync = httpx.Response(200, stream=httpx.ByteStream(payload))
        first_sync = next(r_sync.iter_text(chunk_size=4))
        _, peak_sync = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert first_sync == "ABCD"
    assert peak_sync < 5 * 1024 * 1024

    tracemalloc.start()
    try:
        r_async = httpx.Response(200, content=_aiter_chunks([payload]))
        first_async = await anext(r_async.aiter_text(chunk_size=4))
        await r_async.aclose()
        _, peak_async = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert first_async == "ABCD"
    assert peak_async < 5 * 1024 * 1024

    # Incomplete trailing UTF-8 sequence exercises TextDecoder.flush() -> chunker
    r_trunc_s = httpx.Response(200, content=iter([b"ab", b"\xe2\x82"]))
    assert list(r_trunc_s.iter_text(chunk_size=3)) == ["ab\ufffd"]
    r_trunc_a = httpx.Response(200, content=_aiter_chunks([b"ab", b"\xe2\x82"]))
    assert [c async for c in r_trunc_a.aiter_text(chunk_size=3)] == ["ab\ufffd"]
    r_rem_a = httpx.Response(200, content=_aiter_chunks([b"abc", b"de"]))
    assert [c async for c in r_rem_a.aiter_text(chunk_size=3)] == ["abc", "de"]


@pytest.mark.anyio
async def test_pr56b_iter_lines_lazy_memory_buffered_and_streaming() -> None:
    line_payload = b"hello-world-line\n" * 250_000  # 4.25 MiB, 250k lines

    # 1. Buffered Sync & Async (pre-decoded text so we measure only line-splitting peak)
    r_buf_s = httpx.Response(200, content=line_payload)
    _ = r_buf_s.text
    tracemalloc.start()
    try:
        first_buf_s = next(r_buf_s.iter_lines())
        _, peak_buf_s = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert first_buf_s == "hello-world-line"
    assert peak_buf_s < 1024 * 1024

    r_buf_a = httpx.Response(200, content=line_payload)
    _ = r_buf_a.text
    tracemalloc.start()
    try:
        first_buf_a = await anext(r_buf_a.aiter_lines())
        _, peak_buf_a = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert first_buf_a == "hello-world-line"
    assert peak_buf_a < 1024 * 1024

    # 2. Streaming Sync & Async
    tracemalloc.start()
    try:
        r_str_s = httpx.Response(200, stream=httpx.ByteStream(line_payload))
        first_str_s = next(r_str_s.iter_lines())
        _, peak_str_s = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert first_str_s == "hello-world-line"
    assert peak_str_s < 5 * 1024 * 1024

    tracemalloc.start()
    try:
        r_str_a = httpx.Response(200, content=_aiter_chunks([line_payload]))
        first_str_a = await anext(r_str_a.aiter_lines())
        await r_str_a.aclose()
        _, peak_str_a = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert first_str_a == "hello-world-line"
    assert peak_str_a < 5 * 1024 * 1024

    # Full streaming Sync & Async iter_lines parity including trailing unflushed line
    r_lines_s = httpx.Response(200, content=iter([b"one\ntwo", b"\nthree"]))
    assert list(r_lines_s.iter_lines()) == ["one", "two", "three"]
    r_lines_a = httpx.Response(200, content=_aiter_chunks([b"one\ntwo", b"\nthree"]))
    assert [line async for line in r_lines_a.aiter_lines()] == ["one", "two", "three"]


def test_pr56b_text_chunker_and_line_decoder_iter_contracts() -> None:
    # TextChunker._iter_decode across all buffering & exact-multiple transitions
    tc_none = TextChunker(chunk_size=None)
    assert list(tc_none._iter_decode("")) == []
    assert list(tc_none._iter_decode("abc")) == ["abc"]
    assert tc_none.flush() == []

    tc = TextChunker(chunk_size=4)
    assert list(tc._iter_decode("")) == []
    assert list(tc._iter_decode("ab")) == []
    assert list(tc._iter_decode("c")) == []
    assert list(tc._iter_decode("d")) == ["abcd"]
    assert list(tc._iter_decode("efgh")) == ["efgh"]
    assert list(tc._iter_decode("ijklmnopqr")) == ["ijkl", "mnop"]
    assert list(tc._iter_decode("stuvwx")) == ["qrst", "uvwx"]
    assert list(tc._iter_decode("123")) == []
    assert list(tc._iter_decode("456789")) == ["1234", "5678"]
    assert tc.flush() == ["9"]
    assert list(tc._iter_decode("abcdefgh")) == ["abcd", "efgh"]
    assert tc.flush() == []

    # LineDecoder._iter_decode exhaustive parity vs str.splitlines()
    samples = [
        "",
        "no-newline",
        "\n",
        "\r",
        "\r\n",
        "\r\r\n\n\r",
        "a\nb\nc",
        "a\r\nb\r\n",
        "a\r\rb\rc\r",
        "a\r\n\rb\n\rc\r\r\n",
        "a\x0bb\x0cc\x1cd\x1de\x1ef\x85g\u2028h\u2029i",
        "multi\r\nline\u2028unicode\u2029end\r",
    ]
    for sample in samples:
        expected = sample.splitlines()
        # Full buffered _iter_splitlines check via Response.iter_lines()
        assert list(httpx.Response(200, text=sample).iter_lines()) == expected

        # Split at every step size 1..5 plus empty chunks interspersed
        for step in (1, 2, 3, 5):
            dec = LineDecoder()
            got: list[str] = []
            for i in range(0, len(sample), step):
                got.extend(dec._iter_decode(""))
                got.extend(dec._iter_decode(sample[i : i + step]))
            got.extend(dec.flush())
            assert got == expected, (sample, step, got, expected)

    # Multi-part buffered prefix (>1 chunk) flushed by both break & trailing_cr
    dec_multi = LineDecoder()
    assert list(dec_multi._iter_decode("ab")) == []
    assert list(dec_multi._iter_decode("cd")) == []
    assert list(dec_multi._iter_decode("ef\ngh")) == ["abcdef"]
    assert list(dec_multi._iter_decode("ij")) == []
    assert list(dec_multi._iter_decode("\r")) == []
    assert list(dec_multi._iter_decode("\nkl")) == ["ghij"]
    assert dec_multi.flush() == ["kl"]

    # Direct LineDecoder.decode() backward compatibility preserved
    dec_compat = LineDecoder()
    assert dec_compat.decode("a\r") == []
    assert dec_compat.decode("\nb\n") == ["a", "b"]
    assert dec_compat.flush() == []
