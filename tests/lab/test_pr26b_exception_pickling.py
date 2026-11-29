from __future__ import annotations

import copy
import pickle
import sys
import typing

import pytest

import httpx
from httpx import _exceptions

ALL_PROTOCOLS = list(range(pickle.HIGHEST_PROTOCOL + 1))

StreamNoArgError: typing.TypeAlias = (
    httpx.StreamConsumed
    | httpx.StreamClosed
    | httpx.ResponseNotRead
    | httpx.RequestNotRead
)

STREAM_NO_ARG_CLASSES: tuple[type[StreamNoArgError], ...] = (
    httpx.StreamConsumed,
    httpx.StreamClosed,
    httpx.ResponseNotRead,
    httpx.RequestNotRead,
)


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


class _SimpleStreamClosed(httpx.StreamClosed):
    pass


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


class _SlottedStreamClosed(httpx.StreamClosed):
    __slots__ = ("slot_val",)

    def __init__(self, slot_val: str) -> None:
        super().__init__()
        self.slot_val = slot_val


class _CustomStateHTTPStatusError(httpx.HTTPStatusError):
    def __getstate__(self) -> dict[str, typing.Any]:
        state = dict(self.__dict__)
        state["from_getstate"] = True
        return state


class _CustomStreamConsumed(httpx.StreamConsumed):
    def __init__(self, stream_id: str) -> None:
        super().__init__()
        self.stream_id = stream_id


def _build_exception_instance(
    cls: type[Exception],
    req: httpx.Request,
    resp: httpx.Response,
) -> Exception:
    if cls is httpx.HTTPStatusError:
        return httpx.HTTPStatusError("HTTP 503 error", request=req, response=resp)
    if cls in STREAM_NO_ARG_CLASSES:
        return cls()
    if issubclass(cls, httpx.RequestError):
        return cls(f"{cls.__name__} failed", request=req)
    return cls(f"{cls.__name__} failed")


ALL_EXPORTED_EXCEPTION_CLASSES: list[type[Exception]] = [
    getattr(_exceptions, name) for name in _exceptions.__all__
]


