from __future__ import annotations

import asyncio
import contextlib
import gc
import http.cookiejar
import inspect
import io
import os
import pathlib
import select
import socket
import socketserver
import sys
import threading
import typing
import urllib.request
import warnings

import anyio
import click.testing
import httpcore
import pytest

import httpx
import httpx._api
import httpx._main
from httpx._content import AsyncIteratorByteStream, IteratorByteStream
from httpx._models import _aclosing_iter
from httpx._transports._asyncio_backend import (
    _READ_HIGH_WATER,
    _READ_LOW_WATER,
    _AsyncIONetworkBackend,
    _AsyncIOProtocol,
    _AsyncIOStream,
    _AutoAsyncNetworkBackend,
    _await_with_timeout,
    _socket_is_readable,
)
from httpx._utils import URLPattern, get_environment_proxies, peek_filelike_length

if typing.TYPE_CHECKING:  # pragma: no cover
    from _typeshed.wsgi import StartResponse, WSGIEnvironment

_ASGIMessage = typing.MutableMapping[str, typing.Any]
_ASGIReceive = typing.Callable[[], typing.Awaitable[_ASGIMessage]]
_ASGISend = typing.Callable[[_ASGIMessage], typing.Awaitable[None]]

# ---------------------------------------------------------------------------
# Shared Helpers & Minimal Local Loopback HTTP/1.1 Server
# ---------------------------------------------------------------------------


def _parse_cookie_header(header_value: str | None) -> dict[str, str]:
    if header_value is None:
        return {}
    pairs: dict[str, str] = {}
    for item in header_value.split(";"):
        name, _, value = item.strip().partition("=")
        pairs[name] = value
    return pairs


_LoopbackHandlerFn = typing.Callable[
    [str, dict[str, str]], tuple[int, list[tuple[str, str]], bytes]
]


class _LoopbackRequestHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        server = self.server
        assert isinstance(server, _LoopbackHttpServer)
        sock = self.request
        assert isinstance(sock, socket.socket)
        server.on_open()
        try:
            with contextlib.suppress(OSError):
                sock.settimeout(2.0)
                buf = b""
                while b"\r\n\r\n" not in buf:
                    chunk = sock.recv(4096)
                    assert chunk
                    buf += chunk
                head_text = buf.split(b"\r\n\r\n", 1)[0].decode("latin-1")
                lines = head_text.split("\r\n")
                _method, path, _version = lines[0].split(" ", 2)
                headers = {
                    key.strip().lower(): val.strip()
                    for key, _sep, val in (line.partition(":") for line in lines[1:])
                }
                status, extra_headers, body = server.handler_fn(path, headers)
                header_lines = [
                    f"HTTP/1.1 {status} OK",
                    f"Content-Length: {len(body)}",
                    "Connection: close",
                    *(f"{k}: {v}" for k, v in extra_headers),
                ]
                raw = ("\r\n".join(header_lines) + "\r\n\r\n").encode("latin-1") + body
                sock.sendall(raw)
        finally:
            server.on_close()


class _LoopbackHttpServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        host: str,
        address_family: socket.AddressFamily,
        handler_fn: _LoopbackHandlerFn,
    ) -> None:
        self._cond = threading.Condition()
        self._active = 0
        self.accepted_count = 0
        self.handler_fn = handler_fn
        self.address_family = address_family
        super().__init__((host, 0), _LoopbackRequestHandler)
        self.port: int = int(self.server_address[1])
        self._thread = threading.Thread(
            target=self.serve_forever,
            kwargs={"poll_interval": 0.01},
            name="httpx-lab-pr14-loopback",
            daemon=True,
        )

    def on_open(self) -> None:
        with self._cond:
            self._active += 1
            self.accepted_count += 1

    def on_close(self) -> None:
        with self._cond:
            self._active -= 1
            self._cond.notify_all()

    def wait_zero_sockets(self, timeout: float = 2.0) -> bool:
        with self._cond:
            return self._cond.wait_for(lambda: self._active == 0, timeout=timeout)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self.wait_zero_sockets(timeout=2.0)
        self.shutdown()
        self.server_close()
        self._thread.join(timeout=5.0)


@contextlib.contextmanager
def _run_loopback_server(
    handler_fn: _LoopbackHandlerFn,
    *,
    host: str = "127.0.0.1",
    address_family: socket.AddressFamily = socket.AF_INET,
) -> typing.Iterator[_LoopbackHttpServer]:
    srv = _LoopbackHttpServer(host, address_family, handler_fn)
    srv.start()
    try:
        yield srv
    finally:
        srv.stop()


def _preferred_localhost_bind() -> tuple[socket.AddressFamily, str]:
    info = socket.getaddrinfo("localhost", 0, type=socket.SOCK_STREAM)[0]
    return socket.AddressFamily(info[0]), str(info[4][0])


@contextlib.contextmanager
def _pipe_reader(payload: bytes) -> typing.Iterator[typing.BinaryIO]:
    r_fd, w_fd = os.pipe()
    with os.fdopen(w_fd, "wb") as writer:
        writer.write(payload)
    with os.fdopen(r_fd, "rb") as reader:
        yield reader


# ---------------------------------------------------------------------------
# 1. Cookie Cross-Origin Isolation, Prefixes, Policy & Userinfo Scrubbing
#    (F-01, N-01, N-02, F-04, F-05)
# ---------------------------------------------------------------------------


def _make_f01_host_isolation_handler(
    seen: list[httpx.Request],
) -> typing.Callable[[httpx.Request], httpx.Response]:
    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.host == "example.com" and request.url.path == "/":
            return httpx.Response(
                200,
                headers=[
                    ("Set-Cookie", "sid=SECRET; Path=/"),
                    ("Set-Cookie", "shared=PUBLIC; Domain=example.com; Path=/"),
                ],
                text="set",
            )
        if request.url.host == "example.com" and request.url.path == "/redir":
            return httpx.Response(
                302,
                headers=[
                    ("Set-Cookie", "redir_sid=TOPSECRET; Path=/"),
                    ("Location", "https://sub.example.com/landing"),
                ],
            )
        return httpx.Response(200, text="ok")

    return _handler


def _assert_f01_host_isolation_outcome(seen: list[httpx.Request]) -> None:
    by_url = {
        str(req.url): _parse_cookie_header(req.headers.get("cookie")) for req in seen
    }
    assert by_url["https://example.com/ok"] == {"sid": "SECRET", "shared": "PUBLIC"}
    assert by_url["https://sub.example.com/"] == {"shared": "PUBLIC"}
    assert "sid" not in by_url["https://sub.example.com/"]
    assert by_url["https://evil-example.com/"] == {}
    assert by_url["https://sub.example.com/landing"] == {"shared": "PUBLIC"}
    assert "redir_sid" not in by_url["https://sub.example.com/landing"]


def test_pr14_f01_sync_host_only_and_domain_cookie_isolation() -> None:
    seen: list[httpx.Request] = []
    with httpx.Client(
        transport=httpx.MockTransport(_make_f01_host_isolation_handler(seen)),
        follow_redirects=True,
        trust_env=False,
    ) as client:
        assert client.get("https://example.com/").status_code == 200
        assert client.get("https://example.com/ok").status_code == 200
        assert client.get("https://sub.example.com/").status_code == 200
        assert client.get("https://evil-example.com/").status_code == 200
        assert client.get("https://example.com/redir").status_code == 200
    _assert_f01_host_isolation_outcome(seen)


@pytest.mark.anyio
async def test_pr14_f01_async_host_only_and_domain_cookie_isolation() -> None:
    seen: list[httpx.Request] = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_make_f01_host_isolation_handler(seen)),
        follow_redirects=True,
        trust_env=False,
    ) as client:
        assert (await client.get("https://example.com/")).status_code == 200
        assert (await client.get("https://example.com/ok")).status_code == 200
        assert (await client.get("https://sub.example.com/")).status_code == 200
        assert (await client.get("https://evil-example.com/")).status_code == 200
        assert (await client.get("https://example.com/redir")).status_code == 200
    _assert_f01_host_isolation_outcome(seen)


def _make_f01_ip_literal_handler(
    seen: list[httpx.Request],
) -> typing.Callable[[httpx.Request], httpx.Response]:
    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.host == "1.2.3.4" and request.url.path == "/set-host":
            return httpx.Response(200, headers=[("Set-Cookie", "s=1; Path=/")])
        if request.url.host == "1.2.3.4" and request.url.path == "/set-bad-domain":
            return httpx.Response(
                200, headers=[("Set-Cookie", "s=2; Domain=2.3.4; Path=/")]
            )
        if request.url.host == "::1" and request.url.path == "/set-v6":
            return httpx.Response(200, headers=[("Set-Cookie", "v6=ok; Path=/")])
        return httpx.Response(200, text="ok")

    return _handler


def _assert_f01_ip_literal_outcome(
    seen: list[httpx.Request], cookies: httpx.Cookies
) -> None:
    by_url = {
        str(req.url): _parse_cookie_header(req.headers.get("cookie")) for req in seen
    }
    assert by_url["http://1.2.3.4/check"] == {"s": "1"}
    assert by_url["http://evil.1.2.3.4/"] == {}
    assert by_url["http://evil.2.3.4/"] == {}
    assert by_url["http://1.2.3.4/after-bad"] == {"s": "1"}
    assert by_url["http://[::1]/check"] == {"v6": "ok"}
    assert by_url["http://[0:0:0:0:0:0:0:1]/check"] == {"v6": "ok"}
    assert by_url["http://[::2]/check"] == {}
    assert all(cookie.domain not in ("2.3.4", ".2.3.4") for cookie in cookies.jar)


