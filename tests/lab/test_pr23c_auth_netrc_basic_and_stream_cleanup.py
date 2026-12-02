from __future__ import annotations

import base64
import inspect
import pathlib
import typing

import anyio
import pytest

import httpx


def _basic(username: str, password: str) -> str:
    token = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
    return f"Basic {token}"


class _TrackedSyncStream(httpx.SyncByteStream):
    def __init__(self, *, fail_on_iter: bool = False) -> None:
        self._fail_on_iter = fail_on_iter
        self.close_count = 0

    def __iter__(self) -> typing.Iterator[bytes]:
        if self._fail_on_iter:
            raise RuntimeError("sync-stream-read-boom")
        yield b"sync-body"  # pragma: no cover

    def close(self) -> None:
        self.close_count += 1


class _TrackedAsyncStream(httpx.AsyncByteStream):
    def __init__(
        self,
        *,
        fail_on_iter: bool = False,
        checkpoint_on_aclose: bool = False,
    ) -> None:
        self._fail_on_iter = fail_on_iter
        self._checkpoint_on_aclose = checkpoint_on_aclose
        self.close_count = 0

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        if self._fail_on_iter:
            raise RuntimeError("async-stream-read-boom")
        yield b"async-body"  # pragma: no cover

    async def aclose(self) -> None:
        if self._checkpoint_on_aclose:
            await anyio.lowlevel.checkpoint()
        self.close_count += 1


# ---------------------------------------------------------------------------
# 1. [P1] NetRCAuth host normalization (case, trailing dot, IDN, IPv6)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr23c_netrc_host_normalization_prevents_default_leak_parity(
    tmp_path: pathlib.Path,
) -> None:
    netrc_path = tmp_path / ".netrc"
    netrc_path.write_text(
        "\n".join(
            [
                "machine EXAMPLE.COM login upper_u password upper_p",
                "machine example.org. login dot_u password dot_p",
                "machine bücher.example login uni_u password uni_p",
                "machine XN--MLL-HOA.EXAMPLE login puny_u password puny_p",
                (
                    "machine [2001:0db8:0000:0000:0000:0000:0000:0001] "
                    "login v6b_u password v6b_p"
                ),
                "machine 2001:0db8::2 login v6r_u password v6r_p",
                "machine nopass.example login nopass_u",
                "machine invalid:colon:host login badv6_u password badv6_p",
                "machine bad..ü.example login badidn_u password badidn_p",
                "default login default_u password default_secret",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    no_default_path = tmp_path / ".netrc-nodefault"
    no_default_path.write_text(
        "machine EXAMPLE.COM login only_u password only_p\n",
        encoding="utf-8",
    )

    def _echo_auth(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"auth": request.headers.get("Authorization")})

    cases: list[tuple[str, str | None]] = [
        ("https://example.com/", _basic("upper_u", "upper_p")),
        ("https://EXAMPLE.COM./", _basic("upper_u", "upper_p")),
        ("https://example.org/", _basic("dot_u", "dot_p")),
        ("https://example.org./", _basic("dot_u", "dot_p")),
        ("https://bücher.example/", _basic("uni_u", "uni_p")),
        ("https://bücher.example./", _basic("uni_u", "uni_p")),
        ("https://xn--bcher-kva.example/", _basic("uni_u", "uni_p")),
        ("https://müll.example/", _basic("puny_u", "puny_p")),
        ("https://xn--mll-hoa.example./", _basic("puny_u", "puny_p")),
        ("https://[2001:db8::1]/", _basic("v6b_u", "v6b_p")),
        (
            "https://[2001:0db8:0000:0000:0000:0000:0000:0001]/",
            _basic("v6b_u", "v6b_p"),
        ),
        ("https://[2001:db8::2]/", _basic("v6r_u", "v6r_p")),
        ("https://[2001:0db8:0:0::2]/", _basic("v6r_u", "v6r_p")),
        # Host present with no password MUST NOT fall back to default credentials!
        ("https://nopass.example/", None),
        # Unlisted host falls back to default credentials.
        ("https://unlisted.example/", _basic("default_u", "default_secret")),
    ]

    auth = httpx.NetRCAuth(str(netrc_path))
    auth_no_default = httpx.NetRCAuth(str(no_default_path))

    with httpx.Client(
        transport=httpx.MockTransport(_echo_auth), auth=auth, trust_env=False
    ) as sc:
        for url, expected in cases:
            assert sc.get(url).json() == {"auth": expected}, f"sync mismatch for {url}"

        r_none = sc.get("https://unlisted.example/", auth=auth_no_default)
        assert r_none.json() == {"auth": None}

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_echo_auth), auth=auth, trust_env=False
    ) as ac:
        for url, expected in cases:
            resp = await ac.get(url)
            assert resp.json() == {"auth": expected}, f"async mismatch for {url}"

        ar_none = await ac.get("https://unlisted.example/", auth=auth_no_default)
        assert ar_none.json() == {"auth": None}


