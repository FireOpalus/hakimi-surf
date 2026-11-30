"""Canonical SSRF public-IP validation, DNS/IP pinning, and URL safety helpers.

Zero third-party or internal ``hakimi.*`` imports at module level so isolated
subprocesses (such as ``video_download_worker.py`` under ``python -I`` and
``RLIMIT_NOFILE=64``) and platform submodules (such as ``hakimi-module-qq``)
can import this module without circular dependencies or extra file descriptors.
"""

from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from typing import Any
from urllib.parse import urlsplit

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
DnsResolver = Callable[[str, int], Awaitable[Sequence[Any]]]

CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
BENCHMARK_NET = ipaddress.ip_network("198.18.0.0/15")
RELAY_6TO4_NET = ipaddress.ip_network("192.88.99.0/24")

REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})

BLOCKED_DNS_HOSTS = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "metadata",
        "metadata.goog",
        "metadata.google.internal",
        "instance-data",
    }
)

BLOCKED_DNS_SUFFIXES: tuple[str, ...] = (
    ".local",
    ".localhost",
    ".internal",
    ".invalid",
    ".arpa",
    ".localdomain",
)

_DEFAULT_PORTS_BY_SCHEME: dict[str, tuple[int | None, ...]] = {
    "https": (None, 443),
    "http": (None, 80),
}

__all__ = [
    "BENCHMARK_NET",
    "BLOCKED_DNS_HOSTS",
    "BLOCKED_DNS_SUFFIXES",
    "CGNAT_NET",
    "DnsResolver",
    "IPAddress",
    "REDIRECT_STATUSES",
    "RELAY_6TO4_NET",
    "UnsafeNetworkError",
    "all_public_addrinfo",
    "extract_resolved_ip",
    "is_blocked_hostname",
    "is_public_ip",
    "normalize_hostname",
    "parse_ip_literal",
    "resolve_public_aiohttp_hosts",
    "resolve_public_ips",
    "validate_public_url",
]


