from __future__ import annotations

import typing

import pytest

import httpx


class _StrSub(str):
    pass


def _make_app(
    status: typing.Any,
) -> typing.Callable[
    [dict[str, typing.Any], typing.Callable[..., typing.Any]], list[bytes]
]:
    def app(
        environ: dict[str, typing.Any],
        start_response: typing.Callable[..., typing.Any],
    ) -> list[bytes]:
        start_response(status, [("Content-Type", "text/plain")])
        return [b"ok"]

    return app


@pytest.mark.parametrize(
    "bad_status",
    [
        "200 OK\r\nX-Injected: 1",
        "200 OK\nBad",
        "200 OK\rBad",
        "200 OK\n",
        "200 OK\r",
        "200 OK\x00",
        "200 OK\x01",
        "200 OK\x0b",
        "200 OK\x0c",
        "200 OK\x1f",
        "200 OK\x7f",
        " 200 OK",
        "\t200 OK",
        "\n200 OK",
        "200\tOK",
        "200OK",
        "200 \u2603",
        "200 \u0100",
        "099 Too Low",
        "000 Zero",
        "20 Short",
        "2000 Long",
        "",
        "   ",
        "\u0662\u0660\u0660 OK",
    ],
)
def test_wsgi_status_rejects_crlf_ctls_non_latin1_and_bad_whitespace(
    bad_status: str,
) -> None:
    transport = httpx.WSGITransport(app=_make_app(bad_status))
    with httpx.Client(transport=transport) as client:
        with pytest.raises(ValueError, match="Invalid WSGI status line"):
            client.get("http://test/")


@pytest.mark.parametrize(
    "bad_status",
    [
        "200 OK\r\nX-Injected: 1",
        "200 OK\x00",
        " 200 OK",
        "200 \u2603",
    ],
)
def test_wsgi_status_invalid_returns_500_when_raise_app_exceptions_false(
    bad_status: str,
) -> None:
    transport = httpx.WSGITransport(
        app=_make_app(bad_status), raise_app_exceptions=False
    )
    with httpx.Client(transport=transport) as client:
        response = client.get("http://test/")
    assert response.status_code == 500


@pytest.mark.parametrize("bad_non_str", [200, b"200 OK", None])
def test_wsgi_status_non_str_still_raises_runtime_error(
    bad_non_str: typing.Any,
) -> None:
    transport = httpx.WSGITransport(app=_make_app(bad_non_str))
    with httpx.Client(transport=transport) as client:
        with pytest.raises(RuntimeError, match="non-str 'status'"):
            client.get("http://test/")


@pytest.mark.parametrize(
    ("valid_status", "expected_code"),
    [
        ("200 OK", 200),
        ("200", 200),
        ("200 ", 200),
        ("100 Continue", 100),
        ("404 Not Found", 404),
        ("999 Custom", 999),
        ("200 OK\twith tab", 200),
        ("200 Caf\xe9", 200),
        (_StrSub("201 Created"), 201),
    ],
)
def test_wsgi_status_accepts_valid_rfc9112_and_bare_codes(
    valid_status: str, expected_code: int
) -> None:
    transport = httpx.WSGITransport(app=_make_app(valid_status))
    with httpx.Client(transport=transport) as client:
        response = client.get("http://test/")
    assert response.status_code == expected_code
    assert response.content == b"ok"
