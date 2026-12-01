from __future__ import annotations

import typing

import pytest

import httpx


def test_pr53a_headers_rejects_string_bytes_and_mapping_item_unpacking() -> None:
    bad_containers: list[typing.Any] = [
        "ab",
        b"ab",
        bytearray(b"ab"),
        memoryview(b"ab"),
        123,
    ]
    for bad in bad_containers:
        with pytest.raises(TypeError, match="Invalid type for 'headers'"):
            httpx.Headers(bad)

    bad_items: list[typing.Any] = [
        ["ab"],
        [b"ab"],
        [bytearray(b"ab")],
        [memoryview(b"ab")],
        [{"a": "1", "b": "2"}],
        [123],
        ("ab",),
        ({"a": "1", "b": "2"},),
    ]
    for bad in bad_items:
        with pytest.raises(TypeError, match="Invalid header item"):
            httpx.Headers(bad)

    for bad_len in (
        [("only-one",)],
        [("a", "b", "c")],
        (("a", "b", "c"),),
    ):
        with pytest.raises(ValueError, match="Expected a 2-tuple"):
            httpx.Headers(bad_len)  # type: ignore[arg-type]

    # Valid iterable of 2-element list/tuple pairs still works
    h_lists = httpx.Headers([["X-A", "1"], ["X-B", "2"]])  # type: ignore[arg-type]
    assert h_lists.multi_items() == [("x-a", "1"), ("x-b", "2")]

    h_gen = httpx.Headers((pair for pair in [("X-A", "1"), ["X-B", "2"]]))  # type: ignore[arg-type]
    assert h_gen.multi_items() == [("x-a", "1"), ("x-b", "2")]

    # update() and Proxy(headers=...) reject bad items, str/bytes, and non-iterables
    h = httpx.Headers({"X-Init": "1"})
    bad_updates: list[typing.Any] = [
        "",
        b"",
        "ab",
        0,
        False,
        0.0,
        123,
        ["ab"],
        [{"a": "1", "b": "2"}],
    ]
    for bad_upd in bad_updates:
        with pytest.raises(TypeError):
            h.update(bad_upd)
    assert dict(h) == {"x-init": "1"}

    with pytest.raises(TypeError, match="Invalid header item"):
        httpx.Proxy("http://proxy.internal:8080", headers=["ab"])  # type: ignore[arg-type]


def test_pr53a_headers_non_str_bytes_keys_raise_typeerror() -> None:
    for bad in (
        {123: "abc"},
        [(123, "abc")],
        ((123, "abc"),),
    ):
        with pytest.raises(TypeError, match="Header key must be str or bytes"):
            httpx.Headers(bad)  # type: ignore[arg-type]

    with pytest.raises(TypeError, match="Header key must be str or bytes"):
        httpx.Headers({123: "abc"}, encoding="utf-8")  # type: ignore[arg-type]


def test_pr53a_headers_eq_rejects_invalid_shapes_and_non_str_keys() -> None:
    h = httpx.Headers({"a": "b"})
    assert (h == ["ab"]) is False
    assert (h == [{"a": "1", "b": "2"}]) is False
    assert (h == [b"ab"]) is False
    assert (h == {123: "b"}) is False
    assert (h == bytearray(b"ab")) is False
    assert (h == memoryview(b"ab")) is False
    assert (h == 123) is False


def test_pr53a_headers_mutable_mapping_non_str_key_contract() -> None:
    h = httpx.Headers({"X-Test": "1"})
    bad_keys: list[typing.Any] = [123, b"x-test", None]
    for bad_key in bad_keys:
        assert (bad_key in h) is False
        assert h.get(bad_key) is None
        assert h.get(bad_key, "fallback") == "fallback"
        assert h.get_list(bad_key) == []
        assert h.pop(bad_key, "missing") == "missing"
        with pytest.raises(KeyError):
            _ = h[bad_key]
        with pytest.raises(KeyError):
            del h[bad_key]
        with pytest.raises(TypeError, match="Header key must be str"):
            h[bad_key] = "val"
        with pytest.raises(TypeError, match="Header key must be str"):
            h.setdefault(bad_key, "val")

    bad_vals: list[typing.Any] = [123, b"val", None]
    for bad_val in bad_vals:
        with pytest.raises(TypeError, match="Header value must be str"):
            h["X-Bad"] = bad_val
        with pytest.raises(TypeError, match="Header value must be str"):
            h.setdefault("X-Bad", bad_val)
