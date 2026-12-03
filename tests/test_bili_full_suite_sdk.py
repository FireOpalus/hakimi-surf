"""Comprehensive tests for Full Bilibili Suite SDK, remote plugin, and built-in parity."""

from __future__ import annotations

import asyncio
import contextlib
import gzip
import json
import re
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from hakimi.bili_drafts import BiliDraftStore
from hakimi.budget_policy import PATROL_LANE
from hakimi.db_backup import DatabaseBackup, decrypt_backup_bytes, verify_encrypted_backup
from hakimi.modules.bili_watcher import BiliWatcher
from hakimi.modules.bilibili_surf import BilibiliSurfModule
from hakimi.plugin_bus.protocol import _build_action_args_model, _PluginHelloFrame
from hakimi.security import Rejected
from hakimi.store import Store
from hakimi_plugin_sdk import (
    PluginRpcError,
    PluginRuntimeConfig,
    bili_common,
    bili_danmaku,
    bili_http,
)
from plugins.bilibili.client import BiliPublicClient
from plugins.bilibili.patrol import BiliPatrolEngine, BiliPolicy, Pick
from plugins.bilibili.plugin_main import (
    BILIBILI_CAPABILITIES,
    BILIBILI_SCOPES,
    build_bilibili_plugin,
)
from tests.test_bili_watcher import BV, NAV
from tests.test_bili_watcher import watcher as watcher
from tests.test_phase3_hotplug_bilibili import (
    BV1,
    BV2,
    BV3,
    NAV_DATA,
    _FakePluginClient,
    _FakeSocket,
    _make_bili_http_responses,
    _make_mock_http,
)


def _varint(val: int) -> bytes:
    out = bytearray()
    while True:
        b = val & 0x7F
        val >>= 7
        if val:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _encode_elem(
    *,
    progress_ms: int,
    mode: int = 1,
    content: str = "弹幕",
    weight: int = 5,
    extra_unknown: bool = False,
) -> bytes:
    buf = bytearray()
    buf.extend(b"\x08" + _varint(999999))  # field 1: id
    buf.extend(b"\x10" + _varint(progress_ms))  # field 2: progress
    buf.extend(b"\x18" + _varint(mode))  # field 3: mode
    raw_txt = content.encode("utf-8")
    buf.extend(b"\x3a" + _varint(len(raw_txt)) + raw_txt)  # field 7: content
    buf.extend(b"\x48" + _varint(weight))  # field 9: weight
    if extra_unknown:
        # Unknown 64-bit (field 14, wire 1) and 32-bit (field 15, wire 5)
        buf.extend(_varint((14 << 3) | 1) + b"\x00" * 8)
        buf.extend(_varint((15 << 3) | 5) + b"\x01\x02\x03\x04")
    return bytes(buf)


def _encode_seg(elems: list[bytes]) -> bytes:
    out = bytearray()
    for elem in elems:
        out.extend(b"\x0a" + _varint(len(elem)) + elem)
    return bytes(out)


# ---------------------------------------------------------------------------
# 1. Browser Fingerprint, Allowlists & Strict Policy / Pick Validation
# ---------------------------------------------------------------------------


def test_browser_fingerprint_origin_headers_and_zero_cookie_cdn() -> None:
    assert "Chrome/136.0.0.0" in bili_common.USER_AGENT
    assert "HakimiSurf" not in bili_common.USER_AGENT
    assert bili_common.PUBLIC_USER_AGENT == bili_common.USER_AGENT

    creds = {"sessdata": "s-val", "bili_jct": "j-val", "buvid3": "b3-val", "buvid4": "b4-val"}
    api_h = bili_http.build_bili_headers(creds, origin="api")
    assert api_h["Referer"] == "https://www.bilibili.com/"
    assert api_h["Origin"] == "https://www.bilibili.com"
    assert api_h["Accept-Language"] == "zh-CN,zh;q=0.9,en;q=0.8"
    assert '"Chromium";v="136"' in api_h["Sec-Ch-Ua"]
    assert "SESSDATA=s-val" in api_h["Cookie"]

    live_h = bili_http.build_bili_headers(creds, origin="live")
    assert live_h["Referer"] == "https://live.bilibili.com/"
    assert live_h["Origin"] == "https://live.bilibili.com"

    vc_h = bili_http.build_bili_headers(creds, origin="vc")
    assert vc_h["Referer"] == "https://message.bilibili.com/"
    assert vc_h["Origin"] == "https://message.bilibili.com"

    # Subtitle / CDN headers MUST omit both Origin and Cookie!
    sub_h = bili_http.build_bili_headers(creds, subtitle=True)
    assert "Origin" not in sub_h
    assert "Cookie" not in sub_h
    assert sub_h["Referer"] == "https://www.bilibili.com/"

    # Anonymous API headers omit Cookie cleanly
    anon_h = bili_http.build_bili_headers({}, origin="api")
    assert "Cookie" not in anon_h


