import os
import typing

from click.testing import CliRunner

import httpx


def splitlines(output: str) -> typing.Iterable[str]:
    return [line.strip() for line in output.splitlines()]


def remove_date_header(lines: typing.Iterable[str]) -> typing.Iterable[str]:
    return [line for line in lines if not line.startswith("date:")]


def test_help():
    runner = CliRunner()
    result = runner.invoke(httpx.main, ["--help"])
    assert result.exit_code == 0
    assert "A next generation HTTP client." in result.output


def test_get(server):
    url = str(server.url)
    runner = CliRunner()
    result = runner.invoke(httpx.main, [url])
    assert result.exit_code == 0
    assert remove_date_header(splitlines(result.output)) == [
        "HTTP/1.1 200 OK",
        "server: uvicorn",
        "content-type: text/plain",
        "Transfer-Encoding: chunked",
        "",
        "Hello, world!",
    ]


def test_json(server):
    url = str(server.url.copy_with(path="/json"))
    runner = CliRunner()
    result = runner.invoke(httpx.main, [url])
    assert result.exit_code == 0
    assert remove_date_header(splitlines(result.output)) == [
        "HTTP/1.1 200 OK",
        "server: uvicorn",
        "content-type: application/json",
        "Transfer-Encoding: chunked",
        "",
        "{",
        '"Hello": "world!"',
        "}",
    ]


def test_binary(server):
    url = str(server.url.copy_with(path="/echo_binary"))
    runner = CliRunner()
    content = "Hello, world!"
    result = runner.invoke(httpx.main, [url, "-c", content])
    assert result.exit_code == 0
    assert remove_date_header(splitlines(result.output)) == [
        "HTTP/1.1 200 OK",
        "server: uvicorn",
        "content-type: application/octet-stream",
        "Transfer-Encoding: chunked",
        "",
        f"<{len(content)} bytes of binary data>",
    ]


def test_redirects(server):
    url = str(server.url.copy_with(path="/redirect_301"))
    runner = CliRunner()
    result = runner.invoke(httpx.main, [url])
    assert result.exit_code == 1
    assert remove_date_header(splitlines(result.output)) == [
        "HTTP/1.1 301 Moved Permanently",
        "server: uvicorn",
        "location: /",
        "Transfer-Encoding: chunked",
        "",
    ]


def test_follow_redirects(server):
    url = str(server.url.copy_with(path="/redirect_301"))
    runner = CliRunner()
    result = runner.invoke(httpx.main, [url, "--follow-redirects"])
    assert result.exit_code == 0
    assert remove_date_header(splitlines(result.output)) == [
        "HTTP/1.1 301 Moved Permanently",
        "server: uvicorn",
        "location: /",
        "Transfer-Encoding: chunked",
        "",
        "HTTP/1.1 200 OK",
        "server: uvicorn",
        "content-type: text/plain",
        "Transfer-Encoding: chunked",
        "",
        "Hello, world!",
    ]


def test_post(server):
    url = str(server.url.copy_with(path="/echo_body"))
    runner = CliRunner()
    result = runner.invoke(httpx.main, [url, "-m", "POST", "-j", '{"hello": "world"}'])
    assert result.exit_code == 0
    assert remove_date_header(splitlines(result.output)) == [
        "HTTP/1.1 200 OK",
        "server: uvicorn",
        "content-type: text/plain",
        "Transfer-Encoding: chunked",
        "",
        '{"hello":"world"}',
    ]


def test_verbose(server):
    url = str(server.url)
    runner = CliRunner()
    result = runner.invoke(httpx.main, [url, "-v"])
    assert result.exit_code == 0
    assert remove_date_header(splitlines(result.output)) == [
        "* Connecting to '127.0.0.1'",
        "* Connected to '127.0.0.1' on port 8000",
        "GET / HTTP/1.1",
        f"Host: {server.url.netloc.decode('ascii')}",
        "Accept: */*",
        "Accept-Encoding: gzip, deflate, br, zstd",
        "Connection: keep-alive",
        f"User-Agent: python-httpx/{httpx.__version__}",
        "",
        "HTTP/1.1 200 OK",
        "server: uvicorn",
        "content-type: text/plain",
        "Transfer-Encoding: chunked",
        "",
        "Hello, world!",
    ]


def test_auth(server):
    url = str(server.url)
    runner = CliRunner()
    result = runner.invoke(httpx.main, [url, "-v", "--auth", "username", "password"])
    print(result.output)
    assert result.exit_code == 0
    assert remove_date_header(splitlines(result.output)) == [
        "* Connecting to '127.0.0.1'",
        "* Connected to '127.0.0.1' on port 8000",
        "GET / HTTP/1.1",
        f"Host: {server.url.netloc.decode('ascii')}",
        "Accept: */*",
        "Accept-Encoding: gzip, deflate, br, zstd",
        "Connection: keep-alive",
        f"User-Agent: python-httpx/{httpx.__version__}",
        "Authorization: Basic dXNlcm5hbWU6cGFzc3dvcmQ=",
        "",
        "HTTP/1.1 200 OK",
        "server: uvicorn",
        "content-type: text/plain",
        "Transfer-Encoding: chunked",
        "",
        "Hello, world!",
    ]


def test_download(server):
    url = str(server.url)
    runner = CliRunner()
    with runner.isolated_filesystem():
        runner.invoke(httpx.main, [url, "--download", "index.txt"])
        assert os.path.exists("index.txt")
        with open("index.txt", "r") as input_file:
            assert input_file.read() == "Hello, world!"


