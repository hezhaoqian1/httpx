from __future__ import annotations

import inspect
import types
import typing
import warnings

import anyio
import pytest

import httpx
from httpx._models import _scope_cookies_for_url
from httpx._types import AsyncByteStream, SyncByteStream


class _TrackedSyncStream(SyncByteStream):
    def __init__(self, *, fail_on_close: bool = False) -> None:
        self.closed = 0
        self._fail_on_close = fail_on_close

    def __iter__(self) -> typing.Iterator[bytes]:
        yield b"payload"  # pragma: no cover

    def close(self) -> None:
        self.closed += 1
        if self._fail_on_close:
            raise RuntimeError("sync-close-boom")


class _TrackedAsyncStream(AsyncByteStream):
    def __init__(self, *, fail_on_close: bool = False) -> None:
        self.closed = 0
        self._fail_on_close = fail_on_close

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        yield b"payload"  # pragma: no cover

    async def aclose(self) -> None:
        await anyio.lowlevel.checkpoint()
        self.closed += 1
        if self._fail_on_close:
            raise RuntimeError("async-close-boom")


# ---------------------------------------------------------------------------
# Finding #4 (P1): Cookies.__init__ & _scope_cookies_for_url reject invalid
# non-CookieJar inputs with TypeError and support read-only Mapping objects.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_cookies", [123, "bad", (("a", "b"),), object()])
def test_pr51b_cookies_rejects_invalid_types_fail_fast(
    bad_cookies: typing.Any,
) -> None:
    with pytest.raises(TypeError, match="Invalid type for 'cookies'"):
        httpx.Cookies(bad_cookies)

    with pytest.raises(TypeError, match="Invalid type for 'cookies'"):
        httpx.Client(cookies=bad_cookies)

    with pytest.raises(TypeError, match="Invalid type for 'cookies'"):
        httpx.Client(base_url="https://origin.example", cookies=bad_cookies)

    with pytest.raises(TypeError, match="Invalid type for 'cookies'"):
        httpx.AsyncClient(base_url="https://origin.example", cookies=bad_cookies)

    with pytest.raises(TypeError, match="Invalid type for 'cookies'"):
        httpx.Request("GET", "https://origin.example/", cookies=bad_cookies)


@pytest.mark.anyio
async def test_pr51b_cookies_supports_mapping_and_scopes_on_base_url() -> None:
    ro_cookies = types.MappingProxyType({"sid": "SECRET"})

    ck = httpx.Cookies(ro_cookies)  # type: ignore[arg-type]
    assert ck["sid"] == "SECRET"

    scoped = _scope_cookies_for_url(ro_cookies, "https://origin.example/")  # type: ignore[call-overload]
    assert isinstance(scoped, httpx.Cookies)
    scoped_list = list(scoped.jar)
    assert len(scoped_list) == 1
    assert scoped_list[0].domain == "origin.example"
    assert scoped_list[0].secure is True

    sync_seen: list[tuple[str, str | None]] = []

    def sync_handler(request: httpx.Request) -> httpx.Response:
        sync_seen.append((str(request.url), request.headers.get("cookie")))
        return httpx.Response(200)

    with httpx.Client(
        base_url="https://origin.example",
        cookies=ro_cookies,  # type: ignore[arg-type]
        transport=httpx.MockTransport(sync_handler),
    ) as sc:
        sc.get("/ok")
        sc.get("https://evil.example/steal")
        sc.get("http://origin.example/downgrade")

    assert sync_seen == [
        ("https://origin.example/ok", "sid=SECRET"),
        ("https://evil.example/steal", None),
        ("http://origin.example/downgrade", None),
    ]

    async_seen: list[tuple[str, str | None]] = []

    async def async_handler(request: httpx.Request) -> httpx.Response:
        async_seen.append((str(request.url), request.headers.get("cookie")))
        return httpx.Response(200)

    async with httpx.AsyncClient(
        base_url="https://origin.example",
        cookies=ro_cookies,  # type: ignore[arg-type]
        transport=httpx.MockTransport(async_handler),
    ) as ac:
        await ac.get("/ok")
        await ac.get("https://evil.example/steal")
        await ac.get("http://origin.example/downgrade")

    assert async_seen == [
        ("https://origin.example/ok", "sid=SECRET"),
        ("https://evil.example/steal", None),
        ("http://origin.example/downgrade", None),
    ]


