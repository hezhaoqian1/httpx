from __future__ import annotations

import pytest

import httpx


def test_pr43c_sync_explicit_mounts_take_precedence_over_env_proxies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://env-http-proxy:8080")
    monkeypatch.setenv("HTTPS_PROXY", "http://env-https-proxy:8443")
    monkeypatch.setenv("NO_PROXY", "internal.corp")

    mock_all = httpx.MockTransport(lambda _r: httpx.Response(200, text="mock_all"))
    mock_api = httpx.MockTransport(lambda _r: httpx.Response(200, text="mock_api"))

    # 1. Explicit catch-all mount variants must not be hijacked or allocate env proxies
    for catchall in ("all://", "", "ALL://", "all://*"):
        with httpx.Client(mounts={catchall: mock_all}) as client:
            for url in (
                "http://example.com/",
                "https://example.com/",
                "http://internal.corp/",
                "https://internal.corp/",
            ):
                assert client._transport_for_url(httpx.URL(url)) is mock_all
                assert client.get(url).text == "mock_all"
            assert len(client._mounts) == 1

    # 2. Explicit http:// / HTTP:// mount wins over NO_PROXY & drops shadowed http://
    for scheme_key in ("http://", "HTTP://"):
        with httpx.Client(mounts={scheme_key: mock_all}) as client:
            assert (
                client._transport_for_url(httpx.URL("http://example.com/")) is mock_all
            )
            assert (
                client._transport_for_url(httpx.URL("http://internal.corp/"))
                is mock_all
            )
            assert len(client._mounts) == 3  # user http + NO_PROXY + https env proxy
            https_other = client._transport_for_url(httpx.URL("https://other.example/"))
            assert https_other is not mock_all
            assert https_other is not client._transport
            assert (
                client._transport_for_url(httpx.URL("https://internal.corp/"))
                is client._transport
            )

    # 3. Narrow mount preserves env proxy for unrelated hosts
    with httpx.Client(mounts={"https://specific.corp": mock_api}) as client:
        assert (
            client._transport_for_url(httpx.URL("https://specific.corp/a")) is mock_api
        )
        other_tr = client._transport_for_url(httpx.URL("https://other.example/a"))
        assert other_tr is not mock_api
        assert other_tr is not client._transport

    # 4. Explicit mounts={"all://": None} cleanly bypasses env proxies
    with httpx.Client(mounts={"all://": None}) as client:
        assert (
            client._transport_for_url(httpx.URL("http://example.com/"))
            is client._transport
        )
        assert (
            client._transport_for_url(httpx.URL("https://example.com/"))
            is client._transport
        )

    # 5. Explicit proxy= + narrow/catch-all mounts & multi-mount priority ordering
    with httpx.Client(
        proxy="http://explicit-proxy:8080",
        mounts={"https://specific.corp": mock_api},
    ) as client:
        assert (
            client._transport_for_url(httpx.URL("https://specific.corp/")) is mock_api
        )
        other_tr = client._transport_for_url(httpx.URL("https://other.example/"))
        assert other_tr is not mock_api
        assert other_tr is not client._transport

    with httpx.Client(
        proxy="http://explicit-proxy:8080",
        mounts={"all://": mock_all},
    ) as client:
        assert (
            client._transport_for_url(httpx.URL("https://other.example/")) is mock_all
        )
        assert len(client._mounts) == 1

    with httpx.Client(
        mounts={"all://": mock_all, "https://api.example.com": mock_api}
    ) as client:
        assert (
            client._transport_for_url(httpx.URL("https://api.example.com/v1"))
            is mock_api
        )
        assert client._transport_for_url(httpx.URL("http://internal.corp/")) is mock_all


@pytest.mark.anyio
async def test_pr43c_async_explicit_mounts_take_precedence_over_env_proxies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://env-http-proxy:8080")
    monkeypatch.setenv("HTTPS_PROXY", "http://env-https-proxy:8443")
    monkeypatch.setenv("NO_PROXY", "internal.corp")

    mock_all = httpx.MockTransport(lambda _r: httpx.Response(200, text="mock_all"))
    mock_api = httpx.MockTransport(lambda _r: httpx.Response(200, text="mock_api"))

    # 1. Explicit catch-all mount variants must not be hijacked or allocate env proxies
    for catchall in ("all://", "", "ALL://", "all://*"):
        async with httpx.AsyncClient(mounts={catchall: mock_all}) as client:
            for url in (
                "http://example.com/",
                "https://example.com/",
                "http://internal.corp/",
                "https://internal.corp/",
            ):
                assert client._transport_for_url(httpx.URL(url)) is mock_all
                assert (await client.get(url)).text == "mock_all"
            assert len(client._mounts) == 1

    # 2. Explicit http:// / HTTP:// mount wins over NO_PROXY & drops shadowed http://
    for scheme_key in ("http://", "HTTP://"):
        async with httpx.AsyncClient(mounts={scheme_key: mock_all}) as client:
            assert (
                client._transport_for_url(httpx.URL("http://internal.corp/"))
                is mock_all
            )
            assert len(client._mounts) == 3
            https_other = client._transport_for_url(httpx.URL("https://other.example/"))
            assert https_other is not mock_all
            assert https_other is not client._transport
            assert (
                client._transport_for_url(httpx.URL("https://internal.corp/"))
                is client._transport
            )

    # 3. Narrow mount preserves env proxy for unrelated hosts
    async with httpx.AsyncClient(mounts={"https://specific.corp": mock_api}) as client:
        assert (
            client._transport_for_url(httpx.URL("https://specific.corp/a")) is mock_api
        )
        other_tr = client._transport_for_url(httpx.URL("https://other.example/a"))
        assert other_tr is not mock_api
        assert other_tr is not client._transport

    # 4. Explicit mounts={"all://": None} cleanly bypasses env proxies
    async with httpx.AsyncClient(mounts={"all://": None}) as client:
        assert (
            client._transport_for_url(httpx.URL("http://example.com/"))
            is client._transport
        )

    # 5. Explicit proxy= + narrow/catch-all mounts & multi-mount priority ordering
    async with httpx.AsyncClient(
        proxy="http://explicit-proxy:8080",
        mounts={"https://specific.corp": mock_api},
    ) as client:
        assert (
            client._transport_for_url(httpx.URL("https://specific.corp/")) is mock_api
        )
        other_tr = client._transport_for_url(httpx.URL("https://other.example/"))
        assert other_tr is not mock_api
        assert other_tr is not client._transport

    async with httpx.AsyncClient(
        proxy="http://explicit-proxy:8080",
        mounts={"all://": mock_all},
    ) as client:
        assert (
            client._transport_for_url(httpx.URL("https://other.example/")) is mock_all
        )
        assert len(client._mounts) == 1

    async with httpx.AsyncClient(
        mounts={"all://": mock_all, "https://api.example.com": mock_api}
    ) as client:
        assert (
            client._transport_for_url(httpx.URL("https://api.example.com/v1"))
            is mock_api
        )
        assert client._transport_for_url(httpx.URL("http://internal.corp/")) is mock_all
