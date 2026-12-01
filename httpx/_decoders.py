"""
Handlers for Content-Encoding.

See: https://developer.mozilla.org/en-US/docs/Web/HTTP/Headers/Content-Encoding
"""

from __future__ import annotations

import codecs
import io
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
try:
    import zstandard
except ImportError:  # pragma: no cover
    zstandard = None  # type: ignore


_DEFAULT_DECODE_CHUNK_SIZE = 65_536
_MAX_DECODE_CHUNK_SIZE = 262_144


def _bound_decode_limit(max_length: int) -> int:
    if max_length <= 0:
        return _DEFAULT_DECODE_CHUNK_SIZE
    if max_length > _MAX_DECODE_CHUNK_SIZE:
        return _MAX_DECODE_CHUNK_SIZE
    return max_length


class ContentDecoder:
    def decode(self, data: bytes) -> bytes:
        raise NotImplementedError()  # pragma: no cover

    def flush(self) -> bytes:
        raise NotImplementedError()  # pragma: no cover

    def _iter_flush(self, max_length: int) -> typing.Iterator[bytes]:
        output = self.flush()
        if output:
            yield output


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

    def __init__(self) -> None:
        self.first_attempt = True
        self.decompressor = zlib.decompressobj()

    def decode(self, data: bytes) -> bytes:
        was_first_attempt = self.first_attempt
        self.first_attempt = False
        try:
            return self.decompressor.decompress(data)
        except zlib.error as exc:
            if was_first_attempt:
                self.decompressor = zlib.decompressobj(-zlib.MAX_WBITS)
                return self.decode(data)
            raise DecodingError(str(exc)) from exc

    def _iter_decode(self, data: bytes, max_length: int) -> typing.Iterator[bytes]:
        if not data:
            return
        max_length = _bound_decode_limit(max_length)
        pending = data
        while pending:
            was_first_attempt = self.first_attempt
            self.first_attempt = False
            try:
                output = self.decompressor.decompress(pending, max_length)
            except zlib.error as exc:
                if was_first_attempt:
                    self.decompressor = zlib.decompressobj(-zlib.MAX_WBITS)
                    yield from self._iter_decode(pending, max_length)
                    return
                raise DecodingError(str(exc)) from exc
            if output:
                yield output
            pending = (
                b"" if self.decompressor.eof else self.decompressor.unconsumed_tail
            )

    def flush(self) -> bytes:
        try:
            return self.decompressor.flush()
        except zlib.error as exc:  # pragma: no cover
            raise DecodingError(str(exc)) from exc


class GZipDecoder(ContentDecoder):
    """
    Handle 'gzip' decoding.

    See: https://stackoverflow.com/questions/1838699
    """

    def __init__(self) -> None:
        self.decompressor = zlib.decompressobj(zlib.MAX_WBITS | 16)

    def decode(self, data: bytes) -> bytes:
        try:
            return self.decompressor.decompress(data)
        except zlib.error as exc:
            raise DecodingError(str(exc)) from exc

    def _iter_decode(self, data: bytes, max_length: int) -> typing.Iterator[bytes]:
        if not data:
            return
        max_length = _bound_decode_limit(max_length)
        try:
            pending = data
            while pending:
                output = self.decompressor.decompress(pending, max_length)
                if output:
                    yield output
                pending = (
                    b"" if self.decompressor.eof else self.decompressor.unconsumed_tail
                )
        except zlib.error as exc:
            raise DecodingError(str(exc)) from exc

    def flush(self) -> bytes:
        try:
            return self.decompressor.flush()
        except zlib.error as exc:  # pragma: no cover
            raise DecodingError(str(exc)) from exc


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
        self.seen_data = True
        try:
            return self._decompress(data)
        except brotli.error as exc:
            raise DecodingError(str(exc)) from exc

    def _iter_decode(self, data: bytes, max_length: int) -> typing.Iterator[bytes]:
        if not data:
            return
        max_length = _bound_decode_limit(max_length)
        self.seen_data = True
        try:
            if hasattr(self.decompressor, "process") and hasattr(
                self.decompressor, "can_accept_more_data"
            ):
                output: bytes = self.decompressor.process(
                    data, output_buffer_limit=max_length
                )
                while output or not self.decompressor.can_accept_more_data():
                    if output:
                        yield output
                    if self.decompressor.is_finished():
                        break
                    output = self.decompressor.process(
                        b"", output_buffer_limit=max_length
                    )
            else:
                output = self._decompress(data)
                if output:
                    yield output
        except brotli.error as exc:
            raise DecodingError(str(exc)) from exc

    def flush(self) -> bytes:
        if not self.seen_data:
            return b""
        try:
            if hasattr(self.decompressor, "finish"):
                # Only available in the 'brotlicffi' package.

                # As the decompressor decompresses eagerly, this
                # will never actually emit any data. However, it will potentially throw
                # errors if a truncated or damaged data stream has been used.
                self.decompressor.finish()  # pragma: no cover
            return b""
        except brotli.error as exc:  # pragma: no cover
            raise DecodingError(str(exc)) from exc


