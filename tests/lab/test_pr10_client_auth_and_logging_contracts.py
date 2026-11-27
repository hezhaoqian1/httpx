from __future__ import annotations

import base64
import datetime
import inspect
import logging
import typing

import httpcore
import pytest

import httpx
from httpx._exceptions import request_context
from httpx._transports.default import map_httpcore_exceptions

# ---------------------------------------------------------------------------
# 1. Custom Auth Subclasses & Embedded URL Credentials (Sync, asyncio, trio)
# ---------------------------------------------------------------------------


class _CustomAuthFlow(httpx.Auth):
    def auth_flow(
        self, request: httpx.Request
    ) -> typing.Generator[httpx.Request, httpx.Response, None]:
        request.headers["X-Custom-Flow"] = "active"
        yield request


class _CustomSyncAsyncAuth(httpx.Auth):
    def sync_auth_flow(
        self, request: httpx.Request
    ) -> typing.Generator[httpx.Request, httpx.Response, None]:
        request.headers["X-Mode"] = "sync"
        yield request

    async def async_auth_flow(
        self, request: httpx.Request
    ) -> typing.AsyncGenerator[httpx.Request, httpx.Response]:
        request.headers["X-Mode"] = "async"
        yield request


@pytest.mark.anyio
async def test_pr10_custom_auth_subclasses_and_url_userinfo_credentials() -> None:
    def echo_auth(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "authorization": request.headers.get("authorization", ""),
                "x_custom_flow": request.headers.get("x-custom-flow", ""),
                "x_mode": request.headers.get("x-mode", ""),
            },
        )

    expected_basic = "Basic " + base64.b64encode(b"alice:secret").decode("ascii")

    # (a) Subclass overriding auth_flow (Sync & Async)
    with httpx.Client(
        transport=httpx.MockTransport(echo_auth), auth=_CustomAuthFlow()
    ) as sc1:
        r_s1 = sc1.get("https://auth.test/item")
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(echo_auth), auth=_CustomAuthFlow()
    ) as ac1:
        r_a1 = await ac1.get("https://auth.test/item")
    assert r_s1.json()["x_custom_flow"] == r_a1.json()["x_custom_flow"] == "active"

    # (b) Subclass overriding sync_auth_flow / async_auth_flow directly
    with httpx.Client(
        transport=httpx.MockTransport(echo_auth), auth=_CustomSyncAsyncAuth()
    ) as sc2:
        r_s2 = sc2.get("https://auth.test/item")
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(echo_auth), auth=_CustomSyncAsyncAuth()
    ) as ac2:
        r_a2 = await ac2.get("https://auth.test/item")
    assert r_s2.json()["x_mode"] == "sync"
    assert r_a2.json()["x_mode"] == "async"

    # (c) Embedded URL credentials with auth=None (and plain URL with auth=None)
    with httpx.Client(transport=httpx.MockTransport(echo_auth)) as sc3:
        r_s_cred = sc3.get("https://alice:secret@auth.test/item")
        r_s_plain = sc3.get("https://plain.test/item")
    async with httpx.AsyncClient(transport=httpx.MockTransport(echo_auth)) as ac3:
        r_a_cred = await ac3.get("https://alice:secret@auth.test/item")
        r_a_plain = await ac3.get("https://plain.test/item")

    assert (
        r_s_cred.json()["authorization"]
        == r_a_cred.json()["authorization"]
        == expected_basic
    )
    assert r_s_plain.json()["authorization"] == r_a_plain.json()["authorization"] == ""


# ---------------------------------------------------------------------------
# 2. INFO Logging Parity & Password Scrubbing (caplog, Sync, asyncio, trio)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr10_info_logging_parity_and_level_gating(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def ok_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="ok")

    expected_msg = (
        'HTTP Request: GET https://alice:[secure]@log.test/ok "HTTP/1.1 200 OK"'
    )

    # (a) INFO enabled -> exact scrubbed record emitted for Sync & Async
    with caplog.at_level(logging.INFO, logger="httpx"):
        caplog.clear()
        with httpx.Client(transport=httpx.MockTransport(ok_handler)) as sc:
            sr = sc.get("https://alice:secret@log.test/ok")
        sync_msgs = [r.getMessage() for r in caplog.records if r.name == "httpx"]

        caplog.clear()
        async with httpx.AsyncClient(transport=httpx.MockTransport(ok_handler)) as ac:
            ar = await ac.get("https://alice:secret@log.test/ok")
        async_msgs = [r.getMessage() for r in caplog.records if r.name == "httpx"]

    assert sr.status_code == ar.status_code == 200
    assert sync_msgs == [expected_msg]
    assert async_msgs == [expected_msg]
    assert "secret" not in sync_msgs[0]
    assert "secret" not in async_msgs[0]

    # (b) WARNING level -> zero INFO records emitted, requests succeed cleanly
    with caplog.at_level(logging.WARNING, logger="httpx"):
        caplog.clear()
        with httpx.Client(transport=httpx.MockTransport(ok_handler)) as sc_warn:
            sr_w = sc_warn.get("https://log.test/ok")
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(ok_handler)
        ) as ac_warn:
            ar_w = await ac_warn.get("https://log.test/ok")
        info_records = [
            r for r in caplog.records if r.name == "httpx" and r.levelno == logging.INFO
        ]

    assert sr_w.status_code == ar_w.status_code == 200
    assert info_records == []


