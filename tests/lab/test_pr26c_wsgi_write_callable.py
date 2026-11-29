from __future__ import annotations

import sys
import traceback
import typing
import wsgiref.validate

import pytest

import httpx
from httpx._transports.wsgi import WSGIByteStream

if typing.TYPE_CHECKING:  # pragma: no cover
    from _typeshed.wsgi import StartResponse, WSGIEnvironment


class _ClosableWSGIResult:
    def __init__(
        self,
        chunks: tuple[bytes, ...],
        *,
        fail_after_first: bool = False,
    ) -> None:
        self._chunks = chunks
        self._fail_after_first = fail_after_first
        self.close_count = 0
        self.gen_closed = False

    def __iter__(self) -> typing.Iterator[bytes]:
        try:
            for idx, chunk in enumerate(self._chunks):
                yield chunk
                if self._fail_after_first and idx == 0:
                    raise RuntimeError("mid-boom")
        finally:
            self.gen_closed = True

    def close(self) -> None:
        self.close_count += 1


# ---------------------------------------------------------------------------
# 1. Basic write() ordering, empty-write filtering, generator apps & compat
# ---------------------------------------------------------------------------


def test_pr26c_wsgi_write_ordering_empty_chunks_and_wsgiref_validator() -> None:
    def _write_and_return(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        write = start_response("200 OK", [("Content-Type", "text/plain")])
        write(b"hello ")
        write(b"world")
        return [b"!"]

    validated_app = wsgiref.validate.validator(_write_and_return)
    with httpx.Client(
        transport=httpx.WSGITransport(app=validated_app), trust_env=False
    ) as client:
        resp = client.get(
            "http://wsgi.test/order",
            headers=[("X-Dup", "a"), ("X-Dup", "b")],
        )
        assert resp.status_code == 200
        assert resp.content == b"hello world!"

        with client.stream("GET", "http://wsgi.test/order") as s_resp:
            assert list(s_resp.iter_raw()) == [b"hello ", b"world", b"!"]

    # write() only, returning empty iterable []
    def _write_only(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        write = start_response("200 OK", [("Content-Type", "text/plain")])
        write(b"only-written")
        return []

    validated_only = wsgiref.validate.validator(_write_only)
    with httpx.Client(
        transport=httpx.WSGITransport(app=validated_only), trust_env=False
    ) as client:
        resp_only = client.get("http://wsgi.test/only")
        assert resp_only.status_code == 200
        assert resp_only.content == b"only-written"

    # Empty write(b"") calls do not emit empty chunks
    def _empty_writes(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        write = start_response("200 OK", [("Content-Type", "text/plain")])
        write(b"")
        write(b"a")
        write(b"")
        write(b"b")
        return [b"", b"c"]

    with httpx.Client(
        transport=httpx.WSGITransport(app=_empty_writes), trust_env=False
    ) as client:
        with client.stream("GET", "http://wsgi.test/empty") as s_empty:
            assert list(s_empty.iter_raw()) == [b"a", b"b", b"c"]

    # Generator WSGI app calling write() before yielding
    def _gen_with_write(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        write = start_response("200 OK", [("Content-Type", "text/plain")])
        write(b"gen-pre-")
        yield b"gen-body"

    with httpx.Client(
        transport=httpx.WSGITransport(app=_gen_with_write), trust_env=False
    ) as client:
        resp_gen = client.get("http://wsgi.test/gen")
        assert resp_gen.status_code == 200
        assert resp_gen.content == b"gen-pre-gen-body"

    # Backward compatibility: direct WSGIByteStream(result) without written_chunks
    assert list(WSGIByteStream([b"compat"])) == [b"compat"]


# ---------------------------------------------------------------------------
# 2. HEAD omits write() chunks and closes result deterministically
# ---------------------------------------------------------------------------


def test_pr26c_wsgi_write_head_omits_body_and_closes_result() -> None:
    created: list[_ClosableWSGIResult] = []

    def _head_app(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        write = start_response("200 OK", [("Content-Type", "text/plain")])
        write(b"should-not-appear")
        res = _ClosableWSGIResult((b"also-omitted",))
        created.append(res)
        return res

    with httpx.Client(
        transport=httpx.WSGITransport(app=_head_app), trust_env=False
    ) as client:
        resp = client.head("http://wsgi.test/head")
        assert resp.status_code == 200
        assert resp.content == b""

    assert len(created) == 1
    assert created[0].close_count == 1
    assert created[0].gen_closed is True


# ---------------------------------------------------------------------------
# 3. Early break while reading written_chunks still closes result (PEP 3333)
# ---------------------------------------------------------------------------


def test_pr26c_wsgi_write_early_break_still_closes_result() -> None:
    created: list[_ClosableWSGIResult] = []

    def _early_break_app(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        write = start_response("200 OK", [("Content-Type", "text/plain")])
        write(b"w1")
        write(b"w2")
        res = _ClosableWSGIResult((b"r1", b"r2"))
        created.append(res)
        return res

    with httpx.Client(
        transport=httpx.WSGITransport(app=_early_break_app), trust_env=False
    ) as client:
        with client.stream("GET", "http://wsgi.test/break") as resp:
            first = next(resp.iter_bytes())
            assert first == b"w1"

    assert len(created) == 1
    assert created[0].close_count == 1
    assert created[0].gen_closed is True


# ---------------------------------------------------------------------------
# 4. Mid-stream & pre-return exceptions after write() (raise True & False)
# ---------------------------------------------------------------------------


def test_pr26c_wsgi_write_mid_stream_and_pre_return_exceptions() -> None:
    # (a) Mid-stream exception after write()
    created: list[_ClosableWSGIResult] = []

    def _mid_fail_app(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        write = start_response("200 OK", [("Content-Type", "text/plain")])
        write(b"written-")
        res = _ClosableWSGIResult((b"part1", b"never"), fail_after_first=True)
        created.append(res)
        return res

    with httpx.Client(
        transport=httpx.WSGITransport(app=_mid_fail_app, raise_app_exceptions=True),
        trust_env=False,
    ) as client_raise:
        with pytest.raises(RuntimeError, match="mid-boom"):
            client_raise.get("http://wsgi.test/mid-true")
        assert created[-1].close_count == 1
        assert created[-1].gen_closed is True

    with httpx.Client(
        transport=httpx.WSGITransport(app=_mid_fail_app, raise_app_exceptions=False),
        trust_env=False,
    ) as client_suppress:
        resp_buf = client_suppress.get("http://wsgi.test/mid-false")
        assert resp_buf.status_code == 200
        assert resp_buf.content == b"written-part1"
        assert created[-1].close_count == 1
        assert created[-1].gen_closed is True

        with client_suppress.stream("GET", "http://wsgi.test/mid-stream") as resp_s:
            assert b"".join(resp_s.iter_bytes()) == b"written-part1"
        assert created[-1].close_count == 1
        assert created[-1].gen_closed is True

    # (b) Pre-return exception after write() must not leak stale written_chunks
    def _pre_return_fail_app(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        write = start_response("200 OK", [("Content-Type", "text/plain")])
        write(b"stale-secret")
        raise RuntimeError("pre-return-boom")

    with httpx.Client(
        transport=httpx.WSGITransport(
            app=_pre_return_fail_app, raise_app_exceptions=True
        ),
        trust_env=False,
    ) as client_pre_raise:
        with pytest.raises(RuntimeError, match="pre-return-boom"):
            client_pre_raise.get("http://wsgi.test/pre-true")

    with httpx.Client(
        transport=httpx.WSGITransport(
            app=_pre_return_fail_app, raise_app_exceptions=False
        ),
        trust_env=False,
    ) as client_pre_suppress:
        resp_500 = client_pre_suppress.get("http://wsgi.test/pre-false")
        assert resp_500.status_code == 500
        assert resp_500.content == b""


# ---------------------------------------------------------------------------
# 5. PEP 3333 start_response(..., exc_info) before & after write()
# ---------------------------------------------------------------------------


def test_pr26c_wsgi_start_response_exc_info_before_and_after_write() -> None:
    def _trigger_after_write_error() -> None:
        raise ValueError("after-write-boom")

    # (a) After write(b"already-sent"), second start_response(..., exc_info) re-raises
    def _exc_after_write_app(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        write = start_response("200 OK", [("Content-Type", "text/plain")])
        write(b"already-sent")
        try:
            _trigger_after_write_error()
        except ValueError:
            start_response(
                "500 Internal Server Error",
                [("Content-Type", "text/plain")],
                sys.exc_info(),
            )
        return [b"unreachable"]  # pragma: no cover

    with httpx.Client(
        transport=httpx.WSGITransport(
            app=_exc_after_write_app, raise_app_exceptions=True
        ),
        trust_env=False,
    ) as client_raise:
        with pytest.raises(ValueError, match="after-write-boom") as exc_info:
            client_raise.get("http://wsgi.test/exc-after")
        tb_funcs = [frame.name for frame in traceback.extract_tb(exc_info.tb)]
        assert "_trigger_after_write_error" in tb_funcs

    with httpx.Client(
        transport=httpx.WSGITransport(
            app=_exc_after_write_app, raise_app_exceptions=False
        ),
        trust_env=False,
    ) as client_suppress:
        resp_500 = client_suppress.get("http://wsgi.test/exc-after-false")
        assert resp_500.status_code == 500
        assert resp_500.content == b""

    # (b) Even write(b"") marks headers_sent=True per PEP 3333
    def _exc_after_empty_write_app(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        write = start_response("200 OK", [("Content-Type", "text/plain")])
        write(b"")
        try:
            raise ValueError("after-empty-write-boom")
        except ValueError:
            start_response(
                "500 Internal Server Error",
                [("Content-Type", "text/plain")],
                sys.exc_info(),
            )
        return [b"unreachable"]  # pragma: no cover

    with httpx.Client(
        transport=httpx.WSGITransport(
            app=_exc_after_empty_write_app, raise_app_exceptions=True
        ),
        trust_env=False,
    ) as client_empty_w:
        with pytest.raises(ValueError, match="after-empty-write-boom"):
            client_empty_w.get("http://wsgi.test/exc-empty-write")

    # (c) Before any write(), second start_response(..., exc_info) replaces headers
    created_before: list[_ClosableWSGIResult] = []

    def _exc_before_write_app(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        start_response("200 OK", [("Content-Type", "text/plain")])
        try:
            raise ValueError("before-write-boom")
        except ValueError:
            start_response(
                "500 Internal Server Error",
                [("Content-Type", "text/plain")],
                sys.exc_info(),
            )
        res = _ClosableWSGIResult((b"error-page",))
        created_before.append(res)
        return res

    with httpx.Client(
        transport=httpx.WSGITransport(
            app=_exc_before_write_app, raise_app_exceptions=True
        ),
        trust_env=False,
    ) as client_before_raise:
        with pytest.raises(ValueError, match="before-write-boom"):
            client_before_raise.get("http://wsgi.test/exc-before-true")
        assert created_before[-1].close_count == 1
        assert created_before[-1].gen_closed is True

    with httpx.Client(
        transport=httpx.WSGITransport(
            app=_exc_before_write_app, raise_app_exceptions=False
        ),
        trust_env=False,
    ) as client_before_suppress:
        resp_err = client_before_suppress.get("http://wsgi.test/exc-before-false")
        assert resp_err.status_code == 500
        assert resp_err.content == b"error-page"
        assert created_before[-1].close_count == 1
        assert created_before[-1].gen_closed is True


def test_pr26c_interleaved_and_trailing_write_and_midstream_exc_info() -> None:
    # (a) Interleaved write() after non-empty yield + trailing write() after final yield
    def _interleaved_app(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        write = start_response("200 OK", [("Content-Type", "text/plain")])
        write(b"first-")
        yield b"second-"
        write(b"third-")
        yield b"fourth-"
        write(b"fifth")

    validated_interleaved = wsgiref.validate.validator(_interleaved_app)
    with httpx.Client(
        transport=httpx.WSGITransport(app=validated_interleaved),
        trust_env=False,
    ) as client:
        resp = client.get("http://wsgi.test/interleaved")
        assert resp.status_code == 200
        assert resp.content == b"first-second-third-fourth-fifth"

    # Non-deque written_chunks iterable passed directly to WSGIByteStream works too
    direct_stream = WSGIByteStream([b"body"], written_chunks=[b"head-"])
    assert list(direct_stream) == [b"head-", b"body"]

    # (b) Mid-stream start_response(..., exc_info) after first non-empty yield
    # must re-raise exc_info per PEP 3333 (headers already transmitted)
    closed_flags: list[bool] = []

    def _midstream_exc_info_app(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        start_response("200 OK", [("Content-Type", "text/plain")])
        try:
            yield b"first-"
            try:
                raise ValueError("mid-gen-exc-info")
            except ValueError:
                start_response(
                    "500 Internal Server Error",
                    [("Content-Type", "text/plain")],
                    sys.exc_info(),
                )
            yield b"should-not-happen"  # pragma: no cover
        finally:
            closed_flags.append(True)

    validated_mid = wsgiref.validate.validator(_midstream_exc_info_app)
    with httpx.Client(
        transport=httpx.WSGITransport(app=validated_mid, raise_app_exceptions=True),
        trust_env=False,
    ) as client_raise:
        with pytest.raises(ValueError, match="mid-gen-exc-info"):
            client_raise.get("http://wsgi.test/mid-exc-raise")
        assert len(closed_flags) == 1

    with httpx.Client(
        transport=httpx.WSGITransport(app=validated_mid, raise_app_exceptions=False),
        trust_env=False,
    ) as client_suppress:
        resp_partial = client_suppress.get("http://wsgi.test/mid-exc-suppress")
        assert resp_partial.status_code == 200
        assert resp_partial.content == b"first-"
        assert len(closed_flags) == 2
