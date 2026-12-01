from __future__ import annotations

import io
import pathlib
import sys
import typing

import click
import click.testing
import pytest
import rich.console
import rich.markup
import rich.progress

import httpx
import httpx._main


class _NamedBytesIO(io.BytesIO):
    def __init__(self, stream_name: typing.Any) -> None:
        super().__init__()
        self._stream_name = stream_name

    @property
    def name(self) -> typing.Any:
        return self._stream_name


def _install_capture_console(monkeypatch: pytest.MonkeyPatch) -> io.StringIO:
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
    return buf


def test_pr51d_print_response_handles_deeply_nested_and_invalid_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    buf = _install_capture_console(monkeypatch)

    # 1. Depth passing json.loads() but raising RecursionError in json.dumps(indent=4)
    dumps_nested = "[" * 1000 + "]" * 1000
    resp_dumps = httpx.Response(
        200,
        headers={"Content-Type": "application/json"},
        content=dumps_nested.encode("ascii"),
    )
    httpx._main.print_response(resp_dumps)
    assert "[[[[" in buf.getvalue()

    # 2. Depth triggering RecursionError inside response.json() / json.loads()
    buf.seek(0)
    buf.truncate(0)
    loads_nested = "[" * 5000 + "]" * 5000
    resp_loads = httpx.Response(
        200,
        headers={"Content-Type": "application/json"},
        content=loads_nested.encode("ascii"),
    )
    httpx._main.print_response(resp_loads)
    assert "[[[[" in buf.getvalue()

    # 3. Malformed JSON triggers ValueError and falls back to raw text
    buf.seek(0)
    buf.truncate(0)
    resp_invalid = httpx.Response(
        200,
        headers={"Content-Type": "application/json"},
        content=b"{not valid json",
    )
    httpx._main.print_response(resp_invalid)
    assert "{not valid json" in buf.getvalue()

    # 4. Valid JSON still pretty-prints with indentation
    buf.seek(0)
    buf.truncate(0)
    resp_valid = httpx.Response(
        200,
        headers={"Content-Type": "application/json"},
        content=b'{"ok":true}',
    )
    httpx._main.print_response(resp_valid)
    out_valid = buf.getvalue()
    assert '"ok": true' in out_valid

    # 5. End-to-end CLI receives deeply nested JSON response without crashing
    def _client_factory(*args: typing.Any, **kwargs: typing.Any) -> httpx.Client:
        kwargs["transport"] = httpx.MockTransport(
            lambda _req: httpx.Response(
                200,
                headers={"Content-Type": "application/json"},
                content=loads_nested.encode("ascii"),
            )
        )
        kwargs["trust_env"] = False
        return httpx.Client(*args, **kwargs)

    monkeypatch.setattr(httpx._main, "Client", _client_factory)
    runner = click.testing.CliRunner()
    res = runner.invoke(httpx.main, ["https://example.com/nested"])
    assert res.exit_code == 0


def test_pr51d_validate_json_and_cli_reject_deeply_nested_json() -> None:
    ctx = click.Context(httpx.main)
    param = click.Option(["--json"])

    assert httpx._main.validate_json(ctx, param, None) is httpx._main._UNSET
    assert httpx._main.validate_json(ctx, param, '{"k": 1}') == {"k": 1}

    deep_json = "[" * 15000 + "]" * 15000
    for bad_payload in (deep_json, "{broken", "NaN"):
        with pytest.raises(click.BadParameter, match="Not valid JSON"):
            httpx._main.validate_json(ctx, param, bad_payload)

    runner = click.testing.CliRunner()
    res = runner.invoke(httpx.main, ["https://example.com/api", "-j", deep_json])
    assert res.exit_code == 2
    assert isinstance(res.exception, SystemExit)
    assert "Not valid JSON" in res.output


