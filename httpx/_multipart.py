from __future__ import annotations

import collections.abc
import io
import mimetypes
import os
import re
import typing
from pathlib import Path

from ._exceptions import StreamConsumed
from ._types import (
    AsyncByteStream,
    FileContent,
    FileTypes,
    RequestData,
    RequestFiles,
    SyncByteStream,
)
from ._utils import (
    _is_seekable_filelike,
    _is_text_mode_stream,
    peek_filelike_length,
    primitive_value_to_str,
)

_HTML5_FORM_ENCODING_REPLACEMENTS = {'"': "%22", "\\": "\\\\", "\x7f": "%7F"}
_HTML5_FORM_ENCODING_REPLACEMENTS.update(
    {chr(c): "%{:02X}".format(c) for c in range(0x1F + 1) if c != 0x1B}
)
_FORM_PARAM_SUB = re.compile(r'[\x00-\x1a\x1c-\x1f\x7f"\\]').sub
_HEADER_NAME_FULLMATCH = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+").fullmatch
_INVALID_HEADER_VALUE_SEARCH = re.compile(r"[\x00-\x08\x0a-\x1f\x7f]").search
_MAX_BOUNDARY_LENGTH = 70
# RFC 9110 §5.6.2 HTTP tchar bytes (valid unquoted tokens without HTTP delimiters).
_VALID_BOUNDARY_BYTES = (
    b"!#$%&'*+-.^_`|~0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
)


def _chunk_to_bytes(chunk: typing.Any) -> bytes:
    if isinstance(chunk, (bytes, bytearray, memoryview)):
        return bytes(chunk)
    if isinstance(chunk, str):
        return chunk.encode("utf-8")
    raise TypeError(
        "Invalid type for file chunk. Expected bytes, bytearray, memoryview, "
        f"or str, got {type(chunk)}: {chunk!r}"
    )


def _replace_form_param(match: typing.Match[str]) -> str:
    return _HTML5_FORM_ENCODING_REPLACEMENTS[match.group(0)]


def _format_form_param(name: str, value: str) -> bytes:
    """
    Encode a name/value pair within a multipart form.
    """
    if not value.isprintable() or '"' in value or "\\" in value:
        value = _FORM_PARAM_SUB(_replace_form_param, value)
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
    if raw_name is None:
        return "upload"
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

    __slots__ = ("name", "value", "_headers", "_data")

    def __init__(self, name: str, value: str | bytes | int | float | None) -> None:
        if not isinstance(name, str):
            raise TypeError(
                f"Invalid type for name. Expected str, got {type(name)}: {name!r}"
            )
        if type(value) is str:
            self.value: str | bytes = value
        elif type(value) is bytes:
            self.value = value
        elif value is None or isinstance(value, (str, bytes, int, float)):
            self.value = (
                value if isinstance(value, bytes) else primitive_value_to_str(value)
            )
        else:
            raise TypeError(
                "Invalid type for value. Expected primitive type,"
                f" got {type(value)}: {value!r}"
            )
        self.name = name
        self._headers: bytes | None = None
        self._data: bytes | None = None

    def render_headers(self) -> bytes:
        headers = self._headers
        if headers is None:
            name = self.name
            if not name.isprintable() or '"' in name or "\\" in name:
                name = _FORM_PARAM_SUB(_replace_form_param, name)
            headers = f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
            self._headers = headers

        return headers

    def render_data(self) -> bytes:
        data = self._data
        if data is None:
            value = self.value
            data = value.encode() if isinstance(value, str) else value
            self._data = data

        return data

    def get_length(self) -> int:
        return len(self.render_headers()) + len(self.render_data())

    def render(self) -> typing.Iterator[bytes]:
        yield self.render_headers()
        yield self.render_data()


