from __future__ import annotations

import codecs
import io
import ipaddress
import os
import re
import stat
import tempfile
import typing
from urllib.request import getproxies

from ._exceptions import InvalidURL
from ._types import PrimitiveData

if typing.TYPE_CHECKING:  # pragma: no cover
    from ._urls import URL

_DEFAULT_PORTS = {"ftp": 21, "http": 80, "https": 443, "ws": 80, "wss": 443}
_IPV4_MAPPED_IPV6_NETWORK = ipaddress.IPv6Network("::ffff:0:0/96")
_MAX_STREAM_WRAPPER_DEPTH = 32


def primitive_value_to_str(value: PrimitiveData) -> str:
    """
    Coerce a primitive data type into a string value.

    Note that we prefer JSON-style 'true'/'false' for boolean values here.
    """
    if value is True:
        return "true"
    elif value is False:
        return "false"
    elif value is None:
        return ""
    return str(value)


def get_environment_proxies() -> dict[str, str | None]:
    """Gets proxy information from the environment"""

    # urllib.request.getproxies() falls back on System
    # Registry and Config for proxies on Windows and macOS.
    # We don't want to propagate non-HTTP proxies into
    # our configuration such as 'TRAVIS_APT_PROXY'.
    proxy_info = getproxies()
    mounts: dict[str, str | None] = {}

    for scheme in ("http", "https", "all"):
        hostname = proxy_info.get(scheme, "").strip()
        if hostname:
            mounts[f"{scheme}://"] = (
                hostname if "://" in hostname else f"http://{hostname}"
            )

    no_proxy_hosts = [host.strip() for host in proxy_info.get("no", "").split(",")]
    for hostname in no_proxy_hosts:
        # See https://curl.haxx.se/libcurl/c/CURLOPT_NOPROXY.html for details
        # on how names in `NO_PROXY` are handled.
        if hostname == "*":
            # If NO_PROXY=* is used or if "*" occurs as any one of the comma
            # separated hostnames, then we should just bypass any information
            # from HTTP_PROXY, HTTPS_PROXY, ALL_PROXY, and always ignore
            # proxies.
            return {}
        elif hostname:
            # NO_PROXY=.google.com is marked as "all://*.google.com,
            #   which disables "www.google.com" but not "google.com"
            # NO_PROXY=google.com is marked as "all://*google.com,
            #   which disables "www.google.com" and "google.com".
            #   (But not "wwwgoogle.com")
            # NO_PROXY can include domains, IPv6, IPv4 addresses and "localhost"
            #   NO_PROXY=example.com,::1,localhost,192.168.0.0/16
            if "://" in hostname:
                scheme_part, rest = hostname.split("://", 1)
                mount_key = (
                    f"{scheme_part.lower()}://"
                    if rest == "*"
                    else f"{scheme_part.lower()}://{rest}"
                )
            elif hostname.startswith("["):
                mount_key = f"all://{hostname}"
            elif is_ipv4_hostname(hostname):
                mount_key = f"all://{hostname}"
            elif is_ipv6_hostname(hostname):
                if "/" in hostname:
                    ip, prefix = hostname.split("/", 1)
                    mount_key = f"all://[{ip}]/{prefix}"
                else:
                    mount_key = f"all://[{hostname}]"
            elif _is_localhost_hostname(hostname):
                mount_key = f"all://{hostname.lower()}"
            else:
                mount_key = (
                    f"all://{hostname}"
                    if hostname.startswith("*")
                    else f"all://*{hostname}"
                )
            try:
                pattern = URLPattern(mount_key)
            except (ValueError, InvalidURL):
                continue
            if not (
                "/" in hostname and "://" not in hostname and pattern._ip is not None
            ):
                mounts[mount_key] = None

    return mounts


def to_bytes(value: str | bytes, encoding: str = "utf-8") -> bytes:
    return value.encode(encoding) if isinstance(value, str) else value


def to_str(value: str | bytes, encoding: str = "utf-8") -> str:
    return value if isinstance(value, str) else value.decode(encoding)


