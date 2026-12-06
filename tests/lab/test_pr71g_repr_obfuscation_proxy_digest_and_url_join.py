from __future__ import annotations

import typing

import pytest

import httpx


@pytest.mark.parametrize("encoding", ["cp037", "utf-16", "utf-16-le", "utf-32"])
def test_pr71g_bug4_non_ascii_headers_and_proxy_repr_obfuscation(
    encoding: str,
) -> None:
    # 1. Mixed (bytes, str) sensitive header under non-ASCII encoding must obfuscate.
    h_mixed = httpx.Headers(
        typing.cast(
            typing.Any,
            [
                (b"Proxy-Authorization", "Basic TOPSECRET"),
                (b"Authorization", "Bearer TOPSECRET2"),
                ("X-Note", "visible"),
            ],
        ),
        encoding=encoding,
    )
    hr = repr(h_mixed)
    assert "TOPSECRET" not in hr
    assert "TOPSECRET2" not in hr
    assert "'proxy-authorization': '[secure]'" in hr
    assert "'authorization': '[secure]'" in hr
    assert "'x-note': 'visible'" in hr

    if encoding == "cp037":
        p_mixed = httpx.Proxy(
            "http://proxy.example:8080",
            headers=httpx.Headers(
                typing.cast(
                    typing.Any,
                    [
                        (b"Proxy-Authorization", "Basic TOPSECRET"),
                        (b"Authorization", "Bearer TOPSECRET2"),
                    ],
                ),
                encoding=encoding,
            ),
        )
        pr = repr(p_mixed)
        assert "TOPSECRET" not in pr
        assert "TOPSECRET2" not in pr
        assert "'proxy-authorization': '[secure]'" in pr
        assert "'authorization': '[secure]'" in pr

    # 2. Pure raw ASCII (bytes, bytes) sensitive header must not fail decoding.
    h_raw = httpx.Headers(
        [
            (b"Proxy-Authorization", b"Basic c2VjcmV0"),
            (b"X-Raw", b"abc"),
        ],
        encoding=encoding,
    )
    hr_raw = repr(h_raw)
    assert "c2VjcmV0" not in hr_raw
    assert "'proxy-authorization': '[secure]'" in hr_raw

    p_raw = httpx.Proxy("http://proxy.example:8080", headers=h_raw)
    pr_raw = repr(p_raw)
    assert "c2VjcmV0" not in pr_raw
    assert "'proxy-authorization': '[secure]'" in pr_raw

    # 3. Duplicate & encoded sensitive headers preserve list/dict repr contract.
    h_dup = httpx.Headers(
        typing.cast(
            typing.Any,
            [
                ("Authorization", "Bearer SECRET_ENC"),
                (b"Authorization", "Bearer SECRET_RAW"),
            ],
        ),
        encoding=encoding,
    )
    hr_dup = repr(h_dup)
    assert "SECRET_ENC" not in hr_dup
    assert "SECRET_RAW" not in hr_dup
    assert "[('authorization', '[secure]'), ('authorization', '[secure]')]" in hr_dup

    p_dup = httpx.Proxy(
        "http://proxy.example:8080",
        headers=httpx.Headers(
            [
                (b"Authorization", b"Bearer SECRET_A"),
                (b"Authorization", b"Bearer SECRET_B"),
            ],
            encoding=encoding,
        ),
    )
    assert "SECRET_A" not in repr(p_dup)
    assert "SECRET_B" not in repr(p_dup)
    assert "'authorization': '[secure]'" in repr(p_dup)

    p_multi = httpx.Proxy(
        "http://proxy.example:8080",
        headers=httpx.Headers([("X-Tag", "a"), ("X-Tag", "b")]),
    )
    assert "'x-tag': 'a, b'" in repr(p_multi)


@pytest.mark.parametrize("encoding", ["utf-8", "ascii"])
def test_pr71g_bug4_obs_text_headers_and_proxy_repr_no_decode_error(
    encoding: str,
) -> None:
    h = httpx.Headers(
        [
            (b"Authorization", b"Basic \xffSECRET"),
            (b"Proxy-Authorization", b"Digest \xffPSECRET"),
            (b"X-Custom\xff", b"val\xff"),
        ],
        encoding=encoding,
    )
    hr = repr(h)
    assert "SECRET" not in hr
    assert "PSECRET" not in hr
    assert "'authorization': '[secure]'" in hr
    assert "'proxy-authorization': '[secure]'" in hr
    assert "\ufffd" in hr

    p = httpx.Proxy(
        "http://proxy.example:8080",
        headers=httpx.Headers(
            [(b"Proxy-Authorization", b"Basic \xffPSECRET"), (b"X-Ok", b"ok")],
            encoding=encoding,
        ),
    )
    pr = repr(p)
    assert "PSECRET" not in pr
    assert "'proxy-authorization': '[secure]'" in pr
    assert "'x-ok': 'ok'" in pr


