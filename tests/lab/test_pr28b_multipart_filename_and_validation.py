from __future__ import annotations

import io
import os
import pathlib
import types
import typing

import pytest

import httpx
from httpx._multipart import FileField, MultipartStream


class _NamedBytesIO(io.BytesIO):
    def __init__(self, data: bytes, name: typing.Any) -> None:
        super().__init__(data)
        self.name = name


class _BytesPathLike:
    def __init__(self, path: bytes) -> None:
        self._path = path

    def __fspath__(self) -> bytes:
        return self._path


class _NonCallableRead:
    read = 42


class _ReadableOnly:
    def __init__(self, data: bytes, name: bytes) -> None:
        self._buf = io.BytesIO(data)
        self.name = name

    def read(self, size: int = -1) -> bytes:
        return self._buf.read(size)


def _echo_handler(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, content=request.read())


async def _async_echo_handler(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, content=await request.aread())


# ---------------------------------------------------------------------------
# 1. bytes / os.PathLike / int fd .name filename & MIME inference (Sync & Async)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr28b_bytes_path_fd_and_pathlike_filename_inference_parity(
    tmp_path: pathlib.Path,
) -> None:
    pdf_path = tmp_path / "report.pdf"
    pdf_bytes = b"%PDF-1.4\nhello"
    pdf_path.write_bytes(pdf_bytes)
    bytes_path = os.fsencode(pdf_path)

    boundary_hdr = {"Content-Type": "multipart/form-data; boundary=B28B"}

    # (a) Real open(bytes_path, "rb"): bytes .name -> report.pdf & application/pdf
    with open(bytes_path, "rb") as fh_sync:
        assert isinstance(fh_sync.name, bytes)
        with httpx.Client(
            transport=httpx.MockTransport(_echo_handler), trust_env=False
        ) as client:
            r_sync = client.post(
                "https://upload.test/pdf",
                headers=boundary_hdr,
                files={"doc": fh_sync},
            )

    with open(bytes_path, "rb") as fh_async:
        assert isinstance(fh_async.name, bytes)
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_async_echo_handler), trust_env=False
        ) as aclient:
            r_async = await aclient.post(
                "https://upload.test/pdf",
                headers=boundary_hdr,
                files={"doc": fh_async},
            )

    expected_pdf_part = (
        b"--B28B\r\n"
        b'Content-Disposition: form-data; name="doc"; filename="report.pdf"\r\n'
        b"Content-Type: application/pdf\r\n"
        b"\r\n" + pdf_bytes + b"\r\n"
        b"--B28B--\r\n"
    )
    assert r_sync.content == expected_pdf_part
    assert r_async.content == expected_pdf_part

    # (b) Real open(fd, "rb"): fh.name is int -> fallback filename="upload"
    fd_flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    fd_sync = os.open(pdf_path, fd_flags)
    with open(fd_sync, "rb") as fh_fd_sync:
        assert isinstance(fh_fd_sync.name, int)
        with httpx.Client(
            transport=httpx.MockTransport(_echo_handler), trust_env=False
        ) as client:
            r_fd_sync = client.post(
                "https://upload.test/fd",
                headers=boundary_hdr,
                files={"doc": fh_fd_sync},
            )

    fd_async = os.open(pdf_path, fd_flags)
    with open(fd_async, "rb") as fh_fd_async:
        assert isinstance(fh_fd_async.name, int)
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_async_echo_handler), trust_env=False
        ) as aclient:
            r_fd_async = await aclient.post(
                "https://upload.test/fd",
                headers=boundary_hdr,
                files={"doc": fh_fd_async},
            )

    expected_fd_part = (
        b"--B28B\r\n"
        b'Content-Disposition: form-data; name="doc"; filename="upload"\r\n'
        b"Content-Type: application/octet-stream\r\n"
        b"\r\n" + pdf_bytes + b"\r\n"
        b"--B28B--\r\n"
    )
    assert r_fd_sync.content == expected_fd_part
    assert r_fd_async.content == expected_fd_part

    # (c) Bare bytes, bad UTF-8 bytes, surrogate str, PathLike[str/bytes], empty/None
    cases: tuple[tuple[typing.Any, str, str], ...] = (
        (b"invoice.pdf", "invoice.pdf", "application/pdf"),
        (b"/tmp/bad\xff.pdf", "bad\ufffd.pdf", "application/pdf"),
        ("/tmp/sur\udcff.txt", "sur?.txt", "text/plain"),
        (pathlib.Path("/tmp/data.json"), "data.json", "application/json"),
        (_BytesPathLike(b"/tmp/archive.pdf"), "archive.pdf", "application/pdf"),
        ("", "upload", "application/octet-stream"),
        ("/", "upload", "application/octet-stream"),
        (b"", "upload", "application/octet-stream"),
        (b"/", "upload", "application/octet-stream"),
        (None, "upload", "application/octet-stream"),
        (7, "upload", "application/octet-stream"),
    )
    for raw_name, expected_filename, expected_mime in cases:
        fh = _NamedBytesIO(b"payload", raw_name)
        field = FileField("f", fh)
        assert field.filename == expected_filename
        assert field.headers["Content-Type"] == expected_mime
        rendered = field.render_headers()
        assert f'filename="{expected_filename}"'.encode("utf-8") in rendered
        assert f"Content-Type: {expected_mime}".encode("ascii") in rendered


