from __future__ import annotations

import typing

import pytest

import httpx


@pytest.mark.parametrize(
    "bad_name",
    [
        "",
        "bad name",
        "bad\tname",
        "bad=name",
        "bad;name",
        "bad:name",
        "bad/name",
        'bad"name',
        "bad\r\nname",
        "bad\nname",
        "session\n",
        "bad\x00name",
        "café",
    ],
)
def test_pr44e_cookies_reject_invalid_names(bad_name: str) -> None:
    cookies = httpx.Cookies()
    with pytest.raises(ValueError, match="Invalid cookie name"):
        cookies.set(bad_name, "ok")

    with pytest.raises(ValueError, match="Invalid cookie name"):
        httpx.Cookies({bad_name: "ok"})

    with pytest.raises(ValueError, match="Invalid cookie name"):
        httpx.Cookies([(bad_name, "ok")])

    with pytest.raises(ValueError, match="Invalid cookie name"):
        httpx.Request("GET", "https://example.com/", cookies={bad_name: "ok"})

    with pytest.raises(ValueError, match="Invalid cookie name"):
        httpx.Request("GET", "https://example.com/", cookies=[(bad_name, "ok")])


@pytest.mark.parametrize(
    "bad_value",
    [
        "abc; admin=true",
        ";admin=true",
        "abc\r\nX-Injected: 1",
        "abc\rbad",
        "abc\nbad",
        "abc\x00bad",
        "abc\tbad",
        "abc\x01bad",
        "abc\x7fbad",
    ],
)
def test_pr44e_cookies_reject_semicolon_and_ctl_values(bad_value: str) -> None:
    cookies = httpx.Cookies()
    with pytest.raises(ValueError, match="Invalid cookie value") as ei:
        cookies.set("session", bad_value)
    assert "admin=true" not in str(ei.value)
    assert "X-Injected" not in str(ei.value)

    with pytest.raises(ValueError, match="Invalid cookie value"):
        httpx.Cookies({"session": bad_value})

    with pytest.raises(ValueError, match="Invalid cookie value"):
        httpx.Cookies([("session", bad_value)])

    with pytest.raises(ValueError, match="Invalid cookie value"):
        httpx.Request("GET", "https://example.com/", cookies={"session": bad_value})

    with pytest.raises(ValueError, match="Invalid cookie value"):
        httpx.Request("GET", "https://example.com/", cookies=[("session", bad_value)])


def test_pr44e_cookies_reject_non_str_name_or_value() -> None:
    cookies = httpx.Cookies()
    with pytest.raises(TypeError, match="Cookie name must be str"):
        cookies.set(typing.cast(typing.Any, 123), "ok")
    with pytest.raises(TypeError, match="Cookie value must be str"):
        cookies.set("session", typing.cast(typing.Any, None))
    with pytest.raises(TypeError, match="Cookie value must be str"):
        httpx.Request(
            "GET",
            "https://example.com/",
            cookies=typing.cast(typing.Any, {"session": 123}),
        )


def test_pr44e_cookies_error_does_not_leak_secret_value() -> None:
    with pytest.raises(ValueError, match="session") as ei:
        httpx.Cookies({"session": "s3cr3t-token; admin=true"})
    assert "s3cr3t-token" not in str(ei.value)


@pytest.mark.anyio
async def test_pr44e_sync_and_async_client_parity_and_valid_values() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=request.headers.get("cookie", ""))

    valid = {
        "session": "abc123==",
        "__Host-id": '"quoted value"',
        "empty": "",
        "1P_JAR": "2026-12-01+foo/bar,baz",
    }

    with httpx.Client(
        cookies=valid,
        transport=httpx.MockTransport(handler),
        trust_env=False,
    ) as client:
        resp = client.get("https://example.com/")
        assert resp.status_code == 200
        assert "session=abc123==" in resp.text
        assert "empty=" in resp.text

        with pytest.raises(ValueError, match="Invalid cookie value"):
            with pytest.warns(DeprecationWarning):
                client.get(
                    "https://example.com/",
                    cookies={"session": "x; evil=1"},
                )

    async with httpx.AsyncClient(
        cookies=valid,
        transport=httpx.MockTransport(handler),
        trust_env=False,
    ) as aclient:
        aresp = await aclient.get("https://example.com/")
        assert aresp.status_code == 200
        assert "session=abc123==" in aresp.text

        with pytest.raises(ValueError, match="Invalid cookie value"):
            with pytest.warns(DeprecationWarning):
                await aclient.get(
                    "https://example.com/",
                    cookies={"session": "x; evil=1"},
                )

    with pytest.raises(ValueError, match="Invalid cookie value"):
        httpx.Client(cookies={"session": "x\r\nEvil: 1"}, trust_env=False)

    with pytest.raises(ValueError, match="Invalid cookie value"):
        httpx.AsyncClient(cookies={"session": "x\r\nEvil: 1"}, trust_env=False)
