from __future__ import annotations

import pathlib

import pytest

import httpx


@pytest.mark.parametrize("bad_path", [123, b"/", pathlib.PurePosixPath("/"), ["/"]])
def test_pr65c_cookies_get_delete_clear_reject_non_str_path(bad_path: object) -> None:
    cookies = httpx.Cookies()
    cookies.set("a", "1", domain="example.com", path="/")

    with pytest.raises(TypeError, match="Cookie path must be str"):
        cookies.get("a", path=bad_path)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="Cookie path must be str"):
        cookies.get("a", domain="example.com", path=bad_path)  # type: ignore[arg-type]

    with pytest.raises(TypeError, match="Cookie path must be str"):
        cookies.delete("a", path=bad_path)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="Cookie path must be str"):
        cookies.delete("a", domain="example.com", path=bad_path)  # type: ignore[arg-type]

    with pytest.raises(TypeError, match="Cookie path must be str"):
        cookies.clear(domain="example.com", path=bad_path)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="Cookie path must be str"):
        cookies.clear(path=bad_path)  # type: ignore[arg-type]

    # Cookie remains untouched after rejected calls.
    assert cookies.get("a", domain="example.com", path="/") == "1"


def test_pr65c_cookies_valid_path_str_subclass_and_mapping_get_preserved() -> None:
    class _MyStr(str):
        pass

    cookies = httpx.Cookies()
    cookies.set("a", "1", domain="example.com", path="/app")
    cookies.set("b", "2", domain="example.com", path="/app")

    assert cookies.get(123) is None  # type: ignore[arg-type]
    assert cookies.get("a", domain="example.com", path=_MyStr("/app")) == "1"

    cookies.delete("a", domain="example.com", path=_MyStr("/app"))
    assert cookies.get("a") is None

    with pytest.raises(ValueError, match="Cannot specify 'path' without 'domain'"):
        cookies.clear(path="/app")

    cookies.clear(domain="example.com", path=_MyStr("/app"))
    assert len(cookies) == 0


@pytest.mark.anyio
async def test_pr65c_sync_async_client_cookies_path_validation_parity() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200)  # pragma: no cover

    with httpx.Client(transport=httpx.MockTransport(handler)) as sync_client:
        sync_client.cookies.set("sid", "1", domain="example.com", path="/")
        with pytest.raises(TypeError, match="Cookie path must be str"):
            sync_client.cookies.get("sid", path=123)  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="Cookie path must be str"):
            sync_client.cookies.delete("sid", path=123)  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="Cookie path must be str"):
            sync_client.cookies.clear(domain="example.com", path=123)  # type: ignore[arg-type]

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler)
    ) as async_client:
        async_client.cookies.set("sid", "1", domain="example.com", path="/")
        with pytest.raises(TypeError, match="Cookie path must be str"):
            async_client.cookies.get("sid", path=123)  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="Cookie path must be str"):
            async_client.cookies.delete("sid", path=123)  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="Cookie path must be str"):
            async_client.cookies.clear(domain="example.com", path=123)  # type: ignore[arg-type]
