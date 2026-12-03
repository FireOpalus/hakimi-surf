"""Tests for Bilibili chat commands (/b站搜索, /b站热门, /动态草稿) and page forwarding."""

from __future__ import annotations

import time
from typing import Any

import pytest

from hakimi.models import Message, Video
from hakimi.security import Rejected
from hakimi.service import Service
from tests.fakes import FakeBili, FakeGateway, FakeSender

BV_SAMPLE = "BV1xx411c7mD"


def _msg(
    text: str,
    *,
    kind: str = "private",
    user_id: str = "20000",
    conv_id: str | None = None,
    addressed: bool = True,
) -> Message:
    return Message(
        platform="onebot",
        bot_id="10000",
        kind=kind,
        conversation_id=conv_id or (user_id if kind == "private" else "40000"),
        user_id=user_id,
        event_id=f"ev-{time.time_ns()}",
        text=text,
        created_at=time.time(),
        addressed=addressed,
    )


class _StubNodeTransport:
    def __init__(self, *, online: bool = True) -> None:
        self.online = online
        self.capabilities = ["bili.upload_bfs", "bili.dynamic_create"]
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def connected(self) -> bool:
        return self.online

    async def call(
        self,
        action: str,
        params: dict[str, Any],
        *,
        timeout: float | None = None,  # noqa: ASYNC109
    ):
        self.calls.append((action, params))
        if action == "bili.dynamic_create":
            return {"dyn_id_str": "777666555444"}
        raise Rejected("node_action_forbidden")


def _build_service(settings, store, *, gateway=None, node_transport=None):
    gw = gateway or FakeGateway()
    nt = node_transport or _StubNodeTransport()
    svc = Service(
        settings,
        store,
        gw,
        FakeBili(
            [
                Video(
                    bvid=BV_SAMPLE,
                    mid="12345",
                    title="多P教程",
                    description="测试简介",
                    author="UP",
                    published_at=1,
                )
            ]
        ),
        FakeSender(),
        node_transport=nt,
    )
    return svc, gw, nt


async def test_bili_search_and_trending_commands_screen_untrusted_results(settings, store):
    svc, gw, _nt = _build_service(settings, store)

    search_calls: list[dict[str, Any]] = []
    trending_calls: list[dict[str, Any]] = []

    async def _fake_search(
        keyword: str, *, search_type: str = "video", page: int = 1, limit: int = 10
    ):
        search_calls.append({"keyword": keyword, "search_type": search_type, "limit": limit})
        if search_type == "bili_user":
            return {
                "items": [{"uname": "硬核科普UP", "mid": "12345", "fans": 54000}],
                "keyword": keyword,
                "search_type": search_type,
            }
        return {
            "items": [
                {
                    "title": "量子计算入门讲解",
                    "author": "科学猫",
                    "bvid": BV_SAMPLE,
                    "views": 125000,
                    "duration": "12:34",
                },
                {
                    "title": "刚发布的零播放新视频",
                    "author": "新晋UP",
                    "bvid": "BV1ab411c7mE",
                    "views": 0,
                    "duration": "03:21",
                },
            ],
            "keyword": keyword,
            "search_type": search_type,
        }

    async def _fake_trending(*, rid: int | None = None, limit: int = 15):
        trending_calls.append({"rid": rid, "limit": limit})
        return {
            "items": [
                {"title": "今日热门第一名", "up": "大UP", "bvid": BV_SAMPLE, "views": 880000},
                {"title": "刚上榜零播放测试", "up": "小UP", "bvid": "BV1ab411c7mE", "views": 0},
            ],
            "rid": rid,
        }

    svc.bili_watcher.search = _fake_search
    svc.bili_watcher.trending = _fake_trending

    # Ordinary authorized user (30000) can invoke /b站搜索 & /bili-search
    reply = await svc.command(_msg("/b站搜索 量子计算", user_id="30000"))
    assert reply is not None
    assert "量子计算入门讲解" in reply
    assert "科学猫" in reply
    assert "播放 12.5万" in reply
    assert "播放 0" in reply
    assert BV_SAMPLE in reply
    assert search_calls[-1] == {"keyword": "量子计算", "search_type": "video", "limit": 5}
    # Must screen untrusted results under chat budget lane
    assert any(
        c[0] == "screen"
        and c[3].get("purpose") == "source"
        and c[3].get("budget_lane") == "chat"
        and "bili_search_results" in c[1]
        for c in gw.calls
    )

    # Alias /bili-search with user: searches UP
    user_reply = await svc.command(_msg("/bili-search user:科普", user_id="30000"))
    assert user_reply is not None
    assert "硬核科普UP" in user_reply
    assert search_calls[-1]["search_type"] == "bili_user"

    # Prompt injection in search results is blocked by screen()
    gw.block_purpose = "source"
    blocked_reply = await svc.command(_msg("/b站搜索 注入测试", user_id="30000"))
    assert blocked_reply == "搜索结果未通过安全筛查，暂不展示。"
    gw.block_purpose = None

    # /b站热门 (popular) & /bili-hot 科技 (rid=188)
    hot_reply = await svc.command(_msg("/b站热门", kind="group", user_id="30000"))
    assert hot_reply is not None
    assert "综合热门" in hot_reply
    assert "今日热门第一名" in hot_reply
    assert "大UP" in hot_reply
    assert "播放 88.0万" in hot_reply
    assert "小UP" in hot_reply
    assert "播放 0" in hot_reply
    assert trending_calls[-1]["rid"] is None

    tech_reply = await svc.command(_msg("/bili-hot 科技", user_id="30000"))
    assert tech_reply is not None
    assert "科技分区排行" in tech_reply
    assert trending_calls[-1]["rid"] == 188

    bad_part = await svc.command(_msg("/b站热门 不存在分区", user_id="30000"))
    assert bad_part is not None
    assert "不支持的分区" in bad_part


