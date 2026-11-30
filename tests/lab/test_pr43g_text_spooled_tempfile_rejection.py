from __future__ import annotations

import io
import tempfile
import typing
from unittest import mock

import pytest

import httpx


@pytest.mark.parametrize("max_size", [1024, 2])
@pytest.mark.parametrize("encoding", ["utf-8", "latin-1", "utf-16"])
def test_pr43g_text_spooled_temporary_file_rejected_upfront(
    max_size: int,
    encoding: str,
) -> None:
    with tempfile.SpooledTemporaryFile(
        max_size=max_size, mode="w+", encoding=encoding
    ) as spooled_content:
        spooled_content.write("café\nline2")
        spooled_content.seek(0)
        with pytest.raises(TypeError, match="text-mode"):
            httpx.Request(
                "POST",
                "https://example.com/upload",
                content=typing.cast(typing.Any, spooled_content),
            )

    with tempfile.SpooledTemporaryFile(
        max_size=max_size, mode="w+", encoding=encoding
    ) as spooled_file:
        spooled_file.write("café\nline2")
        spooled_file.seek(0)
        with pytest.raises(TypeError, match="binary mode"):
            httpx.Request(
                "POST",
                "https://example.com/upload",
                files={"f": ("a.txt", typing.cast(typing.Any, spooled_file))},
            )


@pytest.mark.parametrize("max_size", [1024, 2])
def test_pr43g_binary_spooled_temporary_file_still_works_and_replays(
    max_size: int,
) -> None:
    payload = b"BINARY_SPOOLED_PAYLOAD_12345"

    with tempfile.SpooledTemporaryFile(max_size=max_size, mode="w+b") as spooled_c:
        spooled_c.write(payload)
        spooled_c.seek(0)
        req_c = httpx.Request(
            "POST",
            "https://example.com/upload",
            content=typing.cast(typing.Any, spooled_c),
        )
        assert req_c.headers["content-length"] == str(len(payload))
        assert b"".join(req_c.stream) == payload  # type: ignore[arg-type]
        assert b"".join(req_c.stream) == payload  # type: ignore[arg-type]

    with tempfile.SpooledTemporaryFile(max_size=max_size, mode="w+b") as spooled_f:
        spooled_f.write(payload)
        spooled_f.seek(0)
        req_f = httpx.Request(
            "POST",
            "https://example.com/upload",
            files={
                "f": (
                    "bin.dat",
                    typing.cast(typing.IO[bytes], spooled_f),
                    "application/octet-stream",
                )
            },
        )
        cl = int(req_f.headers["content-length"])
        body1 = b"".join(req_f.stream)  # type: ignore[arg-type]
        body2 = b"".join(req_f.stream)  # type: ignore[arg-type]
        assert len(body1) == cl
        assert body1 == body2
        assert payload in body1


def test_pr43g_mock_and_binary_adapters_with_private_text_file_not_rejected() -> None:
    from httpx._utils import _is_text_mode_stream

    # 1. Mock / MagicMock terminates in O(1) without infinite .file/_file synthesis
    assert _is_text_mode_stream(mock.MagicMock()) is False
    m = mock.MagicMock(spec=["read", "file", "_file"])
    m.read.side_effect = [b"mock-bytes", b""]
    assert _is_text_mode_stream(m) is False
    req_mock = httpx.Request("POST", "https://example.com/mock", files={"f": ("m", m)})
    assert b"mock-bytes" in req_mock.read()

    m_iter = mock.MagicMock(spec=["__iter__", "file", "_file"])
    m_iter.__iter__.return_value = iter([b"mock-iter"])
    req_mock_c = httpx.Request("POST", "https://example.com/mock", content=m_iter)
    assert req_mock_c.read() == b"mock-iter"

    # 2. Binary SyncByteStream & binary file-like adapter storing text in ._file
    class _Utf8ByteStream(httpx.SyncByteStream):
        def __init__(self, text: str) -> None:
            self._file = io.StringIO(text)
            self.file = io.StringIO(text)

        def __iter__(self) -> typing.Iterator[bytes]:
            yield self._file.read().encode("utf-8")

    req_stream = httpx.Request(
        "POST", "https://example.com/stream", content=_Utf8ByteStream("café")
    )
    assert req_stream.read() == "café".encode()

    class _BinaryIterAdapter:
        def __init__(self, text: str) -> None:
            self._file = io.StringIO(text)

        def __iter__(self) -> typing.Iterator[bytes]:
            yield self._file.read().encode("utf-8")

    req_adapter_c = httpx.Request(
        "POST",
        "https://example.com/adapter",
        content=_BinaryIterAdapter("hello"),
    )
    assert req_adapter_c.read() == b"hello"

    class _BinaryReadAdapter:
        def __init__(self, text: str) -> None:
            self._file = io.StringIO(text)

        def read(self, size: int = -1) -> bytes:
            return self._file.read(size).encode("utf-8")

    req_adapter_f = httpx.Request(
        "POST",
        "https://example.com/adapter",
        files={
            "f": ("a.bin", typing.cast(typing.IO[bytes], _BinaryReadAdapter("hello")))
        },
    )
    assert b"hello" in req_adapter_f.read()

    # 3. NamedTemporaryFile(mode="w+"), StringIO, and TextIOWrapper still rejected
    with tempfile.NamedTemporaryFile(mode="w+", encoding="utf-8") as ntf:
        ntf.write("text")
        ntf.seek(0)
        with pytest.raises(TypeError, match="text-mode"):
            httpx.Request(
                "POST", "https://example.com/ntf", content=typing.cast(typing.Any, ntf)
            )
        with pytest.raises(TypeError, match="binary mode"):
            httpx.Request(
                "POST",
                "https://example.com/ntf",
                files={"f": ("a.txt", typing.cast(typing.Any, ntf))},
            )

    with pytest.raises(TypeError, match="io.BytesIO"):
        httpx.Request(
            "POST",
            "https://example.com/sio",
            files={"f": ("a.txt", typing.cast(typing.Any, io.StringIO("hi")))},
        )
    with pytest.raises(TypeError, match="text-mode"):
        httpx.Request(
            "POST",
            "https://example.com/tw",
            content=typing.cast(
                typing.Any, io.TextIOWrapper(io.BytesIO(b"hi"), encoding="utf-8")
            ),
        )
