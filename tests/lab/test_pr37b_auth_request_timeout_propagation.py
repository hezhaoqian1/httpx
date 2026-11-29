from __future__ import annotations

import socket
import threading
import time
import typing

import pytest

import httpx


class _RefreshTokenAuth(httpx.Auth):
    def __init__(
        self,
        token_url: str,
        *,
        token_extensions: dict[str, typing.Any] | None = None,
    ) -> None:
        self._token_url = token_url
        self._token_extensions = token_extensions

    def auth_flow(
        self, request: httpx.Request
    ) -> typing.Generator[httpx.Request, httpx.Response, None]:
        response = yield request
        assert response.status_code == 401
        token_request = httpx.Request(
            "POST",
            self._token_url,
            extensions=self._token_extensions,
        )
        token_response = yield token_request
        token = token_response.text
        retry_request = httpx.Request(
            request.method,
            request.url,
            headers={"Authorization": f"Bearer {token}"},
        )
        yield retry_request


class _LoopbackRefreshAuth(httpx.Auth):
    def __init__(self, token_url: str) -> None:
        self._token_url = token_url

    def auth_flow(
        self, request: httpx.Request
    ) -> typing.Generator[httpx.Request, httpx.Response, None]:
        response = yield request
        assert response.status_code == 401
        yield httpx.Request("POST", self._token_url)


def _start_slow_token_server() -> tuple[int, threading.Event, threading.Thread]:
    server_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server_sock.bind(("127.0.0.1", 0))
    server_sock.listen(4)
    port = int(server_sock.getsockname()[1])
    stop_event = threading.Event()

    def _serve() -> None:
        try:
            with server_sock:
                conn1, _ = server_sock.accept()
                with conn1:
                    conn1.recv(4096)
                    conn1.sendall(
                        b"HTTP/1.1 401 Unauthorized\r\n"
                        b"Content-Length: 0\r\n"
                        b"Connection: close\r\n\r\n"
                    )
                conn2, _ = server_sock.accept()
                with conn2:
                    conn2.recv(4096)
                    if not stop_event.wait(2.0):  # pragma: no cover
                        conn2.sendall(
                            b"HTTP/1.1 200 OK\r\n"
                            b"Content-Length: 2\r\n"
                            b"Connection: close\r\n\r\nok"
                        )
        except OSError:  # pragma: no cover
            pass

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    return port, stop_event, thread


