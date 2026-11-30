import http
import http.cookiejar
import sys
import threading
import time

import pytest

import httpx


def test_cookies():
    cookies = httpx.Cookies({"name": "value"})
    assert cookies["name"] == "value"
    assert "name" in cookies
    assert len(cookies) == 1
    assert dict(cookies) == {"name": "value"}
    assert bool(cookies) is True

    del cookies["name"]
    assert "name" not in cookies
    assert len(cookies) == 0
    assert dict(cookies) == {}
    assert bool(cookies) is False


def test_cookies_update():
    cookies = httpx.Cookies()
    more_cookies = httpx.Cookies()
    more_cookies.set("name", "value", domain="example.com")

    cookies.update(more_cookies)
    assert dict(cookies) == {"name": "value"}
    assert cookies.get("name", domain="example.com") == "value"


def test_cookies_with_domain():
    cookies = httpx.Cookies()
    cookies.set("name", "value", domain="example.com")
    cookies.set("name", "value", domain="example.org")

    with pytest.raises(httpx.CookieConflict):
        cookies["name"]

    cookies.clear(domain="example.com")
    assert len(cookies) == 1


def test_cookies_with_domain_and_path():
    cookies = httpx.Cookies()
    cookies.set("name", "value", domain="example.com", path="/subpath/1")
    cookies.set("name", "value", domain="example.com", path="/subpath/2")
    cookies.clear(domain="example.com", path="/subpath/1")
    assert len(cookies) == 1
    cookies.delete("name", domain="example.com", path="/subpath/2")
    assert len(cookies) == 0


def test_multiple_set_cookie():
    jar = http.cookiejar.CookieJar()
    headers = [
        (
            b"Set-Cookie",
            b"1P_JAR=2020-08-09-18; expires=Tue, 08-Sep-2099 18:33:35 GMT; "
            b"path=/; domain=.example.org; Secure",
        ),
        (
            b"Set-Cookie",
            b"NID=204=KWdXOuypc86YvRfBSiWoW1dEXfSl_5qI7sxZY4umlk4J35yNTeNEkw15"
            b"MRaujK6uYCwkrtjihTTXZPp285z_xDOUzrdHt4dj0Z5C0VOpbvdLwRdHatHAzQs7"
            b"7TsaiWY78a3qU9r7KP_RbSLvLl2hlhnWFR2Hp5nWKPsAcOhQgSg; expires=Mon, "
            b"08-Feb-2099 18:33:35 GMT; path=/; domain=.example.org; HttpOnly",
        ),
    ]
    request = httpx.Request("GET", "https://www.example.org")
    response = httpx.Response(200, request=request, headers=headers)

    cookies = httpx.Cookies(jar)
    cookies.extract_cookies(response)

    assert len(cookies) == 2


def test_cookies_can_be_a_list_of_tuples():
    cookies_val = [("name1", "val1"), ("name2", "val2")]

    cookies = httpx.Cookies(cookies_val)

    assert len(cookies.items()) == 2
    for k, v in cookies_val:
        assert cookies[k] == v


def test_cookies_repr():
    cookies = httpx.Cookies()
    cookies.set(name="foo", value="bar", domain="http://blah.com")
    cookies.set(name="fizz", value="buzz", domain="http://hello.com")

    assert repr(cookies) == (
        "<Cookies[<Cookie foo=bar for http://blah.com />,"
        " <Cookie fizz=buzz for http://hello.com />]>"
    )


def test_cookies_concurrent_access_thread_safety() -> None:
    prev_interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, headers=[("Set-Cookie", "sid=1; Path=/")])

        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            for i in range(120):
                client.cookies.set("seed", str(i), domain=f"seed{i}.example.com")

            errors: list[BaseException] = []
            stop = threading.Event()

            def writer() -> None:
                try:
                    while not stop.is_set():
                        for idx in range(40):
                            client.cookies.set(
                                "tmp", str(idx), domain=f"d{idx}.example.com"
                            )
                        for idx in range(40):
                            if stop.is_set():  # pragma: no cover
                                break
                            try:
                                client.cookies.clear(domain=f"d{idx}.example.com")
                            except KeyError:  # pragma: no cover
                                pass
                except BaseException as exc:  # pragma: no cover
                    errors.append(exc)
                    stop.set()

            def deleter() -> None:
                try:
                    idx = 0
                    while not stop.is_set():
                        host = f"del{idx % 5}.example.com"
                        client.cookies.set("dup", str(idx), domain=host)
                        client.cookies.delete("dup")
                        idx += 1
                except BaseException as exc:  # pragma: no cover
                    errors.append(exc)
                    stop.set()

            def requester() -> None:
                try:
                    idx = 0
                    while not stop.is_set():
                        client.cookies.set_cookie_header(
                            httpx.Request("GET", "https://other.example.com/")
                        )
                        if idx % 10 == 0:
                            client.get(f"https://d{idx % 40}.example.com/")
                        idx += 1
                except BaseException as exc:  # pragma: no cover
                    errors.append(exc)
                    stop.set()

            def reader() -> None:
                try:
                    idx = 0
                    while not stop.is_set():
                        _ = client.cookies.get("dup", domain=f"d{idx % 40}.example.com")
                        _ = len(client.cookies)
                        _ = list(client.cookies)
                        _ = bool(client.cookies)
                        _ = repr(client.cookies)
                        cloned = httpx.Cookies(client.cookies)
                        target = httpx.Cookies()
                        target.update(client.cookies)
                        assert isinstance(cloned, httpx.Cookies)
                        idx += 1
                except BaseException as exc:  # pragma: no cover
                    errors.append(exc)
                    stop.set()

            threads = [
                threading.Thread(target=writer),
                threading.Thread(target=writer),
                threading.Thread(target=deleter),
                threading.Thread(target=deleter),
                threading.Thread(target=requester),
                threading.Thread(target=requester),
                threading.Thread(target=reader),
            ]
            for thread in threads:
                thread.start()
            time.sleep(0.35)
            stop.set()
            for thread in threads:
                thread.join(timeout=5.0)
                assert not thread.is_alive()

            assert errors == []
    finally:
        sys.setswitchinterval(prev_interval)


