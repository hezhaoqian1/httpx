import math
import ssl
import typing

import httpcore
import pytest

import httpx
from httpx._transports.default import (
    _MAX_FINITE_TIMEOUT,
    _normalize_timeout_extension,
    _TimeoutGuardedSyncBackend,
    _TimeoutGuardedSyncStream,
)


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


def test_normalize_timeout_extension_unit() -> None:
    empty: dict[str, typing.Any] = {}
    assert _normalize_timeout_extension(empty) is empty

    non_mapping: dict[str, typing.Any] = {"timeout": "invalid"}
    assert _normalize_timeout_extension(non_mapping) is non_mapping

    normal: dict[str, typing.Any] = {
        "timeout": {
            "connect": None,
            "read": 5.0,
            "write": 0.0,
            "pool": _MAX_FINITE_TIMEOUT,
        }
    }
    assert _normalize_timeout_extension(normal) is normal

    overflow: dict[str, typing.Any] = {
        "timeout": {"connect": math.inf, "read": 1e20, "write": 10**400, "pool": 1.0}
    }
    norm_overflow = _normalize_timeout_extension(overflow)
    assert norm_overflow is not overflow
    assert norm_overflow["timeout"] == {
        "connect": None,
        "read": None,
        "write": None,
        "pool": 1.0,
    }
    assert overflow["timeout"]["connect"] == math.inf

    negative: dict[str, typing.Any] = {
        "timeout": {"connect": -1.0, "read": -math.inf, "write": -(10**400)}
    }
    norm_negative = _normalize_timeout_extension(negative)
    assert norm_negative["timeout"] == {"connect": 0.0, "read": 0.0, "write": 0.0}

    with pytest.raises(TypeError, match="Invalid timeout value"):
        _normalize_timeout_extension({"timeout": {"read": True}})
    with pytest.raises(TypeError, match="Invalid timeout value"):
        _normalize_timeout_extension({"timeout": {"read": "5"}})
    with pytest.raises(ValueError, match="must not be NaN"):
        _normalize_timeout_extension({"timeout": {"read": float("nan")}})


def test_timeout_guarded_sync_stream_and_backend_unit() -> None:
    events: list[tuple[str, typing.Any]] = []

    class FakeStream(httpcore.NetworkStream):
        def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
            events.append(("read", (max_bytes, timeout)))
            return b"ok"

        def write(self, buffer: bytes, timeout: float | None = None) -> None:
            events.append(("write", (buffer, timeout)))

        def close(self) -> None:
            events.append(("close", None))

        def start_tls(
            self,
            ssl_context: ssl.SSLContext,
            server_hostname: str | None = None,
            timeout: float | None = None,
        ) -> httpcore.NetworkStream:
            events.append(("start_tls", (server_hostname, timeout)))
            return FakeStream()

        def get_extra_info(self, info: str) -> typing.Any:
            events.append(("extra", info))
            return "info-val"

    class FakeBackend(httpcore.NetworkBackend):
        def connect_tcp(
            self,
            host: str,
            port: int,
            timeout: float | None = None,
            local_address: str | None = None,
            socket_options: typing.Iterable[typing.Any] | None = None,
        ) -> httpcore.NetworkStream:
            events.append(("connect_tcp", (host, port, timeout)))
            return FakeStream()

        def connect_unix_socket(
            self,
            path: str,
            timeout: float | None = None,
            socket_options: typing.Iterable[typing.Any] | None = None,
        ) -> httpcore.NetworkStream:
            events.append(("connect_unix", (path, timeout)))
            return FakeStream()

        def sleep(self, seconds: float) -> None:
            events.append(("sleep", seconds))

    backend = _TimeoutGuardedSyncBackend(FakeBackend())
    with pytest.raises(httpcore.ConnectTimeout):
        backend.connect_tcp("example.org", 80, timeout=0.0)
    with pytest.raises(httpcore.ConnectTimeout):
        backend.connect_unix_socket("/tmp/sock", timeout=-1.0)

    tcp_stream = backend.connect_tcp("example.org", 80, timeout=1.0)
    assert isinstance(tcp_stream, _TimeoutGuardedSyncStream)
    unix_stream = backend.connect_unix_socket("/tmp/sock", timeout=None)
    assert isinstance(unix_stream, _TimeoutGuardedSyncStream)
    backend.sleep(0.01)

    with pytest.raises(httpcore.ReadTimeout):
        tcp_stream.read(10, timeout=0.0)
    assert tcp_stream.read(10, timeout=1.0) == b"ok"

    tcp_stream.write(b"", timeout=0.0)
    with pytest.raises(httpcore.WriteTimeout):
        tcp_stream.write(b"abc", timeout=-0.5)
    tcp_stream.write(b"abc", timeout=1.0)

    assert tcp_stream.get_extra_info("socket") == "info-val"

    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    with pytest.raises(httpcore.ConnectTimeout):
        tcp_stream.start_tls(ctx, server_hostname="example.org", timeout=0.0)
    assert ("close", None) in events

    tls_stream = unix_stream.start_tls(ctx, server_hostname="example.org", timeout=2.0)
    assert isinstance(tls_stream, _TimeoutGuardedSyncStream)
    tls_stream.close()


