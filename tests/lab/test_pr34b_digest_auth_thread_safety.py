from __future__ import annotations

import concurrent.futures
import hashlib
import re
import threading

import anyio
import pytest

import httpx

_FIELD_RE = re.compile(r'([a-zA-Z0-9_*]+)=(?:"([^"]*)"|([^,\s]+))')


def _parse_digest_header(header: str) -> dict[str, str]:
    assert header.startswith("Digest ")
    parsed: dict[str, str] = {}
    for match in _FIELD_RE.finditer(header[len("Digest ") :]):
        key = match.group(1)
        val = match.group(2) if match.group(2) is not None else match.group(3)
        parsed[key] = val
    return parsed


def _expected_sha256_response(
    *,
    username: str,
    realm: str,
    password: str,
    nonce: str,
    nc: str,
    cnonce: str,
    method: str,
    uri: str,
    session_cnonce: str | None = None,
) -> str:
    def h(data: str) -> str:
        return hashlib.sha256(data.encode("utf-8")).hexdigest()

    ha1 = h(f"{username}:{realm}:{password}")
    if session_cnonce is not None:
        ha1 = h(f"{ha1}:{nonce}:{session_cnonce}")
    ha2 = h(f"{method}:{uri}")
    return h(f"{ha1}:{nonce}:{nc}:{cnonce}:auth:{ha2}")


