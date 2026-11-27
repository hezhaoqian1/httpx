from __future__ import annotations

import io
import types
import typing

import pytest

import httpx
from httpx._multipart import MultipartStream, get_multipart_boundary_from_content_type


def _unreachable_handler(_request: httpx.Request) -> httpx.Response:
    raise AssertionError("transport should not be invoked")  # pragma: no cover


def _echo_handler(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200,
        headers={"X-Req-Content-Type": request.headers["Content-Type"]},
        content=request.content,
    )


# ---------------------------------------------------------------------------
# 1. MIME Part Header CRLF / NUL Injection & Boundary Smuggling
# ---------------------------------------------------------------------------


HOSTILE_CONTENT_TYPES: list[tuple[str, str]] = [
    ("crlf-header-inject", "text/plain\r\nX-Injected: 1"),
    ("lf-header-inject", "text/plain\nX-Injected: 1"),
    ("cr-header-inject", "text/plain\rX-Injected: 1"),
    ("nul-byte", "text/plain\x00"),
    ("vtab-control", "text/plain\x0b"),
    ("ff-control", "text/plain\x0c"),
    ("del-control", "text/plain\x7f"),
    ("soh-control", "text/plain\x01"),
    (
        "boundary-smuggling",
        (
            "text/plain\r\n\r\n--B\r\n"
            'Content-Disposition: form-data; name="admin"\r\n\r\ntrue'
        ),
    ),
]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "bad_content_type",
    [ct for _, ct in HOSTILE_CONTENT_TYPES],
    ids=[cid for cid, _ in HOSTILE_CONTENT_TYPES],
)
async def test_pr3_multipart_rejects_crlf_and_nul_in_content_type(
    bad_content_type: str,
) -> None:
    files: dict[str, tuple[str, bytes, str]] = {
        "upload": ("note.txt", b"hello", bad_content_type)
    }

    with httpx.Client(transport=httpx.MockTransport(_unreachable_handler)) as sc:
        with pytest.raises(ValueError):
            sc.post("https://upload.test/part", files=files)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_unreachable_handler)
    ) as ac:
        with pytest.raises(ValueError):
            await ac.post("https://upload.test/part", files=files)


HOSTILE_PART_HEADERS: list[tuple[str, dict[str, str]]] = [
    ("crlf-in-value", {"X-Meta": "ok\r\nX-Injected: 1"}),
    ("lf-in-value", {"X-Meta": "ok\nX-Injected: 1"}),
    ("cr-in-value", {"X-Meta": "ok\rX-Injected: 1"}),
    ("nul-in-value", {"X-Meta": "ok\x00bad"}),
    ("vtab-in-value", {"X-Meta": "ok\x0bval"}),
    ("ff-in-value", {"X-Meta": "ok\x0cval"}),
    ("del-in-value", {"X-Meta": "ok\x7fval"}),
    ("soh-in-value", {"X-Meta": "ok\x01val"}),
    ("crlf-in-name", {"X-Meta\r\nX-Injected": "1"}),
    ("lf-in-name", {"X-Meta\nBad": "1"}),
    ("cr-in-name", {"X-Meta\rBad": "1"}),
    ("nul-in-name", {"X-Meta\x00Bad": "1"}),
    ("non-ascii-name", {"X-Üser": "1"}),
    ("unicode-ls-in-name", {"X-Bad\u2028Line": "1"}),
    ("unicode-nel-in-name", {"X-Bad\u0085Line": "1"}),
    ("semicolon-in-name", {"X-Foo;bar": "1"}),
    ("quote-in-name", {'X-"Foo"': "1"}),
    ("empty-header-name", {"": "val"}),
    ("colon-in-name", {"X-Evil: 1": "val"}),
]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "bad_headers",
    [hdrs for _, hdrs in HOSTILE_PART_HEADERS],
    ids=[cid for cid, _ in HOSTILE_PART_HEADERS],
)
async def test_pr3_multipart_rejects_hostile_part_headers(
    bad_headers: dict[str, str],
) -> None:
    files: dict[str, tuple[str, bytes, str, dict[str, str]]] = {
        "upload": ("note.txt", b"hello", "text/plain", bad_headers)
    }

    with httpx.Client(transport=httpx.MockTransport(_unreachable_handler)) as sc:
        with pytest.raises(ValueError):
            sc.post("https://upload.test/part", files=files)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_unreachable_handler)
    ) as ac:
        with pytest.raises(ValueError):
            await ac.post("https://upload.test/part", files=files)