async def test_bili_draft_commands_strictly_owner_private_only(settings, store):
    svc, _gw, nt = _build_service(settings, store)
    svc.bili_watcher.creds = {"sessdata": "s_owner_12345678", "bili_jct": "jct_owner_987654"}

    # Non-owner private -> REJECTED
    for cmd in (
        "/动态草稿 列出",
        "/动态草稿 测试正文",
        "/动态批准 abcdef1234567890",
        "/动态驳回 abcdef1234567890",
    ):
        with pytest.raises(Rejected, match="owner_private_only"):
            await svc.command(_msg(cmd, kind="private", user_id="30000"))

    # Even verified Owner in GROUP chat -> REJECTED!
    for cmd in (
        "/动态草稿 列出",
        "/动态草稿 群里发动态",
        "/动态批准 abcdef1234567890",
        "/动态驳回 abcdef1234567890",
    ):
        with pytest.raises(Rejected, match="owner_private_only"):
            await svc.command(_msg(cmd, kind="group", user_id="20000"))

    # Verified Owner in PRIVATE chat -> full workflow
    empty_list = await svc.command(_msg("/动态草稿 列出", kind="private", user_id="20000"))
    assert empty_list is not None
    assert "当前没有待审批" in empty_list

    created_msg = await svc.command(
        _msg("/动态草稿 今天也元气满满喵~", kind="private", user_id="20000")
    )
    assert created_msg is not None
    assert "已保存 B 站动态草稿" in created_msg

    listed = await svc.command(_msg("/动态草稿", kind="private", user_id="20000"))
    assert listed is not None
    assert "今天也元气满满喵" in listed

    drafts_data = await svc.bili_drafts.list_drafts(status="pending_approval")
    draft_id = drafts_data["items"][0]["id"]

    approved_msg = await svc.command(_msg(f"/动态批准 {draft_id}", kind="private", user_id="20000"))
    assert approved_msg is not None
    assert "已发布成功" in approved_msg
    assert "777666555444" in approved_msg
    assert nt.calls[-1][0] == "bili.dynamic_create"

    # Second draft -> reject with reason
    await svc.command(_msg("/动态草稿 待驳回测试", kind="private", user_id="20000"))
    d2_id = (await svc.bili_drafts.list_drafts(status="pending_approval"))["items"][0]["id"]
    rej_msg = await svc.command(
        _msg(f"/动态驳回 {d2_id} 换个语气", kind="private", user_id="20000")
    )
    assert rej_msg is not None
    assert "已驳回" in rej_msg
    assert "换个语气" in rej_msg
    assert (await svc.bili_drafts.get_draft(d2_id))["status"] == "rejected"


async def test_service_turn_forwards_parsed_page_to_public_material(settings, store, monkeypatch):
    svc, _gw, _nt = _build_service(settings, store)
    captured_pages: list[int] = []

    async def _fake_pm(video, guard=None, *, page: int = 1):
        captured_pages.append(page)
        return {
            "bvid": video.bvid,
            "title": video.title,
            "description": video.description,
            "page": page,
            "duration": 120.0,
            "subtitle_excerpt": "这是第3P的字幕内容",
            "subtitle_complete": True,
            "subtitle_status": "complete",
            "hot_comments_unverified": [],
            "material_scope": "full_subtitle",
        }

    svc.bili_watcher.public_material = _fake_pm

    m = _msg(
        f"帮我看下这期第3P https://www.bilibili.com/video/{BV_SAMPLE}?p=3",
        kind="private",
        user_id="20000",
    )
    assert await svc.accept(m) == "accepted"
    job = await store.claim()
    assert job is not None
    await svc.process(job)
    assert captured_pages == [3]