def test_pr14_f01_sync_ipv4_and_ipv6_literal_cookie_isolation() -> None:
    seen: list[httpx.Request] = []
    with httpx.Client(
        transport=httpx.MockTransport(_make_f01_ip_literal_handler(seen)),
        trust_env=False,
    ) as client:
        client.get("http://1.2.3.4/set-host")
        client.get("http://1.2.3.4/check")
        client.get("http://evil.1.2.3.4/")
        client.get("http://1.2.3.4/set-bad-domain")
        client.get("http://evil.2.3.4/")
        client.get("http://1.2.3.4/after-bad")
        client.get("http://[::1]/set-v6")
        client.get("http://[::1]/check")
        client.get("http://[0:0:0:0:0:0:0:1]/check")
        client.get("http://[::2]/check")
        _assert_f01_ip_literal_outcome(seen, client.cookies)


@pytest.mark.anyio
async def test_pr14_f01_async_ipv4_and_ipv6_literal_cookie_isolation() -> None:
    seen: list[httpx.Request] = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_make_f01_ip_literal_handler(seen)),
        trust_env=False,
    ) as client:
        await client.get("http://1.2.3.4/set-host")
        await client.get("http://1.2.3.4/check")
        await client.get("http://evil.1.2.3.4/")
        await client.get("http://1.2.3.4/set-bad-domain")
        await client.get("http://evil.2.3.4/")
        await client.get("http://1.2.3.4/after-bad")
        await client.get("http://[::1]/set-v6")
        await client.get("http://[::1]/check")
        await client.get("http://[0:0:0:0:0:0:0:1]/check")
        await client.get("http://[::2]/check")
        _assert_f01_ip_literal_outcome(seen, client.cookies)


def _make_n02_prefix_handler(
    seen: list[httpx.Request],
) -> typing.Callable[[httpx.Request], httpx.Response]:
    responses: dict[str, list[tuple[str, str]]] = {
        "/bad-host-domain": [
            ("Set-Cookie", "__Host-x=1; Domain=example.com; Path=/"),
            ("Set-Cookie", "__Host-d=1; Domain=example.com; Path=/; Secure"),
        ],
        "/bad-host-path": [("Set-Cookie", "__Host-x=1; Path=/sub; Secure")],
        "/bad-host-no-secure": [("Set-Cookie", "__Host-x=1; Path=/")],
        "/bad-host-http": [("Set-Cookie", "__Host-x=1; Path=/; Secure")],
        "/bad-secure-no-flag": [("Set-Cookie", "__Secure-y=1; Path=/")],
        "/bad-secure-http": [("Set-Cookie", "__Secure-y=1; Secure; Path=/")],
        "/good-prefixes": [
            ("Set-Cookie", "__Host-x=1; Path=/; Secure"),
            ("Set-Cookie", "__Secure-y=1; Secure; Path=/"),
            ("Set-Cookie", "__Secure-dom=1; Domain=example.com; Secure; Path=/"),
        ],
    }

    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        hdrs = responses.get(request.url.path, [])
        return httpx.Response(200, headers=hdrs, text="ok")

    return _handler


def _assert_n02_prefix_outcome(
    seen: list[httpx.Request], rejected_jar_len: int
) -> None:
    assert rejected_jar_len == 0
    by_url = {
        str(req.url): _parse_cookie_header(req.headers.get("cookie")) for req in seen
    }
    assert by_url["https://example.com/verify"] == {
        "__Host-x": "1",
        "__Secure-y": "1",
        "__Secure-dom": "1",
    }
    assert by_url["https://sub.example.com/verify"] == {"__Secure-dom": "1"}
    assert "__Host-x" not in by_url["https://sub.example.com/verify"]
    assert "__Secure-y" not in by_url["https://sub.example.com/verify"]
    assert by_url["http://example.com/verify"] == {}


def test_pr14_n02_sync_rfc6265bis_host_and_secure_cookie_prefixes() -> None:
    seen: list[httpx.Request] = []
    with httpx.Client(
        transport=httpx.MockTransport(_make_n02_prefix_handler(seen)),
        trust_env=False,
    ) as client:
        client.get("https://example.com/bad-host-domain")
        client.get("https://example.com/bad-host-path")
        client.get("https://example.com/bad-host-no-secure")
        client.get("http://example.com/bad-host-http")
        client.get("https://example.com/bad-secure-no-flag")
        client.get("http://example.com/bad-secure-http")
        rejected_jar_len = len(client.cookies)

        client.get("https://example.com/good-prefixes")
        client.get("https://example.com/verify")
        client.get("https://sub.example.com/verify")
        client.get("http://example.com/verify")
    _assert_n02_prefix_outcome(seen, rejected_jar_len)


@pytest.mark.anyio
async def test_pr14_n02_async_rfc6265bis_host_and_secure_cookie_prefixes() -> None:
    seen: list[httpx.Request] = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_make_n02_prefix_handler(seen)),
        trust_env=False,
    ) as client:
        await client.get("https://example.com/bad-host-domain")
        await client.get("https://example.com/bad-host-path")
        await client.get("https://example.com/bad-host-no-secure")
        await client.get("http://example.com/bad-host-http")
        await client.get("https://example.com/bad-secure-no-flag")
        await client.get("http://example.com/bad-secure-http")
        rejected_jar_len = len(client.cookies)

        await client.get("https://example.com/good-prefixes")
        await client.get("https://example.com/verify")
        await client.get("https://sub.example.com/verify")
        await client.get("http://example.com/verify")
    _assert_n02_prefix_outcome(seen, rejected_jar_len)


class _StrictHostOnlyPolicy(http.cookiejar.DefaultCookiePolicy):
    def return_ok(
        self,
        cookie: http.cookiejar.Cookie,
        request: urllib.request.Request,
    ) -> bool:
        if (
            cookie.domain
            and not cookie.domain_specified
            and request.host != cookie.domain
        ):
            return False
        return super().return_ok(cookie, request)


def _make_n01_policy_handler(
    seen: list[httpx.Request],
) -> typing.Callable[[httpx.Request], httpx.Response]:
    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.host == "example.com" and request.url.path == "/login":
            return httpx.Response(200, headers=[("Set-Cookie", "secret=1; Path=/")])
        return httpx.Response(200, text="ok")

    return _handler


def test_pr14_n01_sync_cookiejar_policy_preserved_across_copy_and_merge() -> None:
    policy = _StrictHostOnlyPolicy()
    strict_jar = http.cookiejar.CookieJar(policy=policy)
    wrapped = httpx.Cookies(strict_jar)
    assert getattr(wrapped.jar, "_policy", None) is policy
    copied = httpx.Cookies(wrapped)
    assert getattr(copied.jar, "_policy", None) is policy

    seen: list[httpx.Request] = []
    with httpx.Client(
        cookies=httpx.Cookies(strict_jar),
        transport=httpx.MockTransport(_make_n01_policy_handler(seen)),
        trust_env=False,
    ) as client:
        assert getattr(client.cookies.jar, "_policy", None) is policy
        client.get("https://example.com/login")
        client.get("https://example.com/ok")
        built = client.build_request(
            "GET", "https://sub.example.com/", cookies={"x": "2"}
        )
        assert _parse_cookie_header(built.headers.get("cookie")) == {"x": "2"}
        with pytest.warns(DeprecationWarning, match="cookies"):
            client.get("https://sub.example.com/", cookies={"x": "2"})

    assert _parse_cookie_header(seen[1].headers.get("cookie")) == {"secret": "1"}
    assert _parse_cookie_header(seen[2].headers.get("cookie")) == {"x": "2"}

    # Default policy MUST also preserve isolation across _merge_cookies
    seen_default: list[httpx.Request] = []
    with httpx.Client(
        transport=httpx.MockTransport(_make_n01_policy_handler(seen_default)),
        trust_env=False,
    ) as default_client:
        default_client.get("https://example.com/login")
        built_default = default_client.build_request(
            "GET", "https://sub.example.com/", cookies={"x": "2"}
        )
        assert _parse_cookie_header(built_default.headers.get("cookie")) == {"x": "2"}
        with pytest.warns(DeprecationWarning, match="cookies"):
            default_client.get("https://sub.example.com/", cookies={"x": "2"})
    assert _parse_cookie_header(seen_default[-1].headers.get("cookie")) == {"x": "2"}


