from __future__ import annotations

import typing

import pytest

import httpx


def _trace_cb(_event_name: str, _info: dict[str, typing.Any]) -> None:
    pass  # pragma: no cover


# ---------------------------------------------------------------------------
# 1. "target" Extension Stripped Across All Redirect Types (No Loop Hijack)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("start_url", "location", "expected_final_url"),
    [
        (
            "https://origin.example/start",
            "/next",
            "https://origin.example/next",
        ),
        (
            "http://origin.example/start",
            "https://origin.example/next",
            "https://origin.example/next",
        ),
        (
            "https://origin.example/start",
            "https://other.example/next",
            "https://other.example/next",
        ),
    ],
    ids=["same-origin", "http-to-https-upgrade", "cross-origin"],
)
async def test_pr32c_redirect_strips_target_and_prevents_loop_sync_and_async(
    start_url: str,
    location: str,
    expected_final_url: str,
) -> None:
    def _make_handler(
        seen: list[tuple[str, bytes, dict[str, typing.Any]]],
    ) -> typing.Callable[[httpx.Request], httpx.Response]:
        def _handler(request: httpx.Request) -> httpx.Response:
            # Mirror httpcore.Request: extensions["target"] overrides url.raw_path!
            effective_target = request.extensions.get("target", request.url.raw_path)
            seen.append((str(request.url), effective_target, dict(request.extensions)))
            if effective_target == b"/raw-start":
                return httpx.Response(302, headers={"Location": location})
            return httpx.Response(200, text=effective_target.decode("ascii"))

        return _handler

    # follow_redirects=True: reaches /next instead of looping to TooManyRedirects
    sync_seen: list[tuple[str, bytes, dict[str, typing.Any]]] = []
    with httpx.Client(
        transport=httpx.MockTransport(_make_handler(sync_seen)),
        follow_redirects=True,
        trust_env=False,
    ) as sc:
        sr = sc.get(
            start_url,
            extensions={"target": b"/raw-start", "trace": _trace_cb, "custom": 123},
        )

    async_seen: list[tuple[str, bytes, dict[str, typing.Any]]] = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_make_handler(async_seen)),
        follow_redirects=True,
        trust_env=False,
    ) as ac:
        ar = await ac.get(
            start_url,
            extensions={"target": b"/raw-start", "trace": _trace_cb, "custom": 123},
        )

    for resp, seen in ((sr, sync_seen), (ar, async_seen)):
        assert resp.status_code == 200
        assert str(resp.url) == expected_final_url
        assert resp.text == "/next"
        assert len(seen) == 2
        # Hop 0 kept target; hop 1 stripped target & kept trace/custom/timeout
        assert seen[0][1] == b"/raw-start"
        assert seen[0][2]["target"] == b"/raw-start"
        assert seen[1][1] == b"/next"
        assert "target" not in seen[1][2]
        assert seen[1][2]["trace"] is _trace_cb
        assert seen[1][2]["custom"] == 123
        assert "timeout" in seen[1][2]
        # Original request.extensions on history[0] was NOT mutated
        assert resp.history[0].request.extensions["target"] == b"/raw-start"

    # follow_redirects=False: inspect response.next_request.extensions directly
    sync_seen_no: list[tuple[str, bytes, dict[str, typing.Any]]] = []
    with httpx.Client(
        transport=httpx.MockTransport(_make_handler(sync_seen_no)),
        follow_redirects=False,
        trust_env=False,
    ) as sc_no:
        sr_no = sc_no.get(
            start_url,
            extensions={"target": b"/raw-start", "custom": 123},
        )

    async_seen_no: list[tuple[str, bytes, dict[str, typing.Any]]] = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_make_handler(async_seen_no)),
        follow_redirects=False,
        trust_env=False,
    ) as ac_no:
        ar_no = await ac_no.get(
            start_url,
            extensions={"target": b"/raw-start", "custom": 123},
        )

    for resp_no in (sr_no, ar_no):
        assert resp_no.next_request is not None
        assert "target" not in resp_no.next_request.extensions
        assert resp_no.next_request.extensions["custom"] == 123
        assert resp_no.request.extensions["target"] == b"/raw-start"


