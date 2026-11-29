from __future__ import annotations

import ast
import collections
import os
import random
import subprocess
import sys
import textwrap
import types
import typing
import urllib.parse
from pathlib import Path

import pytest

import httpx


class _CustomStr(str):
    def __str__(self) -> str:
        return f"custom:{super().__str__()}"


def test_queryparams_str_and_bytes_differential_vs_parse_qs() -> None:
    edge_cases = [
        "",
        "&",
        "&&",
        "a=1&",
        "&a=1",
        "a=1&&b=2",
        "a",
        "a=",
        "=val",
        "=",
        "==",
        "a=1=2",
        "a=1&a=2",
        "a=1&a=",
        "a=&a",
        "a=1;b=2",
        "q=café&lang=zh",
        "a= 1 ",
        " a = 1 ",
        "a=1&b=2%203",
        "a=hello+world",
        "a=%26&b=%3D",
        "a=%ZZ&b=1",
        "=1&=2&=",
    ]

    rng = random.Random(20261129)
    clean_alphabet = (
        "a",
        "b",
        "c",
        "1",
        "2",
        "=",
        "&",
        ";",
        " ",
        "é",
        "中",
        "_",
        "-",
        ".",
    )
    dirty_alphabet = (*clean_alphabet, "%", "+")

    fuzzed_clean = [
        "".join(rng.choice(clean_alphabet) for _ in range(rng.randint(0, 24)))
        for _ in range(1000)
    ]
    fuzzed_dirty = [
        "".join(rng.choice(dirty_alphabet) for _ in range(rng.randint(0, 24)))
        for _ in range(300)
    ]

    for qs in (*edge_cases, *fuzzed_clean, *fuzzed_dirty):
        qp = httpx.QueryParams(qs)
        expected = urllib.parse.parse_qs(qs, keep_blank_values=True)
        assert qp._dict == expected
        assert list(qp.keys()) == list(expected.keys())

    # bytes inputs (clean, escaped, empty, and non-ASCII error parity)
    for raw in (b"", b"a=1&b=2&a=3", b"a=hello+world&b=2%203", b"&=val&k="):
        qp_bytes = httpx.QueryParams(raw)
        expected_bytes = urllib.parse.parse_qs(
            raw.decode("ascii"), keep_blank_values=True
        )
        assert qp_bytes._dict == expected_bytes

    with pytest.raises(UnicodeDecodeError):
        httpx.QueryParams(b"a=\xff")

    # str subclass falls back cleanly to parse_qs
    class _PlainStrSub(str):
        pass

    sub_qp = httpx.QueryParams(_PlainStrSub("x=1&y=2&x=3"))
    assert sub_qp.multi_items() == [("x", "1"), ("x", "3"), ("y", "2")]


