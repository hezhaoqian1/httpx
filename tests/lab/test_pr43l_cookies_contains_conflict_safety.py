from __future__ import annotations

import http.cookiejar
import threading

import pytest

import httpx


def test_pr43l_cookies_contains_handles_multi_domain_multi_path_and_non_str() -> None:
    cookies = httpx.Cookies()
    cookies.set("sid", "v1", domain="a.example.com", path="/")
    cookies.set("sid", "v2", domain="b.example.com", path="/")
    cookies.set("pref", "p1", domain="a.example.com", path="/app1")
    cookies.set("pref", "p2", domain="a.example.com", path="/app2")

    # Membership MUST return bool without raising CookieConflict
    assert ("sid" in cookies) is True
    assert ("pref" in cookies) is True
    assert ("sid" in cookies.keys()) is True
    assert ("missing" in cookies) is False
    assert ("missing" in cookies.keys()) is False

    # Non-string keys safely return False
    for non_str in (123, None, b"sid"):
        key: object = non_str
        assert (key in cookies) is False

    # __getitem__ / get() MUST still raise CookieConflict when ambiguous
    with pytest.raises(httpx.CookieConflict):
        _ = cookies["sid"]
    with pytest.raises(httpx.CookieConflict):
        cookies.get("pref")

    # Valueless cookie (Set-Cookie: flag) is detected as present
    req = httpx.Request("GET", "https://a.example.com/")
    resp = httpx.Response(200, request=req, headers=[("Set-Cookie", "flag")])
    cookies.extract_cookies(resp)
    assert ("flag" in cookies) is True

    # Custom CookieJar subclass falls back to locked iteration cleanly
    class _CustomJar(http.cookiejar.CookieJar):
        pass

    custom_cookies = httpx.Cookies(_CustomJar())
    custom_cookies.set("alpha", "1", domain="a.example.com")
    custom_cookies.set("alpha", "2", domain="b.example.com")
    assert ("alpha" in custom_cookies) is True
    assert ("missing" in custom_cookies) is False


def test_pr43l_cookies_contains_thread_safe_under_concurrent_mutations() -> None:
    cookies = httpx.Cookies()
    cookies.set("keep", "1", domain="a.example.com")
    cookies.set("keep", "2", domain="b.example.com")
    errors: list[BaseException] = []
    start = threading.Barrier(2)

    def _writer() -> None:
        try:
            start.wait(timeout=5.0)
            for i in range(300):
                cookies.set(f"k{i % 20}", str(i), domain=f"d{i % 3}.example.com")
                if i % 5 == 0:
                    cookies.delete(f"k{(i - 5) % 20}", domain=f"d{i % 3}.example.com")
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    def _reader() -> None:
        try:
            start.wait(timeout=5.0)
            for _ in range(300):
                assert ("keep" in cookies) is True
                _ = "k10" in cookies
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    t1 = threading.Thread(target=_writer)
    t2 = threading.Thread(target=_reader)
    t1.start()
    t2.start()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)
    assert errors == []
