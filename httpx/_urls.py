from __future__ import annotations

import typing
from collections.abc import Iterable, Mapping
from urllib.parse import parse_qs, quote_plus, unquote

import idna

from ._exceptions import InvalidURL
from ._types import QueryParamTypes
from ._urlparse import (
    MAX_URL_LENGTH,
    UNRESERVED_CHARACTERS,
    ParseResult,
    _check_conflicting_kwargs,
    _check_url_length,
    normalize_port,
    urlparse,
    validate_path,
)
from ._utils import primitive_value_to_str

__all__ = ["URL", "QueryParams"]

_URL_ALLOWED_KWARGS: dict[str, type[typing.Any]] = {
    "scheme": str,
    "username": str,
    "password": str,
    "userinfo": bytes,
    "host": str,
    "port": int,
    "netloc": bytes,
    "path": str,
    "query": bytes,
    "raw_path": bytes,
    "fragment": str,
    "params": object,
}
_tuple_new = tuple.__new__


def _remove_dot_segments(path: str) -> str:
    """
    Remove '.' and '..' segments from a URL path per RFC 3986 Section 5.2.4.
    """
    if "." not in path:
        return path

    output: list[str] = []
    i = 0
    n = len(path)
    while i < n:
        if path.startswith("../", i):
            i += 3
        elif path.startswith("./", i):
            i += 2
        elif path.startswith("/./", i):
            i += 2
        elif path[i:] == "/.":
            output.append("/")
            break
        elif path.startswith("/../", i):
            i += 3
            if output:
                output.pop()
        elif path[i:] == "/..":
            if output:
                output.pop()
            output.append("/")
            break
        elif path[i:] in (".", ".."):
            break
        else:
            next_slash = path.find("/", i + 1)
            if next_slash == -1:
                output.append(path[i:])
                break
            output.append(path[i:next_slash])
            i = next_slash

    return "".join(output)