def test_pr51d_cli_handles_missing_optional_dependency_import_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = click.testing.CliRunner()

    # 1. --http2 without `h2` installed prints clean error instead of traceback
    monkeypatch.setitem(sys.modules, "h2", None)
    res_h2 = runner.invoke(httpx.main, ["https://example.com", "--http2"])
    assert res_h2.exit_code == 1
    assert isinstance(res_h2.exception, SystemExit)
    assert "ImportError:" in res_h2.output
    assert "httpx[http2]" in res_h2.output

    # 2. --proxy socks5://... without `socksio` installed prints clean error
    monkeypatch.setitem(sys.modules, "socksio", None)
    res_socks = runner.invoke(
        httpx.main, ["https://example.com", "--proxy", "socks5://127.0.0.1:1080"]
    )
    assert res_socks.exit_code == 1
    assert isinstance(res_socks.exception, SystemExit)
    assert "ImportError:" in res_socks.output
    assert "httpx[socks]" in res_socks.output

    # 3. Rich markup inside ImportError message is escaped literally
    buf = _install_capture_console(monkeypatch)

    def _raise_markup_import_error(
        *args: typing.Any, **kwargs: typing.Any
    ) -> httpx.Client:
        raise ImportError("missing [bold red]optional-dep[/bold red]")

    monkeypatch.setattr(httpx._main, "Client", _raise_markup_import_error)
    res_markup = runner.invoke(httpx.main, ["https://example.com"])
    assert res_markup.exit_code == 1
    assert isinstance(res_markup.exception, SystemExit)
    out = buf.getvalue()
    assert "ImportError:" in out
    assert "[bold red]optional-dep[/bold red]" in out


def test_pr51d_download_response_handles_missing_bytes_int_and_str_names(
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

    # 1. io.BytesIO (no .name attribute)
    bio = io.BytesIO()
    resp_bio = httpx.Response(200, content=payload)
    httpx._main.download_response(resp_bio, bio)
    assert bio.getvalue() == payload
    assert descriptions[-1] == f"Downloading [bold]{rich.markup.escape('<stream>')}"

    # 2. Stream with .name == None
    none_named = _NamedBytesIO(None)
    httpx._main.download_response(httpx.Response(200, content=payload), none_named)
    assert none_named.getvalue() == payload
    assert descriptions[-1] == f"Downloading [bold]{rich.markup.escape('<stream>')}"

    # 3. Stream with bytes .name containing invalid UTF-8 and Rich markup
    bytes_named = _NamedBytesIO(b"out\xff_[red]x[/red].bin")
    httpx._main.download_response(httpx.Response(200, content=payload), bytes_named)
    assert bytes_named.getvalue() == payload
    expected_bytes_name = "out\ufffd_[red]x[/red].bin"
    assert (
        descriptions[-1]
        == f"Downloading [bold]{rich.markup.escape(expected_bytes_name)}"
    )

    # 4. Stream with bytearray .name
    bytearray_named = _NamedBytesIO(bytearray(b"arr\x80.bin"))
    httpx._main.download_response(httpx.Response(200, content=payload), bytearray_named)
    assert bytearray_named.getvalue() == payload
    expected_bytearray_name = "arr\ufffd.bin"
    assert (
        descriptions[-1]
        == f"Downloading [bold]{rich.markup.escape(expected_bytearray_name)}"
    )

    # 5. Stream with int .name (e.g. os.fdopen file descriptor)
    int_named = _NamedBytesIO(3)
    httpx._main.download_response(httpx.Response(200, content=payload), int_named)
    assert int_named.getvalue() == payload
    assert descriptions[-1] == "Downloading [bold]3"

    # 6. Regular file with str .name containing Rich markup
    str_path = tmp_path / "[blue]file.bin"
    with open(str_path, "wb") as fh:
        httpx._main.download_response(httpx.Response(200, content=payload), fh)
    assert str_path.read_bytes() == payload
    assert descriptions[-1] == f"Downloading [bold]{rich.markup.escape(str(str_path))}"
