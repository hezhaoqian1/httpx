from __future__ import annotations

import http
import typing
from types import MappingProxyType

import pytest

import httpx


def test_pr54c_extensions_and_history_reject_invalid_containers() -> None:
    bad_extensions: list[typing.Any] = [
        ["ab"],
        "timeout",
        ["timeout", "ab"],
        b"ab",
        bytearray(b"ab"),
        123,
        0,
        False,
        set(),
    ]
    with httpx.Client(trust_env=False) as client:
        for bad in bad_extensions:
            with pytest.raises(TypeError, match="Invalid type for 'extensions'"):
                httpx.Request("GET", "https://example.com", extensions=bad)
            with pytest.raises(TypeError, match="Invalid type for 'extensions'"):
                httpx.Response(200, extensions=bad)
            with pytest.raises(TypeError, match="Invalid type for 'extensions'"):
                client.build_request("GET", "https://example.com", extensions=bad)

        # Valid None, dict, and Mapping extensions still work cleanly
        req_map = httpx.Request(
            "GET", "https://example.com", extensions=MappingProxyType({"k": "v"})
        )
        assert req_map.extensions == {"k": "v"}

        resp_map = httpx.Response(200, extensions=MappingProxyType({"k": "v"}))
        assert resp_map.extensions == {"k": "v"}

        built_no_timeout = client.build_request(
            "GET", "https://example.com", extensions=MappingProxyType({"k": "v"})
        )
        assert built_no_timeout.extensions["k"] == "v"
        assert "timeout" in built_no_timeout.extensions

        built_with_timeout = client.build_request(
            "GET",
            "https://example.com",
            extensions=MappingProxyType({"timeout": {"read": 1.0}}),
        )
        assert built_with_timeout.extensions == {"timeout": {"read": 1.0}}

    # Response.history rejects string/bytes/mapping/non-iterable containers
    bad_history: list[typing.Any] = [
        "abc",
        b"abc",
        bytearray(b"abc"),
        memoryview(b"abc"),
        {"a": 1},
        123,
        0,
        False,
        object(),
    ]
    for bad in bad_history:
        with pytest.raises(TypeError, match="Invalid type for 'history'"):
            httpx.Response(200, history=bad)

    prev = httpx.Response(302)
    assert httpx.Response(200, history=[prev]).history == [prev]
    assert httpx.Response(200, history=typing.cast(typing.Any, (prev,))).history == [
        prev
    ]
    assert httpx.Response(200, history=None).history == []


def test_pr54c_request_method_and_response_status_code_validation() -> None:
    bad_methods: list[typing.Any] = [123, b"POST", bytearray(b"GET"), None, ["GET"]]
    for bad in bad_methods:
        with pytest.raises(TypeError, match="Invalid type for 'method'"):
            httpx.Request(bad, "https://example.com")

    assert httpx.Request("post", "https://example.com").method == "POST"

    bad_status_codes: list[typing.Any] = ["200", None, True, False, 200.0, b"200"]
    for bad in bad_status_codes:
        with pytest.raises(TypeError, match="Invalid type for 'status_code'"):
            httpx.Response(bad)

    # int, httpx.codes, and http.HTTPStatus (IntEnum subclasses) work cleanly
    assert httpx.Response(200).status_code == 200
    assert httpx.Response(httpx.codes.OK).status_code == 200
    assert httpx.Response(http.HTTPStatus.CREATED).status_code == 201


def test_pr54c_default_encoding_and_response_encoding_setter_validation() -> None:
    bad_default_encodings: list[typing.Any] = [123, None, b"utf-8", [], {}]
    for bad in bad_default_encodings:
        with pytest.raises(TypeError, match="Invalid type for 'default_encoding'"):
            httpx.Response(200, content=b"hi", default_encoding=bad)
        with pytest.raises(TypeError, match="Invalid type for 'default_encoding'"):
            httpx.Client(default_encoding=bad, trust_env=False)
        with pytest.raises(TypeError, match="Invalid type for 'default_encoding'"):
            httpx.AsyncClient(default_encoding=bad, trust_env=False)

    # Valid str and callable default_encoding still work cleanly
    class _StrSub(str):
        pass

    assert httpx.Response(
        200, content=b"hi", default_encoding=_StrSub("utf-8")
    ).text == ("hi")
    resp_cb = httpx.Response(200, content=b"hi", default_encoding=lambda b: "utf-8")
    assert resp_cb.text == "hi"
    with httpx.Client(default_encoding=lambda b: "utf-8", trust_env=False) as c:
        assert callable(c._default_encoding)

    # Response.encoding setter validates str eagerly
    bad_encodings: list[typing.Any] = [123, None, b"utf-8", []]
    for bad in bad_encodings:
        r = httpx.Response(200, content=b"hi")
        with pytest.raises(TypeError, match="Invalid type for 'encoding'"):
            r.encoding = bad

    r_ok = httpx.Response(200, content=b"caf\xe9")
    r_ok.encoding = "latin-1"
    assert r_ok.text == "café"
    with pytest.raises(ValueError, match="Setting encoding after `text`"):
        r_ok.encoding = "utf-8"