@pytest.mark.anyio
async def test_pr14_n01_async_cookiejar_policy_preserved_across_copy_and_merge() -> (
    None
):
    policy = _StrictHostOnlyPolicy()
    strict_jar = http.cookiejar.CookieJar(policy=policy)
    seen: list[httpx.Request] = []
    async with httpx.AsyncClient(
        cookies=httpx.Cookies(strict_jar),
        transport=httpx.MockTransport(_make_n01_policy_handler(seen)),
        trust_env=False,
    ) as client:
        assert getattr(client.cookies.jar, "_policy", None) is policy
        await client.get("https://example.com/login")
        await client.get("https://example.com/ok")
        built = client.build_request(
            "GET", "https://sub.example.com/", cookies={"x": "2"}
        )
        assert _parse_cookie_header(built.headers.get("cookie")) == {"x": "2"}
        with pytest.warns(DeprecationWarning, match="cookies"):
            await client.get("https://sub.example.com/", cookies={"x": "2"})

    assert _parse_cookie_header(seen[1].headers.get("cookie")) == {"secret": "1"}
    assert _parse_cookie_header(seen[2].headers.get("cookie")) == {"x": "2"}

    seen_default: list[httpx.Request] = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_make_n01_policy_handler(seen_default)),
        trust_env=False,
    ) as default_client:
        await default_client.get("https://example.com/login")
        built_default = default_client.build_request(
            "GET", "https://sub.example.com/", cookies={"x": "2"}
        )
        assert _parse_cookie_header(built_default.headers.get("cookie")) == {"x": "2"}
        with pytest.warns(DeprecationWarning, match="cookies"):
            await default_client.get("https://sub.example.com/", cookies={"x": "2"})
    assert _parse_cookie_header(seen_default[-1].headers.get("cookie")) == {"x": "2"}


def _make_f04_userinfo_and_ipv6_handler(
    seen: list[httpx.Request],
) -> typing.Callable[[httpx.Request], httpx.Response]:
    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/login":
            return httpx.Response(
                302,
                headers=[
                    ("Location", "https://app.example.com/dashboard"),
                    ("Set-Cookie", "host_cookie=1; Path=/"),
                    ("Set-Cookie", "dom_cookie=2; Domain=app.example.com; Path=/"),
                ],
            )
        if request.url.path == "/set-v6-expanded":
            return httpx.Response(200, headers=[("Set-Cookie", "v6_canon=yes; Path=/")])
        return httpx.Response(200, text="ok")

    return _handler


def _assert_f04_outcome(seen: list[httpx.Request], cookies: httpx.Cookies) -> None:
    cookies_repr = repr(cookies)
    assert "supersecret" not in cookies_repr
    assert "alice" not in cookies_repr
    for cookie in cookies.jar:
        assert "@" not in cookie.domain
        assert "supersecret" not in cookie.domain

    by_url = {
        str(req.url): _parse_cookie_header(req.headers.get("cookie")) for req in seen
    }
    assert by_url["https://app.example.com/dashboard"] == {
        "host_cookie": "1",
        "dom_cookie": "2",
    }
    assert by_url["http://[::1]/check-v6"] == {"v6_canon": "yes"}


def test_pr14_f04_sync_cookie_compat_userinfo_scrubbing_and_canonical_ipv6() -> None:
    seen: list[httpx.Request] = []
    with httpx.Client(
        transport=httpx.MockTransport(_make_f04_userinfo_and_ipv6_handler(seen)),
        follow_redirects=True,
        trust_env=False,
    ) as client:
        resp = client.get("https://alice:supersecret@app.example.com/login")
        assert resp.status_code == 200
        client.get("http://[0:0:0:0:0:0:0:1]/set-v6-expanded")
        client.get("http://[::1]/check-v6")
        _assert_f04_outcome(seen, client.cookies)


@pytest.mark.anyio
async def test_pr14_f04_async_cookie_compat_userinfo_scrubbing_and_canonical_ipv6() -> (
    None
):
    seen: list[httpx.Request] = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_make_f04_userinfo_and_ipv6_handler(seen)),
        follow_redirects=True,
        trust_env=False,
    ) as client:
        resp = await client.get("https://alice:supersecret@app.example.com/login")
        assert resp.status_code == 200
        await client.get("http://[0:0:0:0:0:0:0:1]/set-v6-expanded")
        await client.get("http://[::1]/check-v6")
        _assert_f04_outcome(seen, client.cookies)


def test_pr14_f05_top_level_api_get_and_stream_cross_origin_loopback() -> None:
    origin_a_cookies: list[str | None] = []
    origin_b_cookies: list[str | None] = []

    def _handle_b(
        path: str, headers: dict[str, str]
    ) -> tuple[int, list[tuple[str, str]], bytes]:
        origin_b_cookies.append(headers.get("cookie"))
        return 200, [("Content-Type", "text/plain")], b"landed"

    localhost_family, localhost_host = _preferred_localhost_bind()
    with _run_loopback_server(
        _handle_b, host=localhost_host, address_family=localhost_family
    ) as srv_b:

        def _handle_a(
            path: str, headers: dict[str, str]
        ) -> tuple[int, list[tuple[str, str]], bytes]:
            origin_a_cookies.append(headers.get("cookie"))
            return (
                302,
                [("Location", f"http://localhost:{srv_b.port}/target")],
                b"",
            )

        with _run_loopback_server(_handle_a) as srv_a:
            url_a = f"http://127.0.0.1:{srv_a.port}/start"

            resp = httpx.get(
                url_a,
                cookies={"session": "SECRET"},
                follow_redirects=True,
                trust_env=False,
                timeout=5.0,
            )
            assert resp.status_code == 200
            assert resp.text == "landed"

            with httpx.stream(
                "GET",
                url_a,
                cookies={"session": "SECRET"},
                follow_redirects=True,
                trust_env=False,
                timeout=5.0,
            ) as stream_resp:
                assert stream_resp.status_code == 200
                assert stream_resp.read() == b"landed"

            assert srv_a.wait_zero_sockets()
            assert srv_b.wait_zero_sockets()

    assert origin_a_cookies == ["session=SECRET", "session=SECRET"]
    assert origin_b_cookies == [None, None]


def test_pr14_f05_top_level_api_request_and_stream_cookie_scoping_unit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/cross":
            return httpx.Response(
                302, headers={"Location": "https://origin-b.example/target"}
            )
        if request.url.path == "/same":
            return httpx.Response(
                302, headers={"Location": "https://origin-a.example/final"}
            )
        return httpx.Response(200, text="done")

    real_client = httpx.Client

    def _client_factory(*args: typing.Any, **kwargs: typing.Any) -> httpx.Client:
        kwargs["transport"] = httpx.MockTransport(_handler)
        kwargs["trust_env"] = False
        return real_client(*args, **kwargs)

    monkeypatch.setattr(httpx._api, "Client", _client_factory)

    r_cross = httpx.get(
        "https://origin-a.example/cross",
        cookies={"session": "SECRET"},
        follow_redirects=True,
        trust_env=False,
    )
    assert r_cross.status_code == 200
    assert _parse_cookie_header(seen[-2].headers.get("cookie")) == {"session": "SECRET"}
    assert _parse_cookie_header(seen[-1].headers.get("cookie")) == {}

    with httpx.stream(
        "GET",
        "https://origin-a.example/cross",
        cookies=[("session", "SECRET")],
        follow_redirects=True,
        trust_env=False,
    ) as r_stream:
        assert r_stream.read() == b"done"
    assert _parse_cookie_header(seen[-2].headers.get("cookie")) == {"session": "SECRET"}
    assert _parse_cookie_header(seen[-1].headers.get("cookie")) == {}

    r_same = httpx.request(
        "GET",
        "https://origin-a.example/same",
        cookies={"session": "SECRET"},
        follow_redirects=True,
        trust_env=False,
    )
    assert r_same.status_code == 200
    assert _parse_cookie_header(seen[-2].headers.get("cookie")) == {"session": "SECRET"}
    assert _parse_cookie_header(seen[-1].headers.get("cookie")) == {"session": "SECRET"}


# ---------------------------------------------------------------------------
# 2. P0 Out-of-Range Port > 65535 5-Way ConnectError Parity (F-02)
# ---------------------------------------------------------------------------


def _ok_loopback_handler(
    path: str, headers: dict[str, str]
) -> tuple[int, list[tuple[str, str]], bytes]:
    return 200, [("Content-Type", "text/plain")], b"ok"


def test_pr14_f02_sync_out_of_range_port_raises_connect_error() -> None:
    with _run_loopback_server(_ok_loopback_handler) as srv:
        with httpx.Client(trust_env=False, timeout=httpx.Timeout(2.0)) as client:
            sanity = client.get(f"http://127.0.0.1:{srv.port}/ok")
            assert sanity.status_code == 200
            assert sanity.text == "ok"
            baseline = srv.accepted_count

            for bad_url in (
                f"http://127.0.0.1:{srv.port + 65536}/",
                "http://127.0.0.1:99999999999999999999/",
            ):
                with pytest.raises(httpx.ConnectError) as exc_info:
                    client.get(bad_url)
                assert not isinstance(exc_info.value, httpx.ConnectTimeout)

            with httpx.Client(
                proxy=f"http://127.0.0.1:{srv.port + 65536}",
                trust_env=False,
                timeout=httpx.Timeout(2.0),
            ) as proxy_client:
                with pytest.raises(httpx.ConnectError) as exc_info:
                    proxy_client.get("http://example.com/")
                assert not isinstance(exc_info.value, httpx.ConnectTimeout)

            assert srv.accepted_count == baseline
        assert srv.wait_zero_sockets()


