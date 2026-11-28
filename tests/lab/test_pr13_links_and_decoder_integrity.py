from __future__ import annotations

import gzip
import time
import typing
import zlib

import pytest

import httpx
from httpx._client import ACCEPT_ENCODING
from httpx._decoders import (
    SUPPORTED_DECODERS,
    DeflateDecoder,
    GZipDecoder,
    MultiDecoder,
)
from httpx._models import _parse_header_links

# ---------------------------------------------------------------------------
# Deterministic Stream & Compression Fixtures (100% Local, Zero Network)
# ---------------------------------------------------------------------------

_SAMPLE_PAYLOAD = b"The quick brown fox jumps over the lazy dog. " * 20
_MULTI_GZIP_PART_1 = b"first-gzip-member-" * 10
_MULTI_GZIP_PART_2 = b"second-gzip-member-" * 10


class _ChunkedSyncStream(httpx.SyncByteStream):
    def __init__(self, chunks: typing.Sequence[bytes]) -> None:
        self._chunks = chunks
        self.closed = False

    def __iter__(self) -> typing.Iterator[bytes]:
        yield from self._chunks

    def close(self) -> None:
        self.closed = True


class _ChunkedAsyncStream(httpx.AsyncByteStream):
    def __init__(self, chunks: typing.Sequence[bytes]) -> None:
        self._chunks = chunks
        self.closed = False

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk

    async def aclose(self) -> None:
        self.closed = True


def _split_chunks(payload: bytes, step: int) -> tuple[bytes, ...]:
    return tuple(payload[i : i + step] for i in range(0, len(payload), step))


async def _async_iter_chunks(
    chunks: typing.Sequence[bytes],
) -> typing.AsyncIterator[bytes]:
    for chunk in chunks:
        yield chunk


def _raw_deflate_compress(data: bytes) -> bytes:
    compressor = zlib.compressobj(
        zlib.Z_DEFAULT_COMPRESSION, zlib.DEFLATED, -zlib.MAX_WBITS
    )
    return compressor.compress(data) + compressor.flush()


def _gzip_full() -> bytes:
    return gzip.compress(_SAMPLE_PAYLOAD)


def _zlib_full() -> bytes:
    return zlib.compress(_SAMPLE_PAYLOAD)


def _raw_deflate_full() -> bytes:
    return _raw_deflate_compress(_SAMPLE_PAYLOAD)


# ---------------------------------------------------------------------------
# Part 1: RFC 8288 `_parse_header_links` & `Response.links`
# ---------------------------------------------------------------------------


def test_pr13_links_uri_with_semicolon_comma_and_equals() -> None:
    single = '<https://example.com/a;v=1,2?x=1&y=2>; rel="next"'
    expected_single = [
        {"url": "https://example.com/a;v=1,2?x=1&y=2", "rel": "next"},
    ]
    assert _parse_header_links(single) == expected_single
    resp_single = httpx.Response(200, headers={"Link": single})
    assert resp_single.links == {
        "next": {"url": "https://example.com/a;v=1,2?x=1&y=2", "rel": "next"},
    }

    # Parameter-less URI and OWS inside angle brackets.
    bare_uri = "< https://example.com/a;v=1,2?x=1&y=2 >"
    assert _parse_header_links(bare_uri) == [
        {"url": "https://example.com/a;v=1,2?x=1&y=2"},
    ]

    multiple = (
        '<https://example.com/a;v=1,2?x=1&y=2>; rel="next", '
        '<https://example.com/b;v=3,4?z=9&w=0>; rel="prev"'
    )
    assert _parse_header_links(multiple) == [
        {"url": "https://example.com/a;v=1,2?x=1&y=2", "rel": "next"},
        {"url": "https://example.com/b;v=3,4?z=9&w=0", "rel": "prev"},
    ]
    resp_multi = httpx.Response(200, headers={"Link": multiple})
    assert resp_multi.links == {
        "next": {"url": "https://example.com/a;v=1,2?x=1&y=2", "rel": "next"},
        "prev": {"url": "https://example.com/b;v=3,4?z=9&w=0", "rel": "prev"},
    }


def test_pr13_links_quoted_params_delimiters_and_escapes() -> None:
    # Exact double-escaped trailing backslash (\\\\") before closing quote.
    header = (
        r'</a.css>; title="a, <b; c=d \"hi\" \\\\"; '
        r'integrity="sha256-abc="; rel="stylesheet", '
        r'</b.css>; rel="next"'
    )
    expected = [
        {
            "url": "/a.css",
            "title": 'a, <b; c=d "hi" \\\\',
            "integrity": "sha256-abc=",
            "rel": "stylesheet",
        },
        {
            "url": "/b.css",
            "rel": "next",
        },
    ]
    assert _parse_header_links(header) == expected
    resp = httpx.Response(200, headers={"Link": header})
    assert resp.links == {
        "stylesheet": expected[0],
        "next": expected[1],
    }

    # Single escaped backslash right before closing quote (\\"), escaped
    # backslash immediately before escaped quote (\\\"), and escaped quote
    # followed immediately by `;` delimiter inside quotes.
    escaped_edge = (
        r'</c.css>; title="end\\"; rel="preload", '
        r'</d.css>; title="x\\\"y\"; z"; rel="prev"'
    )
    assert _parse_header_links(escaped_edge) == [
        {"url": "/c.css", "title": "end\\", "rel": "preload"},
        {"url": "/d.css", "title": 'x\\"y"; z', "rel": "prev"},
    ]

    # Double-quoted mid-string escapes, double-escaped backslashes, empty quoted
    # value, embedded tab, and literal apostrophe inside double quotes.
    extra = (
        "</doc>; title=\"Alice's\t" + r'path\\to\\\\file"; empty=""; rel="describedby"'
    )
    assert _parse_header_links(extra) == [
        {
            "url": "/doc",
            "title": "Alice's\t" + r"path\to\\file",
            "empty": "",
            "rel": "describedby",
        }
    ]


def test_pr13_links_single_quoted_param_backcompat() -> None:
    header = (
        "<https://example.com/a>; rel='preload'; title='a, <b; c=d', "
        "<https://example.com/b>; rel='next'; title='e; f=g'"
    )
    expected = [
        {"url": "https://example.com/a", "rel": "preload", "title": "a, <b; c=d"},
        {"url": "https://example.com/b", "rel": "next", "title": "e; f=g"},
    ]
    assert _parse_header_links(header) == expected
    resp = httpx.Response(200, headers={"Link": header})
    assert resp.links == {
        "preload": expected[0],
        "next": expected[1],
    }


def test_pr13_links_valueless_extension_params_and_semicolons() -> None:
    header = '</app.js>; crossorigin; rel="preload"; as="script"; nopush'
    expected_link = {
        "url": "/app.js",
        "crossorigin": "",
        "rel": "preload",
        "as": "script",
        "nopush": "",
    }
    parsed = _parse_header_links(header)
    assert parsed == [expected_link]
    assert parsed[0]["crossorigin"] == ""
    assert parsed[0]["nopush"] == ""
    assert parsed[0]["rel"] == "preload"
    assert parsed[0]["as"] == "script"
    assert httpx.Response(200, headers={"Link": header}).links == {
        "preload": expected_link,
    }

    # Valueless parameter immediately before comma, empty unquoted value,
    # and unquoted value containing `=` (e.g. base64 padding) must not abort.
    assert _parse_header_links('</app.js>; crossorigin, </b.js>; rel="next"') == [
        {"url": "/app.js", "crossorigin": ""},
        {"url": "/b.js", "rel": "next"},
    ]
    assert _parse_header_links("</a.js>; foo=; integrity=sha256-abc=; rel=next") == [
        {"url": "/a.js", "foo": "", "integrity": "sha256-abc=", "rel": "next"},
    ]

    # Trailing and repeated semicolons must never inject an empty "" key.
    semicolon_cases: list[tuple[str, list[dict[str, str]]]] = [
        ("<https://example.com/only>;", [{"url": "https://example.com/only"}]),
        (
            '<https://example.com/dup>;; rel="next";;',
            [{"url": "https://example.com/dup", "rel": "next"}],
        ),
        (
            '<https://example.com/ows>; ; \t ; rel="prev"; ',
            [{"url": "https://example.com/ows", "rel": "prev"}],
        ),
        (
            '<https://example.com/empty-key>; =orphan; rel="next"',
            [{"url": "https://example.com/empty-key", "rel": "next"}],
        ),
        (
            '</a.js>;, </b.js>; rel="next"',
            [{"url": "/a.js"}, {"url": "/b.js", "rel": "next"}],
        ),
        (
            '</a.js>;;, </b.js>; rel="next"',
            [{"url": "/a.js"}, {"url": "/b.js", "rel": "next"}],
        ),
    ]
    for raw, expected in semicolon_cases:
        result = _parse_header_links(raw)
        assert result == expected
        for entry in result:
            assert "" not in entry