def test_queryparams_dict_mapping_sequence_and_coercion_contracts() -> None:
    # Plain dict with str, int, float, bool, None, list, tuple, empty sequences
    mixed_dict: dict[typing.Any, typing.Any] = {
        "s": "hello",
        "i": 42,
        "f": 3.5,
        "t": True,
        "fl": False,
        "n": None,
        "lst": ["a", 1, True, False, None],
        "tup": ("x", 2),
        "empty_list": [],
        "empty_tuple": (),
        99: "int-key",
        _CustomStr("k"): _CustomStr("v"),
    }
    qp = httpx.QueryParams(mixed_dict)
    assert qp._dict == {
        "s": ["hello"],
        "i": ["42"],
        "f": ["3.5"],
        "t": ["true"],
        "fl": ["false"],
        "n": [""],
        "lst": ["a", "1", "true", "false", ""],
        "tup": ["x", "2"],
        "99": ["int-key"],
        "custom:k": ["custom:v"],
    }
    assert "empty_list" not in qp
    assert "empty_tuple" not in qp
    assert list(qp.keys()) == [
        "s",
        "i",
        "f",
        "t",
        "fl",
        "n",
        "lst",
        "tup",
        "99",
        "custom:k",
    ]

    # Duplicate coerced keys in dict (overwrite vs skipped empty list)
    dup_overwrite: dict[typing.Any, typing.Any] = {1: "a", "1": "b"}
    dup_empty: dict[typing.Any, typing.Any] = {1: "a", "1": []}
    assert httpx.QueryParams(dup_overwrite)._dict == {"1": ["b"]}
    assert httpx.QueryParams(dup_empty)._dict == {"1": ["a"]}

    # Custom Mapping inputs (UserDict and MappingProxyType)
    user_map: collections.UserDict[typing.Any, typing.Any] = collections.UserDict(
        {"a": "1", "b": [2, "three"], "empty": [], "flag": True}
    )
    proxy_map: typing.Mapping[str, typing.Any] = types.MappingProxyType(
        {"k": "v", "nums": (1, 2), "none": None}
    )
    assert httpx.QueryParams(user_map)._dict == {
        "a": ["1"],
        "b": ["2", "three"],
        "flag": ["true"],
    }
    assert httpx.QueryParams(proxy_map)._dict == {
        "k": ["v"],
        "nums": ["1", "2"],
        "none": [""],
    }

    # list & tuple of pairs (str, non-str, duplicate keys, empty)
    pair_list: list[tuple[typing.Any, typing.Any]] = [
        ("a", "1"),
        ("a", 2),
        ("b", True),
        (3, _CustomStr("z")),
    ]
    assert httpx.QueryParams(pair_list)._dict == {
        "a": ["1", "2"],
        "b": ["true"],
        "3": ["custom:z"],
    }
    assert httpx.QueryParams((("k", "v1"), ("k", "v2")))._dict == {"k": ["v1", "v2"]}
    assert httpx.QueryParams([])._dict == {}
    assert httpx.QueryParams(())._dict == {}

    # Keyword arguments, empty, and None
    assert httpx.QueryParams(a="1", b=2, flag=False, empty=None)._dict == {
        "a": ["1"],
        "b": ["2"],
        "flag": ["false"],
        "empty": [""],
    }
    assert httpx.QueryParams()._dict == {}
    assert httpx.QueryParams(None)._dict == {}

    # URL(url, params=...) and url.params integration
    u = httpx.URL(
        "https://example.com/search",
        params={"q": "httpx", "page": 2, "active": True, "skip": []},
    )
    assert str(u) == "https://example.com/search?q=httpx&page=2&active=true"
    assert u.params._dict == {"q": ["httpx"], "page": ["2"], "active": ["true"]}

    u_empty = httpx.URL("https://example.com/search", params={"skip": []})
    assert str(u_empty) == "https://example.com/search"
    assert u_empty.params._dict == {}


def test_queryparams_copy_isolation_and_optimized_mode_type_errors() -> None:
    original = httpx.QueryParams("a=1&a=2&b=3")
    cloned = httpx.QueryParams(original)
    assert cloned == original
    assert cloned._dict is not original._dict
    assert cloned._dict["a"] is not original._dict["a"]
    cloned._dict["a"].append("99")
    assert original.get_list("a") == ["1", "2"]

    with pytest.raises(TypeError, match="at most 1 positional argument"):
        httpx.QueryParams("a=1", "b=2")
    with pytest.raises(TypeError, match="Cannot mix positional and keyword arguments"):
        httpx.QueryParams("a=1", b="2")

    urls_path = Path(httpx._urls.__file__).resolve()
    tree = ast.parse(urls_path.read_text(encoding="utf-8"))
    assert [n for n in ast.walk(tree) if isinstance(n, ast.Assert)] == []

    httpx_file = Path(httpx.__file__).resolve()
    worktree_root = httpx_file.parent.parent
    script = textwrap.dedent(
        """
        from pathlib import Path
        import httpx

        if __debug__:
            raise SystemExit("Expected python -O (__debug__ is True)")

        expected = Path(__EXPECTED_HTTPX__).resolve()
        actual = Path(httpx.__file__).resolve()
        if actual != expected:
            raise SystemExit(f"Imported wrong httpx: {actual} != {expected}")

        try:
            httpx.QueryParams("a=1", "b=2")
        except TypeError:
            pass
        else:
            raise SystemExit("Expected TypeError for 2 positional args under -O")

        try:
            httpx.QueryParams("a=1", b="2")
        except TypeError:
            pass
        else:
            raise SystemExit("Expected TypeError for mixed args/kwargs under -O")

        if httpx.QueryParams({"a": "1", "b": []})._dict != {"a": ["1"]}:
            raise SystemExit("Unexpected dict fast-path result under -O")
        if httpx.QueryParams("a=1&b=2&a=3")._dict != {"a": ["1", "3"], "b": ["2"]}:
            raise SystemExit("Unexpected str fast-path result under -O")

        print("OK")
        """
    ).replace("__EXPECTED_HTTPX__", repr(str(httpx_file)))

    env = os.environ.copy()
    existing_pythonpath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        f"{worktree_root}{os.pathsep}{existing_pythonpath}"
        if existing_pythonpath
        else str(worktree_root)
    )

    proc = subprocess.run(
        [sys.executable, "-O", "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
    assert proc.stdout.strip() == "OK"
