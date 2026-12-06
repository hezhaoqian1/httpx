from __future__ import annotations

import typing

import pytest

import httpx


@pytest.mark.parametrize("status_code", [301, 302, 303])
@pytest.mark.anyio
async def test_pr71e_finding1_strip_extended_body_headers_on_redirect_to_get(
    status_code: int,
) -> None:
    stripped_names = (
        "repr-digest",
        "digest",
        "trailer",
        "content-disposition",
        "last-modified",
    )
    req_headers = {
        "Repr-Digest": "sha-256=:abc:",
        "Digest": "SHA-256=abc",
        "Trailer": "X-Checksum",
        "Content-Disposition": 'attachment; filename="secret.pdf"',
        "Last-Modified": "Wed, 21 Oct 2015 07:28:00 GMT",
        "Want-Repr-Digest": "sha-256=10",
        "Want-Content-Digest": "sha-256=10",
    }

    seen_sync: list[httpx.Request] = []

    def _sync_handler(request: httpx.Request) -> httpx.Response:
        seen_sync.append(request)
        if len(seen_sync) == 1:
            return httpx.Response(
                status_code, headers={"Location": "https://b.example/target"}
            )
        return httpx.Response(200)

    with httpx.Client(
        transport=httpx.MockTransport(_sync_handler), follow_redirects=True
    ) as sc:
        r = sc.post("https://a.example/upload", content=b"secret", headers=req_headers)
        assert r.status_code == 200
    assert len(seen_sync) == 2
    assert seen_sync[1].method == "GET"
    for name in stripped_names:
        assert name not in seen_sync[1].headers
    assert seen_sync[1].headers["want-repr-digest"] == "sha-256=10"
    assert seen_sync[1].headers["want-content-digest"] == "sha-256=10"

    seen_async: list[httpx.Request] = []

    def _async_handler(request: httpx.Request) -> httpx.Response:
        seen_async.append(request)
        if len(seen_async) == 1:
            return httpx.Response(
                status_code, headers={"Location": "https://b.example/target"}
            )
        return httpx.Response(200)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_async_handler), follow_redirects=True
    ) as ac:
        ra = await ac.post(
            "https://a.example/upload", content=b"secret", headers=req_headers
        )
        assert ra.status_code == 200
    assert len(seen_async) == 2
    assert seen_async[1].method == "GET"
    for name in stripped_names:
        assert name not in seen_async[1].headers
    assert seen_async[1].headers["want-repr-digest"] == "sha-256=10"
    assert seen_async[1].headers["want-content-digest"] == "sha-256=10"

    # 307/308 preserve POST and all representation/framing headers.
    if status_code == 302:
        seen_307: list[httpx.Request] = []

        def _h307(request: httpx.Request) -> httpx.Response:
            seen_307.append(request)
            if len(seen_307) == 1:
                return httpx.Response(
                    307, headers={"Location": "https://a.example/retry"}
                )
            return httpx.Response(200)

        with httpx.Client(
            transport=httpx.MockTransport(_h307), follow_redirects=True
        ) as sc:
            sc.post("https://a.example/upload", content=b"secret", headers=req_headers)
        assert seen_307[1].method == "POST"
        for name in stripped_names:
            assert name in seen_307[1].headers


