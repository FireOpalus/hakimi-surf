"""Standalone hot-plug Hermes Agent world-engine hands plugin."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from hakimi_plugin_sdk import (
    ActionSpec,
    HakimiPluginClient,
    PluginRpcError,
    PluginRuntimeConfig,
    resolve_plugin_connection_env,
    run_plugin_main,
)

from .hermes_client import (
    DEFAULT_CHAT_TIMEOUT_SECONDS,
    DEFAULT_CONTROL_TIMEOUT_SECONDS,
    DEFAULT_HERMES_BASE_URL,
    HermesApiClient,
    HermesClientError,
)
from .session_store import (
    DEFAULT_MAX_ACTIVE_TASKS,
    DEFAULT_MAX_TURNS_PER_SESSION,
    DEFAULT_MODEL_TIERS,
    DEFAULT_PROVIDER,
    DEFAULT_TASK_TTL_SECONDS,
    WORKSPACE_ROOT,
    HandsMode,
    HandsSessionStore,
    ModelTier,
    build_handoff_extract_prompt,
    build_handoff_resume_message,
    build_hands_system_prompt,
    build_topic_turn_message,
    compact_text,
    derive_title,
    detect_sensitive_goal,
    is_group_reply_scope,
    sanitize_reply_scope,
    validate_task_id,
    validate_topic_key,
)

log = logging.getLogger("hakimi_plugin_hands")

STATE_KV_KEY = "hands_sessions_v1"
DEFAULT_MAX_CONCURRENT_TASKS = 2
JANITOR_INTERVAL_SECONDS = 600.0

DISPATCH_ACTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["goal"],
    "properties": {
        "goal": {
            "type": "string",
            "minLength": 2,
            "maxLength": 2000,
            "description": "交给 Hermes 双手后台执行的公开任务目标与交付要求（禁含私密记忆或凭证）",
        },
        "mode": {
            "type": "string",
            "enum": ["task", "oneshot", "topic"],
            "default": "task",
            "description": (
                "会话模式：task=24h可追问工单(默认) / oneshot=即用即焚 / topic=周期专题滚动轮换"
            ),
        },
        "resume_task_id": {
            "type": "string",
            "maxLength": 40,
            "default": "",
            "description": "追问或继续既有活跃工单时填入对应的 task_id，新任务留空",
        },
        "fork_from_task_id": {
            "type": "string",
            "maxLength": 40,
            "default": "",
            "description": "可选：从既有活跃工单分叉出独立分支并行探索",
        },
        "topic_key": {
            "type": "string",
            "maxLength": 32,
            "default": "",
            "description": "mode=topic 时必填的专题槽位标识（如 arxiv-weekly）",
        },
        "title": {
            "type": "string",
            "maxLength": 60,
            "default": "",
            "description": "简短任务标题（可选）",
        },
        "model_tier": {
            "type": "string",
            "enum": ["fast", "standard", "deep", "max"],
            "default": "standard",
            "description": "模型档位：fast=Flash-Lite / standard=Hydrogen / deep=Neon / max=Carbon",
        },
    },
}

CLOSE_TASK_ACTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["task_id"],
    "properties": {
        "task_id": {
            "type": "string",
            "minLength": 2,
            "maxLength": 40,
            "description": "要关闭并归档的活跃工单 ID",
        },
        "delete_session": {
            "type": "boolean",
            "default": False,
            "description": "是否彻底删除 Hermes 侧会话记录（默认仅归档）",
        },
    },
}


class DispatchArgs(BaseModel):
    """Strict input validation for `hands.dispatch`."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    goal: str = Field(min_length=2, max_length=2000)
    mode: HandsMode = "task"
    resume_task_id: str = Field(default="", max_length=40)
    fork_from_task_id: str = Field(default="", max_length=40)
    topic_key: str = Field(default="", max_length=32)
    title: str = Field(default="", max_length=60)
    model_tier: ModelTier = "standard"

    @field_validator("goal")
    @classmethod
    def _clean_goal(cls, value: str) -> str:
        cleaned = value.strip()
        if len(cleaned) < 2:
            raise ValueError("goal too short")
        return cleaned

    @field_validator("resume_task_id", "fork_from_task_id")
    @classmethod
    def _clean_optional_task_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            return ""
        return validate_task_id(cleaned)

    @field_validator("topic_key")
    @classmethod
    def _clean_topic_key(cls, value: str) -> str:
        cleaned = value.strip().lower()
        if not cleaned:
            return ""
        return validate_topic_key(cleaned)


