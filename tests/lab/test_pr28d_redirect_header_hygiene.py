from __future__ import annotations

import typing

import pytest

import httpx

_BODY_HEADERS = (
    "expect",
    "content-md5",
    "content-range",
    "content-digest",
    "content-length",
    "content-type",
    "content-encoding",
    "content-language",
    "content-location",
)


def _make_redirect_handler(
    *,
    status_code: int,
    location: str,
    seen: list[tuple[str, list[tuple[bytes, bytes]], bytes]],
) -> typing.Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        body = request.read()
        seen.append((request.method, list(request.headers.raw), body))
        if request.url.path == "/start":
            return httpx.Response(status_code, headers={"Location": location})
        return httpx.Response(200, text="ok")

    return handler


def _make_async_redirect_transport(
    *,
    status_code: int,
    location: str,
    seen: list[tuple[str, list[tuple[bytes, bytes]], bytes]],
) -> httpx.AsyncBaseTransport:
    class _Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            body = await request.aread()
            seen.append((request.method, list(request.headers.raw), body))
            if request.url.path == "/start":
                return httpx.Response(status_code, headers={"Location": location})
            return httpx.Response(200, text="ok")

    return _Transport()


def _header_names(raw_headers: list[tuple[bytes, bytes]]) -> set[str]:
    return {name.decode("ascii").lower() for name, _ in raw_headers}


@pytest.mark.anyio
@pytest.mark.parametrize(
    "method,status_code",
    [
        ("POST", 301),
        ("POST", 302),
        ("PUT", 302),
        ("PATCH", 302),
        ("POST", 303),
        ("PUT", 303),
        ("PATCH", 303),
    ],
)
@pytest.mark.parametrize(
    "location",
    [
        "/target",
        "https://other.example.test/target",
    ],
    ids=["same-origin", "cross-origin"],
)
async def test_pr28d_method_switch_to_get_strips_body_and_expect_headers_parity(
    method: str,
    status_code: int,
    location: str,
) -> None:
    # Include mixed-case and duplicate body/expectation headers plus unrelated header
    req_headers = httpx.Headers(
        [
            ("Expect", "100-continue"),
            ("EXPECT", "100-continue"),
            ("Content-MD5", "Q2hlY2sgSW50ZWdyaXR5IQ=="),
            ("content-md5", "ZHVwbGljYXRl"),
            ("Content-Range", "bytes 0-3/4"),
            ("content-range", "bytes 0-3/4"),
            ("Content-Digest", "sha-256=:AAAA:"),
            ("Content-Type", "application/octet-stream"),
            ("Content-Encoding", "identity"),
            ("Content-Language", "en"),
            ("Content-Location", "/orig"),
            ("X-Trace", "keep-me"),
        ]
    )

    sync_seen: list[tuple[str, list[tuple[bytes, bytes]], bytes]] = []
    with httpx.Client(
        transport=httpx.MockTransport(
            _make_redirect_handler(
                status_code=status_code, location=location, seen=sync_seen
            )
        ),
        follow_redirects=True,
        trust_env=False,
    ) as sc:
        sr = sc.request(
            method,
            "https://origin.example.test/start",
            headers=req_headers,
            content=b"data",
        )

    async_seen: list[tuple[str, list[tuple[bytes, bytes]], bytes]] = []
    async with httpx.AsyncClient(
        transport=_make_async_redirect_transport(
            status_code=status_code, location=location, seen=async_seen
        ),
        follow_redirects=True,
        trust_env=False,
    ) as ac:
        ar = await ac.request(
            method,
            "https://origin.example.test/start",
            headers=req_headers,
            content=b"data",
        )

    assert sr.status_code == ar.status_code == 200
    assert len(sync_seen) == len(async_seen) == 2

    for hop_method, hop_headers, hop_body in (sync_seen[1], async_seen[1]):
        assert hop_method == "GET"
        assert hop_body == b""
        names = _header_names(hop_headers)
        for stripped in _BODY_HEADERS:
            assert stripped not in names, (
                f"{stripped!r} leaked on {method} {status_code} -> GET"
            )
        assert "x-trace" in names


