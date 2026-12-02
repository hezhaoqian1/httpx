from __future__ import annotations

import io
import tempfile
import types
import typing

import pytest

import httpx
from httpx._multipart import (
    DataField,
    FileField,
    MultipartStream,
    _format_form_param,
)


def _reference_iter_chunks(stream: MultipartStream) -> list[bytes]:
    """Exact pre-PR-33D chunk-coalescing reference for differential testing."""
    boundary_prefix = b"--%s\r\n" % stream.boundary
    buf: list[bytes] = []
    buf_len = 0
    chunk_size = stream.CHUNK_SIZE
    out: list[bytes] = []

    for field in stream.fields:
        buf.append(boundary_prefix)
        buf_len += len(boundary_prefix)
        for chunk in field.render():
            if not chunk:
                continue
            if len(chunk) >= chunk_size:
                if buf:
                    out.append(b"".join(buf))
                    buf.clear()
                    buf_len = 0
                out.append(chunk)
            else:
                buf.append(chunk)
                buf_len += len(chunk)
                if buf_len >= chunk_size:
                    out.append(b"".join(buf))
                    buf.clear()
                    buf_len = 0
        buf.append(b"\r\n")
        buf_len += 2

    buf.append(b"--%s--\r\n" % stream.boundary)
    out.append(b"".join(buf))
    return out


class _StrSubclass(str):
    pass


class _BytesSubclass(bytes):
    pass


class _SeeklessBytesReader:
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = list(chunks)
        self._idx = 0

    def read(self, size: int = -1) -> bytes:
        if self._idx >= len(self._chunks):
            return b""
        chunk = self._chunks[self._idx]
        self._idx += 1
        return chunk


class _StrChunkReader:
    def __init__(self, chunks: list[str]) -> None:
        self._chunks = list(chunks)
        self._idx = 0

    def seek(self, pos: int) -> int:
        self._idx = pos
        return pos

    def read(self, size: int = -1) -> str:
        if self._idx >= len(self._chunks):
            return ""
        chunk = self._chunks[self._idx]
        self._idx += 1
        return chunk


class _BrokenSeekReader:
    def __init__(self, data: bytes) -> None:
        self._data = data
        self._done = False

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        raise OSError("not seekable")

    def read(self, size: int = -1) -> bytes:
        if self._done:
            return b""
        self._done = True
        return self._data


class _CustomRenderDataField(DataField):
    def __init__(self, name: str, parts: list[bytes]) -> None:
        super().__init__(name, "placeholder")
        self._parts = parts

    def get_length(self) -> int:
        return sum(len(p) for p in self._parts)

    def render(self) -> typing.Iterator[bytes]:
        yield from self._parts


class _SubclassMultipartStream(MultipartStream):
    def _iter_fields(
        self, data: typing.Any, files: typing.Any
    ) -> typing.Iterator[FileField | DataField]:
        yield from super()._iter_fields(data, files)


def _echo_handler(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200,
        headers={
            "X-CL": request.headers.get("Content-Length", ""),
            "X-TE": request.headers.get("Transfer-Encoding", ""),
            "X-CT": request.headers["Content-Type"],
        },
        content=request.read(),
    )


async def _async_echo_handler(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200,
        headers={
            "X-CL": request.headers.get("Content-Length", ""),
            "X-TE": request.headers.get("Transfer-Encoding", ""),
            "X-CT": request.headers["Content-Type"],
        },
        content=await request.aread(),
    )


# ---------------------------------------------------------------------------
# 1. Exhaustive boundary byte validation parity (all 256 byte values + empty)
# ---------------------------------------------------------------------------


def test_pr33d_boundary_validation_exact_256_byte_parity() -> None:
    with pytest.raises(ValueError, match="Invalid multipart boundary"):
        MultipartStream(data={}, files={}, boundary=b"")

    http_delimiters = b'(),/:;<=>?@[\\]{}"'
    for byte_val in range(256):
        candidate = b"ok" + bytes([byte_val]) + b"end"
        expected_invalid = (
            byte_val <= 0x20 or byte_val >= 0x7F or byte_val in http_delimiters
        )
        if expected_invalid:
            with pytest.raises(ValueError, match="Invalid multipart boundary"):
                MultipartStream(data={}, files={}, boundary=candidate)
        else:
            stream = MultipartStream(data={}, files={}, boundary=candidate)
            assert stream.boundary == candidate
            assert (
                stream.content_type
                == f"multipart/form-data; boundary={candidate.decode('ascii')}"
            )
            body = b"".join(stream)
            assert body == b"--" + candidate + b"--\r\n"
            assert stream.get_content_length() == len(body)


# ---------------------------------------------------------------------------
# 2. Exhaustive _format_form_param & header value validation parity
# ---------------------------------------------------------------------------


