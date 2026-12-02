import pytest

import httpx


def test_headers():
    h = httpx.Headers([("a", "123"), ("a", "456"), ("b", "789")])
    assert "a" in h
    assert "A" in h
    assert "b" in h
    assert "B" in h
    assert "c" not in h
    assert h["a"] == "123, 456"
    assert h.get("a") == "123, 456"
    assert h.get("nope", default=None) is None
    assert h.get_list("a") == ["123", "456"]

    assert list(h.keys()) == ["a", "b"]
    assert list(h.values()) == ["123, 456", "789"]
    assert list(h.items()) == [("a", "123, 456"), ("b", "789")]
    assert h.multi_items() == [("a", "123"), ("a", "456"), ("b", "789")]
    assert list(h) == ["a", "b"]
    assert dict(h) == {"a": "123, 456", "b": "789"}
    assert repr(h) == "Headers([('a', '123'), ('a', '456'), ('b', '789')])"
    assert h == [("a", "123"), ("b", "789"), ("a", "456")]
    assert h == [("a", "123"), ("A", "456"), ("b", "789")]
    assert h == {"a": "123", "A": "456", "b": "789"}
    assert h != "a: 123\nA: 456\nb: 789"

    h = httpx.Headers({"a": "123", "b": "789"})
    assert h["A"] == "123"
    assert h["B"] == "789"
    assert h.raw == [(b"a", b"123"), (b"b", b"789")]
    assert repr(h) == "Headers({'a': '123', 'b': '789'})"


def test_header_mutations():
    h = httpx.Headers()
    assert dict(h) == {}
    h["a"] = "1"
    assert dict(h) == {"a": "1"}
    h["a"] = "2"
    assert dict(h) == {"a": "2"}
    h.setdefault("a", "3")
    assert dict(h) == {"a": "2"}
    h.setdefault("b", "4")
    assert dict(h) == {"a": "2", "b": "4"}
    del h["a"]
    assert dict(h) == {"b": "4"}
    assert h.raw == [(b"b", b"4")]


def test_copy_headers_method():
    headers = httpx.Headers({"custom": "example"})
    headers_copy = headers.copy()
    assert headers == headers_copy
    assert headers is not headers_copy


def test_copy_headers_init():
    headers = httpx.Headers({"custom": "example"})
    headers_copy = httpx.Headers(headers)
    assert headers == headers_copy


def test_headers_insert_retains_ordering():
    headers = httpx.Headers({"a": "a", "b": "b", "c": "c"})
    headers["b"] = "123"
    assert list(headers.values()) == ["a", "123", "c"]


def test_headers_insert_appends_if_new():
    headers = httpx.Headers({"a": "a", "b": "b", "c": "c"})
    headers["d"] = "123"
    assert list(headers.values()) == ["a", "b", "c", "123"]


def test_headers_insert_removes_all_existing():
    headers = httpx.Headers([("a", "123"), ("a", "456")])
    headers["a"] = "789"
    assert dict(headers) == {"a": "789"}


def test_headers_delete_removes_all_existing():
    headers = httpx.Headers([("a", "123"), ("a", "456")])
    del headers["a"]
    assert dict(headers) == {}


def test_headers_dict_repr():
    """
    Headers should display with a dict repr by default.
    """
    headers = httpx.Headers({"custom": "example"})
    assert repr(headers) == "Headers({'custom': 'example'})"


def test_headers_encoding_in_repr():
    """
    Headers should display an encoding in the repr if required.
    """
    headers = httpx.Headers({b"custom": "example ☃".encode("utf-8")})
    assert repr(headers) == "Headers({'custom': 'example ☃'}, encoding='utf-8')"


def test_headers_list_repr():
    """
    Headers should display with a list repr if they include multiple identical keys.
    """
    headers = httpx.Headers([("custom", "example 1"), ("custom", "example 2")])
    assert (
        repr(headers) == "Headers([('custom', 'example 1'), ('custom', 'example 2')])"
    )


