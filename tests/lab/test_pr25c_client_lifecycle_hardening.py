from __future__ import annotations

import typing
from types import TracebackType

import anyio
import pytest

import httpx

# ---------------------------------------------------------------------------
# Helpers for Shared-Transport Lifecycle & Shielded Response Cleanup Tests
# ---------------------------------------------------------------------------


class _SyncLifecycleTransport(httpx.BaseTransport):
    def __init__(
        self,
        name: str,
        events: list[str],
        *,
        fail_enter: bool = False,
        fail_exit: bool = False,
        fail_close: bool = False,
    ) -> None:
        self._name = name
        self._events = events
        self._fail_enter = fail_enter
        self._fail_exit = fail_exit
        self._fail_close = fail_close

    def __enter__(self) -> _SyncLifecycleTransport:
        self._events.append(f"{self._name}:enter")
        if self._fail_enter:
            raise RuntimeError(f"{self._name}:enter-boom")
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None = None,
        exc_value: BaseException | None = None,
        traceback: TracebackType | None = None,
    ) -> None:
        self._events.append(f"{self._name}:exit")
        if self._fail_exit:
            raise RuntimeError(f"{self._name}:exit-boom")

    def close(self) -> None:
        self._events.append(f"{self._name}:close")
        if self._fail_close:
            raise RuntimeError(f"{self._name}:close-boom")


class _UnhashableEqualSyncTransport(_SyncLifecycleTransport):
    def __eq__(self, other: object) -> bool:
        return isinstance(other, _UnhashableEqualSyncTransport)


class _AsyncLifecycleTransport(httpx.AsyncBaseTransport):
    def __init__(
        self,
        name: str,
        events: list[str],
        *,
        fail_enter: bool = False,
        fail_exit: bool = False,
        fail_close: bool = False,
    ) -> None:
        self._name = name
        self._events = events
        self._fail_enter = fail_enter
        self._fail_exit = fail_exit
        self._fail_close = fail_close

    async def __aenter__(self) -> _AsyncLifecycleTransport:
        self._events.append(f"{self._name}:aenter")
        if self._fail_enter:
            raise RuntimeError(f"{self._name}:aenter-boom")
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None = None,
        exc_value: BaseException | None = None,
        traceback: TracebackType | None = None,
    ) -> None:
        self._events.append(f"{self._name}:aexit")
        if self._fail_exit:
            raise RuntimeError(f"{self._name}:aexit-boom")

    async def aclose(self) -> None:
        self._events.append(f"{self._name}:aclose")
        if self._fail_close:
            raise RuntimeError(f"{self._name}:aclose-boom")


class _UnhashableEqualAsyncTransport(_AsyncLifecycleTransport):
    def __eq__(self, other: object) -> bool:
        return isinstance(other, _UnhashableEqualAsyncTransport)


class _CheckpointAsyncStream(httpx.AsyncByteStream):
    def __init__(
        self,
        *,
        cancel_scope: anyio.CancelScope | None = None,
    ) -> None:
        self._cancel_scope = cancel_scope
        self.closed = False

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        yield b"chunk-1"
        if self._cancel_scope is not None:
            self._cancel_scope.cancel()
            await anyio.sleep(0)

    async def aclose(self) -> None:
        await anyio.sleep(0)
        self.closed = True


class _CheckpointResponse(httpx.Response):
    def __init__(
        self,
        status_code: int,
        *,
        headers: dict[str, str] | None = None,
        stream: _CheckpointAsyncStream,
    ) -> None:
        super().__init__(status_code, headers=headers, stream=stream)
        self.checkpoint_stream = stream
        self.aclose_started = 0
        self.aclose_completed = 0

    async def aclose(self) -> None:
        self.aclose_started += 1
        await anyio.sleep(0)
        self.aclose_completed += 1
        await super().aclose()


class _FixedResponseTransport(httpx.AsyncBaseTransport):
    def __init__(
        self,
        factory: typing.Callable[[httpx.Request], httpx.Response],
        *,
        consume_one_request_chunk: bool = False,
    ) -> None:
        self._factory = factory
        self._consume_one_request_chunk = consume_one_request_chunk

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if self._consume_one_request_chunk:
            assert isinstance(request.stream, httpx.AsyncByteStream)
            ait = aiter(request.stream)
            assert await anext(ait) == b"part-1"
        return self._factory(request)


