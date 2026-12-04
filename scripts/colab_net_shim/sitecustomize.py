"""Colab CLI subprocess network shim: prefer IPv4 (AF_INET) before IPv6 (AF_INET6).

Works around `websocket-client` omitting `EHOSTUNREACH` (Errno 113) from its
address-fallback tuple on dual-stack hosts whose IPv6 transit to Google Colab
runtime proxies is unroutable, while preserving full IPv6 fallback for
IPv6-only destinations.
"""

from __future__ import annotations

import os
import socket
from typing import Any


def _prefer_ipv4_key(entry: tuple[Any, ...]) -> int:
    family = entry[0]
    if family == socket.AF_INET:
        return 0
    if family == socket.AF_INET6:
        return 1
    return 2


def install_ipv4_first() -> None:
    if os.environ.get("HAKIMI_COLAB_PREFER_IPV4", "1").strip() == "0":
        return
    if getattr(socket.getaddrinfo, "_hakimi_ipv4_first", False):
        return

    orig_getaddrinfo = socket.getaddrinfo

    def _ipv4_first_getaddrinfo(
        host: Any,
        port: Any,
        family: int = 0,
        type: int = 0,
        proto: int = 0,
        flags: int = 0,
    ) -> list[Any]:
        results = orig_getaddrinfo(host, port, family, type, proto, flags)
        if family in (0, socket.AF_UNSPEC) and len(results) > 1:
            return sorted(results, key=_prefer_ipv4_key)
        return results

    _ipv4_first_getaddrinfo._hakimi_ipv4_first = True  # type: ignore[attr-defined]
    socket.getaddrinfo = _ipv4_first_getaddrinfo  # type: ignore[assignment]


install_ipv4_first()
