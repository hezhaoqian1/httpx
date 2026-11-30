from __future__ import annotations

import gzip
import io
import os
import pathlib
import socket
import tarfile
import threading
import typing

import pytest

import httpx
from httpx._utils import _is_seekable_filelike, peek_filelike_length


class _NonSeekableRawStream(io.RawIOBase):
    def __init__(self, data: bytes) -> None:
        self._buf = io.BytesIO(data)

    def readable(self) -> bool:
        return True  # pragma: no cover

    def seekable(self) -> bool:
        return False

    def read(self, size: int = -1) -> bytes:
        return self._buf.read(size)


class _DummySeekNonSeekableStream:
    """Declares seekable() -> False while exposing non-raising dummy tell()/seek()."""

    def __init__(self, data: bytes) -> None:
        self._buf = io.BytesIO(data)

    def seekable(self) -> bool:
        return False

    def tell(self) -> int:
        return 0  # pragma: no cover

    def seek(self, offset: int, whence: int = 0) -> int:
        return 0  # pragma: no cover

    def read(self, size: int = -1) -> bytes:
        return self._buf.read(size)

    def __iter__(self) -> typing.Iterator[bytes]:
        return iter(lambda: self.read(8), b"")  # pragma: no cover


class _DuckTypedSeekable:
    """Implements tell()/seek()/read() without defining .seekable()."""

    def __init__(self, data: bytes) -> None:
        self._buf = io.BytesIO(data)

    def tell(self) -> int:
        return self._buf.tell()

    def seek(self, offset: int, whence: int = 0) -> int:
        return self._buf.seek(offset, whence)

    def read(self, size: int = -1) -> bytes:
        return self._buf.read(size)


