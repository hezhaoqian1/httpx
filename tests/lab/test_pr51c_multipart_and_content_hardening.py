from __future__ import annotations

import io
import typing

import pytest

import httpx
from httpx._content import AsyncIteratorByteStream, IteratorByteStream, encode_content
from httpx._multipart import FileField, MultipartStream

# ---------------------------------------------------------------------------
# Finding #5 (P1): FileField must not emit truncated bytes vs declared
# Content-Length when seek(0) fails on a non-zero-offset stream.
# ---------------------------------------------------------------------------


class _HalfSeekable:
    """Supports seek(0, SEEK_END) + tell(), but raises OSError on seek(0)."""

    def __init__(self, data: bytes, *, offset: int) -> None:
        self._buf = io.BytesIO(data)
        self._buf.seek(offset)

    def tell(self) -> int:
        return self._buf.tell()

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        if whence == io.SEEK_SET and offset == 0:
            raise OSError("cannot rewind to start")
        return self._buf.seek(offset, whence)

    def read(self, size: int = -1) -> bytes:
        return self._buf.read(size)


class _BrokenTellOnSeekFail:
    """seek(0) and tell() both raise OSError (unseekable pipe-like); read 1 succeeds."""

    def __init__(self, data: bytes) -> None:
        self._data = data
        self._done = False

    def tell(self) -> int:
        raise OSError("not tellable")

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        raise OSError("not seekable")

    def read(self, size: int = -1) -> bytes:
        if self._done:
            return b""
        self._done = True
        return self._data


def test_pr51c_file_field_rewind_failure_at_nonzero_offset_raises_oserror() -> None:
    half = _HalfSeekable(b"0123456789", offset=5)
    stream = MultipartStream(
        data={},
        files={"f": ("half.bin", typing.cast(typing.Any, half))},
        boundary=b"HALF51C",
    )
    assert stream.get_content_length() is not None
    with pytest.raises(OSError, match="cannot rewind to start"):
        b"".join(stream)

    # At offset 0, failing seek(0) does NOT truncate so reading succeeds cleanly.
    at_zero = _HalfSeekable(b"0123456789", offset=0)
    stream_zero = MultipartStream(
        data={},
        files={"f": ("zero.bin", typing.cast(typing.Any, at_zero))},
        boundary=b"ZERO51C",
    )
    body_zero = b"".join(stream_zero)
    assert len(body_zero) == stream_zero.get_content_length()
    assert b"0123456789" in body_zero

    # When seek(0) and tell() both raise OSError, read 1 works & read 2 fails.
    unseek = _BrokenTellOnSeekFail(b"pipe-data")
    ff = FileField("f", ("p.bin", typing.cast(typing.Any, unseek)))
    assert list(ff.render_data()) == [b"pipe-data"]
    with pytest.raises(httpx.StreamConsumed):
        list(ff.render_data())


# ---------------------------------------------------------------------------
# Finding #7 (P2): MultipartStream rejects invalid `files` containers & items
# (never unpacking 2-char strings like files=["ab"] or files="ab").
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_files", ["ab", "", b"ab", b"", bytearray(b"ab"), memoryview(b"ab"), 123]
)
def test_pr51c_multipart_rejects_invalid_files_container(
    bad_files: typing.Any,
) -> None:
    with pytest.raises(TypeError, match="Invalid type for 'files'"):
        MultipartStream(data={}, files=bad_files)

    class _SubMultipart(MultipartStream):
        pass

    with pytest.raises(TypeError, match="Invalid type for 'files'"):
        _SubMultipart(data={}, files=bad_files)


@pytest.mark.parametrize(
    ("bad_files", "exc_type"),
    [
        (["ab"], TypeError),
        ([b"ab"], TypeError),
        ([bytearray(b"ab")], TypeError),
        ([memoryview(b"ab")], TypeError),
        ([{"a": "1", "b": "2"}], TypeError),
        ([123], TypeError),
        ([("only_one",)], ValueError),
        ([("a", "b", "c")], ValueError),
    ],
)
def test_pr51c_multipart_rejects_invalid_file_items(
    bad_files: typing.Any,
    exc_type: type[Exception],
) -> None:
    with pytest.raises(exc_type):
        httpx.Request("POST", "https://example.org/upload", files=bad_files)

    class _SubMultipart(MultipartStream):
        pass

    with pytest.raises(exc_type):
        _SubMultipart(data={}, files=bad_files)


def test_pr51c_multipart_preserves_valid_files_mapping_and_sequence() -> None:
    class _SubMultipart(MultipartStream):
        pass

    s1 = MultipartStream(
        data={"k": "v"}, files=[("f", ("a.txt", b"hi"))], boundary=b"OK1"
    )
    s2 = _SubMultipart(data={"k": "v"}, files={"f": ("a.txt", b"hi")}, boundary=b"OK1")
    assert b"".join(s1) == b"".join(s2)


# ---------------------------------------------------------------------------
# Finding #9 (P2): DataField & FileField escape raw DEL (\x7f) as %7F in
# Content-Disposition name and filename parameters.
# ---------------------------------------------------------------------------


def test_pr51c_multipart_escapes_del_x7f_in_name_and_filename() -> None:
    stream = MultipartStream(
        data={"a\x7fb": "val"},
        files={"f\x7f1": ("fn\x7f.txt", b"hi")},
        boundary=b"DEL51C",
    )
    payload = b"".join(stream)
    assert b"\x7f" not in payload
    assert b'name="a%7Fb"' in payload
    assert b'name="f%7F1"; filename="fn%7F.txt"' in payload


# ---------------------------------------------------------------------------
# Finding #8 (P2): IteratorByteStream / AsyncIteratorByteStream require
# callable .read / .aread; encode_text / encode_html reject non-str.
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr51c_non_callable_read_aread_falls_back_to_iteration() -> None:
    class _NonCallableReadIter:
        read = "not-callable"

        def __iter__(self) -> typing.Iterator[bytes]:
            yield b"sync-"
            yield b"chunks"

    class _NonCallableAreadIter:
        aread = "not-callable"

        async def __aiter__(self) -> typing.AsyncIterator[bytes]:
            yield b"async-"
            yield b"chunks"

    _, s_stream = encode_content(_NonCallableReadIter())
    assert isinstance(s_stream, IteratorByteStream)
    assert b"".join(s_stream) == b"sync-chunks"
    # Replayable iterable (not treated as one-shot file-like)
    assert b"".join(s_stream) == b"sync-chunks"

    _, a_stream = encode_content(_NonCallableAreadIter())
    assert isinstance(a_stream, AsyncIteratorByteStream)
    assert b"".join([c async for c in a_stream]) == b"async-chunks"
    assert b"".join([c async for c in a_stream]) == b"async-chunks"


@pytest.mark.parametrize("bad_val", [123, b"bytes", ["list"]])
def test_pr51c_encode_text_and_html_reject_non_str(bad_val: typing.Any) -> None:
    with pytest.raises(TypeError, match="Expected str for 'text'"):
        httpx.Response(200, text=bad_val)
    with pytest.raises(TypeError, match="Expected str for 'html'"):
        httpx.Response(200, html=bad_val)
    assert httpx.Response(200, text="ok").text == "ok"
    assert httpx.Response(200, html="<p>ok</p>").text == "<p>ok</p>"
