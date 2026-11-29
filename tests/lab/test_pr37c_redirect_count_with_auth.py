from __future__ import annotations

import typing

import pytest

import httpx


class _RetryOn302Auth(httpx.Auth):
    def __init__(self, *, clear_next_request: bool = False) -> None:
        self._clear_next_request = clear_next_request

    def auth_flow(
        self, request: httpx.Request
    ) -> typing.Generator[httpx.Request, httpx.Response, None]:
        response = yield request
        assert response.status_code == 302
        if self._clear_next_request:
            response.next_request = None
        retry = httpx.Request(
            request.method,
            request.url,
            headers={"Authorization": "Bearer session-ok"},
        )
        yield retry


class _RetryOn401Auth(httpx.Auth):
    def __init__(self, max_retries: int = 2) -> None:
        self._max_retries = max_retries

    def auth_flow(
        self, request: httpx.Request
    ) -> typing.Generator[httpx.Request, httpx.Response, None]:
        attempt = 0
        response = yield request
        while response.status_code == 401 and attempt < self._max_retries:
            attempt += 1
            retry_req = response.request
            retry_req.headers["X-Auth-Attempt"] = str(attempt)
            response = yield retry_req


@pytest.mark.anyio
async def test_pr37c_unfollowed_302_auth_retry_does_not_count_as_redirect() -> None:
    """Scenario 1: follow_redirects=False, max_redirects=0 + Auth retrying on 302."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers.get("Authorization") == "Bearer session-ok":
            return httpx.Response(200, text="ok")
        return httpx.Response(302, headers={"Location": "/login"})

    for clear_next in (False, True):
        with httpx.Client(
            transport=httpx.MockTransport(handler),
            follow_redirects=False,
            max_redirects=0,
            auth=_RetryOn302Auth(clear_next_request=clear_next),
            trust_env=False,
        ) as client:
            r = client.get("https://example.test/protected")
        assert r.status_code == 200
        assert r.text == "ok"
        assert len(r.history) == 1
        assert r.history[0].status_code == 302

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            follow_redirects=False,
            max_redirects=0,
            auth=_RetryOn302Auth(clear_next_request=clear_next),
            trust_env=False,
        ) as aclient:
            ar = await aclient.get("https://example.test/protected")
        assert ar.status_code == 200
        assert ar.text == "ok"
        assert len(ar.history) == 1
        assert ar.history[0].status_code == 302


@pytest.mark.anyio
async def test_pr37c_redirect_limits_across_auth_and_direct_helper_parity() -> None:
    # Scenario 2: follow_redirects=True, max_redirects=0 + 302 -> TooManyRedirects
    def redirect_once(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "/next"})

    with httpx.Client(
        transport=httpx.MockTransport(redirect_once),
        follow_redirects=True,
        max_redirects=0,
        trust_env=False,
    ) as client:
        with pytest.raises(httpx.TooManyRedirects):
            client.get("https://example.test/start")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(redirect_once),
        follow_redirects=True,
        max_redirects=0,
        trust_env=False,
    ) as aclient:
        with pytest.raises(httpx.TooManyRedirects):
            await aclient.get("https://example.test/start")

    # Scenario 3: follow_redirects=True, max_redirects=1 + 302 -> 401 -> retry -> 302
    # Cumulative redirects across Auth turns MUST still be bounded (2 > 1 -> raises).
    def alternating_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/start":
            return httpx.Response(302, headers={"Location": "/step1"})
        assert path == "/step1"
        if request.headers.get("X-Auth-Attempt") != "1":
            return httpx.Response(401, text="need auth")
        return httpx.Response(302, headers={"Location": "/step2"})

    with httpx.Client(
        transport=httpx.MockTransport(alternating_handler),
        follow_redirects=True,
        max_redirects=1,
        auth=_RetryOn401Auth(max_retries=1),
        trust_env=False,
    ) as client:
        with pytest.raises(httpx.TooManyRedirects):
            client.get("https://example.test/start")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(alternating_handler),
        follow_redirects=True,
        max_redirects=1,
        auth=_RetryOn401Auth(max_retries=1),
        trust_env=False,
    ) as aclient:
        with pytest.raises(httpx.TooManyRedirects):
            await aclient.get("https://example.test/start")

    # Scenario 4: follow_redirects=True, max_redirects=1 + 401 -> 401 -> 302 -> 200
    # Only 1 redirect followed -> succeeds 200 OK.
    def auth_then_redirect(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/final":
            return httpx.Response(200, text="done")
        attempt = int(request.headers.get("X-Auth-Attempt", "0"))
        if attempt < 2:
            return httpx.Response(401, text="retry")
        return httpx.Response(302, headers={"Location": "/final"})

    with httpx.Client(
        transport=httpx.MockTransport(auth_then_redirect),
        follow_redirects=True,
        max_redirects=1,
        auth=_RetryOn401Auth(max_retries=2),
        trust_env=False,
    ) as client:
        r4 = client.get("https://example.test/start")
    assert r4.status_code == 200
    assert r4.text == "done"
    assert [h.status_code for h in r4.history] == [401, 401, 302]

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(auth_then_redirect),
        follow_redirects=True,
        max_redirects=1,
        auth=_RetryOn401Auth(max_retries=2),
        trust_env=False,
    ) as aclient:
        ar4 = await aclient.get("https://example.test/start")
    assert ar4.status_code == 200
    assert ar4.text == "done"
    assert [h.status_code for h in ar4.history] == [401, 401, 302]

    # Scenario 5: max_redirects=-1 immediately raises TooManyRedirects (False & True)
    for follow in (False, True):
        with httpx.Client(
            transport=httpx.MockTransport(redirect_once),
            follow_redirects=follow,
            max_redirects=-1,
            trust_env=False,
        ) as client:
            with pytest.raises(httpx.TooManyRedirects):
                client.get("https://example.test/start")

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(redirect_once),
            follow_redirects=follow,
            max_redirects=-1,
            trust_env=False,
        ) as aclient:
            with pytest.raises(httpx.TooManyRedirects):
                await aclient.get("https://example.test/start")

    # Direct _send_handling_redirects() compatibility with pre-populated history
    pre_history = [
        httpx.Response(401, request=httpx.Request("GET", "https://example.test/a")),
        httpx.Response(
            302,
            headers={"Location": "/b"},
            request=httpx.Request("GET", "https://example.test/a"),
        ),
        httpx.Response(
            302,
            headers={"Location": "/c"},
            request=httpx.Request("GET", "https://example.test/b"),
        ),
    ]
    with httpx.Client(
        transport=httpx.MockTransport(redirect_once),
        max_redirects=1,
        trust_env=False,
    ) as client:
        with pytest.raises(httpx.TooManyRedirects):
            client._send_handling_redirects(
                httpx.Request("GET", "https://example.test/c"),
                follow_redirects=True,
                history=list(pre_history),
            )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(redirect_once),
        max_redirects=1,
        trust_env=False,
    ) as aclient:
        with pytest.raises(httpx.TooManyRedirects):
            await aclient._send_handling_redirects(
                httpx.Request("GET", "https://example.test/c"),
                follow_redirects=True,
                history=list(pre_history),
            )