def test_pr13_links_rfc9110_ows_empty_elements_and_multiple_headers() -> None:
    ows_header = (
        '\t<https://example.com/1>;\trel="first",\t'
        '<https://example.com/2>; \t rel = "second"; title\t=\t"ok"\t'
    )
    assert _parse_header_links(ows_header) == [
        {"url": "https://example.com/1", "rel": "first"},
        {"url": "https://example.com/2", "rel": "second", "title": "ok"},
    ]

    empty_elements = (
        ', , <https://example.com/first>; rel="first", , '
        '<https://example.com/second>; rel="second", '
    )
    assert _parse_header_links(empty_elements) == [
        {"url": "https://example.com/first", "rel": "first"},
        {"url": "https://example.com/second", "rel": "second"},
    ]

    resp_multi = httpx.Response(
        200,
        headers=[
            ("Link", ""),
            ("Link", " \t "),
            ("Link", '</one>; rel="first"; title="a, <b; c=d"'),
            ("Link", '</two>; crossorigin; rel="second"'),
            ("Link", '</three>; rel="third", </four>; type="text/plain"'),
            ("Link", '</five>; rel=""'),
        ],
    )
    assert resp_multi.links == {
        "first": {"url": "/one", "rel": "first", "title": "a, <b; c=d"},
        "second": {"url": "/two", "crossorigin": "", "rel": "second"},
        "third": {"url": "/three", "rel": "third"},
        "/four": {"url": "/four", "type": "text/plain"},
        "/five": {"url": "/five", "rel": ""},
    }

    resp_bytes_headers = httpx.Response(
        200,
        headers=[
            (b"Link", b'</bytes-a>; rel="prev"'),
            (b"Link", b'</bytes-b>; crossorigin; rel="next"'),
        ],
    )
    assert resp_bytes_headers.links == {
        "prev": {"url": "/bytes-a", "rel": "prev"},
        "next": {"url": "/bytes-b", "crossorigin": "", "rel": "next"},
    }
    assert httpx.Response(200).links == {}


def test_pr13_links_fallback_resilience_and_adversarial_inputs() -> None:
    for empty_val in ("", "   ", "\t  \t", " , , \t "):
        assert _parse_header_links(empty_val) == []
        assert httpx.Response(200, headers={"Link": empty_val}).links == {}

    # Concrete fallback assertions for malformed, unbracketed, and truly unclosed
    # inputs (both single-quoted and double-quoted EOF termination).
    malformed_cases: list[
        tuple[str, list[dict[str, str]], dict[str | None, dict[str, str]]]
    ] = [
        (
            "https://example.com/legacy; rel=next",
            [{"url": "https://example.com/legacy", "rel": "next"}],
            {"next": {"url": "https://example.com/legacy", "rel": "next"}},
        ),
        (
            "https://example.com/plain",
            [{"url": "https://example.com/plain"}],
            {"https://example.com/plain": {"url": "https://example.com/plain"}},
        ),
        (
            '<https://example.com/a>; title="truly-unclosed',
            [{"url": "https://example.com/a", "title": "truly-unclosed"}],
            {
                "https://example.com/a": {
                    "url": "https://example.com/a",
                    "title": "truly-unclosed",
                }
            },
        ),
        (
            "</a.css>; title='truly-unclosed",
            [{"url": "/a.css", "title": "truly-unclosed"}],
            {"/a.css": {"url": "/a.css", "title": "truly-unclosed"}},
        ),
        (
            '<https://example.com/a>; title="unclosed; rel="next"',
            [{"url": "https://example.com/a", "title": "unclosed; rel="}],
            {
                "https://example.com/a": {
                    "url": "https://example.com/a",
                    "title": "unclosed; rel=",
                }
            },
        ),
        (
            "</a.css>; title='unclosed; rel='next'",
            [{"url": "/a.css", "title": "unclosed; rel="}],
            {"/a.css": {"url": "/a.css", "title": "unclosed; rel="}},
        ),
        (
            r'<https://example.com/a>; title="trailing\\',
            [{"url": "https://example.com/a", "title": "trailing\\"}],
            {
                "https://example.com/a": {
                    "url": "https://example.com/a",
                    "title": "trailing\\",
                }
            },
        ),
        (
            '<https://example.com/a>; title="dangling-escape\\',
            [{"url": "https://example.com/a", "title": "dangling-escape\\"}],
            {
                "https://example.com/a": {
                    "url": "https://example.com/a",
                    "title": "dangling-escape\\",
                }
            },
        ),
        (
            "<https://example.com/unclosed",
            [{"url": "https://example.com/unclosed"}],
            {"https://example.com/unclosed": {"url": "https://example.com/unclosed"}},
        ),
        (
            "<https://example.com/unclosed; rel=next",
            [{"url": "https://example.com/unclosed; rel=next"}],
            {
                "https://example.com/unclosed; rel=next": {
                    "url": "https://example.com/unclosed; rel=next",
                }
            },
        ),
        (
            'unbracketed, <https://example.com/ok>; rel="ok"',
            [
                {"url": "unbracketed"},
                {"url": "https://example.com/ok", "rel": "ok"},
            ],
            {
                "unbracketed": {"url": "unbracketed"},
                "ok": {"url": "https://example.com/ok", "rel": "ok"},
            },
        ),
        # Target URI must never be overwritten by an attacker-supplied `url=` param.
        (
            '<https://trusted.example/page2>; rel="next"; url="https://evil.example/hijack"',
            [{"url": "https://trusted.example/page2", "rel": "next"}],
            {"next": {"url": "https://trusted.example/page2", "rel": "next"}},
        ),
        # Stray semicolons without `<...>` must not create phantom empty-URL entries,
        # while explicit RFC 3986 empty relative references `<>` remain preserved.
        (";", [], {}),
        (", ; ,", [], {}),
        ('; rel="next"', [], {}),
        (
            '<https://example.com/a>; rel="a", ; , <https://example.com/b>; rel="b"',
            [
                {"url": "https://example.com/a", "rel": "a"},
                {"url": "https://example.com/b", "rel": "b"},
            ],
            {
                "a": {"url": "https://example.com/a", "rel": "a"},
                "b": {"url": "https://example.com/b", "rel": "b"},
            },
        ),
        ("<>", [{"url": ""}], {"": {"url": ""}}),
        (
            '<>; rel="canonical"',
            [{"url": "", "rel": "canonical"}],
            {"canonical": {"url": "", "rel": "canonical"}},
        ),
    ]
    for raw, expected_list, expected_map in malformed_cases:
        assert _parse_header_links(raw) == expected_list
        assert httpx.Response(200, headers={"Link": raw}).links == expected_map

    # Large adversarial inputs must run in linear time without raising.
    adv_params = "<https://example.com/adv>; " + "a=b;" * 5000
    t0 = time.perf_counter()
    res_params = _parse_header_links(adv_params)
    assert time.perf_counter() - t0 < 5.0
    assert res_params == [{"url": "https://example.com/adv", "a": "b"}]

    adv_commas = ", " * 5000 + '<https://example.com/end>; rel="last"'
    t1 = time.perf_counter()
    res_commas = _parse_header_links(adv_commas)
    assert time.perf_counter() - t1 < 5.0
    assert res_commas == [{"url": "https://example.com/end", "rel": "last"}]

    adv_only_commas = ", " * 5000
    t2 = time.perf_counter()
    res_only_commas = _parse_header_links(adv_only_commas)
    assert time.perf_counter() - t2 < 5.0
    assert res_only_commas == []

    adv_quoted = '<https://example.com/q>; title="' + "a, <b; " * 1000 + '"; rel="next"'
    t3 = time.perf_counter()
    res_quoted = _parse_header_links(adv_quoted)
    assert time.perf_counter() - t3 < 5.0
    assert len(res_quoted) == 1
    assert res_quoted[0]["rel"] == "next"

    adv_valueless = "<https://example.com/v>; " + "flag;" * 5000 + ' rel="done"'
    t4 = time.perf_counter()
    res_valueless = _parse_header_links(adv_valueless)
    assert time.perf_counter() - t4 < 5.0
    assert res_valueless == [
        {"url": "https://example.com/v", "flag": "", "rel": "done"}
    ]

    adv_escapes = (
        '<https://example.com/e>; title="' + r"\"\\" * 2500 + '"; rel="escaped"'
    )
    t5 = time.perf_counter()
    res_escapes = _parse_header_links(adv_escapes)
    assert time.perf_counter() - t5 < 5.0
    assert len(res_escapes) == 1
    assert res_escapes[0]["rel"] == "escaped"
    assert res_escapes[0]["title"] == '"\\' * 2500