def test_pr33d_format_form_param_exact_ascii_and_unicode_parity() -> None:
    expected_map = {'"': "%22", "\\": "\\\\", "\x7f": "%7F"}
    expected_map.update({chr(c): f"%{c:02X}" for c in range(0x1F + 1) if c != 0x1B})

    for cp in list(range(128)) + [0x0085, 0x00E9, 0x2028, 0x65E5, 0x1F600]:
        ch = chr(cp)
        raw = f"pre{ch}post"
        expected_val = "".join(expected_map.get(c, c) for c in raw)
        expected_bytes = f'filename="{expected_val}"'.encode("utf-8")
        assert _format_form_param("filename", raw) == expected_bytes
        assert _format_form_param("name", raw) == f'name="{expected_val}"'.encode(
            "utf-8"
        )

        # Verify DataField.render_headers() and FileField.render_headers() match.
        df = DataField(raw, "v")
        assert df.render_headers() == (
            b"Content-Disposition: form-data; "
            + _format_form_param("name", raw)
            + b"\r\n\r\n"
        )
        ff = FileField(raw, (raw, b"x", "text/plain"))
        assert ff.render_headers() == (
            b"Content-Disposition: form-data; "
            + _format_form_param("name", raw)
            + b"; "
            + _format_form_param("filename", raw)
            + b"\r\nContent-Type: text/plain\r\n\r\n"
        )

    # Explicit ESC (\x1b) preservation check + clean Unicode fast path
    assert _format_form_param("name", "esc\x1bkeep") == b'name="esc\x1bkeep"'
    assert _format_form_param(
        "filename", "café-日本語.txt"
    ) == 'filename="café-日本語.txt"'.encode("utf-8")


def test_pr33d_filefield_header_value_validation_fast_and_full_paths() -> None:
    for cp in list(range(256)) + [0x2028, 0x65E5]:
        ch = chr(cp)
        val = f"text/plain; x={ch}"
        expected_invalid = (cp < 0x20 and cp != 0x09) or cp == 0x7F

        # (a) No 4th-tuple headers (fast path)
        if expected_invalid:
            with pytest.raises(ValueError, match="Invalid multipart header value"):
                FileField("f", ("a.txt", b"x", val))
            with pytest.raises(ValueError, match="Invalid multipart header value"):
                FileField("f", ("a.txt", b"x", val, {}))
            with pytest.raises(ValueError, match="Invalid multipart header value"):
                FileField("f", ("a.txt", b"x", val, {"X-Meta": "ok"}))
            with pytest.raises(ValueError, match="Invalid multipart header value"):
                FileField("f", ("a.txt", b"x", "text/plain", {"X-Meta": val}))
        else:
            f_fast = FileField("f", ("a.txt", b"x", val))
            assert f_fast.headers == {"Content-Type": val}
            f_empty = FileField("f", ("a.txt", b"x", val, {}))
            assert f_empty.headers == {"Content-Type": val}
            f_full = FileField(
                "f", ("a.txt", b"x", val, types.MappingProxyType({"X-Meta": val}))
            )
            assert f_full.headers == {"X-Meta": val, "Content-Type": val}

    # 4th-tuple Content-Type overrides 3rd-tuple content_type (even if 3rd is dirty)
    override = FileField(
        "f", ("a.txt", b"x", "text/plain\r\nBad: 1", {"content-type": "image/png"})
    )
    assert override.headers == {"content-type": "image/png"}
    assert override.render_headers() == (
        b'Content-Disposition: form-data; name="f"; filename="a.txt"\r\n'
        b"content-type: image/png\r\n\r\n"
    )

    # 0 headers (filename=None, no content_type), 1 header, and 2 headers rendering
    f0 = FileField("f", (None, b"x"))
    assert f0.headers == {}
    assert f0.render_headers() == b'Content-Disposition: form-data; name="f"\r\n\r\n'

    f2 = FileField("f", ("a.txt", b"x", "text/plain", {"X-A": "1", "X-B": "2"}))
    assert f2.render_headers() == (
        b'Content-Disposition: form-data; name="f"; filename="a.txt"\r\n'
        b"X-A: 1\r\nX-B: 2\r\nContent-Type: text/plain\r\n\r\n"
    )


# ---------------------------------------------------------------------------
# 3. DataField & FileField __slots__, type checks, BytesIO cursor & render()
# ---------------------------------------------------------------------------


