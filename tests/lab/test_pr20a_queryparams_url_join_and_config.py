from __future__ import annotations

import math

import pytest

import httpx

# ---------------------------------------------------------------------------
# 1. QueryParams __hash__ / __eq__ Contract
# ---------------------------------------------------------------------------


def test_pr20a_queryparams_hash_matches_equality_regardless_of_order() -> None:
    pairs = [
        (httpx.QueryParams("a=1&b=2"), httpx.QueryParams("b=2&a=1")),
        (
            httpx.QueryParams([("a", "1"), ("a", "2"), ("b", "3")]),
            httpx.QueryParams([("b", "3"), ("a", "2"), ("a", "1")]),
        ),
        (
            httpx.QueryParams({"x": [1, 2], "y": "z"}),
            httpx.QueryParams("y=z&x=2&x=1"),
        ),
    ]
    for left, right in pairs:
        assert left == right
        assert hash(left) == hash(right)
        assert right in {left}
        assert {left: "ok"}[right] == "ok"

    # Distinct values remain unequal
    q_one = httpx.QueryParams("a=1")
    q_two = httpx.QueryParams("a=2")
    assert q_one != q_two


# ---------------------------------------------------------------------------
# 2. URL.join() RFC 3986 §4.2 Relative Path Colon Guard
# ---------------------------------------------------------------------------


def test_pr20a_url_join_prevents_schemeless_colon_path_hijack() -> None:
    base = httpx.URL("https://trusted.example.test/dir/page")

    # Relative URL object whose first path segment contains ':' MUST stay relative
    rel_http = httpx.URL(path="http://evil.example.test/steal")
    joined_http = base.join(rel_http)
    assert joined_http.scheme == "https"
    assert joined_http.host == "trusted.example.test"
    assert joined_http.path == "/dir/http://evil.example.test/steal"

    rel_colon = httpx.URL(path="foo:bar", query=b"x=1", fragment="sec")
    joined_colon = base.join(rel_colon)
    assert str(joined_colon) == "https://trusted.example.test/dir/foo:bar?x=1#sec"

    # Relative base URL (with and without '/') + relative colon-path URL
    rel_base = httpx.URL("/dir/page")
    assert str(rel_base.join(httpx.URL(path="foo:bar"))) == "/dir/foo:bar"

    single_seg_base = httpx.URL("page")
    joined_single = single_seg_base.join(httpx.URL(path="foo:bar"))
    assert joined_single.scheme == ""
    assert joined_single.host == ""
    # RFC 3986 §4.2 (PR-43K): scheme-like first segment is disambiguated with './'
    # at parse/join time so u.path, str(u), and URL(str(u)) agree canonically.
    assert joined_single.path == "./foo:bar"
    assert joined_single == httpx.URL(str(joined_single))

    # Authority-only base (empty path) + relative colon-path URL
    bare_base = httpx.URL("https://trusted.example.test")
    assert (
        str(bare_base.join(httpx.URL(path="foo:bar")))
        == "https://trusted.example.test/foo:bar"
    )

    # Schemed authority-less '//' target MUST NOT hijack host
    hostless_target = httpx.URL(scheme="http", path="//evil.example.test/steal")
    joined_hostless = base.join(hostless_target)
    assert joined_hostless.scheme == "http"
    assert joined_hostless.host == ""
    assert joined_hostless.path == "//evil.example.test/steal"

    # Base query/fragment stripped per RFC 3986 §5.2.2 when joining relative path
    base_qf = httpx.URL("https://trusted.example.test/dir/page?old=1#top")
    assert (
        str(base_qf.join(httpx.URL(path="foo:bar")))
        == "https://trusted.example.test/dir/foo:bar"
    )

    # Genuine absolute string URLs / scheme URLs still resolve per RFC 3986
    assert str(base.join("http://other.example.test/x")) == (
        "http://other.example.test/x"
    )
    assert str(base.join("foo:bar")) == "foo:bar"
    assert str(base.join(httpx.URL("foo:bar"))) == "foo:bar"
    assert str(base.join(httpx.URL(path="/a:b"))) == "https://trusted.example.test/a:b"
    assert str(base.join(httpx.URL(path="a/b:c"))) == (
        "https://trusted.example.test/dir/a/b:c"
    )


