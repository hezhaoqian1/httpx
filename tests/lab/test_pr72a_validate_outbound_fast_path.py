from __future__ import annotations

import pytest

import httpx
from httpx._config import _HTTP_TOKEN_BYTES, _VALID_HEADER_VALUE_BYTES
from httpx._transports.default import (
    _SAFE_HEADER_ALLOWED_VALUES,
    _validate_outbound_http_request,
)


def test_pr72a_safe_header_allowed_values_invariants() -> None:
    forbidden = {
        b"host",
        b"content-length",
        b"transfer-encoding",
        b"proxy-authorization",
    }
    for name, allowed in _SAFE_HEADER_ALLOWED_VALUES.items():
        assert type(name) is bytes
        assert name and not name.translate(None, _HTTP_TOKEN_BYTES)
        assert name.lower() not in forbidden
        for val in allowed:
            assert type(val) is bytes
            assert val and val[0] > 0x20 and val[-1] > 0x20
            assert not val.translate(None, _VALID_HEADER_VALUE_BYTES)


def test_pr72a_bytes_subclass_spoofing_cannot_bypass_fast_path() -> None:
    class _SpoofedValue(bytes):
        def __hash__(self) -> int:
            return hash(b"*/*")  # pragma: no cover

        def __eq__(self, other: object) -> bool:
            if other == b"*/*":  # pragma: no cover
                return True  # pragma: no cover
            return super().__eq__(other)  # pragma: no cover

        def __bytes__(self) -> bytes:
            return b"*/*"  # pragma: no cover

    class _SpoofedAcceptName(bytes):
        def __hash__(self) -> int:
            return hash(b"Accept")  # pragma: no cover

        def __eq__(self, other: object) -> bool:
            if other == b"Accept":  # pragma: no cover
                return True  # pragma: no cover
            return super().__eq__(other)  # pragma: no cover

        def __bytes__(self) -> bytes:
            return b"Accept"  # pragma: no cover

    class _SpoofedCLName(bytes):
        def __eq__(self, other: object) -> bool:
            if other == b"Content-Length":  # pragma: no cover
                return True  # pragma: no cover
            return super().__eq__(other)  # pragma: no cover

    class _SpoofedCLVal(bytes):
        def isdigit(self) -> bool:
            return True  # pragma: no cover

    class _SpoofedTranslate(bytes):
        def translate(self, table: object, delete: object = b"") -> bytes:
            return b""  # pragma: no cover

    class _SpoofedTarget(bytes):
        def __bytes__(self) -> bytes:
            return b"/ok"  # pragma: no cover

    spoofed_val = _SpoofedValue(b"bad\r\nX-Injected: 1")
    with pytest.raises(httpx.LocalProtocolError, match="Invalid HTTP header value"):
        _validate_outbound_http_request(
            "GET",
            b"/",
            [(b"Host", b"example.com"), (b"Accept", spoofed_val)],
        )

    # Spoofed header name mimicking b"Accept" with CRLF or Transfer-Encoding.
    with pytest.raises(httpx.LocalProtocolError, match="Invalid HTTP header name"):
        _validate_outbound_http_request(
            "GET",
            b"/",
            [(b"Host", b"example.com"), (_SpoofedAcceptName(b"Bad\r\nHdr"), b"*/*")],
        )
    with pytest.raises(
        httpx.LocalProtocolError,
        match="Cannot send both Content-Length and Transfer-Encoding headers.",
    ):
        _validate_outbound_http_request(
            "POST",
            b"/",
            [
                (b"Host", b"example.com"),
                (b"Content-Length", b"5"),
                (_SpoofedAcceptName(b"Transfer-Encoding"), b"chunked"),
            ],
        )

    # Spoofed Content-Length name & value subclass overrides.
    with pytest.raises(httpx.LocalProtocolError, match="Invalid HTTP header name"):
        _validate_outbound_http_request(
            "POST",
            b"/",
            [(b"Host", b"example.com"), (_SpoofedCLName(b"Bad\r\nHdr"), b"5")],
        )
    with pytest.raises(httpx.LocalProtocolError, match="Invalid Content-Length header"):
        _validate_outbound_http_request(
            "POST",
            b"/",
            [
                (b"Host", b"example.com"),
                (b"Content-Length", _SpoofedCLVal(b"5\r\nX-Injected: 1")),
            ],
        )

    # Spoofed .translate() returning b"" on single extra header name/value.
    with pytest.raises(httpx.LocalProtocolError, match="Invalid HTTP header name"):
        _validate_outbound_http_request(
            "GET",
            b"/",
            [(b"Host", b"example.com"), (_SpoofedTranslate(b"Bad Name"), b"ok")],
        )
    with pytest.raises(httpx.LocalProtocolError, match="Invalid HTTP header value"):
        _validate_outbound_http_request(
            "GET",
            b"/",
            [(b"Host", b"example.com"), (b"X-One", _SpoofedTranslate(b"a\r\nb"))],
        )

    assert (
        _validate_outbound_http_request(
            "GET",
            _SpoofedTarget(b"/ok"),
            [(b"Host", b"example.com"), (b"Accept", b"*/*")],
        )
        is False
    )
    with pytest.raises(httpx.LocalProtocolError, match="Invalid HTTP request target"):
        _validate_outbound_http_request(
            "GET",
            _SpoofedTarget(b"/bad\r\n"),
            [(b"Host", b"example.com")],
        )


