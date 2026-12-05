from __future__ import annotations

import typing

import pytest

import httpx


class _StrSub(str):
    pass


class _ClientTuple(typing.NamedTuple):
    host: str
    port: int


async def _ok_asgi_app(
    scope: typing.MutableMapping[str, typing.Any],
    receive: typing.Callable[
        [], typing.Awaitable[typing.MutableMapping[str, typing.Any]]
    ],
    send: typing.Callable[
        [typing.MutableMapping[str, typing.Any]], typing.Awaitable[None]
    ],
) -> None:
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})


def _ok_wsgi_app(
    environ: dict[str, typing.Any],
    start_response: typing.Callable[..., typing.Any],
) -> list[bytes]:
    start_response("200 OK", [])
    return [b"ok"]


class _CallableAsgiApp:
    async def __call__(
        self,
        scope: typing.MutableMapping[str, typing.Any],
        receive: typing.Callable[
            [], typing.Awaitable[typing.MutableMapping[str, typing.Any]]
        ],
        send: typing.Callable[
            [typing.MutableMapping[str, typing.Any]], typing.Awaitable[None]
        ],
    ) -> None:
        await _ok_asgi_app(scope, receive, send)


class _CallableWsgiApp:
    def __call__(
        self,
        environ: dict[str, typing.Any],
        start_response: typing.Callable[..., typing.Any],
    ) -> list[bytes]:
        return _ok_wsgi_app(environ, start_response)


@pytest.mark.parametrize("bad_app", [None, 123, "app", {}, []])
def test_asgi_and_wsgi_reject_non_callable_app_even_with_raise_false(
    bad_app: typing.Any,
) -> None:
    with pytest.raises(TypeError, match="ASGITransport 'app' must be callable"):
        httpx.ASGITransport(app=bad_app, raise_app_exceptions=False)
    with pytest.raises(TypeError, match="WSGITransport 'app' must be callable"):
        httpx.WSGITransport(app=bad_app, raise_app_exceptions=False)


@pytest.mark.parametrize("bad_flag", ["false", 0, 1, None])
def test_asgi_and_wsgi_reject_non_bool_raise_app_exceptions(
    bad_flag: typing.Any,
) -> None:
    with pytest.raises(
        TypeError, match="ASGITransport 'raise_app_exceptions' must be bool"
    ):
        httpx.ASGITransport(app=_ok_asgi_app, raise_app_exceptions=bad_flag)
    with pytest.raises(
        TypeError, match="WSGITransport 'raise_app_exceptions' must be bool"
    ):
        httpx.WSGITransport(app=_ok_wsgi_app, raise_app_exceptions=bad_flag)


@pytest.mark.parametrize("bad_str", [None, 123, b"/sub", ["/sub"]])
def test_asgi_root_path_and_wsgi_script_name_remote_addr_reject_non_str(
    bad_str: typing.Any,
) -> None:
    with pytest.raises(TypeError, match="ASGITransport 'root_path' must be str"):
        httpx.ASGITransport(app=_ok_asgi_app, root_path=bad_str)
    with pytest.raises(TypeError, match="WSGITransport 'script_name' must be str"):
        httpx.WSGITransport(app=_ok_wsgi_app, script_name=bad_str)
    with pytest.raises(TypeError, match="WSGITransport 'remote_addr' must be str"):
        httpx.WSGITransport(app=_ok_wsgi_app, remote_addr=bad_str)


@pytest.mark.parametrize(
    "bad_client",
    [
        None,
        "ab",
        b"ab",
        ["127.0.0.1", 80],
        ("127.0.0.1",),
        ("127.0.0.1", 80, "extra"),
        (123, 80),
        (b"127.0.0.1", 80),
        ("127.0.0.1", "80"),
        ("127.0.0.1", True),
        ("127.0.0.1", False),
        ("127.0.0.1", 80.0),
    ],
)
def test_asgi_rejects_invalid_client_types(bad_client: typing.Any) -> None:
    with pytest.raises(TypeError, match="ASGITransport 'client' must be a"):
        httpx.ASGITransport(app=_ok_asgi_app, client=bad_client)


@pytest.mark.parametrize("bad_port", [-1, -65536, 65536, 99999])
def test_asgi_rejects_out_of_range_client_port(bad_port: int) -> None:
    with pytest.raises(ValueError, match="ASGITransport 'client' port must be"):
        httpx.ASGITransport(app=_ok_asgi_app, client=("127.0.0.1", bad_port))


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("client_addr", "root_path"),
    [
        (("127.0.0.1", 0), ""),
        (("::1", 65535), "/api"),
        (_ClientTuple("10.0.0.1", 8080), _StrSub("/sub")),
    ],
)
async def test_asgi_accepts_valid_init_args_and_callable_instance(
    client_addr: tuple[str, int], root_path: str
) -> None:
    transport = httpx.ASGITransport(
        app=_CallableAsgiApp(),
        raise_app_exceptions=False,
        root_path=root_path,
        client=client_addr,
    )
    async with httpx.AsyncClient(transport=transport) as client:
        response = await client.get("http://test/")
    assert response.status_code == 200
    assert response.content == b"ok"


def test_wsgi_accepts_valid_init_args_and_callable_instance() -> None:
    transport = httpx.WSGITransport(
        app=_CallableWsgiApp(),
        raise_app_exceptions=False,
        script_name=_StrSub("/app"),
        remote_addr=_StrSub("::1"),
    )
    with httpx.Client(transport=transport) as client:
        response = client.get("http://test/")
    assert response.status_code == 200
    assert response.content == b"ok"