# ---------------------------------------------------------------------------
# 1. Shared-Transport Lifecycle Deduplication (Sync Client)
# ---------------------------------------------------------------------------


def test_pr25c_shared_transport_lifecycle_dedup_sync() -> None:
    # (a) Same transport shared across transport= + multiple mounts= + None mount
    events_ctx: list[str] = []
    shared_ctx = _SyncLifecycleTransport("shared", events_ctx)
    with httpx.Client(
        transport=shared_ctx,
        mounts={
            "http://a.test": shared_ctx,
            "http://b.test": shared_ctx,
            "http://bypass.test": None,
        },
        trust_env=False,
    ):
        pass
    assert events_ctx == ["shared:enter", "shared:exit"]

    events_close: list[str] = []
    shared_close = _SyncLifecycleTransport("shared", events_close)
    client_close = httpx.Client(
        transport=shared_close,
        mounts={
            "http://a.test": shared_close,
            "http://b.test": shared_close,
            "http://bypass.test": None,
        },
        trust_env=False,
    )
    client_close.close()
    client_close.close()
    assert events_close == ["shared:close"]

    # (b) Distinct primary + shared mount across multiple patterns + primary in mount
    events_multi: list[str] = []
    t0 = _SyncLifecycleTransport("t0", events_multi)
    t1 = _SyncLifecycleTransport("t1", events_multi)
    with httpx.Client(
        transport=t0,
        mounts={
            "http://longer-a.test": t1,
            "http://mid-b.test": t1,
            "http://c.test": t0,
            "http://d.test": None,
        },
        trust_env=False,
    ):
        pass
    assert events_multi == ["t0:enter", "t1:enter", "t0:exit", "t1:exit"]

    events_multi_close: list[str] = []
    mc0 = _SyncLifecycleTransport("t0", events_multi_close)
    mc1 = _SyncLifecycleTransport("t1", events_multi_close)
    mc_client = httpx.Client(
        transport=mc0,
        mounts={
            "http://longer-a.test": mc1,
            "http://mid-b.test": mc1,
            "http://c.test": mc0,
            "http://d.test": None,
        },
        trust_env=False,
    )
    mc_client.close()
    assert events_multi_close == ["t0:close", "t1:close"]

    # (c) Deduplication uses object identity (works on unhashable custom-__eq__ classes)
    eq_events: list[str] = []
    eq0 = _UnhashableEqualSyncTransport("eq0", eq_events)
    eq1 = _UnhashableEqualSyncTransport("eq1", eq_events)
    assert eq0 == eq1
    with pytest.raises(TypeError):
        hash(eq0)
    with httpx.Client(
        transport=eq0,
        mounts={"http://a.test": eq1, "http://b.test": eq1, "http://c.test": eq0},
        trust_env=False,
    ):
        pass
    assert eq_events == ["eq0:enter", "eq1:enter", "eq0:exit", "eq1:exit"]

    # (d) Partial __enter__ failure unwinds unique entered transports in reverse order
    unwind_events: list[str] = []
    u0 = _SyncLifecycleTransport("u0", unwind_events)
    u1 = _SyncLifecycleTransport("u1", unwind_events, fail_exit=True)
    u2 = _SyncLifecycleTransport("u2", unwind_events, fail_enter=True)
    with pytest.raises(RuntimeError, match="u2:enter-boom"):
        with httpx.Client(
            transport=u0,
            mounts={
                "http://zzz-first.test": u1,
                "http://yy-dup.test": u1,
                "http://x-dup0.test": u0,
                "http://w-none.test": None,
                "http://a.test": u2,
            },
            trust_env=False,
        ):
            pass  # pragma: no cover
    assert unwind_events == ["u0:enter", "u1:enter", "u2:enter", "u1:exit", "u0:exit"]

    # (e) Multi-transport close() & __exit__() preserve first exception, close once each
    err_close_events: list[str] = []
    ec0 = _SyncLifecycleTransport("ec0", err_close_events, fail_close=True)
    ec1 = _SyncLifecycleTransport("ec1", err_close_events, fail_close=True)
    ec2 = _SyncLifecycleTransport("ec2", err_close_events)
    ec_client = httpx.Client(
        transport=ec0,
        mounts={
            "http://zzz-one.test": ec1,
            "http://yy-one-dup.test": ec1,
            "http://xx-zero-dup.test": ec0,
            "http://a.test": ec2,
            "http://b.test": ec2,
        },
        trust_env=False,
    )
    with pytest.raises(RuntimeError, match="ec0:close-boom"):
        ec_client.close()
    assert err_close_events == ["ec0:close", "ec1:close", "ec2:close"]

    err_exit_events: list[str] = []
    ex0 = _SyncLifecycleTransport("ex0", err_exit_events, fail_exit=True)
    ex1 = _SyncLifecycleTransport("ex1", err_exit_events, fail_exit=True)
    ex2 = _SyncLifecycleTransport("ex2", err_exit_events)
    with pytest.raises(RuntimeError, match="ex0:exit-boom"):
        with httpx.Client(
            transport=ex0,
            mounts={
                "http://zzz-one.test": ex1,
                "http://yy-one-dup.test": ex1,
                "http://xx-zero-dup.test": ex0,
                "http://a.test": ex2,
                "http://b.test": ex2,
            },
            trust_env=False,
        ):
            pass
    assert err_exit_events == [
        "ex0:enter",
        "ex1:enter",
        "ex2:enter",
        "ex0:exit",
        "ex1:exit",
        "ex2:exit",
    ]


