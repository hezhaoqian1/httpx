from __future__ import annotations

import collections.abc
import inspect
import subprocess
import sys

import pytest

import httpx
import httpx._exceptions

# ---------------------------------------------------------------------------
# 1. Client vs AsyncClient Public Signature Parity (inspect.signature)
# ---------------------------------------------------------------------------


def _split_signature(
    fn: object,
) -> tuple[
    list[tuple[str, inspect._ParameterKind, object]],
    dict[str, tuple[inspect._ParameterKind, object]],
]:
    assert callable(fn)
    sig = inspect.signature(fn)
    ordered: list[tuple[str, inspect._ParameterKind, object]] = [
        (p.name, p.kind, p.default)
        for p in sig.parameters.values()
        if p.kind is not inspect.Parameter.KEYWORD_ONLY
    ]
    kwonly: dict[str, tuple[inspect._ParameterKind, object]] = {
        p.name: (p.kind, p.default)
        for p in sig.parameters.values()
        if p.kind is inspect.Parameter.KEYWORD_ONLY
    }
    return ordered, kwonly


@pytest.mark.parametrize(
    ("sync_name", "async_name", "async_is_coro"),
    [
        ("__init__", "__init__", False),
        ("request", "request", True),
        ("stream", "stream", False),
        ("send", "send", True),
        ("build_request", "build_request", False),
        ("get", "get", True),
        ("options", "options", True),
        ("head", "head", True),
        ("post", "post", True),
        ("put", "put", True),
        ("patch", "patch", True),
        ("delete", "delete", True),
        ("close", "aclose", True),
    ],
)
def test_compat_client_and_async_client_signature_parity(
    sync_name: str,
    async_name: str,
    async_is_coro: bool,
) -> None:
    sync_fn = getattr(httpx.Client, sync_name)
    async_fn = getattr(httpx.AsyncClient, async_name)

    sync_pos, sync_kw = _split_signature(sync_fn)
    async_pos, async_kw = _split_signature(async_fn)

    assert sync_pos == async_pos
    assert sync_kw == async_kw

    assert inspect.iscoroutinefunction(sync_fn) is False
    assert inspect.iscoroutinefunction(async_fn) is async_is_coro


def test_compat_top_level_api_exports_and_signatures() -> None:
    top_level_verbs = (
        "request",
        "stream",
        "get",
        "options",
        "head",
        "post",
        "put",
        "patch",
        "delete",
    )
    for name in top_level_verbs:
        assert name in httpx.__all__
        fn = getattr(httpx, name)
        sig = inspect.signature(fn)
        assert "url" in sig.parameters
        assert "headers" in sig.parameters
        assert "timeout" in sig.parameters
        assert "follow_redirects" in sig.parameters
        assert "trust_env" in sig.parameters


# ---------------------------------------------------------------------------
# 2. Exact Public Exception Inheritance Hierarchy
# ---------------------------------------------------------------------------


def test_compat_exception_inheritance_hierarchy_exact() -> None:
    expected_parents: dict[str, type[BaseException]] = {
        "HTTPError": Exception,
        "RequestError": httpx.HTTPError,
        "TransportError": httpx.RequestError,
        "TimeoutException": httpx.TransportError,
        "ConnectTimeout": httpx.TimeoutException,
        "ReadTimeout": httpx.TimeoutException,
        "WriteTimeout": httpx.TimeoutException,
        "PoolTimeout": httpx.TimeoutException,
        "NetworkError": httpx.TransportError,
        "ConnectError": httpx.NetworkError,
        "ReadError": httpx.NetworkError,
        "WriteError": httpx.NetworkError,
        "CloseError": httpx.NetworkError,
        "ProtocolError": httpx.TransportError,
        "LocalProtocolError": httpx.ProtocolError,
        "RemoteProtocolError": httpx.ProtocolError,
        "ProxyError": httpx.TransportError,
        "UnsupportedProtocol": httpx.TransportError,
        "DecodingError": httpx.RequestError,
        "TooManyRedirects": httpx.RequestError,
        "HTTPStatusError": httpx.HTTPError,
        "InvalidURL": Exception,
        "CookieConflict": Exception,
        "StreamError": RuntimeError,
        "StreamConsumed": httpx.StreamError,
        "StreamClosed": httpx.StreamError,
        "ResponseNotRead": httpx.StreamError,
        "RequestNotRead": httpx.StreamError,
    }

    # Every exported exception in httpx._exceptions.__all__ MUST be verified
    assert set(expected_parents.keys()) == set(httpx._exceptions.__all__)

    for exc_name, parent in expected_parents.items():
        assert exc_name in httpx.__all__
        exc_cls = getattr(httpx, exc_name)
        assert issubclass(exc_cls, parent)
        assert exc_cls.__bases__ == (parent,)

    # Explicit negative-inheritance boundaries
    assert not issubclass(httpx.HTTPStatusError, httpx.RequestError)
    assert not issubclass(httpx.InvalidURL, httpx.HTTPError)
    assert not issubclass(httpx.CookieConflict, httpx.HTTPError)
    assert not issubclass(httpx.StreamError, httpx.HTTPError)


# ---------------------------------------------------------------------------
# 3. Mapping & MutableMapping Contracts (Headers, Cookies, QueryParams)
# ---------------------------------------------------------------------------


