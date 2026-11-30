from __future__ import annotations

import pytest

import httpx
from httpx._urlparse import encode_host, urlparse


@pytest.mark.parametrize(
    "raw_url",
    [
        "https://evil.com\\@trusted.example/api",
        "http://evil.com\\@trusted.example/api",
        "//evil.com\\@trusted.example/api",
        "https://evil.com\\trusted.example/",
        "https://evil.com\\path",
        "https://user:pass\\@trusted.example/api",
        "https://DOMAIN\\user:pw@corp.example/",
        "https://example.com:8080\\@trusted.example/",
        "https://[2001:db8::1]\\@trusted.example/",
        "ftp://evil.com\\@trusted.example/file",
    ],
    ids=[
        "https-userinfo-backslash-at",
        "http-userinfo-backslash-at",
        "scheme-relative-backslash-at",
        "https-host-backslash-host",
        "https-host-backslash-no-slash",
        "password-backslash-at",
        "raw-domain-backslash-userinfo",
        "port-backslash-at",
        "ipv6-backslash-at",
        "ftp-backslash-at",
    ],
)
def test_pr44a_rejects_raw_backslash_in_authority(raw_url: str) -> None:
    with pytest.raises(httpx.InvalidURL, match="Invalid authority"):
        httpx.URL(raw_url)
    with pytest.raises(httpx.InvalidURL, match="Invalid authority"):
        urlparse(raw_url)


@pytest.mark.parametrize(
    "bad_authority",
    [
        "evil.com\\@trusted.example",
        "evil.com\\trusted.example",
        "user\\name@example.com",
    ],
)
def test_pr44a_rejects_raw_backslash_via_authority_kwarg_and_join(
    bad_authority: str,
) -> None:
    with pytest.raises(httpx.InvalidURL, match="Invalid authority"):
        urlparse("https://example.com/", authority=bad_authority)
    with pytest.raises(httpx.InvalidURL, match="Invalid authority"):
        urlparse("https://example.com/", authority=bad_authority, host="good.example")
    base = httpx.URL("https://trusted.example/app")
    with pytest.raises(httpx.InvalidURL, match="Invalid authority"):
        base.join(f"//{bad_authority}/secret")


@pytest.mark.parametrize(
    "bad_host",
    [
        "evil.com/path",
        "evil.com?q=1",
        "evil.com#frag",
        "evil.com\\trusted.example",
        "127.0.0.1/path",
        "127.0.0.1\\trusted",
        "EVIL.COM/ADMIN",
        "evil.com\\?x=1#y",
    ],
    ids=[
        "slash",
        "question",
        "hash",
        "backslash",
        "ipv4-slash",
        "ipv4-backslash",
        "uppercase-slash",
        "mixed-delimiters",
    ],
)
def test_pr44a_rejects_host_delimiters_and_backslash(bad_host: str) -> None:
    base = httpx.URL("https://example.com/v1")

    with pytest.raises(httpx.InvalidURL, match="Invalid URL component 'host'"):
        base.copy_with(host=bad_host)

    with pytest.raises(httpx.InvalidURL, match="Invalid URL component 'host'"):
        httpx.URL(scheme="https", host=bad_host)

    with pytest.raises(httpx.InvalidURL, match="Invalid URL component 'host'"):
        urlparse("https://example.com/v1", host=bad_host)

    with pytest.raises(httpx.InvalidURL, match="Invalid URL component 'host'"):
        base._uri_reference.copy_with(host=bad_host)

    with pytest.raises(httpx.InvalidURL, match="Invalid URL component 'host'"):
        encode_host(bad_host)


