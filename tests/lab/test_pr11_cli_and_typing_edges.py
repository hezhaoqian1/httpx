from __future__ import annotations

import io
import pathlib
import re
import tokenize
import typing
import warnings

import click.testing
import pytest

import httpx
import httpx._decoders
import httpx._main
from httpx._content import (
    AsyncIteratorByteStream,
    IteratorByteStream,
    encode_content,
)


def test_pr11_codes_phrase_and_get_reason_phrase_contracts() -> None:
    ok_int: int = httpx.codes.OK
    not_found_int: int = httpx.codes.NOT_FOUND
    assert ok_int == 200
    assert httpx.codes.OK.phrase == "OK"
    assert httpx.codes.get_reason_phrase(200) == "OK"
    assert httpx.codes.get_reason_phrase(999) == ""
    assert isinstance(httpx.codes.NOT_FOUND, int)
    assert not_found_int == 404
    assert httpx.codes.NOT_FOUND.phrase == "Not Found"


@pytest.mark.anyio
async def test_pr11_encode_content_bytestream_sync_over_async_branch_order() -> None:
    """ByteStream inherits Sync & Async; encode_content MUST preserve Sync priority."""
    bs = httpx.ByteStream(b"abc")
    assert isinstance(bs, httpx.SyncByteStream)
    assert isinstance(bs, httpx.AsyncByteStream)

    _headers, stream = encode_content(bs)
    assert isinstance(stream, httpx.SyncByteStream)
    assert b"".join(stream) == b"abc"

    req = httpx.Request("POST", "https://example.com", content=httpx.ByteStream(b"abc"))
    assert req.read() == b"abc"

    # Sync iterator -> IteratorByteStream
    _sync_headers, sync_stream = encode_content(iter([b"a", b"b"]))
    assert isinstance(sync_stream, IteratorByteStream)
    assert b"".join(sync_stream) == b"ab"

    # Async generator -> AsyncIteratorByteStream
    async def _async_gen() -> typing.AsyncIterator[bytes]:
        yield b"x"
        yield b"y"

    _async_headers, async_stream = encode_content(_async_gen())
    assert isinstance(async_stream, AsyncIteratorByteStream)
    assert b"".join([c async for c in async_stream]) == b"xy"


def test_pr11_optional_zstandard_decoder_module_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert hasattr(httpx._decoders, "zstandard")
    monkeypatch.setattr(httpx._decoders, "zstandard", None)
    with pytest.raises(ImportError, match=r"(?i)zst(?:d|andard)"):
        httpx._decoders.ZStandardDecoder()


def test_pr11_top_level_main_export_and_module_contract() -> None:
    assert "main" in dir(httpx)
    assert "main" in httpx.__all__
    assert callable(httpx.main)
    assert httpx.URL.__module__ == "httpx"
    assert httpx.Client.__module__ == "httpx"
    assert httpx.AsyncClient.__module__ == "httpx"
    assert httpx.Response.__module__ == "httpx"


