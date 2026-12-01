from __future__ import annotations

import concurrent.futures
import hashlib
import threading

import anyio
import pytest

import httpx


def _parse_digest_fields(header: str) -> dict[str, str]:
    assert header.startswith("Digest ")
    out: dict[str, str] = {}
    for part in header[len("Digest ") :].split(", "):
        key, _, val = part.partition("=")
        out[key.strip()] = val.strip().strip('"')
    return out


def _sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _expected_sess_response(
    *,
    username: str,
    password: str,
    realm: str,
    nonce: str,
    uri: str,
    nc: str,
    cnonce: str,
    session_cnonce: str,
) -> str:
    ha1_base = _sha256_hex(f"{username}:{realm}:{password}")
    ha1 = _sha256_hex(f"{ha1_base}:{nonce}:{session_cnonce}")
    ha2 = _sha256_hex(f"GET:{uri}")
    return _sha256_hex(f"{ha1}:{nonce}:{nc}:{cnonce}:auth:{ha2}")


def test_pr57a_sync_concurrent_401_monotonic_nc_and_sess_cnonce() -> None:
    auth = httpx.DigestAuth("alice", "s3cr3t")
    barrier = threading.Barrier(3, timeout=5.0)
    seen_lock = threading.Lock()
    seen_ncs: list[str] = []
    first_session_cnonce: str | None = None

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal first_session_cnonce
        auth_header = request.headers.get("Authorization")
        if auth_header is None:
            # All 3 threads receive the initial 401 before any commits state.
            barrier.wait()
            return httpx.Response(
                401,
                headers={
                    "WWW-Authenticate": (
                        'Digest realm="r", nonce="fixed-n1", '
                        'qop="auth", algorithm=SHA-256-SESS'
                    )
                },
            )
        fields = _parse_digest_fields(auth_header)
        with seen_lock:
            nc = fields["nc"]
            assert nc not in seen_ncs
            seen_ncs.append(nc)
            if nc == "00000001":
                first_session_cnonce = fields["cnonce"]
        return httpx.Response(200, text=f"{nc}:{fields['cnonce']}:{fields['response']}")

    with httpx.Client(
        auth=auth, transport=httpx.MockTransport(handler), trust_env=False
    ) as client:
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            futs = [
                pool.submit(client.get, f"https://example.test/p{i}") for i in range(3)
            ]
            responses = [f.result() for f in futs]

    assert [r.status_code for r in responses] == [200, 200, 200]
    assert sorted(seen_ncs) == ["00000001", "00000002", "00000003"]
    assert first_session_cnonce is not None
    # Verify all 3 responses computed SHA-256-SESS HA1 with the SAME session_cnonce.
    for idx, resp in enumerate(responses):
        nc, cnonce, digest_resp = resp.text.split(":")
        expected = _expected_sess_response(
            username="alice",
            password="s3cr3t",
            realm="r",
            nonce="fixed-n1",
            uri=f"/p{idx}",
            nc=nc,
            cnonce=cnonce,
            session_cnonce=first_session_cnonce,
        )
        assert digest_resp == expected


