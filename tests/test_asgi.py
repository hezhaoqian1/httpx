import ast
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

import httpx


async def hello_world(scope, receive, send):
    status = 200
    output = b"Hello, World!"
    headers = [(b"content-type", "text/plain"), (b"content-length", str(len(output)))]

    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": output})


async def echo_path(scope, receive, send):
    status = 200
    output = json.dumps({"path": scope["path"]}).encode("utf-8")
    headers = [(b"content-type", "text/plain"), (b"content-length", str(len(output)))]

    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": output})


async def echo_raw_path(scope, receive, send):
    status = 200
    output = json.dumps({"raw_path": scope["raw_path"].decode("ascii")}).encode("utf-8")
    headers = [(b"content-type", "text/plain"), (b"content-length", str(len(output)))]

    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": output})


async def echo_body(scope, receive, send):
    status = 200
    headers = [(b"content-type", "text/plain")]

    await send({"type": "http.response.start", "status": status, "headers": headers})
    more_body = True
    while more_body:
        message = await receive()
        body = message.get("body", b"")
        more_body = message.get("more_body", False)
        await send({"type": "http.response.body", "body": body, "more_body": more_body})


async def echo_headers(scope, receive, send):
    status = 200
    output = json.dumps(
        {"headers": [[k.decode(), v.decode()] for k, v in scope["headers"]]}
    ).encode("utf-8")
    headers = [(b"content-type", "text/plain"), (b"content-length", str(len(output)))]

    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": output})


async def raise_exc(scope, receive, send):
    raise RuntimeError()


async def raise_exc_after_response(scope, receive, send):
    status = 200
    output = b"Hello, World!"
    headers = [(b"content-type", "text/plain"), (b"content-length", str(len(output)))]

    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": output})
    raise RuntimeError()


@pytest.mark.anyio
async def test_asgi_transport():
    async with httpx.ASGITransport(app=hello_world) as transport:
        request = httpx.Request("GET", "http://www.example.com/")
        response = await transport.handle_async_request(request)
        await response.aread()
        assert response.status_code == 200
        assert response.content == b"Hello, World!"


@pytest.mark.anyio
async def test_asgi_transport_no_body():
    async with httpx.ASGITransport(app=echo_body) as transport:
        request = httpx.Request("GET", "http://www.example.com/")
        response = await transport.handle_async_request(request)
        await response.aread()
        assert response.status_code == 200
        assert response.content == b""


@pytest.mark.anyio
async def test_asgi():
    transport = httpx.ASGITransport(app=hello_world)
    async with httpx.AsyncClient(transport=transport) as client:
        response = await client.get("http://www.example.org/")

    assert response.status_code == 200
    assert response.text == "Hello, World!"


@pytest.mark.anyio
async def test_asgi_urlencoded_path():
    transport = httpx.ASGITransport(app=echo_path)
    async with httpx.AsyncClient(transport=transport) as client:
        url = httpx.URL("http://www.example.org/").copy_with(path="/user@example.org")
        response = await client.get(url)

    assert response.status_code == 200
    assert response.json() == {"path": "/user@example.org"}


@pytest.mark.anyio
async def test_asgi_raw_path():
    transport = httpx.ASGITransport(app=echo_raw_path)
    async with httpx.AsyncClient(transport=transport) as client:
        url = httpx.URL("http://www.example.org/").copy_with(path="/user@example.org")
        response = await client.get(url)

    assert response.status_code == 200
    assert response.json() == {"raw_path": "/user@example.org"}


@pytest.mark.anyio
async def test_asgi_raw_path_should_not_include_querystring_portion():
    """
    See https://github.com/encode/httpx/issues/2810
    """
    transport = httpx.ASGITransport(app=echo_raw_path)
    async with httpx.AsyncClient(transport=transport) as client:
        url = httpx.URL("http://www.example.org/path?query")
        response = await client.get(url)

    assert response.status_code == 200
    assert response.json() == {"raw_path": "/path"}


