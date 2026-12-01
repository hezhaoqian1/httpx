from __future__ import annotations

import typing
from types import MappingProxyType

import pytest

import httpx


def test_pr53c_queryparams_rejects_bad_items_truncation_and_invalid_containers() -> (
    None
):
    bad_items: list[typing.Any] = [
        ["abc"],
        ["ab"],
        [b"ab"],
        [bytearray(b"ab")],
        [memoryview(b"ab")],
        [{"a": "1", "b": "2"}],
        [123],
        ("abc",),
        (b"ab",),
    ]
    for bad in bad_items:
        with pytest.raises(TypeError, match="Invalid query param item"):
            httpx.QueryParams(bad)

    bad_lengths: list[typing.Any] = [
        [("a", "1", "extra")],
        [("only-one",)],
        (("a", "1", "extra"),),
    ]
    for bad in bad_lengths:
        with pytest.raises(ValueError, match="Expected a 2-tuple"):
            httpx.QueryParams(bad)

    bad_containers: list[typing.Any] = [
        123,
        0,
        False,
        0.0,
        bytearray(b"a=1"),
        bytearray(b""),
        memoryview(b"a=1"),
        memoryview(b""),
        set(),
        object(),
    ]
    with (
        httpx.Client(base_url="https://example.com/v1/", trust_env=False) as c_empty,
        httpx.Client(
            base_url="https://example.com/v1/",
            params={"base": "1"},
            trust_env=False,
        ) as c_with,
    ):
        for bad in bad_containers:
            with pytest.raises(TypeError, match="Invalid type for 'params'"):
                httpx.QueryParams(bad)
            with pytest.raises(TypeError, match="Invalid type for 'params'"):
                httpx.URL("https://example.com", params=bad)
            with pytest.raises(TypeError, match="Invalid type for 'params'"):
                httpx.URL("https://example.com").copy_with(params=bad)
            with pytest.raises(TypeError, match="Invalid type for 'params'"):
                httpx.Request("GET", "https://example.com", params=bad)
            with pytest.raises(TypeError, match="Invalid type for 'params'"):
                c_empty.build_request("GET", "/items", params=bad)
            with pytest.raises(TypeError, match="Invalid type for 'params'"):
                c_empty.build_request("GET", "https://example.com/items", params=bad)
            with pytest.raises(TypeError, match="Invalid type for 'params'"):
                c_with.build_request("GET", "/items", params=bad)
            with pytest.raises(TypeError, match="Invalid type for 'params'"):
                c_with.build_request("GET", "https://example.com/items", params=bad)

        # Valid empty containers still succeed cleanly across URL and Client paths
        valid_empty: list[typing.Any] = [
            None,
            {},
            [],
            (),
            "",
            b"",
            httpx.QueryParams(),
            MappingProxyType({}),
        ]
        for empty in valid_empty:
            assert str(httpx.URL("https://example.com?a=1", params=empty)) == (
                "https://example.com"
            )
            assert str(
                httpx.URL("https://example.com?a=1").copy_with(params=empty)
            ) == ("https://example.com")
            assert str(c_empty.build_request("GET", "/items", params=empty).url) == (
                "https://example.com/v1/items"
            )
            assert str(c_with.build_request("GET", "/items", params=empty).url) == (
                "https://example.com/v1/items?base=1"
            )
        # Non-empty exact QueryParams passed through URL.__init__
        assert str(
            httpx.URL("https://example.com", params=httpx.QueryParams({"a": "1"}))
        ) == ("https://example.com?a=1")
        assert str(
            httpx.URL("https://example.com", params=httpx.QueryParams(), path="/p")
        ) == ("https://example.com/p")

    # Valid list/tuple of 2-element iterables and custom Mapping still work
    valid_list: typing.Any = [["a", "1"], ("b", 2), ["a", True]]
    qp = httpx.QueryParams(valid_list)
    assert qp.multi_items() == [("a", "1"), ("a", "true"), ("b", "2")]
    qp_mapping = httpx.QueryParams(MappingProxyType({"m": "1"}))
    assert qp_mapping.multi_items() == [("m", "1")]


def test_pr53c_url_and_queryparams_reject_lone_surrogates_with_invalid_url() -> None:
    surrogate_urls = [
        "https://example.com/\ud800",
        "https://example.com/?a=\ud800",
        "https://example.com/#\ud800",
        "https://\ud800:pass@example.com/",
        "https://user:\udfff@example.com/",
    ]
    for raw in surrogate_urls:
        with pytest.raises(httpx.InvalidURL):
            httpx.URL(raw)

    base = httpx.URL("https://example.com")
    assert (base == "https://example.com/\ud800") is False
    assert (base == "https://example.com/?a=\ud800") is False

    with pytest.raises(httpx.InvalidURL):
        base.copy_with(username="\ud800")
    with pytest.raises(httpx.InvalidURL):
        base.copy_with(password="\udfff")
    with pytest.raises(httpx.InvalidURL):
        base.copy_with(path="/\ud800")
    with pytest.raises(httpx.InvalidURL):
        base.copy_with(fragment="\ud800")
    with pytest.raises(httpx.InvalidURL):
        base.join("/\ud800")

    # QueryParams.__str__, copy_set_param, and Client.build_request fast/slow paths
    with pytest.raises(httpx.InvalidURL):
        str(httpx.QueryParams({"k": "\ud800"}))
    with pytest.raises(httpx.InvalidURL):
        str(httpx.QueryParams({"\ud800": "v"}))
    with pytest.raises(httpx.InvalidURL):
        base.copy_set_param("k", "\ud800")

    with httpx.Client(base_url="https://example.com/v1/", trust_env=False) as client:
        with pytest.raises(httpx.InvalidURL):
            client.build_request("GET", "/items", params={"a": "\ud800"})
        with pytest.raises(httpx.InvalidURL):
            client.build_request("GET", "/items", params={"\ud800": "v"})
        with pytest.raises(httpx.InvalidURL):
            client.build_request("GET", "https://example.com/p", params={"a": "\ud800"})
