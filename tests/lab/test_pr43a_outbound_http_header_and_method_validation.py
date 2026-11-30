from __future__ import annotations

import typing

import httpcore
import pytest

import httpx


class _RecordingSyncStream(httpcore.NetworkStream):
    def __init__(self, *, alpn: str = "h2") -> None:
        self.written: list[bytes] = []  # pragma: no cover
        self._alpn = alpn  # pragma: no cover

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        return b""  # pragma: no cover

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self.written.append(bytes(buffer))  # pragma: no cover

    def close(self) -> None:
        pass  # pragma: no cover

    def start_tls(
        self,
        ssl_context: typing.Any,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.NetworkStream:
        return self  # pragma: no cover

    def get_extra_info(self, info: str) -> typing.Any:
        if info == "ssl_object":  # pragma: no cover
            alpn = self._alpn
            return type("_SSL", (), {"selected_alpn_protocol": lambda _self: alpn})()
        return None  # pragma: no cover


class _RecordingSyncBackend(httpcore.NetworkBackend):
    def __init__(self, *, alpn: str = "h2") -> None:
        self.streams: list[_RecordingSyncStream] = []
        self._alpn = alpn

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: typing.Any = None,
    ) -> httpcore.NetworkStream:
        stream = _RecordingSyncStream(alpn=self._alpn)  # pragma: no cover
        self.streams.append(stream)  # pragma: no cover
        return stream  # pragma: no cover


class _RecordingAsyncStream(httpcore.AsyncNetworkStream):
    def __init__(self, *, alpn: str = "h2") -> None:
        self.written: list[bytes] = []  # pragma: no cover
        self._alpn = alpn  # pragma: no cover

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        return b""  # pragma: no cover

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self.written.append(bytes(buffer))  # pragma: no cover

    async def aclose(self) -> None:
        pass  # pragma: no cover

    async def start_tls(
        self,
        ssl_context: typing.Any,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.AsyncNetworkStream:
        return self  # pragma: no cover

    def get_extra_info(self, info: str) -> typing.Any:
        if info == "ssl_object":  # pragma: no cover
            alpn = self._alpn
            return type("_SSL", (), {"selected_alpn_protocol": lambda _self: alpn})()
        return None  # pragma: no cover


class _RecordingAsyncBackend(httpcore.AsyncNetworkBackend):
    def __init__(self, *, alpn: str = "h2") -> None:
        self.streams: list[_RecordingAsyncStream] = []
        self._alpn = alpn

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: typing.Any = None,
    ) -> httpcore.AsyncNetworkStream:
        stream = _RecordingAsyncStream(alpn=self._alpn)  # pragma: no cover
        self.streams.append(stream)  # pragma: no cover
        return stream  # pragma: no cover


class _TrackingSyncStream(httpx.SyncByteStream):
    def __init__(self) -> None:
        self.closed = False

    def __iter__(self) -> typing.Iterator[bytes]:
        yield b"hi"  # pragma: no cover

    def close(self) -> None:
        self.closed = True


class _TrackingAsyncStream(httpx.AsyncByteStream):
    def __init__(self) -> None:
        self.closed = False

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        yield b"hi"  # pragma: no cover

    async def aclose(self) -> None:
        self.closed = True