@pytest.mark.anyio
async def test_asgi_upload():
    transport = httpx.ASGITransport(app=echo_body)
    async with httpx.AsyncClient(transport=transport) as client:
        response = await client.post("http://www.example.org/", content=b"example")

    assert response.status_code == 200
    assert response.text == "example"


@pytest.mark.anyio
async def test_asgi_headers():
    transport = httpx.ASGITransport(app=echo_headers)
    async with httpx.AsyncClient(transport=transport) as client:
        response = await client.get("http://www.example.org/")

    assert response.status_code == 200
    assert response.json() == {
        "headers": [
            ["host", "www.example.org"],
            ["accept", "*/*"],
            ["accept-encoding", "gzip, deflate, br, zstd"],
            ["connection", "keep-alive"],
            ["user-agent", f"python-httpx/{httpx.__version__}"],
        ]
    }


@pytest.mark.anyio
async def test_asgi_exc():
    transport = httpx.ASGITransport(app=raise_exc)
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(RuntimeError):
            await client.get("http://www.example.org/")


@pytest.mark.anyio
async def test_asgi_exc_after_response():
    transport = httpx.ASGITransport(app=raise_exc_after_response)
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(RuntimeError):
            await client.get("http://www.example.org/")


@pytest.mark.anyio
async def test_asgi_disconnect_after_response_complete():
    disconnect = False

    async def read_body(scope, receive, send):
        nonlocal disconnect

        status = 200
        headers = [(b"content-type", "text/plain")]

        await send(
            {"type": "http.response.start", "status": status, "headers": headers}
        )
        more_body = True
        while more_body:
            message = await receive()
            more_body = message.get("more_body", False)

        await send({"type": "http.response.body", "body": b"", "more_body": False})

        # The ASGI spec says of the Disconnect message:
        # "Sent to the application when a HTTP connection is closed or if receive is
        # called after a response has been sent."
        # So if receive() is called again, the disconnect message should be received
        message = await receive()
        disconnect = message.get("type") == "http.disconnect"

    transport = httpx.ASGITransport(app=read_body)
    async with httpx.AsyncClient(transport=transport) as client:
        response = await client.post("http://www.example.org/", content=b"example")

    assert response.status_code == 200
    assert disconnect


@pytest.mark.anyio
async def test_asgi_exc_no_raise():
    transport = httpx.ASGITransport(app=raise_exc, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport) as client:
        response = await client.get("http://www.example.org/")

        assert response.status_code == 500


@pytest.mark.anyio
async def test_asgi_sync_request_stream_raises_runtime_error():
    class SyncOnlyStream(httpx.SyncByteStream):
        pass

    transport = httpx.ASGITransport(app=hello_world)
    request = httpx.Request("GET", "http://www.example.org/", stream=SyncOnlyStream())
    with pytest.raises(
        RuntimeError,
        match="Attempted to send a sync request with an ASGITransport instance.",
    ):
        await transport.handle_async_request(request)