def test_pr11_cli_main_cookies_and_zero_deprecation_warnings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_requests: list[httpx.Request] = []
    client_init_cookies: list[typing.Any] = []
    stream_call_kwargs: list[dict[str, typing.Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(request)
        return httpx.Response(200, text="ok")

    class _RecordingClientWrapper:
        def __init__(self, *args: typing.Any, **kwargs: typing.Any) -> None:
            client_init_cookies.append(kwargs.get("cookies"))
            kwargs["transport"] = httpx.MockTransport(_handler)
            kwargs["trust_env"] = False
            self._inner = httpx.Client(*args, **kwargs)

        def __enter__(self) -> _RecordingClientWrapper:
            self._inner.__enter__()
            return self

        def __exit__(
            self,
            exc_type: type[BaseException] | None = None,
            exc_value: BaseException | None = None,
            traceback: typing.Any = None,
        ) -> None:
            self._inner.__exit__(exc_type, exc_value, traceback)

        def stream(
            self,
            method: str,
            url: httpx.URL | str,
            **kwargs: typing.Any,
        ) -> typing.ContextManager[httpx.Response]:
            stream_call_kwargs.append(dict(kwargs))
            return self._inner.stream(method, url, **kwargs)

    monkeypatch.setattr(httpx._main, "Client", _RecordingClientWrapper)
    runner = click.testing.CliRunner()

    # 1. Without --cookies: exits 0, zero DeprecationWarning, no per-request cookies
    with warnings.catch_warnings(record=True) as caught_no_cookies:
        warnings.simplefilter("always", DeprecationWarning)
        res_plain = runner.invoke(httpx.main, ["https://example.com/"])

    assert res_plain.exit_code == 0, res_plain.output
    deprecations_plain = [
        w for w in caught_no_cookies if issubclass(w.category, DeprecationWarning)
    ]
    assert deprecations_plain == []
    assert "cookies" not in stream_call_kwargs[-1]
    assert "cookie" not in captured_requests[-1].headers

    # 2. With --cookies a b: passed to Client(...), not stream(...), zero warnings
    with warnings.catch_warnings(record=True) as caught_with_cookies:
        warnings.simplefilter("always", DeprecationWarning)
        res_cookies = runner.invoke(
            httpx.main, ["https://example.com/", "--cookies", "a", "b"]
        )

    assert res_cookies.exit_code == 0, res_cookies.output
    deprecations_cookies = [
        w for w in caught_with_cookies if issubclass(w.category, DeprecationWarning)
    ]
    assert deprecations_cookies == []
    assert client_init_cookies[-1] == {"a": "b"}
    assert "cookies" not in stream_call_kwargs[-1]
    assert captured_requests[-1].headers.get("cookie") == "a=b"


def test_pr11_no_bare_type_ignore_and_budget_in_httpx_package() -> None:
    pkg_dir = pathlib.Path(httpx.__file__).resolve().parent
    py_files = sorted(pkg_dir.rglob("*.py"))
    assert py_files

    ignore_comments: list[tuple[str, int, str]] = [
        (py_file.relative_to(pkg_dir).as_posix(), tok.start[0], match.group(1))
        for py_file in py_files
        for tok in tokenize.generate_tokens(
            io.StringIO(py_file.read_text(encoding="utf-8")).readline
        )
        if tok.type == tokenize.COMMENT
        and (match := re.search(r"#\s*type:\s*ignore\b(.*)$", tok.string)) is not None
    ]
    bare_ignores = [
        f"{rel}:{line}"
        for rel, line, suffix in ignore_comments
        if not re.match(r"^\s*\[[^\]]+\]", suffix)
    ]
    assert bare_ignores == [], f"Bare # type: ignore found: {bare_ignores}"
    assert len(ignore_comments) <= 5, (
        f"Expected <= 5 # type: ignore in httpx/, found {len(ignore_comments)}: "
        f"{ignore_comments}"
    )


def test_pr11_url_raw_path_kwargs_and_relative_copy_with() -> None:
    u_query = httpx.URL(scheme="https", host="example.com", raw_path=b"/a?b=1")
    assert u_query.path == "/a"
    assert u_query.query == b"b=1"
    assert u_query.raw_path == b"/a?b=1"
    assert str(u_query) == "https://example.com/a?b=1"

    u_plain = httpx.URL(scheme="https", host="example.com", raw_path=b"/plain")
    assert u_plain.path == "/plain"
    assert u_plain.query == b""
    assert u_plain.raw_path == b"/plain"
    assert str(u_plain) == "https://example.com/plain"

    u_rel = httpx.URL("/rel").copy_with(raw_path=b"/x?y=2")
    assert u_rel.path == "/x"
    assert u_rel.query == b"y=2"
    assert u_rel.raw_path == b"/x?y=2"
    assert str(u_rel) == "/x?y=2"
