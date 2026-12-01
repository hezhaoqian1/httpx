from __future__ import annotations

import socket
import threading
import typing
from types import MappingProxyType

import pytest

import httpx
from httpx._transports.default import (
    _normalize_request_extensions,
    _normalize_timeout_extension,
)


def _start_http_200_server() -> tuple[
    socket.socket, int, threading.Event, threading.Thread
]:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(16)
    port = srv.getsockname()[1]
    stop = threading.Event()
    srv.settimeout(0.1)

    def serve() -> None:
        while not stop.is_set():
            try:
                conn, _ = srv.accept()
            except OSError:
                continue
            try:
                conn.settimeout(1.0)
                conn.recv(4096)
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n"
                    b"Connection: close\r\n\r\nok"
                )
            except OSError:  # pragma: no cover
                pass
            finally:
                conn.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    return srv, port, stop, thread


@pytest.mark.anyio
async def test_pr55a_timeout_extension_none_and_non_mapping_sync_and_async() -> None:
    # 1. Unit tests on _normalize_timeout_extension
    ext_none: dict[str, typing.Any] = {"timeout": None, "extra": 1}
    norm_none = _normalize_timeout_extension(ext_none, clamp_negative=False)
    assert norm_none == {"extra": 1}
    assert ext_none == {"timeout": None, "extra": 1}  # caller dict not mutated

    ext_proxy: dict[str, typing.Any] = {"timeout": MappingProxyType({"read": 2.0})}
    assert _normalize_timeout_extension(ext_proxy, clamp_negative=True) is ext_proxy

    bad_timeouts: list[typing.Any] = [5.0, 5, "bad", True, [1.0], (1.0,)]
    for bad_to in bad_timeouts:
        with pytest.raises(TypeError, match="Invalid 'timeout' extension"):
            _normalize_timeout_extension({"timeout": bad_to}, clamp_negative=False)

    # 2. Live Sync & Async loopback proof: extensions={"timeout": None} succeeds 200 OK
    #    and non-Mapping extensions["timeout"] fails eagerly with TypeError
    srv, port, stop, thread = _start_http_200_server()
    url = f"http://127.0.0.1:{port}/"
    bad_wire_timeouts: list[typing.Any] = [5.0, "bad", [1.0]]
    try:
        with httpx.Client(trust_env=False) as client:
            resp = client.get(url, extensions={"timeout": None})
            assert resp.status_code == 200
            assert resp.content == b"ok"
            for bad_to in bad_wire_timeouts:
                with pytest.raises(TypeError, match="Invalid 'timeout' extension"):
                    client.get(url, extensions={"timeout": bad_to})

        async with httpx.AsyncClient(trust_env=False) as aclient:
            aresp = await aclient.get(url, extensions={"timeout": None})
            assert aresp.status_code == 200
            assert aresp.content == b"ok"
            for bad_to in bad_wire_timeouts:
                with pytest.raises(TypeError, match="Invalid 'timeout' extension"):
                    await aclient.get(url, extensions={"timeout": bad_to})
    finally:
        stop.set()
        srv.close()
        thread.join(timeout=2.0)


@pytest.mark.anyio
async def test_pr55a_sni_hostname_rejects_control_delimiters_and_bad_ipv6() -> None:
    bad_snis = [
        "a\r\nb",
        "example.com\n",
        "evil.com/path",
        "bad host",
        "a\x01b",
        "a\x7fb",
        "evil.com?x=1",
        "evil.com#frag",
        "user@evil.com",
        "evil.com\\path",
        "example.com:443",
        "[::1",
        "[not-ipv6]",
        "[::1%eth0]",
        ":::",
        "fe80::1%eth0",
        "fe80::1%a\r\nb",
        ".",
        b"a\r\nb",
        b"evil.com/path",
    ]
    for bad in bad_snis:
        orig: dict[str, typing.Any] = {"sni_hostname": bad}
        with pytest.raises(httpx.ConnectError, match="Invalid sni_hostname"):
            _normalize_request_extensions(orig, clamp_negative=False)
        assert orig["sni_hostname"] == bad

    # Valid ASCII, IDN, empty, None, and plain/bracketed IPv6 literals still succeed
    for good in (
        None,
        "",
        b"",
        "example.com",
        "127.0.0.1",
        "münchen.de",
        "例子.测试",
        "::1",
        "[::1]",
        "2001:db8::1",
    ):
        ext: dict[str, typing.Any] = {"sni_hostname": good}
        res = _normalize_request_extensions(ext, clamp_negative=False)
        assert "sni_hostname" in res

    # End-to-end Sync & Async transport rejects malformed sni_hostname BEFORE connecting
    with httpx.Client(trust_env=False) as client:
        for bad_wire in ("a\r\nb", "evil.com/path", "fe80::1%eth0"):
            with pytest.raises(httpx.ConnectError, match="Invalid sni_hostname"):
                client.get(
                    "https://127.0.0.1:1/", extensions={"sni_hostname": bad_wire}
                )

    async with httpx.AsyncClient(trust_env=False) as aclient:
        for bad_wire in ("a\r\nb", "evil.com/path", "fe80::1%eth0"):
            with pytest.raises(httpx.ConnectError, match="Invalid sni_hostname"):
                await aclient.get(
                    "https://127.0.0.1:1/", extensions={"sni_hostname": bad_wire}
                )
