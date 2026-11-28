from __future__ import annotations

import pytest

import httpx
from httpx._urlparse import urlparse

# ---------------------------------------------------------------------------
# 1. URL.copy_with / urlparse username & password sibling preservation (F-16)
# ---------------------------------------------------------------------------


def test_pr19c_copy_with_username_preserves_password_and_vice_versa() -> None:
    base = httpx.URL("https://alice:secret@example.com:8443/v1?a=1#frag")

    updated_user = base.copy_with(username="bob")
    assert str(updated_user) == "https://bob:secret@example.com:8443/v1?a=1#frag"
    assert updated_user.username == "bob"
    assert updated_user.password == "secret"
    assert updated_user.userinfo == b"bob:secret"

    updated_pass = base.copy_with(password="newpass")
    assert str(updated_pass) == "https://alice:newpass@example.com:8443/v1?a=1#frag"
    assert updated_pass.username == "alice"
    assert updated_pass.password == "newpass"
    assert updated_pass.userinfo == b"alice:newpass"

    # Original URL remains immutable
    assert base.username == "alice"
    assert base.password == "secret"

    # Direct URL(str, username=/password=) and urlparse(str, ...) match copy_with
    direct_user = httpx.URL("https://alice:secret@example.com/p", username="bob")
    assert str(direct_user) == "https://bob:secret@example.com/p"

    direct_pass = httpx.URL("https://alice:secret@example.com/p", password="new")
    assert str(direct_pass) == "https://alice:new@example.com/p"

    parsed = urlparse("https://alice:secret@example.com/p", username="carol")
    assert parsed.userinfo == "carol:secret"


def test_pr19c_copy_with_clearing_adding_and_percent_encoded_credentials() -> None:
    base = httpx.URL("https://alice:secret@example.com/")

    # Clearing one side preserves the other
    no_user = base.copy_with(username=None)
    assert str(no_user) == "https://:secret@example.com/"
    assert no_user.username == ""
    assert no_user.password == "secret"

    empty_user = base.copy_with(username="")
    assert str(empty_user) == "https://:secret@example.com/"

    no_pass = base.copy_with(password=None)
    assert str(no_pass) == "https://alice@example.com/"
    assert no_pass.username == "alice"
    assert no_pass.password == ""

    empty_pass = base.copy_with(password="")
    assert str(empty_pass) == "https://alice@example.com/"

    # Clearing both removes userinfo cleanly
    cleared = base.copy_with(username=None, password=None)
    assert str(cleared) == "https://example.com/"
    assert cleared.userinfo == b""

    # Adding missing sibling credential
    added_pass = httpx.URL("https://alice@example.com/").copy_with(password="s3cr3t")
    assert str(added_pass) == "https://alice:s3cr3t@example.com/"

    added_user = httpx.URL("https://:s3cr3t@example.com/").copy_with(username="alice")
    assert str(added_user) == "https://alice:s3cr3t@example.com/"

    # Lossless preservation of percent-encoded literals (%2520) and colons
    encoded = httpx.URL("https://a%40b:p%2520w@example.com/")
    assert encoded.username == "a@b"
    assert encoded.password == "p%20w"

    enc_u = encoded.copy_with(username="c:d@e")
    assert enc_u.username == "c:d@e"
    assert enc_u.password == "p%20w"
    assert enc_u.userinfo == b"c%3Ad%40e:p%2520w"

    enc_p = encoded.copy_with(password="x:y z")
    assert enc_p.username == "a@b"
    assert enc_p.password == "x:y z"
    assert enc_p.userinfo == b"a%40b:x%3Ay%20z"

    # Existing raw colon in password stays intact when changing username
    colon_pw = httpx.URL("https://alice:a:b@example.com/").copy_with(username="bob")
    assert colon_pw.username == "bob"
    assert colon_pw.password == "a:b"

    # Raw unescaped '@' in string URL userinfo is quoted cleanly when updating sibling
    raw_at = httpx.URL("https://user@gmail.com:p@ss@example.com/", password="new")
    assert raw_at.username == "user@gmail.com"
    assert raw_at.password == "new"
    assert raw_at.userinfo == b"user%40gmail.com:new"

    # Explicit userinfo combined with password/username override
    combo = base.copy_with(userinfo=b"carol:pw2", password="pw3")
    assert combo.username == "carol"
    assert combo.password == "pw3"

    cleared_base = base.copy_with(userinfo=None, password="pw3")
    assert cleared_base.username == ""
    assert cleared_base.password == "pw3"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"username": "bad\nuser"},
        {"username": "bad\r\nuser"},
        {"username": "bad\x00user"},
        {"password": "bad\npass"},
        {"password": "bad\tpass"},
        {"username": "u" * 65537},
        {"password": "p" * 65537},
        {"username": "u" * 40000, "password": "p" * 40000},
        {"userinfo": b"bad@user", "password": "ok"},
    ],
    ids=[
        "username-lf",
        "username-crlf",
        "username-nul",
        "password-lf",
        "password-tab",
        "username-too-long",
        "password-too-long",
        "combined-userinfo-too-long",
        "invalid-userinfo-with-password",
    ],
)
def test_pr19c_copy_with_credential_validation(kwargs: dict[str, object]) -> None:
    base = httpx.URL("https://alice:secret@example.com/")
    with pytest.raises(httpx.InvalidURL):
        base.copy_with(**kwargs)


