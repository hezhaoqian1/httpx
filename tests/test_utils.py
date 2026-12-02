import json
import logging
import os
import random

import pytest

import httpx
from httpx._utils import URLPattern, get_environment_proxies


@pytest.mark.parametrize(
    "encoding",
    (
        "utf-32",
        "utf-8-sig",
        "utf-16",
        "utf-8",
        "utf-16-be",
        "utf-16-le",
        "utf-32-be",
        "utf-32-le",
    ),
)
def test_encoded(encoding):
    content = '{"abc": 123}'.encode(encoding)
    response = httpx.Response(200, content=content)
    assert response.json() == {"abc": 123}


def test_bad_utf_like_encoding():
    content = b"\x00\x00\x00\x00"
    response = httpx.Response(200, content=content)
    with pytest.raises(json.decoder.JSONDecodeError):
        response.json()


@pytest.mark.parametrize(
    ("encoding", "expected"),
    (
        ("utf-16-be", "utf-16"),
        ("utf-16-le", "utf-16"),
        ("utf-32-be", "utf-32"),
        ("utf-32-le", "utf-32"),
    ),
)
def test_guess_by_bom(encoding, expected):
    content = '\ufeff{"abc": 123}'.encode(encoding)
    response = httpx.Response(200, content=content)
    assert response.json() == {"abc": 123}


def test_logging_request(server, caplog):
    caplog.set_level(logging.INFO)
    with httpx.Client() as client:
        response = client.get(server.url)
        assert response.status_code == 200

    assert caplog.record_tuples == [
        (
            "httpx",
            logging.INFO,
            'HTTP Request: GET http://127.0.0.1:8000/ "HTTP/1.1 200 OK"',
        )
    ]


def test_logging_redirect_chain(server, caplog):
    caplog.set_level(logging.INFO)
    with httpx.Client(follow_redirects=True) as client:
        response = client.get(server.url.copy_with(path="/redirect_301"))
        assert response.status_code == 200

    assert caplog.record_tuples == [
        (
            "httpx",
            logging.INFO,
            "HTTP Request: GET http://127.0.0.1:8000/redirect_301"
            ' "HTTP/1.1 301 Moved Permanently"',
        ),
        (
            "httpx",
            logging.INFO,
            'HTTP Request: GET http://127.0.0.1:8000/ "HTTP/1.1 200 OK"',
        ),
    ]


@pytest.mark.parametrize(
    ["environment", "proxies"],
    [
        ({}, {}),
        ({"HTTP_PROXY": "http://127.0.0.1"}, {"http://": "http://127.0.0.1"}),
        (
            {"https_proxy": "http://127.0.0.1", "HTTP_PROXY": "https://127.0.0.1"},
            {"https://": "http://127.0.0.1", "http://": "https://127.0.0.1"},
        ),
        ({"all_proxy": "http://127.0.0.1"}, {"all://": "http://127.0.0.1"}),
        ({"TRAVIS_APT_PROXY": "http://127.0.0.1"}, {}),
        ({"no_proxy": "127.0.0.1"}, {"all://127.0.0.1": None}),
        ({"no_proxy": "192.168.0.0/16"}, {"all://192.168.0.0/16": None}),
        ({"no_proxy": "::1"}, {"all://[::1]": None}),
        ({"no_proxy": "localhost"}, {"all://localhost": None}),
        ({"no_proxy": "github.com"}, {"all://*github.com": None}),
        ({"no_proxy": ".github.com"}, {"all://*.github.com": None}),
        ({"no_proxy": "http://github.com"}, {"http://github.com": None}),
    ],
)
def test_get_environment_proxies(environment, proxies):
    os.environ.update(environment)

    assert get_environment_proxies() == proxies


@pytest.mark.parametrize(
    ["pattern", "url", "expected"],
    [
        ("http://example.com", "http://example.com", True),
        ("http://example.com", "https://example.com", False),
        ("http://example.com", "http://other.com", False),
        ("http://example.com:123", "http://example.com:123", True),
        ("http://example.com:123", "http://example.com:456", False),
        ("http://example.com:123", "http://example.com", False),
        ("all://example.com", "http://example.com", True),
        ("all://example.com", "https://example.com", True),
        ("http://", "http://example.com", True),
        ("http://", "https://example.com", False),
        ("all://", "https://example.com:123", True),
        ("", "https://example.com:123", True),
    ],
)
def test_url_matches(pattern, url, expected):
    pattern = URLPattern(pattern)
    assert pattern.matches(httpx.URL(url)) == expected


def test_pattern_priority():
    matchers = [
        URLPattern("all://"),
        URLPattern("http://"),
        URLPattern("http://example.com"),
        URLPattern("http://example.com:123"),
    ]
    random.shuffle(matchers)
    assert sorted(matchers) == [
        URLPattern("http://example.com:123"),
        URLPattern("http://example.com"),
        URLPattern("http://"),
        URLPattern("all://"),
    ]


