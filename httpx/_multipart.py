from __future__ import annotations

import io
import mimetypes
import os
import re
import typing
from pathlib import Path

from ._types import (
    AsyncByteStream,
    FileContent,
    FileTypes,
    RequestData,
    RequestFiles,
    SyncByteStream,
)
from ._utils import (
    peek_filelike_length,
    primitive_value_to_str,
    to_bytes,
)

_HTML5_FORM_ENCODING_REPLACEMENTS = {'"': "%22", "\\": "\\\\"}
_HTML5_FORM_ENCODING_REPLACEMENTS.update(
    {chr(c): "%{:02X}".format(c) for c in range(0x1F + 1) if c != 0x1B}
)
_HTML5_FORM_ENCODING_RE = re.compile(
    r"|".join([re.escape(c) for c in _HTML5_FORM_ENCODING_REPLACEMENTS.keys()])
)
_HEADER_NAME_RE = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")


def _format_form_param(name: str, value: str) -> bytes:
    """
    Encode a name/value pair within a multipart form.
    """

    def replacer(match: typing.Match[str]) -> str:
        return _HTML5_FORM_ENCODING_REPLACEMENTS[match.group(0)]

    value = _HTML5_FORM_ENCODING_RE.sub(replacer, value)
    return f'{name}="{value}"'.encode()


def _guess_content_type(filename: str | None) -> str | None:
    """
    Guesses the mimetype based on a filename. Defaults to `application/octet-stream`.

    Returns `None` if `filename` is `None` or empty.
    """
    if filename:
        return mimetypes.guess_type(filename)[0] or "application/octet-stream"
    return None


def _infer_filename(value: typing.Any) -> str:
    raw_name = getattr(value, "name", None)
    if isinstance(raw_name, os.PathLike):
        raw_name = os.fspath(raw_name)
    if isinstance(raw_name, bytes):
        decoded = raw_name.decode("utf-8", errors="replace")
    elif isinstance(raw_name, str):
        decoded = raw_name.encode("utf-8", errors="replace").decode("utf-8")
    else:
        return "upload"
    return Path(decoded).name or "upload"


def get_multipart_boundary_from_content_type(
    content_type: bytes | None,
) -> bytes | None:
    if not content_type:
        return None
    media_type, _, params = content_type.partition(b";")
    if media_type.strip(b" \t").lower() != b"multipart/form-data":
        return None
    # parse boundary according to
    # https://www.rfc-editor.org/rfc/rfc2046#section-5.1.1
    n = len(params)
    i = 0
    found = False
    boundary: bytes | None = None
    while i < n:
        while i < n and params[i] in b" \t;":
            i += 1
        if i >= n:
            break
        key_start = i
        while i < n and params[i] not in b"=;":
            i += 1
        key = params[key_start:i].strip(b" \t").lower()
        if i >= n or params[i] == ord(";"):
            continue
        i += 1  # skip '='
        while i < n and params[i] in b" \t":
            i += 1
        if i < n and params[i] == ord('"'):
            val_start = i
            i += 1
            buf = bytearray()
            closed = False
            while i < n:
                ch = params[i]
                if ch == ord("\\") and i + 1 < n:
                    buf.append(params[i + 1])
                    i += 2
                elif ch == ord('"'):
                    i += 1
                    closed = True
                    break
                else:
                    buf.append(ch)
                    i += 1
            tail_start = i
            while i < n and params[i] != ord(";"):
                i += 1
            if closed and not params[tail_start:i].strip(b" \t"):
                value = bytes(buf)
            else:
                value = params[val_start:i].strip(b" \t")
        else:
            val_start = i
            while i < n and params[i] != ord(";"):
                i += 1
            value = params[val_start:i].strip(b" \t")
        if key == b"boundary":
            if found and value != boundary:
                return b""
            found = True
            boundary = value
    return boundary if found else None


class DataField:
    """
    A single form field item, within a multipart form field.
    """

    def __init__(self, name: str, value: str | bytes | int | float | None) -> None:
        if not isinstance(name, str):
            raise TypeError(
                f"Invalid type for name. Expected str, got {type(name)}: {name!r}"
            )
        if value is not None and not isinstance(value, (str, bytes, int, float)):
            raise TypeError(
                "Invalid type for value. Expected primitive type,"
                f" got {type(value)}: {value!r}"
            )
        self.name = name
        self.value: str | bytes = (
            value if isinstance(value, bytes) else primitive_value_to_str(value)
        )

    def render_headers(self) -> bytes:
        if not hasattr(self, "_headers"):
            name = _format_form_param("name", self.name)
            self._headers = b"".join(
                [b"Content-Disposition: form-data; ", name, b"\r\n\r\n"]
            )

        return self._headers

    def render_data(self) -> bytes:
        if not hasattr(self, "_data"):
            self._data = to_bytes(self.value)

        return self._data

    def get_length(self) -> int:
        headers = self.render_headers()
        data = self.render_data()
        return len(headers) + len(data)

    def render(self) -> typing.Iterator[bytes]:
        yield self.render_headers()
        yield self.render_data()