# ---------------------------------------------------------------------------
# 2. Shared-Transport Lifecycle Deduplication (AsyncClient: asyncio & trio)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr25c_shared_transport_lifecycle_dedup_async() -> None:
    # (a) Same transport shared across transport= + multiple mounts= + None mount
    events_ctx: list[str] = []
    shared_ctx = _AsyncLifecycleTransport("shared", events_ctx)
    async with httpx.AsyncClient(
        transport=shared_ctx,
        mounts={
            "http://a.test": shared_ctx,
            "http://b.test": shared_ctx,
            "http://bypass.test": None,
        },
        trust_env=False,
    ):
        pass
    assert events_ctx == ["shared:aenter", "shared:aexit"]

    events_close: list[str] = []
    shared_close = _AsyncLifecycleTransport("shared", events_close)
    client_close = httpx.AsyncClient(
        transport=shared_close,
        mounts={
            "http://a.test": shared_close,
            "http://b.test": shared_close,
            "http://bypass.test": None,
        },
        trust_env=False,
    )
    await client_close.aclose()
    await client_close.aclose()
    assert events_close == ["shared:aclose"]

    # (b) Distinct primary + shared mount across multiple patterns + primary in mount
    events_multi: list[str] = []
    t0 = _AsyncLifecycleTransport("t0", events_multi)
    t1 = _AsyncLifecycleTransport("t1", events_multi)
    async with httpx.AsyncClient(
        transport=t0,
        mounts={
            "http://longer-a.test": t1,
            "http://mid-b.test": t1,
            "http://c.test": t0,
            "http://d.test": None,
        },
        trust_env=False,
    ):
        pass
    assert events_multi == ["t0:aenter", "t1:aenter", "t0:aexit", "t1:aexit"]

    events_multi_close: list[str] = []
    mc0 = _AsyncLifecycleTransport("t0", events_multi_close)
    mc1 = _AsyncLifecycleTransport("t1", events_multi_close)
    mc_client = httpx.AsyncClient(
        transport=mc0,
        mounts={
            "http://longer-a.test": mc1,
            "http://mid-b.test": mc1,
            "http://c.test": mc0,
            "http://d.test": None,
        },
        trust_env=False,
    )
    await mc_client.aclose()
    assert events_multi_close == ["t0:aclose", "t1:aclose"]

    # (c) Deduplication uses object identity (works on unhashable custom-__eq__ classes)
    eq_events: list[str] = []
    eq0 = _UnhashableEqualAsyncTransport("eq0", eq_events)
    eq1 = _UnhashableEqualAsyncTransport("eq1", eq_events)
    assert eq0 == eq1
    with pytest.raises(TypeError):
        hash(eq0)
    async with httpx.AsyncClient(
        transport=eq0,
        mounts={"http://a.test": eq1, "http://b.test": eq1, "http://c.test": eq0},
        trust_env=False,
    ):
        pass
    assert eq_events == ["eq0:aenter", "eq1:aenter", "eq0:aexit", "eq1:aexit"]

    # (d) Partial __aenter__ failure unwinds unique entered transports in reverse order
    unwind_events: list[str] = []
    u0 = _AsyncLifecycleTransport("u0", unwind_events)
    u1 = _AsyncLifecycleTransport("u1", unwind_events, fail_exit=True)
    u2 = _AsyncLifecycleTransport("u2", unwind_events, fail_enter=True)
    with pytest.raises(RuntimeError, match="u2:aenter-boom"):
        async with httpx.AsyncClient(
            transport=u0,
            mounts={
                "http://zzz-first.test": u1,
                "http://yy-dup.test": u1,
                "http://x-dup0.test": u0,
                "http://w-none.test": None,
                "http://a.test": u2,
            },
            trust_env=False,
        ):
            pass  # pragma: no cover
    assert unwind_events == [
        "u0:aenter",
        "u1:aenter",
        "u2:aenter",
        "u1:aexit",
        "u0:aexit",
    ]

    # (e) Multi-transport aclose() & __aexit__() preserve first exception, close once
    err_close_events: list[str] = []
    ec0 = _AsyncLifecycleTransport("ec0", err_close_events, fail_close=True)
    ec1 = _AsyncLifecycleTransport("ec1", err_close_events, fail_close=True)
    ec2 = _AsyncLifecycleTransport("ec2", err_close_events)
    ec_client = httpx.AsyncClient(
        transport=ec0,
        mounts={
            "http://zzz-one.test": ec1,
            "http://yy-one-dup.test": ec1,
            "http://xx-zero-dup.test": ec0,
            "http://a.test": ec2,
            "http://b.test": ec2,
        },
        trust_env=False,
    )
    with pytest.raises(RuntimeError, match="ec0:aclose-boom"):
        await ec_client.aclose()
    assert err_close_events == ["ec0:aclose", "ec1:aclose", "ec2:aclose"]

    err_exit_events: list[str] = []
    ex0 = _AsyncLifecycleTransport("ex0", err_exit_events, fail_exit=True)
    ex1 = _AsyncLifecycleTransport("ex1", err_exit_events, fail_exit=True)
    ex2 = _AsyncLifecycleTransport("ex2", err_exit_events)
    with pytest.raises(RuntimeError, match="ex0:aexit-boom"):
        async with httpx.AsyncClient(
            transport=ex0,
            mounts={
                "http://zzz-one.test": ex1,
                "http://yy-one-dup.test": ex1,
                "http://xx-zero-dup.test": ex0,
                "http://a.test": ex2,
                "http://b.test": ex2,
            },
            trust_env=False,
        ):
            pass
    assert err_exit_events == [
        "ex0:aenter",
        "ex1:aenter",
        "ex2:aenter",
        "ex0:aexit",
        "ex1:aexit",
        "ex2:aexit",
    ]