@pytest.mark.parametrize("wrap_buffered", [False, True])
def test_pr41c_gzip_over_non_seekable_stream_no_silent_data_loss(
    wrap_buffered: bool,
) -> None:
    payload = b"SECRET_PAYLOAD_12345"
    compressed = gzip.compress(payload)

    def _make_gz() -> typing.IO[bytes]:
        gz = gzip.GzipFile(fileobj=_NonSeekableRawStream(compressed), mode="rb")
        if wrap_buffered:
            return typing.cast(typing.IO[bytes], io.BufferedReader(gz))
        return typing.cast(typing.IO[bytes], gz)

    # 1. content= upload must NOT exhaust GzipFile during peek_filelike_length
    gz_content = _make_gz()
    req_content = httpx.Request(
        "POST", "https://example.com/upload", content=gz_content
    )
    assert "content-length" not in req_content.headers
    assert req_content.headers["transfer-encoding"] == "chunked"
    assert req_content.read() == payload

    # Replay on 307 redirect must raise StreamConsumed, not io.UnsupportedOperation
    class _StreamingRedirectTransport(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            _ = b"".join(request.stream)  # type: ignore[arg-type]
            return httpx.Response(307, headers={"Location": "/hop2"})

    gz_replay = _make_gz()
    with httpx.Client(
        transport=_StreamingRedirectTransport(),
        follow_redirects=True,
        trust_env=False,
    ) as client:
        with pytest.raises(httpx.StreamConsumed):
            client.post("https://example.com/hop1", content=gz_replay)

    # 2. files= multipart upload must preserve 100% of payload and raise on replay
    gz_file = _make_gz()
    req_file = httpx.Request(
        "POST",
        "https://example.com/upload",
        files={"f": ("a.txt", gz_file, "application/octet-stream")},
    )
    assert "content-length" not in req_file.headers
    assert req_file.headers["transfer-encoding"] == "chunked"
    first_body = b"".join(req_file.stream)  # type: ignore[arg-type]
    assert payload in first_body
    with pytest.raises(httpx.StreamConsumed):
        b"".join(req_file.stream)  # type: ignore[arg-type]


def test_pr41c_seekable_gzip_still_computes_content_length_and_replays() -> None:
    payload = b"SEEKABLE_GZ_BODY"
    compressed = gzip.compress(payload)

    gz_content = gzip.GzipFile(fileobj=io.BytesIO(compressed), mode="rb")
    req_content = httpx.Request(
        "POST", "https://example.com/upload", content=gz_content
    )
    assert req_content.headers["content-length"] == str(len(payload))
    assert b"".join(req_content.stream) == payload  # type: ignore[arg-type]
    assert b"".join(req_content.stream) == payload  # type: ignore[arg-type]

    gz_file = typing.cast(
        typing.IO[bytes], gzip.GzipFile(fileobj=io.BytesIO(compressed), mode="rb")
    )
    req_file = httpx.Request(
        "POST",
        "https://example.com/upload",
        files={"f": ("a.txt", gz_file, "application/octet-stream")},
    )
    cl = int(req_file.headers["content-length"])
    body1 = b"".join(req_file.stream)  # type: ignore[arg-type]
    body2 = b"".join(req_file.stream)  # type: ignore[arg-type]
    assert len(body1) == cl
    assert body1 == body2
    assert payload in body1


def test_pr41c_seekable_false_with_dummy_seek_avoids_content_length_desync() -> None:
    payload = b"0123456789abcdef"

    # content=
    req1 = httpx.Request(
        "POST",
        "https://example.com/upload",
        content=_DummySeekNonSeekableStream(payload),
    )
    assert "content-length" not in req1.headers
    assert req1.headers["transfer-encoding"] == "chunked"
    assert req1.read() == payload

    # files=
    dummy_file = typing.cast(typing.IO[bytes], _DummySeekNonSeekableStream(payload))
    req2 = httpx.Request(
        "POST",
        "https://example.com/upload",
        files={"f": ("a.txt", dummy_file)},
    )
    assert "content-length" not in req2.headers
    assert req2.headers["transfer-encoding"] == "chunked"
    body2 = req2.read()
    assert payload in body2


def test_pr41c_seekability_edge_cases_pipe_cycle_oserror_and_duck_typed() -> None:
    # 1. Duck-typed stream without .seekable() still computes exact length
    duck = _DuckTypedSeekable(b"abcdef")
    assert peek_filelike_length(duck) == 6
    assert duck.read() == b"abcdef"

    # 2. Self-referential .fileobj cycle terminates cleanly
    class _CycleStream:
        def __init__(self) -> None:
            self.fileobj: typing.Any = self

        def seekable(self) -> bool:
            return True

        def read(self, size: int = -1) -> bytes:
            return b""  # pragma: no cover

    assert _is_seekable_filelike(_CycleStream()) is True

    # 3. seekable() raising OSError treated as non-seekable
    class _ErrSeekable:
        def seekable(self) -> bool:
            raise OSError("broken seekable")

    assert _is_seekable_filelike(_ErrSeekable()) is False
    assert peek_filelike_length(_ErrSeekable()) is None

    # 4. OS pipe wrapped in gzip.GzipFile is detected as non-regular fd -> chunked
    payload = b"PIPE_GZIP_DATA"
    r_fd, w_fd = os.pipe()

    def _write_pipe() -> None:
        os.write(w_fd, gzip.compress(payload))
        os.close(w_fd)

    writer = threading.Thread(target=_write_pipe, daemon=True)
    writer.start()
    try:
        with os.fdopen(r_fd, "rb") as pipe_r:
            gz_pipe = gzip.GzipFile(fileobj=pipe_r, mode="rb")
            assert peek_filelike_length(gz_pipe) is None
            assert gz_pipe.read() == payload
    finally:
        writer.join(timeout=2.0)

    # 5. Streaming tarfile ('r|') whose ExFileObject.seekable() raises AttributeError
    tar_buf = io.BytesIO()
    tar_payload = b"STREAMING_TAR_ENTRY"
    with tarfile.open(fileobj=tar_buf, mode="w|") as tw:
        info = tarfile.TarInfo(name="entry.bin")
        info.size = len(tar_payload)
        tw.addfile(info, io.BytesIO(tar_payload))
    tar_bytes = tar_buf.getvalue()

    with tarfile.open(fileobj=_NonSeekableRawStream(tar_bytes), mode="r|") as tf:
        member = tf.next()
        assert member is not None
        ex = tf.extractfile(member)
        assert ex is not None
        assert peek_filelike_length(ex) is None
        req_tar = httpx.Request("POST", "https://example.com/tar", content=ex)
        assert "content-length" not in req_tar.headers
        assert req_tar.headers["transfer-encoding"] == "chunked"
        assert req_tar.read() == tar_payload

    with tarfile.open(fileobj=_NonSeekableRawStream(tar_bytes), mode="r|") as tf2:
        member2 = tf2.next()
        assert member2 is not None
        ex2 = tf2.extractfile(member2)
        assert ex2 is not None
        req_tar_file = httpx.Request(
            "POST",
            "https://example.com/tar",
            files={"f": ("entry.bin", ex2, "application/octet-stream")},
        )
        assert "content-length" not in req_tar_file.headers
        assert req_tar_file.headers["transfer-encoding"] == "chunked"
        tar_body = b"".join(req_tar_file.stream)  # type: ignore[arg-type]
        assert tar_payload in tar_body
        with pytest.raises(httpx.StreamConsumed):
            b"".join(req_tar_file.stream)  # type: ignore[arg-type]


class _NonSeekableBytesIO(io.BytesIO):
    """BytesIO subclass that overrides seekable() to False."""

    def seekable(self) -> bool:
        return False


class _SyncRecordingRedirectTransport(httpx.BaseTransport):
    def __init__(self) -> None:
        self.records: list[tuple[str, str | None, str | None, bytes]] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        body = b"".join(request.stream)  # type: ignore[arg-type]
        self.records.append(
            (
                request.url.path,
                request.headers.get("content-length"),
                request.headers.get("transfer-encoding"),
                body,
            )
        )
        if request.url.path == "/hop1":
            return httpx.Response(307, headers={"Location": "/hop2"})
        return httpx.Response(200, content=b"ok")


class _AsyncRecordingRedirectTransport(httpx.AsyncBaseTransport):
    def __init__(self) -> None:
        self.records: list[tuple[str, str | None, str | None, bytes]] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        chunks = [chunk async for chunk in request.stream]  # type: ignore[union-attr]
        body = b"".join(chunks)
        self.records.append(
            (
                request.url.path,
                request.headers.get("content-length"),
                request.headers.get("transfer-encoding"),
                body,
            )
        )
        if request.url.path == "/hop1":
            return httpx.Response(307, headers={"Location": "/hop2"})
        return httpx.Response(200, content=b"ok")


def _make_seekable_wrapped_stream(kind: str, payload: bytes) -> typing.IO[bytes]:
    if kind == "buffered_bytesio":
        return typing.cast(typing.IO[bytes], io.BufferedReader(io.BytesIO(payload)))
    if kind == "buffered_gzip_bytesio":
        gz = gzip.GzipFile(fileobj=io.BytesIO(gzip.compress(payload)), mode="rb")
        return typing.cast(typing.IO[bytes], io.BufferedReader(gz))
    assert kind == "nested_gzip_bytesio"
    double_gz = gzip.compress(gzip.compress(payload))
    inner = gzip.GzipFile(fileobj=io.BytesIO(double_gz), mode="rb")
    outer = gzip.GzipFile(fileobj=inner, mode="rb")
    return typing.cast(typing.IO[bytes], outer)


@pytest.mark.parametrize(
    "kind",
    ["buffered_bytesio", "buffered_gzip_bytesio", "nested_gzip_bytesio"],
)
def test_pr41c_bytesio_wrapped_layers_sync_307_replay(kind: str) -> None:
    payload = b"WRAPPED_BYTESIO_GZIP_PAYLOAD_12345"

    # 1. content= upload over 307 redirect keeps exact Content-Length & replays
    tr_content = _SyncRecordingRedirectTransport()
    with httpx.Client(
        transport=tr_content, follow_redirects=True, trust_env=False
    ) as client:
        resp = client.post(
            "https://example.com/hop1",
            content=_make_seekable_wrapped_stream(kind, payload),
        )
    assert resp.status_code == 200
    for expected_path, (path, cl, te, body) in zip(
        ["/hop1", "/hop2"], tr_content.records, strict=True
    ):
        assert path == expected_path
        assert cl == str(len(payload))
        assert te is None
        assert body == payload

    # 2. files= multipart upload over 307 redirect keeps exact Content-Length & replays
    tr_files = _SyncRecordingRedirectTransport()
    with httpx.Client(
        transport=tr_files, follow_redirects=True, trust_env=False
    ) as client:
        resp_f = client.post(
            "https://example.com/hop1",
            files={
                "f": (
                    "wrapped.bin",
                    _make_seekable_wrapped_stream(kind, payload),
                    "application/octet-stream",
                )
            },
        )
    assert resp_f.status_code == 200
    hop1_body = tr_files.records[0][3]
    hop2_body = tr_files.records[1][3]
    assert hop1_body == hop2_body
    assert payload in hop1_body
    for expected_path, (path, cl, te, body) in zip(
        ["/hop1", "/hop2"], tr_files.records, strict=True
    ):
        assert path == expected_path
        assert cl == str(len(body))
        assert te is None


@pytest.mark.anyio
@pytest.mark.parametrize(
    "kind",
    ["buffered_bytesio", "buffered_gzip_bytesio", "nested_gzip_bytesio"],
)
async def test_pr41c_bytesio_wrapped_layers_async_307_replay(kind: str) -> None:
    payload = b"ASYNC_WRAPPED_BYTESIO_GZIP_PAYLOAD"
    tr = _AsyncRecordingRedirectTransport()
    async with httpx.AsyncClient(
        transport=tr, follow_redirects=True, trust_env=False
    ) as client:
        resp = await client.post(
            "https://example.com/hop1",
            files={
                "f": (
                    "wrapped.bin",
                    _make_seekable_wrapped_stream(kind, payload),
                    "application/octet-stream",
                )
            },
        )
    assert resp.status_code == 200
    assert tr.records[0][3] == tr.records[1][3]
    assert payload in tr.records[0][3]
    for expected_path, (path, cl, te, body) in zip(
        ["/hop1", "/hop2"], tr.records, strict=True
    ):
        assert path == expected_path
        assert cl == str(len(body))
        assert te is None


def test_pr41c_partially_read_gzip_over_bytesio_content_vs_files() -> None:
    payload = b"PREFIX_REMAINING_GZIP_BYTESIO_DATA"
    compressed = gzip.compress(payload)

    # 1. content= sends remaining bytes from current offset and replays from that offset
    gz_content = gzip.GzipFile(fileobj=io.BytesIO(compressed), mode="rb")
    assert gz_content.read(7) == b"PREFIX_"
    tr_content = _SyncRecordingRedirectTransport()
    with httpx.Client(
        transport=tr_content, follow_redirects=True, trust_env=False
    ) as client:
        resp = client.post("https://example.com/hop1", content=gz_content)
    assert resp.status_code == 200
    for expected_path, (path, cl, te, body) in zip(
        ["/hop1", "/hop2"], tr_content.records, strict=True
    ):
        assert path == expected_path
        assert cl == str(len(payload) - 7)
        assert te is None
        assert body == payload[7:]

    # 2. files= rewinds to start (from_start=True) and replays the complete payload
    gz_file = gzip.GzipFile(fileobj=io.BytesIO(compressed), mode="rb")
    assert gz_file.read(7) == b"PREFIX_"
    tr_files = _SyncRecordingRedirectTransport()
    with httpx.Client(
        transport=tr_files, follow_redirects=True, trust_env=False
    ) as client:
        resp_f = client.post(
            "https://example.com/hop1",
            files={
                "f": (
                    "part.bin",
                    typing.cast(typing.IO[bytes], gz_file),
                    "application/octet-stream",
                )
            },
        )
    assert resp_f.status_code == 200
    assert tr_files.records[0][3] == tr_files.records[1][3]
    assert payload in tr_files.records[0][3]
    for expected_path, (path, cl, te, body) in zip(
        ["/hop1", "/hop2"], tr_files.records, strict=True
    ):
        assert path == expected_path
        assert cl == str(len(body))
        assert te is None


@pytest.mark.parametrize("kind", ["non_seekable_bytesio_subclass", "nested_gzip_raw"])
def test_pr41c_nested_and_subclass_non_seekable_gzip_wrappers(kind: str) -> None:
    payload = b"NON_SEEKABLE_WRAPPED_GZIP_98765"

    def _make_non_seekable_gz() -> typing.IO[bytes]:
        if kind == "non_seekable_bytesio_subclass":
            sub = _NonSeekableBytesIO(gzip.compress(payload))
            return typing.cast(typing.IO[bytes], gzip.GzipFile(fileobj=sub, mode="rb"))
        double_gz = gzip.compress(gzip.compress(payload))
        inner = gzip.GzipFile(fileobj=_NonSeekableRawStream(double_gz), mode="rb")
        outer = gzip.GzipFile(fileobj=inner, mode="rb")
        return typing.cast(typing.IO[bytes], outer)

    # 1. content= falls back to chunked without losing bytes, raises on 307 replay
    tr_content = _SyncRecordingRedirectTransport()
    with httpx.Client(
        transport=tr_content, follow_redirects=True, trust_env=False
    ) as client:
        with pytest.raises(httpx.StreamConsumed):
            client.post("https://example.com/hop1", content=_make_non_seekable_gz())
    assert tr_content.records == [("/hop1", None, "chunked", payload)]

    # 2. files= falls back to chunked without losing bytes, raises on 307 replay
    tr_files = _SyncRecordingRedirectTransport()
    with httpx.Client(
        transport=tr_files, follow_redirects=True, trust_env=False
    ) as client:
        with pytest.raises(httpx.StreamConsumed):
            client.post(
                "https://example.com/hop1",
                files={
                    "f": (
                        "nested.bin",
                        _make_non_seekable_gz(),
                        "application/octet-stream",
                    )
                },
            )
    assert len(tr_files.records) == 1
    assert tr_files.records[0][0] == "/hop1"
    assert tr_files.records[0][1] is None
    assert tr_files.records[0][2] == "chunked"
    assert payload in tr_files.records[0][3]


@pytest.mark.anyio
async def test_pr41c_async_files_gzip_over_non_seekable_307_stream_consumed() -> None:
    payload = b"ASYNC_NON_SEEKABLE_GZIP_PAYLOAD"
    gz_ns = gzip.GzipFile(
        fileobj=_NonSeekableRawStream(gzip.compress(payload)), mode="rb"
    )
    tr = _AsyncRecordingRedirectTransport()
    async with httpx.AsyncClient(
        transport=tr, follow_redirects=True, trust_env=False
    ) as client:
        with pytest.raises(httpx.StreamConsumed):
            await client.post(
                "https://example.com/hop1",
                files={
                    "f": (
                        "ns.bin",
                        typing.cast(typing.IO[bytes], gz_ns),
                        "application/octet-stream",
                    )
                },
            )
    assert len(tr.records) == 1
    assert tr.records[0][0] == "/hop1"
    assert tr.records[0][1] is None
    assert tr.records[0][2] == "chunked"
    assert payload in tr.records[0][3]


class _NonSeekableReadintoRaw(io.RawIOBase):
    """Non-seekable RawIOBase implementing readinto() for BufferedReader/RWPair."""

    def __init__(self, data: bytes) -> None:
        self._buf = io.BytesIO(data)

    def readable(self) -> bool:
        return True  # pragma: no cover

    def writable(self) -> bool:
        return True  # pragma: no cover

    def seekable(self) -> bool:
        return False

    def readinto(self, b: typing.Any) -> int:
        chunk = self._buf.read(len(b))
        n = len(chunk)
        b[:n] = chunk
        return n


class _MinimalReadOnlyStream:
    """Duck-typed stream with only read() — no seekable(), seek(), or tell()."""

    def __init__(self, data: bytes) -> None:
        self._buf = io.BytesIO(data)

    def read(self, size: int = -1) -> bytes:
        return self._buf.read(size)


class _ReadTellOnlyStream:
    """Duck-typed stream with read() and tell(), but no seek() or seekable()."""

    def __init__(self, data: bytes) -> None:
        self._buf = io.BytesIO(data)

    def read(self, size: int = -1) -> bytes:
        return self._buf.read(size)

    def tell(self) -> int:
        return self._buf.tell()  # pragma: no cover


class _FailingSeekStream:
    """Duck-typed stream without seekable() whose seek() raises OSError."""

    def __init__(self, data: bytes) -> None:
        self._buf = io.BytesIO(data)

    def read(self, size: int = -1) -> bytes:
        return self._buf.read(size)

    def tell(self) -> int:
        return self._buf.tell()

    def seek(self, offset: int, whence: int = 0) -> int:
        raise OSError("underlying stream is not seekable")


class _LyingSeekableStream(_FailingSeekStream):
    """Declares seekable() -> True even though seek() raises OSError."""

    def seekable(self) -> bool:
        return True


class _SeekOneArgOnlyStream:
    """Duck-typed stream without tell() whose seek() rejects whence."""

    def __init__(self, data: bytes) -> None:
        self._buf = io.BytesIO(data)

    def read(self, size: int = -1) -> bytes:
        return self._buf.read(size)

    def seek(self, offset: int) -> int:
        return self._buf.seek(offset)  # pragma: no cover


class _SeekOnlyNoTellStream:
    """Duck-typed seekable stream implementing seek(off, whence) without tell()."""

    def __init__(self, data: bytes) -> None:
        self._buf = io.BytesIO(data)

    def read(self, size: int = -1) -> bytes:
        return self._buf.read(size)

    def seek(self, offset: int, whence: int = 0) -> int:
        return self._buf.seek(offset, whence)


def _make_duck_non_seekable_gzip(kind: str, compressed: bytes) -> typing.IO[bytes]:
    if kind == "minimal_readonly":
        raw: typing.Any = _MinimalReadOnlyStream(compressed)
        return typing.cast(typing.IO[bytes], gzip.GzipFile(fileobj=raw, mode="rb"))
    if kind == "gzip_open_minimal":
        raw_open: typing.Any = _MinimalReadOnlyStream(compressed)
        return typing.cast(typing.IO[bytes], gzip.open(raw_open, "rb"))
    if kind == "buffered_gzip_minimal":
        raw_m: typing.Any = _MinimalReadOnlyStream(compressed)
        gz = gzip.GzipFile(fileobj=raw_m, mode="rb")
        return typing.cast(typing.IO[bytes], io.BufferedReader(gz))
    if kind == "read_tell_only":
        raw_rt: typing.Any = _ReadTellOnlyStream(compressed)
        return typing.cast(typing.IO[bytes], gzip.GzipFile(fileobj=raw_rt, mode="rb"))
    if kind == "failing_seek":
        raw_fs: typing.Any = _FailingSeekStream(compressed)
        return typing.cast(typing.IO[bytes], gzip.GzipFile(fileobj=raw_fs, mode="rb"))
    if kind == "lying_seekable":
        raw_ls: typing.Any = _LyingSeekableStream(compressed)
        return typing.cast(typing.IO[bytes], gzip.GzipFile(fileobj=raw_ls, mode="rb"))
    assert kind == "seek_one_arg_only"
    raw_1: typing.Any = _SeekOneArgOnlyStream(compressed)
    return typing.cast(typing.IO[bytes], gzip.GzipFile(fileobj=raw_1, mode="rb"))


@pytest.mark.parametrize(
    "kind",
    [
        "minimal_readonly",
        "gzip_open_minimal",
        "buffered_gzip_minimal",
        "read_tell_only",
        "failing_seek",
        "lying_seekable",
        "seek_one_arg_only",
    ],
)
def test_pr41c_gzip_over_duck_typed_non_seekable_streams_no_data_loss(
    kind: str,
) -> None:
    payload = b"DUCK_TYPED_NON_SEEKABLE_GZIP_PAYLOAD"
    compressed = gzip.compress(payload)

    # 1. content= must NOT exhaust underlying stream during length probing
    tr_content = _SyncRecordingRedirectTransport()
    with httpx.Client(
        transport=tr_content, follow_redirects=True, trust_env=False
    ) as client:
        with pytest.raises(httpx.StreamConsumed):
            client.post(
                "https://example.com/hop1",
                content=_make_duck_non_seekable_gzip(kind, compressed),
            )
    assert tr_content.records == [("/hop1", None, "chunked", payload)]

    # 2. files= multipart upload must preserve 100% of payload and raise on replay
    tr_files = _SyncRecordingRedirectTransport()
    with httpx.Client(
        transport=tr_files, follow_redirects=True, trust_env=False
    ) as client:
        with pytest.raises(httpx.StreamConsumed):
            client.post(
                "https://example.com/hop1",
                files={
                    "f": (
                        "duck.bin",
                        _make_duck_non_seekable_gzip(kind, compressed),
                        "application/octet-stream",
                    )
                },
            )
    assert len(tr_files.records) == 1
    assert tr_files.records[0][0] == "/hop1"
    assert tr_files.records[0][1] is None
    assert tr_files.records[0][2] == "chunked"
    assert payload in tr_files.records[0][3]


@pytest.mark.parametrize(
    "kind",
    ["gzip_open_raw", "gzip_over_buffered_raw", "gzip_over_buffered_rwpair"],
)
def test_pr41c_stdlib_non_seekable_gzip_wrappers(kind: str) -> None:
    payload = b"STDLIB_NON_SEEKABLE_GZIP_WRAPPER_DATA"
    compressed = gzip.compress(payload)

    def _make_stream() -> typing.IO[bytes]:
        if kind == "gzip_open_raw":
            return typing.cast(
                typing.IO[bytes], gzip.open(_NonSeekableRawStream(compressed), "rb")
            )
        if kind == "gzip_over_buffered_raw":
            inner = io.BufferedReader(_NonSeekableReadintoRaw(compressed))
            return typing.cast(
                typing.IO[bytes], gzip.GzipFile(fileobj=inner, mode="rb")
            )
        assert kind == "gzip_over_buffered_rwpair"
        rwp = io.BufferedRWPair(
            _NonSeekableReadintoRaw(compressed), _NonSeekableReadintoRaw(b"")
        )
        return typing.cast(typing.IO[bytes], gzip.GzipFile(fileobj=rwp, mode="rb"))

    req_content = httpx.Request(
        "POST", "https://example.com/upload", content=_make_stream()
    )
    assert "content-length" not in req_content.headers
    assert req_content.headers["transfer-encoding"] == "chunked"
    assert req_content.read() == payload

    req_file = httpx.Request(
        "POST",
        "https://example.com/upload",
        files={"f": ("w.bin", _make_stream(), "application/octet-stream")},
    )
    assert "content-length" not in req_file.headers
    assert req_file.headers["transfer-encoding"] == "chunked"
    assert payload in req_file.read()


def test_pr41c_socket_makefile_and_streaming_targz_non_seekable_wrappers() -> None:
    payload = b"SOCKET_AND_TARGZ_GZIP_PAYLOAD_12345"
    compressed = gzip.compress(payload)

    # 1. Real socket.makefile('rb') wrapped in gzip.GzipFile -> chunked, no loss
    s1, s2 = socket.socketpair()

    def _send_compressed() -> None:
        try:
            s1.sendall(compressed)
        finally:
            s1.close()

    sender = threading.Thread(target=_send_compressed, daemon=True)
    sender.start()
    try:
        with s2.makefile("rb") as sock_r:
            gz_sock = gzip.GzipFile(fileobj=sock_r, mode="rb")
            req_sock = httpx.Request(
                "POST", "https://example.com/sock", content=gz_sock
            )
            assert "content-length" not in req_sock.headers
            assert req_sock.headers["transfer-encoding"] == "chunked"
            assert req_sock.read() == payload
    finally:
        s2.close()
        sender.join(timeout=2.0)

    # 2. Streaming gzipped tarfile ('r|gz') over non-seekable source -> chunked, no loss
    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w|gz") as tw:
        info = tarfile.TarInfo(name="entry.gz")
        info.size = len(payload)
        tw.addfile(info, io.BytesIO(payload))
    tar_gz_bytes = tar_buf.getvalue()

    with tarfile.open(fileobj=_NonSeekableRawStream(tar_gz_bytes), mode="r|gz") as tf:
        member = tf.next()
        assert member is not None
        ex = tf.extractfile(member)
        assert ex is not None
        req_tar = httpx.Request("POST", "https://example.com/targz", content=ex)
        assert "content-length" not in req_tar.headers
        assert req_tar.headers["transfer-encoding"] == "chunked"
        assert req_tar.read() == payload


def test_pr41c_gzip_over_duck_seekable_and_regular_disk_file(
    tmp_path: pathlib.Path,
) -> None:
    payload = b"SEEKABLE_UNDERLYING_GZIP_DATA_" * 100
    compressed = gzip.compress(payload)

    # 1. GzipFile over duck-typed seekable stream (with tell+seek, no seekable())
    duck_gz = gzip.GzipFile(
        fileobj=typing.cast(typing.IO[bytes], _DuckTypedSeekable(compressed)),
        mode="rb",
    )
    req_duck = httpx.Request("POST", "https://example.com/duck", content=duck_gz)
    assert req_duck.headers["content-length"] == str(len(payload))
    assert b"".join(req_duck.stream) == payload  # type: ignore[arg-type]
    assert b"".join(req_duck.stream) == payload  # type: ignore[arg-type]

    # 2. GzipFile over duck-typed seek-only stream (seek(off, whence), no tell())
    seek_only_gz = gzip.GzipFile(
        fileobj=typing.cast(typing.IO[bytes], _SeekOnlyNoTellStream(compressed)),
        mode="rb",
    )
    req_so = httpx.Request("POST", "https://example.com/so", content=seek_only_gz)
    assert req_so.headers["content-length"] == str(len(payload))
    assert b"".join(req_so.stream) == payload  # type: ignore[arg-type]
    assert b"".join(req_so.stream) == payload  # type: ignore[arg-type]

    # 3. GzipFile over a real regular disk file (fresh + partially read)
    gz_path = tmp_path / "sample.bin.gz"
    gz_path.write_bytes(compressed)
    with gz_path.open("rb") as disk_f:
        gz_disk = gzip.GzipFile(fileobj=disk_f, mode="rb")
        assert gz_disk.read(10) == payload[:10]
        req_disk = httpx.Request("POST", "https://example.com/disk", content=gz_disk)
        assert req_disk.headers["content-length"] == str(len(payload) - 10)
        assert b"".join(req_disk.stream) == payload[10:]  # type: ignore[arg-type]
        assert b"".join(req_disk.stream) == payload[10:]  # type: ignore[arg-type]


def test_pr41c_non_stream_raw_attr_and_cyclic_lying_leaf_and_readinto_only() -> None:
    payload = b"RAW_ATTR_AND_CYCLE_EDGE_PAYLOAD"
    compressed = gzip.compress(payload)

    # 1. Valid seekable stream storing raw bytes on .raw (and str path on .fileobj)
    # must NOT falsely descend into non-stream data attributes
    class _SeekableWithDataAttrs:
        def __init__(self, data: bytes) -> None:
            self.raw = data
            self.fileobj = "metadata.bin"
            self._buf = io.BytesIO(data)

        def tell(self) -> int:
            return self._buf.tell()

        def seek(self, offset: int, whence: int = 0) -> int:
            return self._buf.seek(offset, whence)

        def read(self, size: int = -1) -> bytes:
            return self._buf.read(size)

        def __iter__(self) -> typing.Iterator[bytes]:
            return iter(lambda: self.read(8), b"")  # pragma: no cover

    meta_stream = _SeekableWithDataAttrs(payload)
    assert peek_filelike_length(meta_stream) == len(payload)
    req_meta = httpx.Request("POST", "https://example.com/meta", content=meta_stream)
    assert req_meta.headers["content-length"] == str(len(payload))
    assert b"".join(req_meta.stream) == payload  # type: ignore[arg-type]
    assert b"".join(req_meta.stream) == payload  # type: ignore[arg-type]

    # 2. GzipFile over a self-cyclic lying stream (self.fileobj = self, seek raises)
    # must still run the leaf seek probe instead of bypassing due to cycle
    class _CyclicLyingStream(_LyingSeekableStream):
        def __init__(self, data: bytes) -> None:
            super().__init__(data)
            self.fileobj: typing.Any = self

    gz_cycle = gzip.GzipFile(
        fileobj=typing.cast(typing.IO[bytes], _CyclicLyingStream(compressed)),
        mode="rb",
    )
    assert peek_filelike_length(gz_cycle) is None
    assert gz_cycle.read() == payload

    # 3. Non-seekable stream exposing only readinto() (no read()) wrapped on .raw
    class _ReadintoOnlyNonSeekable:
        def seekable(self) -> bool:
            return False

        def readinto(self, b: typing.Any) -> int:
            return 0  # pragma: no cover

    class _OuterWrappingReadinto:
        def __init__(self) -> None:
            self.fileobj = "not_a_stream"
            self.raw = _ReadintoOnlyNonSeekable()

        def seekable(self) -> bool:
            return True

    assert _is_seekable_filelike(_OuterWrappingReadinto()) is False


def test_pr41c_regular_disk_file_deduplicates_fstat_calls(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = b"FSTAT_DEDUP_DISK_FILE_PAYLOAD"
    raw_path = tmp_path / "plain.bin"
    raw_path.write_bytes(payload)
    gz_path = tmp_path / "wrapped.bin.gz"
    gz_path.write_bytes(gzip.compress(payload))

    fstat_calls = 0
    real_fstat = os.fstat

    def _counting_fstat(fd: int) -> os.stat_result:
        nonlocal fstat_calls
        fstat_calls += 1
        return real_fstat(fd)

    monkeypatch.setattr(os, "fstat", _counting_fstat)

    # 1. BufferedReader(FileIO) -> exactly 1 os.fstat() call
    with raw_path.open("rb") as f_rb:
        fstat_calls = 0
        assert peek_filelike_length(f_rb) == len(payload)
        assert fstat_calls == 1

    # 2. BufferedRandom(FileIO) -> exactly 1 os.fstat() call
    with raw_path.open("r+b") as f_rpb:
        fstat_calls = 0
        assert peek_filelike_length(f_rpb) == len(payload)
        assert fstat_calls == 1

    # 3. Raw FileIO (buffering=0) -> exactly 1 os.fstat() call
    with raw_path.open("rb", buffering=0) as f_raw:
        fstat_calls = 0
        assert peek_filelike_length(f_raw) == len(payload)
        assert fstat_calls == 1

    # 4. GzipFile(BufferedReader(FileIO)) -> deduplicates shared fd (1 fstat)
    with gz_path.open("rb") as f_gz_disk:
        gz = gzip.GzipFile(fileobj=f_gz_disk, mode="rb")
        fstat_calls = 0
        assert peek_filelike_length(gz) == len(payload)
        assert fstat_calls == 1
        assert gz.read() == payload
