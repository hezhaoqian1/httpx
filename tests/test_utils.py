import gzip
import io
import json
import logging
import os
import random
import tarfile
import typing
from pathlib import Path

import pytest

import httpx
from httpx._utils import (
    URLPattern,
    get_environment_proxies,
    peek_filelike_length,
)


@pytest.mark.parametrize(
    "encoding",
    (
        "utf-32",
        "utf-8-sig",
        "utf-16",
        "utf-8",
        "utf-16-be",
        "utf-16-le",
        "utf-32-be",
        "utf-32-le",
    ),
)
def test_encoded(encoding):
    content = '{"abc": 123}'.encode(encoding)
    response = httpx.Response(200, content=content)
    assert response.json() == {"abc": 123}


def test_bad_utf_like_encoding():
    content = b"\x00\x00\x00\x00"
    response = httpx.Response(200, content=content)
    with pytest.raises(json.decoder.JSONDecodeError):
        response.json()


@pytest.mark.parametrize(
    ("encoding", "expected"),
    (
        ("utf-16-be", "utf-16"),
        ("utf-16-le", "utf-16"),
        ("utf-32-be", "utf-32"),
        ("utf-32-le", "utf-32"),
    ),
)
def test_guess_by_bom(encoding, expected):
    content = '\ufeff{"abc": 123}'.encode(encoding)
    response = httpx.Response(200, content=content)
    assert response.json() == {"abc": 123}


def test_logging_request(server, caplog):
    caplog.set_level(logging.INFO)
    with httpx.Client() as client:
        response = client.get(server.url)
        assert response.status_code == 200

    assert caplog.record_tuples == [
        (
            "httpx",
            logging.INFO,
            'HTTP Request: GET http://127.0.0.1:8000/ "HTTP/1.1 200 OK"',
        )
    ]


def test_logging_redirect_chain(server, caplog):
    caplog.set_level(logging.INFO)
    with httpx.Client(follow_redirects=True) as client:
        response = client.get(server.url.copy_with(path="/redirect_301"))
        assert response.status_code == 200

    assert caplog.record_tuples == [
        (
            "httpx",
            logging.INFO,
            "HTTP Request: GET http://127.0.0.1:8000/redirect_301"
            ' "HTTP/1.1 301 Moved Permanently"',
        ),
        (
            "httpx",
            logging.INFO,
            'HTTP Request: GET http://127.0.0.1:8000/ "HTTP/1.1 200 OK"',
        ),
    ]


@pytest.mark.parametrize(
    ["environment", "proxies"],
    [
        ({}, {}),
        ({"HTTP_PROXY": "http://127.0.0.1"}, {"http://": "http://127.0.0.1"}),
        (
            {"https_proxy": "http://127.0.0.1", "HTTP_PROXY": "https://127.0.0.1"},
            {"https://": "http://127.0.0.1", "http://": "https://127.0.0.1"},
        ),
        ({"all_proxy": "http://127.0.0.1"}, {"all://": "http://127.0.0.1"}),
        ({"TRAVIS_APT_PROXY": "http://127.0.0.1"}, {}),
        ({"no_proxy": "127.0.0.1"}, {"all://127.0.0.1": None}),
        ({"no_proxy": "192.168.0.0/16"}, {"all://192.168.0.0/16": None}),
        ({"no_proxy": "::1"}, {"all://[::1]": None}),
        ({"no_proxy": "localhost"}, {"all://localhost": None}),
        ({"no_proxy": "github.com"}, {"all://*github.com": None}),
        ({"no_proxy": ".github.com"}, {"all://*.github.com": None}),
        ({"no_proxy": "http://github.com"}, {"http://github.com": None}),
    ],
)
def test_get_environment_proxies(environment, proxies):
    os.environ.update(environment)

    assert get_environment_proxies() == proxies


@pytest.mark.parametrize(
    ["pattern", "url", "expected"],
    [
        ("http://example.com", "http://example.com", True),
        ("http://example.com", "https://example.com", False),
        ("http://example.com", "http://other.com", False),
        ("http://example.com:123", "http://example.com:123", True),
        ("http://example.com:123", "http://example.com:456", False),
        ("http://example.com:123", "http://example.com", False),
        ("all://example.com", "http://example.com", True),
        ("all://example.com", "https://example.com", True),
        ("http://", "http://example.com", True),
        ("http://", "https://example.com", False),
        ("all://", "https://example.com:123", True),
        ("", "https://example.com:123", True),
    ],
)
def test_url_matches(pattern, url, expected):
    pattern = URLPattern(pattern)
    assert pattern.matches(httpx.URL(url)) == expected


def test_pattern_priority():
    matchers = [
        URLPattern("all://"),
        URLPattern("http://"),
        URLPattern("http://example.com"),
        URLPattern("http://example.com:123"),
    ]
    random.shuffle(matchers)
    assert sorted(matchers) == [
        URLPattern("http://example.com:123"),
        URLPattern("http://example.com"),
        URLPattern("http://"),
        URLPattern("all://"),
    ]


