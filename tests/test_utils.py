import gzip
import io
import json
import logging
import os
import pathlib
import random
import tempfile
import typing
from unittest import mock

import pytest

import httpx
from httpx._utils import URLPattern, get_environment_proxies, peek_filelike_length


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


def test_peek_filelike_length_spooled_closed_and_cursor_restore(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _is_rolled(spooled: typing.Any) -> bool:
        return bool(spooled._rolled)

    # Unrolled SpooledTemporaryFile must not roll over to disk
    with tempfile.SpooledTemporaryFile(max_size=1024, mode="w+b") as spooled:
        spooled.write(b"hello world")
        spooled.seek(3)
        monkeypatch.setattr(spooled, "rollover", pytest.fail)
        assert peek_filelike_length(spooled) == 11
        assert spooled.tell() == 3
        assert _is_rolled(spooled) is False

    # GzipFile wrapping unrolled SpooledTemporaryFile must not roll over
    with tempfile.SpooledTemporaryFile(max_size=4096, mode="w+b") as gz_spooled:
        gz_spooled.write(gzip.compress(b"payload"))
        gz_spooled.seek(0)
        monkeypatch.setattr(gz_spooled, "rollover", pytest.fail)
        with gzip.GzipFile(fileobj=gz_spooled, mode="rb") as gz:
            assert peek_filelike_length(gz) == 7
            assert _is_rolled(gz_spooled) is False

    # Rolled SpooledTemporaryFile still works cleanly
    with tempfile.SpooledTemporaryFile(max_size=4, mode="w+b") as rolled:
        rolled.write(b"0123456789abcdef")
        assert _is_rolled(rolled) is True
        rolled.seek(4)
        assert peek_filelike_length(rolled) == 16
        assert rolled.tell() == 4

    # Closed streams return None cleanly (no ValueError)
    closed_bio = io.BytesIO(b"abc")
    closed_bio.close()
    assert peek_filelike_length(closed_bio) is None

    sample = tmp_path / "sample.bin"
    sample.write_bytes(b"abcdef")
    fh = sample.open("rb")
    assert peek_filelike_length(fh) == 6
    fh.close()
    assert peek_filelike_length(fh) is None

    # Mock with spec=SpooledTemporaryFile returns None safely
    assert (
        peek_filelike_length(mock.MagicMock(spec=tempfile.SpooledTemporaryFile)) is None
    )

    # Failing second tell() still restores stream cursor via finally
    class _FailSecondTell:
        def __init__(self) -> None:
            self.pos = 5
            self._tells = 0

        def tell(self) -> int:
            self._tells += 1
            if self._tells == 1:
                return self.pos
            raise OSError("tell failed")

        def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
            self.pos = 10 + offset if whence == os.SEEK_END else offset
            return self.pos

    s = _FailSecondTell()
    assert peek_filelike_length(s) is None
    assert s.pos == 5

    # 1-arg seek(pos) stream returns None instead of TypeError
    class _SeekOneArg:
        def tell(self) -> int:
            return 0

        seek = staticmethod(lambda pos: pos)

    assert peek_filelike_length(_SeekOneArg()) is None

    # Non-int end tell returns None cleanly
    class _NonIntEndTell:
        def __init__(self) -> None:
            self._tells = 0

        def tell(self) -> object:
            self._tells += 1
            return 0 if self._tells == 1 else True

        def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
            return 0

    assert peek_filelike_length(_NonIntEndTell()) is None