# ---------------------------------------------------------------------------
# 2. "sni_hostname" Preserved Same-Origin & HTTP->HTTPS Upgrade, Stripped Otherwise
# ---------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("start_url", "location", "keep_sni"),
    [
        # Same-origin: PRESERVE
        ("https://origin.example/a", "/b", True),
        ("https://origin.example/a", "https://origin.example:443/b", True),
        ("https://[2001:0db8::1]/a", "https://[2001:db8::1]/b", True),
        # Same-host HTTP:80 -> HTTPS:443 upgrade: PRESERVE
        ("http://origin.example/a", "https://origin.example/b", True),
        # Cross-origin host: STRIP
        ("https://origin.example/a", "https://other.example/b", False),
        # Cross-port same host: STRIP
        ("https://origin.example:443/a", "https://origin.example:8443/b", False),
        # HTTPS -> HTTP downgrade: STRIP
        ("https://origin.example/a", "http://origin.example/b", False),
        # Cross-host HTTP -> HTTPS: STRIP
        ("http://origin.example/a", "https://other.example/b", False),
        # Non-default-port HTTP -> HTTPS: STRIP
        ("http://origin.example:8080/a", "https://origin.example:8443/b", False),
    ],
    ids=[
        "same-origin-relative",
        "same-origin-explicit-443",
        "same-origin-canonical-ipv6",
        "same-host-http-to-https-upgrade",
        "cross-origin-host",
        "cross-port-same-host",
        "https-to-http-downgrade",
        "cross-host-http-to-https",
        "non-default-port-http-to-https",
    ],
)
async def test_pr32c_redirect_sni_hostname_policy_sync_and_async(
    start_url: str,
    location: str,
    keep_sni: bool,
) -> None:
    def _make_handler(
        seen: list[dict[str, typing.Any]],
    ) -> typing.Callable[[httpx.Request], httpx.Response]:
        def _handler(request: httpx.Request) -> httpx.Response:
            seen.append(dict(request.extensions))
            if len(seen) == 1:
                return httpx.Response(302, headers={"Location": location})
            return httpx.Response(200, text="ok")

        return _handler

    req_ext: dict[str, typing.Any] = {
        "sni_hostname": b"origin.example",
        "trace": _trace_cb,
        "custom": "keep-me",
    }

    sync_seen: list[dict[str, typing.Any]] = []
    with httpx.Client(
        transport=httpx.MockTransport(_make_handler(sync_seen)),
        follow_redirects=True,
        trust_env=False,
    ) as sc:
        sr = sc.get(start_url, extensions=req_ext)

    async_seen: list[dict[str, typing.Any]] = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_make_handler(async_seen)),
        follow_redirects=True,
        trust_env=False,
    ) as ac:
        ar = await ac.get(start_url, extensions=req_ext)

    for resp, seen in ((sr, sync_seen), (ar, async_seen)):
        assert resp.status_code == 200
        assert len(seen) == 2
        assert seen[0]["sni_hostname"] == b"origin.example"
        if keep_sni:
            assert seen[1]["sni_hostname"] == b"origin.example"
        else:
            assert "sni_hostname" not in seen[1]
        assert seen[1]["trace"] is _trace_cb
        assert seen[1]["custom"] == "keep-me"
        assert "timeout" in seen[1]
        # Original request.extensions on hop 0 is never mutated
        assert resp.history[0].request.extensions["sni_hostname"] == b"origin.example"


# ---------------------------------------------------------------------------
# 3. Multi-Hop Chain (A -> A/2 -> B/3) & Non-Aliasing Mutation Isolation
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr32c_multihop_chain_and_extensions_isolation_sync_and_async() -> None:
    def _make_handler(
        hops: list[tuple[str, dict[str, typing.Any]]],
    ) -> typing.Callable[[httpx.Request], httpx.Response]:
        def _handler(request: httpx.Request) -> httpx.Response:
            hops.append((str(request.url), dict(request.extensions)))
            if request.url == "https://origin.example/1":
                return httpx.Response(302, headers={"Location": "/2"})
            if request.url == "https://origin.example/2":
                return httpx.Response(
                    302, headers={"Location": "https://other.example/3"}
                )
            return httpx.Response(200, text="done")

        return _handler

    ext: dict[str, typing.Any] = {
        "target": b"/1",
        "sni_hostname": b"origin.example",
        "trace": _trace_cb,
        "custom": 42,
    }

    s_hops: list[tuple[str, dict[str, typing.Any]]] = []
    with httpx.Client(
        transport=httpx.MockTransport(_make_handler(s_hops)),
        follow_redirects=True,
        trust_env=False,
    ) as sc:
        sr = sc.get("https://origin.example/1", extensions=ext)

    a_hops: list[tuple[str, dict[str, typing.Any]]] = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_make_handler(a_hops)),
        follow_redirects=True,
        trust_env=False,
    ) as ac:
        ar = await ac.get("https://origin.example/1", extensions=ext)

    for resp, hops in ((sr, s_hops), (ar, a_hops)):
        assert resp.text == "done"
        assert [u for u, _ in hops] == [
            "https://origin.example/1",
            "https://origin.example/2",
            "https://other.example/3",
        ]
        # Hop 1: initial target & sni_hostname present
        assert hops[0][1]["target"] == b"/1"
        assert hops[0][1]["sni_hostname"] == b"origin.example"
        # Hop 2 (same-origin): target stripped, sni_hostname preserved
        assert "target" not in hops[1][1]
        assert hops[1][1]["sni_hostname"] == b"origin.example"
        # Hop 3 (cross-origin): target & sni_hostname stripped; other extensions kept
        assert "target" not in hops[2][1]
        assert "sni_hostname" not in hops[2][1]
        assert hops[2][1]["trace"] is _trace_cb
        assert hops[2][1]["custom"] == 42
        assert "timeout" in hops[2][1]

        # Non-aliasing: mutating final request.extensions does NOT mutate earlier hops
        resp.request.extensions["mutated"] = True
        assert "mutated" not in resp.history[0].request.extensions
        assert "mutated" not in resp.history[1].request.extensions
        assert resp.history[0].request.extensions is not resp.request.extensions
        assert resp.history[0].request.extensions["target"] == b"/1"
        assert resp.history[0].request.extensions["sni_hostname"] == b"origin.example"

    # Caller's original dict untouched
    assert ext == {
        "target": b"/1",
        "sni_hostname": b"origin.example",
        "trace": _trace_cb,
        "custom": 42,
    }