@pytest.mark.anyio
@pytest.mark.parametrize("backend_mode", ["default", "auto"])
async def test_pr14_f02_async_out_of_range_port_raises_connect_error_4way(
    backend_mode: str,
) -> None:
    transport = (
        httpx.AsyncHTTPTransport(
            trust_env=False, network_backend=_AutoAsyncNetworkBackend()
        )
        if backend_mode == "auto"
        else httpx.AsyncHTTPTransport(trust_env=False)
    )
    with _run_loopback_server(_ok_loopback_handler) as srv:
        async with httpx.AsyncClient(
            transport=transport,
            trust_env=False,
            timeout=httpx.Timeout(2.0),
        ) as client:
            sanity = await client.get(f"http://127.0.0.1:{srv.port}/ok")
            assert sanity.status_code == 200
            assert sanity.text == "ok"
            baseline = srv.accepted_count

            for bad_url in (
                f"http://127.0.0.1:{srv.port + 65536}/",
                "http://127.0.0.1:99999999999999999999/",
            ):
                with pytest.raises(httpx.ConnectError) as exc_info:
                    await client.get(bad_url)
                assert not isinstance(exc_info.value, httpx.ConnectTimeout)

            proxy_transport = (
                httpx.AsyncHTTPTransport(
                    proxy=f"http://127.0.0.1:{srv.port + 65536}",
                    trust_env=False,
                    network_backend=_AutoAsyncNetworkBackend(),
                )
                if backend_mode == "auto"
                else httpx.AsyncHTTPTransport(
                    proxy=f"http://127.0.0.1:{srv.port + 65536}",
                    trust_env=False,
                )
            )
            async with httpx.AsyncClient(
                transport=proxy_transport,
                trust_env=False,
                timeout=httpx.Timeout(2.0),
            ) as proxy_client:
                with pytest.raises(httpx.ConnectError) as exc_info:
                    await proxy_client.get("http://example.com/")
                assert not isinstance(exc_info.value, httpx.ConnectTimeout)

            assert srv.accepted_count == baseline
        assert await anyio.to_thread.run_sync(srv.wait_zero_sockets) is True


# ---------------------------------------------------------------------------
# 3. P0 NO_PROXY & URLPattern IDN, *.domain, Trailing-Dot & IPv4-Mapped IPv6
#    (F-03, N-03)
# ---------------------------------------------------------------------------


_COMPLEX_NO_PROXY = (
    "müller.de,*.example.com,xn--mller-kva.de,internal.corp,127.0.0.0/8,192.168.1.0/99"
)

_BYPASS_URLS: tuple[str, ...] = (
    "http://sub.müller.de/",
    "http://müller.de/",
    "http://sub.xn--mller-kva.de/",
    "http://sub.example.com/",
    "http://internal.corp/",
    "http://internal.corp./",
    "http://app.internal.corp./",
    "http://127.0.0.1/",
    "http://[::ffff:127.0.0.1]/",
)

_PROXIED_URLS: tuple[str, ...] = (
    "http://example.com/",
    "http://public.other.org/",
    "http://[::ffff:8.8.8.8]/",
)


def test_pr14_f03_n03_no_proxy_env_and_url_pattern_idn_wildcard_dot_and_ipv4_mapped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid:8080")
    monkeypatch.setenv("NO_PROXY", "*.example.com")
    star_proxies = get_environment_proxies()
    assert star_proxies == {
        "http://": "http://proxy.invalid:8080",
        "all://*.example.com": None,
    }
    assert "all://**.example.com" not in star_proxies

    monkeypatch.setenv("NO_PROXY", _COMPLEX_NO_PROXY)
    proxies = get_environment_proxies()
    assert "all://*.example.com" in proxies
    assert proxies["all://*.example.com"] is None
    assert "all://**.example.com" not in proxies

    # URLPattern IDN wildcard parity (Unicode & Punycode)
    p_unicode = URLPattern("all://*.müller.de")
    p_puny = URLPattern("all://*.xn--mller-kva.de")
    for pat in (p_unicode, p_puny):
        assert pat.matches(httpx.URL("http://sub.müller.de/")) is True
        assert pat.matches(httpx.URL("http://sub.xn--mller-kva.de/")) is True
        assert pat.matches(httpx.URL("http://müller.de/")) is False
        assert pat.matches(httpx.URL("http://other.de/")) is False

    # Trailing-dot domain matching
    p_corp = URLPattern("all://*internal.corp")
    assert p_corp.matches(httpx.URL("http://internal.corp/")) is True
    assert p_corp.matches(httpx.URL("http://internal.corp./")) is True
    assert p_corp.matches(httpx.URL("http://sub.internal.corp./")) is True
    assert p_corp.matches(httpx.URL("http://evilinternal.corp/")) is False

    # IPv4 CIDR matching IPv4-mapped IPv6
    p_loopback = URLPattern("all://127.0.0.0/8")
    assert p_loopback.matches(httpx.URL("http://127.0.0.1/")) is True
    assert p_loopback.matches(httpx.URL("http://[::ffff:127.0.0.1]/")) is True
    assert p_loopback.matches(httpx.URL("http://[::ffff:10.0.0.1]/")) is False
    assert p_loopback.matches(httpx.URL("http://[::1]/")) is False

    # NO_PROXY=** must NOT bypass all proxies, and invalid CIDRs are skipped
    p_double_star = URLPattern("all://**")
    assert p_double_star.matches(httpx.URL("http://public.other.org/")) is False
    monkeypatch.setenv("NO_PROXY", "**,192.168.1.0/abc,192.168.1.0/-1")
    star_and_bad_cidr = get_environment_proxies()
    assert "all://192.168.1.0/abc" not in star_and_bad_cidr
    assert "all://192.168.1.0/-1" not in star_and_bad_cidr
    assert URLPattern("all://**").matches(httpx.URL("https://example.com/")) is False


def test_pr14_f03_n03_sync_client_env_proxy_bypass_parity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid:8080")
    monkeypatch.setenv("NO_PROXY", _COMPLEX_NO_PROXY)
    with httpx.Client(trust_env=True) as client:
        for url in _BYPASS_URLS:
            assert client._transport_for_url(httpx.URL(url)) is client._transport
        for url in _PROXIED_URLS:
            assert client._transport_for_url(httpx.URL(url)) is not client._transport


@pytest.mark.anyio
async def test_pr14_f03_n03_async_client_env_proxy_bypass_parity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid:8080")
    monkeypatch.setenv("NO_PROXY", _COMPLEX_NO_PROXY)
    async with httpx.AsyncClient(trust_env=True) as client:
        for url in _BYPASS_URLS:
            assert client._transport_for_url(httpx.URL(url)) is client._transport
        for url in _PROXIED_URLS:
            assert client._transport_for_url(httpx.URL(url)) is not client._transport


# ---------------------------------------------------------------------------
# 4. P1 Stream, Cancellation, peek_filelike_length, _asyncio_backend,
#    ASGITransport & WSGITransport Parity
#    (F-06, N-04, F-07, N-05, F-08, F-09, F-10, N-06, F-11, F-13, N-08)
# ---------------------------------------------------------------------------


class _ShieldedCleanupAuth(httpx.Auth):
    def __init__(self) -> None:
        self.cleanup_started = False
        self.cleanup_finished = False

    async def async_auth_flow(
        self, request: httpx.Request
    ) -> typing.AsyncGenerator[httpx.Request, httpx.Response]:
        try:
            yield request
        finally:
            self.cleanup_started = True
            await anyio.sleep(0)
            self.cleanup_finished = True


class _AsyncCleanupIterator:
    def __init__(self, *, block_second: bool, ready: anyio.Event) -> None:
        self._block_second = block_second
        self._ready = ready
        self._count = 0
        self.aclose_started = False
        self.aclose_finished = False

    def __aiter__(self) -> _AsyncCleanupIterator:
        return self

    async def __anext__(self) -> bytes:
        if self._count == 0:
            self._count = 1
            return b"chunk-1"
        if self._block_second:
            self._ready.set()
            await anyio.sleep(10.0)
        raise StopAsyncIteration

    async def aclose(self) -> None:
        self.aclose_started = True
        await anyio.sleep(0)
        self.aclose_finished = True


@pytest.mark.anyio
async def test_pr14_f06_n04a_async_auth_flow_and_aclosing_iter_cancel_cleanup() -> None:
    # F-06: Auth.async_auth_flow finally cleanup completes under CancelScope
    in_handler = anyio.Event()

    async def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/block":
            in_handler.set()
            await anyio.sleep(10.0)
        return httpx.Response(200, text="ok")

    ok_auth = _ShieldedCleanupAuth()
    cancel_auth = _ShieldedCleanupAuth()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_handler), trust_env=False
    ) as client:
        ok_resp = await client.get("https://auth-cancel.example/ok", auth=ok_auth)
        assert ok_resp.status_code == 200
        assert ok_auth.cleanup_finished is True

        with anyio.CancelScope() as scope:

            async def _cancel_when_blocked() -> None:
                await in_handler.wait()
                scope.cancel()

            async with anyio.create_task_group() as tg:
                tg.start_soon(_cancel_when_blocked)
                await client.get("https://auth-cancel.example/block", auth=cancel_auth)

        assert scope.cancelled_caught is True
        assert cancel_auth.cleanup_started is True
        assert cancel_auth.cleanup_finished is True

    # N-04a: _aclosing_iter completes async aclose() under CancelScope
    normal_it = _AsyncCleanupIterator(block_second=False, ready=anyio.Event())
    async with _aclosing_iter(normal_it) as stream:
        collected = [chunk async for chunk in stream]
    assert collected == [b"chunk-1"]
    assert normal_it.aclose_finished is True

    iter_ready = anyio.Event()
    cancel_it = _AsyncCleanupIterator(block_second=True, ready=iter_ready)
    with anyio.CancelScope() as iter_scope:

        async def _cancel_iter() -> None:
            await iter_ready.wait()
            iter_scope.cancel()

        async with _aclosing_iter(cancel_it) as stream:
            assert await stream.__anext__() == b"chunk-1"
            async with anyio.create_task_group() as tg:
                tg.start_soon(_cancel_iter)
                await stream.__anext__()

    assert iter_scope.cancelled_caught is True
    assert cancel_it.aclose_started is True
    assert cancel_it.aclose_finished is True


