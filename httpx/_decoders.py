"""
Handlers for Content-Encoding.

See: https://developer.mozilla.org/en-US/docs/Web/HTTP/Headers/Content-Encoding
"""

from __future__ import annotations

import codecs
import typing
import zlib

from ._exceptions import DecodingError

# Brotli support is optional
try:
    # The C bindings in `brotli` are recommended for CPython.
    import brotli
except ImportError:  # pragma: no cover
    try:
        # The CFFI bindings in `brotlicffi` are recommended for PyPy
        # and other environments.
        import brotlicffi as brotli
    except ImportError:
        brotli = None


# Zstandard support is optional
zstandard: typing.Any
try:
    import zstandard as _zstandard

    zstandard = _zstandard
except ImportError:  # pragma: no cover
    zstandard = None


class ContentDecoder:
    def decode(self, data: bytes) -> bytes:
        raise NotImplementedError()  # pragma: no cover

    def flush(self) -> bytes:
        raise NotImplementedError()  # pragma: no cover


class IdentityDecoder(ContentDecoder):
    """
    Handle unencoded data.
    """

    def decode(self, data: bytes) -> bytes:
        return data

    def flush(self) -> bytes:
        return b""


class DeflateDecoder(ContentDecoder):
    """
    Handle 'deflate' decoding.

    See: https://stackoverflow.com/questions/1838699
    """

    _FALLBACK_BUFFER_LIMIT = 64

    def __init__(self) -> None:
        self.first_attempt = True
        self.decompressor = zlib.decompressobj()
        self._buffer = b""
        self._fallback_buffer = b""
        self.seen_data = False
        self._flushed = False

    def decode(self, data: bytes) -> bytes:
        if not data:
            return b""
        if self._flushed or self.decompressor.eof:
            raise DecodingError("Unexpected trailing data after deflate stream")

        self.seen_data = True
        if self.first_attempt and not self._fallback_buffer:
            data = self._buffer + data
            if len(data) < 2:
                self._buffer = data
                return b""
            self._buffer = b""

        was_first_attempt = self.first_attempt
        try:
            output = self.decompressor.decompress(data)
        except zlib.error as exc:
            if was_first_attempt and "incorrect data check" not in str(exc):
                replay = self._fallback_buffer + data
                self.first_attempt = False
                self._fallback_buffer = b""
                self.decompressor = zlib.decompressobj(-zlib.MAX_WBITS)
                return self.decode(replay)
            raise DecodingError(str(exc)) from exc

        if self.decompressor.unused_data:
            raise DecodingError("Unexpected trailing data after deflate stream")
        if was_first_attempt:
            if (
                output
                or self.decompressor.eof
                or len(self._fallback_buffer) + len(data) > self._FALLBACK_BUFFER_LIMIT
            ):
                self.first_attempt = False
                self._fallback_buffer = b""
            else:
                self._fallback_buffer += data
        return output

    def flush(self) -> bytes:
        if not self.seen_data:
            return b""
        if self._flushed:
            if not self.decompressor.eof:
                raise DecodingError("Deflate data is incomplete")
            return b""
        self._flushed = True
        try:
            data = self._buffer
            self._buffer = b""
            output = (
                self.decompressor.decompress(data) if data else b""
            ) + self.decompressor.flush()
        except zlib.error as exc:  # pragma: no cover
            raise DecodingError(str(exc)) from exc
        if not self.decompressor.eof:
            raise DecodingError("Deflate data is incomplete")
        return output


class GZipDecoder(ContentDecoder):
    """
    Handle 'gzip' decoding.

    See: https://stackoverflow.com/questions/1838699
    """

    def __init__(self) -> None:
        self.decompressor = zlib.decompressobj(zlib.MAX_WBITS | 16)
        self.seen_data = False

    def decode(self, data: bytes) -> bytes:
        if not data:
            return b""
        self.seen_data = True
        try:
            output = self.decompressor.decompress(data)
            if not (self.decompressor.eof and self.decompressor.unused_data):
                return output
            parts = [output]
            while self.decompressor.eof and self.decompressor.unused_data:
                unused_data = self.decompressor.unused_data
                self.decompressor = zlib.decompressobj(zlib.MAX_WBITS | 16)
                parts.append(self.decompressor.decompress(unused_data))
            return b"".join(parts)
        except zlib.error as exc:
            raise DecodingError(str(exc)) from exc

    def flush(self) -> bytes:
        if not self.seen_data:
            return b""
        try:
            output = self.decompressor.flush()
        except zlib.error as exc:  # pragma: no cover
            raise DecodingError(str(exc)) from exc
        if not self.decompressor.eof:
            raise DecodingError("Gzip data is incomplete")
        return output


