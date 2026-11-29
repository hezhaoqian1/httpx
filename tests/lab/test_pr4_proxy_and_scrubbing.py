from __future__ import annotations

import logging

import pytest

import httpx
from httpx._utils import URLPattern, get_environment_proxies

# ---------------------------------------------------------------------------
# Part 1 — PR-4: URLPattern & NO_PROXY Security Hardening
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr4_urlpattern_exact_host_beats_wildcard_priority() -> None:
    # Exact host MUST outrank wildcard; wildcard MUST still outrank scheme-only proxy.
    assert URLPattern("http://example.com") < URLPattern("all://*example.com")
    assert URLPattern("all://example.com") < URLPattern("all://*example.com")
    assert URLPattern("all://*example.com") < URLPattern("http://")

    def make_label_transport(label: str) -> httpx.MockTransport:
        return httpx.MockTransport(
            lambda _req: httpx.Response(200, text=label),
        )

    sync_mounts: dict[str, httpx.BaseTransport | None] = {
        "http://": make_label_transport("proxy"),
        "http://example.com": make_label_transport("direct"),
        "all://*example.com": make_label_transport("wildcard"),
    }
    with httpx.Client(mounts=sync_mounts) as sync_client:
        assert sync_client.get("http://example.com/").text == "direct"
        assert sync_client.get("http://sub.example.com/").text == "wildcard"
        assert sync_client.get("http://other.test/").text == "proxy"

    async_mounts: dict[str, httpx.AsyncBaseTransport | None] = {
        "http://": make_label_transport("proxy"),
        "http://example.com": make_label_transport("direct"),
        "all://*example.com": make_label_transport("wildcard"),
    }
    async with httpx.AsyncClient(mounts=async_mounts) as async_client:
        assert (await async_client.get("http://example.com/")).text == "direct"
        assert (await async_client.get("http://sub.example.com/")).text == "wildcard"
        assert (await async_client.get("http://other.test/")).text == "proxy"


@pytest.mark.anyio
async def test_pr4_urlpattern_cidr_matching_and_ipv6_no_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # IPv4 CIDR matching & specificity ordering
    cidr_16 = URLPattern("all://192.168.0.0/16")
    cidr_24 = URLPattern("all://192.168.1.0/24")
    exact_ip = URLPattern("all://192.168.1.5")

    assert cidr_16.matches(httpx.URL("http://192.168.1.5/")) is True
    assert cidr_16.matches(httpx.URL("http://10.0.0.1/")) is False
    assert cidr_24 < cidr_16
    assert exact_ip < cidr_24

    # IPv6 CIDR matching & canonical IPv6 equivalence
    v6_cidr = URLPattern("all://[2001:db8::]/32")
    assert v6_cidr.matches(httpx.URL("https://[2001:db8::1]/")) is True
    assert v6_cidr.matches(httpx.URL("https://[2001:db9::1]/")) is False

    v6_loopback = URLPattern("all://[::1]")
    assert v6_loopback.matches(httpx.URL("http://[0:0:0:0:0:0:0:1]/")) is True

    # Trailing slash is path, NOT CIDR
    trailing = URLPattern("http://127.0.0.1/")
    assert trailing.matches(httpx.URL("http://127.0.0.1/foo")) is True
    assert trailing.matches(httpx.URL("http://127.0.0.2/foo")) is False

    # NO_PROXY with IPv6 CIDR + bracketed IPv6 MUST parse cleanly in Sync & Async
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.internal:8080")
    monkeypatch.setenv("NO_PROXY", "::1/128,[::1],2001:db8::/32")
    proxies = get_environment_proxies()
    assert proxies["http://"] == "http://proxy.internal:8080"

    with httpx.Client() as sync_client:
        assert not sync_client.is_closed
    async with httpx.AsyncClient() as async_client:
        assert not async_client.is_closed


def test_pr4_urlpattern_all_scheme_default_port_matching() -> None:
    port_80 = URLPattern("all://example.com:80")
    assert port_80.matches(httpx.URL("http://example.com/")) is True
    assert port_80.matches(httpx.URL("https://example.com/")) is False

    port_443 = URLPattern("all://example.com:443")
    assert port_443.matches(httpx.URL("https://example.com/")) is True
    assert port_443.matches(httpx.URL("http://example.com/")) is False


