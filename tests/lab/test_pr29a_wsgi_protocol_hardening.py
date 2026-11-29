from __future__ import annotations

import ast
import os
import pathlib
import subprocess
import sys
import traceback
import typing

import pytest

import httpx
import httpx._transports.wsgi as wsgi_mod

if typing.TYPE_CHECKING:  # pragma: no cover
    from _typeshed.wsgi import StartResponse, WSGIEnvironment


class _ClosableWSGIResult:
    def __init__(self, chunks: tuple[bytes, ...] = (b"body",)) -> None:
        self._chunks = chunks
        self.close_count = 0
        self.gen_closed = False

    def __iter__(self) -> typing.Iterator[bytes]:
        try:
            yield from self._chunks
        finally:
            self.gen_closed = True

    def close(self) -> None:
        self.close_count += 1


class _CustomBaseAbort(BaseException):
    pass


# ---------------------------------------------------------------------------
# 1. Duplicate start_response() without exc_info (PEP 3333)
# ---------------------------------------------------------------------------


def test_pr29a_duplicate_start_response_without_exc_info() -> None:
    # (a) Duplicate start_response before write()
    def _dup_before_write(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        start_response("200 OK", [("Content-Type", "text/plain")])
        start_response("201 Created", [("Content-Type", "text/html")])
        return [b"unreachable"]  # pragma: no cover

    with httpx.Client(
        transport=httpx.WSGITransport(app=_dup_before_write, raise_app_exceptions=True),
        trust_env=False,
    ) as client:
        with pytest.raises(
            RuntimeError, match="called 'start_response' more than once"
        ):
            client.get("http://wsgi.test/dup-before")

    with httpx.Client(
        transport=httpx.WSGITransport(
            app=_dup_before_write, raise_app_exceptions=False
        ),
        trust_env=False,
    ) as client:
        resp = client.get("http://wsgi.test/dup-before")
    assert resp.status_code == 500
    assert resp.content == b""

    # (b) Duplicate start_response after write() must fail & not leak stale body
    def _dup_after_write(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        write = start_response("200 OK", [("Content-Type", "text/plain")])
        write(b"stale-secret")
        start_response("201 Created", [("Content-Type", "text/html")])
        return [b"unreachable"]  # pragma: no cover

    with httpx.Client(
        transport=httpx.WSGITransport(app=_dup_after_write, raise_app_exceptions=True),
        trust_env=False,
    ) as client:
        with pytest.raises(
            RuntimeError, match="called 'start_response' more than once"
        ):
            client.get("http://wsgi.test/dup-after")

    with httpx.Client(
        transport=httpx.WSGITransport(app=_dup_after_write, raise_app_exceptions=False),
        trust_env=False,
    ) as client:
        resp = client.get("http://wsgi.test/dup-after")
    assert resp.status_code == 500
    assert resp.content == b""

    # (c) Duplicate start_response with empty (None, None, None) exc_info still rejected
    def _dup_empty_exc_info(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        start_response("200 OK", [("Content-Type", "text/plain")])
        start_response(
            "201 Created", [("Content-Type", "text/html")], (None, None, None)
        )
        return [b"unreachable"]  # pragma: no cover

    with httpx.Client(
        transport=httpx.WSGITransport(
            app=_dup_empty_exc_info, raise_app_exceptions=True
        ),
        trust_env=False,
    ) as client:
        with pytest.raises(
            RuntimeError, match="called 'start_response' more than once"
        ):
            client.get("http://wsgi.test/dup-empty-exc")

    # (d) Exception raised BEFORE mutating seen_status / seen_response_headers
    def _dup_caught_by_app(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        start_response("200 OK", [("X-Original", "kept")])
        try:
            start_response("201 Created", [("X-Original", "overwritten")])
        except RuntimeError:
            pass
        return [b"preserved"]

    with httpx.Client(
        transport=httpx.WSGITransport(
            app=_dup_caught_by_app, raise_app_exceptions=True
        ),
        trust_env=False,
    ) as client:
        resp_kept = client.get("http://wsgi.test/dup-caught")
    assert resp_kept.status_code == 200
    assert resp_kept.headers["X-Original"] == "kept"
    assert resp_kept.content == b"preserved"

    # (e) Generator calling duplicate start_response during leading empty chunks
    leading_closed: list[bool] = []

    def _dup_in_leading_gen(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        try:
            yield b""
            start_response("200 OK", [("Content-Type", "text/plain")])
            start_response("201 Created", [("Content-Type", "text/plain")])
            yield b"unreachable"  # pragma: no cover
        finally:
            leading_closed.append(True)

    with httpx.Client(
        transport=httpx.WSGITransport(
            app=_dup_in_leading_gen, raise_app_exceptions=True
        ),
        trust_env=False,
    ) as client:
        with pytest.raises(
            RuntimeError, match="called 'start_response' more than once"
        ):
            client.get("http://wsgi.test/dup-leading")
    assert len(leading_closed) == 1

    with httpx.Client(
        transport=httpx.WSGITransport(
            app=_dup_in_leading_gen, raise_app_exceptions=False
        ),
        trust_env=False,
    ) as client:
        resp_lead = client.get("http://wsgi.test/dup-leading")
    assert resp_lead.status_code == 500
    assert resp_lead.content == b""
    assert len(leading_closed) == 2

    # (f) Generator calling duplicate start_response mid-stream after first yield
    mid_closed: list[bool] = []

    def _dup_midstream_gen(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        start_response("200 OK", [("Content-Type", "text/plain")])
        try:
            yield b"first-"
            start_response("201 Created", [("Content-Type", "text/plain")])
            yield b"unreachable"  # pragma: no cover
        finally:
            mid_closed.append(True)

    with httpx.Client(
        transport=httpx.WSGITransport(
            app=_dup_midstream_gen, raise_app_exceptions=True
        ),
        trust_env=False,
    ) as client:
        with pytest.raises(
            RuntimeError, match="called 'start_response' more than once"
        ):
            client.get("http://wsgi.test/dup-mid")
    assert len(mid_closed) == 1

    with httpx.Client(
        transport=httpx.WSGITransport(
            app=_dup_midstream_gen, raise_app_exceptions=False
        ),
        trust_env=False,
    ) as client:
        resp_mid = client.get("http://wsgi.test/dup-mid")
    assert resp_mid.status_code == 200
    assert resp_mid.content == b"first-"
    assert len(mid_closed) == 2

    # (g) Preserves start_response(..., exc_info) before headers_sent + traceback
    def _origin_boom() -> None:
        raise ValueError("origin-error")

    created_exc: list[_ClosableWSGIResult] = []

    def _replace_with_exc_info(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        start_response("200 OK", [("Content-Type", "text/plain")])
        try:
            _origin_boom()
        except ValueError:
            start_response(
                "500 Internal Server Error",
                [("Content-Type", "text/plain")],
                sys.exc_info(),
            )
        res = _ClosableWSGIResult((b"replaced-500",))
        created_exc.append(res)
        return res

    with httpx.Client(
        transport=httpx.WSGITransport(
            app=_replace_with_exc_info, raise_app_exceptions=True
        ),
        trust_env=False,
    ) as client:
        with pytest.raises(ValueError, match="origin-error") as ei:
            client.get("http://wsgi.test/exc-replace")
        tb_funcs = [frame.name for frame in traceback.extract_tb(ei.tb)]
        assert "_origin_boom" in tb_funcs
    assert created_exc[-1].close_count == 1
    assert created_exc[-1].gen_closed is True

    with httpx.Client(
        transport=httpx.WSGITransport(
            app=_replace_with_exc_info, raise_app_exceptions=False
        ),
        trust_env=False,
    ) as client:
        resp_exc = client.get("http://wsgi.test/exc-replace")
    assert resp_exc.status_code == 500
    assert resp_exc.content == b"replaced-500"
    assert created_exc[-1].close_count == 1
    assert created_exc[-1].gen_closed is True


# ---------------------------------------------------------------------------
# 2. Missing start_response() & deterministic stream cleanup
# ---------------------------------------------------------------------------


def test_pr29a_missing_start_response_and_stream_cleanup() -> None:
    created: list[_ClosableWSGIResult] = []

    def _no_start_response(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        res = _ClosableWSGIResult((b"never-sent",))
        created.append(res)
        return res

    for method in ("GET", "HEAD"):
        with httpx.Client(
            transport=httpx.WSGITransport(
                app=_no_start_response, raise_app_exceptions=True
            ),
            trust_env=False,
        ) as client:
            with pytest.raises(
                RuntimeError, match="returned without calling 'start_response'"
            ):
                client.request(method, "http://wsgi.test/missing")
        assert created[-1].close_count == 1
        assert created[-1].gen_closed is True

        with httpx.Client(
            transport=httpx.WSGITransport(
                app=_no_start_response, raise_app_exceptions=False
            ),
            trust_env=False,
        ) as client:
            resp = client.request(method, "http://wsgi.test/missing")
        assert resp.status_code == 500
        assert resp.content == b""
        assert created[-1].close_count == 1
        assert created[-1].gen_closed is True

    # Generator app yielding only b"" without calling start_response()
    empty_gen_closed: list[bool] = []

    def _empty_gen_no_start(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        try:
            yield b""
        finally:
            empty_gen_closed.append(True)

    with httpx.Client(
        transport=httpx.WSGITransport(
            app=_empty_gen_no_start, raise_app_exceptions=True
        ),
        trust_env=False,
    ) as client:
        with pytest.raises(
            RuntimeError, match="returned without calling 'start_response'"
        ):
            client.get("http://wsgi.test/missing-gen")
    assert len(empty_gen_closed) == 1

    with httpx.Client(
        transport=httpx.WSGITransport(
            app=_empty_gen_no_start, raise_app_exceptions=False
        ),
        trust_env=False,
    ) as client:
        resp_gen = client.get("http://wsgi.test/missing-gen")
    assert resp_gen.status_code == 500
    assert resp_gen.content == b""
    assert len(empty_gen_closed) == 2


# ---------------------------------------------------------------------------
# 3. Malformed status, malformed headers, & BaseException propagation
# ---------------------------------------------------------------------------


def test_pr29a_malformed_status_and_headers_and_base_exception() -> None:
    # (a) Non-str status
    for bad_non_str in (None, 200, b"200 OK"):
        created: list[_ClosableWSGIResult] = []

        def _non_str_status_app(
            environ: WSGIEnvironment,
            start_response: StartResponse,
            *,
            status_val: typing.Any = bad_non_str,
            sink: list[_ClosableWSGIResult] = created,
        ) -> typing.Iterable[bytes]:
            start_response(status_val, [("Content-Type", "text/plain")])
            res = _ClosableWSGIResult((b"data",))
            sink.append(res)
            return res

        with httpx.Client(
            transport=httpx.WSGITransport(
                app=_non_str_status_app, raise_app_exceptions=True
            ),
            trust_env=False,
        ) as client:
            with pytest.raises(RuntimeError, match="non-str 'status'"):
                client.get("http://wsgi.test/bad-status-type")
        assert created[-1].close_count == 1
        assert created[-1].gen_closed is True

        with httpx.Client(
            transport=httpx.WSGITransport(
                app=_non_str_status_app, raise_app_exceptions=False
            ),
            trust_env=False,
        ) as client:
            resp = client.get("http://wsgi.test/bad-status-type")
        assert resp.status_code == 500
        assert resp.content == b""
        assert created[-1].close_count == 1
        assert created[-1].gen_closed is True

    # (b) Malformed str status lines
    malformed_statuses = (
        "",
        "   ",
        "INVALID",
        "200OK",
        "-200 OK",
        "+200 OK",
        "99 Bad",
        "050 Bad",
        "1000 Bad",
        "\u0662\u0660\u0660 OK",
    )
    for bad_status in malformed_statuses:
        created_s: list[_ClosableWSGIResult] = []

        def _bad_status_app(
            environ: WSGIEnvironment,
            start_response: StartResponse,
            *,
            status_str: str = bad_status,
            sink: list[_ClosableWSGIResult] = created_s,
        ) -> typing.Iterable[bytes]:
            start_response(status_str, [("Content-Type", "text/plain")])
            res = _ClosableWSGIResult((b"data",))
            sink.append(res)
            return res

        with httpx.Client(
            transport=httpx.WSGITransport(
                app=_bad_status_app, raise_app_exceptions=True
            ),
            trust_env=False,
        ) as client:
            with pytest.raises(ValueError, match="Invalid WSGI status line"):
                client.get("http://wsgi.test/bad-status")
        assert created_s[-1].close_count == 1
        assert created_s[-1].gen_closed is True

        with httpx.Client(
            transport=httpx.WSGITransport(
                app=_bad_status_app, raise_app_exceptions=False
            ),
            trust_env=False,
        ) as client:
            resp = client.get("http://wsgi.test/bad-status")
        assert resp.status_code == 500
        assert resp.content == b""
        assert created_s[-1].close_count == 1
        assert created_s[-1].gen_closed is True

    # (c) Valid status without reason phrase ("200") stays accepted
    def _code_only_app(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        start_response("200", [("Content-Type", "text/plain")])
        return [b"bare-200"]

    with httpx.Client(
        transport=httpx.WSGITransport(app=_code_only_app), trust_env=False
    ) as client:
        r_ok = client.get("http://wsgi.test/bare-200")
    assert r_ok.status_code == 200
    assert r_ok.content == b"bare-200"

    # (d) response_headers=None & malformed response_headers
    bad_headers_cases: tuple[tuple[typing.Any, type[Exception]], ...] = (
        (None, RuntimeError),
        ([(b"X-Byte", b"1")], AttributeError),
        ([("X-Uni", "\u2713")], UnicodeEncodeError),
    )
    for bad_hdrs, expected_exc in bad_headers_cases:
        created_h: list[_ClosableWSGIResult] = []

        def _bad_hdrs_app(
            environ: WSGIEnvironment,
            start_response: StartResponse,
            *,
            hdrs: typing.Any = bad_hdrs,
            sink: list[_ClosableWSGIResult] = created_h,
        ) -> typing.Iterable[bytes]:
            start_response("200 OK", hdrs)
            res = _ClosableWSGIResult((b"data",))
            sink.append(res)
            return res

        with httpx.Client(
            transport=httpx.WSGITransport(app=_bad_hdrs_app, raise_app_exceptions=True),
            trust_env=False,
        ) as client:
            with pytest.raises(expected_exc):
                client.get("http://wsgi.test/bad-hdrs")
        assert created_h[-1].close_count == 1
        assert created_h[-1].gen_closed is True

        with httpx.Client(
            transport=httpx.WSGITransport(
                app=_bad_hdrs_app, raise_app_exceptions=False
            ),
            trust_env=False,
        ) as client:
            resp_h = client.get("http://wsgi.test/bad-hdrs")
        assert resp_h.status_code == 500
        assert resp_h.content == b""
        assert created_h[-1].close_count == 1
        assert created_h[-1].gen_closed is True

    # (e) BaseException via seen_exc_info closes stream and is never swallowed
    created_base: list[_ClosableWSGIResult] = []

    def _base_exc_info_app(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        try:
            raise _CustomBaseAbort("abort")
        except _CustomBaseAbort:
            start_response("500 Err", [], sys.exc_info())
        res = _ClosableWSGIResult((b"data",))
        created_base.append(res)
        return res

    with httpx.Client(
        transport=httpx.WSGITransport(
            app=_base_exc_info_app, raise_app_exceptions=True
        ),
        trust_env=False,
    ) as client:
        with pytest.raises(_CustomBaseAbort, match="abort"):
            client.get("http://wsgi.test/base-exc")
    assert created_base[-1].close_count == 1
    assert created_base[-1].gen_closed is True


# ---------------------------------------------------------------------------
# 4. Zero bare `assert` in wsgi.py & real `python -O` subprocess verification
# ---------------------------------------------------------------------------


def test_pr29a_python_optimized_mode_enforces_wsgi_protocol() -> None:
    """Zero bare asserts in wsgi.py and protocol checks hold under `python -O`."""
    wsgi_path = pathlib.Path(wsgi_mod.__file__).resolve()
    tree = ast.parse(wsgi_path.read_text(encoding="utf-8"), filename=str(wsgi_path))
    assert_lines = [
        node.lineno for node in ast.walk(tree) if isinstance(node, ast.Assert)
    ]
    assert assert_lines == [], f"Bare assert found in wsgi.py: {assert_lines}"

    script = """
import httpx

def no_start(environ, start_response):
    return [b"missing"]

def dup_start(environ, start_response):
    start_response("200 OK", [])
    start_response("201 Created", [])
    return [b"dup"]

def dup_after_write(environ, start_response):
    write = start_response("200 OK", [])
    write(b"stale")
    start_response("201 Created", [])
    return [b"dup"]

def empty_status(environ, start_response):
    start_response("", [])
    return [b"bad"]

def invalid_status(environ, start_response):
    start_response("INVALID", [])
    return [b"bad"]

def compact_status(environ, start_response):
    start_response("200OK", [])
    return [b"bad"]

def none_status(environ, start_response):
    start_response(None, [])
    return [b"bad"]

def none_headers(environ, start_response):
    start_response("200 OK", None)
    return [b"bad"]

if __debug__:
    raise SystemExit("Expected python -O (__debug__ must be False)")

cases = (
    (no_start, RuntimeError),
    (dup_start, RuntimeError),
    (dup_after_write, RuntimeError),
    (empty_status, ValueError),
    (invalid_status, ValueError),
    (compact_status, ValueError),
    (none_status, RuntimeError),
    (none_headers, RuntimeError),
)

for app, expected_exc in cases:
    with httpx.Client(
        transport=httpx.WSGITransport(app=app, raise_app_exceptions=True),
        trust_env=False,
    ) as client:
        try:
            client.get("http://wsgi.test/")
        except expected_exc:
            pass
        else:
            raise SystemExit(f"Expected {expected_exc.__name__} for {app.__name__}")

    with httpx.Client(
        transport=httpx.WSGITransport(app=app, raise_app_exceptions=False),
        trust_env=False,
    ) as client:
        resp = client.get("http://wsgi.test/")
        if resp.status_code != 500 or resp.content != b"":
            raise SystemExit(
                f"Expected 500 b'' for {app.__name__}, "
                f"got {resp.status_code!r}, {resp.content!r}"
            )

print("PYTHON_O_WSGI_OK")
"""
    env = os.environ.copy()
    env["PYTHONPATH"] = os.path.dirname(
        os.path.dirname(os.path.abspath(httpx.__file__))
    )
    proc = subprocess.run(
        [sys.executable, "-O", "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r}\nstdout={proc.stdout!r}"
    assert proc.stdout.strip() == "PYTHON_O_WSGI_OK"
