"""Configuration, constants, time helpers, and plan snapshots for LifeEngine."""

from __future__ import annotations

import logging
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta
from datetime import time as day_time
from functools import lru_cache
from typing import Any, Literal, Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .config import Settings
from .gemini import WireLifePlan
from .life_agenda import GROUP_SCRUBBED_INTENT_NOTE as GROUP_SCRUBBED_INTENT_NOTE
from .life_config_compat import LegacyScheduleAccess, migrate_flat
from .modules.actions import ActionCatalog, Mode
from .proactive_policy import hours_bounds, within_hours
from .world_state import MilestoneEvent

log = logging.getLogger("hakimi")

DESKTOP_CONTEXT_HINT = "BOISER 近期刚在电脑端忙正事，默契关心一句注意休息喝水，绝不问怎么没回消息"
NEAR_HORIZON_SECONDS = 3 * 3600
ACTIVE_SESSION_REVIEW_SECONDS = 90 * 60
ACTIVE_SESSION_EVENT_COOLDOWN_SECONDS = 45 * 60
SESSION_EXIT_COOLDOWN_SECONDS = 120.0

_FACADE_MODULE = f"{__package__}.life_engine" if __package__ else "hakimi.life_engine"


def _bounded_plan_argument(schema: dict[str, Any]) -> bool:
    """Only catalog choices and scalar controls can leave a private planning turn."""
    if (
        "enum" in schema
        or "const" in schema
        or schema.get("type") in ("boolean", "integer", "number", "null")
    ):
        return True
    for union_key in ("anyOf", "oneOf"):
        variants = schema.get(union_key)
        if isinstance(variants, list) and variants:
            return all(isinstance(v, dict) and _bounded_plan_argument(v) for v in variants)
    return False


def _has_free_text_arguments(args: BaseModel) -> bool:
    """Check validated values, including the defaults materialized in stored tickets."""
    if not args.model_fields_set:
        return False
    model_fields = type(args).model_fields
    properties = type(args).model_json_schema().get("properties", {})
    for name, value in args.model_dump(mode="json", exclude_unset=True).items():
        field = properties.get(name, {})
        if _bounded_plan_argument(field):
            continue
        if "default" in field:
            if value != field["default"]:
                return True
            continue
        field_info = model_fields.get(name)
        if field_info is not None and field_info.default_factory is not None:
            if value != field_info.get_default(call_default_factory=True):
                return True
            continue
        return True
    return False


def _facade_attr(name: str, default: Any) -> Any:
    """Resolve a module-level attribute through `hakimi.life_engine` to honor monkeypatches."""
    mod = sys.modules.get(_FACADE_MODULE)
    if mod is not None:
        return getattr(mod, name, default)
    return default


def _parse_local_due(raw: str, local_now: datetime, zone: ZoneInfo) -> float:
    val = str(raw or "").strip()
    if not val:
        return local_now.timestamp()
    if len(val) >= 11:
        try:
            return datetime.strptime(val[:16], "%Y-%m-%d %H:%M").replace(tzinfo=zone).timestamp()
        except ValueError:
            pass
    if ":" in val:
        try:
            clock_t = day_time.fromisoformat(val[:5])
            candidate = datetime.combine(local_now.date(), clock_t, zone)
            if candidate <= local_now:
                candidate += timedelta(days=1)
            return candidate.timestamp()
        except ValueError:
            pass
    return local_now.timestamp()


def _normalize_action_modes(raw_modes: dict[str, Mode], catalog: ActionCatalog) -> dict[str, Mode]:
    normalized: dict[str, Mode] = {}
    for name, mode in raw_modes.items():
        canon = catalog.canonical_name(name) or name
        if canon != name:
            normalized[canon] = mode
    for name, mode in raw_modes.items():
        canon = catalog.canonical_name(name) or name
        if canon == name:
            normalized[canon] = mode
    return normalized


