"""Authenticated control plane for the Hermes `hands` plugin and Topic Radar."""

from __future__ import annotations

import re
import time
from typing import Any, Literal, NoReturn

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .admin_common import body, domain_lock, service
from .security import Rejected, authorize
from .social import RecipientResolver, allowlisted_proactive_groups, owner_target_candidates
from .social_speak import resolve_social_message

router = APIRouter(prefix="/admin/api/hands")

ScheduleKind = Literal["interval", "daily", "weekly"]
ModelTier = Literal["fast", "standard", "deep", "max"]

_TOPIC_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,31}\Z")
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{1,39}\Z")
_RUN_TIME_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d\Z")

_BAD_REQUEST_CODES = frozenset(
    {
        "invalid_admin_input",
        "invalid_action_arguments",
        "plugin_invalid_params",
        "plugin_invalid_schema",
        "invalid_state_value",
        "invalid_topic_key",
        "invalid_schedule",
        "invalid_reply_scope",
        "sensitive_goal_blocked",
        "topic_key_required",
    }
)
_NOT_FOUND_CODES = frozenset({"task_not_found", "topic_not_found"})
_UNAVAILABLE_CODES = frozenset(
    {
        "hands_plugin_offline",
        "hands_unavailable",
        "hermes_offline",
        "plugin_disconnected",
        "plugin_rpc_timeout",
        "plugin_rpc_queue_full",
        "plugin_rpc_failed",
        "plugin_internal_error",
        "rpc_method_not_found",
    }
)


class HandsTaskCloseBody(BaseModel):
    """Strict payload to close or delete an active Hermes task."""

    model_config = ConfigDict(extra="forbid", strict=True)

    delete_session: bool = False