def _build_parity_link_headers() -> list[tuple[str, str]]:
    return [
        (
            "Link",
            r'<https://example.com/a;v=1,2?x=1&y=2>; title="a, <b; c=d \"hi\" \\\\"; '
            r'integrity="sha256-abc="; rel="next"',
        ),
        (
            "Link",
            ", , </app.js>; crossorigin; rel='preload'; as='script'; nopush, "
            '\t</bare>;\ttype="text/plain", ',
        ),
    ]


def _expected_parity_links() -> dict[str | None, dict[str, str]]:
    return {
        "next": {
            "url": "https://example.com/a;v=1,2?x=1&y=2",
            "title": 'a, <b; c=d "hi" \\\\',
            "integrity": "sha256-abc=",
            "rel": "next",
        },
        "preload": {
            "url": "/app.js",
            "crossorigin": "",
            "rel": "preload",
            "as": "script",
            "nopush": "",
        },
        "/bare": {
            "url": "/bare",
            "type": "text/plain",
        },
    }


def test_pr13_links_sync_client_parity() -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/links"
        return httpx.Response(200, headers=_build_parity_link_headers(), content=b"ok")

    with httpx.Client(
        transport=httpx.MockTransport(_handler),
        trust_env=False,
    ) as client:
        resp = client.get("https://example.com/links")
        assert resp.status_code == 200
        assert resp.links == _expected_parity_links()
        with client.stream("GET", "https://example.com/links") as s_resp:
            assert s_resp.links == _expected_parity_links()
            assert b"".join(s_resp.iter_bytes()) == b"ok"


@pytest.mark.anyio
async def test_pr13_links_async_client_parity() -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/links"
        return httpx.Response(200, headers=_build_parity_link_headers(), content=b"ok")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_handler),
        trust_env=False,
    ) as client:
        resp = await client.get("https://example.com/links")
        assert resp.status_code == 200
        assert resp.links == _expected_parity_links()
        async with client.stream("GET", "https://example.com/links") as s_resp:
            assert s_resp.links == _expected_parity_links()
            assert b"".join([c async for c in s_resp.aiter_bytes()]) == b"ok"


# ---------------------------------------------------------------------------
# Part 2: GZipDecoder, DeflateDecoder & MultiDecoder Truncated-Stream Integrity
# ---------------------------------------------------------------------------


def test_pr13_decoders_direct_empty_and_truncated_flush() -> None:
    # Zero decode() calls or empty chunks only -> flush() must succeed with b"".
    for decoder in (
        GZipDecoder(),
        DeflateDecoder(),
        MultiDecoder([DeflateDecoder(), GZipDecoder()]),
    ):
        assert decoder.flush() == b""
        assert decoder.decode(b"") == b""
        assert decoder.flush() == b""

    # Leading empty chunk followed by partial 1-byte input still fails on flush().
    gz = GZipDecoder()
    assert gz.decode(b"") == b""
    assert gz.decode(b"\x1f") == b""
    with pytest.raises(httpx.DecodingError):
        gz.flush()

    for one_byte in (b"\x78", b"\xff"):
        defl = DeflateDecoder()
        assert defl.decode(b"") == b""
        assert defl.decode(one_byte) == b""
        with pytest.raises(httpx.DecodingError):
            defl.flush()

    # MultiDecoder direct flush errors on truncated outer gzip and 1-byte inner deflate.
    multi_outer = MultiDecoder([DeflateDecoder(), GZipDecoder()])
    assert multi_outer.decode(b"\x1f") == b""
    with pytest.raises(httpx.DecodingError):
        multi_outer.flush()

    multi_inner = MultiDecoder([DeflateDecoder(), GZipDecoder()])
    assert multi_inner.decode(gzip.compress(b"\x78")) == b""
    with pytest.raises(httpx.DecodingError):
        multi_inner.flush()


def _valid_gzip_cases() -> list[typing.Any]:
    single = _gzip_full()
    single_chunks = _split_chunks(single, 7)
    m1 = gzip.compress(_MULTI_GZIP_PART_1)
    m2 = gzip.compress(_MULTI_GZIP_PART_2)
    multi = m1 + m2
    empty_gz = gzip.compress(b"")
    return [
        pytest.param(single, _SAMPLE_PAYLOAD, single_chunks, id="single_chunked"),
        pytest.param(
            single, _SAMPLE_PAYLOAD, _split_chunks(single, 1), id="single_1byte"
        ),
        pytest.param(
            single,
            _SAMPLE_PAYLOAD,
            (b"", *single_chunks[:2], b"", *single_chunks[2:], b""),
            id="single_with_empty_chunks",
        ),
        pytest.param(
            multi,
            _MULTI_GZIP_PART_1 + _MULTI_GZIP_PART_2,
            _split_chunks(multi, 9),
            id="multi_chunked",
        ),
        pytest.param(
            multi,
            _MULTI_GZIP_PART_1 + _MULTI_GZIP_PART_2,
            (m1, m2),
            id="multi_boundary_split",
        ),
        pytest.param(
            empty_gz, b"", _split_chunks(empty_gz, 1), id="empty_gzip_payload"
        ),
    ]


@pytest.mark.parametrize(("wire", "expected", "chunks"), _valid_gzip_cases())
def test_pr13_gzip_valid_eager_and_sync(
    wire: bytes,
    expected: bytes,
    chunks: tuple[bytes, ...],
) -> None:
    eager = httpx.Response(200, headers={"Content-Encoding": "gzip"}, content=wire)
    assert eager.content == expected

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Encoding": "gzip"},
            stream=_ChunkedSyncStream(chunks),
        )

    with httpx.Client(
        transport=httpx.MockTransport(_handler), trust_env=False
    ) as client:
        assert client.get("https://example.com/gz").content == expected
        with client.stream("GET", "https://example.com/gz") as s_resp:
            assert b"".join(s_resp.iter_bytes()) == expected
        with client.stream("GET", "https://example.com/gz") as c_resp:
            assert b"".join(c_resp.iter_bytes(chunk_size=16)) == expected


@pytest.mark.anyio
@pytest.mark.parametrize(("wire", "expected", "chunks"), _valid_gzip_cases())
async def test_pr13_gzip_valid_async(
    wire: bytes,
    expected: bytes,
    chunks: tuple[bytes, ...],
) -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Encoding": "gzip"},
            stream=_ChunkedAsyncStream(chunks),
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_handler), trust_env=False
    ) as client:
        resp = await client.get("https://example.com/gz")
        assert resp.content == expected
        async with client.stream("GET", "https://example.com/gz") as s_resp:
            assert b"".join([c async for c in s_resp.aiter_bytes()]) == expected
        async with client.stream("GET", "https://example.com/gz") as c_resp:
            assert (
                b"".join([c async for c in c_resp.aiter_bytes(chunk_size=16)])
                == expected
            )