def _sync_chunk_gen(
    chunks: tuple[bytes, ...], closed: list[bool]
) -> typing.Generator[bytes, None, None]:
    try:
        for chunk in chunks:
            yield chunk
    finally:
        closed.append(True)


async def _async_chunk_gen(
    chunks: tuple[bytes, ...], closed: list[bool]
) -> typing.AsyncGenerator[bytes, None]:
    try:
        for chunk in chunks:
            yield chunk
    finally:
        closed.append(True)


class _TrackingSyncStream(httpx.SyncByteStream):
    def __init__(
        self, chunks: tuple[bytes, ...], *, fail_after_first: bool = False
    ) -> None:
        self._chunks = chunks
        self._fail_after_first = fail_after_first
        self.close_count = 0

    def __iter__(self) -> typing.Iterator[bytes]:
        for chunk in self._chunks:
            yield chunk
            if self._fail_after_first:
                raise RuntimeError("sync-stream-read-boom")

    def close(self) -> None:
        self.close_count += 1


class _TrackingAsyncStream(httpx.AsyncByteStream):
    def __init__(
        self, chunks: tuple[bytes, ...], *, fail_after_first: bool = False
    ) -> None:
        self._chunks = chunks
        self._fail_after_first = fail_after_first
        self.close_count = 0

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk
            if self._fail_after_first:
                raise RuntimeError("async-stream-read-boom")

    async def aclose(self) -> None:
        self.close_count += 1


class _CloseTrackingIter:
    def __init__(self, *, fail_after_first: bool) -> None:
        self._fail_after_first = fail_after_first
        self._step = 0
        self.closed = False

    def __iter__(self) -> _CloseTrackingIter:
        return self

    def __next__(self) -> bytes:
        if self._step == 0:
            self._step = 1
            return b"chunk-1"
        if self._fail_after_first:
            raise RuntimeError("boom-sync-iter")
        raise StopIteration

    def close(self) -> None:
        self.closed = True


class _CloseTrackingAsyncIter:
    def __init__(self, *, fail_after_first: bool) -> None:
        self._fail_after_first = fail_after_first
        self._step = 0
        self.closed = False

    def __aiter__(self) -> _CloseTrackingAsyncIter:
        return self

    async def __anext__(self) -> bytes:
        if self._step == 0:
            self._step = 1
            return b"chunk-1"
        if self._fail_after_first:
            raise RuntimeError("boom-async-iter")
        raise StopAsyncIteration

    async def aclose(self) -> None:
        self.closed = True


class _SlowSyncResponse(httpx.Response):
    def __init__(self, iterator: _CloseTrackingIter) -> None:
        super().__init__(200, stream=httpx.ByteStream(b""))
        self._custom_iter = iterator

    def iter_bytes(self, chunk_size: int | None = None) -> typing.Iterator[bytes]:
        return self._custom_iter


class _SlowAsyncResponse(httpx.Response):
    def __init__(self, iterator: _CloseTrackingAsyncIter) -> None:
        super().__init__(200, stream=httpx.ByteStream(b""))
        self._custom_iter = iterator

    def aiter_bytes(self, chunk_size: int | None = None) -> typing.AsyncIterator[bytes]:
        return self._custom_iter


class _ReusableSyncBody:
    def __init__(self, chunks: tuple[bytes, ...]) -> None:
        self._chunks = chunks
        self.closed = False
        self.iter_count = 0

    def __iter__(self) -> typing.Iterator[bytes]:
        assert not self.closed
        self.iter_count += 1
        yield from self._chunks

    def close(self) -> None:
        self.closed = True


class _ReusableAsyncBody:
    def __init__(self, chunks: tuple[bytes, ...]) -> None:
        self._chunks = chunks
        self.closed = False
        self.iter_count = 0

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        assert not self.closed
        self.iter_count += 1
        for chunk in self._chunks:
            yield chunk

    async def aclose(self) -> None:
        self.closed = True


