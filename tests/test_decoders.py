from __future__ import annotations

import io
import tracemalloc
import typing
import zlib

import chardet
import pytest
import zstandard as zstd

import httpx
from httpx._decoders import ByteChunker, LineDecoder, TextChunker


def test_deflate():
    """
    Deflate encoding may use either 'zlib' or 'deflate' in the wild.

    https://stackoverflow.com/questions/1838699/how-can-i-decompress-a-gzip-stream-with-zlib#answer-22311297
    """
    body = b"test 123"
    compressor = zlib.compressobj(9, zlib.DEFLATED, -zlib.MAX_WBITS)
    compressed_body = compressor.compress(body) + compressor.flush()

    headers = [(b"Content-Encoding", b"deflate")]
    response = httpx.Response(
        200,
        headers=headers,
        content=compressed_body,
    )
    assert response.content == body


def test_zlib():
    """
    Deflate encoding may use either 'zlib' or 'deflate' in the wild.

    https://stackoverflow.com/questions/1838699/how-can-i-decompress-a-gzip-stream-with-zlib#answer-22311297
    """
    body = b"test 123"
    compressed_body = zlib.compress(body)

    headers = [(b"Content-Encoding", b"deflate")]
    response = httpx.Response(
        200,
        headers=headers,
        content=compressed_body,
    )
    assert response.content == body


def test_gzip():
    body = b"test 123"
    compressor = zlib.compressobj(9, zlib.DEFLATED, zlib.MAX_WBITS | 16)
    compressed_body = compressor.compress(body) + compressor.flush()

    headers = [(b"Content-Encoding", b"gzip")]
    response = httpx.Response(
        200,
        headers=headers,
        content=compressed_body,
    )
    assert response.content == body


def test_brotli():
    body = b"test 123"
    compressed_body = b"\x8b\x03\x80test 123\x03"

    headers = [(b"Content-Encoding", b"br")]
    response = httpx.Response(
        200,
        headers=headers,
        content=compressed_body,
    )
    assert response.content == body


def test_zstd():
    body = b"test 123"
    compressed_body = zstd.compress(body)

    headers = [(b"Content-Encoding", b"zstd")]
    response = httpx.Response(
        200,
        headers=headers,
        content=compressed_body,
    )
    assert response.content == body


def test_zstd_decoding_error():
    compressed_body = "this_is_not_zstd_compressed_data"

    headers = [(b"Content-Encoding", b"zstd")]
    with pytest.raises(httpx.DecodingError):
        httpx.Response(
            200,
            headers=headers,
            content=compressed_body,
        )


def test_zstd_empty():
    headers = [(b"Content-Encoding", b"zstd")]
    response = httpx.Response(200, headers=headers, content=b"")
    assert response.content == b""


def test_zstd_truncated():
    body = b"test 123"
    compressed_body = zstd.compress(body)

    headers = [(b"Content-Encoding", b"zstd")]
    with pytest.raises(httpx.DecodingError):
        httpx.Response(
            200,
            headers=headers,
            content=compressed_body[1:3],
        )


def test_zstd_multiframe():
    # test inspired by urllib3 test suite
    data = (
        # Zstandard frame
        zstd.compress(b"foo")
        # skippable frame (must be ignored)
        + bytes.fromhex(
            "50 2A 4D 18"  # Magic_Number (little-endian)
            "07 00 00 00"  # Frame_Size (little-endian)
            "00 00 00 00 00 00 00"  # User_Data
        )
        # Zstandard frame
        + zstd.compress(b"bar")
    )
    compressed_body = io.BytesIO(data)

    headers = [(b"Content-Encoding", b"zstd")]
    response = httpx.Response(200, headers=headers, content=compressed_body)
    response.read()
    assert response.content == b"foobar"


def test_multi():
    body = b"test 123"

    deflate_compressor = zlib.compressobj(9, zlib.DEFLATED, -zlib.MAX_WBITS)
    compressed_body = deflate_compressor.compress(body) + deflate_compressor.flush()

    gzip_compressor = zlib.compressobj(9, zlib.DEFLATED, zlib.MAX_WBITS | 16)
    compressed_body = (
        gzip_compressor.compress(compressed_body) + gzip_compressor.flush()
    )

    headers = [(b"Content-Encoding", b"deflate, gzip")]
    response = httpx.Response(
        200,
        headers=headers,
        content=compressed_body,
    )
    assert response.content == body


