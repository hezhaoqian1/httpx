"""
An implementation of `urlparse` that provides URL validation and normalization
as described by RFC3986.

We rely on this implementation rather than the one in Python's stdlib, because:

* It provides more complete URL validation.
* It properly differentiates between an empty querystring and an absent querystring,
  to distinguish URLs with a trailing '?'.
* It handles scheme, hostname, port, and path normalization.
* It supports IDNA hostnames, normalizing them to their encoded form.
* The API supports passing individual components, as well as the complete URL string.

Previously we relied on the excellent `rfc3986` package to handle URL parsing and
validation, but this module provides a simpler alternative, with less indirection
required.
"""

from __future__ import annotations

import functools
import ipaddress
import re
import typing

import idna

from ._exceptions import InvalidURL

MAX_URL_LENGTH = 65536

# https://datatracker.ietf.org/doc/html/rfc3986.html#section-2.3
UNRESERVED_CHARACTERS = (
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~"
)
SUB_DELIMS = "!$&'()*+,;="
HOST_SAFE = SUB_DELIMS + '"`{}%|'

PERCENT_ENCODED_REGEX = re.compile("%[A-Fa-f0-9]{2}")
_INVALID_ASCII_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_HOST_DELIMITER_SEARCH = re.compile(r"[/?#\\]").search

# https://url.spec.whatwg.org/#percent-encoded-bytes

# The fragment percent-encode set is the C0 control percent-encode set
# and U+0020 SPACE, U+0022 ("), U+003C (<), U+003E (>), and U+0060 (`).
FRAG_SAFE = "".join(
    [chr(i) for i in range(0x20, 0x7F) if i not in (0x20, 0x22, 0x3C, 0x3E, 0x60)]
)

# The query percent-encode set is the C0 control percent-encode set
# and U+0020 SPACE, U+0022 ("), U+0023 (#), U+003C (<), and U+003E (>).
QUERY_SAFE = "".join(
    [chr(i) for i in range(0x20, 0x7F) if i not in (0x20, 0x22, 0x23, 0x3C, 0x3E)]
)

# The path percent-encode set is the query percent-encode set
# and U+003F (?), U+0060 (`), U+007B ({), and U+007D (}).
PATH_SAFE = "".join(
    [
        chr(i)
        for i in range(0x20, 0x7F)
        if i not in (0x20, 0x22, 0x23, 0x3C, 0x3E) + (0x3F, 0x60, 0x7B, 0x7D)
    ]
)

# The userinfo percent-encode set is the path percent-encode set
# and U+002F (/), U+003A (:), U+003B (;), U+003D (=), U+0040 (@),
# U+005B ([) to U+005E (^), inclusive, and U+007C (|).
USERNAME_SAFE = "".join(
    [
        chr(i)
        for i in range(0x20, 0x7F)
        if i
        not in (0x20, 0x22, 0x23, 0x3C, 0x3E)
        + (0x3F, 0x60, 0x7B, 0x7D)
        + (0x2F, 0x3A, 0x3B, 0x3D, 0x40, 0x5B, 0x5C, 0x5D, 0x5E, 0x7C)
    ]
)
PASSWORD_SAFE = "".join(
    [
        chr(i)
        for i in range(0x20, 0x7F)
        if i
        not in (0x20, 0x22, 0x23, 0x3C, 0x3E)
        + (0x3F, 0x60, 0x7B, 0x7D)
        + (0x2F, 0x3A, 0x3B, 0x3D, 0x40, 0x5B, 0x5C, 0x5D, 0x5E, 0x7C)
    ]
)
# Note... The terminology 'userinfo' percent-encode set in the WHATWG document
# is used for the username and password quoting. For the joint userinfo component
# we remove U+003A (:) from the safe set.
USERINFO_SAFE = "".join(
    [
        chr(i)
        for i in range(0x20, 0x7F)
        if i
        not in (0x20, 0x22, 0x23, 0x3C, 0x3E)
        + (0x3F, 0x60, 0x7B, 0x7D)
        + (0x2F, 0x3B, 0x3D, 0x40, 0x5B, 0x5C, 0x5D, 0x5E, 0x7C)
    ]
)


# {scheme}:      (optional)
# //{authority}  (optional)
# {path}
# ?{query}       (optional)
# #{fragment}    (optional)
URL_REGEX = re.compile(
    (
        r"(?:(?P<scheme>{scheme}):)?"
        r"(?://(?P<authority>{authority}))?"
        r"(?P<path>{path})"
        r"(?:\?(?P<query>{query}))?"
        r"(?:#(?P<fragment>{fragment}))?"
    ).format(
        scheme="(?:[a-zA-Z][a-zA-Z0-9+.-]*)?",
        authority="[^/?#]*",
        path="[^?#]*",
        query="[^#]*",
        fragment=".*",
    )
)