def test_pr33d_slots_datafield_and_filefield_contracts() -> None:
    df_str = DataField("k", "hello")
    df_bytes = DataField("kb", b"raw")
    df_sub_str = DataField(_StrSubclass("ks"), _StrSubclass("sub"))
    df_sub_bytes = DataField("ksb", _BytesSubclass(b"subb"))
    df_int = DataField("ki", 42)
    df_bool = DataField("kf", False)
    df_none = DataField("kn", None)

    assert not hasattr(df_str, "__dict__")
    assert df_sub_str.value == "sub"
    assert df_sub_bytes.value == b"subb"
    assert df_int.value == "42"
    assert df_bool.value == "false"
    assert df_none.value == ""

    # Cached render_headers / render_data + get_length + render direct calls
    h1 = df_str.render_headers()
    h2 = df_str.render_headers()
    assert h1 is h2
    d1 = df_str.render_data()
    d2 = df_str.render_data()
    assert d1 is d2
    assert df_str.get_length() == len(h1) + len(d1)
    assert list(df_str.render()) == [h1, d1]
    assert df_bytes.render_data() == b"raw"

    # FileField __slots__ + BytesIO cursor preservation (0, >0, past EOF, empty, closed)
    ff_slot = FileField("u", ("a.bin", b"abc"))
    assert not hasattr(ff_slot, "__dict__")

    for initial_pos in (0, 3, 25):
        bio = io.BytesIO(b"0123456789")
        bio.seek(initial_pos)
        ff_bio = FileField("u", ("a.bin", bio, "application/octet-stream"))
        assert ff_bio.get_length() == len(ff_bio.render_headers()) + 10
        assert bio.tell() == initial_pos
        assert list(ff_bio.render()) == [ff_bio.render_headers(), b"0123456789"]

    empty_bio = io.BytesIO(b"")
    ff_empty = FileField("u", ("e.bin", empty_bio, "application/octet-stream"))
    assert ff_empty.get_length() == len(ff_empty.render_headers())
    assert empty_bio.tell() == 0

    closed_bio = io.BytesIO(b"closed")
    ff_closed = FileField("u", ("c.bin", closed_bio, "application/octet-stream"))
    closed_bio.close()
    assert ff_closed.get_length() is None
    with pytest.raises(ValueError, match="closed"):
        list(ff_closed.render())

    # str / bytes subclasses + bytearray / memoryview snapshot + direct render_data()
    ff_str = FileField("u", ("s.txt", "café", "text/plain"))
    assert ff_str.get_length() == len(ff_str.render_headers()) + len("café".encode())
    assert list(ff_str.render()) == [ff_str.render_headers(), "café".encode()]

    ff_sub_b = FileField("u", ("sb.bin", _BytesSubclass(b"xyz")))
    assert list(ff_sub_b.render_data()) == [b"xyz"]

    ba = bytearray(b"snap")
    ff_ba = FileField("u", ("ba.bin", typing.cast(typing.Any, ba)))
    ba[:] = b"XXXX"
    assert list(ff_ba.render_data()) == [b"snap"]

    # Direct FileField.render_data() on seekable real file, OSError-seek, str-chunks
    with tempfile.TemporaryFile() as tmpf:
        tmpf.write(b"disk-bytes")
        ff_disk = FileField("u", ("d.bin", tmpf, "application/octet-stream"))
        assert list(ff_disk.render_data()) == [b"disk-bytes"]

    ff_broken_seek = FileField(
        "u",
        (
            "ns.bin",
            typing.cast(typing.Any, _BrokenSeekReader(b"once")),
            "application/octet-stream",
        ),
    )
    assert ff_broken_seek.get_length() is None
    assert list(ff_broken_seek.render_data()) == [b"once"]

    ff_str_reader = FileField(
        "u",
        (
            "sr.txt",
            typing.cast(typing.Any, _StrChunkReader(["hel", "lo"])),
            "text/plain",
        ),
    )
    assert list(ff_str_reader.render_data()) == [b"hel", b"lo"]