def _build_invalid_requests(
    *, async_stream: bool = False
) -> list[tuple[str, httpx.Request]]:
    cases: list[tuple[str, httpx.Request]] = [
        (
            "crlf_header_value",
            httpx.Request(
                "GET", "https://example.com/", headers={"X-A": "1\r\nX-Evil: 2"}
            ),
        ),
        (
            "nul_header_value",
            httpx.Request("GET", "https://example.com/", headers={"X-A": "1\x002"}),
        ),
        (
            "del_header_value",
            httpx.Request("GET", "https://example.com/", headers={"X-A": "1\x7f2"}),
        ),
        (
            "crlf_header_name",
            httpx.Request(
                "GET", "https://example.com/", headers={"X-A\r\nX-Evil": "1"}
            ),
        ),
        (
            "space_header_name",
            httpx.Request("GET", "https://example.com/", headers={"X A": "1"}),
        ),
        (
            "colon_header_name",
            httpx.Request("GET", "https://example.com/", headers={"X:A": "1"}),
        ),
        (
            "pseudo_header_name",
            httpx.Request(
                "GET", "https://example.com/", headers={":authority": "evil.example"}
            ),
        ),
        (
            "empty_header_name",
            httpx.Request("GET", "https://example.com/", headers={"": "v"}),
        ),
        (
            "leading_space_header_value",
            httpx.Request("GET", "https://example.com/", headers={"X-A": " leading"}),
        ),
        (
            "leading_space_safe_header_value",
            httpx.Request(
                "GET", "https://example.com/", headers={"Accept": " leading"}
            ),
        ),
        (
            "trailing_tab_header_value",
            httpx.Request("GET", "https://example.com/", headers={"X-A": "trailing\t"}),
        ),
        (
            "target_crlf_extension_bytes",
            httpx.Request(
                "GET",
                "https://example.com/",
                extensions={"target": b"/a HTTP/1.1\r\nHost: evil\r\n\r\nGET /"},
            ),
        ),
        (
            "target_space_extension_str",
            httpx.Request("GET", "https://example.com/", extensions={"target": "/a b"}),
        ),
        (
            "target_non_ascii_extension_str",
            httpx.Request(
                "GET", "https://example.com/", extensions={"target": "/café"}
            ),
        ),
        (
            "target_empty_extension",
            httpx.Request("GET", "https://example.com/", extensions={"target": b""}),
        ),
        (
            "target_invalid_type_extension",
            httpx.Request("GET", "https://example.com/", extensions={"target": 123}),
        ),
        (
            "crlf_method",
            httpx.Request(
                "GET /x HTTP/1.1\r\nHost: evil\r\n\r\nGET", "https://example.com/"
            ),
        ),
        (
            "space_method",
            httpx.Request("GET POST", "https://example.com/"),
        ),
        (
            "empty_method",
            httpx.Request("", "https://example.com/"),
        ),
        (
            "duplicate_host",
            httpx.Request(
                "GET",
                "https://example.com/",
                headers=[("Host", "a.example"), ("Host", "b.example")],
            ),
        ),
        (
            "duplicate_mixed_case_host",
            httpx.Request(
                "GET",
                "https://example.com/",
                headers=[("Host", "a.example"), ("HOST", "b.example")],
            ),
        ),
        (
            "mixed_case_host_invalid_delimiter",
            httpx.Request(
                "GET",
                "https://example.com/",
                headers=[("HOST", "evil.example/admin")],
            ),
        ),
        (
            "host_with_space",
            httpx.Request(
                "GET", "https://example.com/", headers={"Host": "a.example b.example"}
            ),
        ),
        (
            "host_with_tab",
            httpx.Request(
                "GET", "https://example.com/", headers={"Host": "a.example\tb.example"}
            ),
        ),
        (
            "host_with_userinfo_at",
            httpx.Request(
                "GET", "https://example.com/", headers={"Host": "user@evil.example"}
            ),
        ),
        (
            "host_with_slash",
            httpx.Request(
                "GET", "https://example.com/", headers={"Host": "evil.example/admin"}
            ),
        ),
        (
            "host_with_query",
            httpx.Request(
                "GET", "https://example.com/", headers={"Host": "evil.example?x=1"}
            ),
        ),
        (
            "host_with_fragment",
            httpx.Request(
                "GET", "https://example.com/", headers={"Host": "evil.example#frag"}
            ),
        ),
        (
            "host_with_backslash",
            httpx.Request(
                "GET", "https://example.com/", headers={"Host": "evil.example\\path"}
            ),
        ),
        (
            "conflicting_content_length",
            httpx.Request(
                "POST",
                "https://example.com/",
                content=b"hi",
                headers=[("Content-Length", "2"), ("Content-Length", "9")],
            ),
        ),
        (
            "non_digit_content_length",
            httpx.Request(
                "POST",
                "https://example.com/",
                content=b"hi",
                headers={"Content-Length": "2, 9"},
            ),
        ),
        (
            "plus_content_length",
            httpx.Request(
                "POST",
                "https://example.com/",
                content=b"hi",
                headers={"Content-Length": "+2"},
            ),
        ),
        (
            "hex_content_length",
            httpx.Request(
                "POST",
                "https://example.com/",
                content=b"hi",
                headers={"Content-Length": "0x10"},
            ),
        ),
        (
            "empty_content_length",
            httpx.Request(
                "POST",
                "https://example.com/",
                content=b"hi",
                headers={"Content-Length": ""},
            ),
        ),
        (
            "negative_content_length",
            httpx.Request(
                "POST",
                "https://example.com/",
                content=b"hi",
                headers={"Content-Length": "-1"},
            ),
        ),
        (
            "cl_and_te_smuggling",
            httpx.Request(
                "POST",
                "https://example.com/",
                content=b"hello",
                headers={"Transfer-Encoding": "chunked", "Content-Length": "5"},
            ),
        ),
    ]
    missing_host_stream: httpx.SyncByteStream | httpx.AsyncByteStream = (
        _TrackingAsyncStream() if async_stream else _TrackingSyncStream()
    )
    cases.append(
        (
            "missing_host",
            httpx.Request("GET", "https://example.com/", stream=missing_host_stream),
        )
    )
    return cases


