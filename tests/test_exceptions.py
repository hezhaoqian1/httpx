from __future__ import annotations

import copy
import pickle
import sys
import typing

import httpcore
import pytest

import httpx
from httpx import _exceptions

if typing.TYPE_CHECKING:  # pragma: no cover
    from conftest import TestServer


def test_httpcore_all_exceptions_mapped() -> None:
    """
    All exception classes exposed by HTTPCore are properly mapped to an HTTPX-specific
    exception class.
    """
    expected_mapped_httpcore_exceptions = {
        value.__name__
        for _, value in vars(httpcore).items()
        if isinstance(value, type)
        and issubclass(value, Exception)
        and value is not httpcore.ConnectionNotAvailable
    }

    httpx_exceptions = {
        value.__name__
        for _, value in vars(httpx).items()
        if isinstance(value, type) and issubclass(value, Exception)
    }

    unmapped_exceptions = expected_mapped_httpcore_exceptions - httpx_exceptions

    if unmapped_exceptions:  # pragma: no cover
        pytest.fail(f"Unmapped httpcore exceptions: {unmapped_exceptions}")


def test_httpcore_exception_mapping(server: TestServer) -> None:
    """
    HTTPCore exception mapping works as expected.
    """
    impossible_port = 123456
    with pytest.raises(httpx.ConnectError):
        httpx.get(server.url.copy_with(port=impossible_port))

    with pytest.raises(httpx.ReadTimeout):
        httpx.get(
            server.url.copy_with(path="/slow_response"),
            timeout=httpx.Timeout(5, read=0.01),
        )


def test_request_attribute() -> None:
    # Exception without request attribute
    exc = httpx.ReadTimeout("Read operation timed out")
    with pytest.raises(RuntimeError):
        exc.request  # noqa: B018

    # Exception with request attribute
    request = httpx.Request("GET", "https://www.example.com")
    exc = httpx.ReadTimeout("Read operation timed out", request=request)
    assert exc.request == request


_ALL_PICKLE_PROTOCOLS = list(range(pickle.HIGHEST_PROTOCOL + 1))

_StreamNoArgError = typing.Union[
    httpx.StreamConsumed,
    httpx.StreamClosed,
    httpx.ResponseNotRead,
    httpx.RequestNotRead,
]

_STREAM_NO_ARG_CLASSES: tuple[type[_StreamNoArgError], ...] = (
    httpx.StreamConsumed,
    httpx.StreamClosed,
    httpx.ResponseNotRead,
    httpx.RequestNotRead,
)

_ALL_EXPORTED_EXCEPTION_CLASSES: list[type[Exception]] = [
    getattr(_exceptions, name) for name in _exceptions.__all__
]


class _SimpleHTTPStatusError(httpx.HTTPStatusError):
    pass


class _CustomHTTPStatusError(httpx.HTTPStatusError):
    def __init__(
        self,
        message: str,
        *,
        request: httpx.Request,
        response: httpx.Response,
        retry_after: int,
    ) -> None:
        super().__init__(message, request=request, response=response)
        self.retry_after = retry_after


class _SlottedHTTPStatusError(httpx.HTTPStatusError):
    __slots__ = ("slot_tag", "__secret")

    def __init__(
        self,
        message: str,
        *,
        request: httpx.Request,
        response: httpx.Response,
        slot_tag: str,
        secret: str,
    ) -> None:
        super().__init__(message, request=request, response=response)
        self.slot_tag = slot_tag
        self.__secret = secret

    def get_secret(self) -> str:
        return self.__secret


class _CustomGetStateHTTPStatusError(httpx.HTTPStatusError):
    def __getstate__(self) -> dict[str, typing.Any]:
        state = dict(self.__dict__)
        state["from_getstate"] = True
        return state


class _CustomSetStateHTTPStatusError(httpx.HTTPStatusError):
    __slots__ = ("slot_code",)

    def __init__(
        self,
        message: str,
        *,
        request: httpx.Request,
        response: httpx.Response,
        slot_code: int,
    ) -> None:
        super().__init__(message, request=request, response=response)
        self.slot_code = slot_code

    def __setstate__(self, state: typing.Any) -> None:
        dict_state, slot_state = state
        self.__dict__.update(dict_state or {})
        for key, value in slot_state.items():
            setattr(self, key, value)
        self.__dict__["from_setstate"] = True


class _SimpleStreamClosed(httpx.StreamClosed):
    pass


class _CustomStreamConsumed(httpx.StreamConsumed):
    def __init__(self, stream_id: str) -> None:
        super().__init__()
        self.stream_id = stream_id


class _SlottedStreamClosed(httpx.StreamClosed):
    __slots__ = ("slot_val",)

    def __init__(self, slot_val: str) -> None:
        super().__init__()
        self.slot_val = slot_val