# ---------------------------------------------------------------------------
# Finding #3 (P1): Pre-send failures in _api.py, Client, and AsyncClient
# deterministically close caller SyncByteStream/AsyncByteStream and primed
# generators without closing unstarted generators or double-closing.
# ---------------------------------------------------------------------------


def test_pr51b_top_level_api_closes_stream_and_primed_gen_on_setup_error() -> None:
    # 1. Invalid timeout / proxy / verify / url on httpx.post() and httpx.stream()
    cases: list[tuple[str, dict[str, typing.Any], type[Exception]]] = [
        ("http://example.com", {"timeout": float("nan")}, ValueError),
        ("http://example.com", {"proxy": "bad://proxy"}, ValueError),
        ("http://example.com", {"verify": ""}, ValueError),
        ("http://[::1", {}, httpx.InvalidURL),
    ]
    for url, kwargs, exc_type in cases:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            ts_req = _TrackedSyncStream()
            with pytest.raises(exc_type):
                httpx.post(url, content=ts_req, trust_env=False, **kwargs)
            assert ts_req.closed == 1

            ts_stream = _TrackedSyncStream()
            with pytest.raises(exc_type):
                with httpx.stream(
                    "POST", url, content=ts_stream, trust_env=False, **kwargs
                ):
                    pass  # pragma: no cover
            assert ts_stream.closed == 1

    # 2. Primed generator closed; unstarted generator preserved
    closed_flags: list[str] = []

    def _make_gen(tag: str) -> typing.Generator[bytes, None, None]:
        try:
            yield b"a"
            yield b"b"
        finally:
            closed_flags.append(tag)

    primed = _make_gen("primed")
    assert next(primed) == b"a"
    unstarted = _make_gen("unstarted")

    with pytest.raises(ValueError):
        httpx.post(
            "http://example.com",
            content=primed,
            timeout=float("nan"),
            trust_env=False,
        )
    assert inspect.getgeneratorstate(primed) == inspect.GEN_CLOSED
    assert closed_flags == ["primed"]

    with pytest.raises(ValueError):
        httpx.post(
            "http://example.com",
            content=unstarted,
            timeout=float("nan"),
            trust_env=False,
        )
    assert inspect.getgeneratorstate(unstarted) == inspect.GEN_CREATED
    assert list(unstarted) == [b"a", b"b"]
    assert closed_flags == ["primed", "unstarted"]

    # 3. Failing close() during cleanup must not mask original exception
    ts_boom = _TrackedSyncStream(fail_on_close=True)
    with pytest.raises(ValueError, match="NaN|nan|Invalid|positive|finite|timeout"):
        httpx.post(
            "http://example.com",
            content=ts_boom,
            timeout=float("nan"),
            trust_env=False,
        )
    assert ts_boom.closed == 1

    # 4. Generator whose close() raises must not mask original exception
    def _boom_close_gen() -> typing.Generator[bytes, None, None]:
        try:
            yield b"a"
        finally:
            raise RuntimeError("gen-close-boom")

    bg = _boom_close_gen()
    assert next(bg) == b"a"
    with pytest.raises(ValueError):
        httpx.post(
            "http://example.com",
            content=bg,
            timeout=float("nan"),
            trust_env=False,
        )


