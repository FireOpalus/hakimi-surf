"""Authenticated control plane for the Hermes `hands` plugin and Topic Radar."""

from __future__ import annotations

import re
import time
from typing import Annotated, Any, Literal, NoReturn

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from hakimi_plugin_sdk.hands_results import annotate_hands_result

from .admin_common import body, domain_lock, service
from .hands_bridge import hidden_hands_text, mask_hands_history
from .plugin_bus import _sanitize_payload
from .security import Rejected, authorize
from .social import RecipientResolver, allowlisted_proactive_groups, owner_target_candidates
from .social_speak import resolve_social_message

router = APIRouter(prefix="/admin/api/hands")

ScheduleKind = Literal["interval", "daily", "weekly"]
ModelTier = Literal["fast", "standard", "deep", "max"]
TopicRevision = Annotated[str, Field(pattern=r"^(?:missing|[0-9a-f]{24})$")]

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
    expected_revision: TopicRevision | None = None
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
    expected_revision: TopicRevision | None = None


class HandsTopicRunBody(BaseModel):
    """Strict payload to trigger an immediate Topic Radar run."""

    model_config = ConfigDict(extra="forbid", strict=True)

    force: bool = True
    expected_reply_scope: str | None = Field(default=None, max_length=128)
    expected_planner_owned: bool | None = None
    expected_revision: TopicRevision | None = None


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


_CTRL_OR_BIDI_RE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200e\u200f\u202a-\u202e\u2066-\u2069]"
)


def _restore_topic_fields(source, row, settings):
    if not isinstance(source, dict) or not isinstance(row, dict):
        return
    for field, limit in (("goal", 800), ("title", 60)):
        value = source.get(field)
        if not isinstance(value, str):
            continue
        if (
            source.get("editable") is False
            or len(value) > limit
            or hidden_hands_text(value, settings)
        ):
            # A title or report can contain a shortened copy of the goal.
            row.update(
                goal="[已隐去]", title="[已隐去]", last_summary="", last_error="", editable=False
            )
            return
        # The form uses DOM .value / textContent. Strip control/BiDi chars
        # without HTML escaping so schedule-only edits preserve literal text.
        cleaned = _CTRL_OR_BIDI_RE.sub("", value)
        if field == "title":
            cleaned = cleaned.replace("\r", " ").replace("\n", " ")
        row[field] = cleaned


async def _topic_rpc(mod, settings, method: str, params: dict, *, rpc_timeout: float = 15.0):
    """Apply identical field protection to snapshots and mutation replies."""
    read = getattr(mod, "call_raw_rpc", None)
    if not callable(read):
        read = mod.call_custom_rpc
    raw = await read(method, params, timeout=rpc_timeout)
    if not isinstance(raw, dict):
        return {}
    for key in ("active_tasks", "recent_completed", "topics", "radar_topics"):
        items = raw.get(key)
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict):
                    mask_hands_history(item, settings)
                    annotate_hands_result(item)
    if isinstance(raw.get("topic"), dict):
        mask_hands_history(raw["topic"], settings)
        annotate_hands_result(raw["topic"])
    view = _sanitize_payload(raw, settings)
    _restore_topic_fields(raw.get("topic"), view.get("topic"), settings)
    topics = raw.get("radar_topics")
    if isinstance(topics, list):
        for source, row in zip(topics, view.get("radar_topics", []), strict=False):
            _restore_topic_fields(source, row, settings)
    return view


async def _guard_topic_launch(mod, svc, params: dict) -> None:
    # Older subscriptions may contain a configured secret known only to
    # the host. Bind the check to the exact revision the plugin will use.
    snapshot = await _topic_rpc(mod, svc.s, "hands.tasks.list", {})
    for row in snapshot.get("radar_topics") or ():
        if not isinstance(row, dict) or row.get("topic_key") != params["topic_key"]:
            continue
        if snapshot.get("topic_preconditions"):
            version = row.get("edit_revision")
            if not version or params.get("expected_revision", version) != version:
                raise HTTPException(409, "topic_changed")
            params["expected_revision"] = version
        if row.get("editable") is False:
            raise HTTPException(400, "sensitive_goal_blocked")
        if scope := row.get("reply_scope"):
            _resolve_admin_reply_scope(svc, scope)
        return
    if snapshot.get("topic_preconditions"):
        if "expected_revision" in params:
            raise HTTPException(409, "topic_changed")
        raise HTTPException(404, "topic_not_found")