class URL:
    """
    url = httpx.URL("HTTPS://jo%40email.com:a%20secret@müller.de:1234/pa%20th?search=ab#anchorlink")

    assert url.scheme == "https"
    assert url.username == "jo@email.com"
    assert url.password == "a secret"
    assert url.userinfo == b"jo%40email.com:a%20secret"
    assert url.host == "müller.de"
    assert url.raw_host == b"xn--mller-kva.de"
    assert url.port == 1234
    assert url.netloc == b"xn--mller-kva.de:1234"
    assert url.path == "/pa th"
    assert url.query == b"?search=ab"
    assert url.raw_path == b"/pa%20th?search=ab"
    assert url.fragment == "anchorlink"

    The components of a URL are broken down like this:

       https://jo%40email.com:a%20secret@müller.de:1234/pa%20th?search=ab#anchorlink
    [scheme]   [  username  ] [password] [ host ][port][ path ] [ query ] [fragment]
               [       userinfo        ] [   netloc   ][    raw_path    ]

    Note that:

    * `url.scheme` is normalized to always be lowercased.

    * `url.host` is normalized to always be lowercased. Internationalized domain
      names are represented in unicode, without IDNA encoding applied. For instance:

      url = httpx.URL("http://中国.icom.museum")
      assert url.host == "中国.icom.museum"
      url = httpx.URL("http://xn--fiqs8s.icom.museum")
      assert url.host == "中国.icom.museum"

    * `url.raw_host` is normalized to always be lowercased, and is IDNA encoded.

      url = httpx.URL("http://中国.icom.museum")
      assert url.raw_host == b"xn--fiqs8s.icom.museum"
      url = httpx.URL("http://xn--fiqs8s.icom.museum")
      assert url.raw_host == b"xn--fiqs8s.icom.museum"

    * `url.port` is either None or an integer. URLs that include the default port for
      "http", "https", "ws", "wss", and "ftp" schemes have their port
      normalized to `None`.

      assert httpx.URL("http://example.com") == httpx.URL("http://example.com:80")
      assert httpx.URL("http://example.com").port is None
      assert httpx.URL("http://example.com:80").port is None

    * `url.userinfo` is raw bytes, without URL escaping. Usually you'll want to work
      with `url.username` and `url.password` instead, which handle the URL escaping.

    * `url.raw_path` is raw bytes of both the path and query, without URL escaping.
      This portion is used as the target when constructing HTTP requests. Usually you'll
      want to work with `url.path` instead.

    * `url.query` is raw bytes, without URL escaping. A URL query string portion can
      only be properly URL escaped when decoding the parameter names and values
      themselves.
    """

    def __init__(self, url: URL | str = "", **kwargs: typing.Any) -> None:
        if not kwargs:
            if isinstance(url, str):
                self._uri_reference = urlparse(url)
                return
            if isinstance(url, URL):
                self._uri_reference = url._uri_reference
                return
        else:
            # Perform type checking for all supported keyword arguments.
            for key, value in kwargs.items():
                expected_type = _URL_ALLOWED_KWARGS.get(key)
                if expected_type is None:
                    message = f"{key!r} is an invalid keyword argument for URL()"
                    raise TypeError(message)
                if value is not None:
                    if not isinstance(value, expected_type):
                        expected = expected_type.__name__
                        seen = type(value).__name__
                        message = f"Argument {key!r} must be {expected} but got {seen}"
                        raise TypeError(message)
                    if isinstance(value, bytes):
                        try:
                            kwargs[key] = value.decode("ascii")
                        except UnicodeDecodeError as exc:
                            raise InvalidURL(
                                f"Invalid non-ASCII bytes for URL component {key!r}"
                            ) from exc

            if len(kwargs) > 1:
                _check_conflicting_kwargs(kwargs)

            if "params" in kwargs:
                # Replace any "params" keyword with the raw "query" instead.
                #
                # Ensure that empty params use `kwargs["query"] = None` rather
                # than `kwargs["query"] = ""`, so that generated URLs do not
                # include an empty trailing "?".
                params = kwargs.pop("params")
                if params is None:
                    kwargs["query"] = None
                elif type(params) is QueryParams:
                    kwargs["query"] = str(params) if params else None
                elif type(params) is dict:
                    fast_query = _encode_query_dict_fast(params)
                    if fast_query is not None:
                        if not kwargs and type(url) is URL:
                            if len(fast_query) > MAX_URL_LENGTH:
                                raise InvalidURL("URL component 'query' too long")
                            ref = url._uri_reference
                            self._uri_reference = _check_url_length(
                                _tuple_new(
                                    ParseResult,
                                    (
                                        ref.scheme,
                                        ref.userinfo,
                                        ref.host,
                                        ref.port,
                                        ref.path,
                                        fast_query or None,
                                        ref.fragment,
                                    ),
                                )
                            )
                            return
                        kwargs["query"] = fast_query or None
                    else:
                        query_params = QueryParams(params)
                        kwargs["query"] = str(query_params) if query_params else None
                else:
                    query_params = QueryParams(params)
                    kwargs["query"] = str(query_params) if query_params else None

            if isinstance(url, str):
                self._uri_reference = urlparse(url, **kwargs)
                return
            if isinstance(url, URL):
                self._uri_reference = url._uri_reference.copy_with(**kwargs)
                return

        raise TypeError(
            "Invalid type for url.  Expected str or httpx.URL,"
            f" got {type(url)}: {url!r}"
        )

    @property
    def scheme(self) -> str:
        """
        The URL scheme, such as "http", "https".
        Always normalised to lowercase.
        """
        return self._uri_reference.scheme

    @property
    def raw_scheme(self) -> bytes:
        """
        The raw bytes representation of the URL scheme, such as b"http", b"https".
        Always normalised to lowercase.
        """
        return self._uri_reference.scheme.encode("ascii")

    @property
    def userinfo(self) -> bytes:
        """
        The URL userinfo as a raw bytestring.
        For example: b"jo%40email.com:a%20secret".
        """
        return self._uri_reference.userinfo.encode("ascii")

    @property
    def username(self) -> str:
        """
        The URL username as a string, with URL decoding applied.
        For example: "jo@email.com"
        """
        userinfo = self._uri_reference.userinfo
        return unquote(userinfo.partition(":")[0])

    @property
    def password(self) -> str:
        """
        The URL password as a string, with URL decoding applied.
        For example: "a secret"
        """
        userinfo = self._uri_reference.userinfo
        return unquote(userinfo.partition(":")[2])

    @property
    def host(self) -> str:
        """
        The URL host as a string.
        Always normalized to lowercase, with IDNA hosts decoded into unicode.

        Examples:

        url = httpx.URL("http://www.EXAMPLE.org")
        assert url.host == "www.example.org"

        url = httpx.URL("http://中国.icom.museum")
        assert url.host == "中国.icom.museum"

        url = httpx.URL("http://xn--fiqs8s.icom.museum")
        assert url.host == "中国.icom.museum"

        url = httpx.URL("https://[::ffff:192.168.0.1]")
        assert url.host == "::ffff:192.168.0.1"
        """
        host: str = self._uri_reference.host

        if "xn--" in host and (host.startswith("xn--") or ".xn--" in host):
            try:
                host = idna.decode(host)
            except idna.IDNAError:
                pass

        return host

    @property
    def raw_host(self) -> bytes:
        """
        The raw bytes representation of the URL host.
        Always normalized to lowercase, and IDNA encoded.

        Examples:

        url = httpx.URL("http://www.EXAMPLE.org")
        assert url.raw_host == b"www.example.org"

        url = httpx.URL("http://中国.icom.museum")
        assert url.raw_host == b"xn--fiqs8s.icom.museum"

        url = httpx.URL("http://xn--fiqs8s.icom.museum")
        assert url.raw_host == b"xn--fiqs8s.icom.museum"

        url = httpx.URL("https://[::ffff:192.168.0.1]")
        assert url.raw_host == b"::ffff:192.168.0.1"
        """
        return self._uri_reference.host.encode("ascii")

    @property
    def port(self) -> int | None:
        """
        The URL port as an integer.

        Note that the URL class performs port normalization as per the WHATWG spec.
        Default ports for "http", "https", "ws", "wss", and "ftp" schemes are always
        treated as `None`.

        For example:

        assert httpx.URL("http://www.example.com") == httpx.URL("http://www.example.com:80")
        assert httpx.URL("http://www.example.com:80").port is None
        """
        return self._uri_reference.port

    @property
    def netloc(self) -> bytes:
        """
        Either `<host>` or `<host>:<port>` as bytes.
        Always normalized to lowercase, and IDNA encoded.

        This property may be used for generating the value of a request
        "Host" header.
        """
        return self._uri_reference.netloc.encode("ascii")

    @property
    def path(self) -> str:
        """
        The URL path as a string. Excluding the query string, and URL decoded.

        For example:

        url = httpx.URL("https://example.com/pa%20th")
        assert url.path == "/pa th"
        """
        path = self._uri_reference.path or "/"
        return unquote(path)

    @property
    def query(self) -> bytes:
        """
        The URL query string, as raw bytes, excluding the leading b"?".

        This is necessarily a bytewise interface, because we cannot
        perform URL decoding of this representation until we've parsed
        the keys and values into a QueryParams instance.

        For example:

        url = httpx.URL("https://example.com/?filter=some%20search%20terms")
        assert url.query == b"filter=some%20search%20terms"
        """
        query = self._uri_reference.query or ""
        return query.encode("ascii")

    @property
    def params(self) -> QueryParams:
        """
        The URL query parameters, neatly parsed and packaged into an immutable
        multidict representation.
        """
        return QueryParams(self._uri_reference.query)

    @property
    def raw_path(self) -> bytes:
        """
        The complete URL path and query string as raw bytes.
        Used as the target when constructing HTTP requests.

        For example:

        GET /users?search=some%20text HTTP/1.1
        Host: www.example.org
        Connection: close
        """
        path = self._uri_reference.path or "/"
        if self._uri_reference.query is not None:
            path += "?" + self._uri_reference.query
        return path.encode("ascii")

    @property
    def fragment(self) -> str:
        """
        The URL fragments, as used in HTML anchors.
        As a string, without the leading '#'.
        """
        return unquote(self._uri_reference.fragment or "")

    @property
    def is_absolute_url(self) -> bool:
        """
        Return `True` for absolute URLs such as 'http://example.com/path',
        and `False` for relative URLs such as '/path'.
        """
        # We don't use `.is_absolute` from `rfc3986` because it treats
        # URLs with a fragment portion as not absolute.
        # What we actually care about is if the URL provides
        # a scheme and hostname to which connections should be made.
        return bool(self._uri_reference.scheme and self._uri_reference.host)

    @property
    def is_relative_url(self) -> bool:
        """
        Return `False` for absolute URLs such as 'http://example.com/path',
        and `True` for relative URLs such as '/path'.
        """
        return not self.is_absolute_url

    def _copy_with_query(self, query_str: str | None) -> URL:
        ref = self._uri_reference
        result = URL.__new__(URL)
        result._uri_reference = _check_url_length(
            _tuple_new(
                ParseResult,
                (
                    ref.scheme,
                    ref.userinfo,
                    ref.host,
                    ref.port,
                    ref.path,
                    query_str,
                    ref.fragment,
                ),
            )
        )
        return result

    def copy_with(self, **kwargs: typing.Any) -> URL:
        """
        Copy this URL, returning a new URL with some components altered.
        Accepts the same set of parameters as the components that are made
        available via properties on the `URL` class.

        For example:

        url = httpx.URL("https://www.example.com").copy_with(
            username="jo@gmail.com", password="a secret"
        )
        assert url == "https://jo%40email.com:a%20secret@www.example.com"
        """
        if not kwargs:
            result = URL.__new__(URL)
            result._uri_reference = self._uri_reference
            return result
        if len(kwargs) == 1:
            if "params" in kwargs:
                params = kwargs["params"]
                if type(params) is QueryParams:
                    query_str: str | None = None
                    if params._dict:
                        query_str = str(params)
                        if len(query_str) > MAX_URL_LENGTH:
                            raise InvalidURL("URL component 'query' too long")
                    return self._copy_with_query(query_str)
                if type(params) is dict:
                    fast_query = _encode_query_dict_fast(params)
                    if fast_query is not None:
                        if len(fast_query) > MAX_URL_LENGTH:
                            raise InvalidURL("URL component 'query' too long")
                        return self._copy_with_query(fast_query or None)
            elif "raw_path" in kwargs:
                raw_path = kwargs["raw_path"]
                if raw_path is None:
                    raw_path_str: str | None = None
                elif isinstance(raw_path, bytes):
                    try:
                        raw_path_str = raw_path.decode("ascii")
                    except UnicodeDecodeError as exc:
                        raise InvalidURL(
                            "Invalid non-ASCII bytes for URL component 'raw_path'"
                        ) from exc
                else:
                    raise TypeError(
                        "Argument 'raw_path' must be bytes"
                        f" but got {type(raw_path).__name__}"
                    )
                result = URL.__new__(URL)
                result._uri_reference = self._uri_reference._copy_with_raw_path(
                    raw_path_str
                )
                return result
        return URL(self, **kwargs)

    def copy_set_param(self, key: str, value: typing.Any = None) -> URL:
        return self.copy_with(params=self.params.set(key, value))

    def copy_add_param(self, key: str, value: typing.Any = None) -> URL:
        return self.copy_with(params=self.params.add(key, value))

    def copy_remove_param(self, key: str) -> URL:
        return self.copy_with(params=self.params.remove(key))

    def copy_merge_params(self, params: QueryParamTypes) -> URL:
        return self.copy_with(params=self.params.merge(params))

    def join(self, url: URL | str) -> URL:
        """
        Return an absolute URL, using this URL as the base.

        Eg.

        url = httpx.URL("https://www.example.com/test")
        url = url.join("/new/path")
        assert url == "https://www.example.com/new/path"
        """
        if isinstance(url, str):
            ref = urlparse(url)
        elif isinstance(url, URL):
            ref = url._uri_reference
        else:
            raise TypeError(
                "Invalid type for url.  Expected str or httpx.URL,"
                f" got {type(url)}: {url!r}"
            )
        base_ref = self._uri_reference

        # RFC 3986 Section 5.2.2 reference resolution directly on ParseResult
        # components to avoid string round-trip authority/scheme hijacks and
        # preserve explicit empty queries ('?').
        if ref.scheme:
            scheme = ref.scheme
            userinfo = ref.userinfo
            host = ref.host
            port = ref.port
            raw_path = ref.path
            path = _remove_dot_segments(raw_path)
            query = ref.query
        elif ref.userinfo or ref.host or ref.port is not None:
            scheme = base_ref.scheme
            userinfo = ref.userinfo
            host = ref.host
            port = normalize_port(ref.port, scheme)
            raw_path = ref.path
            path = _remove_dot_segments(raw_path)
            query = ref.query
        else:
            scheme = base_ref.scheme
            userinfo = base_ref.userinfo
            host = base_ref.host
            port = base_ref.port
            if ref.path == "":
                raw_path = base_ref.path
                path = base_ref.path
                query = ref.query if ref.query is not None else base_ref.query
            else:
                if ref.path.startswith("/"):
                    raw_path = ref.path
                else:
                    if base_ref.path == "" and (
                        base_ref.userinfo or base_ref.host or base_ref.port is not None
                    ):
                        raw_path = "/" + ref.path
                    elif "/" in base_ref.path:
                        raw_path = base_ref.path.rsplit("/", 1)[0] + "/" + ref.path
                    else:
                        raw_path = ref.path
                path = _remove_dot_segments(raw_path)
                query = ref.query

        has_scheme = bool(scheme)
        has_authority = bool(userinfo or host or port is not None)
        if not has_scheme and not has_authority:
            if ":" in path.partition("/")[0] and ":" not in raw_path.partition("/")[0]:
                # RFC 3986 §4.2: a relative-path reference whose first segment
                # contains ':' must be preceded by './' to avoid scheme smuggling.
                path = "./" + path
            elif path.startswith("//") and not raw_path.startswith("//"):
                # WHATWG URL §4.5 / RFC 3986 §3.3: dot-segment collapse of valid
                # relative URLs can yield a leading '//'; disambiguate with '/.'
                # so serializing or re-parsing never smuggles an authority.
                path = "/." + path
        validate_path(path, has_scheme=has_scheme, has_authority=has_authority)

        parsed = _check_url_length(
            _tuple_new(
                ParseResult,
                (
                    scheme,
                    userinfo,
                    host,
                    port,
                    path,
                    query,
                    ref.fragment,
                ),
            )
        )

        result = URL.__new__(URL)
        result._uri_reference = parsed
        return result

    def __hash__(self) -> int:
        return hash(str(self))

    def __eq__(self, other: typing.Any) -> bool:
        if isinstance(other, URL):
            return self._uri_reference == other._uri_reference
        if isinstance(other, str):
            ref = self._uri_reference
            if str(ref) == other and (
                ref.authority
                or (
                    not ref.path.startswith("//")
                    and (ref.scheme or ":" not in ref.path.split("/", 1)[0])
                )
            ):
                return True
            try:
                return ref == URL(other)._uri_reference
            except InvalidURL:
                return False
        return False

    def __str__(self) -> str:
        return str(self._uri_reference)

    def _masked_str(self) -> str:
        scheme, userinfo, host, port, path, query, fragment = self._uri_reference

        if ":" not in userinfo:
            return str(self._uri_reference)

        # Mask any password component.
        userinfo = f"{userinfo.split(':', 1)[0]}:[secure]"
        authority = "".join(
            [
                f"{userinfo}@",
                f"[{host}]" if ":" in host else host,
                f":{port}" if port is not None else "",
            ]
        )
        return "".join(
            [
                f"{self.scheme}:" if scheme else "",
                f"//{authority}",
                path,
                f"?{query}" if query is not None else "",
                f"#{fragment}" if fragment is not None else "",
            ]
        )

    def __repr__(self) -> str:
        return f"{self.__class__.__name__}({self._masked_str()!r})"

    @property
    def raw(self) -> tuple[bytes, bytes, int, bytes]:  # pragma: nocover
        import collections
        import warnings

        warnings.warn("URL.raw is deprecated.")
        RawURL = collections.namedtuple(
            "RawURL", ["raw_scheme", "raw_host", "port", "raw_path"]
        )
        return RawURL(
            raw_scheme=self.raw_scheme,
            raw_host=self.raw_host,
            port=self.port,
            raw_path=self.raw_path,
        )