def test_multi_with_identity():
    body = b"test 123"
    compressed_body = b"\x8b\x03\x80test 123\x03"

    headers = [(b"Content-Encoding", b"br, identity")]
    response = httpx.Response(
        200,
        headers=headers,
        content=compressed_body,
    )
    assert response.content == body

    headers = [(b"Content-Encoding", b"identity, br")]
    response = httpx.Response(
        200,
        headers=headers,
        content=compressed_body,
    )
    assert response.content == body


@pytest.mark.anyio
async def test_streaming():
    body = b"test 123"
    compressor = zlib.compressobj(9, zlib.DEFLATED, zlib.MAX_WBITS | 16)

    async def compress(body: bytes) -> typing.AsyncIterator[bytes]:
        yield compressor.compress(body)
        yield compressor.flush()

    headers = [(b"Content-Encoding", b"gzip")]
    response = httpx.Response(
        200,
        headers=headers,
        content=compress(body),
    )
    assert not hasattr(response, "body")
    assert await response.aread() == body


@pytest.mark.parametrize("header_value", (b"deflate", b"gzip", b"br", b"identity"))
def test_empty_content(header_value):
    headers = [(b"Content-Encoding", header_value)]
    response = httpx.Response(
        200,
        headers=headers,
        content=b"",
    )
    assert response.content == b""


@pytest.mark.parametrize("header_value", (b"deflate", b"gzip", b"br", b"identity"))
def test_decoders_empty_cases(header_value):
    headers = [(b"Content-Encoding", header_value)]
    response = httpx.Response(content=b"", status_code=200, headers=headers)
    assert response.read() == b""


@pytest.mark.parametrize("header_value", (b"deflate", b"gzip", b"br"))
def test_decoding_errors(header_value):
    headers = [(b"Content-Encoding", header_value)]
    compressed_body = b"invalid"
    with pytest.raises(httpx.DecodingError):
        request = httpx.Request("GET", "https://example.org")
        httpx.Response(200, headers=headers, content=compressed_body, request=request)

    with pytest.raises(httpx.DecodingError):
        httpx.Response(200, headers=headers, content=compressed_body)


@pytest.mark.parametrize(
    ["data", "encoding"],
    [
        ((b"Hello,", b" world!"), "ascii"),
        ((b"\xe3\x83", b"\x88\xe3\x83\xa9", b"\xe3", b"\x83\x99\xe3\x83\xab"), "utf-8"),
        ((b"Euro character: \x88! abcdefghijklmnopqrstuvwxyz", b""), "cp1252"),
        ((b"Accented: \xd6sterreich abcdefghijklmnopqrstuvwxyz", b""), "iso-8859-1"),
    ],
)
@pytest.mark.anyio
async def test_text_decoder_with_autodetect(data, encoding):
    async def iterator() -> typing.AsyncIterator[bytes]:
        nonlocal data
        for chunk in data:
            yield chunk

    def autodetect(content):
        return chardet.detect(content).get("encoding")

    # Accessing `.text` on a read response.
    response = httpx.Response(200, content=iterator(), default_encoding=autodetect)
    await response.aread()
    assert response.text == (b"".join(data)).decode(encoding)

    # Streaming `.aiter_text` iteratively.
    # Note that if we streamed the text *without* having read it first, then
    # we won't get a `charset_normalizer` guess, and will instead always rely
    # on utf-8 if no charset is specified.
    text = "".join([part async for part in response.aiter_text()])
    assert text == (b"".join(data)).decode(encoding)


@pytest.mark.anyio
async def test_text_decoder_known_encoding():
    async def iterator() -> typing.AsyncIterator[bytes]:
        yield b"\x83g"
        yield b"\x83"
        yield b"\x89\x83x\x83\x8b"

    response = httpx.Response(
        200,
        headers=[(b"Content-Type", b"text/html; charset=shift-jis")],
        content=iterator(),
    )

    await response.aread()
    assert "".join(response.text) == "トラベル"


def test_text_decoder_empty_cases():
    response = httpx.Response(200, content=b"")
    assert response.text == ""

    response = httpx.Response(200, content=[b""])
    response.read()
    assert response.text == ""


@pytest.mark.parametrize(
    ["data", "expected"],
    [((b"Hello,", b" world!"), ["Hello,", " world!"])],
)
def test_streaming_text_decoder(
    data: typing.Iterable[bytes], expected: list[str]
) -> None:
    response = httpx.Response(200, content=iter(data))
    assert list(response.iter_text()) == expected