def _truncated_gzip_cases() -> list[typing.Any]:
    gz_full = _gzip_full()
    m1 = gzip.compress(_MULTI_GZIP_PART_1)
    m2 = gzip.compress(_MULTI_GZIP_PART_2)
    m1_plus_trunc6 = m1 + m2[:6]
    m1_plus_trunc1 = m1 + m2[:-1]
    m1_plus_magic1 = m1 + b"\x1f"
    m1_plus_garbage = m1 + b"not-gzip"
    gz_bad_crc = gz_full[:-5] + bytes([gz_full[-5] ^ 0xFF]) + gz_full[-4:]
    gz_bad_isize = gz_full[:-1] + bytes([gz_full[-1] ^ 0xFF])
    empty_gz_trunc = gzip.compress(b"")[:-1]
    return [
        pytest.param(
            gz_full[:-4], _split_chunks(gz_full[:-4], 7), id="missing_isize_4"
        ),
        pytest.param(
            gz_full[:-1], _split_chunks(gz_full[:-1], 7), id="missing_last_byte_1"
        ),
        pytest.param(
            gz_full[:-8], _split_chunks(gz_full[:-8], 7), id="missing_crc_isize_8"
        ),
        pytest.param(
            gz_full[: len(gz_full) // 2],
            _split_chunks(gz_full[: len(gz_full) // 2], 5),
            id="mid_stream",
        ),
        pytest.param(b"\x1f", (b"\x1f",), id="partial_magic_1byte"),
        pytest.param(
            gz_full[:4], _split_chunks(gz_full[:4], 2), id="partial_header_4bytes"
        ),
        pytest.param(
            empty_gz_trunc,
            _split_chunks(empty_gz_trunc, 3),
            id="truncated_empty_gzip",
        ),
        pytest.param(
            m1_plus_trunc6,
            _split_chunks(m1_plus_trunc6, 7),
            id="multi_trunc_2nd_6bytes",
        ),
        pytest.param(m1_plus_trunc6, (m1, m2[:6]), id="multi_trunc_2nd_boundary_split"),
        pytest.param(
            m1_plus_trunc1,
            _split_chunks(m1_plus_trunc1, 11),
            id="multi_trunc_2nd_trailer",
        ),
        pytest.param(m1_plus_magic1, (m1, b"\x1f"), id="multi_trunc_2nd_1byte_magic"),
        pytest.param(
            m1_plus_garbage,
            _split_chunks(m1_plus_garbage, 7),
            id="multi_trailing_non_gzip_garbage",
        ),
        pytest.param(
            m1_plus_garbage,
            (m1, b"not-gzip"),
            id="multi_trailing_garbage_boundary_split",
        ),
        pytest.param(gz_bad_crc, _split_chunks(gz_bad_crc, 7), id="corrupted_crc32"),
        pytest.param(
            gz_bad_isize, _split_chunks(gz_bad_isize, 7), id="corrupted_isize"
        ),
    ]


@pytest.mark.parametrize(("wire", "chunks"), _truncated_gzip_cases())
def test_pr13_gzip_truncated_raises_eager_and_sync(
    wire: bytes,
    chunks: tuple[bytes, ...],
) -> None:
    with pytest.raises(httpx.DecodingError):
        httpx.Response(200, headers={"Content-Encoding": "gzip"}, content=wire)

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Encoding": "gzip"},
            stream=_ChunkedSyncStream(chunks),
        )

    with httpx.Client(
        transport=httpx.MockTransport(_handler), trust_env=False
    ) as client:
        with pytest.raises(httpx.DecodingError):
            client.get("https://example.com/trunc-gz")
        with pytest.raises(httpx.DecodingError):
            with client.stream("GET", "https://example.com/trunc-gz") as s_resp:
                b"".join(s_resp.iter_bytes())


@pytest.mark.anyio
@pytest.mark.parametrize(("wire", "chunks"), _truncated_gzip_cases())
async def test_pr13_gzip_truncated_raises_async(
    wire: bytes,
    chunks: tuple[bytes, ...],
) -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Encoding": "gzip"},
            stream=_ChunkedAsyncStream(chunks),
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_handler), trust_env=False
    ) as client:
        with pytest.raises(httpx.DecodingError):
            await client.get("https://example.com/trunc-gz")
        with pytest.raises(httpx.DecodingError):
            async with client.stream("GET", "https://example.com/trunc-gz") as s_resp:
                b"".join([c async for c in s_resp.aiter_bytes()])


def _valid_deflate_cases() -> list[typing.Any]:
    z_full = _zlib_full()
    raw_full = _raw_deflate_full()
    z_empty = zlib.compress(b"")
    raw_empty = b"\x03\x00"
    return [
        pytest.param(
            z_full, _SAMPLE_PAYLOAD, _split_chunks(z_full, 11), id="zlib_chunked"
        ),
        pytest.param(
            z_full, _SAMPLE_PAYLOAD, _split_chunks(z_full, 1), id="zlib_1byte"
        ),
        pytest.param(
            raw_full, _SAMPLE_PAYLOAD, _split_chunks(raw_full, 11), id="raw_chunked"
        ),
        pytest.param(
            raw_full, _SAMPLE_PAYLOAD, _split_chunks(raw_full, 1), id="raw_1byte"
        ),
        pytest.param(
            raw_full,
            _SAMPLE_PAYLOAD,
            (b"", raw_full[:1], b"", raw_full[1:2], b"", raw_full[2:], b""),
            id="raw_1byte_interspersed_empty_chunks",
        ),
        pytest.param(z_empty, b"", _split_chunks(z_empty, 1), id="zlib_empty_1byte"),
        pytest.param(raw_empty, b"", _split_chunks(raw_empty, 1), id="raw_empty_1byte"),
    ]


@pytest.mark.parametrize(("wire", "expected", "chunks"), _valid_deflate_cases())
def test_pr13_deflate_valid_eager_and_sync(
    wire: bytes,
    expected: bytes,
    chunks: tuple[bytes, ...],
) -> None:
    eager = httpx.Response(200, headers={"Content-Encoding": "deflate"}, content=wire)
    assert eager.content == expected

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Encoding": "deflate"},
            stream=_ChunkedSyncStream(chunks),
        )

    with httpx.Client(
        transport=httpx.MockTransport(_handler), trust_env=False
    ) as client:
        assert client.get("https://example.com/deflate").content == expected
        with client.stream("GET", "https://example.com/deflate") as s_resp:
            assert b"".join(s_resp.iter_bytes()) == expected
        with client.stream("GET", "https://example.com/deflate") as c_resp:
            assert b"".join(c_resp.iter_bytes(chunk_size=16)) == expected


@pytest.mark.anyio
@pytest.mark.parametrize(("wire", "expected", "chunks"), _valid_deflate_cases())
async def test_pr13_deflate_valid_async(
    wire: bytes,
    expected: bytes,
    chunks: tuple[bytes, ...],
) -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Encoding": "deflate"},
            stream=_ChunkedAsyncStream(chunks),
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_handler), trust_env=False
    ) as client:
        resp = await client.get("https://example.com/deflate")
        assert resp.content == expected
        async with client.stream("GET", "https://example.com/deflate") as s_resp:
            assert b"".join([c async for c in s_resp.aiter_bytes()]) == expected
        async with client.stream("GET", "https://example.com/deflate") as c_resp:
            assert (
                b"".join([c async for c in c_resp.aiter_bytes(chunk_size=16)])
                == expected
            )