def test_pr34b_digest_auth_concurrent_preemptive_nc_uniqueness() -> None:
    auth = httpx.DigestAuth("alice", "s3cr3t")
    seen_lock = threading.Lock()
    emitted_ncs: list[str] = []
    emitted_headers: list[tuple[str, dict[str, str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        auth_header = request.headers.get("Authorization")
        if auth_header is None:
            return httpx.Response(
                401,
                headers={
                    "WWW-Authenticate": (
                        'Digest realm="r1", nonce="n1", qop="auth", algorithm=SHA-256'
                    )
                },
            )
        fields = _parse_digest_header(auth_header)
        with seen_lock:
            emitted_ncs.append(fields["nc"])
            emitted_headers.append((request.url.raw_path.decode("ascii"), fields))
        return httpx.Response(200, text="ok")

    with httpx.Client(
        auth=auth, transport=httpx.MockTransport(handler), trust_env=False
    ) as client:
        # Warm up cached challenge (nc=00000001)
        r0 = client.get("https://auth.example/init")
        assert r0.status_code == 200
        assert emitted_ncs == ["00000001"]

        # Force all 6 threads to interleave inside _get_client_nonce simultaneously.
        # This also proves self._lock is NOT held while building the auth header.
        worker_count = 6
        barrier = threading.Barrier(worker_count)
        orig_get_client_nonce = auth._get_client_nonce

        def barrier_cnonce(nonce_count: int, nonce: bytes) -> bytes:
            barrier.wait(timeout=5.0)
            return orig_get_client_nonce(nonce_count, nonce)

        auth._get_client_nonce = barrier_cnonce  # type: ignore[method-assign]

        def worker(idx: int) -> int:
            resp = client.get(f"https://auth.example/work/{idx}")
            return resp.status_code

        with concurrent.futures.ThreadPoolExecutor(max_workers=worker_count) as pool:
            statuses = list(pool.map(worker, range(worker_count)))

    assert statuses == [200] * worker_count
    preemptive_ncs = emitted_ncs[1:]
    assert len(preemptive_ncs) == worker_count
    assert set(preemptive_ncs) == {f"{i:08x}" for i in range(2, 2 + worker_count)}

    for uri, fields in emitted_headers:
        assert fields["realm"] == "r1"
        assert fields["nonce"] == "n1"
        expected = _expected_sha256_response(
            username="alice",
            realm="r1",
            password="s3cr3t",
            nonce="n1",
            nc=fields["nc"],
            cnonce=fields["cnonce"],
            method="GET",
            uri=uri,
        )
        assert fields["response"] == expected


def test_pr34b_digest_auth_multi_origin_concurrent_no_torn_challenge() -> None:
    auth = httpx.DigestAuth("alice", "s3cr3t")
    origin_specs = {
        "origin-a.test": ("realm-a", "nonce-a"),
        "origin-b.test": ("realm-b", "nonce-b"),
    }
    observed: list[tuple[str, str, str]] = []
    observed_lock = threading.Lock()

    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        expected_realm, expected_nonce = origin_specs[host]
        auth_header = request.headers.get("Authorization")
        if auth_header is not None:
            fields = _parse_digest_header(auth_header)
            with observed_lock:
                observed.append((host, fields["realm"], fields["nonce"]))
            return httpx.Response(200, text=host)
        return httpx.Response(
            401,
            headers={
                "WWW-Authenticate": (
                    f'Digest realm="{expected_realm}", nonce="{expected_nonce}", '
                    'qop="auth", algorithm=SHA-256'
                )
            },
        )

    with httpx.Client(
        auth=auth, transport=httpx.MockTransport(handler), trust_env=False
    ) as client:
        start_barrier = threading.Barrier(2)

        def hammer(host: str) -> list[int]:
            start_barrier.wait(timeout=5.0)
            return [
                client.get(f"https://{host}/item/{i}").status_code for i in range(60)
            ]

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            fut_a = pool.submit(hammer, "origin-a.test")
            fut_b = pool.submit(hammer, "origin-b.test")
            statuses_a = fut_a.result()
            statuses_b = fut_b.result()

    assert statuses_a == [200] * 60
    assert statuses_b == [200] * 60
    assert len(observed) == 120
    assert all((realm, nonce) == origin_specs[host] for host, realm, nonce in observed)


def test_pr34b_digest_auth_sess_concurrent_unique_nc_and_consistent_ha1() -> None:
    auth = httpx.DigestAuth("alice", "s3cr3t")
    seen_lock = threading.Lock()
    captured: list[tuple[str, dict[str, str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        auth_header = request.headers.get("Authorization")
        if auth_header is None:
            return httpx.Response(
                401,
                headers={
                    "WWW-Authenticate": (
                        'Digest realm="sess-r", nonce="sess-n", '
                        'qop="auth", algorithm=SHA-256-sess'
                    )
                },
            )
        fields = _parse_digest_header(auth_header)
        with seen_lock:
            captured.append((request.url.raw_path.decode("ascii"), fields))
        return httpx.Response(200, text="ok")

    with httpx.Client(
        auth=auth, transport=httpx.MockTransport(handler), trust_env=False
    ) as client:
        r0 = client.get("https://sess.example/init")
        assert r0.status_code == 200
        initial_cnonce = captured[0][1]["cnonce"]

        worker_count = 4
        barrier = threading.Barrier(worker_count)
        orig_get_client_nonce = auth._get_client_nonce

        def barrier_cnonce(nonce_count: int, nonce: bytes) -> bytes:
            barrier.wait(timeout=5.0)
            return orig_get_client_nonce(nonce_count, nonce)

        auth._get_client_nonce = barrier_cnonce  # type: ignore[method-assign]

        def worker(idx: int) -> int:
            return client.get(f"https://sess.example/op/{idx}").status_code

        with concurrent.futures.ThreadPoolExecutor(max_workers=worker_count) as pool:
            statuses = list(pool.map(worker, range(worker_count)))

    assert statuses == [200] * worker_count
    preemptive_ncs = [fields["nc"] for _, fields in captured[1:]]
    assert set(preemptive_ncs) == {"00000002", "00000003", "00000004", "00000005"}

    # Every concurrent -sess request must use the committed initial_cnonce for HA1.
    for uri, fields in captured:
        expected = _expected_sha256_response(
            username="alice",
            realm="sess-r",
            password="s3cr3t",
            nonce="sess-n",
            nc=fields["nc"],
            cnonce=fields["cnonce"],
            method="GET",
            uri=uri,
            session_cnonce=initial_cnonce,
        )
        assert fields["response"] == expected


@pytest.mark.anyio
async def test_pr34b_digest_auth_async_concurrent_parity_and_no_deadlock() -> None:
    auth = httpx.DigestAuth("alice", "s3cr3t")
    emitted_ncs: list[str] = []
    worker_count = 4
    in_flight = 0
    all_arrived = anyio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal in_flight
        auth_header = request.headers.get("Authorization")
        if auth_header is None:
            return httpx.Response(
                401,
                headers={
                    "WWW-Authenticate": (
                        'Digest realm="async-r", nonce="async-n", '
                        'qop="auth", algorithm=SHA-256'
                    )
                },
            )
        fields = _parse_digest_header(auth_header)
        emitted_ncs.append(fields["nc"])
        if fields["nc"] != "00000001":
            in_flight += 1
            if in_flight == worker_count:
                all_arrived.set()
            await all_arrived.wait()
        return httpx.Response(200, text="ok")

    async with httpx.AsyncClient(
        auth=auth, transport=httpx.MockTransport(handler), trust_env=False
    ) as client:
        r0 = await client.get("https://async.example/init")
        assert r0.status_code == 200
        assert emitted_ncs == ["00000001"]

        statuses: list[int] = []

        async def worker(idx: int) -> None:
            resp = await client.get(f"https://async.example/work/{idx}")
            statuses.append(resp.status_code)

        async with anyio.create_task_group() as tg:
            for i in range(worker_count):
                tg.start_soon(worker, i)

    assert statuses == [200] * worker_count
    assert set(emitted_ncs[1:]) == {"00000002", "00000003", "00000004", "00000005"}