def test_headers_decode_ascii():
    """
    Headers should decode as ascii by default.
    """
    raw_headers = [(b"Custom", b"Example")]
    headers = httpx.Headers(raw_headers)
    assert dict(headers) == {"custom": "Example"}
    assert headers.encoding == "ascii"


def test_headers_decode_utf_8():
    """
    Headers containing non-ascii codepoints should default to decoding as utf-8.
    """
    raw_headers = [(b"Custom", "Code point: ☃".encode("utf-8"))]
    headers = httpx.Headers(raw_headers)
    assert dict(headers) == {"custom": "Code point: ☃"}
    assert headers.encoding == "utf-8"


def test_headers_decode_iso_8859_1():
    """
    Headers containing non-UTF-8 codepoints should default to decoding as iso-8859-1.
    """
    raw_headers = [(b"Custom", "Code point: ÿ".encode("iso-8859-1"))]
    headers = httpx.Headers(raw_headers)
    assert dict(headers) == {"custom": "Code point: ÿ"}
    assert headers.encoding == "iso-8859-1"


def test_headers_decode_explicit_encoding():
    """
    An explicit encoding may be set on headers in order to force a
    particular decoding.
    """
    raw_headers = [(b"Custom", "Code point: ☃".encode("utf-8"))]
    headers = httpx.Headers(raw_headers)
    headers.encoding = "iso-8859-1"
    assert dict(headers) == {"custom": "Code point: â\x98\x83"}
    assert headers.encoding == "iso-8859-1"


def test_multiple_headers():
    """
    `Headers.get_list` should support both split_commas=False and split_commas=True.
    """
    h = httpx.Headers([("set-cookie", "a, b"), ("set-cookie", "c")])
    assert h.get_list("Set-Cookie") == ["a, b", "c"]

    h = httpx.Headers([("vary", "a, b"), ("vary", "c")])
    assert h.get_list("Vary", split_commas=True) == ["a", "b", "c"]


@pytest.mark.parametrize("header", ["authorization", "proxy-authorization"])
def test_sensitive_headers(header):
    """
    Some headers should be obfuscated because they contain sensitive data.
    """
    value = "s3kr3t"
    h = httpx.Headers({header: value})
    assert repr(h) == "Headers({'%s': '[secure]'})" % header


@pytest.mark.parametrize(
    "headers, output",
    [
        ([("content-type", "text/html")], [("content-type", "text/html")]),
        ([("authorization", "s3kr3t")], [("authorization", "[secure]")]),
        ([("proxy-authorization", "s3kr3t")], [("proxy-authorization", "[secure]")]),
    ],
)
def test_obfuscate_sensitive_headers(headers, output):
    as_dict = {k: v for k, v in output}
    headers_class = httpx.Headers({k: v for k, v in headers})
    assert repr(headers_class) == f"Headers({as_dict!r})"


@pytest.mark.parametrize(
    "value, expected",
    (
        (
            '<http:/.../front.jpeg>; rel=front; type="image/jpeg"',
            [{"url": "http:/.../front.jpeg", "rel": "front", "type": "image/jpeg"}],
        ),
        ("<http:/.../front.jpeg>", [{"url": "http:/.../front.jpeg"}]),
        ("<http:/.../front.jpeg>;", [{"url": "http:/.../front.jpeg"}]),
        (
            '<http:/.../front.jpeg>; type="image/jpeg",<http://.../back.jpeg>;',
            [
                {"url": "http:/.../front.jpeg", "type": "image/jpeg"},
                {"url": "http://.../back.jpeg"},
            ],
        ),
        ("", []),
    ),
)
def test_parse_header_links(value, expected):
    all_links = httpx.Response(200, headers={"link": value}).links.values()
    assert all(link in all_links for link in expected)


def test_parse_header_links_no_link():
    all_links = httpx.Response(200).links
    assert all_links == {}


