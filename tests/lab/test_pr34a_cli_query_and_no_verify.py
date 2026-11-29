from __future__ import annotations

import typing

import click.testing
import pytest

import httpx
import httpx._main


class _RecordingClient(httpx.Client):
    def __init__(
        self,
        *args: typing.Any,
        client_kwargs_log: list[dict[str, typing.Any]],
        stream_kwargs_log: list[dict[str, typing.Any]],
        requests_log: list[httpx.Request],
        **kwargs: typing.Any,
    ) -> None:
        client_kwargs_log.append(dict(kwargs))

        def _handler(request: httpx.Request) -> httpx.Response:
            requests_log.append(request)
            return httpx.Response(200, text="ok")

        kwargs["transport"] = httpx.MockTransport(_handler)
        kwargs["trust_env"] = False
        super().__init__(*args, **kwargs)
        self._stream_kwargs_log = stream_kwargs_log

    def stream(
        self,
        method: str,
        url: httpx.URL | str,
        **kwargs: typing.Any,
    ) -> typing.Any:
        self._stream_kwargs_log.append({"method": method, "url": url, **kwargs})
        return super().stream(method, url, **kwargs)


def _install_recording_client(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[
    list[dict[str, typing.Any]],
    list[dict[str, typing.Any]],
    list[httpx.Request],
]:
    client_kwargs_log: list[dict[str, typing.Any]] = []
    stream_kwargs_log: list[dict[str, typing.Any]] = []
    requests_log: list[httpx.Request] = []

    def _factory(*args: typing.Any, **kwargs: typing.Any) -> _RecordingClient:
        return _RecordingClient(
            *args,
            client_kwargs_log=client_kwargs_log,
            stream_kwargs_log=stream_kwargs_log,
            requests_log=requests_log,
            **kwargs,
        )

    monkeypatch.setattr(httpx._main, "Client", _factory)
    return client_kwargs_log, stream_kwargs_log, requests_log


def test_pr34a_cli_preserves_url_query_string_when_params_omitted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, stream_kwargs_log, requests_log = _install_recording_client(monkeypatch)
    runner = click.testing.CliRunner()

    cases = [
        (
            "https://example.com/search?q=hello&page=2",
            b"/search?q=hello&page=2",
            [("q", "hello"), ("page", "2")],
        ),
        (
            "https://example.com/items?tag=a&tag=b&empty=&q=hello%20world",
            b"/items?tag=a&tag=b&empty=&q=hello%20world",
            [("tag", "a"), ("tag", "b"), ("empty", ""), ("q", "hello world")],
        ),
        (
            "https://example.com/plain",
            b"/plain",
            [],
        ),
    ]

    for url, expected_raw_path, expected_items in cases:
        res = runner.invoke(httpx.main, [url])
        assert res.exit_code == 0, res.output
        assert stream_kwargs_log[-1]["params"] is None
        req = requests_log[-1]
        assert req.url.raw_path == expected_raw_path
        assert req.url.params.multi_items() == expected_items


def test_pr34a_cli_explicit_params_option_preserves_repeated_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, stream_kwargs_log, requests_log = _install_recording_client(monkeypatch)
    runner = click.testing.CliRunner()

    res = runner.invoke(
        httpx.main,
        [
            "https://example.com/search",
            "-p",
            "q",
            "hello",
            "-p",
            "tag",
            "a",
            "-p",
            "tag",
            "b",
        ],
    )
    assert res.exit_code == 0, res.output
    assert stream_kwargs_log[-1]["params"] == [
        ("q", "hello"),
        ("tag", "a"),
        ("tag", "b"),
    ]
    req = requests_log[-1]
    assert req.url.raw_path == b"/search?q=hello&tag=a&tag=b"
    assert req.url.params.multi_items() == [
        ("q", "hello"),
        ("tag", "a"),
        ("tag", "b"),
    ]

    # Long option --params works identically and overrides URL query per Client.stream()
    res_long = runner.invoke(
        httpx.main,
        ["https://example.com/search?old=1", "--params", "fresh", "2"],
    )
    assert res_long.exit_code == 0, res_long.output
    assert requests_log[-1].url.raw_path == b"/search?fresh=2"


def test_pr34a_cli_no_verify_and_boolean_flags(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client_kwargs_log, stream_kwargs_log, _ = _install_recording_client(monkeypatch)
    runner = click.testing.CliRunner()

    # Default: verify=True, follow_redirects=False, http2=False
    res_default = runner.invoke(httpx.main, ["https://example.com/"])
    assert res_default.exit_code == 0, res_default.output
    assert client_kwargs_log[-1]["verify"] is True
    assert client_kwargs_log[-1]["http2"] is False
    assert stream_kwargs_log[-1]["follow_redirects"] is False

    # --no-verify sets verify=False
    res_no_verify = runner.invoke(httpx.main, ["https://example.com/", "--no-verify"])
    assert res_no_verify.exit_code == 0, res_no_verify.output
    assert client_kwargs_log[-1]["verify"] is False
    assert client_kwargs_log[-1]["http2"] is False
    assert stream_kwargs_log[-1]["follow_redirects"] is False

    # --follow-redirects and --http2 keep verify=True when --no-verify is omitted
    res_flags = runner.invoke(
        httpx.main,
        ["https://example.com/", "--follow-redirects", "--http2"],
    )
    assert res_flags.exit_code == 0, res_flags.output
    assert client_kwargs_log[-1]["verify"] is True
    assert client_kwargs_log[-1]["http2"] is True
    assert stream_kwargs_log[-1]["follow_redirects"] is True

    # Combined --no-verify --follow-redirects --http2
    res_all = runner.invoke(
        httpx.main,
        ["https://example.com/", "--no-verify", "--follow-redirects", "--http2"],
    )
    assert res_all.exit_code == 0, res_all.output
    assert client_kwargs_log[-1]["verify"] is False
    assert client_kwargs_log[-1]["http2"] is True
    assert stream_kwargs_log[-1]["follow_redirects"] is True
