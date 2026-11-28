from __future__ import annotations

import binascii
import hashlib
import importlib.util
import io
import pathlib
import shutil
import subprocess
import time
import types
import typing

import h2.config
import h2.connection
import h2.events
import hyperframe.frame
import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
PATCH_DIR = REPO_ROOT / "benchmarks" / "lab" / "patches"
H2_PATCH = PATCH_DIR / "h2_lazy_trace_logging.patch"
HYPERFRAME_PATCH = PATCH_DIR / "hyperframe_bounded_dataframe_repr.patch"


def _sha256(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _run_git_apply(
    patch_path: pathlib.Path, cwd: pathlib.Path, *extra_args: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "apply", *extra_args, str(patch_path)],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )


def _apply_patch_to_isolated_copy(
    tmp_path: pathlib.Path,
    pkg_name: str,
    rel_file: str,
    patch_path: pathlib.Path,
    src_path: pathlib.Path,
) -> pathlib.Path:
    target = tmp_path / pkg_name / rel_file
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src_path, target)

    check_res = _run_git_apply(patch_path, tmp_path, "--whitespace=error", "--check")
    assert check_res.returncode == 0, check_res.stderr

    apply_res = _run_git_apply(patch_path, tmp_path)
    assert apply_res.returncode == 0, apply_res.stderr

    reverse_res = _run_git_apply(patch_path, tmp_path, "-R", "--check")
    assert reverse_res.returncode == 0, reverse_res.stderr
    return target


