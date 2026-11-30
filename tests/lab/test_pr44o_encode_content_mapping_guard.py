from __future__ import annotations

import collections
import collections.abc
import types
import typing

import pytest

import httpx
from httpx._content import encode_content


class _CustomMapping(collections.abc.Mapping[str, str]):
    def __init__(self, data: dict[str, str]) -> None:
        self._data = data

    def __getitem__(self, key: str) -> str:
        return self._data[key]

    def __iter__(self) -> typing.Iterator[str]:
        return iter(self._data)

    def __len__(self) -> int:
        return len(self._data)


def _mapping_instances() -> list[collections.abc.Mapping[str, str]]:
    return [
        {"a": "1"},
        types.MappingProxyType({"a": "1"}),
        collections.UserDict({"a": "1"}),
        _CustomMapping({"a": "1"}),
    ]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "mapping",
    _mapping_instances(),
    ids=["dict", "mapping-proxy", "user-dict", "custom-mapping"],
)
async def test_pr44o_encode_content_rejects_arbitrary_mappings_upfront(
    mapping: collections.abc.Mapping[str, str],
) -> None:
    content_any: typing.Any = mapping
    with pytest.raises(TypeError, match="Unexpected type for 'content'"):
        encode_content(content_any)

    with pytest.raises(TypeError, match="Unexpected type for 'content'"):
        httpx.Request("POST", "https://example.test/", content=content_any)

    with pytest.raises(TypeError, match="Unexpected type for 'content'"):
        httpx.Response(200, content=content_any)

    transport = httpx.MockTransport(lambda _req: httpx.Response(200))
    with httpx.Client(transport=transport, trust_env=False) as client:
        with pytest.raises(TypeError, match="Unexpected type for 'content'"):
            client.post("https://example.test/", content=content_any)

    async with httpx.AsyncClient(transport=transport, trust_env=False) as aclient:
        with pytest.raises(TypeError, match="Unexpected type for 'content'"):
            await aclient.post("https://example.test/", content=content_any)


def test_pr44o_mappings_still_work_with_data_and_json() -> None:
    for mapping in _mapping_instances():
        req = httpx.Request("POST", "https://example.test/", data=mapping)
        assert req.headers["content-type"] == "application/x-www-form-urlencoded"
        assert req.content == b"a=1"
        assert len(mapping) == 1

    req_json = httpx.Request("POST", "https://example.test/", json={"a": "1"})
    assert req_json.headers["content-type"] == "application/json"
    assert req_json.content == b'{"a":"1"}'

    # Genuine bytes iterables continue working via IteratorByteStream.
    req_iter = httpx.Request("POST", "https://example.test/", content=[b"hi", b"!"])
    assert req_iter.headers.get("Transfer-Encoding") == "chunked"
    assert req_iter.read() == b"hi!"