def test_headers_non_ascii_compatible_encoding_key_normalization():
    # EBCDIC (cp037) is not ASCII-compatible; byte .lower() does not lowercase keys.
    h = httpx.Headers({"X-Test": "val"}, encoding="cp037")
    assert "x-test" in h
    assert h["x-test"] == "val"
    assert h.get_list("X-TEST") == ["val"]

    h["X-Added"] = "two"
    assert h["x-added"] == "two"
    del h["X-TEST"]
    assert "x-test" not in h

    # Copy with encoding conversion between non-ASCII-compatible and ASCII-compatible.
    raw_utf16 = httpx.Headers(
        [(b"X-Odd", b"val")]
    )  # Odd-length bytes trigger UTF-16 UnicodeError fallback safely.
    retyped = httpx.Headers(raw_utf16, encoding="utf-16")
    assert retyped.encoding == "utf-16"

    as_utf8 = httpx.Headers(h, encoding="utf-8")
    assert as_utf8.encoding == "utf-8"

    # Encoding setter re-normalizes both into and out of non-ASCII-compatible encodings.
    setter_h = httpx.Headers([(b"\xe7\x60\xe3\x85\xa2\xa3", b"\xa5\x81\x93")])
    setter_h.encoding = "cp037"
    assert setter_h["x-test"] == "val"
    setter_h.encoding = "utf-8"
    assert setter_h.encoding == "utf-8"


def test_headers_update_encoding_preservation_and_transcoding():
    # Empty update is a no-op; empty target accepts fast-path update.
    empty_target = httpx.Headers({"X-A": "1"}, encoding="utf-8")
    empty_target.update({})
    empty_target.update(None)
    assert empty_target == httpx.Headers({"X-A": "1"}, encoding="utf-8")

    fresh_target = httpx.Headers()
    fresh_target.update({"X-A": "1"})
    assert fresh_target["x-a"] == "1"

    # Explicit UTF-8 target encodes plain dict updates with target encoding.
    h_utf8 = httpx.Headers({"X-A": "1"}, encoding="utf-8")
    h_utf8.update({"X-B": "café"})
    assert h_utf8["x-b"] == "café"
    assert h_utf8.encoding == "utf-8"

    # Implicit UTF-8 target accepts ASCII dicts, non-ASCII dicts, and generators.
    h_imp = httpx.Headers([(b"X-A", "café".encode("utf-8"))])
    assert h_imp.encoding == "utf-8"
    h_imp.update({"X-B": "plain"})
    h_imp.update({"X-C": "naïve"})
    h_imp.update(iter([("X-D", "über")]))  # type: ignore[arg-type]
    assert h_imp["x-a"] == "café"
    assert h_imp["x-b"] == "plain"
    assert h_imp["x-c"] == "naïve"
    assert h_imp["x-d"] == "über"

    # Cross-encoding update transcodes cleanly without mojibake.
    h_explicit_utf8 = httpx.Headers({"X-A": "1", "X-Keep": "ok"}, encoding="utf-8")
    h_explicit_latin1 = httpx.Headers({"X-A": "café"}, encoding="iso-8859-1")
    h_explicit_utf8.update(h_explicit_latin1)
    assert h_explicit_utf8["x-a"] == "café"
    assert h_explicit_utf8["x-keep"] == "ok"

    # Empty target transcoding from explicit iso-8859-1 to implicit target.
    h_empty_imp = httpx.Headers()
    h_empty_imp.update(httpx.Headers({"X-Latin": "café"}, encoding="iso-8859-1"))
    assert h_empty_imp["x-latin"] == "café"
    assert h_empty_imp.encoding == "utf-8"

    # Non-empty implicit iso-8859-1 target re-encodes surviving entries to UTF-8
    # when updated with explicit iso-8859-1 headers.
    h_imp_latin1 = httpx.Headers([(b"X-Keep", b"caf\xe9"), (b"X-Drop", b"old")])
    assert h_imp_latin1.encoding == "iso-8859-1"
    h_imp_latin1.update(
        httpx.Headers({"X-Drop": "new", "X-Add": "naïve"}, encoding="iso-8859-1")
    )
    assert h_imp_latin1["x-keep"] == "café"
    assert h_imp_latin1["x-drop"] == "new"
    assert h_imp_latin1["x-add"] == "naïve"
    assert h_imp_latin1.encoding == "utf-8"

    # Explicit non-ASCII-compatible target transcodes ASCII incoming headers.
    h_cp037 = httpx.Headers(encoding="cp037")
    h_cp037.update(httpx.Headers({"X-A": "hello"}))
    assert h_cp037["x-a"] == "hello"

    # Failed transcoding is atomic and leaves target untouched.
    h_ascii = httpx.Headers({"X-A": "keep"}, encoding="ascii")
    with pytest.raises(UnicodeEncodeError):
        h_ascii.update(httpx.Headers({"X-A": "café"}, encoding="utf-8"))
    assert h_ascii["x-a"] == "keep"