# ---------------------------------------------------------------------------
# 2. Eager FileField validation & security contracts (Sync & Async parity)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr28b_filefield_eager_validation_and_security_parity() -> None:
    # (a) Non-str field name rejected eagerly (matching DataField)
    for bad_name in (b"file", 123, None):
        with pytest.raises(TypeError, match="Invalid type for name"):
            FileField(typing.cast(typing.Any, bad_name), b"data")

        with httpx.Client(
            transport=httpx.MockTransport(_echo_handler), trust_env=False
        ) as client:
            with pytest.raises(TypeError, match="Invalid type for name"):
                client.post(
                    "https://upload.test/",
                    files=typing.cast(typing.Any, {bad_name: b"data"}),
                )

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_async_echo_handler), trust_env=False
        ) as aclient:
            with pytest.raises(TypeError, match="Invalid type for name"):
                await aclient.post(
                    "https://upload.test/",
                    files=typing.cast(typing.Any, {bad_name: b"data"}),
                )

    # (b) Non-str/None filename rejected eagerly; None & "" preserved
    for bad_filename in (b"a.txt", 123, pathlib.Path("a.txt")):
        with pytest.raises(TypeError, match="Invalid type for filename"):
            FileField("f", typing.cast(typing.Any, (bad_filename, b"data")))

    f_none = FileField("f", (None, b"data"))
    assert f_none.filename is None
    assert "Content-Type" not in f_none.headers
    assert b"filename=" not in f_none.render_headers()

    f_empty = FileField("f", ("", b"data"))
    assert f_empty.filename == ""
    assert "Content-Type" not in f_empty.headers
    assert b"filename=" not in f_empty.render_headers()

    # (c) Non-str/None content_type rejected eagerly
    for bad_ct in (b"text/plain", 123, ["text/plain"]):
        with pytest.raises(TypeError, match="Invalid type for content_type"):
            FileField("f", typing.cast(typing.Any, ("a.txt", b"data", bad_ct)))

    # (d) Non-mapping headers & non-str header keys/values rejected eagerly
    for bad_hdr_container in (None, 123, "X-A: 1", [("X-A", "1")]):
        with pytest.raises(TypeError, match="Invalid type for headers"):
            FileField(
                "f",
                typing.cast(
                    typing.Any, ("a.txt", b"data", "text/plain", bad_hdr_container)
                ),
            )

    for bad_hdrs in (
        {b"X-A": "1"},
        {"X-A": b"1"},
        {123: "1"},
        {"X-A": 123},
        {b"Content-Type": b"text/plain"},
    ):
        with pytest.raises(TypeError, match="Invalid type for multipart header"):
            FileField(
                "f",
                typing.cast(typing.Any, ("a.txt", b"data", "text/plain", bad_hdrs)),
            )

    # (e) Invalid fileobj rejected eagerly in __init__ (not AttributeError mid-upload)
    invalid_fileobjs: tuple[typing.Any, ...] = (
        None,
        123,
        [b"x"],
        {"k": "v"},
        pathlib.Path("report.pdf"),
        _NonCallableRead(),
    )
    for bad_file in invalid_fileobjs:
        with pytest.raises(TypeError, match="Invalid type for file content"):
            FileField("f", ("a.txt", bad_file))
        with pytest.raises(TypeError, match="Invalid type for file content"):
            FileField("f", bad_file)

        with httpx.Client(
            transport=httpx.MockTransport(_echo_handler), trust_env=False
        ) as client:
            with pytest.raises(TypeError, match="Invalid type for file content"):
                client.post(
                    "https://upload.test/",
                    files=typing.cast(typing.Any, {"f": ("a.txt", bad_file)}),
                )

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_async_echo_handler), trust_env=False
        ) as aclient:
            with pytest.raises(TypeError, match="Invalid type for file content"):
                await aclient.post(
                    "https://upload.test/",
                    files=typing.cast(typing.Any, {"f": ("a.txt", bad_file)}),
                )

    # (f) StringIO, bytearray/memoryview snapshot, MappingProxyType, duck-typed read
    with pytest.raises(TypeError, match="StringIO"):
        FileField("f", typing.cast(typing.Any, ("a.txt", io.StringIO("txt"))))
    ba = bytearray(b"snap")
    snap_field = FileField("f", typing.cast(typing.Any, ("a.bin", ba)))
    ba[:] = b"XXXX"
    assert list(snap_field.render_data()) == [b"snap"]
    mv_buf = bytearray(b"view")
    mv_field = FileField("f", typing.cast(typing.Any, ("b.bin", memoryview(mv_buf))))
    mv_buf[:] = b"YYYY"
    assert list(mv_field.render_data()) == [b"view"]
    proxy_headers = types.MappingProxyType({"X-Custom": "ok"})
    proxy_field = FileField("f", ("a.txt", b"x", "text/plain", proxy_headers))
    assert proxy_field.headers["X-Custom"] == "ok"
    duck_stream = _ReadableOnly(b"duck-bytes", b"/var/data/notes.txt")
    duck_field = FileField("f", typing.cast(typing.Any, duck_stream))
    assert duck_field.filename == "notes.txt"
    assert duck_field.headers["Content-Type"] == "text/plain"
    assert list(duck_field.render_data()) == [b"duck-bytes"]
    with pytest.raises(ValueError, match="Content-Disposition"):
        FileField(
            "f",
            ("a.txt", b"x", "text/plain", {"Content-Disposition": "inline"}),
        )