@pytest.mark.parametrize("timeout_value", [math.inf, 1e20, 10**400])
def test_sync_large_and_infinite_timeouts_succeed(
    server: typing.Any, timeout_value: float | int
) -> None:
    with httpx.Client(timeout=httpx.Timeout(timeout_value)) as client:
        response = client.get(server.url)
        assert response.status_code == 200


@pytest.mark.anyio
@pytest.mark.parametrize("timeout_value", [math.inf, 1e20, 10**400])
async def test_async_large_and_infinite_timeouts_succeed(
    server: typing.Any, timeout_value: float | int
) -> None:
    async with httpx.AsyncClient(timeout=httpx.Timeout(timeout_value)) as client:
        response = await client.get(server.url)
        assert response.status_code == 200


@pytest.mark.parametrize("timeout_value", [0.0, -1.0])
def test_sync_zero_and_negative_timeouts_parity(
    server: typing.Any, timeout_value: float
) -> None:
    with httpx.Client(timeout=httpx.Timeout(None, connect=timeout_value)) as client:
        with pytest.raises(httpx.ConnectTimeout):
            client.get(server.url)

    with httpx.Client(timeout=httpx.Timeout(None, read=timeout_value)) as client:
        with pytest.raises(httpx.ReadTimeout):
            client.get(server.url)

    with httpx.Client(timeout=httpx.Timeout(None, write=timeout_value)) as client:
        with pytest.raises(httpx.WriteTimeout):
            client.post(server.url, content=b"payload")

    limits = httpx.Limits(max_connections=1)
    with httpx.Client(
        limits=limits, timeout=httpx.Timeout(None, pool=timeout_value)
    ) as client:
        with client.stream("GET", server.url):
            with pytest.raises(httpx.PoolTimeout):
                client.get(server.url)


@pytest.mark.anyio
@pytest.mark.parametrize("timeout_value", [0.0, -1.0])
async def test_async_zero_and_negative_timeouts_parity(
    server: typing.Any, timeout_value: float
) -> None:
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(None, connect=timeout_value)
    ) as client:
        with pytest.raises(httpx.ConnectTimeout):
            await client.get(server.url)

    async with httpx.AsyncClient(
        timeout=httpx.Timeout(None, read=timeout_value)
    ) as client:
        with pytest.raises(httpx.ReadTimeout):
            await client.get(server.url)

    async with httpx.AsyncClient(
        timeout=httpx.Timeout(None, write=timeout_value)
    ) as client:
        with pytest.raises(httpx.WriteTimeout):
            await client.post(server.url, content=b"payload")

    limits = httpx.Limits(max_connections=1)
    async with httpx.AsyncClient(
        limits=limits, timeout=httpx.Timeout(None, pool=timeout_value)
    ) as client:
        async with client.stream("GET", server.url):
            with pytest.raises(httpx.PoolTimeout):
                await client.get(server.url)


@pytest.mark.anyio
async def test_sync_and_async_invalid_timeout_extension_rejected(
    server: typing.Any,
) -> None:
    with httpx.Client() as client:
        req_bool = client.build_request("GET", server.url)
        req_bool.extensions["timeout"] = {"read": True}
        with pytest.raises(TypeError, match="Invalid timeout value"):
            client.send(req_bool)

        req_nan = client.build_request("GET", server.url)
        req_nan.extensions["timeout"] = {"read": float("nan")}
        with pytest.raises(ValueError, match="must not be NaN"):
            client.send(req_nan)

    async with httpx.AsyncClient() as aclient:
        areq_bool = aclient.build_request("GET", server.url)
        areq_bool.extensions["timeout"] = {"read": True}
        with pytest.raises(TypeError, match="Invalid timeout value"):
            await aclient.send(areq_bool)

        areq_nan = aclient.build_request("GET", server.url)
        areq_nan.extensions["timeout"] = {"read": float("nan")}
        with pytest.raises(ValueError, match="must not be NaN"):
            await aclient.send(areq_nan)