@pytest.mark.anyio
async def test_pr71e_finding2_head_303_strips_body_and_no_asgi_crash() -> None:
    # 1. Sync & Async HEAD -> 303 -> HEAD clears body and body headers across origins.
    seen_sync: list[httpx.Request] = []

    def _sync_h(request: httpx.Request) -> httpx.Response:
        seen_sync.append(request)
        if len(seen_sync) == 1:
            return httpx.Response(303, headers={"Location": "https://b.example/2"})
        return httpx.Response(200)

    hdrs = {
        "Content-Type": "application/json",
        "Content-Encoding": "gzip",
        "Repr-Digest": "sha-256=:abc:",
        "Expect": "100-continue",
    }
    with httpx.Client(
        transport=httpx.MockTransport(_sync_h), follow_redirects=True
    ) as sc:
        rs = sc.send(
            httpx.Request(
                "HEAD", "https://a.example/1", content=b"secret", headers=hdrs
            )
        )
        assert rs.status_code == 200
    assert seen_sync[1].method == "HEAD"
    assert seen_sync[1].read() == b""
    for k in (
        "content-length",
        "content-type",
        "content-encoding",
        "repr-digest",
        "expect",
    ):
        assert k not in seen_sync[1].headers

    seen_async: list[httpx.Request] = []

    def _async_h(request: httpx.Request) -> httpx.Response:
        seen_async.append(request)
        if len(seen_async) == 1:
            return httpx.Response(303, headers={"Location": "https://b.example/2"})
        return httpx.Response(200)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_async_h), follow_redirects=True
    ) as ac:
        ra = await ac.send(
            httpx.Request(
                "HEAD", "https://a.example/1", content=b"secret", headers=hdrs
            )
        )
        assert ra.status_code == 200
    assert seen_async[1].method == "HEAD"
    assert await seen_async[1].aread() == b""
    for k in (
        "content-length",
        "content-type",
        "content-encoding",
        "repr-digest",
        "expect",
    ):
        assert k not in seen_async[1].headers

    # 2. ASGITransport HEAD -> 303 -> HEAD with custom AsyncByteStream succeeds
    #    without StreamClosed crash and closes the hop-1 stream once.
    class _TrackedAsync(httpx.AsyncByteStream):
        def __init__(self) -> None:
            self.closed = 0

        async def __aiter__(self) -> typing.AsyncIterator[bytes]:
            yield b"secret"  # pragma: no cover

        async def aclose(self) -> None:
            self.closed += 1

    hop2_bodies: list[bytes] = []

    async def _asgi_app(
        scope: typing.MutableMapping[str, typing.Any],
        receive: typing.Callable[
            [], typing.Awaitable[typing.MutableMapping[str, typing.Any]]
        ],
        send: typing.Callable[
            [typing.MutableMapping[str, typing.Any]], typing.Awaitable[None]
        ],
    ) -> None:
        if scope["path"] == "/1":
            await send(
                {
                    "type": "http.response.start",
                    "status": 303,
                    "headers": [(b"location", b"/2")],
                }
            )
            await send({"type": "http.response.body", "body": b""})
        else:
            msg = await receive()
            hop2_bodies.append(msg["body"])
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b""})

    s = _TrackedAsync()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_asgi_app), follow_redirects=True
    ) as ac:
        r_asgi = await ac.send(httpx.Request("HEAD", "https://a.example/1", content=s))
        assert r_asgi.status_code == 200
    assert s.closed == 1
    assert hop2_bodies == [b""]