@pytest.mark.anyio
async def test_pr37b_mock_auth_and_function_auth_timeout_propagation() -> None:
    client_timeout = httpx.Timeout(3.25)
    expected_timeout = client_timeout.as_dict()

    # 1. RefreshTokenAuth + redirect on /token-redirect + request event hooks
    def make_handler() -> tuple[
        list[tuple[str, typing.Any]],
        typing.Callable[[httpx.Request], httpx.Response],
    ]:
        seen: list[tuple[str, typing.Any]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append((str(request.url), request.extensions.get("timeout")))
            path = request.url.path
            if path == "/resource":
                if request.headers.get("Authorization") == "Bearer fresh-tok":
                    return httpx.Response(200, text="authorized")
                return httpx.Response(401, text="expired")
            if path == "/token-redirect":
                return httpx.Response(307, headers={"Location": "/token"})
            assert path == "/token"
            return httpx.Response(200, text="fresh-tok")

        return seen, handler

    # Sync RefreshTokenAuth + request hook
    seen_sync, handler_sync = make_handler()
    hook_sync: list[tuple[str, typing.Any]] = []

    def sync_hook(request: httpx.Request) -> None:
        hook_sync.append((str(request.url), request.extensions.get("timeout")))

    with httpx.Client(
        transport=httpx.MockTransport(handler_sync),
        timeout=client_timeout,
        follow_redirects=True,
        event_hooks={"request": [sync_hook]},
        auth=_RefreshTokenAuth("https://auth.test/token-redirect"),
        trust_env=False,
    ) as client:
        r = client.get("https://api.test/resource")
    assert r.status_code == 200
    assert r.text == "authorized"
    expected_log = [
        ("https://api.test/resource", expected_timeout),
        ("https://auth.test/token-redirect", expected_timeout),
        ("https://auth.test/token", expected_timeout),
        ("https://api.test/resource", expected_timeout),
    ]
    assert seen_sync == expected_log
    assert hook_sync == expected_log

    # Async RefreshTokenAuth + async request hook
    seen_async, handler_async = make_handler()
    hook_async: list[tuple[str, typing.Any]] = []

    async def async_hook(request: httpx.Request) -> None:
        hook_async.append((str(request.url), request.extensions.get("timeout")))

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler_async),
        timeout=client_timeout,
        follow_redirects=True,
        event_hooks={"request": [async_hook]},
        auth=_RefreshTokenAuth("https://auth.test/token-redirect"),
        trust_env=False,
    ) as aclient:
        ar = await aclient.get("https://api.test/resource")
    assert ar.status_code == 200
    assert ar.text == "authorized"
    assert seen_async == expected_log
    assert hook_async == expected_log

    # 2. FunctionAuth returning a brand-new Request inherits client.timeout
    def rebuild_request_auth(request: httpx.Request) -> httpx.Request:
        return httpx.Request(
            request.method,
            request.url,
            headers={"Authorization": "Bearer fresh-tok"},
        )

    seen_fn_s, handler_fn_s = make_handler()
    hook_fn_s: list[typing.Any] = []
    with httpx.Client(
        transport=httpx.MockTransport(handler_fn_s),
        timeout=client_timeout,
        event_hooks={
            "request": [lambda req: hook_fn_s.append(req.extensions.get("timeout"))]
        },
        auth=rebuild_request_auth,
        trust_env=False,
    ) as client:
        rf = client.get("https://api.test/resource")
    assert rf.status_code == 200
    assert seen_fn_s == [("https://api.test/resource", expected_timeout)]
    assert hook_fn_s == [expected_timeout]

    seen_fn_a, handler_fn_a = make_handler()
    hook_fn_a: list[typing.Any] = []

    async def async_fn_hook(req: httpx.Request) -> None:
        hook_fn_a.append(req.extensions.get("timeout"))

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler_fn_a),
        timeout=client_timeout,
        event_hooks={"request": [async_fn_hook]},
        auth=rebuild_request_auth,
        trust_env=False,
    ) as aclient:
        arf = await aclient.get("https://api.test/resource")
    assert arf.status_code == 200
    assert seen_fn_a == [("https://api.test/resource", expected_timeout)]
    assert hook_fn_a == [expected_timeout]

    # 3. Explicit per-request timeout on yielded Auth request is NEVER clobbered
    for explicit_timeout in (
        httpx.Timeout(2.5).as_dict(),
        httpx.Timeout(None).as_dict(),
    ):
        seen_exp_s, handler_exp_s = make_handler()
        with httpx.Client(
            transport=httpx.MockTransport(handler_exp_s),
            timeout=client_timeout,
            auth=_RefreshTokenAuth(
                "https://auth.test/token",
                token_extensions={"timeout": explicit_timeout},
            ),
            trust_env=False,
        ) as client:
            re = client.get("https://api.test/resource")
        assert re.status_code == 200
        assert seen_exp_s == [
            ("https://api.test/resource", expected_timeout),
            ("https://auth.test/token", explicit_timeout),
            ("https://api.test/resource", expected_timeout),
        ]

        seen_exp_a, handler_exp_a = make_handler()
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler_exp_a),
            timeout=client_timeout,
            auth=_RefreshTokenAuth(
                "https://auth.test/token",
                token_extensions={"timeout": explicit_timeout},
            ),
            trust_env=False,
        ) as aclient:
            are = await aclient.get("https://api.test/resource")
        assert are.status_code == 200
        assert seen_exp_a == [
            ("https://api.test/resource", expected_timeout),
            ("https://auth.test/token", explicit_timeout),
            ("https://api.test/resource", expected_timeout),
        ]


@pytest.mark.anyio
async def test_pr37b_loopback_auth_token_request_honors_client_read_timeout() -> None:
    # Sync Client against ephemeral 127.0.0.1:0 slow /token server
    port_s, stop_s, thread_s = _start_slow_token_server()
    try:
        with httpx.Client(
            timeout=0.1,
            auth=_LoopbackRefreshAuth(f"http://127.0.0.1:{port_s}/token"),
            trust_env=False,
        ) as client:
            t0 = time.monotonic()
            with pytest.raises(httpx.ReadTimeout):
                client.get(f"http://127.0.0.1:{port_s}/protected")
            assert time.monotonic() - t0 < 1.0
    finally:
        stop_s.set()
        thread_s.join(timeout=2.0)

    # AsyncClient against ephemeral 127.0.0.1:0 slow /token server (asyncio + trio)
    port_a, stop_a, thread_a = _start_slow_token_server()
    try:
        async with httpx.AsyncClient(
            timeout=0.1,
            auth=_LoopbackRefreshAuth(f"http://127.0.0.1:{port_a}/token"),
            trust_env=False,
        ) as aclient:
            t0 = time.monotonic()
            with pytest.raises(httpx.ReadTimeout):
                await aclient.get(f"http://127.0.0.1:{port_a}/protected")
            assert time.monotonic() - t0 < 1.0
    finally:
        stop_a.set()
        thread_a.join(timeout=2.0)