@pytest.mark.anyio
@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH"])
@pytest.mark.parametrize("status_code", [307, 308])
async def test_pr28d_307_308_preserves_body_and_expect_headers_parity(
    method: str,
    status_code: int,
) -> None:
    req_headers = {
        "Expect": "100-continue",
        "Content-MD5": "Q2hlY2sgSW50ZWdyaXR5IQ==",
        "Content-Range": "bytes 0-3/4",
        "Content-Digest": "sha-256=:AAAA:",
        "X-Trace": "keep-me",
    }

    sync_seen: list[tuple[str, list[tuple[bytes, bytes]], bytes]] = []
    with httpx.Client(
        transport=httpx.MockTransport(
            _make_redirect_handler(
                status_code=status_code, location="/target", seen=sync_seen
            )
        ),
        follow_redirects=True,
        trust_env=False,
    ) as sc:
        sr = sc.request(
            method,
            "https://origin.example.test/start",
            headers=req_headers,
            content=b"data",
        )

    async_seen: list[tuple[str, list[tuple[bytes, bytes]], bytes]] = []
    async with httpx.AsyncClient(
        transport=_make_async_redirect_transport(
            status_code=status_code, location="/target", seen=async_seen
        ),
        follow_redirects=True,
        trust_env=False,
    ) as ac:
        ar = await ac.request(
            method,
            "https://origin.example.test/start",
            headers=req_headers,
            content=b"data",
        )

    assert sr.status_code == ar.status_code == 200
    assert len(sync_seen) == len(async_seen) == 2

    for hop_method, hop_headers, hop_body in (sync_seen[1], async_seen[1]):
        assert hop_method == method
        assert hop_body == b"data"
        hdrs = httpx.Headers(hop_headers)
        assert hdrs["expect"] == "100-continue"
        assert hdrs["content-md5"] == "Q2hlY2sgSW50ZWdyaXR5IQ=="
        assert hdrs["content-range"] == "bytes 0-3/4"
        assert hdrs["content-digest"] == "sha-256=:AAAA:"
        assert hdrs["x-trace"] == "keep-me"


# RFC 9110 §15.4.4: 303 See Other strips request body & representation headers
# even on GET (verified in test_pr49e); 301/302/307/308 leave GET->GET unchanged.
@pytest.mark.anyio
@pytest.mark.parametrize("status_code", [301, 302, 307, 308])
async def test_pr28d_get_to_get_redirect_leaves_explicit_headers_unchanged_parity(
    status_code: int,
) -> None:
    req_headers = {
        "Expect": "100-continue",
        "Content-MD5": "Q2hlY2sgSW50ZWdyaXR5IQ==",
        "Content-Range": "bytes 0-0/1",
        "Content-Digest": "sha-256=:AAAA:",
    }

    sync_seen: list[tuple[str, list[tuple[bytes, bytes]], bytes]] = []
    with httpx.Client(
        transport=httpx.MockTransport(
            _make_redirect_handler(
                status_code=status_code, location="/target", seen=sync_seen
            )
        ),
        follow_redirects=True,
        trust_env=False,
    ) as sc:
        sr = sc.get("https://origin.example.test/start", headers=req_headers)

    async_seen: list[tuple[str, list[tuple[bytes, bytes]], bytes]] = []
    async with httpx.AsyncClient(
        transport=_make_async_redirect_transport(
            status_code=status_code, location="/target", seen=async_seen
        ),
        follow_redirects=True,
        trust_env=False,
    ) as ac:
        ar = await ac.get("https://origin.example.test/start", headers=req_headers)

    assert sr.status_code == ar.status_code == 200
    for hop_method, hop_headers, _ in (sync_seen[1], async_seen[1]):
        assert hop_method == "GET"
        hdrs = httpx.Headers(hop_headers)
        assert hdrs["expect"] == "100-continue"
        assert hdrs["content-md5"] == "Q2hlY2sgSW50ZWdyaXR5IQ=="
        assert hdrs["content-range"] == "bytes 0-0/1"
        assert hdrs["content-digest"] == "sha-256=:AAAA:"
