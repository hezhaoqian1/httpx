from __future__ import annotations

import typing
from http.cookiejar import CookieJar

import pytest

import httpx
from httpx._client import UseClientDefault
from httpx._config import Timeout
from httpx._types import HeaderTypes, QueryParamTypes, TimeoutTypes


class _SubQueryParams(httpx.QueryParams):
    pass


class _SubHeaders(httpx.Headers):
    pass


class _SubURL(httpx.URL):
    pass


class _SubTimeout(Timeout):
    pass


class _SubCookies(httpx.Cookies):
    pass


class _SubCookieJar(CookieJar):
    pass


def _echo_handler(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "url": str(request.url),
            "headers": dict(request.headers),
            "timeout": request.extensions.get("timeout"),
        },
    )


# ---------------------------------------------------------------------------
# 1. _merge_queryparams() Fast Path, Immutability & Subclass Contracts
# ---------------------------------------------------------------------------


def test_pr27b_merge_queryparams_contracts_and_subclasses() -> None:
    with httpx.Client(trust_env=False) as c:
        assert c._merge_queryparams(None) is None
        assert c._merge_queryparams({}) == {}
        assert c._merge_queryparams("") == ""

        qp = httpx.QueryParams({"a": "1", "b": "2"})
        # Exact immutable QueryParams returned directly when client.params is empty
        assert c._merge_queryparams(qp) is qp

        # Dict / subclass converted to plain QueryParams
        merged_dict = c._merge_queryparams({"a": "1", "b": "2"})
        assert type(merged_dict) is httpx.QueryParams
        assert merged_dict == qp

        sub_qp = _SubQueryParams("a=1")
        merged_sub = c._merge_queryparams(sub_qp)
        assert type(merged_sub) is httpx.QueryParams
        assert merged_sub == httpx.QueryParams("a=1")

        # Empty params={} still clears existing URL query string, None keeps it
        req_keep = c.build_request("GET", "https://example.com/?old=1")
        assert str(req_keep.url) == "https://example.com/?old=1"
        req_clear = c.build_request("GET", "https://example.com/?old=1", params={})
        assert str(req_clear.url) == "https://example.com/"
        req_clear_qp = c.build_request(
            "GET", "https://example.com/?old=1", params=httpx.QueryParams()
        )
        assert str(req_clear_qp.url) == "https://example.com/"

    # Non-empty client.params
    with httpx.Client(params={"c": "3"}, trust_env=False) as c_with:
        assert c_with._merge_queryparams(None) is c_with.params
        assert c_with._merge_queryparams({}) is c_with.params

        merged = c_with._merge_queryparams({"a": "1"})
        assert type(merged) is httpx.QueryParams
        assert merged == httpx.QueryParams("c=3&a=1")
        # Client params must remain unmutated
        assert c_with.params == httpx.QueryParams("c=3")

    # Subclass overriding @property def params with a QueryParams subclass
    class _SubParamsClient(httpx.Client):
        @property
        def params(self) -> httpx.QueryParams:
            return _SubQueryParams("base=1")

        @params.setter
        def params(self, value: QueryParamTypes) -> None:
            self._params = _SubQueryParams(value)

    with _SubParamsClient(trust_env=False) as sc:
        sc.params = "base=1"
        m_none = sc._merge_queryparams(None)
        assert type(m_none) is httpx.QueryParams
        assert m_none == httpx.QueryParams("base=1")
        m_add = sc._merge_queryparams({"extra": "2"})
        assert type(m_add) is httpx.QueryParams
        assert m_add == httpx.QueryParams("base=1&extra=2")


# ---------------------------------------------------------------------------
# 2. _merge_headers() Fast Path, No-Aliasing, Encoding & Subclass Contracts
# ---------------------------------------------------------------------------