class _ZstdInputBuffer:
    __slots__ = ("_buf", "eof")

    def __init__(self) -> None:
        self._buf = bytearray()
        self.eof = False

    def feed(self, data: bytes) -> None:
        self._buf.extend(data)

    def read(self, n: int = -1) -> bytes:
        if not self._buf:
            if self.eof:
                return b""
            raise BlockingIOError()
        if 0 < n < len(self._buf):
            out = bytes(self._buf[:n])
            del self._buf[:n]
            return out
        out = bytes(self._buf)
        self._buf.clear()
        return out


class _ZstdFrameTracker:
    """
    O(1)-memory RFC 8878 frame-boundary tracker so ZStandardDecoder can use
    bounded streaming decompression while still rejecting truncated frames.
    """

    __slots__ = ("_state", "_buf", "_skip", "_has_checksum", "_last_block")

    def __init__(self) -> None:
        # 0=FRAME_START, 1=SKIP_SIZE, 2=FHD, 3=HDR_REM, 4=BLK_HDR,
        # 5=SKIP_PAYLOAD, 6=CHECKSUM, -1=INVALID
        self._state = 0
        self._buf = bytearray()
        self._skip = 0
        self._has_checksum = False
        self._last_block = False

    @property
    def at_frame_boundary(self) -> bool:
        return self._state == 0 and not self._buf

    def _finish_block(self) -> None:
        if self._last_block:
            if self._has_checksum:
                self._skip = 4
                self._state = 6
            else:
                self._state = 0
        else:
            self._state = 4

    def feed(self, data: bytes) -> None:
        mv = memoryview(data)
        pos = 0
        n = len(mv)
        while pos < n:
            st = self._state
            if st == 5:
                take = min(self._skip, n - pos)
                pos += take
                self._skip -= take
                if self._skip == 0:
                    self._finish_block()
            elif st == 6:
                take = min(self._skip, n - pos)
                pos += take
                self._skip -= take
                if self._skip == 0:
                    self._state = 0
            elif st == 0:
                take = min(4 - len(self._buf), n - pos)
                self._buf.extend(mv[pos : pos + take])
                pos += take
                if len(self._buf) < 4:
                    return
                magic = bytes(self._buf)
                self._buf.clear()
                if magic == b"\x28\xb5\x2f\xfd":
                    self._state = 2
                elif magic[1:] == b"\x2a\x4d\x18" and 0x50 <= magic[0] <= 0x5F:
                    self._state = 1
                else:
                    self._state = -1
                    return
            elif st == 1:
                take = min(4 - len(self._buf), n - pos)
                self._buf.extend(mv[pos : pos + take])
                pos += take
                if len(self._buf) < 4:
                    return
                size = int.from_bytes(self._buf, "little")
                self._buf.clear()
                self._has_checksum = False
                self._last_block = True
                if size == 0:
                    self._state = 0
                else:
                    self._skip = size
                    self._state = 5
            elif st == 2:
                fhd = mv[pos]
                pos += 1
                if fhd & 0x08:
                    self._state = -1
                    return
                single = (fhd >> 5) & 1
                self._has_checksum = bool((fhd >> 2) & 1)
                dict_len = (0, 1, 2, 4)[fhd & 3]
                fcs_len = (1 if single else 0, 2, 4, 8)[fhd >> 6]
                win_len = 0 if single else 1
                self._last_block = False
                self._skip = win_len + dict_len + fcs_len
                self._state = 3
            elif st == 3:
                take = min(self._skip, n - pos)
                pos += take
                self._skip -= take
                if self._skip == 0:
                    self._state = 4
            elif st == 4:
                take = min(3 - len(self._buf), n - pos)
                self._buf.extend(mv[pos : pos + take])
                pos += take
                if len(self._buf) < 3:
                    return
                hdr = self._buf[0] | (self._buf[1] << 8) | (self._buf[2] << 16)
                self._buf.clear()
                self._last_block = bool(hdr & 1)
                btype = (hdr >> 1) & 3
                bsize = hdr >> 3
                if btype == 3:
                    self._state = -1
                    return
                plen = 1 if btype == 1 else bsize
                if plen == 0:
                    self._finish_block()
                else:
                    self._skip = plen
                    self._state = 5
            else:
                return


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

        self._src = _ZstdInputBuffer()
        self._tracker = _ZstdFrameTracker()
        self.decompressor = zstandard.ZstdDecompressor().stream_reader(
            typing.cast(typing.IO[bytes], self._src),
            read_size=_DEFAULT_DECODE_CHUNK_SIZE,
            read_across_frames=True,
        )
        self.seen_data = False

    def decode(self, data: bytes) -> bytes:
        chunks = list(self._iter_decode(data, _DEFAULT_DECODE_CHUNK_SIZE))
        if not chunks:
            return b""
        return chunks[0] if len(chunks) == 1 else b"".join(chunks)

    def _iter_decode(self, data: bytes, max_length: int) -> typing.Iterator[bytes]:
        if not data:
            return
        max_length = _bound_decode_limit(max_length)
        assert zstandard is not None
        self.seen_data = True
        self._tracker.feed(data)
        self._src.feed(data)
        try:
            while True:
                try:
                    output: bytes = self.decompressor.read1(max_length)
                except BlockingIOError:
                    break
                if not output:  # pragma: no cover
                    break
                yield output
        except zstandard.ZstdError as exc:
            raise DecodingError(str(exc)) from exc

    def flush(self) -> bytes:
        if not self.seen_data:
            return b""
        assert zstandard is not None
        self._src.eof = True
        try:
            ret = self.decompressor.read1(_DEFAULT_DECODE_CHUNK_SIZE)
        except zstandard.ZstdError as exc:  # pragma: no cover
            raise DecodingError(str(exc)) from exc
        if not self._tracker.at_frame_boundary:
            raise DecodingError("Zstandard data is incomplete")
        return bytes(ret)


