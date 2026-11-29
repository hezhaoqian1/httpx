from __future__ import annotations

import typing

import pytest

import httpx


class _RetryOnceAuth(httpx.Auth):
    def auth_flow(
        self, request: httpx.Request
    ) -> typing.Generator[httpx.Request, httpx.Response, None]:
        yield request
        request.headers["X-Authed"] = "1"
        yield request


def _redirect_chain_app(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path == "/start":
        if request.headers.get("X-Authed") != "1":
            return httpx.Response(401)
        return httpx.Response(302, headers={"location": "/hop"})
    if path == "/hop":
        return httpx.Response(302, headers={"location": "/final"})
    if path == "/final":
        return httpx.Response(200, text="done")
    if path == "/redirect-to-404":
        return httpx.Response(302, headers={"location": "/missing"})
    return httpx.Response(404, text="not found")


def test_pr38f_sync_response_hook_sees_history_across_auth_and_redirects() -> None:
    seen: list[tuple[int, list[int]]] = []

    def on_response(response: httpx.Response) -> None:
        seen.append((response.status_code, [r.status_code for r in response.history]))
        # Mutating response.history in a hook must not corrupt client's internal list.
        response.history.append(httpx.Response(999))

    with httpx.Client(
        transport=httpx.MockTransport(_redirect_chain_app),
        auth=_RetryOnceAuth(),
        event_hooks={"response": [on_response]},
        follow_redirects=True,
    ) as client:
        response = client.get("https://example.test/start")

    assert response.status_code == 200
    assert seen == [
        (401, []),
        (302, [401]),
        (302, [401, 302]),
        (200, [401, 302, 302]),
    ]
    assert [r.status_code for r in response.history] == [401, 302, 302, 999]


@pytest.mark.anyio
async def test_pr38f_async_response_hook_sees_history_across_auth_and_redirects() -> (
    None
):
    seen: list[tuple[int, list[int]]] = []

    async def on_response(response: httpx.Response) -> None:
        seen.append((response.status_code, [r.status_code for r in response.history]))
        response.history.append(httpx.Response(999))

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_redirect_chain_app),
        auth=_RetryOnceAuth(),
        event_hooks={"response": [on_response]},
        follow_redirects=True,
    ) as client:
        response = await client.get("https://example.test/start")

    assert response.status_code == 200
    assert seen == [
        (401, []),
        (302, [401]),
        (302, [401, 302]),
        (200, [401, 302, 302]),
    ]
    assert [r.status_code for r in response.history] == [401, 302, 302, 999]


def test_pr38f_sync_raise_for_status_hook_preserves_redirect_history() -> None:
    def raise_on_error(response: httpx.Response) -> None:
        if response.is_error:
            response.raise_for_status()

    with httpx.Client(
        transport=httpx.MockTransport(_redirect_chain_app),
        event_hooks={"response": [raise_on_error]},
        follow_redirects=True,
    ) as client:
        with pytest.raises(httpx.HTTPStatusError) as exc_info:
            client.get("https://example.test/redirect-to-404")

    err_response = exc_info.value.response
    assert err_response.status_code == 404
    assert err_response.is_closed
    assert [r.status_code for r in err_response.history] == [302]
    assert str(err_response.history[0].url) == "https://example.test/redirect-to-404"


@pytest.mark.anyio
async def test_pr38f_async_raise_for_status_hook_preserves_redirect_history() -> None:
    async def raise_on_error(response: httpx.Response) -> None:
        if response.is_error:
            response.raise_for_status()

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_redirect_chain_app),
        event_hooks={"response": [raise_on_error]},
        follow_redirects=True,
    ) as client:
        with pytest.raises(httpx.HTTPStatusError) as exc_info:
            await client.get("https://example.test/redirect-to-404")

    err_response = exc_info.value.response
    assert err_response.status_code == 404
    assert err_response.is_closed
    assert [r.status_code for r in err_response.history] == [302]
    assert str(err_response.history[0].url) == "https://example.test/redirect-to-404"