def test_pr27b_merge_headers_contracts_aliasing_and_encodings() -> None:
    with httpx.Client(headers={"X-Client": "c"}, trust_env=False) as c:
        # None & empty dict return fresh mutable copies (zero aliasing)
        h_none = c._merge_headers(None)
        assert isinstance(h_none, httpx.Headers)
        assert h_none is not c.headers
        h_none["X-Mut"] = "1"
        assert "x-mut" not in c.headers

        h_empty = c._merge_headers({})
        assert isinstance(h_empty, httpx.Headers)
        assert h_empty is not c.headers
        h_empty["X-Mut2"] = "2"
        assert "x-mut2" not in c.headers

        # Non-colliding ASCII dict fast path
        h_add = c._merge_headers({"X-Req": "1", "X-Two": "2"})
        assert isinstance(h_add, httpx.Headers)
        assert h_add["x-client"] == "c"
        assert h_add["x-req"] == "1"
        assert h_add["x-two"] == "2"
        assert "x-req" not in c.headers

        # Colliding ASCII dict fast path (case-insensitive replacement + multi-case dup)
        h_col = c._merge_headers({"user-agent": "custom-ua", "x-d": "1", "X-D": "2"})
        assert isinstance(h_col, httpx.Headers)
        assert h_col["user-agent"] == "custom-ua"
        assert h_col.get_list("x-d") == ["1", "2"]
        assert c.headers["user-agent"] != "custom-ua"

        # Non-ASCII str (raises UnicodeEncodeError), bytes dict, list, invalid value
        with pytest.raises(UnicodeEncodeError):
            c._merge_headers({"X-U": "café"})

        h_bytes = c._merge_headers({b"X-B": b"1", b"X-U": "café".encode()})
        assert isinstance(h_bytes, httpx.Headers)
        assert h_bytes["x-b"] == "1"
        assert h_bytes["x-u"] == "café"
        assert h_bytes.encoding == "utf-8"

        h_list = c._merge_headers([("X-L", "a"), ("X-L", "b")])
        assert isinstance(h_list, httpx.Headers)
        assert h_list.get_list("x-l") == ["a", "b"]

        with pytest.raises(TypeError):
            c._merge_headers({"X-Bad": 123})  # type: ignore[arg-type]

    # Client with inferred iso-8859-1 header: collision resets cached encoding
    with httpx.Client(trust_env=False) as c_lat:
        c_lat._headers = httpx.Headers([(b"X-Lat", b"\xe9")])
        assert c_lat.headers.encoding == "iso-8859-1"
        h_keep = c_lat._merge_headers({"X-Other": "ascii"})
        assert isinstance(h_keep, httpx.Headers)
        assert h_keep.encoding == "iso-8859-1"
        h_replace = c_lat._merge_headers({"X-Lat": "ascii"})
        assert isinstance(h_replace, httpx.Headers)
        assert h_replace.encoding == "ascii"

    # Client with explicit ASCII-compatible encoding (utf-8) preserves explicit flag
    with httpx.Client(trust_env=False) as c_exp_utf8:
        c_exp_utf8.headers.encoding = "utf-8"
        h_exp = c_exp_utf8._merge_headers({"User-Agent": "ua2"})
        assert isinstance(h_exp, httpx.Headers)
        assert h_exp._explicit_encoding is True
        assert h_exp.encoding == "utf-8"
        h_exp_u = c_exp_utf8._merge_headers({"X-U": "café"})
        assert isinstance(h_exp_u, httpx.Headers)
        assert h_exp_u["x-u"] == "café"
        assert h_exp_u.encoding == "utf-8"

    # Client with explicit non-ASCII encoding (utf-16) falls back cleanly
    with httpx.Client(trust_env=False) as c_u16:
        c_u16._headers = httpx.Headers({"X-A": "1"}, encoding="utf-16")
        h_u16 = c_u16._merge_headers({"X-B": "2"})
        assert isinstance(h_u16, httpx.Headers)
        assert h_u16.encoding == "utf-16"
        assert h_u16["x-a"] == "1"
        assert h_u16["x-b"] == "2"

    # Client subclass returning Headers subclass
    class _SubHeadersClient(httpx.Client):
        @property
        def headers(self) -> httpx.Headers:
            return _SubHeaders({"X-Sub": "yes"})

        @headers.setter
        def headers(self, value: HeaderTypes) -> None:
            self._headers = _SubHeaders(value)

    with _SubHeadersClient(trust_env=False) as c_sub:
        h_sub = c_sub._merge_headers({"X-Req": "1"})
        assert isinstance(h_sub, httpx.Headers)
        assert h_sub["x-sub"] == "yes"
        assert h_sub["x-req"] == "1"


