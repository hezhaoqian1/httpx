from __future__ import annotations

import typing
from unittest import mock

import httpx
from httpx._utils import _is_seekable_filelike, peek_filelike_length


class _DynamicProxyStream:
    """Custom dynamic __getattr__ proxy whose .fileobj/.raw synthesize new proxies."""

    def __init__(self, data: bytes = b"payload", depth: int = 0) -> None:
        self._data = data
        self._done = False
        self._depth = depth

    def read(self, size: int = -1) -> bytes:
        if self._done:
            return b""
        self._done = True
        return self._data

    def __getattr__(self, name: str) -> typing.Any:
        if name in ("fileobj", "raw"):
            return _DynamicProxyStream(self._data, depth=self._depth + 1)
        raise AttributeError(name)


def test_pr43m_mock_and_dynamic_proxy_do_not_hang_or_crash_seekable_probe() -> None:
    # 1. Plain Mock() (no __index__ on fileno()) must not crash with TypeError or loop
    plain_mock = mock.Mock()
    plain_mock.read.side_effect = [b"plain-mock", b""]
    assert _is_seekable_filelike(plain_mock) is False
    assert peek_filelike_length(plain_mock) is None
    req_plain = httpx.Request(
        "POST", "https://example.com/upload", files={"f": ("a.bin", plain_mock)}
    )
    assert req_plain.headers["transfer-encoding"] == "chunked"
    assert b"plain-mock" in req_plain.read()

    # 2. MagicMock() (fileno().__index__ -> 1) must not probe stdout fd=1 or loop
    magic_mock = mock.MagicMock()
    magic_mock.read.side_effect = [b"magic-mock", b""]
    assert _is_seekable_filelike(magic_mock) is False
    assert peek_filelike_length(magic_mock) is None
    req_magic = httpx.Request(
        "POST", "https://example.com/upload", files={"f": ("b.bin", magic_mock)}
    )
    assert req_magic.headers["transfer-encoding"] == "chunked"
    assert b"magic-mock" in req_magic.read()

    # 3. Dynamic __getattr__ proxy synthesizing fresh .fileobj/.raw terminates boundedly
    proxy = _DynamicProxyStream(b"dynamic-proxy")
    assert _is_seekable_filelike(proxy) is False
    assert peek_filelike_length(proxy) is None
    req_proxy = httpx.Request(
        "POST",
        "https://example.com/upload",
        files={"f": ("c.bin", typing.cast(typing.IO[bytes], proxy))},
    )
    assert req_proxy.headers["transfer-encoding"] == "chunked"
    assert b"dynamic-proxy" in req_proxy.read()

    # 4. Non-caching dynamic proxy WITH seek() must not trigger CPython id() reuse
    class _DynamicSeekProxy:
        def read(self, size: int = -1) -> bytes:
            return b""  # pragma: no cover

        def seek(self, *args: typing.Any, **kwargs: typing.Any) -> int:
            return 0  # pragma: no cover

        def __getattr__(self, name: str) -> typing.Any:
            if name in ("fileobj", "raw"):
                return _DynamicSeekProxy()
            raise AttributeError(name)

    seek_proxy = _DynamicSeekProxy()
    assert _is_seekable_filelike(seek_proxy) is False
    assert peek_filelike_length(seek_proxy) is None


def test_pr43m_non_int_tell_or_fileno_falls_back_to_chunked() -> None:
    class _WeirdOffsetStream:
        def fileno(self) -> object:
            return True  # bool must NOT be treated as stdout fd 1

        def seekable(self) -> bool:
            return True

        def tell(self) -> object:
            return "not-an-int"

    weird_offset = _WeirdOffsetStream()
    assert _is_seekable_filelike(weird_offset) is True
    assert peek_filelike_length(weird_offset) is None

    class _WeirdEndTellStream:
        def __init__(self) -> None:
            self.calls = 0
            self.restored: list[tuple[object, int]] = []

        def fileno(self) -> object:
            return "not-an-fd"

        def seekable(self) -> bool:
            return True

        def tell(self) -> object:
            self.calls += 1
            return 0 if self.calls == 1 else True

        def seek(self, pos: object, whence: int = 0) -> None:
            self.restored.append((pos, whence))

    weird_end = _WeirdEndTellStream()
    assert _is_seekable_filelike(weird_end) is True
    assert peek_filelike_length(weird_end) is None
    assert weird_end.restored == [(0, 2), (0, 0)]