class FileField:
    """
    A single file field item, within a multipart form field.
    """

    CHUNK_SIZE = 64 * 1024

    def __init__(self, name: str, value: FileTypes) -> None:
        if not isinstance(name, str):
            raise TypeError(
                f"Invalid type for name. Expected str, got {type(name)}: {name!r}"
            )
        self.name = name

        fileobj: FileContent

        headers: dict[str, str] = {}
        content_type: str | None = None

        # This large tuple based API largely mirror's requests' API
        # It would be good to think of better APIs for this that we could
        # include in httpx 2.0 since variable length tuples(especially of 4 elements)
        # are quite unwieldly
        if isinstance(value, tuple):
            if len(value) == 2:
                # neither the 3rd parameter (content_type) nor the 4th (headers)
                # was included
                filename, fileobj = value
            elif len(value) == 3:
                filename, fileobj, content_type = value
            elif len(value) == 4:
                # all 4 parameters included
                filename, fileobj, content_type, raw_headers = value
                if not isinstance(raw_headers, typing.Mapping):
                    raise TypeError(
                        "Invalid type for headers. Expected mapping, "
                        f"got {type(raw_headers)}: {raw_headers!r}"
                    )
                headers = dict(raw_headers)
            else:
                raise ValueError(
                    "Invalid file tuple length. Expected 2, 3, or 4 elements, "
                    f"got {len(value)}."
                )
        else:
            filename = _infer_filename(value)
            fileobj = value

        if filename is not None and not isinstance(filename, str):
            raise TypeError(
                "Invalid type for filename. Expected str or None, "
                f"got {type(filename)}: {filename!r}"
            )
        if content_type is not None and not isinstance(content_type, str):
            raise TypeError(
                "Invalid type for content_type. Expected str or None, "
                f"got {type(content_type)}: {content_type!r}"
            )

        if content_type is None:
            content_type = _guess_content_type(filename)

        has_content_type_header = False
        for header_name, header_value in headers.items():
            if not isinstance(header_name, str) or not isinstance(header_value, str):
                raise TypeError(
                    "Invalid type for multipart header. Expected str name and value, "
                    f"got ({type(header_name)}, {type(header_value)})."
                )
            if header_name.lower() == "content-type":
                has_content_type_header = True

        if content_type is not None and not has_content_type_header:
            # note that unlike requests, we ignore the content_type provided in the 3rd
            # tuple element if it is also included in the headers requests does
            # the opposite (it overwrites the headerwith the 3rd tuple element)
            headers["Content-Type"] = content_type

        seen_headers: set[str] = set()
        for header_name, header_value in headers.items():
            if not _HEADER_NAME_RE.fullmatch(header_name):
                raise ValueError(f"Invalid multipart header name: {header_name!r}")
            lower_name = header_name.lower()
            if lower_name == "content-disposition":
                raise ValueError(
                    "Multipart part headers must not override 'Content-Disposition'."
                )
            if lower_name in seen_headers:
                raise ValueError(f"Duplicate multipart header name: {header_name!r}")
            seen_headers.add(lower_name)
            if any(
                (ord(ch) < 0x20 and ch != "\t") or ord(ch) == 0x7F
                for ch in header_value
            ):
                raise ValueError(f"Invalid multipart header value: {header_value!r}")

        if isinstance(fileobj, io.StringIO):
            raise TypeError(
                "Multipart file uploads require 'io.BytesIO', not 'io.StringIO'."
            )
        if isinstance(fileobj, io.TextIOBase) or isinstance(
            getattr(fileobj, "file", None), io.TextIOBase
        ):
            raise TypeError(
                "Multipart file uploads must be opened in binary mode, not text mode."
            )
        if isinstance(fileobj, (bytearray, memoryview)):
            fileobj = bytes(fileobj)
        elif not isinstance(fileobj, (bytes, str)) and not callable(
            getattr(fileobj, "read", None)
        ):
            raise TypeError(
                "Invalid type for file content. Expected bytes, str, or a readable "
                f"binary file-like object, got {type(fileobj)}: {fileobj!r}"
            )

        self.filename = filename
        self.file = fileobj
        self.headers = headers

    def get_length(self) -> int | None:
        headers = self.render_headers()

        if isinstance(self.file, (str, bytes)):
            return len(headers) + len(to_bytes(self.file))

        file_length = peek_filelike_length(self.file, from_start=True)

        # If we can't determine the filesize without reading it into memory,
        # then return `None` here, to indicate an unknown file length.
        if file_length is None:
            return None

        return len(headers) + file_length

    def render_headers(self) -> bytes:
        if not hasattr(self, "_headers"):
            parts = [
                b"Content-Disposition: form-data; ",
                _format_form_param("name", self.name),
            ]
            if self.filename:
                filename = _format_form_param("filename", self.filename)
                parts.extend([b"; ", filename])
            for header_name, header_value in self.headers.items():
                key, val = f"\r\n{header_name}: ".encode(), header_value.encode()
                parts.extend([key, val])
            parts.append(b"\r\n\r\n")
            self._headers = b"".join(parts)

        return self._headers

    def render_data(self) -> typing.Iterator[bytes]:
        if isinstance(self.file, (str, bytes)):
            yield to_bytes(self.file)
            return

        if hasattr(self.file, "seek"):
            try:
                self.file.seek(0)
            except OSError:
                pass

        chunk = self.file.read(self.CHUNK_SIZE)
        while chunk:
            yield to_bytes(chunk)
            chunk = self.file.read(self.CHUNK_SIZE)

    def render(self) -> typing.Iterator[bytes]:
        yield self.render_headers()
        yield from self.render_data()


