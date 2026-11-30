"""Dedicated unit tests for SSRF net_safety, RuntimeServices, and platform capabilities."""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from hakimi.audio_media import validate_audio_url
from hakimi.file_reader import _public_download_url
from hakimi.link_preview import public_url as preview_public_url
from hakimi.media import PublicResolver, validate_image_url
from hakimi.modules.onebot_transport import websocket_source_ip
from hakimi.net_safety import (
    UnsafeNetworkError,
    all_public_addrinfo,
    extract_resolved_ip,
    is_blocked_hostname,
    is_public_ip,
    parse_ip_literal,
    resolve_public_aiohttp_hosts,
    resolve_public_ips,
    validate_public_url,
)
from hakimi.outgoing import (
    PLATFORM_CAPABILITIES,
    classify_delivery_rejection,
    platform_supports,
    resolve_platform_voice_capability,
)
from hakimi.runtime_services import (
    Closeable,
    RuntimeServices,
    close_optional,
    event_field,
)
from hakimi.security import Rejected
from hakimi.service import Service
from hakimi.web_search import _resolve_public_ips
from hakimi.web_search import public_url as search_public_url
from tests.fakes import FakeBili, FakeGateway, FakeSender


@pytest.mark.parametrize(
    "ip_str",
    [
        "1.1.1.1",
        "8.8.8.8",
        "93.184.216.34",
        "2606:2800:220:1:248:1893:25c8:1946",
        "2001:4860:4860::8888",
    ],
)
def test_is_public_ip_allows_global_unicast(ip_str: str):
    assert is_public_ip(ip_str) is True
    assert is_public_ip(ipaddress.ip_address(ip_str)) is True


@pytest.mark.parametrize(
    "ip_str",
    [
        "127.0.0.1",
        "::1",
        "10.0.0.1",
        "172.16.0.1",
        "192.168.1.1",
        "169.254.169.254",
        "100.64.0.1",
        "100.127.255.254",
        "198.18.0.1",
        "192.88.99.1",
        "0.0.0.0",
        "::",
        "224.0.0.1",
        "ff02::1",
        "240.0.0.1",
        "fe80::1",
        "fe80::1%en0",
        "fc00::1",
        "fd12:3456:789a::1",
        "fec0::1",
        "::ffff:127.0.0.1",
        "::ffff:93.184.216.34",
        "2002:7f00:1::1",
        "2001::1",
        "203.0.113.10",
        "198.51.100.5",
        "192.0.2.1",
        "",
        "not-an-ip",
    ],
)
def test_is_public_ip_rejects_non_public_and_special_ranges(ip_str: str):
    assert is_public_ip(ip_str) is False


def test_parse_ip_literal_rejects_zone_ids_and_junk():
    assert str(parse_ip_literal("127.0.0.1")) == "127.0.0.1"
    assert str(parse_ip_literal("2001:db8::1")) == "2001:db8::1"
    assert parse_ip_literal("fe80::1%eth0") is None
    assert parse_ip_literal("1.1.1.1\n2.2.2.2") is None
    assert parse_ip_literal("1.1.1.1, 2.2.2.2") is None
    assert parse_ip_literal(" 1.1.1.1 ") is None
    assert str(parse_ip_literal(" 1.1.1.1 ", strip=True)) == "1.1.1.1"
    assert parse_ip_literal(None) is None