# {userinfo}@    (optional)
# {host}
# :{port}        (optional)
AUTHORITY_REGEX = re.compile(
    (
        r"(?:(?P<userinfo>{userinfo})@)?"
        r"(?P<host>{host})"
        r"(?::(?P<port>{port}))?"
    ).format(
        userinfo=".*",  # Any character sequence.
        host=r"(?:\[[^@\[\]]*\]|[^:@\[\]]*)",  # Either an IPv6 address enclosed
        # within square brackets, or any character sequence excluding
        # ':', '@', '[', or ']'.
        port=r"[^@\[\]]*",  # Exclude '@'/'['/'']' to prevent userinfo backtracking.
    )
)
_HOSTPORT_REGEX = re.compile(r"(\[[^@\[\]]*\]|[^:@\[\]]*)(?::([^@\[\]]*))?")


# If we call urlparse with an individual component, then we need to regex
# validate that component individually.
# Note that we're duplicating the same strings as above. Shock! Horror!!
COMPONENT_REGEX = {
    "scheme": re.compile("([a-zA-Z][a-zA-Z0-9+.-]*)?"),
    "authority": re.compile("[^/?#]*"),
    "path": re.compile("[^?#]*"),
    "query": re.compile("[^#]*"),
    "fragment": re.compile(".*"),
    "userinfo": re.compile("[^@]*"),
    "host": re.compile(r"(\[[^@\[\]]*\]|[^:@\[\]]*)"),
    "port": re.compile(".*"),
}


# We use these simple regexs as a first pass before handing off to
# the stdlib 'ipaddress' module for IP address validation.
IPv4_STYLE_HOSTNAME = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+\.?$")
IPv6_STYLE_HOSTNAME = re.compile(r"^\[.*\]$")
_RELATIVE_SCHEME_PREFIX_RE = re.compile(r"[a-zA-Z][a-zA-Z0-9+.-]*:")

# See https://url.spec.whatwg.org/#url-miscellaneous
_DEFAULT_PORTS: dict[str, int] = {
    "ftp": 21,
    "http": 80,
    "https": 443,
    "ws": 80,
    "wss": 443,
}
_QUERY_FRAGMENT_KEYS = frozenset(("query", "fragment"))
# Max UTF-8 percent-encoding expansion is 12x per char (4 bytes * 3 chars) plus
# up to 253 bytes for IDNA host and 8 delimiter chars; 12 * 5000 + 261 < 65536.
_SAFE_UNCHECKED_URL_LENGTH = 5000
_tuple_new = tuple.__new__


