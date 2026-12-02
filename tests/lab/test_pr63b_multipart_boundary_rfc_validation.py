from __future__ import annotations

import pytest

import httpx
from httpx._multipart import MultipartStream

HTTP_DELIMITERS = tuple(bytes([b]) for b in b'(),/:;<=>?@[\\]{}"')


@pytest.mark.parametrize("length", [71, 80, 256])
def test_pr63b_rejects_boundary_exceeding_rfc2046_70_bytes(length: int) -> None:
    overlong = b"a" * length
    with pytest.raises(ValueError, match="Invalid multipart boundary"):
        MultipartStream(data={"a": "1"}, files={}, boundary=overlong)

    overlong_str = overlong.decode("ascii")
    with pytest.raises(ValueError, match="Invalid multipart boundary"):
        httpx.Request(
            "POST",
            "https://example.com/upload",
            data={"a": "1"},
            files={"f": ("a.txt", b"hi")},
            headers={"Content-Type": f"multipart/form-data; boundary={overlong_str}"},
        )


@pytest.mark.parametrize("delim", HTTP_DELIMITERS)
def test_pr63b_rejects_http_delimiter_in_explicit_boundary(delim: bytes) -> None:
    bad_boundary = b"abc" + delim + b"def"
    with pytest.raises(ValueError, match="Invalid multipart boundary"):
        MultipartStream(data={"a": "1"}, files={}, boundary=bad_boundary)


@pytest.mark.parametrize(
    "bad_ct",
    [
        "multipart/form-data; boundary=abc@def",
        "multipart/form-data; boundary=abc=def",
        "multipart/form-data; boundary=abc/def",
        "multipart/form-data; boundary=abc:def",
        "multipart/form-data; boundary=abc?def",
        "multipart/form-data; boundary=abc(def)",
        "multipart/form-data; boundary=abc,def",
        "multipart/form-data; boundary=abc<def>",
        "multipart/form-data; boundary=abc[def]",
        "multipart/form-data; boundary=abc{def}",
        'multipart/form-data; boundary="abc@def"',
        'multipart/form-data; boundary="abc=def"',
    ],
)
def test_pr63b_rejects_non_tchar_boundary_in_content_type_header(bad_ct: str) -> None:
    with pytest.raises(ValueError, match="Invalid multipart boundary"):
        httpx.Request(
            "POST",
            "https://example.com/upload",
            files={"f": ("a.txt", b"hi")},
            headers={"Content-Type": bad_ct},
        )


@pytest.mark.anyio
async def test_pr63b_accepts_70_byte_and_valid_tchar_boundaries_sync_async() -> None:
    boundary_70 = b"b" * 70
    stream_70 = MultipartStream(data={"k": "v"}, files={}, boundary=boundary_70)
    assert (
        stream_70.get_headers()["Content-Type"]
        == f"multipart/form-data; boundary={boundary_70.decode('ascii')}"
    )

    tchar_sample = b"!#$%&'*+-.^_`|~09AZaz"
    assert len(tchar_sample) <= 70
    stream_tchar = MultipartStream(data={"k": "v"}, files={}, boundary=tchar_sample)
    assert (
        stream_tchar.get_headers()["Content-Type"]
        == f"multipart/form-data; boundary={tchar_sample.decode('ascii')}"
    )

    seen_cts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_cts.append(request.headers["Content-Type"])
        return httpx.Response(200)

    good_ct = f"multipart/form-data; boundary={boundary_70.decode('ascii')}"
    bad_ct = f"multipart/form-data; boundary={'b' * 71}"

    with httpx.Client(transport=httpx.MockTransport(handler)) as sync_client:
        resp_sync = sync_client.post(
            "https://example.com/upload",
            files={"f": ("a.txt", b"ok")},
            headers={"Content-Type": good_ct},
        )
        assert resp_sync.status_code == 200
        with pytest.raises(ValueError, match="Invalid multipart boundary"):
            sync_client.post(
                "https://example.com/upload",
                files={"f": ("a.txt", b"ok")},
                headers={"Content-Type": bad_ct},
            )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler)
    ) as async_client:
        resp_async = await async_client.post(
            "https://example.com/upload",
            files={"f": ("a.txt", b"ok")},
            headers={"Content-Type": good_ct},
        )
        assert resp_async.status_code == 200
        with pytest.raises(ValueError, match="Invalid multipart boundary"):
            await async_client.post(
                "https://example.com/upload",
                files={"f": ("a.txt", b"ok")},
                headers={"Content-Type": bad_ct},
            )

    assert seen_cts == [good_ct, good_ct]
