from __future__ import annotations

import typing

import pytest

import httpx
from httpx._models import _is_known_encoding


@pytest.mark.parametrize(
    "bad_detected",
    [
        123,
        b"utf-8",
        ["utf-8"],
        {"encoding": "utf-8"},
        object(),
        "",
        None,
        "nonexistent-codec-xyz",
        "hex",
        "utf-8\x00",
    ],
    ids=[
        "int",
        "bytes",
        "unhashable-list",
        "unhashable-dict",
        "object",
        "empty-str",
        "none",
        "unknown-codec",
        "non-text-codec",
        "nul-byte-codec",
    ],
)
def test_pr60c_callable_default_encoding_non_str_or_invalid_falls_back_to_utf8(
    bad_detected: object,
) -> None:
    detector = typing.cast(typing.Callable[[bytes], str], lambda _b: bad_detected)
    resp = httpx.Response(200, content=b"hello", default_encoding=detector)
    assert resp.encoding == "utf-8"
    assert resp.text == "hello"


def test_pr60c_callable_default_encoding_valid_str_still_used() -> None:
    resp_fast = httpx.Response(
        200, content=b"hello", default_encoding=lambda _b: "latin-1"
    )
    assert resp_fast.encoding == "latin-1"
    assert resp_fast.text == "hello"

    resp_cp1252 = httpx.Response(
        200, content="café".encode("cp1252"), default_encoding=lambda _b: "cp1252"
    )
    assert resp_cp1252.encoding == "cp1252"
    assert resp_cp1252.text == "café"


def test_pr60c_is_known_encoding_rejects_non_str_without_type_error() -> None:
    assert _is_known_encoding(123) is False
    assert _is_known_encoding(b"utf-8") is False
    assert _is_known_encoding(["utf-8"]) is False
    assert _is_known_encoding("cp1252") is True


@pytest.mark.anyio
async def test_pr60c_sync_and_async_client_default_encoding_non_str_parity() -> None:
    detector = typing.cast(typing.Callable[[bytes], str], lambda _b: ["utf-8"])
    transport = httpx.MockTransport(lambda _r: httpx.Response(200, content=b"ok"))

    with httpx.Client(transport=transport, default_encoding=detector) as sc:
        sr = sc.get("https://example.com/")
        assert sr.encoding == "utf-8"
        assert sr.text == "ok"

    async with httpx.AsyncClient(transport=transport, default_encoding=detector) as ac:
        ar = await ac.get("https://example.com/")
        assert ar.encoding == "utf-8"
        assert ar.text == "ok"