class HandsTopicUpsertBody(BaseModel):
    """Strict payload to create or update a Topic Radar subscription."""

    model_config = ConfigDict(extra="forbid", strict=True)

    topic_key: str = Field(min_length=2, max_length=32)
    title: str = Field(default="", max_length=60)
    goal: str = Field(min_length=2, max_length=800)
    schedule_kind: ScheduleKind = "daily"
    interval_minutes: int | None = Field(default=None, ge=60, le=10080)
    run_time: str | None = Field(default=None, max_length=5)
    weekday: int | None = Field(default=None, ge=0, le=6)
    model_tier: ModelTier = "standard"
    reply_scope: str = Field(default="", max_length=128)
    enabled: bool = True
    run_immediately: bool = False

    @field_validator("topic_key")
    @classmethod
    def _clean_topic_key(cls, value: str) -> str:
        cleaned = value.strip().lower()
        if not _TOPIC_KEY_RE.fullmatch(cleaned):
            raise ValueError("topic_key must match ^[a-z0-9][a-z0-9_-]{1,31}$")
        return cleaned

    @field_validator("title", "reply_scope")
    @classmethod
    def _strip_optional(cls, value: str) -> str:
        return value.strip()

    @field_validator("goal")
    @classmethod
    def _clean_goal(cls, value: str) -> str:
        cleaned = value.strip()
        if len(cleaned) < 2:
            raise ValueError("goal must be at least 2 non-whitespace characters")
        return cleaned

    @field_validator("run_time")
    @classmethod
    def _clean_run_time(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            return None
        if not _RUN_TIME_RE.fullmatch(cleaned):
            raise ValueError("run_time must be HH:MM in 24-hour clock")
        return cleaned

    @model_validator(mode="after")
    def _validate_schedule_fields(self) -> HandsTopicUpsertBody:
        if self.schedule_kind == "interval":
            if self.interval_minutes is None:
                raise ValueError("interval_minutes is required for interval schedule")
        elif self.schedule_kind == "daily":
            if not self.run_time:
                raise ValueError("run_time is required for daily schedule")
        elif self.schedule_kind == "weekly":
            if not self.run_time:
                raise ValueError("run_time is required for weekly schedule")
            if self.weekday is None:
                raise ValueError("weekday is required for weekly schedule")
        return self


class HandsTopicToggleBody(BaseModel):
    """Strict payload to pause or resume a Topic Radar subscription."""

    model_config = ConfigDict(extra="forbid", strict=True)

    enabled: bool


class HandsTopicRunBody(BaseModel):
    """Strict payload to trigger an immediate Topic Radar run."""

    model_config = ConfigDict(extra="forbid", strict=True)

    force: bool = True


def _hands_module(svc: Any) -> Any:
    registry = getattr(svc, "modules", None)
    if registry is not None:
        return registry.get("hands")
    return None


def _require_hands_module(svc: Any) -> Any:
    mod = _hands_module(svc)
    if mod is None or not hasattr(mod, "call_custom_rpc"):
        raise HTTPException(503, "hands_plugin_offline")
    return mod


def _validate_task_id_path(task_id: str) -> str:
    if not _TASK_ID_RE.fullmatch(task_id):
        raise HTTPException(400, "invalid_admin_input", headers={"X-Invalid-Field": "task_id"})
    return task_id


def _validate_topic_key_path(topic_key: str) -> str:
    if not _TOPIC_KEY_RE.fullmatch(topic_key):
        raise HTTPException(400, "invalid_admin_input", headers={"X-Invalid-Field": "topic_key"})
    return topic_key


def _raise_hands_rpc_http_error(exc: Rejected) -> NoReturn:
    code = str(exc).strip() or "plugin_rpc_failed"
    if code in _BAD_REQUEST_CODES:
        raise HTTPException(400, code) from None
    if code in _NOT_FOUND_CODES:
        raise HTTPException(404, code) from None
    if code in _UNAVAILABLE_CODES:
        raise HTTPException(503, code) from None
    raise HTTPException(409, code) from None


def _now(svc: Any) -> float:
    clock = getattr(svc, "clock", None)
    if callable(clock):
        return float(clock())
    engine = getattr(svc, "life_engine", None)
    eclock = getattr(engine, "clock", None)
    if callable(eclock):
        return float(eclock())
    return time.time()


def _default_owner_reply_scope(svc: Any, *, now: float) -> str:
    for _plat, candidate in owner_target_candidates(svc.s):
        target_msg = resolve_social_message(
            svc,
            candidate,
            event_id="hands_admin_default_scope",
            created_at=now,
        )
        if target_msg is not None and authorize(target_msg, svc.s):
            return candidate
    return ""


def _resolve_admin_reply_scope(svc: Any, raw_scope: str) -> str:
    now = _now(svc)
    cleaned = str(raw_scope or "").strip()
    if not cleaned:
        return _default_owner_reply_scope(svc, now=now)

    modules = getattr(svc, "modules", None)
    resolver = RecipientResolver(svc.s, modules)
    canonical = cleaned
    owner_hit = resolver.resolve_owner(cleaned)
    if owner_hit is not None:
        canonical = owner_hit[2]
    elif cleaned in {"owner", "owner_dm"}:
        fallback = _default_owner_reply_scope(svc, now=now)
        if fallback:
            return fallback
        raise HTTPException(
            400,
            "invalid_reply_scope",
            headers={"X-Invalid-Field": "reply_scope"},
        )

    target_msg = resolve_social_message(
        svc,
        canonical,
        event_id="hands_admin_scope_check",
        created_at=now,
    )
    if target_msg is None or not authorize(target_msg, svc.s):
        raise HTTPException(
            400,
            "invalid_reply_scope",
            headers={"X-Invalid-Field": "reply_scope"},
        )
    return canonical


def _reply_scope_choices(svc: Any) -> tuple[str, list[dict[str, str]]]:
    now = _now(svc)
    choices: list[dict[str, str]] = []
    seen: set[str] = set()
    default_scope = ""
    for plat, scope in owner_target_candidates(svc.s):
        if scope in seen:
            continue
        msg = resolve_social_message(
            svc, scope, event_id="hands_admin_choice_check", created_at=now
        )
        if msg is None or not authorize(msg, svc.s):
            continue
        seen.add(scope)
        if not default_scope:
            default_scope = scope
        plat_label = "QQ" if plat == "onebot" else plat.capitalize()
        choices.append({"scope": scope, "label": f"Owner 私聊（{plat_label}）"})
    for scope in allowlisted_proactive_groups(svc.s):
        if scope in seen:
            continue
        msg = resolve_social_message(
            svc, scope, event_id="hands_admin_choice_check", created_at=now
        )
        if msg is None or not authorize(msg, svc.s):
            continue
        seen.add(scope)
        choices.append({"scope": scope, "label": f"授权群聊（{scope}）"})
    return default_scope, choices


def _offline_status_payload(
    svc: Any,
    *,
    enabled: bool = False,
    plugin_registered: bool = False,
    offline_reason: str = "hands_plugin_offline",
) -> dict[str, Any]:
    default_scope, scope_choices = _reply_scope_choices(svc)
    return {
        "online": False,
        "enabled": enabled,
        "plugin_registered": plugin_registered,
        "offline_reason": offline_reason,
        "hermes_online": False,
        "configuration_issue": None,
        "inflight_runs": 0,
        "max_concurrent_tasks": 0,
        "max_active_tasks": 0,
        "provider": "",
        "model_tiers": {},
        "outbox_enabled": False,
        "inbox_enabled": False,
        "active_tasks": [],
        "radar_topics": [],
        "recent_completed": [],
        "default_reply_scope": default_scope,
        "reply_scope_choices": scope_choices,
    }


@router.get("/status")
async def hands_status(request: Request):
    svc = service(request)
    mod = _hands_module(svc)
    if mod is None or not hasattr(mod, "call_custom_rpc"):
        return _offline_status_payload(svc, enabled=False, plugin_registered=False)

    enabled = bool(getattr(mod, "enabled", True))
    try:
        raw = await mod.call_custom_rpc("hands.tasks.list", {}, timeout=15.0)
    except Rejected as exc:
        code = str(exc).strip() or "plugin_disconnected"
        if code in _UNAVAILABLE_CODES:
            return _offline_status_payload(
                svc,
                enabled=enabled,
                plugin_registered=True,
                offline_reason=code,
            )
        _raise_hands_rpc_http_error(exc)

    res = raw if isinstance(raw, dict) else {}
    default_scope, scope_choices = _reply_scope_choices(svc)
    model_tiers = res.get("model_tiers")
    active_tasks = res.get("active_tasks")
    radar_topics = res.get("radar_topics")
    recent_completed = res.get("recent_completed")
    return {
        "online": True,
        "enabled": enabled,
        "plugin_registered": True,
        "offline_reason": "",
        "hermes_online": bool(res.get("hermes_online", False)),
        "configuration_issue": (
            res.get("configuration_issue") or getattr(mod, "configuration_issue", None)
        ),
        "inflight_runs": int(res.get("inflight_runs") or 0),
        "max_concurrent_tasks": int(res.get("max_concurrent_tasks") or 0),
        "max_active_tasks": int(res.get("max_active_tasks") or 0),
        "provider": str(res.get("provider") or ""),
        "model_tiers": dict(model_tiers) if isinstance(model_tiers, dict) else {},
        "outbox_enabled": bool(res.get("outbox_enabled", False)),
        "inbox_enabled": bool(res.get("inbox_enabled", False)),
        "active_tasks": list(active_tasks) if isinstance(active_tasks, list) else [],
        "radar_topics": list(radar_topics) if isinstance(radar_topics, list) else [],
        "recent_completed": (list(recent_completed) if isinstance(recent_completed, list) else []),
        "default_reply_scope": default_scope,
        "reply_scope_choices": scope_choices,
    }


@router.post("/tasks/{task_id}/close")
async def hands_close_task(request: Request, task_id: str):
    tid = _validate_task_id_path(task_id)
    payload = await body(request, HandsTaskCloseBody)
    svc = service(request)
    async with domain_lock(request, "hands"):
        mod = _require_hands_module(svc)
        try:
            res = await mod.call_custom_rpc(
                "hands.tasks.close",
                {"task_id": tid, "delete_session": payload.delete_session},
                timeout=20.0,
            )
        except Rejected as exc:
            _raise_hands_rpc_http_error(exc)
        if (
            isinstance(res, dict)
            and res.get("status") == "gated_skip"
            and res.get("reason") == "task_not_found"
        ):
            raise HTTPException(404, "task_not_found")
        return res


@router.post("/topics")
async def hands_upsert_topic(request: Request):
    payload = await body(request, HandsTopicUpsertBody)
    svc = service(request)
    resolved_scope = _resolve_admin_reply_scope(svc, payload.reply_scope)
    rpc_params: dict[str, Any] = {
        "topic_key": payload.topic_key,
        "title": payload.title,
        "goal": payload.goal,
        "schedule_kind": payload.schedule_kind,
        "model_tier": payload.model_tier,
        "reply_scope": resolved_scope,
        "enabled": payload.enabled,
        "run_immediately": payload.run_immediately,
    }
    if payload.schedule_kind == "interval":
        rpc_params["interval_minutes"] = payload.interval_minutes
    elif payload.schedule_kind == "daily":
        rpc_params["run_time"] = payload.run_time
    elif payload.schedule_kind == "weekly":
        rpc_params["run_time"] = payload.run_time
        rpc_params["weekday"] = payload.weekday

    async with domain_lock(request, "hands"):
        mod = _require_hands_module(svc)
        try:
            return await mod.call_custom_rpc("hands.topics.upsert", rpc_params, timeout=20.0)
        except Rejected as exc:
            _raise_hands_rpc_http_error(exc)


@router.post("/topics/{topic_key}/toggle")
async def hands_toggle_topic(request: Request, topic_key: str):
    key = _validate_topic_key_path(topic_key)
    payload = await body(request, HandsTopicToggleBody)
    svc = service(request)
    async with domain_lock(request, "hands"):
        mod = _require_hands_module(svc)
        try:
            return await mod.call_custom_rpc(
                "hands.topics.toggle",
                {"topic_key": key, "enabled": payload.enabled},
                timeout=15.0,
            )
        except Rejected as exc:
            _raise_hands_rpc_http_error(exc)


@router.post("/topics/{topic_key}/run")
async def hands_run_topic(request: Request, topic_key: str):
    key = _validate_topic_key_path(topic_key)
    payload = await body(request, HandsTopicRunBody)
    svc = service(request)
    async with domain_lock(request, "hands"):
        mod = _require_hands_module(svc)
        try:
            return await mod.call_custom_rpc(
                "hands.topics.run_now",
                {"topic_key": key, "force": payload.force},
                timeout=20.0,
            )
        except Rejected as exc:
            _raise_hands_rpc_http_error(exc)


@router.delete("/topics/{topic_key}")
async def hands_delete_topic(request: Request, topic_key: str):
    key = _validate_topic_key_path(topic_key)
    svc = service(request)
    async with domain_lock(request, "hands"):
        mod = _require_hands_module(svc)
        try:
            return await mod.call_custom_rpc(
                "hands.topics.delete",
                {"topic_key": key},
                timeout=15.0,
            )
        except Rejected as exc:
            _raise_hands_rpc_http_error(exc)
