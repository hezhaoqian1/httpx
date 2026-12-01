"""
Handlers for Content-Encoding.

See: https://developer.mozilla.org/en-US/docs/Web/HTTP/Headers/Content-Encoding
"""

from __future__ import annotations

import codecs
import re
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

    def _iter_decode(self, data: bytes, max_length: int) -> typing.Iterator[bytes]:
        if not data:
            return
        max_length = _bound_decode_limit(max_length)
        if self._flushed or self.decompressor.eof:
            raise DecodingError("Unexpected trailing data after deflate stream")

        self.seen_data = True
        if self.first_attempt and not self._fallback_buffer:
            data = self._buffer + data
            if len(data) < 2:
                self._buffer = data
                return
            self._buffer = b""

        pending = data
        while pending:
            was_first_attempt = self.first_attempt
            try:
                output = self.decompressor.decompress(pending, max_length)
            except zlib.error as exc:
                if was_first_attempt and "incorrect data check" not in str(exc):
                    replay = self._fallback_buffer + pending
                    self.first_attempt = False
                    self._fallback_buffer = b""
                    self.decompressor = zlib.decompressobj(-zlib.MAX_WBITS)
                    yield from self._iter_decode(replay, max_length)
                    return
                raise DecodingError(str(exc)) from exc

            if self.decompressor.unused_data:
                raise DecodingError("Unexpected trailing data after deflate stream")
            if was_first_attempt:
                if (
                    output
                    or self.decompressor.eof
                    or len(self._fallback_buffer) + len(pending)
                    > self._FALLBACK_BUFFER_LIMIT
                ):
                    self.first_attempt = False
                    self._fallback_buffer = b""
                else:
                    self._fallback_buffer += pending
            if output:
                yield output
            pending = (
                b"" if self.decompressor.eof else self.decompressor.unconsumed_tail
            )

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

    def _iter_decode(self, data: bytes, max_length: int) -> typing.Iterator[bytes]:
        if not data:
            return
        max_length = _bound_decode_limit(max_length)
        self.seen_data = True
        try:
            pending = data
            while pending:
                output = self.decompressor.decompress(pending, max_length)
                if output:
                    yield output
                if self.decompressor.eof:
                    if self.decompressor.unused_data:
                        pending = self.decompressor.unused_data
                        self.decompressor = zlib.decompressobj(zlib.MAX_WBITS | 16)
                    else:
                        pending = b""
                elif self.decompressor.unconsumed_tail:
                    pending = self.decompressor.unconsumed_tail
                else:
                    pending = b""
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

    def _iter_decode(self, data: bytes, max_length: int) -> typing.Iterator[bytes]:
        if not data:
            return
        max_length = _bound_decode_limit(max_length)
        if self._flushed or (
            hasattr(self.decompressor, "is_finished")
            and self.decompressor.is_finished()
        ):
            raise DecodingError("Unexpected trailing data after brotli stream")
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
            self._src,
            read_size=_DEFAULT_DECODE_CHUNK_SIZE,
            read_across_frames=True,
        )
        self.seen_data = False
        self._flushed = False

    def decode(self, data: bytes) -> bytes:
        chunks = list(self._iter_decode(data, _DEFAULT_DECODE_CHUNK_SIZE))
        if not chunks:
            return b""
        return chunks[0] if len(chunks) == 1 else b"".join(chunks)

    def _iter_decode(self, data: bytes, max_length: int) -> typing.Iterator[bytes]:
        if not data:
            return
        max_length = _bound_decode_limit(max_length)
        if self._flushed:
            raise DecodingError("Unexpected trailing data after zstd stream")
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
        if not self.seen_data or self._flushed:
            return b""
        assert zstandard is not None
        self._src.eof = True
        try:
            self.decompressor.read1(_DEFAULT_DECODE_CHUNK_SIZE)
        except zstandard.ZstdError as exc:  # pragma: no cover
            raise DecodingError(str(exc)) from exc
        if not self._tracker.at_frame_boundary:
            raise DecodingError("Zstandard data is incomplete")
        self._flushed = True
        return b""