class ParseResult(typing.NamedTuple):
    scheme: str
    userinfo: str
    host: str
    port: int | None
    path: str
    query: str | None
    fragment: str | None

    @property
    def authority(self) -> str:
        return "".join(
            [
                f"{self.userinfo}@" if self.userinfo else "",
                f"[{self.host}]" if ":" in self.host else self.host,
                f":{self.port}" if self.port is not None else "",
            ]
        )

    @property
    def netloc(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return host if self.port is None else f"{host}:{self.port}"

    def _copy_with_raw_path(self, raw_path: str | None) -> ParseResult:
        if self.scheme and self.host:
            raw_p, sep, raw_q = (raw_path or "").partition("?")
            if len(raw_p) <= MAX_URL_LENGTH and _PATH_UNSAFE_SEARCH(raw_p) is None:
                if raw_p and not raw_p.startswith("/"):
                    raise InvalidURL(
                        "For absolute URLs, path must be empty or begin with '/'"
                    )
                parsed_path = normalize_path(raw_p) if "." in raw_p else raw_p
            else:
                _validate_component("path", raw_p)
                validate_path(raw_p, has_scheme=True, has_authority=True)
                if "." in raw_p:
                    raw_p = normalize_path(raw_p)
                parsed_path = quote(raw_p, safe=PATH_SAFE)

            if not sep:
                parsed_query: str | None = None
            elif len(raw_q) <= MAX_URL_LENGTH and _QUERY_UNSAFE_SEARCH(raw_q) is None:
                parsed_query = raw_q
            else:
                parsed_query = _validate_and_quote(raw_q, "query", QUERY_SAFE)

            return _check_url_length(
                _tuple_new(
                    ParseResult,
                    (
                        self.scheme,
                        self.userinfo,
                        self.host,
                        self.port,
                        parsed_path,
                        parsed_query,
                        self.fragment,
                    ),
                )
            )
        return urlparse(
            "",
            scheme=self.scheme,
            authority=self.authority,
            fragment=self.fragment,
            raw_path=raw_path,
        )

    def copy_with(self, **kwargs: str | None) -> ParseResult:
        if kwargs.keys() <= _QUERY_FRAGMENT_KEYS:
            query = self.query
            if "query" in kwargs:
                query = _validate_and_quote(kwargs["query"], "query", QUERY_SAFE)
            fragment = self.fragment
            if "fragment" in kwargs:
                fragment = _validate_and_quote(
                    kwargs["fragment"], "fragment", FRAG_SAFE
                )
            return _check_url_length(
                _tuple_new(
                    ParseResult,
                    (
                        self.scheme,
                        self.userinfo,
                        self.host,
                        self.port,
                        self.path,
                        query,
                        fragment,
                    ),
                )
            )

        if len(kwargs) == 1:
            if "raw_path" in kwargs:
                return self._copy_with_raw_path(kwargs["raw_path"])
            if "path" in kwargs and self.scheme and self.host:
                raw_p = kwargs["path"] or ""
                _validate_component("path", raw_p)
                validate_path(raw_p, has_scheme=True, has_authority=True)
                if "." in raw_p:
                    raw_p = normalize_path(raw_p)
                parsed_path = (
                    raw_p
                    if _PATH_UNSAFE_SEARCH(raw_p) is None
                    else quote(raw_p, safe=PATH_SAFE)
                )
                return _check_url_length(
                    _tuple_new(
                        ParseResult,
                        (
                            self.scheme,
                            self.userinfo,
                            self.host,
                            self.port,
                            parsed_path,
                            self.query,
                            self.fragment,
                        ),
                    )
                )

        return urlparse(str(self), **kwargs)

    def __str__(self) -> str:
        authority = self.authority
        path = self.path
        if not authority and path.startswith("//"):
            # WHATWG URL Standard §4.5: prevent authority smuggling when
            # serializing a schemed URL with an empty authority and a '//' path.
            path = f"/.{path}"
        return "".join(
            [
                f"{self.scheme}:" if self.scheme else "",
                f"//{authority}" if authority else "",
                path,
                f"?{self.query}" if self.query is not None else "",
                f"#{self.fragment}" if self.fragment is not None else "",
            ]
        )


def _check_url_length(result: ParseResult) -> ParseResult:
    total = (
        len(result.scheme)
        + len(result.userinfo)
        + len(result.host)
        + len(result.path)
        + (len(result.query) if result.query is not None else 0)
        + (len(result.fragment) if result.fragment is not None else 0)
    )
    if (
        total + 14 > MAX_URL_LENGTH
        or (result.port is not None and result.port >= 100000)
    ) and len(str(result)) > MAX_URL_LENGTH:
        raise InvalidURL("URL too long")
    return result


def _validate_component_text(key: str, value: str) -> None:
    if len(value) > MAX_URL_LENGTH:
        raise InvalidURL(f"URL component '{key}' too long")

    # If a component includes any ASCII control characters including \t, \r, \n,
    # then treat it as invalid.
    control_match = _INVALID_ASCII_CONTROL_RE.search(value)
    if control_match is not None:
        char = control_match.group(0)
        idx = control_match.start()
        error = (
            f"Invalid non-printable ASCII character in URL {key} component, "
            f"{char!r} at position {idx}."
        )
        raise InvalidURL(error)


def _validate_component(key: str, value: str) -> None:
    _validate_component_text(key, value)

    # Ensure that keyword arguments match as a valid regex.
    if key == "query":
        if "#" in value:
            raise InvalidURL("Invalid URL component 'query'")
    elif key == "path":
        if "?" in value or "#" in value:
            raise InvalidURL("Invalid URL component 'path'")
    elif key == "port":
        if "@" in value:
            raise InvalidURL("Invalid URL component 'port'")
    elif key == "fragment":
        return
    elif not COMPONENT_REGEX[key].fullmatch(value):
        raise InvalidURL(f"Invalid URL component '{key}'")


def _validate_and_quote(value: str | None, key: str, safe: str) -> str | None:
    if value is None:
        return None
    _validate_component(key, value)
    return quote(value, safe=safe)


def _split_raw_path(raw_path: str | None) -> tuple[str, str | None]:
    raw_p, sep, raw_q = (raw_path or "").partition("?")
    return raw_p, raw_q if sep else None


def _split_netloc(netloc: str) -> tuple[str, str | None]:
    if "@" in netloc:
        raise InvalidURL("Invalid URL component 'netloc'")
    if netloc.startswith("["):
        host, sep, rest = netloc.partition("]")
        if not sep or (rest and not rest.startswith(":")):
            raise InvalidURL("Invalid URL component 'netloc'")
        return host + sep, rest[1:] if rest else None
    host, _, port = netloc.partition(":")
    return host, port


def _check_conflicting_kwargs(kwargs: typing.Mapping[str, typing.Any]) -> None:
    if "raw_path" in kwargs:
        for other in ("path", "query", "params"):
            if other in kwargs:
                raise ValueError(f"Cannot specify both 'raw_path' and {other!r}.")
    if "query" in kwargs and "params" in kwargs:
        raise ValueError("Cannot specify both 'query' and 'params'.")
    if "netloc" in kwargs:
        for other in ("host", "port"):
            if other in kwargs:
                raise ValueError(f"Cannot specify both 'netloc' and {other!r}.")


def _normalize_and_validate_kwargs(kwargs: dict[str, str | None]) -> None:
    # Some keyword arguments require special handling.
    # ------------------------------------------------
    if len(kwargs) > 1:
        _check_conflicting_kwargs(kwargs)

    # Coerce "port" to a string, if it is provided as an integer.
    if "port" in kwargs:
        port = kwargs["port"]
        if isinstance(port, int):
            try:
                kwargs["port"] = str(port)
            except ValueError as exc:
                raise InvalidURL("Invalid port") from exc

    # Replace "netloc" with "host" and "port".
    if "netloc" in kwargs:
        netloc = kwargs.pop("netloc") or ""
        kwargs["host"], kwargs["port"] = _split_netloc(netloc)

    # Replace "raw_path" with "path" and "query".
    if "raw_path" in kwargs:
        kwargs["path"], kwargs["query"] = _split_raw_path(kwargs.pop("raw_path"))

    # Ensure that IPv6 "host" addresses are always escaped with "[...]".
    if "host" in kwargs:
        host = kwargs.get("host") or ""
        if "@" in host:
            raise InvalidURL("Invalid URL component 'host'")
        if ":" in host and "[" not in host and "]" not in host:
            kwargs["host"] = f"[{host}]"

    # If any keyword arguments are provided, ensure they are valid.
    # -------------------------------------------------------------

    for key, value in kwargs.items():
        if value is not None:
            _validate_component(key, value)


def _replace_percent_encoded(match: typing.Match[str]) -> str:
    return "%25" + match.group(0)[1:]


def _escape_percent_encoded(value: str) -> str:
    if "%" in value:
        return PERCENT_ENCODED_REGEX.sub(_replace_percent_encoded, value)
    return value


def _merge_userinfo_credentials(
    existing_userinfo: str,
    has_username: bool,
    raw_username: str | None,
    has_password: bool,
    raw_password: str | None,
) -> str:
    existing_user, _, existing_pass = existing_userinfo.partition(":")
    if has_username:
        if raw_username is not None:
            _validate_component_text("username", raw_username)
            username = quote(_escape_percent_encoded(raw_username), safe=USERNAME_SAFE)
        else:
            username = ""
    else:
        username = quote(existing_user, safe=USERNAME_SAFE)

    if has_password:
        if raw_password is not None:
            _validate_component_text("password", raw_password)
            password = quote(_escape_percent_encoded(raw_password), safe=PASSWORD_SAFE)
        else:
            password = ""
    else:
        password = quote(existing_pass, safe=USERINFO_SAFE)

    userinfo = f"{username}:{password}" if password else username
    _validate_component("userinfo", userinfo)
    return userinfo


def _parse_url_parts(
    url: str,
) -> tuple[str, str, str, str | None, str | None]:
    if url.startswith("https://"):
        scheme = "https"
        rest = url[8:]
    elif url.startswith("http://"):
        scheme = "http"
        rest = url[7:]
    else:
        if url.startswith(":") and not url.startswith("://"):
            raise InvalidURL("Relative URLs cannot have a path starting with ':'")
        url_match = URL_REGEX.match(url)
        assert url_match is not None
        raw_scheme: str | None = url_match.group(1)
        raw_authority: str | None = url_match.group(2)
        raw_path: str | None = url_match.group(3)
        raw_query: str | None = url_match.group(4)
        raw_frag: str | None = url_match.group(5)
        return (
            raw_scheme or "",
            raw_authority or "",
            raw_path or "",
            raw_query,
            raw_frag,
        )

    if "#" in rest:
        rest, _, frag = rest.partition("#")
    else:
        frag = None
    if "?" in rest:
        rest, _, query = rest.partition("?")
    else:
        query = None
    slash = rest.find("/")
    if slash == -1:
        return scheme, rest, "", query, frag
    return scheme, rest[:slash], rest[slash:], query, frag


def _mask_authority_credentials(authority: str) -> str:
    userinfo, sep, hostport = authority.rpartition("@")
    if not sep:
        return authority
    username, colon, _ = userinfo.partition(":")
    if colon:
        return f"{username}:[secure]@{hostport}"
    return authority


def _parse_authority(authority: str) -> tuple[str | None, str, str | None]:
    if not authority:
        return None, "", None
    if "\\" in authority:
        raise InvalidURL(
            f"Invalid authority: {_mask_authority_credentials(authority)!r}"
        )
    if (
        "@" not in authority
        and ":" not in authority
        and "[" not in authority
        and "]" not in authority
    ):
        return None, authority, None
    raw_userinfo, has_at, hostport = authority.rpartition("@")
    auth_userinfo: str | None = raw_userinfo if has_at else None
    hostport_match = _HOSTPORT_REGEX.fullmatch(hostport)
    if hostport_match is None:
        raise InvalidURL(
            f"Invalid authority: {_mask_authority_credentials(authority)!r}"
        )
    return auth_userinfo, hostport_match.group(1) or "", hostport_match.group(2)


def urlparse(url: str = "", **kwargs: str | None) -> ParseResult:
    # Initial basic checks on allowable URLs.
    # ---------------------------------------

    # Hard limit the maximum allowable URL length.
    if len(url) > MAX_URL_LENGTH:
        raise InvalidURL("URL too long")

    # Fast path for clean relative paths like "/v1/users/42" (no control chars,
    # no '?', no '#', and no percent-encoding needed).
    if (
        not kwargs
        and url.startswith("/")
        and not url.startswith("//")
        and _PATH_UNSAFE_SEARCH(url) is None
    ):
        return _tuple_new(ParseResult, ("", "", "", None, url, None, None))

    # If a URL includes any ASCII control characters including \t, \r, \n,
    # then treat it as invalid.
    control_match = _INVALID_ASCII_CONTROL_RE.search(url)
    if control_match is not None:
        char = control_match.group(0)
        idx = control_match.start()
        error = (
            f"Invalid non-printable ASCII character in URL, {char!r} at position {idx}."
        )
        raise InvalidURL(error)

    if not kwargs:
        if url.startswith("/") and not url.startswith("//"):
            if "#" in url:
                rest, _, frag = url.partition("#")
            else:
                rest, frag = url, None
            if "?" in rest:
                path, _, query = rest.partition("?")
            else:
                path, query = rest, None

            parsed_path = (
                path
                if _PATH_UNSAFE_SEARCH(path) is None
                else quote(path, safe=PATH_SAFE)
            )
            parsed_query = (
                None
                if query is None
                else (
                    query
                    if _QUERY_UNSAFE_SEARCH(query) is None
                    else quote(query, safe=QUERY_SAFE)
                )
            )
            parsed_frag = (
                None
                if frag is None
                else (
                    frag
                    if _FRAG_UNSAFE_SEARCH(frag) is None
                    else quote(frag, safe=FRAG_SAFE)
                )
            )
            result = _tuple_new(
                ParseResult, ("", "", "", None, parsed_path, parsed_query, parsed_frag)
            )
            if len(url) > _SAFE_UNCHECKED_URL_LENGTH:
                return _check_url_length(result)
            return result

        has_kwargs = False
        explicit_path = False
        raw_scheme = ""
        raw_authority = ""
        scheme, authority, path, query, frag = _parse_url_parts(url)
        auth_userinfo, host, port = _parse_authority(authority)
        userinfo = auth_userinfo or ""
    else:
        has_kwargs = True
        has_username = "username" in kwargs
        raw_username = kwargs.pop("username", None)
        has_password = "password" in kwargs
        raw_password = kwargs.pop("password", None)

        if kwargs:
            _normalize_and_validate_kwargs(kwargs)

        explicit_path = "path" in kwargs
        raw_scheme, raw_authority, raw_path, raw_query, raw_frag = _parse_url_parts(url)

        # * 'scheme', 'authority', and 'path' may be empty strings.
        # * 'query' may be 'None', indicating no trailing "?" portion.
        #   Any string including the empty string, indicates a trailing "?".
        # * 'fragment' may be 'None', indicating no trailing "#" portion.
        #   Any string including the empty string, indicates a trailing "#".
        scheme = kwargs.get("scheme", raw_scheme) or ""
        authority = kwargs.get("authority", raw_authority) or ""
        path = kwargs.get("path", raw_path) or ""
        query = kwargs.get("query", raw_query)
        frag = kwargs.get("fragment", raw_frag)

        auth_userinfo, auth_host, auth_port = _parse_authority(authority)

        # * 'userinfo' and 'host' may be empty strings.
        # * 'port' may be 'None'.
        userinfo = kwargs.get("userinfo", auth_userinfo) or ""
        if has_username or has_password:
            userinfo = _merge_userinfo_credentials(
                userinfo, has_username, raw_username, has_password, raw_password
            )
        host = kwargs.get("host", auth_host) or ""
        port = kwargs.get("port", auth_port)

    # Normalize and validate each component.
    # We end up with a parsed representation of the URL,
    # with components that are plain ASCII bytestrings.
    parsed_scheme: str = scheme.lower()
    parsed_userinfo: str = quote(userinfo, safe=USERINFO_SAFE) if userinfo else ""
    parsed_host: str = encode_host(host) if host else ""
    parsed_port: int | None = (
        None if (port is None or port == "") else normalize_port(port, parsed_scheme)
    )

    has_scheme = parsed_scheme != ""
    has_authority = (
        parsed_userinfo != "" or parsed_host != "" or parsed_port is not None
    )
    if (
        not has_scheme
        and not has_authority
        and path.startswith("//")
        and not explicit_path
        and (raw_scheme or raw_authority)
    ):
        # WHATWG URL Standard §4.5: disambiguate an inherited '//' path when
        # stripping scheme/authority so it cannot be re-parsed as an authority.
        path = f"/.{path}"
    validate_path(path, has_scheme=has_scheme, has_authority=has_authority)
    if (has_scheme or has_authority) and "." in path:
        path = normalize_path(path)
    elif (
        not has_scheme
        and not has_authority
        and ":" in path
        and _RELATIVE_SCHEME_PREFIX_RE.match(path) is not None
    ):
        # RFC 3986 §4.2: disambiguate a relative-path reference whose first
        # segment could parse as a scheme by prepending './' at parse time.
        path = f"./{path}"

    parsed_path = (
        path if _PATH_UNSAFE_SEARCH(path) is None else quote(path, safe=PATH_SAFE)
    )
    parsed_query = (
        None
        if query is None
        else (
            query
            if _QUERY_UNSAFE_SEARCH(query) is None
            else quote(query, safe=QUERY_SAFE)
        )
    )
    parsed_frag = (
        None
        if frag is None
        else (
            frag if _FRAG_UNSAFE_SEARCH(frag) is None else quote(frag, safe=FRAG_SAFE)
        )
    )

    # The parsed ASCII bytestrings are our canonical form.
    # All properties of the URL are derived from these.
    result = _tuple_new(
        ParseResult,
        (
            parsed_scheme,
            parsed_userinfo,
            parsed_host,
            parsed_port,
            parsed_path,
            parsed_query,
            parsed_frag,
        ),
    )
    if has_kwargs or len(url) > _SAFE_UNCHECKED_URL_LENGTH:
        return _check_url_length(result)
    return result


_IDNA_LDH_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_IDNA_DOTS_RE = re.compile(r"[.\u3002\uff0e\uff61]")


def _scrub_host_for_error(host: str) -> str:
    if "@" not in host:
        return host
    if host.startswith("[") and host.endswith("]"):
        return f"[{_mask_authority_credentials(host[1:-1])}]"
    return _mask_authority_credentials(host)


def _encode_punycode_host(host: str, lower_host: str) -> str:
    try:
        return idna.encode(lower_host).decode("ascii")
    except idna.InvalidCodepoint:
        # Preserve WHATWG/IDNA-2003 compatibility for valid punycode
        # hostnames disallowed by strict IDNA-2008 (e.g. "xn--n3h"),
        # while enforcing strict STD3/LDH label rules on every label.
        stripped = lower_host[:-1] if lower_host.endswith(".") else lower_host
        labels = stripped.split(".")
        if len(stripped) > 253 or any(
            not _IDNA_LDH_LABEL_RE.fullmatch(label)
            or (not label.startswith("xn--") and label[2:4] == "--")
            for label in labels
        ):
            raise InvalidURL(f"Invalid IDNA hostname: {_scrub_host_for_error(host)!r}")
        try:
            lower_host.encode("ascii").decode("idna")
        except UnicodeError:
            raise InvalidURL(f"Invalid IDNA hostname: {_scrub_host_for_error(host)!r}")
        return lower_host
    except idna.IDNAError:
        raise InvalidURL(f"Invalid IDNA hostname: {_scrub_host_for_error(host)!r}")


def _encode_mixed_idna_host(host: str, lower_host: str) -> str:
    labels = _IDNA_DOTS_RE.split(lower_host)
    trailing_dot = False
    if labels[-1] == "":
        del labels[-1]
        trailing_dot = True
    if any(not label for label in labels) or not any(
        label.startswith("xn--") and label.isascii() for label in labels
    ):
        raise InvalidURL(f"Invalid IDNA hostname: {_scrub_host_for_error(host)!r}")

    encoded_labels: list[str] = []
    for label in labels:
        if label.isascii():
            if label.startswith("xn--"):
                encoded_labels.append(_encode_punycode_host(host, label))
            elif _IDNA_LDH_LABEL_RE.fullmatch(label) and label[2:4] != "--":
                encoded_labels.append(label)
            else:
                raise InvalidURL(
                    f"Invalid IDNA hostname: {_scrub_host_for_error(host)!r}"
                )
        else:
            try:
                encoded_labels.append(idna.encode(label).decode("ascii"))
            except idna.IDNAError:
                raise InvalidURL(
                    f"Invalid IDNA hostname: {_scrub_host_for_error(host)!r}"
                )

    joined = ".".join(encoded_labels)
    if len(joined) > 253:
        raise InvalidURL(f"Invalid IDNA hostname: {_scrub_host_for_error(host)!r}")
    return f"{joined}." if trailing_dot else joined


def encode_host(host: str) -> str:
    if not host:
        return ""

    first = host[0]
    if "0" <= first <= "9" and IPv4_STYLE_HOSTNAME.match(host):
        # Validate IPv4 hostnames like #.#.#.# (with optional trailing '.')
        #
        # From https://datatracker.ietf.org/doc/html/rfc3986/#section-3.2.2
        #
        # IPv4address = dec-octet "." dec-octet "." dec-octet "." dec-octet
        ipv4_candidate = host[:-1] if host.endswith(".") else host
        try:
            ipaddress.IPv4Address(ipv4_candidate)
        except ipaddress.AddressValueError:
            raise InvalidURL(f"Invalid IPv4 address: {host!r}")
        return host

    elif first == "[" and IPv6_STYLE_HOSTNAME.match(host):
        # Validate IPv6 hostnames like [...]
        #
        # From https://datatracker.ietf.org/doc/html/rfc3986/#section-3.2.2
        #
        # "A host identified by an Internet Protocol literal address, version 6
        # [RFC3513] or later, is distinguished by enclosing the IP literal
        # within square brackets ("[" and "]").  This is the only place where
        # square bracket characters are allowed in the URI syntax."
        inner = host[1:-1]
        if "%" in inner:
            raise InvalidURL(f"Invalid IPv6 address: {_scrub_host_for_error(host)!r}")
        try:
            ipaddress.IPv6Address(inner)
        except ipaddress.AddressValueError:
            raise InvalidURL(f"Invalid IPv6 address: {_scrub_host_for_error(host)!r}")
        return inner.lower()

    elif host.isascii():
        # Regular ASCII hostnames
        #
        # From https://datatracker.ietf.org/doc/html/rfc3986/#section-3.2.2
        #
        # reg-name    = *( unreserved / pct-encoded / sub-delims )
        lower_host = host.lower()
        if "xn--" in lower_host and (
            lower_host.startswith("xn--") or ".xn--" in lower_host
        ):
            return _encode_punycode_host(host, lower_host)
        if _HOST_UNSAFE_SEARCH(lower_host) is None:
            return lower_host
        if _HOST_DELIMITER_SEARCH(lower_host) is not None:
            raise InvalidURL(
                f"Invalid URL component 'host': {_scrub_host_for_error(host)!r}"
            )
        return quote(lower_host, safe=HOST_SAFE).lower()

    # IDNA hostnames
    lower_host = host.lower()
    try:
        encoded = idna.encode(lower_host).decode("ascii")
    except idna.InvalidCodepoint:
        encoded = _encode_mixed_idna_host(host, lower_host)
    except idna.IDNAError:
        raise InvalidURL(f"Invalid IDNA hostname: {_scrub_host_for_error(host)!r}")
    if "0" <= encoded[0] <= "9" and IPv4_STYLE_HOSTNAME.match(encoded):
        ipv4_candidate = encoded[:-1] if encoded.endswith(".") else encoded
        try:
            ipaddress.IPv4Address(ipv4_candidate)
        except ipaddress.AddressValueError:
            raise InvalidURL(
                f"Invalid IPv4 address: {_scrub_host_for_error(encoded)!r}"
            )
    return encoded


def normalize_port(port: str | int | None, scheme: str) -> int | None:
    # From https://tools.ietf.org/html/rfc3986#section-3.2.3
    #
    # "A scheme may define a default port.  For example, the "http" scheme
    # defines a default port of "80", corresponding to its reserved TCP
    # port number.  The type of port designated by the port number (e.g.,
    # TCP, UDP, SCTP) is defined by the URI scheme.  URI producers and
    # normalizers should omit the port component and its ":" delimiter if
    # port is empty or if its value would be the same as that of the
    # scheme's default."
    if port is None or port == "":
        return None

    try:
        port_str = str(port)
    except ValueError as exc:
        raise InvalidURL("Invalid port") from exc

    try:
        if not (port_str.isascii() and port_str.isdigit()):
            raise ValueError
        port_as_int = int(port_str)
    except ValueError:
        raise InvalidURL(f"Invalid port: {port!r}")

    default_port = _DEFAULT_PORTS.get(scheme.lower())
    if port_as_int == default_port:
        return None
    return port_as_int


def validate_path(path: str, has_scheme: bool, has_authority: bool) -> None:
    """
    Path validation rules that depend on if the URL contains
    a scheme or authority component.

    See https://datatracker.ietf.org/doc/html/rfc3986.html#section-3.3
    """
    if has_authority:
        # If a URI contains an authority component, then the path component
        # must either be empty or begin with a slash ("/") character."
        if path and not path.startswith("/"):
            raise InvalidURL("For absolute URLs, path must be empty or begin with '/'")

    if not has_scheme and not has_authority:
        # If a URI does not contain an authority component, then the path cannot begin
        # with two slash characters ("//").
        if path.startswith("//"):
            raise InvalidURL("Relative URLs cannot have a path starting with '//'")

        # In addition, a URI reference (Section 4.1) may be a relative-path reference,
        # in which case the first path segment cannot contain a colon (":") character.
        if path.startswith(":"):
            raise InvalidURL("Relative URLs cannot have a path starting with ':'")


def normalize_path(path: str) -> str:
    """
    Drop "." and ".." segments from a URL path per RFC 3986 Section 5.2.4.

    For example:

        normalize_path("/path/./to/somewhere/..") == "/path/to/"
    """
    # Fast return when no '.' characters in the path.
    if "." not in path:
        return path

    components = path.split("/")

    # Fast return when no '.' or '..' components in the path.
    if "." not in components and ".." not in components:
        return path

    # https://datatracker.ietf.org/doc/html/rfc3986#section-5.2.4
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
        elif i + 2 == n and path.startswith("/.", i):
            output.append("/")
            break
        elif path.startswith("/../", i):
            i += 3
            if output:
                output.pop()
        elif i + 3 == n and path.startswith("/..", i):
            if output:
                output.pop()
            output.append("/")
            break
        elif (i + 1 == n and path[i] == ".") or (
            i + 2 == n and path.startswith("..", i)
        ):
            break
        else:
            next_slash = path.find("/", i + 1)
            if next_slash == -1:
                output.append(path[i:])
                break
            output.append(path[i:next_slash])
            i = next_slash
    return "".join(output)


_ASCII_PERCENT = {chr(i): f"%{i:02X}" for i in range(128)}


@functools.lru_cache(maxsize=32)
def _build_safe_entry(safe: str) -> tuple[re.Pattern[str], frozenset[str]]:
    non_escaped = UNRESERVED_CHARACTERS + safe
    return re.compile(f"[^{re.escape(non_escaped)}]"), frozenset(non_escaped)


_SAFE_CHARS_CACHE: dict[str, tuple[re.Pattern[str], frozenset[str]]] = {
    safe: _build_safe_entry(safe)
    for safe in (
        HOST_SAFE,
        FRAG_SAFE,
        QUERY_SAFE,
        PATH_SAFE,
        USERNAME_SAFE,
        PASSWORD_SAFE,
        USERINFO_SAFE,
    )
}
_HOST_UNSAFE_SEARCH = _SAFE_CHARS_CACHE[HOST_SAFE][0].search
_PATH_UNSAFE_SEARCH = _SAFE_CHARS_CACHE[PATH_SAFE][0].search
_QUERY_UNSAFE_SEARCH = _SAFE_CHARS_CACHE[QUERY_SAFE][0].search
_FRAG_UNSAFE_SEARCH = _SAFE_CHARS_CACHE[FRAG_SAFE][0].search


def PERCENT(string: str) -> str:
    try:
        encoded = string.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise InvalidURL(f"Invalid non-UTF-8 character in URL: {exc}") from None
    return "".join([f"%{byte:02X}" for byte in encoded])


def _escape_chars(string: str, non_escaped_set: frozenset[str]) -> str:
    return "".join(
        [
            char
            if char in non_escaped_set
            else (_ASCII_PERCENT.get(char) or PERCENT(char))
            for char in string
        ]
    )


def percent_encoded(string: str, safe: str) -> str:
    """
    Use percent-encoding to quote a string.
    """
    unsafe_re, non_escaped_set = _SAFE_CHARS_CACHE.get(safe) or _build_safe_entry(safe)

    # Fast path for strings that don't need escaping.
    if unsafe_re.search(string) is None:
        return string

    return _escape_chars(string, non_escaped_set)


def quote(string: str, safe: str) -> str:
    """
    Use percent-encoding to quote a string, omitting existing '%xx' escape sequences.

    See: https://www.rfc-editor.org/rfc/rfc3986#section-2.1

    * `string`: The string to be percent-escaped.
    * `safe`: A string containing characters that may be treated as safe, and do not
        need to be escaped. Unreserved characters are always treated as safe.
        See: https://www.rfc-editor.org/rfc/rfc3986#section-2.3
    """
    if not string:
        return ""

    unsafe_re, non_escaped_set = _SAFE_CHARS_CACHE.get(safe) or _build_safe_entry(safe)
    if unsafe_re.search(string) is None:
        return string
    if "%" not in string:
        return _escape_chars(string, non_escaped_set)

    parts = []
    current_position = 0
    for match in PERCENT_ENCODED_REGEX.finditer(string):
        start_position, end_position = match.start(), match.end()
        matched_text = match.group(0)
        # Add any text up to the '%xx' escape sequence.
        if start_position != current_position:
            leading_text = string[current_position:start_position]
            parts.append(percent_encoded(leading_text, safe=safe))

        # Add the '%xx' escape sequence.
        parts.append(matched_text)
        current_position = end_position

    # Add any text after the final '%xx' escape sequence.
    if current_position != len(string):
        trailing_text = string[current_position:]
        parts.append(percent_encoded(trailing_text, safe=safe))

    return "".join(parts)