@pytest.mark.parametrize(
    "bad_netloc",
    [
        b"evil.com\\@trusted.example",
        b"evil.com\\trusted.example",
        b"evil.com/path",
        b"evil.com?q=1",
        b"evil.com#frag",
        b"evil.com:80/path",
        b"evil.com:80\\@trusted",
        b"[::1]:80/path",
        b"[::1\\bad]",
    ],
    ids=[
        "backslash-at",
        "backslash-host",
        "slash",
        "question",
        "hash",
        "port-slash",
        "port-backslash-at",
        "ipv6-port-slash",
        "ipv6-backslash",
    ],
)
def test_pr44a_rejects_delimiters_and_backslash_in_netloc(bad_netloc: bytes) -> None:
    base = httpx.URL("https://example.com/")
    with pytest.raises(httpx.InvalidURL):
        httpx.URL("https://example.com/", netloc=bad_netloc)
    with pytest.raises(httpx.InvalidURL):
        base.copy_with(netloc=bad_netloc)


@pytest.mark.parametrize(
    "bad_idna_host",
    [
        "xn--n3h.evil/path",
        "xn--n3h.evil?q=1",
        "xn--n3h.evil#frag",
        "xn--n3h.evil\\trusted",
        "xn--mller-kva.evil\\trusted",
        "m\u00fcller.de/path",
        "m\u00fcller.de?q=1",
        "m\u00fcller.de#frag",
        "m\u00fcller.de\\trusted",
    ],
)
def test_pr44a_idna_and_punycode_delimiters_preserve_idna_error(
    bad_idna_host: str,
) -> None:
    with pytest.raises(httpx.InvalidURL, match="Invalid IDNA hostname"):
        httpx.URL("https://example.com/").copy_with(host=bad_idna_host)


@pytest.mark.parametrize(
    "bad_ipv6_host",
    [
        "[::1/path]",
        "[::1?q=1]",
        "[::1#frag]",
        "[::1\\bad]",
        "::1/path",
        "::1\\bad",
    ],
)
def test_pr44a_ipv6_delimiters_rejected(bad_ipv6_host: str) -> None:
    with pytest.raises(httpx.InvalidURL, match="Invalid IPv6 address"):
        httpx.URL("https://example.com/").copy_with(host=bad_ipv6_host)


def test_pr44a_preserves_encoded_backslash_userinfo_and_non_authority_backslashes() -> (
    None
):
    # Percent-encoded %5C in raw URL userinfo must continue working cleanly.
    encoded = httpx.URL("https://DOMAIN%5Cuser:p%5Cw@corp.example/api")
    assert encoded.username == "DOMAIN\\user"
    assert encoded.password == "p\\w"
    assert encoded.userinfo == b"DOMAIN%5Cuser:p%5Cw"
    assert encoded.host == "corp.example"
    assert str(encoded) == "https://DOMAIN%5Cuser:p%5Cw@corp.example/api"

    # Structured username/password/userinfo kwargs must percent-encode '\' to '%5C'.
    by_user_pass = httpx.URL("https://corp.example/api").copy_with(
        username="DOMAIN\\user",
        password="p\\w",
    )
    assert by_user_pass.username == "DOMAIN\\user"
    assert by_user_pass.password == "p\\w"
    assert by_user_pass.userinfo == b"DOMAIN%5Cuser:p%5Cw"
    assert str(by_user_pass) == "https://DOMAIN%5Cuser:p%5Cw@corp.example/api"
    # Round-tripping via copy_with must keep working.
    assert by_user_pass.copy_with(path="/v2").userinfo == b"DOMAIN%5Cuser:p%5Cw"

    by_userinfo = httpx.URL("https://corp.example/api").copy_with(
        userinfo=b"DOMAIN\\user:p\\w"
    )
    assert by_userinfo.userinfo == b"DOMAIN%5Cuser:p%5Cw"
    assert by_userinfo.username == "DOMAIN\\user"
    assert by_userinfo.password == "p\\w"

    # Non-delimiter unsafe characters in host (e.g. space) still percent-encode.
    spaced = httpx.URL("https://example.com/").copy_with(host="foo bar")
    assert spaced.host == "foo%20bar"

    # Backslashes in path, query, and fragment (outside authority) remain accepted.
    non_auth = httpx.URL("https://example.com/a\\b?k=\\v#f\\g")
    assert non_auth.host == "example.com"
    assert non_auth.path == "/a\\b"
    assert non_auth.query == b"k=\\v"
    assert non_auth.fragment == "f\\g"