def _truncated_deflate_cases() -> list[typing.Any]:
    z_full = _zlib_full()
    raw_full = _raw_deflate_full()
    z_empty_trunc = zlib.compress(b"")[:-1]
    z_bad_adler = z_full[:-1] + bytes([z_full[-1] ^ 0xFF])
    return [
        pytest.param(
            z_full[:-2], _split_chunks(z_full[:-2], 7), id="zlib_missing_adler_2"
        ),
        pytest.param(
            z_full[:-2],
            _split_chunks(z_full[:-2], 1),
            id="zlib_missing_adler_2_1byte",
        ),
        pytest.param(
            z_full[:-1], _split_chunks(z_full[:-1], 7), id="zlib_missing_adler_1"
        ),
        pytest.param(
            z_full[:-4], _split_chunks(z_full[:-4], 7), id="zlib_missing_adler_4"
        ),
        pytest.param(
            z_full[: len(z_full) // 2],
            _split_chunks(z_full[: len(z_full) // 2], 5),
            id="zlib_mid_stream",
        ),
        pytest.param(
            z_full[:2], _split_chunks(z_full[:2], 1), id="zlib_header_only_2bytes"
        ),
        pytest.param(
            z_empty_trunc,
            _split_chunks(z_empty_trunc, 1),
            id="zlib_empty_truncated",
        ),
        pytest.param(
            z_bad_adler, _split_chunks(z_bad_adler, 7), id="zlib_corrupted_adler32"
        ),
        pytest.param(
            raw_full[:-1], _split_chunks(raw_full[:-1], 7), id="raw_missing_eob_1"
        ),
        pytest.param(
            raw_full[:-2], _split_chunks(raw_full[:-2], 7), id="raw_missing_eob_2"
        ),
        pytest.param(
            raw_full[: len(raw_full) // 2],
            _split_chunks(raw_full[: len(raw_full) // 2], 1),
            id="raw_mid_stream",
        ),
        pytest.param(b"\x03", (b"\x03",), id="raw_empty_truncated_1byte"),
        pytest.param(b"\xff", (b"\xff",), id="garbage_1byte_ff"),
        pytest.param(b"\x78", (b"\x78",), id="garbage_1byte_78"),
        pytest.param(
            b"\xff\xff\xff",
            (b"\xff", b"\xff", b"\xff"),
            id="corrupt_3bytes_fallback_error",
        ),
    ]


@pytest.mark.parametrize(("wire", "chunks"), _truncated_deflate_cases())
def test_pr13_deflate_truncated_raises_eager_and_sync(
    wire: bytes,
    chunks: tuple[bytes, ...],
) -> None:
    with pytest.raises(httpx.DecodingError):
        httpx.Response(200, headers={"Content-Encoding": "deflate"}, content=wire)

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Encoding": "deflate"},
            stream=_ChunkedSyncStream(chunks),
        )

    with httpx.Client(
        transport=httpx.MockTransport(_handler), trust_env=False
    ) as client:
        with pytest.raises(httpx.DecodingError):
            client.get("https://example.com/trunc-deflate")
        with pytest.raises(httpx.DecodingError):
            with client.stream("GET", "https://example.com/trunc-deflate") as s_resp:
                b"".join(s_resp.iter_bytes())


@pytest.mark.anyio
@pytest.mark.parametrize(("wire", "chunks"), _truncated_deflate_cases())
async def test_pr13_deflate_truncated_raises_async(
    wire: bytes,
    chunks: tuple[bytes, ...],
) -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Encoding": "deflate"},
            stream=_ChunkedAsyncStream(chunks),
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_handler), trust_env=False
    ) as client:
        with pytest.raises(httpx.DecodingError):
            await client.get("https://example.com/trunc-deflate")
        with pytest.raises(httpx.DecodingError):
            async with client.stream(
                "GET", "https://example.com/trunc-deflate"
            ) as s_resp:
                b"".join([c async for c in s_resp.aiter_bytes()])


_EMPTY_BODY_ENCODINGS: tuple[str, ...] = (
    "gzip",
    "deflate",
    "x-gzip",
    "deflate, gzip",
    "deflate, x-gzip",
)


@pytest.mark.parametrize("encoding", _EMPTY_BODY_ENCODINGS)
def test_pr13_empty_body_and_204_head_sync(encoding: str) -> None:
    headers = {"Content-Encoding": encoding}
    assert httpx.Response(200, headers=headers, content=b"").content == b""
    assert httpx.Response(204, headers=headers).content == b""

    resp_iter_empty_chunk = httpx.Response(200, headers=headers, content=iter([b""]))
    assert resp_iter_empty_chunk.read() == b""

    resp_iter_bytes_empty = httpx.Response(200, headers=headers, content=iter([b""]))
    assert b"".join(resp_iter_bytes_empty.iter_bytes()) == b""

    resp_iter_none = httpx.Response(200, headers=headers, content=iter(()))
    assert resp_iter_none.read() == b""

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(
                200, headers=headers, stream=_ChunkedSyncStream((b"",))
            )
        return httpx.Response(204, headers=headers, stream=_ChunkedSyncStream(()))

    with httpx.Client(
        transport=httpx.MockTransport(_handler), trust_env=False
    ) as client:
        head_resp = client.head("https://example.com/resource")
        assert head_resp.status_code == 200
        assert head_resp.content == b""
        with client.stream("HEAD", "https://example.com/resource") as head_stream:
            assert b"".join(head_stream.iter_bytes()) == b""

        no_content_resp = client.get("https://example.com/no-content")
        assert no_content_resp.status_code == 204
        assert no_content_resp.content == b""
        with client.stream("GET", "https://example.com/no-content") as nc_stream:
            assert b"".join(nc_stream.iter_bytes()) == b""


@pytest.mark.anyio
@pytest.mark.parametrize("encoding", _EMPTY_BODY_ENCODINGS)
async def test_pr13_empty_body_and_204_head_async(encoding: str) -> None:
    headers = {"Content-Encoding": encoding}

    resp_aiter_empty_chunk = httpx.Response(
        200, headers=headers, content=_async_iter_chunks((b"",))
    )
    assert await resp_aiter_empty_chunk.aread() == b""

    resp_aiter_bytes = httpx.Response(
        200, headers=headers, content=_async_iter_chunks((b"",))
    )
    assert b"".join([c async for c in resp_aiter_bytes.aiter_bytes()]) == b""

    resp_aiter_none = httpx.Response(
        200, headers=headers, content=_async_iter_chunks(())
    )
    assert await resp_aiter_none.aread() == b""

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(
                200, headers=headers, stream=_ChunkedAsyncStream((b"",))
            )
        return httpx.Response(204, headers=headers, stream=_ChunkedAsyncStream(()))

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_handler), trust_env=False
    ) as client:
        head_resp = await client.head("https://example.com/resource")
        assert head_resp.status_code == 200
        assert head_resp.content == b""
        async with client.stream("HEAD", "https://example.com/resource") as head_stream:
            assert b"".join([c async for c in head_stream.aiter_bytes()]) == b""

        no_content_resp = await client.get("https://example.com/no-content")
        assert no_content_resp.status_code == 204
        assert no_content_resp.content == b""
        async with client.stream("GET", "https://example.com/no-content") as nc_stream:
            assert b"".join([c async for c in nc_stream.aiter_bytes()]) == b""


def _multidecoder_valid_cases() -> list[typing.Any]:
    z_full = _zlib_full()
    chained_zlib = gzip.compress(z_full)
    chained_raw = gzip.compress(_raw_deflate_full())
    mid = len(z_full) // 2
    multi_member_outer = gzip.compress(z_full[:mid]) + gzip.compress(z_full[mid:])
    outer_empty_zlib = gzip.compress(zlib.compress(b""))
    outer_empty_raw = gzip.compress(b"\x03\x00")
    outer_zero_bytes = gzip.compress(b"")
    return [
        pytest.param(
            "deflate, gzip",
            chained_zlib,
            _SAMPLE_PAYLOAD,
            _split_chunks(chained_zlib, 7),
            id="deflate_gzip_zlib",
        ),
        pytest.param(
            "deflate, gzip",
            chained_raw,
            _SAMPLE_PAYLOAD,
            _split_chunks(chained_raw, 1),
            id="deflate_gzip_raw_1byte",
        ),
        pytest.param(
            "deflate, x-gzip",
            chained_zlib,
            _SAMPLE_PAYLOAD,
            _split_chunks(chained_zlib, 7),
            id="deflate_xgzip_zlib",
        ),
        pytest.param(
            "deflate, x-gzip",
            chained_raw,
            _SAMPLE_PAYLOAD,
            _split_chunks(chained_raw, 7),
            id="deflate_xgzip_raw",
        ),
        pytest.param(
            "deflate, , x-gzip",
            chained_zlib,
            _SAMPLE_PAYLOAD,
            _split_chunks(chained_zlib, 7),
            id="deflate_empty_token_xgzip",
        ),
        pytest.param(
            "deflate, gzip",
            multi_member_outer,
            _SAMPLE_PAYLOAD,
            _split_chunks(multi_member_outer, 9),
            id="deflate_multimember_outer_gzip",
        ),
        pytest.param(
            "deflate, gzip",
            outer_empty_zlib,
            b"",
            _split_chunks(outer_empty_zlib, 1),
            id="deflate_gzip_empty_zlib",
        ),
        pytest.param(
            "deflate, gzip",
            outer_empty_raw,
            b"",
            _split_chunks(outer_empty_raw, 1),
            id="deflate_gzip_empty_raw",
        ),
        pytest.param(
            "deflate, gzip",
            outer_zero_bytes,
            b"",
            _split_chunks(outer_zero_bytes, 3),
            id="deflate_gzip_empty_inner_bytes",
        ),
    ]


@pytest.mark.parametrize(
    ("encoding", "wire", "expected", "chunks"), _multidecoder_valid_cases()
)
def test_pr13_multidecoder_valid_eager_and_sync(
    encoding: str,
    wire: bytes,
    expected: bytes,
    chunks: tuple[bytes, ...],
) -> None:
    eager = httpx.Response(200, headers={"Content-Encoding": encoding}, content=wire)
    assert eager.content == expected

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Encoding": encoding},
            stream=_ChunkedSyncStream(chunks),
        )

    with httpx.Client(
        transport=httpx.MockTransport(_handler), trust_env=False
    ) as client:
        assert client.get("https://example.com/multi").content == expected
        with client.stream("GET", "https://example.com/multi") as s_resp:
            assert b"".join(s_resp.iter_bytes()) == expected
        with client.stream("GET", "https://example.com/multi") as c_resp:
            assert b"".join(c_resp.iter_bytes(chunk_size=16)) == expected


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("encoding", "wire", "expected", "chunks"), _multidecoder_valid_cases()
)
async def test_pr13_multidecoder_valid_async(
    encoding: str,
    wire: bytes,
    expected: bytes,
    chunks: tuple[bytes, ...],
) -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Encoding": encoding},
            stream=_ChunkedAsyncStream(chunks),
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_handler), trust_env=False
    ) as client:
        resp = await client.get("https://example.com/multi")
        assert resp.content == expected
        async with client.stream("GET", "https://example.com/multi") as s_resp:
            assert b"".join([c async for c in s_resp.aiter_bytes()]) == expected
        async with client.stream("GET", "https://example.com/multi") as c_resp:
            assert (
                b"".join([c async for c in c_resp.aiter_bytes(chunk_size=16)])
                == expected
            )