class LifeEngineConfig(LegacyScheduleAccess, BaseModel):
    """Persistent configuration for LifeBlockPlanner and GatekeeperWorker."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    action_modes: dict[str, Mode] = Field(default_factory=dict)
    enabled: bool = True
    quiet_hours: str = "23:30-08:30"
    active_hours: str = Field(default="09:00-01:00", exclude=True)
    morning_thinking_level: Literal["medium", "high"] = Field(default="medium", exclude=True)
    planner_min_minutes: int = Field(default=90, ge=30, le=720)
    planner_max_minutes: int = Field(default=120, ge=60, le=720)
    active_session_review_minutes: int = Field(default=90, ge=30, le=720)
    sleep_min_minutes: int = Field(default=360, ge=120, le=960)
    sleep_max_minutes: int = Field(default=480, ge=180, le=960)
    max_proactive_per_day: int = Field(default=6, ge=0, le=30)
    max_owner_proactive_per_day: int | None = Field(default=None, ge=0, le=30)
    max_group_proactive_per_day: int | None = Field(default=None, ge=0, le=30)
    resonance_enabled: bool = True

    module_settings: dict[str, dict[str, Any]] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _read_legacy_flat_settings(cls, value):
        return migrate_flat(value)

    @field_validator("active_hours", "quiet_hours")
    @classmethod
    def _validate_hours(cls, value: str) -> str:
        hours_bounds(value)
        return value

    @model_validator(mode="after")
    def _validate_ranges(self) -> Self:
        if self.planner_max_minutes < self.planner_min_minutes:
            raise ValueError("planner_max_minutes must be >= planner_min_minutes")
        if self.sleep_max_minutes < self.sleep_min_minutes:
            raise ValueError("sleep_max_minutes must be >= sleep_min_minutes")
        return self

    @classmethod
    def from_settings(cls, settings: Settings, registry) -> Self:
        return cls(
            quiet_hours=settings.quiet_hours,
            module_settings={
                module.module_id: module.schedule_options.from_settings(settings).model_dump()
                for module in registry.all()
                if module.schedule_options.model_fields
            },
            action_modes={
                spec.name: spec.default_mode
                for spec in registry.catalog.actions.values()
                if spec.default_mode != "active"
            },
        )

    def quiet(self, local: datetime) -> bool:
        return within_hours(local.hour * 60 + local.minute, hours_bounds(self.quiet_hours))


@lru_cache(maxsize=16)
def _zone(tz_name: str) -> ZoneInfo:
    try:
        return ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        return ZoneInfo("UTC")


def _day_bounds(stamp: float, tz_name: str) -> tuple[float, float]:
    zone = _facade_attr("_zone", _zone)(tz_name)
    local = datetime.fromtimestamp(stamp, zone)
    start = datetime.combine(local.date(), datetime.min.time(), zone)
    end = datetime.combine(local.date() + timedelta(days=1), datetime.min.time(), zone)
    return start.timestamp(), end.timestamp()


@dataclass
class _PlanPreflight:
    state: dict[str, Any]
    day: str
    morning: bool
    local_dt: datetime
    calendar: Any
    checkpoint: Any


@dataclass
class _PlanSnapshot:
    day: str
    local_dt: datetime
    zone: ZoneInfo
    calendar: Any
    agenda_day_iso: str
    agenda_rows: list[dict[str, Any]]
    near_horizon: dict[str, Any]
    events: list[MilestoneEvent]
    known_modules: set[str]
    planning_context: dict[str, Any]
    module_fingerprints: dict[str, str]
    ledger_due_digest: str
    next_ledger_due: float | None
    tainted_by_owner_memory: bool
    budget: dict[str, Any]
    preferences: dict[str, Any]
    offered: set[str]
    active_session: Any
    planner_payload: dict[str, Any]
    signature: str


@dataclass(frozen=True)
class _AcquiredPlan:
    run_id: str
    scheduled_at: float
    morning: bool
    calendar: Any
    agenda_rows: list[dict[str, Any]]
    plan: WireLifePlan
    plan_source: str
    reasons: dict[str, int]
