"""Unit tests for Bilibili QR login, ISO QR matrix encoder, and Cookie auto-refresh."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from hakimi.node_transport import ALLOWED_NODE_ACTIONS
from hakimi.plugin_bus.protocol import _NODE_BRIDGE_PLUGIN_ACTIONS
from hakimi_plugin_sdk.bili_auth import (
    COOKIE_REFRESH_CHECK_INTERVAL,
    CORRESPOND_RSA_MODULUS,
    correspond_path,
    encode_qr_matrix,
    extract_refresh_csrf,
    rsa_oaep_sha256_encrypt,
)
from hakimi_plugin_sdk.bili_common import CredentialUpdate
from hakimi_plugin_sdk.bili_http import format_cookie_header, select_request_cookies
from plugins.bilibili.patrol import BiliClientError, BiliPatrolEngine


class _FakePluginClient:
    def __init__(self, *, node_handler: Any = None) -> None:
        self.connected = True
        self.kv: dict[str, Any] = {}
        self.node_calls: list[tuple[str, dict[str, Any]]] = []
        self.status_pushes: list[dict[str, Any]] = []
        self.notifications: list[tuple[str, str]] = []
        self._node_handler = node_handler

    async def state_get(self, key: str) -> Any:
        return self.kv.get(key)

    async def state_set(self, key: str, value: Any) -> None:
        self.kv[key] = value

    async def state_delete(self, key: str) -> None:
        self.kv.pop(key, None)

    async def node_call(self, action: str, params: dict[str, Any]) -> Any:
        self.node_calls.append((action, dict(params)))
        if self._node_handler is None:
            raise AssertionError(f"unexpected node_call {action}")
        return await self._node_handler(action, params)

    async def push_status(self, status: dict[str, Any], **_kwargs: Any) -> None:
        self.status_pushes.append(dict(status))

    async def notify_owner(self, message: str, *, code: str = "") -> None:
        self.notifications.append((code, message))


def test_rsa_oaep_sha256_matches_cryptography_and_qr_matrix() -> None:
    priv = rsa.generate_private_key(public_exponent=65537, key_size=1024)
    pub = priv.public_key().public_numbers()
    msg = b"refresh_1796220000000"
    ct = rsa_oaep_sha256_encrypt(msg, modulus=pub.n, exponent=pub.e)
    pt = priv.decrypt(
        ct,
        padding.OAEP(
            mgf=padding.MGF1(algorithm=hashes.SHA256()),
            algorithm=hashes.SHA256(),
            label=None,
        ),
    )
    assert pt == msg

    cpath = correspond_path(1796220000000, seed=b"\x11" * 32)
    assert len(cpath) == 256
    assert int(cpath, 16) < CORRESPOND_RSA_MODULUS
    assert extract_refresh_csrf('<div id="1-name">csrf0123456789abcdef</div>') == (
        "csrf0123456789abcdef"
    )

    url = (
        "https://passport.bilibili.com/h5-app/passport/login/scan"
        "?navhide=1&qrcode_key=a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5p6&from="
    )
    rows = encode_qr_matrix(url)
    assert len(rows) == len(rows[0]) >= 37
    assert all(set(r) <= {"0", "1"} for r in rows)
    with pytest.raises(ValueError):
        encode_qr_matrix("x" * 400)


def test_refresh_token_never_leaks_into_cookie_header_and_allowlist() -> None:
    creds = {
        "sessdata": "s1",
        "bili_jct": "j1",
        "buvid3": "b3",
        "buvid4": "b4",
        "refresh_token": "secret_rt_never_cookie",
    }
    hdr = format_cookie_header(creds)
    assert "refresh_token" not in hdr
    assert "secret_rt_never_cookie" not in hdr
    assert "SESSDATA=s1" in hdr

    selected = select_request_cookies(creds)
    assert "refresh_token" not in selected
    assert set(selected) == {"sessdata", "bili_jct", "buvid3", "buvid4"}

    bili_actions = _NODE_BRIDGE_PLUGIN_ACTIONS["bilibili_surf"]
    assert {"bili.qr_generate", "bili.qr_poll", "bili.cookie_refresh"} <= bili_actions
    assert bili_actions <= ALLOWED_NODE_ACTIONS
    assert "bili.cookie_refresh" not in _NODE_BRIDGE_PLUGIN_ACTIONS["minecraft"]


@pytest.mark.asyncio
async def test_qr_login_flow_clears_cooldown_and_saves_refresh_token() -> None:
    now = [1_796_220_000.0]
    qr_key = "qrkey_0123456789abcdef0123456789"
    poll_state = {"step": 0}

    async def node_handler(action: str, params: dict[str, Any]) -> dict[str, Any]:
        if action == "bili.qr_generate":
            return {
                "qrcode_key": qr_key,
                "url": f"https://account.bilibili.com/h5/account-h5/auth/scan-web?navhide=1&qrcode_key={qr_key}",
            }
        if action == "bili.qr_poll":
            assert params["qrcode_key"] == qr_key
            poll_state["step"] += 1
            if poll_state["step"] == 1:
                return {"status": "waiting"}
            if poll_state["step"] == 2:
                return {"status": "scanned"}
            return {
                "status": "confirmed",
                "cookies": {
                    "sessdata": "fresh_sess",
                    "bili_jct": "fresh_jct",
                    "buvid3": "fresh_b3",
                    "buvid4": "fresh_b4",
                },
                "refresh_token": "rt_fresh_0123456789abcdef",
            }
        if action == "bili.request" and params.get("path") == "/x/web-interface/nav":
            return {
                "envelope": {
                    "code": 0,
                    "data": {
                        "isLogin": True,
                        "mid": 99988709,
                        "wbi_img": {
                            "img_url": "https://i0.hdslb.com/bfs/wbi/7cd084941338484aae1ad9425b84077c.png",
                            "sub_url": "https://i0.hdslb.com/bfs/wbi/4932caff0ff746eab6f01bf08b70ac45.png",
                        },
                    },
                }
            }
        raise AssertionError(f"unexpected {action} {params}")

    client = _FakePluginClient(node_handler=node_handler)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _req: httpx.Response(500))
    ) as http:
        engine = BiliPatrolEngine(client, http, clock=lambda: now[0])
        engine.set_node_connected(True)
        engine.blocked_until = now[0] + 43200.0
        engine.last_error = "bili_cookie_expired"

        # Unknown key rejected as expired
        assert await engine.qr_poll("unknownkey1234567890") == {"status": "expired"}

        started = await engine.qr_start()
        assert started["qrcode_key"] == qr_key
        assert started["via_cn_node"] is True
        assert len(started["qr_modules"]) >= 25

        assert await engine.qr_poll(qr_key) == {"status": "waiting"}
        assert await engine.qr_poll(qr_key) == {"status": "scanned"}

        confirmed = await engine.qr_poll(qr_key)
        assert confirmed == {
            "status": "confirmed",
            "account_mask": "…8709",
            "has_refresh_token": True,
        }
        assert engine.creds["sessdata"] == "fresh_sess"
        assert engine.refresh_token == "rt_fresh_0123456789abcdef"
        assert engine.blocked_until == 0.0
        assert engine.last_error is None
        assert client.kv["credentials"]["refresh_token"] == "rt_fresh_0123456789abcdef"

        st = await engine.status()
        assert st["cookie_refresh"]["configured"] is True
        assert st["cookie_refresh"]["status"] == "ready"
        assert "refresh_token" not in st["credentials"]


@pytest.mark.asyncio
async def test_maybe_refresh_cookie_throttle_rotation_and_clear_cooldown() -> None:
    now = [1_796_220_000.0]
    mode = {"result": "fresh"}

    async def node_handler(action: str, params: dict[str, Any]) -> dict[str, Any]:
        assert action == "bili.cookie_refresh"
        if mode["result"] == "fresh":
            return {"refreshed": False, "needs_refresh": False, "reason": "fresh"}
        if mode["result"] == "rotate":
            assert params["refresh_token"] == "rt_old_1234567890abcdef"
            return {
                "refreshed": True,
                "needs_refresh": True,
                "confirmed": True,
                "cookies": {
                    "sessdata": "sess_rotated",
                    "bili_jct": "jct_rotated",
                    "buvid3": "b3_old",
                    "buvid4": "b4_old",
                },
                "refresh_token": "rt_new_9876543210fedcba",
            }
        raise AssertionError(f"unexpected mode {mode}")

    client = _FakePluginClient(node_handler=node_handler)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _req: httpx.Response(500))
    ) as http:
        engine = BiliPatrolEngine(client, http, clock=lambda: now[0])
        engine.set_node_connected(True)

        # Manual update with clear_cooldown=False preserves cooldown; clear_cooldown=True clears it
        engine.blocked_until = now[0] + 43200.0
        await engine.update_credentials(
            CredentialUpdate(
                sessdata="sess_old",
                bili_jct="jct_old",
                buvid3="b3_old",
                buvid4="b4_old",
                refresh_token="rt_old_1234567890abcdef",
            )
        )
        assert engine.blocked_until == now[0] + 43200.0
        await engine.update_credentials(CredentialUpdate(clear_cooldown=True))
        assert engine.blocked_until == 0.0

        # First check -> fresh
        res1 = await engine.maybe_refresh_cookie(force=False)
        assert res1 == {"status": "fresh", "refreshed": False, "reason": "fresh"}

        # Within 6h -> throttled without network call
        now[0] += 3600.0
        res2 = await engine.maybe_refresh_cookie(force=False)
        assert res2 == {"status": "skipped", "refreshed": False, "reason": "recently_checked"}
        assert len(client.node_calls) == 1

        # After 6h -> rotates cookies & refresh_token atomically
        now[0] += COOKIE_REFRESH_CHECK_INTERVAL
        mode["result"] = "rotate"
        epoch_before = engine.credentials_epoch
        res3 = await engine.maybe_refresh_cookie(force=False)
        assert res3 == {"status": "refreshed", "refreshed": True, "confirmed": True}
        assert engine.creds["sessdata"] == "sess_rotated"
        assert engine.creds["bili_jct"] == "jct_rotated"
        assert engine.refresh_token == "rt_new_9876543210fedcba"
        assert engine.credentials_epoch == epoch_before + 1
        assert client.kv["credentials"]["refresh_token"] == "rt_new_9876543210fedcba"
        st = await engine.status()
        assert st["cookie_refresh"]["status"] == "refreshed"
        assert st["cookie_refresh"]["last_refreshed_at"] == now[0]


@pytest.mark.asyncio
async def test_maybe_refresh_cookie_local_fallback_expired_triggers_risk() -> None:
    now = [1_796_220_000.0]

    def http_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/x/passport-login/web/cookie/info":
            return httpx.Response(200, json={"code": -101, "message": "账号未登录"})
        return httpx.Response(404)

    client = _FakePluginClient()
    async with httpx.AsyncClient(transport=httpx.MockTransport(http_handler)) as http:
        engine = BiliPatrolEngine(client, http, clock=lambda: now[0])
        engine.set_node_connected(False)
        engine.creds = {"sessdata": "dead", "bili_jct": "jct", "buvid3": "", "buvid4": ""}
        engine.refresh_token = "rt_old_1234567890abcdef"
        with pytest.raises(BiliClientError) as exc_info:
            await engine.maybe_refresh_cookie(force=True)
        assert exc_info.value.code == "bili_cookie_expired"
        assert engine.blocked_until == now[0] + 43200.0
        assert any(code == "bili_account_bili_cookie_expired" for code, _ in client.notifications)
        await asyncio.sleep(0)