def _quote_query_plus(value: str) -> str:
    try:
        return quote_plus(value)
    except UnicodeEncodeError as exc:
        raise InvalidURL(f"Invalid non-UTF-8 character in query: {exc}") from None


def _unpack_query_item(item: typing.Any) -> tuple[typing.Any, typing.Any]:
    if isinstance(item, (str, bytes, bytearray, memoryview, Mapping)) or not isinstance(
        item, Iterable
    ):
        raise TypeError(
            "Invalid query param item. Expected a (key, value) pair, "
            f"got {type(item).__name__}."
        )
    pair = tuple(item)
    if len(pair) != 2:
        raise ValueError(
            f"Invalid query param item. Expected a 2-tuple, got length {len(pair)}."
        )
    return pair[0], pair[1]


def _encode_query_dict_fast(params: dict[typing.Any, typing.Any]) -> str | None:
    if not params:
        return ""
    parts: list[str] = []
    append = parts.append
    unreserved = UNRESERVED_CHARACTERS
    for k, v in params.items():
        if type(k) is not str:
            return None
        v_type = type(v)
        if v_type is str:
            ev = v if not v.rstrip(unreserved) else _quote_query_plus(v)
        elif v_type is int:
            ev = str(v)
        else:
            return None
        ek = k if not k.rstrip(unreserved) else _quote_query_plus(k)
        append(f"{ek}={ev}")
    return "&".join(parts)


