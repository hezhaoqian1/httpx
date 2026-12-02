from __future__ import annotations

import typing

import click.testing
import pytest

import httpx
import httpx._main


def _invoke_cli_capture(
    monkeypatch: pytest.MonkeyPatch, args: list[str]
) -> tuple[click.testing.Result, dict[str, typing.Any]]:
    captured: dict[str, typing.Any] = {}

    class _FakeStreamCtx:
        def __enter__(self) -> httpx.Response:
            return httpx.Response(200, content=b"ok")

        def __exit__(self, *exc: object) -> None:
            return None

    class _FakeClient:
        def __init__(self, **kwargs: typing.Any) -> None:
            captured["client_kwargs"] = kwargs

        def __enter__(self) -> _FakeClient:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def stream(self, method: str, url: str, **kwargs: typing.Any) -> _FakeStreamCtx:
            captured["method"] = method
            captured["url"] = url
            captured.update(kwargs)
            return _FakeStreamCtx()

    monkeypatch.setattr(httpx._main, "Client", _FakeClient)
    runner = click.testing.CliRunner()
    result = runner.invoke(httpx._main.main, args)
    return result, captured


@pytest.mark.parametrize("flag", ["--content", "-c"])
def test_pr64c_cli_empty_content_defaults_method_to_post(
    monkeypatch: pytest.MonkeyPatch, flag: str
) -> None:
    result, captured = _invoke_cli_capture(
        monkeypatch, ["https://example.com/empty", flag, ""]
    )
    assert result.exit_code == 0, result.output
    assert captured["method"] == "POST"
    assert captured["content"] == ""


def test_pr64c_cli_empty_content_with_json_null_and_explicit_method(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    res_null, cap_null = _invoke_cli_capture(
        monkeypatch, ["https://example.com/both", "--content", "", "--json", "null"]
    )
    assert res_null.exit_code == 0, res_null.output
    assert cap_null["method"] == "POST"
    assert cap_null["content"] == ""

    res_put, cap_put = _invoke_cli_capture(
        monkeypatch, ["https://example.com/put", "-m", "PUT", "--content", ""]
    )
    assert res_put.exit_code == 0, res_put.output
    assert cap_put["method"] == "PUT"
    assert cap_put["content"] == ""

    res_get, cap_get = _invoke_cli_capture(monkeypatch, ["https://example.com/get"])
    assert res_get.exit_code == 0, res_get.output
    assert cap_get["method"] == "GET"
    assert cap_get["content"] is None