# ---------------------------------------------------------------------------
# 3. request_context & map_httpcore_exceptions Contracts
# ---------------------------------------------------------------------------


def test_pr10_request_context_and_map_httpcore_exceptions_contracts() -> None:
    req1 = httpx.Request("GET", "https://ctx.test/one")
    req2 = httpx.Request("GET", "https://ctx.test/two")

    # (a) request_context attaches req1 to RequestError lacking request
    with pytest.raises(httpx.RequestError) as exc1:
        with request_context(request=req1):
            raise httpx.RequestError("boom")
    assert exc1.value.request is req1

    # (b) request_context(request=None) preserves an already-attached request
    with pytest.raises(httpx.ReadTimeout) as exc2:
        with request_context(request=None):
            raise httpx.ReadTimeout("orig", request=req1)
    assert exc2.value.request is req1

    # (c) Nested request_context updates with explicit non-None request
    with pytest.raises(httpx.RequestError) as exc3:
        with request_context(request=req2):
            with request_context(request=req1):
                raise httpx.RequestError("nested")
    assert exc3.value.request is req2

    # (d) Non-RequestError passes through unmodified
    with pytest.raises(ValueError, match="plain-error"):
        with request_context(request=req1):
            raise ValueError("plain-error")

    # (e) map_httpcore_exceptions reusable across consecutive blocks
    mapping_cases: list[tuple[Exception, type[httpx.HTTPError]]] = [
        (httpcore.ReadTimeout("rt"), httpx.ReadTimeout),
        (httpcore.ConnectError("ce"), httpx.ConnectError),
        (httpcore.RemoteProtocolError("rpe"), httpx.RemoteProtocolError),
    ]
    for core_exc, expected_httpx_exc in mapping_cases:
        with pytest.raises(expected_httpx_exc):
            with map_httpcore_exceptions():
                raise core_exc

    # Unrelated exception passes through untouched
    with pytest.raises(RuntimeError, match="not-httpcore"):
        with map_httpcore_exceptions():
            raise RuntimeError("not-httpcore")


# ---------------------------------------------------------------------------
# 4. BoundSyncStream / BoundAsyncStream & Response Generator Introspection
# ---------------------------------------------------------------------------


class _SyncStreamingTransport(httpx.BaseTransport):
    def handle_request(self, request: httpx.Request) -> httpx.Response:
        class _Stream(httpx.SyncByteStream):
            def __iter__(self) -> typing.Iterator[bytes]:
                yield b"chunk-1"
                yield b"chunk-2"

        return httpx.Response(200, stream=_Stream())


class _AsyncStreamingTransport(httpx.AsyncBaseTransport):
    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        class _Stream(httpx.AsyncByteStream):
            async def __aiter__(self) -> typing.AsyncIterator[bytes]:
                yield b"chunk-1"
                yield b"chunk-2"

        return httpx.Response(200, stream=_Stream())


@pytest.mark.anyio
async def test_pr10_response_generator_introspection_and_bound_stream_elapsed() -> None:
    # Generator / async-generator introspection contract
    assert inspect.isasyncgenfunction(httpx.Response.aiter_bytes) is True
    assert inspect.isasyncgenfunction(httpx.Response.aiter_raw) is True
    assert inspect.isgeneratorfunction(httpx.Response.iter_bytes) is True
    assert inspect.isgeneratorfunction(httpx.Response.iter_raw) is True

    # Sync buffered & streaming elapsed population via BoundSyncStream.close()
    with httpx.Client(transport=_SyncStreamingTransport()) as sc:
        sr_buf = sc.get("https://elapsed.test/buf")
        assert sr_buf.content == b"chunk-1chunk-2"
        assert isinstance(sr_buf.elapsed, datetime.timedelta)
        assert sr_buf.elapsed >= datetime.timedelta(0)

        with sc.stream("GET", "https://elapsed.test/stream") as sr_stream:
            with pytest.raises(RuntimeError):
                _ = sr_stream.elapsed
            body_s = b"".join(sr_stream.iter_bytes())
        assert body_s == b"chunk-1chunk-2"
        assert isinstance(sr_stream.elapsed, datetime.timedelta)
        assert sr_stream.elapsed >= datetime.timedelta(0)

    # Async buffered & streaming elapsed population via BoundAsyncStream.aclose()
    async with httpx.AsyncClient(transport=_AsyncStreamingTransport()) as ac:
        ar_buf = await ac.get("https://elapsed.test/buf")
        assert ar_buf.content == b"chunk-1chunk-2"
        assert isinstance(ar_buf.elapsed, datetime.timedelta)
        assert ar_buf.elapsed >= datetime.timedelta(0)

        async with ac.stream("GET", "https://elapsed.test/stream") as ar_stream:
            with pytest.raises(RuntimeError):
                _ = ar_stream.elapsed
            body_a = b"".join([c async for c in ar_stream.aiter_bytes()])
        assert body_a == b"chunk-1chunk-2"
        assert isinstance(ar_stream.elapsed, datetime.timedelta)
        assert ar_stream.elapsed >= datetime.timedelta(0)