# ---------------------------------------------------------------------------
# 3. Cancellation-Shielded response.aclose() in AsyncClient (asyncio & trio)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr25c_shielded_response_aclose_stream_and_send() -> None:
    # Site 1a: AsyncClient.stream() finally shields custom Response.aclose()
    stream_resp_holder: list[_CheckpointResponse] = []

    def _make_stream_resp(request: httpx.Request) -> httpx.Response:
        resp = _CheckpointResponse(200, stream=_CheckpointAsyncStream())
        stream_resp_holder.append(resp)
        return resp

    with anyio.CancelScope() as scope1:
        async with httpx.AsyncClient(
            transport=_FixedResponseTransport(_make_stream_resp),
            trust_env=False,
        ) as client:
            async with client.stream("GET", "http://example.test/stream") as resp:
                assert resp is stream_resp_holder[0]
                scope1.cancel()
                await anyio.sleep(0)

    assert scope1.cancelled_caught is True
    assert stream_resp_holder[0].aclose_completed == 1
    assert stream_resp_holder[0].is_closed is True
    assert stream_resp_holder[0].checkpoint_stream.closed is True

    # Site 1b: Standard httpx.Response with nested shield has zero double-shield issues
    plain_stream = _CheckpointAsyncStream()

    def _make_plain_resp(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=plain_stream)

    with anyio.CancelScope() as scope_plain:
        async with httpx.AsyncClient(
            transport=_FixedResponseTransport(_make_plain_resp),
            trust_env=False,
        ) as client:
            async with client.stream("GET", "http://example.test/plain") as resp:
                assert resp.status_code == 200
                scope_plain.cancel()
                await anyio.sleep(0)

    assert scope_plain.cancelled_caught is True
    assert plain_stream.closed is True

    # Non-cancelled baseline read closes response cleanly
    ok_stream = _CheckpointAsyncStream()
    async with httpx.AsyncClient(
        transport=_FixedResponseTransport(
            lambda req: _CheckpointResponse(200, stream=ok_stream)
        ),
        trust_env=False,
    ) as client:
        ok_resp = await client.get("http://example.test/ok")
    assert ok_resp.content == b"chunk-1"
    assert ok_resp.is_closed is True
    assert ok_stream.closed is True

    # Site 2: AsyncClient.send() except shields response.aclose() on aread() cancel
    send_resp_holder: list[_CheckpointResponse] = []

    with anyio.CancelScope() as scope2:

        def _make_send_resp(request: httpx.Request) -> httpx.Response:
            resp = _CheckpointResponse(
                200, stream=_CheckpointAsyncStream(cancel_scope=scope2)
            )
            send_resp_holder.append(resp)
            return resp

        async with httpx.AsyncClient(
            transport=_FixedResponseTransport(_make_send_resp),
            trust_env=False,
        ) as client:
            await client.get("http://example.test/send")

    assert scope2.cancelled_caught is True
    assert send_resp_holder[0].aclose_completed == 1
    assert send_resp_holder[0].is_closed is True
    assert send_resp_holder[0].checkpoint_stream.closed is True