# ---------------------------------------------------------------------------
# 2. [P1] BasicAuth & NetRCAuth RFC 7617 §2 colon-in-username rejection
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr23c_basic_and_netrc_reject_colon_in_username_rfc7617(
    tmp_path: pathlib.Path,
) -> None:
    # Direct BasicAuth (str & bytes) rejects ':' in username
    with pytest.raises(ValueError, match="must not contain ':'"):
        httpx.BasicAuth("alice:bob", "secret")
    with pytest.raises(ValueError, match="must not contain ':'"):
        httpx.BasicAuth(b"alice:bob", b"secret")

    # RFC 7617 §2 explicitly permits ':' in password
    ok_basic_str = httpx.BasicAuth("alice", "sec:ret")
    ok_basic_bytes = httpx.BasicAuth(b"alice", b"sec:ret")
    assert ok_basic_str._auth_header == _basic("alice", "sec:ret")
    assert ok_basic_bytes._auth_header == _basic("alice", "sec:ret")

    def _echo_auth(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"auth": request.headers.get("Authorization")})

    # Client / AsyncClient auth tuple & URL percent-encoded colon in username
    with pytest.raises(ValueError, match="must not contain ':'"):
        httpx.Client(auth=("alice:bob", "secret"))
    with pytest.raises(ValueError, match="must not contain ':'"):
        httpx.AsyncClient(auth=("alice:bob", "secret"))

    netrc_colon = tmp_path / ".netrc-colon"
    netrc_colon.write_text(
        "machine colon.example login alice:bob password secret\n",
        encoding="utf-8",
    )
    netrc_auth = httpx.NetRCAuth(str(netrc_colon))

    with httpx.Client(transport=httpx.MockTransport(_echo_auth), trust_env=False) as sc:
        with pytest.raises(ValueError, match="must not contain ':'"):
            sc.get("https://alice%3Abob:secret@example.com/")
        r_pw_colon = sc.get("https://alice:sec%3Aret@example.com/")
        assert r_pw_colon.json() == {"auth": _basic("alice", "sec:ret")}

        # NetRCAuth colon username fails pre-yield AND closes request.stream!
        s_stream = _TrackedSyncStream()
        with pytest.raises(ValueError, match="must not contain ':'"):
            sc.send(
                httpx.Request("POST", "https://colon.example/", stream=s_stream),
                auth=netrc_auth,
            )
        assert s_stream.close_count == 1

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_echo_auth), trust_env=False
    ) as ac:
        with pytest.raises(ValueError, match="must not contain ':'"):
            await ac.get("https://alice%3Abob:secret@example.com/")
        ar_pw_colon = await ac.get("https://alice:sec%3Aret@example.com/")
        assert ar_pw_colon.json() == {"auth": _basic("alice", "sec:ret")}

        a_stream = _TrackedAsyncStream()
        with pytest.raises(ValueError, match="must not contain ':'"):
            await ac.send(
                httpx.Request("POST", "https://colon.example/", stream=a_stream),
                auth=netrc_auth,
            )
        assert a_stream.close_count == 1