class BrotliDecoder(ContentDecoder):
    """
    Handle 'brotli' decoding.

    Requires `pip install brotlipy`. See: https://brotlipy.readthedocs.io/
        or   `pip install brotli`. See https://github.com/google/brotli
    Supports both 'brotlipy' and 'Brotli' packages since they share an import
    name. The top branches are for 'brotlipy' and bottom branches for 'Brotli'
    """

    def __init__(self) -> None:
        if brotli is None:  # pragma: no cover
            raise ImportError(
                "Using 'BrotliDecoder', but neither of the 'brotlicffi' or 'brotli' "
                "packages have been installed. "
                "Make sure to install httpx using `pip install httpx[brotli]`."
            ) from None

        self.decompressor = brotli.Decompressor()
        self.seen_data = False
        self._flushed = False
        self._decompress: typing.Callable[[bytes], bytes]
        if hasattr(self.decompressor, "decompress"):
            # The 'brotlicffi' package.
            self._decompress = self.decompressor.decompress  # pragma: no cover
        else:
            # The 'brotli' package.
            self._decompress = self.decompressor.process  # pragma: no cover

    def decode(self, data: bytes) -> bytes:
        if not data:
            return b""
        if self._flushed or (
            hasattr(self.decompressor, "is_finished")
            and self.decompressor.is_finished()
        ):
            raise DecodingError("Unexpected trailing data after brotli stream")
        self.seen_data = True
        try:
            return self._decompress(data)
        except brotli.error as exc:
            raise DecodingError(str(exc)) from exc

    def flush(self) -> bytes:
        if not self.seen_data or self._flushed:
            return b""
        try:
            if hasattr(self.decompressor, "finish"):
                # Only available in the 'brotlicffi' package.
                output: bytes | None = self.decompressor.finish()
            elif (
                hasattr(self.decompressor, "is_finished")
                and not self.decompressor.is_finished()
            ):
                raise DecodingError("Brotli data is incomplete")
            else:
                output = b""
            self._flushed = True
            return output or b""
        except brotli.error as exc:  # pragma: no cover
            raise DecodingError(str(exc)) from exc


class ZStandardDecoder(ContentDecoder):
    """
    Handle 'zstd' RFC 8878 decoding.

    Requires `pip install zstandard`.
    Can be installed as a dependency of httpx using `pip install httpx[zstd]`.
    """

    # inspired by the ZstdDecoder implementation in urllib3
    def __init__(self) -> None:
        if zstandard is None:  # pragma: no cover
            raise ImportError(
                "Using 'ZStandardDecoder', ..."
                "Make sure to install httpx using `pip install httpx[zstd]`."
            ) from None

        self.decompressor = zstandard.ZstdDecompressor().decompressobj()
        self.seen_data = False
        self._flushed = False

    def decode(self, data: bytes) -> bytes:
        if not data:
            return b""
        if self._flushed:
            raise DecodingError("Unexpected trailing data after zstd stream")
        assert zstandard is not None
        self.seen_data = True
        try:
            if self.decompressor.eof:
                self.decompressor = zstandard.ZstdDecompressor().decompressobj()
            output: bytes = self.decompressor.decompress(data)
            if not (self.decompressor.eof and self.decompressor.unused_data):
                return output
            parts = [output]
            while self.decompressor.eof and self.decompressor.unused_data:
                unused_data = self.decompressor.unused_data
                self.decompressor = zstandard.ZstdDecompressor().decompressobj()
                parts.append(self.decompressor.decompress(unused_data))
            return b"".join(parts)
        except zstandard.ZstdError as exc:
            raise DecodingError(str(exc)) from exc

    def flush(self) -> bytes:
        if not self.seen_data or self._flushed:
            return b""
        try:
            ret = self.decompressor.flush()  # note: this is a no-op
        except zstandard.ZstdError as exc:  # pragma: no cover
            raise DecodingError(str(exc)) from exc
        if not self.decompressor.eof:
            raise DecodingError("Zstandard data is incomplete")  # pragma: no cover
        self._flushed = True
        return bytes(ret)


