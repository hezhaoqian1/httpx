from __future__ import annotations

import typing
import wsgiref.validate

import pytest

import httpx

if typing.TYPE_CHECKING:  # pragma: no cover
    from _typeshed.wsgi import StartResponse, WSGIEnvironment


class _ClosableWSGIResult:
    def __init__(self, chunks: tuple[bytes, ...]) -> None:
        self._chunks = chunks
        self.close_count = 0

    def __iter__(self) -> typing.Iterator[bytes]:
        return iter(self._chunks)

    def close(self) -> None:
        self.close_count += 1


class _RawSyncStream(httpx.SyncByteStream):
    def __init__(self, chunks: tuple[bytes, ...]) -> None:
        self._chunks = chunks

    def __iter__(self) -> typing.Iterator[bytes]:
        for chunk in self._chunks:
            yield chunk


# ---------------------------------------------------------------------------
# 1. Underscore headers Content_Type / Content_Length must NOT spoof
#    WSGI CONTENT_TYPE / CONTENT_LENGTH
# ---------------------------------------------------------------------------


def test_pr44g_underscore_headers_do_not_spoof_content_type_or_length() -> None:
    captured: list[dict[str, typing.Any]] = []

    def _app(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        captured.append(dict(environ))
        length = int(environ.get("CONTENT_LENGTH") or 0)
        body = environ["wsgi.input"].read(length)
        start_response("200 OK", [("Content-Type", "application/octet-stream")])
        return [body]

    with httpx.Client(
        transport=httpx.WSGITransport(app=_app), trust_env=False
    ) as client:
        # Literal Content_Type & Content_Length alongside real Content-Type & body
        resp_post = client.post(
            "http://wsgi.test/upload",
            content=b"hello",
            headers={
                "Content-Type": "application/json",
                "Content_Type": "text/spoofed",
                "Content_Length": "999",
            },
        )
        assert resp_post.status_code == 200
        assert resp_post.content == b"hello"
        env_post = captured[-1]
        assert env_post["CONTENT_TYPE"] == "application/json"
        assert env_post["HTTP_CONTENT_TYPE"] == "text/spoofed"
        assert env_post["CONTENT_LENGTH"] == "5"
        assert env_post["HTTP_CONTENT_LENGTH"] == "999"

        # Underscore headers alone on GET must only populate HTTP_* keys
        resp_get = client.get(
            "http://wsgi.test/get",
            headers={
                "Content_Type": "text/spoofed",
                "Content_Length": "42",
            },
        )
        assert resp_get.status_code == 200
        env_get = captured[-1]
        assert "CONTENT_TYPE" not in env_get
        assert "CONTENT_LENGTH" not in env_get
        assert env_get["HTTP_CONTENT_TYPE"] == "text/spoofed"
        assert env_get["HTTP_CONTENT_LENGTH"] == "42"

        # Chunked POST + spoofed Content_Length still derives true CONTENT_LENGTH
        def _chunked_spoof() -> typing.Iterator[bytes]:
            yield b"ab"
            yield b"cde"

        resp_spoof_chunked = client.post(
            "http://wsgi.test/chunked-spoof",
            content=_chunked_spoof(),
            headers={"Content_Length": "999"},
        )
        assert resp_spoof_chunked.status_code == 200
        assert resp_spoof_chunked.content == b"abcde"
        env_sc = captured[-1]
        assert env_sc["CONTENT_LENGTH"] == "5"
        assert "HTTP_TRANSFER_ENCODING" not in env_sc
        assert env_sc["HTTP_CONTENT_LENGTH"] == "999"

        # GET with literal underscore Transfer_Encoding: chunked must stay intact
        # and must NOT inject CONTENT_LENGTH
        resp_te_underscore = client.get(
            "http://wsgi.test/te-underscore",
            headers={"Transfer_Encoding": "chunked"},
        )
        assert resp_te_underscore.status_code == 200
        env_te_u = captured[-1]
        assert env_te_u["HTTP_TRANSFER_ENCODING"] == "chunked"
        assert "CONTENT_LENGTH" not in env_te_u

        # Chunked POST + literal underscore Transfer_Encoding preserves literal value
        def _chunked_plus_literal() -> typing.Iterator[bytes]:
            yield b"ok"

        resp_both_te = client.post(
            "http://wsgi.test/chunked-and-literal",
            content=_chunked_plus_literal(),
            headers={"Transfer_Encoding": "custom"},
        )
        assert resp_both_te.status_code == 200
        assert resp_both_te.content == b"ok"
        env_both = captured[-1]
        assert env_both["CONTENT_LENGTH"] == "2"
        assert env_both["HTTP_TRANSFER_ENCODING"] == "custom"

        # Mixed-case underscore headers (cOnTeNt_TyPe/LeNgTh, tRaNsFeR_eNcOdInG)
        req_mixed_underscore = httpx.Request(
            "POST",
            "http://wsgi.test/mixed-underscore",
            headers=[
                ("tRaNsFeR-eNcOdInG", "ChUnKeD"),
                ("cOnTeNt-TyPe", "text/plain"),
                ("cOnTeNt_TyPe", "text/spoofed"),
                ("cOnTeNt_LeNgTh", "999"),
                ("tRaNsFeR_eNcOdInG", "keep-me"),
            ],
            stream=_RawSyncStream((b"mixed",)),
        )
        r_mu = client.send(req_mixed_underscore)
        assert r_mu.status_code == 200
        assert r_mu.content == b"mixed"
        env_mu = captured[-1]
        assert env_mu["CONTENT_LENGTH"] == "5"
        assert env_mu["CONTENT_TYPE"] == "text/plain"
        assert env_mu["HTTP_CONTENT_TYPE"] == "text/spoofed"
        assert env_mu["HTTP_CONTENT_LENGTH"] == "999"
        assert env_mu["HTTP_TRANSFER_ENCODING"] == "keep-me"

        r_mixed_get_u = client.get(
            "http://wsgi.test/mixed-underscore-get",
            headers={"tRaNsFeR_eNcOdInG": "ChUnKeD"},
        )
        assert r_mixed_get_u.status_code == 200
        env_mgu = captured[-1]
        assert env_mgu["HTTP_TRANSFER_ENCODING"] == "ChUnKeD"
        assert "CONTENT_LENGTH" not in env_mgu


# ---------------------------------------------------------------------------
# 2. Chunked / streaming POST bodies populate CONTENT_LENGTH and drop
#    HTTP_TRANSFER_ENCODING="chunked" so standard WSGI apps read full body
# ---------------------------------------------------------------------------


def test_pr44g_chunked_and_streaming_post_populates_content_length() -> None:
    captured: list[dict[str, typing.Any]] = []

    def _django_style_app(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        captured.append(dict(environ))
        # Standard Django/Flask/Werkzeug/WebOb pattern: read CONTENT_LENGTH bytes.
        length = int(environ.get("CONTENT_LENGTH") or 0)
        body = environ["wsgi.input"].read(length)
        start_response("200 OK", [("Content-Type", "application/octet-stream")])
        return [body]

    validated_app = wsgiref.validate.validator(_django_style_app)
    with httpx.Client(
        transport=httpx.WSGITransport(app=validated_app), trust_env=False
    ) as client:
        # (a) Non-empty chunked generator body
        def _chunks() -> typing.Iterator[bytes]:
            yield b"hello "
            yield b"wsgi!"

        r_chunked = client.post(
            "http://wsgi.test/chunked",
            content=_chunks(),
        )
        assert r_chunked.status_code == 200
        assert r_chunked.content == b"hello wsgi!"
        env_chunked = captured[-1]
        assert env_chunked["CONTENT_LENGTH"] == "11"
        assert "HTTP_TRANSFER_ENCODING" not in env_chunked

        # (b) Empty chunked generator body -> CONTENT_LENGTH="0", no TE=chunked
        def _empty_chunks() -> typing.Iterator[bytes]:
            if False:  # pragma: no cover
                yield b""

        r_empty = client.post("http://wsgi.test/empty-chunked", content=_empty_chunks())
        assert r_empty.status_code == 200
        assert r_empty.content == b""
        env_empty = captured[-1]
        assert env_empty["CONTENT_LENGTH"] == "0"
        assert "HTTP_TRANSFER_ENCODING" not in env_empty

        # (c) Raw stream Request without Content-Length or Transfer-Encoding
        req_raw = httpx.Request(
            "POST",
            "http://wsgi.test/raw-stream",
            stream=_RawSyncStream((b"raw-", b"body")),
        )
        r_raw = client.send(req_raw)
        assert r_raw.status_code == 200
        assert r_raw.content == b"raw-body"
        env_raw = captured[-1]
        assert env_raw["CONTENT_LENGTH"] == "8"
        assert "HTTP_TRANSFER_ENCODING" not in env_raw

        # (d) Non-chunked Transfer-Encoding header is preserved while CL is still set
        req_te = httpx.Request(
            "POST",
            "http://wsgi.test/te-gzip",
            headers={"Transfer-Encoding": "gzip"},
            stream=_RawSyncStream((b"gzip-bytes",)),
        )
        r_te = client.send(req_te)
        assert r_te.status_code == 200
        assert r_te.content == b"gzip-bytes"
        env_te = captured[-1]
        assert env_te["CONTENT_LENGTH"] == "10"
        assert env_te["HTTP_TRANSFER_ENCODING"] == "gzip"

        # (e) Multi-coding "gzip, chunked" strips trailing "chunked" and keeps "gzip"
        # for both non-empty and empty streaming bodies
        def _gzip_chunked_body() -> typing.Iterator[bytes]:
            yield b"hello"

        r_gc = client.post(
            "http://wsgi.test/gzip-chunked",
            content=_gzip_chunked_body(),
            headers={"Transfer-Encoding": "gzip, , chunked"},
        )
        assert r_gc.status_code == 200
        assert r_gc.content == b"hello"
        env_gc = captured[-1]
        assert env_gc["CONTENT_LENGTH"] == "5"
        assert env_gc["HTTP_TRANSFER_ENCODING"] == "gzip"

        def _empty_gzip_chunked() -> typing.Iterator[bytes]:
            if False:  # pragma: no cover
                yield b""

        r_egc = client.post(
            "http://wsgi.test/empty-gzip-chunked",
            content=_empty_gzip_chunked(),
            headers={"Transfer-Encoding": "gzip, chunked"},
        )
        assert r_egc.status_code == 200
        assert r_egc.content == b""
        env_egc = captured[-1]
        assert env_egc["CONTENT_LENGTH"] == "0"
        assert env_egc["HTTP_TRANSFER_ENCODING"] == "gzip"

        # (f) Duplicate Transfer-Encoding headers: ["gzip", "chunked"] and
        # ["chunked", "chunked"]
        req_dup_gc = httpx.Request(
            "POST",
            "http://wsgi.test/dup-gzip-chunked",
            headers=[
                ("Transfer-Encoding", "gzip"),
                ("Transfer-Encoding", "chunked"),
            ],
            stream=_RawSyncStream((b"dup-g",)),
        )
        r_dup_gc = client.send(req_dup_gc)
        assert r_dup_gc.status_code == 200
        assert r_dup_gc.content == b"dup-g"
        env_dup_gc = captured[-1]
        assert env_dup_gc["CONTENT_LENGTH"] == "5"
        assert env_dup_gc["HTTP_TRANSFER_ENCODING"] == "gzip"

        req_dup_cc = httpx.Request(
            "POST",
            "http://wsgi.test/dup-chunked-chunked",
            headers=[
                ("Transfer-Encoding", "chunked"),
                ("Transfer-Encoding", "CHUNKED"),
            ],
            stream=_RawSyncStream((b"dup-c",)),
        )
        r_dup_cc = client.send(req_dup_cc)
        assert r_dup_cc.status_code == 200
        assert r_dup_cc.content == b"dup-c"
        env_dup_cc = captured[-1]
        assert env_dup_cc["CONTENT_LENGTH"] == "5"
        assert "HTTP_TRANSFER_ENCODING" not in env_dup_cc

        # (g) Mixed-case header names & values (tRaNsFeR-eNcOdInG / cOnTeNt-*)
        req_mixed = httpx.Request(
            "POST",
            "http://wsgi.test/mixed-case",
            headers=[
                ("tRaNsFeR-eNcOdInG", "ChUnKeD"),
                ("cOnTeNt-TyPe", "text/plain"),
            ],
            stream=_RawSyncStream((b"mixed",)),
        )
        r_mixed = client.send(req_mixed)
        assert r_mixed.status_code == 200
        assert r_mixed.content == b"mixed"
        env_mixed = captured[-1]
        assert env_mixed["CONTENT_LENGTH"] == "5"
        assert env_mixed["CONTENT_TYPE"] == "text/plain"
        assert "HTTP_TRANSFER_ENCODING" not in env_mixed

        req_mixed_multi = httpx.Request(
            "POST",
            "http://wsgi.test/mixed-multi",
            headers=[
                ("TRANSFER-ENCODING", "gzip, ChUnKeD"),
            ],
            stream=_RawSyncStream((b"ok",)),
        )
        r_mixed_multi = client.send(req_mixed_multi)
        assert r_mixed_multi.status_code == 200
        assert r_mixed_multi.content == b"ok"
        env_mixed_multi = captured[-1]
        assert env_mixed_multi["CONTENT_LENGTH"] == "2"
        assert env_mixed_multi["HTTP_TRANSFER_ENCODING"] == "gzip"


# ---------------------------------------------------------------------------
# 3. Malformed response_headers & CRLF/NUL/empty header validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_headers",
    [
        "ab",
        b"ab",
        123,
        {},
        {("X-A", "1"): "ignored"},
        ["ab"],
        [b"ab"],
        [123],
        [{"a": "1", "b": "2"}],
        [("only-one",)],
        [("a", "b", "c")],
        [["only-one"]],
        [("", "value")],
        [("X-Bad\rName", "1")],
        [("X-Bad\nName", "1")],
        [("X-Bad\x00Name", "1")],
        [("X-Ok", "val\r\nInjected: 1")],
        [("X-Ok", "val\n2")],
        [("X-Ok", "val\x002")],
    ],
)
def test_pr44g_invalid_wsgi_response_headers_rejected_and_closes_stream(
    bad_headers: typing.Any,
) -> None:
    created: list[_ClosableWSGIResult] = []

    def _bad_app(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        start_response("200 OK", bad_headers)
        res = _ClosableWSGIResult((b"body",))
        created.append(res)
        return res

    with httpx.Client(
        transport=httpx.WSGITransport(app=_bad_app, raise_app_exceptions=True),
        trust_env=False,
    ) as client:
        with pytest.raises(RuntimeError):
            client.get("http://wsgi.test/bad-hdrs")
    assert created[-1].close_count == 1

    with httpx.Client(
        transport=httpx.WSGITransport(app=_bad_app, raise_app_exceptions=False),
        trust_env=False,
    ) as client:
        resp = client.get("http://wsgi.test/bad-hdrs")
    assert resp.status_code == 500
    assert resp.content == b""
    assert created[-1].close_count == 1


def test_pr44g_valid_non_tuple_pair_response_headers_accepted() -> None:
    def _list_pair_app(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        start_response(
            "200 OK",
            typing.cast(typing.Any, [["Content-Type", "text/plain"], ("X-Tup", "1")]),
        )
        return [b"ok"]

    with httpx.Client(
        transport=httpx.WSGITransport(app=_list_pair_app), trust_env=False
    ) as client:
        resp = client.get("http://wsgi.test/list-pair")
    assert resp.status_code == 200
    assert resp.headers["Content-Type"] == "text/plain"
    assert resp.headers["X-Tup"] == "1"
    assert resp.content == b"ok"

    # Non-list iterable (tuple) of response headers and duplicate literal
    # Transfer_Encoding request headers both remain handled cleanly.
    captured_env: dict[str, typing.Any] = {}

    def _tuple_hdrs_app(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        captured_env.update(environ)
        start_response(
            "200 OK",
            typing.cast(typing.Any, (("Content-Type", "text/plain"), ("X-Tup", "2"))),
        )
        return [b"ok"]

    with httpx.Client(
        transport=httpx.WSGITransport(app=_tuple_hdrs_app), trust_env=False
    ) as client:
        resp2 = client.get(
            "http://wsgi.test/tuple-hdrs",
            headers=[("Transfer_Encoding", "a"), ("Transfer_Encoding", "b")],
        )
    assert resp2.status_code == 200
    assert resp2.headers["X-Tup"] == "2"
    assert captured_env["HTTP_TRANSFER_ENCODING"] == "a, b"