def test_extract_resolved_ip_and_all_public_addrinfo():
    pub_v4 = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))
    pub_v6 = (
        socket.AF_INET6,
        socket.SOCK_STREAM,
        6,
        "",
        ("2606:2800:220:1:248:1893:25c8:1946", 443, 0, 0),
    )
    priv_v4 = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 443))
    mapped_v6 = (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::ffff:93.184.216.34", 443, 0, 0))
    zone_v6 = (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("fe80::1%lo0", 443, 0, 0))

    assert str(extract_resolved_ip(pub_v4)) == "93.184.216.34"
    assert extract_resolved_ip(zone_v6) is None
    assert all_public_addrinfo([pub_v4, pub_v6]) is True
    assert all_public_addrinfo([pub_v4, priv_v4]) is False
    assert all_public_addrinfo([mapped_v6]) is False
    assert all_public_addrinfo([zone_v6]) is False
    assert all_public_addrinfo([]) is False
    assert all_public_addrinfo(None) is False


@pytest.mark.parametrize(
    "host",
    [
        "",
        "localhost",
        "LOCALHOST.",
        "localhost.localdomain",
        "metadata",
        "metadata.goog",
        "metadata.google.internal",
        "instance-data",
        "printer.local",
        "svc.internal",
        "bad.invalid",
        "router.home.arpa",
        "foo.localhost",
        "host%en0",
    ],
)
def test_is_blocked_hostname_blocks_local_and_metadata(host: str):
    assert is_blocked_hostname(host) is True


def test_validate_public_url_enforces_strict_boundaries():
    assert validate_public_url("https://example.com/path?a=1") == "https://example.com/path?a=1"
    assert validate_public_url("https://example.com:443/path") == "https://example.com:443/path"
    assert validate_public_url("https://1.1.1.1/file.mp3") == "https://1.1.1.1/file.mp3"
    assert validate_public_url("https://1.1.1.1/file.mp3", allow_ip_literal=False) is None
    assert validate_public_url("http://example.com/path") is None
    assert (
        validate_public_url("http://example.com/path", schemes=("https", "http"))
        == "http://example.com/path"
    )
    assert validate_public_url("http://example.com:443/path", schemes=("https", "http")) is None
    assert validate_public_url("https://example.com:80/path", schemes=("https", "http")) is None
    assert validate_public_url("https://user:pass@example.com/a") is None
    assert validate_public_url("https://example.com/a#frag", allow_fragment=False) is None
    assert (
        validate_public_url("https://example.com/a#frag", allow_fragment=True)
        == "https://example.com/a#frag"
    )
    assert validate_public_url("https://100.64.0.1/a") is None
    assert validate_public_url("https://192.88.99.1/a") is None
    assert validate_public_url("https://[::ffff:93.184.216.34]/a") is None
    assert validate_public_url("https://metadata.goog/computeMetadata/v1/") is None
    assert validate_public_url("https://intranet/a") is None


async def test_resolve_public_ips_and_aiohttp_hosts_enforce_atomic_pinning():
    async def mixed_resolver(_host: str, _port: int):
        return ["93.184.216.34", "10.0.0.1"]

    async def public_resolver(_host: str, _port: int):
        return ["93.184.216.34", "93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946"]

    async def error_resolver(_host: str, _port: int):
        raise socket.gaierror(8, "lookup failed")

    ips = await resolve_public_ips("example.com", 443, resolver=public_resolver)
    assert [str(ip) for ip in ips] == ["93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946"]

    with pytest.raises(UnsafeNetworkError) as exc_mixed:
        await resolve_public_ips("example.com", 443, resolver=mixed_resolver)
    assert exc_mixed.value.code == "non_public_ip"
    assert "10.0.0.1" not in repr(exc_mixed.value)

    with pytest.raises(UnsafeNetworkError) as exc_blocked:
        await resolve_public_ips("metadata.goog", 443, resolver=public_resolver)
    assert exc_blocked.value.code == "blocked_host"

    with pytest.raises(UnsafeNetworkError) as exc_dns:
        await resolve_public_ips("missing.example", 443, resolver=error_resolver)
    assert exc_dns.value.code == "dns_failed"

    async def aiohttp_entries(_host: str, port: int):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    hosts = await resolve_public_aiohttp_hosts("example.com", 443, resolver=aiohttp_entries)
    assert hosts == [
        {
            "hostname": "example.com",
            "host": "93.184.216.34",
            "port": 443,
            "family": socket.AF_INET,
            "proto": 6,
            "flags": socket.AI_NUMERICHOST,
        }
    ]


async def test_all_seven_callers_share_canonical_ssrf_guards(settings, monkeypatch):
    # 1. audio_media
    with pytest.raises(Rejected, match="^audio_origin_forbidden$"):
        validate_audio_url("https://100.64.0.1/voice.mp3")
    with pytest.raises(Rejected, match="^audio_origin_forbidden$"):
        validate_audio_url("https://metadata.goog/voice.mp3")

    # 2. file_reader
    assert _public_download_url("https://100.64.0.1/doc.txt") is None
    assert _public_download_url("https://[::ffff:93.184.216.34]/doc.txt") is None
    assert (
        _public_download_url("https://cdn.example.com/doc.txt") == "https://cdn.example.com/doc.txt"
    )

    # 3. link_preview
    assert preview_public_url("https://100.64.0.1/page") is False
    assert preview_public_url("https://metadata.goog/page") is False
    assert preview_public_url("https://example.com/page#sec") is True

    # 4. media (URL + PublicResolver)
    with pytest.raises(Rejected, match="^image_origin_forbidden$"):
        validate_image_url("https://127.0.0.1/x.jpg")
    assert validate_image_url("https://gchat.qpic.cn/x.jpg") == "https://gchat.qpic.cn/x.jpg"

    async def cgnat_lookup(*_args, **_kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("100.64.0.1", 443))]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", cgnat_lookup)
    with pytest.raises(Rejected, match="^image_address_forbidden$"):
        await PublicResolver().resolve("gchat.qpic.cn", 443)

    # 5. web_search
    assert search_public_url("https://metadata.goog/v1") is None
    assert search_public_url("https://example.org/news") == "https://example.org/news"
    with pytest.raises(Rejected, match="^web_search_failed$"):
        await _resolve_public_ips("gchat.qpic.cn", 443)

    # 6. onebot_transport (hakimi-module-qq)
    ws_zone = SimpleNamespace(
        client=SimpleNamespace(host="127.0.0.1"), headers={"x-real-ip": "fe80::1%eth0"}
    )
    assert websocket_source_ip(ws_zone, settings) == "127.0.0.1"


