from __future__ import annotations

import typing

import pytest

import httpx
from httpx._multipart import DataField, FileField, MultipartStream


class _ReusingBytearrayReader:
    """File-like reader that reuses a single mutable bytearray across read() calls."""

    def __init__(self, payloads: list[bytes]) -> None:
        self._payloads = payloads
        self._index = 0
        self._buf = bytearray()

    def seek(self, offset: int) -> int:
        self._index = offset
        return offset

    def read(self, size: int = -1) -> bytearray:
        if self._index >= len(self._payloads):
            self._buf[:] = b""
            return self._buf
        chunk = self._payloads[self._index]
        self._index += 1
        self._buf[:] = chunk
        return self._buf


class _ReusingMemoryviewReader:
    """File-like reader that mutates one backing bytearray and returns a memoryview."""

    def __init__(self, payloads: list[bytes]) -> None:
        self._payloads = payloads
        self._index = 0
        max_len = max((len(p) for p in payloads), default=0)
        self._backing = bytearray(max_len)

    def seek(self, offset: int) -> int:
        self._index = offset
        return offset

    def read(self, size: int = -1) -> memoryview:
        if self._index >= len(self._payloads):
            return memoryview(self._backing)[:0]
        chunk = self._payloads[self._index]
        self._index += 1
        n = len(chunk)
        self._backing[:n] = chunk
        return memoryview(self._backing)[:n]


class _MixedChunkReader:
    def __init__(self, chunks: list[typing.Any]) -> None:
        self._chunks = chunks
        self._index = 0

    def seek(self, offset: int) -> int:
        self._index = offset
        return offset

    def read(self, size: int = -1) -> typing.Any:
        if self._index >= len(self._chunks):
            return b""
        chunk = self._chunks[self._index]
        self._index += 1
        return chunk


class _BytesSubclass(bytes):
    pass


class _MutableRenderField(FileField):
    def __init__(self, name: str, payloads: list[bytes]) -> None:
        super().__init__(name, ("mut.bin", b"", "application/octet-stream"))
        self._payloads = payloads

    def render(self) -> typing.Iterator[bytes]:
        yield self.render_headers()
        buf = bytearray()
        for item in self._payloads:
            buf[:] = item
            yield typing.cast(bytes, buf)


def _expected_part_body(boundary: bytes, filename: str, payload: bytes) -> bytes:
    disp = f'Content-Disposition: form-data; name="f"; filename="{filename}"\r\n'
    return (
        b"--"
        + boundary
        + b"\r\n"
        + disp.encode()
        + b"Content-Type: application/octet-stream\r\n\r\n"
        + payload
        + b"\r\n--"
        + boundary
        + b"--\r\n"
    )


