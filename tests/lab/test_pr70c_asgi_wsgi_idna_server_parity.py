from __future__ import annotations

import typing

import pytest

import httpx

_ASGIMessage = typing.MutableMapping[str, typing.Any]
_ASGIReceive = typing.Callable[[], typing.Awaitable[_ASGIMessage]]
_ASGISend = typing.Callable[[_ASGIMessage], typing.Awaitable[None]]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("url", "expected_host", "expected_port"),
    [
        ("https://m\u00fcller.de/path", "xn--mller-kva.de", 443),
        ("http://b\u00fccher.example:8080/", "xn--bcher-kva.example", 8080),
        ("http://example.org/", "example.org", 80),
        ("https://[::1]:8443/", "::1", 8443),
    ],
)
async def test_pr70c_asgi_scope_server_matches_wsgi_server_name_for_idna_hosts(
    url: str,
    expected_host: str,
    expected_port: int,
) -> None:
    wsgi_seen: dict[str, str] = {}
    asgi_seen: dict[str, typing.Any] = {}

    def wsgi_app(
        environ: dict[str, typing.Any],
        start_response: typing.Callable[[str, list[tuple[str, str]]], typing.Any],
    ) -> list[bytes]:
        wsgi_seen["server_name"] = environ["SERVER_NAME"]
        wsgi_seen["server_port"] = environ["SERVER_PORT"]
        wsgi_seen["http_host"] = environ["HTTP_HOST"]
        start_response("200 OK", [("Content-Type", "text/plain")])
        return [b"ok"]

    async def asgi_app(
        scope: _ASGIMessage, receive: _ASGIReceive, send: _ASGISend
    ) -> None:
        asgi_seen["server"] = scope["server"]
        asgi_seen["host_header"] = dict(scope["headers"])[b"host"].decode("ascii")
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok", "more_body": False})

    with httpx.Client(
        transport=httpx.WSGITransport(app=wsgi_app), trust_env=False
    ) as sc:
        r_sync = sc.get(url)
        assert r_sync.status_code == 200

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=asgi_app), trust_env=False
    ) as ac:
        r_async = await ac.get(url)
        assert r_async.status_code == 200

    assert wsgi_seen["server_name"] == expected_host
    assert wsgi_seen["server_port"] == str(expected_port)
    assert asgi_seen["server"] == (expected_host, expected_port)
    assert asgi_seen["server"][0] == wsgi_seen["server_name"]
    assert asgi_seen["host_header"] == wsgi_seen["http_host"]
