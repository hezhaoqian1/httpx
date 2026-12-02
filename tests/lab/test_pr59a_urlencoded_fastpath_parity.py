from __future__ import annotations

import collections.abc
import typing
from urllib.parse import urlencode

import pytest

import httpx
from httpx._content import encode_urlencoded_data
from httpx._utils import primitive_value_to_str


def _reference_encode(data: typing.Mapping[typing.Any, typing.Any]) -> bytes:
    plain_data: list[tuple[typing.Any, str]] = []
    for key, value in data.items():
        if isinstance(value, (list, tuple)):
            plain_data.extend([(key, primitive_value_to_str(item)) for item in value])
        else:
            plain_data.append((key, primitive_value_to_str(value)))
    return urlencode(plain_data, doseq=True).encode("utf-8")


class _CustomMapping(collections.abc.Mapping[str, typing.Any]):
    def __init__(self, items: dict[str, typing.Any]) -> None:
        self._items = items

    def __getitem__(self, key: str) -> typing.Any:
        return self._items[key]

    def __iter__(self) -> typing.Iterator[str]:
        return iter(self._items)

    def __len__(self) -> int:
        return len(self._items)


class _CustomStr(str):
    def __str__(self) -> str:
        return f"custom:{super().__str__()}+1"


class _CustomInt(int):
    def __str__(self) -> str:
        return f"num+{int(self)}"


class _FalsyList(list[typing.Any]):
    def __bool__(self) -> bool:  # pragma: no cover
        return False


def test_pr59a_urlencoded_fastpath_matches_stdlib_across_all_types_and_bytes() -> None:
    # All 256 byte values as both keys and values (incl. trailing \n, +, ~, %, spaces).
    for cp in range(256):
        ch = chr(cp)
        payload = {f"k{ch}": f"v{ch}"}
        headers, stream = encode_urlencoded_data(payload)
        expected = _reference_encode(payload)
        assert stream._stream == expected
        assert headers == {
            "Content-Length": str(len(expected)),
            "Content-Type": "application/x-www-form-urlencoded",
        }

    custom_mapping = _CustomMapping({"m1": "a b", "m2": [1, True, None]})
    assert len(custom_mapping) == 2
    # Mixed scalar, sequence, subclass, non-str key, and custom Mapping cases.
    cases: list[typing.Mapping[typing.Any, typing.Any]] = [
        {},
        {"a": "plain_value-1.2~3", "b": "hello world\n", "c": "café/résumé"},
        {"int": -42, "zero": 0, "t": True, "f": False, "n": None},
        {"sci": 1e20, "neg0": -0.0, "nan": float("nan"), "inf": float("inf")},
        {"empty_list": [], "empty_tuple": ()},
        {
            "seq": [
                "safe",
                "a b+c\n",
                True,
                False,
                None,
                7,
                1e20,
                _CustomStr("x"),
                _CustomInt(3),
            ]
        },
        {"tup": ("one", "two")},
        {"falsy_list": _FalsyList(["keep", 1])},
        {"cstr": _CustomStr("val"), "cint": _CustomInt(9)},
        {b"raw\xff": "v", _CustomStr("k"): ["1", "2"], 123: True},
        {b"unused\xff": []},
        custom_mapping,
    ]
    for case in cases:
        headers, stream = encode_urlencoded_data(case)
        expected = _reference_encode(case)
        assert stream._stream == expected
        assert headers == {
            "Content-Length": str(len(expected)),
            "Content-Type": "application/x-www-form-urlencoded",
        }


def test_pr59a_lone_surrogate_preserves_unicode_encode_error() -> None:
    for bad in ({"k": "\ud800"}, {"\ud800": "v"}, {"k": ["\ud800"]}):
        with pytest.raises(UnicodeEncodeError):
            encode_urlencoded_data(bad)


@pytest.mark.anyio
async def test_pr59a_sync_async_post_data_parity() -> None:
    payload: dict[str, typing.Any] = {
        "user": "alice",
        "note": "hello world\n",
        "tags": ["a", "b+c", True, False, None, 42],
        "exp": 1e20,
        "flag": True,
    }
    expected = _reference_encode(payload)
    seen: list[tuple[bytes, str | None, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(
            (
                request.content,
                request.headers.get("Content-Length"),
                request.headers.get("Content-Type"),
            )
        )
        return httpx.Response(200, text="ok")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        resp = client.post("https://example.com/submit", data=payload)
        assert resp.status_code == 200

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler)
    ) as async_client:
        resp = await async_client.post("https://example.com/submit", data=payload)
        assert resp.status_code == 200

    assert seen == [
        (expected, str(len(expected)), "application/x-www-form-urlencoded"),
        (expected, str(len(expected)), "application/x-www-form-urlencoded"),
    ]