def test_client_preserves_explicit_headers_encoding():
    client = httpx.Client(headers=httpx.Headers({"X-Test": "café"}, encoding="utf-8"))
    assert client.headers.encoding == "utf-8"
    assert client.headers["x-test"] == "café"
    client.close()

    async_client = httpx.AsyncClient(
        headers=httpx.Headers({"X-Test": "café"}, encoding="iso-8859-1")
    )
    assert async_client.headers.encoding == "iso-8859-1"
    assert async_client.headers["x-test"] == "café"


@pytest.mark.parametrize("bad_type", [123, b"utf-8", ["utf-8"], True])
def test_headers_encoding_rejects_non_str(bad_type):
    with pytest.raises(TypeError, match="Invalid type for 'encoding'"):
        httpx.Headers(encoding=bad_type)

    headers = httpx.Headers({"X-A": "1"}, encoding="utf-8")
    with pytest.raises(TypeError, match="Invalid type for 'encoding'"):
        headers.encoding = bad_type
    assert headers.encoding == "utf-8"
    assert headers["x-a"] == "1"


@pytest.mark.parametrize(
    "bad_encoding",
    [
        "",
        "not-a-real-codec",
        "hex",
        "base64",
        "zlib",
        "rot_13",
        "undefined",
        "punycode",
        "idna",
    ],
)
def test_headers_encoding_rejects_unknown_and_non_text_codecs(bad_encoding):
    with pytest.raises(LookupError):
        httpx.Headers(encoding=bad_encoding)

    headers = httpx.Headers({"X-A": "1"}, encoding="utf-8")
    with pytest.raises(LookupError):
        headers.encoding = bad_encoding
    assert headers.encoding == "utf-8"
    assert headers["x-a"] == "1"


def test_headers_encoding_rejects_nul_and_normalizes_str_subclass():
    with pytest.raises(ValueError):
        httpx.Headers(encoding="utf-8\x00")

    class _UnhashableStr(str):
        __hash__ = None  # type: ignore[assignment]

    headers = httpx.Headers({"X-A": "café"}, encoding=_UnhashableStr("utf-8"))
    assert type(headers.encoding) is str
    assert headers.encoding == "utf-8"

    headers.encoding = _UnhashableStr("utf-16-le")
    assert type(headers.encoding) is str
    assert headers.encoding == "utf-16-le"


@pytest.mark.parametrize("encoding", ["utf-16-le", "cp037"])
def test_headers_non_ascii_encoding_multipart_boundary(encoding):
    headers = httpx.Headers(
        {"Content-Type": "multipart/form-data; boundary=custombound123"},
        encoding=encoding,
    )
    request = httpx.Request(
        "POST",
        "https://example.com/",
        headers=headers,
        files={"f": ("a.txt", b"hello")},
    )
    assert b"--custombound123\r\n" in request.read()