# ---------------------------------------------------------------------------
# 3. [P2] BaseClient._build_auth tuple validation & pre-yield stream cleanup
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr23c_build_auth_tuple_length_validation_parity() -> None:
    bad_tuples: tuple[typing.Any, ...] = ((), ("only_user",), ("u", "p", "extra"))

    def _echo_auth(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"auth": request.headers.get("Authorization")})

    for bad in bad_tuples:
        with pytest.raises(ValueError, match="2-tuple"):
            httpx.Client(auth=bad)
        with pytest.raises(ValueError, match="2-tuple"):
            httpx.AsyncClient(auth=bad)

    with httpx.Client(transport=httpx.MockTransport(_echo_auth), trust_env=False) as sc:
        for bad in bad_tuples:
            with pytest.raises(ValueError, match="2-tuple"):
                sc.auth = bad
            with pytest.raises(ValueError, match="2-tuple"):
                sc.get("https://example.com/", auth=bad)
        assert sc.get("https://example.com/", auth=("u", "p")).json() == {
            "auth": _basic("u", "p")
        }

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_echo_auth), trust_env=False
    ) as ac:
        for bad in bad_tuples:
            with pytest.raises(ValueError, match="2-tuple"):
                ac.auth = bad
            with pytest.raises(ValueError, match="2-tuple"):
                await ac.get("https://example.com/", auth=bad)
        resp = await ac.get("https://example.com/", auth=("u", "p"))
        assert resp.json() == {"auth": _basic("u", "p")}