class MultiDecoder(ContentDecoder):
    """
    Handle the case where multiple encodings have been applied.
    """

    def __init__(self, children: typing.Sequence[ContentDecoder]) -> None:
        """
        'children' should be a sequence of decoders in the order in which
        each was applied.
        """
        # Note that we reverse the order for decoding.
        self.children = list(reversed(children))

    def decode(self, data: bytes) -> bytes:
        for child in self.children:
            data = child.decode(data)
        return data

    def flush(self) -> bytes:
        data = b""
        for child in self.children:
            data = child.decode(data) + child.flush()
        return data


def _validate_chunk_size(chunk_size: int | None) -> int | None:
    if chunk_size is None:
        return None
    if isinstance(chunk_size, bool) or not isinstance(chunk_size, int):
        raise TypeError(
            f"chunk_size must be an int or None, got {type(chunk_size).__name__}."
        )
    if chunk_size <= 0:
        raise ValueError("chunk_size must be a positive integer.")
    return chunk_size


class ByteChunker:
    """
    Handles returning byte content in fixed-size chunks.
    """

    __slots__ = ("_buffer", "_buffer_len", "_chunk_size")

    def __init__(self, chunk_size: int | None = None) -> None:
        self._buffer: list[bytes] = []
        self._buffer_len = 0
        self._chunk_size = _validate_chunk_size(chunk_size)

    def decode(self, content: bytes) -> list[bytes]:
        if not content:
            return []
        if type(content) is not bytes:
            content = bytes(content)
        chunk_size = self._chunk_size
        if chunk_size is None:
            return [content]

        buf = self._buffer
        content_len = len(content)
        if not buf:
            if content_len < chunk_size:
                buf.append(content)
                self._buffer_len = content_len
                return []
            if content_len == chunk_size:
                return [content]
            end = (content_len // chunk_size) * chunk_size
            chunks = [content[i : i + chunk_size] for i in range(0, end, chunk_size)]
            if end < content_len:
                buf.append(content[end:])
                self._buffer_len = content_len - end
            return chunks

        buf.append(content)
        total = self._buffer_len + content_len
        if total < chunk_size:
            self._buffer_len = total
            return []

        data = b"".join(buf)
        buf.clear()
        if total == chunk_size:
            self._buffer_len = 0
            return [data]
        if total < chunk_size * 2:
            buf.append(data[chunk_size:])
            self._buffer_len = total - chunk_size
            return [data[:chunk_size]]
        end = (total // chunk_size) * chunk_size
        chunks = [data[i : i + chunk_size] for i in range(0, end, chunk_size)]
        if end < total:
            buf.append(data[end:])
            self._buffer_len = total - end
        else:
            self._buffer_len = 0
        return chunks

    def flush(self) -> list[bytes]:
        buf = self._buffer
        if not buf:
            return []
        value = buf[0] if len(buf) == 1 else b"".join(buf)
        buf.clear()
        self._buffer_len = 0
        return [value]


class TextChunker:
    """
    Handles returning text content in fixed-size chunks.
    """

    __slots__ = ("_buffer", "_buffer_len", "_chunk_size")

    def __init__(self, chunk_size: int | None = None) -> None:
        self._buffer: list[str] = []
        self._buffer_len = 0
        self._chunk_size = _validate_chunk_size(chunk_size)

    def decode(self, content: str) -> list[str]:
        if not content:
            return []
        chunk_size = self._chunk_size
        if chunk_size is None:
            return [content]

        buf = self._buffer
        content_len = len(content)
        if not buf:
            if content_len < chunk_size:
                buf.append(content)
                self._buffer_len = content_len
                return []
            if content_len == chunk_size:
                return [content]
            end = (content_len // chunk_size) * chunk_size
            chunks = [content[i : i + chunk_size] for i in range(0, end, chunk_size)]
            if end < content_len:
                buf.append(content[end:])
                self._buffer_len = content_len - end
            return chunks

        buf.append(content)
        total = self._buffer_len + content_len
        if total < chunk_size:
            self._buffer_len = total
            return []

        value = "".join(buf)
        buf.clear()
        if total == chunk_size:
            self._buffer_len = 0
            return [value]
        if total < chunk_size * 2:
            buf.append(value[chunk_size:])
            self._buffer_len = total - chunk_size
            return [value[:chunk_size]]
        end = (total // chunk_size) * chunk_size
        chunks = [value[i : i + chunk_size] for i in range(0, end, chunk_size)]
        if end < total:
            buf.append(value[end:])
            self._buffer_len = total - end
        else:
            self._buffer_len = 0
        return chunks

    def flush(self) -> list[str]:
        buf = self._buffer
        if not buf:
            return []
        value = buf[0] if len(buf) == 1 else "".join(buf)
        buf.clear()
        self._buffer_len = 0
        return [value]


_DISALLOWED_TEXT_ENCODINGS = frozenset({"idna", "punycode", "undefined"})


class TextDecoder:
    """
    Handles incrementally decoding bytes into text
    """

    __slots__ = ("_encoding_name", "decoder", "_utf8_fast", "_needs_bom_fallback")

    def __init__(self, encoding: str = "utf-8") -> None:
        codec_info = codecs.lookup(encoding)
        name = codec_info.name
        if (
            not getattr(codec_info, "_is_text_encoding", True)
            or name in _DISALLOWED_TEXT_ENCODINGS
            or codec_info.incrementaldecoder is None
        ):
            raise LookupError(f"unknown text encoding: {encoding!r}")
        self._encoding_name = name
        self._utf8_fast = name == "utf-8"
        self._needs_bom_fallback = name in ("utf-16", "utf-32")
        self.decoder = codec_info.incrementaldecoder(errors="replace")

    def _decode_with_fallback(self, data: bytes, *, final: bool) -> str:
        try:
            return self.decoder.decode(data, final)
        except UnicodeError:
            buffered = self.decoder.getstate()[0]
            fallback = "utf-16-le" if self._encoding_name == "utf-16" else "utf-32-le"
            self._encoding_name = fallback
            self._needs_bom_fallback = False
            self.decoder = codecs.getincrementaldecoder(fallback)(errors="replace")
            return self.decoder.decode(buffered + data, final)

    def decode(self, data: bytes) -> str:
        if self._utf8_fast and type(data) is bytes:
            try:
                return data.decode("utf-8")
            except UnicodeDecodeError:
                output = self.decoder.decode(data, False)
                if self.decoder.getstate()[0]:
                    self._utf8_fast = False
                return output
        if not self._needs_bom_fallback:
            output = self.decoder.decode(data, False)
            if self._encoding_name == "utf-8":
                self._utf8_fast = not self.decoder.getstate()[0]
            return output
        return self._decode_with_fallback(data, final=False)

    def flush(self) -> str:
        if self._utf8_fast:
            return ""
        if not self._needs_bom_fallback:
            output = self.decoder.decode(b"", True)
            if self._encoding_name == "utf-8":
                self._utf8_fast = True
            return output
        return self._decode_with_fallback(b"", final=True)


_NEWLINE_CHARS = frozenset("\n\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029")


class LineDecoder:
    """
    Handles incrementally reading lines from text.

    Has the same behaviour as the stdllib splitlines,
    but handling the input iteratively.
    """

    __slots__ = ("buffer", "trailing_cr")

    def __init__(self) -> None:
        self.buffer: list[str] = []
        self.trailing_cr: bool = False

    def decode(self, text: str) -> list[str]:
        # See https://docs.python.org/3/library/stdtypes.html#str.splitlines

        if not text:
            return []

        # We always push a trailing `\r` into the next decode iteration.
        if self.trailing_cr:
            self.trailing_cr = False
            if text[0] != "\n":
                text = "\r" + text

        if text[-1] == "\r":
            self.trailing_cr = True
            if len(text) == 1:
                return []
            text = text[:-1]

        trailing_newline = text[-1] in _NEWLINE_CHARS
        lines = text.splitlines()

        buf = self.buffer
        if len(lines) == 1 and not trailing_newline:
            # No new lines, buffer the input and continue.
            buf.append(lines[0])
            return []

        if buf:
            # Include any existing buffer in the first portion of the
            # splitlines result.
            lines[0] = (buf[0] if len(buf) == 1 else "".join(buf)) + lines[0]
            buf.clear()

        if not trailing_newline:
            # If the last segment of splitlines is not newline terminated,
            # then drop it from our output and start a new buffer.
            buf.append(lines.pop())

        return lines

    def flush(self) -> list[str]:
        buf = self.buffer
        if not buf and not self.trailing_cr:
            return []

        line = buf[0] if len(buf) == 1 else "".join(buf)
        buf.clear()
        self.trailing_cr = False
        return [line]


SUPPORTED_DECODERS = {
    "identity": IdentityDecoder,
    "gzip": GZipDecoder,
    "deflate": DeflateDecoder,
    "br": BrotliDecoder,
    "zstd": ZStandardDecoder,
}


if brotli is None:
    SUPPORTED_DECODERS.pop("br")  # pragma: no cover
if zstandard is None:
    SUPPORTED_DECODERS.pop("zstd")  # pragma: no cover