def test_pr14_f07_n04b_sync_early_response_stream_close_and_request_response_read() -> (
    None
):
    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/early-413":
            assert isinstance(request.stream, httpx.SyncByteStream)
            assert next(iter(request.stream)) == b"part-1"
            return httpx.Response(413, text="too large")
        if request.url.path == "/early-302":
            assert isinstance(request.stream, httpx.SyncByteStream)
            assert next(iter(request.stream)) == b"part-1"
            return httpx.Response(302, headers={"Location": "https://example.com/done"})
        if request.url.path == "/unstarted-413":
            return httpx.Response(413, text="reject early")
        if request.url.path == "/fail":
            assert isinstance(request.stream, httpx.SyncByteStream)
            assert next(iter(request.stream)) == b"part-1"
            raise httpx.WriteError("transport-boom")
        return httpx.Response(200, text="done")

    class _SyncDirectTransport(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            return _handler(request)

    with httpx.Client(
        transport=_SyncDirectTransport(),
        follow_redirects=True,
        trust_env=False,
    ) as client:
        # 1. Early 413 closes consumed generator
        closed_413: list[bool] = []
        r413 = client.post(
            "https://example.com/early-413",
            content=_sync_chunk_gen((b"part-1", b"part-2"), closed_413),
        )
        assert r413.status_code == 413
        assert closed_413 == [True]

        # 2. Early 302 closes consumed generator
        closed_302: list[bool] = []
        r302 = client.post(
            "https://example.com/early-302",
            content=_sync_chunk_gen((b"part-1", b"part-2"), closed_302),
        )
        assert r302.status_code == 200
        assert closed_302 == [True]

        # 3. Unstarted generator preserved
        closed_unstarted: list[bool] = []
        unstarted_gen = _sync_chunk_gen((b"untouched",), closed_unstarted)
        r_unstarted = client.post(
            "https://example.com/unstarted-413", content=unstarted_gen
        )
        assert r_unstarted.status_code == 413
        assert inspect.getgeneratorstate(unstarted_gen) == inspect.GEN_CREATED
        assert closed_unstarted == []
        assert list(unstarted_gen) == [b"untouched"]
        assert closed_unstarted == [True]

        # 4. Caller BytesIO preserved on early 413
        bio = io.BytesIO(b"part-1")
        r_bio = client.post("https://example.com/early-413", content=bio)
        assert r_bio.status_code == 413
        assert bio.closed is False

        # 5. Custom SyncByteStream closed on transport error
        custom_err = _TrackingSyncStream((b"part-1", b"part-2"))
        req_err = httpx.Request("POST", "https://example.com/fail", stream=custom_err)
        with pytest.raises(httpx.WriteError, match="transport-boom"):
            client.send(req_err)
        assert custom_err.close_count == 1

    # 6. Custom SyncByteStream closed after Request.read() (success & failure)
    custom_ok = _TrackingSyncStream((b"abc", b"def"))
    req_ok = httpx.Request("POST", "https://example.com/", stream=custom_ok)
    assert req_ok.read() == b"abcdef"
    assert custom_ok.close_count == 1

    custom_boom = _TrackingSyncStream((b"abc",), fail_after_first=True)
    req_boom = httpx.Request("POST", "https://example.com/", stream=custom_boom)
    with pytest.raises(RuntimeError, match="sync-stream-read-boom"):
        req_boom.read()
    assert custom_boom.close_count == 1

    # 7. Response.read() slow path closes custom iter_bytes() on exception & success
    it_fail = _CloseTrackingIter(fail_after_first=True)
    resp_fail = _SlowSyncResponse(it_fail)
    with pytest.raises(RuntimeError, match="boom-sync-iter"):
        resp_fail.read()
    assert it_fail.closed is True

    it_ok = _CloseTrackingIter(fail_after_first=False)
    resp_ok = _SlowSyncResponse(it_ok)
    assert resp_ok.read() == b"chunk-1"
    assert it_ok.closed is True


@pytest.mark.anyio
async def test_pr14_f07_n04b_async_early_response_stream_close_and_aread() -> None:
    async def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/early-413":
            assert isinstance(request.stream, httpx.AsyncByteStream)
            assert await request.stream.__aiter__().__anext__() == b"part-1"
            return httpx.Response(413, text="too large")
        if request.url.path == "/early-302":
            assert isinstance(request.stream, httpx.AsyncByteStream)
            assert await request.stream.__aiter__().__anext__() == b"part-1"
            return httpx.Response(302, headers={"Location": "https://example.com/done"})
        if request.url.path == "/unstarted-413":
            return httpx.Response(413, text="reject early")
        if request.url.path == "/fail":
            assert isinstance(request.stream, httpx.AsyncByteStream)
            assert await request.stream.__aiter__().__anext__() == b"part-1"
            raise httpx.WriteError("transport-boom")
        return httpx.Response(200, text="done")

    class _AsyncDirectTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return await _handler(request)

    async with httpx.AsyncClient(
        transport=_AsyncDirectTransport(),
        follow_redirects=True,
        trust_env=False,
    ) as client:
        # 1. Early 413 closes consumed async generator
        closed_413: list[bool] = []
        r413 = await client.post(
            "https://example.com/early-413",
            content=_async_chunk_gen((b"part-1", b"part-2"), closed_413),
        )
        assert r413.status_code == 413
        assert closed_413 == [True]

        # 2. Early 302 closes consumed async generator
        closed_302: list[bool] = []
        r302 = await client.post(
            "https://example.com/early-302",
            content=_async_chunk_gen((b"part-1", b"part-2"), closed_302),
        )
        assert r302.status_code == 200
        assert closed_302 == [True]

        # 3. Unstarted async generator preserved
        closed_unstarted: list[bool] = []
        unstarted_agen = _async_chunk_gen((b"untouched",), closed_unstarted)
        r_unstarted = await client.post(
            "https://example.com/unstarted-413", content=unstarted_agen
        )
        assert r_unstarted.status_code == 413
        assert inspect.getasyncgenstate(unstarted_agen) == inspect.AGEN_CREATED
        assert closed_unstarted == []
        assert [c async for c in unstarted_agen] == [b"untouched"]
        assert closed_unstarted == [True]

        # 4. Caller reusable non-generator async iterable preserved on early 413
        reusable = _ReusableAsyncBody((b"part-1", b"part-2"))
        r_reuse = await client.post("https://example.com/early-413", content=reusable)
        assert r_reuse.status_code == 413
        assert reusable.closed is False
        await reusable.aclose()
        assert reusable.closed is True

        # 5. Custom AsyncByteStream closed on transport error
        custom_err = _TrackingAsyncStream((b"part-1", b"part-2"))
        req_err = httpx.Request("POST", "https://example.com/fail", stream=custom_err)
        with pytest.raises(httpx.WriteError, match="transport-boom"):
            await client.send(req_err)
        assert custom_err.close_count == 1

    # 6. Custom AsyncByteStream closed after Request.aread() (success & failure)
    custom_ok = _TrackingAsyncStream((b"abc", b"def"))
    req_ok = httpx.Request("POST", "https://example.com/", stream=custom_ok)
    assert await req_ok.aread() == b"abcdef"
    assert custom_ok.close_count == 1

    custom_boom = _TrackingAsyncStream((b"abc",), fail_after_first=True)
    req_boom = httpx.Request("POST", "https://example.com/", stream=custom_boom)
    with pytest.raises(RuntimeError, match="async-stream-read-boom"):
        await req_boom.aread()
    assert custom_boom.close_count == 1

    # 7. Response.aread() slow path closes custom aiter_bytes() on exception & success
    ait_fail = _CloseTrackingAsyncIter(fail_after_first=True)
    aresp_fail = _SlowAsyncResponse(ait_fail)
    with pytest.raises(RuntimeError, match="boom-async-iter"):
        await aresp_fail.aread()
    assert ait_fail.closed is True

    ait_ok = _CloseTrackingAsyncIter(fail_after_first=False)
    aresp_ok = _SlowAsyncResponse(ait_ok)
    assert await aresp_ok.aread() == b"chunk-1"
    assert ait_ok.closed is True


class _FakeAsyncioTransport(asyncio.Transport):
    def __init__(self, *, extra: dict[str, typing.Any] | None = None) -> None:
        super().__init__(extra=extra)
        self.closing = False
        self.written: list[bytes] = []

    def is_closing(self) -> bool:
        return self.closing

    def close(self) -> None:
        self.closing = True

    def write(self, data: bytes | bytearray | memoryview) -> None:
        self.written.append(bytes(data))


def test_pr14_n05_f13_f08_n08_asyncio_backend_cancel_opts_poll_write_watermarks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Watermark constants
    assert _READ_HIGH_WATER == 2 * 1024 * 1024
    assert _READ_LOW_WATER == 512 * 1024

    # F-08: POSIX select.poll() path in _socket_is_readable (deterministic on Windows)
    poll_events: list[list[tuple[int, int]] | Exception] = [
        [],
        [(2048, 0x001)],
        OSError("poll-failed"),
    ]
    poll_calls: list[tuple[typing.Any, float | None]] = []

    class _FakePoller:
        def __init__(self) -> None:
            self._registered: typing.Any = None

        def register(self, target: typing.Any, eventmask: int = 0) -> None:
            self._registered = target

        def poll(self, timeout: float | None = None) -> list[tuple[int, int]]:
            poll_calls.append((self._registered, timeout))
            outcome = poll_events.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

    s_a, s_b = socket.socketpair()
    try:
        with monkeypatch.context() as mp:
            mp.setattr(sys, "platform", "linux")
            mp.setattr(select, "POLLIN", 0x001, raising=False)
            mp.setattr(select, "POLLERR", 0x008, raising=False)
            mp.setattr(select, "POLLHUP", 0x010, raising=False)
            mp.setattr(select, "POLLNVAL", 0x020, raising=False)
            mp.setattr(select, "poll", _FakePoller, raising=False)

            assert _socket_is_readable(s_a) is False
            assert _socket_is_readable(s_a) is True
            assert _socket_is_readable(s_a) is True
            assert len(poll_calls) == 3
    finally:
        s_a.close()
        s_b.close()

    async def _run() -> None:
        loop = asyncio.get_running_loop()

        # N-05: _await_with_timeout double-cancellation still invokes on_cancel_cleanup
        # once via done_callback, and single-cancel/already-done paths stay idempotent
        class _InterruptibleTaskProxy:
            def __init__(self, inner: asyncio.Task[str], *, cancel_awaits: int) -> None:
                self._inner = inner
                self._remaining_cancels = cancel_awaits

            def done(self) -> bool:
                return self._inner.done()

            def cancelled(self) -> bool:
                return self._inner.cancelled()

            def exception(self) -> BaseException | None:
                return self._inner.exception()

            def result(self) -> str:
                return self._inner.result()

            def cancel(self) -> bool:
                return self._inner.cancel()

            def add_done_callback(
                self, fn: typing.Callable[[asyncio.Task[str]], None]
            ) -> None:
                self._inner.add_done_callback(fn)

            def __await__(self) -> typing.Generator[typing.Any, None, str]:
                if self._remaining_cancels > 0:
                    self._remaining_cancels -= 1
                    if not self._inner.done():
                        yield from asyncio.sleep(0).__await__()
                    raise asyncio.CancelledError()
                return (yield from self._inner.__await__())

        orig_create_task = loop.create_task

        # (a) Double-cancellation: both outer await and cleanup await interrupted while
        # inner task is still running; done_callback must still clean up eventual result
        cleaned_double: list[str] = []
        release_double = asyncio.Event()

        async def _stubborn_double() -> str:
            try:
                await release_double.wait()
            except asyncio.CancelledError:
                await release_double.wait()
            return "double-cancel-handle"

        def _wrap_double(
            coro: typing.Coroutine[typing.Any, typing.Any, typing.Any],
        ) -> typing.Any:
            return _InterruptibleTaskProxy(orig_create_task(coro), cancel_awaits=2)

        with monkeypatch.context() as mp:
            mp.setattr(loop, "create_task", _wrap_double)
            with pytest.raises(asyncio.CancelledError):
                await _await_with_timeout(
                    _stubborn_double(),
                    5.0,
                    loop,
                    on_cancel_cleanup=cleaned_double.append,
                )
        assert cleaned_double == []
        release_double.set()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert cleaned_double == ["double-cancel-handle"]

        # (b) Single-cancel where inner task resolves during cleanup await:
        # idempotent cleanup runs exactly once (not duplicated by done_callback)
        cleaned_single: list[str] = []

        async def _stubborn_single() -> str:
            try:
                await asyncio.sleep(0)
            except asyncio.CancelledError:
                pass
            return "single-cancel-handle"

        def _wrap_single(
            coro: typing.Coroutine[typing.Any, typing.Any, typing.Any],
        ) -> typing.Any:
            return _InterruptibleTaskProxy(orig_create_task(coro), cancel_awaits=1)

        with monkeypatch.context() as mp:
            mp.setattr(loop, "create_task", _wrap_single)
            with pytest.raises(asyncio.CancelledError):
                await _await_with_timeout(
                    _stubborn_single(),
                    5.0,
                    loop,
                    on_cancel_cleanup=cleaned_single.append,
                )
        await asyncio.sleep(0)
        assert cleaned_single == ["single-cancel-handle"]

        # (c) Already-done inner task when outer receives CancelledError
        cleaned_done: list[str] = []

        async def _already_done_coro() -> str:
            return "already-done-handle"

        done_inner = orig_create_task(_already_done_coro())
        await done_inner

        def _wrap_done(
            coro: typing.Coroutine[typing.Any, typing.Any, typing.Any],
        ) -> typing.Any:
            coro.close()
            return _InterruptibleTaskProxy(done_inner, cancel_awaits=1)

        with monkeypatch.context() as mp:
            mp.setattr(loop, "create_task", _wrap_done)
            with pytest.raises(asyncio.CancelledError):
                await _await_with_timeout(
                    _already_done_coro(),
                    5.0,
                    loop,
                    on_cancel_cleanup=cleaned_done.append,
                )
        assert cleaned_done == ["already-done-handle"]

        # F-13: connect_tcp with bad socket_options causing TypeError closes transport
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            fake_tr = _FakeAsyncioTransport(extra={"socket": sock})
            fake_proto = _AsyncIOProtocol()
            fake_proto.connection_made(fake_tr)

            async def _fake_create_connection(
                *args: typing.Any, **kwargs: typing.Any
            ) -> tuple[asyncio.Transport, _AsyncIOProtocol]:
                return fake_tr, fake_proto

            backend = _AsyncIONetworkBackend()
            with monkeypatch.context() as mp:
                mp.setattr(loop, "create_connection", _fake_create_connection)
                bad_opts: typing.Any = [("not-a-valid-option",)]
                with pytest.raises(TypeError):
                    await backend.connect_tcp(
                        "127.0.0.1",
                        80,
                        timeout=2.0,
                        socket_options=bad_opts,
                    )
            assert fake_tr.closing is True
        finally:
            sock.close()

        # N-08: _AsyncIOStream.write(b"hi", timeout=0.0) raises WriteTimeout immediately
        proto_w = _AsyncIOProtocol()
        tr_w = _FakeAsyncioTransport()
        proto_w.connection_made(tr_w)
        stream_w = _AsyncIOStream(loop=loop, transport=tr_w, protocol=proto_w)
        with pytest.raises(httpcore.WriteTimeout):
            await stream_w.write(b"hi", timeout=0.0)
        with pytest.raises(httpcore.WriteTimeout):
            await stream_w.write(b"hi", timeout=-0.1)
        assert tr_w.written == []
        await stream_w.write(b"ok", timeout=1.0)
        assert tr_w.written == [b"ok"]

    asyncio.run(_run())


def test_pr14_f09_sync_wsgi_reusable_body_307_redirect_baseline() -> None:
    seen_bodies: list[bytes] = []

    def _wsgi_app(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        body = environ["wsgi.input"].read()
        seen_bodies.append(body)
        if environ["PATH_INFO"] == "/step1":
            start_response("307 Temporary Redirect", [("Location", "/step2")])
            return [b""]
        start_response("200 OK", [("Content-Type", "application/octet-stream")])
        return [body]

    reusable = _ReusableSyncBody((b"hello-", b"307"))
    with httpx.Client(
        transport=httpx.WSGITransport(app=_wsgi_app),
        follow_redirects=True,
        trust_env=False,
    ) as client:
        resp = client.post("http://example.com/step1", content=reusable)
    assert resp.status_code == 200
    assert resp.content == b"hello-307"
    assert seen_bodies == [b"hello-307", b"hello-307"]
    assert reusable.closed is False
    reusable.close()
    assert reusable.closed is True


@pytest.mark.anyio
async def test_pr14_f09_async_asgi_reusable_body_307_redirect_parity() -> None:
    seen_bodies: list[bytes] = []

    async def _asgi_app(
        scope: _ASGIMessage, receive: _ASGIReceive, send: _ASGISend
    ) -> None:
        chunks: list[bytes] = []
        more_body = True
        while more_body:
            msg = await receive()
            chunks.append(msg.get("body", b""))
            more_body = bool(msg.get("more_body", False))
        body = b"".join(chunks)
        seen_bodies.append(body)
        if scope["path"] == "/step1":
            await send(
                {
                    "type": "http.response.start",
                    "status": 307,
                    "headers": [(b"location", b"/step2")],
                }
            )
            await send({"type": "http.response.body", "body": b""})
            return
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"application/octet-stream")],
            }
        )
        await send({"type": "http.response.body", "body": body})

    reusable = _ReusableAsyncBody((b"hello-", b"307"))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_asgi_app),
        follow_redirects=True,
        trust_env=False,
    ) as client:
        resp = await client.post("http://example.com/step1", content=reusable)
    assert resp.status_code == 200
    assert resp.content == b"hello-307"
    assert seen_bodies == [b"hello-307", b"hello-307"]
    assert reusable.iter_count == 2
    assert reusable.closed is False
    await reusable.aclose()
    assert reusable.closed is True