@pytest.mark.parametrize(
    "encoding", [None, "utf-8", "ascii", "cp037", "utf-16", "utf-16-le", "utf-32"]
)
@pytest.mark.parametrize("follow_redirects", [True, False])
@pytest.mark.anyio
async def test_pr71g_bug8_strip_same_origin_proxy_authorization_digest(
    encoding: str | None,
    follow_redirects: bool,
) -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/1":
            return httpx.Response(302, headers={"Location": "http://a.example/2"})
        return httpx.Response(200)

    if encoding is None or encoding in ("utf-8", "ascii"):
        hdrs = httpx.Headers(
            [
                (b"Proxy-Authorization", b"Digest username=u, uri=/1, x=\xff"),
                (b"Proxy-Authorization", b"DigestX keepme"),
                (b"Proxy-Authorization", b"Basic dXNlcjpwYXNz"),
            ],
            encoding=encoding,
        )
        expected = [b"DigestX keepme", b"Basic dXNlcjpwYXNz"]
        encoded_proxy_key: bytes | None = None
    else:
        hdrs = httpx.Headers(
            typing.cast(
                typing.Any,
                [
                    (b"Proxy-Authorization", "Digest username=u, uri=/1"),
                    ("Proxy-Authorization", "Digest realm=r"),
                    (b"Proxy-Authorization", "DigestX keepme"),
                    (b"Proxy-Authorization", "Basic dXNlcjpwYXNz"),
                ],
            ),
            encoding=encoding,
        )
        expected = [
            "DigestX keepme".encode(encoding),
            "Basic dXNlcjpwYXNz".encode(encoding),
        ]
        encoded_proxy_key = "Proxy-Authorization".encode(encoding)

    with httpx.Client(transport=httpx.MockTransport(_handler)) as sc:
        rs = sc.send(
            httpx.Request("GET", "http://a.example/1", headers=hdrs),
            follow_redirects=follow_redirects,
        )
        hop2_s = rs.request if follow_redirects else rs.next_request
        assert hop2_s is not None
        raw_s = [
            v
            for k, v in hop2_s.headers.raw
            if k.lower() == b"proxy-authorization"
            or (encoded_proxy_key is not None and k == encoded_proxy_key)
        ]
        assert raw_s == expected

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as ac:
        ra = await ac.send(
            httpx.Request("GET", "http://a.example/1", headers=hdrs),
            follow_redirects=follow_redirects,
        )
        hop2_a = ra.request if follow_redirects else ra.next_request
        assert hop2_a is not None
        raw_a = [
            v
            for k, v in hop2_a.headers.raw
            if k.lower() == b"proxy-authorization"
            or (encoded_proxy_key is not None and k == encoded_proxy_key)
        ]
        assert raw_a == expected


def test_pr71g_bug7_url_join_relative_dot_segment_double_slash() -> None:
    cases = [
        ("a/b", "..//evil.com", "/.//evil.com"),
        ("/a", "..//evil.com", "/.//evil.com"),
        ("/a", "/..//evil.com", "/.//evil.com"),
        ("a", ".///evil.com", "/.//evil.com"),
        ("a/b", "..//evil.com?x=1#frag", "/.//evil.com?x=1#frag"),
    ]
    for base, rel, expected in cases:
        joined = httpx.URL(base).join(rel)
        assert str(joined) == expected
        assert joined.scheme == ""
        assert joined.host == ""
        assert httpx.URL(str(joined)) == joined
        resolved = httpx.URL("https://origin.example/dir/page").join(joined)
        assert resolved.host == "origin.example"
        assert resolved.path == "//evil.com"

    # Network-path reference keeps its authority; explicit URL(path="//abc") fails.
    net_ref = httpx.URL("a/b").join("//evil.com/p")
    assert net_ref.host == "evil.com"
    assert net_ref.path == "/p"
    with pytest.raises(
        httpx.InvalidURL, match="Relative URLs cannot have a path starting with '//'"
    ):
        httpx.URL(path="//abc")
