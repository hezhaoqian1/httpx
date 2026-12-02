from __future__ import annotations

import gzip
import zlib

import pytest

import httpx
from httpx._decoders import (
    ContentDecoder,
    DeflateDecoder,
    GZipDecoder,
    IdentityDecoder,
    MultiDecoder,
)


class _BufferingDecoder(ContentDecoder):
    def __init__(self, suffix: bytes) -> None:
        self._buf = bytearray()
        self._suffix = suffix

    def decode(self, data: bytes) -> bytes:
        self._buf.extend(data)
        return b""

    def flush(self) -> bytes:
        out = bytes(self._buf) + self._suffix
        self._buf.clear()
        return out


def test_pr61b_deeply_nested_multidecoder_decode_and_flush_no_recursion_error() -> None:
    inner: ContentDecoder = GZipDecoder()
    for _ in range(1500):
        inner = MultiDecoder([inner])

    payload = gzip.compress(b"hello nested multidecoder")
    assert inner.decode(payload) + inner.flush() == b"hello nested multidecoder"

    # Truncated gzip inside 1,500 nested MultiDecoders still raises DecodingError
    # on flush.
    trunc_inner: ContentDecoder = GZipDecoder()
    for _ in range(1500):
        trunc_inner = MultiDecoder([trunc_inner])
    trunc_inner.decode(payload[:-4])
    with pytest.raises(httpx.DecodingError):
        trunc_inner.flush()


def test_pr61b_nested_multidecoder_multi_stage_order_and_flush_propagation() -> None:
    # Inner encodings applied in order: deflate -> gzip (decoded gzip -> deflate)
    raw = b"multi-stage-nested-payload"
    encoded = gzip.compress(zlib.compress(raw))

    nested = MultiDecoder(
        [
            MultiDecoder([DeflateDecoder()]),
            MultiDecoder([GZipDecoder()]),
        ]
    )
    assert nested.decode(encoded) + nested.flush() == raw

    # Buffering decoders propagate flushed bytes downstream in exact decode order,
    # including multi-child nested MultiDecoders.
    buf_nested = MultiDecoder(
        [
            MultiDecoder([_BufferingDecoder(b":d1"), _BufferingDecoder(b":d2")]),
            MultiDecoder([_BufferingDecoder(b":d3"), _BufferingDecoder(b":d4")]),
        ]
    )
    assert buf_nested.decode(b"seed") == b""
    assert buf_nested.flush() == b"seed:d4:d3:d2:d1"

    # Parity between decode()+flush() and streaming _iter_decode()+_iter_flush()
    stream_nested = MultiDecoder(
        [
            MultiDecoder([_BufferingDecoder(b":d1"), _BufferingDecoder(b":d2")]),
            MultiDecoder([_BufferingDecoder(b":d3"), _BufferingDecoder(b":d4")]),
        ]
    )
    streamed = b"".join(stream_nested._iter_decode(b"seed", 1024)) + b"".join(
        stream_nested._iter_flush(1024)
    )
    assert streamed == b"seed:d4:d3:d2:d1"

    # Empty nested MultiDecoder preserves input bytes and flushes empty bytes
    empty_nested = MultiDecoder([MultiDecoder([]), IdentityDecoder()])
    assert empty_nested.decode(b"pass") == b"pass"
    assert empty_nested.flush() == b""


def test_pr61b_multidecoder_subclass_override_preserved() -> None:
    calls: list[str] = []

    class _CustomMultiDecoder(MultiDecoder):
        def decode(self, data: bytes) -> bytes:
            calls.append("decode")
            return super().decode(data)

        def flush(self) -> bytes:
            calls.append("flush")
            return super().flush()

    wrapped = MultiDecoder([_CustomMultiDecoder([IdentityDecoder()])])
    assert wrapped.decode(b"abc") == b"abc"
    assert wrapped.flush() == b""
    assert calls == ["decode", "decode", "flush"]


def test_pr61b_cyclic_multidecoder_raises_value_error_and_dag_is_allowed() -> None:
    # Direct self-cycle raises ValueError across decode/flush and streaming paths.
    direct = MultiDecoder([])
    direct.children.append(direct)
    with pytest.raises(ValueError, match="Cyclic MultiDecoder"):
        direct.decode(b"hello")
    with pytest.raises(ValueError, match="Cyclic MultiDecoder"):
        direct.flush()
    with pytest.raises(ValueError, match="Cyclic MultiDecoder"):
        list(direct._iter_decode(b"hello", 1024))
    with pytest.raises(ValueError, match="Cyclic MultiDecoder"):
        list(direct._iter_flush(1024))

    # Indirect 2-node cycle (a -> b -> a) also raises ValueError.
    node_a = MultiDecoder([])
    node_b = MultiDecoder([node_a])
    node_a.children.append(node_b)
    with pytest.raises(ValueError, match="Cyclic MultiDecoder"):
        node_a.decode(b"hello")
    with pytest.raises(ValueError, match="Cyclic MultiDecoder"):
        node_a.flush()
    with pytest.raises(ValueError, match="Cyclic MultiDecoder"):
        list(node_a._iter_decode(b"hello", 1024))
    with pytest.raises(ValueError, match="Cyclic MultiDecoder"):
        list(node_a._iter_flush(1024))

    # Non-cyclic shared DAG reuse succeeds on both direct and streaming APIs.
    shared = MultiDecoder([_BufferingDecoder(b":shared")])
    dag = MultiDecoder([shared, shared])
    assert dag.decode(b"seed") == b""
    assert dag.flush() == b"seed:shared:shared"

    shared_stream = MultiDecoder([_BufferingDecoder(b":shared")])
    dag_stream = MultiDecoder([shared_stream, shared_stream])
    assert (
        b"".join(dag_stream._iter_decode(b"seed", 1024))
        + b"".join(dag_stream._iter_flush(1024))
        == b"seed:shared:shared"
    )