def _multidecoder_truncated_cases() -> list[typing.Any]:
    z_full = _zlib_full()
    raw_full = _raw_deflate_full()
    chained_full = gzip.compress(z_full)
    valid_outer_trunc_inner_zlib = gzip.compress(z_full[:-2])
    valid_outer_trunc_inner_half = gzip.compress(z_full[: len(z_full) // 2])
    valid_outer_trunc_inner_raw = gzip.compress(raw_full[: len(raw_full) // 2])
    valid_outer_1byte_inner = gzip.compress(b"\x78")
    cases: list[typing.Any] = []
    for enc_tag, encoding in (("gzip", "deflate, gzip"), ("xgzip", "deflate, x-gzip")):
        cases.extend(
            [
                pytest.param(
                    encoding,
                    chained_full[:-4],
                    _split_chunks(chained_full[:-4], 7),
                    id=f"{enc_tag}_trunc_outer_4",
                ),
                pytest.param(
                    encoding,
                    chained_full[:-1],
                    _split_chunks(chained_full[:-1], 1),
                    id=f"{enc_tag}_trunc_outer_1_1byte",
                ),
                pytest.param(
                    encoding,
                    b"\x1f",
                    (b"\x1f",),
                    id=f"{enc_tag}_trunc_outer_1byte_magic",
                ),
                pytest.param(
                    encoding,
                    valid_outer_trunc_inner_zlib,
                    _split_chunks(valid_outer_trunc_inner_zlib, 7),
                    id=f"{enc_tag}_trunc_inner_zlib",
                ),
                pytest.param(
                    encoding,
                    valid_outer_trunc_inner_half,
                    _split_chunks(valid_outer_trunc_inner_half, 5),
                    id=f"{enc_tag}_trunc_inner_mid",
                ),
                pytest.param(
                    encoding,
                    valid_outer_trunc_inner_raw,
                    _split_chunks(valid_outer_trunc_inner_raw, 1),
                    id=f"{enc_tag}_trunc_inner_raw_1byte",
                ),
                pytest.param(
                    encoding,
                    valid_outer_1byte_inner,
                    _split_chunks(valid_outer_1byte_inner, 7),
                    id=f"{enc_tag}_1byte_inner_garbage",
                ),
            ]
        )
    return cases


@pytest.mark.parametrize(
    ("encoding", "wire", "chunks"), _multidecoder_truncated_cases()
)
def test_pr13_multidecoder_truncated_raises_eager_and_sync(
    encoding: str,
    wire: bytes,
    chunks: tuple[bytes, ...],
) -> None:
    with pytest.raises(httpx.DecodingError):
        httpx.Response(200, headers={"Content-Encoding": encoding}, content=wire)

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Encoding": encoding},
            stream=_ChunkedSyncStream(chunks),
        )

    with httpx.Client(
        transport=httpx.MockTransport(_handler), trust_env=False
    ) as client:
        with pytest.raises(httpx.DecodingError):
            client.get("https://example.com/multi-trunc")
        with pytest.raises(httpx.DecodingError):
            with client.stream("GET", "https://example.com/multi-trunc") as s_resp:
                b"".join(s_resp.iter_bytes())


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("encoding", "wire", "chunks"), _multidecoder_truncated_cases()
)
async def test_pr13_multidecoder_truncated_raises_async(
    encoding: str,
    wire: bytes,
    chunks: tuple[bytes, ...],
) -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Encoding": encoding},
            stream=_ChunkedAsyncStream(chunks),
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_handler), trust_env=False
    ) as client:
        with pytest.raises(httpx.DecodingError):
            await client.get("https://example.com/multi-trunc")
        with pytest.raises(httpx.DecodingError):
            async with client.stream(
                "GET", "https://example.com/multi-trunc"
            ) as s_resp:
                b"".join([c async for c in s_resp.aiter_bytes()])


def _flush_error_close_cases() -> list[typing.Any]:
    return [
        pytest.param("gzip", _gzip_full()[:-4], id="gzip_missing_trailer"),
        pytest.param("gzip", b"\x1f", id="gzip_1byte_magic"),
        pytest.param("x-gzip", _gzip_full()[:-4], id="xgzip_missing_trailer"),
        pytest.param("deflate", _zlib_full()[:-2], id="deflate_missing_adler"),
        pytest.param("deflate", _raw_deflate_full()[:-1], id="deflate_raw_missing_eob"),
        pytest.param("deflate", b"\x78", id="deflate_1byte_78"),
        pytest.param(
            "deflate, gzip",
            gzip.compress(_zlib_full()[:-2]),
            id="multi_trunc_inner",
        ),
        pytest.param(
            "deflate, x-gzip",
            gzip.compress(_zlib_full())[:-4],
            id="multi_xgzip_trunc_outer",
        ),
    ]


@pytest.mark.parametrize(("encoding", "wire"), _flush_error_close_cases())
def test_pr13_sync_stream_closed_on_flush_decoding_error(
    encoding: str,
    wire: bytes,
) -> None:
    chunks = _split_chunks(wire, 7)

    # 1. Direct Response.read()
    s_read = _ChunkedSyncStream(chunks)
    r_read = httpx.Response(200, headers={"Content-Encoding": encoding}, stream=s_read)
    assert r_read.is_closed is False
    with pytest.raises(httpx.DecodingError):
        r_read.read()
    assert r_read.is_closed is True
    assert s_read.closed is True

    # 2. Direct Response.iter_bytes(chunk_size=None)
    s_iter = _ChunkedSyncStream(chunks)
    r_iter = httpx.Response(200, headers={"Content-Encoding": encoding}, stream=s_iter)
    assert r_iter.is_closed is False
    with pytest.raises(httpx.DecodingError):
        b"".join(r_iter.iter_bytes())
    assert r_iter.is_closed is True
    assert s_iter.closed is True

    # 3. Direct Response.iter_bytes(chunk_size=16)
    s_chunked = _ChunkedSyncStream(chunks)
    r_chunked = httpx.Response(
        200, headers={"Content-Encoding": encoding}, stream=s_chunked
    )
    assert r_chunked.is_closed is False
    with pytest.raises(httpx.DecodingError):
        b"".join(r_chunked.iter_bytes(chunk_size=16))
    assert r_chunked.is_closed is True
    assert s_chunked.closed is True

    # 4. Direct Response.iter_text()
    s_text = _ChunkedSyncStream(chunks)
    r_text = httpx.Response(200, headers={"Content-Encoding": encoding}, stream=s_text)
    assert r_text.is_closed is False
    with pytest.raises(httpx.DecodingError):
        "".join(r_text.iter_text())
    assert r_text.is_closed is True
    assert s_text.closed is True

    # 5. Client.get() & Client.stream() — closed immediately on flush error
    tracked_streams: list[_ChunkedSyncStream] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        stream = _ChunkedSyncStream(chunks)
        tracked_streams.append(stream)
        return httpx.Response(
            200, headers={"Content-Encoding": encoding}, stream=stream
        )

    with httpx.Client(
        transport=httpx.MockTransport(_handler), trust_env=False
    ) as client:
        with pytest.raises(httpx.DecodingError):
            client.get("https://example.com/flush-err")
        assert tracked_streams[-1].closed is True

        with client.stream("GET", "https://example.com/flush-err") as c_resp:
            with pytest.raises(httpx.DecodingError):
                b"".join(c_resp.iter_bytes())
            assert c_resp.is_closed is True
            assert tracked_streams[-1].closed is True

        with client.stream("GET", "https://example.com/flush-err") as c_chunked:
            with pytest.raises(httpx.DecodingError):
                b"".join(c_chunked.iter_bytes(chunk_size=16))
            assert c_chunked.is_closed is True
            assert tracked_streams[-1].closed is True