# ---------------------------------------------------------------------------
# 2. Punycode IDNA-2003 fallback strict STD3/LDH host consistency
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "valid_url,expected_raw_host",
    [
        ("https://xn--n3h/", b"xn--n3h"),
        ("https://xn--n3h./", b"xn--n3h."),
        ("https://xn--n3h.example.com/", b"xn--n3h.example.com"),
        ("https://XN--N3H.EXAMPLE.COM/", b"xn--n3h.example.com"),
        ("https://xn--mller-kva.de/", b"xn--mller-kva.de"),
    ],
)
def test_pr19c_valid_punycode_hosts_preserved(
    valid_url: str, expected_raw_host: bytes
) -> None:
    url = httpx.URL(valid_url)
    assert url.raw_host == expected_raw_host


@pytest.mark.parametrize(
    "bad_host",
    [
        "xn--n3h.<evil>.com",
        "xn--n3h.evil^good.com",
        "xn--n3h.evil%00good.com",
        "xn--n3h.-bad.com",
        "xn--n3h.bad-.com",
        "xn--n3h.a!b.com",
        "xn--n3h.sub_1.example.com",
        "xn--n3h..com",
        "xn--n3h." + ("a" * 64) + ".com",
        "xn--n3h." + ".".join(["a" * 50] * 5) + ".com",
        "xn--n3h.xn--9999999999",
        "xn--mller-kva.<evil>.com",
        "xn--mller-kva.evil%00.com",
        "xn--mller-kva.evil^good.com",
        "xn--mller-kva.a!b.com",
        "xn--n3h.evil/path",
        "xn--n3h.evil?q=1",
        "xn--n3h.evil#frag",
        "xn--mller-kva.evil/path",
    ],
    ids=[
        "idna2003-angle-brackets",
        "idna2003-caret",
        "idna2003-percent-nul",
        "idna2003-leading-hyphen",
        "idna2003-trailing-hyphen",
        "idna2003-bang",
        "idna2003-underscore",
        "idna2003-empty-label",
        "idna2003-label-over-63",
        "idna2003-host-over-253",
        "idna2003-second-label-invalid-punycode",
        "idna2008-angle-brackets",
        "idna2008-percent-nul",
        "idna2008-caret",
        "idna2008-bang",
        "idna2003-slash-via-copy-with",
        "idna2003-query-via-copy-with",
        "idna2003-hash-via-copy-with",
        "idna2008-slash-via-copy-with",
    ],
)
def test_pr19c_punycode_fallback_rejects_non_ldh_and_malformed_hosts(
    bad_host: str,
) -> None:
    if not any(ch in bad_host for ch in "/?#"):
        with pytest.raises(httpx.InvalidURL, match="Invalid IDNA hostname"):
            httpx.URL(f"https://{bad_host}/")
    with pytest.raises(httpx.InvalidURL, match="Invalid IDNA hostname"):
        httpx.URL("https://example.com/").copy_with(host=bad_host)