@pytest.mark.anyio
async def test_pr57a_async_concurrent_401_monotonic_nc_and_sess_cnonce() -> None:
    auth = httpx.DigestAuth("alice", "s3cr3t")
    arrived = 0
    release = anyio.Event()
    seen_ncs: list[str] = []
    first_session_cnonce: str | None = None
    results: dict[int, httpx.Response] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal arrived, first_session_cnonce
        auth_header = request.headers.get("Authorization")
        if auth_header is None:
            arrived += 1
            if arrived == 3:
                release.set()
            await release.wait()
            return httpx.Response(
                401,
                headers={
                    "WWW-Authenticate": (
                        'Digest realm="r", nonce="async-n1", '
                        'qop="auth", algorithm=SHA-256-SESS'
                    )
                },
            )
        fields = _parse_digest_fields(auth_header)
        nc = fields["nc"]
        assert nc not in seen_ncs
        seen_ncs.append(nc)
        if nc == "00000001":
            first_session_cnonce = fields["cnonce"]
        return httpx.Response(200, text=f"{nc}:{fields['cnonce']}:{fields['response']}")

    async with httpx.AsyncClient(
        auth=auth, transport=httpx.MockTransport(handler), trust_env=False
    ) as client:

        async def worker(idx: int) -> None:
            results[idx] = await client.get(f"https://example.test/a{idx}")

        async with anyio.create_task_group() as tg:
            for i in range(3):
                tg.start_soon(worker, i)

    assert [results[i].status_code for i in range(3)] == [200, 200, 200]
    assert sorted(seen_ncs) == ["00000001", "00000002", "00000003"]
    assert first_session_cnonce is not None
    for idx in range(3):
        nc, cnonce, digest_resp = results[idx].text.split(":")
        expected = _expected_sess_response(
            username="alice",
            password="s3cr3t",
            realm="r",
            nonce="async-n1",
            uri=f"/a{idx}",
            nc=nc,
            cnonce=cnonce,
            session_cnonce=first_session_cnonce,
        )
        assert digest_resp == expected


def test_pr57a_late_same_nonce_401_keeps_monotonic_nc_and_new_nonce_resets() -> None:
    auth = httpx.DigestAuth("alice", "s3cr3t")
    challenge_n1 = 'Digest realm="r", nonce="N1", qop="auth", algorithm=SHA-256'
    challenge_n2 = 'Digest realm="r", nonce="N2", qop="auth", algorithm=SHA-256'

    # Start /slow BEFORE /a commits N1 so /slow has no initial Authorization header.
    slow_req = httpx.Request("GET", "https://example.test/slow")
    slow_flow = auth.sync_auth_flow(slow_req)
    sent_slow = next(slow_flow)
    assert "Authorization" not in sent_slow.headers

    emitted: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hdr = request.headers.get("Authorization")
        if hdr is None or (
            request.url.path == "/rotate" and _parse_digest_fields(hdr)["nonce"] == "N1"
        ):
            nonce_hdr = challenge_n2 if request.url.path == "/rotate" else challenge_n1
            return httpx.Response(401, headers={"WWW-Authenticate": nonce_hdr})
        fields = _parse_digest_fields(hdr)
        emitted.append((request.url.path, f"{fields['nonce']}:{fields['nc']}"))
        return httpx.Response(200)

    with httpx.Client(
        auth=auth, transport=httpx.MockTransport(handler), trust_env=False
    ) as client:
        assert client.get("https://example.test/a").status_code == 200
        assert client.get("https://example.test/b").status_code == 200
        assert client.get("https://example.test/c").status_code == 200

        # Delayed 401 for same nonce N1 allocates nc=00000004 instead of resetting to 1.
        slow_retry = slow_flow.send(
            httpx.Response(
                401,
                headers={"WWW-Authenticate": challenge_n1},
                request=sent_slow,
            )
        )
        slow_fields = _parse_digest_fields(slow_retry.headers["Authorization"])
        emitted.append(("/slow", f"{slow_fields['nonce']}:{slow_fields['nc']}"))
        with pytest.raises(StopIteration):
            slow_flow.send(httpx.Response(200, request=slow_retry))

        # Subsequent /d continues monotonically at nc=00000005.
        assert client.get("https://example.test/d").status_code == 200
        # Genuine server nonce rotation to N2 still resets nc back to 00000001.
        assert client.get("https://example.test/rotate").status_code == 200

    assert emitted == [
        ("/a", "N1:00000001"),
        ("/b", "N1:00000002"),
        ("/c", "N1:00000003"),
        ("/slow", "N1:00000004"),
        ("/d", "N1:00000005"),
        ("/rotate", "N2:00000001"),
    ]