def test_video_download_worker_isolated_mode_imports_net_safety():
    # 7. video_download_worker isolated -I import check
    worker_path = (
        Path(__file__).resolve().parents[1] / "src" / "hakimi" / "video_download_worker.py"
    )
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            (
                "import importlib.util; "
                f"spec = importlib.util.spec_from_file_location('vdw', {str(worker_path)!r}); "
                "mod = importlib.util.module_from_spec(spec); "
                "spec.loader.exec_module(mod); "
                "assert mod.all_public_addrinfo([(2, 1, 6, '', ('1.1.1.1', 443))]); "
                "assert not mod.all_public_addrinfo([(2, 1, 6, '', ('100.64.0.1', 443))])"
            ),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


async def test_runtime_services_protocol_and_declarative_capabilities(settings, store, message):
    svc = Service(settings, store, FakeGateway(), FakeBili(), FakeSender())
    try:
        assert isinstance(svc, RuntimeServices)
        assert set(PLATFORM_CAPABILITIES) >= {
            "voice",
            "sticker",
            "rich_card",
            "emoji_like",
            "typing",
            "quick_ack",
            "poke",
        }
        qq_msg = message.model_copy(update={"platform": "qq"})
        for cap in PLATFORM_CAPABILITIES:
            assert platform_supports(svc, qq_msg, cap) is False
        assert resolve_platform_voice_capability(svc, qq_msg) == (False, "")
        assert svc.platform_voice_capability(qq_msg) == (False, "")

        # Closeable helper handles sync, async, and non-closeable objects cleanly
        closed: list[str] = []

        class _SyncClose:
            def close(self) -> None:
                closed.append("sync")

        class _AsyncClose:
            async def close(self) -> None:
                closed.append("async")

        assert isinstance(_SyncClose(), Closeable)
        assert isinstance(_AsyncClose(), Closeable)
        await close_optional(_SyncClose())
        await close_optional(_AsyncClose())
        await close_optional(None)
        await close_optional(object())
        assert closed == ["sync", "async"]

        assert event_field({"a": 1}, "a") == 1
        assert event_field(SimpleNamespace(a=2), "a") == 2
        assert event_field(None, "a", 3) == 3

        assert classify_delivery_rejection(Rejected("reply_invalidated"), has_confirmed=False) == (
            "cancelled",
            "reply_invalidated",
            False,
        )
        assert classify_delivery_rejection(
            Rejected("onebot_not_dispatched"), has_confirmed=False
        ) == ("failed", "onebot_not_dispatched", False)
        assert classify_delivery_rejection(
            Rejected("onebot_not_dispatched"), has_confirmed=True
        ) == ("uncertain", "onebot_not_dispatched", True)
    finally:
        await svc.stop()


def test_zero_duplicate_supports_kwarg_definitions_in_src():
    src_root = Path(__file__).resolve().parents[1] / "src"
    hits = []
    for path in sorted(src_root.rglob("*.py")):
        text = path.read_text(encoding="utf-8", errors="ignore")
        if "def _supports_kwarg(" in text:
            hits.append(str(path))
    assert hits == []
