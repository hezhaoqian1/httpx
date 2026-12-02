from __future__ import annotations

import tracemalloc
import typing

import pytest

import httpx
from httpx._decoders import _LINE_SPLIT_WINDOW, LineDecoder, _iter_splitlines


async def _aiter_chunks(chunks: typing.Iterable[bytes]) -> typing.AsyncIterator[bytes]:
    for chunk in chunks:
        yield chunk


@pytest.mark.anyio
async def test_pr57d_window_boundary_crlf_unicode_and_long_line_parity() -> None:
    w = _LINE_SPLIT_WINDOW
    cases: list[str] = [
        # Below and at exact window boundary (fast path)
        "",
        "short-no-newline",
        "x" * (w - 1) + "\r",
        "x" * (w - 2) + "\r\n",
        # CRLF split across window boundary (index w-1 == '\r', index w == '\n')
        "a" * (w - 1) + "\r\n" + "b" * 10,
        # CR + CR split across window boundary
        "a" * (w - 1) + "\r\r" + "b" * 10,
        # CR at boundary followed by non-LF char
        "a" * (w - 1) + "\rx\n",
        # Trailing CR at exact end of multi-window string
        "a" * w + "\r",
        "a" * (w - 1) + "\r\n" + "b" * (w - 1) + "\r",
        # Single giant line with zero newlines spanning >3 windows
        "z" * (w * 3 + 17),
        # All 11 Unicode line breaks placed around window boundaries
        (
            "p" * (w - 5)
            + "\n1\r2\r\n3\x0b4\x0c5\x1c6\x1d7\x1e8\x859\u2028A\u2029B"
            + "q" * w
            + "\r\nend"
        ),
    ]

    for sample in cases:
        expected = sample.splitlines()

        # 1. Direct _iter_splitlines & LineDecoder._iter_decode
        assert list(_iter_splitlines(sample)) == expected

        dec = LineDecoder()
        got_dec = list(dec._iter_decode(sample)) + dec.flush()
        assert got_dec == expected

        # 2. Buffered Sync & Async Response.iter_lines / aiter_lines
        r_buf_s = httpx.Response(200, text=sample)
        assert list(r_buf_s.iter_lines()) == expected

        r_buf_a = httpx.Response(200, text=sample)
        assert [line async for line in r_buf_a.aiter_lines()] == expected

        # 3. Streaming Sync & Async with a single multi-window chunk
        raw = sample.encode("utf-8")
        r_str_s = httpx.Response(200, stream=httpx.ByteStream(raw))
        assert list(r_str_s.iter_lines()) == expected

        r_str_a = httpx.Response(200, content=_aiter_chunks([raw]))
        assert [line async for line in r_str_a.aiter_lines()] == expected

    # Multi-chunk streaming where chunks themselves exceed _LINE_SPLIT_WINDOW
    c1 = ("L" * (w - 1) + "\r").encode("utf-8")
    c2 = ("\n" + "M" * w + "\r\nN").encode("utf-8")
    expected_multi = (c1 + c2).decode("utf-8").splitlines()
    r_ms = httpx.Response(200, content=iter([c1, c2]))
    assert list(r_ms.iter_lines()) == expected_multi
    r_ma = httpx.Response(200, content=_aiter_chunks([c1, c2]))
    assert [line async for line in r_ma.aiter_lines()] == expected_multi


@pytest.mark.anyio
async def test_pr57d_early_break_peak_and_close_mid_window() -> None:
    # Worst-case short uninterned lines (3 bytes/line -> >1.4M lines in 4.35 MB)
    payload = b"ab\n" * 1_450_000

    r_buf_s = httpx.Response(200, content=payload)
    _ = r_buf_s.text
    tracemalloc.start()
    try:
        first_s = next(r_buf_s.iter_lines())
        _, peak_s = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert first_s == "ab"
    assert peak_s < 1024 * 1024

    r_buf_a = httpx.Response(200, content=payload)
    _ = r_buf_a.text
    tracemalloc.start()
    try:
        first_a = await anext(r_buf_a.aiter_lines())
        _, peak_a = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert first_a == "ab"
    assert peak_a < 1024 * 1024

    # Closing a streaming Response mid-window still raises StreamClosed on resume
    multi_window_raw = b"line\n" * (_LINE_SPLIT_WINDOW // 2)
    r_close_s = httpx.Response(200, stream=httpx.ByteStream(multi_window_raw))
    it_s = r_close_s.iter_lines()
    assert next(it_s) == "line"
    r_close_s.close()
    with pytest.raises(httpx.StreamClosed):
        next(it_s)

    r_close_a = httpx.Response(200, content=_aiter_chunks([multi_window_raw]))
    it_a = r_close_a.aiter_lines()
    assert await anext(it_a) == "line"
    await r_close_a.aclose()
    with pytest.raises(httpx.StreamClosed):
        await anext(it_a)