# ---------------------------------------------------------------------------
# 3. _merge_url() Fast Path, PR-19A / PR-22C Guards & Subclass Contracts
# ---------------------------------------------------------------------------


def test_pr27b_merge_url_fastpath_security_and_subclasses() -> None:
    # Fast path across clean relative paths, queries, %2F, colons, non-ASCII
    with httpx.Client(
        base_url="https://api.example.com/base%2Fpath?v=1", trust_env=False
    ) as c:
        assert (
            str(c._merge_url("/v1/items"))
            == "https://api.example.com/base%2Fpath/v1/items?v=1"
        )
        assert str(c._merge_url("/")) == "https://api.example.com/base%2Fpath/?v=1"
        assert (
            str(c._merge_url("/v1/items?x=2"))
            == "https://api.example.com/base%2Fpath/v1/items?x=2"
        )
        assert (
            str(c._merge_url("/v1/items?"))
            == "https://api.example.com/base%2Fpath/v1/items?"
        )
        assert (
            str(c._merge_url("/testing:123"))
            == "https://api.example.com/base%2Fpath/testing:123?v=1"
        )
        assert (
            str(c._merge_url("/café"))
            == "https://api.example.com/base%2Fpath/caf%C3%A9?v=1"
        )
        # Fallback: fragment on relative URL, dot segments, scheme-relative, absolute
        assert (
            str(c._merge_url("/v1#frag"))
            == "https://api.example.com/base%2Fpath/v1?v=1#frag"
        )
        assert str(c._merge_url("/../escape")) == "https://api.example.com/escape?v=1"
        assert str(c._merge_url("//other.example/p")) == "https://other.example/p"
        assert (
            str(c._merge_url("http://other.example/abs")) == "http://other.example/abs"
        )
        assert (
            str(c._merge_url(httpx.URL("http://other.example/u")))
            == "http://other.example/u"
        )
        # PR-22C hostless schemed & schemeless-authority guards intact
        assert str(c._merge_url("https:///only-path")) == "https:/only-path"
        assert str(c._merge_url("//:8080/x")) == "//:8080/x"

    # Base URL without query (plain path) + empty query base_url
    with httpx.Client(base_url="https://api.example.com", trust_env=False) as c_plain:
        assert (
            str(c_plain._merge_url("/v1/items")) == "https://api.example.com/v1/items"
        )
        assert (
            str(c_plain._merge_url("/v1/items.json"))
            == "https://api.example.com/v1/items.json"
        )
        with pytest.raises(httpx.InvalidURL):
            c_plain._merge_url("/" + "a" * 70_000)

    # Base URL with fragment MUST strip fragment when relative URL has none (PR-19A)
    with httpx.Client(
        base_url="https://api.example.com/api#base-frag", trust_env=False
    ) as c_frag:
        assert str(c_frag._merge_url("/v1")) == "https://api.example.com/api/v1"

    # Empty base_url falls back cleanly on relative URL
    with httpx.Client(trust_env=False) as c_nobase:
        assert str(c_nobase._merge_url("/v1/items")) == "/v1/items"

    # Subclass returning URL subclass from base_url & _merge_url
    class _SubURLClient(httpx.Client):
        @property
        def base_url(self) -> httpx.URL:
            return _SubURL("https://sub.example.com/api/")

        @base_url.setter
        def base_url(self, value: httpx.URL | str) -> None:
            self._base_url = _SubURL(value)

        def _merge_url(self, url: httpx.URL | str) -> httpx.URL:
            return _SubURL(str(super()._merge_url(url)))

    with _SubURLClient(trust_env=False) as c_sub_url:
        c_sub_url.base_url = "https://sub.example.com/api/"
        req = c_sub_url.build_request("GET", "/items", params={"k": "v"})
        assert str(req.url) == "https://sub.example.com/api/items?k=v"


# ---------------------------------------------------------------------------
# 4. _merge_cookies(), extensions/timeout, _set_timeout(), _build_request_auth()
# ---------------------------------------------------------------------------


