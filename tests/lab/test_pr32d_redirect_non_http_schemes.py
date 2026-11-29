from __future__ import annotations

import ast
import os
import subprocess
import sys
import textwrap
import typing
from pathlib import Path

import pytest

import httpx
from httpx._client import _has_explicit_port


class _TrackedSyncStream(httpx.SyncByteStream):
    def __init__(self, body: bytes) -> None:
        self._body = body
        self.closed = 0

    def __iter__(self) -> typing.Iterator[bytes]:
        yield self._body

    def close(self) -> None:
        self.closed += 1


class _TrackedAsyncStream(httpx.AsyncByteStream):
    def __init__(self, body: bytes) -> None:
        self._body = body
        self.closed = 0

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        yield self._body

    async def aclose(self) -> None:
        self.closed += 1


@pytest.mark.anyio
async def test_redirect_non_http_schemes_follow_false_preserves_uri_parity() -> None:
    cases = (
        ("mailto:help@example.com", "mailto:help@example.com", "mailto"),
        ("data:text/plain,hello", "data:text/plain,hello", "data"),
        ("urn:isbn:0451450523", "urn:isbn:0451450523", "urn"),
        ("tel:+1-816-555-1212", "tel:+1-816-555-1212", "tel"),
        ("file:///etc/passwd", "file:/etc/passwd", "file"),
        ("ftp:///pub/file", "ftp:/pub/file", "ftp"),
    )
    sensitive_headers = {
        "Authorization": "Bearer topsecret",
        "Proxy-Authorization": "Basic dXNlcjpwYXNz",
        "Cookie": "sid=secret",
    }

    for location, expected_url, expected_scheme in cases:

        def _handler(request: httpx.Request, loc: str = location) -> httpx.Response:
            return httpx.Response(302, headers={"Location": loc})

        with httpx.Client(
            transport=httpx.MockTransport(_handler), trust_env=False
        ) as client:
            resp = client.get(
                "https://example.com/start",
                headers=sensitive_headers,
                follow_redirects=False,
            )
            assert resp.status_code == 302
            assert resp.next_request is not None
            assert str(resp.next_request.url) == expected_url
            assert resp.next_request.url.scheme == expected_scheme
            assert resp.next_request.url.host == ""
            assert "authorization" not in resp.next_request.headers
            assert "proxy-authorization" not in resp.next_request.headers
            assert "cookie" not in resp.next_request.headers

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_handler), trust_env=False
        ) as aclient:
            aresp = await aclient.get(
                "https://example.com/start",
                headers=sensitive_headers,
                follow_redirects=False,
            )
            assert aresp.status_code == 302
            assert aresp.next_request is not None
            assert str(aresp.next_request.url) == expected_url
            assert aresp.next_request.url.scheme == expected_scheme
            assert aresp.next_request.url.host == ""
            assert "authorization" not in aresp.next_request.headers
            assert "proxy-authorization" not in aresp.next_request.headers
            assert "cookie" not in aresp.next_request.headers


@pytest.mark.anyio
async def test_redirect_non_http_schemes_follow_true_unsupported_protocol() -> None:
    for location in ("mailto:help@example.com", "file:///etc/passwd"):
        sync_stream = _TrackedSyncStream(b"redirecting")

        def _sync_handler(
            request: httpx.Request,
            loc: str = location,
            stream: _TrackedSyncStream = sync_stream,
        ) -> httpx.Response:
            return httpx.Response(302, headers={"Location": loc}, stream=stream)

        with httpx.Client(
            mounts={"https://example.com": httpx.MockTransport(_sync_handler)},
            trust_env=False,
        ) as client:
            with pytest.raises(httpx.UnsupportedProtocol):
                client.get("https://example.com/start", follow_redirects=True)
        assert sync_stream.closed == 1

        async_stream = _TrackedAsyncStream(b"redirecting")

        async def _async_handler(
            request: httpx.Request,
            loc: str = location,
            stream: _TrackedAsyncStream = async_stream,
        ) -> httpx.Response:
            return httpx.Response(302, headers={"Location": loc}, stream=stream)

        async with httpx.AsyncClient(
            mounts={"https://example.com": httpx.MockTransport(_async_handler)},
            trust_env=False,
        ) as aclient:
            with pytest.raises(httpx.UnsupportedProtocol):
                await aclient.get("https://example.com/start", follow_redirects=True)
        assert async_stream.closed == 1


