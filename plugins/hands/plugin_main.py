"""Standalone hot-plug Hermes Agent world-engine hands plugin."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import secrets
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from hakimi_plugin_sdk import (
    ActionSpec,
    BlobResult,
    HakimiPluginClient,
    PluginRpcError,
    PluginRuntimeConfig,
    resolve_plugin_connection_env,
    run_plugin_main,
)
from hakimi_plugin_sdk.hands_results import annotate_hands_result, hands_failure_flags

from .exchange import (
    MAX_DOC_BYTES,
    ExchangeError,
    HandsExchange,
)
from .hermes_client import (
    DEFAULT_CHAT_TIMEOUT_SECONDS,
    DEFAULT_CONTROL_TIMEOUT_SECONDS,
    DEFAULT_HERMES_BASE_URL,
    HermesApiClient,
    HermesChatResult,
    HermesClientError,
)
from .radar import (
    DEFAULT_RADAR_POLL_SECONDS,
    MANUAL_RUN_COOLDOWN_SECONDS,
    MAX_INTERVAL_MINUTES,
    STAGGER_GAP_SECONDS,
    STATE_RADAR_KV_KEY,
    ScheduleKind,
    TopicRadarStore,
    TopicSubscription,
    compute_content_hash,
    is_no_update_response,
    validate_schedule,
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
    TaskRecord,
    build_handoff_extract_prompt,
    build_handoff_resume_message,
    build_hands_system_prompt,
    build_inbox_attachment_prefix,
    build_topic_turn_message,
    compact_text,
    derive_title,
    detect_sensitive_goal,
    is_group_reply_scope,
    sanitize_reply_scope,
    topic_workspace,
    validate_task_id,
    validate_topic_key,
)

log = logging.getLogger("hakimi_plugin_hands")

STATE_KV_KEY = "hands_sessions_v1"
DEFAULT_MAX_CONCURRENT_TASKS = 2
JANITOR_INTERVAL_SECONDS = 600.0
HANDS_MAX_BLOB_BYTES = 15 * 1024 * 1024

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
            "description": "只可在原会话追问活跃工单，填对应的 task_id，新任务留空",
        },
        "fork_from_task_id": {
            "type": "string",
            "maxLength": 40,
            "default": "",
            "description": "可选：只在原会话从已完成首轮的活跃工单分叉出独立分支",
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

SUBSCRIBE_TOPIC_ACTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["topic_key", "goal"],
    "properties": {
        "topic_key": {
            "type": "string",
            "minLength": 2,
            "maxLength": 32,
            "description": "专题唯一标识（小写字母/数字/-/_，如 arxiv-3d）",
        },
        "goal": {
            "type": "string",
            "minLength": 2,
            "maxLength": 800,
            "description": "周期追踪的公开调研目标与筛选要求（禁含私密记忆或凭证）",
        },
        "title": {
            "type": "string",
            "maxLength": 60,
            "default": "",
            "description": "简短专题名称（可选）",
        },
        "schedule_kind": {
            "type": "string",
            "enum": ["interval", "daily", "weekly"],
            "default": "daily",
            "description": (
                "周期类型：interval=按分钟间隔 / daily=每日定时 / weekly=每周定时（北京时间）"
            ),
        },
        "interval_minutes": {
            "type": "integer",
            "minimum": 0,
            "maximum": MAX_INTERVAL_MINUTES,
            "default": 0,
            "description": "schedule_kind=interval 时的间隔分钟数（60-10080）",
        },
        "run_time": {
            "type": "string",
            "maxLength": 5,
            "default": "09:00",
            "description": "daily/weekly 运行时刻 HH:MM（Asia/Shanghai）",
        },
        "weekday": {
            "type": "integer",
            "minimum": 0,
            "maximum": 6,
            "default": None,
            "description": "schedule_kind=weekly 时的星期几（0=周一..6=周日）",
        },
        "model_tier": {
            "type": "string",
            "enum": ["fast", "standard", "deep", "max"],
            "default": "standard",
            "description": "模型档位：fast / standard / deep / max",
        },
        "run_immediately": {
            "type": "boolean",
            "default": False,
            "description": "订阅后是否立即执行一次巡查",
        },
    },
}

UNSUBSCRIBE_TOPIC_ACTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["topic_key"],
    "properties": {
        "topic_key": {
            "type": "string",
            "minLength": 2,
            "maxLength": 32,
            "description": "要操作的专题标识",
        },
        "action": {
            "type": "string",
            "enum": ["delete", "pause", "resume"],
            "default": "delete",
            "description": "操作类型：delete=删除订阅 / pause=暂停 / resume=恢复",
        },
    },
}

RUN_TOPIC_ACTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["topic_key"],
    "properties": {
        "topic_key": {
            "type": "string",
            "minLength": 2,
            "maxLength": 32,
            "description": "要立即触发一次巡查的已订阅专题标识",
        },
        "override_goal": {
            "type": "string",
            "maxLength": 800,
            "default": "",
            "description": "可选：仅覆盖本轮的临时补充关注点",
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


def _planner_request(params: dict[str, Any]) -> bool:
    # Only the host's action.run envelope identifies the caller. The model
    # controls arguments, and a missing chat destination alone proves nothing.
    return (
        params.get("origin") == "planner"
        and isinstance(params.get("arguments"), dict)
        and not params.get("reply_scope")
    )


def _event_audience(reply_scope: str, planner_owned: bool) -> dict[str, Any]:
    if reply_scope:
        return {"reply_scope": reply_scope}
    return {"planner_owned": True} if planner_owned else {}


def _scope_mismatch(
    params: dict[str, Any], stored_scope: str, *, planner_owned: bool, scope_verified: bool = True
) -> bool:
    """Planner jobs need explicit provenance, including after a plugin restart."""
    if planner_owned or params.get("origin") == "planner":
        return not (
            planner_owned and scope_verified and not stored_scope and _planner_request(params)
        )
    if params.get("origin") != "owner_chat" and not params.get("reply_scope"):
        return False
    if not scope_verified and is_group_reply_scope(stored_scope):
        return True
    scope = sanitize_reply_scope(params.get("reply_scope"))
    return not scope or scope != stored_scope


def _scope_denied() -> dict[str, Any]:
    return {
        "status": "gated_skip",
        "reason": "reply_scope_mismatch",
        "summary": "请回到原会话操作，或在当前会话新建任务。",
        "details": {},
    }


def _topic_outbox_id(topic_key: str) -> str:
    # A crash can roll back the persisted run sequence. A fresh directory keeps
    # that run's files out of a later request, even when the audience changes.
    return f"topic_{topic_key}_{secrets.token_hex(12)}"


class CloseTaskArgs(BaseModel):
    """Strict input validation for `hands.close_task`."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    task_id: str = Field(min_length=2, max_length=40)
    delete_session: bool = False

    @field_validator("task_id")
    @classmethod
    def _clean_task_id(cls, value: str) -> str:
        return validate_task_id(value)


class SubscribeTopicArgs(BaseModel):
    """Strict input validation for `hands.subscribe_topic`."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    topic_key: str = Field(min_length=2, max_length=32)
    goal: str = Field(min_length=2, max_length=800)
    title: str = Field(default="", max_length=60)
    schedule_kind: ScheduleKind = "daily"
    interval_minutes: int = Field(default=0, ge=0, le=MAX_INTERVAL_MINUTES)
    run_time: str = Field(default="09:00", max_length=5)
    weekday: int | None = Field(default=None, ge=0, le=6)
    model_tier: ModelTier = "standard"
    run_immediately: bool = False

    @field_validator("title", "run_time", mode="before")
    @classmethod
    def _none_to_empty_str(cls, value: Any) -> Any:
        return "" if value is None else value

    @field_validator("interval_minutes", mode="before")
    @classmethod
    def _none_to_zero(cls, value: Any) -> Any:
        return 0 if value is None else value

    @field_validator("run_immediately", mode="before")
    @classmethod
    def _none_to_false(cls, value: Any) -> Any:
        return False if value is None else value

    @field_validator("topic_key")
    @classmethod
    def _clean_key(cls, value: str) -> str:
        return validate_topic_key(value)

    @field_validator("goal")
    @classmethod
    def _clean_goal(cls, value: str) -> str:
        cleaned = value.strip()
        if len(cleaned) < 2:
            raise ValueError("goal too short")
        return cleaned


TopicRevision = Annotated[str, Field(pattern=r"^(?:missing|[0-9a-f]{24})$")]


class AdminTopicUpsertArgs(SubscribeTopicArgs):
    """Strict input validation for `hands.topics.upsert` admin RPC."""

    reply_scope: str = Field(default="", max_length=128)
    expected_revision: TopicRevision | None = None
    enabled: bool = True

    @field_validator("reply_scope", mode="before")
    @classmethod
    def _none_scope_to_empty(cls, value: Any) -> Any:
        return "" if value is None else value

    @field_validator("enabled", mode="before")
    @classmethod
    def _none_enabled_to_true(cls, value: Any) -> Any:
        return True if value is None else value


class UnsubscribeTopicArgs(BaseModel):
    """Strict input validation for `hands.unsubscribe_topic`."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    topic_key: str = Field(min_length=2, max_length=32)
    action: Literal["delete", "pause", "resume"] = "delete"

    @field_validator("topic_key")
    @classmethod
    def _clean_key(cls, value: str) -> str:
        return validate_topic_key(value)


class RunTopicArgs(BaseModel):
    """Strict input validation for `hands.run_topic`."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    topic_key: str = Field(min_length=2, max_length=32)
    override_goal: str = Field(default="", max_length=800)

    @field_validator("topic_key")
    @classmethod
    def _clean_key(cls, value: str) -> str:
        return validate_topic_key(value)


class AdminTopicToggleArgs(BaseModel):
    """Strict input validation for `hands.topics.toggle` admin RPC."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    topic_key: str = Field(min_length=2, max_length=32)
    enabled: bool
    expected_revision: TopicRevision | None = None

    @field_validator("topic_key")
    @classmethod
    def _clean_key(cls, value: str) -> str:
        return validate_topic_key(value)


class AdminTopicRunNowArgs(BaseModel):
    """Strict input validation for `hands.topics.run_now` admin RPC."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    topic_key: str = Field(min_length=2, max_length=32)
    force: bool = True
    expected_reply_scope: str | None = Field(default=None, max_length=128)
    expected_planner_owned: bool | None = None
    expected_revision: TopicRevision | None = None

    @field_validator("topic_key")
    @classmethod
    def _clean_key(cls, value: str) -> str:
        return validate_topic_key(value)


class AdminTopicDeleteArgs(BaseModel):
    """Strict input validation for `hands.topics.delete` admin RPC."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    topic_key: str = Field(min_length=2, max_length=32)
    expected_revision: TopicRevision | None = None

    @field_validator("topic_key")
    @classmethod
    def _clean_key(cls, value: str) -> str:
        return validate_topic_key(value)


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


class _RunSuperseded(Exception):
    """The module was switched off or the originating subscription changed before chat."""


