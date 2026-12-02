from __future__ import annotations

import pytest

import httpx


@pytest.mark.parametrize(
    "raw_location,expected_url,expect_auth_stripped",
    [
        ("  https://other.test/ok  ", "https://other.test/ok", True),
        ("\thttps://other.test/ok\t", "https://other.test/ok", True),
        (" \t /rel/path \t ", "https://origin.test/rel/path", False),
        (" /rel ", "https://origin.test/rel", False),
        ("\t/rel\t", "https://origin.test/rel", False),
    ],
)
@pytest.mark.anyio
async def test_pr65a_redirect_strips_http_ows_sync_and_async(
    raw_location: str, expected_url: str, expect_auth_stripped: bool
) -> None:
    seen_headers: list[httpx.Headers] = []
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        seen_headers.append(request.headers)
        if request.url.path == "/start":
            return httpx.Response(302, headers={"Location": raw_location})
        return httpx.Response(200, text="done")

    req_headers = {"Authorization": "Bearer secret-tok"}

    with httpx.Client(
        transport=httpx.MockTransport(handler), follow_redirects=True
    ) as sync_client:
        sync_resp = sync_client.get("https://origin.test/start", headers=req_headers)
    assert sync_resp.status_code == 200
    assert str(sync_resp.url) == expected_url
    assert ("authorization" in seen_headers[1]) is (not expect_auth_stripped)

    seen_headers.clear()
    seen_urls.clear()

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), follow_redirects=True
    ) as async_client:
        async_resp = await async_client.get(
            "https://origin.test/start", headers=req_headers
        )
    assert async_resp.status_code == 200
    assert str(async_resp.url) == expected_url
    assert ("authorization" in seen_headers[1]) is (not expect_auth_stripped)


@pytest.mark.anyio
async def test_pr65a_duplicate_locations_differing_only_by_ows_deduplicate() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/start":
            return httpx.Response(
                302,
                headers=[
                    ("Location", "https://other.test/target"),
                    ("Location", " \thttps://other.test/target\t "),
                ],
            )
        return httpx.Response(200)

    with httpx.Client(
        transport=httpx.MockTransport(handler), follow_redirects=True
    ) as sync_client:
        resp_sync = sync_client.get("https://origin.test/start")
    assert str(resp_sync.url) == "https://other.test/target"

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), follow_redirects=True
    ) as async_client:
        resp_async = await async_client.get("https://origin.test/start")
    assert str(resp_async.url) == "https://other.test/target"


@pytest.mark.parametrize(
    "bad_location",
    [
        "\r\nhttps://other.test/ok",
        "https://other.test/ok\r\n",
        "\x0b/rel",
        "\x0c/rel",
        "/interior\ttab",
    ],
)
@pytest.mark.anyio
async def test_pr65a_non_ows_controls_and_interior_tab_still_fail_closed(
    bad_location: str,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": bad_location})

    with httpx.Client(
        transport=httpx.MockTransport(handler), follow_redirects=True
    ) as sync_client:
        with pytest.raises(httpx.RemoteProtocolError):
            sync_client.get("https://origin.test/start")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), follow_redirects=True
    ) as async_client:
        with pytest.raises(httpx.RemoteProtocolError):
            await async_client.get("https://origin.test/start")