class FileField:
    """
    A single file field item, within a multipart form field.
    """

    CHUNK_SIZE = 64 * 1024
    __slots__ = ("name", "filename", "file", "headers", "_headers", "_is_consumed")

    def __init__(self, name: str, value: FileTypes) -> None:
        if not isinstance(name, str):
            raise TypeError(
                f"Invalid type for name. Expected str, got {type(name)}: {name!r}"
            )
        self.name = name

        fileobj: FileContent

        headers: dict[str, str]
        content_type: str | None = None
        raw_headers: typing.Mapping[str, str] | None = None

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
                if type(raw_headers) is not dict and not isinstance(
                    raw_headers, collections.abc.Mapping
                ):
                    raise TypeError(
                        "Invalid type for headers. Expected mapping, "
                        f"got {type(raw_headers)}: {raw_headers!r}"
                    )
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

        if not raw_headers:
            if content_type is not None:
                if (
                    not content_type.isprintable()
                    and _INVALID_HEADER_VALUE_SEARCH(content_type) is not None
                ):
                    raise ValueError(
                        f"Invalid multipart header value: {content_type!r}"
                    )
                headers = {"Content-Type": content_type}
            else:
                headers = {}
        else:
            headers = dict(raw_headers)
            has_content_type_header = False
            seen_headers: set[str] = set()
            for header_name, header_value in headers.items():
                if not isinstance(header_name, str) or not isinstance(
                    header_value, str
                ):
                    raise TypeError(
                        "Invalid type for multipart header. "
                        "Expected str name and value, "
                        f"got ({type(header_name)}, {type(header_value)})."
                    )
                if not _HEADER_NAME_FULLMATCH(header_name):
                    raise ValueError(f"Invalid multipart header name: {header_name!r}")
                lower_name = header_name.lower()
                if lower_name == "content-disposition":
                    raise ValueError(
                        "Multipart part headers must not override "
                        "'Content-Disposition'."
                    )
                if lower_name in seen_headers:
                    raise ValueError(
                        f"Duplicate multipart header name: {header_name!r}"
                    )
                seen_headers.add(lower_name)
                if lower_name == "content-type":
                    has_content_type_header = True
                if (
                    not header_value.isprintable()
                    and _INVALID_HEADER_VALUE_SEARCH(header_value) is not None
                ):
                    raise ValueError(
                        f"Invalid multipart header value: {header_value!r}"
                    )

            if content_type is not None and not has_content_type_header:
                # note that unlike requests, we ignore the content_type provided in
                # the 3rd tuple element if it is also included in the headers;
                # requests does the opposite (overwriting with the 3rd tuple element)
                if (
                    not content_type.isprintable()
                    and _INVALID_HEADER_VALUE_SEARCH(content_type) is not None
                ):
                    raise ValueError(
                        f"Invalid multipart header value: {content_type!r}"
                    )
                headers["Content-Type"] = content_type

        file_type = type(fileobj)
        if (
            file_type is not bytes
            and file_type is not str
            and file_type is not io.BytesIO
        ):
            if isinstance(fileobj, io.StringIO):
                raise TypeError(
                    "Multipart file uploads require 'io.BytesIO', not 'io.StringIO'."
                )
            if _is_text_mode_stream(fileobj):
                raise TypeError(
                    "Multipart file uploads must be opened in binary mode, "
                    "not text mode."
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
        self._headers: bytes | None = None
        self._is_consumed: bool = False

    def get_length(self) -> int | None:
        headers = self.render_headers()
        file_obj = self.file

        if type(file_obj) is io.BytesIO:
            if file_obj.closed:
                return None
            pos = file_obj.tell()
            size = file_obj.seek(0, io.SEEK_END)
            file_obj.seek(pos)
            return len(headers) + size

        if isinstance(file_obj, bytes):
            return len(headers) + len(file_obj)
        if isinstance(file_obj, str):
            return len(headers) + len(file_obj.encode())

        file_length = peek_filelike_length(file_obj, from_start=True)

        # If we can't determine the filesize without reading it into memory,
        # then return `None` here, to indicate an unknown file length.
        if file_length is None:
            return None

        return len(headers) + file_length

    def render_headers(self) -> bytes:
        headers = self._headers
        if headers is None:
            name = self.name
            if not name.isprintable() or '"' in name or "\\" in name:
                name = _FORM_PARAM_SUB(_replace_form_param, name)
            filename = self.filename
            if filename:
                if not filename.isprintable() or '"' in filename or "\\" in filename:
                    filename = _FORM_PARAM_SUB(_replace_form_param, filename)
                head = (
                    f'Content-Disposition: form-data; name="{name}"; '
                    f'filename="{filename}"'
                )
            else:
                head = f'Content-Disposition: form-data; name="{name}"'

            part_headers = self.headers
            if len(part_headers) == 1:
                ((header_name, header_value),) = part_headers.items()
                headers = f"{head}\r\n{header_name}: {header_value}\r\n\r\n".encode()
            elif part_headers:
                parts = [head]
                for header_name, header_value in part_headers.items():
                    parts.append(f"\r\n{header_name}: {header_value}")
                parts.append("\r\n\r\n")
                headers = "".join(parts).encode()
            else:
                headers = f"{head}\r\n\r\n".encode()
            self._headers = headers

        return headers

    def _rewind_for_read(self, file_obj: typing.IO[bytes]) -> None:
        if type(file_obj) is io.BytesIO and not file_obj.closed:
            file_obj.seek(0)
            return
        seekable = False
        seek_exc: OSError | None = None
        if hasattr(file_obj, "seek") and _is_seekable_filelike(file_obj):
            try:
                file_obj.seek(0)
                seekable = True
            except OSError as exc:
                seek_exc = exc
        if not seekable and self._is_consumed:
            raise StreamConsumed()
        if seek_exc is not None:
            tell = getattr(file_obj, "tell", None)
            if callable(tell):
                try:
                    pos = tell()
                except OSError:
                    pos = 0
                if pos != 0:
                    raise seek_exc
        self._is_consumed = True

    def render_data(self) -> typing.Iterator[bytes]:
        file_obj = self.file
        if isinstance(file_obj, bytes):
            yield file_obj
            return
        if isinstance(file_obj, str):
            yield file_obj.encode()
            return

        self._rewind_for_read(file_obj)
        read = file_obj.read
        chunk_size = self.CHUNK_SIZE
        chunk = read(chunk_size)
        while chunk:
            yield chunk if type(chunk) is bytes else _chunk_to_bytes(chunk)
            chunk = read(chunk_size)

    def render(self) -> typing.Iterator[bytes]:
        yield self.render_headers()
        yield from self.render_data()


def _iter_file_items(
    files: RequestFiles,
) -> typing.Iterator[tuple[str, FileTypes]]:
    if type(files) is dict or isinstance(files, collections.abc.Mapping):
        yield from files.items()
        return
    if not isinstance(files, collections.abc.Iterable) or isinstance(
        files, (str, bytes, bytearray, memoryview)
    ):
        raise TypeError(
            "Invalid type for 'files'. Expected a mapping or iterable of "
            f"(name, value) pairs, got {type(files).__name__}."
        )
    for item in files:
        if isinstance(
            item, (str, bytes, bytearray, memoryview, collections.abc.Mapping)
        ) or not isinstance(item, collections.abc.Iterable):
            raise TypeError(
                "Invalid item in 'files'. Expected a (name, value) pair, "
                f"got {type(item).__name__}."
            )
        pair = tuple(item)
        if len(pair) != 2:
            raise ValueError(
                f"Invalid item in 'files'. Expected a 2-tuple, got length {len(pair)}."
            )
        name, value = typing.cast(typing.Tuple[str, FileTypes], pair)
        yield name, value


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
        elif (
            not boundary
            or len(boundary) > _MAX_BOUNDARY_LENGTH
            or boundary.translate(None, _VALID_BOUNDARY_BYTES)
        ):
            raise ValueError("Invalid multipart boundary.")

        self.boundary = boundary
        self.content_type = f"multipart/form-data; boundary={boundary.decode('ascii')}"
        if type(self) is MultipartStream:
            fields: list[FileField | DataField] = []
            append = fields.append
            if data:
                for name, value in data.items():
                    if type(value) is not str and isinstance(value, (tuple, list)):
                        for item in value:
                            append(DataField(name, item))
                    else:
                        append(DataField(name, value))

            if type(files) is dict:
                for name, value in files.items():
                    append(FileField(name, value))
            else:
                for name, value in _iter_file_items(files):
                    append(FileField(name, value))

            self.fields = fields
        else:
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

        for name, value in _iter_file_items(files):
            yield FileField(name=name, value=value)

    def iter_chunks(self) -> typing.Iterator[bytes]:
        boundary = self.boundary
        boundary_prefix = b"--" + boundary + b"\r\n"
        boundary_prefix_len = len(boundary_prefix)
        buf: list[bytes] = []
        buf_len = 0
        chunk_size = self.CHUNK_SIZE

        for field in self.fields:
            if type(field) is DataField:
                headers = field._headers
                if headers is None:
                    headers = field.render_headers()
                data = field._data
                if data is None:
                    data = field.render_data()
                next_len = buf_len + boundary_prefix_len + len(headers) + len(data)
                if next_len < chunk_size:
                    buf.extend((boundary_prefix, headers, data, b"\r\n"))
                    buf_len = next_len + 2
                    continue
                chunks: typing.Iterable[bytes] = (headers, data)
            elif type(field) is FileField:
                headers = field._headers
                if headers is None:
                    headers = field.render_headers()
                file_obj = field.file
                if isinstance(file_obj, (bytes, str)):
                    data = file_obj.encode() if isinstance(file_obj, str) else file_obj
                    next_len = buf_len + boundary_prefix_len + len(headers) + len(data)
                    if next_len < chunk_size:
                        buf.extend((boundary_prefix, headers, data, b"\r\n"))
                        buf_len = next_len + 2
                        continue
                    chunks = (headers, data)
                else:
                    field._rewind_for_read(file_obj)
                    buf.append(boundary_prefix)
                    buf_len += boundary_prefix_len
                    h_len = len(headers)
                    if h_len >= chunk_size:
                        yield b"".join(buf)
                        buf.clear()
                        buf_len = 0
                        yield headers
                    else:
                        buf.append(headers)
                        buf_len += h_len
                        if buf_len >= chunk_size:
                            yield b"".join(buf)
                            buf.clear()
                            buf_len = 0

                    read = file_obj.read
                    file_chunk_size = field.CHUNK_SIZE
                    chunk = read(file_chunk_size)
                    while chunk:
                        if type(chunk) is not bytes:
                            chunk = _chunk_to_bytes(chunk)
                        c_len = len(chunk)
                        if c_len >= chunk_size:
                            if buf:
                                yield b"".join(buf)
                                buf.clear()
                                buf_len = 0
                            yield chunk
                        else:
                            buf.append(chunk)
                            buf_len += c_len
                            if buf_len >= chunk_size:
                                yield b"".join(buf)
                                buf.clear()
                                buf_len = 0
                        chunk = read(file_chunk_size)

                    buf.append(b"\r\n")
                    buf_len += 2
                    continue
            else:
                chunks = field.render()

            buf.append(boundary_prefix)
            buf_len += boundary_prefix_len
            for chunk in chunks:
                if not chunk:
                    continue
                if type(chunk) is not bytes:
                    chunk = _chunk_to_bytes(chunk)
                c_len = len(chunk)
                if c_len >= chunk_size:
                    if buf:
                        yield b"".join(buf)
                        buf.clear()
                        buf_len = 0
                    yield chunk
                else:
                    buf.append(chunk)
                    buf_len += c_len
                    if buf_len >= chunk_size:
                        yield b"".join(buf)
                        buf.clear()
                        buf_len = 0
            buf.append(b"\r\n")
            buf_len += 2

        buf.append(b"--" + boundary + b"--\r\n")
        yield b"".join(buf)

    def get_content_length(self) -> int | None:
        """
        Return the length of the multipart encoded content, or `None` if
        any of the files have a length that cannot be determined upfront.
        """
        boundary_length = len(self.boundary)
        field_overhead = boundary_length + 6  # b"--{boundary}\r\n" + b"\r\n"
        length = boundary_length + 6  # b"--{boundary}--\r\n"

        for field in self.fields:
            if type(field) is DataField:
                headers = field._headers
                if headers is None:
                    headers = field.render_headers()
                data = field._data
                if data is None:
                    data = field.render_data()
                length += field_overhead + len(headers) + len(data)
            else:
                field_length = field.get_length()
                if field_length is None:
                    return None
                length += field_overhead + field_length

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