def test_pr27b_cookies_timeout_auth_and_extensions_contracts() -> None:
    # _merge_cookies: empty, populated, per-request isolation, custom Cookies/CookieJar
    with httpx.Client(trust_env=False) as c_empty:
        assert c_empty._merge_cookies(None) is None
        assert c_empty._merge_cookies({}) == {}
        per_req = c_empty._merge_cookies({"a": "1"})
        assert isinstance(per_req, httpx.Cookies)
        assert per_req["a"] == "1"
        assert len(c_empty.cookies) == 0

    with httpx.Client(cookies={"c": "1"}, trust_env=False) as c_pop:
        assert c_pop._merge_cookies(None) is c_pop.cookies
        merged_c = c_pop._merge_cookies({"r": "2"})
        assert isinstance(merged_c, httpx.Cookies)
        assert merged_c["c"] == "1"
        assert merged_c["r"] == "2"
        assert "r" not in c_pop.cookies

    # Custom Cookies subclass & custom CookieJar subclass fallback (empty + non-empty)
    with httpx.Client(trust_env=False) as c_custom_jar:
        c_custom_jar._cookies = _SubCookies()
        assert c_custom_jar._merge_cookies(None) is None
        c_custom_jar._cookies.set("k", "v")
        assert c_custom_jar._merge_cookies(None) is c_custom_jar._cookies

        jar_sub = _SubCookieJar()
        c_custom_jar._cookies = httpx.Cookies(jar_sub)
        assert c_custom_jar._merge_cookies(None) is None
        c_custom_jar._cookies.set("j", "1")
        assert c_custom_jar._merge_cookies(None) is c_custom_jar._cookies

    # build_request extensions & timeout (no aliasing, caller dict unmutated)
    with httpx.Client(timeout=7.5, trust_env=False) as c_to:
        r_default = c_to.build_request("GET", "https://example.com/")
        assert r_default.extensions["timeout"] == {
            "connect": 7.5,
            "read": 7.5,
            "write": 7.5,
            "pool": 7.5,
        }
        r_default.extensions["timeout"]["read"] = 999.0
        assert c_to.timeout.read == 7.5

        r_fresh_ucd = c_to.build_request(
            "GET", "https://example.com/", timeout=UseClientDefault()
        )
        assert r_fresh_ucd.extensions["timeout"]["read"] == 7.5

        r_override = c_to.build_request("GET", "https://example.com/", timeout=2.0)
        assert r_override.extensions["timeout"]["connect"] == 2.0

        caller_ext: dict[str, typing.Any] = {"trace": "ok"}
        r_ext_no_to = c_to.build_request(
            "GET", "https://example.com/", extensions=caller_ext
        )
        assert "timeout" not in caller_ext
        assert r_ext_no_to.extensions["trace"] == "ok"
        assert r_ext_no_to.extensions["timeout"]["connect"] == 7.5

        r_ext_with_to = c_to.build_request(
            "GET",
            "https://example.com/",
            extensions={
                "timeout": {"connect": 1.0, "read": 2.0, "write": 3.0, "pool": 4.0}
            },
        )
        assert r_ext_with_to.extensions["timeout"]["read"] == 2.0

        # _set_timeout on raw Request (absent vs already present)
        raw_req = httpx.Request("GET", "https://example.com/")
        c_to._set_timeout(raw_req)
        assert raw_req.extensions["timeout"]["connect"] == 7.5
        raw_req.extensions["timeout"]["connect"] = 42.0
        c_to._set_timeout(raw_req)
        assert raw_req.extensions["timeout"]["connect"] == 42.0

    # _set_timeout with Timeout subclass fallback
    class _SubTimeoutClient(httpx.Client):
        @property
        def timeout(self) -> Timeout:
            return _SubTimeout(3.0)

        @timeout.setter
        def timeout(self, value: TimeoutTypes) -> None:
            self._timeout = _SubTimeout(value)

    with _SubTimeoutClient(trust_env=False) as c_sub_to:
        c_sub_to.timeout = 3.0
        raw_req2 = httpx.Request("GET", "https://example.com/")
        c_sub_to._set_timeout(raw_req2)
        assert raw_req2.extensions["timeout"]["connect"] == 3.0

    # _build_request_auth: USE_CLIENT_DEFAULT, fresh UseClientDefault(), explicit, URL
    with httpx.Client(auth=("cu", "cp"), trust_env=False) as c_auth:
        req_plain = httpx.Request("GET", "https://example.com/")
        assert c_auth._build_request_auth(req_plain) is c_auth.auth
        assert c_auth._build_request_auth(req_plain, UseClientDefault()) is c_auth.auth
        explicit_auth = c_auth._build_request_auth(req_plain, ("u", "p"))
        assert isinstance(explicit_auth, httpx.BasicAuth)
        req_userinfo = httpx.Request("GET", "https://uu:pp@example.com/")
        url_auth = c_auth._build_request_auth(req_userinfo, None)
        assert isinstance(url_auth, httpx.BasicAuth)