@pytest.mark.parametrize(
    ["pattern", "url", "expected"],
    [
        # CIDR matching (IPv4 and IPv6)
        ("all://192.168.0.0/16", "http://192.168.1.25/", True),
        ("all://192.168.0.0/16", "http://192.169.1.25/", False),
        ("all://192.168.0.0/16", "http://example.com/", False),
        ("all://[2001:db8::]/32", "http://[2001:db8:abcd::1]/", True),
        ("all://[2001:db8::]/32", "http://[2001:db9::1]/", False),
        # Exact IP matching (including canonical compressed IPv6 and trailing dot)
        ("all://[0:0:0:0:0:0:0:1]", "http://[::1]/", True),
        ("all://[::1]", "http://[::2]/", False),
        ("all://127.0.0.1", "http://127.0.0.1./", True),
        ("all://127.0.0.1/notcidr", "http://127.0.0.1/", True),
        # Symmetric IPv4-mapped IPv6 matching
        ("all://192.0.2.1", "http://[::ffff:192.0.2.1]/", True),
        ("all://192.0.2.0/24", "http://[::ffff:192.0.2.42]/", True),
        ("all://[::ffff:192.0.2.1]", "http://192.0.2.1/", True),
        ("all://[::ffff:192.0.2.0]/120", "http://192.0.2.42/", True),
        ("all://[::ffff:192.0.2.0]/120", "http://192.0.3.42/", False),
        ("all://[2001:db8::]/32", "http://192.0.2.1/", False),
        ("all://[2001:db8::1]", "http://192.0.2.1/", False),
        # Explicit default port matching
        ("http://example.com:80", "http://example.com/", True),
        ("http://example.com:80", "http://example.com:8080/", False),
        ("all://example.com:443", "https://example.com/", True),
        ("all://example.com:443", "http://example.com/", False),
        # Trailing-dot FQDN & IDNA wildcard matching
        ("all://*.example.com", "https://sub.example.com./", True),
        ("all://*.example.com", "https://example.com./", False),
        ("all://*example.com", "https://example.com./", True),
        ("all://*.bücher.example", "https://sub.bücher.example/", True),
        ("all://*.bücher.example", "https://bücher.example/", False),
        ("all://*", "https://anything.example/", True),
    ],
)
def test_url_pattern_hardening_matches(pattern, url, expected):
    assert URLPattern(pattern).matches(httpx.URL(url)) == expected


def test_url_pattern_priority_tiers_and_cidr_host_bits():
    matchers = [
        URLPattern("all://"),
        URLPattern("all://*.very-long-wildcard.example.com"),
        URLPattern("all://[2001:db8::]/64"),
        URLPattern("all://10.0.0.0/16"),
        URLPattern("all://[::ffff:192.0.2.0]/120"),
        URLPattern("all://192.0.2.0/24"),
        URLPattern("all://a.b"),
        URLPattern("all://192.0.2.1"),
        URLPattern("http://example.com:80"),
    ]
    random.shuffle(matchers)
    ordered = sorted(matchers)
    # Ported pattern comes first.
    assert ordered[0] == URLPattern("http://example.com:80")
    # Exact hosts/IPs outrank all CIDRs and wildcards regardless of string length.
    assert ordered.index(URLPattern("all://a.b")) < ordered.index(
        URLPattern("all://*.very-long-wildcard.example.com")
    )
    assert ordered.index(URLPattern("all://192.0.2.1")) < ordered.index(
        URLPattern("all://192.0.2.0/24")
    )
    # Narrower CIDRs (fewer host bits) outrank broader CIDRs across IPv4 and IPv6.
    assert ordered.index(URLPattern("all://192.0.2.0/24")) < ordered.index(
        URLPattern("all://10.0.0.0/16")
    )
    assert ordered.index(URLPattern("all://[::ffff:192.0.2.0]/120")) < ordered.index(
        URLPattern("all://10.0.0.0/16")
    )
    assert ordered.index(URLPattern("all://10.0.0.0/16")) < ordered.index(
        URLPattern("all://[2001:db8::]/64")
    )
    # CIDRs outrank wildcards, which outrank catch-all.
    assert ordered.index(URLPattern("all://[2001:db8::]/64")) < ordered.index(
        URLPattern("all://*.very-long-wildcard.example.com")
    )
    assert ordered[-1] == URLPattern("all://")


def test_get_environment_proxies_noproxy_hardening(monkeypatch):
    monkeypatch.setenv(
        "NO_PROXY",
        ", ".join(
            [
                "[::1]:8080",
                "127.0.0.1:8080",
                "127.0.0.1.",
                "2001:db8::/32",
                "LOCALHOST:8080",
                "localhost.",
                "*.example.com",
                "192.168.0.0/99",
                "192.168.0.0/notcidr",
                "[::1]:badport",
                "127.0.0.1:badport",
                "localhost:badport",
            ]
        ),
    )
    proxies = get_environment_proxies()
    assert proxies == {
        "all://[::1]:8080": None,
        "all://127.0.0.1:8080": None,
        "all://127.0.0.1.": None,
        "all://[2001:db8::]/32": None,
        "all://localhost:8080": None,
        "all://localhost.": None,
        "all://*.example.com": None,
    }