def _flatten_multi_children(
    children: typing.Sequence[ContentDecoder],
) -> list[ContentDecoder]:
    result: list[ContentDecoder] = []
    pending: list[ContentDecoder] = list(reversed(children))
    while pending:
        child = pending.pop()
        if type(child) is MultiDecoder:
            pending.extend(reversed(child.children))
        else:
            result.append(child)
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
        for child in self.children:
            data = child.decode(data)
        return data

    def _iter_decode(self, data: bytes, max_length: int) -> typing.Iterator[bytes]:
        max_length = _bound_decode_limit(max_length)
        children = _flatten_multi_children(self.children)
        if not children:
            if data:
                yield data
            return
        yield from _iter_pipeline(children, 0, iter((data,)), max_length)

    def flush(self) -> bytes:
        data = b""
        for child in self.children:
            data = child.decode(data) + child.flush()
        return data

    def _iter_flush(self, max_length: int) -> typing.Iterator[bytes]:
        max_length = _bound_decode_limit(max_length)
        children = _flatten_multi_children(self.children)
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

    def _iter_decode(self, content: bytes) -> typing.Iterator[bytes]:
        if not content:
            return
        if type(content) is not bytes:
            content = bytes(content)
        chunk_size = self._chunk_size
        if chunk_size is None:
            yield content
            return

        buf = self._buffer
        content_len = len(content)
        if not buf:
            if content_len < chunk_size:
                buf.append(content)
                self._buffer_len = content_len
                return
            if content_len == chunk_size:
                yield content
                return
            end = (content_len // chunk_size) * chunk_size
            if end < content_len:
                buf.append(content[end:])
                self._buffer_len = content_len - end
            for i in range(0, end, chunk_size):
                yield content[i : i + chunk_size]
            return

        buf.append(content)
        total = self._buffer_len + content_len
        if total < chunk_size:
            self._buffer_len = total
            return

        data = b"".join(buf)
        buf.clear()
        if total == chunk_size:
            self._buffer_len = 0
            yield data
            return
        end = (total // chunk_size) * chunk_size
        if end < total:
            buf.append(data[end:])
            self._buffer_len = total - end
        else:
            self._buffer_len = 0
        for i in range(0, end, chunk_size):
            yield data[i : i + chunk_size]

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

    def _iter_decode(self, content: str) -> typing.Iterator[str]:
        if not content:
            return
        chunk_size = self._chunk_size
        if chunk_size is None:
            yield content
            return

        buf = self._buffer
        content_len = len(content)
        if not buf:
            if content_len < chunk_size:
                buf.append(content)
                self._buffer_len = content_len
                return
            if content_len == chunk_size:
                yield content
                return
            end = (content_len // chunk_size) * chunk_size
            if end < content_len:
                buf.append(content[end:])
                self._buffer_len = content_len - end
            for i in range(0, end, chunk_size):
                yield content[i : i + chunk_size]
            return

        buf.append(content)
        total = self._buffer_len + content_len
        if total < chunk_size:
            self._buffer_len = total
            return

        data = "".join(buf)
        buf.clear()
        if total == chunk_size:
            self._buffer_len = 0
            yield data
            return
        end = (total // chunk_size) * chunk_size
        if end < total:
            buf.append(data[end:])
            self._buffer_len = total - end
        else:
            self._buffer_len = 0
        for i in range(0, end, chunk_size):
            yield data[i : i + chunk_size]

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
_LINE_BREAK_RE = re.compile(r"\r\n|[\n\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029]")


def _iter_splitlines(text: str) -> typing.Iterator[str]:
    pos = 0
    for match in _LINE_BREAK_RE.finditer(text):
        yield text[pos : match.start()]
        pos = match.end()
    if pos < len(text):
        yield text[pos:]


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

    def _iter_decode(self, text: str) -> typing.Iterator[str]:
        if not text:
            return

        buf = self.buffer
        pos = 0
        end = len(text)
        if self.trailing_cr:
            self.trailing_cr = False
            if buf:
                line = buf[0] if len(buf) == 1 else "".join(buf)
                buf.clear()
                yield line
            else:
                yield ""
            if text[0] == "\n":
                pos = 1

        if pos < end and text[end - 1] == "\r":
            self.trailing_cr = True
            end -= 1

        if pos >= end:
            return

        for match in _LINE_BREAK_RE.finditer(text, pos, end):
            segment = text[pos : match.start()]
            if buf:
                prefix = buf[0] if len(buf) == 1 else "".join(buf)
                buf.clear()
                yield prefix + segment
            else:
                yield segment
            pos = match.end()

        if pos < end:
            buf.append(text if pos == 0 and end == len(text) else text[pos:end])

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
