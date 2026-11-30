from __future__ import annotations

import pathlib
import ssl
import typing

import httpcore
import pytest
import trustme

import httpx
from httpx._config import create_ssl_context


class _CaptureSyncTLSStream(httpcore.NetworkStream):
    def __init__(self) -> None:
        self.proxy_ssl_contexts: list[ssl.SSLContext] = []

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        return b""  # pragma: no cover

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        pass  # pragma: no cover

    def close(self) -> None:
        pass  # pragma: no cover

    def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.NetworkStream:
        self.proxy_ssl_contexts.append(ssl_context)
        raise httpcore.ConnectError("stop after capturing ssl_context")

    def get_extra_info(self, info: str) -> typing.Any:
        return None  # pragma: no cover


class _CaptureSyncBackend(httpcore.NetworkBackend):
    def __init__(self) -> None:
        self.streams: list[_CaptureSyncTLSStream] = []

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: typing.Any = None,
    ) -> httpcore.NetworkStream:
        stream = _CaptureSyncTLSStream()
        self.streams.append(stream)
        return stream


class _CaptureAsyncTLSStream(httpcore.AsyncNetworkStream):
    def __init__(self) -> None:
        self.proxy_ssl_contexts: list[ssl.SSLContext] = []

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        return b""  # pragma: no cover

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        pass  # pragma: no cover

    async def aclose(self) -> None:
        pass  # pragma: no cover

    async def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.AsyncNetworkStream:
        self.proxy_ssl_contexts.append(ssl_context)
        raise httpcore.ConnectError("stop after capturing ssl_context")

    def get_extra_info(self, info: str) -> typing.Any:
        return None  # pragma: no cover


class _CaptureAsyncBackend(httpcore.AsyncNetworkBackend):
    def __init__(self) -> None:
        self.streams: list[_CaptureAsyncTLSStream] = []

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: typing.Any = None,
    ) -> httpcore.AsyncNetworkStream:
        stream = _CaptureAsyncTLSStream()
        self.streams.append(stream)
        return stream


def _write_custom_ca(tmp_path: pathlib.Path) -> pathlib.Path:
    ca = trustme.CA()
    ca_path = tmp_path / "enterprise_ca.pem"
    ca.cert_pem.write_to_path(ca_path)
    return ca_path