class CloseTaskArgs(BaseModel):
    """Strict input validation for `hands.close_task`."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    task_id: str = Field(min_length=2, max_length=40)
    delete_session: bool = False

    @field_validator("task_id")
    @classmethod
    def _clean_task_id(cls, value: str) -> str:
        return validate_task_id(value)


def _env_int(name: str, default: int, *, low: int, high: int) -> int:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
    except ValueError:
        return default
    return max(low, min(high, val))


def _env_float(name: str, default: float, *, low: float, high: float) -> float:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
    except ValueError:
        return default
    return max(low, min(high, val))


def _model_tiers_from_env() -> dict[ModelTier, str]:
    tiers = dict(DEFAULT_MODEL_TIERS)
    mapping: tuple[tuple[ModelTier, str], ...] = (
        ("fast", "HERMES_MODEL_FAST"),
        ("standard", "HERMES_MODEL_STANDARD"),
        ("deep", "HERMES_MODEL_DEEP"),
        ("max", "HERMES_MODEL_MAX"),
    )
    for tier, env_name in mapping:
        val = (os.getenv(env_name) or "").strip()
        if val:
            tiers[tier] = val
    return tiers


class HandsPlugin:
    """Async remote plugin bridging `hakimi-surf` World Engine to Hermes Agent."""

    def __init__(
        self,
        *,
        ws_url: str,
        token: str,
        hermes_url: str = DEFAULT_HERMES_BASE_URL,
        hermes_api_key: str = "",
        hermes_client: HermesApiClient | None = None,
        provider: str = DEFAULT_PROVIDER,
        model_tiers: dict[ModelTier, str] | None = None,
        task_ttl_seconds: float = DEFAULT_TASK_TTL_SECONDS,
        max_active_tasks: int = DEFAULT_MAX_ACTIVE_TASKS,
        max_turns_per_session: int = DEFAULT_MAX_TURNS_PER_SESSION,
        max_concurrent_tasks: int = DEFAULT_MAX_CONCURRENT_TASKS,
        task_timeout_seconds: float = DEFAULT_CHAT_TIMEOUT_SECONDS,
        janitor_interval_seconds: float = JANITOR_INTERVAL_SECONDS,
    ) -> None:
        self._hermes: HermesApiClient | None = hermes_client
        self._config_issue: str | None = None
        if self._hermes is None:
            try:
                self._hermes = HermesApiClient(
                    base_url=hermes_url,
                    api_key=hermes_api_key,
                    control_timeout=DEFAULT_CONTROL_TIMEOUT_SECONDS,
                    chat_timeout=task_timeout_seconds,
                )
            except HermesClientError as exc:
                self._config_issue = exc.code
                log.warning("event=hands_config_issue code=%s", exc.code)

        self.store = HandsSessionStore(
            task_ttl_seconds=max(300.0, float(task_ttl_seconds)),
            max_active_tasks=max(1, min(20, int(max_active_tasks))),
            max_turns_per_session=max(2, min(50, int(max_turns_per_session))),
            provider=provider or DEFAULT_PROVIDER,
            model_tiers=dict(model_tiers or DEFAULT_MODEL_TIERS),
        )
        self._max_concurrent = max(1, min(6, int(max_concurrent_tasks)))
        self._task_timeout = max(15.0, float(task_timeout_seconds))
        self._janitor_interval = max(30.0, float(janitor_interval_seconds))
        self._sem = asyncio.Semaphore(self._max_concurrent)
        self._state_lock = asyncio.Lock()
        self._task_locks: dict[str, asyncio.Lock] = {}
        self._bg_tasks: dict[str, asyncio.Task[None]] = {}
        self._pending_dispatches: set[str] = set()
        self._janitor_task: asyncio.Task[None] | None = None
        self._hermes_online: bool = False
        self._state_loaded: bool = False

        config = PluginRuntimeConfig(
            ws_url=ws_url,
            plugin_id="hands",
            token=token,
            display_name="Hermes 世界双手",
            description=(
                "隔离的 Hermes Agent 后台执行器（调研/资料整理/多步工具任务，三档会话管理）"
            ),
            scopes=("actions", "sensors"),
            node_region="KR",
            attention_level="LOW",
            capabilities=("context_data", "owner_context_only"),
        )
        self.client = HakimiPluginClient(
            config,
            actions=[
                ActionSpec(
                    name="hands.dispatch",
                    description=(
                        "当主人要求深度调研、对比分析、多网页资料整理、脚本处理或对已有工单追问续查时自动调用"
                        "（无需点名双手/Hermes；异步后台执行，完成后自动发回原群或私聊；禁传私密记忆与凭证）"
                    ),
                    arguments=DISPATCH_ACTION_SCHEMA,
                    origins=["planner", "owner_chat", "admin"],
                    effortful=False,
                    timeout_seconds=30.0,
                    handler=self._handle_dispatch_action,
                ),
                ActionSpec(
                    name="hands.close_task",
                    description="关闭并归档指定的 Hermes 双手活跃工单，释放活跃工单槽位",
                    arguments=CLOSE_TASK_ACTION_SCHEMA,
                    origins=["planner", "owner_chat", "admin"],
                    effortful=False,
                    timeout_seconds=20.0,
                    handler=self._handle_close_task_action,
                ),
                ActionSpec(
                    name="hands.list_tasks",
                    description="查看 Hermes 双手在线状态、活跃工单、周期专题及近期执行结果",
                    arguments={},
                    origins=["admin", "query"],
                    effortful=False,
                    timeout_seconds=15.0,
                    handler=self._handle_list_tasks_action,
                ),
            ],
            initial_status=self._build_status(),
            configuration_issue=self._config_issue,
        )
        self.client.on_connect(self._on_connect)
        self.client.sensor(self._rpc_sensor_read)
        self.client.register_rpc("context.read", self._rpc_context_read)
        self.client.register_rpc("hands.tasks.list", self._rpc_tasks_list)
        self.client.register_rpc("hands.tasks.close", self._rpc_tasks_close)

    def _task_lock(self, task_id: str) -> asyncio.Lock:
        lock = self._task_locks.get(task_id)
        if lock is None:
            lock = asyncio.Lock()
            self._task_locks[task_id] = lock
        return lock

    def _build_status(self) -> dict[str, Any]:
        inflight = len(self._bg_tasks)
        return {
            "connected": self._hermes_online,
            "hermes_online": self._hermes_online,
            "inflight_runs": inflight,
            "active_tasks": len(self.store.active_tasks),
            "max_active_tasks": self.store.max_active_tasks,
            "topics": len(self.store.topics),
            "provider": self.store.provider,
            "planning_fingerprint": self.store.planning_fingerprint(
                hermes_online=self._hermes_online, inflight_total=inflight
            ),
        }

    async def _persist_state(self) -> None:
        if not self.client.connected:
            return
        try:
            await self.client.state_set(STATE_KV_KEY, self.store.export_dict())
        except Exception as exc:
            log.warning("event=hands_state_save_failed error=%s", type(exc).__name__)

    async def _push_status_safe(self) -> None:
        if not self.client.connected:
            return
        try:
            await self.client.push_status(
                self._build_status(),
                configuration_issue=self._config_issue,
                current_activity=(
                    f"Hermes 双手执行中({len(self._bg_tasks)})" if self._bg_tasks else None
                ),
            )
        except Exception as exc:
            log.warning("event=hands_push_status_failed error=%s", type(exc).__name__)

    async def _archive_evicted_sessions(self, evicted: list[tuple[str, str]]) -> None:
        if not evicted or self._hermes is None:
            return
        for tid, sid in evicted:
            if not sid:
                continue
            try:
                await self._hermes.archive_session(sid)
            except HermesClientError as exc:
                log.info(
                    "event=hands_archive_evicted_skip task_id=%s code=%s",
                    tid,
                    exc.code,
                )

    async def _refresh_hermes_health(self) -> bool:
        if self._hermes is None:
            self._hermes_online = False
            return False
        self._hermes_online = await self._hermes.health_check()
        return self._hermes_online

    async def _on_connect(self) -> None:
        if not self._state_loaded:
            try:
                saved = await self.client.state_get(STATE_KV_KEY)
                async with self._state_lock:
                    self.store.load_from_dict(saved)
                    evicted = self.store.expire_and_prune(time.time())
                self._state_loaded = True
                if evicted:
                    await self._archive_evicted_sessions(evicted)
                    await self._persist_state()
            except Exception as exc:
                log.warning("event=hands_state_load_failed error=%s", type(exc).__name__)
        await self._refresh_hermes_health()
        await self._push_status_safe()
        if self._janitor_task is None or self._janitor_task.done():
            self._janitor_task = asyncio.create_task(self._janitor_loop(), name="hands-janitor")

    async def _janitor_loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(self._janitor_interval)
                now = time.time()
                async with self._state_lock:
                    evicted = self.store.expire_and_prune(now)
                prev_online = self._hermes_online
                await self._refresh_hermes_health()
                if evicted:
                    await self._archive_evicted_sessions(evicted)
                    await self._persist_state()
                if evicted or self._hermes_online != prev_online:
                    await self._push_status_safe()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("event=hands_janitor_error error=%s", type(exc).__name__)

    async def start(self) -> None:
        await self.client.start()

    async def run_forever(self) -> None:
        await self.client.run_forever()

    async def close(self) -> None:
        await self.stop()

    async def stop(self) -> None:
        if self._janitor_task is not None and not self._janitor_task.done():
            self._janitor_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._janitor_task
        for task in list(self._bg_tasks.values()):
            if not task.done():
                task.cancel()
        if self._bg_tasks:
            await asyncio.gather(*self._bg_tasks.values(), return_exceptions=True)
            self._bg_tasks.clear()
        await self.client.stop()
        if self._hermes is not None:
            await self._hermes.aclose()

    async def _rpc_sensor_read(self, _params: dict[str, Any]) -> dict[str, Any]:
        return {
            "summary": self.store.sensor_summary(
                hermes_online=self._hermes_online,
                inflight_total=len(self._bg_tasks),
            )
        }

    async def _rpc_context_read(self, params: dict[str, Any]) -> dict[str, Any]:
        raw_limit = params.get("limit", 4)
        limit = (
            int(raw_limit) if isinstance(raw_limit, int) and not isinstance(raw_limit, bool) else 4
        )
        raw_now = params.get("now")
        now = (
            float(raw_now)
            if isinstance(raw_now, int | float) and not isinstance(raw_now, bool)
            else time.time()
        )
        return self.store.active_context_payload(now=now, limit=limit)

    def _snapshot_dict(self) -> dict[str, Any]:
        return {
            "hermes_online": self._hermes_online,
            "configuration_issue": self._config_issue,
            "inflight_runs": len(self._bg_tasks),
            "max_concurrent_tasks": self._max_concurrent,
            "provider": self.store.provider,
            "model_tiers": dict(self.store.model_tiers),
            "active_tasks": [rec.to_dict() for rec in self.store.ordered_active_tasks()],
            "topics": [rec.to_dict() for rec in self.store.ordered_topics()],
            "recent_completed": [rec.to_dict() for rec in self.store.recent_completed],
        }

    async def _rpc_tasks_list(self, _params: dict[str, Any]) -> dict[str, Any]:
        return self._snapshot_dict()

    async def _handle_list_tasks_action(self, _params: dict[str, Any]) -> dict[str, Any]:
        snap = self._snapshot_dict()
        return {
            "status": "done",
            "reason": "ok",
            "summary": self.store.sensor_summary(
                hermes_online=self._hermes_online,
                inflight_total=len(self._bg_tasks),
            ),
            "details": snap,
        }

    async def _close_task_impl(
        self, task_id: str, *, delete_session: bool = False
    ) -> dict[str, Any]:
        running_task = self._bg_tasks.pop(task_id, None)
        if running_task is not None and not running_task.done():
            running_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await running_task

        async with self._state_lock:
            rec = self.store.remove_task(task_id)
        self._task_locks.pop(task_id, None)
        if rec is None:
            return {
                "status": "gated_skip",
                "reason": "task_not_found",
                "summary": f"未找到活跃工单 {task_id}",
                "details": {"task_id": task_id},
            }

        session_cleaned = False
        if self._hermes is not None and rec.hermes_session_id:
            try:
                if delete_session:
                    session_cleaned = await self._hermes.delete_session(rec.hermes_session_id)
                else:
                    session_cleaned = await self._hermes.archive_session(rec.hermes_session_id)
            except HermesClientError as exc:
                log.warning(
                    "event=hands_close_session_failed task_id=%s code=%s", task_id, exc.code
                )

        await self._persist_state()
        await self._push_status_safe()
        return {
            "status": "done",
            "reason": "closed",
            "summary": f"已关闭并归档工单 {task_id}（{rec.title}）",
            "details": {
                "task_id": task_id,
                "title": rec.title,
                "session_cleaned": session_cleaned,
                "deleted": delete_session,
            },
        }

    async def _handle_close_task_action(self, params: dict[str, Any]) -> dict[str, Any]:
        raw_args = params.get("arguments") if isinstance(params.get("arguments"), dict) else params
        try:
            args = CloseTaskArgs.model_validate(raw_args)
        except ValidationError as exc:
            raise PluginRpcError("invalid_action_arguments", "invalid close_task args") from exc
        return await self._close_task_impl(args.task_id, delete_session=args.delete_session)

    async def _rpc_tasks_close(self, params: dict[str, Any]) -> dict[str, Any]:
        try:
            args = CloseTaskArgs.model_validate(params)
        except ValidationError as exc:
            raise PluginRpcError("invalid_admin_input", "invalid close_task params") from exc
        return await self._close_task_impl(args.task_id, delete_session=args.delete_session)

    async def _handle_dispatch_action(self, params: dict[str, Any]) -> dict[str, Any]:
        raw_args = params.get("arguments") if isinstance(params.get("arguments"), dict) else params
        try:
            args = DispatchArgs.model_validate(raw_args)
        except ValidationError as exc:
            raise PluginRpcError("invalid_action_arguments", "invalid dispatch args") from exc

        if self._hermes is None:
            return {
                "status": "gated_skip",
                "reason": self._config_issue or "hermes_unconfigured",
                "summary": "Hermes 双手尚未配置完成",
                "details": {},
            }

        leak_code = detect_sensitive_goal(args.goal)
        if leak_code is not None:
            return {
                "status": "gated_skip",
                "reason": "sensitive_goal_blocked",
                "summary": "任务内容疑似包含敏感凭证或密钥，已拦截未发往 Hermes 第三方通道",
                "details": {"blocked_pattern": leak_code},
            }

        if args.resume_task_id and args.fork_from_task_id:
            return {
                "status": "gated_skip",
                "reason": "conflicting_task_refs",
                "summary": "resume_task_id 与 fork_from_task_id 不能同时指定",
                "details": {},
            }

        mode: HandsMode = args.mode
        if args.resume_task_id or args.fork_from_task_id:
            mode = "task"
        if mode == "topic" and not args.topic_key:
            return {
                "status": "gated_skip",
                "reason": "topic_key_required",
                "summary": "topic 模式必须提供 topic_key（如 arxiv-weekly）",
                "details": {},
            }

        now = time.time()
        reply_scope = sanitize_reply_scope(params.get("reply_scope"))
        target_model = self.store.resolve_model(args.model_tier)
        evicted: list[tuple[str, str]] = []

        async with self._state_lock:
            inflight = len(self._bg_tasks) + len(self._pending_dispatches)
            if inflight >= self._max_concurrent:
                return {
                    "status": "gated_skip",
                    "reason": "hands_busy",
                    "summary": (f"Hermes 双手当前已有 {inflight} 项并发任务在跑，请稍后再派单"),
                    "details": {"inflight_runs": inflight},
                }
            run_seq = self.store.next_run_seq()
            evicted = self.store.expire_and_prune(now)

            if args.resume_task_id:
                existing = self.store.active_tasks.get(args.resume_task_id)
                if existing is None:
                    return {
                        "status": "gated_skip",
                        "reason": "task_not_found",
                        "summary": (
                            f"工单 {args.resume_task_id} 不存在或已过期归档，"
                            "请留空 resume_task_id 新建工单"
                        ),
                        "details": {"task_id": args.resume_task_id},
                    }
                if (
                    existing.status == "running"
                    or args.resume_task_id in self._bg_tasks
                    or args.resume_task_id in self._pending_dispatches
                ):
                    return {
                        "status": "gated_skip",
                        "reason": "task_already_running",
                        "summary": f"工单 {args.resume_task_id} 正在执行中，请等本轮完成后再追问",
                        "details": {"task_id": args.resume_task_id},
                    }
                task_id = existing.task_id
                title = existing.title
                existing.status = "running"
                existing.model_tier = args.model_tier
                existing.last_active_at = now
                existing.expires_at = now + self.store.task_ttl_seconds
                if reply_scope:
                    existing.reply_scope = reply_scope
                fork_source_session = ""
                resumed = True
            elif args.fork_from_task_id:
                src = self.store.active_tasks.get(args.fork_from_task_id)
                if src is None:
                    return {
                        "status": "gated_skip",
                        "reason": "fork_source_not_found",
                        "summary": f"要分叉的源工单 {args.fork_from_task_id} 不存在或已归档",
                        "details": {"fork_from_task_id": args.fork_from_task_id},
                    }
                task_id = self.store.next_task_id(prefix="hf")
                title = derive_title(args.title, args.goal)
                fork_source_session = src.hermes_session_id
                resumed = False
                self.store.register_task(
                    task_id=task_id,
                    title=title,
                    hermes_session_id="",
                    model_tier=args.model_tier,
                    model=target_model,
                    now=now,
                    forked_from=src.task_id,
                    reply_scope=reply_scope,
                    status="running",
                )
            elif mode == "task":
                task_id = self.store.next_task_id(prefix="h")
                title = derive_title(args.title, args.goal)
                fork_source_session = ""
                resumed = False
                self.store.register_task(
                    task_id=task_id,
                    title=title,
                    hermes_session_id="",
                    model_tier=args.model_tier,
                    model=target_model,
                    now=now,
                    reply_scope=reply_scope,
                    status="running",
                )
            elif mode == "topic":
                task_id = f"topic_{args.topic_key}_{run_seq}"
                title = derive_title(args.title, args.goal, topic_key=args.topic_key)
                fork_source_session = ""
                resumed = False
            else:
                task_id = self.store.next_task_id(prefix="ho")
                title = derive_title(args.title, args.goal)
                fork_source_session = ""
                resumed = False
            self._pending_dispatches.add(task_id)

        try:
            if evicted:
                await self._archive_evicted_sessions(evicted)
            await self._persist_state()

            bg = asyncio.create_task(
                self._execute_background_run(
                    task_id=task_id,
                    run_seq=run_seq,
                    title=title,
                    goal=args.goal,
                    mode=mode,
                    model_tier=args.model_tier,
                    target_model=target_model,
                    resumed=resumed,
                    fork_source_session=fork_source_session,
                    topic_key=args.topic_key,
                    reply_scope=reply_scope,
                ),
                name=f"hands-run-{task_id}",
            )
            self._bg_tasks[task_id] = bg
        finally:
            self._pending_dispatches.discard(task_id)
        await self._push_status_safe()

        action_verb = (
            "继续跟进工单"
            if resumed
            else ("分叉新工单" if fork_source_session else "已派单给 Hermes 双手后台执行")
        )
        return {
            "status": "done",
            "reason": "dispatched",
            "summary": (
                f"{action_verb} {task_id}（{title}，模式={mode}，档位={args.model_tier}），"
                "完成后会自动回传世界引擎"
            ),
            "details": {
                "task_id": task_id,
                "title": title,
                "mode": mode,
                "model_tier": args.model_tier,
                "model": target_model,
                "resumed": resumed,
                "forked_from": args.fork_from_task_id or None,
                "topic_key": args.topic_key or None,
            },
        }

    async def _execute_background_run(
        self,
        *,
        task_id: str,
        run_seq: int,
        title: str,
        goal: str,
        mode: HandsMode,
        model_tier: ModelTier,
        target_model: str,
        resumed: bool,
        fork_source_session: str,
        topic_key: str,
        reply_scope: str = "",
    ) -> None:
        assert self._hermes is not None
        hermes = self._hermes
        ephemeral_sid: str = ""
        try:
            async with self._sem, self._task_lock(task_id):
                if self.client.connected:
                    with contextlib.suppress(Exception):
                        await self.client.report_activity(
                            f"Hermes 双手处理中：{title}",
                            kind="hands",
                            active=True,
                        )
                result_text, effective_model, new_sid, did_handoff = await asyncio.wait_for(
                    self._run_hermes_session(
                        hermes=hermes,
                        task_id=task_id,
                        title=title,
                        goal=goal,
                        mode=mode,
                        target_model=target_model,
                        resumed=resumed,
                        fork_source_session=fork_source_session,
                        topic_key=topic_key,
                    ),
                    timeout=self._task_timeout,
                )
                ephemeral_sid = new_sid if mode in {"oneshot", "topic"} else ""
                now = time.time()
                summary = compact_text(result_text or "任务已完成（无正文输出）", 260)
                report_text = (result_text or summary)[:3800]

                async with self._state_lock:
                    if mode == "task":
                        self.store.touch_task_completed(
                            task_id,
                            summary=summary,
                            now=now,
                            model=effective_model or target_model,
                            new_session_id=new_sid or None,
                            did_handoff=did_handoff,
                        )
                    elif mode == "topic":
                        self.store.record_topic_run(
                            topic_key=topic_key,
                            title=title,
                            summary=summary,
                            model=effective_model or target_model,
                            now=now,
                        )
                    self.store.record_completed(
                        task_id=task_id,
                        title=title,
                        mode=mode,
                        ok=True,
                        now=now,
                        summary=summary,
                        model=effective_model or target_model,
                    )
                    evicted = self.store.expire_and_prune(now)

                if evicted:
                    await self._archive_evicted_sessions(evicted)
                self._hermes_online = True
                await self._persist_state()

                if self.client.connected:
                    payload: dict[str, Any] = {
                        "task_id": task_id,
                        "title": title,
                        "mode": mode,
                        "model": effective_model or target_model,
                        "model_tier": model_tier,
                        "resumed": resumed,
                        "did_handoff": did_handoff,
                        "due_at": now,
                        "result_excerpt": compact_text(result_text, 600),
                    }
                    if mode == "task":
                        payload["workspace_dir"] = f"{WORKSPACE_ROOT}/tasks/{task_id}"
                    elif mode == "topic":
                        payload["topic_key"] = topic_key
                        payload["state_path"] = f"{WORKSPACE_ROOT}/topics/{topic_key}/state.md"
                    if reply_scope:
                        payload["reply_scope"] = reply_scope
                    await self.client.emit_world_event(
                        "hands_task_completed",
                        payload,
                        importance="high",
                        business_key=f"hands:done:{task_id}:{run_seq}",
                        summary=f"Hermes 双手完成「{title}」（工单 {task_id}）：{summary}",
                        report_text=report_text,
                        owner_recap=not is_group_reply_scope(reply_scope),
                        chronicle_topic=f"双手任务:{title}",
                        chronicle_tags=["hands", mode],
                        write_ledger=True,
                    )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            err_code = (
                exc.code
                if isinstance(exc, HermesClientError)
                else ("hermes_timeout" if isinstance(exc, TimeoutError) else type(exc).__name__)
            )
            log.warning(
                "event=hands_run_failed task_id=%s mode=%s code=%s",
                task_id,
                mode,
                err_code,
            )
            if err_code in {"hermes_unreachable", "hermes_auth_failed"}:
                self._hermes_online = False
            now = time.time()
            async with self._state_lock:
                if mode == "task":
                    rec = self.store.active_tasks.get(task_id)
                    if rec is not None and not rec.hermes_session_id:
                        self.store.remove_task(task_id)
                    else:
                        self.store.touch_task_failed(task_id, error=err_code, now=now)
                self.store.record_completed(
                    task_id=task_id,
                    title=title,
                    mode=mode,
                    ok=False,
                    now=now,
                    error=err_code,
                    model=target_model,
                )
            await self._persist_state()
            if self.client.connected:
                with contextlib.suppress(Exception):
                    fail_payload: dict[str, Any] = {
                        "task_id": task_id,
                        "title": title,
                        "mode": mode,
                        "error": err_code,
                        "due_at": now,
                    }
                    if reply_scope:
                        fail_payload["reply_scope"] = reply_scope
                    await self.client.emit_world_event(
                        "hands_task_failed",
                        fail_payload,
                        importance="high",
                        business_key=f"hands:fail:{task_id}:{run_seq}",
                        summary=f"Hermes 双手执行「{title}」（工单 {task_id}）失败：{err_code}",
                        write_ledger=True,
                    )
        finally:
            if ephemeral_sid:
                with contextlib.suppress(Exception):
                    if mode == "oneshot":
                        deleted = await hermes.delete_session(ephemeral_sid)
                        if not deleted:
                            await hermes.archive_session(ephemeral_sid)
                    else:
                        await hermes.archive_session(ephemeral_sid)
            self._bg_tasks.pop(task_id, None)
            if mode in {"oneshot", "topic"}:
                self._task_locks.pop(task_id, None)
            if self.client.connected:
                with contextlib.suppress(Exception):
                    await self.client.report_activity(
                        f"Hermes 双手处理中({len(self._bg_tasks)})" if self._bg_tasks else "",
                        kind="hands",
                        active=bool(self._bg_tasks),
                    )
            await self._push_status_safe()

    async def _set_task_session_id(self, task_id: str, session_id: str) -> None:
        async with self._state_lock:
            rec = self.store.active_tasks.get(task_id)
            if rec is not None:
                rec.hermes_session_id = session_id

    async def _rebuild_missing_task_session(
        self,
        hermes: HermesApiClient,
        *,
        task_id: str,
        title: str,
        goal: str,
        target_model: str,
        provider: str,
        workspace_dir: str,
        prior_summary: str,
    ) -> tuple[str, str]:
        sid = await hermes.create_session(
            title=f"[task:{task_id}#rebuilt] {title}",
            system_prompt=build_hands_system_prompt("task", workspace_dir=workspace_dir),
        )
        await self._set_task_session_id(task_id, sid)
        await hermes.lock_model(sid, model=target_model, provider=provider)
        return sid, build_handoff_resume_message(goal, prior_summary, workspace_dir)

    async def _run_hermes_session(
        self,
        *,
        hermes: HermesApiClient,
        task_id: str,
        title: str,
        goal: str,
        mode: HandsMode,
        target_model: str,
        resumed: bool,
        fork_source_session: str,
        topic_key: str,
    ) -> tuple[str, str, str, bool]:
        """Run the appropriate 3-tier Hermes session flow.

        Returns ``(content, effective_model, session_id, did_handoff)``.
        """
        provider = self.store.provider

        if mode == "oneshot":
            workspace_dir = f"{WORKSPACE_ROOT}/oneshot/{task_id}"
            sid = await hermes.create_session(
                title=f"[oneshot] {title}",
                system_prompt=build_hands_system_prompt("oneshot", workspace_dir=workspace_dir),
            )
            try:
                await hermes.lock_model(sid, model=target_model, provider=provider)
                res = await hermes.chat(sid, goal, model=target_model, provider=provider)
                return res.content, res.model or target_model, res.session_id or sid, False
            except Exception:
                with contextlib.suppress(Exception):
                    if not await hermes.delete_session(sid):
                        await hermes.archive_session(sid)
                raise

        if mode == "topic":
            workspace_dir = f"{WORKSPACE_ROOT}/topics/{topic_key}"
            state_path = f"{workspace_dir}/state.md"
            prior = self.store.topics.get(topic_key)
            sid = await hermes.create_session(
                title=f"[topic:{topic_key}] {title}",
                system_prompt=build_hands_system_prompt(
                    "topic",
                    workspace_dir=workspace_dir,
                    topic_state_path=state_path,
                ),
            )
            try:
                await hermes.lock_model(sid, model=target_model, provider=provider)
                prompt = build_topic_turn_message(
                    goal,
                    state_path,
                    prior_summary=prior.last_summary if prior is not None else "",
                )
                res = await hermes.chat(sid, prompt, model=target_model, provider=provider)
                return res.content, res.model or target_model, res.session_id or sid, False
            except Exception:
                with contextlib.suppress(Exception):
                    await hermes.archive_session(sid)
                raise

        # mode == "task"
        workspace_dir = f"{WORKSPACE_ROOT}/tasks/{task_id}"
        did_handoff = False
        prompt_to_send = goal

        if resumed:
            rec = self.store.active_tasks.get(task_id)
            if rec is None or not rec.hermes_session_id:
                raise HermesClientError("hermes_session_not_found", "task session missing")
            sid = rec.hermes_session_id
            if self.store.needs_handoff(task_id):
                handoff_summary = rec.last_summary
                try:
                    h_res = await hermes.chat(
                        sid,
                        build_handoff_extract_prompt(workspace_dir),
                        model=rec.model or target_model,
                        provider=provider,
                        timeout=min(90.0, self._task_timeout),
                    )
                    if h_res.content:
                        handoff_summary = h_res.content
                except HermesClientError as exc:
                    log.info(
                        "event=hands_handoff_extract_fallback task_id=%s code=%s",
                        task_id,
                        exc.code,
                    )
                with contextlib.suppress(Exception):
                    await hermes.archive_session(sid)
                sid = await hermes.create_session(
                    title=f"[task:{task_id}#{rec.handoff_count + 1}] {title}",
                    system_prompt=build_hands_system_prompt("task", workspace_dir=workspace_dir),
                )
                await self._set_task_session_id(task_id, sid)
                await hermes.lock_model(sid, model=target_model, provider=provider)
                prompt_to_send = build_handoff_resume_message(goal, handoff_summary, workspace_dir)
                did_handoff = True
            elif rec.model != target_model:
                try:
                    await hermes.lock_model(sid, model=target_model, provider=provider)
                except HermesClientError as exc:
                    if exc.code != "hermes_session_not_found":
                        raise
                    sid, prompt_to_send = await self._rebuild_missing_task_session(
                        hermes,
                        task_id=task_id,
                        title=title,
                        goal=goal,
                        target_model=target_model,
                        provider=provider,
                        workspace_dir=workspace_dir,
                        prior_summary=rec.last_summary,
                    )
                    did_handoff = True
        elif fork_source_session:
            sid = await hermes.fork_session(fork_source_session, title=f"[fork:{task_id}] {title}")
            await self._set_task_session_id(task_id, sid)
            await hermes.lock_model(sid, model=target_model, provider=provider)
        else:
            sid = await hermes.create_session(
                title=f"[task:{task_id}] {title}",
                system_prompt=build_hands_system_prompt("task", workspace_dir=workspace_dir),
            )
            await self._set_task_session_id(task_id, sid)
            await hermes.lock_model(sid, model=target_model, provider=provider)

        try:
            res = await hermes.chat(sid, prompt_to_send, model=target_model, provider=provider)
        except HermesClientError as exc:
            if not resumed or did_handoff or exc.code != "hermes_session_not_found":
                raise
            rec = self.store.active_tasks.get(task_id)
            prior_summary = rec.last_summary if rec is not None else ""
            sid, rebuilt_prompt = await self._rebuild_missing_task_session(
                hermes,
                task_id=task_id,
                title=title,
                goal=goal,
                target_model=target_model,
                provider=provider,
                workspace_dir=workspace_dir,
                prior_summary=prior_summary,
            )
            res = await hermes.chat(sid, rebuilt_prompt, model=target_model, provider=provider)
            did_handoff = True
        return res.content, res.model or target_model, res.session_id or sid, did_handoff


def build_hands_plugin_from_env(**overrides: Any) -> HandsPlugin:
    """Create a HandsPlugin instance from environment variables."""
    ws_url, token = resolve_plugin_connection_env("HAKIMI_PLUGIN_HANDS_TOKEN", overrides=overrides)
    kwargs: dict[str, Any] = {
        "ws_url": ws_url,
        "token": token,
        "hermes_url": (os.getenv("HERMES_API_URL") or DEFAULT_HERMES_BASE_URL).strip(),
        "hermes_api_key": (os.getenv("HERMES_API_KEY") or "").strip(),
        "provider": (os.getenv("HERMES_PROVIDER") or DEFAULT_PROVIDER).strip(),
        "model_tiers": _model_tiers_from_env(),
        "task_ttl_seconds": _env_float(
            "HANDS_TASK_TTL_SECONDS", DEFAULT_TASK_TTL_SECONDS, low=300.0, high=7 * 86400.0
        ),
        "max_active_tasks": _env_int(
            "HANDS_MAX_ACTIVE_TASKS", DEFAULT_MAX_ACTIVE_TASKS, low=1, high=20
        ),
        "max_turns_per_session": _env_int(
            "HANDS_MAX_TURNS_PER_SESSION", DEFAULT_MAX_TURNS_PER_SESSION, low=3, high=50
        ),
        "max_concurrent_tasks": _env_int(
            "HANDS_MAX_CONCURRENT_TASKS", DEFAULT_MAX_CONCURRENT_TASKS, low=1, high=6
        ),
        "task_timeout_seconds": _env_float(
            "HANDS_TASK_TIMEOUT_SECONDS", DEFAULT_CHAT_TIMEOUT_SECONDS, low=15.0, high=900.0
        ),
    }
    kwargs.update(overrides)
    return HandsPlugin(**kwargs)


async def main() -> None:
    """Async CLI entrypoint for the Hermes hands remote plugin container."""
    await run_plugin_main(build_hands_plugin_from_env)


if __name__ == "__main__":
    asyncio.run(main())
