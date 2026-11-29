from __future__ import annotations

import sys
import threading
import time
from http.cookiejar import CookieJar

import httpx
from httpx._models import _cookie_jar_is_empty, _cookie_jar_lock, _scope_cookies_for_url


def test_pr40a_shared_client_concurrent_get_set_and_expire_no_dict_mutation_error() -> (
    None
):
    prev_interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:

        def handler(request: httpx.Request) -> httpx.Response:
            val = (
                "s=; Max-Age=0; Path=/"
                if request.url.path == "/expire"
                else "s=1; Path=/"
            )
            return httpx.Response(200, headers=[("Set-Cookie", val)])

        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            for i in range(150):
                client.get(f"https://exp{i}.example.com/set")
                client.get(f"https://exp{i}.example.com/expire")

            errors: list[BaseException] = []
            stop = threading.Event()

            def writer() -> None:
                try:
                    idx = 0
                    while not stop.is_set():
                        host = f"new{idx}.example.com"
                        client.get(f"https://{host}/set")
                        client.get(f"https://{host}/expire")
                        idx += 1
                except BaseException as exc:  # pragma: no cover
                    errors.append(exc)
                    stop.set()

            def reader() -> None:
                try:
                    while not stop.is_set():
                        client.get("https://other.example.com/expire")
                except BaseException as exc:  # pragma: no cover
                    errors.append(exc)
                    stop.set()

            threads = [
                threading.Thread(target=writer),
                threading.Thread(target=reader),
                threading.Thread(target=reader),
            ]
            for t in threads:
                t.start()
            time.sleep(0.35)
            stop.set()
            for t in threads:
                t.join(timeout=5.0)

            assert errors == []
    finally:
        sys.setswitchinterval(prev_interval)


def test_pr40a_concurrent_cookies_clear_and_delete_with_shared_client() -> None:
    prev_interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200, headers=[("Set-Cookie", "dup=1; Path=/"), ("Set-Cookie", "x=2")]
            )

        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            errors: list[BaseException] = []
            stop = threading.Event()

            def requester() -> None:
                try:
                    idx = 0
                    while not stop.is_set():
                        host = f"d{idx % 40}.example.com"
                        client.get(f"https://{host}/")
                        _ = client.cookies.get("x", domain=host)
                        idx += 1
                except BaseException as exc:  # pragma: no cover
                    errors.append(exc)
                    stop.set()

            def clearer() -> None:
                try:
                    idx = 0
                    while not stop.is_set():
                        client.cookies.clear(domain=f"d{idx % 40}.example.com")
                        client.cookies.delete("dup")
                        idx += 1
                except BaseException as exc:  # pragma: no cover
                    errors.append(exc)
                    stop.set()

            threads = [
                threading.Thread(target=requester),
                threading.Thread(target=requester),
                threading.Thread(target=clearer),
                threading.Thread(target=clearer),
            ]
            for t in threads:
                t.start()
            time.sleep(0.35)
            stop.set()
            for t in threads:
                t.join(timeout=5.0)

            assert errors == []
    finally:
        sys.setswitchinterval(prev_interval)


def test_pr40a_delete_handles_disappearing_cookie_and_lockless_jar() -> None:
    # 1. Simulate a custom CookieJar whose clear() raises KeyError during delete() loop
    class _RacyJar(CookieJar):
        def clear(
            self,
            domain: str | None = None,
            path: str | None = None,
            name: str | None = None,
        ) -> None:
            raise KeyError("already removed by another thread")

    racy_cookies = httpx.Cookies(_RacyJar())
    racy_cookies.set("dup", "1", domain="a.example")
    racy_cookies.delete("dup")  # Must swallow KeyError cleanly

    # 2. Custom CookieJar without _cookies_lock uses nullcontext cleanly
    class _LocklessJar(CookieJar):
        def __init__(self) -> None:
            super().__init__()
            self.__dict__.pop("_cookies_lock", None)

    lockless = _LocklessJar()
    with _cookie_jar_lock(lockless):
        assert _cookie_jar_is_empty(lockless) is True

    # 3. Cookies.update() copies safely under lock without mutating source
    src = httpx.Cookies({"a": "1"})
    dst = httpx.Cookies({"b": "2"})
    dst.update(src)
    assert dict(dst) == {"b": "2", "a": "1"}
    assert dict(src) == {"a": "1"}

    # 4. Custom CookieJar subclass exercises __bool__ locked iteration
    class _CustomJar(CookieJar):
        pass

    custom_cookies = httpx.Cookies(_CustomJar())
    assert bool(custom_cookies) is False
    custom_cookies.set("k", "v", domain="example.com")
    assert bool(custom_cookies) is True
    assert len(custom_cookies) == 1
    assert list(custom_cookies) == ["k"]
    assert "k=v" in repr(custom_cookies)


def test_pr40a_concurrent_clone_update_scope_and_inspect_under_lock() -> None:
    prev_interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, headers=[("Set-Cookie", "sid=1; Path=/")])

        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            client.cookies.set("global", "1")
            errors: list[BaseException] = []
            stop = threading.Event()

            def mutator() -> None:
                try:
                    idx = 0
                    while not stop.is_set():
                        host = f"m{idx % 30}.example.com"
                        client.get(f"https://{host}/")
                        client.cookies.clear(domain=host)
                        idx += 1
                except BaseException as exc:  # pragma: no cover
                    errors.append(exc)
                    stop.set()

            def inspector() -> None:
                try:
                    while not stop.is_set():
                        cloned = httpx.Cookies(client.cookies)
                        target = httpx.Cookies()
                        target.update(client.cookies)
                        _scope_cookies_for_url(client.cookies, "https://a.example.com/")
                        _ = len(client.cookies)
                        _ = list(client.cookies)
                        _ = repr(client.cookies)
                        assert isinstance(cloned, httpx.Cookies)
                except BaseException as exc:  # pragma: no cover
                    errors.append(exc)
                    stop.set()

            threads = [
                threading.Thread(target=mutator),
                threading.Thread(target=mutator),
                threading.Thread(target=inspector),
                threading.Thread(target=inspector),
            ]
            for t in threads:
                t.start()
            time.sleep(0.35)
            stop.set()
            for t in threads:
                t.join(timeout=5.0)

            assert errors == []
    finally:
        sys.setswitchinterval(prev_interval)