class _ClosableWsgiIterable:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload
        self.closed = False

    def __iter__(self) -> typing.Iterator[bytes]:
        yield self._payload

    def close(self) -> None:
        self.closed = True


def test_pr14_f10_n06_wsgi_transport_parity_500_headers_latin1_port0_ftp_head() -> None:
    # 1. raise_app_exceptions=False returns 500 (matching ASGITransport)
    def _boom_app(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        raise RuntimeError("wsgi-app-boom")

    with httpx.Client(
        transport=httpx.WSGITransport(app=_boom_app, raise_app_exceptions=False),
        trust_env=False,
    ) as client_500:
        r_500 = client_500.get("http://example.com/boom")
    assert r_500.status_code == 500

    with httpx.Client(
        transport=httpx.WSGITransport(app=_boom_app, raise_app_exceptions=True),
        trust_env=False,
    ) as client_raise:
        with pytest.raises(RuntimeError, match="wsgi-app-boom"):
            client_raise.get("http://example.com/boom")

    # 2. Repeated X-Foo (", "), repeated Cookie ("; "), latin-1 req/resp, port 0, ftp://
    captured: list[dict[str, typing.Any]] = []
    bodies: list[_ClosableWsgiIterable] = []

    def _inspect_app(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        captured.append(
            {
                "x_foo": environ.get("HTTP_X_FOO"),
                "cookie": environ.get("HTTP_COOKIE"),
                "latin1": environ.get("HTTP_X_REQ_LATIN1"),
                "server_port": environ.get("SERVER_PORT"),
                "url_scheme": environ.get("wsgi.url_scheme"),
                "method": environ.get("REQUEST_METHOD"),
            }
        )
        payload = b"secret-body"
        body_iter = _ClosableWsgiIterable(payload)
        bodies.append(body_iter)
        start_response(
            "200 OK",
            [
                ("Content-Type", "text/plain"),
                ("Content-Length", str(len(payload))),
                ("X-Resp-Latin1", "naïve"),
            ],
        )
        return body_iter

    with httpx.Client(
        transport=httpx.WSGITransport(app=_inspect_app),
        trust_env=False,
    ) as client:
        req_headers = httpx.Headers(
            [
                (b"X-Foo", b"one"),
                (b"X-Foo", b"two"),
                (b"Cookie", b"a=1"),
                (b"Cookie", b"b=2"),
                (b"X-Req-Latin1", "café".encode("latin-1")),
            ]
        )
        r_get = client.get("http://example.com:0/headers", headers=req_headers)
        assert r_get.status_code == 200
        assert r_get.content == b"secret-body"
        assert r_get.headers["x-resp-latin1"] == "naïve"
        assert any(
            k.lower() == b"x-resp-latin1" and v == "naïve".encode("latin-1")
            for k, v in r_get.headers.raw
        )
        assert bodies[-1].closed is True
        assert captured[-1] == {
            "x_foo": "one, two",
            "cookie": "a=1; b=2",
            "latin1": "café",
            "server_port": "0",
            "url_scheme": "http",
            "method": "GET",
        }

        # Non-http scheme ftp:// does not KeyError
        r_ftp = client.get("ftp://example.com/resource")
        assert r_ftp.status_code == 200
        assert captured[-1]["url_scheme"] == "ftp"
        assert isinstance(captured[-1]["server_port"], str)
        assert bodies[-1].closed is True

        # HEAD strips body and closes WSGI iterable
        r_head = client.head("http://example.com/head")
        assert r_head.status_code == 200
        assert r_head.content == b""
        assert r_head.headers["content-length"] == str(len(b"secret-body"))
        assert bodies[-1].closed is True


@pytest.mark.anyio
async def test_pr14_f10_n06_asgi_transport_parity_exceptions_and_head() -> None:
    async def _boom_asgi(
        scope: _ASGIMessage, receive: _ASGIReceive, send: _ASGISend
    ) -> None:
        raise RuntimeError("asgi-app-boom")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_boom_asgi, raise_app_exceptions=False),
        trust_env=False,
    ) as client_500:
        r_500 = await client_500.get("http://example.com/boom")
    assert r_500.status_code == 500

    async def _head_asgi(
        scope: _ASGIMessage, receive: _ASGIReceive, send: _ASGISend
    ) -> None:
        payload = b"secret-body"
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"content-type", b"text/plain"),
                    (b"content-length", str(len(payload)).encode("ascii")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": payload})

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_head_asgi),
        trust_env=False,
    ) as client:
        r_head = await client.head("http://example.com/head")
    assert r_head.status_code == 200
    assert r_head.content == b""
    assert r_head.headers["content-length"] == str(len(b"secret-body"))