class MultipartStream(SyncByteStream, AsyncByteStream):
    """
    Request content as streaming multipart encoded form data.
    """

    CHUNK_SIZE = 64 * 1024

    def __init__(
        self,
        data: RequestData,
        files: RequestFiles,
        boundary: bytes | None = None,
    ) -> None:
        if boundary is None:
            boundary = os.urandom(16).hex().encode("ascii")
        elif not isinstance(boundary, bytes):
            raise TypeError(
                "Invalid type for boundary. Expected bytes or None, "
                f"got {type(boundary)}: {boundary!r}"
            )
        elif not boundary or any(
            b <= 0x20 or b >= 0x7F or b in b';\\"' for b in boundary
        ):
            raise ValueError("Invalid multipart boundary.")

        self.boundary = boundary
        self.content_type = "multipart/form-data; boundary=%s" % boundary.decode(
            "ascii"
        )
        self.fields = list(self._iter_fields(data, files))

    def _iter_fields(
        self, data: RequestData, files: RequestFiles
    ) -> typing.Iterator[FileField | DataField]:
        for name, value in data.items():
            if isinstance(value, (tuple, list)):
                for item in value:
                    yield DataField(name=name, value=item)
            else:
                yield DataField(name=name, value=value)

        file_items = files.items() if isinstance(files, typing.Mapping) else files
        for name, value in file_items:
            yield FileField(name=name, value=value)

    def iter_chunks(self) -> typing.Iterator[bytes]:
        boundary_prefix = b"--%s\r\n" % self.boundary
        buf: list[bytes] = []
        buf_len = 0
        chunk_size = self.CHUNK_SIZE

        for field in self.fields:
            buf.append(boundary_prefix)
            buf_len += len(boundary_prefix)
            for chunk in field.render():
                if not chunk:
                    continue
                if len(chunk) >= chunk_size:
                    if buf:
                        yield b"".join(buf)
                        buf.clear()
                        buf_len = 0
                    yield chunk
                else:
                    buf.append(chunk)
                    buf_len += len(chunk)
                    if buf_len >= chunk_size:
                        yield b"".join(buf)
                        buf.clear()
                        buf_len = 0
            buf.append(b"\r\n")
            buf_len += 2

        buf.append(b"--%s--\r\n" % self.boundary)
        yield b"".join(buf)

    def get_content_length(self) -> int | None:
        """
        Return the length of the multipart encoded content, or `None` if
        any of the files have a length that cannot be determined upfront.
        """
        boundary_length = len(self.boundary)
        length = 0

        for field in self.fields:
            field_length = field.get_length()
            if field_length is None:
                return None

            length += 2 + boundary_length + 2  # b"--{boundary}\r\n"
            length += field_length
            length += 2  # b"\r\n"

        length += 2 + boundary_length + 4  # b"--{boundary}--\r\n"
        return length

    # Content stream interface.

    def get_headers(self) -> dict[str, str]:
        content_length = self.get_content_length()
        content_type = self.content_type
        if content_length is None:
            return {"Transfer-Encoding": "chunked", "Content-Type": content_type}
        return {"Content-Length": str(content_length), "Content-Type": content_type}

    def __iter__(self) -> typing.Iterator[bytes]:
        return self.iter_chunks()

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        for chunk in self.iter_chunks():
            yield chunk