def test_compat_headers_mutable_mapping_contract() -> None:
    h = httpx.Headers({"X-Alpha": "1", "X-Beta": "2"})
    assert isinstance(h, collections.abc.Mapping)
    assert isinstance(h, collections.abc.MutableMapping)

    assert list(h.keys()) == ["x-alpha", "x-beta"]
    assert list(h.values()) == ["1", "2"]
    assert list(h.items()) == [("x-alpha", "1"), ("x-beta", "2")]
    assert len(h) == 2
    assert list(iter(h)) == ["x-alpha", "x-beta"]
    assert h.get("x-alpha") == "1"
    assert h.get("x-missing", "fallback") == "fallback"

    # setdefault & pop
    assert h.setdefault("X-Alpha", "ignored") == "1"
    assert h.setdefault("X-Gamma", "3") == "3"
    assert h["x-gamma"] == "3"
    assert h.pop("x-beta") == "2"
    assert h.pop("x-beta", "gone") == "gone"

    # copy independence & equality / inequality
    copied = h.copy()
    assert copied == h
    assert not (copied != h)
    copied["X-Delta"] = "4"
    assert copied != h
    assert "x-delta" not in h
    assert h == {"x-alpha": "1", "x-gamma": "3"}
    assert h != {"x-alpha": "1"}

    # Mapping union compatibility via dict(...) | ...
    merged = dict(h) | {"x-extra": "9"}
    assert merged == {"x-alpha": "1", "x-gamma": "3", "x-extra": "9"}


def test_compat_cookies_mutable_mapping_contract() -> None:
    c = httpx.Cookies({"sid": "abc", "theme": "dark"})
    assert isinstance(c, collections.abc.Mapping)
    assert isinstance(c, collections.abc.MutableMapping)

    assert sorted(c.keys()) == ["sid", "theme"]
    assert sorted(c.values()) == ["abc", "dark"]
    assert sorted(c.items()) == [("sid", "abc"), ("theme", "dark")]
    assert len(c) == 2
    assert bool(c) is True
    assert "sid" in c
    assert c.get("sid") == "abc"
    assert c.get("missing", "dflt") == "dflt"

    # setdefault & pop
    assert c.setdefault("sid", "ignored") == "abc"
    assert c.setdefault("lang", "en") == "en"
    assert c["lang"] == "en"
    assert c.pop("theme") == "dark"
    assert c.pop("theme", "gone") == "gone"

    # Copy via Cookies(c), equality, inequality, and dict union
    cloned = httpx.Cookies(c)
    assert cloned == c
    assert not (cloned != c)
    cloned["extra"] = "yes"
    assert cloned != c
    assert "extra" not in c
    assert dict(c) | {"z": "9"} == {"sid": "abc", "lang": "en", "z": "9"}


def test_compat_queryparams_immutable_mapping_contract() -> None:
    q = httpx.QueryParams([("a", "1"), ("a", "2"), ("b", "3")])
    assert isinstance(q, collections.abc.Mapping)
    assert not isinstance(q, collections.abc.MutableMapping)

    assert list(q.keys()) == ["a", "b"]
    assert list(q.values()) == ["1", "3"]
    assert list(q.items()) == [("a", "1"), ("b", "3")]
    assert q.multi_items() == [("a", "1"), ("a", "2"), ("b", "3")]
    assert len(q) == 2
    assert bool(q) is True
    assert list(iter(q)) == ["a", "b"]
    assert "a" in q
    assert "missing" not in q
    assert q.get("a") == "1"
    assert q.get("missing", "fb") == "fb"
    assert q.get_list("a") == ["1", "2"]

    # Immutable transformations & equality / hashing / dict union
    q2 = q.set("b", "4").add("c", "5").remove("a").merge({"d": "6"})
    assert q2 == httpx.QueryParams("b=4&c=5&d=6")
    assert q2 != q
    assert hash(q2) == hash(httpx.QueryParams("b=4&c=5&d=6"))
    assert dict(q) | {"extra": "9"} == {"a": "1", "b": "3", "extra": "9"}

    # Immutability contract
    with pytest.raises(RuntimeError):
        q.update({"x": "1"})
    with pytest.raises(RuntimeError):
        q["x"] = "1"


# ---------------------------------------------------------------------------
# 4. Lazy-Import Contract (Fresh Subprocess)
# ---------------------------------------------------------------------------


def test_compat_lazy_import_contract_in_fresh_subprocess() -> None:
    """`import httpx` and core models MUST NOT eagerly import transport deps."""
    probe = (
        "import sys\n"
        "import httpx\n"
        "forbidden = ('httpcore', 'anyio', 'h11', 'sniffio')\n"
        "loaded = [m for m in forbidden if m in sys.modules]\n"
        "assert loaded == [], f'Eagerly imported on import httpx: {loaded}'\n"
        "_ = httpx.URL('https://example.com/v1?k=v')\n"
        "_ = httpx.Headers({'X-Test': '1'})\n"
        "_ = httpx.Cookies({'sid': '1'})\n"
        "_ = httpx.Request('GET', 'https://example.com/v1')\n"
        "_ = httpx.Response(200, text='ok')\n"
        "loaded_after = [m for m in forbidden if m in sys.modules]\n"
        "assert loaded_after == [], f'Eagerly imported on models: {loaded_after}'\n"
        "print('LAZY_OK')\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        check=False,
        capture_output=True,
        text=True,
        timeout=15.0,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"
    assert proc.stdout.strip() == "LAZY_OK"
