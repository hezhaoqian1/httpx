from __future__ import annotations

import copy
import pickle

import pytest

import httpx

ALL_PROTOCOLS = list(range(pickle.HIGHEST_PROTOCOL + 1))


def _redirect_handler(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/start":
        return httpx.Response(
            302,
            headers=[
                ("Location", "https://example.com/final"),
                ("Set-Cookie", "hop=one; Path=/"),
                ("Set-Cookie", "scoped=sub; Domain=example.com; Path=/final"),
            ],
        )
    if request.url.path == "/error-start":
        return httpx.Response(
            302,
            headers=[
                ("Location", "https://example.com/error"),
                ("Set-Cookie", "hop_err=redir; Path=/"),
            ],
        )
    if request.url.path == "/error":
        return httpx.Response(
            503,
            headers=[
                ("Set-Cookie", "err_tok=boom; Path=/error"),
                ("Retry-After", "10"),
            ],
            content=b"unavailable",
        )
    if request.url.path == "/no-cookies":
        return httpx.Response(200, content=b"plain")
    return httpx.Response(
        200,
        headers=[
            ("Set-Cookie", "session=abc123; Path=/"),
            ("Set-Cookie", "prefs=dark; Domain=example.com; Path=/final"),
        ],
        content=b"ok",
    )


def _assert_cookie_jar_matches(actual: httpx.Cookies, expected: httpx.Cookies) -> None:
    actual_tuples = sorted((c.name, c.value, c.domain, c.path) for c in actual.jar)
    expected_tuples = sorted((c.name, c.value, c.domain, c.path) for c in expected.jar)
    assert actual_tuples == expected_tuples


@pytest.mark.anyio
async def test_response_pickle_and_deepcopy_after_cookies_and_history_access() -> None:
    with httpx.Client(
        transport=httpx.MockTransport(_redirect_handler), trust_env=False
    ) as client:
        sync_resp = client.get("https://example.com/start", follow_redirects=True)
        sync_plain = client.get("https://example.com/no-cookies")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_redirect_handler), trust_env=False
    ) as aclient:
        async_resp = await aclient.get(
            "https://example.com/start", follow_redirects=True
        )
        async_plain = await aclient.get("https://example.com/no-cookies")

    for resp in (sync_resp, async_resp):
        # Populate _cookies cache on BOTH final response and redirect history entry
        assert resp.cookies.get("session", path="/") == "abc123"
        assert resp.cookies.get("prefs", domain=".example.com", path="/final") == "dark"
        assert len(resp.history) == 1
        assert resp.history[0].cookies.get("hop", path="/") == "one"
        assert (
            resp.history[0].cookies.get("scoped", domain=".example.com", path="/final")
            == "sub"
        )
        assert "_cookies" in resp.__dict__
        assert "_cookies" in resp.history[0].__dict__

        for protocol in ALL_PROTOCOLS:
            restored = pickle.loads(pickle.dumps(resp, protocol=protocol))
            assert "_cookies" not in restored.__dict__
            assert "_cookies" not in restored.history[0].__dict__
            _assert_cookie_jar_matches(restored.cookies, resp.cookies)
            _assert_cookie_jar_matches(
                restored.history[0].cookies, resp.history[0].cookies
            )
            assert restored.content == b"ok"

        copied = copy.deepcopy(resp)
        _assert_cookie_jar_matches(copied.cookies, resp.cookies)
        _assert_cookie_jar_matches(copied.history[0].cookies, resp.history[0].cookies)
        copied.cookies.set("mutated", "yes")
        assert resp.cookies.get("mutated") is None

    # Responses without Set-Cookie also cache an empty Cookies() holding RLock
    for plain in (sync_plain, async_plain):
        assert len(plain.cookies) == 0
        assert "_cookies" in plain.__dict__
        for protocol in ALL_PROTOCOLS:
            restored_plain = pickle.loads(pickle.dumps(plain, protocol=protocol))
            assert len(restored_plain.cookies) == 0
        copied_plain = copy.deepcopy(plain)
        assert len(copied_plain.cookies) == 0


def test_unattached_response_pickle_and_deepcopy_after_cookies_access() -> None:
    unattached = httpx.Response(200, headers={"Set-Cookie": "a=1; Path=/"})
    err_msg = "The request instance has not been set on this response."
    with pytest.raises(RuntimeError, match=err_msg):
        _ = unattached.cookies
    assert "_cookies" in unattached.__dict__

    for protocol in ALL_PROTOCOLS:
        restored = pickle.loads(pickle.dumps(unattached, protocol=protocol))
        assert "_cookies" not in restored.__dict__
        with pytest.raises(RuntimeError, match=err_msg):
            _ = restored.cookies
        # Once request is attached on a fresh unpickled copy, cookies extract cleanly
        restored_with_req = pickle.loads(pickle.dumps(unattached, protocol=protocol))
        restored_with_req.request = httpx.Request("GET", "https://example.com/")
        assert restored_with_req.cookies.get("a") == "1"

    copied = copy.deepcopy(unattached)
    with pytest.raises(RuntimeError, match=err_msg):
        _ = copied.cookies


@pytest.mark.anyio
async def test_http_status_error_pickle_and_deepcopy_after_cookies_access() -> None:
    with httpx.Client(
        transport=httpx.MockTransport(_redirect_handler), trust_env=False
    ) as client:
        sync_resp = client.get("https://example.com/error-start", follow_redirects=True)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_redirect_handler), trust_env=False
    ) as aclient:
        async_resp = await aclient.get(
            "https://example.com/error-start", follow_redirects=True
        )

    for resp in (sync_resp, async_resp):
        assert resp.cookies.get("err_tok", path="/error") == "boom"
        assert resp.history[0].cookies.get("hop_err", path="/") == "redir"

        with pytest.raises(httpx.HTTPStatusError) as exc_info:
            resp.raise_for_status()
        exc = exc_info.value

        for protocol in ALL_PROTOCOLS:
            restored_exc = pickle.loads(pickle.dumps(exc, protocol=protocol))
            assert isinstance(restored_exc, httpx.HTTPStatusError)
            assert str(restored_exc) == str(exc)
            assert restored_exc.response.status_code == 503
            _assert_cookie_jar_matches(restored_exc.response.cookies, resp.cookies)
            _assert_cookie_jar_matches(
                restored_exc.response.history[0].cookies,
                resp.history[0].cookies,
            )

        copied_exc = copy.deepcopy(exc)
        assert isinstance(copied_exc, httpx.HTTPStatusError)
        _assert_cookie_jar_matches(copied_exc.response.cookies, resp.cookies)
        _assert_cookie_jar_matches(
            copied_exc.response.history[0].cookies,
            resp.history[0].cookies,
        )