@pytest.mark.anyio
async def test_asgi_protocol_violations_raise_and_no_raise_parity():
    async def duplicate_start(scope, receive, send):
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"x-first", b"1")],
            }
        )
        await send({"type": "http.response.start", "status": 201, "headers": []})

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=duplicate_start, raise_app_exceptions=True)
    ) as client:
        with pytest.raises(RuntimeError, match="duplicate 'http.response.start'"):
            await client.get("http://www.example.org/")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=duplicate_start, raise_app_exceptions=False)
    ) as client:
        resp = await client.get("http://www.example.org/")
        assert resp.status_code == 200
        assert resp.headers["x-first"] == "1"

    async def body_before_start(scope, receive, send):
        await send({"type": "http.response.body", "body": b"early"})

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=body_before_start, raise_app_exceptions=True)
    ) as client:
        with pytest.raises(RuntimeError, match="before 'http.response.start'"):
            await client.get("http://www.example.org/")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=body_before_start, raise_app_exceptions=False)
    ) as client:
        resp = await client.get("http://www.example.org/")
        assert resp.status_code == 500
        assert resp.content == b""

    async def extra_body(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"done", "more_body": False})
        await send({"type": "http.response.body", "body": b"extra"})

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=extra_body, raise_app_exceptions=True)
    ) as client:
        with pytest.raises(RuntimeError, match="after response was completed"):
            await client.get("http://www.example.org/")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=extra_body, raise_app_exceptions=False)
    ) as client:
        resp = await client.get("http://www.example.org/")
        assert resp.status_code == 200
        assert resp.content == b"done"

    async def never_started(scope, receive, send):
        return None

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=never_started, raise_app_exceptions=True)
    ) as client:
        with pytest.raises(RuntimeError, match="without starting a response"):
            await client.get("http://www.example.org/")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=never_started, raise_app_exceptions=False)
    ) as client:
        resp = await client.get("http://www.example.org/")
        assert resp.status_code == 500

    async def incomplete_body(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"part1", "more_body": True})

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=incomplete_body, raise_app_exceptions=True)
    ) as client:
        with pytest.raises(RuntimeError, match="without completing the response"):
            await client.get("http://www.example.org/")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=incomplete_body, raise_app_exceptions=False)
    ) as client:
        resp = await client.get("http://www.example.org/")
        assert resp.status_code == 200
        assert resp.content == b"part1"


@pytest.mark.anyio
async def test_asgi_response_start_status_and_headers_validation():
    for bad_status in ("200", True, None):

        async def bad_status_app(scope, receive, send, status=bad_status):
            await send({"type": "http.response.start", "status": status})

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=bad_status_app, raise_app_exceptions=True)
        ) as client:
            with pytest.raises(RuntimeError, match="'status' must be an int"):
                await client.get("http://www.example.org/")

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(
                app=bad_status_app, raise_app_exceptions=False
            )
        ) as client:
            resp = await client.get("http://www.example.org/")
            assert resp.status_code == 500

    # headers=None defaults to empty headers and unknown extension events are ignored
    async def none_headers_app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": None})
        await send({"type": "http.response.body", "body": b"ok"})
        await send({"type": "http.response.trailers", "headers": []})

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=none_headers_app)
    ) as client:
        resp = await client.get("http://www.example.org/")
        assert resp.status_code == 200
        assert resp.headers == httpx.Headers()
        assert resp.content == b"ok"

    bad_headers_cases = [
        ("ab", TypeError),
        (b"ab", TypeError),
        (bytearray(b"ab"), TypeError),
        (memoryview(b"ab"), TypeError),
        (123, TypeError),
        ([(b"only-name",)], ValueError),
    ]
    for bad_headers, exc_type in bad_headers_cases:

        async def bad_headers_app(scope, receive, send, headers=bad_headers):
            await send(
                {"type": "http.response.start", "status": 200, "headers": headers}
            )

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(
                app=bad_headers_app, raise_app_exceptions=True
            )
        ) as client:
            with pytest.raises(exc_type):
                await client.get("http://www.example.org/")

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(
                app=bad_headers_app, raise_app_exceptions=False
            )
        ) as client:
            resp = await client.get("http://www.example.org/")
            assert resp.status_code == 500
            assert resp.content == b""