def test_line_decoder_nl():
    response = httpx.Response(200, content=[b""])
    assert list(response.iter_lines()) == []

    response = httpx.Response(200, content=[b"", b"a\n\nb\nc"])
    assert list(response.iter_lines()) == ["a", "", "b", "c"]

    # Issue #1033
    response = httpx.Response(
        200, content=[b"", b"12345\n", b"foo ", b"bar ", b"baz\n"]
    )
    assert list(response.iter_lines()) == ["12345", "foo bar baz"]


def test_line_decoder_cr():
    response = httpx.Response(200, content=[b"", b"a\r\rb\rc"])
    assert list(response.iter_lines()) == ["a", "", "b", "c"]

    response = httpx.Response(200, content=[b"", b"a\r\rb\rc\r"])
    assert list(response.iter_lines()) == ["a", "", "b", "c"]

    # Issue #1033
    response = httpx.Response(
        200, content=[b"", b"12345\r", b"foo ", b"bar ", b"baz\r"]
    )
    assert list(response.iter_lines()) == ["12345", "foo bar baz"]


def test_line_decoder_crnl():
    response = httpx.Response(200, content=[b"", b"a\r\n\r\nb\r\nc"])
    assert list(response.iter_lines()) == ["a", "", "b", "c"]

    response = httpx.Response(200, content=[b"", b"a\r\n\r\nb\r\nc\r\n"])
    assert list(response.iter_lines()) == ["a", "", "b", "c"]

    response = httpx.Response(200, content=[b"", b"a\r", b"\n\r\nb\r\nc"])
    assert list(response.iter_lines()) == ["a", "", "b", "c"]

    # Issue #1033
    response = httpx.Response(200, content=[b"", b"12345\r\n", b"foo bar baz\r\n"])
    assert list(response.iter_lines()) == ["12345", "foo bar baz"]


def test_invalid_content_encoding_header():
    headers = [(b"Content-Encoding", b"invalid-header")]
    body = b"test 123"

    response = httpx.Response(
        200,
        headers=headers,
        content=body,
    )
    assert response.content == body


async def _aiter_chunks(chunks: typing.Iterable[bytes]) -> typing.AsyncIterator[bytes]:
    for chunk in chunks:
        yield chunk


@pytest.mark.anyio
async def test_lazy_iter_raw_text_and_lines_streaming() -> None:
    payload = b"ABCD" * (1024 * 1024)  # 4 MiB single wire chunk

    # iter_raw / aiter_raw stay lazy on small chunk_size
    tracemalloc.start()
    try:
        r_raw_s = httpx.Response(200, stream=httpx.ByteStream(payload))
        assert next(r_raw_s.iter_raw(chunk_size=4)) == b"ABCD"
        _, peak_raw_s = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak_raw_s < 1024 * 1024

    tracemalloc.start()
    try:
        r_raw_a = httpx.Response(200, content=_aiter_chunks([payload]))
        assert await anext(r_raw_a.aiter_raw(chunk_size=4)) == b"ABCD"
        await r_raw_a.aclose()
        _, peak_raw_a = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak_raw_a < 1024 * 1024

    # iter_text / aiter_text stay lazy on small chunk_size + handle flush()
    tracemalloc.start()
    try:
        r_txt_s = httpx.Response(200, stream=httpx.ByteStream(payload))
        assert next(r_txt_s.iter_text(chunk_size=4)) == "ABCD"
        _, peak_txt_s = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak_txt_s < 5 * 1024 * 1024

    tracemalloc.start()
    try:
        r_txt_a = httpx.Response(200, content=_aiter_chunks([payload]))
        assert await anext(r_txt_a.aiter_text(chunk_size=4)) == "ABCD"
        await r_txt_a.aclose()
        _, peak_txt_a = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak_txt_a < 5 * 1024 * 1024

    assert list(
        httpx.Response(200, content=iter([b"ab", b"\xe2\x82"])).iter_text(chunk_size=3)
    ) == ["ab\ufffd"]
    assert [
        c
        async for c in httpx.Response(
            200, content=_aiter_chunks([b"ab", b"\xe2\x82"])
        ).aiter_text(chunk_size=3)
    ] == ["ab\ufffd"]

    # iter_lines / aiter_lines stay lazy without upfront splitlines() list allocation
    lines_payload = b"hello-world-line\n" * 250_000
    r_line_s = httpx.Response(200, content=lines_payload)
    tracemalloc.start()
    try:
        assert next(r_line_s.iter_lines()) == "hello-world-line"
        _, peak_line_s = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak_line_s < 5 * 1024 * 1024

    r_line_a = httpx.Response(200, content=_aiter_chunks([lines_payload]))
    tracemalloc.start()
    try:
        assert await anext(r_line_a.aiter_lines()) == "hello-world-line"
        await r_line_a.aclose()
        _, peak_line_a = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak_line_a < 5 * 1024 * 1024


