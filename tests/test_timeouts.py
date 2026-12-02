import sys
import typing

import httpcore
import pytest

import httpx
from httpx._transports.default import map_httpcore_exceptions


@pytest.mark.anyio
async def test_read_timeout(server):
    timeout = httpx.Timeout(None, read=1e-6)

    async with httpx.AsyncClient(timeout=timeout) as client:
        with pytest.raises(httpx.ReadTimeout):
            await client.get(server.url.copy_with(path="/slow_response"))


@pytest.mark.anyio
async def test_write_timeout(server):
    timeout = httpx.Timeout(None, write=1e-6)

    async with httpx.AsyncClient(timeout=timeout) as client:
        with pytest.raises(httpx.WriteTimeout):
            data = b"*" * 1024 * 1024 * 100
            await client.put(server.url.copy_with(path="/slow_response"), content=data)


@pytest.mark.anyio
@pytest.mark.network
async def test_connect_timeout(server):
    timeout = httpx.Timeout(None, connect=1e-6)

    async with httpx.AsyncClient(timeout=timeout) as client:
        with pytest.raises(httpx.ConnectTimeout):
            # See https://stackoverflow.com/questions/100841/
            await client.get("http://10.255.255.1/")


@pytest.mark.anyio
async def test_pool_timeout(server):
    limits = httpx.Limits(max_connections=1)
    timeout = httpx.Timeout(None, pool=1e-4)

    async with httpx.AsyncClient(limits=limits, timeout=timeout) as client:
        with pytest.raises(httpx.PoolTimeout):
            async with client.stream("GET", server.url):
                await client.get(server.url)


@pytest.mark.anyio
async def test_async_client_new_request_send_timeout(server):
    timeout = httpx.Timeout(1e-6)

    async with httpx.AsyncClient(timeout=timeout) as client:
        with pytest.raises(httpx.TimeoutException):
            await client.send(
                httpx.Request("GET", server.url.copy_with(path="/slow_response"))
            )


