"""Unit & regression tests for P2-2 primitives: gcp_auth, media_fetch_base, and bili_wbi."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import socket
import ssl
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
from google.auth import jwt

from hakimi import audio_media, drive_client, gcp_auth, gcp_billing, media, media_fetch_base
from hakimi.models import ImageRef
from hakimi.security import Rejected
from hakimi_plugin_sdk import bili_common, bili_wbi
from plugins.bilibili import patrol as plugin_patrol
from plugins.song_finder import provider_bilibili as sf_bili
from tests.conftest import cached_rsa_private_key_pem
from tests.test_media import Client, Response

ROOT = Path(__file__).resolve().parents[1]


def _make_sa(
    *,
    client_email: str = "worker@demo-proj.iam.gserviceaccount.com",
    token_uri: str = gcp_auth.TOKEN_URI,
    sa_type: str = "service_account",
    private_key: str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    info: dict[str, Any] = {
        "type": sa_type,
        "project_id": "demo-proj",
        "private_key_id": "key-1",
        "private_key": private_key if private_key is not None else cached_rsa_private_key_pem(),
        "client_email": client_email,
        "token_uri": token_uri,
    }
    if extra:
        info.update(extra)
    return info


# ---------------------------------------------------------------------------
# 1. GCP SA JWT Primitive (src/hakimi/gcp_auth.py)
# ---------------------------------------------------------------------------


def test_gcp_auth_validation_fingerprints_and_jwt_signing(tmp_path: Path) -> None:
    sa = _make_sa()
    parsed = gcp_auth.validate_service_account_info(json.dumps(sa))
    assert parsed["client_email"] == sa["client_email"]
    assert gcp_auth.validate_service_account_info(sa)["project_id"] == "demo-proj"

    # Fingerprints are deterministic independent of dict key order
    sa_reordered = dict(reversed(list(sa.items())))
    assert gcp_auth.service_account_fingerprint(sa) == gcp_auth.service_account_fingerprint(
        sa_reordered
    )
    assert gcp_auth.token_cache_fingerprint(sa) == gcp_auth.token_cache_fingerprint(sa_reordered)
    other_sa = _make_sa(client_email="other@demo-proj.iam.gserviceaccount.com")
    assert gcp_auth.token_cache_fingerprint(sa) != gcp_auth.token_cache_fingerprint(other_sa)

    # Strict validation rejects delegation, non-SA, bad URI, bad email, non-RSA, oversize
    ed_pem = (
        ed25519.Ed25519PrivateKey.generate()
        .private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        .decode("utf-8")
    )
    invalid_cases: list[Any] = [
        "not-json",
        "[1, 2]",
        123,
        _make_sa(sa_type="authorized_user"),
        _make_sa(token_uri="https://evil.invalid/token"),
        _make_sa(client_email="user@gmail.com"),
        _make_sa(client_email="bad email@demo-proj.iam.gserviceaccount.com"),
        _make_sa(private_key=""),
        _make_sa(private_key=ed_pem),
        _make_sa(extra={"subject": "admin@example.com"}),
        _make_sa(extra={"project_id": 12345}),
        json.dumps(_make_sa(extra={"pad": "x" * 70000})),
    ]
    for bad in invalid_cases:
        with pytest.raises(Rejected, match="custom_cred_err"):
            gcp_auth.validate_service_account_info(bad, error_code="custom_cred_err")

    # File loader validates path, size, and builds scoped Credentials
    sa_file = tmp_path / "sa.json"
    sa_file.write_text(json.dumps(sa), encoding="utf-8")
    creds = gcp_auth.load_service_account_file(
        sa_file, scopes=[drive_client.SCOPE], error_code="drive_credentials_invalid"
    )
    assert creds.service_account_email == sa["client_email"]

    with pytest.raises(Rejected, match="drive_credentials_invalid"):
        gcp_auth.load_service_account_file(None, scopes=[drive_client.SCOPE])
    with pytest.raises(Rejected, match="drive_credentials_invalid"):
        gcp_auth.load_service_account_file(tmp_path / "missing.json", scopes=[drive_client.SCOPE])

    # RS256 JWT assertion verifies with matching RSA public key and contains no `sub` claim
    now_ts = int(time.time())
    assertion = gcp_auth.mint_service_account_jwt(creds, drive_client.SCOPE, now=now_ts)
    priv = serialization.load_pem_private_key(sa["private_key"].encode("utf-8"), password=None)
    pub_pem = priv.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    claims = jwt.decode(assertion, certs=pub_pem, verify=True)
    assert claims == {
        "iss": sa["client_email"],
        "scope": drive_client.SCOPE,
        "aud": gcp_auth.TOKEN_URI,
        "iat": now_ts,
        "exp": now_ts + 3600,
    }
    assert "sub" not in claims


async def test_gcp_auth_exchange_bounds_and_token_cache_single_flight_and_thread_safety() -> None:
    sa1 = _make_sa(client_email="a@demo-proj.iam.gserviceaccount.com")
    sa2 = _make_sa(client_email="b@demo-proj.iam.gserviceaccount.com")

    # Error handling in exchange_jwt_for_access_token
    bad_responses = [
        httpx.Response(500, json={"error": "server"}),
        httpx.Response(302, headers={"Location": "https://evil.invalid/token"}),
        httpx.Response(200, content=b"{" + b" " * 20000 + b"}"),
        httpx.Response(200, content=b"not-json"),
        httpx.Response(200, json=["not-a-dict"]),
        httpx.Response(200, json={"access_token": "", "expires_in": 3600}),
        httpx.Response(200, json={"access_token": "tok", "expires_in": True}),
        httpx.Response(200, json={"access_token": "tok", "expires_in": 30}),
        httpx.Response(200, json={"access_token": "tok", "expires_in": 7200}),
    ]
    for resp in bad_responses:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _req, r=resp: r)
        ) as client:
            with pytest.raises(Rejected, match="tok_err"):
                await gcp_auth.exchange_jwt_for_access_token(
                    client, "fake.jwt.sig", error_code="tok_err"
                )

    # Single-flight async caching, monotonic expiry, off-loop signing, and conditional eviction
    wall = {"t": 1_760_000_000.0}
    mono = {"t": 1000.0}
    calls = {"count": 0}
    seen_scopes: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        form = parse_qs(req.content.decode("utf-8"))
        assert form["grant_type"] == [gcp_auth.JWT_BEARER_GRANT_TYPE]
        decoded = jwt.decode(form["assertion"][0], verify=False)
        seen_scopes.append(decoded["scope"])
        return httpx.Response(
            200, json={"access_token": f"tok-{calls['count']}", "expires_in": 300}
        )

    cache = gcp_auth.GcpServiceAccountTokenCache(
        clock=lambda: wall["t"],
        monotonic=lambda: mono["t"],
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        # 5 concurrent callers for same (scope, sa1) collapse into a single token exchange
        results = await asyncio.gather(
            *(cache.get_token_for_sa_info(client, "scope.a", sa1) for _ in range(5))
        )
        assert results == ["tok-1"] * 5
        assert calls["count"] == 1

        # Distinct scope & distinct SA get independent cache entries
        assert await cache.get_token_for_sa_info(client, "scope.b", sa1) == "tok-2"
        assert await cache.get_token_for_sa_info(client, "scope.a", sa2) == "tok-3"
        assert calls["count"] == 3

        # Wrong stale_token does not evict current entry; matching stale_token does
        key_a1 = cache.cache_key("scope.a", sa1)
        assert await cache.evict(key_a1, stale_token="tok-stale") is False
        assert await cache.get_token_for_sa_info(client, "scope.a", sa1) == "tok-1"
        assert await cache.evict(key_a1, stale_token="tok-1") is True
        assert await cache.get_token_for_sa_info(client, "scope.a", sa1) == "tok-4"

        # Advance monotonic clock past expires_in - safety_margin (300 - 30 = 270s)
        mono["t"] += 271.0
        assert await cache.get_token_for_sa_info(client, "scope.a", sa1) == "tok-5"
        assert calls["count"] == 5

    # Thread-safe cache operations under concurrent worker threads
    def _worker(idx: int) -> None:
        k = (f"scope.{idx % 3}", f"fp-{idx % 4}")
        cache.store_cached(k, f"val-{idx}", 300)
        _ = cache.get_cached(k)
        cache.evict_sync(k, stale_token=f"val-{idx}")

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(_worker, range(64)))
    cache.clear()
    assert cache.get_cached(("scope.0", "fp-0")) is None

    # Verify DriveAuth and GcpBillingManager re-export canonical TOKEN_URI
    assert drive_client.TOKEN_URI == gcp_auth.TOKEN_URI
    assert gcp_billing.TOKEN_URI == gcp_auth.TOKEN_URI


# ---------------------------------------------------------------------------
# 2. Media Fetch & Cache Base (src/hakimi/media_fetch_base.py)
# ---------------------------------------------------------------------------


async def test_media_fetch_base_inheritance_resolver_tls_and_http_bounds(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    assert issubclass(media.ImageLoader, media_fetch_base.MediaFetchBase)
    assert issubclass(audio_media.AudioLoader, media_fetch_base.MediaFetchBase)
    assert issubclass(media.ImageHTTPFailure, media_fetch_base.MediaHTTPFailure)
    assert issubclass(audio_media.AudioHTTPFailure, media_fetch_base.MediaHTTPFailure)
    assert media.PublicResolver is media_fetch_base.PublicResolver
    assert audio_media.PublicResolver is media_fetch_base.PublicResolver
    assert media.BROWSER_AGENT is media_fetch_base.BROWSER_AGENT
    assert audio_media.BROWSER_AGENT is media_fetch_base.BROWSER_AGENT

    # PublicResolver DNS empty result vs internal IP rejection with custom error codes
    async def empty_dns(*_args: Any, **_kwargs: Any) -> Any:
        return []

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", empty_dns)
    resolver = media_fetch_base.PublicResolver(
        dns_error_code="custom_dns", address_error_code="custom_addr"
    )
    with pytest.raises(Rejected, match="custom_dns"):
        await resolver.resolve("example.com", 443)

    async def private_dns(*_args: Any, **_kwargs: Any) -> Any:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.1", 443))]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", private_dns)
    with pytest.raises(Rejected, match="custom_addr"):
        await resolver.resolve("example.com", 443)

    # Session TLS isolation: legacy_tls=True uses CERT_NONE, legacy_tls=False keeps default strict
    async with media_fetch_base.create_pinned_media_session(
        total_timeout=5, legacy_tls=True
    ) as legacy_sess:
        assert legacy_sess.connector._ssl.verify_mode == ssl.CERT_NONE
        assert legacy_sess.trust_env is False

    async with media_fetch_base.create_pinned_media_session(
        total_timeout=5, legacy_tls=False
    ) as strict_sess:
        assert strict_sess.connector._ssl is True
        assert strict_sess.trust_env is False

    # fetch_bounded_http_media redirect validation, size cap, content-encoding, and empty guard
    class RedirectResp(Response):
        def __init__(self, location: str, status: int = 302) -> None:
            super().__init__(b"", status=status, content_type="audio/mpeg")
            self.headers = {"Location": location}

    client_ok = Client(
        [
            RedirectResp("https://cdn.example.com/hop2.mp3"),
            Response(b"ID3valid-audio", status=200, content_type="audio/mpeg"),
        ]
    )
    got = await media_fetch_base.fetch_bounded_http_media(
        client_ok,  # type: ignore[arg-type]
        "https://cdn.example.com/hop1.mp3",
        url_validator=audio_media.validate_audio_url,
        max_bytes=1024,
        timeout_seconds=5,
        accept="audio/*",
        http_error_factory=audio_media.AudioHTTPFailure,
        download_failed_code="audio_download_failed",
        too_large_code="audio_too_large",
        max_redirects=2,
        require_non_empty=True,
    )
    assert got == b"ID3valid-audio"
    assert len(client_ok.requests) == 2

    # Redirect loop exceeding max_redirects fails closed
    loop_client = Client([RedirectResp("https://cdn.example.com/next.mp3") for _ in range(3)])
    with pytest.raises(Rejected, match="audio_download_failed"):
        await media_fetch_base.fetch_bounded_http_media(
            loop_client,  # type: ignore[arg-type]
            "https://cdn.example.com/start.mp3",
            url_validator=audio_media.validate_audio_url,
            max_bytes=1024,
            timeout_seconds=5,
            accept="audio/*",
            http_error_factory=audio_media.AudioHTTPFailure,
            download_failed_code="audio_download_failed",
            too_large_code="audio_too_large",
            max_redirects=1,
            require_non_empty=True,
        )

    # Non-identity Content-Encoding rejected
    gzip_resp = Response(b"abc", status=200, content_type="image/png")
    gzip_resp.headers = {"Content-Encoding": "gzip"}
    with pytest.raises(Rejected, match="image_download_failed"):
        await media_fetch_base.fetch_bounded_http_media(
            Client([gzip_resp]),  # type: ignore[arg-type]
            "https://gchat.qpic.cn/a.png",
            url_validator=media.validate_image_url,
            max_bytes=1024,
            timeout_seconds=5,
            accept="image/png",
            http_error_factory=media.ImageHTTPFailure,
            download_failed_code="image_download_failed",
            too_large_code="image_too_large",
            allowed_content_types={"image/png"},
        )

    # Base64 & declared size helpers
    media_fetch_base.check_declared_byte_size("100", max_bytes=100, too_large_code="too_big")
    with pytest.raises(Rejected, match="too_big"):
        media_fetch_base.check_declared_byte_size("101", max_bytes=100, too_large_code="too_big")
    raw_b64 = "base64://" + base64.b64encode(b"hello").decode("ascii")
    assert (
        media_fetch_base.decode_bounded_base64_payload(raw_b64, max_bytes=10, too_large_code="big")
        == b"hello"
    )
    with pytest.raises(Rejected, match="big"):
        media_fetch_base.decode_bounded_base64_payload(raw_b64, max_bytes=4, too_large_code="big")

    # Sanitized warning never logs raw exception text or URLs
    with caplog.at_level(logging.WARNING, logger="hakimi"):
        media_fetch_base.warn_media_download_failed(
            "image_download_failed",
            "https",
            RuntimeError("https://secret.example/token=LEAK"),
        )
    assert "event=image_download_failed stage=https exception=RuntimeError status=none" in (
        caplog.text
    )
    assert "LEAK" not in caplog.text


async def test_media_fetch_base_scoped_lru_cache_and_local_disk_lru_cache(
    settings: Any, tmp_path: Path
) -> None:
    # Scoped memory LRU cache with variant invalidation & eviction
    loader = media.ImageLoader(settings)
    loader.cache_limit = 500
    calls: list[str] = []

    async def fake_one(_client: Any, ref: ImageRef) -> media.ModelImage:
        calls.append(ref.identity)
        payload = "A" * 200
        return media.ModelImage(data=payload, thumbnail="B" * 20, digest=f"dig-{ref.identity}")

    loader._one = fake_one  # type: ignore[method-assign]
    r1 = ImageRef(file="img1")
    r2 = ImageRef(file="img2")
    r3 = ImageRef(file="img3")

    first = await loader.cached_one(None, r1, "scope-a")
    assert await loader.cached_one(None, r1, "scope-a") is first
    assert loader.cache_get("scope-a", r1) is first
    assert calls == ["img1"]

    # Changing edge settings busts the variant cache cleanly
    settings.image_standard_max_edge = 1200
    refreshed = await loader.cached_one(None, r1, "scope-a")
    assert refreshed is not first
    assert calls == ["img1", "img1"]

    # Adding r2 and r3 exceeds 500-byte cache_limit and evicts oldest entry + stale alias
    await loader.cached_one(None, r2, "scope-a")
    await loader.cached_one(None, r3, "scope-a")
    assert loader.cache_bytes <= loader.cache_limit
    assert loader.cache_get("scope-a", r1) is None

    # LocalDiskLRUCache: atomic put, LRU touch via get, protected eviction, traversal guards
    disk = media_fetch_base.LocalDiskLRUCache(tmp_path / "disk_cache", max_bytes=100, max_entries=3)
    p1 = disk.put("item_1.bin", b"1" * 40)
    os.utime(p1, (1000, 1000))
    p2 = disk.put("item_2.bin", b"2" * 40)
    os.utime(p2, (2000, 2000))
    assert disk.total_bytes() == 80

    # Touch item_1 via get -> item_2 becomes oldest and gets evicted when item_3 arrives
    assert disk.get("item_1.bin") == b"1" * 40
    os.utime(p1, (3000, 3000))
    disk.put("item_3.bin", b"3" * 40)
    assert disk.total_bytes() <= 100
    assert disk.get("item_2.bin") is None
    assert disk.get("item_1.bin") == b"1" * 40
    assert disk.get("item_3.bin") == b"3" * 40

    # Protected key survives pruning
    p4 = disk.put("item_4.bin", b"4" * 40, protected=("item_1.bin",))
    assert p4.is_file()
    assert disk.get("item_1.bin") == b"1" * 40

    # Traversal, oversize, and symlink guards
    for bad_key in ("", ".", "..", "../escape", "a/b", "a\\b", "bad key"):
        with pytest.raises(ValueError):
            disk.put(bad_key, b"x")
    with pytest.raises(ValueError):
        disk.put("too_big.bin", b"x" * 101)

    target = tmp_path / "outside.txt"
    target.write_bytes(b"secret")
    link = disk.root / "sym.bin"
    link.symlink_to(target)
    with pytest.raises(ValueError, match="symlink"):
        disk.get("sym.bin")
    assert disk.delete("item_4.bin") is True
    assert disk.delete("item_4.bin") is False


# ---------------------------------------------------------------------------
# 3. Zero-Dep WBI Single Source (src/hakimi_plugin_sdk/bili_wbi.py)
# ---------------------------------------------------------------------------


def test_bili_wbi_standalone_stdlib_isolation_and_consumer_parity() -> None:
    # 1. Verify MIXIN_KEY_ENC_TAB is a full 64-entry permutation of 0..63
    assert len(bili_wbi.MIXIN_KEY_ENC_TAB) == 64
    assert sorted(bili_wbi.MIXIN_KEY_ENC_TAB) == list(range(64))

    # 2. Pure stdlib load under `python -I` (zero site-packages, zero third-party/hakimi deps)
    wbi_file = ROOT / "src" / "hakimi_plugin_sdk" / "bili_wbi.py"
    code = (
        "import importlib.util\n"
        f"spec = importlib.util.spec_from_file_location('bili_wbi', {str(wbi_file)!r})\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(mod)\n"
        "keys = ('7cd084941338484aae1ad9425b84077c', '4932caff0ff746eab6f01bf08b70ac45')\n"
        "signed = mod.wbi_sign({'foo': '114', 'bar': '514', 'zab': 1919810}, keys, 1702204169)\n"
        "assert signed['w_rid'] == '8f6f2b5b3d485fe1886cec6a0be8c5d4'\n"
        "assert mod.filter_wbi_value(\"a!b'c(d)e*f\") == 'abcdef'\n"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr

    # 3. Simulate doc_render container (httpx and hakimi absent)
    doc_render_code = (
        "import sys\n"
        "class _Block:\n"
        "    def find_spec(self, fullname, path, target=None):\n"
        "        if fullname.split('.', 1)[0] in {'hakimi', 'httpx'}:\n"
        "            raise ModuleNotFoundError(fullname)\n"
        "        return None\n"
        "sys.meta_path.insert(0, _Block())\n"
        "from hakimi_plugin_sdk import bili_common, bili_wbi\n"
        "assert bili_common.wbi_sign is bili_wbi.wbi_sign\n"
        "assert bili_common.MIXIN_KEY_ENC_TAB is bili_wbi.MIXIN_KEY_ENC_TAB\n"
    )
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    proc2 = subprocess.run(
        [sys.executable, "-c", doc_render_code],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc2.returncode == 0, proc2.stderr

    # 4. require_https option, custom error_cls, and bind_wbi_helpers
    nav_http = {
        "wbi_img": {
            "img_url": "http://i0.hdslb.com/bfs/wbi/" + "a" * 32 + ".png",
            "sub_url": "https://i0.hdslb.com/bfs/wbi/" + "b" * 32 + ".png",
        }
    }
    assert bili_wbi.extract_wbi_keys(nav_http) == ("a" * 32, "b" * 32)
    with pytest.raises(RuntimeError, match="custom_wbi_err"):
        bili_wbi.extract_wbi_keys(
            nav_http,
            require_https=True,
            error_cls=RuntimeError,
            error_code="custom_wbi_err",
        )

    class _CustomErr(Exception):
        pass

    bound_keys, bound_sign = bili_wbi.bind_wbi_helpers(_CustomErr)
    assert bound_keys.__wrapped__ is bili_wbi.wbi_keys  # type: ignore[attr-defined]
    assert bound_sign.__wrapped__ is bili_wbi.wbi_sign  # type: ignore[attr-defined]
    with pytest.raises(_CustomErr, match="bili_wbi_unavailable"):
        bound_keys({})
    with pytest.raises(_CustomErr, match="bili_wbi_unavailable"):
        bound_sign({}, ("short", "bad"), 1702204169)

    # 5. Consumers (patrol, bili_watcher, song_finder) share single canonical WBI source
    from hakimi.modules import bili_watcher

    assert plugin_patrol.MIXIN is bili_wbi.MIXIN_KEY_ENC_TAB
    assert bili_watcher.MIXIN is bili_wbi.MIXIN_KEY_ENC_TAB
    assert plugin_patrol.wbi_sign.__wrapped__ is bili_wbi.wbi_sign
    assert bili_watcher.wbi_sign.__wrapped__ is bili_wbi.wbi_sign
    assert sf_bili.sdk_wbi_keys is bili_wbi.wbi_keys
    assert sf_bili.sdk_wbi_sign is bili_wbi.wbi_sign
    assert bili_common.wbi_sign is bili_wbi.wbi_sign

    # song_finder stays strictly isolated from patrol cookies/cooldowns
    sf_src = (ROOT / "plugins" / "song_finder" / "provider_bilibili.py").read_text(encoding="utf-8")
    assert "hakimi_plugin_sdk.bili_wbi" in sf_src
    assert "SESSDATA" not in sf_src
    assert "bili_jct" not in sf_src
    assert "bilibili_surf" not in sf_src
    assert "plugins.bilibili" not in sf_src


def test_gcp_auth_offloads_signing_to_worker_thread_in_drive_auth(
    settings: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sa = _make_sa()
    sa_file = tmp_path / "drive-sa.json"
    sa_file.write_text(json.dumps(sa), encoding="utf-8")
    s = settings.model_copy(
        update={
            "gdrive_roaming_folder_id": "dedicated-folder-123456",
            "gdrive_service_account_file": sa_file,
        }
    )

    main_tid = threading.get_ident()
    sign_tids: list[int] = []
    orig_encode = jwt.encode

    def spy_encode(signer: Any, payload: Any) -> bytes:
        sign_tids.append(threading.get_ident())
        return orig_encode(signer, payload)

    monkeypatch.setattr(jwt, "encode", spy_encode)

    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"access_token": "drive-tok-1", "expires_in": 3600})

    async def _run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            auth = drive_client.DriveAuth(s, client)
            tok = await auth._access_token()
            assert tok == "drive-tok-1"
            assert auth.token == "drive-tok-1"
            assert auth.expires > time.monotonic()

    asyncio.run(_run())
    assert sign_tids and all(tid != main_tid for tid in sign_tids)
