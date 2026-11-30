from __future__ import annotations

import collections
import threading
import time

import httpx


def _make_conflict_cookies() -> httpx.Cookies:
    ck = httpx.Cookies()
    ck.set("sid", "v1", domain="a.example", path="/")
    ck.set("sid", "v2", domain="b.example", path="/")
    return ck


def test_pr44p_cookies_eq_never_raises_cookie_conflict() -> None:
    ck = _make_conflict_cookies()
    same_reordered = httpx.Cookies()
    same_reordered.set("sid", "v2", domain="b.example", path="/")
    same_reordered.set("sid", "v1", domain="a.example", path="/")

    diff_domain = httpx.Cookies()
    diff_domain.set("sid", "v1", domain="a.example", path="/")
    diff_domain.set("sid", "v2", domain="c.example", path="/")

    # Reflexive, symmetric, different-order, and unequal Cookies comparisons
    assert ck == ck
    assert ck == same_reordered
    assert same_reordered == ck
    assert ck != diff_domain
    assert ck != httpx.Cookies()
    assert httpx.Cookies() != ck

    # Comparing duplicate-name Cookies against flat Mappings returns False (no crash)
    assert ck != {"other": "x"}
    assert {"other": "x"} != ck
    assert ck != {"sid": "v1", "other": "x"}
    assert {"sid": "v1", "other": "x"} != ck
    assert ck != collections.UserDict({"sid": "v1", "other": "x"})

    # Non-mapping comparisons return False cleanly via NotImplemented
    assert (ck == "not-cookies") is False
    assert (ck == 123) is False


def test_pr44p_cookies_eq_unique_and_valueless_mappings() -> None:
    c1 = httpx.Cookies({"a": "1", "b": "2"})
    c2 = httpx.Cookies([("b", "2"), ("a", "1")])
    assert c1 == c2
    assert c1 == {"a": "1", "b": "2"}
    assert {"a": "1", "b": "2"} == c1
    assert c1 == collections.UserDict({"a": "1", "b": "2"})
    assert c1 != {"a": "1", "b": "3"}
    assert c1 != {"a": "1"}

    # Domain/path scoping distinguishes Cookies instances with same name/value
    d1 = httpx.Cookies()
    d1.set("k", "v", domain="a.example", path="/p1")
    d2 = httpx.Cookies()
    d2.set("k", "v", domain="a.example", path="/p2")
    assert d1 != d2
    assert d1 == {"k": "v"}

    # Valueless Set-Cookie (Cookie.value is None) matches flat {"flag": ""}
    resp = httpx.Response(
        200,
        headers=[("Set-Cookie", "flag; Path=/")],
        request=httpx.Request("GET", "https://example.com/"),
    )
    assert resp.cookies == {"flag": ""}
    assert {"flag": ""} == resp.cookies


def test_pr44p_cookies_eq_concurrent_cross_compare_no_deadlock() -> None:
    c1 = _make_conflict_cookies()
    c2 = _make_conflict_cookies()
    errors: list[BaseException] = []
    stop = threading.Event()

    def worker(left: httpx.Cookies, right: httpx.Cookies) -> None:
        try:
            while not stop.is_set():
                assert left == right
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)
            stop.set()

    t1 = threading.Thread(target=worker, args=(c1, c2))
    t2 = threading.Thread(target=worker, args=(c2, c1))
    t1.start()
    t2.start()
    time.sleep(0.15)
    stop.set()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)
    assert not t1.is_alive()
    assert not t2.is_alive()
    assert errors == []