@pytest.mark.anyio
async def test_redirect_http_https_hostless_issue_771_preserved_parity() -> None:
    cases = (
        (
            "https://example.com:8443/start",
            "HTTPS://:443/next",
            "https://example.com/next",
        ),
        (
            "http://example.com:8080/start",
            "HTTP:///next",
            "http://example.com:8080/next",
        ),
        (
            "https://example.com:8443/start",
            "https:///next",
            "https://example.com:8443/next",
        ),
        (
            "https://example.com/start",
            "https:/relative",
            "https://example.com/relative",
        ),
        (
            "https://[2001:db8::1]:8443/a",
            "https:///b",
            "https://[2001:db8::1]:8443/b",
        ),
        (
            "http://example.com:8080/start",
            "http://:80/default-port",
            "http://example.com/default-port",
        ),
    )

    for start_url, location, expected in cases:

        def _handler(request: httpx.Request, loc: str = location) -> httpx.Response:
            return httpx.Response(302, headers={"Location": loc})

        with httpx.Client(
            transport=httpx.MockTransport(_handler), trust_env=False
        ) as client:
            resp = client.get(start_url, follow_redirects=False)
            assert resp.next_request is not None
            assert str(resp.next_request.url) == expected

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_handler), trust_env=False
        ) as aclient:
            aresp = await aclient.get(start_url, follow_redirects=False)
            assert aresp.next_request is not None
            assert str(aresp.next_request.url) == expected


def test_has_explicit_port_and_zero_asserts_in_optimized_mode() -> None:
    for with_port in (
        "https://:443/next",
        "http://:80/b",
        "https://user:pass@:443/b",
        "http://example.com:8080/x",
    ):
        assert _has_explicit_port(with_port) is True

    for without_port in (
        "https:///next",
        "https:/relative",
        "http://:/same",
        "https://user:pass@/b",
        "mailto:help@example.com",
        "",
    ):
        assert _has_explicit_port(without_port) is False

    client_path = Path(httpx._client.__file__).resolve()
    tree = ast.parse(client_path.read_text(encoding="utf-8"))
    asserts = [node for node in ast.walk(tree) if isinstance(node, ast.Assert)]
    assert asserts == []

    httpx_file = Path(httpx.__file__).resolve()
    worktree_root = httpx_file.parent.parent
    script = textwrap.dedent(
        """
        from pathlib import Path
        import anyio
        import httpx
        from httpx._client import _has_explicit_port

        if __debug__:
            raise SystemExit("Expected python -O (__debug__ is True)")

        expected = Path(__EXPECTED_HTTPX__).resolve()
        actual = Path(httpx.__file__).resolve()
        if actual != expected:
            raise SystemExit(f"Imported wrong httpx: {actual} != {expected}")

        if not _has_explicit_port("https://:443/next"):
            raise SystemExit("Expected True for https://:443/next")
        if _has_explicit_port("https:///next"):
            raise SystemExit("Expected False for https:///next")

        for loc, want in (
            ("mailto:help@example.com", "mailto:help@example.com"),
            ("file:///etc/passwd", "file:/etc/passwd"),
        ):
            def handler(request, loc=loc):
                return httpx.Response(302, headers={"Location": loc})

            with httpx.Client(
                transport=httpx.MockTransport(handler), trust_env=False
            ) as sc:
                r = sc.get("https://example.com/start", follow_redirects=False)
                if r.next_request is None or str(r.next_request.url) != want:
                    raise SystemExit(f"Sync mismatch for {loc}: {r.next_request}")

            async def _check_async(loc=loc, want=want):
                def ahandler(request):
                    return httpx.Response(302, headers={"Location": loc})

                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(ahandler), trust_env=False
                ) as ac:
                    ar = await ac.get(
                        "https://example.com/start", follow_redirects=False
                    )
                    if ar.next_request is None or str(ar.next_request.url) != want:
                        raise SystemExit(f"Async mismatch for {loc}: {ar.next_request}")

            for backend in ("asyncio", "trio"):
                anyio.run(_check_async, backend=backend)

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