@pytest.mark.parametrize("cl_name", [b"Content-Length", b"content-length"])
def test_pr72a_content_length_fast_path_parity(cl_name: bytes) -> None:
    # Valid single & duplicate identical Content-Length.
    assert (
        _validate_outbound_http_request(
            "POST",
            b"/upload",
            [
                (b"Host", b"example.com"),
                (cl_name, b"42"),
                (cl_name, b"42"),
                (b"Content-Type", b"application/json"),
            ],
        )
        is False
    )

    # Conflicting Content-Length.
    with pytest.raises(
        httpx.LocalProtocolError, match="Conflicting Content-Length headers."
    ):
        _validate_outbound_http_request(
            "POST",
            b"/upload",
            [(b"Host", b"example.com"), (cl_name, b"42"), (cl_name, b"43")],
        )

    # Leading/trailing whitespace or CTL preserves exact header-value message.
    for bad_ws in (b" 5", b"5 ", b"5\r\n", b"\x005"):
        with pytest.raises(
            httpx.LocalProtocolError,
            match=f"Invalid HTTP header value for {cl_name!r}",
        ):
            _validate_outbound_http_request(
                "POST",
                b"/upload",
                [(b"Host", b"example.com"), (cl_name, bad_ws)],
            )

    # Empty, non-digit, embedded CR, or non-ASCII superscript digit.
    for bad_cl in (b"", b"abc", b"5\r6", b"-1", b"\xb2"):
        with pytest.raises(
            httpx.LocalProtocolError, match="Invalid Content-Length header"
        ):
            _validate_outbound_http_request(
                "POST",
                b"/upload",
                [(b"Host", b"example.com"), (cl_name, bad_cl)],
            )

    # Combined with Transfer-Encoding is still rejected.
    with pytest.raises(
        httpx.LocalProtocolError,
        match="Cannot send both Content-Length and Transfer-Encoding headers.",
    ):
        _validate_outbound_http_request(
            "POST",
            b"/upload",
            [
                (b"Host", b"example.com"),
                (cl_name, b"5"),
                (b"Transfer-Encoding", b"chunked"),
            ],
        )


def test_pr72a_lazy_single_and_multi_custom_header_validation() -> None:
    # Single safe-name non-cached value (values len == 1).
    assert (
        _validate_outbound_http_request(
            "GET",
            b"/",
            [(b"Host", b"example.com"), (b"Authorization", b"Bearer tok")],
        )
        is False
    )
    with pytest.raises(httpx.LocalProtocolError, match="Invalid HTTP header value"):
        _validate_outbound_http_request(
            "GET",
            b"/",
            [(b"Host", b"example.com"), (b"Authorization", b"Bearer bad\r\ntok")],
        )

    # Single & multi extra custom headers (extra_names len == 1 and len > 1).
    assert (
        _validate_outbound_http_request(
            "GET",
            b"/",
            [(b"Host", b"example.com"), (b"X-One", b"v1")],
        )
        is False
    )
    assert (
        _validate_outbound_http_request(
            "GET",
            b"/",
            [
                (b"Host", b"example.com"),
                (b"X-One", b"v1"),
                (b"X-Two", b"v2"),
                (b"Authorization", b"Bearer tok"),
                (b"Accept", b"application/xml"),
            ],
        )
        is False
    )
    with pytest.raises(httpx.LocalProtocolError, match="Invalid HTTP header name"):
        _validate_outbound_http_request(
            "GET",
            b"/",
            [(b"Host", b"example.com"), (b"Bad Name", b"v1")],
        )
    with pytest.raises(httpx.LocalProtocolError, match="Invalid HTTP header value"):
        _validate_outbound_http_request(
            "GET",
            b"/",
            [(b"Host", b"example.com"), (b"X-One", b"ok"), (b"X-Two", b"a\x00b")],
        )
    with pytest.raises(httpx.LocalProtocolError, match="Invalid HTTP header value"):
        _validate_outbound_http_request(
            "GET",
            b"/",
            [(b"Host", b"example.com"), (b"Accept", b" bad")],
        )

    # Empty safe-name value (value == b"") skips append cleanly.
    assert (
        _validate_outbound_http_request(
            "GET",
            b"/",
            [(b"Host", b"example.com"), (b"Accept", b"")],
        )
        is False
    )


@pytest.mark.anyio
async def test_pr72a_sync_async_transport_validation_parity() -> None:
    req = httpx.Request(
        "POST",
        "http://example.com/upload",
        headers=[("Content-Length", "5"), ("Content-Length", "6")],
    )
    with httpx.HTTPTransport() as st:
        with pytest.raises(
            httpx.LocalProtocolError, match="Conflicting Content-Length"
        ):
            st.handle_request(req)
    async with httpx.AsyncHTTPTransport() as at:
        with pytest.raises(
            httpx.LocalProtocolError, match="Conflicting Content-Length"
        ):
            await at.handle_async_request(req)
