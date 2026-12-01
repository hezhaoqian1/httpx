from __future__ import annotations

import typing
from http.cookiejar import CookieJar
from types import MappingProxyType

import pytest

import httpx


@pytest.mark.anyio
async def test_pr54b_falsy_invalid_cookies_rejected_across_request_and_clients() -> (
    None
):
    bad_falsy_cookies: list[typing.Any] = [
        0,
        False,
        0.0,
        "",
        b"",
        (),
        set(),
        bytearray(b""),
        memoryview(b""),
    ]
    with (
        httpx.Client(trust_env=False) as c_empty,
        httpx.Client(cookies={"base": "1"}, trust_env=False) as c_with,
    ):
        async with (
            httpx.AsyncClient(trust_env=False) as ac_empty,
            httpx.AsyncClient(cookies={"base": "1"}, trust_env=False) as ac_with,
        ):
            for bad in bad_falsy_cookies:
                with pytest.raises(TypeError, match="Invalid type for 'cookies'"):
                    httpx.Request("GET", "https://example.com", cookies=bad)
                with pytest.raises(TypeError, match="Invalid type for 'cookies'"):
                    c_empty.build_request("GET", "https://example.com", cookies=bad)
                with pytest.raises(TypeError, match="Invalid type for 'cookies'"):
                    c_with.build_request("GET", "https://example.com", cookies=bad)
                with pytest.raises(TypeError, match="Invalid type for 'cookies'"):
                    ac_empty.build_request("GET", "https://example.com", cookies=bad)
                with pytest.raises(TypeError, match="Invalid type for 'cookies'"):
                    ac_with.build_request("GET", "https://example.com", cookies=bad)

            # Valid empty CookieTypes containers continue to succeed cleanly
            valid_empty: list[typing.Any] = [
                None,
                {},
                [],
                httpx.Cookies(),
                CookieJar(),
                MappingProxyType({}),
            ]
            for empty in valid_empty:
                req = httpx.Request("GET", "https://example.com", cookies=empty)
                assert "cookie" not in req.headers

                r_empty = c_empty.build_request(
                    "GET", "https://example.com", cookies=empty
                )
                assert "cookie" not in r_empty.headers

                r_with = c_with.build_request(
                    "GET", "https://example.com", cookies=empty
                )
                assert r_with.headers["cookie"] == "base=1"

                ar_empty = ac_empty.build_request(
                    "GET", "https://example.com", cookies=empty
                )
                assert "cookie" not in ar_empty.headers

                ar_with = ac_with.build_request(
                    "GET", "https://example.com", cookies=empty
                )
                assert ar_with.headers["cookie"] == "base=1"


@pytest.mark.anyio
async def test_pr54b_client_and_async_client_send_reject_non_request() -> None:
    bad_requests: list[typing.Any] = [None, "not-a-request", 123, {}]

    with httpx.Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(200)),
        trust_env=False,
    ) as client:
        for bad in bad_requests:
            with pytest.raises(TypeError, match="Invalid type for 'request'"):
                client.send(bad)
        assert (
            client.send(httpx.Request("GET", "https://example.com")).status_code == 200
        )

    # Also raises TypeError cleanly on a closed client (never AttributeError)
    with pytest.raises(TypeError, match="Invalid type for 'request'"):
        client.send(typing.cast(typing.Any, None))

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200)),
        trust_env=False,
    ) as aclient:
        for bad in bad_requests:
            with pytest.raises(TypeError, match="Invalid type for 'request'"):
                await aclient.send(bad)
        resp = await aclient.send(httpx.Request("GET", "https://example.com"))
        assert resp.status_code == 200

    with pytest.raises(TypeError, match="Invalid type for 'request'"):
        await aclient.send(typing.cast(typing.Any, None))