def to_bytes_or_str(value: str, match_type_of: typing.AnyStr) -> typing.AnyStr:
    return value if isinstance(match_type_of, str) else value.encode()


def unquote(value: str) -> str:
    return value[1:-1] if len(value) >= 2 and value[0] == value[-1] == '"' else value


_TEXT_STREAM_TYPES = (
    io.TextIOBase,
    codecs.StreamReader,
    codecs.StreamReaderWriter,
)


def _is_text_mode_stream(stream: typing.Any) -> bool:
    if type(stream) in (io.BytesIO, io.BufferedReader, io.FileIO):
        return False
    if isinstance(stream, _TEXT_STREAM_TYPES):
        return True
    inner = (
        getattr(stream, "_file", None)
        if isinstance(stream, tempfile.SpooledTemporaryFile)
        else stream
    )
    if isinstance(inner, _TEXT_STREAM_TYPES):
        return True
    return isinstance(getattr(inner, "file", None), _TEXT_STREAM_TYPES)


def _is_seekable_filelike(stream: typing.Any) -> bool:
    """
    Return whether `stream` (and any wrapped underlying `fileobj`/`raw` stream)
    is safe to probe via `tell()`/`seek()` without exhausting non-seekable I/O
    such as pipes, sockets, or `gzip.GzipFile` over a non-seekable source.
    """
    seen: dict[int, typing.Any] = {}
    cur: typing.Any = stream
    while cur is not None and id(cur) not in seen:
        if len(seen) >= _MAX_STREAM_WRAPPER_DEPTH:
            return False
        seen[id(cur)] = cur
        if getattr(cur, "closed", False) is True:
            return False
        if type(cur) is io.BytesIO:
            return True
        is_spooled = isinstance(cur, tempfile.SpooledTemporaryFile)
        next_stream = None
        if is_spooled:
            next_stream = getattr(cur, "_file", None)
            if next_stream is None:
                return False
        else:
            for attr in ("fileobj", "raw"):
                candidate = getattr(cur, attr, None)
                if candidate is not None and (
                    callable(getattr(candidate, "read", None))
                    or callable(getattr(candidate, "readinto", None))
                ):
                    next_stream = candidate
                    break
        is_regular_fd = False
        is_std_file = type(cur) is io.FileIO or (
            type(cur) in (io.BufferedReader, io.BufferedRandom)
            and type(cur.raw) is io.FileIO
        )
        if not is_spooled and (
            is_std_file or next_stream is None or id(next_stream) in seen
        ):
            fileno_fn = getattr(cur, "fileno", None)
            if callable(fileno_fn):
                try:
                    fd = fileno_fn()
                    if isinstance(fd, int) and not isinstance(fd, bool):
                        st = os.fstat(fd)
                        if not stat.S_ISREG(st.st_mode):
                            return False
                        is_regular_fd = True
                except (AttributeError, OSError, ValueError):
                    pass
        seekable_fn = getattr(cur, "seekable", None)
        if callable(seekable_fn):
            try:
                if not seekable_fn():
                    return False
            except (AttributeError, OSError, ValueError):
                return False
        if is_regular_fd and is_std_file:
            return True
        if cur is not stream:
            seek_fn = getattr(cur, "seek", None)
            if not callable(seek_fn):
                return False
            if next_stream is None or id(next_stream) in seen:
                tell_fn = getattr(cur, "tell", None)
                try:
                    if callable(tell_fn):
                        seek_fn(tell_fn())
                    else:
                        seek_fn(0, os.SEEK_CUR)
                except (AttributeError, OSError, TypeError, ValueError):
                    return False
        cur = next_stream
    return True


def peek_filelike_length(stream: typing.Any, *, from_start: bool = False) -> int | None:
    """
    Given a file-like stream object, return its length in number of bytes
    without reading it into memory.
    """
    if not _is_seekable_filelike(stream):
        return None

    try:
        # Go to end of stream to figure out its length, then restore position.
        offset = stream.tell()
        if not isinstance(offset, int) or isinstance(offset, bool):
            return None
        stream.seek(0, os.SEEK_END)
        try:
            length = stream.tell()
        finally:
            stream.seek(offset)
    except (AttributeError, OSError, TypeError, ValueError):
        # Not seekable? Sorry, we're doomed...
        return None
    if not isinstance(length, int) or isinstance(length, bool):
        return None
    return length if from_start else max(length - offset, 0)