@pytest.mark.anyio
async def test_pr23c_send_handling_auth_pre_yield_failure_closes_stream_parity() -> (
    None
):
    def _never_handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("transport must not run")  # pragma: no cover

    class _PreYieldBoomAuth(httpx.Auth):
        def auth_flow(
            self, request: httpx.Request
        ) -> typing.Generator[httpx.Request, httpx.Response, None]:
            raise RuntimeError("pre-yield-auth-boom")
            yield request  # pragma: no cover

    class _DirectBoomAuth(httpx.Auth):
        def sync_auth_flow(
            self, request: httpx.Request
        ) -> typing.Generator[httpx.Request, httpx.Response, None]:
            raise RuntimeError("direct-sync-auth-boom")

        def async_auth_flow(
            self, request: httpx.Request
        ) -> typing.AsyncGenerator[httpx.Request, httpx.Response]:
            raise RuntimeError("direct-async-auth-boom")

    class _EmptyFlowAuth(httpx.Auth):
        def auth_flow(
            self, request: httpx.Request
        ) -> typing.Generator[httpx.Request, httpx.Response, None]:
            if False:  # pragma: no cover
                yield request

    class _EmptyDirectFlowAuth(httpx.Auth):
        def sync_auth_flow(
            self, request: httpx.Request
        ) -> typing.Generator[httpx.Request, httpx.Response, None]:
            if False:  # pragma: no cover
                yield request

        async def async_auth_flow(
            self, request: httpx.Request
        ) -> typing.AsyncGenerator[httpx.Request, httpx.Response]:
            if False:  # pragma: no cover
                yield request

    class _RequiresBodyAuth(httpx.Auth):
        requires_request_body = True

        def auth_flow(
            self, request: httpx.Request
        ) -> typing.Generator[httpx.Request, httpx.Response, None]:
            raise AssertionError("body read should fail first")  # pragma: no cover
            yield request  # pragma: no cover

    def _boom_func_auth(request: httpx.Request) -> httpx.Request:
        raise RuntimeError("func-auth-boom")

    # 1. Pre-yield boom in Auth.auth_flow, FunctionAuth, direct *_auth_flow, empty flow
    sync_cases: list[
        tuple[
            httpx.Auth | typing.Callable[[httpx.Request], httpx.Request],
            type[BaseException],
            str | None,
        ]
    ] = [
        (_PreYieldBoomAuth(), RuntimeError, "pre-yield-auth-boom"),
        (_boom_func_auth, RuntimeError, "func-auth-boom"),
        (_DirectBoomAuth(), RuntimeError, "direct-sync-auth-boom"),
        (_EmptyFlowAuth(), RuntimeError, "at least one Request"),
        (_EmptyDirectFlowAuth(), RuntimeError, "at least one Request"),
    ]
    for auth_obj, expected_exc, match in sync_cases:
        s_stream = _TrackedSyncStream()
        with httpx.Client(
            transport=httpx.MockTransport(_never_handler), trust_env=False
        ) as sc:
            with pytest.raises(expected_exc, match=match):
                sc.send(
                    httpx.Request("POST", "https://example.com/", stream=s_stream),
                    auth=auth_obj,
                )
        assert s_stream.close_count == 1

    async_cases: list[
        tuple[
            httpx.Auth | typing.Callable[[httpx.Request], httpx.Request],
            type[BaseException],
            str | None,
        ]
    ] = [
        (_PreYieldBoomAuth(), RuntimeError, "pre-yield-auth-boom"),
        (_boom_func_auth, RuntimeError, "func-auth-boom"),
        (_DirectBoomAuth(), RuntimeError, "direct-async-auth-boom"),
        (_EmptyFlowAuth(), RuntimeError, "at least one Request"),
        (_EmptyDirectFlowAuth(), RuntimeError, "at least one Request"),
    ]
    for auth_obj, expected_exc, match in async_cases:
        a_stream = _TrackedAsyncStream()
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_never_handler), trust_env=False
        ) as ac:
            with pytest.raises(expected_exc, match=match):
                await ac.send(
                    httpx.Request("POST", "https://example.com/", stream=a_stream),
                    auth=auth_obj,
                )
        assert a_stream.close_count == 1

    # 2. Primed generators closed on pre-yield auth error; unstarted preserved!
    s_primed_closed: list[bool] = []
    s_unstarted_closed: list[bool] = []

    def _sgen(flag: list[bool]) -> typing.Generator[bytes, None, None]:
        try:
            yield b"p1"
            yield b"p2"
        finally:
            flag.append(True)

    sg_primed = _sgen(s_primed_closed)
    assert next(sg_primed) == b"p1"
    sg_unstarted = _sgen(s_unstarted_closed)

    with httpx.Client(
        transport=httpx.MockTransport(_never_handler), trust_env=False
    ) as sc:
        with pytest.raises(RuntimeError, match="pre-yield-auth-boom"):
            sc.post("https://example.com/", content=sg_primed, auth=_PreYieldBoomAuth())
        with pytest.raises(RuntimeError, match="pre-yield-auth-boom"):
            sc.post(
                "https://example.com/", content=sg_unstarted, auth=_PreYieldBoomAuth()
            )
    assert s_primed_closed == [True]
    assert inspect.getgeneratorstate(sg_primed) == inspect.GEN_CLOSED
    assert inspect.getgeneratorstate(sg_unstarted) == inspect.GEN_CREATED
    assert list(sg_unstarted) == [b"p1", b"p2"]
    assert s_unstarted_closed == [True]

    a_primed_closed: list[bool] = []
    a_unstarted_closed: list[bool] = []

    async def _agen(flag: list[bool]) -> typing.AsyncGenerator[bytes, None]:
        try:
            yield b"p1"
            yield b"p2"
        finally:
            flag.append(True)

    ag_primed = _agen(a_primed_closed)
    assert await anext(ag_primed) == b"p1"
    ag_unstarted = _agen(a_unstarted_closed)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_never_handler), trust_env=False
    ) as ac:
        with pytest.raises(RuntimeError, match="pre-yield-auth-boom"):
            await ac.post(
                "https://example.com/", content=ag_primed, auth=_PreYieldBoomAuth()
            )
        with pytest.raises(RuntimeError, match="pre-yield-auth-boom"):
            await ac.post(
                "https://example.com/", content=ag_unstarted, auth=_PreYieldBoomAuth()
            )
    assert a_primed_closed == [True]
    assert inspect.getasyncgenstate(ag_primed) == inspect.AGEN_CLOSED
    assert inspect.getasyncgenstate(ag_unstarted) == inspect.AGEN_CREATED
    assert [c async for c in ag_unstarted] == [b"p1", b"p2"]
    assert a_unstarted_closed == [True]

    # 3. Cancelled async_auth_flow before yield shields request.stream.aclose()
    auth_entered = anyio.Event()

    class _HangingAsyncAuth(httpx.Auth):
        async def async_auth_flow(
            self, request: httpx.Request
        ) -> typing.AsyncGenerator[httpx.Request, httpx.Response]:
            auth_entered.set()
            await anyio.sleep(10.0)
            yield request  # pragma: no cover

    cancel_stream = _TrackedAsyncStream(checkpoint_on_aclose=True)
    with anyio.CancelScope() as scope:

        async def _cancel() -> None:
            await auth_entered.wait()
            scope.cancel()

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_never_handler), trust_env=False
        ) as ac:
            async with anyio.create_task_group() as tg:
                tg.start_soon(_cancel)
                await ac.send(
                    httpx.Request("POST", "https://example.com/", stream=cancel_stream),
                    auth=_HangingAsyncAuth(),
                )
    assert scope.cancelled_caught is True
    assert cancel_stream.close_count == 1

    # 4. requires_request_body=True with failing stream -> closed ONCE (no double-close)
    s_rb = _TrackedSyncStream(fail_on_iter=True)
    with httpx.Client(
        transport=httpx.MockTransport(_never_handler), trust_env=False
    ) as sc:
        with pytest.raises(RuntimeError, match="sync-stream-read-boom"):
            sc.send(
                httpx.Request("POST", "https://example.com/", stream=s_rb),
                auth=_RequiresBodyAuth(),
            )
    assert s_rb.close_count == 1

    a_rb = _TrackedAsyncStream(fail_on_iter=True)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_never_handler), trust_env=False
    ) as ac:
        with pytest.raises(RuntimeError, match="async-stream-read-boom"):
            await ac.send(
                httpx.Request("POST", "https://example.com/", stream=a_rb),
                auth=_RequiresBodyAuth(),
            )
    assert a_rb.close_count == 1

    # 5. Wrong stream polarity preserves original auth error (no AttributeError)
    wrong_async = _TrackedAsyncStream()
    with httpx.Client(
        transport=httpx.MockTransport(_never_handler), trust_env=False
    ) as sc:
        with pytest.raises(RuntimeError, match="pre-yield-auth-boom"):
            sc.send(
                httpx.Request("POST", "https://example.com/", stream=wrong_async),
                auth=_PreYieldBoomAuth(),
            )
    assert wrong_async.close_count == 0

    wrong_sync = _TrackedSyncStream()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_never_handler), trust_env=False
    ) as ac:
        with pytest.raises(RuntimeError, match="pre-yield-auth-boom"):
            await ac.send(
                httpx.Request("POST", "https://example.com/", stream=wrong_sync),
                auth=_PreYieldBoomAuth(),
            )
    # PR-60B: AsyncClient closes mismatched SyncByteStream without masking auth error.
    assert wrong_sync.close_count == 1

    # 6. auth_flow.close()/aclose() raising when transport failed (response is None)
    class _FinallyBoomAuth(httpx.Auth):
        def auth_flow(
            self, request: httpx.Request
        ) -> typing.Generator[httpx.Request, httpx.Response, None]:
            try:
                yield request
            finally:
                raise RuntimeError("auth-finally-boom")

    def _transport_boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connect-boom")

    with httpx.Client(
        transport=httpx.MockTransport(_transport_boom), trust_env=False
    ) as sc:
        with pytest.raises(RuntimeError, match="auth-finally-boom"):
            sc.get("https://example.com/", auth=_FinallyBoomAuth())

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_transport_boom), trust_env=False
    ) as ac:
        with pytest.raises(RuntimeError, match="auth-finally-boom"):
            await ac.get("https://example.com/", auth=_FinallyBoomAuth())