def _build_exception_instance(
    cls: type[Exception],
    request: httpx.Request,
    response: httpx.Response,
) -> Exception:
    if cls is httpx.HTTPStatusError:
        return httpx.HTTPStatusError(
            "HTTP 503 error", request=request, response=response
        )
    if cls in _STREAM_NO_ARG_CLASSES:
        return cls()
    if issubclass(cls, httpx.RequestError):
        return cls(f"{cls.__name__} failed", request=request)
    return cls(f"{cls.__name__} failed")


@pytest.mark.parametrize(
    "exc_cls", _ALL_EXPORTED_EXCEPTION_CLASSES, ids=lambda c: c.__name__
)
@pytest.mark.parametrize("protocol", _ALL_PICKLE_PROTOCOLS)
def test_all_exceptions_pickle_and_copy_roundtrip(
    exc_cls: type[Exception],
    protocol: int,
) -> None:
    req = httpx.Request(
        "POST",
        "https://api.example.com/v1/items?a=1",
        headers={"x-trace": "abc"},
        content=b"payload",
    )
    resp = httpx.Response(
        503,
        headers={"retry-after": "30"},
        content=b"service unavailable",
        request=req,
    )
    exc = _build_exception_instance(exc_cls, req, resp)

    for restored in (
        pickle.loads(pickle.dumps(exc, protocol=protocol)),
        copy.copy(exc),
        copy.deepcopy(exc),
    ):
        assert type(restored) is exc_cls
        assert restored.args == exc.args
        assert str(restored) == str(exc)

        if isinstance(restored, httpx.RequestError):
            assert restored.request.method == "POST"
            assert restored.request.url == req.url
            assert restored.request.headers["x-trace"] == "abc"
        elif isinstance(restored, httpx.HTTPStatusError):
            assert restored.request.url == req.url
            assert restored.response.status_code == 503
            assert restored.response.content == b"service unavailable"
            assert restored.response.headers["retry-after"] == "30"


@pytest.mark.parametrize("protocol", _ALL_PICKLE_PROTOCOLS)
def test_http_status_error_pickle_details_notes_and_subclasses(protocol: int) -> None:
    req = httpx.Request("GET", "https://example.com/missing", headers={"x-id": "42"})
    redirect = httpx.Response(302, headers={"location": "/missing"}, request=req)
    resp = httpx.Response(
        404,
        headers={"x-err": "not-found"},
        content=b"missing resource",
        request=req,
        history=[redirect],
    )

    with pytest.raises(httpx.HTTPStatusError) as exc_info:
        resp.raise_for_status()
    exc = exc_info.value
    if sys.version_info >= (3, 11):  # pragma: no branch
        exc.add_note("retry exhausted")
    exc.__dict__["custom_meta"] = {"attempt": 3}

    restored = pickle.loads(pickle.dumps(exc, protocol=protocol))
    assert type(restored) is httpx.HTTPStatusError
    assert str(restored) == str(exc)
    assert restored.args == exc.args
    assert restored.request.url == req.url
    assert restored.request.headers["x-id"] == "42"
    assert restored.response.status_code == 404
    assert restored.response.content == b"missing resource"
    assert restored.response.headers["x-err"] == "not-found"
    assert len(restored.response.history) == 1
    assert restored.request is restored.response.request
    if sys.version_info >= (3, 11):  # pragma: no branch
        assert restored.__notes__ == ["retry exhausted"]
    assert restored.__dict__["custom_meta"] == {"attempt": 3}

    # Shallow & deep copy isolation
    shallow = copy.copy(exc)
    deep = copy.deepcopy(exc)
    shallow.__dict__["custom_meta"] = {"attempt": 99}
    assert exc.__dict__["custom_meta"] == {"attempt": 3}
    assert deep.__dict__["custom_meta"] == {"attempt": 3}

    # Subclasses (with and without custom required kwargs)
    simple_sub = _SimpleHTTPStatusError("simple sub", request=req, response=resp)
    rt_simple = pickle.loads(pickle.dumps(simple_sub, protocol=protocol))
    assert type(rt_simple) is _SimpleHTTPStatusError
    assert str(rt_simple) == "simple sub"
    assert rt_simple.response.status_code == 404

    custom_sub = _CustomHTTPStatusError(
        "custom sub", request=req, response=resp, retry_after=120
    )
    rt_custom = pickle.loads(pickle.dumps(custom_sub, protocol=protocol))
    assert type(rt_custom) is _CustomHTTPStatusError
    assert str(rt_custom) == "custom sub"
    assert rt_custom.retry_after == 120
    assert rt_custom.request.url == req.url
    assert rt_custom.response.status_code == 404