@pytest.mark.parametrize("encoding", ["cp037", "utf-16", "utf-16-le", "utf-32"])
@pytest.mark.anyio
async def test_pr71e_finding4_mixed_bytes_str_digest_and_host_under_non_ascii_enc(
    encoding: str,
) -> None:
    # (b"Authorization", "Digest ...") produces raw ASCII key + non-ASCII encoded value.
    # Must be stripped on both HTTP->HTTPS upgrade and same-origin redirect,
    # while preserving (b"Authorization", "Basic ...") on both.
    for start_url, loc in (
        ("http://a.example/1", "https://a.example/2"),
        ("http://[0:0::1]/1", "http://[::1]/2"),
    ):
        headers_sync = httpx.Headers(
            typing.cast(
                typing.Any,
                [
                    (b"Host", "[0:0::1]" if "[0:0::1]" in start_url else "a.example"),
                    (b"Authorization", "Digest realm=r"),
                    (b"Authorization", "DigestX keepme"),
                    (b"Authorization", "Basic dXNlcjpwYXNz"),
                ],
            ),
            encoding=encoding,
        )
        seen_s: list[httpx.Request] = []

        def _hs(
            request: httpx.Request,
            target: str = loc,
            captured: list[httpx.Request] = seen_s,
        ) -> httpx.Response:
            captured.append(request)
            if len(captured) == 1:
                return httpx.Response(302, headers={"Location": target})
            return httpx.Response(200)

        with httpx.Client(
            transport=httpx.MockTransport(_hs), follow_redirects=True
        ) as sc:
            rs = sc.send(httpx.Request("GET", start_url, headers=headers_sync))
            assert rs.status_code == 200
        auth_raw_s = [
            v for k, v in seen_s[1].headers.raw if k.lower() == b"authorization"
        ]
        assert auth_raw_s == [
            "DigestX keepme".encode(encoding),
            "Basic dXNlcjpwYXNz".encode(encoding),
        ]
        if "[0:0::1]" in start_url:
            assert (b"Host", "[0:0::1]".encode(encoding)) not in seen_s[1].headers.raw

        headers_async = httpx.Headers(
            typing.cast(
                typing.Any,
                [
                    (b"Host", "[0:0::1]" if "[0:0::1]" in start_url else "a.example"),
                    (b"Authorization", "Digest realm=r"),
                    (b"Authorization", "DigestX keepme"),
                    (b"Authorization", "Basic dXNlcjpwYXNz"),
                ],
            ),
            encoding=encoding,
        )
        seen_a: list[httpx.Request] = []

        def _ha(
            request: httpx.Request,
            target: str = loc,
            captured: list[httpx.Request] = seen_a,
        ) -> httpx.Response:
            captured.append(request)
            if len(captured) == 1:
                return httpx.Response(302, headers={"Location": target})
            return httpx.Response(200)

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_ha), follow_redirects=True
        ) as ac:
            ra = await ac.send(httpx.Request("GET", start_url, headers=headers_async))
            assert ra.status_code == 200
        auth_raw_a = [
            v for k, v in seen_a[1].headers.raw if k.lower() == b"authorization"
        ]
        assert auth_raw_a == [
            "DigestX keepme".encode(encoding),
            "Basic dXNlcjpwYXNz".encode(encoding),
        ]
        if "[0:0::1]" in start_url:
            assert (b"Host", "[0:0::1]".encode(encoding)) not in seen_a[1].headers.raw


@pytest.mark.parametrize("encoding", ["utf-8", "ascii", None])
@pytest.mark.parametrize("follow_redirects", [True, False])
@pytest.mark.anyio
async def test_pr71e_finding5_obs_text_authorization_bytes_no_decode_error_on_redirect(
    encoding: str | None,
    follow_redirects: bool,
) -> None:
    raw_headers: list[tuple[bytes, bytes]] = [
        (b"Authorization", b"Digest realm=\xff"),
        (b"Authorization", b"Basic \xff"),
    ]
    if encoding is not None:
        raw_headers.insert(0, (b"Host", b"custom\xff.example"))
    hdrs = httpx.Headers(raw_headers, encoding=encoding)

    def _netloc_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/1":
            return httpx.Response(302, headers={"Location": "http://[::1]/2"})
        return httpx.Response(200)

    expected_host = b"[::1]" if encoding is None else b"custom\xff.example"

    with httpx.Client(transport=httpx.MockTransport(_netloc_handler)) as sc:
        rs = sc.send(
            httpx.Request("GET", "http://[0:0::1]/1", headers=hdrs),
            follow_redirects=follow_redirects,
        )
        hop2_req_s = rs.request if follow_redirects else rs.next_request
        assert hop2_req_s is not None
        assert [
            v for k, v in hop2_req_s.headers.raw if k.lower() == b"authorization"
        ] == [b"Basic \xff"]
        assert [v for k, v in hop2_req_s.headers.raw if k.lower() == b"host"] == [
            expected_host
        ]

    async with httpx.AsyncClient(transport=httpx.MockTransport(_netloc_handler)) as ac:
        ra = await ac.send(
            httpx.Request("GET", "http://[0:0::1]/1", headers=hdrs),
            follow_redirects=follow_redirects,
        )
        hop2_req_a = ra.request if follow_redirects else ra.next_request
        assert hop2_req_a is not None
        assert [
            v for k, v in hop2_req_a.headers.raw if k.lower() == b"authorization"
        ] == [b"Basic \xff"]
        assert [v for k, v in hop2_req_a.headers.raw if k.lower() == b"host"] == [
            expected_host
        ]
