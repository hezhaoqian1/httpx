from __future__ import annotations

import typing

import click.testing
import pytest

import httpx
import httpx._main


class _FakeStream:
    def __init__(self, extra: dict[str, typing.Any]) -> None:
        self._extra = extra

    def get_extra_info(self, info: str) -> typing.Any:
        return self._extra.get(info)


class _FakeSSLObject:
    def __init__(
        self,
        *,
        version: str | None = "TLSv1.3",
        cipher: tuple[str, str, int] | None = (
            "TLS_AES_256_GCM_SHA384",
            "TLSv1.3",
            256,
        ),
        alpn: str | None = "h2",
        cert: dict[str, typing.Any] | None = None,
    ) -> None:
        self._version = version
        self._cipher = cipher
        self._alpn = alpn
        self._cert = cert

    def version(self) -> str | None:
        return self._version

    def cipher(self) -> tuple[str, str, int] | None:
        return self._cipher

    def getpeercert(self) -> dict[str, typing.Any] | None:
        return self._cert

    def selected_alpn_protocol(self) -> str | None:
        return self._alpn


@pytest.mark.parametrize(
    "bad_json",
    [
        "NaN",
        "Infinity",
        "-Infinity",
        '{"x": NaN}',
        "[Infinity]",
        "{not-json",
    ],
)
def test_pr36i_cli_rejects_non_rfc8259_json_constants_and_invalid_json(
    bad_json: str,
) -> None:
    runner = click.testing.CliRunner()
    result = runner.invoke(httpx.main, ["https://example.com", "--json", bad_json])

    assert result.exit_code == 2
    assert isinstance(result.exception, SystemExit)
    assert "Not valid JSON" in result.output


def test_pr36i_cli_valid_json_still_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, text="ok")

    def _client_factory(*args: typing.Any, **kwargs: typing.Any) -> httpx.Client:
        kwargs["transport"] = httpx.MockTransport(_handler)
        kwargs["trust_env"] = False
        return httpx.Client(*args, **kwargs)

    monkeypatch.setattr(httpx._main, "Client", _client_factory)
    runner = click.testing.CliRunner()
    result = runner.invoke(httpx.main, ["https://example.com", "--json", '{"x": 1}'])

    assert result.exit_code == 0, result.output
    assert captured[-1].method == "POST"
    assert captured[-1].content == b'{"x":1}'


@pytest.mark.parametrize(
    ("args", "expected_error_type", "expected_substring"),
    [
        (["not-a-valid-url://[::1"], "InvalidURL", "[::1"),
        (
            ["https://example.com", "--proxy", "bad://proxy"],
            "ValueError",
            "bad://proxy",
        ),
        (["https://example.com", "--timeout", "nan"], "ValueError", "NaN"),
        (["https://example.com", "--auth", "bad:user", "pass"], "ValueError", ":"),
        (["invalid://example.org"], "UnsupportedProtocol", "invalid://"),
    ],
)
def test_pr36i_cli_main_formats_invalid_url_and_value_errors_cleanly(
    args: list[str],
    expected_error_type: str,
    expected_substring: str,
) -> None:
    runner = click.testing.CliRunner()
    result = runner.invoke(httpx.main, args)

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert result.exception.code == 1
    assert f"{expected_error_type}:" in result.output
    assert expected_substring in result.output
    assert "Traceback (most recent call last)" not in result.output


def test_pr36i_trace_guards_missing_server_addr_ssl_object_and_cipher(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Missing / non-tuple / short server_addr must not crash.
    for bad_addr in (None, "/tmp/unix.sock", ("only-host",)):
        httpx._main.trace(
            "connection.connect_tcp.complete",
            {"return_value": _FakeStream({"server_addr": bad_addr})},
            verbose=True,
        )
    assert capsys.readouterr().out == ""

    # Valid IPv4 and IPv6 server_addr tuples format cleanly.
    httpx._main.trace(
        "connection.connect_tcp.complete",
        {"return_value": _FakeStream({"server_addr": ("127.0.0.1", 8000)})},
        verbose=True,
    )
    httpx._main.trace(
        "connection.connect_tcp.complete",
        {"return_value": _FakeStream({"server_addr": ("::1", 8443, 0, 0)})},
        verbose=True,
    )
    tcp_out = capsys.readouterr().out
    assert "* Connected to '127.0.0.1' on port 8000" in tcp_out
    assert "* Connected to '::1' on port 8443" in tcp_out

    # Missing ssl_object must not crash.
    httpx._main.trace(
        "connection.start_tls.complete",
        {"return_value": _FakeStream({"ssl_object": None})},
        verbose=True,
    )
    assert capsys.readouterr().out == ""

    # ssl_object with cipher() returning None and no server cert must not crash.
    httpx._main.trace(
        "connection.start_tls.complete",
        {
            "return_value": _FakeStream(
                {
                    "ssl_object": _FakeSSLObject(
                        version="TLSv1.3", cipher=None, alpn="h2", cert={}
                    )
                }
            )
        },
        verbose=True,
    )
    no_cipher_out = capsys.readouterr().out
    assert "* SSL established using 'TLSv1.3' / None" in no_cipher_out
    assert "* Selected ALPN protocol: 'h2'" in no_cipher_out
    assert "Server certificate" not in no_cipher_out

    # Normal ssl_object with cipher and server cert formats unchanged.
    httpx._main.trace(
        "connection.start_tls.complete",
        {
            "return_value": _FakeStream(
                {
                    "ssl_object": _FakeSSLObject(
                        version="TLSv1.3",
                        cipher=("TLS_AES_256_GCM_SHA384", "TLSv1.3", 256),
                        alpn="h2",
                        cert={"subject": ((("commonName", "example.com"),),)},
                    )
                }
            )
        },
        verbose=True,
    )
    tls_out = capsys.readouterr().out
    assert "* SSL established using 'TLSv1.3' / 'TLS_AES_256_GCM_SHA384'" in tls_out
    assert "* Selected ALPN protocol: 'h2'" in tls_out
    assert "* Server certificate:" in tls_out
    assert "commonName: 'example.com'" in tls_out