def test_pr4_v2_red_team_ports_no_proxy_wildcards_and_invalid_cidr(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Explicit default port patterns reject non-default ports & outrank portless
    http_80 = URLPattern("http://example.com:80")
    http_any = URLPattern("http://example.com")
    assert http_80.matches(httpx.URL("http://example.com/")) is True
    assert http_80.matches(httpx.URL("http://example.com:8080/")) is False
    assert http_80 < http_any

    https_v6_443 = URLPattern("https://[::1]:443")
    https_v6_any = URLPattern("https://[::1]")
    assert https_v6_443.matches(httpx.URL("https://[::1]/")) is True
    assert https_v6_443.matches(httpx.URL("https://[::1]:8443/")) is False
    assert https_v6_443 < https_v6_any

    # 2. NO_PROXY host:port entries produce exact keys (NO '*' prefix!)
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.internal:8080")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1:8080,localhost:9000,[::1]:8080")
    proxies = get_environment_proxies()
    assert proxies["all://127.0.0.1:8080"] is None
    assert proxies["all://localhost:9000"] is None
    assert proxies["all://[::1]:8080"] is None
    assert "all://*127.0.0.1:8080" not in proxies
    assert "all://*localhost:9000" not in proxies
    assert (
        URLPattern("all://127.0.0.1:8080").matches(
            httpx.URL("http://evil.127.0.0.1:8080/")
        )
        is False
    )

    # 3. Non-IP domain host against IP & CIDR patterns + IPv4-mapped IPv6
    assert (
        URLPattern("all://192.168.0.0/16").matches(httpx.URL("http://example.com/"))
        is False
    )
    assert (
        URLPattern("all://127.0.0.1").matches(httpx.URL("http://example.com/")) is False
    )
    v4_mapped = URLPattern("all://[::ffff:127.0.0.1]")
    assert v4_mapped.matches(httpx.URL("http://[::ffff:127.0.0.1]/")) is True
    assert v4_mapped.matches(httpx.URL("http://[::ffff:7f00:1]/")) is True
    assert v4_mapped.matches(httpx.URL("http://127.0.0.1/")) is True
    assert v4_mapped.matches(httpx.URL("http://10.0.0.1/")) is False
    assert v4_mapped.matches(httpx.URL("http://[::1]/")) is False

    # 4. Invalid CIDR prefix lengths MUST raise ValueError
    with pytest.raises(ValueError):
        URLPattern("all://192.168.0.0/99")
    with pytest.raises(ValueError):
        URLPattern("all://[::1]/200")

    # 5. Wildcard boundaries, ordering, & NO_PROXY="*" / whitespace / uppercase
    dot_wild = URLPattern("all://*.example.com")
    star_wild = URLPattern("all://*example.com")
    assert dot_wild.matches(httpx.URL("http://sub.example.com/")) is True
    assert dot_wild.matches(httpx.URL("http://example.com/")) is False
    assert dot_wild.matches(httpx.URL("http://notexample.com/")) is False
    assert star_wild.matches(httpx.URL("http://sub.example.com/")) is True
    assert star_wild.matches(httpx.URL("http://example.com/")) is True
    assert star_wild.matches(httpx.URL("http://notexample.com/")) is False
    assert dot_wild < star_wild

    monkeypatch.setenv("NO_PROXY", "  LOCALHOST:9000 ,  ")
    proxies_upper = get_environment_proxies()
    assert proxies_upper["all://localhost:9000"] is None

    monkeypatch.setenv("NO_PROXY", "*")
    assert get_environment_proxies() == {}


# ---------------------------------------------------------------------------
# Part 2 — PR-5: URL Password Scrubbing in Repr, Logs & raise_for_status()
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr5_url_password_scrubbed_in_repr_logs_and_status_errors(
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret_pw = "TopSecretPass123"
    redir_pw = "RedirectSecret999"
    secret_url = f"https://alice:{secret_pw}@example.test/secret"
    expected_basic = "Basic YWxpY2U6VG9wU2VjcmV0UGFzczEyMw=="

    # Preserved contract: str(URL) keeps original credentials verbatim
    assert str(httpx.URL(secret_url)) == secret_url

    # Request.__repr__ MUST scrub password
    req_repr = repr(httpx.Request("GET", secret_url))
    assert "alice:[secure]@example.test" in req_repr
    assert secret_pw not in req_repr

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/secret":
            assert request.headers["Authorization"] == expected_basic
            return httpx.Response(200, text="authed-ok")
        if request.url.path == "/not-found":
            return httpx.Response(404, text="missing")
        if request.url.path == "/server-err":
            return httpx.Response(500, text="boom")
        return httpx.Response(
            302,
            headers={"Location": f"https://bob:{redir_pw}@other.test/next"},
        )

    # Sync: INFO logs + BasicAuth + 404/500/302 raise_for_status()
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="httpx"):
        with httpx.Client(
            transport=httpx.MockTransport(handler), follow_redirects=False
        ) as sync_client:
            ok_resp = sync_client.get(secret_url)
            assert ok_resp.status_code == 200
            assert ok_resp.text == "authed-ok"

            for path in ("/not-found", "/server-err"):
                err_resp = sync_client.get(
                    f"https://alice:{secret_pw}@example.test{path}"
                )
                with pytest.raises(httpx.HTTPStatusError) as exc_info:
                    err_resp.raise_for_status()
                msg = str(exc_info.value)
                assert "alice:[secure]@example.test" in msg
                assert secret_pw not in msg

            redir_resp = sync_client.get(
                f"https://alice:{secret_pw}@example.test/redir"
            )
            with pytest.raises(httpx.HTTPStatusError) as redir_exc:
                redir_resp.raise_for_status()
            redir_msg = str(redir_exc.value)
            assert secret_pw not in redir_msg
            assert redir_pw not in redir_msg

    sync_logs = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "alice:[secure]@example.test" in sync_logs
    assert secret_pw not in sync_logs

    # Async: INFO logs + BasicAuth + 404/500/302 raise_for_status()
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="httpx"):
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), follow_redirects=False
        ) as async_client:
            aok_resp = await async_client.get(secret_url)
            assert aok_resp.status_code == 200
            assert aok_resp.text == "authed-ok"

            for path in ("/not-found", "/server-err"):
                aerr_resp = await async_client.get(
                    f"https://alice:{secret_pw}@example.test{path}"
                )
                with pytest.raises(httpx.HTTPStatusError) as aexc_info:
                    aerr_resp.raise_for_status()
                amsg = str(aexc_info.value)
                assert "alice:[secure]@example.test" in amsg
                assert secret_pw not in amsg

            aredir_resp = await async_client.get(
                f"https://alice:{secret_pw}@example.test/redir"
            )
            with pytest.raises(httpx.HTTPStatusError) as aredir_exc:
                aredir_resp.raise_for_status()
            aredir_msg = str(aredir_exc.value)
            assert secret_pw not in aredir_msg
            assert redir_pw not in aredir_msg

    async_logs = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "alice:[secure]@example.test" in async_logs
    assert secret_pw not in async_logs