def test_chunker_and_line_decoder_iter_and_compat_contracts() -> None:
    # ByteChunker._iter_decode + direct decode() compatibility
    bc_none = ByteChunker(chunk_size=None)
    assert list(bc_none._iter_decode(b"")) == []
    assert list(bc_none._iter_decode(b"abc")) == [b"abc"]
    assert bc_none.decode(b"") == []
    assert bc_none.decode(b"xyz") == [b"xyz"]
    assert bc_none.flush() == []

    bc = ByteChunker(chunk_size=4)
    assert list(bc._iter_decode(b"")) == []
    assert list(bc._iter_decode(b"ab")) == []
    assert list(bc._iter_decode(b"c")) == []
    assert list(bc._iter_decode(b"d")) == [b"abcd"]
    assert list(bc._iter_decode(b"efgh")) == [b"efgh"]
    assert list(bc._iter_decode(b"ijklmnopqr")) == [b"ijkl", b"mnop"]
    assert list(bc._iter_decode(b"stuvwx")) == [b"qrst", b"uvwx"]
    assert list(bc._iter_decode(b"123")) == []
    assert list(bc._iter_decode(b"456789")) == [b"1234", b"5678"]
    assert bc.flush() == [b"9"]
    assert list(bc._iter_decode(b"abcdefgh")) == [b"abcd", b"efgh"]
    assert bc.flush() == []
    assert bc.decode(b"a") == []
    assert bc.decode(b"bcd") == [b"abcd"]
    assert bc.decode(b"efghi") == [b"efgh"]
    assert bc.flush() == [b"i"]

    # TextChunker._iter_decode + direct decode() compatibility
    tc_none = TextChunker(chunk_size=None)
    assert list(tc_none._iter_decode("")) == []
    assert list(tc_none._iter_decode("abc")) == ["abc"]
    assert tc_none.decode("") == []
    assert tc_none.decode("xyz") == ["xyz"]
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
    assert tc.decode("a") == []
    assert tc.decode("bcd") == ["abcd"]
    assert tc.decode("efghi") == ["efgh"]
    assert tc.flush() == ["i"]

    # LineDecoder._iter_decode exhaustive parity vs str.splitlines() + decode() compat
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
    ]
    for sample in samples:
        expected = sample.splitlines()
        for step in (1, 2, 3, 5):
            dec = LineDecoder()
            got: list[str] = []
            for i in range(0, len(sample), step):
                got.extend(dec._iter_decode(""))
                got.extend(dec._iter_decode(sample[i : i + step]))
            got.extend(dec.flush())
            assert got == expected

    dec_multi = LineDecoder()
    assert list(dec_multi._iter_decode("ab")) == []
    assert list(dec_multi._iter_decode("cd")) == []
    assert list(dec_multi._iter_decode("ef\ngh")) == ["abcdef"]
    assert list(dec_multi._iter_decode("ij")) == []
    assert list(dec_multi._iter_decode("\r")) == []
    assert list(dec_multi._iter_decode("\nkl")) == ["ghij"]
    assert dec_multi.flush() == ["kl"]

    dec_compat = LineDecoder()
    assert dec_compat.decode("x\n") == ["x"]
    assert dec_compat.decode("ab") == []
    assert dec_compat.decode("cd\r") == []
    assert dec_compat.decode("\nef\ng") == ["abcd", "ef"]
    assert dec_compat.flush() == ["g"]

    # Windowed _iter_decode across 32 KiB boundaries (split CRLF, CR+CR, long line)
    w = httpx._decoders._LINE_SPLIT_WINDOW
    for boundary_sample in (
        "a" * (w - 1) + "\r\n" + "b" * 10,
        "a" * (w - 1) + "\r\r" + "b" * 10,
        "z" * (w * 2 + 17),
    ):
        dec_win = LineDecoder()
        assert list(dec_win._iter_decode(boundary_sample)) + dec_win.flush() == (
            boundary_sample.splitlines()
        )