@pytest.mark.anyio
async def test_asgi_response_body_validation_and_snapshot_get_and_head():
    class _BytesSub(bytes):
        pass

    async def mutable_body_app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        buf1 = bytearray(b"hello ")
        await send({"type": "http.response.body", "body": buf1, "more_body": True})
        buf1[:] = b"XXXXXX"
        buf2 = bytearray(b"world")
        await send(
            {
                "type": "http.response.body",
                "body": memoryview(buf2),
                "more_body": True,
            }
        )
        buf2[:] = b"YYYYY"
        await send(
            {
                "type": "http.response.body",
                "body": _BytesSub(b"!"),
                "more_body": False,
            }
        )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=mutable_body_app)
    ) as client:
        get_resp = await client.get("http://www.example.org/")
        assert get_resp.status_code == 200
        assert get_resp.content == b"hello world!"

        head_resp = await client.head("http://www.example.org/")
        assert head_resp.status_code == 200
        assert head_resp.content == b""

    for bad_body in ("text", None, 123):

        async def bad_body_app(scope, receive, send, body=bad_body):
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send(
                {"type": "http.response.body", "body": b"ok:", "more_body": True}
            )
            await send({"type": "http.response.body", "body": body, "more_body": False})

        for method in ("GET", "HEAD"):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(
                    app=bad_body_app, raise_app_exceptions=True
                )
            ) as client:
                with pytest.raises(TypeError, match="'body' must be bytes"):
                    await client.request(method, "http://www.example.org/")

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(
                    app=bad_body_app, raise_app_exceptions=False
                )
            ) as client:
                resp = await client.request(method, "http://www.example.org/")
                assert resp.status_code == 200
                assert resp.content == (b"ok:" if method == "GET" else b"")


def test_asgi_protocol_guards_in_optimized_mode_subprocess():
    asgi_path = Path(httpx._transports.asgi.__file__).resolve()
    tree = ast.parse(asgi_path.read_text(encoding="utf-8"))
    assert [n for n in ast.walk(tree) if isinstance(n, ast.Assert)] == []

    httpx_file = Path(httpx.__file__).resolve()
    worktree_root = httpx_file.parent.parent
    script = textwrap.dedent(
        """
        from pathlib import Path
        import anyio
        import httpx

        if __debug__:
            raise SystemExit("Expected python -O (__debug__ is True)")

        expected = Path(__EXPECTED_HTTPX__).resolve()
        actual = Path(httpx.__file__).resolve()
        if actual != expected:
            raise SystemExit(f"Imported wrong httpx: {actual} != {expected}")

        class SyncOnly(httpx.SyncByteStream):
            pass

        async def _verify():
            async def ok_app(scope, receive, send):
                await send({"type": "http.response.start", "status": 200})
                await send({"type": "http.response.body", "body": b"ok"})

            t = httpx.ASGITransport(app=ok_app)
            try:
                await t.handle_async_request(
                    httpx.Request("GET", "http://example.com/", stream=SyncOnly())
                )
            except RuntimeError:
                pass
            else:
                raise SystemExit("Sync stream accepted under -O")

            async def noop_app(scope, receive, send):
                return None

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=noop_app, raise_app_exceptions=True)
            ) as client:
                try:
                    await client.get("http://example.com/")
                except RuntimeError:
                    pass
                else:
                    raise SystemExit("Unstarted response accepted under -O")

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=noop_app, raise_app_exceptions=False)
            ) as client:
                r = await client.get("http://example.com/")
                if r.status_code != 500:
                    raise SystemExit(f"Expected 500 under -O, got {r.status_code}")

            async def bad_hdr_app(scope, receive, send):
                await send(
                    {"type": "http.response.start", "status": 200, "headers": "ab"}
                )

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(
                    app=bad_hdr_app, raise_app_exceptions=False
                )
            ) as client:
                r = await client.get("http://example.com/")
                if r.status_code != 500:
                    raise SystemExit(f"Bad headers expected 500, got {r.status_code}")

        for backend in ("asyncio", "trio"):
            anyio.run(_verify, backend=backend)

        print("OK")
        """
    ).replace("__EXPECTED_HTTPX__", repr(str(httpx_file)))

    env = os.environ.copy()
    existing_pythonpath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        f"{worktree_root}{os.pathsep}{existing_pythonpath}"
        if existing_pythonpath
        else str(worktree_root)
    )

    proc = subprocess.run(
        [sys.executable, "-O", "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
    assert proc.stdout.strip() == "OK"
