from __future__ import annotations

import pytest

import httpx
from httpx._multipart import get_multipart_boundary_from_content_type


def _unreachable_handler(_request: httpx.Request) -> httpx.Response:
    raise AssertionError("transport should not be invoked")  # pragma: no cover


def _echo_handler(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200,
        headers={"X-Req-Content-Type": request.headers["Content-Type"]},
        content=request.content,
    )


@pytest.mark.parametrize(
    "header,expected",
    [
        (b'multipart/form-data; boundary="abc"   ; charset=utf-8', b"abc"),
        (b'multipart/form-data; boundary="abc"\t ; foo=bar', b"abc"),
        (b'multipart/form-data; boundary=same; boundary="same"', b"same"),
        (b'multipart/form-data; boundary=""; boundary=', None),
        (b'multipart/form-data; boundary="abc"; x="1; boundary=ignored"', b"abc"),
        (b'multipart/form-data; boundary="abc"; x="unclosed; boundary=ignored', b"abc"),
    ],
    ids=[
        "quoted-trailing-spaces",
        "quoted-trailing-tab",
        "identical-duplicate-boundary",
        "identical-empty-duplicate",
        "boundary-inside-other-quoted-param",
        "boundary-inside-unclosed-other-param",
    ],
)
def test_pr19b_multipart_boundary_valid_edge_cases(
    header: bytes, expected: bytes | None
) -> None:
    assert get_multipart_boundary_from_content_type(header) == expected


@pytest.mark.parametrize(
    "header,expected_raw",
    [
        (b'multipart/form-data; boundary="abc"junk', b'"abc"junk'),
        (b'multipart/form-data; boundary="abc"junk; charset=utf-8', b'"abc"junk'),
        (
            b'multipart/form-data; boundary="abc"\r\nX-Injected: 1',
            b'"abc"\r\nX-Injected: 1',
        ),
        (b'multipart/form-data; boundary="abc"\x00', b'"abc"\x00'),
        (b'multipart/form-data; boundary="abc""def"', b'"abc""def"'),
        (b'multipart/form-data; boundary=""junk', b'""junk'),
        (b'multipart/form-data; boundary="abc\\', b'"abc\\'),
        (b"multipart/form-data; boundary=first; boundary=second", b""),
        (b'multipart/form-data; boundary="first"; boundary="second"', b""),
        (b"multipart/form-data; boundary=; boundary=second", b""),
        (b"multipart/form-data; boundary=first; boundary=", b""),
    ],
    ids=[
        "quoted-trailing-junk",
        "quoted-trailing-junk-before-semi",
        "quoted-trailing-crlf",
        "quoted-trailing-nul",
        "adjacent-quoted-strings",
        "empty-quoted-trailing-junk",
        "unclosed-trailing-backslash",
        "conflicting-duplicate-unquoted",
        "conflicting-duplicate-quoted",
        "conflicting-empty-then-value",
        "conflicting-value-then-empty",
    ],
)
def test_pr19b_get_multipart_boundary_preserves_malformed_or_conflicting(
    header: bytes, expected_raw: bytes
) -> None:
    assert get_multipart_boundary_from_content_type(header) == expected_raw


@pytest.mark.anyio
@pytest.mark.parametrize(
    "bad_ct_header",
    [
        'multipart/form-data; boundary="abc"junk',
        'multipart/form-data; boundary="abc"\r\nX-Injected: 1',
        'multipart/form-data; boundary="abc"\x00',
        'multipart/form-data; boundary="abc""def"',
        'multipart/form-data; boundary=""junk',
        'multipart/form-data; boundary="abc\\',
        "multipart/form-data; boundary=first; boundary=second",
        "multipart/form-data; boundary=; boundary=second",
        "multipart/form-data; boundary=first; boundary=",
    ],
    ids=[
        "quoted-trailing-junk",
        "quoted-trailing-crlf",
        "quoted-trailing-nul",
        "adjacent-quoted-strings",
        "empty-quoted-trailing-junk",
        "unclosed-trailing-backslash",
        "conflicting-duplicate",
        "conflicting-empty-then-value",
        "conflicting-value-then-empty",
    ],
)
async def test_pr19b_request_rejects_malformed_quoted_or_conflicting_boundaries(
    bad_ct_header: str,
) -> None:
    with pytest.raises(ValueError, match="Invalid multipart boundary"):
        httpx.Request(
            "POST",
            "https://upload.test/part",
            headers={"Content-Type": bad_ct_header},
            files={"f": ("a.txt", b"payload")},
        )

    with httpx.Client(transport=httpx.MockTransport(_unreachable_handler)) as sc:
        with pytest.raises(ValueError, match="Invalid multipart boundary"):
            sc.post(
                "https://upload.test/part",
                headers={"Content-Type": bad_ct_header},
                files={"f": ("a.txt", b"payload")},
            )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_unreachable_handler)
    ) as ac:
        with pytest.raises(ValueError, match="Invalid multipart boundary"):
            await ac.post(
                "https://upload.test/part",
                headers={"Content-Type": bad_ct_header},
                files={"f": ("a.txt", b"payload")},
            )


@pytest.mark.anyio
async def test_pr19b_sync_async_parity_quoted_ows_and_identical_duplicate() -> None:
    for header in (
        'multipart/form-data; boundary="valid-b1"   ; charset=utf-8',
        'multipart/form-data; boundary=valid-b1; boundary="valid-b1"',
    ):
        with httpx.Client(transport=httpx.MockTransport(_echo_handler)) as sc:
            sr = sc.post(
                "https://upload.test/ok",
                headers={"Content-Type": header},
                files={"f": ("a.txt", b"hello")},
            )
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_echo_handler)
        ) as ac:
            ar = await ac.post(
                "https://upload.test/ok",
                headers={"Content-Type": header},
                files={"f": ("a.txt", b"hello")},
            )
        assert sr.content == ar.content
        assert sr.content.startswith(b"--valid-b1\r\n")
        assert sr.content.endswith(b"--valid-b1--\r\n")
