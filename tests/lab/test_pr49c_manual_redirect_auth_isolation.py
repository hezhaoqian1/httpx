from __future__ import annotations

import pickle

import pytest

import httpx


@pytest.mark.anyio
async def test_pr49c_manual_redirect_blocks_client_auth_reattachment_parity() -> None:
    def _route(
        request: httpx.Request, seen: list[tuple[str, str | None]]
    ) -> httpx.Response:
        seen.append((str(request.url), request.headers.get("authorization")))
        url_str = str(request.url)
        if url_str == "https://origin.example/same":
            return httpx.Response(302, headers={"Location": "/same-landed"})
        if url_str == "http://origin.example/upgrade":
            return httpx.Response(
                302, headers={"Location": "https://origin.example/upgraded"}
            )
        if url_str == "https://origin.example/cross":
            return httpx.Response(
                302, headers={"Location": "https://evil.example/hop1"}
            )
        if url_str == "https://evil.example/hop1":
            return httpx.Response(302, headers={"Location": "/hop2"})
        if url_str == "https://evil.example/hop2":
            return httpx.Response(
                302, headers={"Location": "https://origin.example/bounce"}
            )
        if url_str == "https://origin.example/downgrade":
            return httpx.Response(
                302, headers={"Location": "http://origin.example/plain1"}
            )
        if url_str == "http://origin.example/plain1":
            return httpx.Response(302, headers={"Location": "/plain2"})
        return httpx.Response(200, text="ok")

    def _custom_func_auth(req: httpx.Request) -> httpx.Request:
        req.headers["Authorization"] = "Bearer FUNC_SECRET"
        return req

    auth_variants: list[tuple[httpx._types.AuthTypes, str]] = [
        (("alice", "TOP_SECRET"), "Basic YWxpY2U6VE9QX1NFQ1JFVA=="),
        (httpx.BasicAuth("alice", "TOP_SECRET"), "Basic YWxpY2U6VE9QX1NFQ1JFVA=="),
        (_custom_func_auth, "Bearer FUNC_SECRET"),
    ]

    for auth_cfg, expected_hdr in auth_variants:
        sync_seen: list[tuple[str, str | None]] = []
        with httpx.Client(
            auth=auth_cfg,
            transport=httpx.MockTransport(lambda r, out=sync_seen: _route(r, out)),
            follow_redirects=False,
            trust_env=False,
        ) as sc:
            # Same-origin manual redirect preserves auth
            r_same = sc.get("https://origin.example/same")
            assert r_same.next_request is not None
            assert sc.send(r_same.next_request).status_code == 200

            # HTTP -> HTTPS upgrade preserves Basic/Bearer copied by _redirect_headers
            r_up = sc.get("http://origin.example/upgrade")
            assert r_up.next_request is not None
            assert sc.send(r_up.next_request).status_code == 200

            # Cross-origin -> evil self-redirect -> bounce back: ALL suppressed!
            r_c0 = sc.get("https://origin.example/cross")
            assert r_c0.next_request is not None
            # Pickle round-trip preserves redirect suppression bits
            c1_pickled = pickle.loads(pickle.dumps(r_c0.next_request))
            assert c1_pickled._is_redirect is True
            assert c1_pickled._suppress_client_auth is True
            r_c1 = sc.send(r_c0.next_request)
            assert r_c1.next_request is not None
            r_c2 = sc.send(r_c1.next_request)
            assert r_c2.next_request is not None
            assert sc.send(r_c2.next_request).status_code == 200

            # Explicit per-call auth= still honored when caller asks for it
            r_explicit = sc.send(r_c0.next_request, auth=("explicit", "pw"))
            assert r_explicit.status_code == 302

            # HTTPS -> HTTP downgrade -> same-origin HTTP hop: ALL suppressed!
            r_d0 = sc.get("https://origin.example/downgrade")
            assert r_d0.next_request is not None
            r_d1 = sc.send(r_d0.next_request)
            assert r_d1.next_request is not None
            assert sc.send(r_d1.next_request).status_code == 200

            # Fresh direct request still authenticates normally
            assert sc.get("https://origin.example/fresh").status_code == 200

        async_seen: list[tuple[str, str | None]] = []

        async def _async_route(
            r: httpx.Request, out: list[tuple[str, str | None]] = async_seen
        ) -> httpx.Response:
            return _route(r, out)

        async with httpx.AsyncClient(
            auth=auth_cfg,
            transport=httpx.MockTransport(_async_route),
            follow_redirects=False,
            trust_env=False,
        ) as ac:
            r_same_a = await ac.get("https://origin.example/same")
            assert r_same_a.next_request is not None
            assert (await ac.send(r_same_a.next_request)).status_code == 200

            r_up_a = await ac.get("http://origin.example/upgrade")
            assert r_up_a.next_request is not None
            assert (await ac.send(r_up_a.next_request)).status_code == 200

            r_c0_a = await ac.get("https://origin.example/cross")
            assert r_c0_a.next_request is not None
            c1_pickled_a = pickle.loads(pickle.dumps(r_c0_a.next_request))
            assert c1_pickled_a._is_redirect is True
            assert c1_pickled_a._suppress_client_auth is True
            r_c1_a = await ac.send(r_c0_a.next_request)
            assert r_c1_a.next_request is not None
            r_c2_a = await ac.send(r_c1_a.next_request)
            assert r_c2_a.next_request is not None
            assert (await ac.send(r_c2_a.next_request)).status_code == 200

            r_explicit_a = await ac.send(r_c0_a.next_request, auth=("explicit", "pw"))
            assert r_explicit_a.status_code == 302

            r_d0_a = await ac.get("https://origin.example/downgrade")
            assert r_d0_a.next_request is not None
            r_d1_a = await ac.send(r_d0_a.next_request)
            assert r_d1_a.next_request is not None
            assert (await ac.send(r_d1_a.next_request)).status_code == 200

            assert (await ac.get("https://origin.example/fresh")).status_code == 200

        assert sync_seen == async_seen
        # Separate explicit call (entry index 7) from suppressed hops
        assert sync_seen[1] == ("https://origin.example/same-landed", expected_hdr)
        assert sync_seen[3] == ("https://origin.example/upgraded", expected_hdr)
        assert sync_seen[5] == ("https://evil.example/hop1", None)
        assert sync_seen[6] == ("https://evil.example/hop2", None)
        assert sync_seen[7] == ("https://origin.example/bounce", None)
        assert sync_seen[8] == (
            "https://evil.example/hop1",
            "Basic ZXhwbGljaXQ6cHc=",
        )
        assert sync_seen[10] == ("http://origin.example/plain1", None)
        assert sync_seen[11] == ("http://origin.example/plain2", None)
        assert sync_seen[12] == ("https://origin.example/fresh", expected_hdr)


