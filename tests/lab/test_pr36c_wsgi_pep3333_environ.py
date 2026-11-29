from __future__ import annotations

import typing
import wsgiref.util
import wsgiref.validate

import httpx

if typing.TYPE_CHECKING:  # pragma: no cover
    from _typeshed.wsgi import StartResponse, WSGIApplication, WSGIEnvironment


def _make_validated_capture_app(
    captured: list[dict[str, str]],
) -> WSGIApplication:
    def _app(
        environ: WSGIEnvironment, start_response: StartResponse
    ) -> typing.Iterable[bytes]:
        # PEP 3333: every non-extension string in environ must be ISO-8859-1.
        for key, value in environ.items():
            if "." not in key and isinstance(value, str):
                value.encode("latin-1")

        captured.append(
            {
                "PATH_INFO": environ["PATH_INFO"],
                "QUERY_STRING": environ["QUERY_STRING"],
                "SERVER_NAME": environ["SERVER_NAME"],
                "SERVER_PORT": environ["SERVER_PORT"],
                "HTTP_HOST": environ.get("HTTP_HOST", ""),
                "SCRIPT_NAME": environ["SCRIPT_NAME"],
                "REQUEST_METHOD": environ["REQUEST_METHOD"],
                "URL_SCHEME": environ["wsgi.url_scheme"],
                "REQUEST_URI": wsgiref.util.request_uri(environ),
            }
        )
        start_response("200 OK", [("Content-Type", "text/plain")])
        return [b"ok"]

    return wsgiref.validate.validator(_app)


def test_pr36c_wsgi_path_info_pep3333_latin1_and_raw_bytes() -> None:
    captured: list[dict[str, str]] = []
    transport = httpx.WSGITransport(app=_make_validated_capture_app(captured))

    with httpx.Client(transport=transport, trust_env=False) as client:
        # 1. UTF-8 percent-encoded and direct Unicode paths decode via PEP 3333
        utf8_cases = (
            ("http://example.org/caf%C3%A9", "/café", "http://example.org/caf%C3%A9"),
            (
                "http://example.org/%E4%B8%AD%E6%96%87",
                "/中文",
                "http://example.org/%E4%B8%AD%E6%96%87",
            ),
            (
                "http://example.org/中文",
                "/中文",
                "http://example.org/%E4%B8%AD%E6%96%87",
            ),
            (
                "http://example.org/caf%C3%A9/中文?q=%E4%B8%AD",
                "/café/中文",
                "http://example.org/caf%C3%A9/%E4%B8%AD%E6%96%87?q=%E4%B8%AD",
            ),
        )
        for url, expected_unicode_path, expected_uri in utf8_cases:
            resp = client.get(url)
            assert resp.status_code == 200
            env = captured[-1]
            raw_path = env["PATH_INFO"].encode("latin-1")
            assert raw_path == expected_unicode_path.encode("utf-8")
            assert raw_path.decode("utf-8") == expected_unicode_path
            assert env["REQUEST_URI"] == expected_uri

        # 2. Raw non-UTF-8 byte paths preserved losslessly via latin-1 (no U+FFFD)
        raw_cases = (
            ("http://example.org/%ff", b"/\xff"),
            ("http://example.org/raw%ffbyte", b"/raw\xffbyte"),
        )
        for url, expected_bytes in raw_cases:
            resp = client.get(url)
            assert resp.status_code == 200
            env = captured[-1]
            assert env["PATH_INFO"].encode("latin-1") == expected_bytes

        # 3. Empty path, spaces, '+', encoded slash, query stripping, partial '%'
        misc_cases = (
            ("http://example.org", "/", ""),
            ("http://example.org/", "/", ""),
            ("http://example.org?k=1", "/", "k=1"),
            ("http://example.org/a%20b?k=1&v=%E4%B8%AD", "/a b", "k=1&v=%E4%B8%AD"),
            ("http://example.org/a+b", "/a+b", ""),
            ("http://example.org/a%2Fb", "/a/b", ""),
            ("http://example.org/100%", "/100%", ""),
            ("http://example.org/%zz", "/%zz", ""),
        )
        for url, expected_path_info, expected_query in misc_cases:
            resp = client.get(url)
            assert resp.status_code == 200
            env = captured[-1]
            assert env["PATH_INFO"] == expected_path_info
            assert env["QUERY_STRING"] == expected_query


def test_pr36c_wsgi_server_name_punycode_idn_ipv4_ipv6_and_empty_host() -> None:
    captured: list[dict[str, str]] = []
    transport = httpx.WSGITransport(app=_make_validated_capture_app(captured))

    with httpx.Client(transport=transport, trust_env=False) as client:
        # 1. IDN host + Unicode path -> ASCII punycode SERVER_NAME matching HTTP_HOST
        r_idn = client.get("http://中国.icom.museum/路径?a=1")
        assert r_idn.status_code == 200
        env_idn = captured[-1]
        assert env_idn["SERVER_NAME"] == "xn--fiqs8s.icom.museum"
        assert env_idn["SERVER_NAME"].isascii()
        assert env_idn["HTTP_HOST"] == "xn--fiqs8s.icom.museum"
        assert env_idn["SERVER_PORT"] == "80"
        assert env_idn["PATH_INFO"].encode("latin-1").decode("utf-8") == "/路径"
        assert env_idn["QUERY_STRING"] == "a=1"

        # 2. IDN host over HTTPS with explicit port
        r_idn_tls = client.get("https://中国.icom.museum:8443/caf%C3%A9")
        assert r_idn_tls.status_code == 200
        env_idn_tls = captured[-1]
        assert env_idn_tls["SERVER_NAME"] == "xn--fiqs8s.icom.museum"
        assert env_idn_tls["SERVER_PORT"] == "8443"
        assert env_idn_tls["HTTP_HOST"] == "xn--fiqs8s.icom.museum:8443"
        assert env_idn_tls["URL_SCHEME"] == "https"
        assert env_idn_tls["PATH_INFO"].encode("latin-1").decode("utf-8") == "/café"

        # 3. IPv4, IPv6, and normalized ASCII hosts
        host_cases = (
            ("http://127.0.0.1:8080/v4", "127.0.0.1", "8080", "127.0.0.1:8080"),
            ("http://[::1]:8080/v6", "::1", "8080", "[::1]:8080"),
            ("http://EXAMPLE.ORG/ascii", "example.org", "80", "example.org"),
        )
        for url, expected_server, expected_port, expected_http_host in host_cases:
            resp = client.get(url)
            assert resp.status_code == 200
            env = captured[-1]
            assert env["SERVER_NAME"] == expected_server
            assert env["SERVER_NAME"].isascii()
            assert env["SERVER_PORT"] == expected_port
            assert env["HTTP_HOST"] == expected_http_host

    # 4. Empty host direct transport dispatch
    req_empty_host = httpx.Request("GET", "http:///no-host")
    resp_empty = transport.handle_request(req_empty_host)
    resp_empty.read()
    assert resp_empty.status_code == 200
    env_empty = captured[-1]
    assert env_empty["SERVER_NAME"] == ""
    assert env_empty["PATH_INFO"] == "/no-host"
