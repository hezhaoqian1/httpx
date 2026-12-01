from __future__ import annotations

import socket
import typing

import anyio
import pytest

import httpx
from httpx._transports._asyncio_backend import _AsyncIONetworkBackend
from httpx._transports.default import (
    _ASCII_SNI_HOSTNAME_MATCH,
    _normalize_request_extensions,
)

_INVALID_SNI_CASES: tuple[typing.Any, ...] = (
    ".example.com",
    ".",
    "foo..bar.com",
    "a" * 64 + ".com",
    ("a" * 50 + ".") * 5 + "b",  # 256 encoded ASCII bytes (> 255)
    ("ü" * 10 + ".") * 15 + "de",  # 167 chars -> 257 IDNA bytes (> 255)
    "a\x00b.com",
    b"a\x00b.com",
    b".example.com",
    12345,
)


def _assert_sync_rejects_invalid_sni(url: str) -> None:
    with httpx.Client(verify=False, trust_env=False, timeout=0.2) as client:
        for bad_sni in _INVALID_SNI_CASES:
            with pytest.raises(httpx.ConnectError, match="Invalid sni_hostname"):
                client.get(url, extensions={"sni_hostname": bad_sni})


async def _assert_async_rejects_invalid_sni(
    url: str, *, network_backend: typing.Any = None
) -> None:
    transport = httpx.AsyncHTTPTransport(
        verify=False,
        trust_env=False,
        network_backend=network_backend,
    )
    async with httpx.AsyncClient(transport=transport, timeout=0.2) as client:
        for bad_sni in _INVALID_SNI_CASES:
            with pytest.raises(httpx.ConnectError, match="Invalid sni_hostname"):
                await client.get(url, extensions={"sni_hostname": bad_sni})


def test_pr41b_four_way_invalid_sni_hostname_raises_connect_error_upfront() -> None:
    # Listening socket that never responds to TLS: any backend that fails to
    # reject invalid sni_hostname upfront will stall into ConnectTimeout instead
    # of raising ConnectError immediately.
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.listen(16)
    url = f"https://127.0.0.1:{port}/"
    try:
        # 1. Sync HTTPTransport
        _assert_sync_rejects_invalid_sni(url)

        # 2. Async default (AnyIOBackend under asyncio)
        anyio.run(_assert_async_rejects_invalid_sni, url, backend="asyncio")

        # 3. Async opt-in (_AsyncIONetworkBackend under asyncio)
        async def _run_opt_in() -> None:
            await _assert_async_rejects_invalid_sni(
                url, network_backend=_AsyncIONetworkBackend()
            )

        anyio.run(_run_opt_in, backend="asyncio")

        # 4. Async Trio (TrioBackend under trio)
        anyio.run(_assert_async_rejects_invalid_sni, url, backend="trio")
    finally:
        sock.close()


def test_pr41b_normalize_request_extensions_sni_hostname_contracts() -> None:
    # 1. None and empty string/bytes pass through cleanly (httpcore falls back to host)
    ext_none: dict[str, typing.Any] = {"sni_hostname": None}
    assert _normalize_request_extensions(ext_none, clamp_negative=False) is ext_none

    ext_empty_str: dict[str, typing.Any] = {"sni_hostname": ""}
    assert (
        _normalize_request_extensions(ext_empty_str, clamp_negative=False)
        is ext_empty_str
    )

    ext_empty_bytes: dict[str, typing.Any] = {"sni_hostname": b""}
    norm_empty = _normalize_request_extensions(ext_empty_bytes, clamp_negative=False)
    assert norm_empty == {"sni_hostname": ""}
    assert ext_empty_bytes["sni_hostname"] == b""

    # 2. Valid hostnames, IPv4, IPv6, trailing-dot, 255-byte boundary, and Unicode IDNA
    for valid_sni in (
        "127.0.0.1",
        "::1",
        "[::1]",
        "2001:db8::1",
        "example.com",
        "example.com.",
        "münchen.de",
        ("a" * 50 + ".") * 4 + "b" * 51,  # exactly 255 bytes
    ):
        ext: dict[str, typing.Any] = {"sni_hostname": valid_sni}
        assert _normalize_request_extensions(ext, clamp_negative=True) is ext

    # 3. Invalid SNI inputs raise ConnectError without mutating caller dict
    for bad_sni in _INVALID_SNI_CASES:
        orig: dict[str, typing.Any] = {"sni_hostname": bad_sni}
        with pytest.raises(httpx.ConnectError, match="Invalid sni_hostname"):
            _normalize_request_extensions(orig, clamp_negative=False)
        assert orig["sni_hostname"] == bad_sni


def test_pr41b_ascii_sni_fast_path_skips_idna_and_preserves_edges() -> None:
    encode_calls: list[str] = []

    class _TrackingStr(str):
        def encode(self, encoding: str = "utf-8", errors: str = "strict") -> bytes:
            encode_calls.append(encoding)
            return super().encode(encoding, errors)

    # 1. Valid ASCII hostnames (including trailing dot, 63-byte label, 255-byte total)
    # skip decoded_sni.encode("idna") completely
    for ascii_sni in (
        "example.com",
        "api-1.v2.example.com.",
        "127.0.0.1",
        "a" * 63 + ".com",
        ("a" * 50 + ".") * 4 + "b" * 51,  # 255 bytes
    ):
        ext: dict[str, typing.Any] = {"sni_hostname": _TrackingStr(ascii_sni)}
        assert _normalize_request_extensions(ext, clamp_negative=True) is ext
    assert encode_calls == []

    # 2. Trailing newline must NOT match the ASCII fast path (\Z vs $) and is rejected
    assert _ASCII_SNI_HOSTNAME_MATCH("example.com\n") is None
    ext_nl: dict[str, typing.Any] = {"sni_hostname": _TrackingStr("example.com\n")}
    with pytest.raises(httpx.ConnectError, match="Invalid sni_hostname"):
        _normalize_request_extensions(ext_nl, clamp_negative=True)
    assert "idna" in encode_calls

    # 3. Non-ASCII IDN and invalid ASCII fall through to full IDNA validation
    encode_calls.clear()
    ext_idn: dict[str, typing.Any] = {"sni_hostname": _TrackingStr("münchen.de")}
    assert _normalize_request_extensions(ext_idn, clamp_negative=True) is ext_idn
    assert "idna" in encode_calls

    encode_calls.clear()
    with pytest.raises(httpx.ConnectError, match="Invalid sni_hostname"):
        _normalize_request_extensions(
            {"sni_hostname": _TrackingStr("a" * 64 + ".com")}, clamp_negative=True
        )
    assert "idna" in encode_calls

    encode_calls.clear()
    with pytest.raises(httpx.ConnectError, match="Invalid sni_hostname"):
        _normalize_request_extensions(
            {"sni_hostname": _TrackingStr(("a" * 50 + ".") * 5 + "b")},
            clamp_negative=True,
        )
    assert "idna" in encode_calls