# ---------------------------------------------------------------------------
# 3. Eager MultipartStream boundary type validation (Sync & Async parity)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr28b_multipart_stream_boundary_eager_type_validation() -> None:
    for bad_boundary in ("str-boundary", 123, bytearray(b"abc"), ["b"]):
        with pytest.raises(TypeError, match="Invalid type for boundary"):
            MultipartStream(
                data={},
                files={"f": ("a.txt", b"hi")},
                boundary=typing.cast(typing.Any, bad_boundary),
            )

    for invalid_bytes_boundary in (b"", b"bad\r\n", b'bad"quote', b"bad;semi"):
        with pytest.raises(ValueError, match="Invalid multipart boundary"):
            MultipartStream(
                data={},
                files={"f": ("a.txt", b"hi")},
                boundary=invalid_bytes_boundary,
            )

    # Large multi-chunk file (>= 2 * CHUNK_SIZE) + buffered fields (>= CHUNK_SIZE)
    chunk_size = MultipartStream.CHUNK_SIZE
    large_payload = b"A" * (2 * chunk_size + 17)
    medium_payload = b"B" * (chunk_size // 2 + 1024)
    ok_stream = MultipartStream(
        data={"k": "v"},
        files=[
            ("big", ("big.bin", io.BytesIO(large_payload))),
            ("m1", ("m1.bin", medium_payload)),
            ("m2", ("m2.bin", medium_payload)),
        ],
        boundary=b"OKBOUNDARY",
    )
    sync_body = b"".join(ok_stream)
    async_body = b"".join([chunk async for chunk in ok_stream])
    assert sync_body == async_body
    assert large_payload in sync_body
    assert medium_payload in sync_body
    assert b"--OKBOUNDARY\r\n" in sync_body
    assert b"--OKBOUNDARY--\r\n" in sync_body