def _load_isolated_module(
    module_name: str, file_path: pathlib.Path
) -> types.ModuleType:
    spec = importlib.util.spec_from_file_location(module_name, file_path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _build_h2_wire_exchange(
    payload_chunks: list[bytes],
) -> tuple[bytes, bytes]:
    """Generate real serialized HTTP/2 server response frames for a GET request."""
    client = h2.connection.H2Connection(
        config=h2.config.H2Configuration(client_side=True)
    )
    server = h2.connection.H2Connection(
        config=h2.config.H2Configuration(client_side=False)
    )

    client.initiate_connection()
    client.send_headers(
        stream_id=1,
        headers=[
            (":method", "GET"),
            (":scheme", "https"),
            (":authority", "example.test"),
            (":path", "/stream"),
        ],
        end_stream=True,
    )
    client_preface = client.data_to_send()

    server.initiate_connection()
    server.receive_data(client_preface)
    server.send_headers(
        stream_id=1,
        headers=[
            (":status", "200"),
            ("content-type", "application/octet-stream"),
            ("content-length", str(sum(len(c) for c in payload_chunks))),
        ],
    )
    for idx, chunk in enumerate(payload_chunks):
        server.send_data(
            stream_id=1,
            data=chunk,
            end_stream=(idx == len(payload_chunks) - 1),
        )
    server_wire = server.data_to_send()
    return client_preface, server_wire


def _prepare_client_connection(
    conn_cls: type[h2.connection.H2Connection],
    logger: object | None = None,
) -> h2.connection.H2Connection:
    config = h2.config.H2Configuration(
        client_side=True,
        logger=typing.cast(
            h2.config.DummyLogger | h2.config.OutputLogger | None, logger
        ),
    )
    conn = conn_cls(config=config)
    conn.initiate_connection()
    conn.send_headers(
        stream_id=1,
        headers=[
            (":method", "GET"),
            (":scheme", "https"),
            (":authority", "example.test"),
            (":path", "/stream"),
        ],
        end_stream=True,
    )
    conn.data_to_send()
    return conn


def _receive_wire(
    conn: h2.connection.H2Connection, server_wire: bytes
) -> tuple[list[h2.events.Event], bytes]:
    events = conn.receive_data(server_wire)
    received = b"".join(
        event.data for event in events if isinstance(event, h2.events.DataReceived)
    )
    return events, received


class _RecordingLogger:
    def __init__(self, *, trace_enabled: bool) -> None:
        self.trace_enabled = trace_enabled
        self.trace_calls: list[tuple[str, tuple[object, ...]]] = []
        self.formatted_traces: list[str] = []

    def debug(self, fmtstr: str, *args: object) -> None:
        _ = (fmtstr, args)

    def trace(self, fmtstr: str, *args: object) -> None:
        self.trace_calls.append((fmtstr, args))
        if self.trace_enabled:
            self.formatted_traces.append(fmtstr % args)


class _SpyBinascii:
    def __init__(self) -> None:
        self.input_lengths: list[int] = []

    def hexlify(self, data: bytes) -> bytes:
        self.input_lengths.append(len(data))
        return binascii.hexlify(data)


def test_patch_files_apply_cleanly_without_mutating_venv(
    tmp_path: pathlib.Path,
) -> None:
    assert H2_PATCH.is_file()
    assert HYPERFRAME_PATCH.is_file()

    h2_src = pathlib.Path(h2.connection.__file__)
    hf_src = pathlib.Path(hyperframe.frame.__file__)
    h2_before = _sha256(h2_src)
    hf_before = _sha256(hf_src)

    patched_h2 = _apply_patch_to_isolated_copy(
        tmp_path, "h2", "connection.py", H2_PATCH, h2_src
    )
    patched_hf = _apply_patch_to_isolated_copy(
        tmp_path, "hyperframe", "frame.py", HYPERFRAME_PATCH, hf_src
    )

    h2_text = patched_h2.read_text(encoding="utf-8")
    assert 'self.config.logger.trace("Received frame: %r", frame)' in h2_text
    assert 'self.config.logger.trace("Received frame: %s", repr(frame))' not in h2_text

    hf_text = patched_hf.read_text(encoding="utf-8")
    assert "if len(data) > 10:" in hf_text
    assert 'binascii.hexlify(data[:10]).decode("ascii") + "...>"' in hf_text

    assert _sha256(h2_src) == h2_before
    assert _sha256(hf_src) == hf_before


def test_h2_lazy_trace_logging_eliminates_eager_dataframe_repr(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    h2_src = pathlib.Path(h2.connection.__file__)
    patched_path = _apply_patch_to_isolated_copy(
        tmp_path, "h2", "connection.py", H2_PATCH, h2_src
    )
    patched_mod = _load_isolated_module("h2._lab_patched_connection", patched_path)
    patched_conn_cls = typing.cast(
        type[h2.connection.H2Connection], patched_mod.H2Connection
    )

    chunks = [
        b"\xab" * 16384,
        b"\xcd" * 16384,
        b"\xef" * 16384,
        b"\x01\x02\x03",
        b"",
    ]
    expected_payload = b"".join(chunks)
    _, server_wire = _build_h2_wire_exchange(chunks)

    repr_calls = 0
    orig_frame_repr = hyperframe.frame.Frame.__repr__

    def _counting_df_repr(self: hyperframe.frame.DataFrame) -> str:
        nonlocal repr_calls
        repr_calls += 1
        return orig_frame_repr(self)

    monkeypatch.setattr(hyperframe.frame.DataFrame, "__repr__", _counting_df_repr)

    # 1. Default DummyLogger: stock calls DataFrame.__repr__ on every DATA frame;
    #    patched calls it 0 times while producing identical payload and events.
    repr_calls = 0
    stock_conn = _prepare_client_connection(h2.connection.H2Connection)
    stock_events, stock_body = _receive_wire(stock_conn, server_wire)
    assert stock_body == expected_payload
    assert repr_calls == len(chunks)

    repr_calls = 0
    patched_conn = _prepare_client_connection(patched_conn_cls)
    patched_events, patched_body = _receive_wire(patched_conn, server_wire)
    assert patched_body == expected_payload
    assert [type(e) for e in patched_events] == [type(e) for e in stock_events]
    assert repr_calls == 0

    # 2. OutputLogger(trace_level=False): stock still calls DataFrame.__repr__ eagerly;
    #    patched calls it 0 times and emits byte-for-byte identical receive_data output.
    stock_buf_off = io.StringIO()
    stock_conn_off = _prepare_client_connection(
        h2.connection.H2Connection,
        logger=h2.config.OutputLogger(file=stock_buf_off, trace_level=False),
    )
    stock_buf_off.seek(0)
    stock_buf_off.truncate(0)
    repr_calls = 0
    _receive_wire(stock_conn_off, server_wire)
    assert repr_calls == len(chunks)

    patched_buf_off = io.StringIO()
    patched_conn_off = _prepare_client_connection(
        patched_conn_cls,
        logger=h2.config.OutputLogger(file=patched_buf_off, trace_level=False),
    )
    patched_buf_off.seek(0)
    patched_buf_off.truncate(0)
    repr_calls = 0
    _receive_wire(patched_conn_off, server_wire)
    assert repr_calls == 0
    assert patched_buf_off.getvalue() == stock_buf_off.getvalue()
    assert "Received frame:" not in patched_buf_off.getvalue()

    # 3. OutputLogger(trace_level=True): patched output during receive_data is
    #    100% byte-for-byte identical to stock h2, including every DataFrame trace line.
    stock_buf_on = io.StringIO()
    stock_conn_on = _prepare_client_connection(
        h2.connection.H2Connection,
        logger=h2.config.OutputLogger(file=stock_buf_on, trace_level=True),
    )
    stock_buf_on.seek(0)
    stock_buf_on.truncate(0)
    repr_calls = 0
    _receive_wire(stock_conn_on, server_wire)
    assert repr_calls == len(chunks)

    patched_buf_on = io.StringIO()
    patched_conn_on = _prepare_client_connection(
        patched_conn_cls,
        logger=h2.config.OutputLogger(file=patched_buf_on, trace_level=True),
    )
    patched_buf_on.seek(0)
    patched_buf_on.truncate(0)
    repr_calls = 0
    _receive_wire(patched_conn_on, server_wire)
    assert repr_calls == len(chunks)
    assert patched_buf_on.getvalue() == stock_buf_on.getvalue()
    assert "Received frame: DataFrame(" in patched_buf_on.getvalue()

    # 4. Custom lazy logger receives raw Frame instances with "%r" and formats
    #    identically to stock only when trace logging is enabled.
    rec_off = _RecordingLogger(trace_enabled=False)
    rec_conn_off = _prepare_client_connection(patched_conn_cls, logger=rec_off)
    repr_calls = 0
    _receive_wire(rec_conn_off, server_wire)
    assert repr_calls == 0
    frame_calls = [c for c in rec_off.trace_calls if c[0] == "Received frame: %r"]
    assert len(frame_calls) >= len(chunks) + 2
    assert all(isinstance(args[0], hyperframe.frame.Frame) for _, args in frame_calls)

    rec_on = _RecordingLogger(trace_enabled=True)
    stock_rec = _RecordingLogger(trace_enabled=True)
    _receive_wire(
        _prepare_client_connection(patched_conn_cls, logger=rec_on), server_wire
    )
    _receive_wire(
        _prepare_client_connection(h2.connection.H2Connection, logger=stock_rec),
        server_wire,
    )
    assert rec_on.formatted_traces == stock_rec.formatted_traces


def test_hyperframe_bounded_raw_data_repr_parity_and_o1_work(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hf_src = pathlib.Path(hyperframe.frame.__file__)
    patched_path = _apply_patch_to_isolated_copy(
        tmp_path, "hyperframe", "frame.py", HYPERFRAME_PATCH, hf_src
    )
    patched_mod = _load_isolated_module("hyperframe._lab_patched_frame", patched_path)
    patched_raw_data_repr = typing.cast(
        typing.Callable[[bytes | None], str], patched_mod._raw_data_repr
    )
    stock_raw_data_repr = hyperframe.frame._raw_data_repr

    # 1. Exact byte-for-byte parity across None, empty, lengths 1..12, 16 KiB, 64 KiB.
    samples: list[bytes | None] = [
        None,
        b"",
        b"\x00",
        *[bytes((i * 37 + 1) % 256 for i in range(n)) for n in range(1, 13)],
        b"\xab" * 16384,
        bytes(i % 256 for i in range(16384)),
        b"\x5a" * 65536,
    ]
    for sample in samples:
        assert patched_raw_data_repr(sample) == stock_raw_data_repr(sample)

    assert patched_raw_data_repr(None) == "None"
    assert patched_raw_data_repr(b"") == "None"
    assert patched_raw_data_repr(b"\x00" * 10) == "<hex:00000000000000000000>"
    assert patched_raw_data_repr(b"\x00" * 11) == "<hex:00000000000000000000...>"

    # 2. Seamless parity on DataFrame (unpadded + padded) and other frame types.
    patched_df = patched_mod.DataFrame(stream_id=1, data=b"\xab" * 16384)
    stock_df = hyperframe.frame.DataFrame(stream_id=1, data=b"\xab" * 16384)
    assert repr(patched_df) == repr(stock_df)
    assert repr(patched_df) == (
        "DataFrame(stream_id=1, flags=[]): <hex:abababababababababab...>"
    )

    patched_padded_df = patched_mod.DataFrame(
        stream_id=3, data=b"\xab" * 20, flags=["PADDED"], pad_length=3
    )
    stock_padded_df = hyperframe.frame.DataFrame(
        stream_id=3, data=b"\xab" * 20, flags=["PADDED"], pad_length=3
    )
    assert repr(patched_padded_df) == repr(stock_padded_df)

    patched_hdr = patched_mod.HeadersFrame(stream_id=1, data=b"\x82" * 64)
    stock_hdr = hyperframe.frame.HeadersFrame(stream_id=1, data=b"\x82" * 64)
    assert repr(patched_hdr) == repr(stock_hdr)

    patched_cont = patched_mod.ContinuationFrame(stream_id=1, data=b"\xcd" * 64)
    stock_cont = hyperframe.frame.ContinuationFrame(stream_id=1, data=b"\xcd" * 64)
    assert repr(patched_cont) == repr(stock_cont)

    patched_push = patched_mod.PushPromiseFrame(
        stream_id=1, promised_stream_id=2, data=b"\xde" * 64
    )
    stock_push = hyperframe.frame.PushPromiseFrame(
        stream_id=1, promised_stream_id=2, data=b"\xde" * 64
    )
    assert repr(patched_push) == repr(stock_push)

    patched_ext = patched_mod.ExtensionFrame(type=0xFF, stream_id=0, body=b"\xef" * 64)
    stock_ext = hyperframe.frame.ExtensionFrame(
        type=0xFF, stream_id=0, body=b"\xef" * 64
    )
    assert repr(patched_ext) == repr(stock_ext)

    # 3. Mathematical O(1) work proof + fast execution on a 1 MiB payload.
    payload_1mb = b"\xab" * (1024 * 1024)
    spy = _SpyBinascii()
    monkeypatch.setattr(patched_mod, "binascii", spy)

    t0 = time.perf_counter()
    for _ in range(100):
        out = patched_raw_data_repr(payload_1mb)
    elapsed = time.perf_counter() - t0

    assert out == "<hex:abababababababababab...>"
    assert spy.input_lengths == [10] * 100
    assert elapsed < 0.5

    spy.input_lengths.clear()
    big_df = patched_mod.DataFrame(stream_id=5, data=payload_1mb)
    assert repr(big_df) == (
        "DataFrame(stream_id=5, flags=[]): <hex:abababababababababab...>"
    )
    assert spy.input_lengths == [10]