def test_errors():
    runner = CliRunner()
    result = runner.invoke(httpx.main, ["invalid://example.org"])
    assert result.exit_code == 1
    assert splitlines(result.output) == [
        "UnsupportedProtocol: Request URL has an unsupported protocol 'invalid://'.",
    ]


def test_cli_header_decoding_trace_guards_and_content_length(capsys):
    import io

    import httpcore

    from httpx._main import (
        _group_form_data,
        _parse_content_length,
        download_response,
        format_request_headers,
        format_response_headers,
        trace,
    )

    # Non-ASCII UTF-8 and ISO-8859-1 headers & reason phrases decode cleanly.
    req = httpcore.Request(
        "GET",
        "https://example.com/",
        headers=[(b"X-Utf8", "café".encode("utf-8")), (b"X-Latin", b"\xff")],
    )
    formatted_req = format_request_headers(req)
    assert "X-Utf8: café" in formatted_req
    assert "X-Latin: \xff" in formatted_req

    formatted_resp = format_response_headers(
        b"HTTP/1.1", 200, "OKé".encode("utf-8"), [(b"X-Val", b"\xfe")]
    )
    assert "HTTP/1.1 200 OKé" in formatted_resp
    assert "X-Val: \xfe" in formatted_resp

    # trace() handles None / non-tuple server_addr, None ssl_object, and escapes markup.
    class _FakeStream:
        def __init__(self, extra: dict[str, object]) -> None:
            self._extra = extra

        def get_extra_info(self, key: str) -> object:
            return self._extra.get(key)

    class _FakeSSL:
        def __init__(self, cipher: object, cert: object) -> None:
            self._cipher = cipher
            self._cert = cert

        def version(self) -> str:
            return "TLSv1.3"

        def cipher(self) -> object:
            return self._cipher

        def getpeercert(self) -> object:
            return self._cert

        def selected_alpn_protocol(self) -> str:
            return "h2"

    trace("connection.connect_tcp.started", {"host": "[red]evil[/red]"}, verbose=True)
    trace(
        "connection.connect_tcp.complete",
        {"return_value": _FakeStream({"server_addr": None})},
        verbose=True,
    )
    trace(
        "connection.start_tls.complete",
        {"return_value": _FakeStream({"ssl_object": None})},
        verbose=True,
    )
    trace(
        "connection.start_tls.complete",
        {
            "return_value": _FakeStream(
                {"ssl_object": _FakeSSL(("AES",), {"subject": ((("CN", "[b]x"),),)})}
            )
        },
        verbose=True,
    )
    trace(
        "connection.start_tls.complete",
        {"return_value": _FakeStream({"ssl_object": _FakeSSL(None, None)})},
        verbose=True,
    )
    captured = capsys.readouterr().out
    assert "[red]evil[/red]" in captured
    assert "TLSv1.3" in captured

    # _parse_content_length handles None, invalid, overlong, and >int64 values safely.
    assert _parse_content_length(None) is None
    assert _parse_content_length("  42 ") == 42
    assert _parse_content_length("-5") is None
    assert _parse_content_length("9" * 5000) is None
    assert _parse_content_length(str(1 << 63)) is None

    # download_response handles malformed Content-Length cleanly.
    buf = io.BytesIO()
    buf.name = "out.bin"
    resp = httpx.Response(200, headers={"Content-Length": "invalid"}, content=b"abc")
    download_response(resp, buf)
    assert buf.getvalue() == b"abc"

    # _group_form_data preserves repeated keys as lists.
    assert _group_form_data([]) is None
    assert _group_form_data([("a", "1"), ("a", "2"), ("a", "3"), ("b", "x")]) == {
        "a": ["1", "2", "3"],
        "b": "x",
    }


def test_cli_falsy_json_nan_rejection_and_formatted_errors(server):
    runner = CliRunner()

    # Non-RFC-8259 NaN/Infinity rejected by --json.
    for bad_json in ("NaN", "Infinity", "{bad"):
        res = runner.invoke(httpx.main, [str(server.url), "--json", bad_json])
        assert res.exit_code == 2
        assert "Not valid JSON" in res.output

    # Falsy JSON values (null, false, 0) trigger POST and send exact JSON payload.
    echo_url = str(server.url.copy_with(path="/echo_body"))
    res_null = runner.invoke(httpx.main, [echo_url, "--json", "null"])
    assert res_null.exit_code == 0
    assert "null" in res_null.output

    res_null_ct = runner.invoke(
        httpx.main,
        [echo_url, "--json", "null", "-h", "Content-Type", "application/json"],
    )
    assert res_null_ct.exit_code == 0

    res_null_content = runner.invoke(
        httpx.main, [echo_url, "--json", "null", "-c", "raw"]
    )
    assert res_null_content.exit_code == 0
    assert "raw" in res_null_content.output

    res_false = runner.invoke(httpx.main, [echo_url, "--json", "false"])
    assert res_false.exit_code == 0
    assert "false" in res_false.output

    # Repeated -d keys preserved and InvalidURL/ValueError formatted cleanly.
    res_data = runner.invoke(httpx.main, [echo_url, "-d", "k", "1", "-d", "k", "2"])
    assert res_data.exit_code == 0
    assert "k=1&k=2" in res_data.output

    res_bad_url = runner.invoke(httpx.main, ["http://example.com:badport"])
    assert res_bad_url.exit_code == 1
    assert "InvalidURL:" in res_bad_url.output

    # Explicit empty --content "" defaults method to POST (matching --json '""').
    res_empty_content = runner.invoke(httpx.main, [echo_url, "--content", "", "-v"])
    assert res_empty_content.exit_code == 0
    assert "POST /echo_body" in res_empty_content.output
