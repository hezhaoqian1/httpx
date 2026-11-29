from __future__ import annotations

import base64

import pytest

import httpx


def test_pr35h_copy_with_and_init_escape_literal_percent_hex_credentials() -> None:
    cases = [
        ("a%40b", "p%20w", b"a%2540b:p%2520w"),
        ("100%25user", "100%25ok", b"100%2525user:100%2525ok"),
        ("u%2f1%3A2", "p%ab%CD%00", b"u%252f1%253A2:p%25ab%25CD%2500"),
        ("%%40", "%25%40", b"%%2540:%2525%2540"),
        ("abc123@ %", "p@ss %", b"abc123%40%20%:p%40ss%20%"),
        ("café%40x", "naïve%20%", b"caf%C3%A9%2540x:na%C3%AFve%2520%"),
        ("plain", "secret", b"plain:secret"),
    ]

    base = httpx.URL("https://example.com/v1")
    for username, password, expected_userinfo in cases:
        u_both = base.copy_with(username=username, password=password)
        assert u_both.userinfo == expected_userinfo
        assert u_both.username == username
        assert u_both.password == password
        assert httpx.URL(str(u_both)) == u_both

        u_init = httpx.URL(
            "https://example.com/v1", username=username, password=password
        )
        assert u_init == u_both
        assert u_init.username == username
        assert u_init.password == password

        # Updating username only and password only in separate steps
        u_step = base.copy_with(username=username).copy_with(password=password)
        assert u_step == u_both
        assert u_step.username == username
        assert u_step.password == password


def test_pr35h_sibling_credential_not_double_escaped() -> None:
    u1 = httpx.URL("https://example.com/").copy_with(username="a%40b", password="p%20w")
    assert u1.userinfo == b"a%2540b:p%2520w"
    assert u1.username == "a%40b"
    assert u1.password == "p%20w"

    u2 = u1.copy_with(username="new%2Fuser")
    assert u2.username == "new%2Fuser"
    assert u2.password == "p%20w"
    assert u2.userinfo == b"new%252Fuser:p%2520w"

    u3 = u1.copy_with(password="new%3Apw")
    assert u3.username == "a%40b"
    assert u3.password == "new%3Apw"
    assert u3.userinfo == b"a%2540b:new%253Apw"

    # Clearing one side preserves the remaining percent-escaped sibling cleanly.
    u_no_user = u1.copy_with(username=None)
    assert u_no_user.username == ""
    assert u_no_user.password == "p%20w"
    assert u_no_user.userinfo == b":p%2520w"

    u_no_pass = u1.copy_with(password=None)
    assert u_no_pass.username == "a%40b"
    assert u_no_pass.password == ""
    assert u_no_pass.userinfo == b"a%2540b"


def test_pr35h_basic_auth_from_url_preserves_literal_percent_hex() -> None:
    seen_auth: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_auth.append(request.headers["Authorization"])
        return httpx.Response(200, text="ok")

    target = httpx.URL("https://auth.example/secret").copy_with(
        username="a%40b", password="p%20w%25"
    )
    with httpx.Client(
        transport=httpx.MockTransport(handler), trust_env=False
    ) as client:
        resp = client.get(target)

    assert resp.status_code == 200
    expected_token = base64.b64encode(b"a%40b:p%20w%25").decode("ascii")
    assert seen_auth == [f"Basic {expected_token}"]


def test_pr35h_credential_control_chars_and_max_url_length_rejected() -> None:
    base = httpx.URL("https://example.com/")

    for bad_kwargs in (
        {"username": "a%40\nb"},
        {"password": "p%20\r\nw"},
        {"username": "%20" * 20_000},
        {"password": "%20" * 20_000},
        {"username": "%20" * 13_106},
    ):
        with pytest.raises(httpx.InvalidURL):
            base.copy_with(**bad_kwargs)