class _NonSeekableRawStream(io.RawIOBase):
    def __init__(self, data: bytes) -> None:
        self._buf = io.BytesIO(data)

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return False

    def readinto(self, b: typing.Any) -> int:
        return self._buf.readinto(b)


def test_peek_filelike_length_nonseekable_and_wrapped_streams(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = b"hello world! " * 100
    compressed = gzip.compress(payload)

    # 1. Non-seekable BufferedReader, gzip.GzipFile, & BufferedReader(GzipFile)
    #    must return None without exhausting the stream.
    buf_nonseek = io.BufferedReader(_NonSeekableRawStream(payload))
    assert peek_filelike_length(buf_nonseek) is None
    assert buf_nonseek.read() == payload

    gz_nonseek = gzip.GzipFile(fileobj=_NonSeekableRawStream(compressed), mode="rb")
    assert peek_filelike_length(gz_nonseek) is None
    assert gz_nonseek.read() == payload

    buf_gz_nonseek = io.BufferedReader(
        gzip.GzipFile(fileobj=_NonSeekableRawStream(compressed), mode="rb")
    )
    assert peek_filelike_length(buf_gz_nonseek) is None
    assert buf_gz_nonseek.read() == payload

    # 2. OS pipe and gzip over OS pipe must return None without exhausting pipe.
    r_fd, w_fd = os.pipe()
    try:
        os.write(w_fd, compressed)
        os.close(w_fd)
        w_fd = -1
        with os.fdopen(r_fd, "rb") as pipe_reader:
            r_fd = -1
            assert peek_filelike_length(pipe_reader) is None
            with gzip.GzipFile(fileobj=pipe_reader, mode="rb") as pipe_gz:
                assert peek_filelike_length(pipe_gz) is None
                assert pipe_gz.read() == payload
    finally:
        if w_fd != -1:  # pragma: no cover
            os.close(w_fd)
        if r_fd != -1:  # pragma: no cover
            os.close(r_fd)

    # 3. Streaming tarfile ('r|' and 'r|gz') member streams must return None.
    plain_tar_buf = io.BytesIO()
    with tarfile.open(fileobj=plain_tar_buf, mode="w") as tw:
        info = tarfile.TarInfo(name="data.bin")
        info.size = len(payload)
        tw.addfile(info, io.BytesIO(payload))
    gz_tar_buf = io.BytesIO()
    with tarfile.open(fileobj=gz_tar_buf, mode="w:gz") as tw:
        info = tarfile.TarInfo(name="data.bin")
        info.size = len(payload)
        tw.addfile(info, io.BytesIO(payload))
    tar_cases: tuple[tuple[bytes, typing.Literal["r|", "r|gz"]], ...] = (
        (plain_tar_buf.getvalue(), "r|"),
        (gz_tar_buf.getvalue(), "r|gz"),
    )
    for tar_bytes, read_mode in tar_cases:
        with tarfile.open(
            fileobj=_NonSeekableRawStream(tar_bytes), mode=read_mode
        ) as tr:
            member = tr.next()
            assert member is not None
            extracted = tr.extractfile(member)
            assert extracted is not None
            assert peek_filelike_length(extracted) is None
            assert extracted.read() == payload

    # 4. Seekable GzipFile(BytesIO), BufferedReader(GzipFile(BytesIO)), disk files,
    #    and gzip.open(disk_path) return exact uncompressed length with deduped fstat.
    gz_seek = gzip.GzipFile(fileobj=io.BytesIO(compressed), mode="rb")
    assert peek_filelike_length(gz_seek) == len(payload)
    assert gz_seek.read() == payload

    buf_gz_seek = io.BufferedReader(
        gzip.GzipFile(fileobj=io.BytesIO(compressed), mode="rb")
    )
    assert peek_filelike_length(buf_gz_seek) == len(payload)
    assert buf_gz_seek.read() == payload

    plain_path = tmp_path / "plain.bin"
    plain_path.write_bytes(payload)
    gz_path = tmp_path / "data.gz"
    gz_path.write_bytes(compressed)

    fstat_calls = 0
    real_fstat = os.fstat

    def counting_fstat(fd: int) -> os.stat_result:
        nonlocal fstat_calls
        fstat_calls += 1
        return real_fstat(fd)

    monkeypatch.setattr(os, "fstat", counting_fstat)

    with open(plain_path, "rb") as disk_file:
        fstat_calls = 0
        assert peek_filelike_length(disk_file) == len(payload)
        assert fstat_calls == 1
        assert disk_file.read() == payload

    with open(plain_path, "rb", buffering=0) as raw_disk_file:
        fstat_calls = 0
        assert peek_filelike_length(raw_disk_file) == len(payload)
        assert fstat_calls == 1
        assert raw_disk_file.read() == payload

    with open(plain_path, "r+b") as rw_disk_file:
        fstat_calls = 0
        assert peek_filelike_length(rw_disk_file) == len(payload)
        assert fstat_calls == 1
        assert rw_disk_file.read() == payload

    with gzip.open(gz_path, "rb") as disk_gz:
        fstat_calls = 0
        assert peek_filelike_length(disk_gz) == len(payload)
        assert fstat_calls == 1
        assert disk_gz.read() == payload

    # 5. Duck-typed wrappers, non-stream data attributes, cycles, and closed files.
    class _SeekableWithDataAttrs:
        def __init__(self, data: bytes) -> None:
            self._buf = io.BytesIO(data)
            self.raw: typing.Any = b"non-stream-bytes"
            self.fileobj: typing.Any = 123

        def read(self, n: int = -1) -> bytes:
            return self._buf.read(n)

        def tell(self) -> int:
            return self._buf.tell()

        def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
            return self._buf.seek(offset, whence)

    with_data = _SeekableWithDataAttrs(payload)
    assert peek_filelike_length(with_data) == len(payload)
    assert with_data.read() == payload

    class _ReadOnlyLeaf:
        def read(self, n: int = -1) -> bytes:
            return b""  # pragma: no cover

    class _FailingTellSeekLeaf:
        raw: typing.Any = None

        def read(self, n: int = -1) -> bytes:
            return b""  # pragma: no cover

        def tell(self) -> int:
            return 0

        def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
            raise OSError("not seekable")

    class _ReadintoOnlyFailingSeekLeaf:
        def readinto(self, b: typing.Any) -> int:
            return 0  # pragma: no cover

        def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
            raise OSError("not seekable")

    class _SeekOnlyGoodLeaf:
        def __init__(self, data: bytes) -> None:
            self._buf = io.BytesIO(data)

        def read(self, n: int = -1) -> bytes:
            return self._buf.read(n)

        def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
            return self._buf.seek(offset, whence)

    class _Wrapper:
        def __init__(self, inner: typing.Any, data: bytes = b"abc") -> None:
            self.fileobj = inner
            self._buf = io.BytesIO(data)

        def read(self, n: int = -1) -> bytes:
            return self._buf.read(n)

        def tell(self) -> int:
            return self._buf.tell()

        def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
            return self._buf.seek(offset, whence)

    assert peek_filelike_length(_Wrapper(_ReadOnlyLeaf())) is None
    assert peek_filelike_length(_Wrapper(_FailingTellSeekLeaf())) is None
    assert peek_filelike_length(_Wrapper(_ReadintoOnlyFailingSeekLeaf())) is None

    good_leaf = _SeekOnlyGoodLeaf(b"abc")
    good_wrapped = _Wrapper(good_leaf, data=b"abc")
    assert peek_filelike_length(good_wrapped) == 3
    assert good_wrapped.read() == b"abc"
    assert good_leaf.read() == b"abc"

    # Cyclic wrapped leaf whose seek fails must terminate and return None.
    cyclic_leaf = _FailingTellSeekLeaf()
    cyclic_wrapper = _Wrapper(cyclic_leaf)
    cyclic_leaf.raw = cyclic_wrapper
    assert peek_filelike_length(cyclic_wrapper) is None

    # Self-referential seekable object must terminate cleanly without recursing.
    self_cycle = _SeekableWithDataAttrs(b"abc")
    self_cycle.raw = self_cycle
    assert peek_filelike_length(self_cycle) == 3

    # Stream whose seekable() raises OSError returns None.
    class _BrokenSeekable:
        def seekable(self) -> bool:
            raise OSError("broken seekable")

    assert peek_filelike_length(_BrokenSeekable()) is None

    # Top-level duck-typed stream whose seek() raises OSError returns None.
    assert peek_filelike_length(_FailingTellSeekLeaf()) is None

    # Closed real file and closed BytesIO propagate ValueError.
    closed_disk = open(plain_path, "rb")
    closed_disk.close()
    with pytest.raises(ValueError):
        peek_filelike_length(closed_disk)

    closed_bio = io.BytesIO(b"abc")
    closed_bio.close()
    with pytest.raises(ValueError):
        peek_filelike_length(closed_bio)


def test_is_seekable_filelike_depth_cap_and_non_int_fileno() -> None:
    # Deeply nested wrapper chain exceeding _MAX_STREAM_WRAPPER_DEPTH fails closed.
    class _Layer:
        def __init__(self, inner: typing.Any) -> None:
            self.raw = inner

        def read(self, n: int = -1) -> bytes:  # pragma: no cover
            return b""

        def seek(self, offset: int, whence: int = 0) -> int:  # pragma: no cover
            return 0

    chain: typing.Any = io.BytesIO(b"deep")
    for _ in range(35):
        chain = _Layer(chain)
    assert peek_filelike_length(chain) is None

    # Non-int / bool / non-callable fileno must not crash or inspect stdin/stdout.
    class _WeirdFilenoStream:
        def __init__(self, fileno_attr: typing.Any) -> None:
            self._buf = io.BytesIO(b"hello")
            self.fileno = fileno_attr

        def tell(self) -> int:
            return self._buf.tell()

        def seek(self, offset: int, whence: int = 0) -> int:
            return self._buf.seek(offset, whence)

    assert peek_filelike_length(_WeirdFilenoStream(lambda: True)) == 5
    assert peek_filelike_length(_WeirdFilenoStream(lambda: "not-an-fd")) == 5
    assert peek_filelike_length(_WeirdFilenoStream(123)) == 5
