import io
import os
import pathlib
import sys
import typing

import click
import pytest
import rich.console
import rich.markup
import rich.progress
from click.testing import CliRunner

import httpx
import httpx._main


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


class _NamedBytesIO(io.BytesIO):
    def __init__(self, stream_name: typing.Any) -> None:
        super().__init__()
        self._stream_name = stream_name

    @property
    def name(self) -> typing.Any:
        return self._stream_name


def test_print_response_handles_deeply_nested_and_invalid_json(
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

    for payload in (
        ("[" * 1000 + "]" * 1000).encode("ascii"),
        ("[" * 5000 + "]" * 5000).encode("ascii"),
        b"{not valid json",
    ):
        buf.seek(0)
        buf.truncate(0)
        resp = httpx.Response(
            200,
            headers={"Content-Type": "application/json"},
            content=payload,
        )
        httpx._main.print_response(resp)
        assert buf.getvalue().strip()


def test_validate_json_and_cli_reject_deeply_nested_json() -> None:
    ctx = click.Context(httpx.main)
    param = click.Option(["--json"])
    deep_json = "[" * 15000 + "]" * 15000

    for bad_payload in (deep_json, "{broken"):
        with pytest.raises(click.BadParameter, match="Not valid JSON"):
            httpx._main.validate_json(ctx, param, bad_payload)

    runner = CliRunner()
    result = runner.invoke(httpx.main, ["https://example.com", "-j", deep_json])
    assert result.exit_code == 2
    assert isinstance(result.exception, SystemExit)
    assert "Not valid JSON" in result.output


def test_cli_handles_missing_optional_dependency_import_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = CliRunner()

    monkeypatch.setitem(sys.modules, "h2", None)
    res_h2 = runner.invoke(httpx.main, ["https://example.com", "--http2"])
    assert res_h2.exit_code == 1
    assert isinstance(res_h2.exception, SystemExit)
    assert "ImportError:" in res_h2.output
    assert "httpx[http2]" in res_h2.output

    monkeypatch.setitem(sys.modules, "socksio", None)
    res_socks = runner.invoke(
        httpx.main, ["https://example.com", "--proxy", "socks5://127.0.0.1:1080"]
    )
    assert res_socks.exit_code == 1
    assert isinstance(res_socks.exception, SystemExit)
    assert "ImportError:" in res_socks.output
    assert "httpx[socks]" in res_socks.output


def test_download_response_handles_missing_bytes_int_and_str_names(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    descriptions: list[str] = []
    real_add_task = rich.progress.Progress.add_task

    def _recording_add_task(
        self: rich.progress.Progress,
        description: str,
        *args: typing.Any,
        **kwargs: typing.Any,
    ) -> rich.progress.TaskID:
        descriptions.append(description)
        return real_add_task(self, description, *args, **kwargs)

    monkeypatch.setattr(rich.progress.Progress, "add_task", _recording_add_task)
    payload = b"hello download"

    bio = io.BytesIO()
    httpx._main.download_response(httpx.Response(200, content=payload), bio)
    assert bio.getvalue() == payload
    assert descriptions[-1] == f"Downloading [bold]{rich.markup.escape('<stream>')}"

    none_named = _NamedBytesIO(None)
    httpx._main.download_response(httpx.Response(200, content=payload), none_named)
    assert descriptions[-1] == f"Downloading [bold]{rich.markup.escape('<stream>')}"

    bytes_named = _NamedBytesIO(b"out\xff_[red]x[/red].bin")
    httpx._main.download_response(httpx.Response(200, content=payload), bytes_named)
    expected_bytes_name = "out\ufffd_[red]x[/red].bin"
    assert (
        descriptions[-1]
        == f"Downloading [bold]{rich.markup.escape(expected_bytes_name)}"
    )

    int_named = _NamedBytesIO(3)
    httpx._main.download_response(httpx.Response(200, content=payload), int_named)
    assert descriptions[-1] == "Downloading [bold]3"

    str_path = tmp_path / "[blue]file.bin"
    with open(str_path, "wb") as fh:
        httpx._main.download_response(httpx.Response(200, content=payload), fh)
    assert str_path.read_bytes() == payload
    assert descriptions[-1] == f"Downloading [bold]{rich.markup.escape(str(str_path))}"