# ---------------------------------------------------------------------------
# 4. Differential chunk-for-chunk parity, edge thresholds & subclass fallback
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr33d_multipart_chunk_for_chunk_differential_and_subclasses() -> None:
    boundary = b"PR33D-DIFF-BOUNDARY"
    cs = MultipartStream.CHUNK_SIZE

    # (a) Rich mixed stream: small/large/empty DataFields + bytes/str/BytesIO FileFields
    bio_offset = io.BytesIO(b"offset-payload-data")
    bio_offset.seek(7)
    stream_mixed = MultipartStream(
        data={
            "empty": "",
            "clean": "hello",
            'dirty"\\': "val\r\n",
            "multi": ["m1", "m2"],
            "huge_data": "D" * (cs + 33),
        },
        files=[
            ("b_small", ("s.bin", b"small", "application/octet-stream")),
            ("s_small", ("s.txt", "café", "text/plain")),
            ("b_large", ("lb.bin", b"L" * (cs + 11), "application/octet-stream")),
            ("s_large", ("ls.txt", "S" * (cs + 5), "text/plain")),
            ("bio_off", ("off.bin", bio_offset, "application/octet-stream")),
            ("bio_big", ("big.bin", io.BytesIO(b"B" * (2 * cs + 9)))),
            ("bio_zero", ("z.bin", io.BytesIO(b""), "application/octet-stream")),
        ],
        boundary=boundary,
    )
    # Iterate BEFORE get_headers() to cover uncached paths, then verify get_headers()
    sync_chunks = list(stream_mixed)
    ref_chunks = _reference_iter_chunks(stream_mixed)
    assert sync_chunks == ref_chunks

    async_chunks = [c async for c in stream_mixed]
    assert async_chunks == ref_chunks

    expected_len = stream_mixed.get_content_length()
    assert expected_len == sum(len(c) for c in sync_chunks)
    assert stream_mixed.get_headers()["Content-Length"] == str(expected_len)

    # (b) File-like FileField with >= CHUNK_SIZE header (h_len >= chunk_size)
    #     and another where buf_len + h_len >= chunk_size right after headers
    huge_header_stream = MultipartStream(
        data={"pad": "P" * (cs - 80)},
        files=[
            (
                "cross",
                (
                    "cross.bin",
                    io.BytesIO(b"tail"),
                    "application/octet-stream",
                    {"X-Pad": "H" * 128},
                ),
            ),
            (
                "huge_hdr",
                (
                    "huge.bin",
                    io.BytesIO(b"body"),
                    "application/octet-stream",
                    {"X-Huge": "X" * cs},
                ),
            ),
        ],
        boundary=boundary,
    )
    assert list(huge_header_stream) == _reference_iter_chunks(huge_header_stream)
    assert sum(len(c) for c in huge_header_stream) == (
        huge_header_stream.get_content_length()
    )

    # (c) Seekless duck reader + str-chunk reader inside MultipartStream.iter_chunks()
    duck_stream = MultipartStream(
        data={},
        files=[
            (
                "seekless",
                (
                    "sl.bin",
                    typing.cast(typing.Any, _SeeklessBytesReader([b"abc", b"def"])),
                    "application/octet-stream",
                ),
            ),
            (
                "strchunks",
                (
                    "sc.txt",
                    typing.cast(typing.Any, _StrChunkReader(["hi", "!"])),
                    "text/plain",
                ),
            ),
        ],
        boundary=boundary,
    )
    assert duck_stream.get_content_length() is None
    assert duck_stream.get_headers()["Transfer-Encoding"] == "chunked"
    duck_body = b"".join(duck_stream)
    assert b"\r\n\r\nabcdef\r\n" in duck_body
    assert b"\r\n\r\nhi!\r\n" in duck_body

    # (d) Custom DataField subclass overriding .render() (empty, small, 2x large chunks)
    custom_stream = MultipartStream(data={}, files={}, boundary=boundary)
    custom_stream.fields = [
        _CustomRenderDataField(
            "custom",
            [
                b"",
                b"hdr:",
                b"A" * cs,
                b"B" * cs,
                b"C" * (cs // 2),
                b"D" * (cs // 2 + 16),
            ],
        )
    ]
    assert list(custom_stream) == _reference_iter_chunks(custom_stream)
    assert sum(len(c) for c in custom_stream) == custom_stream.get_content_length()

    # (e) MultipartStream subclass using _iter_fields() (scalar/list & dict/list)
    sub_dict = _SubclassMultipartStream(
        data={"a": "1", "b": ["2", "3"]},
        files={"f": ("a.txt", b"hello")},
        boundary=boundary,
    )
    assert list(sub_dict) == _reference_iter_chunks(sub_dict)

    sub_empty_and_list = _SubclassMultipartStream(
        data={},
        files=[("f", ("a.txt", b"world"))],
        boundary=boundary,
    )
    assert list(sub_empty_and_list) == _reference_iter_chunks(sub_empty_and_list)

    # (f) End-to-end Sync & AsyncClient parity
    with httpx.Client(
        transport=httpx.MockTransport(_echo_handler), trust_env=False
    ) as sc:
        sr = sc.post(
            "https://upload.test/pr33d",
            headers={"Content-Type": "multipart/form-data; boundary=E2E33D"},
            data={"k": "v", "multi": ["1", "2"]},
            files={"doc": ("café.txt", io.BytesIO(b"hello-33d"), "text/plain")},
        )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_async_echo_handler), trust_env=False
    ) as ac:
        ar = await ac.post(
            "https://upload.test/pr33d",
            headers={"Content-Type": "multipart/form-data; boundary=E2E33D"},
            data={"k": "v", "multi": ["1", "2"]},
            files={"doc": ("café.txt", io.BytesIO(b"hello-33d"), "text/plain")},
        )
    assert sr.content == ar.content
    assert sr.headers["X-CL"] == ar.headers["X-CL"] == str(len(sr.content))
    assert sr.headers["X-TE"] == ar.headers["X-TE"] == ""