@dataclass
class _GoalAttempt:
    """Track the user's actual goal separately from session and handoff requests."""

    started: bool = False
    # A replacement is disposable until its first goal succeeds. On success
    # ownership switches, and only the previous live session needs archiving.
    candidate_sid: str = ""
    retire_sid: str = ""

    def failure(self, code: str) -> tuple[str, dict[str, bool]]:
        flags = hands_failure_flags(code, not_submitted=not self.started)
        if flags.get("not_submitted"):
            return "准备失败，本次任务未提交执行", flags
        if flags.get("result_unconfirmed"):
            return "结果未确认，请先核对执行记录", flags
        return "失败", flags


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
        outbox_dir: str = "",
        inbox_dir: str = "",
        radar_poll_seconds: float = DEFAULT_RADAR_POLL_SECONDS,
        clock: Callable[[], float] = time.time,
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
        self.exchange = HandsExchange(outbox_dir=outbox_dir, inbox_dir=inbox_dir)
        self.radar = TopicRadarStore()
        self._clock = clock
        self._max_concurrent = max(1, min(6, int(max_concurrent_tasks)))
        self._task_timeout = max(15.0, float(task_timeout_seconds))
        self._janitor_interval = max(30.0, float(janitor_interval_seconds))
        self._radar_poll_seconds = max(5.0, float(radar_poll_seconds))
        self._sem = asyncio.Semaphore(self._max_concurrent)
        self._radar_sem = asyncio.Semaphore(1)
        self._state_lock = asyncio.Lock()
        self._save_lock = asyncio.Lock()
        self._loaded_welcome: dict[str, Any] | None = None
        self._saved: dict[str, Any] = {}
        self._unconfirmed: dict[str, deque[dict[str, Any]]] = {}
        self._dirty: set[str] = set()
        # Keep original setup tickets and subscription identities local. A
        # reused task ID or topic key alone cannot authorize a queued result.
        self._planner_results: deque[
            tuple[int, dict[str, Any], TaskRecord | None, TopicSubscription | None]
        ] = deque(maxlen=self._max_concurrent)
        self._disable_seq = 0
        self._task_locks: dict[str, asyncio.Lock] = {}
        self._bg_tasks: dict[str, asyncio.Task[None]] = {}
        self._pending_dispatches: set[str] = set()
        self._running_topics: dict[str, TopicSubscription] = {}
        self._last_manual_topic_run: dict[str, float] = {}
        self._last_radar_launch_at: float = 0.0
        self._janitor_task: asyncio.Task[None] | None = None
        self._radar_task: asyncio.Task[None] | None = None
        self._hermes_online: bool = False
        self._module_enabled: bool = True
        self._state_loaded: bool = False

        config = PluginRuntimeConfig(
            ws_url=ws_url,
            plugin_id="hands",
            token=token,
            display_name="Hermes 世界双手",
            description=(
                "隔离的 Hermes Agent 后台执行器"
                "（调研/资料整理/图表与文档生成/周期专题雷达/附件处理）"
            ),
            scopes=("actions", "sensors"),
            node_region="KR",
            attention_level="LOW",
            capabilities=(
                "context_data",
                "owner_context_only",
                "accepts_turn_attachments",
            ),
        )
        self.client = HakimiPluginClient(
            config,
            actions=[
                ActionSpec(
                    name="hands.dispatch",
                    description=(
                        "当主人要求深度调研、对比分析、多网页资料整理、脚本/数据处理、"
                        "生成图表图片或 PDF/Markdown/HTML/CSV/Excel/压缩包报告、"
                        "分析随消息附带的文件图片或对已有工单追问续查时自动调用"
                        "（异步后台执行，完成后自动发回原群或私聊；禁传私密记忆与凭证）"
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
                    description="查看 Hermes 双手在线状态、活跃工单、周期专题雷达及近期执行结果",
                    arguments={},
                    origins=["admin", "query"],
                    effortful=False,
                    timeout_seconds=15.0,
                    handler=self._handle_list_tasks_action,
                ),
                ActionSpec(
                    name="hands.subscribe_topic",
                    description=(
                        "创建或更新 Hermes 周期专题雷达订阅（按间隔/每日/每周定时巡查公开动态，"
                        "无实质变化自动静默去重，有更新时主动推送到当前会话）"
                    ),
                    arguments=SUBSCRIBE_TOPIC_ACTION_SCHEMA,
                    origins=["planner", "owner_chat", "admin"],
                    effortful=False,
                    timeout_seconds=20.0,
                    handler=self._handle_subscribe_topic_action,
                ),
                ActionSpec(
                    name="hands.unsubscribe_topic",
                    description="删除、暂停或恢复指定的 Hermes 周期专题雷达订阅",
                    arguments=UNSUBSCRIBE_TOPIC_ACTION_SCHEMA,
                    origins=["planner", "owner_chat", "admin"],
                    effortful=False,
                    timeout_seconds=15.0,
                    handler=self._handle_unsubscribe_topic_action,
                ),
                ActionSpec(
                    name="hands.run_topic",
                    description=(
                        "立即手动触发一次指定 Hermes 周期专题雷达巡查（含冷却防抖与无更新静默）"
                    ),
                    arguments=RUN_TOPIC_ACTION_SCHEMA,
                    origins=["planner", "owner_chat", "admin"],
                    effortful=False,
                    timeout_seconds=20.0,
                    handler=self._handle_run_topic_action,
                ),
            ],
            initial_status=self._build_status(),
            configuration_issue=self._config_issue,
            max_blob_bytes=HANDS_MAX_BLOB_BYTES,
        )
        self.client.on_connect(self._on_connect)
        self.client.on_switch(self._on_switch)
        self.client.sensor(self._rpc_sensor_read)
        self.client.register_rpc("context.read", self._rpc_context_read)
        self.client.register_rpc("hands.tasks.list", self._rpc_tasks_list)
        self.client.register_rpc("hands.tasks.close", self._rpc_tasks_close)
        self.client.register_rpc("hands.artifacts.fetch", self._rpc_artifacts_fetch)
        self.client.register_rpc("attachments.stage", self._rpc_attachments_stage)
        self.client.register_rpc("hands.topics.list", self._rpc_topics_list)
        self.client.register_rpc("hands.topics.upsert", self._rpc_topics_upsert)
        self.client.register_rpc("hands.topics.toggle", self._rpc_topics_toggle)
        self.client.register_rpc("hands.topics.run_now", self._rpc_topics_run_now)
        self.client.register_rpc("hands.topics.delete", self._rpc_topics_delete)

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
            "radar_topics": len(self.radar.topics),
            "outbox_enabled": self.exchange.outbox_enabled,
            "inbox_enabled": self.exchange.inbox_enabled,
            "provider": self.store.provider,
            "planning_fingerprint": self.store.planning_fingerprint(
                hermes_online=self._hermes_online, inflight_total=inflight
            ),
        }

    def _state_ready(self) -> bool:
        # The SDK installs a fresh welcome frame before dispatching any RPCs.
        return self._state_loaded and self._loaded_welcome is self.client.welcome_payload

    def _run_generation(self) -> int | None:
        """Capture permission before the first await, including state restoration."""
        if not self.client.module_enabled:
            return None
        # The SDK sees switches while on_connect is still busy. Its latest
        # state takes precedence over stale callbacks for the same disable.
        if self.client.module_disable_seq >= self._disable_seq:
            return self.client.module_disable_seq
        # A switch applied directly has no corresponding SDK frame.
        return self._disable_seq if self._module_enabled else None

    async def _persist_state(self) -> None:
        await self._flush_state(STATE_KV_KEY)

    async def _persist_radar_state(self) -> None:
        await self._flush_state(STATE_RADAR_KV_KEY)

    async def _flush_state(self, changed: str = "") -> None:
        if not self._state_loaded:
            return
        if changed:
            self._dirty.add(changed)
        if not self.client.connected or not self._state_ready():
            return
        # Queue keys, never snapshots. Re-check self._dirty in a loop so a
        # concurrent mark added while state.set was in flight is flushed too.
        async with self._save_lock:
            failed: set[str] = set()
            while True:
                pending_keys = sorted(self._dirty - failed)
                if not pending_keys or not self.client.connected or not self._state_ready():
                    return
                key = pending_keys[0]
                self._dirty.remove(key)
                try:
                    state = self.store if key == STATE_KV_KEY else self.radar
                    payload = state.export_dict()
                    history = self._unconfirmed.setdefault(key, deque(maxlen=8))
                    history.append(payload)
                    await self.client.state_set(key, payload)
                except asyncio.CancelledError:
                    self._dirty.add(key)
                    raise
                except Exception as exc:
                    self._dirty.add(key)
                    failed.add(key)
                    log.warning(
                        "event=hands_state_save_failed key=%s error=%s", key, type(exc).__name__
                    )
                else:
                    self._saved[key] = payload
                    self._unconfirmed.pop(key, None)

    def _can_emit_live_result(self, welcome: dict[str, Any] | None) -> bool:
        return self.client.connected and self._state_ready() and welcome is self._loaded_welcome

    async def _emit_result(
        self,
        welcome: dict[str, Any] | None,
        event_type: str,
        payload: dict[str, Any],
        *,
        disable_seq: int,
        failed_setup: TaskRecord | None = None,
        subscription: TopicSubscription | None = None,
        **details: Any,
    ) -> None:
        if self._run_generation() != disable_seq:
            return
        if (
            subscription is not None
            and self.radar.topics.get(subscription.topic_key) is not subscription
        ):
            return
        if self._can_emit_live_result(welcome):
            try:
                await self.client.emit_world_event(event_type, payload, **details)
            except Exception as exc:
                # One-way send: an exception does not establish non-delivery.
                # Never retry it or turn a completed job into a second failure event.
                log.warning("event=hands_result_send_uncertain error=%s", type(exc).__name__)
            return
        # A chat scope alone cannot prove that the originating account still
        # owns the destination after reconnect. Keep the result in history only.
        if payload.get("planner_owned") is not True or "reply_scope" in payload:
            return
        # Only unsent planner memos can use the original private dedupe key.
        # Do not replay attachments, full reports, or the owner's recap.
        memo = {
            "event_type": event_type,
            "payload": {
                k: payload[k]
                for k in (
                    "task_id",
                    "topic_key",
                    "mode",
                    "scheduled",
                    "error",
                    "not_submitted",
                    "result_unconfirmed",
                    "planner_owned",
                    "due_at",
                    "auto_paused",
                    "consecutive_failures",
                )
                if k in payload
            },
            "business_key": details["business_key"],
            "summary": details["summary"],
            "importance": "high",
            "write_ledger": True,
        }
        self._planner_results.append((disable_seq, memo, failed_setup, subscription))
        await self._flush_planner_results()

    async def _flush_planner_results(self) -> None:
        while self._planner_results and self.client.connected and self._state_ready():
            generation = self._run_generation()
            if generation is None:
                self._planner_results.clear()
                return
            if self._dirty or self._unconfirmed:
                return
            disable_seq, result, failed_setup, subscription = self._planner_results.popleft()
            if disable_seq != generation:
                continue
            payload = result["payload"]
            if self._clock() - payload["due_at"] > self.store.task_ttl_seconds:
                continue
            if payload["task_id"].startswith("radar_"):
                sub = self.radar.topics.get(payload["topic_key"])
                if not (sub and sub is subscription and sub.planner_owned and not sub.reply_scope):
                    continue
                # An automatic pause is itself the failure we must report.
                # A later run or explicit reconfiguration supersedes the alert.
                if payload.get("auto_paused"):
                    if (
                        sub.enabled
                        or sub.last_status != "failed"
                        or sub.last_run_at != payload["due_at"]
                        or sub.consecutive_failures != payload["consecutive_failures"]
                    ):
                        continue
                # An explicit run of an already paused schedule is allowed.
                # A later toggle replaces the subscription checked above.
                elif not sub.enabled and (
                    payload.get("scheduled") is not False or sub.last_run_at != payload["due_at"]
                ):
                    continue
            elif payload.get("mode") == "task":
                task = self.store.active_tasks.get(payload["task_id"])
                if failed_setup is not None:
                    # Never infer ownership from missing state or a reused ID.
                    if (
                        task is not None
                        or result["event_type"] != "hands_task_failed"
                        or failed_setup.task_id != payload["task_id"]
                        or failed_setup.hermes_session_id
                        or self._clock() >= failed_setup.expires_at
                    ):
                        continue
                    task = failed_setup
                if not (
                    task and task.scope_verified and task.planner_owned and not task.reply_scope
                ):
                    continue
            # Pop before sending: losing the connection here is ambiguous too.
            try:
                await self.client.emit_world_event(**result)
            except Exception as exc:
                log.warning("event=hands_result_send_uncertain error=%s", type(exc).__name__)

    async def _push_status_safe(self) -> None:
        if not self.client.connected:
            return
        try:
            await self.client.push_status(
                self._build_status(),
                configuration_issue=self._config_issue,
                current_activity="hands_busy" if self._bg_tasks else None,
            )
        except Exception as exc:
            log.warning("event=hands_push_status_failed error=%s", type(exc).__name__)

    @staticmethod
    async def _retire_session(hermes: HermesApiClient, sid: str, *, delete: bool = False) -> None:
        # A close or shutdown can arrive after completion was published. Let
        # the in-flight cleanup finish under its HTTP timeout before disconnect.
        async def cleanup() -> None:
            with contextlib.suppress(Exception):
                if not delete or not await hermes.delete_session(sid):
                    await hermes.archive_session(sid)

        task = asyncio.create_task(cleanup())
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            await task
            raise

    async def _archive_evicted_sessions(self, evicted: list[tuple[str, str]]) -> None:
        if not evicted:
            return
        for tid, sid in evicted:
            self.exchange.cleanup_task_inbox(tid)
            if self._hermes is None or not sid:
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

    async def _on_switch(self, enabled: bool) -> None:
        self._module_enabled = bool(enabled)
        if not enabled:
            self._disable_seq += 1
            # A newer run may already have queued a memo after the SDK saw
            # re-enablement, before this notification could be delivered.
            while self._planner_results and self._planner_results[0][0] < self._disable_seq:
                self._planner_results.popleft()

    async def _ensure_state_loaded(self) -> None:
        # The SDK starts handling RPCs concurrently with on_connect. Whichever
        # arrives first restores both keys before a new snapshot can replace them.
        if self._state_ready():
            return
        evicted = []
        try:
            async with (
                asyncio.timeout(self.client.config.rpc_timeout),
                self._save_lock,
                self._state_lock,
            ):
                if self._state_ready():
                    return
                welcome = self.client.welcome_payload
                saved = {
                    STATE_KV_KEY: await self.client.state_get(STATE_KV_KEY),
                    STATE_RADAR_KV_KEY: await self.client.state_get(STATE_RADAR_KV_KEY),
                }
                if welcome is not self.client.welcome_payload:
                    raise PluginRpcError("plugin_disconnected")
                # A lost ACK may have committed an earlier in-flight write. Any
                # other change came from a different instance and supersedes us.
                changed = any(
                    value != self._saved.get(key) and value not in self._unconfirmed.get(key, ())
                    for key, value in saved.items()
                )
                if not self._state_loaded or changed:
                    if self._bg_tasks or self._pending_dispatches:
                        raise PluginRpcError("hands_unavailable")
                    evicted = self._restore_state(saved[STATE_KV_KEY], saved[STATE_RADAR_KV_KEY])
                    self._dirty.clear()
                    self._planner_results.clear()
                self._saved = saved
                self._unconfirmed.clear()
                self._loaded_welcome = welcome
                self._state_loaded = True
        except Exception as exc:
            log.warning("event=hands_state_load_failed error=%s", type(exc).__name__)
            raise PluginRpcError("hands_unavailable") from exc
        await self._flush_state(STATE_KV_KEY if evicted else "")
        await self._flush_planner_results()
        if evicted:
            await self._archive_evicted_sessions(evicted)

    def _restore_state(self, saved: Any, saved_radar: Any) -> list[tuple[str, str]]:
        # Decode both keys before replacing either live registry.
        if any(item is not None and not isinstance(item, dict) for item in (saved, saved_radar)):
            raise ValueError("invalid hands state")
        sessions, radar = self.store, self.radar
        if saved is not None or self._state_loaded:
            sessions = replace(
                self.store, active_tasks={}, topics={}, recent_completed=[], run_seq=0
            )
            sessions.load_from_dict(saved)
        if saved_radar is not None or self._state_loaded:
            radar = replace(self.radar, topics={})
            radar.load_from_dict(saved_radar)
        evicted = sessions.expire_and_prune(self._clock())
        self.store, self.radar = sessions, radar
        return evicted

    async def _on_connect(self, welcome: dict[str, Any] | None = None) -> None:
        if isinstance(welcome, dict) and "enabled" in welcome:
            await self._on_switch(bool(welcome["enabled"]))
        # Retry on the next request or radar poll, even without another reconnect.
        with contextlib.suppress(PluginRpcError):
            if self._state_ready():
                await self._flush_state()
                await self._flush_planner_results()
            else:
                await self._ensure_state_loaded()
        await self._refresh_hermes_health()
        await self._push_status_safe()
        if self._janitor_task is None or self._janitor_task.done():
            self._janitor_task = asyncio.create_task(self._janitor_loop(), name="hands-janitor")
        if self._radar_task is None or self._radar_task.done():
            self._radar_task = asyncio.create_task(self._radar_loop(), name="hands-radar")

    async def _prune_idle_tasks(self, now: float) -> bool:
        # A subsequent resume/fork validation may exit early. Finish pruning
        # independently so removed tasks cannot escape persistence and cleanup.
        async with self._state_lock:
            evicted = self.store.expire_and_prune(now)
        if evicted:
            await self._persist_state()
            await self._archive_evicted_sessions(evicted)
        return bool(evicted)

    async def _janitor_loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(self._janitor_interval)
                if not self._state_ready():
                    continue
                now = self._clock()
                evicted = await self._prune_idle_tasks(now)
                active_ids = set(self.store.active_tasks)
                self.exchange.prune_expired(now=now, active_task_ids=active_ids)
                prev_online = self._hermes_online
                await self._refresh_hermes_health()
                if evicted or self._hermes_online != prev_online:
                    await self._push_status_safe()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("event=hands_janitor_error error=%s", type(exc).__name__)

    async def _radar_loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(self._radar_poll_seconds)
                await self._flush_state()
                await self._flush_planner_results()
                await self._tick_radar(now=self._clock())
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("event=hands_radar_tick_error error=%s", type(exc).__name__)

    async def _tick_radar(self, *, now: float | None = None) -> str | None:
        """Inspect due Topic Radar subscriptions and launch at most one respecting fairness caps."""
        disable_seq = self._run_generation()
        if disable_seq is None or not self.client.connected or self._hermes is None:
            return None
        await self._ensure_state_loaded()
        ts = self._clock() if now is None else float(now)
        async with self._state_lock:
            if self._run_generation() != disable_seq or self._running_topics:
                return None
            inflight = len(self._bg_tasks) + len(self._pending_dispatches)
            # Reserve at least 1 interactive slot when max_concurrent >= 2.
            radar_limit = max(1, self._max_concurrent - 1) if self._max_concurrent >= 2 else 1
            if inflight >= radar_limit:
                return None
            if (ts - self._last_radar_launch_at) < STAGGER_GAP_SECONDS:
                return None
            due = self.radar.due_topics(ts)
            if not due:
                return None
            sub = due[0]
            topic_key = sub.topic_key
            self._last_radar_launch_at = ts

        launched = await self._launch_radar_topic_run(
            topic_key, manual=False, force=False, now=ts, expected=sub, disable_seq=disable_seq
        )
        return topic_key if launched[0] else None

    async def start(self) -> None:
        await self.client.start()

    async def run_forever(self) -> None:
        await self.client.run_forever()

    async def close(self) -> None:
        await self.stop()

    async def stop(self) -> None:
        for bg_loop in (self._janitor_task, self._radar_task):
            if bg_loop is not None and not bg_loop.done():
                bg_loop.cancel()
                try:
                    await bg_loop
                except asyncio.CancelledError:
                    if not bg_loop.cancelled():
                        raise
        for task in list(self._bg_tasks.values()):
            if not task.done():
                task.cancel()
        if self._bg_tasks:
            await asyncio.gather(*self._bg_tasks.values(), return_exceptions=True)
            self._bg_tasks.clear()
        self._running_topics.clear()
        if (self._dirty or self._unconfirmed) and self.client.connected:
            with contextlib.suppress(PluginRpcError):
                await self._ensure_state_loaded()
                await self._flush_state()
        await self.client.stop()
        if self._hermes is not None:
            await self._hermes.aclose()

    async def _rpc_sensor_read(self, _params: dict[str, Any]) -> dict[str, Any]:
        await self._ensure_state_loaded()
        return {
            "summary": self.store.sensor_summary(
                hermes_online=self._hermes_online,
                inflight_total=len(self._bg_tasks),
                radar_count=len(self.radar.topics),
            )
        }

    async def _rpc_context_read(self, params: dict[str, Any]) -> dict[str, Any]:
        # The planner already gets live counts from sensor.read. Task details
        # and long-lived result history are for the verified owner's chat.
        # Older hosts omit audience on authenticated context reads.
        if params.get("audience") not in (None, "owner_private"):
            return {}
        await self._ensure_state_loaded()
        raw_limit = params.get("limit", 4)
        limit = (
            int(raw_limit) if isinstance(raw_limit, int) and not isinstance(raw_limit, bool) else 4
        )
        raw_now = params.get("now")
        now = (
            float(raw_now)
            if isinstance(raw_now, int | float) and not isinstance(raw_now, bool)
            else self._clock()
        )
        payload = self.store.active_context_payload(now=now, limit=limit)
        if self.radar.topics:
            payload["radar_topics"] = self.radar.context_items(limit=6)
        return payload

    def _topic_view(self, sub: TopicSubscription) -> dict[str, Any]:
        active = self._running_topics.get(sub.topic_key)
        row = sub.to_dict(running=active is sub)
        if active is not None and active is not sub:
            # The key is still busy but the old run cannot deliver for this revision.
            row["previous_run_active"] = True
        annotate_hands_result(row)
        return row

    def _radar_topics_dicts(self) -> list[dict[str, Any]]:
        return [self._topic_view(sub) for sub in self.radar.ordered_topics()]

    def _snapshot_dict(self) -> dict[str, Any]:
        snapshot = {
            "hermes_online": self._hermes_online,
            "configuration_issue": self._config_issue,
            "inflight_runs": len(self._bg_tasks),
            "max_concurrent_tasks": self._max_concurrent,
            "max_active_tasks": self.store.max_active_tasks,
            "provider": self.store.provider,
            "model_tiers": dict(self.store.model_tiers),
            "outbox_enabled": self.exchange.outbox_enabled,
            "inbox_enabled": self.exchange.inbox_enabled,
            "active_tasks": [rec.to_dict() for rec in self.store.ordered_active_tasks()],
            "topics": [rec.to_dict() for rec in self.store.ordered_topics()],
            "radar_topics": self._radar_topics_dicts(),
            "recent_completed": [rec.to_dict() for rec in self.store.recent_completed],
        }
        for key in ("active_tasks", "recent_completed", "radar_topics"):
            for row in snapshot[key]:
                annotate_hands_result(row)
        return snapshot

    async def _rpc_tasks_list(self, _params: dict[str, Any]) -> dict[str, Any]:
        await self._ensure_state_loaded()
        snap = self._snapshot_dict()
        snap["topic_preconditions"] = True
        for row in snap["radar_topics"]:
            row["edit_revision"] = self.radar.topics[row["topic_key"]].edit_revision()
        return snap

    async def _handle_list_tasks_action(self, _params: dict[str, Any]) -> dict[str, Any]:
        await self._ensure_state_loaded()
        snap = self._snapshot_dict()
        return {
            "status": "done",
            "reason": "ok",
            "summary": self.store.sensor_summary(
                hermes_online=self._hermes_online,
                inflight_total=len(self._bg_tasks),
                radar_count=len(self.radar.topics),
            ),
            "details": snap,
        }

    async def _rpc_artifacts_fetch(self, params: dict[str, Any]) -> BlobResult:
        raw_id = params.get("artifact_id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            raise PluginRpcError("artifact_not_found", "missing artifact_id")
        try:
            art, raw = await asyncio.to_thread(
                self.exchange.read_artifact, raw_id, now=self._clock()
            )
        except ExchangeError as exc:
            raise PluginRpcError(exc.code, exc.detail) from None
        if len(raw) > MAX_DOC_BYTES:
            raise PluginRpcError("file_too_large", "artifact exceeds max document bytes")
        return BlobResult(
            data={
                "artifact_id": art.artifact_id,
                "filename": art.filename,
                "mime_type": art.mime_type,
                "kind": art.kind,
                "byte_size": art.byte_size,
            },
            blob=raw,
            mime_type=art.mime_type,
            filename=art.filename,
        )

    async def _rpc_attachments_stage(self, params: dict[str, Any]) -> dict[str, Any]:
        blob = params.get("blob")
        if not isinstance(blob, (bytes, bytearray)):
            raise PluginRpcError("invalid_attachment_payload", "missing blob bytes")
        batch_id = str(params.get("batch_id") or "")
        filename = str(params.get("filename") or "")
        if not filename and isinstance(params.get("blob_meta"), dict):
            filename = str(params["blob_meta"].get("filename") or "")
        mime_type = str(params.get("mime_type") or "")
        if not mime_type and isinstance(params.get("blob_meta"), dict):
            mime_type = str(params["blob_meta"].get("mime_type") or "")
        kind = str(params.get("kind") or "file")
        raw_index = params.get("index", 0)
        if isinstance(raw_index, bool) or not isinstance(raw_index, int):
            raise PluginRpcError("invalid_attachment_index", "index must be integer")
        try:
            staged = await asyncio.to_thread(
                self.exchange.stage_inbox_attachment,
                batch_id=batch_id,
                filename=filename,
                raw=bytes(blob),
                mime_type=mime_type,
                kind=kind,
                index=raw_index,
                now=self._clock(),
            )
        except ExchangeError as exc:
            raise PluginRpcError(exc.code, exc.detail) from None
        return {
            "ok": True,
            "batch_id": batch_id.strip(),
            "filename": staged.filename,
            "kind": staged.kind,
            "mime_type": staged.mime_type,
            "byte_size": staged.byte_size,
        }

    async def _rpc_topics_list(self, _params: dict[str, Any]) -> dict[str, Any]:
        await self._ensure_state_loaded()
        rows = self._radar_topics_dicts()
        for row in rows:
            sub = self.radar.topics.get(row["topic_key"])
            if sub is not None:
                row["edit_revision"] = sub.edit_revision()
        return {"radar_topics": rows}

    def _check_topic_revision(self, key: str, expected: str | None) -> None:
        if expected is not None:
            existing = self.radar.topics.get(key)
            actual = existing.edit_revision() if existing else "missing"
            if expected != actual:
                raise PluginRpcError("topic_changed", "topic configuration changed")

    async def _rpc_topics_upsert(self, params: dict[str, Any]) -> dict[str, Any]:
        disable_seq = self._run_generation()
        await self._ensure_state_loaded()
        try:
            args = AdminTopicUpsertArgs.model_validate(params)
        except ValidationError as exc:
            raise PluginRpcError("invalid_admin_input", "invalid topic upsert params") from exc
        leak_code = detect_sensitive_goal(args.goal) or detect_sensitive_goal(args.title)
        if leak_code is not None:
            raise PluginRpcError("sensitive_goal_blocked", leak_code)
        try:
            validate_schedule(
                args.schedule_kind,
                interval_minutes=args.interval_minutes,
                run_time=args.run_time,
                weekday=args.weekday,
            )
        except ValueError as exc:
            raise PluginRpcError("invalid_schedule", str(exc)) from exc

        now = self._clock()
        async with self._state_lock:
            self._check_topic_revision(args.topic_key, args.expected_revision)
            try:
                sub = self.radar.upsert(
                    topic_key=args.topic_key,
                    goal=args.goal,
                    title=args.title,
                    schedule_kind=args.schedule_kind,
                    interval_minutes=args.interval_minutes,
                    run_time=args.run_time,
                    weekday=args.weekday,
                    model_tier=args.model_tier,
                    reply_scope=args.reply_scope,
                    enabled=args.enabled,
                    now=now,
                )
            except ValueError as exc:
                msg = str(exc)
                code = "topic_limit_reached" if "max radar topics" in msg else "invalid_admin_input"
                raise PluginRpcError(code, msg) from exc
            topic_dict = self._topic_view(sub)
            topic_dict["edit_revision"] = sub.edit_revision()
        await self._persist_radar_state()
        await self._push_status_safe()

        if not args.run_immediately:
            return {"ok": True, "topic": topic_dict}
        if args.enabled:
            queued, reason = await self._launch_radar_topic_run(
                args.topic_key,
                manual=True,
                force=True,
                now=now,
                expected=sub,
                disable_seq=disable_seq,
            )
            topic_dict = self._topic_view(sub)
            topic_dict["edit_revision"] = sub.edit_revision()
        else:
            queued, reason = False, "topic_paused"
        return {"ok": True, "topic": topic_dict, "queued": queued, "reason": reason}

    async def _rpc_topics_toggle(self, params: dict[str, Any]) -> dict[str, Any]:
        await self._ensure_state_loaded()
        try:
            args = AdminTopicToggleArgs.model_validate(params)
        except ValidationError as exc:
            raise PluginRpcError("invalid_admin_input", "invalid topic toggle params") from exc
        now = self._clock()
        async with self._state_lock:
            self._check_topic_revision(args.topic_key, args.expected_revision)
            current = self.radar.topics.get(args.topic_key)
            if args.enabled and current is not None and current.sensitive_reason():
                raise PluginRpcError("sensitive_goal_blocked")
            sub = self.radar.toggle(args.topic_key, enabled=args.enabled, now=now)
            if sub is None:
                raise PluginRpcError("topic_not_found", f"unknown topic {args.topic_key}")
            topic_dict = self._topic_view(sub)
            topic_dict["edit_revision"] = sub.edit_revision()
        await self._persist_radar_state()
        await self._push_status_safe()
        return {"ok": True, "topic": topic_dict}

    async def _rpc_topics_run_now(self, params: dict[str, Any]) -> dict[str, Any]:
        disable_seq = self._run_generation()
        await self._ensure_state_loaded()
        try:
            args = AdminTopicRunNowArgs.model_validate(params)
        except ValidationError as exc:
            raise PluginRpcError("invalid_admin_input", "invalid topic run_now params") from exc
        self._check_topic_revision(args.topic_key, args.expected_revision)
        expected = self.radar.topics.get(args.topic_key)
        if expected is None:
            raise PluginRpcError("topic_not_found", f"unknown topic {args.topic_key}")
        # These are preconditions only. A stale preview button must not
        # become a live delivery after an edit in this or another tab.
        if (
            args.expected_reply_scope is not None
            and args.expected_reply_scope != expected.reply_scope
        ) or (
            args.expected_planner_owned is not None
            and args.expected_planner_owned != expected.planner_owned
        ):
            return {"ok": True, "queued": False, "reason": "topic_changed"}
        queued, reason = await self._launch_radar_topic_run(
            args.topic_key,
            manual=True,
            force=args.force,
            expected=expected,
            now=self._clock(),
            disable_seq=disable_seq,
        )
        if reason == "sensitive_goal_blocked":
            raise PluginRpcError(reason)
        async with self._state_lock:
            sub = self.radar.topics.get(args.topic_key)
            if sub is None:
                raise PluginRpcError("topic_not_found", f"unknown topic {args.topic_key}")
            topic_dict = self._topic_view(sub)
            topic_dict["edit_revision"] = sub.edit_revision()
        return {"ok": True, "topic": topic_dict, "queued": queued, "reason": reason}

    async def _rpc_topics_delete(self, params: dict[str, Any]) -> dict[str, Any]:
        await self._ensure_state_loaded()
        try:
            args = AdminTopicDeleteArgs.model_validate(params)
        except ValidationError as exc:
            raise PluginRpcError("invalid_admin_input", "invalid topic delete params") from exc
        async with self._state_lock:
            self._check_topic_revision(args.topic_key, args.expected_revision)
            deleted = self.radar.delete(args.topic_key)
        if deleted:
            await self._persist_radar_state()
            await self._push_status_safe()
        return {"ok": True, "deleted": deleted}

    async def _handle_subscribe_topic_action(self, params: dict[str, Any]) -> dict[str, Any]:
        disable_seq = self._run_generation()
        await self._ensure_state_loaded()
        raw_args = params.get("arguments") if isinstance(params.get("arguments"), dict) else params
        try:
            args = SubscribeTopicArgs.model_validate(raw_args)
        except ValidationError as exc:
            raise PluginRpcError(
                "invalid_action_arguments", "invalid subscribe_topic args"
            ) from exc

        leak_code = detect_sensitive_goal(args.goal) or detect_sensitive_goal(args.title)
        if leak_code is not None:
            return {
                "status": "gated_skip",
                "reason": "sensitive_goal_blocked",
                "summary": "专题标题或目标疑似包含敏感凭证或密钥，已拦截未保存",
                "details": {"blocked_pattern": leak_code},
            }
        try:
            validate_schedule(
                args.schedule_kind,
                interval_minutes=args.interval_minutes,
                run_time=args.run_time,
                weekday=args.weekday,
            )
        except ValueError as exc:
            return {
                "status": "gated_skip",
                "reason": "invalid_schedule",
                "summary": f"定时规则无效：{exc}",
                "details": {},
            }

        now = self._clock()
        reply_scope = sanitize_reply_scope(params.get("reply_scope"))
        if params.get("origin") == "owner_chat" and not reply_scope:
            return _scope_denied()
        async with self._state_lock:
            current = self.radar.topics.get(args.topic_key)
            if current is not None and _scope_mismatch(
                params, current.reply_scope, planner_owned=current.planner_owned
            ):
                return _scope_denied()
            try:
                sub = self.radar.upsert(
                    topic_key=args.topic_key,
                    goal=args.goal,
                    title=args.title,
                    schedule_kind=args.schedule_kind,
                    interval_minutes=args.interval_minutes,
                    run_time=args.run_time,
                    weekday=args.weekday,
                    model_tier=args.model_tier,
                    reply_scope=reply_scope or None,
                    planner_owned=_planner_request(params),
                    enabled=True,
                    now=now,
                )
            except ValueError as exc:
                msg = str(exc)
                reason = (
                    "topic_limit_reached" if "max radar topics" in msg else "topic_limit_or_budget"
                )
                return {
                    "status": "gated_skip",
                    "reason": reason,
                    "summary": f"无法创建专题订阅：{msg}",
                    "details": {},
                }
            topic_dict = self._topic_view(sub)
        await self._persist_radar_state()
        await self._push_status_safe()

        queued = False
        run_reason = ""
        if args.run_immediately:
            queued, run_reason = await self._launch_radar_topic_run(
                args.topic_key,
                manual=True,
                force=False,
                request=params,
                now=now,
                expected=sub,
                disable_seq=disable_seq,
            )
            topic_dict = self._topic_view(sub)
        details = {"topic": topic_dict, "queued": queued}
        schedule = "到点会自动巡查并在有新进展时汇报"
        if args.run_immediately and not queued:
            details["run_reason"] = run_reason
            schedule = "本次即时巡查未入队"
        elif topic_dict.get("previous_run_active"):
            schedule = "旧巡查结果不适用于新配置，新配置将在下个周期生效"
        return {
            "status": "done",
            "reason": "subscribed",
            "summary": (
                f"已订阅专题雷达「{sub.title}」（{sub.topic_key}），"
                + ("并已触发首次后台巡查" if queued else schedule)
            ),
            "details": details,
        }

    async def _handle_unsubscribe_topic_action(self, params: dict[str, Any]) -> dict[str, Any]:
        await self._ensure_state_loaded()
        raw_args = params.get("arguments") if isinstance(params.get("arguments"), dict) else params
        try:
            args = UnsubscribeTopicArgs.model_validate(raw_args)
        except ValidationError as exc:
            raise PluginRpcError(
                "invalid_action_arguments", "invalid unsubscribe_topic args"
            ) from exc

        now = self._clock()
        async with self._state_lock:
            current = self.radar.topics.get(args.topic_key)
            if current is not None and _scope_mismatch(
                params, current.reply_scope, planner_owned=current.planner_owned
            ):
                return _scope_denied()
            if args.action == "delete":
                deleted = self.radar.delete(args.topic_key)
                if not deleted:
                    return {
                        "status": "gated_skip",
                        "reason": "topic_not_found",
                        "summary": f"未找到专题订阅 {args.topic_key}",
                        "details": {"topic_key": args.topic_key},
                    }
                verb = "已删除"
                topic_dict: dict[str, Any] | None = None
            else:
                want_enabled = args.action == "resume"
                if want_enabled and current is not None and current.sensitive_reason():
                    return {
                        "status": "gated_skip",
                        "reason": "sensitive_goal_blocked",
                        "summary": "专题疑似包含敏感凭证，请更新专题后再恢复",
                        "details": {"topic_key": args.topic_key},
                    }
                sub = self.radar.toggle(args.topic_key, enabled=want_enabled, now=now)
                if sub is None:
                    return {
                        "status": "gated_skip",
                        "reason": "topic_not_found",
                        "summary": f"未找到专题订阅 {args.topic_key}",
                        "details": {"topic_key": args.topic_key},
                    }
                verb = "已恢复" if want_enabled else "已暂停"
                topic_dict = self._topic_view(sub)
        await self._persist_radar_state()
        await self._push_status_safe()
        return {
            "status": "done",
            "reason": args.action,
            "summary": f"{verb}专题雷达 {args.topic_key}",
            "details": {"topic_key": args.topic_key, "action": args.action, "topic": topic_dict},
        }

    async def _handle_run_topic_action(self, params: dict[str, Any]) -> dict[str, Any]:
        disable_seq = self._run_generation()
        await self._ensure_state_loaded()
        raw_args = params.get("arguments") if isinstance(params.get("arguments"), dict) else params
        try:
            args = RunTopicArgs.model_validate(raw_args)
        except ValidationError as exc:
            raise PluginRpcError("invalid_action_arguments", "invalid run_topic args") from exc

        if args.override_goal:
            leak_code = detect_sensitive_goal(args.override_goal)
            if leak_code is not None:
                return {
                    "status": "gated_skip",
                    "reason": "sensitive_goal_blocked",
                    "summary": "补充关注点疑似包含敏感凭证或密钥，已拦截",
                    "details": {"blocked_pattern": leak_code},
                }
        if args.topic_key not in self.radar.topics:
            return {
                "status": "gated_skip",
                "reason": "topic_not_found",
                "summary": f"未找到已订阅的专题 {args.topic_key}",
                "details": {"topic_key": args.topic_key},
            }

        force = str(params.get("origin") or "") == "admin"
        queued, reason = await self._launch_radar_topic_run(
            args.topic_key,
            manual=True,
            force=force,
            override_goal=args.override_goal,
            request=params,
            disable_seq=disable_seq,
            now=self._clock(),
        )
        if not queued:
            return {
                "status": "gated_skip",
                "reason": reason,
                "summary": f"专题 {args.topic_key} 暂未触发（{reason}）",
                "details": {"topic_key": args.topic_key, "queued": False},
            }
        return {
            "status": "done",
            "reason": "queued",
            "summary": f"已触发专题雷达 {args.topic_key} 后台巡查，若有新进展会自动汇报",
            "details": {"topic_key": args.topic_key, "queued": True},
        }

    async def _launch_radar_topic_run(
        self,
        topic_key: str,
        *,
        manual: bool,
        force: bool,
        disable_seq: int | None,
        override_goal: str = "",
        request: dict[str, Any] | None = None,
        now: float | None = None,
        expected: TopicSubscription | None = None,
    ) -> tuple[bool, str]:
        ts = self._clock() if now is None else float(now)
        async with self._state_lock:
            if disable_seq is None or self._run_generation() != disable_seq:
                return False, "plugin_disabled"
            if self._hermes is None:
                return False, self._config_issue or "hermes_unconfigured"
            sub = self.radar.topics.get(topic_key)
            if sub is None:
                return False, "topic_not_found"
            if expected is not None and sub is not expected:
                return False, "topic_changed"
            if not manual and not sub.enabled:
                return False, "topic_paused"
            if request is not None and _scope_mismatch(
                request, sub.reply_scope, planner_owned=sub.planner_owned
            ):
                return False, "reply_scope_mismatch"
            if sub.sensitive_reason():
                return False, "sensitive_goal_blocked"
            active = self._running_topics.get(topic_key)
            if active is not None:
                return False, "topic_already_running" if active is sub else "previous_run_active"
            if manual and not force:
                last_m = self._last_manual_topic_run.get(topic_key, 0.0)
                if last_m > 0.0 and (ts - last_m) < MANUAL_RUN_COOLDOWN_SECONDS:
                    return False, "topic_cooldown"
            inflight = len(self._bg_tasks) + len(self._pending_dispatches)
            if inflight >= self._max_concurrent:
                return False, "hands_busy"
            run_seq = self.store.next_run_seq()
            run_task_id = f"radar_{topic_key}_{run_seq}"
            self._running_topics[topic_key] = sub
            self._pending_dispatches.add(run_task_id)
            title = sub.title
            goal = (
                f"{sub.goal}\n\n[本轮补充关注]\n{override_goal.strip()}"
                if override_goal.strip()
                else sub.goal
            )
            model_tier = sub.model_tier
            target_model = self.store.resolve_model(model_tier)

        try:
            bg = asyncio.create_task(
                self._execute_radar_run(
                    run_task_id=run_task_id,
                    run_seq=run_seq,
                    topic_key=topic_key,
                    title=title,
                    goal=goal,
                    model_tier=model_tier,
                    target_model=target_model,
                    subscription=sub,
                    manual=manual,
                    disable_seq=disable_seq,
                    notify_planner=sub.planner_owned
                    and (not manual or (request is not None and _planner_request(request))),
                ),
                name=f"hands-radar-{topic_key}-{run_seq}",
            )
            self._bg_tasks[run_task_id] = bg
        except Exception:
            self._running_topics.pop(topic_key, None)
            raise
        finally:
            self._pending_dispatches.discard(run_task_id)
        await self._push_status_safe()
        return True, "queued"

    async def _execute_radar_run(
        self,
        *,
        run_task_id: str,
        run_seq: int,
        topic_key: str,
        title: str,
        goal: str,
        model_tier: ModelTier,
        target_model: str,
        subscription: TopicSubscription,
        manual: bool,
        disable_seq: int,
        notify_planner: bool,
    ) -> None:
        assert self._hermes is not None
        hermes = self._hermes
        ephemeral_sid = ""
        welcome = self._loaded_welcome
        reply_scope = subscription.reply_scope
        # An admin inspection of a planner subscription has its own one-shot
        # workspace. Its result must never become the planner's previous brief,
        # advance its schedule, silence the next alert or pause the subscription.
        preview = subscription.planner_owned and not notify_planner
        prior_hash = "" if preview else subscription.last_content_hash
        prior_notified_at = subscription.last_notified_at
        prior_status = subscription.last_status
        started_at = self._clock()
        attempt = _GoalAttempt()
        outbox_task_id = _topic_outbox_id(topic_key)
        outbox_dir = (
            self.exchange.hermes_outbox_path(outbox_task_id, run_seq)
            if self.exchange.outbox_enabled
            else ""
        )

        def same_subscription() -> bool:
            return self.radar.topics.get(topic_key) is subscription

        def current() -> bool:
            return self._run_generation() == disable_seq and same_subscription()

        def can_notify() -> bool:
            # Only the original connection can carry a directed or admin chat result.
            # Planner memos have their own private reconnect path.
            return current() and (notify_planner or self._can_emit_live_result(welcome))

        try:
            sem_ctx = self._radar_sem if not manual else contextlib.nullcontext()
            async with sem_ctx, self._sem:
                if self.client.connected:
                    with contextlib.suppress(Exception):
                        await self.client.report_activity(
                            "Hermes 专题巡查",
                            kind="hands",
                            active=True,
                        )
                if not current():
                    return
                result_text, effective_model, new_sid, _ = await asyncio.wait_for(
                    self._run_hermes_session(
                        hermes=hermes,
                        current=current,
                        attempt=attempt,
                        task_id=outbox_task_id if preview else run_task_id,
                        run_seq=run_seq,
                        title=title,
                        goal=goal,
                        mode="oneshot" if preview else "topic",
                        target_model=target_model,
                        resumed=False,
                        fork_source_session="",
                        topic_key=topic_key,
                        outbox_dir=outbox_dir,
                        scheduled_radar=not preview,
                        prior_topic_summary="" if preview else subscription.last_summary,
                        recheck_unsent=(
                            not preview
                            and prior_status == "updated"
                            and subscription.last_run_at > prior_notified_at
                        ),
                        reply_scope=reply_scope,
                        planner_owned=notify_planner,
                    ),
                    timeout=self._task_timeout,
                )
                ephemeral_sid = new_sid
                now = self._clock()
                artifacts = await asyncio.to_thread(
                    self.exchange.scan_outbox, outbox_task_id, run_seq, now=now
                )

                silent_no_update = is_no_update_response(result_text)
                content_hash = "" if silent_no_update else compute_content_hash(result_text)
                if (
                    not silent_no_update
                    and not artifacts
                    and content_hash
                    and prior_hash
                    and content_hash == prior_hash
                    and prior_status in {"updated", "no_update"}
                ):
                    silent_no_update = True

                self._hermes_online = True
                if silent_no_update:
                    async with self._state_lock:
                        if preview or not same_subscription():
                            return
                        self.radar.record_success(
                            topic_key,
                            updated=False,
                            summary="",
                            content_hash=prior_hash,
                            now=now,
                        )
                    await self._persist_radar_state()
                    return

                summary = compact_text(result_text or "专题巡查有新进展", 260)
                report_text = (result_text or summary)[:3800]
                async with self._state_lock:
                    # A sent turn settles its original schedule even if the module
                    # stopped. A pause, edit or deletion supersedes that schedule.
                    if not same_subscription():
                        return
                    if not preview:
                        self.radar.record_success(
                            topic_key,
                            updated=True,
                            summary=summary,
                            notified=False,
                            now=now,
                        )
                        topic = self.store.record_topic_run(
                            topic_key=topic_key,
                            reply_scope=reply_scope,
                            planner_owned=notify_planner,
                            title=title,
                            summary=summary,
                            model=effective_model or target_model,
                            now=now,
                        )
                    self.store.record_completed(
                        task_id=run_task_id,
                        title=title,
                        mode="topic",
                        ok=True,
                        now=now,
                        summary=summary,
                        model=effective_model or target_model,
                        artifact_count=len(artifacts),
                    )
                if not preview:
                    await self._persist_radar_state()
                await self._persist_state()

                if not can_notify():
                    return
                if self.client.connected or notify_planner:
                    payload: dict[str, Any] = {
                        "task_id": run_task_id,
                        "topic_key": topic_key,
                        "title": title,
                        "mode": "topic",
                        "scheduled": not manual,
                        "model": effective_model or target_model,
                        "model_tier": model_tier,
                        "due_at": now,
                        "result_excerpt": compact_text(result_text, 600),
                        **_event_audience(reply_scope, notify_planner),
                    }
                    if not preview:
                        payload["state_path"] = topic.state_path
                    if artifacts:
                        payload["artifacts"] = [art.to_event_dict() for art in artifacts]
                    # A concurrent toggle copies the subscription. Only let
                    # it inherit dedupe state once the send is being attempted.
                    if not preview:
                        subscription.mark_notified(now, content_hash)
                    try:
                        await self._emit_result(
                            welcome,
                            "hands_topic_updated",
                            payload,
                            disable_seq=disable_seq,
                            subscription=subscription,
                            importance="high",
                            business_key=f"hands:topic:{topic_key}:{run_seq}",
                            summary=f"Hermes 专题雷达「{title}」（{topic_key}）有新进展：{summary}",
                            report_text=report_text,
                            owner_recap=not is_group_reply_scope(reply_scope),
                            chronicle_topic=f"专题雷达:{title}",
                            chronicle_tags=["hands", "radar", topic_key[:24]],
                            write_ledger=True,
                        )
                    finally:
                        if not preview:
                            await self._persist_radar_state()
        except _RunSuperseded:
            return
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            err_code = (
                exc.code
                if isinstance(exc, HermesClientError)
                else ("hermes_timeout" if isinstance(exc, TimeoutError) else type(exc).__name__)
            )
            log.warning("event=hands_radar_run_failed topic=%s code=%s", topic_key, err_code)
            if err_code in {"hermes_unreachable", "hermes_auth_failed"}:
                self._hermes_online = False
            now = self._clock()
            async with self._state_lock:
                if not same_subscription() or (not attempt.started and not current()):
                    return
                outcome, flags = attempt.failure(err_code)
                auto_paused = False
                if not preview:
                    _, auto_paused = self.radar.record_failure(
                        topic_key, error=err_code, now=now, not_submitted=not attempt.started
                    )
                self.store.record_completed(
                    task_id=run_task_id,
                    title=title,
                    mode="topic",
                    ok=False,
                    now=now,
                    error=err_code,
                    not_submitted=not attempt.started,
                    model=target_model,
                )
                fail_count = 0 if preview else subscription.consecutive_failures
            if not preview:
                await self._persist_radar_state()
            await self._persist_state()
            if current() and (self.client.connected or notify_planner) and (auto_paused or manual):
                with contextlib.suppress(Exception):
                    fail_payload: dict[str, Any] = {
                        "task_id": run_task_id,
                        "topic_key": topic_key,
                        "title": title,
                        "mode": "topic",
                        "scheduled": not manual,
                        "error": err_code,
                        **flags,
                        "consecutive_failures": fail_count,
                        "auto_paused": auto_paused,
                        "due_at": now,
                        **_event_audience(reply_scope, notify_planner),
                    }
                    pause_note = "（连续未取得结果，已自动暂停）" if auto_paused else ""
                    await self._emit_result(
                        welcome,
                        "hands_task_failed",
                        fail_payload,
                        disable_seq=disable_seq,
                        subscription=subscription,
                        importance="high",
                        business_key=f"hands:topic_fail:{topic_key}:{run_seq}",
                        summary=(
                            f"Hermes 专题雷达「{title}」（{topic_key}）巡查{outcome}："
                            f"{err_code}{pause_note}"
                        ),
                        write_ledger=True,
                    )
        finally:
            if ephemeral_sid:
                await self._retire_session(hermes, ephemeral_sid)
            # Same-key runs are excluded until now. Preserve the prior cooldown
            # when a switch or edit superseded the turn before chat.
            if manual and not preview and (attempt.started or current()):
                self._last_manual_topic_run[topic_key] = started_at
            self._running_topics.pop(topic_key, None)
            self._bg_tasks.pop(run_task_id, None)
            if self.client.connected:
                with contextlib.suppress(Exception):
                    await self.client.report_activity(
                        f"Hermes 双手处理中({len(self._bg_tasks)})" if self._bg_tasks else "",
                        kind="hands",
                        active=bool(self._bg_tasks),
                    )
            await self._push_status_safe()

    async def _close_task_impl(
        self,
        task_id: str,
        *,
        delete_session: bool = False,
        caller: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        await self._ensure_state_loaded()
        async with self._state_lock:
            # Temporary runs share the background map. Only a persistent task
            # belonging to this caller may be cancelled or have its inbox removed.
            rec = self.store.active_tasks.get(task_id)
            if rec is None:
                return {
                    "status": "gated_skip",
                    "reason": "task_not_found",
                    "summary": f"未找到活跃工单 {task_id}",
                    "details": {"task_id": task_id},
                }
            if caller is not None and _scope_mismatch(
                caller,
                rec.reply_scope,
                planner_owned=rec.planner_owned,
                scope_verified=rec.scope_verified,
            ):
                return _scope_denied()
            if task_id in self._pending_dispatches:
                return {
                    "status": "gated_skip",
                    "reason": "task_dispatching",
                    "summary": "工单正在派发，请稍后再关闭。",
                    "details": {"task_id": task_id},
                }
            self.store.remove_task(task_id)
            # Socket teardown cancels RPCs, including an in-flight Hermes
            # archive. A reconnect must still save the local closure.
            self._dirty.add(STATE_KV_KEY)
            running_task = self._bg_tasks.pop(task_id, None)
        if running_task is not None and not running_task.done():
            running_task.cancel()
            try:
                await running_task
            except asyncio.CancelledError:
                if not running_task.cancelled():
                    raise

        self.exchange.cleanup_task_inbox(task_id)
        await self._persist_state()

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

        await self._push_status_safe()
        cleanup = "删除" if delete_session else "归档"
        outcome = f"已{cleanup}会话" if session_cleaned else f"未确认 Hermes 会话是否已{cleanup}"
        return {
            "status": "done",
            "reason": "closed",
            "summary": f"已关闭工单 {task_id}（{rec.title}），{outcome}",
            "details": {
                "task_id": task_id,
                "title": rec.title,
                "session_cleaned": session_cleaned,
                "deleted": delete_session and session_cleaned,
            },
        }

    async def _handle_close_task_action(self, params: dict[str, Any]) -> dict[str, Any]:
        raw_args = params.get("arguments") if isinstance(params.get("arguments"), dict) else params
        try:
            args = CloseTaskArgs.model_validate(raw_args)
        except ValidationError as exc:
            raise PluginRpcError("invalid_action_arguments", "invalid close_task args") from exc
        return await self._close_task_impl(
            args.task_id, delete_session=args.delete_session, caller=params
        )

    async def _rpc_tasks_close(self, params: dict[str, Any]) -> dict[str, Any]:
        try:
            args = CloseTaskArgs.model_validate(params)
        except ValidationError as exc:
            raise PluginRpcError("invalid_admin_input", "invalid close_task params") from exc
        return await self._close_task_impl(args.task_id, delete_session=args.delete_session)

    def _undo_task_reservation(self, ticket: TaskRecord, previous: TaskRecord | None) -> str:
        """Under _state_lock, undo just this turn and return any unused new session."""
        if self.store.active_tasks.get(ticket.task_id) is not ticket:
            return ""
        sid = ticket.hermes_session_id
        if previous is None:
            self.store.remove_task(ticket.task_id)
            self.exchange.cleanup_task_inbox(ticket.task_id)
            return sid
        ticket.status = previous.status
        ticket.last_error = previous.last_error
        ticket.not_submitted = previous.not_submitted
        ticket.model_tier = previous.model_tier
        ticket.last_active_at = previous.last_active_at
        ticket.expires_at = previous.expires_at
        ticket.hermes_session_id = previous.hermes_session_id
        return sid if sid != previous.hermes_session_id else ""

    async def _handle_dispatch_action(self, params: dict[str, Any]) -> dict[str, Any]:
        disable_seq = self._run_generation()
        await self._ensure_state_loaded()
        welcome = self._loaded_welcome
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

        leak_code = detect_sensitive_goal(args.goal) or detect_sensitive_goal(args.title)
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

        now = self._clock()
        reply_scope = sanitize_reply_scope(params.get("reply_scope"))
        if params.get("origin") == "owner_chat" and not reply_scope:
            return _scope_denied()
        planner_owned = _planner_request(params)
        target_model = self.store.resolve_model(args.model_tier)
        previous = None
        ticket = None

        await self._prune_idle_tasks(now)
        async with self._state_lock:
            if disable_seq is None or self._run_generation() != disable_seq:
                return {
                    "status": "gated_skip",
                    "reason": "plugin_disabled",
                    "summary": "Hermes 双手已停用",
                    "details": {},
                }
            inflight = len(self._bg_tasks) + len(self._pending_dispatches)
            if inflight >= self._max_concurrent:
                return {
                    "status": "gated_skip",
                    "reason": "hands_busy",
                    "summary": (f"Hermes 双手当前已有 {inflight} 项并发任务在跑，请稍后再派单"),
                    "details": {"inflight_runs": inflight},
                }
            ref = args.resume_task_id or args.fork_from_task_id
            if ref and (record := self.store.active_tasks.get(ref)) is not None:
                if _scope_mismatch(
                    params,
                    record.reply_scope,
                    planner_owned=record.planner_owned,
                    scope_verified=record.scope_verified,
                ):
                    return _scope_denied()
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
                ticket = existing
                previous = replace(existing)
                existing.status = "running"
                existing.last_error = ""
                existing.not_submitted = False
                existing.model_tier = args.model_tier
                existing.last_active_at = now
                existing.expires_at = now + self.store.task_ttl_seconds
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
                if not src.hermes_session_id or not src.turns:
                    return {
                        "status": "gated_skip",
                        "reason": "fork_source_not_ready",
                        "summary": "源工单尚未完成首轮任务，请在首轮成功后再分叉。",
                        "details": {"fork_from_task_id": src.task_id},
                    }
                task_id = self.store.next_task_id(prefix="hf")
                title = derive_title(args.title, args.goal)
                fork_source_session = src.hermes_session_id
                resumed = False
                ticket = self.store.register_task(
                    task_id=task_id,
                    title=title,
                    hermes_session_id="",
                    model_tier=args.model_tier,
                    model=target_model,
                    now=now,
                    forked_from=src.task_id,
                    reply_scope=reply_scope,
                    planner_owned=planner_owned,
                    status="running",
                )
            elif mode == "task":
                task_id = self.store.next_task_id(prefix="h")
                title = derive_title(args.title, args.goal)
                fork_source_session = ""
                resumed = False
                ticket = self.store.register_task(
                    task_id=task_id,
                    title=title,
                    hermes_session_id="",
                    model_tier=args.model_tier,
                    model=target_model,
                    now=now,
                    reply_scope=reply_scope,
                    planner_owned=planner_owned,
                    status="running",
                )
            elif mode == "topic":
                title = derive_title(args.title, args.goal, topic_key=args.topic_key)
                fork_source_session = ""
                resumed = False
            else:
                task_id = self.store.next_task_id(prefix="ho")
                title = derive_title(args.title, args.goal)
                fork_source_session = ""
                resumed = False
            run_seq = self.store.next_run_seq()
            if mode == "topic":
                task_id = f"topic_{args.topic_key}_{run_seq}"
            self._pending_dispatches.add(task_id)

        try:
            await self._persist_state()
            if self._run_generation() != disable_seq:
                # Roll back this reservation before binding attachments.
                raise PluginRpcError("plugin_disabled")
            # A failed state.set can precede reader cancellation. Background
            # results may settle offline, but a new reservation must have
            # been acknowledged on this connection before we spend a turn.
            saved = self._saved.get(STATE_KV_KEY)
            if (
                not self._can_emit_live_result(welcome)
                or not isinstance(saved, dict)
                or saved.get("run_seq", 0) < run_seq
            ):
                raise PluginRpcError("hands_unavailable")

            bound_attachments = []
            if raw_staged := params.get("staged_attachments"):
                if not isinstance(raw_staged, dict):
                    raise PluginRpcError("invalid_attachment_payload")
                staged_batch_id = raw_staged.get("batch_id")
                items = raw_staged.get("items", [])
                if not isinstance(staged_batch_id, str) or not isinstance(items, list):
                    raise PluginRpcError("invalid_attachment_payload")
                # Older hosts sent only a batch ID or an empty metadata list.
                bound_attachments = await asyncio.to_thread(
                    self.exchange.bind_staging_to_task,
                    staged_batch_id,
                    task_id,
                    expected_count=len(items) if items else None,
                    now=now,
                )
                if not bound_attachments:
                    raise PluginRpcError("attachment_bind_failed")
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
                    ticket=ticket,
                    previous=previous,
                    disable_seq=disable_seq,
                    fork_source_session=fork_source_session,
                    topic_key=args.topic_key,
                    reply_scope=reply_scope,
                    planner_owned=planner_owned,
                    inbox_attachments=bound_attachments,
                ),
                name=f"hands-run-{task_id}",
            )
            self._bg_tasks[task_id] = bg
        except (asyncio.CancelledError, Exception) as exc:
            # A disconnect cancels the RPC even if the host committed the running
            # snapshot. Undo only this reservation, keeping other runs and run_seq.
            if ticket is not None:
                async with self._state_lock:
                    self._undo_task_reservation(ticket, previous)
                # A cancelled RPC must not block teardown on another state.set.
                self._dirty.add(STATE_KV_KEY)
                if (
                    not isinstance(exc, asyncio.CancelledError)
                    and STATE_KV_KEY not in self._unconfirmed
                ):
                    await self._flush_state()
            raise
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
                "attached_count": len(bound_attachments),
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
        ticket: TaskRecord | None,
        previous: TaskRecord | None,
        disable_seq: int,
        fork_source_session: str,
        topic_key: str,
        reply_scope: str = "",
        planner_owned: bool = False,
        inbox_attachments: list[dict[str, Any]] | None = None,
    ) -> None:
        assert self._hermes is not None
        hermes = self._hermes
        ephemeral_sid: str = ""
        welcome = self._loaded_welcome
        attempt = _GoalAttempt()
        outbox_task_id = _topic_outbox_id(topic_key) if mode == "topic" and topic_key else task_id
        outbox_dir = (
            self.exchange.hermes_outbox_path(outbox_task_id, run_seq)
            if self.exchange.outbox_enabled
            else ""
        )

        def current() -> bool:
            return self._run_generation() == disable_seq

        try:
            async with self._sem, self._task_lock(task_id):
                if self.client.connected:
                    with contextlib.suppress(Exception):
                        await self.client.report_activity(
                            "Hermes 双手处理中",
                            kind="hands",
                            active=True,
                        )
                if not current():
                    raise _RunSuperseded
                result_text, effective_model, new_sid, did_handoff = await asyncio.wait_for(
                    self._run_hermes_session(
                        hermes=hermes,
                        current=current,
                        task_id=task_id,
                        run_seq=run_seq,
                        title=title,
                        goal=goal,
                        mode=mode,
                        attempt=attempt,
                        target_model=target_model,
                        resumed=resumed,
                        fork_source_session=fork_source_session,
                        topic_key=topic_key,
                        reply_scope=reply_scope,
                        planner_owned=planner_owned,
                        outbox_dir=outbox_dir,
                        inbox_attachments=inbox_attachments or [],
                    ),
                    timeout=self._task_timeout,
                )
                if mode in {"oneshot", "topic"}:
                    ephemeral_sid = new_sid
                now = self._clock()
                artifacts = await asyncio.to_thread(
                    self.exchange.scan_outbox, outbox_task_id, run_seq, now=now
                )
                summary = compact_text(result_text or "任务已完成（无正文输出）", 260)
                report_text = (result_text or summary)[:3800]

                async with self._state_lock:
                    if mode == "task":
                        if self.store.active_tasks.get(task_id) is not ticket:
                            if new_sid and (ticket is None or new_sid != ticket.hermes_session_id):
                                ephemeral_sid = new_sid
                            return
                        ephemeral_sid = attempt.retire_sid
                        attempt.candidate_sid = ""
                        self.store.touch_task_completed(
                            task_id,
                            summary=summary,
                            now=now,
                            model=effective_model or target_model,
                            new_session_id=new_sid or None,
                            did_handoff=did_handoff,
                        )
                    elif mode == "topic":
                        topic = self.store.record_topic_run(
                            topic_key=topic_key,
                            reply_scope=reply_scope,
                            planner_owned=planner_owned,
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
                        artifact_count=len(artifacts),
                    )
                    evicted = self.store.expire_and_prune(now)

                if evicted:
                    await self._archive_evicted_sessions(evicted)
                self._hermes_online = True
                await self._persist_state()

                if self.client.connected or planner_owned:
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
                        **_event_audience(reply_scope, planner_owned),
                    }
                    if mode == "task":
                        payload["workspace_dir"] = f"{WORKSPACE_ROOT}/tasks/{task_id}"
                    elif mode == "topic":
                        payload["topic_key"] = topic_key
                        payload["state_path"] = topic.state_path
                    if artifacts:
                        payload["artifacts"] = [art.to_event_dict() for art in artifacts]
                    await self._emit_result(
                        welcome,
                        "hands_task_completed",
                        payload,
                        disable_seq=disable_seq,
                        importance="high",
                        business_key=f"hands:done:{task_id}:{run_seq}",
                        summary=f"Hermes 双手完成「{title}」（工单 {task_id}）：{summary}",
                        report_text=report_text,
                        owner_recap=not is_group_reply_scope(reply_scope),
                        chronicle_topic=f"双手任务:{title}",
                        chronicle_tags=["hands", mode],
                        write_ledger=True,
                    )
        except _RunSuperseded:
            if ticket is not None:
                async with self._state_lock:
                    ephemeral_sid = self._undo_task_reservation(ticket, previous) or ephemeral_sid
                await self._persist_state()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            err_code = (
                exc.code
                if isinstance(exc, (HermesClientError, PluginRpcError))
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
            now = self._clock()
            failed_setup = None
            outcome, flags = attempt.failure(err_code)
            async with self._state_lock:
                if mode == "task":
                    rec = self.store.active_tasks.get(task_id)
                    if rec is not ticket:
                        return
                    if rec is not None and not rec.hermes_session_id:
                        failed_setup = ticket if previous is None else None
                        self.store.remove_task(task_id)
                        self.exchange.cleanup_task_inbox(task_id)
                    else:
                        self.store.touch_task_failed(
                            task_id, error=err_code, now=now, not_submitted=not attempt.started
                        )
                self.store.record_completed(
                    task_id=task_id,
                    title=title,
                    mode=mode,
                    ok=False,
                    now=now,
                    error=err_code,
                    not_submitted=not attempt.started,
                    model=target_model,
                )
            await self._persist_state()
            if err_code == "plugin_disabled":
                return
            if self.client.connected or planner_owned:
                with contextlib.suppress(Exception):
                    fail_payload: dict[str, Any] = {
                        "task_id": task_id,
                        "title": title,
                        "mode": mode,
                        "error": err_code,
                        **flags,
                        "due_at": now,
                        **_event_audience(reply_scope, planner_owned),
                    }
                    await self._emit_result(
                        welcome,
                        "hands_task_failed",
                        fail_payload,
                        disable_seq=disable_seq,
                        failed_setup=failed_setup,
                        importance="high",
                        business_key=f"hands:fail:{task_id}:{run_seq}",
                        summary=f"Hermes 双手「{title}」（工单 {task_id}）{outcome}：{err_code}",
                        write_ledger=True,
                    )
        finally:
            # Only this run owns the lock until it leaves _bg_tasks. Failed
            # setup may already have removed the last persistent task record.
            self._task_locks.pop(task_id, None)
            if mode in {"oneshot", "topic"}:
                self.exchange.cleanup_task_inbox(task_id)
            ephemeral_sid = ephemeral_sid or attempt.candidate_sid
            if ephemeral_sid:
                await self._retire_session(hermes, ephemeral_sid, delete=mode == "oneshot")
            self._bg_tasks.pop(task_id, None)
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
            if rec is None:
                return
            rec.hermes_session_id = session_id
        # The first chat may outlive this process. A restart can recover or
        # close a known session without replaying an uncertain submission.
        await self._persist_state()

    async def _rebuild_missing_task_session(
        self,
        hermes: HermesApiClient,
        *,
        attempt: _GoalAttempt,
        task_id: str,
        title: str,
        goal: str,
        target_model: str,
        provider: str,
        workspace_dir: str,
        prior_summary: str,
        outbox_dir: str = "",
    ) -> tuple[str, str]:
        sid = await hermes.create_session(
            title=f"[task:{task_id}#rebuilt] {title}",
            system_prompt=build_hands_system_prompt(
                "task", workspace_dir=workspace_dir, outbox_dir=outbox_dir
            ),
        )
        # Until the handoff succeeds, retries must rebuild from the previous
        # summary. Publishing an empty session here loses that context on restart.
        attempt.candidate_sid = sid
        await hermes.lock_model(sid, model=target_model, provider=provider)
        return sid, build_handoff_resume_message(goal, prior_summary, workspace_dir)

    @staticmethod
    def _decorate_turn_prompt(
        prompt: str,
        *,
        outbox_dir: str = "",
        include_outbox_hint: bool = False,
        inbox_attachments: list[dict[str, Any]] | None = None,
    ) -> str:
        prefixes: list[str] = []
        if include_outbox_hint and outbox_dir:
            prefixes.append(f"[本轮交付产物目录] {outbox_dir}")
        if inbox_attachments:
            inbox_block = build_inbox_attachment_prefix(inbox_attachments)
            if inbox_block:
                prefixes.append(inbox_block)
        if not prefixes:
            return prompt
        return "\n\n".join([*prefixes, prompt])

    async def _run_hermes_session(
        self,
        *,
        hermes: HermesApiClient,
        current: Callable[[], bool],
        task_id: str,
        run_seq: int = 1,
        title: str,
        goal: str,
        mode: HandsMode,
        target_model: str,
        resumed: bool,
        fork_source_session: str,
        topic_key: str,
        outbox_dir: str = "",
        inbox_attachments: list[dict[str, Any]] | None = None,
        scheduled_radar: bool = False,
        prior_topic_summary: str = "",
        recheck_unsent: bool = False,
        attempt: _GoalAttempt,
        reply_scope: str = "",
        planner_owned: bool = False,
    ) -> tuple[str, str, str, bool]:
        """Run the appropriate 3-tier Hermes session flow.

        Returns ``(content, effective_model, session_id, did_handoff)``.
        """
        provider = self.store.provider
        _ = run_seq

        def check_current() -> None:
            if not current():
                raise _RunSuperseded

        async def chat(sid: str, prompt: str, **kwargs: Any) -> HermesChatResult:
            # Session setup and model locks can await multiple HTTP requests.
            # Check at the last boundary, without cancelling a turn already sent.
            check_current()
            attempt.started = True
            return await hermes.chat(sid, prompt, **kwargs)

        check_current()
        if mode == "oneshot":
            workspace_dir = f"{WORKSPACE_ROOT}/oneshot/{task_id}"
            sid = await hermes.create_session(
                title=f"[oneshot] {title}",
                system_prompt=build_hands_system_prompt(
                    "oneshot", workspace_dir=workspace_dir, outbox_dir=outbox_dir
                ),
            )
            try:
                await hermes.lock_model(sid, model=target_model, provider=provider)
                msg = self._decorate_turn_prompt(
                    goal,
                    outbox_dir=outbox_dir,
                    include_outbox_hint=False,
                    inbox_attachments=inbox_attachments,
                )
                res = await chat(sid, msg, model=target_model, provider=provider)
                return res.content, res.model or target_model, res.session_id or sid, False
            except (asyncio.CancelledError, Exception):
                with contextlib.suppress(Exception):
                    if not await hermes.delete_session(sid):
                        await hermes.archive_session(sid)
                raise

        if mode == "topic":
            workspace_dir = topic_workspace(topic_key, reply_scope, planner_owned=planner_owned)
            state_path = f"{workspace_dir}/state.md"
            prior = self.store.topics.get(topic_key)
            eff_prior = prior_topic_summary or (
                prior.last_summary if prior is not None and prior.state_path == state_path else ""
            )
            if recheck_unsent:
                # History and the Hermes state file can include an update that
                # never reached the audience. Require fresh evidence this turn.
                eff_prior = ""
                goal = (
                    "上轮更新未通知。请按本轮目标重新核实，状态文件中的记录仍可能是未通知的新进展。"
                    "只汇报本轮重新核实且仍值得推送的更新，不得直接转发旧简报或附件。"
                    "没有可确认的更新时只输出 [NO_UPDATE]。\n\n" + goal
                )
            sid = await hermes.create_session(
                title=f"[topic:{topic_key}] {title}",
                system_prompt=build_hands_system_prompt(
                    "topic",
                    workspace_dir=workspace_dir,
                    topic_state_path=state_path,
                    outbox_dir=outbox_dir,
                    scheduled_radar=scheduled_radar,
                ),
            )
            try:
                await hermes.lock_model(sid, model=target_model, provider=provider)
                prompt = build_topic_turn_message(
                    goal,
                    state_path,
                    prior_summary=eff_prior,
                    scheduled_radar=scheduled_radar,
                    outbox_dir=outbox_dir,
                )
                prompt = self._decorate_turn_prompt(
                    prompt,
                    outbox_dir=outbox_dir,
                    include_outbox_hint=False,
                    inbox_attachments=inbox_attachments,
                )
                res = await chat(sid, prompt, model=target_model, provider=provider)
                return res.content, res.model or target_model, res.session_id or sid, False
            except (asyncio.CancelledError, Exception):
                with contextlib.suppress(Exception):
                    await hermes.archive_session(sid)
                raise

        # mode == "task"
        workspace_dir = f"{WORKSPACE_ROOT}/tasks/{task_id}"
        did_handoff = False
        prompt_to_send = goal
        need_turn_outbox_hint = bool(outbox_dir and (resumed or fork_source_session))

        if resumed:
            rec = self.store.active_tasks.get(task_id)
            if rec is None or not rec.hermes_session_id:
                raise HermesClientError("hermes_session_not_found", "task session missing")
            sid = rec.hermes_session_id
            if self.store.needs_handoff(task_id):
                handoff_summary = rec.last_summary
                try:
                    # This extracts the previous session, without the new goal.
                    check_current()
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
                check_current()
                original_sid = sid
                sid = await hermes.create_session(
                    title=f"[task:{task_id}#{rec.handoff_count + 1}] {title}",
                    system_prompt=build_hands_system_prompt(
                        "task", workspace_dir=workspace_dir, outbox_dir=outbox_dir
                    ),
                )
                # Keep the original session reachable for retries and close until
                # the replacement actually completes the goal.
                try:
                    await hermes.lock_model(sid, model=target_model, provider=provider)
                    prompt_to_send = build_handoff_resume_message(
                        goal, handoff_summary, workspace_dir
                    )
                    async with self._state_lock:
                        check_current()
                        if self.store.active_tasks.get(task_id) is not rec:
                            raise _RunSuperseded
                        if sid != original_sid:
                            attempt.candidate_sid = sid
                            attempt.retire_sid = original_sid
                except (asyncio.CancelledError, Exception):
                    if sid != original_sid:
                        with contextlib.suppress(Exception):
                            await hermes.archive_session(sid)
                    raise
                did_handoff = True
                need_turn_outbox_hint = False
            elif rec.model != target_model or rec.turns == 0:
                try:
                    await hermes.lock_model(sid, model=target_model, provider=provider)
                except HermesClientError as exc:
                    if exc.code != "hermes_session_not_found":
                        raise
                    check_current()
                    sid, prompt_to_send = await self._rebuild_missing_task_session(
                        hermes,
                        attempt=attempt,
                        task_id=task_id,
                        title=title,
                        goal=goal,
                        target_model=target_model,
                        provider=provider,
                        workspace_dir=workspace_dir,
                        prior_summary=rec.last_summary,
                        outbox_dir=outbox_dir,
                    )
                    did_handoff = True
                    need_turn_outbox_hint = False
        elif fork_source_session:
            sid = await hermes.fork_session(fork_source_session, title=f"[fork:{task_id}] {title}")
            attempt.candidate_sid = sid
            await hermes.lock_model(sid, model=target_model, provider=provider)
            await self._set_task_session_id(task_id, sid)
            attempt.candidate_sid = ""
        else:
            sid = await hermes.create_session(
                title=f"[task:{task_id}] {title}",
                system_prompt=build_hands_system_prompt(
                    "task", workspace_dir=workspace_dir, outbox_dir=outbox_dir
                ),
            )
            attempt.candidate_sid = sid
            await hermes.lock_model(sid, model=target_model, provider=provider)
            await self._set_task_session_id(task_id, sid)
            attempt.candidate_sid = ""

        decorated_prompt = self._decorate_turn_prompt(
            prompt_to_send,
            outbox_dir=outbox_dir,
            include_outbox_hint=need_turn_outbox_hint,
            inbox_attachments=inbox_attachments,
        )
        try:
            res = await chat(sid, decorated_prompt, model=target_model, provider=provider)
        except HermesClientError as exc:
            if not resumed or did_handoff or exc.code != "hermes_session_not_found":
                raise
            # The first request was explicitly rejected. Rebuilding its
            # session can fail before the second request is sent.
            attempt.started = False
            check_current()
            rec = self.store.active_tasks.get(task_id)
            prior_summary = rec.last_summary if rec is not None else ""
            sid, rebuilt_prompt = await self._rebuild_missing_task_session(
                hermes,
                attempt=attempt,
                task_id=task_id,
                title=title,
                goal=goal,
                target_model=target_model,
                provider=provider,
                workspace_dir=workspace_dir,
                prior_summary=prior_summary,
                outbox_dir=outbox_dir,
            )
            rebuilt_decorated = self._decorate_turn_prompt(
                rebuilt_prompt,
                outbox_dir=outbox_dir,
                include_outbox_hint=False,
                inbox_attachments=inbox_attachments,
            )
            res = await chat(sid, rebuilt_decorated, model=target_model, provider=provider)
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
        "outbox_dir": (os.getenv("HANDS_OUTBOX_DIR") or "").strip(),
        "inbox_dir": (os.getenv("HANDS_INBOX_DIR") or "").strip(),
        "radar_poll_seconds": _env_float(
            "HANDS_RADAR_POLL_SECONDS", DEFAULT_RADAR_POLL_SECONDS, low=5.0, high=600.0
        ),
    }
    kwargs.update(overrides)
    return HandsPlugin(**kwargs)


async def main() -> None:
    """Async CLI entrypoint for the Hermes hands remote plugin container."""
    await run_plugin_main(build_hands_plugin_from_env)


if __name__ == "__main__":
    asyncio.run(main())