# ---------------------------------------------------------------------------
# 2. Explicit Boundary Validation & Case-Insensitive Content-Type Parsing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_boundary",
    [
        b"abc\r\nX-Evil: 1",
        b"abc\n",
        b"abc\r",
        b"abc\x00",
        b"abc\x0bdef",
        b"abc\x7f",
        b"abc; injected=1",
        b"abc def",
        b'abc"def',
        b"abc\\def",
        b"caf\xc3\xa9",
        b"",
    ],
    ids=[
        "crlf",
        "lf",
        "cr",
        "nul",
        "vtab",
        "del",
        "semicolon",
        "space",
        "quote",
        "backslash",
        "non-ascii",
        "empty",
    ],
)
def test_pr3_multipart_stream_rejects_invalid_explicit_boundary(
    bad_boundary: bytes,
) -> None:
    with pytest.raises(ValueError):
        MultipartStream(
            data={"k": "v"},
            files={"f": ("a.txt", b"hi")},
            boundary=bad_boundary,
        )


def test_pr3_get_multipart_boundary_case_insensitive_and_empty() -> None:
    assert (
        get_multipart_boundary_from_content_type(b"Multipart/Form-Data; boundary=abc")
        == b"abc"
    )
    assert (
        get_multipart_boundary_from_content_type(b'MULTIPART/FORM-DATA; BOUNDARY="xyz"')
        == b"xyz"
    )
    assert (
        get_multipart_boundary_from_content_type(b"multipart/form-data; boundary=")
        is None
    )
    assert (
        get_multipart_boundary_from_content_type(b'multipart/form-data; boundary=""')
        is None
    )
    assert (
        get_multipart_boundary_from_content_type(
            b"multipart/form-data-extra; boundary=abc"
        )
        is None
    )
    assert get_multipart_boundary_from_content_type(b"multipart/form-data") is None
    assert get_multipart_boundary_from_content_type(b"application/json") is None
    assert get_multipart_boundary_from_content_type(None) is None


@pytest.mark.anyio
@pytest.mark.parametrize(
    "bad_ct_header",
    [
        "multipart/form-data; boundary=abc\r\nX: 1",
        "multipart/form-data; boundary=abc\nX: 1",
        "multipart/form-data; boundary=abc\x00x",
        "multipart/form-data; boundary=abc\x7f",
        'multipart/form-data; boundary="abc',
        'multipart/form-data; boundary="a;b"',
        'multipart/form-data; boundary="abc def"',
    ],
    ids=[
        "crlf-boundary",
        "lf-boundary",
        "nul-boundary",
        "del-boundary",
        "unclosed-quote",
        "quoted-semicolon",
        "quoted-space",
    ],
)
async def test_pr3_request_rejects_crlf_or_nul_boundary_in_content_type_header(
    bad_ct_header: str,
) -> None:
    with pytest.raises(ValueError):
        httpx.Request(
            "POST",
            "https://upload.test/boundary",
            headers={"Content-Type": bad_ct_header},
            files={"f": ("a.txt", b"hi")},
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_unreachable_handler)
    ) as ac:
        with pytest.raises(ValueError):
            await ac.post(
                "https://upload.test/boundary",
                headers={"Content-Type": bad_ct_header},
                files={"f": ("a.txt", b"hi")},
            )


# ---------------------------------------------------------------------------
# 3. Caller Headers Immutability & Exact Content-Type Precedence
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr3_multipart_caller_headers_not_mutated_and_mapping_proxy_ok() -> None:
    caller_headers = {"Expires": "0"}
    boundary_hdr = {"Content-Type": "multipart/form-data; boundary=immut-b1"}

    with httpx.Client(transport=httpx.MockTransport(_echo_handler)) as sc:
        sr = sc.post(
            "https://upload.test/immut",
            headers=boundary_hdr,
            files={"f": ("a.txt", b"hello", "text/plain", caller_headers)},
        )
    assert caller_headers == {"Expires": "0"}
    assert b"Expires: 0\r\nContent-Type: text/plain\r\n\r\nhello" in sr.content

    # Read-only MappingProxyType MUST succeed identically in Sync & Async
    readonly_headers: typing.Mapping[str, str] = types.MappingProxyType(
        {"Expires": "0"}
    )
    with httpx.Client(transport=httpx.MockTransport(_echo_handler)) as sc2:
        sr_ro = sc2.post(
            "https://upload.test/ro",
            headers=boundary_hdr,
            files={"f": ("a.txt", b"hello", "text/plain", readonly_headers)},
        )
    async with httpx.AsyncClient(transport=httpx.MockTransport(_echo_handler)) as ac:
        ar_ro = await ac.post(
            "https://upload.test/ro",
            headers=boundary_hdr,
            files={"f": ("a.txt", b"hello", "text/plain", readonly_headers)},
        )
    assert sr_ro.content == ar_ro.content == sr.content