@pytest.mark.parametrize(
    "transport_cls", [httpx.HTTPTransport, httpx.AsyncHTTPTransport]
)
def test_transport_init_validation(
    transport_cls: type[httpx.HTTPTransport] | type[httpx.AsyncHTTPTransport],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(ValueError, match="http1"):
        transport_cls(http1=False, http2=False)

    with pytest.raises(TypeError, match="limits"):
        transport_cls(limits="invalid")  # type: ignore[arg-type]

    with pytest.raises(TypeError, match="proxy"):
        transport_cls(proxy=123)  # type: ignore[arg-type]

    # Accepts valid Proxy, URL, and str proxy values.
    proxy_obj = httpx.Proxy("http://127.0.0.1:8080")
    transport_cls(proxy=proxy_obj)
    transport_cls(proxy=httpx.URL("http://127.0.0.1:8080"))
    transport_cls(proxy="http://127.0.0.1:8080")

    # Eagerly checks h2 when http2=True.
    monkeypatch.setitem(sys.modules, "h2", None)
    with pytest.raises(ImportError, match="httpx\\[http2\\]"):
        transport_cls(http2=True)


def test_map_httpcore_exceptions_timeout_fallbacks() -> None:
    cases: list[tuple[type[Exception], type[httpx.HTTPError], str]] = [
        (httpcore.PoolTimeout, httpx.PoolTimeout, "pool"),
        (httpcore.ConnectTimeout, httpx.ConnectTimeout, "connecting"),
        (httpcore.ReadTimeout, httpx.ReadTimeout, "receiving"),
        (httpcore.WriteTimeout, httpx.WriteTimeout, "sending"),
        (httpcore.TimeoutException, httpx.TimeoutException, "timed out"),
    ]
    for core_exc, httpx_exc, needle in cases:
        with pytest.raises(httpx_exc) as exc_info:
            with map_httpcore_exceptions():
                raise core_exc()
        assert needle in str(exc_info.value).lower()

    with pytest.raises(httpx.ReadTimeout, match="^custom message$"):
        with map_httpcore_exceptions():
            raise httpcore.ReadTimeout("custom message")


class _FakeH2Conn:
    def __init__(
        self,
        *,
        handles: bool = True,
        max_streams: int | None = 2,
        events: dict[int, None] | None = None,
    ) -> None:
        self._handles = handles
        self._max_streams = max_streams
        self._events = events

    def can_handle_request(self, origin: typing.Any) -> bool:
        return self._handles


class _FakePool:
    def __init__(
        self,
        exc: Exception,
        connections: list[typing.Any] | None = None,
    ) -> None:
        self._exc = exc
        self._connections = connections or []

    def handle_request(self, req: typing.Any) -> typing.Any:
        raise self._exc

    async def handle_async_request(self, req: typing.Any) -> typing.Any:
        raise self._exc


def test_sync_transport_pool_timeout_and_h2_diagnostics() -> None:
    # Blank PoolTimeout includes redacted origin, max_connections, and pool_timeout.
    t1 = httpx.HTTPTransport(limits=httpx.Limits(max_connections=4))
    t1._pool = _FakePool(httpcore.PoolTimeout())  # type: ignore[assignment]
    req1 = httpx.Request(
        "GET",
        "https://user:secret@example.com:8443/path?token=xyz",
        extensions={"timeout": {"pool": 1.5}},
    )
    with pytest.raises(httpx.PoolTimeout) as exc1:
        t1.handle_request(req1)
    msg1 = str(exc1.value)
    assert "https://example.com:8443" in msg1
    assert "secret" not in msg1
    assert "token" not in msg1
    assert "max_connections=4" in msg1
    assert "pool_timeout=1.5s" in msg1
    assert exc1.value.request is req1

    # Blank PoolTimeout with no limits/timeout/origin produces clean fallback.
    t2 = httpx.HTTPTransport(limits=httpx.Limits(max_connections=None))
    t2._pool = _FakePool(httpcore.PoolTimeout())  # type: ignore[assignment]
    req2 = httpx.Request("GET", "/relative", extensions={"timeout": {"pool": None}})
    with pytest.raises(httpx.PoolTimeout) as exc2:
        t2.handle_request(req2)
    assert str(exc2.value) == "Timed out waiting to acquire a connection from the pool."

    # Non-empty PoolTimeout preserves message and still attaches request.
    t3 = httpx.HTTPTransport()
    t3._pool = _FakePool(httpcore.PoolTimeout("upstream pool msg"))  # type: ignore[assignment]
    req3 = httpx.Request("GET", "https://example.com/")
    with pytest.raises(httpx.PoolTimeout, match="^upstream pool msg$") as exc3:
        t3.handle_request(req3)
    assert exc3.value.request is req3

    # HTTP/2 PoolTimeout diagnostics: unsaturated vs saturated connections.
    t4 = httpx.HTTPTransport(http2=True)
    req4 = httpx.Request("GET", "https://example.com/")
    t4._pool = _FakePool(httpcore.PoolTimeout(), connections=[])  # type: ignore[assignment]
    with pytest.raises(httpx.PoolTimeout, match="http2=True"):
        t4.handle_request(req4)

    t4._pool = _FakePool(  # type: ignore[assignment]
        httpcore.PoolTimeout(),
        connections=[
            _FakeH2Conn(handles=False, max_streams=1, events={1: None}),
            _FakeH2Conn(handles=True, max_streams=2, events={1: None}),
        ],
    )
    with pytest.raises(httpx.PoolTimeout, match="http2=True"):
        t4.handle_request(req4)

    t4._pool = _FakePool(  # type: ignore[assignment]
        httpcore.PoolTimeout(),
        connections=[
            _FakeH2Conn(handles=True, max_streams=2, events={1: None, 3: None})
        ],
    )
    with pytest.raises(httpx.PoolTimeout, match="HTTP/2 concurrent streams saturated"):
        t4.handle_request(req4)

    # HTTP/2 LocalProtocolError stream saturation vs unrelated LocalProtocolError.
    t4._pool = _FakePool(  # type: ignore[assignment]
        httpcore.LocalProtocolError("Max outbound streams is 100, 100 open")
    )
    with pytest.raises(
        httpx.LocalProtocolError, match="HTTP/2 concurrent stream limit reached"
    ) as exc_h2:
        t4.handle_request(req4)
    assert exc_h2.value.request is req4

    t4._pool = _FakePool(httpcore.LocalProtocolError("other h2 error"))  # type: ignore[assignment]
    with pytest.raises(httpx.LocalProtocolError, match="^other h2 error$"):
        t4.handle_request(req4)


@pytest.mark.anyio
async def test_async_transport_pool_timeout_and_h2_diagnostics() -> None:
    t1 = httpx.AsyncHTTPTransport(limits=httpx.Limits(max_connections=3), http2=True)
    req1 = httpx.Request(
        "GET",
        "https://user:secret@example.com/api?k=v",
        extensions={"timeout": {"pool": 2.0}},
    )
    t1._pool = _FakePool(  # type: ignore[assignment]
        httpcore.PoolTimeout(),
        connections=[_FakeH2Conn(handles=True, max_streams=1, events={1: None})],
    )
    with pytest.raises(httpx.PoolTimeout) as exc1:
        await t1.handle_async_request(req1)
    msg1 = str(exc1.value)
    assert "https://example.com" in msg1
    assert "secret" not in msg1
    assert "max_connections=3" in msg1
    assert "pool_timeout=2.0s" in msg1
    assert "HTTP/2 concurrent streams saturated" in msg1
    assert exc1.value.request is req1

    t1._pool = _FakePool(httpcore.PoolTimeout("async custom pool"))  # type: ignore[assignment]
    with pytest.raises(httpx.PoolTimeout, match="^async custom pool$") as exc2:
        await t1.handle_async_request(req1)
    assert exc2.value.request is req1

    t1._pool = _FakePool(  # type: ignore[assignment]
        httpcore.LocalProtocolError("Max outbound streams is 50, 50 open")
    )
    with pytest.raises(
        httpx.LocalProtocolError, match="HTTP/2 concurrent stream limit reached"
    ) as exc3:
        await t1.handle_async_request(req1)
    assert exc3.value.request is req1

    t1._pool = _FakePool(httpcore.LocalProtocolError("other async error"))  # type: ignore[assignment]
    with pytest.raises(httpx.LocalProtocolError, match="^other async error$"):
        await t1.handle_async_request(req1)