class QueryParams(typing.Mapping[str, str]):
    """
    URL query parameters, as a multi-dict.
    """

    def __init__(self, *args: QueryParamTypes | None, **kwargs: typing.Any) -> None:
        if len(args) > 1:
            raise TypeError(
                "QueryParams() takes at most 1 positional argument "
                f"({len(args)} given)."
            )
        if args and kwargs:
            raise TypeError("Cannot mix positional and keyword arguments.")

        value = args[0] if args else kwargs

        if value is None:
            self._dict: dict[str, list[str]] = {}
            return

        if type(value) is not dict:
            if isinstance(value, (str, bytes)):
                if not value:
                    self._dict = {}
                else:
                    value_str = (
                        value.decode("ascii") if isinstance(value, bytes) else value
                    )
                    if (
                        type(value_str) is str
                        and "%" not in value_str
                        and "+" not in value_str
                    ):
                        parsed: dict[str, list[str]] = {}
                        for part in value_str.split("&"):
                            if part:
                                k, _, v = part.partition("=")
                                if k in parsed:
                                    parsed[k].append(v)
                                else:
                                    parsed[k] = [v]
                        self._dict = parsed
                    else:
                        self._dict = parse_qs(value_str, keep_blank_values=True)
                return
            if isinstance(value, (list, tuple)):
                # Convert list inputs like:
                #     [("a", "123"), ("a", "456"), ("b", "789")]
                # To a dict representation, like:
                #     {"a": ["123", "456"], "b": ["789"]}
                dict_value: dict[typing.Any, list[typing.Any]] = {}
                for item in value:
                    if type(item) is tuple and len(item) == 2:
                        item_k, item_v = item
                    else:
                        item_k, item_v = _unpack_query_item(item)
                    dict_value.setdefault(item_k, []).append(item_v)
                self._dict = {
                    k if type(k) is str else str(k): [
                        x if type(x) is str else primitive_value_to_str(x) for x in v
                    ]
                    for k, v in dict_value.items()
                }
                return
            if isinstance(value, QueryParams):
                self._dict = {k: list(v) for k, v in value._dict.items()}
                return
            if not isinstance(value, Mapping):
                raise TypeError(
                    "Invalid type for 'params'. Expected QueryParams, mapping, "
                    "list/tuple of (key, value) pairs, str, bytes, or None, "
                    f"got {type(value).__name__}."
                )

        # Convert dict / mapping inputs like:
        #    {"a": "123", "b": ["456", "789"]}
        # To dict inputs where values are always lists of strings, like:
        #    {"a": ["123"], "b": ["456", "789"]}
        # Coerce `True`/`False` to JSON-like "true"/"false" and `None` to "".
        result: dict[str, list[str]] = {}
        mapping: typing.Mapping[typing.Any, typing.Any] = value
        for raw_k, raw_v in mapping.items():
            key = raw_k if type(raw_k) is str else str(raw_k)
            if type(raw_v) is str:
                result[key] = [raw_v]
            elif isinstance(raw_v, (list, tuple)):
                if raw_v:
                    result[key] = [
                        item if type(item) is str else primitive_value_to_str(item)
                        for item in raw_v
                    ]
            else:
                result[key] = [primitive_value_to_str(raw_v)]
        self._dict = result

    def keys(self) -> typing.KeysView[str]:
        """
        Return all the keys in the query params.

        Usage:

        q = httpx.QueryParams("a=123&a=456&b=789")
        assert list(q.keys()) == ["a", "b"]
        """
        return self._dict.keys()

    def values(self) -> typing.ValuesView[str]:
        """
        Return all the values in the query params. If a key occurs more than once
        only the first item for that key is returned.

        Usage:

        q = httpx.QueryParams("a=123&a=456&b=789")
        assert list(q.values()) == ["123", "789"]
        """
        return {k: v[0] for k, v in self._dict.items()}.values()

    def items(self) -> typing.ItemsView[str, str]:
        """
        Return all items in the query params. If a key occurs more than once
        only the first item for that key is returned.

        Usage:

        q = httpx.QueryParams("a=123&a=456&b=789")
        assert list(q.items()) == [("a", "123"), ("b", "789")]
        """
        return {k: v[0] for k, v in self._dict.items()}.items()

    def multi_items(self) -> list[tuple[str, str]]:
        """
        Return all items in the query params. Allow duplicate keys to occur.

        Usage:

        q = httpx.QueryParams("a=123&a=456&b=789")
        assert list(q.multi_items()) == [("a", "123"), ("a", "456"), ("b", "789")]
        """
        multi_items: list[tuple[str, str]] = []
        for k, v in self._dict.items():
            multi_items.extend([(k, i) for i in v])
        return multi_items

    def get(self, key: typing.Any, default: typing.Any = None) -> typing.Any:
        """
        Get a value from the query param for a given key. If the key occurs
        more than once, then only the first value is returned.

        Usage:

        q = httpx.QueryParams("a=123&a=456&b=789")
        assert q.get("a") == "123"
        """
        if key in self._dict:
            return self._dict[str(key)][0]
        return default

    def get_list(self, key: str) -> list[str]:
        """
        Get all values from the query param for a given key.

        Usage:

        q = httpx.QueryParams("a=123&a=456&b=789")
        assert q.get_list("a") == ["123", "456"]
        """
        return list(self._dict.get(str(key), []))

    def set(self, key: str, value: typing.Any = None) -> QueryParams:
        """
        Return a new QueryParams instance, setting the value of a key.

        Usage:

        q = httpx.QueryParams("a=123")
        q = q.set("a", "456")
        assert q == httpx.QueryParams("a=456")
        """
        q = QueryParams.__new__(QueryParams)
        q._dict = dict(self._dict)
        q._dict[str(key)] = [primitive_value_to_str(value)]
        return q

    def add(self, key: str, value: typing.Any = None) -> QueryParams:
        """
        Return a new QueryParams instance, setting or appending the value of a key.

        Usage:

        q = httpx.QueryParams("a=123")
        q = q.add("a", "456")
        assert q == httpx.QueryParams("a=123&a=456")
        """
        q = QueryParams.__new__(QueryParams)
        q._dict = dict(self._dict)
        k = str(key)
        q._dict[k] = [*self._dict.get(k, ()), primitive_value_to_str(value)]
        return q

    def remove(self, key: str) -> QueryParams:
        """
        Return a new QueryParams instance, removing the value of a key.

        Usage:

        q = httpx.QueryParams("a=123")
        q = q.remove("a")
        assert q == httpx.QueryParams("")
        """
        q = QueryParams.__new__(QueryParams)
        q._dict = dict(self._dict)
        q._dict.pop(str(key), None)
        return q

    def merge(self, params: QueryParamTypes | None = None) -> QueryParams:
        """
        Return a new QueryParams instance, updated with.

        Usage:

        q = httpx.QueryParams("a=123")
        q = q.merge({"b": "456"})
        assert q == httpx.QueryParams("a=123&b=456")

        q = httpx.QueryParams("a=123")
        q = q.merge({"a": "456", "b": "789"})
        assert q == httpx.QueryParams("a=456&b=789")
        """
        if type(params) is QueryParams:
            q = QueryParams.__new__(QueryParams)
            q._dict = {**self._dict, **params._dict}
            return q
        q = QueryParams(params)
        q._dict = {**self._dict, **q._dict}
        return q

    def __getitem__(self, key: typing.Any) -> str:
        return self._dict[key][0]

    def __contains__(self, key: typing.Any) -> bool:
        return key in self._dict

    def __iter__(self) -> typing.Iterator[typing.Any]:
        return iter(self.keys())

    def __len__(self) -> int:
        return len(self._dict)

    def __bool__(self) -> bool:
        return bool(self._dict)

    def __hash__(self) -> int:
        return hash(tuple(sorted(self.multi_items())))

    def __eq__(self, other: typing.Any) -> bool:
        if not isinstance(other, self.__class__):
            return False
        return sorted(self.multi_items()) == sorted(other.multi_items())

    def __str__(self) -> str:
        parts: list[str] = []
        for k, vals in self._dict.items():
            ek = k if not k.rstrip(UNRESERVED_CHARACTERS) else _quote_query_plus(k)
            for v in vals:
                ev = v if not v.rstrip(UNRESERVED_CHARACTERS) else _quote_query_plus(v)
                parts.append(f"{ek}={ev}")
        return "&".join(parts)

    def __repr__(self) -> str:
        class_name = self.__class__.__name__
        query_string = str(self)
        return f"{class_name}({query_string!r})"

    def update(self, params: QueryParamTypes | None = None) -> None:
        raise RuntimeError(
            "QueryParams are immutable since 0.18.0. "
            "Use `q = q.merge(...)` to create an updated copy."
        )

    def __setitem__(self, key: str, value: str) -> None:
        raise RuntimeError(
            "QueryParams are immutable since 0.18.0. "
            "Use `q = q.set(key, value)` to create an updated copy."
        )