# ---------------------------------------------------------------------------
# 3. Timeout & Limits Validation (NaN, Tuple Bounds, Negatives, Kwarg Mixing)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "factory",
    [
        lambda: httpx.Timeout(float("nan")),
        lambda: httpx.Timeout(5.0, connect=float("nan")),
        lambda: httpx.Timeout(5.0, read=float("nan")),
        lambda: httpx.Timeout(5.0, write=float("nan")),
        lambda: httpx.Timeout(5.0, pool=float("nan")),
        lambda: httpx.Timeout((float("nan"), 5.0, 5.0, 5.0)),
        lambda: httpx.Timeout((5.0,)),  # type: ignore[arg-type]
        lambda: httpx.Timeout(()),  # type: ignore[arg-type]
        lambda: httpx.Timeout((1.0, 2.0, 3.0, 4.0, 5.0)),  # type: ignore[arg-type]
        lambda: httpx.Timeout((1.0, 2.0), read=3.0),  # type: ignore[arg-type]
        lambda: httpx.Timeout(httpx.Timeout(5.0), connect=1.0),
        lambda: httpx.Timeout(httpx.Timeout(5.0), read=1.0),
        lambda: httpx.Timeout(httpx.Timeout(5.0), write=1.0),
        lambda: httpx.Timeout(httpx.Timeout(5.0), pool=1.0),
    ],
    ids=[
        "default-nan",
        "connect-nan",
        "read-nan",
        "write-nan",
        "pool-nan",
        "tuple-nan",
        "tuple-len-1",
        "tuple-len-0",
        "tuple-len-5",
        "tuple-with-kwarg",
        "instance-with-connect",
        "instance-with-read",
        "instance-with-write",
        "instance-with-pool",
    ],
)
def test_pr20a_timeout_rejects_nan_bad_tuples_and_mixed_kwargs(
    factory: object,
) -> None:
    assert callable(factory)
    with pytest.raises(ValueError):
        factory()


def test_pr20a_timeout_valid_edge_values_preserved() -> None:
    # 0.0, negative (immediate timeout tests), inf, None, and 2/3/4-tuples stay valid
    t_zero = httpx.Timeout(0.0)
    assert t_zero == httpx.Timeout(0.0)
    t_neg = httpx.Timeout(-1.0)
    assert t_neg.connect == -1.0
    t_inf = httpx.Timeout(math.inf)
    assert t_inf.read == math.inf
    t2 = httpx.Timeout((1.0, 2.0))  # type: ignore[arg-type]
    assert t2 == httpx.Timeout(connect=1.0, read=2.0, write=None, pool=None)
    t3 = httpx.Timeout((1.0, 2.0, 3.0))  # type: ignore[arg-type]
    assert t3 == httpx.Timeout(connect=1.0, read=2.0, write=3.0, pool=None)
    t4 = httpx.Timeout((1.0, 2.0, 3.0, 4.0))
    assert t4 == httpx.Timeout(connect=1.0, read=2.0, write=3.0, pool=4.0)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"keepalive_expiry": float("nan")},
        {"max_connections": -1},
        {"max_keepalive_connections": -1},
    ],
    ids=["keepalive-nan", "neg-max-connections", "neg-max-keepalive"],
)
def test_pr20a_limits_rejects_nan_and_negative_counts(
    kwargs: dict[str, object],
) -> None:
    with pytest.raises(ValueError):
        httpx.Limits(**kwargs)  # type: ignore[arg-type]


def test_pr20a_limits_valid_zero_keepalive_and_none_preserved() -> None:
    lim = httpx.Limits(
        max_connections=1, max_keepalive_connections=0, keepalive_expiry=0.0
    )
    assert lim.max_connections == 1
    assert lim.max_keepalive_connections == 0
    assert lim.keepalive_expiry == 0.0
    lim_none = httpx.Limits(
        max_connections=None, max_keepalive_connections=None, keepalive_expiry=None
    )
    assert lim_none.keepalive_expiry is None