@pytest.mark.parametrize("stream_cls", _STREAM_NO_ARG_CLASSES, ids=lambda c: c.__name__)
@pytest.mark.parametrize("protocol", _ALL_PICKLE_PROTOCOLS)
def test_stream_errors_pickle_notes_and_subclasses(
    stream_cls: type[_StreamNoArgError],
    protocol: int,
) -> None:
    plain = stream_cls()
    rt_plain = pickle.loads(pickle.dumps(plain, protocol=protocol))
    assert type(rt_plain) is stream_cls
    assert isinstance(rt_plain, httpx.StreamError)
    assert isinstance(rt_plain, RuntimeError)
    assert rt_plain.args == plain.args
    assert str(rt_plain) == str(plain)
    assert rt_plain.__dict__ == {}

    annotated = stream_cls()
    if sys.version_info >= (3, 11):  # pragma: no branch
        annotated.add_note("stream context")
    annotated.__dict__["stream_tag"] = "s-42"
    rt_annotated = pickle.loads(pickle.dumps(annotated, protocol=protocol))
    assert type(rt_annotated) is stream_cls
    assert rt_annotated.args == annotated.args
    assert str(rt_annotated) == str(annotated)
    if sys.version_info >= (3, 11):  # pragma: no branch
        assert rt_annotated.__notes__ == ["stream context"]
    assert rt_annotated.__dict__["stream_tag"] == "s-42"

    simple = _SimpleStreamClosed()
    rt_simple = pickle.loads(pickle.dumps(simple, protocol=protocol))
    assert type(rt_simple) is _SimpleStreamClosed
    assert str(rt_simple) == str(simple)

    custom = _CustomStreamConsumed("stream-99")
    rt_custom = pickle.loads(pickle.dumps(custom, protocol=protocol))
    assert type(rt_custom) is _CustomStreamConsumed
    assert rt_custom.stream_id == "stream-99"
    assert str(rt_custom) == str(custom)


@pytest.mark.parametrize("protocol", _ALL_PICKLE_PROTOCOLS)
def test_exception_pickle_slots_custom_state_and_request_context(protocol: int) -> None:
    req = httpx.Request("GET", "https://example.com/slots")
    resp = httpx.Response(503, content=b"busy", request=req)

    # Slotted subclasses (including private name-mangled slot)
    slotted_status = _SlottedHTTPStatusError(
        "slotted status",
        request=req,
        response=resp,
        slot_tag="ST7",
        secret="hidden",
    )
    rt_slotted_status = pickle.loads(pickle.dumps(slotted_status, protocol=protocol))
    assert type(rt_slotted_status) is _SlottedHTTPStatusError
    assert rt_slotted_status.slot_tag == "ST7"
    assert rt_slotted_status.get_secret() == "hidden"
    assert rt_slotted_status.response.status_code == 503

    slotted_stream = _SlottedStreamClosed("S99")
    rt_slotted_stream = pickle.loads(pickle.dumps(slotted_stream, protocol=protocol))
    assert type(rt_slotted_stream) is _SlottedStreamClosed
    assert rt_slotted_stream.slot_val == "S99"

    # Custom __getstate__ & custom __setstate__ subclasses
    custom_get = _CustomGetStateHTTPStatusError(
        "custom getstate", request=req, response=resp
    )
    rt_custom_get = pickle.loads(pickle.dumps(custom_get, protocol=protocol))
    assert type(rt_custom_get) is _CustomGetStateHTTPStatusError
    assert rt_custom_get.__dict__["from_getstate"] is True
    assert rt_custom_get.response.status_code == 503

    custom_set = _CustomSetStateHTTPStatusError(
        "custom setstate", request=req, response=resp, slot_code=7
    )
    rt_custom_set = pickle.loads(pickle.dumps(custom_set, protocol=protocol))
    assert type(rt_custom_set) is _CustomSetStateHTTPStatusError
    assert rt_custom_set.slot_code == 7
    assert rt_custom_set.__dict__["from_setstate"] is True
    assert rt_custom_set.response.status_code == 503

    # RequestError with request_context() and without request=
    no_req_exc = httpx.ReadTimeout("timed out")
    rt_no_req = pickle.loads(pickle.dumps(no_req_exc, protocol=protocol))
    assert type(rt_no_req) is httpx.ReadTimeout
    with pytest.raises(RuntimeError, match="has not been set"):
        _ = rt_no_req.request

    with pytest.raises(httpx.ReadTimeout) as exc_info:
        with _exceptions.request_context(request=req):
            raise httpx.ReadTimeout("slow response")
    ctx_exc = exc_info.value
    if sys.version_info >= (3, 11):  # pragma: no branch
        ctx_exc.add_note("attempt 1")
    rt_ctx: typing.Any = pickle.loads(pickle.dumps(ctx_exc, protocol=protocol))
    assert type(rt_ctx) is httpx.ReadTimeout
    assert rt_ctx.request.url == req.url
    if sys.version_info >= (3, 11):  # pragma: no branch
        assert rt_ctx.__notes__ == ["attempt 1"]


def test_reconstruct_exception_rejects_non_httpx_types() -> None:
    for bad in (dict, RuntimeError, "not-a-type"):
        with pytest.raises(TypeError, match="Cannot reconstruct non-httpx exception"):
            _exceptions._reconstruct_exception(typing.cast(typing.Any, bad), ())