@pytest.mark.anyio
async def test_pr49c_manual_redirect_blocks_digest_auth_cross_origin_401_parity() -> (
    None
):
    challenge_hdr = 'Digest realm="app", nonce="n1", qop="auth", algorithm="SHA-256"'

    def _route(
        request: httpx.Request, seen: list[tuple[str, str | None]]
    ) -> httpx.Response:
        auth_val = request.headers.get("authorization")
        seen.append((str(request.url), auth_val))
        url_str = str(request.url)
        if url_str == "https://origin.example/same-401":
            return httpx.Response(302, headers={"Location": "/protected"})
        if url_str == "https://origin.example/protected":
            if auth_val and auth_val.startswith("Digest "):
                return httpx.Response(200, text="same-origin-ok")
            return httpx.Response(401, headers={"WWW-Authenticate": challenge_hdr})
        if url_str == "https://origin.example/cross-401":
            return httpx.Response(
                302, headers={"Location": "https://evil.example/trap-401"}
            )
        if url_str == "https://evil.example/trap-401":
            return httpx.Response(401, headers={"WWW-Authenticate": challenge_hdr})
        if url_str == "https://origin.example/bounce-401":
            return httpx.Response(
                302, headers={"Location": "https://evil.example/bounce-step"}
            )
        if url_str == "https://evil.example/bounce-step":
            return httpx.Response(
                302, headers={"Location": "https://origin.example/protected"}
            )
        if url_str == "http://origin.example/upgrade-401":
            return httpx.Response(
                302, headers={"Location": "https://origin.example/protected"}
            )
        if url_str == "https://origin.example/downgrade-401":
            return httpx.Response(
                302, headers={"Location": "http://origin.example/plain-401"}
            )
        return httpx.Response(401, headers={"WWW-Authenticate": challenge_hdr})

    sync_seen: list[tuple[str, str | None]] = []
    sync_digest = httpx.DigestAuth("alice", "TOP_SECRET")
    with httpx.Client(
        auth=sync_digest,
        transport=httpx.MockTransport(lambda r: _route(r, sync_seen)),
        follow_redirects=False,
        trust_env=False,
    ) as sc:
        # 1. Same-origin manual redirect STILL answers 401 cleanly
        r0 = sc.get("https://origin.example/same-401")
        assert r0.next_request is not None
        r1 = sc.send(r0.next_request)
        assert r1.status_code == 200
        assert r1.text == "same-origin-ok"

        # 2. Cross-origin manual redirect to 401 MUST NOT answer challenge
        rc0 = sc.get("https://origin.example/cross-401")
        assert rc0.next_request is not None
        rc1 = sc.send(rc0.next_request)
        assert rc1.status_code == 401
        assert sync_digest._last_challenge_origin == ("https", b"origin.example", 443)

        # 3. Bounce-back to origin/protected MUST NOT send cached Digest!
        rb0 = sc.get("https://origin.example/bounce-401")
        assert rb0.next_request is not None
        rb1 = sc.send(rb0.next_request)
        assert rb1.next_request is not None
        rb2 = sc.send(rb1.next_request)
        assert rb2.status_code == 401

        # 4. HTTP -> HTTPS manual upgrade & HTTPS -> HTTP downgrade refuse 401
        ru0 = sc.get("http://origin.example/upgrade-401")
        assert ru0.next_request is not None
        assert sc.send(ru0.next_request).status_code == 401

        rd0 = sc.get("https://origin.example/downgrade-401")
        assert rd0.next_request is not None
        assert sc.send(rd0.next_request).status_code == 401

    async_seen: list[tuple[str, str | None]] = []
    async_digest = httpx.DigestAuth("alice", "TOP_SECRET")

    async def _async_route(r: httpx.Request) -> httpx.Response:
        return _route(r, async_seen)

    async with httpx.AsyncClient(
        auth=async_digest,
        transport=httpx.MockTransport(_async_route),
        follow_redirects=False,
        trust_env=False,
    ) as ac:
        r0a = await ac.get("https://origin.example/same-401")
        assert r0a.next_request is not None
        r1a = await ac.send(r0a.next_request)
        assert r1a.status_code == 200

        rc0a = await ac.get("https://origin.example/cross-401")
        assert rc0a.next_request is not None
        rc1a = await ac.send(rc0a.next_request)
        assert rc1a.status_code == 401
        assert async_digest._last_challenge_origin == ("https", b"origin.example", 443)

        rb0a = await ac.get("https://origin.example/bounce-401")
        assert rb0a.next_request is not None
        rb1a = await ac.send(rb0a.next_request)
        assert rb1a.next_request is not None
        rb2a = await ac.send(rb1a.next_request)
        assert rb2a.status_code == 401

        ru0a = await ac.get("http://origin.example/upgrade-401")
        assert ru0a.next_request is not None
        assert (await ac.send(ru0a.next_request)).status_code == 401

        rd0a = await ac.get("https://origin.example/downgrade-401")
        assert rd0a.next_request is not None
        assert (await ac.send(rd0a.next_request)).status_code == 401

    for seen in (sync_seen, async_seen):
        evil_auths = [a for u, a in seen if "evil.example" in u]
        assert evil_auths == [None, None]
        plain_auths = [a for u, a in seen if u == "http://origin.example/plain-401"]
        assert plain_auths == [None]