def test_cookies_concurrent_cross_jar_update_and_clone_no_deadlock() -> None:
    prev_interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        cookies_a = httpx.Cookies({"a": "1"})
        cookies_b = httpx.Cookies({"b": "2"})
        errors: list[BaseException] = []
        stop = threading.Event()

        def worker(src: httpx.Cookies, dst: httpx.Cookies) -> None:
            try:
                idx = 0
                while not stop.is_set():
                    dst.update(src)
                    dst.update(src.jar)
                    cloned = httpx.Cookies(src)
                    assert isinstance(cloned, httpx.Cookies)
                    src.set(f"k{idx % 5}", str(idx), domain="example.com")
                    idx += 1
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)
                stop.set()

        t1 = threading.Thread(target=worker, args=(cookies_a, cookies_b))
        t2 = threading.Thread(target=worker, args=(cookies_b, cookies_a))
        t1.start()
        t2.start()
        time.sleep(0.3)
        stop.set()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)

        assert not t1.is_alive()
        assert not t2.is_alive()
        assert errors == []
    finally:
        sys.setswitchinterval(prev_interval)


def test_cookies_lockless_custom_cookie_jar() -> None:
    class _LocklessCookieJar(http.cookiejar.CookieJar):
        def __init__(self) -> None:
            super().__init__()
            self.__dict__.pop("_cookies_lock", None)

        def set_cookie(self, cookie: http.cookiejar.Cookie) -> None:
            by_domain: dict[str, dict[str, dict[str, http.cookiejar.Cookie]]] = (
                self.__dict__["_cookies"]
            )
            by_path = by_domain.setdefault(cookie.domain, {})
            by_name = by_path.setdefault(cookie.path, {})
            by_name[cookie.name] = cookie

    lockless_jar = _LocklessCookieJar()
    cookies = httpx.Cookies(lockless_jar)
    assert bool(cookies) is False
    assert len(cookies) == 0
    assert list(cookies) == []
    assert repr(cookies) == "<Cookies[]>"

    cookies.set("k", "v", domain="example.com", path="/p")
    assert bool(cookies) is True
    assert len(cookies) == 1
    assert list(cookies) == ["k"]
    assert cookies.get("k") == "v"
    assert cookies.get("k", domain="example.com", path="/p") == "v"
    assert cookies.get("k", domain="example.com", path="/other") is None
    assert cookies.get("missing", "fallback") == "fallback"
    assert "k=v" in repr(cookies)

    cloned = httpx.Cookies(cookies)
    assert dict(cloned) == {"k": "v"}

    dst = httpx.Cookies()
    dst.update(cookies)
    dst.update(lockless_jar)
    assert dict(dst) == {"k": "v"}

    cookies.update({"x": "1"})
    assert len(cookies) == 2
    cookies.delete("x")
    assert len(cookies) == 1
    cookies.delete("k", domain="example.com", path="/p")
    assert len(cookies) == 0

    cookies.set("z", "9", domain="example.org")
    cookies.clear()
    assert bool(cookies) is False


def test_cookies_delete_swallows_concurrent_keyerror() -> None:
    class _RacyCookieJar(http.cookiejar.CookieJar):
        def clear(
            self,
            domain: str | None = None,
            path: str | None = None,
            name: str | None = None,
        ) -> None:
            raise KeyError("already removed by another thread")

    cookies = httpx.Cookies(_RacyCookieJar())
    cookies.set("dup", "1", domain="a.example")
    cookies.delete("dup")