@router.get("/status")
async def hands_status(request: Request):
    svc = service(request)
    mod = _hands_module(svc)
    if mod is None or not hasattr(mod, "call_custom_rpc"):
        return _offline_status_payload(svc, enabled=False, plugin_registered=False)

    try:
        raw = await _topic_rpc(mod, svc.s, "hands.tasks.list", {})
    except Rejected as exc:
        code = str(exc).strip() or "plugin_disconnected"
        if code in _UNAVAILABLE_CODES:
            return _offline_status_payload(
                svc,
                enabled=bool(getattr(mod, "enabled", True)),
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
        "enabled": bool(getattr(mod, "enabled", True)),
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
        "topic_preconditions": res.get("topic_preconditions") is True,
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
        if isinstance(res, dict) and res.get("status") == "gated_skip":
            if res.get("reason") == "task_not_found":
                raise HTTPException(404, "task_not_found")
            if res.get("reason") == "task_dispatching":
                raise HTTPException(409, "task_dispatching")
            raise HTTPException(409, "task_close_unconfirmed")
        return res


@router.post("/topics")
async def hands_upsert_topic(request: Request):
    payload = await body(request, HandsTopicUpsertBody)
    svc = service(request)
    if any(hidden_hands_text(value, svc.s) for value in (payload.goal, payload.title)):
        raise HTTPException(400, "sensitive_goal_blocked")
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
    if payload.expected_revision is not None:
        rpc_params["expected_revision"] = payload.expected_revision
    if payload.schedule_kind == "interval":
        rpc_params["interval_minutes"] = payload.interval_minutes
    elif payload.schedule_kind == "daily":
        rpc_params["run_time"] = payload.run_time
    elif payload.schedule_kind == "weekly":
        rpc_params["run_time"] = payload.run_time
        rpc_params["weekday"] = payload.weekday

    async with domain_lock(request, "hands"):
        mod = _require_hands_module(svc)
        # A disabled module can still be configured. Don't ask an older or
        # still-switching plugin to start a run alongside this save.
        skip_run = payload.run_immediately and not bool(getattr(mod, "enabled", True))
        if skip_run:
            rpc_params["run_immediately"] = False
        try:
            result = await _topic_rpc(
                mod, svc.s, "hands.topics.upsert", rpc_params, rpc_timeout=20.0
            )
        except Rejected as exc:
            _raise_hands_rpc_http_error(exc)
        if skip_run:
            return {**result, "queued": False, "reason": "plugin_disabled"}
        return result


@router.post("/topics/{topic_key}/toggle")
async def hands_toggle_topic(request: Request, topic_key: str):
    key = _validate_topic_key_path(topic_key)
    payload = await body(request, HandsTopicToggleBody)
    svc = service(request)
    async with domain_lock(request, "hands"):
        mod = _require_hands_module(svc)
        try:
            params = {"topic_key": key, **payload.model_dump(exclude_none=True)}
            if payload.enabled:
                await _guard_topic_launch(mod, svc, params)
            return await _topic_rpc(mod, svc.s, "hands.topics.toggle", params)
        except Rejected as exc:
            _raise_hands_rpc_http_error(exc)


@router.post("/topics/{topic_key}/run")
async def hands_run_topic(request: Request, topic_key: str):
    key = _validate_topic_key_path(topic_key)
    payload = await body(request, HandsTopicRunBody)
    svc = service(request)
    async with domain_lock(request, "hands"):
        mod = _require_hands_module(svc)
        if not bool(getattr(mod, "enabled", True)):
            raise HTTPException(409, "plugin_disabled")
        try:
            params = {"topic_key": key, **payload.model_dump(exclude_none=True)}
            await _guard_topic_launch(mod, svc, params)
            return await _topic_rpc(mod, svc.s, "hands.topics.run_now", params, rpc_timeout=20.0)
        except Rejected as exc:
            _raise_hands_rpc_http_error(exc)


@router.delete("/topics/{topic_key}")
async def hands_delete_topic(request: Request, topic_key: str):
    key = _validate_topic_key_path(topic_key)
    params = {"topic_key": key}
    version = request.headers.get("If-Match")
    if version is not None:
        if not re.fullmatch(r'"[0-9a-f]{24}"', version):
            raise HTTPException(400, "invalid_admin_input")
        params["expected_revision"] = version[1:-1]
    svc = service(request)
    async with domain_lock(request, "hands"):
        mod = _require_hands_module(svc)
        try:
            return await mod.call_custom_rpc(
                "hands.topics.delete",
                params,
                timeout=15.0,
            )
        except Rejected as exc:
            _raise_hands_rpc_http_error(exc)