@pytest.mark.parametrize(
    ("http1", "http2", "alpn"),
    [(False, True, "h2"), (True, False, "http/1.1")],
)
def test_pr43a_sync_outbound_validation_blocks_before_connect(
    http1: bool, http2: bool, alpn: str
) -> None:
    for case_name, req in _build_invalid_requests(async_stream=False):
        transport = httpx.HTTPTransport(http1=http1, http2=http2, trust_env=False)
        backend = _RecordingSyncBackend(alpn=alpn)
        transport._pool._network_backend = backend
        with pytest.raises(httpx.LocalProtocolError):
            transport.handle_request(req)
        assert backend.streams == [], f"{case_name} opened socket before validation!"
        if isinstance(req.stream, _TrackingSyncStream):
            assert req.stream.closed is True


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("http1", "http2", "alpn"),
    [(False, True, "h2"), (True, False, "http/1.1")],
)
async def test_pr43a_async_outbound_validation_blocks_before_connect(
    http1: bool, http2: bool, alpn: str
) -> None:
    for case_name, req in _build_invalid_requests(async_stream=True):
        transport = httpx.AsyncHTTPTransport(http1=http1, http2=http2, trust_env=False)
        backend = _RecordingAsyncBackend(alpn=alpn)
        transport._pool._network_backend = backend
        with pytest.raises(httpx.LocalProtocolError):
            await transport.handle_async_request(req)
        assert backend.streams == [], f"{case_name} opened socket before validation!"
        if isinstance(req.stream, _TrackingAsyncStream):
            assert req.stream.closed is True


def test_pr43a_valid_outbound_headers_and_methods_pass_validation() -> None:
    from httpx._transports.default import _validate_outbound_http_request

    # Standard method, custom token method, obs-text UTF-8, HTAB, identical dup CL,
    # empty header value, str target, IPv6 host with port, and empty Host (UDS)
    _validate_outbound_http_request(
        "M-SEARCH",
        b"/search?q=1",
        [
            (b"Host", b"[::1]:8443"),
            (b"X-Utf8", "café\tvalue".encode()),
            (b"X-Empty", b""),
            (b"Content-Length", b"2"),
            (b"Content-Length", b"2"),
        ],
    )
    _validate_outbound_http_request(
        "OPTIONS",
        "*",
        [
            (b"Host", b""),
            (b"Accept", b""),
            (b"Accept", b"application/json"),
            (b"Date", b"Tue, 01 Dec 2026 00:00:00 GMT"),
            (b"Transfer-Encoding", b"chunked"),
        ],
    )
    _validate_outbound_http_request(
        "GET",
        b"/",
        [(b"HOST", b"example.com")],
    )
