from __future__ import annotations

import pytest

import httpx


@pytest.mark.parametrize(
    ("encoding", "bad_key"),
    [
        (None, "caf\u00e9"),
        (None, "\ud800"),
        ("ascii", "caf\u00e9"),
        ("latin-1", "\u4e2d\u6587"),
        ("utf-8", "\ud800"),
    ],
)
def test_pr36e_headers_non_encodable_lookup_obeys_mutable_mapping(
    encoding: str | None,
    bad_key: str,
) -> None:
    h = httpx.Headers({"a": "1"}, encoding=encoding)

    assert bad_key not in h
    assert h.get(bad_key) is None
    assert h.get(bad_key, "fallback") == "fallback"
    assert h.get_list(bad_key) == []
    assert h.get_list(bad_key, split_commas=True) == []
    assert h.pop(bad_key, None) is None
    assert h.pop(bad_key, "fb") == "fb"

    with pytest.raises(KeyError) as exc_pop:
        h.pop(bad_key)
    assert exc_pop.value.args == (bad_key,)
    assert exc_pop.value.__cause__ is None
    assert exc_pop.value.__suppress_context__ is True

    with pytest.raises(KeyError) as exc_get:
        _ = h[bad_key]
    assert exc_get.value.args == (bad_key,)
    assert exc_get.value.__cause__ is None
    assert exc_get.value.__suppress_context__ is True

    with pytest.raises(KeyError) as exc_del:
        del h[bad_key]
    assert exc_del.value.args == (bad_key,)
    assert exc_del.value.__cause__ is None
    assert exc_del.value.__suppress_context__ is True

    assert h["a"] == "1"
    assert len(h) == 1


@pytest.mark.parametrize(
    ("encoding", "bad_key"),
    [
        ("ascii", "caf\u00e9"),
        ("latin-1", "\u4e2d\u6587"),
        ("utf-8", "\ud800"),
        (None, "\ud800"),
    ],
)
def test_pr36e_headers_setitem_and_setdefault_still_reject_non_encodable_keys(
    encoding: str | None,
    bad_key: str,
) -> None:
    h = httpx.Headers({"a": "1"}, encoding=encoding)

    with pytest.raises(UnicodeEncodeError):
        h[bad_key] = "v"

    with pytest.raises(UnicodeEncodeError):
        h.setdefault(bad_key, "v")

    assert dict(h) == {"a": "1"}


def test_pr36e_headers_implicit_setdefault_and_valid_utf8_operations() -> None:
    # Default ASCII-inferred Headers: setdefault with UTF-8 key promotes cleanly
    # once __getitem__ raises KeyError instead of UnicodeEncodeError.
    h_implicit = httpx.Headers({"a": "1"})
    assert h_implicit.setdefault("caf\u00e9", "v") == "v"
    assert h_implicit.encoding == "utf-8"
    assert h_implicit["CAF\u00c9"] == "v"
    assert h_implicit.setdefault("CAF\u00c9", "other") == "v"

    # Explicit UTF-8 Headers still perform normal non-ASCII lookup, pop, and delete.
    h_utf8 = httpx.Headers({"caf\u00e9": "ok", "x-keep": "1"}, encoding="utf-8")
    assert "caf\u00e9" in h_utf8
    assert "CAF\u00c9" in h_utf8
    assert h_utf8["CAF\u00c9"] == "ok"
    assert h_utf8.get("CAF\u00c9") == "ok"
    assert h_utf8.get_list("CAF\u00c9") == ["ok"]
    assert h_utf8.pop("CAF\u00c9") == "ok"
    assert "caf\u00e9" not in h_utf8

    h_del = httpx.Headers({"caf\u00e9": "ok"}, encoding="utf-8")
    del h_del["CAF\u00c9"]
    assert len(h_del) == 0

    # Headers subclass overriding __getitem__ also returns default on get().
    class _SubHeaders(httpx.Headers):
        def __getitem__(self, key: str) -> str:
            return super().__getitem__(key)

    h_sub = _SubHeaders({"a": "1"}, encoding="ascii")
    assert h_sub.get("caf\u00e9", "fallback") == "fallback"
    with pytest.raises(KeyError) as exc_sub:
        _ = h_sub["caf\u00e9"]
    assert exc_sub.value.args == ("caf\u00e9",)
    assert exc_sub.value.__cause__ is None