def _flatten_multi_children(
    children: typing.Sequence[ContentDecoder],
    *,
    root_id: int,
) -> list[ContentDecoder]:
    if not any(type(child) is MultiDecoder for child in children):
        return list(children)
    result: list[ContentDecoder] = []
    active: set[int] = {root_id}
    pending: list[ContentDecoder | int] = list(reversed(children))
    while pending:
        item = pending.pop()
        if isinstance(item, int):
            active.remove(item)
            continue
        if type(item) is MultiDecoder:
            item_id = id(item)
            if item_id in active:
                raise ValueError("Cyclic MultiDecoder detected.")
            active.add(item_id)
            pending.append(item_id)
            pending.extend(reversed(item.children))
        else:
            result.append(item)
    return result


def _iter_pipeline(
    children: list[ContentDecoder],
    start_idx: int,
    initial_chunks: typing.Iterator[bytes],
    max_length: int,
) -> typing.Iterator[bytes]:
    n = len(children)
    stack: list[tuple[int, typing.Iterator[bytes]]] = [(start_idx, initial_chunks)]
    while stack:
        idx, it = stack[-1]
        chunk = next(it, None)
        if chunk is None:
            stack.pop()
            continue
        while idx < n:
            child = children[idx]
            if _is_streaming_decoder(child):
                stack.append((idx + 1, child._iter_decode(chunk, max_length)))
                break
            decoded = child.decode(chunk)
            if not decoded:
                break
            chunk = decoded
            idx += 1
        else:
            yield chunk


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
        for child in _flatten_multi_children(self.children, root_id=id(self)):
            data = child.decode(data)
        return data

    def _iter_decode(self, data: bytes, max_length: int) -> typing.Iterator[bytes]:
        max_length = _bound_decode_limit(max_length)
        children = _flatten_multi_children(self.children, root_id=id(self))
        if not children:
            if data:
                yield data
            return
        yield from _iter_pipeline(children, 0, iter((data,)), max_length)

    def flush(self) -> bytes:
        data = b""
        for child in _flatten_multi_children(self.children, root_id=id(self)):
            data = child.decode(data) + child.flush()
        return data

    def _iter_flush(self, max_length: int) -> typing.Iterator[bytes]:
        max_length = _bound_decode_limit(max_length)
        children = _flatten_multi_children(self.children, root_id=id(self))
        for flush_idx, flush_child in enumerate(children):
            if _is_streaming_decoder(flush_child):
                flush_iter: typing.Iterator[bytes] = flush_child._iter_flush(max_length)
            else:
                flushed = flush_child.flush()
                if not flushed:
                    continue
                flush_iter = iter((flushed,))
            yield from _iter_pipeline(children, flush_idx + 1, flush_iter, max_length)


