from __future__ import annotations

import math
import typing

import pytest

import httpx


def test_pr36h_limits_rejects_invalid_types_nan_and_negatives() -> None:
    bad_count_types: tuple[object, ...] = (
        float("nan"),
        math.inf,
        -math.inf,
        1.5,
        True,
        False,
        "10",
        object(),
    )
    for field in ("max_connections", "max_keepalive_connections"):
        for bad in bad_count_types:
            with pytest.raises(TypeError, match=rf"Invalid type for '{field}'"):
                httpx.Limits(**typing.cast(typing.Any, {field: bad}))
        for neg in (-1, -100):
            with pytest.raises(ValueError, match=rf"'{field}' must be non-negative\."):
                httpx.Limits(**typing.cast(typing.Any, {field: neg}))

    bad_expiry_types: tuple[object, ...] = (True, False, "5", "5.0", object())
    for bad in bad_expiry_types:
        with pytest.raises(TypeError, match=r"Invalid type for 'keepalive_expiry'"):
            httpx.Limits(keepalive_expiry=typing.cast(typing.Any, bad))

    with pytest.raises(ValueError, match=r"'keepalive_expiry' must not be NaN\."):
        httpx.Limits(keepalive_expiry=float("nan"))

    for neg_expiry in (-1, -1.0, -0.001, -math.inf):
        with pytest.raises(
            ValueError, match=r"'keepalive_expiry' must be non-negative\."
        ):
            httpx.Limits(keepalive_expiry=neg_expiry)


def test_pr36h_limits_accepts_valid_values() -> None:
    default_limits = httpx.Limits()
    assert default_limits.max_connections is None
    assert default_limits.max_keepalive_connections is None
    assert default_limits.keepalive_expiry == 5.0

    zero_limits = httpx.Limits(
        max_connections=0, max_keepalive_connections=0, keepalive_expiry=0.0
    )
    assert zero_limits.max_connections == 0
    assert zero_limits.max_keepalive_connections == 0
    assert zero_limits.keepalive_expiry == 0.0

    for expiry in (None, 0, 0.0, -0.0, 5, 5.0, math.inf):
        lim = httpx.Limits(
            max_connections=10,
            max_keepalive_connections=5,
            keepalive_expiry=expiry,
        )
        assert lim.max_connections == 10
        assert lim.max_keepalive_connections == 5
        assert lim.keepalive_expiry == expiry


def test_pr36h_timeout_rejects_invalid_types_and_nan() -> None:
    bad_types: tuple[object, ...] = (True, False, "5.0", object())
    for bad in bad_types:
        # Positional default
        with pytest.raises(TypeError, match=r"Invalid type for 'connect'"):
            httpx.Timeout(typing.cast(typing.Any, bad))

        # Individual keyword overrides
        for field in ("connect", "read", "write", "pool"):
            with pytest.raises(TypeError, match=rf"Invalid type for '{field}'"):
                httpx.Timeout(5.0, **typing.cast(typing.Any, {field: bad}))

        # Explicit 4-kwarg form
        with pytest.raises(TypeError, match=r"Invalid type for 'pool'"):
            httpx.Timeout(
                connect=1.0,
                read=2.0,
                write=3.0,
                pool=typing.cast(typing.Any, bad),
            )

        # Tuple forms (2, 3, and 4 elements)
        with pytest.raises(TypeError, match=r"Invalid type for 'connect'"):
            httpx.Timeout(typing.cast(typing.Any, (bad, 5.0)))
        with pytest.raises(TypeError, match=r"Invalid type for 'read'"):
            httpx.Timeout(typing.cast(typing.Any, (5.0, bad)))
        with pytest.raises(TypeError, match=r"Invalid type for 'write'"):
            httpx.Timeout(typing.cast(typing.Any, (5.0, 5.0, bad)))
        with pytest.raises(TypeError, match=r"Invalid type for 'pool'"):
            httpx.Timeout(typing.cast(typing.Any, (5.0, 5.0, 5.0, bad)))

    # NaN rejected with ValueError across positional, kwargs, and tuple forms
    with pytest.raises(ValueError, match=r"'connect' must not be NaN\."):
        httpx.Timeout(float("nan"))

    for field in ("connect", "read", "write", "pool"):
        with pytest.raises(ValueError, match=rf"'{field}' must not be NaN\."):
            httpx.Timeout(5.0, **typing.cast(typing.Any, {field: float("nan")}))

    with pytest.raises(ValueError, match=r"'read' must not be NaN\."):
        httpx.Timeout((5.0, float("nan"), 5.0, 5.0))


def test_pr36h_timeout_preserves_valid_and_backwards_compat_values() -> None:
    for val in (None, 0, 0.0, 5, 5.0, -1.0, math.inf, -math.inf):
        t = httpx.Timeout(val)
        assert (t.connect, t.read, t.write, t.pool) == (val, val, val, val)

    # Timeout(Timeout(...)) copy form preserved
    orig = httpx.Timeout(connect=1, read=2.0, write=-1.0, pool=math.inf)
    copied = httpx.Timeout(orig)
    assert copied == orig

    # 2-, 3-, and 4-element tuple forms preserved
    assert httpx.Timeout(typing.cast(typing.Any, (1, 2.0))) == httpx.Timeout(
        connect=1, read=2.0, write=None, pool=None
    )
    assert httpx.Timeout(typing.cast(typing.Any, (None, 2.0, 3))) == httpx.Timeout(
        connect=None, read=2.0, write=3, pool=None
    )
    assert httpx.Timeout((0, 0.0, -1.0, math.inf)) == httpx.Timeout(
        connect=0, read=0.0, write=-1.0, pool=math.inf
    )