@pytest.mark.parametrize(
    "exc_cls", ALL_EXPORTED_EXCEPTION_CLASSES, ids=lambda c: c.__name__
)
@pytest.mark.parametrize("protocol", ALL_PROTOCOLS)
def test_pr26b_all_httpx_exceptions_pickle_roundtrip(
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
    restored = pickle.loads(pickle.dumps(exc, protocol=protocol))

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


@pytest.mark.parametrize("protocol", ALL_PROTOCOLS)
def test_pr26b_http_status_error_details_notes_and_subclasses(protocol: int) -> None:
    req = httpx.Request("GET", "https://example.com/missing", headers={"x-id": "42"})
    redirect = httpx.Response(302, headers={"location": "/missing"}, request=req)
    resp = httpx.Response(
        404,
        headers={"x-err": "not-found"},
        content=b"missing resource",
        request=req,
        history=[redirect],
    )

    # 1. Raised via response.raise_for_status()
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

    # 2. Response without embedded request attached
    detached_resp = httpx.Response(500, content=b"server boom")
    detached_exc = httpx.HTTPStatusError(
        "detached failure", request=req, response=detached_resp
    )
    restored_detached = pickle.loads(pickle.dumps(detached_exc, protocol=protocol))
    assert str(restored_detached) == "detached failure"
    assert restored_detached.request.url == req.url
    assert restored_detached.response.status_code == 500
    assert restored_detached.response.content == b"server boom"

    # 3. Subclasses (with and without custom required kwargs)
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


def test_pr26b_http_status_error_copy_and_deepcopy() -> None:
    req = httpx.Request("GET", "https://example.com/copy")
    resp = httpx.Response(502, content=b"bad gateway", request=req)
    exc = httpx.HTTPStatusError("bad gateway", request=req, response=resp)
    exc.__dict__["custom_tag"] = "orig"

    shallow = copy.copy(exc)
    deep = copy.deepcopy(exc)
    shallow.__dict__["custom_tag"] = "mutated"

    assert type(shallow) is httpx.HTTPStatusError
    assert type(deep) is httpx.HTTPStatusError
    assert str(shallow) == "bad gateway"
    assert str(deep) == "bad gateway"
    assert exc.__dict__["custom_tag"] == "orig"
    assert deep.__dict__["custom_tag"] == "orig"
    assert deep.response.status_code == 502


@pytest.mark.parametrize("stream_cls", STREAM_NO_ARG_CLASSES, ids=lambda c: c.__name__)
@pytest.mark.parametrize("protocol", ALL_PROTOCOLS)
def test_pr26b_stream_errors_state_notes_and_copy(
    stream_cls: type[StreamNoArgError],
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

    shallow = copy.copy(annotated)
    shallow.__dict__["stream_tag"] = "changed"
    assert annotated.__dict__["stream_tag"] == "s-42"
    deep = copy.deepcopy(annotated)
    assert type(deep) is stream_cls
    assert deep.__dict__["stream_tag"] == "s-42"


@pytest.mark.parametrize("protocol", ALL_PROTOCOLS)
def test_pr26b_stream_error_subclasses(protocol: int) -> None:
    simple = _SimpleStreamClosed()
    rt_simple = pickle.loads(pickle.dumps(simple, protocol=protocol))
    assert type(rt_simple) is _SimpleStreamClosed
    assert str(rt_simple) == str(simple)

    custom = _CustomStreamConsumed("stream-99")
    rt_custom = pickle.loads(pickle.dumps(custom, protocol=protocol))
    assert type(rt_custom) is _CustomStreamConsumed
    assert rt_custom.stream_id == "stream-99"
    assert str(rt_custom) == str(custom)


@pytest.mark.parametrize("protocol", ALL_PROTOCOLS)
def test_pr26b_request_error_with_and_without_request_and_context(
    protocol: int,
) -> None:
    # RequestError without request=
    no_req_exc = httpx.ReadTimeout("timed out")
    rt_no_req = pickle.loads(pickle.dumps(no_req_exc, protocol=protocol))
    assert type(rt_no_req) is httpx.ReadTimeout
    assert str(rt_no_req) == "timed out"
    with pytest.raises(RuntimeError, match="has not been set"):
        _ = rt_no_req.request

    # RequestError with request attached via request_context
    req = httpx.Request("GET", "https://example.com/slow")
    with pytest.raises(httpx.ReadTimeout) as exc_info:
        with _exceptions.request_context(request=req):
            raise httpx.ReadTimeout("slow response")
    ctx_exc = exc_info.value
    if sys.version_info >= (3, 11):  # pragma: no branch
        ctx_exc.add_note("attempt 1")

    rt_ctx: typing.Any = pickle.loads(pickle.dumps(ctx_exc, protocol=protocol))
    assert type(rt_ctx) is httpx.ReadTimeout
    assert str(rt_ctx) == "slow response"
    assert rt_ctx.request.url == req.url
    if sys.version_info >= (3, 11):  # pragma: no branch
        assert rt_ctx.__notes__ == ["attempt 1"]


@pytest.mark.parametrize("protocol", ALL_PROTOCOLS)
def test_pr26b_slots_getstate_and_reconstruct_guard(protocol: int) -> None:
    req = httpx.Request("GET", "https://example.com/slots")
    resp = httpx.Response(503, content=b"busy", request=req)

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
    assert str(rt_slotted_stream) == str(slotted_stream)

    custom_state = _CustomStateHTTPStatusError(
        "custom getstate", request=req, response=resp
    )
    rt_custom_state = pickle.loads(pickle.dumps(custom_state, protocol=protocol))
    assert type(rt_custom_state) is _CustomStateHTTPStatusError
    assert rt_custom_state.__dict__["from_getstate"] is True
    assert rt_custom_state.response.status_code == 503


def test_pr26b_reconstruct_exception_rejects_non_httpx_types() -> None:
    for bad in (dict, RuntimeError, "not-a-type"):
        with pytest.raises(TypeError, match="Cannot reconstruct non-httpx exception"):
            _exceptions._reconstruct_exception(typing.cast(typing.Any, bad), ())
