from __future__ import annotations

import io
import pathlib
import typing

import click.testing
import httpcore
import pytest
import rich.console

import httpx
import httpx._main


class _CaptureClientFactory:
    def __init__(
        self,
        handler: typing.Callable[[httpx.Request], httpx.Response],
    ) -> None:
        self.handler = handler
        self.requests: list[httpx.Request] = []

    def __call__(self, *args: typing.Any, **kwargs: typing.Any) -> httpx.Client:
        def _wrapped(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return self.handler(request)

        kwargs["transport"] = httpx.MockTransport(_wrapped)
        kwargs["trust_env"] = False
        return httpx.Client(*args, **kwargs)


# ---------------------------------------------------------------------------
# Finding #1 (P1): Non-ASCII request/response headers & reason phrases
# ---------------------------------------------------------------------------


def test_pr24a_non_ascii_request_and_response_headers_and_reason() -> None:
    req = httpcore.Request(
        method=b"GET",
        url=httpcore.URL("https://example.com/file"),
        headers=[
            (b"X-Utf8", "café".encode("utf-8")),
            (b"X-Latin1", "résumé".encode("iso-8859-1")),
            (b"X-Name-\xc3\xa9", b"ok"),
        ],
    )
    h1_text = httpx._main.format_request_headers(req, http2=False)
    assert "GET /file HTTP/1.1" in h1_text
    assert "X-Utf8: café" in h1_text
    assert "X-Latin1: résumé" in h1_text
    assert "X-Name-é: ok" in h1_text

    h2_text = httpx._main.format_request_headers(req, http2=True)
    assert "GET /file HTTP/2" in h2_text
    assert "x-utf8: café" in h2_text
    assert "x-latin1: résumé" in h2_text

    resp_headers = [
        (b"Content-Disposition", 'attachment; filename="café.txt"'.encode("utf-8")),
        (b"X-Legacy", "naïve".encode("iso-8859-1")),
    ]
    resp_utf8 = httpx._main.format_response_headers(
        b"HTTP/1.1", 200, "Café OK".encode("utf-8"), resp_headers
    )
    assert "HTTP/1.1 200 Café OK" in resp_utf8
    assert 'Content-Disposition: attachment; filename="café.txt"' in resp_utf8
    assert "X-Legacy: naïve" in resp_utf8

    resp_latin1 = httpx._main.format_response_headers(
        b"HTTP/1.1", 200, "Résumé".encode("iso-8859-1"), resp_headers
    )
    assert "HTTP/1.1 200 Résumé" in resp_latin1

    resp_none_reason = httpx._main.format_response_headers(
        b"HTTP/2", 200, None, resp_headers
    )
    assert "HTTP/2 200 OK" in resp_none_reason


# ---------------------------------------------------------------------------
# Finding #2 (P2): Falsy --json values & --json 'null' default to POST
# ---------------------------------------------------------------------------


def test_pr24a_cli_json_falsy_and_null_default_to_post(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    factory = _CaptureClientFactory(lambda _req: httpx.Response(200, text="ok"))
    monkeypatch.setattr(httpx._main, "Client", factory)
    runner = click.testing.CliRunner()

    cases = [
        ("null", b"null"),
        ("false", b"false"),
        ("0", b"0"),
        ("[]", b"[]"),
        ("{}", b"{}"),
        ('""', b'""'),
    ]
    for raw_json, expected_body in cases:
        res = runner.invoke(httpx.main, ["https://example.com/api", "--json", raw_json])
        assert res.exit_code == 0, res.output
        req = factory.requests[-1]
        assert req.method == "POST"
        assert req.content == expected_body
        assert req.headers["content-type"] == "application/json"

    # Explicit Content-Type header with --json 'null' is preserved
    res_ct = runner.invoke(
        httpx.main,
        [
            "https://example.com/api",
            "--json",
            "null",
            "-h",
            "Content-Type",
            "application/merge-patch+json",
        ],
    )
    assert res_ct.exit_code == 0, res_ct.output
    req_ct = factory.requests[-1]
    assert req_ct.method == "POST"
    assert req_ct.content == b"null"
    assert req_ct.headers["content-type"] == "application/merge-patch+json"

    # Explicit -c content (including empty -c "") retains precedence over --json 'null'
    for raw_content in ("raw-body", ""):
        res_both = runner.invoke(
            httpx.main,
            ["https://example.com/api", "-c", raw_content, "--json", "null"],
        )
        assert res_both.exit_code == 0, res_both.output
        req_both = factory.requests[-1]
        assert req_both.method == "POST"
        assert req_both.content == raw_content.encode("utf-8")
        assert "content-type" not in req_both.headers

    # Explicit -m PUT with --json 'null' keeps PUT
    res_put = runner.invoke(
        httpx.main, ["https://example.com/api", "-m", "PUT", "--json", "null"]
    )
    assert res_put.exit_code == 0, res_put.output
    assert factory.requests[-1].method == "PUT"
    assert factory.requests[-1].content == b"null"

    # Omitted --json still defaults to GET with empty body
    res_get = runner.invoke(httpx.main, ["https://example.com/api"])
    assert res_get.exit_code == 0, res_get.output
    assert factory.requests[-1].method == "GET"
    assert factory.requests[-1].content == b""


# ---------------------------------------------------------------------------
# Finding #3 (P2): Duplicate -d/--data fields preserved in order
# ---------------------------------------------------------------------------


def test_pr24a_cli_duplicate_data_fields_preserved(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    factory = _CaptureClientFactory(lambda _req: httpx.Response(200, text="ok"))
    monkeypatch.setattr(httpx._main, "Client", factory)
    runner = click.testing.CliRunner()

    res = runner.invoke(
        httpx.main,
        [
            "https://example.com/form",
            "-d",
            "tag",
            "a",
            "-d",
            "tag",
            "b",
            "-d",
            "tag",
            "c",
            "-d",
            "single",
            "x",
        ],
    )
    assert res.exit_code == 0, res.output
    req = factory.requests[-1]
    assert req.method == "POST"
    assert req.headers["content-type"] == "application/x-www-form-urlencoded"
    assert req.content == b"tag=a&tag=b&tag=c&single=x"

    # Empty string first occurrence is preserved when duplicated
    res_empty = runner.invoke(
        httpx.main,
        ["https://example.com/form", "-d", "k", "", "-d", "k", "v2"],
    )
    assert res_empty.exit_code == 0, res_empty.output
    assert factory.requests[-1].content == b"k=&k=v2"

    # Repeated -d combined with -f multipart upload preserves all field values
    upload_path = tmp_path / "note.txt"
    upload_path.write_bytes(b"hello")
    res_mp = runner.invoke(
        httpx.main,
        [
            "https://example.com/upload",
            "-d",
            "tag",
            "first",
            "-d",
            "tag",
            "second",
            "-f",
            "doc",
            str(upload_path),
        ],
    )
    assert res_mp.exit_code == 0, res_mp.output
    mp_body = factory.requests[-1].content
    assert b'name="tag"\r\n\r\nfirst\r\n' in mp_body
    assert b'name="tag"\r\n\r\nsecond\r\n' in mp_body


# ---------------------------------------------------------------------------
# Finding #4 (P2): Malformed/negative/duplicate Content-Length in --download
# ---------------------------------------------------------------------------


def test_pr24a_download_handles_malformed_negative_and_valid_content_length(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    payload = b"Hello, world!"
    cases: list[tuple[str, list[tuple[str, str]]]] = [
        ("invalid.bin", [("Content-Length", "abc")]),
        ("negative.bin", [("Content-Length", "-5")]),
        ("duplicate.bin", [("Content-Length", "13"), ("Content-Length", "13")]),
        ("overflow.bin", [("Content-Length", "9" * 400)]),
        ("int_limit.bin", [("Content-Length", "9" * 5000)]),
        ("valid.bin", [("Content-Length", str(len(payload)))]),
    ]
    for filename, resp_headers in cases:
        out_path = tmp_path / filename
        resp = httpx.Response(200, headers=resp_headers, content=payload)
        with open(out_path, "wb") as fh:
            httpx._main.download_response(resp, fh)
        assert out_path.read_bytes() == payload

    # Streaming response with genuinely absent Content-Length header
    missing_path = tmp_path / "missing.bin"
    resp_missing = httpx.Response(200, content=iter([payload]))
    assert "Content-Length" not in resp_missing.headers
    with open(missing_path, "wb") as fh:
        httpx._main.download_response(resp_missing, fh)
    assert missing_path.read_bytes() == payload

    # End-to-end CLI --download with tmp_path (no deprecated isolated_filesystem)
    factory = _CaptureClientFactory(
        lambda _req: httpx.Response(
            200, headers={"Content-Length": "not-a-number"}, content=payload
        )
    )
    monkeypatch.setattr(httpx._main, "Client", factory)
    cli_out = tmp_path / "cli_out.bin"
    runner = click.testing.CliRunner()
    res = runner.invoke(
        httpx.main, ["https://example.com/dl", "--download", str(cli_out)]
    )
    assert res.exit_code == 0, res.output
    assert cli_out.read_bytes() == payload


# ---------------------------------------------------------------------------
# Finding #5 (P2): Unescaped Rich markup injection in errors & trace output
# ---------------------------------------------------------------------------


def test_pr24a_cli_escapes_rich_markup_in_errors_and_trace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    buf = io.StringIO()
    real_console = rich.console.Console

    def _capture_console(
        *args: typing.Any, **kwargs: typing.Any
    ) -> rich.console.Console:
        kwargs["file"] = buf
        kwargs["force_terminal"] = False
        kwargs["width"] = 200
        return real_console(*args, **kwargs)

    monkeypatch.setattr(rich.console, "Console", _capture_console)

    # 1. RequestError containing Rich markup & OSC-8 link tags is escaped literally
    evil_msg = "[bold red]PWNED[/bold red] [link=https://evil.example]click[/link]"

    def _boom(request: httpx.Request) -> httpx.Response:
        raise httpx.RemoteProtocolError(evil_msg, request=request)

    monkeypatch.setattr(httpx._main, "Client", _CaptureClientFactory(_boom))
    runner = click.testing.CliRunner()
    res = runner.invoke(httpx.main, ["https://example.com/boom"])
    assert res.exit_code == 1
    out_err = buf.getvalue()
    assert "RemoteProtocolError:" in out_err
    assert "[bold red]PWNED[/bold red]" in out_err
    assert "[link=https://evil.example]click[/link]" in out_err

    # 2. trace() escapes dynamic host, server_addr, TLS metadata, and server cert
    buf.seek(0)
    buf.truncate(0)

    class _FakeSSLObject:
        def __init__(self, cert: dict[str, typing.Any] | None) -> None:
            self._cert = cert

        def version(self) -> str:
            return "[red]TLSv1.3[/red]"

        def cipher(self) -> tuple[str, str, int]:
            return ("[red]TLS_AES_256_GCM_SHA384[/red]", "TLSv1.3", 256)

        def getpeercert(self) -> dict[str, typing.Any] | None:
            return self._cert

        def selected_alpn_protocol(self) -> str:
            return "[red]h2[/red]"

    class _FakeStream:
        def __init__(self, cert: dict[str, typing.Any] | None) -> None:
            self._ssl = _FakeSSLObject(cert)

        def get_extra_info(self, key: str) -> typing.Any:
            if key == "server_addr":
                return ("[red]127.0.0.1[/red]", 443)
            return self._ssl

    evil_cert: dict[str, typing.Any] = {
        "subject": ((("commonName", "[bold red]evil.example[/bold red]"),),),
        "subjectAltName": (("DNS", "[blue]alt.example[/blue]"),),
        "version": 3,
    }
    httpx._main.trace(
        "connection.connect_tcp.started",
        {"host": "[bold red]evil.host[/bold red]"},
        verbose=True,
    )
    httpx._main.trace(
        "connection.connect_tcp.complete",
        {"return_value": _FakeStream(evil_cert)},
        verbose=True,
    )
    httpx._main.trace(
        "connection.start_tls.complete",
        {"return_value": _FakeStream(evil_cert)},
        verbose=True,
    )
    httpx._main.trace(
        "connection.start_tls.complete",
        {"return_value": _FakeStream(None)},
        verbose=True,
    )
    trace_out = buf.getvalue()
    assert "[bold red]evil.host[/bold red]" in trace_out
    assert "[red]127.0.0.1[/red]" in trace_out
    assert "[red]TLSv1.3[/red]" in trace_out
    assert "[red]TLS_AES_256_GCM_SHA384[/red]" in trace_out
    assert "[red]h2[/red]" in trace_out
    assert "[bold red]evil.example[/bold red]" in trace_out
    assert "[blue]alt.example[/blue]" in trace_out