class UnsafeNetworkError(ValueError):
    """Constant-code SSRF/DNS error carrying no raw IPs, URLs, or credentials."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def normalize_hostname(host: str | None) -> str:
    """Normalize a DNS hostname or IP literal for policy comparison."""
    return str(host or "").strip().lower().rstrip(".")


def parse_ip_literal(raw: Any, *, strip: bool = False) -> IPAddress | None:
    """Parse a strict IPv4/IPv6 literal, rejecting IPv6 zone indices and junk."""
    if isinstance(raw, (ipaddress.IPv4Address, ipaddress.IPv6Address)):
        return raw
    if not isinstance(raw, str):
        return None
    text = raw.strip() if strip else raw
    if not text or "%" in text:
        return None
    try:
        return ipaddress.ip_address(text)
    except ValueError:
        return None


def is_public_ip(ip: IPAddress | str) -> bool:
    """Return True only for globally routable unicast public IPv4/IPv6 addresses."""
    parsed = parse_ip_literal(ip) if isinstance(ip, str) else ip
    if not isinstance(parsed, (ipaddress.IPv4Address, ipaddress.IPv6Address)):
        return False
    if (
        not parsed.is_global
        or parsed.is_private
        or parsed.is_loopback
        or parsed.is_link_local
        or parsed.is_multicast
        or parsed.is_reserved
        or parsed.is_unspecified
    ):
        return False
    if isinstance(parsed, ipaddress.IPv4Address):
        return (
            parsed not in CGNAT_NET and parsed not in BENCHMARK_NET and parsed not in RELAY_6TO4_NET
        )
    return not (
        parsed.is_site_local
        or parsed.ipv4_mapped is not None
        or parsed.sixtofour is not None
        or parsed.teredo is not None
    )


def extract_resolved_ip(entry: Any) -> IPAddress | None:
    """Extract an IP address from a getaddrinfo tuple, IP object, or string."""
    if isinstance(entry, (ipaddress.IPv4Address, ipaddress.IPv6Address)):
        return entry
    if isinstance(entry, str):
        return parse_ip_literal(entry, strip=True)
    if isinstance(entry, tuple) and len(entry) >= 5 and isinstance(entry[4], tuple) and entry[4]:
        raw = entry[4][0]
        if isinstance(raw, (ipaddress.IPv4Address, ipaddress.IPv6Address)):
            return raw
        return parse_ip_literal(str(raw), strip=True)
    return None


def all_public_addrinfo(entries: Sequence[Any] | None) -> bool:
    """Return True iff ``entries`` is non-empty and every resolved IP is globally public."""
    if not entries:
        return False
    for entry in entries:
        ip = extract_resolved_ip(entry)
        if ip is None or not is_public_ip(ip):
            return False
    return True


def is_blocked_hostname(
    host: str | None,
    *,
    extra_blocked_hosts: Collection[str] = (),
    extra_blocked_suffixes: tuple[str, ...] = (),
) -> bool:
    """Return True for empty, zone-qualified, localhost, cloud metadata, or private-TLD hosts."""
    clean = normalize_hostname(host)
    if (
        not clean
        or "%" in clean
        or clean in BLOCKED_DNS_HOSTS
        or clean in extra_blocked_hosts
        or clean.endswith(BLOCKED_DNS_SUFFIXES)
    ):
        return True
    if extra_blocked_suffixes and clean.endswith(extra_blocked_suffixes):
        return True
    return False


def validate_public_url(
    url: Any,
    *,
    schemes: Collection[str] = ("https",),
    max_length: int = 4096,
    allow_fragment: bool = False,
    allow_query: bool = True,
    allow_ip_literal: bool = True,
    require_dotted_domain: bool = True,
    allowed_ports_by_scheme: Mapping[str, Collection[int | None]] | None = None,
    blocked_hosts: Collection[str] = (),
    blocked_suffixes: tuple[str, ...] = (),
    forbid_chars_re: re.Pattern[str] | None = None,
    domain_re: re.Pattern[str] | None = None,
    host_validator: Callable[[str, str], bool] | None = None,
) -> str | None:
    """Validate a URL against strict scheme, port, credential, hostname, and public-IP rules."""
    if not isinstance(url, str) or not url or len(url) > max_length:
        return None
    if forbid_chars_re is not None and forbid_chars_re.search(url):
        return None
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        return None

    scheme = parsed.scheme.lower()
    ports_map = (
        allowed_ports_by_scheme if allowed_ports_by_scheme is not None else _DEFAULT_PORTS_BY_SCHEME
    )
    allowed_ports = ports_map.get(scheme)
    if (
        scheme not in schemes
        or allowed_ports is None
        or port not in allowed_ports
        or parsed.username
        or parsed.password
        or (not allow_fragment and parsed.fragment)
        or (not allow_query and parsed.query)
    ):
        return None

    host = normalize_hostname(parsed.hostname)
    if is_blocked_hostname(
        host,
        extra_blocked_hosts=blocked_hosts,
        extra_blocked_suffixes=blocked_suffixes,
    ):
        return None

    literal = parse_ip_literal(host)
    if literal is not None:
        if not allow_ip_literal or not is_public_ip(literal):
            return None
    else:
        if require_dotted_domain and "." not in host:
            return None
        if domain_re is not None and not domain_re.fullmatch(host):
            return None

    if host_validator is not None and not host_validator(scheme, host):
        return None
    return url


async def resolve_public_ips(
    host: str,
    port: int,
    *,
    resolver: DnsResolver | None = None,
) -> tuple[IPAddress, ...]:
    """Resolve ``host`` at connect time and require every returned IP to be globally public."""
    clean_host = normalize_hostname(host)
    if is_blocked_hostname(clean_host):
        raise UnsafeNetworkError("blocked_host")

    literal = parse_ip_literal(clean_host)
    if literal is not None:
        if not is_public_ip(literal):
            raise UnsafeNetworkError("non_public_ip")
        return (literal,)

    try:
        if resolver is not None:
            entries = await resolver(clean_host, port)
        else:
            entries = await asyncio.get_running_loop().getaddrinfo(
                clean_host, port, type=socket.SOCK_STREAM
            )
    except UnsafeNetworkError:
        raise
    except OSError:
        raise UnsafeNetworkError("dns_failed") from None

    seen: dict[IPAddress, None] = {}
    for entry in entries or ():
        ip = extract_resolved_ip(entry)
        if ip is None or not is_public_ip(ip):
            raise UnsafeNetworkError("non_public_ip")
        seen[ip] = None

    if not seen:
        raise UnsafeNetworkError("dns_failed")
    return tuple(seen)


async def resolve_public_aiohttp_hosts(
    host: str,
    port: int = 0,
    family: int = socket.AF_INET,
    *,
    resolver: DnsResolver | None = None,
) -> list[dict[str, Any]]:
    """Resolve ``host`` into aiohttp ``ResolveResult`` dicts, rejecting any non-public IP."""
    clean_host = normalize_hostname(host)
    if is_blocked_hostname(clean_host):
        raise UnsafeNetworkError("blocked_host")

    literal = parse_ip_literal(clean_host)
    if literal is not None and not is_public_ip(literal):
        raise UnsafeNetworkError("non_public_ip")

    if resolver is not None:
        entries = await resolver(host, port)
    else:
        entries = await asyncio.get_running_loop().getaddrinfo(
            host, port, family=family, type=socket.SOCK_STREAM
        )

    results: list[dict[str, Any]] = []
    for entry in entries or ():
        if not (isinstance(entry, tuple) and len(entry) >= 5):
            raise UnsafeNetworkError("non_public_ip")
        address_family, _, protocol, _, _ = entry
        ip = extract_resolved_ip(entry)
        if ip is None or not is_public_ip(ip):
            raise UnsafeNetworkError("non_public_ip")
        results.append(
            {
                "hostname": host,
                "host": str(ip),
                "port": port,
                "family": address_family,
                "proto": protocol,
                "flags": socket.AI_NUMERICHOST,
            }
        )
    if not results:
        raise UnsafeNetworkError("dns_failed")
    return results