@pytest.mark.anyio
async def test_pr36a_reusing_bytearray_reader_small_and_large_sync_async() -> None:
    boundary = b"PR36A-BA"
    cs = MultipartStream.CHUNK_SIZE

    # 1. Small chunks coalesced inside the 64 KiB buffer (classic b"AAAABBBB" bug)
    small_payloads = [b"AAAA", b"BBBB", b"CCCC"]
    small_expected = b"AAAABBBBCCCC"
    reader_small = _ReusingBytearrayReader(small_payloads)

    ff_small = FileField(
        "f",
        ("a.bin", typing.cast(typing.Any, reader_small), "application/octet-stream"),
    )
    rendered_small = list(ff_small.render_data())
    assert rendered_small == small_payloads
    assert all(type(c) is bytes for c in rendered_small)

    stream_small = MultipartStream(
        data={},
        files={
            "f": (
                "a.bin",
                typing.cast(typing.Any, _ReusingBytearrayReader(small_payloads)),
                "application/octet-stream",
            )
        },
        boundary=boundary,
    )
    expected_wire_small = _expected_part_body(boundary, "a.bin", small_expected)
    sync_chunks = list(stream_small)
    assert all(type(c) is bytes for c in sync_chunks)
    assert b"".join(sync_chunks) == expected_wire_small

    async_chunks = [c async for c in stream_small]
    assert all(type(c) is bytes for c in async_chunks)
    assert b"".join(async_chunks) == expected_wire_small

    # Request.read() and Request.aread() parity
    req_sync = httpx.Request(
        "POST",
        "https://upload.test/ba",
        headers={"Content-Type": f"multipart/form-data; boundary={boundary.decode()}"},
        files={
            "f": (
                "a.bin",
                typing.cast(typing.Any, _ReusingBytearrayReader(small_payloads)),
                "application/octet-stream",
            )
        },
    )
    assert req_sync.read() == expected_wire_small

    req_async = httpx.Request(
        "POST",
        "https://upload.test/ba",
        headers={"Content-Type": f"multipart/form-data; boundary={boundary.decode()}"},
        files={
            "f": (
                "a.bin",
                typing.cast(typing.Any, _ReusingBytearrayReader(small_payloads)),
                "application/octet-stream",
            )
        },
    )
    assert await req_async.aread() == expected_wire_small

    # 2. Large chunks (>64 KiB spanning multiple flushes AND direct >=CHUNK_SIZE yields)
    large_payloads = [
        b"1" * (cs // 2),
        b"2" * (cs // 2 + 128),
        b"3" * cs,
        b"4" * (cs + 17),
        b"5" * 1024,
        b"6" * 1024,
    ]
    large_expected = b"".join(large_payloads)
    expected_wire_large = _expected_part_body(boundary, "big.bin", large_expected)

    stream_large = MultipartStream(
        data={},
        files={
            "f": (
                "big.bin",
                typing.cast(typing.Any, _ReusingBytearrayReader(large_payloads)),
                "application/octet-stream",
            )
        },
        boundary=boundary,
    )
    large_sync_chunks = list(stream_large)
    assert all(type(c) is bytes for c in large_sync_chunks)
    assert b"".join(large_sync_chunks) == expected_wire_large

    large_async_chunks = [c async for c in stream_large]
    assert all(type(c) is bytes for c in large_async_chunks)
    assert b"".join(large_async_chunks) == expected_wire_large


@pytest.mark.anyio
async def test_pr36a_reusing_memoryview_reader_small_and_large_sync_async() -> None:
    boundary = b"PR36A-MV"
    cs = MultipartStream.CHUNK_SIZE

    payloads = [b"AAAA", b"BBBB", b"C" * cs, b"DDDD"]
    expected_payload = b"".join(payloads)
    expected_wire = _expected_part_body(boundary, "mv.bin", expected_payload)

    ff = FileField(
        "f",
        (
            "mv.bin",
            typing.cast(typing.Any, _ReusingMemoryviewReader(payloads)),
            "application/octet-stream",
        ),
    )
    rendered = list(ff.render_data())
    assert rendered == payloads
    assert all(type(c) is bytes for c in rendered)

    stream = MultipartStream(
        data={},
        files={
            "f": (
                "mv.bin",
                typing.cast(typing.Any, _ReusingMemoryviewReader(payloads)),
                "application/octet-stream",
            )
        },
        boundary=boundary,
    )
    sync_chunks = list(stream)
    assert all(type(c) is bytes for c in sync_chunks)
    assert b"".join(sync_chunks) == expected_wire

    async_chunks = [c async for c in stream]
    assert all(type(c) is bytes for c in async_chunks)
    assert b"".join(async_chunks) == expected_wire

    req_sync = httpx.Request(
        "POST",
        "https://upload.test/mv",
        headers={"Content-Type": f"multipart/form-data; boundary={boundary.decode()}"},
        files={
            "f": (
                "mv.bin",
                typing.cast(typing.Any, _ReusingMemoryviewReader(payloads)),
                "application/octet-stream",
            )
        },
    )
    assert req_sync.read() == expected_wire

    req_async = httpx.Request(
        "POST",
        "https://upload.test/mv",
        headers={"Content-Type": f"multipart/form-data; boundary={boundary.decode()}"},
        files={
            "f": (
                "mv.bin",
                typing.cast(typing.Any, _ReusingMemoryviewReader(payloads)),
                "application/octet-stream",
            )
        },
    )
    assert await req_async.aread() == expected_wire


@pytest.mark.anyio
async def test_pr36a_direct_buffers_custom_field_str_subclass_and_invalid_chunks() -> (
    None
):
    boundary = b"PR36A-MISC"

    # 1. Direct bytearray and memoryview passed in files= mutated after Request creation
    ba = bytearray(b"original-ba")
    mv_backing = bytearray(b"original-mv")
    mv = memoryview(mv_backing)

    req_ba = httpx.Request(
        "POST",
        "https://upload.test/direct",
        headers={"Content-Type": f"multipart/form-data; boundary={boundary.decode()}"},
        files={"f": ("a.bin", typing.cast(typing.Any, ba), "application/octet-stream")},
    )
    req_mv = httpx.Request(
        "POST",
        "https://upload.test/direct",
        headers={"Content-Type": f"multipart/form-data; boundary={boundary.decode()}"},
        files={"f": ("m.bin", typing.cast(typing.Any, mv), "application/octet-stream")},
    )
    ba[:] = b"MUTATED-BA!"
    mv_backing[:] = b"MUTATED-MV!"

    assert req_ba.read() == _expected_part_body(boundary, "a.bin", b"original-ba")
    assert await req_mv.aread() == _expected_part_body(
        boundary, "m.bin", b"original-mv"
    )

    # 2. DataField strictly rejects mutable bytearray / memoryview
    with pytest.raises(TypeError, match="Invalid type for value"):
        DataField("d", typing.cast(typing.Any, bytearray(b"abc")))
    with pytest.raises(TypeError, match="Invalid type for value"):
        DataField("d", typing.cast(typing.Any, memoryview(b"abc")))

    # 3. Custom field subclass yielding a reused bytearray from render()
    custom_stream = MultipartStream(data={}, files={}, boundary=boundary)
    custom_stream.fields = [_MutableRenderField("f", [b"XXXX", b"YYYY"])]
    custom_chunks = list(custom_stream)
    assert all(type(c) is bytes for c in custom_chunks)
    assert b"".join(custom_chunks) == _expected_part_body(
        boundary, "mut.bin", b"XXXXYYYY"
    )

    # 4. Mixed bytes / bytes-subclass / str / bytearray / memoryview chunks
    mixed_chunks: list[typing.Any] = [
        b"b1-",
        _BytesSubclass(b"sub-"),
        "utf8-é-",
        bytearray(b"ba-"),
        memoryview(b"mv"),
    ]
    ff_mixed = FileField(
        "f",
        (
            "mix.bin",
            typing.cast(typing.Any, _MixedChunkReader(mixed_chunks)),
            "application/octet-stream",
        ),
    )
    ff_out = list(ff_mixed.render_data())
    assert all(type(c) is bytes for c in ff_out)
    assert b"".join(ff_out) == "b1-sub-utf8-é-ba-mv".encode("utf-8")

    stream_mixed = MultipartStream(
        data={},
        files={
            "f": (
                "mix.bin",
                typing.cast(typing.Any, _MixedChunkReader(mixed_chunks)),
                "application/octet-stream",
            )
        },
        boundary=boundary,
    )
    assert b"".join(stream_mixed) == _expected_part_body(
        boundary, "mix.bin", "b1-sub-utf8-é-ba-mv".encode("utf-8")
    )

    # 5. Invalid non-bytes chunk (e.g. int 5) must raise TypeError, NEVER b"\x00"*5
    ff_bad = FileField(
        "f",
        (
            "bad.bin",
            typing.cast(typing.Any, _MixedChunkReader([5])),
            "application/octet-stream",
        ),
    )
    with pytest.raises(TypeError, match="Invalid type for file chunk"):
        list(ff_bad.render_data())

    stream_bad = MultipartStream(
        data={},
        files={
            "f": (
                "bad.bin",
                typing.cast(typing.Any, _MixedChunkReader([5])),
                "application/octet-stream",
            )
        },
        boundary=boundary,
    )
    with pytest.raises(TypeError, match="Invalid type for file chunk"):
        list(stream_bad)