def test_pr51b_sync_client_request_and_stream_close_content_on_build_error() -> None:
    def never(request: httpx.Request) -> httpx.Response:
        raise AssertionError("transport must not run")  # pragma: no cover

    cases: list[tuple[str, dict[str, typing.Any], type[Exception]]] = [
        ("http://[::1", {}, httpx.InvalidURL),
        ("http://example.com", {"timeout": float("nan")}, ValueError),
        ("http://example.com", {"cookies": 123}, TypeError),
    ]
    with httpx.Client(transport=httpx.MockTransport(never), trust_env=False) as client:
        for url, kwargs, exc_type in cases:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", DeprecationWarning)
                ts1 = _TrackedSyncStream()
                with pytest.raises(exc_type):
                    client.post(url, content=ts1, **kwargs)
                assert ts1.closed == 1

                ts2 = _TrackedSyncStream()
                with pytest.raises(exc_type):
                    with client.stream("POST", url, content=ts2, **kwargs):
                        pass  # pragma: no cover
                assert ts2.closed == 1

        # Primed sync gen closed, unstarted sync gen preserved
        primed_closed = False

        def _sgen() -> typing.Generator[bytes, None, None]:
            nonlocal primed_closed
            try:
                yield b"x"
            finally:
                primed_closed = True

        sg = _sgen()
        assert next(sg) == b"x"
        with pytest.raises(httpx.InvalidURL):
            client.post("http://[::1", content=sg)
        assert primed_closed is True


@pytest.mark.anyio
async def test_pr51b_async_client_request_and_stream_close_content_on_build_error() -> (
    None
):
    async def never(request: httpx.Request) -> httpx.Response:
        raise AssertionError("transport must not run")  # pragma: no cover

    cases: list[tuple[str, dict[str, typing.Any], type[Exception]]] = [
        ("http://[::1", {}, httpx.InvalidURL),
        ("http://example.com", {"timeout": float("nan")}, ValueError),
        ("http://example.com", {"cookies": 123}, TypeError),
    ]
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(never), trust_env=False
    ) as client:
        for url, kwargs, exc_type in cases:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", DeprecationWarning)
                as1 = _TrackedAsyncStream()
                with pytest.raises(exc_type):
                    await client.post(url, content=as1, **kwargs)
                assert as1.closed == 1

                as2 = _TrackedAsyncStream()
                with pytest.raises(exc_type):
                    async with client.stream("POST", url, content=as2, **kwargs):
                        pass  # pragma: no cover
                assert as2.closed == 1

        # Failing aclose() must not mask original exception
        as_boom = _TrackedAsyncStream(fail_on_close=True)
        with pytest.raises(httpx.InvalidURL):
            await client.post("http://[::1", content=as_boom)
        assert as_boom.closed == 1

        # Primed async gen closed, unstarted async gen preserved, close error suppressed
        primed_closed = False
        unstarted_closed = False

        async def _agen(flag_name: str) -> typing.AsyncGenerator[bytes, None]:
            nonlocal primed_closed, unstarted_closed
            try:
                yield b"x"
                yield b"y"
            finally:
                if flag_name == "primed":
                    primed_closed = True
                else:
                    unstarted_closed = True

        ag_primed = _agen("primed")
        assert await anext(ag_primed) == b"x"
        with pytest.raises(httpx.InvalidURL):
            await client.post("http://[::1", content=ag_primed)
        assert primed_closed is True
        assert inspect.getasyncgenstate(ag_primed) == inspect.AGEN_CLOSED

        ag_unstarted = _agen("unstarted")
        with pytest.raises(httpx.InvalidURL):
            await client.post("http://[::1", content=ag_unstarted)
        assert inspect.getasyncgenstate(ag_unstarted) == inspect.AGEN_CREATED
        assert [c async for c in ag_unstarted] == [b"x", b"y"]
        assert unstarted_closed is True

        async def _boom_aclose_agen() -> typing.AsyncGenerator[bytes, None]:
            try:
                yield b"a"
            finally:
                raise RuntimeError("agen-aclose-boom")

        ag_boom = _boom_aclose_agen()
        assert await anext(ag_boom) == b"a"
        with pytest.raises(httpx.InvalidURL):
            await client.post("http://[::1", content=ag_boom)
