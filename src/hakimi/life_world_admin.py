"""Authenticated control plane for world state, life engine rhythm/actions, ledger, and MC goals."""

from __future__ import annotations

import asyncio
import inspect
import json
import re
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from . import world_observations
from .admin_common import (
    body,
    domain_lock,
    invalid_input_http_error,
    partial_body,
    require_component,
    service,
)
from .life_engine import LifeEngineConfig
from .life_modules_admin import module_detail
from .modules.actions import ActionCall, Mode, reject_reason
from .rest_policy import RestHoursConfig

router = APIRouter(prefix="/admin/api/life")


INTENT_ID_RE = re.compile(r"^[a-f0-9]{16,64}$")
LEDGER_ID_RE = re.compile(r"^[A-Za-z0-9:._-]{1,128}$")
LIFE_INTENT_LIMIT = 40
LIFE_EVENT_LIMIT = 30
SENSOR_TIMEOUT_SECONDS = 3.0


LifeConfigMirror = LifeEngineConfig


class WorldStateAdminUpdate(BaseModel):
    """Strict manual world-state / Attention Lock update from the admin console."""

    model_config = ConfigDict(extra="forbid", strict=True)

    current_module: str | None = Field(default=None, min_length=1, max_length=64)
    focus_level: Literal["LOW", "MEDIUM", "HIGH"] | None = None
    mood: str | None = Field(default=None, min_length=1, max_length=64)
    energy: float | None = Field(default=None, ge=0, le=100, multiple_of=0.1, allow_inf_nan=False)
    boredom: int | None = Field(default=None, ge=0, le=100)

    @field_validator("current_module", "mood")
    @classmethod
    def _non_blank(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            raise ValueError("value must not be blank")
        return stripped

    @model_validator(mode="after")
    def _require_any_field(self) -> WorldStateAdminUpdate:
        if all(
            v is None
            for v in (
                self.current_module,
                self.focus_level,
                self.mood,
                self.energy,
                self.boredom,
            )
        ):
            raise ValueError("at least one field must be provided")
        return self


class LedgerEventAdminCreate(BaseModel):
    """Strict manual event creation payload for the built-in event ledger."""

    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

    source_module: str = Field(default="owner_admin", min_length=1, max_length=32)
    target_module: str = Field(default="", max_length=32)
    event_type: str = Field(default="manual_todo", min_length=1, max_length=32)
    summary: str = Field(min_length=1, max_length=200)
    dedupe_key: str = Field(default="", max_length=80)
    due_in_minutes: int = Field(default=0, ge=0, le=43200)
    ttl_hours: int = Field(default=72, ge=1, le=336)
    visibility: Literal["public", "owner_private"] = "owner_private"

    @field_validator("source_module", "event_type", "summary")
    @classmethod
    def _non_blank_ledger(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("value must not be blank")
        return stripped

    @field_validator("target_module", "dedupe_key")
    @classmethod
    def _strip_ledger_opt(cls, value: str) -> str:
        return value.strip()


_MC_BRAIN_TELEMETRY_KEYS = frozenset(
    {
        "brain_enabled",
        "brain_active",
        "brain_busy",
        "session_intent",
        "active_plan",
        "waypoints",
        "action_log",
        "progression_stage",
        "gear_summary",
        "last_session_summary",
        "pending_build_ideas",
        "chest_contents",
        "brain_calls_recent",
        "brain_last_reason",
        "brain_screen_blocked_count",
        "brain_cruise_skipped_count",
        "brain_layer1_routed_count",
        "brain_l1_calls",
        "brain_l2_calls",
        "brain_l1_skips",
    }
)


def _normalize_mc_dimension(raw: Any) -> str:
    text = str(raw or "").strip()
    if text.lower().startswith("minecraft:"):
        text = text[10:]
    return text


class MinecraftAdminGoalRequest(BaseModel):
    """Strict admin control request for Mineflayer goals and pause/resume."""

    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

    view: Literal["life", "module"] = "life"
    action_type: Literal[
        "status",
        "connect",
        "disconnect",
        "explore",
        "mine",
        "gather",
        "goto",
        "follow",
        "observe",
        "build_plan",
        "chat",
        "look_signs",
        "stop",
        "idle",
        "pause",
        "resume",
        "craft",
        "acquire",
        "smelt",
        "hunt",
        "sleep",
        "chest",
        "drop_junk",
        "place",
        "give",
        "shelter",
        "guard",
        "evade",
        "attack",
        "farm",
        "interact",
    ]
    intent: str = Field(default="", max_length=80)
    topic: str = Field(default="", max_length=80)
    block_type: str = Field(default="", max_length=48)
    item_name: str = Field(default="", max_length=64)
    fuel_name: str = Field(default="", max_length=64)
    target_mob: str = Field(default="", max_length=32)
    target_player: str = Field(default="", max_length=16)
    crop: str = Field(default="", max_length=48)
    mode: str = Field(default="", max_length=32)
    station_type: str = Field(default="", max_length=64)
    message: str = Field(default="", max_length=120)
    count: int | None = Field(default=None, ge=1, le=64)
    max_stacks: int | None = Field(default=None, ge=1, le=12)
    radius: int | None = Field(default=None, ge=2, le=24)
    max_distance: float | None = Field(default=None, ge=1.0, le=2048.0)
    target_y: int | None = Field(default=None, ge=-64, le=320)
    xz_only: bool | None = None
    x: float | None = None
    y: float | None = None
    z: float | None = None

    @field_validator(
        "intent",
        "topic",
        "block_type",
        "item_name",
        "fuel_name",
        "target_mob",
        "target_player",
        "crop",
        "mode",
        "station_type",
        "message",
    )
    @classmethod
    def _strip_text(cls, value: str) -> str:
        return value.strip()


class ActionModeUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Mode
    view: Literal["life", "module"] = "life"


class WorldRhythmUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    schedule: dict[str, Any]
    rest: RestHoursConfig


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _parse_json_value(raw: Any, default: Any = None) -> Any:
    fallback = {} if default is None else default
    if raw is None or raw == "":
        return fallback
    if not isinstance(raw, str):
        return raw
    try:
        return json.loads(raw)
    except ValueError:
        return fallback


def _collect_mc_agent_status(svc: Any) -> dict[str, Any]:
    registry = getattr(svc, "modules", None)
    mc_mod = registry.get("minecraft") if registry is not None else None
    raw: dict[str, Any] = {}
    if mc_mod is not None and hasattr(mc_mod, "status_dict"):
        candidate = mc_mod.status_dict()
        if isinstance(candidate, dict):
            raw = candidate
    out: dict[str, Any] = {
        "bridge_ready": bool(raw.get("bridge_ready", False)),
        "mc_enabled": bool(raw.get("mc_enabled", False)),
        "mc_configured": bool(raw.get("mc_configured", False)),
        "connected": bool(raw.get("connected", False)),
        "paused": bool(raw.get("paused", False)),
        "dimension": _normalize_mc_dimension(raw.get("dimension")),
        "pos": raw.get("pos"),
        "health": raw.get("health"),
        "food": raw.get("food"),
        "active_task": str(raw.get("active_task") or ""),
        "activity": str(raw.get("activity") or ""),
        "nearby_entities": list(raw.get("nearby_entities") or []),
        "nearby_players": list(raw.get("nearby_players") or []),
        "recent_chat_or_sign": str(raw.get("recent_chat_or_sign") or ""),
        "equipment": dict(raw["equipment"]) if isinstance(raw.get("equipment"), dict) else {},
        "inventory_summary": list(raw.get("inventory_summary") or []),
        "free_slots": raw.get("free_slots"),
        "safe_food_count": raw.get("safe_food_count"),
        "in_water": bool(raw.get("in_water", False)),
        "in_shelter": bool(raw.get("in_shelter", False)),
        "sky_exposed": raw.get("sky_exposed"),
        "sky_light": raw.get("sky_light"),
        "combat_mode": str(raw.get("combat_mode") or "evade"),
        "guard_target": str(raw.get("guard_target") or ""),
        "time_of_day": str(raw.get("time_of_day") or ""),
        "nearby_resources": list(raw.get("nearby_resources") or []),
        "reflex_modes": list(raw.get("reflex_modes") or []),
        "last_death_pos": raw.get("last_death_pos"),
        "last_death_dimension": _normalize_mc_dimension(raw.get("last_death_dimension")),
        "last_death_at": raw.get("last_death_at"),
        "cave_entry_pos": raw.get("cave_entry_pos"),
        "wearing_gold_armor": bool(raw.get("wearing_gold_armor", False)),
        "has_water_bucket": bool(raw.get("has_water_bucket", False)),
        "updated_at": float(raw.get("updated_at", 0.0) or 0.0),
    }
    raw_brain = raw.get("brain") if isinstance(raw.get("brain"), dict) else {}
    brain_out: dict[str, Any] = {}
    for key, value in raw.items():
        if key not in out and (key in _MC_BRAIN_TELEMETRY_KEYS or key.startswith("brain_")):
            brain_out[key] = value
    for key, value in raw_brain.items():
        if isinstance(key, str) and (key in _MC_BRAIN_TELEMETRY_KEYS or key.startswith("brain_")):
            brain_out[key] = value
    out["brain"] = dict(brain_out)
    for key, value in brain_out.items():
        if key not in out:
            out[key] = value
    return out


async def _collect_modules_status(svc: Any, *, include_sensors: bool) -> list[dict[str, Any]]:
    registry = getattr(svc, "modules", None)
    if registry is None:
        return []
    mods = list(registry.all())

    async def _read_sensor(mod: Any) -> str:
        if not include_sensors or mod.inactive_reason:
            return ""
        try:
            res = await asyncio.wait_for(mod.get_sensor_summary(), timeout=SENSOR_TIMEOUT_SECONDS)
            return res if isinstance(res, str) else str(res or "")
        except Exception:
            return ""

    summaries = (
        await asyncio.gather(*(_read_sensor(mod) for mod in mods))
        if include_sensors and mods
        else [""] * len(mods)
    )
    return [
        {
            "module_id": mod.module_id,
            "enabled": mod.enabled,
            "node_region": mod.node_region,
            "attention_level": mod.attention_level,
            "proactive_paused": bool(mod.proactive_paused),
            "sensor_summary": summary,
        }
        for mod, summary in zip(mods, summaries, strict=True)
    ]


async def _read_intents(store: Any) -> list[dict[str, Any]]:
    rows = await store.recent_scheduled_intents(limit=LIFE_INTENT_LIMIT)
    return [
        {
            "id": row["id"],
            "created_at": float(row["created_at"]),
            "execute_after": float(row["execute_after"]),
            "expire_at": float(row["expire_at"]),
            "target_module": row["target_module"],
            "target_scope": row["target_scope"],
            "action_type": row["action_type"],
            "action_name": row["action_name"],
            "source_module": row["source_module"],
            "source_event_id": row["source_event_id"],
            "origin": row["origin"],
            "result_reason": row["result_reason"],
            "shadow_result": row["shadow_result"],
            "mood": row["mood"],
            "gate_condition": _parse_json_value(row["gate_condition_json"], {}),
            "intent_note": _parse_json_value(row["intent_note_json"], {}),
            "status": row["status"],
            "updated_at": float(row["updated_at"]),
        }
        for row in rows
    ]


async def _read_events(store: Any) -> list[dict[str, Any]]:
    rows = await store.recent_global_events(limit=LIFE_EVENT_LIMIT)
    return [
        {
            "id": row["id"],
            "created_at": float(row["created_at"]),
            "source_module": row["source_module"],
            "event_type": row["event_type"],
            "importance": row["importance"],
            "consumed": bool(row["consumed"]),
            "payload": (
                {"private_first": True}
                if (payload := _parse_json_value(row["payload_json"], {})).get("private_first")
                else payload
            ),
        }
        for row in rows
    ]


async def _build_life_status(
    svc: Any, *, include_sensors: bool = True, advance_experience: bool = False
) -> dict[str, Any]:
    engine = getattr(svc, "life_engine", None)
    engine_meta: dict[str, Any] = {}
    if engine is not None and hasattr(engine, "status"):
        raw_status = await _maybe_await(engine.status())
        if isinstance(raw_status, dict):
            config = dict(raw_status.get("config") or LifeConfigMirror().model_dump(mode="json"))
            source = str(raw_status.get("source") or "env")
            engine_meta = {k: v for k, v in raw_status.items() if k not in {"config", "source"}}
        else:
            config = LifeConfigMirror().model_dump(mode="json")
            source = "env"
    else:
        config = LifeConfigMirror().model_dump(mode="json")
        source = "env"

    ws = getattr(svc, "world_state", None)
    if ws is not None:
        if advance_experience:
            await ws.experience.advance(ws.clock())
        snap = ws.current
        last_proactive_at = snap.last_proactive_at
    else:
        snap = None
        last_proactive_at = 0.0

    store = getattr(svc, "store", None)
    if last_proactive_at <= 0.0 and store is not None:
        latest_ts = await store.latest_proactive_activity_at()
        if latest_ts > 0.0:
            last_proactive_at = latest_ts

    if snap is not None and ws is not None:
        experience = await ws.experience.view(ws.clock())
        world_state_data = {
            "experience": experience,
            "current_module": snap.current_module,
            "focus_level": snap.focus_level,
            "mood": snap.mood,
            "energy": snap.energy,
            "boredom": snap.boredom,
            "last_proactive_at": last_proactive_at,
            "updated_at": snap.updated_at,
            "proactive_suspended": bool(ws.proactive_suspended()),
            "modules": await _collect_modules_status(svc, include_sensors=include_sensors),
        }
    else:
        world_state_data = {
            "current_module": "idle",
            "focus_level": "LOW",
            "mood": "calm",
            "energy": 80,
            "boredom": 20,
            "last_proactive_at": last_proactive_at,
            "updated_at": 0.0,
            "proactive_suspended": False,
            "modules": await _collect_modules_status(svc, include_sensors=include_sensors),
        }

    proactive_mgr = getattr(svc, "proactive", None)
    onebot_connected = bool(proactive_mgr and proactive_mgr.onebot_connected())
    node_transport = getattr(svc, "node_transport", None)
    status_fn = getattr(node_transport, "status", None)
    raw_node_status = status_fn() if callable(status_fn) else {}
    if not isinstance(raw_node_status, dict):
        raw_node_status = {}
    raw_node_conn = getattr(node_transport, "connected", False)
    node_connected = bool(
        raw_node_conn() if callable(raw_node_conn) else raw_node_status.get("online", raw_node_conn)
    )
    node_configured = bool(
        raw_node_status.get("configured", getattr(svc.s, "node_ws_enabled", False))
    )
    bili_delegate_active = bool(
        node_connected and getattr(svc.s, "node_bili_delegate_enabled", True)
    )
    nodes = {
        "onebot_cn_napcat": {
            "connected": onebot_connected,
            "mode": svc.s.onebot_mode,
        },
        "shanghai_node_agent": {
            "configured": node_configured,
            "connected": node_connected,
            "node_id": raw_node_status.get("node_id") or getattr(svc.s, "node_id", "shanghai-cn-1"),
            "region": raw_node_status.get("region", "CN"),
            "source_ip": raw_node_status.get("source_ip"),
            "connected_at": raw_node_status.get("connected_at"),
            "last_heartbeat_at": raw_node_status.get("last_heartbeat_at"),
            "capabilities": list(raw_node_status.get("capabilities") or []),
            "rpc_calls": int(raw_node_status.get("rpc_calls", 0) or 0),
            "rpc_errors": int(raw_node_status.get("rpc_errors", 0) or 0),
            "bili_delegate_active": bili_delegate_active,
            "phase_note": "CN 反向 WSS 躯干专线",
        },
        "shanghai_mc_agent": _collect_mc_agent_status(svc),
    }

    cloud_memory = getattr(svc, "cloud_memory", None)
    latest_info_fn = getattr(cloud_memory, "latest_activity_info", None)
    if callable(latest_info_fn):
        if inspect.iscoroutinefunction(latest_info_fn):
            desktop_memory = await latest_info_fn()
        else:
            desktop_memory = await _maybe_await(await asyncio.to_thread(latest_info_fn))
    else:
        desktop_memory = {"enabled": bool(svc.s.enable_antigravity_memory)}

    intents = await _read_intents(svc.store)
    catalog = getattr(engine, "catalog", None)
    if catalog is not None:
        for item in intents:
            name = item["action_name"] or catalog.old_name(item)
            canon = catalog.canonical_name(name) or name
            item.update(action_name=name, executor_module=catalog.owners.get(canon))
    events = await _read_events(svc.store)
    receipts = await svc.store.recent_life_rule_receipts(limit=30)

    observations = None
    if engine is not None and hasattr(engine, "clock"):
        now = engine.clock()
        observations = await world_observations.overview(svc.store, now, svc.s.bot_timezone)
        if observations is not None:
            upcoming = observations["next_action"]
            slot_pairs = [
                (module, slot)
                for module in svc.modules.active()
                for slot in svc.modules.schedules_for(module)
            ]
            if slot_pairs:
                dues = await asyncio.gather(
                    *(engine.next_slot_at(module, slot, now) for module, slot in slot_pairs)
                )
                for (_module, slot), due in zip(slot_pairs, dues, strict=True):
                    if due is not None and (upcoming is None or due < upcoming["execute_after"]):
                        upcoming = {
                            "action": slot.name,
                            "label": slot.label or slot.name,
                            "execute_after": due,
                            "origin": "timer",
                        }
            observations["next_action"] = upcoming

    ledger = getattr(svc, "event_ledger", None)
    now_ledger = engine.clock() if engine is not None and hasattr(engine, "clock") else None
    ledger_events = await ledger.admin_list(now=now_ledger, limit=30) if ledger is not None else []

    resonance_mgr = getattr(svc, "share_resonance", None)
    if resonance_mgr is not None and hasattr(resonance_mgr, "admin_status"):
        try:
            resonance_status = await resonance_mgr.admin_status(now=now_ledger)
        except Exception:
            resonance_status = {
                "enabled": bool(config.get("resonance_enabled", True)),
                "ready": False,
            }
    else:
        resonance_status = {
            "enabled": bool(config.get("resonance_enabled", True)),
            "ready": False,
            "pending_count": 0,
            "owner_pending_count": 0,
            "group_pending_count": 0,
            "delivered_count": 0,
            "tracked_scopes": 0,
            "positive_streak_scopes": 0,
            "backoff_scopes": 0,
        }

    owner_mem = getattr(svc, "owner_memory", None)
    if owner_mem is not None and hasattr(owner_mem, "stats"):
        try:
            raw_om = await owner_mem.stats()
            owner_memory_status = dict(raw_om) if isinstance(raw_om, dict) else {"ready": False}
            owner_memory_status.setdefault(
                "ready",
                bool(getattr(owner_mem, "ready", getattr(owner_mem, "_initialized", False))),
            )
        except Exception:
            owner_memory_status = {"ready": False}
    else:
        owner_memory_status = {"ready": False}

    social_schedule: dict[str, Any] | None = None
    registry = getattr(svc, "modules", None)
    social_mod = registry.get("social_presence") if registry is not None else None
    if social_mod is not None and hasattr(social_mod, "scheduling"):
        effective_cfg = getattr(engine, "config", None)
        if effective_cfg is None:
            try:
                effective_cfg = LifeConfigMirror.model_validate(config)
            except Exception:
                effective_cfg = LifeConfigMirror()
        try:
            social_schedule = social_mod.scheduling(effective_cfg).model_dump()
        except Exception:
            social_schedule = None

    return {
        "config": config,
        "source": source,
        "timezone": svc.s.bot_timezone,
        "social_schedule": social_schedule,
        "engine": engine_meta,
        "observation": observations,
        "digest_history": await proactive_mgr.digest_history()
        if hasattr(proactive_mgr, "digest_history")
        else [],
        "world_state": world_state_data,
        "nodes": nodes,
        "desktop_memory": desktop_memory,
        "resonance": resonance_status,
        "owner_memory": owner_memory_status,
        "intents": intents,
        "rule_receipts": [dict(row) for row in receipts],
        "events": events,
        "ledger_events": ledger_events,
    }


async def _build_ledger_payload(svc: Any) -> dict[str, Any]:
    ledger = require_component(getattr(svc, "event_ledger", None), "event_ledger_unavailable")
    engine = getattr(svc, "life_engine", None)
    now = engine.clock() if engine is not None and hasattr(engine, "clock") else ledger.clock()
    pending, due = await ledger.status_counts(now=now)
    items = await ledger.admin_list(now=now, limit=50)
    consumed = sum(1 for item in items if item.get("status") == "consumed")
    expired = sum(1 for item in items if item.get("status") == "expired")
    modules = sorted(
        {m.module_id for m in svc.modules.all()}
        if getattr(svc, "modules", None) is not None
        else set()
    )
    return {
        "timezone": svc.s.bot_timezone,
        "counts": {
            "pending": pending,
            "due": due,
            "consumed": consumed,
            "expired": expired,
        },
        "ledger_events": items,
        "modules": modules,
    }


@router.get("")
async def life_status(request: Request):
    return await _build_life_status(service(request))


@router.get("/overview")
async def life_overview(request: Request):
    return await _build_life_status(service(request), include_sensors=False)


@router.put("")
async def life_save_config(request: Request):
    svc = service(request)
    async with domain_lock(request, "life"):
        engine = getattr(svc, "life_engine", None)
        if engine is not None and getattr(engine, "config", None) is not None:
            current = engine.config.model_dump(mode="json")
        elif engine is not None and hasattr(engine, "status"):
            st = await _maybe_await(engine.status())
            current = dict(
                (st.get("config") if isinstance(st, dict) else None)
                or LifeConfigMirror().model_dump(mode="json")
            )
        else:
            current = LifeConfigMirror().model_dump(mode="json")
        value = await partial_body(request, current, LifeEngineConfig)
        engine = require_component(engine, "life_engine_unavailable")
        try:
            await _maybe_await(engine.set_config(value))
        except ValueError:
            raise HTTPException(400, "unsupported_action_mode") from None
        return await _build_life_status(svc, include_sensors=False)


@router.put("/actions/{name}")
async def life_action_mode(request: Request, name: str):
    value = await body(request, ActionModeUpdate)
    svc = service(request)
    async with domain_lock(request, "life"):
        engine = svc.life_engine
        await engine.initialize()
        canonical = engine.catalog.canonical_name(name) or name
        config = engine.config.model_dump()
        if canonical != name:
            config["action_modes"].pop(name, None)
        config["action_modes"][canonical] = value.mode
        try:
            await engine.set_config(config)
        except ValueError:
            raise HTTPException(400, "unsupported_action_mode") from None
        if value.view == "module":
            return await module_detail(request, engine.catalog.owners[canonical])
        return await _build_life_status(svc, include_sensors=False)


@router.delete("")
async def life_reset_config(request: Request):
    svc = service(request)
    async with domain_lock(request, "life"):
        engine = require_component(getattr(svc, "life_engine", None), "life_engine_unavailable")
        await _maybe_await(engine.set_config(None))
        return await _build_life_status(svc, include_sensors=False)


@router.put("/rhythm")
@router.delete("/rhythm")
async def world_rhythm(request: Request):
    svc = service(request)
    update = await body(request, WorldRhythmUpdate) if request.method == "PUT" else None
    async with domain_lock(request, "life"):
        try:
            await svc.life_engine.set_rhythm(
                update.schedule if update else None, update.rest if update else None
            )
        except ValueError:
            raise HTTPException(400, "invalid_world_rhythm") from None
        return {
            "world": await _build_life_status(svc, include_sensors=False),
            "rest": svc.store.runtime.rest_hours_status(),
        }


@router.put("/world")
async def life_update_world(request: Request):
    value = await body(request, WorldStateAdminUpdate)
    svc = service(request)
    async with domain_lock(request, "life"):
        ws = require_component(getattr(svc, "world_state", None), "world_state_unavailable")
        try:
            await ws.experience.advance(ws.clock())
            await ws.update_state(
                current_module=value.current_module,
                focus_level=value.focus_level,
                mood=value.mood,
                energy=value.energy,
                boredom=value.boredom,
            )
        except ValidationError as exc:
            raise invalid_input_http_error(exc) from None
        except ValueError as exc:
            if str(exc) != "mc_task_required":
                raise
            raise HTTPException(400, "mc_task_required") from None
        return await _build_life_status(svc, include_sensors=False)


@router.post("/plan")
async def life_trigger_plan(request: Request):
    svc = service(request)
    engine = require_component(getattr(svc, "life_engine", None), "life_engine_unavailable")
    lock = request.app.state.admin_action_lock
    if lock.locked():
        raise HTTPException(409, "admin_action_busy")
    async with lock:
        request.app.state.admin_auth.costly()
        res = await _maybe_await(engine.trigger_plan_once())
        return res if isinstance(res, dict) else {"status": "ok", "result": res}


@router.post("/gatekeeper")
async def life_trigger_gatekeeper(request: Request):
    svc = service(request)
    engine = require_component(getattr(svc, "life_engine", None), "life_engine_unavailable")
    lock = request.app.state.admin_action_lock
    if lock.locked():
        raise HTTPException(409, "admin_action_busy")
    async with lock:
        request.app.state.admin_auth.costly()
        res = await _maybe_await(engine.tick_gatekeeper_once())
        return res if isinstance(res, dict) else {"status": "ok", "result": res}


@router.get("/ledger")
async def life_ledger_status(request: Request):
    return await _build_ledger_payload(service(request))


@router.post("/ledger")
async def life_create_ledger_event(request: Request):
    value = await body(request, LedgerEventAdminCreate)
    svc = service(request)
    async with domain_lock(request, "event_ledger"):
        ledger = require_component(getattr(svc, "event_ledger", None), "event_ledger_unavailable")
        engine = getattr(svc, "life_engine", None)
        now = engine.clock() if engine is not None and hasattr(engine, "clock") else ledger.clock()
        due_at = now + value.due_in_minutes * 60.0
        try:
            await ledger.post(
                value.source_module,
                value.event_type,
                value.summary,
                target_module=value.target_module,
                dedupe_key=value.dedupe_key or None,
                due_at=due_at,
                ttl_seconds=value.ttl_hours * 3600.0,
                visibility=value.visibility,
                now=now,
            )
        except ValueError:
            raise HTTPException(400, "invalid_admin_input") from None
        return await _build_ledger_payload(svc)


@router.delete("/ledger/{item_id}")
async def life_consume_ledger_event(request: Request, item_id: str):
    if not LEDGER_ID_RE.fullmatch(item_id):
        raise HTTPException(400, "invalid_admin_input")
    svc = service(request)
    async with domain_lock(request, "event_ledger"):
        ledger = require_component(getattr(svc, "event_ledger", None), "event_ledger_unavailable")
        engine = getattr(svc, "life_engine", None)
        now = engine.clock() if engine is not None and hasattr(engine, "clock") else ledger.clock()
        consumed = await ledger.consume(
            item_id, consumer="admin", allow_owner_private=True, now=now
        )
        if not consumed:
            raise HTTPException(404, "ledger_event_not_found")
        return await _build_ledger_payload(svc)


@router.delete("/intents/{intent_id}")
async def life_cancel_intent(request: Request, intent_id: str):
    if not INTENT_ID_RE.fullmatch(intent_id):
        raise HTTPException(400, "invalid_admin_input")
    svc = service(request)
    async with domain_lock(request, "life"):
        ws = require_component(getattr(svc, "world_state", None), "world_state_unavailable")
        status = await svc.store.scheduled_intent_status(intent_id)
        if status is None:
            raise HTTPException(404, "intent_not_found")
        if status != "pending":
            raise HTTPException(409, "intent_not_pending")
        changed = await ws.mark_intent(intent_id, "gated_skip", reason="admin_cancelled")
        if not changed:
            raise HTTPException(409, "intent_not_pending")
        return await _build_life_status(svc, include_sensors=False)


@router.post("/mc/goal")
async def life_mc_goal(request: Request):
    value = await body(request, MinecraftAdminGoalRequest)
    svc = service(request)
    registry = getattr(svc, "modules", None)
    mc_mod = registry.get("minecraft") if registry is not None else None
    require_component(
        mc_mod if mc_mod is not None and hasattr(mc_mod, "dispatch_goal") else None,
        "minecraft_module_unavailable",
    )
    lock = request.app.state.admin_action_lock
    if lock.locked():
        raise HTTPException(409, "admin_action_busy")
    async with lock:
        args = value.model_dump(
            exclude={"action_type", "view"}, exclude_defaults=True, exclude_none=True
        )
        ticket = {
            "action_name": "mc." + value.action_type,
            "target_scope": "",
            "origin": "admin",
            "action_type": value.action_type,
            "target_module": "minecraft",
            "arguments": args,
        }
        try:
            spec, validated = svc.life_engine.resolve(ticket, admin=True)
        except ValueError as exc:
            raise HTTPException(400, reject_reason(exc)) from None
        request.app.state.admin_auth.costly()
        result = await spec.run(ActionCall(ticket, validated, svc.life_engine.clock()))
        goal_result = result.details.get("result")
        if not isinstance(goal_result, dict):
            goal_result = {
                "ok": result.status == "done",
                "module_id": "minecraft",
                "summary": "",
                "artifacts": {},
                "reason": result.reason,
            }
        response = {
            "status": "ok" if result.status == "done" else "unavailable",
            "result": goal_result,
        }
        if value.view == "module":
            response["mc_status"] = _collect_mc_agent_status(svc)
        else:
            response["life"] = await _build_life_status(svc)
        return response
