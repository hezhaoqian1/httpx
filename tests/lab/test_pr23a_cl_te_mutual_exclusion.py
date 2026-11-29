from __future__ import annotations

import io
import typing

import h11
import pytest

import httpx


def _iter_bytes() -> typing.Iterator[bytes]:
    yield b"hello"


# ---------------------------------------------------------------------------
# 1. Request._prepare() ASCII Fast Path + h11 Wire Verification
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "te_name,te_value",
    [
        ("Transfer-Encoding", "chunked"),
        ("transfer-encoding", "chunked"),
        ("TRANSFER-ENCODING", "gzip, chunked"),
        ("tRaNsFeR-EnCoDiNg", "chunked"),
    ],
    ids=["canonical", "lowercase", "uppercase-multi", "mixed-case"],
)
def test_pr23a_request_skips_auto_content_length_when_transfer_encoding_set(
    te_name: str, te_value: str
) -> None:
    headers = {te_name: te_value}

    req_bytes = httpx.Request(
        "POST", "https://example.com/bytes", content=b"hello", headers=headers
    )
    assert "content-length" not in req_bytes.headers
    assert req_bytes.headers["transfer-encoding"] == te_value

    req_str = httpx.Request(
        "POST", "https://example.com/str", content="hello", headers=headers
    )
    assert "content-length" not in req_str.headers
    assert req_str.headers["transfer-encoding"] == te_value

    req_bio = httpx.Request(
        "POST",
        "https://example.com/bio",
        content=io.BytesIO(b"hello"),
        headers=headers,
    )
    assert "content-length" not in req_bio.headers
    assert req_bio.headers["transfer-encoding"] == te_value

    req_json = httpx.Request(
        "POST", "https://example.com/json", json={"a": 1}, headers=headers
    )
    assert "content-length" not in req_json.headers
    assert req_json.headers["transfer-encoding"] == te_value
    assert req_json.headers["content-type"] == "application/json"

    req_data = httpx.Request(
        "POST", "https://example.com/data", data={"a": "1"}, headers=headers
    )
    assert "content-length" not in req_data.headers
    assert req_data.headers["transfer-encoding"] == te_value
    assert req_data.headers["content-type"] == "application/x-www-form-urlencoded"

    req_files = httpx.Request(
        "POST",
        "https://example.com/files",
        files={"f": ("a.txt", b"hi")},
        headers=headers,
    )
    assert "content-length" not in req_files.headers
    assert req_files.headers["transfer-encoding"] == te_value
    assert req_files.headers["content-type"].startswith("multipart/form-data;")

    req_empty = httpx.Request("POST", "https://example.com/empty", headers=headers)
    assert "content-length" not in req_empty.headers
    assert req_empty.headers["transfer-encoding"] == te_value


def test_pr23a_h11_wire_request_never_emits_both_te_and_cl() -> None:
    req = httpx.Request(
        "POST",
        "https://example.com/upload",
        content=b"hello",
        headers={"Transfer-Encoding": "chunked"},
    )
    conn = h11.Connection(h11.CLIENT)
    wire = conn.send(
        h11.Request(
            method=req.method,
            target=req.url.raw_path,
            headers=req.headers.raw,
        )
    )
    wire_lower = wire.lower()
    assert b"transfer-encoding: chunked\r\n" in wire_lower
    assert b"content-length:" not in wire_lower


# ---------------------------------------------------------------------------
# 2. Request._prepare() UTF-16 & Custom Headers Subclass Fallback
# ---------------------------------------------------------------------------


def test_pr23a_request_utf16_and_subclass_headers_mutual_exclusion() -> None:
    # UTF-16 explicit Transfer-Encoding suppresses auto Content-Length
    te_u16 = httpx.Headers({"Transfer-Encoding": "chunked"}, encoding="utf-16")
    req_te = httpx.Request(
        "POST", "https://example.com/u16-te", json={"a": 1}, headers=te_u16
    )
    assert "content-length" not in req_te.headers
    assert req_te.headers["transfer-encoding"] == "chunked"
    assert req_te.headers["content-type"] == "application/json"

    # UTF-16 explicit Content-Length still suppresses auto Transfer-Encoding
    cl_u16 = httpx.Headers({"Content-Length": "5"}, encoding="utf-16")
    req_cl = httpx.Request(
        "POST", "https://example.com/u16-cl", content=_iter_bytes(), headers=cl_u16
    )
    assert "transfer-encoding" not in req_cl.headers
    assert req_cl.headers["content-length"] == "5"
    assert req_cl.read() == b"hello"

    # Custom Headers subclass goes through fallback & respects CL/TE mutual exclusion
    class _TrackingHeaders(httpx.Headers):
        def __init__(self, *args: typing.Any, **kwargs: typing.Any) -> None:
            super().__init__(*args, **kwargs)
            self.setdefault_keys: list[str] = []

        def setdefault(self, key: str, default: str = "") -> str:
            self.setdefault_keys.append(key)
            return super().setdefault(key, default)

    req_sub = httpx.Request("POST", "https://example.com/sub")
    tracked = _TrackingHeaders({"Transfer-Encoding": "chunked"})
    req_sub.headers = tracked
    req_sub._prepare({"Content-Length": "5", "Content-Type": "application/json"})
    assert "content-length" not in req_sub.headers
    assert req_sub.headers["transfer-encoding"] == "chunked"
    assert req_sub.headers["content-type"] == "application/json"
    assert tracked.setdefault_keys == ["Content-Type"]

    # Caller explicitly providing BOTH headers is not silently altered by _prepare
    req_both = httpx.Request(
        "POST",
        "https://example.com/explicit-both",
        content=b"hello",
        headers={"Transfer-Encoding": "chunked", "Content-Length": "5"},
    )
    assert req_both.headers["transfer-encoding"] == "chunked"
    assert req_both.headers["content-length"] == "5"