_StreamingDecoder = typing.Union[
    DeflateDecoder,
    GZipDecoder,
    BrotliDecoder,
    ZStandardDecoder,
    MultiDecoder,
]

_STREAMING_DECODER_TYPES: frozenset[type[ContentDecoder]] = frozenset(
    (
        DeflateDecoder,
        GZipDecoder,
        BrotliDecoder,
        ZStandardDecoder,
        MultiDecoder,
    )
)


def _is_streaming_decoder(
    decoder: ContentDecoder,
) -> typing.TypeGuard[_StreamingDecoder]:
    return type(decoder) in _STREAMING_DECODER_TYPES


class ByteChunker:
    """
    Handles returning byte content in fixed-size chunks.
    """

    def __init__(self, chunk_size: int | None = None) -> None:
        self._buffer = io.BytesIO()
        self._chunk_size = chunk_size

    def decode(self, content: bytes) -> list[bytes]:
        if self._chunk_size is None:
            return [content] if content else []

        self._buffer.write(content)
        if self._buffer.tell() >= self._chunk_size:
            value = self._buffer.getvalue()
            chunks = [
                value[i : i + self._chunk_size]
                for i in range(0, len(value), self._chunk_size)
            ]
            if len(chunks[-1]) == self._chunk_size:
                self._buffer.seek(0)
                self._buffer.truncate()
                return chunks
            else:
                self._buffer.seek(0)
                self._buffer.write(chunks[-1])
                self._buffer.truncate()
                return chunks[:-1]
        else:
            return []

    def _iter_decode(self, content: bytes) -> typing.Iterator[bytes]:
        if not content:
            return
        if self._chunk_size is None:
            yield content
            return

        chunk_size = self._chunk_size
        if self._buffer.tell() == 0:
            content_len = len(content)
            if content_len < chunk_size:
                self._buffer.write(content)
                return
            if content_len == chunk_size:
                yield content
                return
            end = (content_len // chunk_size) * chunk_size
            if end < content_len:
                self._buffer.write(content[end:])
            for i in range(0, end, chunk_size):
                yield content[i : i + chunk_size]
            return

        self._buffer.write(content)
        if self._buffer.tell() >= chunk_size:
            value = self._buffer.getvalue()
            total = len(value)
            end = (total // chunk_size) * chunk_size
            self._buffer.seek(0)
            if end < total:
                self._buffer.write(value[end:])
            self._buffer.truncate()
            for i in range(0, end, chunk_size):
                yield value[i : i + chunk_size]

    def flush(self) -> list[bytes]:
        value = self._buffer.getvalue()
        self._buffer.seek(0)
        self._buffer.truncate()
        return [value] if value else []


class TextChunker:
    """
    Handles returning text content in fixed-size chunks.
    """

    def __init__(self, chunk_size: int | None = None) -> None:
        self._buffer = io.StringIO()
        self._chunk_size = chunk_size

    def decode(self, content: str) -> list[str]:
        if self._chunk_size is None:
            return [content] if content else []

        self._buffer.write(content)
        if self._buffer.tell() >= self._chunk_size:
            value = self._buffer.getvalue()
            chunks = [
                value[i : i + self._chunk_size]
                for i in range(0, len(value), self._chunk_size)
            ]
            if len(chunks[-1]) == self._chunk_size:
                self._buffer.seek(0)
                self._buffer.truncate()
                return chunks
            else:
                self._buffer.seek(0)
                self._buffer.write(chunks[-1])
                self._buffer.truncate()
                return chunks[:-1]
        else:
            return []

    def flush(self) -> list[str]:
        value = self._buffer.getvalue()
        self._buffer.seek(0)
        self._buffer.truncate()
        return [value] if value else []


class TextDecoder:
    """
    Handles incrementally decoding bytes into text
    """

    def __init__(self, encoding: str = "utf-8") -> None:
        self.decoder = codecs.getincrementaldecoder(encoding)(errors="replace")

    def decode(self, data: bytes) -> str:
        return self.decoder.decode(data)

    def flush(self) -> str:
        return self.decoder.decode(b"", True)


class LineDecoder:
    """
    Handles incrementally reading lines from text.

    Has the same behaviour as the stdllib splitlines,
    but handling the input iteratively.
    """

    def __init__(self) -> None:
        self.buffer: list[str] = []
        self.trailing_cr: bool = False

    def decode(self, text: str) -> list[str]:
        # See https://docs.python.org/3/library/stdtypes.html#str.splitlines
        NEWLINE_CHARS = "\n\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029"

        # We always push a trailing `\r` into the next decode iteration.
        if self.trailing_cr:
            text = "\r" + text
            self.trailing_cr = False
        if text.endswith("\r"):
            self.trailing_cr = True
            text = text[:-1]

        if not text:
            # NOTE: the edge case input of empty text doesn't occur in practice,
            # because other httpx internals filter out this value
            return []  # pragma: no cover

        trailing_newline = text[-1] in NEWLINE_CHARS
        lines = text.splitlines()

        if len(lines) == 1 and not trailing_newline:
            # No new lines, buffer the input and continue.
            self.buffer.append(lines[0])
            return []

        if self.buffer:
            # Include any existing buffer in the first portion of the
            # splitlines result.
            lines = ["".join(self.buffer) + lines[0]] + lines[1:]
            self.buffer = []

        if not trailing_newline:
            # If the last segment of splitlines is not newline terminated,
            # then drop it from our output and start a new buffer.
            self.buffer = [lines.pop()]

        return lines

    def flush(self) -> list[str]:
        if not self.buffer and not self.trailing_cr:
            return []

        lines = ["".join(self.buffer)]
        self.buffer = []
        self.trailing_cr = False
        return lines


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