def test_pr14_f11_sync_peek_filelike_length_seeked_bytesio_and_os_pipe(
    tmp_path: pathlib.Path,
) -> None:
    # 1. Seeked BytesIO produces remaining length (6) and preserves cursor position
    bio = io.BytesIO(b"0123456789")
    assert bio.read(4) == b"0123"
    assert peek_filelike_length(bio) == 6
    assert bio.tell() == 4

    # Regular seeked file on disk also reports remaining length
    disk_file = tmp_path / "seeked.bin"
    disk_file.write_bytes(b"0123456789")
    with disk_file.open("rb") as fh:
        assert fh.read(4) == b"0123"
        assert peek_filelike_length(fh) == 6
        assert fh.tell() == 4

    seen: list[tuple[httpx.Headers, bytes]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = request.read()
        seen.append((request.headers.copy(), body))
        return httpx.Response(200, text="ok")

    with httpx.Client(
        transport=httpx.MockTransport(_handler), trust_env=False
    ) as client:
        req = client.build_request("POST", "https://example.com/bio", content=bio)
        assert req.headers["content-length"] == "6"
        assert bio.tell() == 4
        resp = client.send(req)
        assert resp.status_code == 200
        assert seen[-1][0]["content-length"] == "6"
        assert seen[-1][1] == b"456789"

        # 2. os.pipe() -> None => Transfer-Encoding: chunked (not Content-Length: 0)
        with _pipe_reader(b"pipe-payload") as pipe_stream:
            assert peek_filelike_length(pipe_stream) is None
            r_pipe = client.post("https://example.com/pipe", content=pipe_stream)
        assert r_pipe.status_code == 200
        assert seen[-1][0]["transfer-encoding"] == "chunked"
        assert "content-length" not in seen[-1][0]
        assert seen[-1][1] == b"pipe-payload"

        # 3. Multipart upload from os.pipe() uses chunked encoding cleanly
        with _pipe_reader(b"multipart-pipe-data") as pipe_mp:
            assert peek_filelike_length(pipe_mp) is None
            r_mp = client.post(
                "https://example.com/upload",
                files={"file": ("stream.bin", pipe_mp, "application/octet-stream")},
            )
        assert r_mp.status_code == 200
        assert seen[-1][0]["transfer-encoding"] == "chunked"
        assert "content-length" not in seen[-1][0]
        assert b"multipart-pipe-data" in seen[-1][1]


@pytest.mark.anyio
async def test_pr14_f11_async_peek_filelike_length_seeked_bytesio_and_os_pipe() -> None:
    # 1. AsyncClient.build_request with seeked BytesIO produces Content-Length: 6
    bio = io.BytesIO(b"0123456789")
    assert bio.read(4) == b"0123"

    seen: list[tuple[httpx.Headers, bytes]] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        body = await request.aread()
        seen.append((request.headers.copy(), body))
        return httpx.Response(200, text="ok")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_handler), trust_env=False
    ) as client:
        req = client.build_request("POST", "https://example.com/bio", content=bio)
        assert req.headers["content-length"] == "6"
        assert bio.tell() == 4
        assert req.read() == b"456789"

        # 2. Async multipart upload from os.pipe() uses chunked encoding cleanly
        with _pipe_reader(b"async-multipart-pipe") as pipe_mp:
            assert peek_filelike_length(pipe_mp) is None
            r_mp = await client.post(
                "https://example.com/upload",
                files={"file": ("stream.bin", pipe_mp, "application/octet-stream")},
            )
        assert r_mp.status_code == 200
        assert seen[-1][0]["transfer-encoding"] == "chunked"
        assert "content-length" not in seen[-1][0]
        assert b"async-multipart-pipe" in seen[-1][1]


def test_pr14_review_followups_sync_double_iter_cookie_prefix_wsgi_seek_and_cli(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # P1-2 (Sync): second __iter__() on partially consumed generator stream must not
    # overwrite tracked _iter_gen; close() must close the active suspended wrapper gen
    def _gen() -> typing.Iterator[bytes]:
        yield b"part-1"
        yield b"part-2"  # pragma: no cover

    stream = IteratorByteStream(_gen())
    it1 = iter(stream)
    assert inspect.isgenerator(it1)
    assert next(it1) == b"part-1"
    it2 = iter(stream)
    with pytest.raises(httpx.StreamConsumed):
        next(it2)
    stream.close()
    assert inspect.getgeneratorstate(it1) == "GEN_CLOSED"

    # P2-1: _StrictCookiePolicy returns strict bool even with Secure=false and enforces
    # ASCII case-insensitive __Secure- / __Host- prefix checks
    cookies = httpx.Cookies()
    policy = getattr(cookies.jar, "_policy", None)
    assert policy is not None
    https_req = httpx.Request("GET", "https://example.com/")
    https_resp = httpx.Response(
        200,
        request=https_req,
        headers=[("Set-Cookie", "__Secure-b=1; Secure=false")],
    )
    cookies.extract_cookies(https_resp)
    stored = list(cookies.jar)
    assert len(stored) == 1
    compat_req = httpx.Cookies._CookieCompatRequest(https_req)
    ok_val = policy.set_ok(stored[0], compat_req)
    assert type(ok_val) is bool and ok_val is True

    http_req = httpx.Request("GET", "http://example.com/")
    http_resp = httpx.Response(
        200,
        request=http_req,
        headers=[
            ("Set-Cookie", "__host-x=1; Path=/"),
            ("Set-Cookie", "__secure-y=1; Path=/"),
        ],
    )
    cookies_http = httpx.Cookies()
    cookies_http.extract_cookies(http_resp)
    assert dict(cookies_http) == {}

    # P2-2: WSGITransport failing inside request.read() closes custom stream once
    close_count = 0

    class _BoomSyncStream(httpx.SyncByteStream):
        def __iter__(self) -> typing.Iterator[bytes]:
            yield b"start"
            raise RuntimeError("boom-in-wsgi-read")

        def close(self) -> None:
            nonlocal close_count
            close_count += 1

    def _never_called_wsgi(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        raise AssertionError("unreachable")  # pragma: no cover

    with httpx.Client(
        transport=httpx.WSGITransport(app=_never_called_wsgi),
        trust_env=False,
    ) as wsgi_client:
        boom_req = httpx.Request(
            "POST", "http://example.com/upload", stream=_BoomSyncStream()
        )
        with pytest.raises(RuntimeError, match="boom-in-wsgi-read"):
            wsgi_client.send(boom_req)
    assert close_count == 1

    # P2-3: peek_filelike_length supports custom seek() returning None
    class _NoneSeekStream:
        def __init__(self, data: bytes) -> None:
            self._data = data
            self._pos = 3

        def tell(self) -> int:
            return self._pos

        def seek(self, offset: int, whence: int = os.SEEK_SET) -> None:
            if whence == os.SEEK_END:
                self._pos = len(self._data) + offset
            else:
                self._pos = offset

    custom_seek = _NoneSeekStream(b"0123456789")
    assert peek_filelike_length(custom_seek) == 7
    assert custom_seek.tell() == 3

    # P2-5: CLI --cookies scopes cookies to initial origin across redirects
    cli_seen: list[httpx.Request] = []

    def _cli_handler(request: httpx.Request) -> httpx.Response:
        cli_seen.append(request)
        if request.url.host == "a.example":
            return httpx.Response(302, headers={"Location": "https://b.example/final"})
        return httpx.Response(200, text="ok")

    real_client = httpx.Client

    def _cli_client_factory(*args: typing.Any, **kwargs: typing.Any) -> httpx.Client:
        kwargs["transport"] = httpx.MockTransport(_cli_handler)
        kwargs["trust_env"] = False
        return real_client(*args, **kwargs)

    monkeypatch.setattr(httpx._main, "Client", _cli_client_factory)
    runner = click.testing.CliRunner()
    result = runner.invoke(
        httpx._main.main,
        ["https://a.example/start", "--cookies", "sid", "SECRET", "--follow-redirects"],
    )
    assert result.exit_code == 0
    assert len(cli_seen) == 2
    assert _parse_cookie_header(cli_seen[0].headers.get("cookie")) == {"sid": "SECRET"}
    assert _parse_cookie_header(cli_seen[1].headers.get("cookie")) == {}


@pytest.mark.anyio
async def test_pr14_review_followups_async_double_aiter_no_resource_warning() -> None:
    # P1-2 (Async/Trio): second __aiter__() on partially consumed async generator stream
    # must not overwrite _aiter_gen or leak AGEN_SUSPENDED / Trio ResourceWarning
    async def _agen() -> typing.AsyncIterator[bytes]:
        yield b"part-1"
        yield b"part-2"  # pragma: no cover

    stream = AsyncIteratorByteStream(_agen())
    ait1 = aiter(stream)
    assert inspect.isasyncgen(ait1)
    assert await anext(ait1) == b"part-1"
    ait2 = aiter(stream)
    with pytest.raises(httpx.StreamConsumed):
        await anext(ait2)
    await stream.aclose()
    assert inspect.getasyncgenstate(ait1) == "AGEN_CLOSED"
    with warnings.catch_warnings():
        warnings.simplefilter("error", ResourceWarning)
        del ait1, ait2, stream
        gc.collect()