# ---------------------------------------------------------------------------
# 5. _transport_for_url(), Mounts & Full Sync/Async Parity
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pr27b_sync_async_parity_mounts_and_client_get() -> None:
    def _mounted_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"mount": "hit", "url": str(request.url)})

    # Empty mounts fast path + Client.get / AsyncClient.get parity
    with httpx.Client(
        base_url="https://api.example.com",
        params={"shared": "1"},
        headers={"X-Shared": "s"},
        transport=httpx.MockTransport(_echo_handler),
        trust_env=False,
    ) as sc:
        sr = sc.get("/v1/items", params={"a": "2"}, headers={"X-Req": "r"})
        sr_ucd = sc.send(
            sc.build_request("GET", "/v1/items"), follow_redirects=UseClientDefault()
        )
        assert sr_ucd.status_code == 200

    async with httpx.AsyncClient(
        base_url="https://api.example.com",
        params={"shared": "1"},
        headers={"X-Shared": "s"},
        transport=httpx.MockTransport(_echo_handler),
        trust_env=False,
    ) as ac:
        ar = await ac.get("/v1/items", params={"a": "2"}, headers={"X-Req": "r"})
        ar_ucd = await ac.send(
            ac.build_request("GET", "/v1/items"), follow_redirects=UseClientDefault()
        )
        assert ar_ucd.status_code == 200

    assert sr.json() == ar.json()
    assert sr.json()["url"] == "https://api.example.com/v1/items?shared=1&a=2"
    assert sr.json()["headers"]["x-shared"] == "s"
    assert sr.json()["headers"]["x-req"] == "r"

    # Non-empty mounts: matching transport, None passthrough, and unmatched fallback
    s_default = httpx.MockTransport(_echo_handler)
    s_mounted = httpx.MockTransport(_mounted_handler)
    with httpx.Client(
        transport=s_default,
        mounts={
            "https://mounted.example": s_mounted,
            "https://passthrough.example": None,
        },
        trust_env=False,
    ) as sc_m:
        assert (
            sc_m._transport_for_url(httpx.URL("https://mounted.example/a")) is s_mounted
        )
        assert (
            sc_m._transport_for_url(httpx.URL("https://passthrough.example/a"))
            is s_default
        )
        assert (
            sc_m._transport_for_url(httpx.URL("https://other.example/a")) is s_default
        )
        assert sc_m.get("https://mounted.example/a").json()["mount"] == "hit"

    a_default = httpx.MockTransport(_echo_handler)
    a_mounted = httpx.MockTransport(_mounted_handler)
    async with httpx.AsyncClient(
        transport=a_default,
        mounts={
            "https://mounted.example": a_mounted,
            "https://passthrough.example": None,
        },
        trust_env=False,
    ) as ac_m:
        assert (
            ac_m._transport_for_url(httpx.URL("https://mounted.example/a")) is a_mounted
        )
        assert (
            ac_m._transport_for_url(httpx.URL("https://passthrough.example/a"))
            is a_default
        )
        assert (
            ac_m._transport_for_url(httpx.URL("https://other.example/a")) is a_default
        )
        assert (await ac_m.get("https://mounted.example/a")).json()["mount"] == "hit"