@pytest.mark.anyio
async def test_pr25c_shielded_response_aclose_handling_auth() -> None:
    # Site 3a: _send_handling_auth() except on auth_flow.asend() cancellation
    auth_asend_holder: list[_CheckpointResponse] = []

    with anyio.CancelScope() as scope3a:

        class _CancelInAsendAuth(httpx.Auth):
            async def async_auth_flow(
                self, request: httpx.Request
            ) -> typing.AsyncGenerator[httpx.Request, httpx.Response]:
                yield request
                scope3a.cancel()
                await anyio.sleep(0)

        def _make_resp3a(request: httpx.Request) -> httpx.Response:
            resp = _CheckpointResponse(200, stream=_CheckpointAsyncStream())
            auth_asend_holder.append(resp)
            return resp

        async with httpx.AsyncClient(
            transport=_FixedResponseTransport(_make_resp3a),
            auth=_CancelInAsendAuth(),
            trust_env=False,
        ) as client:
            await client.get("http://example.test/auth-asend")

    assert scope3a.cancelled_caught is True
    assert auth_asend_holder[0].aclose_completed == 1
    assert auth_asend_holder[0].is_closed is True
    assert auth_asend_holder[0].checkpoint_stream.closed is True

    # Site 3b: _send_handling_auth() except on response.aread() cancellation
    auth_aread_holder: list[_CheckpointResponse] = []

    with anyio.CancelScope() as scope3b:

        class _RetryAuth(httpx.Auth):
            async def async_auth_flow(
                self, request: httpx.Request
            ) -> typing.AsyncGenerator[httpx.Request, httpx.Response]:
                yield request
                yield httpx.Request("GET", "http://example.test/auth-retry")

        def _make_resp3b(request: httpx.Request) -> httpx.Response:
            resp = _CheckpointResponse(
                401, stream=_CheckpointAsyncStream(cancel_scope=scope3b)
            )
            auth_aread_holder.append(resp)
            return resp

        async with httpx.AsyncClient(
            transport=_FixedResponseTransport(_make_resp3b),
            auth=_RetryAuth(),
            trust_env=False,
        ) as client:
            await client.get("http://example.test/auth-aread")

    assert scope3b.cancelled_caught is True
    assert auth_aread_holder[0].aclose_completed == 1
    assert auth_aread_holder[0].is_closed is True
    assert auth_aread_holder[0].checkpoint_stream.closed is True

    # Site 4: _send_handling_auth() finally when auth_flow.aclose() raises under cancel
    auth_fin_holder: list[_CheckpointResponse] = []

    with anyio.CancelScope() as scope4:

        class _ErrorInFinallyAuth(httpx.Auth):
            async def async_auth_flow(
                self, request: httpx.Request
            ) -> typing.AsyncGenerator[httpx.Request, httpx.Response]:
                try:
                    yield request
                finally:
                    scope4.cancel()
                    raise RuntimeError("auth-aclose-boom")

        def _make_resp4(request: httpx.Request) -> httpx.Response:
            resp = _CheckpointResponse(200, stream=_CheckpointAsyncStream())
            auth_fin_holder.append(resp)
            return resp

        async with httpx.AsyncClient(
            transport=_FixedResponseTransport(_make_resp4),
            auth=_ErrorInFinallyAuth(),
            trust_env=False,
        ) as client:
            with pytest.raises(RuntimeError, match="auth-aclose-boom"):
                await client.get("http://example.test/auth-finally")

    assert auth_fin_holder[0].aclose_completed == 1
    assert auth_fin_holder[0].is_closed is True
    assert auth_fin_holder[0].checkpoint_stream.closed is True


