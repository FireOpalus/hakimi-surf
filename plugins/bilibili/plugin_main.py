"""Standalone hot-plug Bilibili surf & patrol remote plugin."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import os
import time
from collections.abc import Awaitable, Callable
from typing import Any, Literal

import httpx
from pydantic import ValidationError

from hakimi_plugin_sdk import (
    ActionSpec,
    HakimiPluginClient,
    PluginRpcError,
    PluginRuntimeConfig,
    ThinkingSceneSpec,
    resolve_plugin_connection_env,
    run_plugin_main,
)
from hakimi_plugin_sdk.bili_auth import COOKIE_REFRESH_CHECK_INTERVAL

from .client import BiliClientError, BiliPublicClient
from .patrol import BiliPatrolEngine, BiliPolicy, CredentialUpdate

log = logging.getLogger("hakimi_plugin_bilibili")

BILIBILI_SCOPES: tuple[str, ...] = (
    "actions",
    "sensors",
    "thinking_scenes",
    "node_bridge",
    "owner_notify",
)
BILIBILI_CAPABILITIES: tuple[str, ...] = ("context_data", "patrol_entry")
BILIBILI_THINKING_SCENES: tuple[ThinkingSceneSpec, ...] = (
    ThinkingSceneSpec(
        key="bilibili_summary",
        label="视频摘要",
        output_cap="summary_output_tokens",
    ),
    ThinkingSceneSpec(
        key="bili_selection",
        label="候选挑选",
        output_tokens=1536,
    ),
    ThinkingSceneSpec(
        key="bili_learning",
        label="学习心得",
        output_tokens=4096,
    ),
)


class BilibiliPlugin:
    """Out-of-process Bilibili surf and small-account patrol plugin wrapper."""

    def __init__(
        self,
        config: PluginRuntimeConfig,
        *,
        http_client: httpx.AsyncClient | None = None,
        connect_factory: Any = None,
        clock: Callable[[], float] = time.time,
        public_clock: Callable[[], float] | None = None,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    ) -> None:
        self.config = config
        self._owns_http = http_client is None
        self.http = (
            http_client
            if http_client is not None
            else httpx.AsyncClient(
                timeout=15.0,
                trust_env=False,
                follow_redirects=False,
                limits=httpx.Limits(max_connections=6),
            )
        )
        self.client = HakimiPluginClient(
            config,
            actions=(
                ActionSpec(
                    name="bili.patrol",
                    description=(
                        "去 B 站首页推荐和关注动态逛一圈，挑 1～2 个感兴趣的视频细看并记下冲浪槽点"
                    ),
                    arguments={},
                    origins=["planner", "rule", "timer", "legacy", "admin"],
                    effortful=True,
                    window="active",
                    budget_lane="patrol",
                    quotas=[{"name": "bili_patrols", "unlimited_flag": "bili_patrols_unlimited"}],
                    aliases=[
                        ["bilibili_surf", "patrol", False],
                        ["bilibili_surf", "run_once", False],
                    ],
                    timeout_seconds=1500.0,
                    handler=self._handle_patrol_action,
                ),
                ActionSpec(
                    name="bili.search",
                    description="在 B 站按关键词主动搜索视频或 UP 主（只读）",
                    arguments={
                        "type": "object",
                        "properties": {
                            "keyword": {
                                "type": "string",
                                "minLength": 1,
                                "maxLength": 80,
                                "description": "搜索关键词",
                            },
                            "search_type": {
                                "type": "string",
                                "enum": ["video", "bili_user"],
                                "default": "video",
                                "description": "搜索类型（video 或 bili_user）",
                            },
                            "page": {
                                "type": "integer",
                                "minimum": 1,
                                "maximum": 5,
                                "default": 1,
                                "description": "页码（1-5）",
                            },
                        },
                        "required": ["keyword"],
                        "additionalProperties": False,
                    },
                    origins=["planner", "rule", "admin"],
                    effortful=False,
                    window="active",
                    budget_lane="patrol",
                    timeout_seconds=60.0,
                    handler=self._handle_search_action,
                ),
                ActionSpec(
                    name="bili.trending",
                    description="查看 B 站全站综合热门或指定分区排行榜（只读）",
                    arguments={
                        "type": "object",
                        "properties": {
                            "rid": {
                                "type": "string",
                                "maxLength": 24,
                                "default": "",
                                "description": (
                                    "可选分区 ID 或分区名（如 科技/知识/游戏/动画，留空看综合热门）"
                                ),
                            },
                        },
                        "required": [],
                        "additionalProperties": False,
                    },
                    origins=["planner", "rule", "admin"],
                    effortful=False,
                    window="active",
                    budget_lane="patrol",
                    timeout_seconds=60.0,
                    handler=self._handle_trending_action,
                ),
                ActionSpec(
                    name="bili.browse",
                    description="只读浏览 B 站稍后再看、收藏夹、观看历史、关注直播或图文动态",
                    arguments={
                        "type": "object",
                        "properties": {
                            "kind": {
                                "type": "string",
                                "enum": [
                                    "toview",
                                    "favorites",
                                    "history",
                                    "live_following",
                                    "rich_dynamics",
                                ],
                                "default": "rich_dynamics",
                                "description": "浏览类型",
                            },
                            "media_id": {
                                "type": "string",
                                "maxLength": 24,
                                "default": "",
                                "description": "可选收藏夹 ID（仅 favorites 时使用）",
                            },
                        },
                        "required": ["kind"],
                        "additionalProperties": False,
                    },
                    origins=["planner", "rule", "admin"],
                    effortful=False,
                    window="active",
                    budget_lane="patrol",
                    timeout_seconds=60.0,
                    handler=self._handle_browse_action,
                ),
                ActionSpec(
                    name="bili.draft_dynamic",
                    description="起草一条 B 站动态草稿提交给 Owner 审批（绝不直接公开发布）",
                    arguments={
                        "type": "object",
                        "properties": {
                            "text": {
                                "type": "string",
                                "minLength": 1,
                                "maxLength": 500,
                                "description": "动态正文草稿（<=500字）",
                            },
                            "topic_hint": {
                                "type": "string",
                                "maxLength": 100,
                                "default": "",
                                "description": "可选话题或灵感来源",
                            },
                            "source_ref": {
                                "type": "string",
                                "maxLength": 80,
                                "default": "",
                                "description": "可选关联 BV 号",
                            },
                        },
                        "required": ["text"],
                        "additionalProperties": False,
                    },
                    origins=["planner", "rule", "admin"],
                    effortful=False,
                    window="active",
                    budget_lane="patrol",
                    timeout_seconds=60.0,
                    handler=self._handle_draft_dynamic_action,
                ),
            ),
            thinking_scenes=BILIBILI_THINKING_SCENES,
            initial_status={"autonomous": False, "backend": "local", "cn_delegate": False},
            connect_factory=connect_factory,
        )
        self.public_client = BiliPublicClient(
            self.client,
            self.http,
            clock=public_clock if public_clock is not None else time.monotonic,
            sleep=sleep,
        )
        self.engine = BiliPatrolEngine(
            self.client,
            self.http,
            clock=clock,
            sleep=sleep,
            public_client=self.public_client,
        )
        self._sleep = sleep
        self._refresh_interval = COOKIE_REFRESH_CHECK_INTERVAL
        self._refresh_task: asyncio.Task[None] | None = None
        self._bind_handlers()

    def _bind_handlers(self) -> None:
        self.client.sensor(self.sensor_summary)
        self.client.on_connect(self._on_connect)
        self.client.on_switch(self._on_switch)
        self.client.on_node_state(self._on_node_state)

        self.client.rpc("bili.resolve_short")(self._rpc_resolve_short)
        self.client.rpc("bili.video")(self._rpc_video)
        self.client.rpc("bili.updates")(self._rpc_updates)
        self.client.rpc("bili.live_info")(self._rpc_live_info)
        self.client.rpc("bili.public_material")(self._rpc_public_material)
        self.client.rpc("bili.lookup_watched")(self._rpc_lookup_watched)
        self.client.rpc("bili.recent_surfed")(self._rpc_recent_surfed)
        self.client.rpc("bili.ensure_buvid4")(self._rpc_ensure_buvid4)
        self.client.rpc("bili.cover_thumb")(self._rpc_cover_thumb)
        self.client.rpc("bili.search")(self._rpc_search)
        self.client.rpc("bili.trending")(self._rpc_trending)
        self.client.rpc("bili.browse")(self._rpc_browse)
        self.client.rpc("bili.follows.list")(self._rpc_follows_list)
        self.client.rpc("bili.follows.unfollow")(self._rpc_follows_unfollow)
        self.client.rpc("bili.inbox.poll")(self._rpc_inbox_poll)

        self.client.rpc("bili.account.status")(self._rpc_account_status)
        self.client.rpc("bili.account.set_policy")(self._rpc_account_set_policy)
        self.client.rpc("bili.account.reset_policy")(self._rpc_account_reset_policy)
        self.client.rpc("bili.account.update_credentials")(self._rpc_account_update_credentials)
        self.client.rpc("bili.account.nav")(self._rpc_account_nav)
        self.client.rpc("bili.account.run_once")(self._rpc_account_run_once)
        self.client.rpc("bili.account.risk")(self._rpc_account_risk)
        self.client.rpc("bili.account.qr_start")(self._rpc_account_qr_start)
        self.client.rpc("bili.account.qr_poll")(self._rpc_account_qr_poll)
        self.client.rpc("bili.account.refresh_cookie")(self._rpc_account_refresh_cookie)

        self.client.rpc("context.read")(self._rpc_context_read)
        self.client.rpc("patrol.entry")(self._rpc_patrol_entry)

    async def close(self) -> None:
        if self._refresh_task is not None and not self._refresh_task.done():
            self._refresh_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._refresh_task
        self._refresh_task = None
        await self.client.stop()
        if self._owns_http:
            await self.http.aclose()

    def _ensure_refresh_loop(self) -> None:
        if self._refresh_task is not None and not self._refresh_task.done():
            return
        self._refresh_task = asyncio.create_task(self._cookie_refresh_loop())

    async def _cookie_refresh_loop(self) -> None:
        while True:
            await asyncio.sleep(self._refresh_interval)
            try:
                if (
                    not getattr(self.client, "connected", False)
                    or not self.engine._initialized
                    or not self.engine._is_module_enabled()
                    or not self.engine.refresh_token
                    or not self.engine.creds.get("sessdata")
                    or not self.engine.creds.get("bili_jct")
                    or self.engine.blocked_until > self.engine.clock()
                ):
                    continue
                await self.engine.maybe_refresh_cookie(force=False)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.info("event=bili_bg_cookie_refresh_error err=%s", type(exc).__name__)

    async def sensor_summary(self, _params: dict[str, Any] | None = None) -> str:
        """Format sensor line matching built-in BilibiliSurfModule."""
        recent_count = 0
        watched_count = 0
        uncertain_count = 0
        last_run_status = ""
        try:
            recent_count = len(await self.engine.recent_surfed(limit=4))
        except Exception:
            recent_count = 0
        try:
            st = await self.engine.status()
            watched_count = int(st.get("watched_count", 0) or 0)
            uncertain_count = int((st.get("watch_history_counts") or {}).get("uncertain", 0))
            runs = st.get("recent_runs") or []
            if runs and isinstance(runs[0], dict):
                last_run_status = str(runs[0].get("status", ""))
        except Exception:
            watched_count = max(watched_count, recent_count)

        state = "待机"
        if (
            self.public_client.blocked_until > self.public_client.clock()
            or self.engine.blocked_until > self.engine.clock()
        ):
            state = "冷却中"
        elif self.engine.policy.enabled:
            state = "巡逻开启"
        elif self.public_client.bilibili_enabled:
            state = "手动可看"
        else:
            state = "未启用"

        prefix = (
            "B站冲浪(CN专线)"
            if (self.public_client.node_connected and self.public_client.node_bili_delegate_enabled)
            else "B站冲浪"
        )
        parts = [f"{prefix}:{state}", f"近期:{recent_count}", f"已看:{watched_count}"]
        if uncertain_count:
            parts.append(f"待核实:{uncertain_count}")
        if last_run_status:
            parts.append(f"上次:{last_run_status}")
        return " ".join(parts)

    async def _on_connect(self, _welcome: dict[str, Any]) -> None:
        await self.engine.initialize()
        await self.engine._push_runtime_status()
        self._ensure_refresh_loop()

    async def _on_switch(self, enabled: bool) -> None:
        flag = bool(enabled)
        self.engine.set_module_enabled(flag)
        if not flag:
            self.engine.policy_epoch += 1
        await self.engine._push_runtime_status()

    async def _on_node_state(self, connected: bool) -> None:
        self.engine.set_node_connected(bool(connected))
        await self.engine._push_runtime_status()

    async def _handle_patrol_action(self, params: dict[str, Any]) -> dict[str, Any]:
        raw_args = params.get("arguments")
        args = dict(raw_args) if isinstance(raw_args, dict) else {}
        action_type = str(params.get("action_type") or args.get("action_type") or "").strip()
        if action_type == "status":
            summary = await self.sensor_summary()
            return {"status": "done", "reason": "ok", "details": {"summary": summary}}

        raw_slot = params.get("slot") or args.get("slot")
        if not raw_slot and params.get("ticket_id"):
            raw_slot = f"life-{params['ticket_id']}"
        slot = str(raw_slot)[:80] if isinstance(raw_slot, str) and raw_slot.strip() else None

        try:
            run = await self.engine.run_once(slot=slot)
        except BiliClientError as exc:
            return {
                "status": "gated_skip",
                "reason": exc.code,
                "details": {"summary": await self.sensor_summary()},
            }
        except PluginRpcError as exc:
            return {
                "status": "gated_skip",
                "reason": exc.code,
                "details": {"summary": await self.sensor_summary()},
            }

        summary = await self.sensor_summary()
        run_status = str(run.get("status") or "")
        run_reason = run.get("reason")
        if run.get("requires_review"):
            return {
                "status": "uncertain",
                "reason": str(run_reason or "bili_review_required"),
                "details": {"summary": summary, "result": run},
            }
        if run_status == "failed" and int(run.get("learned") or 0) > 0:
            return {
                "status": "done",
                "reason": str(run_reason or "patrol_partly_completed"),
                "details": {"summary": summary, "result": run},
            }
        if run_status not in {"done", "empty"}:
            return {
                "status": "gated_skip",
                "reason": str(run_reason or run_status or "patrol_unavailable"),
                "details": {"summary": summary, "result": run},
            }
        return {
            "status": "done",
            "reason": str(run_reason or run_status or "patrol_completed"),
            "details": {"summary": summary, "result": run},
        }

    async def _handle_search_action(self, params: dict[str, Any]) -> dict[str, Any]:
        raw_args = params.get("arguments")
        args = dict(raw_args) if isinstance(raw_args, dict) else {}
        keyword = str(args.get("keyword") or params.get("keyword") or "").strip()
        search_type = str(args.get("search_type") or params.get("search_type") or "video").strip()
        raw_page = args.get("page", params.get("page", 1))
        page = (
            int(raw_page)
            if isinstance(raw_page, int) and not isinstance(raw_page, bool) and raw_page >= 1
            else 1
        )
        try:
            result = await self.engine.search(keyword, search_type=search_type, page=page)
        except (BiliClientError, PluginRpcError) as exc:
            return {
                "status": "gated_skip",
                "reason": exc.code,
                "details": {"summary": await self.sensor_summary()},
            }
        items = result.get("items") or []
        return {
            "status": "done",
            "reason": "search_completed",
            "details": {
                "summary": f"B站搜索「{result['keyword']}」返回 {len(items)} 条结果",
                "result": result,
            },
        }

    async def _handle_trending_action(self, params: dict[str, Any]) -> dict[str, Any]:
        raw_args = params.get("arguments")
        args = dict(raw_args) if isinstance(raw_args, dict) else {}
        rid = args.get("rid", params.get("rid"))
        try:
            result = await self.engine.trending(rid=rid)
        except (BiliClientError, PluginRpcError) as exc:
            return {
                "status": "gated_skip",
                "reason": exc.code,
                "details": {"summary": await self.sensor_summary()},
            }
        items = result.get("items") or []
        return {
            "status": "done",
            "reason": "trending_completed",
            "details": {
                "summary": f"B站「{result['label']}」返回 {len(items)} 条热门视频",
                "result": result,
            },
        }

    async def _handle_browse_action(self, params: dict[str, Any]) -> dict[str, Any]:
        raw_args = params.get("arguments")
        args = dict(raw_args) if isinstance(raw_args, dict) else {}
        kind = str(args.get("kind") or params.get("kind") or "rich_dynamics").strip()
        media_id = str(args.get("media_id") or params.get("media_id") or "").strip()
        try:
            result = await self.engine.browse(kind, media_id=media_id)
        except (BiliClientError, PluginRpcError) as exc:
            return {
                "status": "gated_skip",
                "reason": exc.code,
                "details": {"summary": await self.sensor_summary()},
            }
        items = result.get("items") or []
        return {
            "status": "done",
            "reason": "browse_completed",
            "details": {
                "summary": f"B站浏览 {kind} 返回 {len(items)} 条内容",
                "result": result,
            },
        }

    async def _handle_draft_dynamic_action(self, params: dict[str, Any]) -> dict[str, Any]:
        raw_args = params.get("arguments")
        args = dict(raw_args) if isinstance(raw_args, dict) else {}
        text = str(args.get("text") or params.get("text") or "")
        topic_hint = str(args.get("topic_hint") or params.get("topic_hint") or "")
        source_ref = str(args.get("source_ref") or params.get("source_ref") or "")
        raw_images = args.get("images", params.get("images"))
        images = list(raw_images) if isinstance(raw_images, list) else None
        try:
            result = await self.engine.draft_dynamic(
                text=text,
                source="patrol",
                topic_hint=topic_hint,
                source_ref=source_ref,
                images=images,
            )
        except (BiliClientError, PluginRpcError) as exc:
            return {
                "status": "gated_skip",
                "reason": exc.code,
                "details": {"summary": await self.sensor_summary()},
            }
        return {
            "status": "done",
            "reason": "draft_created",
            "details": {
                "summary": "已生成 B 站动态草稿，等待 Owner 审批后发布",
                "result": result,
            },
        }

    async def _rpc_resolve_short(self, params: dict[str, Any]) -> dict[str, Any]:
        url = str(params.get("url") or "")
        bvid = await self.public_client.resolve_short(url)
        return {"bvid": bvid}

    async def _rpc_video(self, params: dict[str, Any]) -> dict[str, Any]:
        bvid = str(params.get("bvid") or "")
        return await self.public_client.video(bvid)

    async def _rpc_updates(self, params: dict[str, Any]) -> dict[str, Any]:
        mid = str(params.get("mid") or "")
        return {"videos": await self.public_client.updates(mid)}

    async def _rpc_live_info(self, params: dict[str, Any]) -> dict[str, Any]:
        room_id = str(params.get("room_id") or "")
        return await self.public_client.live_info(room_id)

    async def _rpc_public_material(self, params: dict[str, Any]) -> dict[str, Any]:
        video_obj = params.get("video") if isinstance(params.get("video"), dict) else params
        raw_page = params.get("page")
        if raw_page is None and isinstance(video_obj, dict):
            raw_page = video_obj.get("page", 1)
        page = (
            int(raw_page)
            if isinstance(raw_page, int) and not isinstance(raw_page, bool) and 1 <= raw_page <= 999
            else 1
        )
        return await self.engine.public_material(video_obj, page=page)

    async def _rpc_search(self, params: dict[str, Any]) -> dict[str, Any]:
        keyword = str(params.get("keyword") or "")
        search_type = str(params.get("search_type") or "video")
        raw_page = params.get("page", 1)
        page = (
            int(raw_page)
            if isinstance(raw_page, int) and not isinstance(raw_page, bool) and raw_page >= 1
            else 1
        )
        raw_limit = params.get("limit", 10)
        max_limit = 12 if search_type.strip() == "video" else 10
        limit = (
            min(int(raw_limit), max_limit)
            if isinstance(raw_limit, int) and not isinstance(raw_limit, bool) and raw_limit >= 1
            else 10
        )
        return await self.engine.search(keyword, search_type=search_type, page=page, limit=limit)

    async def _rpc_trending(self, params: dict[str, Any]) -> dict[str, Any]:
        rid = params.get("rid")
        raw_limit = params.get("limit", 15)
        limit = (
            int(raw_limit)
            if isinstance(raw_limit, int) and not isinstance(raw_limit, bool) and raw_limit >= 1
            else 15
        )
        return await self.engine.trending(rid=rid, limit=limit)

    async def _rpc_browse(self, params: dict[str, Any]) -> dict[str, Any]:
        kind = str(params.get("kind") or "")
        media_id = str(params.get("media_id") or "")
        raw_limit = params.get("limit", 15)
        limit = (
            int(raw_limit)
            if isinstance(raw_limit, int) and not isinstance(raw_limit, bool) and raw_limit >= 1
            else 15
        )
        return await self.engine.browse(kind, media_id=media_id, limit=limit)

    async def _rpc_follows_list(self, _params: dict[str, Any]) -> dict[str, Any]:
        return await self.engine.list_follows()

    async def _rpc_follows_unfollow(self, params: dict[str, Any]) -> dict[str, Any]:
        mid = str(params.get("mid") or "")
        return await self.engine.unfollow_up(mid)

    async def _rpc_inbox_poll(self, _params: dict[str, Any]) -> dict[str, Any]:
        return await self.engine.poll_inbox()

    async def _rpc_lookup_watched(self, params: dict[str, Any]) -> dict[str, Any]:
        bvid = str(params.get("bvid") or "")
        raw_limit = params.get("limit", 360)
        limit = (
            int(raw_limit)
            if isinstance(raw_limit, int) and not isinstance(raw_limit, bool) and raw_limit > 0
            else 360
        )
        session_scope = str(params.get("session_scope") or "").strip()
        entry = await self.engine.lookup_watched(bvid, limit=limit, session_scope=session_scope)
        return {"found": entry is not None, "entry": entry}

    async def _rpc_recent_surfed(self, params: dict[str, Any]) -> dict[str, Any]:
        raw_limit = params.get("limit", 4)
        raw_max_age = params.get("max_age", 172800.0)
        raw_now = params.get("now")
        limit = (
            int(raw_limit)
            if isinstance(raw_limit, int) and not isinstance(raw_limit, bool) and raw_limit > 0
            else 4
        )
        max_age = (
            float(raw_max_age)
            if isinstance(raw_max_age, (int, float))
            and not isinstance(raw_max_age, bool)
            and math.isfinite(float(raw_max_age))
            else 172800.0
        )
        now = (
            float(raw_now)
            if isinstance(raw_now, (int, float))
            and not isinstance(raw_now, bool)
            and math.isfinite(float(raw_now))
            else None
        )
        session_scope = str(params.get("session_scope") or "").strip()
        items = await self.engine.recent_surfed(
            limit=limit, max_age=max_age, now=now, session_scope=session_scope
        )
        return {"items": items}

    async def _rpc_ensure_buvid4(self, _params: dict[str, Any]) -> dict[str, Any]:
        creds = await self.engine.ensure_buvid4()
        return {
            "ok": True,
            "buvid4_configured": bool(creds.get("buvid4")),
            "credentials": {k: bool(v) for k, v in creds.items()},
        }

    async def _rpc_cover_thumb(self, params: dict[str, Any]) -> dict[str, Any]:
        raw_url = params.get("cover_url")
        if not isinstance(raw_url, str) or not raw_url:
            raw_url = params.get("url")
        if not isinstance(raw_url, str) or not raw_url:
            return {"found": False, "thumbnail": None}
        thumb = await self.engine.fetch_cover_thumbnail(raw_url)
        return {"found": thumb is not None, "thumbnail": thumb}

    async def _rpc_account_status(self, _params: dict[str, Any]) -> dict[str, Any]:
        return await self.engine.status()

    async def _rpc_account_set_policy(self, params: dict[str, Any]) -> dict[str, Any]:
        try:
            policy = BiliPolicy.model_validate(params)
        except ValidationError as exc:
            raise PluginRpcError("invalid_admin_input", "invalid bilibili policy") from exc
        return await self.engine.set_policy(policy)

    async def _rpc_account_reset_policy(self, _params: dict[str, Any]) -> dict[str, Any]:
        return await self.engine.set_policy(None)

    async def _rpc_account_update_credentials(self, params: dict[str, Any]) -> dict[str, Any]:
        try:
            update = CredentialUpdate.model_validate(params)
        except ValidationError as exc:
            raise PluginRpcError("invalid_admin_input", "invalid bilibili credentials") from exc
        return await self.engine.update_credentials(update)

    async def _rpc_account_nav(self, _params: dict[str, Any]) -> dict[str, Any]:
        return await self.engine.nav()

    async def _rpc_account_run_once(self, params: dict[str, Any]) -> dict[str, Any]:
        raw_slot = params.get("slot")
        slot = str(raw_slot)[:80] if isinstance(raw_slot, str) and raw_slot.strip() else None
        return await self.engine.run_once(slot=slot)

    async def _rpc_account_risk(self, params: dict[str, Any]) -> dict[str, Any]:
        reason = str(params.get("reason") or "bili_account_risk")
        return await self.engine.trigger_risk(reason)

    async def _rpc_account_qr_start(self, _params: dict[str, Any]) -> dict[str, Any]:
        try:
            return await self.engine.qr_start()
        except BiliClientError as exc:
            raise PluginRpcError(exc.code, exc.code) from None

    async def _rpc_account_qr_poll(self, params: dict[str, Any]) -> dict[str, Any]:
        qr_key = str(params.get("qrcode_key") or "").strip()
        try:
            return await self.engine.qr_poll(qr_key)
        except BiliClientError as exc:
            raise PluginRpcError(exc.code, exc.code) from None

    async def _rpc_account_refresh_cookie(self, params: dict[str, Any]) -> dict[str, Any]:
        force = bool(params.get("force", True))
        try:
            return await self.engine.maybe_refresh_cookie(force=force)
        except BiliClientError as exc:
            raise PluginRpcError(exc.code, exc.code) from None

    async def _rpc_context_read(self, params: dict[str, Any]) -> dict[str, Any]:
        raw_limit = params.get("limit", 4)
        limit = (
            int(raw_limit)
            if isinstance(raw_limit, int) and not isinstance(raw_limit, bool) and raw_limit > 0
            else 4
        )
        raw_now = params.get("now")
        now = (
            float(raw_now)
            if isinstance(raw_now, (int, float))
            and not isinstance(raw_now, bool)
            and math.isfinite(float(raw_now))
            else None
        )
        session_scope = str(params.get("session_scope") or "").strip()
        return {
            "recent_bili_surfed": await self.engine.recent_surfed(
                limit=limit, now=now, session_scope=session_scope
            )
        }

    async def _rpc_patrol_entry(self, params: dict[str, Any]) -> dict[str, Any]:
        bvid = str(params.get("bvid") or "")
        raw_limit = params.get("limit", 1200)
        limit = (
            int(raw_limit)
            if isinstance(raw_limit, int) and not isinstance(raw_limit, bool) and raw_limit > 0
            else 1200
        )
        session_scope = str(params.get("session_scope") or "").strip()
        entry = await self.engine.lookup_watched(bvid, limit=limit, session_scope=session_scope)
        return {
            "business_key": f"bili-account:{bvid}",
            "prior_patrol_notes": entry["prior_patrol_notes"] if entry else "",
            "entry": entry,
        }


def bilibili_config_from_env(**overrides: Any) -> PluginRuntimeConfig:
    """Build PluginRuntimeConfig for `bilibili_surf` from environment variables."""
    ws_url, token = resolve_plugin_connection_env(
        "HAKIMI_PLUGIN_BILIBILI_TOKEN",
        overrides={
            k: overrides.pop(k)
            for k in ("ws_url", "token")
            if k in overrides and overrides[k] is not None
        },
        require_token=True,
    )
    overrides.pop("ws_url", None)
    overrides.pop("token", None)
    raw_region = (
        str(
            overrides.pop("node_region", None)
            or os.getenv("HAKIMI_PLUGIN_BILIBILI_NODE_REGION")
            or "KR"
        )
        .strip()
        .upper()
    )
    node_region: Literal["KR", "CN"] = "CN" if raw_region == "CN" else "KR"
    return PluginRuntimeConfig(
        ws_url=ws_url,
        plugin_id="bilibili_surf",
        token=token,
        display_name="B 站巡逻",
        description="账号、视频订阅与巡逻日记",
        scopes=BILIBILI_SCOPES,
        node_region=node_region,
        admin_panel="bili",
        attention_level="MEDIUM",
        capabilities=BILIBILI_CAPABILITIES,
        **overrides,
    )


def build_bilibili_plugin(
    config: PluginRuntimeConfig | None = None,
    **kwargs: Any,
) -> BilibiliPlugin:
    """Factory creating a BilibiliPlugin from explicit config or env defaults."""
    runtime_cfg = config if config is not None else bilibili_config_from_env()
    return BilibiliPlugin(runtime_cfg, **kwargs)


def build_bilibili_plugin_from_env(**overrides: Any) -> BilibiliPlugin:
    """Create a BilibiliPlugin instance from environment variables."""
    plugin_keys = {"http_client", "connect_factory", "clock", "public_clock", "sleep"}
    plugin_kwargs = {k: overrides.pop(k) for k in list(overrides) if k in plugin_keys}
    config = bilibili_config_from_env(**overrides)
    return build_bilibili_plugin(config, **plugin_kwargs)


async def main() -> None:
    """Async CLI entrypoint for the Bilibili remote plugin container."""
    await run_plugin_main(build_bilibili_plugin_from_env)


if __name__ == "__main__":
    asyncio.run(main())