# ---------------------------------------------------------------------------
# 3. Response._prepare() Mutual Exclusion
# ---------------------------------------------------------------------------


def test_pr23a_response_skips_auto_content_length_when_transfer_encoding_set() -> None:
    r_text = httpx.Response(200, text="hello", headers={"Transfer-Encoding": "chunked"})
    assert "content-length" not in r_text.headers
    assert r_text.headers["transfer-encoding"] == "chunked"
    assert r_text.headers["content-type"] == "text/plain; charset=utf-8"

    r_bytes = httpx.Response(
        200, content=b"hello", headers={"transfer-encoding": "gzip, chunked"}
    )
    assert "content-length" not in r_bytes.headers
    assert r_bytes.headers["transfer-encoding"] == "gzip, chunked"

    r_html = httpx.Response(
        200, html="<p>hi</p>", headers={"TRANSFER-ENCODING": "chunked"}
    )
    assert "content-length" not in r_html.headers
    assert r_html.headers["transfer-encoding"] == "chunked"
    assert r_html.headers["content-type"] == "text/html; charset=utf-8"

    r_json = httpx.Response(
        200, json={"k": 1}, headers={"Transfer-Encoding": "chunked"}
    )
    assert "content-length" not in r_json.headers
    assert r_json.headers["transfer-encoding"] == "chunked"
    assert r_json.headers["content-type"] == "application/json"

    # Symmetric check: Response streaming body + explicit Content-Length skips TE
    r_stream = httpx.Response(
        200, content=_iter_bytes(), headers={"Content-Length": "5"}
    )
    assert "transfer-encoding" not in r_stream.headers
    assert r_stream.headers["content-length"] == "5"
    assert r_stream.read() == b"hello"


# ---------------------------------------------------------------------------
# 4. Sync Client & Async AsyncClient End-to-End Parity
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr23a_client_sync_and_async_parity_no_cl_with_te() -> None:
    def make_handler(
        seen: list[tuple[bool, str | None, str | None]],
    ) -> typing.Callable[[httpx.Request], httpx.Response]:
        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(
                (
                    "content-length" in request.headers,
                    request.headers.get("transfer-encoding"),
                    request.headers.get("content-type"),
                )
            )
            return httpx.Response(
                200,
                text="ok",
                headers={"Transfer-Encoding": "chunked"},
            )

        return handler

    sync_seen: list[tuple[bool, str | None, str | None]] = []
    with httpx.Client(transport=httpx.MockTransport(make_handler(sync_seen))) as sc:
        sr1 = sc.post(
            "https://example.com/bytes",
            content=b"hello",
            headers={"Transfer-Encoding": "chunked"},
        )
        sr2 = sc.post(
            "https://example.com/json",
            json={"a": 1},
            headers={"Transfer-Encoding": "chunked"},
        )
        sr3 = sc.post(
            "https://example.com/data",
            data={"a": "1"},
            headers={"Transfer-Encoding": "chunked"},
        )
        sr4 = sc.post(
            "https://example.com/files",
            files={"f": ("a.txt", b"hi")},
            headers={"Transfer-Encoding": "chunked"},
        )
        sr_bio = sc.post(
            "https://example.com/bio",
            content=io.BytesIO(b"hello"),
            headers={"Transfer-Encoding": "chunked"},
        )
        assert "content-length" not in sr_bio.request.headers
        assert sr_bio.request.headers["transfer-encoding"] == "chunked"

    async_seen: list[tuple[bool, str | None, str | None]] = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(make_handler(async_seen))
    ) as ac:
        ar1 = await ac.post(
            "https://example.com/bytes",
            content=b"hello",
            headers={"Transfer-Encoding": "chunked"},
        )
        ar2 = await ac.post(
            "https://example.com/json",
            json={"a": 1},
            headers={"Transfer-Encoding": "chunked"},
        )
        ar3 = await ac.post(
            "https://example.com/data",
            data={"a": "1"},
            headers={"Transfer-Encoding": "chunked"},
        )
        ar4 = await ac.post(
            "https://example.com/files",
            files={"f": ("a.txt", b"hi")},
            headers={"Transfer-Encoding": "chunked"},
        )

    # Verify exact Sync & Async parity (multipart boundary is random per call)
    assert len(sync_seen) == 5
    assert len(async_seen) == 4
    assert sync_seen[:3] == async_seen[:3]
    assert sync_seen[0] == (False, "chunked", None)
    assert sync_seen[1] == (False, "chunked", "application/json")
    assert sync_seen[2] == (False, "chunked", "application/x-www-form-urlencoded")
    for entry in (sync_seen[3], async_seen[3]):
        assert entry[0] is False
        assert entry[1] == "chunked"
        assert entry[2] is not None
        assert entry[2].startswith("multipart/form-data;")
    assert sync_seen[4] == (False, "chunked", None)

    for resp in (sr1, sr2, sr3, sr4, sr_bio, ar1, ar2, ar3, ar4):
        assert resp.status_code == 200
        assert "content-length" not in resp.headers
        assert resp.headers["transfer-encoding"] == "chunked"