@pytest.mark.anyio
async def test_pr25c_shielded_response_aclose_redirects_and_single_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Site 5a: _send_handling_redirects() except on response hook cancellation
    hook_holder: list[_CheckpointResponse] = []

    with anyio.CancelScope() as scope5a:

        async def _cancel_hook(response: httpx.Response) -> None:
            scope5a.cancel()
            await anyio.sleep(0)

        def _make_resp5a(request: httpx.Request) -> httpx.Response:
            resp = _CheckpointResponse(200, stream=_CheckpointAsyncStream())
            hook_holder.append(resp)
            return resp

        async with httpx.AsyncClient(
            transport=_FixedResponseTransport(_make_resp5a),
            event_hooks={"response": [_cancel_hook]},
            trust_env=False,
        ) as client:
            await client.get("http://example.test/hook")

    assert scope5a.cancelled_caught is True
    assert hook_holder[0].aclose_completed == 1
    assert hook_holder[0].is_closed is True
    assert hook_holder[0].checkpoint_stream.closed is True

    # Site 5b: _send_handling_redirects() except on redirect response.aread() cancel
    redir_holder: list[_CheckpointResponse] = []

    with anyio.CancelScope() as scope5b:

        def _make_resp5b(request: httpx.Request) -> httpx.Response:
            resp = _CheckpointResponse(
                302,
                headers={"Location": "http://example.test/next"},
                stream=_CheckpointAsyncStream(cancel_scope=scope5b),
            )
            redir_holder.append(resp)
            return resp

        async with httpx.AsyncClient(
            transport=_FixedResponseTransport(_make_resp5b),
            follow_redirects=True,
            trust_env=False,
        ) as client:
            await client.get("http://example.test/redirect")

    assert scope5b.cancelled_caught is True
    assert redir_holder[0].aclose_completed == 1
    assert redir_holder[0].is_closed is True
    assert redir_holder[0].checkpoint_stream.closed is True

    # Site 6a: _send_single_request() except on upload generator finalize error + cancel
    single_err_holder: list[_CheckpointResponse] = []

    with anyio.CancelScope() as scope6a:

        async def _upload_gen() -> typing.AsyncIterator[bytes]:
            try:
                yield b"part-1"
                yield b"part-2"  # pragma: no cover
            finally:
                scope6a.cancel()
                raise RuntimeError("upload-finalize-boom")

        def _make_resp6a(request: httpx.Request) -> httpx.Response:
            resp = _CheckpointResponse(200, stream=_CheckpointAsyncStream())
            single_err_holder.append(resp)
            return resp

        async with httpx.AsyncClient(
            transport=_FixedResponseTransport(
                _make_resp6a, consume_one_request_chunk=True
            ),
            trust_env=False,
        ) as client:
            with pytest.raises(RuntimeError, match="upload-finalize-boom"):
                await client.post("http://example.test/upload", content=_upload_gen())

    assert single_err_holder[0].aclose_completed == 1
    assert single_err_holder[0].is_closed is True
    assert single_err_holder[0].checkpoint_stream.closed is True

    # Site 6b: _send_single_request() except on extract_cookies error under cancel
    single_cancel_holder: list[_CheckpointResponse] = []

    with anyio.CancelScope() as scope6b:

        def _make_resp6b(request: httpx.Request) -> httpx.Response:
            resp = _CheckpointResponse(200, stream=_CheckpointAsyncStream())
            single_cancel_holder.append(resp)
            return resp

        async with httpx.AsyncClient(
            transport=_FixedResponseTransport(_make_resp6b),
            trust_env=False,
        ) as client:

            def _fail_under_cancel(response: httpx.Response) -> None:
                scope6b.cancel()
                raise RuntimeError("cookie-extract-boom")

            monkeypatch.setattr(client.cookies, "extract_cookies", _fail_under_cancel)
            with pytest.raises(RuntimeError, match="cookie-extract-boom"):
                await client.get("http://example.test/single-cancel")

    assert single_cancel_holder[0].aclose_completed == 1
    assert single_cancel_holder[0].is_closed is True
    assert single_cancel_holder[0].checkpoint_stream.closed is True