class URLPattern:
    """
    A utility class currently used for making lookups against proxy keys...

    # Wildcard matching...
    >>> pattern = URLPattern("all://")
    >>> pattern.matches(httpx.URL("http://example.com"))
    True

    # Witch scheme matching...
    >>> pattern = URLPattern("https://")
    >>> pattern.matches(httpx.URL("https://example.com"))
    True
    >>> pattern.matches(httpx.URL("http://example.com"))
    False

    # With domain matching...
    >>> pattern = URLPattern("https://example.com")
    >>> pattern.matches(httpx.URL("https://example.com"))
    True
    >>> pattern.matches(httpx.URL("http://example.com"))
    False
    >>> pattern.matches(httpx.URL("https://other.com"))
    False

    # Wildcard scheme, with domain matching...
    >>> pattern = URLPattern("all://example.com")
    >>> pattern.matches(httpx.URL("https://example.com"))
    True
    >>> pattern.matches(httpx.URL("http://example.com"))
    True
    >>> pattern.matches(httpx.URL("https://other.com"))
    False

    # With port matching...
    >>> pattern = URLPattern("https://example.com:1234")
    >>> pattern.matches(httpx.URL("https://example.com:1234"))
    True
    >>> pattern.matches(httpx.URL("https://example.com"))
    False
    """

    def __init__(self, pattern: str) -> None:
        from ._urls import URL

        if pattern and ":" not in pattern:
            raise ValueError(
                f"Proxy keys should use proper URL forms rather "
                f"than plain scheme strings. "
                f'Instead of "{pattern}", use "{pattern}://"'
            )

        wildcard_prefix = ""
        parse_pattern = pattern
        if "://" in pattern:
            scheme_part, rest = pattern.split("://", 1)
            if rest.startswith("*.") and len(rest) > 2 and rest[2] not in ":/?#*":
                wildcard_prefix = "*."
                parse_pattern = f"{scheme_part}://{rest[2:]}"
            elif rest.startswith("*") and len(rest) > 1 and rest[1] not in ":/?#*":
                wildcard_prefix = "*"
                parse_pattern = f"{scheme_part}://{rest[1:]}"

        url = URL(parse_pattern)
        raw_host = url.raw_host.decode("ascii").lower()
        raw_host = (
            raw_host[:-1] if len(raw_host) > 1 and raw_host.endswith(".") else raw_host
        )
        self.pattern = pattern
        self.scheme = "" if url.scheme == "all" else url.scheme
        self.host = (
            "" if not raw_host or raw_host == "*" else f"{wildcard_prefix}{raw_host}"
        )
        self.port = url.port
        if (
            self.port is None
            and url.scheme in _DEFAULT_PORTS
            and "://" in parse_pattern
        ):
            self.port = URL(f"all://{parse_pattern.split('://', 1)[1]}").port
        self._ip: ipaddress.IPv4Address | ipaddress.IPv6Address | None = None
        self._network: ipaddress.IPv4Network | ipaddress.IPv6Network | None = None
        self.host_regex: typing.Pattern[str] | None = None

        if not raw_host or raw_host == "*":
            pass
        elif wildcard_prefix == "*.":
            # *.example.com should match "www.example.com", but not "example.com"
            domain = re.escape(raw_host)
            self.host_regex = re.compile(f"^.+\\.{domain}$")
        elif wildcard_prefix == "*":
            # *example.com should match "www.example.com" and "example.com"
            domain = re.escape(raw_host)
            self.host_regex = re.compile(f"^(.+\\.)?{domain}$")
        else:
            try:
                ip = ipaddress.ip_address(raw_host)
            except ValueError:
                # example.com should match "example.com" but not "www.example.com"
                domain = re.escape(raw_host)
                self.host_regex = re.compile(f"^{domain}$")
            else:
                if (
                    len(url.path) > 1
                    and url.path.startswith("/")
                    and url.path[1:].isascii()
                    and url.path[1:].isdigit()
                ):
                    self._network = ipaddress.ip_network(
                        f"{raw_host}{url.path}", strict=False
                    )
                else:
                    self._ip = ip

    def matches(self, other: URL) -> bool:
        if self.scheme and self.scheme != other.scheme:
            return False
        if self._network is not None or self._ip is not None:
            try:
                other_ip = ipaddress.ip_address(other.host.removesuffix("."))
            except ValueError:
                return False
            if (
                isinstance(other_ip, ipaddress.IPv6Address)
                and other_ip.ipv4_mapped is not None
                and (
                    (self._network is not None and self._network.version == 4)
                    or (self._ip is not None and self._ip.version == 4)
                )
            ):
                other_ip = other_ip.ipv4_mapped
            elif isinstance(other_ip, ipaddress.IPv4Address) and (
                (
                    isinstance(self._network, ipaddress.IPv6Network)
                    and self._network.subnet_of(_IPV4_MAPPED_IPV6_NETWORK)
                )
                or (
                    isinstance(self._ip, ipaddress.IPv6Address)
                    and self._ip.ipv4_mapped is not None
                )
            ):
                other_ip = ipaddress.IPv6Address((0xFFFF << 32) | int(other_ip))
            if self._network is not None:
                if other_ip not in self._network:
                    return False
            elif other_ip != self._ip:
                return False
        elif self.host and self.host_regex is not None:
            other_host = other.raw_host.decode("ascii").lower()
            other_host = (
                other_host[:-1]
                if len(other_host) > 1 and other_host.endswith(".")
                else other_host
            )
            if not self.host_regex.match(other_host):
                return False
        if self.port is not None:
            other_port = (
                other.port
                if other.port is not None
                else _DEFAULT_PORTS.get(other.scheme)
            )
            if self.port != other_port:
                return False
        return True

    @property
    def priority(self) -> tuple[int, int, int, int]:
        """
        The priority allows URLPattern instances to be sortable, so that
        we can match from most specific to least specific.
        """
        # URLs with a port should take priority over URLs without a port.
        port_priority = 0 if self.port is not None else 1
        # Exact hosts/IPs (0) outrank CIDRs (1) and wildcards (2), then catch-all (3).
        if not self.host:
            host_tier = 3
            specificity = 0
        elif self._network is not None:
            host_tier = 1
            specificity = self._network.max_prefixlen - self._network.prefixlen
        elif self.host.startswith("*"):
            host_tier = 2
            specificity = -len(self.host.lstrip("*"))
        else:
            host_tier = 0
            specificity = -len(self.host)
        # Longer schemes should match first.
        scheme_priority = -len(self.scheme)
        return (port_priority, host_tier, specificity, scheme_priority)

    def __hash__(self) -> int:
        return hash(self.pattern)

    def __lt__(self, other: URLPattern) -> bool:
        return self.priority < other.priority

    def __eq__(self, other: typing.Any) -> bool:
        return isinstance(other, URLPattern) and self.pattern == other.pattern


def _is_localhost_hostname(hostname: str) -> bool:
    host, sep, port = hostname.partition(":")
    if host.removesuffix(".").lower() != "localhost":
        return False
    return not sep or not port or (port.isascii() and port.isdigit())


def is_ipv4_hostname(hostname: str) -> bool:
    host = hostname.split("/", 1)[0]
    if "/" not in hostname and ":" in hostname:
        candidate, port = hostname.rsplit(":", 1)
        if not port or (port.isascii() and port.isdigit()):
            host = candidate
    try:
        ipaddress.IPv4Address(host.removesuffix("."))
    except Exception:
        return False
    return True


def is_ipv6_hostname(hostname: str) -> bool:
    try:
        ipaddress.IPv6Address(hostname.split("/")[0])
    except Exception:
        return False
    return True


def canonical_host(raw_host: bytes) -> bytes:
    if b":" not in raw_host:
        return raw_host
    try:
        return ipaddress.IPv6Address(raw_host.decode("ascii")).compressed.encode(
            "ascii"
        )
    except ValueError:  # pragma: no cover
        return raw_host