@pytest.mark.anyio
async def test_pr49c_manual_redirect_blocks_location_userinfo_basic_auth_parity() -> (
    None
):
    def _route(
        request: httpx.Request, seen: list[tuple[str, str | None]]
    ) -> httpx.Response:
        seen.append((str(request.url), request.headers.get("authorization")))
        if request.url.path == "/redir-cross-userinfo":
            return httpx.Response(
                302,
                headers={"Location": "https://eviluser:evilpass@evil.example/landed"},
            )
        if request.url.path == "/redir-same-userinfo":
            return httpx.Response(
                302,
                headers={"Location": "https://spoof:pw@origin.example/landed"},
            )
        return httpx.Response(200, text="ok")

    sync_seen: list[tuple[str, str | None]] = []
    with httpx.Client(
        transport=httpx.MockTransport(lambda r: _route(r, sync_seen)),
        follow_redirects=False,
        trust_env=False,
    ) as sc:
        # 1. Cross-origin Location with userinfo MUST NOT synthesize BasicAuth
        r1 = sc.get("https://origin.example/redir-cross-userinfo")
        assert r1.next_request is not None
        assert sc.send(r1.next_request).status_code == 200
        assert sc.send(r1.next_request, auth=None).status_code == 200

        # 2. Same-origin Location with spoofed userinfo MUST NOT synthesize BasicAuth
        r2 = sc.get("https://origin.example/redir-same-userinfo")
        assert r2.next_request is not None
        assert sc.send(r2.next_request).status_code == 200

        # 3. Caller's own direct URL userinfo STILL synthesizes BasicAuth
        assert (
            sc.get("https://realuser:realpass@origin.example/direct").status_code == 200
        )

    async_seen: list[tuple[str, str | None]] = []

    async def _async_route(r: httpx.Request) -> httpx.Response:
        return _route(r, async_seen)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_async_route),
        follow_redirects=False,
        trust_env=False,
    ) as ac:
        r1a = await ac.get("https://origin.example/redir-cross-userinfo")
        assert r1a.next_request is not None
        assert (await ac.send(r1a.next_request)).status_code == 200
        assert (await ac.send(r1a.next_request, auth=None)).status_code == 200

        r2a = await ac.get("https://origin.example/redir-same-userinfo")
        assert r2a.next_request is not None
        assert (await ac.send(r2a.next_request)).status_code == 200

        assert (
            await ac.get("https://realuser:realpass@origin.example/direct")
        ).status_code == 200

    assert sync_seen == async_seen
    assert sync_seen[1][1] is None
    assert sync_seen[2][1] is None
    assert sync_seen[4][1] is None
    assert sync_seen[5][1] == "Basic cmVhbHVzZXI6cmVhbHBhc3M="
