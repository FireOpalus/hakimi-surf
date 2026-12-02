"""Standalone hot-plug Minecraft bridge plugin (CN node, HIGH attention)."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import logging
import math
import os
import re
import time
from typing import Any, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from hakimi_plugin_sdk import (
    ActionSpec,
    HakimiPluginClient,
    PluginRpcError,
    PluginRuntimeConfig,
    ThinkingSceneSpec,
    parse_bool_env,
    resolve_plugin_connection_env,
    run_plugin_main,
)

from .play_brain import McBrainConfig, McPlayBrain, _sanitize_text
from .play_brain_models import normalize_dimension, normalize_item_alias

log = logging.getLogger("hakimi_plugin_minecraft")

_MC_THEME = re.compile(
    r"我的世界|minecraft|\bmc\b|红石|生电|建筑教程|生存建筑|刷铁机|下界|末地|苦力怕",
    re.I,
)

_MC_ALLOWED_DISPATCH_FIELDS = (
    "action_type",
    "topic",
    "block_type",
    "item_name",
    "fuel_name",
    "target_mob",
    "mode",
    "crop",
    "station_type",
    "count",
    "max_stacks",
    "radius",
    "target_y",
    "xz_only",
    "max_distance",
    "x",
    "y",
    "z",
    "target_player",
    "message",
    "sleep_server",
    "intent_note",
    "mood",
    "gate_condition",
)

_ITEM_ID_RE = re.compile(r"^[a-z0-9_]{1,48}\Z")
_INVENTORY_ENTRY_RE = re.compile(r"^[a-z0-9_]{1,48}:[1-9][0-9]{0,4}\Z")
_PLAYER_ID_RE = re.compile(r"^[A-Za-z0-9_]{1,16}\Z")
_EQUIPMENT_SLOTS = ("main_hand", "off_hand", "head", "chest", "legs", "feet")
_EMPTY_EQUIPMENT: dict[str, str] = {slot: "" for slot in _EQUIPMENT_SLOTS}
_VALID_TIME_OF_DAY = frozenset({"day", "sunset", "night", "sunrise"})
_VALID_REFLEX_MODES = frozenset(
    {
        "auto_eat",
        "shield_ready",
        "shield_raised",
        "auto_torch",
        "sheltered",
        "combat_retreat",
        "evade_active",
        "hazard_fire",
        "hazard_water",
        "hazard_lava",
        "hazard_suffocation",
        "hazard_cactus",
        "hazard_berry_bush",
        "hazard_contact",
        "hazard_powder_snow",
        "hazard_freeze",
        "hazard_void",
        "unstuck_blacklist",
    }
)
_TACTICAL_MC_EVENTS = frozenset(
    {
        "mc_health_alert",
        "mc_death",
        "mc_creeper_alert",
        "mc_combat_retreat",
        "mc_low_food",
    }
)
_HEALTH_ALERT_COOLDOWN_SECONDS = 60.0
_DISPATCH_GOAL_RPC_TIMEOUT = 46.0

_BRIDGE_FLAG_KEYS = ("bridge_ready", "mc_enabled", "mc_configured", "paused")
_NON_SNAPSHOT_KEYS = frozenset(
    {
        "bridge_ready",
        "mc_enabled",
        "mc_configured",
        "paused",
        "phase",
        "snapshot",
        "milestone",
        "reason",
        "accepted",
        "ok",
    }
)
_SNAPSHOT_FIELD_KEYS = frozenset(
    {
        "connected",
        "dimension",
        "pos",
        "health",
        "food",
        "activity",
        "active_task",
        "nearby_entities",
        "nearby_players",
        "recent_chat_or_sign",
        "equipment",
        "inventory_summary",
        "free_slots",
        "safe_food_count",
        "in_water",
        "in_shelter",
        "sky_exposed",
        "sky_light",
        "combat_mode",
        "guard_target",
        "time_of_day",
        "nearby_resources",
        "reflex_modes",
        "last_death_pos",
        "last_death_dimension",
        "last_death_at",
        "cave_entry_pos",
        "wearing_gold_armor",
        "has_water_bucket",
        "updated_at",
    }
)
_BRAIN_MILESTONE_EVENTS = frozenset(
    {
        "mc_player_chat",
        "mc_health_alert",
        "mc_death",
        "mc_rare_find",
        "mc_player_spotted",
        "mc_low_food",
        "mc_creeper_alert",
        "mc_combat_retreat",
    }
)
_UNCERTAIN_REASONS = frozenset(
    {
        "mc_rpc_timeout",
        "mc_invalid_response",
        "node_rpc_timeout",
        "node_disconnected",
        "mc_invalid_receipt",
        "node_invalid_response",
        "mc_bridge_timeout",
        "mc_bridge_disconnected",
        "mc_bridge_invalid_response",
        "node_rpc_failed",
        "plugin_rpc_timeout",
        "plugin_disconnected",
    }
)
_STATUS_SYNC_KEYS = (
    "snapshot",
    "bridge_ready",
    "mc_enabled",
    "mc_configured",
    "paused",
    "connected",
    "activity",
    "phase",
    "combat_mode",
    "guard_target",
)
_WAKE_FAILED_IDLE_ACTIVITIES = frozenset({"待机", "已暂停", "连接已断开", "离线"})
_RARE_BLOCK_LABELS: dict[str, str] = {
    "diamond_ore": "钻石矿",
    "deepslate_diamond_ore": "深层钻石矿",
    "emerald_ore": "绿宝石矿",
    "deepslate_emerald_ore": "深层绿宝石矿",
    "ancient_debris": "远古残骸",
    "spawner": "刷怪笼",
    "obsidian": "黑曜石",
    "gold_ore": "金矿",
    "deepslate_gold_ore": "深层金矿",
    "iron_ore": "铁矿",
    "deepslate_iron_ore": "深层铁矿",
    "nether_quartz_ore": "下界石英矿",
    "end_portal_frame": "末地传送门框架",
}


def _fmt_num(val: int | float) -> str:
    fval = float(val)
    return str(int(fval)) if fval.is_integer() else str(round(fval, 1))


def _normalize_pos(pos: Any) -> tuple[float, float, float] | str | None:
    if pos is None:
        return None
    if isinstance(pos, dict) and all(k in pos for k in ("x", "y", "z")):
        try:
            x, y, z = float(pos["x"]), float(pos["y"]), float(pos["z"])
            if math.isfinite(x) and math.isfinite(y) and math.isfinite(z):
                return (x, y, z)
        except (TypeError, ValueError):
            pass
        return _sanitize_text(str(pos), max_tokens=16) or None
    if isinstance(pos, (list, tuple)) and len(pos) == 3:
        try:
            x, y, z = float(pos[0]), float(pos[1]), float(pos[2])
            if math.isfinite(x) and math.isfinite(y) and math.isfinite(z):
                return (x, y, z)
        except (TypeError, ValueError):
            pass
        return _sanitize_text(str(pos), max_tokens=16) or None
    if isinstance(pos, str):
        return _sanitize_text(pos, max_tokens=16) or None
    return _sanitize_text(str(pos), max_tokens=16) or None


def _normalize_item_id(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    cleaned = normalize_item_alias(raw)
    return cleaned if _ITEM_ID_RE.fullmatch(cleaned) else ""


def _sanitize_equipment(raw: Any, *, connected: bool) -> dict[str, str]:
    out = dict(_EMPTY_EQUIPMENT)
    if not connected or not isinstance(raw, dict):
        return out
    for slot in _EQUIPMENT_SLOTS:
        out[slot] = _normalize_item_id(raw.get(slot))
    return out


def _sanitize_inventory_summary(raw: Any, *, connected: bool) -> list[str]:
    if not connected or not isinstance(raw, (list, tuple)):
        return []
    out: list[str] = []
    for entry in raw:
        if len(out) >= 16:
            break
        if not isinstance(entry, str):
            continue
        stripped = entry.strip()
        item_part, sep, count_part = stripped.rpartition(":")
        if not sep:
            continue
        clean_item = _normalize_item_id(item_part)
        if not clean_item:
            continue
        formatted = f"{clean_item}:{count_part.strip()}"
        if _INVENTORY_ENTRY_RE.fullmatch(formatted):
            out.append(formatted)
    return out


def _sanitize_missing_materials(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[dict[str, Any]] = []
    for entry in raw:
        if len(out) >= 16:
            break
        if not isinstance(entry, dict):
            continue
        item = _normalize_item_id(entry.get("item"))
        if not item:
            continue
        need = entry.get("need")
        have = entry.get("have")
        shortfall = entry.get("shortfall")
        if any(
            isinstance(v, bool) or not isinstance(v, int) or v < 0 for v in (need, have, shortfall)
        ):
            continue
        out.append({"item": item, "need": need, "have": have, "shortfall": shortfall})
    return out


def _sanitize_time_of_day(
    raw: Any, *, connected: bool
) -> Literal["", "day", "sunset", "night", "sunrise"]:
    if not connected or not isinstance(raw, str):
        return ""
    cleaned = raw.strip().lower()
    if cleaned == "day":
        return "day"
    if cleaned == "sunset":
        return "sunset"
    if cleaned == "night":
        return "night"
    if cleaned == "sunrise":
        return "sunrise"
    return ""


def _sanitize_nearby_resources(raw: Any, *, connected: bool) -> list[str]:
    if not connected or not isinstance(raw, (list, tuple)):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for entry in raw:
        if len(out) >= 12:
            break
        clean = _normalize_item_id(entry)
        if not clean or clean in seen:
            continue
        seen.add(clean)
        out.append(clean)
    return out


def _sanitize_reflex_modes(raw: Any, *, connected: bool) -> list[str]:
    if not connected or not isinstance(raw, (list, tuple)):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for entry in raw:
        if len(out) >= 8:
            break
        if not isinstance(entry, str):
            continue
        clean = entry.strip().lower()
        if clean in _VALID_REFLEX_MODES and clean not in seen:
            seen.add(clean)
            out.append(clean)
    return out


class MinecraftSnapshot(BaseModel):
    """Sanitized snapshot of the remote CN Mineflayer agent."""

    model_config = ConfigDict(extra="forbid")

    connected: bool = False
    dimension: str = ""
    pos: tuple[float, float, float] | str | None = None
    health: float | None = Field(default=None, ge=0)
    food: float | None = Field(default=None, ge=0)
    active_task: str = ""
    activity: str = ""
    nearby_entities: list[str] = Field(default_factory=list)
    nearby_players: tuple[str, ...] = ()
    recent_chat_or_sign: str = ""
    equipment: dict[str, str] = Field(default_factory=lambda: dict(_EMPTY_EQUIPMENT))
    inventory_summary: list[str] = Field(default_factory=list, max_length=16)
    free_slots: int | None = Field(default=None, ge=0, le=36)
    safe_food_count: int | None = Field(default=None, ge=0, le=2304)
    in_water: bool = False
    in_shelter: bool = False
    sky_exposed: bool | None = None
    sky_light: int | None = Field(default=None, ge=0, le=15)
    combat_mode: Literal["evade", "guard"] = "evade"
    guard_target: str = Field(default="", max_length=16)
    time_of_day: Literal["", "day", "sunset", "night", "sunrise"] = ""
    nearby_resources: list[str] = Field(default_factory=list, max_length=12)
    reflex_modes: list[str] = Field(default_factory=list, max_length=8)
    last_death_pos: tuple[float, float, float] | None = None
    last_death_dimension: str = ""
    last_death_at: float | None = None
    cave_entry_pos: tuple[float, float, float] | None = None
    wearing_gold_armor: bool = False
    has_water_bucket: bool = False
    updated_at: float = 0.0

    @field_validator("equipment")
    @classmethod
    def _validate_equipment(cls, value: dict[str, str]) -> dict[str, str]:
        if not isinstance(value, dict):
            raise ValueError("invalid_equipment")
        if set(value) - set(_EQUIPMENT_SLOTS):
            raise ValueError("unknown_equipment_slot")
        normalized: dict[str, str] = {}
        for slot in _EQUIPMENT_SLOTS:
            raw_item = value.get(slot, "")
            if not isinstance(raw_item, str):
                raise ValueError("invalid_equipment_item")
            if raw_item and not _ITEM_ID_RE.fullmatch(raw_item):
                raise ValueError("invalid_equipment_item")
            normalized[slot] = raw_item
        return normalized

    @field_validator("inventory_summary")
    @classmethod
    def _validate_inventory_summary(cls, value: list[str]) -> list[str]:
        if len(value) > 16:
            raise ValueError("inventory_summary_too_long")
        for entry in value:
            if not isinstance(entry, str) or not _INVENTORY_ENTRY_RE.fullmatch(entry):
                raise ValueError("invalid_inventory_entry")
        return value

    @field_validator("free_slots", "safe_food_count", "sky_light", mode="before")
    @classmethod
    def _reject_bool_free_slots(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("free_slots_bool_forbidden")
        return value

    @field_validator("guard_target")
    @classmethod
    def _validate_guard_target(cls, value: str) -> str:
        if value and not _PLAYER_ID_RE.fullmatch(value):
            raise ValueError("invalid_guard_target")
        return value

    @field_validator("nearby_resources")
    @classmethod
    def _validate_nearby_resources(cls, value: list[str]) -> list[str]:
        if len(value) > 12:
            raise ValueError("nearby_resources_too_long")
        for entry in value:
            if not isinstance(entry, str) or not _ITEM_ID_RE.fullmatch(entry):
                raise ValueError("invalid_nearby_resource")
        return value

    @field_validator("reflex_modes")
    @classmethod
    def _validate_reflex_modes(cls, value: list[str]) -> list[str]:
        if len(value) > 8:
            raise ValueError("reflex_modes_too_long")
        for entry in value:
            if not isinstance(entry, str) or entry not in _VALID_REFLEX_MODES:
                raise ValueError("invalid_reflex_mode")
        return value


class NoArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class ConnectArgs(NoArgs):
    intent: str = Field(default="", max_length=80)


class BuildArgs(NoArgs):
    topic: str = Field(default="", max_length=80)


class GatherArgs(NoArgs):
    block_type: str = Field(default="", max_length=48, pattern=r"^[a-z0-9_:]*$")
    count: int = Field(default=1, ge=1, le=8)


class MineArgs(NoArgs):
    block_type: str = Field(default="", max_length=48, pattern=r"^[a-z0-9_:]*$")
    count: int = Field(default=1, ge=1, le=16)
    mode: Literal["vein", "staircase", "branch"] = "vein"
    target_y: int | None = Field(default=None, ge=-64, le=320)


BlockArgs = MineArgs


class CraftArgs(NoArgs):
    item_name: str = Field(min_length=1, max_length=64)
    count: int = Field(default=1, ge=1, le=16)

    @field_validator("item_name")
    @classmethod
    def _validate_item_name(cls, value: str) -> str:
        cleaned = _normalize_item_id(value)
        if not cleaned:
            raise ValueError("invalid_item_name")
        return cleaned


class AcquireArgs(CraftArgs):
    """Arguments for 0-Token recursive resource gathering & crafting (`mc.acquire`)."""


class SmeltArgs(NoArgs):
    item_name: str = Field(default="", max_length=64)
    count: int = Field(default=1, ge=1, le=16)
    fuel_name: str = Field(default="", max_length=64)
    mode: Literal["smelt", "collect", "status"] = "smelt"

    @field_validator("item_name")
    @classmethod
    def _validate_item_name(cls, value: str) -> str:
        if not value.strip():
            return ""
        cleaned = _normalize_item_id(value)
        if not cleaned:
            raise ValueError("invalid_item_name")
        return cleaned

    @field_validator("fuel_name")
    @classmethod
    def _validate_fuel_name(cls, value: str) -> str:
        if not value.strip():
            return ""
        cleaned = _normalize_item_id(value)
        if not cleaned:
            raise ValueError("invalid_fuel_name")
        return cleaned


class GuardArgs(NoArgs):
    target_player: str = Field(default="", max_length=16)

    @field_validator("target_player")
    @classmethod
    def _validate_target_player(cls, value: str) -> str:
        cleaned = value.strip()
        if cleaned and not _PLAYER_ID_RE.fullmatch(cleaned):
            raise ValueError("invalid_target_player")
        return cleaned


class PositionArgs(NoArgs):
    x: float = Field(ge=-30000000, le=30000000)
    y: float = Field(ge=-2048, le=2048)
    z: float = Field(ge=-30000000, le=30000000)
    xz_only: bool = False
    max_distance: float | None = Field(default=None, ge=1, le=2048)


class FollowArgs(NoArgs):
    target_player: str = Field(pattern=r"^[A-Za-z0-9_]{1,16}$")


class ChatArgs(NoArgs):
    message: str = Field(min_length=1, max_length=120)

    @field_validator("message")
    @classmethod
    def _validate_message(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("empty_chat_message")
        if cleaned.startswith("/"):
            raise ValueError("mc_command_forbidden")
        return cleaned


class DisconnectArgs(NoArgs):
    sleep_server: bool | None = None


class HuntArgs(NoArgs):
    target_mob: str = Field(default="", max_length=32)
    count: int = Field(default=1, ge=1, le=3)

    @field_validator("target_mob")
    @classmethod
    def _validate_target_mob(cls, value: str) -> str:
        if not value.strip():
            return ""
        cleaned = _normalize_item_id(value)
        if not cleaned:
            raise ValueError("invalid_target_mob")
        return cleaned


class AttackArgs(NoArgs):
    target_mob: str = Field(default="", max_length=32)
    count: int = Field(default=1, ge=1, le=5)
    max_distance: float | None = Field(default=None, ge=4, le=32)

    @field_validator("target_mob")
    @classmethod
    def _validate_target_mob(cls, value: str) -> str:
        if not value.strip():
            return ""
        cleaned = _normalize_item_id(value)
        if not cleaned:
            raise ValueError("invalid_target_mob")
        return cleaned


class FarmArgs(NoArgs):
    mode: Literal["auto", "harvest", "plant", "till"] = "auto"
    crop: str = Field(default="", max_length=48)
    count: int = Field(default=8, ge=1, le=16)
    radius: int = Field(default=16, ge=2, le=24)

    @field_validator("crop")
    @classmethod
    def _validate_crop(cls, value: str) -> str:
        if not value.strip():
            return ""
        cleaned = _normalize_item_id(value)
        if not cleaned:
            raise ValueError("invalid_crop")
        return cleaned


class InteractArgs(NoArgs):
    mode: Literal[
        "fill_water",
        "place_water",
        "pickup_water",
        "light_portal",
        "enter_portal",
        "throw_eye",
        "reclaim_bed",
        "reclaim_station",
    ]
    item_name: str = Field(default="", max_length=64)
    station_type: str = Field(default="", max_length=64)
    x: float | None = Field(default=None, ge=-30000000, le=30000000)
    y: float | None = Field(default=None, ge=-2048, le=2048)
    z: float | None = Field(default=None, ge=-30000000, le=30000000)

    @field_validator("item_name", "station_type")
    @classmethod
    def _validate_item_name(cls, value: str) -> str:
        if not value.strip():
            return ""
        cleaned = _normalize_item_id(value)
        if not cleaned:
            raise ValueError("invalid_item_name")
        return cleaned


class ChestArgs(NoArgs):
    mode: Literal["deposit", "withdraw", "inspect"] = "deposit"
    item_name: str = Field(default="", max_length=64)
    count: int = Field(default=16, ge=1, le=64)

    @field_validator("item_name")
    @classmethod
    def _validate_item_name(cls, value: str) -> str:
        if not value.strip():
            return ""
        cleaned = _normalize_item_id(value)
        if not cleaned:
            raise ValueError("invalid_item_name")
        return cleaned


class PlaceArgs(NoArgs):
    item_name: str = Field(min_length=1, max_length=64)
    x: float | None = Field(default=None, ge=-30000000, le=30000000)
    y: float | None = Field(default=None, ge=-2048, le=2048)
    z: float | None = Field(default=None, ge=-30000000, le=30000000)

    @field_validator("item_name")
    @classmethod
    def _validate_item_name(cls, value: str) -> str:
        cleaned = _normalize_item_id(value)
        if not cleaned:
            raise ValueError("invalid_item_name")
        return cleaned


class GiveArgs(NoArgs):
    target_player: str = Field(pattern=r"^[A-Za-z0-9_]{1,16}$")
    item_name: str = Field(min_length=1, max_length=64)
    count: int = Field(default=1, ge=1, le=64)

    @field_validator("item_name")
    @classmethod
    def _validate_item_name(cls, value: str) -> str:
        cleaned = _normalize_item_id(value)
        if not cleaned:
            raise ValueError("invalid_item_name")
        return cleaned


class ShelterArgs(NoArgs):
    mode: Literal["auto", "enter", "exit"] = "auto"


class DropJunkArgs(NoArgs):
    max_stacks: int | None = Field(default=None, ge=1, le=12)


_CONNECT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "intent": {"type": "string", "maxLength": 80, "default": ""},
    },
    "required": [],
    "additionalProperties": False,
}
_BUILD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "topic": {"type": "string", "maxLength": 80, "default": ""},
    },
    "required": [],
    "additionalProperties": False,
}
_GATHER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "block_type": {"type": "string", "maxLength": 48, "default": ""},
        "count": {"type": "integer", "minimum": 1, "maximum": 8, "default": 1},
    },
    "required": [],
    "additionalProperties": False,
}
_MINE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "block_type": {"type": "string", "maxLength": 48, "default": ""},
        "count": {"type": "integer", "minimum": 1, "maximum": 16, "default": 1},
        "mode": {"type": "string", "enum": ["vein", "staircase", "branch"], "default": "vein"},
        "target_y": {"type": "integer", "minimum": -64, "maximum": 320},
    },
    "required": [],
    "additionalProperties": False,
}
_CRAFT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "item_name": {"type": "string", "minLength": 1, "maxLength": 64},
        "count": {"type": "integer", "minimum": 1, "maximum": 16, "default": 1},
    },
    "required": ["item_name"],
    "additionalProperties": False,
}
_SMELT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "item_name": {"type": "string", "maxLength": 64, "default": ""},
        "count": {"type": "integer", "minimum": 1, "maximum": 16, "default": 1},
        "fuel_name": {"type": "string", "maxLength": 64, "default": ""},
        "mode": {"type": "string", "enum": ["smelt", "collect", "status"], "default": "smelt"},
    },
    "required": [],
    "additionalProperties": False,
}
_GUARD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "target_player": {"type": "string", "maxLength": 16, "default": ""},
    },
    "required": [],
    "additionalProperties": False,
}
_POSITION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "x": {"type": "number", "minimum": -30000000, "maximum": 30000000},
        "y": {"type": "number", "minimum": -2048, "maximum": 2048},
        "z": {"type": "number", "minimum": -30000000, "maximum": 30000000},
        "xz_only": {"type": "boolean", "default": False},
        "max_distance": {"type": "number", "minimum": 1, "maximum": 2048},
    },
    "required": ["x", "y", "z"],
    "additionalProperties": False,
}
_FOLLOW_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "target_player": {"type": "string", "minLength": 1, "maxLength": 16},
    },
    "required": ["target_player"],
    "additionalProperties": False,
}
_CHAT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "message": {"type": "string", "minLength": 1, "maxLength": 120},
    },
    "required": ["message"],
    "additionalProperties": False,
}
_DISCONNECT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "sleep_server": {"type": "boolean"},
    },
    "required": [],
    "additionalProperties": False,
}
_HUNT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "target_mob": {"type": "string", "maxLength": 32, "default": ""},
        "count": {"type": "integer", "minimum": 1, "maximum": 3, "default": 1},
    },
    "required": [],
    "additionalProperties": False,
}
_ATTACK_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "target_mob": {"type": "string", "maxLength": 32, "default": ""},
        "count": {"type": "integer", "minimum": 1, "maximum": 5, "default": 1},
        "max_distance": {"type": "number", "minimum": 4, "maximum": 32},
    },
    "required": [],
    "additionalProperties": False,
}
_FARM_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "mode": {
            "type": "string",
            "enum": ["auto", "harvest", "plant", "till"],
            "default": "auto",
        },
        "crop": {"type": "string", "maxLength": 48, "default": ""},
        "count": {"type": "integer", "minimum": 1, "maximum": 16, "default": 8},
        "radius": {"type": "integer", "minimum": 2, "maximum": 24, "default": 16},
    },
    "required": [],
    "additionalProperties": False,
}
_INTERACT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "mode": {
            "type": "string",
            "enum": [
                "fill_water",
                "place_water",
                "pickup_water",
                "light_portal",
                "enter_portal",
                "throw_eye",
                "reclaim_bed",
                "reclaim_station",
            ],
        },
        "item_name": {"type": "string", "maxLength": 64, "default": ""},
        "station_type": {"type": "string", "maxLength": 64, "default": ""},
        "x": {"type": "number", "minimum": -30000000, "maximum": 30000000},
        "y": {"type": "number", "minimum": -2048, "maximum": 2048},
        "z": {"type": "number", "minimum": -30000000, "maximum": 30000000},
    },
    "required": ["mode"],
    "additionalProperties": False,
}
_CHEST_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "mode": {
            "type": "string",
            "enum": ["deposit", "withdraw", "inspect"],
            "default": "deposit",
        },
        "item_name": {"type": "string", "maxLength": 64, "default": ""},
        "count": {"type": "integer", "minimum": 1, "maximum": 64, "default": 16},
    },
    "required": [],
    "additionalProperties": False,
}
_PLACE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "item_name": {"type": "string", "minLength": 1, "maxLength": 64},
        "x": {"type": "number", "minimum": -30000000, "maximum": 30000000},
        "y": {"type": "number", "minimum": -2048, "maximum": 2048},
        "z": {"type": "number", "minimum": -30000000, "maximum": 30000000},
    },
    "required": ["item_name"],
    "additionalProperties": False,
}
_GIVE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "target_player": {"type": "string", "minLength": 1, "maxLength": 16},
        "item_name": {"type": "string", "minLength": 1, "maxLength": 64},
        "count": {"type": "integer", "minimum": 1, "maximum": 64, "default": 1},
    },
    "required": ["target_player", "item_name"],
    "additionalProperties": False,
}
_SHELTER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "mode": {
            "type": "string",
            "enum": ["auto", "enter", "exit"],
            "default": "auto",
        },
    },
    "required": [],
    "additionalProperties": False,
}
_DROP_JUNK_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "max_stacks": {"type": "integer", "minimum": 1, "maximum": 12},
    },
    "required": [],
    "additionalProperties": False,
}

_ACTION_SPECS: dict[str, tuple[str, dict[str, Any], type[BaseModel]]] = {
    "connect": (
        "登录进入 Minecraft 服务器上线游玩（白天精力充沛、想自己挖矿盖房探索或"
        "陪玩家玩时均可安排；如服务端休眠会自动唤醒）",
        _CONNECT_SCHEMA,
        ConnectArgs,
    ),
    "disconnect": (
        "主动退出 Minecraft 服务器下线待机休息（玩够了、精力偏低或准备换其他活动时使用）",
        _DISCONNECT_SCHEMA,
        DisconnectArgs,
    ),
    "build_plan": ("在记事本里记下接下来想在 Minecraft 里搭的建筑点子", _BUILD_SCHEMA, BuildArgs),
    "explore": ("在 Minecraft 世界里四处探索地形与新发现", {}, NoArgs),
    "mine": ("在游戏里挖掘指定矿石或方块", _MINE_SCHEMA, MineArgs),
    "gather": ("在游戏里收集指定资源方块", _GATHER_SCHEMA, GatherArgs),
    "craft": (
        "在游戏里合成指定工具、武器、护甲或物品（支持2x2和3x3工作台）",
        _CRAFT_SCHEMA,
        CraftArgs,
    ),
    "acquire": (
        "0-Token 自动递归筹料、烧炼并合成目标生存装备或道具"
        "（木/石/铁器、熔炉、火把、盾牌、面包、熟肉、床等）",
        _CRAFT_SCHEMA,
        AcquireArgs,
    ),
    "smelt": (
        "在游戏里用熔炉烧炼粗矿、生肉或原木等物品（自动寻炉或合成放置熔炉与燃料）",
        _SMELT_SCHEMA,
        SmeltArgs,
    ),
    "hunt": (
        "在游戏里狩猎附近常见食用被动动物获取肉类与羊毛（严禁伤害玩家、村民与宠物）",
        _HUNT_SCHEMA,
        HuntArgs,
    ),
    "attack": (
        "主动击杀指定敌对怪物获取掉落物（如烈焰人、末影人、骷髅；严禁攻击玩家与中立/保护生物）",
        _ATTACK_SCHEMA,
        AttackArgs,
    ),
    "farm": (
        "在游戏里收割成熟作物、补种种子或耕地维护农田",
        _FARM_SCHEMA,
        FarmArgs,
    ),
    "interact": (
        "执行白名单世界交互（装水/放水/收水、点燃或进入传送门、投掷末影之眼、回收床或工作站）",
        _INTERACT_SCHEMA,
        InteractArgs,
    ),
    "sleep": ("在游戏里寻找或放置床并入睡跳过黑夜与设置重生点", {}, NoArgs),
    "chest": ("在游戏里操作附近箱子或木桶存入、取出或查看物资", _CHEST_SCHEMA, ChestArgs),
    "drop_junk": (
        "安全丢弃背包中多余的泥土、枯叶、腐肉、花岗岩等低价值杂物腾出空格"
        "（严禁丢弃工具、武器、护甲、安全食物与关键物资）",
        _DROP_JUNK_SCHEMA,
        DropJunkArgs,
    ),
    "place": (
        "在游戏里安全放置白名单照明、功能或基础方块（火把、工作台、熔炉、箱子、床等）",
        _PLACE_SCHEMA,
        PlaceArgs,
    ),
    "give": ("在游戏里走到指定允许玩家身边并递出指定物品", _GIVE_SCHEMA, GiveArgs),
    "shelter": (
        "夜晚无床遇险时就地挖建1x1x2安全掩体并封顶苟到天亮，或白天挖开离开掩体",
        _SHELTER_SCHEMA,
        ShelterArgs,
    ),
    "guard": ("在游戏里切换为贴身护卫模式保护玩家并击退敌对怪物", _GUARD_SCHEMA, GuardArgs),
    "evade": ("在游戏里切换为安全躲避模式避免交战并优先保命", {}, NoArgs),
    "goto": ("在游戏里前往指定坐标位置", _POSITION_SCHEMA, PositionArgs),
    "follow": ("在游戏里跟随指定玩家一起行动", _FOLLOW_SCHEMA, FollowArgs),
    "chat": ("在游戏公屏里发一句短消息和在线玩家搭话（不可发/指令）", _CHAT_SCHEMA, ChatArgs),
    "observe": ("在游戏里环顾观察周围环境与生物", {}, NoArgs),
    "look_signs": ("在游戏里查看附近的告示牌文字", {}, NoArgs),
    "stop": ("停下当前正在执行的 Minecraft 动作", {}, NoArgs),
    "idle": ("在已连线的游戏世界里原地待机歇会儿", {}, NoArgs),
    "status": ("读取桥接与游戏实时状态", {}, NoArgs),
    "pause": ("暂停游戏自主动作", {}, NoArgs),
    "resume": ("恢复游戏自主动作", {}, NoArgs),
}
_OWNER_CHAT_VERBS = frozenset({"connect", "disconnect"})
_MACRO_PLANNER_VERBS = frozenset({"build_plan"})
_MICRO_GAME_VERBS = frozenset(
    {
        "explore",
        "mine",
        "gather",
        "craft",
        "acquire",
        "smelt",
        "hunt",
        "attack",
        "farm",
        "interact",
        "sleep",
        "chest",
        "drop_junk",
        "place",
        "give",
        "shelter",
        "guard",
        "evade",
        "goto",
        "follow",
        "chat",
        "observe",
        "look_signs",
        "stop",
        "idle",
    }
)
_ADMIN_ONLY_VERBS = frozenset({"status", "pause", "resume"})
_LONG_ACTION_VERBS = frozenset({"connect", "acquire", "smelt", "craft", "goto", "mine"})
_ACTION_TIMEOUT_LONG_SECONDS = 55.0
_ACTION_TIMEOUT_GOAL_SECONDS = 50.0
_ACTION_TIMEOUT_ADMIN_SECONDS = 20.0
_EFFORTFUL_VERBS = frozenset(
    {
        "explore",
        "goto",
        "mine",
        "gather",
        "craft",
        "acquire",
        "smelt",
        "hunt",
        "attack",
        "farm",
        "interact",
        "sleep",
        "chest",
        "drop_junk",
        "place",
        "give",
        "shelter",
        "follow",
    }
)
_OWNER_CHAT_ORIGINS = ["planner", "owner_chat", "rule", "timer", "legacy", "admin"]
_MACRO_PLANNER_ORIGINS = ["planner", "rule", "timer", "legacy", "admin"]
_MICRO_GAME_ORIGINS = ["rule", "legacy", "admin"]


class MinecraftPlugin:
    """Out-of-process Minecraft capability plugin wrapping HakimiPluginClient."""

    def __init__(
        self,
        *,
        ws_url: str,
        token: str,
        mc_bridge_url: str = "",
        mc_bridge_token: str = "",
        bridge_transport: Any = None,
        http: httpx.AsyncClient | None = None,
        clock: Any = None,
        connect_factory: Any = None,
        reconnect_min: float = 1.0,
        reconnect_max: float = 30.0,
        enable_brain: bool = False,
        brain_config: McBrainConfig | None = None,
    ) -> None:
        self.mc_bridge_url = mc_bridge_url.strip()
        self._mc_bridge_token = mc_bridge_token.strip()
        self.bridge_transport = bridge_transport
        self._owns_http = http is None
        self.http = http if http is not None else httpx.AsyncClient(follow_redirects=False)
        self.clock = clock if clock is not None else time.time

        self.enabled: bool = True
        self.node_online: bool = bool(self.mc_bridge_url or self.bridge_transport is not None)
        self.snapshot = MinecraftSnapshot()
        self._has_snapshot = False
        self.bridge_ready: bool = False
        self.mc_enabled: bool = False
        self.mc_configured: bool = False
        self._has_bridge_config_flags: bool = False
        self.paused: bool = False
        self.enable_brain: bool = bool(enable_brain)
        self.session_intent: str = ""
        self._sync_lock = asyncio.Lock()
        self._snapshot_seq: int = 0
        self._last_health_alert_at: float = -1e9
        self._node_disconnect_grace_task: asyncio.Task[None] | None = None
        self._in_node_disconnect_grace: bool = False
        self._grace_prev_connected: bool = False
        self.brain = McPlayBrain(self, config=brain_config)
        if (
            self.bridge_transport is not None
            and getattr(self.bridge_transport, "on_event", None) is None
            and hasattr(self.bridge_transport, "on_event")
        ):
            self.bridge_transport.on_event = self._on_node_event

        if self.enable_brain:
            scopes: tuple[str, ...] = ("actions", "sensors", "node_bridge", "thinking_scenes")
            thinking_scenes: tuple[ThinkingSceneSpec, ...] = (
                ThinkingSceneSpec(
                    key="mc.play",
                    label="MC 实时游玩",
                    default="low",
                    levels=("low", "medium", "high"),
                    output_tokens=2048,
                ),
            )
        else:
            scopes = ("actions", "sensors", "node_bridge")
            thinking_scenes = ()

        config = PluginRuntimeConfig(
            ws_url=ws_url,
            plugin_id="minecraft",
            token=token,
            display_name="Minecraft",
            description="游戏连接、活动目标与建造计划",
            scopes=scopes,
            capabilities=("context_data",),
            node_region="CN",
            admin_panel="minecraft",
            attention_level="HIGH",
            event_subscriptions=("bili_video_watched", "bili_mc_inspiration"),
            session_exit_action="mc.disconnect",
            reconnect_min=reconnect_min,
            reconnect_max=reconnect_max,
        )
        action_specs = tuple(
            self._build_action_spec(verb, desc, schema)
            for verb, (desc, schema, _) in _ACTION_SPECS.items()
        )
        self.client = HakimiPluginClient(
            config,
            actions=action_specs,
            thinking_scenes=thinking_scenes,
            initial_status=self.status_dict(),
            connect_factory=connect_factory,
        )
        self._bind_handlers()

    def _build_action_spec(self, verb: str, description: str, schema: dict[str, Any]) -> ActionSpec:
        admin_only = verb in _ADMIN_ONLY_VERBS
        if admin_only:
            origins = ["admin"]
        elif verb in _OWNER_CHAT_VERBS:
            origins = list(_OWNER_CHAT_ORIGINS)
        elif verb in _MACRO_PLANNER_VERBS:
            origins = list(_MACRO_PLANNER_ORIGINS)
        elif verb in _MICRO_GAME_VERBS:
            origins = list(_MICRO_GAME_ORIGINS)
        else:
            raise ValueError(f"unclassified_mc_verb:{verb}")

        async def _run(params: dict[str, Any]) -> dict[str, Any]:
            return await self._handle_action(verb, params)

        if admin_only:
            timeout_seconds = _ACTION_TIMEOUT_ADMIN_SECONDS
        elif verb in _LONG_ACTION_VERBS:
            timeout_seconds = _ACTION_TIMEOUT_LONG_SECONDS
        else:
            timeout_seconds = _ACTION_TIMEOUT_GOAL_SECONDS

        return ActionSpec(
            name=f"mc.{verb}",
            description=description,
            arguments=schema,
            origins=origins,
            effortful=verb in _EFFORTFUL_VERBS,
            interrupts_focus=False,
            window="any",
            aliases=[] if admin_only else [["minecraft", verb, False]],
            timeout_seconds=timeout_seconds,
            handler=_run,
        )

    def _bind_handlers(self) -> None:
        self.client.on_connect(self._on_connect)
        self.client.sensor(self._sensor_summary)
        self.client.rpc("mc.goal")(self._rpc_goal)
        self.client.rpc("context.read")(self._rpc_context_read)
        self.client.on_node_event(self._on_node_event)
        self.client.on_node_state(self._on_node_state)
        self.client.on_switch(self._on_switch)
        self.client.on_world_event(self._on_world_event)

    def _cancel_node_disconnect_grace(self) -> None:
        task = self._node_disconnect_grace_task
        self._node_disconnect_grace_task = None
        if task is not None and not task.done():
            task.cancel()

    async def close(self) -> None:
        self._cancel_node_disconnect_grace()
        self._in_node_disconnect_grace = False
        self._grace_prev_connected = False
        await self.brain.stop()
        await self.client.stop()
        if self._owns_http:
            await self.http.aclose()

    def _update_bridge_flags(self, raw: Any) -> None:
        if not isinstance(raw, dict):
            return
        nested = raw.get("snapshot")
        if isinstance(nested, dict):
            for key in _BRIDGE_FLAG_KEYS:
                if key in nested:
                    setattr(self, key, bool(nested[key]))
                    if key in ("mc_enabled", "mc_configured"):
                        self._has_bridge_config_flags = True
        for key in _BRIDGE_FLAG_KEYS:
            if key in raw:
                setattr(self, key, bool(raw[key]))
                if key in ("mc_enabled", "mc_configured"):
                    self._has_bridge_config_flags = True

    def _sanitize_snapshot(self, raw: dict[str, Any] | MinecraftSnapshot) -> MinecraftSnapshot:
        raw_dict = raw.model_dump() if isinstance(raw, MinecraftSnapshot) else dict(raw)
        if isinstance(raw_dict.get("snapshot"), dict) and not any(
            k in raw_dict for k in _SNAPSHOT_FIELD_KEYS
        ):
            source = dict(raw_dict["snapshot"])
        else:
            source = raw_dict
        data = {k: v for k, v in source.items() if k not in _NON_SNAPSHOT_KEYS}
        connected = bool(data.get("connected", False))
        dimension = normalize_dimension(data.get("dimension")) if connected else ""
        pos = _normalize_pos(data.get("pos")) if connected else None

        raw_health = data.get("health")
        health = (
            float(raw_health)
            if isinstance(raw_health, (int, float))
            and not isinstance(raw_health, bool)
            and math.isfinite(float(raw_health))
            and float(raw_health) >= 0
            else None
        )
        raw_food = data.get("food")
        food = (
            float(raw_food)
            if isinstance(raw_food, (int, float))
            and not isinstance(raw_food, bool)
            and math.isfinite(float(raw_food))
            and float(raw_food) >= 0
            else None
        )
        activity = _sanitize_text(str(data.get("activity") or ""), max_tokens=20)

        raw_entities = data.get("nearby_entities") or []
        entities: list[str] = []
        if isinstance(raw_entities, (list, tuple)):
            for item in raw_entities[:5]:
                clean_item = _sanitize_text(str(item), max_tokens=10)
                if clean_item:
                    entities.append(clean_item)
        elif isinstance(raw_entities, str) and raw_entities.strip():
            clean_item = _sanitize_text(raw_entities, max_tokens=12)
            if clean_item:
                entities.append(clean_item)

        raw_chat = data.get("recent_chat_or_sign")
        if isinstance(raw_chat, (list, tuple)):
            joined = " / ".join(str(x) for x in raw_chat if x is not None)
        else:
            joined = str(raw_chat or "")
        recent_chat_or_sign = _sanitize_text(joined, max_tokens=20)

        raw_ts = data.get("updated_at")
        updated_at = (
            float(raw_ts)
            if isinstance(raw_ts, (int, float))
            and not isinstance(raw_ts, bool)
            and math.isfinite(float(raw_ts))
            else float(self.clock())
        )
        raw_players = data.get("nearby_players") or []
        players: list[str] = []
        if connected:
            if isinstance(raw_players, (list, tuple)):
                for item in raw_players[:6]:
                    clean_player = _sanitize_text(str(item), max_tokens=10)
                    if clean_player and clean_player not in players:
                        players.append(clean_player)
            elif isinstance(raw_players, str) and raw_players.strip():
                clean_player = _sanitize_text(raw_players, max_tokens=10)
                if clean_player:
                    players.append(clean_player)

        equipment = _sanitize_equipment(data.get("equipment"), connected=connected)
        inventory_summary = _sanitize_inventory_summary(
            data.get("inventory_summary"), connected=connected
        )
        raw_free = data.get("free_slots")
        free_slots = (
            raw_free
            if connected
            and isinstance(raw_free, int)
            and not isinstance(raw_free, bool)
            and 0 <= raw_free <= 36
            else None
        )
        raw_safe_food = data.get("safe_food_count")
        safe_food_count = (
            raw_safe_food
            if connected
            and isinstance(raw_safe_food, int)
            and not isinstance(raw_safe_food, bool)
            and 0 <= raw_safe_food <= 2304
            else None
        )
        in_water = bool(data.get("in_water")) if connected else False
        in_shelter = bool(data.get("in_shelter")) if connected else False
        raw_sky_exposed = data.get("sky_exposed")
        sky_exposed = raw_sky_exposed if connected and isinstance(raw_sky_exposed, bool) else None
        raw_sky_light = data.get("sky_light")
        sky_light = (
            raw_sky_light
            if connected
            and isinstance(raw_sky_light, int)
            and not isinstance(raw_sky_light, bool)
            and 0 <= raw_sky_light <= 15
            else None
        )
        raw_mode = data.get("combat_mode")
        combat_mode: Literal["evade", "guard"] = "guard" if raw_mode == "guard" else "evade"
        raw_guard_target = data.get("guard_target")
        guard_target = (
            raw_guard_target.strip()
            if connected
            and combat_mode == "guard"
            and isinstance(raw_guard_target, str)
            and _PLAYER_ID_RE.fullmatch(raw_guard_target.strip())
            else ""
        )
        time_of_day = _sanitize_time_of_day(data.get("time_of_day"), connected=connected)
        nearby_resources = _sanitize_nearby_resources(
            data.get("nearby_resources"), connected=connected
        )
        reflex_modes = _sanitize_reflex_modes(data.get("reflex_modes"), connected=connected)
        raw_death_pos = _normalize_pos(data.get("last_death_pos")) if connected else None
        last_death_pos = raw_death_pos if isinstance(raw_death_pos, tuple) else None
        last_death_dimension = (
            normalize_dimension(data.get("last_death_dimension")) if connected else ""
        )
        raw_death_at = data.get("last_death_at")
        last_death_at = (
            float(raw_death_at)
            if connected
            and isinstance(raw_death_at, (int, float))
            and not isinstance(raw_death_at, bool)
            and math.isfinite(float(raw_death_at))
            and float(raw_death_at) >= 0
            else None
        )
        raw_cave_pos = _normalize_pos(data.get("cave_entry_pos")) if connected else None
        cave_entry_pos = raw_cave_pos if isinstance(raw_cave_pos, tuple) else None
        wearing_gold_armor = bool(data.get("wearing_gold_armor")) if connected else False
        has_water_bucket = bool(data.get("has_water_bucket")) if connected else False

        return MinecraftSnapshot(
            connected=connected,
            dimension=dimension,
            pos=pos,
            health=health,
            food=food,
            activity=activity,
            active_task=str(data.get("active_task") or "")[:16] if connected else "",
            nearby_entities=entities if connected else [],
            nearby_players=tuple(players),
            recent_chat_or_sign=recent_chat_or_sign,
            equipment=equipment,
            inventory_summary=inventory_summary,
            free_slots=free_slots,
            safe_food_count=safe_food_count,
            in_water=in_water,
            in_shelter=in_shelter,
            sky_exposed=sky_exposed,
            sky_light=sky_light,
            combat_mode=combat_mode,
            guard_target=guard_target,
            time_of_day=time_of_day,
            nearby_resources=nearby_resources,
            reflex_modes=reflex_modes,
            last_death_pos=last_death_pos,
            last_death_dimension=last_death_dimension,
            last_death_at=last_death_at,
            cave_entry_pos=cave_entry_pos,
            wearing_gold_armor=wearing_gold_armor,
            has_water_bucket=has_water_bucket,
            updated_at=updated_at,
        )

    def apply_snapshot(self, raw: dict[str, Any] | MinecraftSnapshot) -> MinecraftSnapshot:
        """Sanitize and store a remote Mineflayer snapshot synchronously."""
        self._update_bridge_flags(raw)
        sanitized = self._sanitize_snapshot(raw)
        self.snapshot = sanitized
        self._has_snapshot = True
        self._snapshot_seq += 1
        self.brain.observe_snapshot(sanitized)
        return sanitized

    def ingest_rpc_snapshot(self, data: dict[str, Any] | None) -> MinecraftSnapshot:
        """Synchronously apply bridge flags and snapshot returned in an RPC receipt."""
        if not isinstance(data, dict):
            return self.snapshot
        self._update_bridge_flags(data)
        raw_snap = data.get("snapshot")
        if isinstance(raw_snap, dict):
            if "connected" in raw_snap:
                merged_snap = dict(raw_snap)
            else:
                merged_snap = {**self.snapshot.model_dump(), **raw_snap}
            for flag in _BRIDGE_FLAG_KEYS:
                if flag in data and flag not in merged_snap:
                    merged_snap[flag] = data[flag]
            curr = self.apply_snapshot(merged_snap)
            if curr.connected:
                self.brain.note_players(curr.nearby_players)
            return curr
        stripped = {k: v for k, v in data.items() if k not in _NON_SNAPSHOT_KEYS}
        snapshot_fields = {k: v for k, v in stripped.items() if k in _SNAPSHOT_FIELD_KEYS}
        if snapshot_fields:
            merged = {**self.snapshot.model_dump(), **snapshot_fields}
            curr = self.apply_snapshot(merged)
            if curr.connected:
                self.brain.note_players(curr.nearby_players)
            return curr
        return self.snapshot

    def apply_status(self, raw: dict[str, Any]) -> MinecraftSnapshot:
        """Apply bridge status flags and optional snapshot without altering _has_snapshot."""
        if not isinstance(raw, dict):
            return self.snapshot
        self._update_bridge_flags(raw)
        nested = raw.get("snapshot")
        if isinstance(nested, dict):
            sanitized = self._sanitize_snapshot(nested)
            self.snapshot = sanitized
            self._has_snapshot = True
            self._snapshot_seq += 1
            self.brain.observe_snapshot(sanitized)
            return sanitized
        stripped = {k: v for k, v in raw.items() if k not in _NON_SNAPSHOT_KEYS}
        snapshot_fields = {k: v for k, v in stripped.items() if k in _SNAPSHOT_FIELD_KEYS}
        if snapshot_fields:
            merged = {**self.snapshot.model_dump(), **snapshot_fields}
            sanitized = self._sanitize_snapshot(merged)
            self.snapshot = sanitized
            self._snapshot_seq += 1
            if sanitized.connected:
                self._has_snapshot = True
            self.brain.observe_snapshot(sanitized)
        return self.snapshot

    def _macro_importance(
        self,
        event_type: str,
        raw_importance: Literal["low", "normal", "high"],
    ) -> Literal["low", "normal", "high"]:
        """Downgrade tactical survival reflexes so they never wake the macro LifeBlockPlanner."""
        if event_type in _TACTICAL_MC_EVENTS:
            return "normal"
        return raw_importance

    def _enrich_rare_find_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Attach a safe, public-ready Chinese `patrol_summary` to `mc_rare_find` payloads."""
        out = dict(payload)
        if not str(out.get("patrol_summary") or "").strip():
            blk = (
                _normalize_item_id(out.get("block"))
                or _sanitize_text(str(out.get("block") or ""), max_tokens=12)[:32]
            )
            dim = normalize_dimension(out.get("dimension") or self.snapshot.dimension)
            dim_prefix = {"the_nether": "在Minecraft下界", "the_end": "在Minecraft末地"}.get(
                dim, "在Minecraft"
            )
            blk_label = _RARE_BLOCK_LABELS.get(blk, blk)
            patrol_summary = (
                f"{dim_prefix}发现了稀有方块：{blk_label}"
                if blk_label
                else f"{dim_prefix}发现了稀有方块"
            )
            out["patrol_summary"] = patrol_summary
            if not str(out.get("summary") or "").strip():
                out["summary"] = patrol_summary
        return out

    async def _emit_world_event_safe(
        self,
        event_type: str,
        payload: dict[str, Any] | None = None,
        *,
        importance: Literal["low", "normal", "high"] = "normal",
        business_key: str | None = None,
        **extra: Any,
    ) -> None:
        if not self.client.connected:
            return
        out_payload = dict(payload) if payload is not None else {}
        if event_type == "mc_rare_find":
            out_payload = self._enrich_rare_find_payload(out_payload)
        emit_fn = self.client.emit_world_event
        kwargs: dict[str, Any] = {
            "importance": importance,
            "business_key": business_key,
        }
        if extra:
            try:
                sig = inspect.signature(emit_fn)
            except (TypeError, ValueError):
                sig = None
            if sig is None or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            ):
                kwargs.update(extra)
            else:
                for k, v in extra.items():
                    if k in sig.parameters:
                        kwargs[k] = v
        await emit_fn(event_type, out_payload, **kwargs)

    async def _emit_milestone(
        self,
        event_type: str,
        payload: dict[str, Any] | None = None,
        *,
        importance: Literal["low", "normal", "high"] = "normal",
        business_key: str | None = None,
    ) -> None:
        if not self.client.connected:
            return
        macro_imp = self._macro_importance(event_type, importance)
        await self._emit_world_event_safe(
            event_type,
            payload if payload is not None else {},
            importance=macro_imp,
            business_key=business_key,
        )

    def _clear_stale_wake_intent_if_idle(self, activity: str) -> None:
        """Clear stale `session_intent` when a wake/connect attempt falls back to idle offline."""
        if (
            not self.snapshot.connected
            and not self._in_node_disconnect_grace
            and self.session_intent
            and str(activity or "").strip() in _WAKE_FAILED_IDLE_ACTIVITIES
        ):
            self.session_intent = ""
            if (
                self.brain._session_started_at is not None
                and not self.brain._session_chat_highlights
                and not self.brain._session_milestones
            ):
                self.brain._session_started_at = None

    async def _handle_idle_disconnected_milestone(
        self, event_data: dict[str, Any], *, had_players: bool
    ) -> None:
        """Preserve exact idle-disconnect recap reason and sleep Paper cleanly when solo."""
        idle_reason = (
            _sanitize_text(str(event_data.get("reason") or ""), max_tokens=16)[:32]
            or "idle_disconnected"
        )
        await self.brain.flush_session_recap(reason=idle_reason)
        if (
            not had_players
            and not self.snapshot.nearby_players
            and self.bridge_ready
            and self.node_online
        ):
            try:
                await self.dispatch_goal(
                    {
                        "action_type": "disconnect",
                        "sleep_server": True,
                        "recap_reason": idle_reason,
                    }
                )
            except Exception as exc:
                log.warning(
                    "event=mc_idle_disconnect_sleep_server_failed reason=%s err=%s",
                    idle_reason,
                    exc,
                )

    async def update_snapshot(
        self,
        raw: dict[str, Any] | MinecraftSnapshot,
        *,
        milestone: dict[str, Any] | None = None,
        clear_wake_intent: bool = True,
    ) -> MinecraftSnapshot:
        """Sanitize snapshot, update local state, and emit transition milestones."""
        prev = self.snapshot
        prev_players = prev.nearby_players
        was_initialized = self._has_snapshot
        had_grace = self._grace_prev_connected
        effective_prev_connected = prev.connected or had_grace
        curr = self.apply_snapshot(raw)
        resumed_from_grace = False
        if curr.connected:
            resumed_from_grace = had_grace
            self._in_node_disconnect_grace = False
            self._grace_prev_connected = False
            self._cancel_node_disconnect_grace()
            self.brain.note_session_connected()
            self.brain.note_players(curr.nearby_players)
        elif effective_prev_connected:
            self._in_node_disconnect_grace = False
            self._grace_prev_connected = False
            self._cancel_node_disconnect_grace()
            self.session_intent = ""
        elif clear_wake_intent:
            self._clear_stale_wake_intent_if_idle(curr.activity)

        explicit = milestone or (raw.get("milestone") if isinstance(raw, dict) else None)
        is_disconnect_drop = (
            (was_initialized or had_grace) and effective_prev_connected and not curr.connected
        )
        prepared_recap: dict[str, Any] | None = None
        prepared_recap_reason = "disconnected"
        if is_disconnect_drop:
            if (
                isinstance(explicit, dict)
                and _sanitize_text(str(explicit.get("event_type") or ""), max_tokens=16)
                == "mc_idle_disconnected"
            ):
                ep = explicit.get("payload") if isinstance(explicit.get("payload"), dict) else {}
                prepared_recap_reason = (
                    _sanitize_text(str(ep.get("reason") or ""), max_tokens=16)[:32]
                    or "idle_disconnected"
                )
            prepared_recap = self.brain.prepare_session_recap(reason=prepared_recap_reason)
            self.brain.on_disconnect()
        if isinstance(explicit, dict) and explicit.get("event_type"):
            imp_raw = explicit.get("importance", "normal")
            imp: Literal["low", "normal", "high"] = (
                imp_raw if imp_raw in ("low", "normal", "high") else "normal"
            )
            exp_type = _sanitize_text(str(explicit["event_type"]), max_tokens=16)
            exp_payload = dict(explicit.get("payload") or {})
            if exp_type in {"mc_health_alert", "mc_death"}:
                self._last_health_alert_at = float(self.clock())
            await self._emit_milestone(
                exp_type or str(explicit["event_type"]),
                exp_payload,
                importance=imp,
                business_key=explicit.get("event_id"),
            )
            if exp_type == "mc_idle_disconnected":
                await self.brain.emit_prepared_session_recap(
                    prepared_recap, reason=prepared_recap_reason
                )
                prepared_recap = None
                await self._handle_idle_disconnected_milestone(
                    exp_payload, had_players=bool(prev_players)
                )
            elif exp_type in _BRAIN_MILESTONE_EVENTS:
                self.brain.on_milestone(exp_type, exp_payload)
        elif not effective_prev_connected and curr.connected and not resumed_from_grace:
            await self._emit_milestone(
                "mc_connected",
                {"dimension": curr.dimension, "activity": curr.activity},
                importance="normal",
            )
        elif is_disconnect_drop:
            await self._emit_milestone(
                "mc_disconnected",
                {"activity": curr.activity},
                importance="normal",
            )
        elif (
            prev.connected
            and curr.connected
            and prev.dimension
            and curr.dimension
            and prev.dimension != curr.dimension
        ):
            await self._emit_milestone(
                "dimension_changed",
                {"from": prev.dimension, "to": curr.dimension},
                importance="normal",
            )

        if (
            curr.connected
            and curr.health is not None
            and prev.health is not None
            and ((prev.health > 0 and curr.health <= 0) or (prev.health > 4 and curr.health <= 4))
        ):
            now = float(self.clock())
            if now - self._last_health_alert_at >= _HEALTH_ALERT_COOLDOWN_SECONDS:
                self._last_health_alert_at = now
                alert_payload = {"health": curr.health, "dimension": curr.dimension}
                await self._emit_milestone(
                    "mc_health_alert",
                    alert_payload,
                    importance="normal",
                )
                self.brain.on_milestone("mc_health_alert", alert_payload)
        if prepared_recap is not None:
            await self.brain.emit_prepared_session_recap(
                prepared_recap, reason=prepared_recap_reason
            )
        if not is_disconnect_drop:
            self.brain.on_snapshot(curr)
        await self.brain.flush_progression_milestones()
        return curr

    def status_dict(self) -> dict[str, Any]:
        """Return a strictly sanitized status dictionary matching MinecraftSlotModule."""
        snap = self.snapshot
        if isinstance(snap.pos, tuple):
            pos_val: list[float] | str | None = [float(v) for v in snap.pos]
        elif isinstance(snap.pos, str):
            pos_val = _sanitize_text(snap.pos, max_tokens=16) or None
        else:
            pos_val = None
        out: dict[str, Any] = {
            "bridge_ready": bool(self.bridge_ready),
            "mc_enabled": bool(self.mc_enabled),
            "mc_configured": bool(self.mc_configured),
            "connected": bool(snap.connected),
            "paused": bool(self.paused),
            "dimension": _sanitize_text(snap.dimension, max_tokens=12),
            "pos": pos_val,
            "health": snap.health,
            "food": snap.food,
            "activity": _sanitize_text(snap.activity, max_tokens=20),
            "active_task": _sanitize_text(snap.active_task, max_tokens=16),
            "nearby_players": [
                clean
                for item in snap.nearby_players[:6]
                if (clean := _sanitize_text(item, max_tokens=10))
            ],
            "equipment": dict(snap.equipment),
            "inventory_summary": list(snap.inventory_summary[:16]),
            "free_slots": snap.free_slots,
            "safe_food_count": snap.safe_food_count,
            "in_water": bool(snap.in_water),
            "in_shelter": bool(snap.in_shelter),
            "sky_exposed": snap.sky_exposed,
            "combat_mode": snap.combat_mode,
            "time_of_day": snap.time_of_day,
            "reflex_modes": list(snap.reflex_modes[:8]),
            "updated_at": float(snap.updated_at),
            **self.brain.telemetry(),
        }
        if snap.sky_light is not None:
            out["sky_light"] = snap.sky_light
        if snap.guard_target:
            out["guard_target"] = snap.guard_target
        if snap.wearing_gold_armor:
            out["wearing_gold_armor"] = True
        if snap.has_water_bucket:
            out["has_water_bucket"] = True
        if isinstance(snap.cave_entry_pos, tuple):
            out["cave_entry_pos"] = [float(v) for v in snap.cave_entry_pos]
        if isinstance(snap.last_death_pos, tuple):
            out["last_death_pos"] = [float(v) for v in snap.last_death_pos]
        if snap.last_death_dimension:
            out["last_death_dimension"] = snap.last_death_dimension
        if snap.last_death_at is not None:
            out["last_death_at"] = snap.last_death_at
        return out

    def format_sensor_summary(self) -> str:
        """Format rich macro-visible sensor text for both offline and online Minecraft states."""
        snap = self.snapshot
        if not snap.connected:
            cached_stage = (
                self.brain._progression.progression_stage or self.brain._progression.highest_stage
            )
            camp_keys = list(self.brain.camp_landmarks_summary(limit=3).keys())
            last_brief = self.brain._progression.last_session_summary
            pending_ideas = self.brain._progression.pending_build_ideas
            extra: list[str] = []
            if cached_stage:
                extra.append(f"阶段:{cached_stage}")
            if camp_keys:
                extra.append(f"营地:{','.join(camp_keys)}")
            if last_brief:
                extra.append(f"上次:{last_brief[:36]}")
            if pending_ideas:
                extra.append(f"待建:{pending_ideas[-1][:24]}")
            if self.bridge_ready:
                if not extra:
                    if not snap.activity or snap.activity == "待机":
                        return "MC躯干就绪(待机)"
                    return f"MC待机 {snap.activity}".strip()
                base = (
                    "MC待机"
                    if (not snap.activity or snap.activity == "待机")
                    else f"MC待机 {snap.activity}".strip()
                )
                return _sanitize_text(" ".join([base, *extra]), max_tokens=90)
            if extra:
                base = (
                    "MC离线"
                    if (not snap.activity or snap.activity == "离线")
                    else f"MC离线 {snap.activity}".strip()
                )
                return _sanitize_text(" ".join([base, *extra]), max_tokens=90)
            if snap.activity:
                return "MC离线" if snap.activity == "离线" else f"MC离线 {snap.activity}".strip()
            return "MC离线" if self._has_snapshot else ""

        parts = ["MC在线"]
        stage = self.brain.current_progression_stage(snap)
        if stage:
            parts.append(f"阶段:{stage}")
        if snap.dimension:
            parts.append(f"维度:{snap.dimension}")
        if snap.pos is not None:
            if isinstance(snap.pos, tuple):
                x, y, z = snap.pos
                parts.append(f"坐标:({_fmt_num(x)}, {_fmt_num(y)}, {_fmt_num(z)})")
            else:
                parts.append(f"坐标:{snap.pos}")
        if snap.health is not None:
            parts.append(f"生命:{_fmt_num(snap.health)}/20")
        if snap.activity:
            parts.append(f"正在:{snap.activity}")
        if snap.food is not None:
            parts.append(f"饱食:{_fmt_num(snap.food)}/20")
        if snap.nearby_players:
            parts.append(f"玩家:{','.join(snap.nearby_players[:3])}")
        if self.session_intent:
            clean_intent = _sanitize_text(self.session_intent, max_tokens=16)[:24]
            if clean_intent:
                parts.append(f"意图:{clean_intent}")
        if self.brain._active_plan:
            clean_plan = _sanitize_text(self.brain._active_plan, max_tokens=16)[:24]
            if clean_plan:
                parts.append(f"计划:{clean_plan}")
        if snap.nearby_entities:
            parts.append(f"附近:{','.join(snap.nearby_entities)}")
        if snap.recent_chat_or_sign:
            parts.append(f"见闻:{snap.recent_chat_or_sign}")
        if snap.combat_mode == "guard":
            parts.append(f"模式:护卫({snap.guard_target})" if snap.guard_target else "模式:护卫")
        if snap.time_of_day:
            parts.append(f"时段:{snap.time_of_day}")
        return _sanitize_text(" ".join(parts), max_tokens=90)

    async def _sensor_summary(self, _params: dict[str, Any] | None = None) -> str:
        return self.format_sensor_summary()

    def build_context_data(self, *, limit: int = 4) -> dict[str, Any]:
        """Return compact, privacy-safe MC state for planner and chat context (online/offline)."""
        if not self.enabled:
            return {}
        try:
            lim = max(1, min(5, int(limit)))
        except (TypeError, ValueError):
            lim = 4
        snap = self.snapshot
        ctx: dict[str, Any] = {
            "connected": bool(snap.connected),
            "progression_stage": self.brain.current_progression_stage(snap),
            "gear_summary": self.brain._progression.gear_summary,
            "last_session_summary": self.brain._progression.last_session_summary,
            "pending_build_ideas": list(self.brain._progression.pending_build_ideas[-lim:]),
            "camp_waypoints": self.brain.camp_landmarks_summary(limit=min(lim, 4)),
            "nearby_players": list(snap.nearby_players[:6]) if snap.connected else [],
        }
        if self.brain._progression.highest_stage:
            ctx["highest_stage"] = self.brain._progression.highest_stage
        if snap.connected:
            if snap.dimension:
                ctx["dimension"] = _sanitize_text(snap.dimension, max_tokens=12)
            if snap.activity:
                ctx["activity"] = _sanitize_text(snap.activity, max_tokens=16)[:32]
            if self.session_intent:
                ctx["session_intent"] = _sanitize_text(self.session_intent, max_tokens=20)[:40]
            if self.brain._active_plan:
                ctx["active_plan"] = _sanitize_text(self.brain._active_plan, max_tokens=20)[:40]
        return ctx

    async def _rpc_context_read(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        raw_limit = params.get("limit", 4) if isinstance(params, dict) else 4
        return self.build_context_data(limit=raw_limit)

    def compute_unavailable_actions(self) -> dict[str, str | None]:
        """Compute macro-visible session availability for `PluginBus` `unavailable_actions`."""
        if not self.node_online:
            connect_reason: str | None = "node_disconnected"
        elif not self.bridge_ready:
            connect_reason = "mc_bridge_disconnected"
        elif self.paused:
            connect_reason = "mc_paused"
        elif self.snapshot.connected:
            connect_reason = "mc_already_connected"
        else:
            connect_reason = None

        if not self.snapshot.connected:
            disconnect_reason: str | None = "mc_server_not_connected"
        elif not self.node_online:
            disconnect_reason = "node_disconnected"
        else:
            disconnect_reason = None

        if not self.enabled:
            build_plan_reason: str | None = "module_disabled"
        elif self._has_bridge_config_flags and not self.mc_enabled:
            build_plan_reason = "mc_disabled"
        elif self._has_bridge_config_flags and not self.mc_configured:
            build_plan_reason = "mc_unconfigured"
        else:
            build_plan_reason = None

        return {
            "mc.connect": connect_reason,
            "mc.disconnect": disconnect_reason,
            "mc.build_plan": build_plan_reason,
        }

    async def _push_client_status(self) -> None:
        if not self.client.connected:
            return
        status = self.status_dict()
        push_fn = self.client.push_status
        kwargs: dict[str, Any] = {}
        try:
            sig = inspect.signature(push_fn)
        except (TypeError, ValueError):
            sig = None
        if sig is not None and (
            "unavailable_actions" in sig.parameters
            or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        ):
            kwargs["unavailable_actions"] = self.compute_unavailable_actions()
        await push_fn(status, **kwargs)

    async def _push_status_and_activity(self) -> None:
        if not self.client.connected:
            return
        await self._push_client_status()
        snap = self.snapshot
        if snap.connected and not self.paused and self.bridge_ready:
            task = snap.active_task or "online"
            disconnected = False
        else:
            task = ""
            disconnected = not snap.connected
        await self.client.report_activity(
            task, updated_at=snap.updated_at, disconnected=disconnected
        )

    async def _apply_status_data(
        self,
        data: dict[str, Any],
        *,
        allow_snapshot: bool = True,
        clear_wake_intent: bool = True,
    ) -> None:
        if allow_snapshot:
            prev_connected = self.snapshot.connected
            had_grace = self._grace_prev_connected
            effective_prev_connected = prev_connected or had_grace
            has_nested = isinstance(data.get("snapshot"), dict)
            if has_nested:
                snap = dict(data["snapshot"])
                for flag in _BRIDGE_FLAG_KEYS:
                    if flag in data:
                        snap[flag] = data[flag]
                await self.update_snapshot(snap, clear_wake_intent=clear_wake_intent)
            self.apply_status(data)
            if not has_nested:
                if self.snapshot.connected:
                    self._in_node_disconnect_grace = False
                    self._grace_prev_connected = False
                    self._cancel_node_disconnect_grace()
                    self.brain.note_session_connected()
                    self.brain.note_players(self.snapshot.nearby_players)
                    await self.brain.flush_progression_milestones()
                elif effective_prev_connected and not self.snapshot.connected:
                    self._in_node_disconnect_grace = False
                    self._grace_prev_connected = False
                    self._cancel_node_disconnect_grace()
                    await self._execute_disconnect_teardown(reason="disconnected")
                    self.brain.on_snapshot(self.snapshot)
                elif clear_wake_intent and "activity" in data:
                    self._clear_stale_wake_intent_if_idle(self.snapshot.activity)
        else:
            self._update_bridge_flags(data)
        self.brain.on_state_change()
        await self._push_status_and_activity()

    async def _call_bridge(self, action: str, params: dict[str, Any]) -> dict[str, Any]:
        rpc_timeout = _DISPATCH_GOAL_RPC_TIMEOUT if action == "mc.dispatch_goal" else 15.0
        if self.bridge_transport is not None:
            call_fn = self.bridge_transport.call
            call_kwargs: dict[str, Any] = {}
            try:
                sig = inspect.signature(call_fn)
            except (TypeError, ValueError):
                sig = None
            if sig is not None and (
                "timeout" in sig.parameters
                or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            ):
                call_kwargs["timeout"] = rpc_timeout
            data = await call_fn(action, params, **call_kwargs)
            if not isinstance(data, dict):
                raise PluginRpcError("mc_bridge_invalid_response", "invalid bridge shape")
            self.node_online = True
            return data

        if self.mc_bridge_url:
            endpoint = self.mc_bridge_url.rstrip("/")
            if not endpoint.endswith("/rpc"):
                endpoint = f"{endpoint}/rpc"
            try:
                resp = await self.http.post(
                    endpoint,
                    json={"action": action, "params": params},
                    timeout=rpc_timeout,
                    follow_redirects=False,
                )
                resp.raise_for_status()
                data = resp.json()
            except httpx.TimeoutException as exc:
                raise PluginRpcError("mc_bridge_timeout", "mc bridge timed out") from exc
            except httpx.HTTPError as exc:
                raise PluginRpcError("mc_bridge_disconnected", "mc bridge unavailable") from exc
            except ValueError as exc:
                raise PluginRpcError("mc_bridge_invalid_response", "invalid bridge json") from exc
            if not isinstance(data, dict):
                raise PluginRpcError("mc_bridge_invalid_response", "invalid bridge shape")
            return data

        call_kwargs = {}
        try:
            sig = inspect.signature(self.client.node_call)
        except (TypeError, ValueError):
            sig = None
        if sig is not None and (
            "timeout" in sig.parameters
            or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        ):
            call_kwargs["timeout"] = rpc_timeout
        data = await self.client.node_call(action, params, **call_kwargs)
        self.node_online = True
        return data

    async def sync_status(self) -> bool:
        """Best-effort sync of mc.status; returns True when an authoritative snapshot applied."""
        if not self.enabled:
            return False
        seq = self._snapshot_seq
        async with self._sync_lock:
            if not self.enabled:
                return False
            try:
                data = await self._call_bridge("mc.status", {})
            except PluginRpcError as exc:
                if exc.code in {"node_disconnected", "node_not_dispatched"}:
                    self.node_online = False
                return False
            if isinstance(data, dict) and self.enabled:
                bare_stale = (
                    self._has_snapshot and "snapshot" not in data and "updated_at" not in data
                )
                allow_snapshot = (self._snapshot_seq == seq) and not bare_stale
                await self._apply_status_data(data, allow_snapshot=allow_snapshot)
                return bool(allow_snapshot and ("snapshot" in data or "connected" in data))
        return False

    async def _on_connect(self, welcome: dict[str, Any]) -> None:
        if "enabled" in welcome:
            self.enabled = bool(welcome["enabled"])
        await self.brain.load_waypoints()
        if self.enable_brain:
            self.brain.start()
        await self._push_client_status()
        await self.sync_status()

    async def _on_node_event(self, frame: dict[str, Any]) -> None:
        if not self.enabled or not isinstance(frame, dict):
            return
        self.node_online = True
        event_name = frame.get("event")
        payload = frame.get("payload") if isinstance(frame.get("payload"), dict) else {}
        if event_name == "mc.snapshot":
            await self.update_snapshot(payload)
            await self._push_status_and_activity()
        elif event_name == "mc.milestone":
            raw_type = payload.get("event_type") or payload.get("type") or "mc_milestone"
            clean_type = _sanitize_text(str(raw_type), max_tokens=16) or "mc_milestone"
            raw_imp = payload.get("importance", "normal")
            importance: Literal["low", "normal", "high"] = (
                raw_imp if raw_imp in ("low", "normal", "high") else "normal"
            )
            event_data = (
                dict(payload["payload"])
                if isinstance(payload.get("payload"), dict)
                else {
                    k: v
                    for k, v in payload.items()
                    if k not in {"event_type", "type", "importance", "event_id"}
                }
            )
            business_key = payload.get("event_id") or frame.get("id")
            if clean_type in {"mc_health_alert", "mc_death"}:
                self._last_health_alert_at = float(self.clock())
            await self._emit_milestone(
                clean_type,
                event_data,
                importance=importance,
                business_key=str(business_key) if business_key else None,
            )
            if clean_type == "mc_idle_disconnected":
                await self._handle_idle_disconnected_milestone(
                    event_data, had_players=bool(self.snapshot.nearby_players)
                )
            elif clean_type in _BRAIN_MILESTONE_EVENTS:
                self.brain.on_milestone(clean_type, event_data)

    async def _execute_disconnect_teardown(self, *, reason: str) -> None:
        self.session_intent = ""
        await self._emit_milestone(
            "mc_disconnected",
            {"activity": self.snapshot.activity},
            importance="normal",
        )
        await self.brain.flush_session_recap(reason=reason)
        self.brain.on_disconnect()
        if self.client.connected:
            await self._push_client_status()

    async def _finalize_node_disconnect_after_grace(self, grace_seconds: float) -> None:
        try:
            if grace_seconds > 0.0:
                await asyncio.sleep(grace_seconds)
            if self.node_online and self.snapshot.connected:
                self._in_node_disconnect_grace = False
                self._grace_prev_connected = False
                return
            self._in_node_disconnect_grace = False
            self._grace_prev_connected = False
            await self._execute_disconnect_teardown(reason="node_disconnected")
        except asyncio.CancelledError:
            raise
        finally:
            if self._node_disconnect_grace_task is asyncio.current_task():
                self._node_disconnect_grace_task = None

    async def _on_node_state(self, connected: bool) -> None:
        if connected:
            self._cancel_node_disconnect_grace()
            self._in_node_disconnect_grace = False
            self.node_online = True
            if self.enabled:
                authoritative = await self.sync_status()
                if self._grace_prev_connected and not self.snapshot.connected:
                    if authoritative:
                        self._grace_prev_connected = False
                        await self._execute_disconnect_teardown(reason="node_disconnected")
                    else:
                        grace = max(0.0, float(self.brain.config.node_disconnect_grace_seconds))
                        if grace > 0.0:
                            self._in_node_disconnect_grace = True
                            self._node_disconnect_grace_task = asyncio.create_task(
                                self._finalize_node_disconnect_after_grace(grace),
                                name="mc-node-disconnect-grace",
                            )
                        else:
                            self._grace_prev_connected = False
                            await self._execute_disconnect_teardown(reason="node_disconnected")
            else:
                if self._grace_prev_connected:
                    self._grace_prev_connected = False
                    await self._execute_disconnect_teardown(reason="node_disconnected")
                await self._stop_remote_goal_best_effort()
            return
        self.node_online = False
        self.bridge_ready = False
        was_connected = self.snapshot.connected or self._grace_prev_connected
        if was_connected:
            grace = max(0.0, float(self.brain.config.node_disconnect_grace_seconds))
            if grace > 0.0:
                self._cancel_node_disconnect_grace()
                self._grace_prev_connected = True
                self._in_node_disconnect_grace = True
                self.apply_snapshot(
                    {"connected": False, "bridge_ready": False, "activity": "节点连接断开"}
                )
                self._node_disconnect_grace_task = asyncio.create_task(
                    self._finalize_node_disconnect_after_grace(grace),
                    name="mc-node-disconnect-grace",
                )
            else:
                self._in_node_disconnect_grace = False
                self._grace_prev_connected = False
                await self.update_snapshot(
                    {"connected": False, "bridge_ready": False, "activity": "节点连接断开"}
                )
        self.brain.on_state_change()
        if self.client.connected:
            await self._push_client_status()
            await self.client.report_activity("", disconnected=True)

    async def _stop_remote_goal_best_effort(self) -> None:
        try:
            res = await self._call_bridge("mc.dispatch_goal", {"action_type": "stop"})
            if not isinstance(res, dict) or not res.get("ok"):
                log.warning("event=mc_module_stop_not_confirmed")
        except PluginRpcError:
            log.warning("event=mc_module_stop_not_confirmed")

    async def _on_switch(self, enabled: bool) -> None:
        self.enabled = bool(enabled)
        self.brain.on_state_change()
        if not self.enabled:
            if self.client.connected:
                await self.client.report_activity("", disconnected=True)
            await self._stop_remote_goal_best_effort()
        else:
            await self.sync_status()

    async def _on_world_event(self, event: dict[str, Any]) -> None:
        if not self.enabled or not isinstance(event, dict):
            return
        payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
        if payload.get("private_first"):
            return
        source_module = str(event.get("source_module") or "")
        event_type = str(event.get("event_type") or "")
        if payload.get("activity_kind") != "video_learning" and (
            source_module != "bilibili_surf"
            or event_type not in {"bili_video_watched", "bili_mc_inspiration"}
        ):
            return
        topic = str(payload.get("title", ""))
        summary = str(payload.get("summary", ""))
        if event_type == "bili_mc_inspiration" or _MC_THEME.search(f"{topic} {summary}"):
            await self.client.enqueue_reaction(
                "mc.build_plan",
                "刚刷到对胃口的 MC 视频，顺手记下想搭的建造灵感",
                ttl=7200,
                arguments={"topic": topic[:80]},
                legacy_module="minecraft",
                legacy_verb="build_plan",
                source_event_id=str(event.get("id") or ""),
            )

    def _goal_result(
        self,
        *,
        ok: bool,
        summary: str | None = None,
        artifacts: dict[str, Any] | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        return {
            "ok": bool(ok),
            "module_id": "minecraft",
            "summary": _sanitize_text(summary or "", max_tokens=90)
            if summary
            else self.format_sensor_summary(),
            "artifacts": dict(artifacts or {}),
            "reason": _sanitize_text(reason, max_tokens=20) if reason is not None else None,
        }

    async def dispatch_goal(self, ticket: dict[str, Any]) -> dict[str, Any]:
        """Validate and dispatch a Minecraft goal or control command, returning GoalResult dict."""
        if not self.enabled:
            return self._goal_result(ok=False, reason="module_disabled")
        verb = str(ticket.get("action_type") or "").strip()
        if verb not in _ACTION_SPECS:
            return self._goal_result(ok=False, reason="unknown_action")

        _, _, args_cls = _ACTION_SPECS[verb]
        raw_args = {
            k: ticket[k] for k in args_cls.model_fields if k in ticket and ticket[k] is not None
        }
        try:
            validated = args_cls.model_validate(raw_args)
        except ValidationError:
            return self._goal_result(
                ok=False,
                reason="invalid_action_arguments",
                artifacts={"not_dispatched": True},
            )

        recap_reason = str(ticket.get("recap_reason") or "").strip() or "disconnect"
        exit_reason = str(ticket.get("exit_reason") or "").strip()
        clean_ticket = {**ticket, **validated.model_dump()}
        clean_ticket.pop("recap_reason", None)
        clean_ticket.pop("exit_reason", None)
        if verb == "disconnect" and isinstance(validated, DisconnectArgs):
            effective_sleep = (
                validated.sleep_server
                if validated.sleep_server is not None
                else (exit_reason == "sleeping" and not self.snapshot.nearby_players)
            )
            clean_ticket["sleep_server"] = bool(effective_sleep)

        if verb == "build_plan" and isinstance(validated, BuildArgs):
            clean_topic = self.brain.record_build_idea(validated.topic)
            if clean_topic:
                clean_ticket["topic"] = clean_topic
            if self.client.connected and clean_topic:
                persisted_kv = await self.brain.save_progression_state()
                persisted_ledger = False
                dedupe_hash = hashlib.sha256(clean_topic.encode("utf-8")).hexdigest()[:12]
                try:
                    await self._emit_world_event_safe(
                        "mc_build_plan",
                        {
                            "topic": clean_topic,
                            "pending_build_ideas": list(
                                self.brain._progression.pending_build_ideas
                            ),
                            "summary": f"记下MC建造灵感：{clean_topic}",
                            "patrol_summary": f"记下了新的Minecraft建造点子：{clean_topic}",
                        },
                        importance="normal",
                        business_key=f"mc-build-plan:{dedupe_hash}",
                        summary=f"MC待建灵感：{clean_topic}",
                        visibility="public",
                        ttl_seconds=3 * 86400.0,
                        write_ledger=True,
                    )
                    persisted_ledger = True
                except Exception as exc:
                    log.warning(
                        "event=mc_build_plan_ledger_emit_failed topic=%r err=%s",
                        clean_topic,
                        exc,
                    )
                await self._push_client_status()
                bridge_forwarded = False
                can_forward = bool(
                    self.node_online
                    and (
                        self.bridge_ready or self.mc_bridge_url or self.bridge_transport is not None
                    )
                )
                if can_forward:
                    try:
                        bridge_data = await self._call_bridge(
                            "mc.dispatch_goal",
                            {"action_type": "build_plan", "topic": clean_topic},
                        )
                        if isinstance(bridge_data, dict):
                            bridge_forwarded = (
                                bridge_data.get("ok") is True
                                and bridge_data.get("accepted", True) is True
                            )
                            if any(k in bridge_data for k in _STATUS_SYNC_KEYS):
                                await self._apply_status_data(bridge_data)
                    except PluginRpcError as exc:
                        if exc.code in {"node_disconnected", "node_not_dispatched"}:
                            self.node_online = False
                if persisted_kv or persisted_ledger or bridge_forwarded:
                    artifacts_bp: dict[str, Any] = {k: getattr(self, k) for k in _BRIDGE_FLAG_KEYS}
                    artifacts_bp.update(
                        {
                            "connected": self.snapshot.connected,
                            "topic": clean_topic,
                            "persisted_kv": persisted_kv,
                            "persisted_ledger": persisted_ledger,
                            "bridge_forwarded": bridge_forwarded,
                            "pending_build_ideas": list(
                                self.brain._progression.pending_build_ideas
                            ),
                        }
                    )
                    return self._goal_result(
                        ok=True,
                        summary=f"已记下MC建造灵感：{clean_topic}",
                        artifacts=artifacts_bp,
                    )

        was_node_online = self.node_online
        try:
            if verb in _ADMIN_ONLY_VERBS:
                data = await self._call_bridge(f"mc.{verb}", {})
            elif verb == "connect":
                data = await self._call_bridge("mc.dispatch_goal", {"action_type": "connect"})
            else:
                params = {
                    key: clean_ticket[key]
                    for key in _MC_ALLOWED_DISPATCH_FIELDS
                    if clean_ticket.get(key) is not None
                }
                if verb == "guard" and not params.get("target_player"):
                    params.pop("target_player", None)
                if verb == "smelt":
                    if not params.get("fuel_name"):
                        params.pop("fuel_name", None)
                    if not params.get("item_name"):
                        params.pop("item_name", None)
                if verb in ("hunt", "attack") and not params.get("target_mob"):
                    params.pop("target_mob", None)
                if verb == "farm" and not params.get("crop"):
                    params.pop("crop", None)
                if verb == "interact":
                    if not params.get("item_name"):
                        params.pop("item_name", None)
                    if not params.get("station_type"):
                        params.pop("station_type", None)
                if verb == "chest" and not params.get("item_name"):
                    params.pop("item_name", None)
                if verb == "goto" and not params.get("xz_only"):
                    params.pop("xz_only", None)
                for axis in ("x", "y", "z"):
                    val = params.pop(axis, None)
                    if type(val) in (int, float) and math.isfinite(val):
                        params[axis] = float(val)
                data = await self._call_bridge("mc.dispatch_goal", params)
        except PluginRpcError as exc:
            code = exc.code
            if code in {"node_disconnected", "node_not_dispatched"}:
                self.node_online = False
                if code == "node_not_dispatched" or not was_node_online:
                    return self._goal_result(
                        ok=False,
                        reason=code,
                        artifacts={"not_dispatched": True},
                    )
            return self._goal_result(ok=False, reason=code)

        if not isinstance(data, dict):
            return self._goal_result(ok=False, reason="mc_invalid_receipt")

        if "ok" in data:
            ok = data["ok"] is True and data.get("accepted", True) is True
        elif verb == "status":
            ok = data.get("bridge_ready") is True
        else:
            ok = data.get("accepted") is True

        if verb == "connect" and ok:
            self.session_intent = _sanitize_text(validated.intent, max_tokens=40)[:80]
            self.brain.note_session_connected()
        elif verb == "chat" and ok and isinstance(validated, ChatArgs):
            self.brain.record_direct_chat(validated.message)
        elif verb == "disconnect":
            await self.brain.flush_session_recap(reason=recap_reason)
            self.session_intent = ""
            self.brain.on_disconnect()

        if any(k in data for k in _STATUS_SYNC_KEYS):
            await self._apply_status_data(data, clear_wake_intent=(verb != "connect"))
        elif verb in ("connect", "disconnect") and self.client.connected:
            await self._push_client_status()

        if verb in ("pause", "resume"):
            self.brain.on_state_change()

        artifacts: dict[str, Any] = {k: getattr(self, k) for k in _BRIDGE_FLAG_KEYS}
        artifacts["connected"] = self.snapshot.connected
        if "accepted" in data:
            artifacts["accepted"] = data["accepted"] is True
        if "phase" in data:
            artifacts["phase"] = _sanitize_text(str(data["phase"]), max_tokens=12)
        if clean_block := _normalize_item_id(data.get("block")):
            artifacts["block"] = clean_block
        if clean_item := _normalize_item_id(data.get("item_name")):
            artifacts["item_name"] = clean_item
        if clean_out := _normalize_item_id(data.get("output_item")):
            artifacts["output_item"] = clean_out
        if clean_fuel := _normalize_item_id(data.get("used_fuel")):
            artifacts["used_fuel"] = clean_fuel
        if clean_req_tool := _normalize_item_id(data.get("required_tool")):
            artifacts["required_tool"] = clean_req_tool
        if clean_best_tool := _normalize_item_id(data.get("best_tool")):
            artifacts["best_tool"] = clean_best_tool
        if clean_mob := _normalize_item_id(data.get("target_mob")):
            artifacts["target_mob"] = clean_mob
        if clean_threat_mob := _normalize_item_id(data.get("threat_mob")):
            artifacts["threat_mob"] = clean_threat_mob
        if clean_blocker := _normalize_item_id(data.get("blocker_item")):
            artifacts["blocker_item"] = clean_blocker
        if clean_station := _normalize_item_id(data.get("station_type")):
            artifacts["station_type"] = clean_station
        if data.get("mode") in (
            "deposit",
            "withdraw",
            "inspect",
            "auto",
            "enter",
            "exit",
            "smelt",
            "collect",
            "status",
            "vein",
            "staircase",
            "branch",
            "harvest",
            "plant",
            "till",
            "fill_water",
            "place_water",
            "pickup_water",
            "light_portal",
            "enter_portal",
            "throw_eye",
            "reclaim_bed",
            "reclaim_station",
        ):
            artifacts["mode"] = data["mode"]
        for int_key in (
            "crafted_count",
            "acquired_count",
            "owned_count",
            "smelted_count",
            "remaining_in_furnace",
            "collected_count",
            "uncollected_count",
            "requested_count",
            "hunted_count",
            "attacked_count",
            "killed_count",
            "harvested_count",
            "planted_count",
            "moved_count",
            "moved_blocks",
            "segments_completed",
            "given_count",
            "tossed_count",
            "free_slots",
            "wood_shortfall_planks",
            "wood_shortfall_logs",
            "blacklisted_skipped",
        ):
            raw_int = data.get(int_key)
            if isinstance(raw_int, int) and not isinstance(raw_int, bool) and raw_int >= 0:
                artifacts[int_key] = raw_int
        for float_key in ("remaining_distance", "bearing_deg"):
            raw_flt = data.get(float_key)
            if (
                isinstance(raw_flt, (int, float))
                and not isinstance(raw_flt, bool)
                and math.isfinite(float(raw_flt))
            ):
                artifacts[float_key] = round(float(raw_flt), 2)
        raw_heading = data.get("heading")
        if isinstance(raw_heading, str) and raw_heading.strip():
            clean_heading = _sanitize_text(raw_heading.strip(), max_tokens=6)[:12]
            if clean_heading:
                artifacts["heading"] = clean_heading
        elif (
            isinstance(raw_heading, (int, float))
            and not isinstance(raw_heading, bool)
            and math.isfinite(float(raw_heading))
        ):
            artifacts["heading"] = round(float(raw_heading), 2)
        for bool_key in (
            "partial",
            "used_table",
            "used_furnace",
            "used_cave_breadcrumb",
            "slept",
            "placed_bed",
            "placed_chest",
            "sheltered",
            "in_shelter",
            "shallow",
            "already_evading",
            "already_owned",
            "threats_nearby",
            "interrupted",
        ):
            if isinstance(data.get(bool_key), bool):
                artifacts[bool_key] = data[bool_key]
        if isinstance(data.get("steps_completed"), (list, tuple)):
            artifacts["steps_completed"] = [
                _sanitize_text(str(step), max_tokens=10)[:36]
                for step in data["steps_completed"][:8]
                if str(step or "").strip()
            ]
        for pos_key in (
            "pos",
            "bed_pos",
            "chest_pos",
            "furnace_pos",
            "station_pos",
            "placed_pos",
            "shelter_pos",
        ):
            norm_p = _normalize_pos(data.get(pos_key))
            if isinstance(norm_p, tuple):
                artifacts[pos_key] = [int(round(v)) for v in norm_p]
        raw_fled = data.get("fled_to")
        if isinstance(raw_fled, dict) and "x" in raw_fled and "z" in raw_fled:
            raw_fled = (
                [raw_fled["x"], raw_fled["y"], raw_fled["z"]]
                if "y" in raw_fled
                else [raw_fled["x"], raw_fled["z"]]
            )
        if (
            isinstance(raw_fled, (list, tuple))
            and len(raw_fled) in (2, 3)
            and all(
                isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))
                for v in raw_fled
            )
        ):
            artifacts["fled_to"] = [int(round(float(v))) for v in raw_fled]
        if isinstance(data.get("signs"), (list, tuple)):
            artifacts["signs"] = [
                _sanitize_text(str(s), max_tokens=20)[:80]
                for s in data["signs"][:8]
                if str(s or "").strip()
            ]
        if isinstance(data.get("rare_blocks"), (list, tuple)):
            clean_rare: list[dict[str, Any]] = []
            for rb in data["rare_blocks"][:8]:
                if not isinstance(rb, dict):
                    continue
                blk = _normalize_item_id(rb.get("block"))
                rpos = _normalize_pos(rb.get("pos"))
                if blk and isinstance(rpos, tuple):
                    clean_rare.append({"block": blk, "pos": [int(round(v)) for v in rpos]})
            if clean_rare:
                artifacts["rare_blocks"] = clean_rare
        if isinstance(data.get("chest_summary"), (list, tuple)):
            artifacts["chest_summary"] = _sanitize_inventory_summary(
                data.get("chest_summary"), connected=True
            )
        if isinstance(data.get("tossed_items"), (list, tuple)):
            artifacts["tossed_items"] = _sanitize_inventory_summary(
                data.get("tossed_items"), connected=True
            )
        if isinstance(data.get("equipped_items"), (list, tuple)):
            artifacts["equipped_items"] = [
                cid for raw_it in data["equipped_items"][:16] if (cid := _normalize_item_id(raw_it))
            ]
        if "missing_materials" in data:
            artifacts["missing_materials"] = _sanitize_missing_materials(
                data.get("missing_materials")
            )
        if data.get("combat_mode") in ("evade", "guard"):
            artifacts["combat_mode"] = data["combat_mode"]
        if isinstance(data.get("guard_target"), str):
            gt = data["guard_target"].strip()
            artifacts["guard_target"] = gt if _PLAYER_ID_RE.fullmatch(gt) else ""

        return self._goal_result(
            ok=ok,
            summary=data.get("summary") or self.format_sensor_summary(),
            artifacts=artifacts,
            reason=data.get("reason") or (None if ok else "mc_invalid_receipt"),
        )

    async def _handle_action(self, verb: str, params: dict[str, Any]) -> dict[str, Any]:
        raw_args = params.get("arguments")
        args = dict(raw_args) if isinstance(raw_args, dict) else {}
        evidence = params.get("evidence")
        if (
            verb == "build_plan"
            and not args.get("topic")
            and isinstance(evidence, dict)
            and isinstance(evidence.get("payload"), dict)
        ):
            args["topic"] = _sanitize_text(str(evidence["payload"].get("title", "")), max_tokens=20)

        exit_reason = str(params.get("exit_reason") or "").strip()
        if (
            verb == "disconnect"
            and self.snapshot.connected
            and exit_reason in {"sleeping", "day_rest"}
            and self.snapshot.nearby_players
        ):
            goodbye_msg = (
                "时间不早啦，猫猫困了先下线睡觉去咯，晚安喵~"
                if exit_reason == "sleeping"
                else "猫猫有点累了，先下线小憩一会儿，待会儿见喵~"
            )
            try:
                chat_res = await self._call_bridge(
                    "mc.dispatch_goal",
                    {"action_type": "chat", "message": goodbye_msg},
                )
                if isinstance(chat_res, dict) and chat_res.get("ok"):
                    self.brain.record_direct_chat(goodbye_msg)
            except PluginRpcError:
                pass

        recap_reason = exit_reason if (verb == "disconnect" and exit_reason) else "disconnect"
        goal_ticket: dict[str, Any] = {"action_type": verb, **args}
        if verb == "disconnect":
            goal_ticket["recap_reason"] = recap_reason
            if exit_reason:
                goal_ticket["exit_reason"] = exit_reason
        res = await self.dispatch_goal(goal_ticket)
        reason = res.get("reason")
        artifacts = res.get("artifacts") if isinstance(res.get("artifacts"), dict) else {}
        if res.get("ok"):
            status = "done"
            out_reason = "plan_registered" if verb == "build_plan" else "mc_acknowledged"
        elif artifacts.get("not_dispatched") or reason == "node_not_dispatched":
            status = "not_dispatched"
            out_reason = str(reason or "node_not_dispatched")
        elif reason in _UNCERTAIN_REASONS:
            status = "uncertain"
            out_reason = str(reason)
        else:
            status = "gated_skip"
            out_reason = str(reason or "mc_rejected")
        return {
            "status": status,
            "reason": out_reason,
            "details": {"result": res},
        }

    async def _rpc_goal(self, params: dict[str, Any]) -> dict[str, Any]:
        return await self.dispatch_goal(params)


def build_minecraft_plugin_from_env(**overrides: Any) -> MinecraftPlugin:
    """Create a MinecraftPlugin instance from environment variables."""
    ws_url, token = resolve_plugin_connection_env(
        "HAKIMI_PLUGIN_MINECRAFT_TOKEN", overrides=overrides
    )
    kwargs: dict[str, Any] = {
        "ws_url": ws_url,
        "token": token,
        "mc_bridge_url": os.getenv("MC_BRIDGE_URL") or "",
        "mc_bridge_token": os.getenv("MC_BRIDGE_TOKEN") or "",
        "enable_brain": parse_bool_env("MC_BRAIN_ENABLED", default=True),
    }
    kwargs.update(overrides)
    return MinecraftPlugin(**kwargs)


async def main() -> None:
    """Async CLI entrypoint for the Minecraft remote plugin container."""
    await run_plugin_main(build_minecraft_plugin_from_env)


if __name__ == "__main__":
    asyncio.run(main())