def test_pr43b_sync_https_proxy_honors_trust_env_and_isolates_origin_verify(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ca_path = _write_custom_ca(tmp_path)
    monkeypatch.setenv("SSL_CERT_FILE", str(ca_path))
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    expected_no_env_stats = create_ssl_context(
        verify=True, trust_env=False
    ).cert_store_stats()

    # 1. trust_env=False must NOT load SSL_CERT_FILE or OS store into proxy_ssl_context
    tr_no_env = httpx.HTTPTransport(
        proxy="https://proxy.example:8443", verify=False, trust_env=False
    )
    b_no_env = _CaptureSyncBackend()
    tr_no_env._pool._network_backend = b_no_env
    with pytest.raises(httpx.ConnectError, match="stop after capturing"):
        tr_no_env.handle_request(httpx.Request("GET", "http://target.example/"))
    ctx_no_env = b_no_env.streams[0].proxy_ssl_contexts[0]
    assert ctx_no_env.verify_mode == ssl.CERT_REQUIRED
    assert ctx_no_env.cert_store_stats() == expected_no_env_stats

    # 2. trust_env=True with SSL_CERT_FILE must trust ONLY the configured enterprise CA
    tr_env = httpx.HTTPTransport(proxy="https://proxy.example:8443", trust_env=True)
    b_env = _CaptureSyncBackend()
    tr_env._pool._network_backend = b_env
    with pytest.raises(httpx.ConnectError, match="stop after capturing"):
        tr_env.handle_request(httpx.Request("GET", "http://target.example/"))
    ctx_env = b_env.streams[0].proxy_ssl_contexts[0]
    assert ctx_env.verify_mode == ssl.CERT_REQUIRED
    assert ctx_env.cert_store_stats()["x509_ca"] == 1

    # 3. Explicit Proxy(ssl_context=...) is preserved verbatim
    custom_ctx = ssl.create_default_context(cafile=str(ca_path))
    tr_custom = httpx.HTTPTransport(
        proxy=httpx.Proxy("https://proxy.example:8443", ssl_context=custom_ctx),
        trust_env=False,
    )
    b_custom = _CaptureSyncBackend()
    tr_custom._pool._network_backend = b_custom
    with pytest.raises(httpx.ConnectError, match="stop after capturing"):
        tr_custom.handle_request(httpx.Request("GET", "http://target.example/"))
    assert b_custom.streams[0].proxy_ssl_contexts[0] is custom_ctx

    # 4. Plain http:// proxy keeps proxy_ssl_context=None cleanly
    tr_http = httpx.HTTPTransport(proxy="http://proxy.example:8080", trust_env=False)
    assert tr_http._pool._proxy_ssl_context is None  # type: ignore[attr-defined]


@pytest.mark.anyio
async def test_pr43b_async_https_proxy_honors_trust_env_and_preserves_custom_ctx(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ca_path = _write_custom_ca(tmp_path)
    monkeypatch.setenv("SSL_CERT_FILE", str(ca_path))
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    expected_no_env_stats = create_ssl_context(
        verify=True, trust_env=False
    ).cert_store_stats()

    # 1. trust_env=False ignores SSL_CERT_FILE & origin verify=False
    tr_no_env = httpx.AsyncHTTPTransport(
        proxy="https://proxy.example:8443", verify=False, trust_env=False
    )
    b_no_env = _CaptureAsyncBackend()
    tr_no_env._pool._network_backend = b_no_env
    with pytest.raises(httpx.ConnectError, match="stop after capturing"):
        await tr_no_env.handle_async_request(
            httpx.Request("GET", "http://target.example/")
        )
    ctx_no_env = b_no_env.streams[0].proxy_ssl_contexts[0]
    assert ctx_no_env.verify_mode == ssl.CERT_REQUIRED
    assert ctx_no_env.cert_store_stats() == expected_no_env_stats

    # 2. trust_env=True loads ONLY SSL_CERT_FILE enterprise CA
    tr_env = httpx.AsyncHTTPTransport(
        proxy="https://proxy.example:8443", trust_env=True
    )
    b_env = _CaptureAsyncBackend()
    tr_env._pool._network_backend = b_env
    with pytest.raises(httpx.ConnectError, match="stop after capturing"):
        await tr_env.handle_async_request(
            httpx.Request("GET", "http://target.example/")
        )
    ctx_env = b_env.streams[0].proxy_ssl_contexts[0]
    assert ctx_env.verify_mode == ssl.CERT_REQUIRED
    assert ctx_env.cert_store_stats()["x509_ca"] == 1

    # 3. Explicit Proxy(ssl_context=...) is preserved verbatim
    custom_ctx = ssl.create_default_context(cafile=str(ca_path))
    tr_custom = httpx.AsyncHTTPTransport(
        proxy=httpx.Proxy("https://proxy.example:8443", ssl_context=custom_ctx),
        trust_env=False,
    )
    b_custom = _CaptureAsyncBackend()
    tr_custom._pool._network_backend = b_custom
    with pytest.raises(httpx.ConnectError, match="stop after capturing"):
        await tr_custom.handle_async_request(
            httpx.Request("GET", "http://target.example/")
        )
    assert b_custom.streams[0].proxy_ssl_contexts[0] is custom_ctx

    # 4. Plain http:// proxy keeps proxy_ssl_context=None cleanly
    tr_http = httpx.AsyncHTTPTransport(
        proxy="http://proxy.example:8080", trust_env=False
    )
    assert tr_http._pool._proxy_ssl_context is None  # type: ignore[attr-defined]