@pytest.mark.anyio
async def test_pr3_multipart_exact_content_type_header_precedence() -> None:
    boundary_hdr = {"Content-Type": "multipart/form-data; boundary=ct-prec-b1"}

    # X-Original-Content-Type MUST NOT suppress Content-Type from 3rd tuple element
    files_substr: dict[str, tuple[str, bytes, str, dict[str, str]]] = {
        "f": (
            "a.txt",
            b"body",
            "text/plain",
            {"X-Original-Content-Type": "application/xml"},
        )
    }
    with httpx.Client(transport=httpx.MockTransport(_echo_handler)) as sc:
        sr = sc.post("https://upload.test/ct", headers=boundary_hdr, files=files_substr)
    async with httpx.AsyncClient(transport=httpx.MockTransport(_echo_handler)) as ac:
        ar = await ac.post(
            "https://upload.test/ct", headers=boundary_hdr, files=files_substr
        )
    assert sr.content == ar.content
    assert b"\r\nX-Original-Content-Type: application/xml\r\n" in sr.content
    assert b"\r\nContent-Type: text/plain\r\n" in sr.content

    # Exact case-insensitive content-type header STILL overrides 3rd tuple element
    files_exact: dict[str, tuple[str, bytes, str, dict[str, str]]] = {
        "f": ("a.txt", b"body", "text/plain", {"content-type": "custom/type"})
    }
    with httpx.Client(transport=httpx.MockTransport(_echo_handler)) as sc2:
        sr_exact = sc2.post(
            "https://upload.test/ct2", headers=boundary_hdr, files=files_exact
        )
    assert b"\r\ncontent-type: custom/type\r\n" in sr_exact.content
    assert b"text/plain" not in sr_exact.content


# ---------------------------------------------------------------------------
# 4. Invalid FileField Tuple Lengths
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_tuple",
    [
        (),
        ("a.txt",),
        ("a.txt", b"x", "text/plain", {}, "extra"),
    ],
    ids=["0-tuple", "1-tuple", "5-tuple"],
)
def test_pr3_multipart_rejects_invalid_file_tuple_lengths(
    bad_tuple: tuple[typing.Any, ...],
) -> None:
    bad_files: typing.Any = {"f": bad_tuple}
    with pytest.raises(ValueError):
        httpx.Request("POST", "https://upload.test/tuple", files=bad_files)


# ---------------------------------------------------------------------------
# 5. Preserved Upstream Multipart Invariants (Sync & Async Parity)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr3_multipart_preserves_valid_boundary_utf8_headers_and_esc() -> None:
    def make_kwargs() -> dict[str, typing.Any]:
        return {
            "headers": {"Content-Type": "multipart/form-data; boundary=+++"},
            "data": {"esc\x1bparam": "val"},
            "files": {
                "doc": (
                    "café-日本語.txt",
                    io.BytesIO(b"payload-bytes"),
                    "text/plain;\tcharset=utf-8",
                    {"X-Custom": "ok\tmore"},
                )
            },
        }

    with httpx.Client(transport=httpx.MockTransport(_echo_handler)) as sc:
        sr = sc.post("https://upload.test/ok", **make_kwargs())

    async with httpx.AsyncClient(transport=httpx.MockTransport(_echo_handler)) as ac:
        ar = await ac.post("https://upload.test/ok", **make_kwargs())

    assert sr.status_code == ar.status_code == 200
    assert sr.headers["X-Req-Content-Type"] == ar.headers["X-Req-Content-Type"]
    assert sr.headers["X-Req-Content-Type"] == "multipart/form-data; boundary=+++"
    assert sr.content == ar.content
    assert b"--+++\r\n" in sr.content
    assert b"--+++--\r\n" in sr.content
    assert b'name="esc\x1bparam"' in sr.content
    assert 'filename="café-日本語.txt"'.encode("utf-8") in sr.content
    assert b"\r\nX-Custom: ok\tmore\r\n" in sr.content
    assert b"\r\nContent-Type: text/plain;\tcharset=utf-8\r\n" in sr.content
