from __future__ import annotations

import gzip
import io
import os
import pathlib
import tempfile
import typing
from unittest import mock

import pytest

import httpx
from httpx._utils import _is_seekable_filelike, peek_filelike_length


def _is_rolled(spooled: typing.Any) -> bool:
    return bool(spooled._rolled)


def test_pr53d_spooled_temporary_file_no_rollover_and_closed_streams(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Unrolled SpooledTemporaryFile must NOT roll over to disk when probed
    with tempfile.SpooledTemporaryFile(max_size=1024, mode="w+b") as spooled:
        spooled.write(b"hello world")
        spooled.seek(0)
        monkeypatch.setattr(spooled, "rollover", pytest.fail)
        assert _is_rolled(spooled) is False
        assert _is_seekable_filelike(spooled) is True
        assert peek_filelike_length(spooled) == 11
        assert spooled.tell() == 0
        assert _is_rolled(spooled) is False

        spooled.seek(5)
        assert peek_filelike_length(spooled) == 6
        assert peek_filelike_length(spooled, from_start=True) == 11
        assert spooled.tell() == 5
        assert _is_rolled(spooled) is False

        spooled.seek(0)
        req_content = httpx.Request(
            "POST", "https://example.com/upload", content=spooled
        )
        assert req_content.headers["content-length"] == "11"
        assert _is_rolled(spooled) is False

        spooled.seek(0)
        req_files = httpx.Request(
            "POST",
            "https://example.com/upload",
            files={"f": ("a.bin", spooled)},
        )
        assert int(req_files.headers["content-length"]) > 11
        assert _is_rolled(spooled) is False

    # 2. GzipFile wrapping an unrolled SpooledTemporaryFile also avoids rollover
    with tempfile.SpooledTemporaryFile(max_size=4096, mode="w+b") as gz_spooled:
        gz_spooled.write(gzip.compress(b"compressed payload"))
        gz_spooled.seek(0)
        monkeypatch.setattr(gz_spooled, "rollover", pytest.fail)
        with gzip.GzipFile(fileobj=gz_spooled, mode="rb") as gz:
            assert _is_seekable_filelike(gz) is True
            assert _is_rolled(gz_spooled) is False

    # 3. SpooledTemporaryFile subclass overriding seekable() -> False is respected
    class _NonSeekableSpooled(tempfile.SpooledTemporaryFile[bytes]):
        def seekable(self) -> bool:
            return False

    with _NonSeekableSpooled(max_size=1024, mode="w+b") as non_seek_spooled:
        monkeypatch.setattr(non_seek_spooled, "rollover", pytest.fail)
        assert _is_seekable_filelike(non_seek_spooled) is False
        assert peek_filelike_length(non_seek_spooled) is None

    # 4. Rolled SpooledTemporaryFile (spilled to disk) still probes accurately
    with tempfile.SpooledTemporaryFile(max_size=4, mode="w+b") as rolled:
        rolled.write(b"0123456789abcdef")
        assert _is_rolled(rolled) is True
        rolled.seek(4)
        assert _is_seekable_filelike(rolled) is True
        assert peek_filelike_length(rolled) == 12
        assert peek_filelike_length(rolled, from_start=True) == 16
        assert rolled.tell() == 4

    # 5. Closed streams return False / None cleanly instead of raising ValueError
    closed_bio = io.BytesIO(b"abc")
    closed_bio.close()
    assert _is_seekable_filelike(closed_bio) is False
    assert peek_filelike_length(closed_bio) is None

    closed_spooled = tempfile.SpooledTemporaryFile(max_size=64, mode="w+b")
    closed_spooled.write(b"abc")
    closed_spooled.close()
    assert _is_seekable_filelike(closed_spooled) is False
    assert peek_filelike_length(closed_spooled) is None

    p = tmp_path / "sample.bin"
    p.write_bytes(b"abcdef")
    f = p.open("rb")
    f.close()
    assert _is_seekable_filelike(f) is False
    assert peek_filelike_length(f) is None

    # 6. Streams without .closed attribute whose fileno/seekable/seek raise ValueError
    class _ValueErrorOnFilenoAndSeekable:
        def fileno(self) -> int:
            raise ValueError("I/O operation on closed file")

        def seekable(self) -> bool:
            raise ValueError("I/O operation on closed file")

    assert _is_seekable_filelike(_ValueErrorOnFilenoAndSeekable()) is False
    assert peek_filelike_length(_ValueErrorOnFilenoAndSeekable()) is None

    class _InnerValueErrorSeek:
        read = staticmethod(lambda n=-1: b"")

        def seek(self, pos: int, whence: int = 0) -> int:
            raise ValueError("closed inner")

        def tell(self) -> int:
            return 0

    class _OuterWrapper:
        def __init__(self, inner: typing.Any) -> None:
            self.fileobj = inner

        def seekable(self) -> bool:
            return True

    assert _is_seekable_filelike(_OuterWrapper(_InnerValueErrorSeek())) is False

    # 7. Mock/MagicMock with spec=SpooledTemporaryFile (no _file) must not crash
    for spooled_mock in (
        mock.Mock(spec=tempfile.SpooledTemporaryFile),
        mock.MagicMock(spec=tempfile.SpooledTemporaryFile),
    ):
        assert _is_seekable_filelike(spooled_mock) is False
        assert peek_filelike_length(spooled_mock) is None


def test_pr53d_peek_filelike_length_restores_cursor_and_handles_type_errors() -> None:
    # 1. Second tell() raises OSError -> returns None AND restores cursor to offset
    class _FailSecondTell:
        def __init__(self, data: bytes, pos: int) -> None:
            self._data = data
            self.pos = pos
            self._tells = 0

        def tell(self) -> int:
            self._tells += 1
            if self._tells == 1:
                return self.pos
            raise OSError("tell failed at EOF")

        def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
            if whence == os.SEEK_END:
                self.pos = len(self._data) + offset
            else:
                self.pos = offset
            return self.pos

        def read(self, n: int = -1) -> bytes:
            out = self._data[self.pos :]
            self.pos = len(self._data)
            return out

    s_restore = _FailSecondTell(b"0123456789", pos=5)
    assert peek_filelike_length(s_restore) is None
    assert s_restore.pos == 5
    assert s_restore.read() == b"56789"

    # 2. Both second tell() AND restore seek() raise OSError -> returns None cleanly
    class _FailTellAndRestore:
        def __init__(self) -> None:
            self._tells = 0

        def tell(self) -> int:
            self._tells += 1
            if self._tells == 1:
                return 2
            raise OSError("tell failed")

        def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
            if whence == os.SEEK_END:
                return 10
            raise OSError("restore failed")

    assert peek_filelike_length(_FailTellAndRestore()) is None

    # 3. Second tell() succeeds but restore seek() raises OSError -> returns None
    class _FailRestoreOnly:
        def __init__(self) -> None:
            self._tells = 0

        def tell(self) -> int:
            self._tells += 1
            return 2 if self._tells == 1 else 10

        def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
            if whence == os.SEEK_END:
                return 10
            raise OSError("restore failed")

    assert peek_filelike_length(_FailRestoreOnly()) is None

    # 4. Stream with 1-arg seek(pos) raises TypeError on seek(0, SEEK_END) -> None
    class _SeekOneArg:
        def tell(self) -> int:
            return 0

        seek = staticmethod(lambda pos: pos)

    assert peek_filelike_length(_SeekOneArg()) is None

    # 5. Stream whose tell() raises ValueError (e.g. closed mid-call) -> None
    class _TellValueError:
        def tell(self) -> int:
            raise ValueError("I/O operation on closed file")

    assert peek_filelike_length(_TellValueError()) is None


def test_pr53d_timeout_validates_default_when_all_four_kwargs_provided() -> None:
    bad_type_defaults: list[typing.Any] = ["bad", True, False, object()]
    for bad in bad_type_defaults:
        with pytest.raises(TypeError, match="Invalid type for 'timeout'"):
            httpx.Timeout(bad, connect=1.0, read=2.0, write=3.0, pool=4.0)

    with pytest.raises(ValueError, match="'timeout' must not be NaN"):
        httpx.Timeout(float("nan"), connect=1.0, read=2.0, write=3.0, pool=4.0)

    # Valid defaults (float, int, None, UNSET) still work and explicit kwargs win
    expected = httpx.Timeout(connect=1.0, read=2.0, write=3.0, pool=4.0)
    assert httpx.Timeout(5.0, connect=1.0, read=2.0, write=3.0, pool=4.0) == expected
    assert httpx.Timeout(5, connect=1.0, read=2.0, write=3.0, pool=4.0) == expected
    assert httpx.Timeout(None, connect=1.0, read=2.0, write=3.0, pool=4.0) == expected