def test_allowlists_hard_forbidden_endpoints_and_post_param_guards() -> None:
    forbidden_paths = (
        "/x/v2/reply/add",
        "/x/v2/dm/post",
        "/session_svr/v1/session_svr/get_sessions",
        "/x/dynamic/feed/draw/upload_bfs",
        "/x/dynamic/feed/create/dyn",
    )
    all_sets = (
        bili_common.GET_PATHS,
        bili_common.POST_PATHS,
        bili_common.LIVE_AUTH_GET_PATHS,
        bili_common.VC_GET_PATHS,
        bili_common.VC_POST_PATHS,
        bili_common.PUBLIC_READ_PATHS,
    )
    for bad in forbidden_paths:
        assert all(bad not in s for s in all_sets), f"Forbidden endpoint leaked: {bad}"
        for origin in ("api", "live", "vc"):
            with pytest.raises(ValueError, match="bili_endpoint_forbidden"):
                bili_http.validate_bili_request_target(bad, origin=origin)
            with pytest.raises(ValueError, match="bili_endpoint_forbidden"):
                bili_http.validate_bili_request_target(bad, post={"x": 1}, origin=origin)

    # /x/relation/modify strictly allows act in {"1", "2"} only — block/kick (5/6/7) rejected!
    bili_http.validate_bili_request_target("/x/relation/modify", post={"fid": "123", "act": 1})
    bili_http.validate_bili_request_target("/x/relation/modify", post={"fid": "123", "act": "2"})
    for bad_act in (0, 3, 5, 6, 7, "5", ""):
        with pytest.raises(ValueError, match="bili_endpoint_forbidden"):
            bili_http.validate_bili_request_target(
                "/x/relation/modify", post={"fid": "123", "act": bad_act}
            )

    # /x/web-interface/coin/add strictly checks multiply in {"1","2"} and select_like in {"0","1"}
    bili_http.validate_bili_request_target(
        "/x/web-interface/coin/add", post={"aid": 1, "multiply": 1, "select_like": 0}
    )
    with pytest.raises(ValueError, match="bili_endpoint_forbidden"):
        bili_http.validate_bili_request_target(
            "/x/web-interface/coin/add", post={"aid": 1, "multiply": 3, "select_like": 0}
        )

    # Multi-origin validation
    bili_http.validate_bili_request_target("/xlive/web-ucenter/user/following", origin="live")
    bili_http.validate_bili_request_target("/svr_sync/v1/svr_sync/fetch_session_msgs", origin="vc")
    bili_http.validate_bili_request_target(
        "/web_im/v1/web_im/send_msg", post={"msg[receiver_id]": "1"}, origin="vc"
    )
    with pytest.raises(ValueError, match="bili_endpoint_forbidden"):
        bili_http.validate_bili_request_target("/x/web-interface/nav", origin="vc")
    with pytest.raises(ValueError, match="bili_public_read_only"):
        bili_http.validate_bili_request_target(
            "/xlive/web-ucenter/user/following", origin="live", public=True
        )


def test_bili_policy_defaults_off_validators_and_pick_extension() -> None:
    default = BiliPolicy()
    # Tier 1 perception ON by default; ALL Tier 2/3 writes OFF by default!
    assert default.enable_danmaku is True
    assert default.enable_sub_replies is True
    assert default.allow_search is True
    assert default.enable_rich_dynamics is True

    assert default.enabled is False
    assert default.allow_like is False
    assert default.allow_favorite is False
    assert default.allow_coin is False
    assert default.allow_follow is False
    assert default.enable_owner_dm_watch is False
    assert default.allow_owner_dm_reply is False
    assert default.enable_inbox_digest is False
    assert default.allow_dynamic_draft is False

    # Owner DM watch / reply dependency validators
    with pytest.raises(ValidationError):
        BiliPolicy(enable_owner_dm_watch=True)
    with pytest.raises(ValidationError):
        BiliPolicy(allow_owner_dm_reply=True, owner_bili_uid="12345")
    with pytest.raises(ValidationError):
        BiliPolicy(enable_owner_dm_watch=True, owner_bili_uid="0abc")

    valid_dm = BiliPolicy(
        owner_bili_uid="54321",
        enable_owner_dm_watch=True,
        allow_owner_dm_reply=True,
    )
    assert valid_dm.owner_bili_uid == "54321"

    # Bounds
    for bad in (
        {"daily_coin_limit": 3},
        {"coin_multiply": 3},
        {"min_coin_balance_reserve": 501},
        {"daily_follow_limit": 2},
        {"max_auto_follow_total": 51},
        {"daily_draft_limit": 6},
    ):
        with pytest.raises(ValidationError):
            BiliPolicy(**bad)

    p = Pick(bvid=BV1, coin=True, follow_up=True)
    assert p.coin is True and p.follow_up is True


# ---------------------------------------------------------------------------
# 2. Pure-Python Protobuf Danmaku Parser & Formatter
# ---------------------------------------------------------------------------


def test_danmaku_protobuf_decoder_summarizer_and_malformed_safety() -> None:
    raw = _encode_seg(
        [
            _encode_elem(progress_ms=5_000, content="来了来了", weight=6, extra_unknown=True),
            _encode_elem(progress_ms=32_000, content="前方高能", weight=9),
            _encode_elem(progress_ms=33_000, content="前方高能", weight=8),
            _encode_elem(progress_ms=34_000, content="前方高能", weight=10),
            _encode_elem(progress_ms=35_000, content="卧槽牛逼", weight=7),
            _encode_elem(progress_ms=36_000, mode=7, content='{"mode7":"skip"}', weight=10),
            _encode_elem(progress_ms=37_000, mode=8, content="script()", weight=10),
        ]
    )
    elems = bili_danmaku.parse_dm_seg_mobile_reply(raw)
    assert len(elems) == 5
    assert all("mode7" not in e["content"] and "script" not in e["content"] for e in elems)

    summary = bili_danmaku.summarize_danmaku(elems, duration=120.0, max_items=10)
    assert summary["total_sampled"] == 5
    assert summary["density_peaks"]
    assert any("前方高能 (x3)" in line for line in summary["top_danmaku"])
    assert len(json.dumps(summary, ensure_ascii=False).encode("utf-8")) < 8192

    rendered = bili_danmaku.format_danmaku_highlights(summary)
    assert "采样弹幕 5 条" in rendered
    assert "前方高能" in rendered

    # Malformed / JSON / empty / huge inputs return empty cleanly
    assert bili_danmaku.parse_dm_seg_mobile_reply(b"") == []
    assert bili_danmaku.parse_dm_seg_mobile_reply(b'{"code": 0, "data": {}}') == []
    assert (
        bili_danmaku.parse_dm_seg_mobile_reply(b"\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff")
        == []
    )
    assert bili_danmaku.normalize_danmaku_highlights({"total_sampled": 0}) is None


