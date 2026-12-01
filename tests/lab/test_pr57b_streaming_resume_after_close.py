from __future__ import annotations

import gzip
import typing

import pytest

import httpx


async def _aiter_chunks(chunks: typing.Iterable[bytes]) -> typing.AsyncIterator[bytes]:
    for chunk in chunks:
        yield chunk


def test_pr57b_sync_streaming_iterators_raise_stream_closed_after_close() -> None:
    # 1. Multi-chunk iter_raw (unchunked & chunked), iter_bytes (fast & chunked),
    #    iter_text (unchunked & chunked), iter_lines
    r_raw = httpx.Response(200, content=iter([b"c1", b"c2", b"c3"]))
    it_raw = r_raw.iter_raw()
    assert next(it_raw) == b"c1"
    r_raw.close()
    with pytest.raises(httpx.StreamClosed):
        next(it_raw)

    r_raw_c = httpx.Response(200, content=iter([b"aabb", b"ccdd"]))
    it_raw_c = r_raw_c.iter_raw(chunk_size=2)
    assert next(it_raw_c) == b"aa"
    r_raw_c.close()
    with pytest.raises(httpx.StreamClosed):
        next(it_raw_c)

    r_bytes = httpx.Response(200, content=iter([b"c1", b"c2"]))
    it_bytes = r_bytes.iter_bytes()
    assert next(it_bytes) == b"c1"
    r_bytes.close()
    with pytest.raises(httpx.StreamClosed):
        next(it_bytes)

    r_bytes_c = httpx.Response(200, content=iter([b"aabb", b"ccdd"]))
    it_bytes_c = r_bytes_c.iter_bytes(chunk_size=2)
    assert next(it_bytes_c) == b"aa"
    r_bytes_c.close()
    with pytest.raises(httpx.StreamClosed):
        next(it_bytes_c)

    r_text = httpx.Response(200, content=iter([b"hello", b"world"]))
    it_text = r_text.iter_text()
    assert next(it_text) == "hello"
    r_text.close()
    with pytest.raises(httpx.StreamClosed):
        next(it_text)

    r_text_c = httpx.Response(200, content=iter([b"aabb", b"ccdd"]))
    it_text_c = r_text_c.iter_text(chunk_size=2)
    assert next(it_text_c) == "aa"
    r_text_c.close()
    with pytest.raises(httpx.StreamClosed):
        next(it_text_c)

    r_lines = httpx.Response(200, content=iter([b"line1\nline2\n", b"line3\n"]))
    it_lines = r_lines.iter_lines()
    assert next(it_lines) == "line1"
    r_lines.close()
    with pytest.raises(httpx.StreamClosed):
        next(it_lines)

    # 2. Compressed gzip stream raises StreamClosed (NOT misleading DecodingError)
    gz_big = gzip.compress(b"A" * 200_000)
    r_gz = httpx.Response(
        200,
        headers={"Content-Encoding": "gzip"},
        content=iter([gz_big[: len(gz_big) // 2], gz_big[len(gz_big) // 2 :]]),
    )
    it_gz = r_gz.iter_bytes()
    assert len(next(it_gz)) > 0
    r_gz.close()
    with pytest.raises(httpx.StreamClosed):
        list(it_gz)

    # Single-chunk compressed gzip with explicit chunk_size also raises StreamClosed
    r_gz_c = httpx.Response(
        200,
        headers={"Content-Encoding": "gzip"},
        content=iter([gz_big]),
    )
    it_gz_c = r_gz_c.iter_bytes(chunk_size=65_536)
    assert len(next(it_gz_c)) == 65_536
    r_gz_c.close()
    with pytest.raises(httpx.StreamClosed):
        next(it_gz_c)

    # 3. Custom non-streaming ContentDecoder also raises StreamClosed on resume
    class _PassthroughDecoder(httpx._decoders.ContentDecoder):
        def decode(self, data: bytes) -> bytes:
            return data

        def flush(self) -> bytes:
            return b""

    class _CustomResp(httpx.Response):
        def _get_content_decoder(self) -> httpx._decoders.ContentDecoder:
            return _PassthroughDecoder()

    assert list(_CustomResp(200, content=iter([b"ok"])).iter_bytes()) == [b"ok"]
    assert list(
        httpx.Response(200, content=iter([b"abcd"])).iter_text(chunk_size=2)
    ) == ["ab", "cd"]

    r_cust = _CustomResp(200, content=iter([b"aabb", b"ccdd"]))
    it_cust = r_cust.iter_bytes()
    assert next(it_cust) == b"aabb"
    r_cust.close()
    with pytest.raises(httpx.StreamClosed):
        next(it_cust)

    r_cust_c = _CustomResp(200, content=iter([b"aabb", b"ccdd"]))
    it_cust_c = r_cust_c.iter_bytes(chunk_size=2)
    assert next(it_cust_c) == b"aa"
    r_cust_c.close()
    with pytest.raises(httpx.StreamClosed):
        next(it_cust_c)


@pytest.mark.anyio
async def test_pr57b_async_streaming_iterators_raise_stream_closed() -> None:
    r_raw = httpx.Response(200, content=_aiter_chunks([b"c1", b"c2", b"c3"]))
    it_raw = r_raw.aiter_raw()
    assert await anext(it_raw) == b"c1"
    await r_raw.aclose()
    with pytest.raises(httpx.StreamClosed):
        await anext(it_raw)

    r_raw_c = httpx.Response(200, content=_aiter_chunks([b"aabb", b"ccdd"]))
    it_raw_c = r_raw_c.aiter_raw(chunk_size=2)
    assert await anext(it_raw_c) == b"aa"
    await r_raw_c.aclose()
    with pytest.raises(httpx.StreamClosed):
        await anext(it_raw_c)

    r_bytes = httpx.Response(200, content=_aiter_chunks([b"c1", b"c2"]))
    it_bytes = r_bytes.aiter_bytes()
    assert await anext(it_bytes) == b"c1"
    await r_bytes.aclose()
    with pytest.raises(httpx.StreamClosed):
        await anext(it_bytes)

    r_bytes_c = httpx.Response(200, content=_aiter_chunks([b"aabb", b"ccdd"]))
    it_bytes_c = r_bytes_c.aiter_bytes(chunk_size=2)
    assert await anext(it_bytes_c) == b"aa"
    await r_bytes_c.aclose()
    with pytest.raises(httpx.StreamClosed):
        await anext(it_bytes_c)

    r_text = httpx.Response(200, content=_aiter_chunks([b"hello", b"world"]))
    it_text = r_text.aiter_text()
    assert await anext(it_text) == "hello"
    await r_text.aclose()
    with pytest.raises(httpx.StreamClosed):
        await anext(it_text)

    r_text_c = httpx.Response(200, content=_aiter_chunks([b"aabb", b"ccdd"]))
    it_text_c = r_text_c.aiter_text(chunk_size=2)
    assert await anext(it_text_c) == "aa"
    await r_text_c.aclose()
    with pytest.raises(httpx.StreamClosed):
        await anext(it_text_c)

    r_lines = httpx.Response(
        200, content=_aiter_chunks([b"line1\nline2\n", b"line3\n"])
    )
    it_lines = r_lines.aiter_lines()
    assert await anext(it_lines) == "line1"
    await r_lines.aclose()
    with pytest.raises(httpx.StreamClosed):
        await anext(it_lines)

    gz_big = gzip.compress(b"A" * 200_000)
    r_gz = httpx.Response(
        200,
        headers={"Content-Encoding": "gzip"},
        content=_aiter_chunks([gz_big[: len(gz_big) // 2], gz_big[len(gz_big) // 2 :]]),
    )
    it_gz = r_gz.aiter_bytes()
    assert len(await anext(it_gz)) > 0
    await r_gz.aclose()
    with pytest.raises(httpx.StreamClosed):
        [c async for c in it_gz]

    r_gz_c = httpx.Response(
        200,
        headers={"Content-Encoding": "gzip"},
        content=_aiter_chunks([gz_big]),
    )
    it_gz_c = r_gz_c.aiter_bytes(chunk_size=65_536)
    assert len(await anext(it_gz_c)) == 65_536
    await r_gz_c.aclose()
    with pytest.raises(httpx.StreamClosed):
        await anext(it_gz_c)

    class _PassthroughDecoder(httpx._decoders.ContentDecoder):
        def decode(self, data: bytes) -> bytes:
            return data

        def flush(self) -> bytes:
            return b""

    class _CustomResp(httpx.Response):
        def _get_content_decoder(self) -> httpx._decoders.ContentDecoder:
            return _PassthroughDecoder()

    assert [
        c async for c in _CustomResp(200, content=_aiter_chunks([b"ok"])).aiter_bytes()
    ] == [b"ok"]

    r_cust = _CustomResp(200, content=_aiter_chunks([b"aabb", b"ccdd"]))
    it_cust = r_cust.aiter_bytes()
    assert await anext(it_cust) == b"aabb"
    await r_cust.aclose()
    with pytest.raises(httpx.StreamClosed):
        await anext(it_cust)

    r_cust_c = _CustomResp(200, content=_aiter_chunks([b"aabb", b"ccdd"]))
    it_cust_c = r_cust_c.aiter_bytes(chunk_size=2)
    assert await anext(it_cust_c) == b"aa"
    await r_cust_c.aclose()
    with pytest.raises(httpx.StreamClosed):
        await anext(it_cust_c)

    # Normal exhaustion without external aclose() still completes cleanly.
    r_ok = httpx.Response(200, content=_aiter_chunks([b"line1\n", b"line2\n"]))
    assert [line async for line in r_ok.aiter_lines()] == ["line1", "line2"]
    assert r_ok.is_closed is True