@pytest.mark.anyio
@pytest.mark.parametrize(("encoding", "wire"), _flush_error_close_cases())
async def test_pr13_async_stream_closed_on_flush_decoding_error(
    encoding: str,
    wire: bytes,
) -> None:
    chunks = _split_chunks(wire, 7)

    # 1. Direct Response.aread()
    s_read = _ChunkedAsyncStream(chunks)
    r_read = httpx.Response(200, headers={"Content-Encoding": encoding}, stream=s_read)
    assert r_read.is_closed is False
    with pytest.raises(httpx.DecodingError):
        await r_read.aread()
    assert r_read.is_closed is True
    assert s_read.closed is True

    # 2. Direct Response.aiter_bytes(chunk_size=None)
    s_iter = _ChunkedAsyncStream(chunks)
    r_iter = httpx.Response(200, headers={"Content-Encoding": encoding}, stream=s_iter)
    assert r_iter.is_closed is False
    with pytest.raises(httpx.DecodingError):
        b"".join([c async for c in r_iter.aiter_bytes()])
    assert r_iter.is_closed is True
    assert s_iter.closed is True

    # 3. Direct Response.aiter_bytes(chunk_size=16)
    s_chunked = _ChunkedAsyncStream(chunks)
    r_chunked = httpx.Response(
        200, headers={"Content-Encoding": encoding}, stream=s_chunked
    )
    assert r_chunked.is_closed is False
    with pytest.raises(httpx.DecodingError):
        b"".join([c async for c in r_chunked.aiter_bytes(chunk_size=16)])
    assert r_chunked.is_closed is True
    assert s_chunked.closed is True

    # 4. Direct Response.aiter_text()
    s_text = _ChunkedAsyncStream(chunks)
    r_text = httpx.Response(200, headers={"Content-Encoding": encoding}, stream=s_text)
    assert r_text.is_closed is False
    with pytest.raises(httpx.DecodingError):
        "".join([t async for t in r_text.aiter_text()])
    assert r_text.is_closed is True
    assert s_text.closed is True

    # 5. AsyncClient.get() & AsyncClient.stream() — closed immediately on flush error
    tracked_streams: list[_ChunkedAsyncStream] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        stream = _ChunkedAsyncStream(chunks)
        tracked_streams.append(stream)
        return httpx.Response(
            200, headers={"Content-Encoding": encoding}, stream=stream
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_handler), trust_env=False
    ) as client:
        with pytest.raises(httpx.DecodingError):
            await client.get("https://example.com/flush-err")
        assert tracked_streams[-1].closed is True

        async with client.stream("GET", "https://example.com/flush-err") as c_resp:
            with pytest.raises(httpx.DecodingError):
                b"".join([c async for c in c_resp.aiter_bytes()])
            assert c_resp.is_closed is True
            assert tracked_streams[-1].closed is True

        async with client.stream("GET", "https://example.com/flush-err") as c_chunked:
            with pytest.raises(httpx.DecodingError):
                b"".join([c async for c in c_chunked.aiter_bytes(chunk_size=16)])
            assert c_chunked.is_closed is True
            assert tracked_streams[-1].closed is True


# ---------------------------------------------------------------------------
# Part 3: RFC 9110 `x-gzip` Alias & Unsupported Outer/Mixed Content-Encoding
# ---------------------------------------------------------------------------

_XGZIP_AND_EMPTY_TOKEN_HEADERS: tuple[str, ...] = (
    "x-gzip",
    "X-GZIP",
    "X-Gzip",
    " x-gzip ",
    "\tx-gzip\t",
    "gzip, ",
    ", gzip",
    ", , x-gzip , ",
    "x-gzip, identity",
    "identity, x-gzip",
)


@pytest.mark.parametrize("header_value", _XGZIP_AND_EMPTY_TOKEN_HEADERS)
def test_pr13_xgzip_and_empty_encoding_tokens_eager_and_sync(
    header_value: str,
) -> None:
    gz = _gzip_full()
    multi_gz = gzip.compress(_MULTI_GZIP_PART_1) + gzip.compress(_MULTI_GZIP_PART_2)
    eager = httpx.Response(200, headers={"Content-Encoding": header_value}, content=gz)
    assert eager.content == _SAMPLE_PAYLOAD

    eager_multi = httpx.Response(
        200, headers={"Content-Encoding": header_value}, content=multi_gz
    )
    assert eager_multi.content == _MULTI_GZIP_PART_1 + _MULTI_GZIP_PART_2

    with pytest.raises(httpx.DecodingError):
        httpx.Response(200, headers={"Content-Encoding": header_value}, content=gz[:-4])

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/trunc":
            payload = gz[:-4]
        elif request.url.path == "/multi":
            payload = multi_gz
        else:
            payload = gz
        return httpx.Response(
            200,
            headers={"Content-Encoding": header_value},
            stream=_ChunkedSyncStream(_split_chunks(payload, 9)),
        )

    with httpx.Client(
        transport=httpx.MockTransport(_handler), trust_env=False
    ) as client:
        assert client.get("https://example.com/xgzip").content == _SAMPLE_PAYLOAD
        with client.stream("GET", "https://example.com/xgzip") as s_resp:
            assert b"".join(s_resp.iter_bytes()) == _SAMPLE_PAYLOAD
        assert (
            client.get("https://example.com/multi").content
            == _MULTI_GZIP_PART_1 + _MULTI_GZIP_PART_2
        )
        with pytest.raises(httpx.DecodingError):
            client.get("https://example.com/trunc")
        with pytest.raises(httpx.DecodingError):
            with client.stream("GET", "https://example.com/trunc") as t_resp:
                b"".join(t_resp.iter_bytes())


@pytest.mark.anyio
@pytest.mark.parametrize("header_value", _XGZIP_AND_EMPTY_TOKEN_HEADERS)
async def test_pr13_xgzip_and_empty_encoding_tokens_async(header_value: str) -> None:
    gz = _gzip_full()
    multi_gz = gzip.compress(_MULTI_GZIP_PART_1) + gzip.compress(_MULTI_GZIP_PART_2)

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/trunc":
            payload = gz[:-4]
        elif request.url.path == "/multi":
            payload = multi_gz
        else:
            payload = gz
        return httpx.Response(
            200,
            headers={"Content-Encoding": header_value},
            stream=_ChunkedAsyncStream(_split_chunks(payload, 9)),
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_handler), trust_env=False
    ) as client:
        resp = await client.get("https://example.com/xgzip")
        assert resp.content == _SAMPLE_PAYLOAD
        async with client.stream("GET", "https://example.com/xgzip") as s_resp:
            assert b"".join([c async for c in s_resp.aiter_bytes()]) == _SAMPLE_PAYLOAD
        multi_resp = await client.get("https://example.com/multi")
        assert multi_resp.content == _MULTI_GZIP_PART_1 + _MULTI_GZIP_PART_2
        with pytest.raises(httpx.DecodingError):
            await client.get("https://example.com/trunc")
        with pytest.raises(httpx.DecodingError):
            async with client.stream("GET", "https://example.com/trunc") as t_resp:
                b"".join([c async for c in t_resp.aiter_bytes()])