# ---------------------------------------------------------------------------
# 3. Pure Rich Parsers (Search, Trending, Dynamics, Browse, Owner DM, Inbox)
# ---------------------------------------------------------------------------


def test_rich_parsers_search_trending_dynamics_owner_dm_and_inbox() -> None:
    # Search: video + bili_user stripping <em>
    v_search = bili_http.parse_search_results(
        {
            "result": [
                {
                    "bvid": BV1,
                    "title": '深入 <em class="keyword">Rust</em> 异步',
                    "author": "技术UP",
                    "mid": 888,
                    "description": "讲解 <em>tokio</em> 原理",
                    "duration": "12:34",
                    "play": 50000,
                    "pic": "//i0.hdslb.com/bfs/archive/s.jpg",
                }
            ]
        },
        search_type="video",
    )
    assert v_search[0]["title"] == "深入 Rust 异步"
    assert v_search[0]["description"] == "讲解 tokio 原理"
    assert v_search[0]["cover_url"] == "https://i0.hdslb.com/bfs/archive/s.jpg"

    u_search = bili_http.parse_search_results(
        {
            "result": [
                {
                    "mid": 7777,
                    "uname": '<em class="keyword">硬核</em>老师',
                    "usign": "写代码的",
                    "fans": 12000,
                    "videos": 45,
                    "level": 6,
                }
            ]
        },
        search_type="bili_user",
    )
    assert u_search[0]["mid"] == "7777" and u_search[0]["uname"] == "硬核老师"

    # Rich dynamics: AV, DRAW, WORD, FORWARD
    rich = bili_http.parse_rich_dynamics(
        {
            "items": [
                {
                    "id_str": "1",
                    "type": "DYNAMIC_TYPE_AV",
                    "modules": {
                        "module_author": {"mid": 11, "name": "UP_A", "pub_ts": 100},
                        "module_dynamic": {
                            "major": {
                                "archive": {
                                    "bvid": BV1,
                                    "title": "新视频",
                                    "cover": "http://i0.hdslb.com/bfs/archive/a.jpg",
                                }
                            }
                        },
                    },
                },
                {
                    "id_str": "2",
                    "type": "DYNAMIC_TYPE_DRAW",
                    "modules": {
                        "module_author": {"mid": 22, "name": "UP_B", "pub_ts": 200},
                        "module_dynamic": {
                            "desc": {"text": "今日猫猫图文"},
                            "major": {
                                "draw": {
                                    "items": [
                                        {"src": "//i0.hdslb.com/bfs/new_dyn/cat1.jpg"},
                                        {"src": "https://evil.invalid/bfs/bad.jpg"},
                                    ]
                                }
                            },
                        },
                    },
                },
                {
                    "id_str": "3",
                    "type": "DYNAMIC_TYPE_WORD",
                    "modules": {
                        "module_author": {"mid": 33, "name": "UP_C", "pub_ts": 300},
                        "module_dynamic": {"desc": {"text": "纯文字动态吐槽"}},
                    },
                },
                {
                    "id_str": "4",
                    "type": "DYNAMIC_TYPE_FORWARD",
                    "modules": {
                        "module_author": {"mid": 44, "name": "UP_D", "pub_ts": 400},
                        "module_dynamic": {"desc": {"text": "转发学习一下"}},
                    },
                    "orig": {
                        "id_str": "1",
                        "type": "DYNAMIC_TYPE_WORD",
                        "modules": {
                            "module_author": {"mid": 33, "name": "UP_C", "pub_ts": 300},
                            "module_dynamic": {"desc": {"text": "原动态正文"}},
                        },
                    },
                },
            ]
        }
    )
    assert [r["type"] for r in rich] == ["av", "draw", "word", "forward"]
    assert rich[1]["draw_urls"] == ["https://i0.hdslb.com/bfs/new_dyn/cat1.jpg"]
    assert rich[3]["orig"]["text"] == "原动态正文"

    # Owner DM strict sender_uid filter
    max_seq, dm_items = bili_http.parse_owner_dm_messages(
        {
            "messages": [
                {
                    "msg_seqno": 10,
                    "sender_uid": 99999,  # STRANGER -> MUST BE IGNORED
                    "msg_type": 1,
                    "content": json.dumps({"content": f"https://www.bilibili.com/video/{BV3}"}),
                },
                {
                    "msg_seqno": 11,
                    "sender_uid": 54321,  # OWNER text URL with ?p=2
                    "msg_type": 1,
                    "content": json.dumps(
                        {"content": f"看这个 https://www.bilibili.com/video/{BV1}?p=2"}
                    ),
                },
                {
                    "msg_seqno": 12,
                    "sender_uid": 54321,  # OWNER video card (msg_type=7)
                    "msg_type": 7,
                    "content": json.dumps({"bvid": BV2, "title": "卡片分享视频"}),
                },
                {
                    "msg_seqno": 13,
                    "sender_uid": 54321,  # OWNER short link
                    "msg_type": 1,
                    "content": json.dumps({"content": "https://b23.tv/Share99"}),
                },
            ]
        },
        owner_bili_uid="54321",
        min_seqno=5,
    )
    assert max_seq == 13
    assert len(dm_items) == 3
    assert dm_items[0]["bvid"] == BV1 and dm_items[0]["page"] == 2
    assert dm_items[1]["bvid"] == BV2 and dm_items[1]["title"] == "卡片分享视频"
    assert dm_items[2]["bvid"] is None and dm_items[2]["short_url"] == "https://b23.tv/Share99"

    # Inbox notifications cursor filter
    max_ts, replies = bili_http.parse_inbox_notifications(
        "reply",
        {
            "items": [
                {
                    "id": 1,
                    "reply_time": 1000,
                    "user": {"nickname": "旧用户"},
                    "item": {"source_content": "旧回复"},
                },
                {
                    "id": 2,
                    "reply_time": 2000,
                    "user": {"nickname": "新用户"},
                    "item": {
                        "title": "标题",
                        "source_content": "新回复内容",
                        "uri": f"https://www.bilibili.com/video/{BV1}",
                    },
                },
            ]
        },
        since_ts=1500.0,
    )
    assert max_ts == 2000.0 and len(replies) == 1 and replies[0]["bvid"] == BV1


