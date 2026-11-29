from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest

import httpx


class _SubQueryParams(httpx.QueryParams):
    pass


# ---------------------------------------------------------------------------
# 1. Explicit TypeError Validation in Normal Mode
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "args",
    [
        ("a=1", "b=2"),
        ({"a": "1"}, {"b": "2"}),
        (None, None),
        ("a=1", "b=2", "c=3"),
    ],
)
def test_pr29c_queryparams_too_many_positional_args_raises_type_error(
    args: tuple[object, ...],
) -> None:
    with pytest.raises(TypeError, match="at most 1 positional argument"):
        httpx.QueryParams(*args)  # type: ignore[arg-type]

    with pytest.raises(TypeError, match="at most 1 positional argument"):
        _SubQueryParams(*args)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("pos_arg", "kwargs"),
    [
        ("a=1", {"b": "2"}),
        ({"a": "1"}, {"b": "2"}),
        (httpx.QueryParams("a=1"), {"b": "2"}),
        (None, {"b": "2"}),
        ("", {"b": "2"}),
    ],
)
def test_pr29c_queryparams_mixed_positional_and_keyword_raises_type_error(
    pos_arg: object,
    kwargs: dict[str, object],
) -> None:
    with pytest.raises(TypeError, match="Cannot mix positional and keyword arguments"):
        httpx.QueryParams(pos_arg, **kwargs)  # type: ignore[arg-type]

    with pytest.raises(TypeError, match="Cannot mix positional and keyword arguments"):
        _SubQueryParams(pos_arg, **kwargs)  # type: ignore[arg-type]


def test_pr29c_queryparams_valid_invocations_preserved() -> None:
    assert str(httpx.QueryParams()) == ""
    assert str(httpx.QueryParams(None)) == ""
    assert str(httpx.QueryParams("a=1&b=2")) == "a=1&b=2"
    assert str(httpx.QueryParams(a="1", b="2")) == "a=1&b=2"
    assert str(_SubQueryParams(x=1, y=True)) == "x=1&y=true"


# ---------------------------------------------------------------------------
# 2. Real `python -O` and `python -OO` Subprocess Verification
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("opt_flag", ["-O", "-OO"])
def test_pr29c_queryparams_guards_enforced_under_python_optimized_mode(
    opt_flag: str,
) -> None:
    repo_root = Path(httpx.__file__).resolve().parent.parent
    script = """
import sys
from pathlib import Path
import httpx

assert_stripped = not __debug__
if not assert_stripped:
    raise RuntimeError("Expected __debug__ to be False under -O/-OO")

expected_root = Path(sys.argv[1]).resolve()
actual_file = Path(httpx.__file__).resolve()
if expected_root not in actual_file.parents:
    raise RuntimeError(f"Wrong httpx imported: {actual_file}")

for bad_args, bad_kwargs, expected_sub in (
    (("a=1", "b=2"), {}, "at most 1 positional argument"),
    (("a=1", "b=2", "c=3"), {"d": "4"}, "at most 1 positional argument"),
    (("a=1",), {"b": "2"}, "Cannot mix positional and keyword arguments"),
    ((None,), {"b": "2"}, "Cannot mix positional and keyword arguments"),
    (({"a": "1"},), {"b": "2"}, "Cannot mix positional and keyword arguments"),
):
    try:
        httpx.QueryParams(*bad_args, **bad_kwargs)
    except TypeError as exc:
        if expected_sub not in str(exc):
            raise RuntimeError(f"Unexpected TypeError message: {exc!r}") from exc
    else:
        raise RuntimeError(
            f"QueryParams({bad_args!r}, {bad_kwargs!r}) silently succeeded under -O!"
        )

if str(httpx.QueryParams(a="1", b="2")) != "a=1&b=2":
    raise RuntimeError("Keyword-only QueryParams failed under -O")
if str(httpx.QueryParams("a=1&b=2")) != "a=1&b=2":
    raise RuntimeError("Positional-only QueryParams failed under -O")
if str(httpx.QueryParams()) != "":
    raise RuntimeError("Empty QueryParams failed under -O")
"""
    env = os.environ.copy()
    env["PYTHONPATH"] = str(repo_root)
    proc = subprocess.run(
        [sys.executable, opt_flag, "-c", script, str(repo_root)],
        cwd=str(repo_root),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"


# ---------------------------------------------------------------------------
# 3. Structural AST Guard: Zero Runtime `assert` Statements in httpx/_urls.py
# ---------------------------------------------------------------------------


def test_pr29c_no_runtime_assert_statements_in_urls_module() -> None:
    urls_path = Path(httpx.__file__).resolve().parent / "_urls.py"
    tree = ast.parse(urls_path.read_text(encoding="utf-8"), filename=str(urls_path))
    assert_lines = [
        node.lineno for node in ast.walk(tree) if isinstance(node, ast.Assert)
    ]
    assert assert_lines == []