def test_pr13_multiple_content_encoding_headers_deflate_xgzip_sync() -> None:
    wire = gzip.compress(_zlib_full())
    trunc_wire = wire[:-4]
    headers = [("Content-Encoding", "deflate"), ("Content-Encoding", "x-gzip")]
    assert httpx.Response(200, headers=headers, content=wire).content == _SAMPLE_PAYLOAD
    with pytest.raises(httpx.DecodingError):
        httpx.Response(200, headers=headers, content=trunc_wire)

    def _handler(request: httpx.Request) -> httpx.Response:
        payload = trunc_wire if request.url.path == "/trunc" else wire
        return httpx.Response(
            200,
            headers=headers,
            stream=_ChunkedSyncStream(_split_chunks(payload, 7)),
        )

    with httpx.Client(
        transport=httpx.MockTransport(_handler), trust_env=False
    ) as client:
        assert client.get("https://example.com/multi-hdr").content == _SAMPLE_PAYLOAD
        with client.stream("GET", "https://example.com/multi-hdr") as s_resp:
            assert b"".join(s_resp.iter_bytes()) == _SAMPLE_PAYLOAD
        with pytest.raises(httpx.DecodingError):
            client.get("https://example.com/trunc")


@pytest.mark.anyio
async def test_pr13_multiple_content_encoding_headers_deflate_xgzip_async() -> None:
    wire = gzip.compress(_zlib_full())
    trunc_wire = wire[:-4]
    headers = [("Content-Encoding", "deflate"), ("Content-Encoding", "x-gzip")]

    def _handler(request: httpx.Request) -> httpx.Response:
        payload = trunc_wire if request.url.path == "/trunc" else wire
        return httpx.Response(
            200,
            headers=headers,
            stream=_ChunkedAsyncStream(_split_chunks(payload, 7)),
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_handler), trust_env=False
    ) as client:
        resp = await client.get("https://example.com/multi-hdr")
        assert resp.content == _SAMPLE_PAYLOAD
        async with client.stream("GET", "https://example.com/multi-hdr") as s_resp:
            assert b"".join([c async for c in s_resp.aiter_bytes()]) == _SAMPLE_PAYLOAD
        with pytest.raises(httpx.DecodingError):
            await client.get("https://example.com/trunc")


def test_pr13_default_accept_encoding_excludes_xgzip_sync() -> None:
    assert ACCEPT_ENCODING == "gzip, deflate, br, zstd"
    assert "x-gzip" not in SUPPORTED_DECODERS
    seen_accept_encoding: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_accept_encoding.append(request.headers["accept-encoding"])
        return httpx.Response(200, content=b"ok")

    with httpx.Client(
        transport=httpx.MockTransport(_handler), trust_env=False
    ) as client:
        assert client.headers["accept-encoding"] == "gzip, deflate, br, zstd"
        resp = client.get("https://example.com/accept-encoding")
    assert resp.status_code == 200
    assert seen_accept_encoding == ["gzip, deflate, br, zstd"]
    assert "x-gzip" not in seen_accept_encoding[0]


@pytest.mark.anyio
async def test_pr13_default_accept_encoding_excludes_xgzip_async() -> None:
    assert ACCEPT_ENCODING == "gzip, deflate, br, zstd"
    assert "x-gzip" not in SUPPORTED_DECODERS
    seen_accept_encoding: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_accept_encoding.append(request.headers["accept-encoding"])
        return httpx.Response(200, content=b"ok")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_handler), trust_env=False
    ) as client:
        assert client.headers["accept-encoding"] == "gzip, deflate, br, zstd"
        resp = await client.get("https://example.com/accept-encoding")
    assert resp.status_code == 200
    assert seen_accept_encoding == ["gzip, deflate, br, zstd"]
    assert "x-gzip" not in seen_accept_encoding[0]


def _unsupported_encoding_cases() -> list[typing.Any]:
    gz_inner = gzip.compress(b"inner-custom-encoded-payload")
    zlib_inner = zlib.compress(b"inner-deflate-payload")
    return [
        pytest.param(
            [("Content-Encoding", "gzip, custom-outer")],
            b"custom-outer-opaque-wire-bytes-not-gzip",
            id="gzip_then_custom_outer_opaque",
        ),
        pytest.param(
            [("Content-Encoding", "gzip, custom-outer")],
            gz_inner,
            id="gzip_then_custom_outer_valid_gzip_untouched",
        ),
        pytest.param(
            [("Content-Encoding", "custom-inner, gzip")],
            gz_inner,
            id="custom_inner_then_gzip",
        ),
        pytest.param(
            [("Content-Encoding", "x-gzip, custom-outer")],
            b"custom-outer-wrapping-x-gzip-wire-bytes",
            id="xgzip_then_custom_outer",
        ),
        pytest.param(
            [("Content-Encoding", "custom-inner, x-gzip")],
            gz_inner,
            id="custom_inner_then_xgzip",
        ),
        pytest.param(
            [("Content-Encoding", "deflate, custom-middle, gzip")],
            gz_inner,
            id="deflate_custom_middle_gzip",
        ),
        pytest.param(
            [("Content-Encoding", "deflate, unknown")],
            zlib_inner,
            id="deflate_then_unknown_valid_zlib_untouched",
        ),
        pytest.param(
            [("Content-Encoding", "identity, unknown")],
            b"identity-then-unknown-wire-bytes",
            id="identity_then_unknown",
        ),
        pytest.param(
            [("Content-Encoding", "unknown")],
            b"raw-unknown-encoding-wire-bytes",
            id="unknown_single",
        ),
        pytest.param(
            [("Content-Encoding", "")],
            b"empty-content-encoding-header-wire-bytes",
            id="empty_header_value",
        ),
        pytest.param(
            [("Content-Encoding", " , , ")],
            b"comma-only-content-encoding-wire-bytes",
            id="comma_only_empty_tokens",
        ),
        pytest.param(
            [("Content-Encoding", "custom-inner"), ("Content-Encoding", "gzip")],
            gz_inner,
            id="multi_header_custom_inner_and_gzip",
        ),
        pytest.param(
            [("Content-Encoding", "gzip"), ("Content-Encoding", "custom-outer")],
            gz_inner,
            id="multi_header_gzip_and_custom_outer",
        ),
    ]


@pytest.mark.parametrize(("headers", "wire"), _unsupported_encoding_cases())
def test_pr13_unsupported_outer_or_mixed_encoding_untouched_eager_and_sync(
    headers: list[tuple[str, str]],
    wire: bytes,
) -> None:
    eager = httpx.Response(200, headers=headers, content=wire)
    assert eager.content == wire

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers=headers,
            stream=_ChunkedSyncStream(_split_chunks(wire, 7)),
        )

    with httpx.Client(
        transport=httpx.MockTransport(_handler), trust_env=False
    ) as client:
        assert client.get("https://example.com/unsupported").content == wire
        with client.stream("GET", "https://example.com/unsupported") as s_resp:
            assert b"".join(s_resp.iter_bytes()) == wire
        with client.stream("GET", "https://example.com/unsupported") as c_resp:
            assert b"".join(c_resp.iter_bytes(chunk_size=16)) == wire


@pytest.mark.anyio
@pytest.mark.parametrize(("headers", "wire"), _unsupported_encoding_cases())
async def test_pr13_unsupported_outer_or_mixed_encoding_untouched_async(
    headers: list[tuple[str, str]],
    wire: bytes,
) -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers=headers,
            stream=_ChunkedAsyncStream(_split_chunks(wire, 7)),
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_handler), trust_env=False
    ) as client:
        resp = await client.get("https://example.com/unsupported")
        assert resp.content == wire
        async with client.stream("GET", "https://example.com/unsupported") as s_resp:
            assert b"".join([c async for c in s_resp.aiter_bytes()]) == wire
        async with client.stream("GET", "https://example.com/unsupported") as c_resp:
            assert (
                b"".join([c async for c in c_resp.aiter_bytes(chunk_size=16)]) == wire
            )
