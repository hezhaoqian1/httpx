from __future__ import annotations

import sys
import typing

import pytest

import httpx
from httpx._transports.wsgi import WSGIByteStream

if typing.TYPE_CHECKING:  # pragma: no cover
    from _typeshed.wsgi import StartResponse, WSGIEnvironment


class _ClosableInvalidResult:
    def __init__(self, chunks: list[typing.Any]) -> None:
        self._chunks = chunks
        self.closed = False

    def __iter__(self) -> typing.Iterator[bytes]:
        return iter(self._chunks)

    def close(self) -> None:
        self.closed = True


def test_pr43h_wsgi_write_rejects_non_bytes_and_snapshots_bytearray() -> None:
    # 1. write(10) must NOT silently emit 10 NUL bytes; write(0)/write("s") must reject
    for bad_chunk in (10, 0, "hello", None):

        def _bad_write_app(
            environ: WSGIEnvironment,
            start_response: StartResponse,
            *,
            bad: typing.Any = bad_chunk,
        ) -> typing.Iterable[bytes]:
            write = start_response("200 OK", [("Content-Type", "text/plain")])
            write(bad)
            return []  # pragma: no cover

        with httpx.Client(
            transport=httpx.WSGITransport(
                app=_bad_write_app, raise_app_exceptions=True
            ),
            trust_env=False,
        ) as client:
            with pytest.raises(TypeError, match="bytes, bytearray, or memoryview"):
                client.get("http://wsgi.test/bad-write")

        with httpx.Client(
            transport=httpx.WSGITransport(
                app=_bad_write_app, raise_app_exceptions=False
            ),
            trust_env=False,
        ) as client:
            resp = client.get("http://wsgi.test/bad-write")
        assert resp.status_code == 500
        assert resp.content == b""

    # 2. Failed write() must NOT mark headers_sent=True (exc_info replacement works)
    def _recover_after_bad_write(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        write = start_response("200 OK", [("Content-Type", "text/plain")])
        try:
            write(typing.cast(typing.Any, 10))
        except TypeError:
            start_response(
                "500 Internal Server Error",
                [("Content-Type", "text/plain")],
                sys.exc_info(),
            )
            return [b"recovered-after-bad-write"]
        return [b"unreachable"]  # pragma: no cover

    with httpx.Client(
        transport=httpx.WSGITransport(
            app=_recover_after_bad_write, raise_app_exceptions=False
        ),
        trust_env=False,
    ) as client:
        resp_rec = client.get("http://wsgi.test/recover")
    assert resp_rec.status_code == 500
    assert resp_rec.content == b"recovered-after-bad-write"

    # 3. Mutable bytearray / memoryview passed to write() is snapshotted before reuse
    def _mutated_write_app(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        write = start_response("200 OK", [("Content-Type", "text/plain")])
        buf = bytearray(b"first-")
        write(typing.cast(typing.Any, buf))
        buf[:] = b"second"
        write(typing.cast(typing.Any, memoryview(buf)))
        buf[:] = b"XXXXXX"
        return []

    with httpx.Client(
        transport=httpx.WSGITransport(app=_mutated_write_app), trust_env=False
    ) as client:
        resp_buf = client.get("http://wsgi.test/mut-write")
    assert resp_buf.status_code == 200
    assert resp_buf.content == b"first-second"


def test_pr43h_wsgi_iterable_non_bytes_respects_raise_app_exceptions_and_head() -> None:
    # 1. Leading non-bytes (including falsy "" / 0 / None and non-empty "oops" / 10)
    for bad_chunks in (
        ["not-bytes"],
        [b"", "not-bytes"],
        ["", b"ok"],
        [0, b"ok"],
        [None, b"ok"],
        [10],
    ):
        for method in ("GET", "HEAD"):
            created: list[_ClosableInvalidResult] = []

            def _bad_leading_app(
                environ: WSGIEnvironment,
                start_response: StartResponse,
                *,
                chunks: list[typing.Any] = bad_chunks,
                sink: list[_ClosableInvalidResult] = created,
            ) -> typing.Iterable[bytes]:
                start_response("200 OK", [("Content-Type", "text/plain")])
                res = _ClosableInvalidResult(chunks)
                sink.append(res)
                return res

            with httpx.Client(
                transport=httpx.WSGITransport(
                    app=_bad_leading_app, raise_app_exceptions=True
                ),
                trust_env=False,
            ) as client:
                with pytest.raises(TypeError, match="bytes, bytearray, or memoryview"):
                    client.request(method, "http://wsgi.test/bad-leading")
            assert created[-1].closed is True

            with httpx.Client(
                transport=httpx.WSGITransport(
                    app=_bad_leading_app, raise_app_exceptions=False
                ),
                trust_env=False,
            ) as client:
                resp = client.request(method, "http://wsgi.test/bad-leading")
            assert resp.status_code == 500
            assert resp.content == b""
            assert created[-1].closed is True

    # 2. Mid-stream non-bytes chunk (after valid first chunk) obeys raise_app_exceptions
    for mid_bad in ("bad-mid", 10, ""):
        created_mid: list[_ClosableInvalidResult] = []

        def _bad_mid_app(
            environ: WSGIEnvironment,
            start_response: StartResponse,
            *,
            bad: typing.Any = mid_bad,
            sink: list[_ClosableInvalidResult] = created_mid,
        ) -> typing.Iterable[bytes]:
            start_response("200 OK", [("Content-Type", "text/plain")])
            res = _ClosableInvalidResult([b"prefix-", bad, b"never"])
            sink.append(res)
            return res

        with httpx.Client(
            transport=httpx.WSGITransport(app=_bad_mid_app, raise_app_exceptions=True),
            trust_env=False,
        ) as client:
            with pytest.raises(TypeError, match="bytes, bytearray, or memoryview"):
                client.get("http://wsgi.test/bad-mid")
        assert created_mid[-1].closed is True

        with httpx.Client(
            transport=httpx.WSGITransport(app=_bad_mid_app, raise_app_exceptions=False),
            trust_env=False,
        ) as client:
            resp_mid = client.get("http://wsgi.test/bad-mid")
        assert resp_mid.status_code == 200
        assert resp_mid.content == b"prefix-"
        assert created_mid[-1].closed is True


def test_pr43h_wsgi_reused_bytearray_chunks_are_snapshotted() -> None:
    def _reused_buffer_gen_app(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        start_response("200 OK", [("Content-Type", "text/plain")])
        buf = bytearray(b"AA")
        yield typing.cast(typing.Any, buf)
        buf[:] = b"BB"
        yield typing.cast(typing.Any, buf)
        buf[:] = b"CC"

    with httpx.Client(
        transport=httpx.WSGITransport(app=_reused_buffer_gen_app), trust_env=False
    ) as client:
        with client.stream("GET", "http://wsgi.test/reused") as resp:
            chunks = list(resp.iter_raw())
        assert chunks == [b"AA", b"BB"]
        assert all(type(c) is bytes for c in chunks)

        resp_full = client.get("http://wsgi.test/reused")
        assert resp_full.content == b"AABB"

    # Direct WSGIByteStream yields immutable bytes snapshots (not aliased bytearray)
    def _gen() -> typing.Iterator[bytes]:
        buf = bytearray(b"")
        yield typing.cast(typing.Any, buf)
        buf[:] = b"11"
        yield typing.cast(typing.Any, buf)
        buf[:] = b"22"
        yield typing.cast(typing.Any, buf)
        buf[:] = b"99"

    direct_chunks = list(WSGIByteStream(_gen()))
    assert direct_chunks == [b"11", b"22"]
    assert all(type(c) is bytes for c in direct_chunks)

    # Direct WSGIByteStream with non-deque written_chunks snapshots & validates
    buf_direct = bytearray(b"head-")
    direct = WSGIByteStream(
        [b"tail"],
        written_chunks=[typing.cast(typing.Any, buf_direct)],
    )
    buf_direct[:] = b"XXXXX"
    assert list(direct) == [b"head-", b"tail"]

    closable = _ClosableInvalidResult([b"tail"])
    with pytest.raises(TypeError, match="bytes, bytearray, or memoryview"):
        WSGIByteStream(closable, written_chunks=[typing.cast(typing.Any, "bad")])
    assert closable.closed is True