# ---------------------------------------------------------------------------
# 4. Remote Plugin: Coin Reserve, Follow/Unfollow KV, Owner DM Poll, Drafts & RPCs
# ---------------------------------------------------------------------------


_BUS_STATE_KEY_RE = re.compile(r"^[a-zA-Z0-9_.-]{1,64}\Z")


class _ExtendedFakePluginClient(_FakePluginClient):
    def __init__(self, initial_kv: dict[str, Any] | None = None) -> None:
        super().__init__(initial_kv)
        self.draft_frames: list[dict[str, Any]] = []
        self.owner_dm_frames: list[dict[str, Any]] = []
        self.state_keys_accessed: list[str] = []

    def _validate_state_key(self, key: str) -> None:
        self.state_keys_accessed.append(key)
        if not isinstance(key, str) or not _BUS_STATE_KEY_RE.fullmatch(key):
            raise PluginRpcError("invalid_state_key")

    async def state_get(self, key: str) -> Any:
        self._validate_state_key(key)
        return await super().state_get(key)

    async def state_set(self, key: str, value: Any) -> None:
        self._validate_state_key(key)
        await super().state_set(key, value)

    async def state_delete(self, key: str) -> None:
        self._validate_state_key(key)
        await super().state_delete(key)

    async def bili_draft_create(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.draft_frames.append(dict(payload))
        return {"draft": {"id": f"draft-{len(self.draft_frames)}", "status": "pending_approval"}}

    async def bili_owner_dm_video(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.owner_dm_frames.append(dict(payload))
        return {"accepted": True, "bvid": payload["bvid"], "page": payload.get("page", 1)}


async def test_patrol_coin_reserve_and_controlled_follow_unfollow() -> None:
    now_box = [1_700_000_000.0]
    http_calls: list[httpx.Request] = []
    responses = _make_bili_http_responses()
    responses["/x/web-interface/nav"] = {**NAV_DATA, "money": 15}
    responses["/x/web-interface/coin/add"] = {"like": False}
    responses["/x/relation"] = {"attribute": 0}
    responses["/x/relation/modify"] = {}
    responses["/x/web-interface/view"] = {
        **responses["/x/web-interface/view"],
        "owner": {"mid": 555666, "name": "宝藏UP"},
    }
    http = _make_mock_http(responses, http_calls)
    fake_client = _ExtendedFakePluginClient(
        {
            "credentials": {
                "creds": {
                    "sessdata": "s-cookie",
                    "bili_jct": "j" * 32,
                    "buvid3": "b3",
                    "buvid4": "b4",
                },
                "source": "sqlite",
            }
        }
    )
    fake_client.selection_response = json.dumps(
        {"selected": [{"bvid": BV1, "like": True, "coin": True, "follow_up": True}]}
    )

    try:
        engine = BiliPatrolEngine(
            fake_client, http, clock=lambda: now_box[0], sleep=lambda _: asyncio.sleep(0)
        )
        await engine.initialize()
        await engine.set_policy(
            BiliPolicy(
                enabled=True,
                allow_like=True,
                allow_coin=True,
                coin_multiply=2,
                min_coin_balance_reserve=10,
                allow_follow=True,
                max_auto_follow_total=20,
            )
        )
        res = await engine.run_once(slot="coin-follow-1")
        assert res == {"status": "done", "learned": 1, "reason": None}

        # Verify POSTs: like, coin/add (multiply=2), relation/modify (act=1)
        posts = [(r.url.path, r.content.decode()) for r in http_calls if r.method == "POST"]
        assert [p[0] for p in posts] == [
            "/x/web-interface/archive/like",
            "/x/web-interface/coin/add",
            "/x/relation/modify",
        ]
        assert "multiply=2" in posts[1][1] and "select_like=0" in posts[1][1]
        assert "fid=555666" in posts[2][1] and "act=1" in posts[2][1]

        # Coin balance decremented (15 - 2 = 13) and follow saved in KV without invalid state keys
        assert all(_BUS_STATE_KEY_RE.fullmatch(k) for k in fake_client.state_keys_accessed)
        assert not any("up:" in k for k in fake_client.state_keys_accessed)
        st = await engine.status()
        assert st["coin_balance"] == 13
        assert st["auto_followed_count"] == 1
        follows = await engine.list_follows()
        assert follows["total"] == 1 and follows["items"][0]["mid"] == "555666"

        # Unfollow sends act=2 and marks status=unfollowed
        unf = await engine.unfollow_up("555666")
        assert unf == {"ok": True, "mid": "555666", "status": "unfollowed"}
        assert (await engine.list_follows())["total"] == 0
        assert "act=2" in http_calls[-1].content.decode()

        # Coin balance below reserve blocks coin cleanly
        responses["/x/web-interface/nav"] = {**NAV_DATA, "money": 11}  # < 10 + 2
        responses["/x/web-interface/view"] = {
            **responses["/x/web-interface/view"],
            "bvid": BV2,
            "aid": 101,
            "cid": 201,
        }
        fake_client.selection_response = json.dumps({"selected": [{"bvid": BV2, "coin": True}]})
        http_calls.clear()
        res2 = await engine.run_once(slot="coin-reserve-block")
        assert res2["status"] == "done"
        assert not any(r.url.path == "/x/web-interface/coin/add" for r in http_calls)
    finally:
        await http.aclose()


async def test_owner_dm_poll_strict_filter_cap3_and_inbox_digest() -> None:
    now_box = [1_700_000_000.0]
    http_calls: list[httpx.Request] = []
    responses = _make_bili_http_responses()
    responses["/svr_sync/v1/svr_sync/fetch_session_msgs"] = {
        "messages": [
            {
                "msg_seqno": 101,
                "sender_uid": 999999,  # STRANGER -> IGNORED
                "msg_type": 1,
                "content": json.dumps({"content": f"https://www.bilibili.com/video/{BV3}"}),
            },
            {
                "msg_seqno": 102,
                "sender_uid": 54321,
                "msg_type": 1,
                "content": json.dumps({"content": f"https://www.bilibili.com/video/{BV1}?p=3"}),
            },
            {
                "msg_seqno": 103,
                "sender_uid": 54321,
                "msg_type": 7,
                "content": json.dumps({"bvid": BV2, "title": "分享视频2"}),
            },
            {
                "msg_seqno": 104,
                "sender_uid": 54321,
                "msg_type": 1,
                "content": json.dumps({"content": "https://b23.tv/Short1"}),
            },
            {
                "msg_seqno": 105,
                "sender_uid": 54321,
                "msg_type": 1,
                "content": json.dumps({"content": f"https://www.bilibili.com/video/{BV3}"}),
            },
        ]
    }
    responses["/x/msgfeed/reply"] = {
        "items": [
            {
                "id": 1,
                "reply_time": 1700000010,
                "user": {"nickname": "路人A"},
                "item": {"source_content": "好可爱的猫猫"},
            }
        ]
    }
    responses["/x/msgfeed/at"] = {"items": []}
    responses["/x/msgfeed/like"] = {
        "latest": {
            "items": [
                {
                    "id": 2,
                    "like_time": 1700000020,
                    "users": [{"nickname": "路人B"}],
                    "item": {"title": "动态1"},
                    "counts": 3,
                }
            ]
        }
    }
    http = _make_mock_http(responses, http_calls)
    fake_client = _ExtendedFakePluginClient(
        {
            "credentials": {
                "creds": {
                    "sessdata": "s-cookie",
                    "bili_jct": "j" * 32,
                    "buvid3": "b3",
                    "buvid4": "b4",
                },
                "source": "sqlite",
            }
        }
    )
    pub = BiliPublicClient(
        fake_client,
        http,
        clock=lambda: now_box[0],
        sleep=lambda _: asyncio.sleep(0),
        env_defaults={"bilibili_min_interval_seconds": 0.0},
    )
    try:
        engine = BiliPatrolEngine(
            fake_client,
            http,
            clock=lambda: now_box[0],
            sleep=lambda _: asyncio.sleep(0),
            public_client=pub,
        )
        await engine.initialize()
        await engine.set_policy(
            BiliPolicy(
                owner_bili_uid="54321",
                enable_owner_dm_watch=True,
                enable_inbox_digest=True,
            )
        )

        # First poll: emits max 3 videos (102, 103, 104), leaves 105 for next poll!
        res1 = await engine.poll_inbox()
        assert res1["ok"] is True
        assert res1["owner_dm_videos"] == 3
        assert res1["inbox_counts"] == {"reply": 1, "at": 0, "like": 1}
        assert len(fake_client.owner_dm_frames) == 3
        assert fake_client.owner_dm_frames[0]["bvid"] == BV1
        assert fake_client.owner_dm_frames[0]["page"] == 3
        assert fake_client.owner_dm_frames[1]["bvid"] == BV2
        assert fake_client.owner_dm_frames[2]["bvid"] == BV1  # resolved from b23.tv
        assert engine.dm_cursor["last_seqno"] == 104

        # Verify vc origin & talker_id=54321, and NEVER get_sessions
        vc_calls = [r for r in http_calls if r.url.host == "api.vc.bilibili.com"]
        assert len(vc_calls) == 1
        assert vc_calls[0].url.params["talker_id"] == "54321"
        assert vc_calls[0].headers["referer"] == "https://message.bilibili.com/"
        assert not any("get_sessions" in r.url.path for r in http_calls)

        # Second poll picks up item 105 and zero duplicate inbox items
        res2 = await engine.poll_inbox()
        assert res2["owner_dm_videos"] == 1
        assert fake_client.owner_dm_frames[3]["bvid"] == BV3
        assert engine.dm_cursor["last_seqno"] == 105
        assert res2["inbox_counts"] == {"reply": 0, "at": 0, "like": 0}
    finally:
        await http.aclose()


async def test_plugin_main_full_suite_rpcs_actions_and_hello_schema() -> None:
    now_box = [1_700_000_000.0]
    http_calls: list[httpx.Request] = []
    responses = _make_bili_http_responses()
    responses["/x/web-interface/nav"] = {**NAV_DATA, "money": 42}
    responses["/x/web-interface/wbi/search/type"] = {
        "result": [{"bvid": BV1, "title": "<em>猫猫</em>视频", "author": "UP", "mid": 10}]
    }
    responses["/x/web-interface/popular"] = {
        "list": [
            {"bvid": BV2, "title": "热门1", "owner": {"mid": 11, "name": "UP2"}, "tname": "科技"}
        ]
    }
    responses["/x/web-interface/ranking/v2"] = {
        "list": [
            {"bvid": BV3, "title": "科技榜1", "owner": {"mid": 12, "name": "UP3"}, "tname": "科技"}
        ]
    }
    responses["/x/v2/history/toview"] = {
        "list": [{"bvid": BV1, "title": "稍后再看1", "owner": {"mid": 10, "name": "UP"}}]
    }
    responses["/x/relation/modify"] = {}
    http = _make_mock_http(responses, http_calls)

    sockets: list[_FakeSocket] = []
    sock_ready = asyncio.Event()

    def connect_factory(_url: str, _headers: dict[str, str]) -> _FakeSocket:
        sock = _FakeSocket()
        sockets.append(sock)
        sock_ready.set()
        return sock

    cfg = PluginRuntimeConfig(
        ws_url="ws://127.0.0.1:12141/ws/plugin",
        plugin_id="bilibili_surf",
        token="test-token-123456",
        display_name="B 站巡逻",
        scopes=BILIBILI_SCOPES,
        admin_panel="bili",
        attention_level="MEDIUM",
        capabilities=BILIBILI_CAPABILITIES,
        reconnect_min=0.01,
        reconnect_max=0.04,
    )
    plugin = build_bilibili_plugin(
        cfg,
        http_client=http,
        connect_factory=connect_factory,
        clock=lambda: now_box[0],
        public_clock=lambda: now_box[0],
        sleep=lambda _: asyncio.sleep(0),
    )

    # Verify plugin.hello compiles cleanly against kernel PluginBus protocol schema!
    hello = plugin.client.hello_payload()
    parsed_hello = _PluginHelloFrame.model_validate(hello)
    for decl in parsed_hello.actions:
        _build_action_args_model(decl.name, decl.arguments)

    kv: dict[str, Any] = {
        "credentials": {
            "creds": {
                "sessdata": "s-cookie",
                "bili_jct": "j" * 32,
                "buvid3": "b3",
                "buvid4": "b4",
            },
            "source": "sqlite",
        }
    }
    draft_frames: list[dict[str, Any]] = []

    async def kernel_side(sock: _FakeSocket) -> None:
        seen_ids: set[str] = set()
        while True:
            await asyncio.sleep(0.005)
            for frame in list(sock.sent):
                fid = frame.get("id")
                ftype = frame.get("type")
                if not fid or fid in seen_ids or ftype in {"rpc.result", "plugin.hello"}:
                    continue
                seen_ids.add(fid)
                if ftype == "state.get":
                    k = frame["key"]
                    await sock.push(
                        {
                            "type": "kernel.result",
                            "id": fid,
                            "ok": True,
                            "result": {"found": k in kv, "value": kv.get(k)},
                        }
                    )
                elif ftype == "state.set":
                    kv[frame["key"]] = frame["value"]
                    await sock.push(
                        {"type": "kernel.result", "id": fid, "ok": True, "result": {"saved": True}}
                    )
                elif ftype == "bili.draft_create":
                    draft_frames.append(dict(frame))
                    await sock.push(
                        {
                            "type": "kernel.result",
                            "id": fid,
                            "ok": True,
                            "result": {"draft": {"id": "d-1", "status": "pending_approval"}},
                        }
                    )

    async def rpc(sock: _FakeSocket, rid: str, method: str, params: dict[str, Any] | None = None):
        await sock.push(
            {"type": "rpc.request", "id": rid, "method": method, "params": params or {}}
        )
        return await sock.wait_sent(lambda f: f.get("type") == "rpc.result" and f.get("id") == rid)

    await plugin.client.start()
    try:
        await asyncio.wait_for(sock_ready.wait(), timeout=2.0)
        sock = sockets[0]
        await sock.wait_sent(lambda f: f.get("type") == "plugin.hello")
        responder = asyncio.create_task(kernel_side(sock))
        try:
            await sock.push(
                {
                    "type": "plugin.welcome",
                    "plugin_id": "bilibili_surf",
                    "scopes": list(BILIBILI_SCOPES),
                    "enabled": True,
                }
            )
            assert await plugin.client.wait_connected(timeout=2.0)
            await sock.wait_sent(lambda f: f.get("type") == "plugin.status")

            r_search = await rpc(sock, "s1", "bili.search", {"keyword": "猫猫"})
            assert r_search["ok"] and r_search["result"]["items"][0]["title"] == "猫猫视频"

            r_pop = await rpc(sock, "t1", "bili.trending", {})
            assert r_pop["ok"] and r_pop["result"]["items"][0]["bvid"] == BV2

            r_rank = await rpc(sock, "t2", "bili.trending", {"rid": "科技"})
            assert r_rank["ok"] and r_rank["result"]["rid"] == 188
            assert r_rank["result"]["items"][0]["bvid"] == BV3

            r_browse = await rpc(sock, "b1", "bili.browse", {"kind": "toview"})
            assert r_browse["ok"] and r_browse["result"]["items"][0]["bvid"] == BV1

            r_fl = await rpc(sock, "f1", "bili.follows.list")
            assert r_fl["ok"] and r_fl["result"]["total"] == 0

            r_unf = await rpc(sock, "f2", "bili.follows.unfollow", {"mid": "12345"})
            assert r_unf["ok"] and r_unf["result"] == {
                "ok": True,
                "mid": "12345",
                "status": "unfollowed",
            }

            r_poll = await rpc(sock, "p1", "bili.inbox.poll")
            assert r_poll["ok"] and r_poll["result"]["owner_dm_videos"] == 0

            # Draft action gated OFF by default -> gated_skip
            r_draft_off = await rpc(
                sock,
                "d1",
                "action.run",
                {"action": "bili.draft_dynamic", "arguments": {"text": "今日份冲浪感想"}},
            )
            assert r_draft_off["ok"] and r_draft_off["result"]["status"] == "gated_skip"
            assert r_draft_off["result"]["reason"] == "bili_dynamic_draft_disabled"

            # Enable allow_dynamic_draft -> emits bili.draft_create kernel frame, NEVER publishes!
            r_pol = await rpc(
                sock,
                "pol1",
                "bili.account.set_policy",
                {"allow_dynamic_draft": True, "daily_draft_limit": 1},
            )
            assert r_pol["ok"]
            r_draft_on = await rpc(
                sock,
                "d2",
                "action.run",
                {
                    "action": "bili.draft_dynamic",
                    "arguments": {"text": "今日份冲浪感想", "source_ref": BV1},
                },
            )
            assert r_draft_on["ok"] and r_draft_on["result"]["status"] == "done"
            assert len(draft_frames) == 1
            assert draft_frames[0]["text"] == "今日份冲浪感想"
            assert draft_frames[0]["source"] == "patrol"
            assert draft_frames[0]["source_ref"] == BV1
            assert not any("dynamic/feed/create" in r.url.path for r in http_calls)

            # Second draft hits daily_draft_limit=1
            r_draft_cap = await rpc(
                sock,
                "d3",
                "action.run",
                {"action": "bili.draft_dynamic", "arguments": {"text": "第二条草稿"}},
            )
            assert r_draft_cap["ok"] and r_draft_cap["result"]["status"] == "gated_skip"
            assert r_draft_cap["result"]["reason"] == "bili_daily_draft_limit_reached"

            # Status includes coin_balance, auto_followed_count, owner_dm_cursor
            r_st = await rpc(sock, "st1", "bili.account.status")
            assert r_st["ok"] and r_st["result"]["coin_balance"] == 42
            assert r_st["result"]["auto_followed_count"] == 0
            assert r_st["result"]["owner_dm_cursor"] == 0
        finally:
            responder.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await responder
    finally:
        await plugin.close()
        await http.aclose()


# ---------------------------------------------------------------------------
# 5. Built-in Submodule Fallback Parity (BiliWatcher + BilibiliSurfModule)
# ---------------------------------------------------------------------------


async def test_builtin_watcher_and_surf_module_full_suite_parity(watcher) -> None:
    watcher.responses["/x/web-interface/nav"] = {**NAV, "money": 25}
    watcher.responses["/x/web-interface/wbi/search/type"] = {
        "result": [{"bvid": BV, "title": "<em>量子</em>力学", "author": "科学UP", "mid": 77}]
    }
    watcher.responses["/x/web-interface/popular"] = {
        "list": [
            {
                "bvid": BV,
                "title": "热门科学",
                "owner": {"mid": 77, "name": "科学UP"},
                "tname": "知识",
            }
        ]
    }
    watcher.responses["/x/relation/modify"] = {}

    await watcher.nav()
    st = await watcher.status()
    assert st["coin_balance"] == 25
    assert st["auto_followed_count"] == 0

    mod = BilibiliSurfModule(watcher.s, watcher=watcher)
    action_names = [a.name for a in mod.actions()]
    assert action_names == [
        "bili.patrol",
        "bili.search",
        "bili.trending",
        "bili.browse",
        "bili.draft_dynamic",
    ]
    assert mod.draft_unavailable() == "bili_dynamic_draft_disabled"
    # Autonomous planner actions stay gated when BiliPolicy.enabled is False,
    # while direct watcher.search()/trending() (used by slash commands) remain callable.
    assert mod.patrol_unavailable() == "bili_patrol_disabled"
    assert mod.read_unavailable() == "bili_patrol_disabled"
    assert mod.search_unavailable() == "bili_patrol_disabled"
    assert mod.browse_unavailable() == "bili_patrol_disabled"
    await watcher.set_policy(BiliPolicy(enabled=True))
    assert mod.read_unavailable() is None
    assert mod.search_unavailable() is None
    assert mod.browse_unavailable() is None
    await watcher.set_policy(BiliPolicy(enabled=False))

    s_res = await watcher.search("量子")
    assert s_res["items"][0]["title"] == "量子力学"

    t_res = await watcher.trending()
    assert t_res["items"][0]["bvid"] == BV

    # Built-in follow record + unfollow parity
    await watcher._record_auto_follow(mid="77", uname="科学UP", reason="好内容", source_bvid=BV)
    fl = await watcher.list_follows()
    assert fl["total"] == 1 and fl["items"][0]["mid"] == "77"
    unf = await watcher.unfollow_up("77")
    assert unf == {"ok": True, "mid": "77", "status": "unfollowed"}
    assert (await watcher.list_follows())["total"] == 0

    # Built-in search disabled guard
    await watcher.set_policy(BiliPolicy(allow_search=False))
    with pytest.raises(Rejected, match="bili_search_disabled"):
        await watcher.search("量子")


async def test_builtin_watcher_draft_dynamic_forwards_patrol_lane_and_daily_limit(
    watcher,
) -> None:
    captured_calls: list[dict[str, Any]] = []

    class _SpyDrafts:
        async def create_draft(self, **kwargs: Any) -> dict[str, Any]:
            captured_calls.append(kwargs)
            return {"id": "spy-draft-1", "status": "pending_approval", "source": kwargs["source"]}

    watcher.svc.bili_drafts = _SpyDrafts()
    await watcher.set_policy(BiliPolicy(allow_dynamic_draft=True, daily_draft_limit=2))

    # Patrol draft forwards PATROL_LANE, daily_draft_limit, and exclude_sources
    out = await watcher.draft_dynamic(
        text="今天看到了超有趣的科普视频",
        source="patrol",
        topic_hint="科普",
        source_ref=BV,
    )
    assert out["draft"]["id"] == "spy-draft-1"
    assert len(captured_calls) == 1
    assert captured_calls[0]["budget_lane"] == PATROL_LANE
    assert captured_calls[0]["daily_limit"] == 2
    assert captured_calls[0]["daily_limit_exclude_sources"] == ("admin", "owner_chat")
    assert captured_calls[0]["source"] == "patrol"

    # Spoofed privileged sources ("admin" / "owner_chat" / "owner_private") are downgraded to plugin
    for spoofed in ("admin", "owner_chat", "owner_private"):
        await watcher.draft_dynamic(text="试探来源", source=spoofed)
        assert captured_calls[-1]["source"] == "plugin"

    # End-to-end daily_draft_limit enforcement with real BiliDraftStore
    real_drafts = BiliDraftStore(watcher.svc, clock=watcher.clock)
    await real_drafts.initialize()
    watcher.svc.bili_drafts = real_drafts
    await watcher.set_policy(BiliPolicy(allow_dynamic_draft=True, daily_draft_limit=1))

    # Admin draft does NOT consume patrol daily limit
    await real_drafts.create_draft(text="管理员草稿", source="admin")
    created = await watcher.draft_dynamic(text="巡逻草稿一条", source="patrol", source_ref=BV)
    assert created["draft"]["status"] == "pending_approval"
    with pytest.raises(Rejected, match="bili_draft_daily_limit"):
        await watcher.draft_dynamic(text="第二条超限草稿", source="patrol")


@pytest.mark.sqlite_durable
async def test_builtin_followed_ups_auto_migration_encryption_and_backup_restore(
    settings, store, tmp_path: Path
) -> None:
    # 1. Existing DB starts WITHOUT bili_followed_ups table
    before = await store.one(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='bili_followed_ups'"
    )
    assert before is None

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"code": 0, "data": {}})

    svc = SimpleNamespace(
        s=settings,
        store=store,
        secrets=[],
        ai=None,
        diary=None,
        proactive=SimpleNamespace(alert=lambda *a, **kw: None, target=lambda: None),
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        bw = BiliWatcher(svc, http, sleep=lambda _: asyncio.sleep(0))
        await bw.initialize()

        # 2. Auto-migration created bili_followed_ups
        after = await store.one(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='bili_followed_ups'"
        )
        assert after is not None

        # 3. Record auto-follow and confirm payload is encrypted at rest
        await bw._record_auto_follow(
            mid="888777",
            uname="秘密科普UP",
            reason="硬核物理讲解超赞",
            source_bvid=BV,
        )
        raw_row = await store.one(
            "SELECT mid, status, payload FROM bili_followed_ups WHERE mid=?", ("888777",)
        )
        assert raw_row is not None
        assert raw_row[0] == "888777" and raw_row[1] == "active"
        assert isinstance(raw_row[2], (bytes, bytearray))
        assert "秘密科普UP".encode() not in bytes(raw_row[2])
        assert "硬核物理讲解超赞".encode() not in bytes(raw_row[2])
        assert (await bw.list_follows())["total"] == 1

    # 4. Run DatabaseBackup.snapshot_once(..., upload_drive=False) and verify backup archive
    backup = DatabaseBackup(settings, store)
    snap = await backup.snapshot_once(now=1_800_000_000.0, upload_drive=False)
    enc_path = Path(snap["path"])
    key = settings.encryption_key.get_secret_value()
    verified = await asyncio.to_thread(verify_encrypted_backup, enc_path, key)
    assert verified["ok"] is True

    # 5. Decrypt, decompress, restore DB, and verify bili_followed_ups rows round-trip intact
    restored_dir = tmp_path / "restored_data"

    def _restore_and_inspect() -> None:
        restored_dir.mkdir(parents=True, exist_ok=True)
        restored_db = restored_dir / "hakimi.sqlite3"
        sqlite_bytes = gzip.decompress(decrypt_backup_bytes(enc_path.read_bytes(), key))
        restored_db.write_bytes(sqlite_bytes)
        conn = sqlite3.connect(restored_db)
        try:
            assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
            raw_restored = conn.execute(
                "SELECT mid, status, payload FROM bili_followed_ups WHERE mid='888777'"
            ).fetchone()
            assert raw_restored is not None
            assert "秘密科普UP".encode() not in bytes(raw_restored[2])
        finally:
            conn.close()

    await asyncio.to_thread(_restore_and_inspect)

    restored_settings = settings.model_copy(update={"data_dir": restored_dir})
    restored_store = Store(restored_settings)
    await restored_store.open()
    try:
        restored_svc = SimpleNamespace(
            s=restored_settings,
            store=restored_store,
            secrets=[],
            ai=None,
            diary=None,
            proactive=SimpleNamespace(alert=lambda *a, **kw: None, target=lambda: None),
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http2:
            bw2 = BiliWatcher(restored_svc, http2, sleep=lambda _: asyncio.sleep(0))
            await bw2.initialize()
            follows = await bw2.list_follows()
            assert follows["total"] == 1
            assert len(follows["items"]) == 1
            rec = follows["items"][0]
            assert rec["mid"] == "888777"
            assert rec["uname"] == "秘密科普UP"
            assert rec["reason"] == "硬核物理讲解超赞"
            assert rec["source_bvid"] == BV
            assert rec["status"] == "active"
            st2 = await bw2.status()
            assert st2["auto_followed_count"] == 1
    finally:
        await restored_store.close()
