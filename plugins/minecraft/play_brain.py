"""Real-time Layer 2 Minecraft play brain with mandatory kernel security audit."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import re
import time
from collections import deque
from collections.abc import Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from hakimi_plugin_sdk import PluginRpcError
from hakimi_plugin_sdk.mc_common import build_plan_dedupe_key

from .play_brain_actions import _PlayBrainActionsMixin
from .play_brain_cruise import _PlayBrainCruiseMixin
from .play_brain_models import (
    _ACTION_LOG_LIMIT,
    _CAMP_MEMORY_STATE_KEY,
    _CAMP_STATION_PROTECT_RADIUS,
    _COLLAPSE_WS_RE,
    _DEATH_DESPAWN_SECONDS,
    _HANDLED_MILESTONE_EVENTS,
    _HOME_BED_OVERWRITE_RADIUS,
    _MAX_CHEST_RECORDS,
    _MAX_PENDING_BUILD_IDEAS,
    _MAX_WAYPOINTS,
    _MILESTONE_WORTHY_STAGES,
    _PINNED_WAYPOINTS,
    _PLAYER_NAME_RE,
    _PROGRESSION_STAGE_LABELS,
    _PROGRESSION_STAGE_ORDER,
    _PROGRESSION_STATE_KEY,
    _RARE_DIAMOND_PICK_BLOCKS,
    _RARE_IRON_PICK_BLOCKS,
    _ROUTINE_RECAP_ACTIONS,
    _WAYPOINT_NAME_RE,
    _WAYPOINTS_STATE_KEY,
    MC_PLAY_ALLOWED_ACTIONS,
    MC_PLAY_RESPONSE_SCHEMA,
    MC_PLAY_TASK_INSTRUCTION,
    CampMemory,
    FailureTracker,
    McBrainConfig,
    McBrainDecision,
    NavigationState,
    ParsedNearbyEntity,
    ProgressionState,
    RecapBuffer,
    ShelterState,
    _clean_text,
    _is_near_duplicate_say,
    _parse_nearby_entity,
    _sanitize_text,
    _scrub_patterns,
    _strip_json_fences,
    normalize_dimension,
    normalize_item_alias,
)

if TYPE_CHECKING:
    from .plugin_main import MinecraftPlugin

__all__ = [
    "MC_PLAY_ALLOWED_ACTIONS",
    "MC_PLAY_RESPONSE_SCHEMA",
    "MC_PLAY_TASK_INSTRUCTION",
    "CampMemory",
    "FailureTracker",
    "McBrainConfig",
    "McBrainDecision",
    "McPlayBrain",
    "NavigationState",
    "ParsedNearbyEntity",
    "ProgressionState",
    "RecapBuffer",
    "ShelterState",
    "_parse_nearby_entity",
    "_sanitize_text",
    "normalize_dimension",
]

log = logging.getLogger("hakimi_plugin_minecraft")
_SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
_GEAR_SUMMARY_PRIORITY: tuple[str, ...] = (
    "netherite_pickaxe",
    "diamond_pickaxe",
    "iron_pickaxe",
    "stone_pickaxe",
    "wooden_pickaxe",
    "diamond_sword",
    "iron_sword",
    "shield",
    "diamond_chestplate",
    "iron_chestplate",
    "golden_helmet",
    "golden_boots",
    "water_bucket",
    "flint_and_steel",
    "ender_eye",
    "blaze_rod",
    "obsidian",
)
_INTERACT_MILESTONE_LABELS: dict[str, str] = {
    "light_portal": "点燃下界传送门",
    "enter_portal": "穿越传送门",
    "throw_eye": "投掷末影之眼",
    "fill_water": "打满水桶",
    "place_water": "放置水源",
    "pickup_water": "收回水源",
    "reclaim_bed": "收回床铺",
    "reclaim_station": "收回工作站",
}
_CAMP_LANDMARK_ORDER: tuple[str, ...] = (
    "home",
    "camp_bed",
    "chest",
    "furnace",
    "workbench",
    "farm",
    "cave_entry",
)
_DIM_SCOPED_WAYPOINTS = frozenset({"home", "camp_bed", "furnace", "workbench", "farm"})
_STALE_PRE_DEATH_EVENTS = frozenset(
    {"mc_health_alert", "mc_creeper_alert", "mc_combat_retreat", "mc_low_food"}
)


def _stage_rank(stage: str) -> int:
    return _PROGRESSION_STAGE_ORDER.get(str(stage or "").strip(), -1)


class McPlayBrain(_PlayBrainCruiseMixin, _PlayBrainActionsMixin):
    """Real-time asynchronous play loop for `MinecraftPlugin` (`mc.play` scene)."""

    def __init__(
        self,
        plugin: MinecraftPlugin,
        config: McBrainConfig | None = None,
    ) -> None:
        self.plugin = plugin
        self.config = config or McBrainConfig()

        self.screen_blocked_count: int = 0
        self.cruise_skipped_count: int = 0
        self.layer1_routed_count: int = 0
        self.recent_turns: list[dict[str, Any]] = []
        self.action_log: deque[dict[str, Any]] = deque(maxlen=_ACTION_LOG_LIMIT)

        self._nav = NavigationState()
        self._failures = FailureTracker()
        self._shelter = ShelterState()
        self._camp = CampMemory()
        self._progression = ProgressionState()
        self._recap = RecapBuffer()
        self._pending_progression_milestones: list[dict[str, Any]] = []
        self._pending_ledger_consumes: list[str] = []

        self._active_plan: str = ""
        self._cycle_busy: bool = False
        self._chain_next_step: bool = False
        self._recovery_retry_pending: bool = False
        self._first_cruise_pending: bool = True
        self._last_turn_snapshot: dict[str, Any] | None = None
        self._last_reason: str = ""
        self._call_times: deque[float] = deque()
        self._urgent_call_times: deque[float] = deque()

        self._task: asyncio.Task[None] | None = None
        self._waypoint_save_tasks: set[asyncio.Task[None]] = set()
        self._wake_event = asyncio.Event()
        self._wake_seq: int = 0
        self._stop_requested: bool = False
        self._decision_lock = asyncio.Lock()

        self._prev_ready: bool = False
        self._prev_connected: bool = False

        self._pending_chats: list[tuple[str, str]] = []
        self._pending_events: list[dict[str, Any]] = []
        self._chat_first_at: float | None = None
        self._chat_ready_at: float | None = None

        self._last_chat_handled_at: float = -1e9
        self._last_event_handled_at: float = -1e9
        self._last_decision_at: float = 0.0
        self._unavailable_backoff_until: float = 0.0
        self._last_creeper_alert_chat_at: float = -1e9
        self._last_low_food_chat_at: float = -1e9
        self._last_combat_retreat_chat_at: float = -1e9
        self._last_evade_flee_at: float = -1e9
        self._last_drop_junk_at: float = -1e9
        self._drop_junk_cooldown_until: float = -1e9
        self._no_junk_cooldown_until: float = -1e9
        self._player_spotted_at: dict[str, float] = {}
        self._player_last_chat_at: dict[str, float] = {}
        self._recent_says: deque[tuple[float, str]] = deque(maxlen=12)
        self._consecutive_cruise_skips: int = 0

        self._last_mono: float = time.monotonic()
        self._last_clk: float = float(plugin.clock())
        self._virtual_now: float = 0.0

    # --- Backward-compatible property aliases backed by structured state dataclasses ---
    @property
    def _waypoints(self) -> dict[str, dict[str, Any]]:
        return self._camp.waypoints

    @_waypoints.setter
    def _waypoints(self, value: dict[str, dict[str, Any]]) -> None:
        self._camp.waypoints = value

    @property
    def _chest_contents(self) -> dict[str, list[str]]:
        return self._camp.chest_contents

    @property
    def _goto_relay(self) -> dict[str, Any] | None:
        return self._nav.goto_relay

    @_goto_relay.setter
    def _goto_relay(self, value: dict[str, Any] | None) -> None:
        self._nav.goto_relay = value

    @property
    def _last_surface_pos(self) -> tuple[float, float, float] | None:
        return self._nav.last_surface_pos

    @_last_surface_pos.setter
    def _last_surface_pos(self, value: tuple[float, float, float] | None) -> None:
        self._nav.last_surface_pos = value

    @property
    def _last_surface_dim(self) -> str:
        return self._nav.last_surface_dim

    @_last_surface_dim.setter
    def _last_surface_dim(self, value: str) -> None:
        self._nav.last_surface_dim = value

    @property
    def _underground_active(self) -> bool:
        return self._nav.underground_active

    @_underground_active.setter
    def _underground_active(self, value: bool) -> None:
        self._nav.underground_active = value

    @property
    def _active_cave_entry(self) -> list[int] | None:
        return self._nav.active_cave_entry

    @_active_cave_entry.setter
    def _active_cave_entry(self, value: list[int] | None) -> None:
        self._nav.active_cave_entry = value

    @property
    def _active_cave_dim(self) -> str:
        return self._nav.active_cave_dim

    @_active_cave_dim.setter
    def _active_cave_dim(self, value: str) -> None:
        self._nav.active_cave_dim = value

    @property
    def _consecutive_failures(self) -> int:
        return self._failures.consecutive_failures

    @_consecutive_failures.setter
    def _consecutive_failures(self, value: int) -> None:
        self._failures.consecutive_failures = value

    @property
    def _last_failure_key(self) -> str:
        return self._failures.last_failure_key

    @_last_failure_key.setter
    def _last_failure_key(self, value: str) -> None:
        self._failures.last_failure_key = value

    @property
    def _same_failure_streak(self) -> int:
        return self._failures.same_failure_streak

    @_same_failure_streak.setter
    def _same_failure_streak(self, value: int) -> None:
        self._failures.same_failure_streak = value

    @property
    def _recent_failure_counts(self) -> dict[str, tuple[int, float]]:
        return self._failures.recent_failure_counts

    @_recent_failure_counts.setter
    def _recent_failure_counts(self, value: dict[str, tuple[int, float]]) -> None:
        self._failures.recent_failure_counts = value

    @property
    def _evade_backoff_active(self) -> bool:
        return self._shelter.evade_backoff_active

    @_evade_backoff_active.setter
    def _evade_backoff_active(self, value: bool) -> None:
        self._shelter.evade_backoff_active = value

    @property
    def _evade_noop_streak(self) -> int:
        return self._shelter.evade_noop_streak

    @_evade_noop_streak.setter
    def _evade_noop_streak(self, value: int) -> None:
        self._shelter.evade_noop_streak = value

    @property
    def _threat_interrupt_pending(self) -> bool:
        return self._shelter.threat_interrupt_pending

    @_threat_interrupt_pending.setter
    def _threat_interrupt_pending(self, value: bool) -> None:
        self._shelter.threat_interrupt_pending = value

    @property
    def _last_threat_mob(self) -> str:
        return self._shelter.last_threat_mob

    @_last_threat_mob.setter
    def _last_threat_mob(self, value: str) -> None:
        self._shelter.last_threat_mob = value

    @property
    def _post_death_recovery_pending(self) -> bool:
        return self._shelter.post_death_recovery_pending

    @_post_death_recovery_pending.setter
    def _post_death_recovery_pending(self, value: bool) -> None:
        self._shelter.post_death_recovery_pending = value

    @property
    def _recent_death_times(self) -> deque[float]:
        return self._shelter.recent_death_times

    @property
    def _last_death_chat_at(self) -> float:
        return self._shelter.last_death_chat_at

    @_last_death_chat_at.setter
    def _last_death_chat_at(self, value: float) -> None:
        self._shelter.last_death_chat_at = value

    @property
    def _last_death_escalate_at(self) -> float:
        return self._shelter.last_death_escalate_at

    @_last_death_escalate_at.setter
    def _last_death_escalate_at(self, value: float) -> None:
        self._shelter.last_death_escalate_at = value

    @property
    def _session_started_at(self) -> float | None:
        return self._recap.session_started_at

    @_session_started_at.setter
    def _session_started_at(self, value: float | None) -> None:
        self._recap.session_started_at = value

    @property
    def _session_players(self) -> list[str]:
        return self._recap.session_players

    @_session_players.setter
    def _session_players(self, value: list[str]) -> None:
        self._recap.session_players = value

    @property
    def _session_chat_highlights(self) -> list[str]:
        return self._recap.session_chat_highlights

    @_session_chat_highlights.setter
    def _session_chat_highlights(self, value: list[str]) -> None:
        self._recap.session_chat_highlights = value

    @property
    def _session_milestones(self) -> list[str]:
        return self._recap.session_milestones

    @_session_milestones.setter
    def _session_milestones(self, value: list[str]) -> None:
        self._recap.session_milestones = value

    @property
    def _session_recap_flushed(self) -> bool:
        return self._recap.session_recap_flushed

    @_session_recap_flushed.setter
    def _session_recap_flushed(self, value: bool) -> None:
        self._recap.session_recap_flushed = value

    def reset_on_death(self) -> None:
        """Clear stale active plans, evade backoff, failure streaks, relays, and stale alerts."""
        self._nav.reset_on_death()
        self._failures.reset_on_death()
        self._shelter.reset_on_death()
        self._camp.recent_temp_station = ""
        self._active_plan = ""
        self._chain_next_step = False
        self._recovery_retry_pending = False
        self._pending_events = [
            ev for ev in self._pending_events if ev.get("event_type") not in _STALE_PRE_DEATH_EVENTS
        ]

    def _now(self) -> float:
        if self.config.pure_virtual_clock:
            return float(self.plugin.clock())
        cur_mono = time.monotonic()
        cur_clk = float(self.plugin.clock())
        dm = max(0.0, cur_mono - self._last_mono)
        dc = max(0.0, cur_clk - self._last_clk)
        self._last_mono = cur_mono
        self._last_clk = cur_clk
        self._virtual_now += max(dm, dc)
        return self._virtual_now

    def _wake(self) -> None:
        self._wake_seq += 1
        self._wake_event.set()

    def _prune_calls(self, now: float) -> None:
        cutoff = now - 600.0
        while self._call_times and self._call_times[0] <= cutoff:
            self._call_times.popleft()
        while self._urgent_call_times and self._urgent_call_times[0] <= cutoff:
            self._urgent_call_times.popleft()

    def is_ready(self) -> bool:
        """Return True when brain execution is permitted and the MC bot is alive & connected."""
        p = self.plugin
        snap = p.snapshot
        if not (
            p.enable_brain and p.enabled and not p.paused and snap.connected and p.bridge_ready
        ):
            return False
        if snap.health is not None and snap.health <= 0:
            return False
        return str(snap.activity or "").strip() != "等待复活"

    def current_progression_stage(self, snap: Any | None = None) -> str:
        """Return live progression stage when online, or persisted cached stage when offline."""
        target = self.plugin.snapshot if snap is None else snap
        if bool(getattr(target, "connected", False)):
            return self._compute_progression_stage(target)
        if self._progression.progression_stage in _PROGRESSION_STAGE_ORDER:
            return self._progression.progression_stage
        if self._progression.highest_stage in _PROGRESSION_STAGE_ORDER:
            return self._progression.highest_stage
        return self._compute_progression_stage(target)

    def _build_gear_summary(self, snap: Any) -> str:
        """Build a concise, canonical-ID-only gear summary from equipment and inventory."""
        seen: list[str] = []
        raw_eq = getattr(snap, "equipment", None)
        if isinstance(raw_eq, dict):
            for slot in ("main_hand", "off_hand", "chest", "head", "legs", "feet"):
                raw_item = raw_eq.get(slot)
                if isinstance(raw_item, str) and raw_item.strip():
                    item_id = normalize_item_alias(raw_item)
                    if item_id and item_id not in seen:
                        seen.append(item_id)
        owned = self._owned_item_ids(snap)
        for notable in _GEAR_SUMMARY_PRIORITY:
            if len(seen) >= 5:
                break
            if notable in owned and notable not in seen:
                seen.append(notable)
        if not seen:
            return ""
        return _sanitize_text(",".join(seen[:5]), max_tokens=20)[:80]

    def _enqueue_ledger_consume(self, dedupe_key: str) -> None:
        key = str(dedupe_key or "").strip()
        if not key or key in self._pending_ledger_consumes:
            return
        self._pending_ledger_consumes.append(key)
        if len(self._pending_ledger_consumes) > 16:
            self._pending_ledger_consumes = self._pending_ledger_consumes[-16:]

    async def _consume_ledger_key(self, dedupe_key: str) -> bool:
        ledger_consume = getattr(self.plugin.client, "ledger_consume", None)
        if not callable(ledger_consume) or not getattr(self.plugin.client, "connected", False):
            return False
        try:
            return bool(await ledger_consume(dedupe_key))
        except Exception as exc:
            log.warning("event=mc_ledger_consume_failed key=%s err=%s", dedupe_key, exc)
            return False

    async def flush_pending_ledger_consumes(self) -> int:
        """Best-effort consume evicted/cleared build-plan ledger rows when bus is online."""
        if not self._pending_ledger_consumes:
            return 0
        ledger_consume = getattr(self.plugin.client, "ledger_consume", None)
        if not callable(ledger_consume) or not getattr(self.plugin.client, "connected", False):
            return 0
        pending = list(self._pending_ledger_consumes)
        self._pending_ledger_consumes.clear()
        consumed = 0
        failed: list[str] = []
        for key in pending:
            if not getattr(self.plugin.client, "connected", False):
                failed.append(key)
                continue
            try:
                await ledger_consume(key)
                consumed += 1
            except Exception as exc:
                log.warning("event=mc_ledger_consume_failed key=%s err=%s", key, exc)
                failed.append(key)
        if failed:
            existing = set(self._pending_ledger_consumes)
            requeued = [k for k in failed if k not in existing]
            self._pending_ledger_consumes = (requeued + self._pending_ledger_consumes)[-16:]
        return consumed

    def record_build_idea(self, topic: str) -> str:
        """Record a deduplicated building inspiration in the bounded ring (max 5)."""
        clean = _sanitize_text(str(topic or ""), max_tokens=25)[:80].strip()
        if not clean:
            return ""
        ring = [item for item in self._progression.pending_build_ideas if item != clean]
        ring.append(clean)
        if len(ring) > _MAX_PENDING_BUILD_IDEAS:
            evicted = ring[:-_MAX_PENDING_BUILD_IDEAS]
            for old_topic in evicted:
                self._enqueue_ledger_consume(build_plan_dedupe_key(old_topic))
            ring = ring[-_MAX_PENDING_BUILD_IDEAS:]
        self._progression.pending_build_ideas = ring
        return clean

    async def consume_build_idea(self, topic: str) -> bool:
        """Remove a completed/discarded build idea and best-effort consume its ledger row."""
        clean = _sanitize_text(str(topic or ""), max_tokens=25)[:80].strip()
        if not clean:
            return False
        before = len(self._progression.pending_build_ideas)
        self._progression.pending_build_ideas = [
            item for item in self._progression.pending_build_ideas if item != clean
        ]
        removed = len(self._progression.pending_build_ideas) < before
        if removed:
            self._enqueue_ledger_consume(build_plan_dedupe_key(clean))
            await self.save_progression_state()
            await self.flush_pending_ledger_consumes()
            await self._push_status_safe(mark_idle=False)
        return removed

    async def clear_build_ideas(self) -> int:
        """Clear all pending build ideas and best-effort consume their event_ledger rows."""
        ideas = list(self._progression.pending_build_ideas)
        if not ideas:
            return 0
        self._progression.pending_build_ideas.clear()
        for idea in ideas:
            self._enqueue_ledger_consume(build_plan_dedupe_key(idea))
        await self.save_progression_state()
        await self.flush_pending_ledger_consumes()
        await self._push_status_safe(mark_idle=False)
        return len(ideas)

    def camp_landmarks_summary(self, *, limit: int = 4) -> dict[str, list[int]]:
        """Return compact map of key camp landmarks (name -> [x, y, z])."""
        out: dict[str, list[int]] = {}
        cap = max(1, min(6, int(limit)))
        for name in _CAMP_LANDMARK_ORDER:
            if len(out) >= cap:
                break
            wp = self._waypoints.get(name)
            if isinstance(wp, dict) and isinstance(wp.get("pos"), list) and len(wp["pos"]) == 3:
                out[name] = [int(v) for v in wp["pos"]]
        return out

    def telemetry(self) -> dict[str, Any]:
        """Return bounded telemetry fields exposed in `MinecraftPlugin.status_dict()['brain']`."""
        now = self._now()
        self._prune_calls(now)
        active = bool(self._task is not None and not self._task.done() and self.is_ready())
        pending_ideas = list(self._progression.pending_build_ideas[:_MAX_PENDING_BUILD_IDEAS])
        out: dict[str, Any] = {
            "brain_enabled": bool(self.plugin.enable_brain),
            "brain_active": active,
            "brain_busy": bool(self._cycle_busy),
            "session_intent": _sanitize_text(self.plugin.session_intent, max_tokens=40),
            "active_plan": self._active_plan,
            "waypoints": self._telemetry_waypoints(),
            "progression_stage": self.current_progression_stage(self.plugin.snapshot),
            "pending_build_ideas": pending_ideas,
            "chest_contents": {k: list(v) for k, v in self._camp.chest_contents.items()},
            "action_log": list(self.action_log)[-_ACTION_LOG_LIMIT:],
            "brain_calls_recent": len(self._call_times) + len(self._urgent_call_times),
            "brain_last_reason": _sanitize_text(self._last_reason, max_tokens=30),
            "brain_screen_blocked_count": int(self.screen_blocked_count),
            "brain_cruise_skipped_count": int(self.cruise_skipped_count),
            "brain_layer1_routed_count": int(self.layer1_routed_count),
        }
        if self._progression.last_session_summary:
            out["last_session_summary"] = self._progression.last_session_summary
        if self._progression.gear_summary:
            out["gear_summary"] = self._progression.gear_summary
        return out

    @staticmethod
    def _coerce_waypoint_pos(raw: Any) -> list[int] | None:
        if isinstance(raw, dict) and all(k in raw for k in ("x", "y", "z")):
            raw = (raw["x"], raw["y"], raw["z"])
        if isinstance(raw, (list, tuple)) and len(raw) == 3:
            coords: list[int] = []
            for v in raw:
                if isinstance(v, bool) or not isinstance(v, (int, float)):
                    return None
                fv = float(v)
                if not math.isfinite(fv) or abs(fv) > 30_000_000:
                    return None
                coords.append(int(round(fv)))
            return coords
        return None

    @staticmethod
    def _scope_waypoint_name(clean_name: str, dim: str) -> str:
        if clean_name in _DIM_SCOPED_WAYPOINTS:
            if dim == "the_nether":
                return f"nether_{clean_name}"
            if dim == "the_end":
                return f"end_{clean_name}"
        return clean_name

    @staticmethod
    def _unscope_waypoint_name(wp_name: str) -> str:
        if wp_name.startswith("nether_"):
            return wp_name[7:]
        if wp_name.startswith("end_"):
            return wp_name[4:]
        return wp_name

    def record_waypoint(
        self,
        name: str,
        pos: Any,
        *,
        dimension: str = "",
        entry_pos: Any = None,
        via: str = "",
        despawn_at: float | None = None,
        updated_at: float | None = None,
    ) -> bool:
        """Record or update a named spatial landmark in bounded memory."""
        clean_name = re.sub(r"[^a-z0-9_]", "_", str(name or "").strip().lower()).strip("_")[:32]
        if not clean_name or not _WAYPOINT_NAME_RE.fullmatch(clean_name):
            return False
        coords = self._coerce_waypoint_pos(pos)
        if coords is None:
            return False
        dim = (
            normalize_dimension(dimension or getattr(self.plugin.snapshot, "dimension", ""))
            or "overworld"
        )
        clean_name = self._scope_waypoint_name(clean_name, dim)
        if (
            isinstance(updated_at, (int, float))
            and not isinstance(updated_at, bool)
            and math.isfinite(float(updated_at))
            and float(updated_at) >= 0.0
        ):
            ts_val = round(float(updated_at), 1)
        else:
            ts_val = round(float(self.plugin.clock()), 1)
        entry: dict[str, Any] = {
            "name": clean_name,
            "dimension": dim,
            "pos": coords,
            "updated_at": ts_val,
        }
        coerced_entry = self._coerce_waypoint_pos(entry_pos) if entry_pos is not None else None
        if coerced_entry is not None:
            entry["entry_pos"] = coerced_entry
        clean_via = re.sub(r"[^a-z0-9_]", "_", str(via or "").strip().lower()).strip("_")[:32]
        if clean_via and _WAYPOINT_NAME_RE.fullmatch(clean_via):
            entry["via"] = clean_via
        elif coerced_entry is not None:
            entry["via"] = "cave_entry"
        if (
            isinstance(despawn_at, (int, float))
            and not isinstance(despawn_at, bool)
            and math.isfinite(float(despawn_at))
            and float(despawn_at) > 0
        ):
            entry["despawn_at"] = round(float(despawn_at), 1)
        self._waypoints[clean_name] = entry
        if len(self._waypoints) > _MAX_WAYPOINTS:
            removable = [
                (k, float(v.get("updated_at") or 0.0))
                for k, v in self._waypoints.items()
                if self._unscope_waypoint_name(k) not in _PINNED_WAYPOINTS
            ]
            if not removable:
                removable = [
                    (k, float(v.get("updated_at") or 0.0)) for k, v in self._waypoints.items()
                ]
            removable.sort(key=lambda pair: pair[1])
            while len(self._waypoints) > _MAX_WAYPOINTS and removable:
                evict_key, _ = removable.pop(0)
                if evict_key != clean_name:
                    self._waypoints.pop(evict_key, None)
                    self._camp.chest_contents.pop(evict_key, None)
        return True

    def record_chest_waypoint(
        self,
        pos: Any,
        *,
        dimension: str = "",
        items: Sequence[str] | None = None,
    ) -> tuple[str, bool]:
        """Record/update a camp chest waypoint (supporting multiple chests) & optional contents."""
        coords = self._coerce_waypoint_pos(pos)
        if coords is None:
            return "", False
        dim = (
            normalize_dimension(dimension or getattr(self.plugin.snapshot, "dimension", ""))
            or "overworld"
        )
        matched_name = ""
        existing_chests: list[str] = []
        for wp_name, wp in self._waypoints.items():
            if not (wp_name == "chest" or wp_name.startswith("chest_")):
                continue
            existing_chests.append(wp_name)
            wdim = normalize_dimension(wp.get("dimension") or "overworld") or "overworld"
            wpos = wp.get("pos")
            if (
                wdim == dim
                and isinstance(wpos, list)
                and len(wpos) == 3
                and math.dist(
                    (float(coords[0]), float(coords[1]), float(coords[2])),
                    (float(wpos[0]), float(wpos[1]), float(wpos[2])),
                )
                <= 4.5
            ):
                matched_name = wp_name
                break
        if not matched_name:
            if "chest" not in self._waypoints:
                matched_name = "chest"
            else:
                for idx in range(2, _MAX_CHEST_RECORDS + 1):
                    cand = f"chest_{idx}"
                    if cand not in self._waypoints:
                        matched_name = cand
                        break
                if not matched_name:
                    oldest = min(
                        existing_chests or ["chest"],
                        key=lambda k: float(self._waypoints.get(k, {}).get("updated_at") or 0.0),
                    )
                    matched_name = oldest
        dirty = self.record_waypoint(matched_name, coords, dimension=dim)
        if items is not None:
            clean_items = [
                _sanitize_text(str(it), max_tokens=8)[:32]
                for it in list(items)[:16]
                if isinstance(it, str) and ":" in it and it.strip()
            ]
            self._camp.chest_contents[matched_name] = clean_items
            dirty = True
        return matched_name, dirty

    def record_bed_waypoint(self, pos: Any, *, dimension: str = "") -> tuple[str, bool]:
        """Record bed as `home` if unset or near home; otherwise preserve `home` as `camp_bed`."""
        coords = self._coerce_waypoint_pos(pos)
        if coords is None:
            return "", False
        dim = (
            normalize_dimension(dimension or getattr(self.plugin.snapshot, "dimension", ""))
            or "overworld"
        )
        existing_home = self._waypoints.get("home")
        if (
            isinstance(existing_home, dict)
            and (normalize_dimension(existing_home.get("dimension") or "overworld") or "overworld")
            == dim
            and isinstance(existing_home.get("pos"), list)
            and len(existing_home["pos"]) == 3
        ):
            hpos = existing_home["pos"]
            dist = math.dist(
                (float(coords[0]), float(coords[1]), float(coords[2])),
                (float(hpos[0]), float(hpos[1]), float(hpos[2])),
            )
            if dist > _HOME_BED_OVERWRITE_RADIUS:
                return "camp_bed", self.record_waypoint("camp_bed", coords, dimension=dim)
        return "home", self.record_waypoint("home", coords, dimension=dim)

    def record_station_waypoint(
        self,
        station_wp: str,
        pos: Any,
        *,
        dimension: str = "",
        explicit_place: bool = False,
    ) -> tuple[bool, bool]:
        """Record camp station (`workbench`/`furnace`) without overwriting home with field ones.

        Returns `(dirty, is_distant_temp)`.
        """
        coords = self._coerce_waypoint_pos(pos)
        if coords is None or not station_wp:
            return False, False
        dim = (
            normalize_dimension(dimension or getattr(self.plugin.snapshot, "dimension", ""))
            or "overworld"
        )
        dim_prefix = "nether_" if dim == "the_nether" else "end_" if dim == "the_end" else ""
        target_key = (
            f"{dim_prefix}{station_wp}" if station_wp in _DIM_SCOPED_WAYPOINTS else station_wp
        )
        home_key = f"{dim_prefix}home" if dim_prefix else "home"

        def _wp_dist(wp_key: str) -> float | None:
            wp = self._waypoints.get(wp_key)
            if not isinstance(wp, dict):
                return None
            if (normalize_dimension(wp.get("dimension") or "overworld") or "overworld") != dim:
                return None
            wpos = wp.get("pos")
            if not (isinstance(wpos, list) and len(wpos) == 3):
                return None
            return math.dist(
                (float(coords[0]), float(coords[1]), float(coords[2])),
                (float(wpos[0]), float(wpos[1]), float(wpos[2])),
            )

        home_dist = _wp_dist(home_key)
        existing_dist = _wp_dist(target_key)
        if home_dist is not None and home_dist > _CAMP_STATION_PROTECT_RADIUS:
            existing_near_home = False
            ex_wp = self._waypoints.get(target_key)
            hm_wp = self._waypoints.get(home_key)
            if (
                isinstance(ex_wp, dict)
                and isinstance(hm_wp, dict)
                and isinstance(ex_wp.get("pos"), list)
                and isinstance(hm_wp.get("pos"), list)
                and len(ex_wp["pos"]) == 3
                and len(hm_wp["pos"]) == 3
            ):
                existing_near_home = (
                    math.dist(
                        (float(ex_wp["pos"][0]), float(ex_wp["pos"][1]), float(ex_wp["pos"][2])),
                        (float(hm_wp["pos"][0]), float(hm_wp["pos"][1]), float(hm_wp["pos"][2])),
                    )
                    <= _CAMP_STATION_PROTECT_RADIUS
                )
            if existing_near_home or not explicit_place:
                return False, True
        elif (
            existing_dist is not None
            and existing_dist > _CAMP_STATION_PROTECT_RADIUS
            and not explicit_place
        ):
            return False, True

        dirty = self.record_waypoint(station_wp, coords, dimension=dim)
        return dirty, False

    async def load_waypoints(self) -> None:
        """Best-effort load and merge persisted waypoints, chests, and progression from KV."""
        state_get = getattr(self.plugin.client, "state_get", None)
        if not callable(state_get) or not getattr(self.plugin.client, "connected", False):
            return
        try:
            raw = await state_get(_WAYPOINTS_STATE_KEY)
        except Exception:
            raw = None
        if isinstance(raw, list):
            for entry in raw[:_MAX_WAYPOINTS]:
                if not isinstance(entry, dict):
                    continue
                clean_name = re.sub(
                    r"[^a-z0-9_]", "_", str(entry.get("name") or "").strip().lower()
                ).strip("_")[:32]
                entry_dim = (
                    normalize_dimension(
                        entry.get("dimension") or getattr(self.plugin.snapshot, "dimension", "")
                    )
                    or "overworld"
                )
                scoped_name = self._scope_waypoint_name(clean_name, entry_dim)
                raw_ts = entry.get("updated_at")
                loaded_ts = (
                    float(raw_ts)
                    if isinstance(raw_ts, (int, float))
                    and not isinstance(raw_ts, bool)
                    and math.isfinite(float(raw_ts))
                    and float(raw_ts) >= 0.0
                    else None
                )
                existing_wp = self._waypoints.get(scoped_name)
                if isinstance(existing_wp, dict):
                    existing_ts = float(existing_wp.get("updated_at") or 0.0)
                    if loaded_ts is None or existing_ts >= loaded_ts:
                        continue
                self.record_waypoint(
                    scoped_name,
                    entry.get("pos"),
                    dimension=entry_dim,
                    entry_pos=entry.get("entry_pos"),
                    via=str(entry.get("via") or ""),
                    despawn_at=entry.get("despawn_at"),
                    updated_at=loaded_ts,
                )
        try:
            raw_camp = await state_get(_CAMP_MEMORY_STATE_KEY)
        except Exception:
            raw_camp = None
        if isinstance(raw_camp, dict):
            raw_chests = raw_camp.get("chest_contents")
            if isinstance(raw_chests, dict):
                for cname, clist in list(raw_chests.items())[:_MAX_CHEST_RECORDS]:
                    if (
                        isinstance(cname, str)
                        and _WAYPOINT_NAME_RE.fullmatch(cname)
                        and cname not in self._camp.chest_contents
                        and isinstance(clist, list)
                    ):
                        self._camp.chest_contents[cname] = [
                            _sanitize_text(str(it), max_tokens=8)[:32]
                            for it in clist[:16]
                            if isinstance(it, str) and ":" in it
                        ]
        try:
            raw_prog = await state_get(_PROGRESSION_STATE_KEY)
        except Exception:
            raw_prog = None
        if isinstance(raw_prog, dict):
            self._apply_loaded_progression(raw_prog)

    def _apply_loaded_progression(self, raw_prog: dict[str, Any]) -> None:
        raw_stage = str(raw_prog.get("progression_stage") or "").strip().lower()
        if raw_stage in _PROGRESSION_STAGE_ORDER:
            if not self._progression.progression_stage or (
                not getattr(self.plugin.snapshot, "connected", False)
                and _stage_rank(raw_stage) > _stage_rank(self._progression.progression_stage)
            ):
                self._progression.progression_stage = raw_stage
        raw_highest = str(raw_prog.get("highest_stage") or "").strip().lower()
        if raw_highest in _PROGRESSION_STAGE_ORDER and _stage_rank(raw_highest) > _stage_rank(
            self._progression.highest_stage
        ):
            self._progression.highest_stage = raw_highest
        if _stage_rank(self._progression.progression_stage) > _stage_rank(
            self._progression.highest_stage
        ):
            self._progression.highest_stage = self._progression.progression_stage
        raw_gear = raw_prog.get("gear_summary")
        if isinstance(raw_gear, str) and raw_gear.strip() and not self._progression.gear_summary:
            self._progression.gear_summary = _sanitize_text(raw_gear, max_tokens=20)[:80]
        raw_last_at = raw_prog.get("last_session_at")
        loaded_last_at = (
            float(raw_last_at)
            if isinstance(raw_last_at, (int, float))
            and not isinstance(raw_last_at, bool)
            and math.isfinite(float(raw_last_at))
            and float(raw_last_at) >= 0.0
            else 0.0
        )
        raw_last = raw_prog.get("last_session_summary")
        if isinstance(raw_last, str) and raw_last.strip():
            if (
                not self._progression.last_session_summary
                or loaded_last_at >= self._progression.last_session_at
            ):
                self._progression.last_session_summary = _sanitize_text(raw_last, max_tokens=40)[
                    :140
                ]
                self._progression.last_session_at = max(
                    self._progression.last_session_at, loaded_last_at
                )
        elif loaded_last_at > self._progression.last_session_at:
            self._progression.last_session_at = loaded_last_at
        raw_ideas = raw_prog.get("pending_build_ideas")
        if isinstance(raw_ideas, list):
            loaded_ideas: list[str] = []
            for item in raw_ideas:
                if not isinstance(item, str):
                    continue
                clean = _sanitize_text(item, max_tokens=25)[:80].strip()
                if clean and clean not in loaded_ideas:
                    loaded_ideas.append(clean)
            if loaded_ideas:
                existing_ideas = list(self._progression.pending_build_ideas)
                merged_ideas = [
                    it for it in loaded_ideas if it not in existing_ideas
                ] + existing_ideas
                self._progression.pending_build_ideas = merged_ideas[-_MAX_PENDING_BUILD_IDEAS:]
        raw_dims = raw_prog.get("visited_dimensions")
        if isinstance(raw_dims, list):
            for d in raw_dims:
                nd = normalize_dimension(d)
                if (
                    nd in ("the_nether", "the_end")
                    and nd not in self._progression.visited_dimensions
                ):
                    self._progression.visited_dimensions.append(nd)

    def _has_progression_data(self) -> bool:
        p = self._progression
        return bool(
            p.progression_stage
            or p.highest_stage
            or p.gear_summary
            or p.last_session_summary
            or p.pending_build_ideas
            or p.visited_dimensions
        )

    async def save_progression_state(self) -> bool:
        """Persist cross-session MC progression, recap summary, and build ideas to KV."""
        state_set = getattr(self.plugin.client, "state_set", None)
        if not callable(state_set) or not getattr(self.plugin.client, "connected", False):
            return False
        p = self._progression
        payload = {
            "progression_stage": p.progression_stage,
            "highest_stage": p.highest_stage,
            "gear_summary": p.gear_summary,
            "last_session_summary": p.last_session_summary,
            "last_session_at": float(p.last_session_at or 0.0),
            "pending_build_ideas": list(p.pending_build_ideas[:_MAX_PENDING_BUILD_IDEAS]),
            "visited_dimensions": list(p.visited_dimensions[:4]),
        }
        try:
            await state_set(_PROGRESSION_STATE_KEY, payload)
            return True
        except Exception:
            return False

    def _schedule_progression_save(self) -> None:
        if not getattr(self.plugin.client, "connected", False):
            return
        if not callable(getattr(self.plugin.client, "state_set", None)):
            return
        try:
            loop = asyncio.get_running_loop()
            task = loop.create_task(self.save_progression_state(), name="mc-save-progression")
        except RuntimeError:
            return
        self._waypoint_save_tasks.add(task)
        task.add_done_callback(self._waypoint_save_tasks.discard)

    async def _save_waypoints_safe(self) -> None:
        state_set = getattr(self.plugin.client, "state_set", None)
        if not callable(state_set) or not getattr(self.plugin.client, "connected", False):
            return
        try:
            await state_set(_WAYPOINTS_STATE_KEY, list(self._waypoints.values())[:_MAX_WAYPOINTS])
            await state_set(
                _CAMP_MEMORY_STATE_KEY,
                {
                    "chest_contents": dict(
                        list(self._camp.chest_contents.items())[:_MAX_CHEST_RECORDS]
                    )
                },
            )
            if self._has_progression_data():
                await self.save_progression_state()
        except Exception:
            pass

    def _schedule_waypoints_save(self) -> None:
        if not getattr(self.plugin.client, "connected", False):
            return
        if not callable(getattr(self.plugin.client, "state_set", None)):
            return
        try:
            loop = asyncio.get_running_loop()
            task = loop.create_task(self._save_waypoints_safe(), name="mc-save-waypoints")
        except RuntimeError:
            return
        self._waypoint_save_tasks.add(task)
        task.add_done_callback(self._waypoint_save_tasks.discard)

    def _telemetry_waypoints(self) -> list[dict[str, Any]]:
        ordered = sorted(
            self._waypoints.values(),
            key=lambda w: (
                0 if w["name"] in _PINNED_WAYPOINTS else 1,
                -float(w.get("updated_at") or 0.0),
            ),
        )
        out: list[dict[str, Any]] = []
        for w in ordered[:12]:
            item: dict[str, Any] = {
                "name": str(w["name"]),
                "dimension": str(w.get("dimension") or "overworld"),
                "pos": list(w["pos"]),
                "updated_at": float(w.get("updated_at") or 0.0),
            }
            if isinstance(w.get("entry_pos"), list) and len(w["entry_pos"]) == 3:
                item["entry_pos"] = list(w["entry_pos"])
            if w.get("via"):
                item["via"] = str(w["via"])
            out.append(item)
        return out

    def _nearby_waypoints_for_state(self, snap: Any) -> list[dict[str, Any]]:
        if not self._waypoints:
            return []
        cur_dim = normalize_dimension(getattr(snap, "dimension", ""))
        cur_pos = getattr(snap, "pos", None)
        has_pos = (
            isinstance(cur_pos, tuple)
            and len(cur_pos) == 3
            and all(isinstance(v, (int, float)) and math.isfinite(float(v)) for v in cur_pos)
        )
        now_clk = float(self.plugin.clock())
        owned = self._owned_item_ids(snap)
        has_iron_pick_or_better = bool(
            owned & {"iron_pickaxe", "diamond_pickaxe", "netherite_pickaxe"}
        )
        has_diamond_pick_or_better = bool(owned & {"diamond_pickaxe", "netherite_pickaxe"})
        last_death_wp = self._waypoints.get("last_death")
        active_cave_death = (
            isinstance(last_death_wp, dict)
            and last_death_wp.get("via") == "cave_entry"
            and (
                not isinstance(last_death_wp.get("despawn_at"), (int, float))
                or float(last_death_wp["despawn_at"]) > now_clk
            )
        )
        pin_cave_entry = bool(self._underground_active or active_cave_death)
        ranked: list[tuple[int, float, dict[str, Any]]] = []
        for wp in self._waypoints.values():
            wdim = normalize_dimension(wp.get("dimension") or "overworld") or "overworld"
            if cur_dim and cur_dim != "unknown" and wdim != cur_dim:
                continue
            wpos = wp["pos"]
            wp_name = str(wp["name"])
            item: dict[str, Any] = {"name": wp_name, "pos": list(wpos)}
            if isinstance(wp.get("entry_pos"), list) and len(wp["entry_pos"]) == 3:
                item["entry_pos"] = list(wp["entry_pos"])
            if wp.get("via"):
                item["via"] = str(wp["via"])
            if wp_name == "last_death" and isinstance(wp.get("despawn_at"), (int, float)):
                rem = int(round(float(wp["despawn_at"]) - now_clk))
                item["despawn_in_sec"] = max(0, rem)
            dist = 999999.0
            if has_pos:
                dist = math.dist(
                    (float(cur_pos[0]), float(cur_pos[1]), float(cur_pos[2])),
                    (float(wpos[0]), float(wpos[1]), float(wpos[2])),
                )
                item["dist"] = round(dist, 1)
            base_name = self._unscope_waypoint_name(wp_name)
            if wp_name.startswith("rare_"):
                ore_id = wp_name[5:]
                if ore_id in _RARE_DIAMOND_PICK_BLOCKS and not has_diamond_pick_or_better:
                    item["requires_tool"] = "diamond_pickaxe"
                    priority = 2
                elif ore_id in _RARE_IRON_PICK_BLOCKS and not has_iron_pick_or_better:
                    item["requires_tool"] = "iron_pickaxe"
                    priority = 2
                else:
                    priority = 1
            elif base_name in _PINNED_WAYPOINTS or (wp_name == "cave_entry" and pin_cave_entry):
                priority = 0
            else:
                priority = 1
            ranked.append((priority, dist, item))
        ranked.sort(key=lambda entry: (entry[0], entry[1]))
        return [entry[2] for entry in ranked[:8]]

    def _track_progression_from_snapshot(self, snap: Any, cur_dim: str) -> None:
        """Update persisted progression state and enqueue high-importance stage/dim milestones."""
        cur_stage = self._compute_progression_stage(snap)
        cur_gear = self._build_gear_summary(snap)
        prog_dirty = False
        if cur_stage != self._progression.progression_stage:
            self._progression.progression_stage = cur_stage
            prog_dirty = True
        if cur_gear != self._progression.gear_summary:
            self._progression.gear_summary = cur_gear
            prog_dirty = True

        if not self._recap.session_stage:
            self._recap.session_stage = cur_stage
        elif _stage_rank(cur_stage) > _stage_rank(self._recap.session_stage):
            self._recap.session_stage = cur_stage
            stage_label = _PROGRESSION_STAGE_LABELS.get(cur_stage, cur_stage)
            self._append_milestone(f"晋升{stage_label}")

        prev_highest = self._progression.highest_stage
        stage_upgraded = cur_stage in _MILESTONE_WORTHY_STAGES and _stage_rank(
            cur_stage
        ) > _stage_rank(prev_highest)
        first_dim = (
            cur_dim in ("the_nether", "the_end")
            and cur_dim not in self._progression.visited_dimensions
        )
        if first_dim:
            self._progression.visited_dimensions.append(cur_dim)
            dim_zh = "下界" if cur_dim == "the_nether" else "末地"
            self._append_milestone(f"首次踏入{dim_zh}")
            prog_dirty = True
        if stage_upgraded:
            self._progression.highest_stage = cur_stage
            prog_dirty = True

        if stage_upgraded or first_dim:
            stage_label = _PROGRESSION_STAGE_LABELS.get(cur_stage, cur_stage)
            if first_dim:
                dim_zh = "下界" if cur_dim == "the_nether" else "末地"
                title = f"MC首次踏入{dim_zh}"
                patrol_raw = (
                    f"在Minecraft首次踏入{dim_zh}，进入{stage_label}！"
                    if stage_upgraded
                    else f"在Minecraft首次踏入{dim_zh}！"
                )
                bkey = f"mc-stage:{cur_stage}" if stage_upgraded else f"mc-dim:{cur_dim}"
            else:
                title = f"MC生存晋升：{stage_label}"
                patrol_raw = f"在Minecraft生存晋升至{stage_label}！"
                bkey = f"mc-stage:{cur_stage}"
            patrol_summary = _COLLAPSE_WS_RE.sub(
                " ", _scrub_patterns(_clean_text(patrol_raw))
            ).strip()[:120]
            summary_raw = f"{patrol_summary}（装备:{cur_gear}）" if cur_gear else patrol_summary
            summary_text = _COLLAPSE_WS_RE.sub(
                " ", _scrub_patterns(_clean_text(summary_raw))
            ).strip()[:140]
            existing_keys = {item["business_key"] for item in self._pending_progression_milestones}
            if bkey not in existing_keys:
                self._pending_progression_milestones.append(
                    {
                        "business_key": bkey,
                        "summary": summary_text,
                        "topic": f"MC里程碑:{stage_label}"[:80],
                        "tags": ["minecraft", "MC里程碑", cur_stage],
                        "payload": {
                            "stage": cur_stage,
                            "stage_label": stage_label,
                            "previous_stage": prev_highest or "wood",
                            "dimension": cur_dim,
                            "first_dimension_entry": bool(first_dim),
                            "title": title,
                            "summary": summary_text,
                            "patrol_summary": patrol_summary,
                        },
                    }
                )
                if len(self._pending_progression_milestones) > 8:
                    self._pending_progression_milestones = self._pending_progression_milestones[-8:]

        if prog_dirty:
            self._schedule_progression_save()

    async def flush_progression_milestones(self) -> int:
        """Emit queued `mc_progression_milestone` high-importance world events."""
        if not self._pending_progression_milestones or not self.plugin.client.connected:
            return 0
        pending = list(self._pending_progression_milestones)
        self._pending_progression_milestones.clear()
        emitted = 0
        failed: list[dict[str, Any]] = []
        for item in pending:
            if not self.plugin.client.connected:
                failed.append(item)
                continue
            try:
                await self.plugin._emit_world_event_safe(
                    "mc_progression_milestone",
                    item["payload"],
                    importance="high",
                    business_key=item["business_key"],
                    summary=item["summary"],
                    owner_recap=True,
                    chronicle_topic=item["topic"],
                    chronicle_tags=item["tags"],
                )
                emitted += 1
            except Exception as exc:
                log.warning(
                    "event=mc_progression_milestone_emit_failed key=%s err=%s",
                    item.get("business_key"),
                    exc,
                )
                failed.append(item)
        if failed:
            existing_keys = {it["business_key"] for it in self._pending_progression_milestones}
            requeued = [it for it in failed if it["business_key"] not in existing_keys]
            self._pending_progression_milestones = (
                requeued + self._pending_progression_milestones
            )[-8:]
        return emitted

    def observe_snapshot(self, snap: Any) -> bool:
        """Track progression, open-surface -> cave descent, and `cave_entry` landmark."""
        if not bool(getattr(snap, "connected", False)):
            return False
        cur_dim = normalize_dimension(getattr(snap, "dimension", "")) or "overworld"
        self._nav.reset_on_dimension_change(cur_dim)
        self._track_progression_from_snapshot(snap, cur_dim)

        # Ingest explicit L0 cave_entry_pos & last_death_pos if reported on snapshot.
        dirty_l0 = False
        raw_l0_cave = getattr(snap, "cave_entry_pos", None)
        if cur_dim == "overworld" and raw_l0_cave is not None:
            l0_cave = self._coerce_waypoint_pos(raw_l0_cave)
            if l0_cave is not None and self._active_cave_entry != l0_cave:
                self._active_cave_entry = l0_cave
                self._active_cave_dim = cur_dim
                if self.record_waypoint("cave_entry", l0_cave, dimension=cur_dim):
                    dirty_l0 = True
        raw_l0_bed = getattr(snap, "nearby_bed_pos", None)
        if (
            cur_dim == "overworld"
            and bool(getattr(snap, "is_sleeping", False))
            and raw_l0_bed is not None
        ):
            l0_bed = self._coerce_waypoint_pos(raw_l0_bed)
            if l0_bed is not None:
                already_known_bed = False
                for bed_key in ("home", "camp_bed"):
                    bwp = self._waypoints.get(bed_key)
                    bdim = (
                        normalize_dimension(bwp.get("dimension") or "overworld") or "overworld"
                        if isinstance(bwp, dict)
                        else ""
                    )
                    if (
                        isinstance(bwp, dict)
                        and bdim == cur_dim
                        and isinstance(bwp.get("pos"), list)
                        and len(bwp["pos"]) == 3
                        and math.dist(
                            (float(l0_bed[0]), float(l0_bed[1]), float(l0_bed[2])),
                            (float(bwp["pos"][0]), float(bwp["pos"][1]), float(bwp["pos"][2])),
                        )
                        <= 4.5
                    ):
                        already_known_bed = True
                        break
                if not already_known_bed:
                    _, bed_dirty = self.record_bed_waypoint(l0_bed, dimension=cur_dim)
                    if bed_dirty:
                        dirty_l0 = True
        raw_l0_death = getattr(snap, "last_death_pos", None)
        if raw_l0_death is not None:
            l0_death_coords = self._coerce_waypoint_pos(raw_l0_death)
            death_dim = normalize_dimension(getattr(snap, "last_death_dimension", "")) or cur_dim
            raw_death_at = getattr(snap, "last_death_at", None)
            despawn_at = (
                float(raw_death_at) + _DEATH_DESPAWN_SECONDS
                if isinstance(raw_death_at, (int, float))
                and not isinstance(raw_death_at, bool)
                and math.isfinite(float(raw_death_at))
                else None
            )
            existing_death = self._waypoints.get("last_death")
            existing_pos = existing_death.get("pos") if isinstance(existing_death, dict) else None
            existing_dim = (
                normalize_dimension(existing_death.get("dimension"))
                if isinstance(existing_death, dict)
                else ""
            )
            existing_despawn = (
                existing_death.get("despawn_at") if isinstance(existing_death, dict) else None
            )
            death_changed = l0_death_coords is not None and (
                existing_pos != l0_death_coords
                or existing_dim != death_dim
                or (
                    despawn_at is not None
                    and (
                        not isinstance(existing_despawn, (int, float))
                        or abs(float(existing_despawn) - despawn_at) > 1.0
                    )
                )
            )
            if death_changed and self.record_waypoint(
                "last_death", l0_death_coords, dimension=death_dim, despawn_at=despawn_at
            ):
                dirty_l0 = True

        if cur_dim != "overworld":
            if dirty_l0:
                self._schedule_waypoints_save()
            return dirty_l0

        pos = getattr(snap, "pos", None)
        if not (
            isinstance(pos, (list, tuple))
            and len(pos) == 3
            and all(isinstance(v, (int, float)) and math.isfinite(float(v)) for v in pos)
        ):
            if dirty_l0:
                self._schedule_waypoints_save()
            return dirty_l0
        x, y, z = float(pos[0]), float(pos[1]), float(pos[2])

        # Never treat digging a cramped night shelter pit as a cave entrance descent.
        if self._is_sheltered(snap):
            if dirty_l0:
                self._schedule_waypoints_save()
            return dirty_l0

        in_water = bool(getattr(snap, "in_water", False))
        sky_exposed = getattr(snap, "sky_exposed", None)
        sky_light = getattr(snap, "sky_light", None)
        has_sky_exposed = isinstance(sky_exposed, bool)
        has_sky_light = isinstance(sky_light, int) and not isinstance(sky_light, bool)

        if has_sky_exposed:
            is_open_surface = sky_exposed and y >= 54.0
        elif has_sky_light:
            is_open_surface = sky_light >= 12 and y >= 54.0
        else:
            is_open_surface = y >= 60.0

        if is_open_surface and not in_water:
            self._last_surface_pos = (x, y, z)
            self._last_surface_dim = cur_dim
            self._underground_active = False
            self._active_cave_entry = None
            self._active_cave_dim = ""
            self._nav.nav_interrupt_times.clear()
            if dirty_l0:
                self._schedule_waypoints_save()
            return dirty_l0

        if self._last_surface_pos is None or self._last_surface_dim != cur_dim:
            if dirty_l0:
                self._schedule_waypoints_save()
            return dirty_l0

        sx, sy, sz = self._last_surface_pos
        drop_y = sy - y
        horiz = math.hypot(x - sx, z - sz)
        if has_sky_exposed:
            is_underground = (not sky_exposed) and (drop_y >= 6.0 or (y <= 52.0 and drop_y >= 4.0))
        elif has_sky_light:
            is_underground = sky_light <= 4 and (drop_y >= 6.0 or (y <= 52.0 and drop_y >= 4.0))
        else:
            is_underground = y <= 52.0 and drop_y >= 8.0

        if is_underground and horiz <= 96.0:
            if not self._underground_active:
                self._underground_active = True
                entry_coords = [int(round(sx)), int(round(sy)), int(round(sz))]
                self._active_cave_entry = entry_coords
                self._active_cave_dim = cur_dim
                if self.record_waypoint("cave_entry", entry_coords, dimension=cur_dim):
                    self._schedule_waypoints_save()
                    return True
        if dirty_l0:
            self._schedule_waypoints_save()
        return dirty_l0

    def _resolve_underground_cave_entry(
        self, pos_raw: Any, dimension: str = ""
    ) -> list[int] | None:
        """Return matching surface `cave_entry` coords if `pos_raw` is an underground landmark."""
        coords = self._coerce_waypoint_pos(pos_raw)
        if coords is None:
            return None
        dim = (
            normalize_dimension(dimension or getattr(self.plugin.snapshot, "dimension", ""))
            or "overworld"
        )
        if dim != "overworld":
            return None
        px, py, pz = coords
        snap = self.plugin.snapshot
        sky_exposed = getattr(snap, "sky_exposed", None)
        is_underground_target = (
            py <= 52
            or self._underground_active
            or (isinstance(sky_exposed, bool) and (not sky_exposed) and py <= 56)
        )
        if not is_underground_target:
            return None
        if self._active_cave_entry and self._active_cave_dim == dim:
            return list(self._active_cave_entry)
        if (
            self._last_surface_pos is not None
            and self._last_surface_dim == dim
            and (self._last_surface_pos[1] - py) >= 6.0
            and math.hypot(px - self._last_surface_pos[0], pz - self._last_surface_pos[2]) <= 128.0
        ):
            entry_coords = [int(round(v)) for v in self._last_surface_pos]
            self.record_waypoint("cave_entry", entry_coords, dimension=dim)
            self._active_cave_entry = entry_coords
            self._active_cave_dim = dim
            self._underground_active = True
            return list(entry_coords)
        existing = self._waypoints.get("cave_entry")
        if (
            isinstance(existing, dict)
            and (normalize_dimension(existing.get("dimension") or "overworld") or "overworld")
            == dim
            and isinstance(existing.get("pos"), list)
            and len(existing["pos"]) == 3
        ):
            ex, _ey, ez = existing["pos"]
            if math.hypot(px - float(ex), pz - float(ez)) <= 256.0:
                return list(existing["pos"])
        return None

    def start(self) -> None:
        """Start the background play loop idempotently when `enable_brain` is enabled."""
        if not self.plugin.enable_brain:
            return
        if self._task is not None and not self._task.done():
            return
        self._stop_requested = False
        now_ready = self.is_ready()
        self._prev_ready = now_ready
        self._prev_connected = bool(self.plugin.snapshot.connected)
        if now_ready:
            self._last_decision_at = self._now()
        self._wake()
        self._task = asyncio.create_task(self._run_loop(), name="mc-play-brain")

    async def stop(self) -> None:
        """Stop and cancel the background play loop cleanly and flush pending waypoint saves."""
        self._stop_requested = True
        self._wake()
        task = self._task
        self._task = None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        pending_saves = list(self._waypoint_save_tasks)
        if pending_saves:
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(3.0):
                    await asyncio.gather(*pending_saves, return_exceptions=True)
            for save_task in pending_saves:
                if not save_task.done():
                    save_task.cancel()
            still_pending = [t for t in pending_saves if not t.done()]
            if still_pending:
                await asyncio.gather(*still_pending, return_exceptions=True)
            self._waypoint_save_tasks.clear()

    def on_disconnect(self) -> None:
        """Clear session-scoped turns and pending triggers on disconnect."""
        self.recent_turns.clear()
        self._pending_chats.clear()
        self._pending_events.clear()
        self._active_plan = ""
        self._chain_next_step = False
        self._recovery_retry_pending = False
        self._nav.reset_on_disconnect()
        self._failures.reset_on_disconnect()
        self._shelter.reset_on_disconnect()
        self._recap.reset_on_disconnect()
        self._camp.recent_temp_station = ""
        self._last_drop_junk_at = -1e9
        self._drop_junk_cooldown_until = -1e9
        self._no_junk_cooldown_until = -1e9
        self._unavailable_backoff_until = 0.0
        self._player_spotted_at.clear()
        self._player_last_chat_at.clear()
        self._recent_says.clear()
        self._consecutive_cruise_skips = 0
        self._first_cruise_pending = True
        self._last_turn_snapshot = None
        self._chat_first_at = None
        self._chat_ready_at = None
        self._prev_connected = False
        self._prev_ready = False
        self._wake()

    def note_session_connected(self, now: float | None = None) -> None:
        """Record active Minecraft session start timestamp (virtual + wall clock) if unset."""
        if self._session_started_at is None:
            self._session_started_at = self._now() if now is None else float(now)
            if now is not None and math.isfinite(float(now)) and float(now) >= 1_000_000_000:
                self._recap.session_started_wall_ts = float(now)
            else:
                wall_clk = float(self.plugin.clock())
                self._recap.session_started_wall_ts = (
                    wall_clk if math.isfinite(wall_clk) and wall_clk >= 0 else time.time()
                )
            self._first_cruise_pending = True
        self._session_recap_flushed = False

    def note_players(self, players: Sequence[str]) -> None:
        """Record sanitized, deduplicated player names seen during this session."""
        if not players:
            return
        for raw in players:
            if len(self._session_players) >= 8:
                break
            raw_clean = _clean_text(str(raw or ""))
            if not raw_clean:
                continue
            scrubbed = _scrub_patterns(raw_clean)
            if _PLAYER_NAME_RE.fullmatch(scrubbed):
                clean = scrubbed
            else:
                clean = _sanitize_text(scrubbed, max_tokens=8)[:16].strip()
            if clean and clean not in self._session_players:
                self._session_players.append(clean)

    def _append_chat_highlight(self, entry: str) -> None:
        if not entry:
            return
        self._session_chat_highlights.append(entry)
        if len(self._session_chat_highlights) > 8:
            self._session_chat_highlights = self._session_chat_highlights[-8:]

    def _append_milestone(self, text: str) -> None:
        clean = _COLLAPSE_WS_RE.sub(" ", _scrub_patterns(_clean_text(str(text or "")))).strip()[:40]
        if not clean:
            return
        if clean in self._session_milestones:
            return
        self._session_milestones.append(clean)
        if len(self._session_milestones) > 8:
            self._session_milestones = self._session_milestones[-8:]

    @staticmethod
    def _format_completed_action_milestone(
        action: str,
        outcome_note: str = "",
        last_res: dict[str, Any] | None = None,
    ) -> str:
        """Format a concise, public-safe Chinese milestone for a meaningful completed MC goal."""
        act = str(action or "").strip().lower()
        if not act or act in _ROUTINE_RECAP_ACTIONS:
            return ""
        res = last_res if isinstance(last_res, dict) else {}
        note = str(outcome_note or "").strip()
        if act == "acquire":
            if res.get("already_owned") is True or ":already_owned" in note:
                return ""
            raw_item = normalize_item_alias(str(res.get("item_name") or ""))
            if not raw_item and note.startswith("acquired:"):
                raw_item = normalize_item_alias(
                    note.split(":", 1)[1].split("x", 1)[0].split("(")[0]
                )
            return f"获取{raw_item}"[:28] if raw_item else "筹料合成"
        if act == "craft":
            raw_item = normalize_item_alias(str(res.get("item_name") or ""))
            if not raw_item and note.startswith("crafted:"):
                raw_item = normalize_item_alias(note.split(":", 1)[1].split("x", 1)[0])
            return f"合成{raw_item}"[:28] if raw_item else "合成物品"
        if act == "smelt":
            if res.get("mode") == "status" or note.startswith("smelt:status"):
                return ""
            raw_out = normalize_item_alias(
                str(res.get("output_item") or res.get("item_name") or "")
            )
            if not raw_out and note.startswith("smelted:"):
                raw_out = normalize_item_alias(note.split(":", 1)[1].split("x", 1)[0].split("(")[0])
            return f"熔炼{raw_out}"[:28] if raw_out else "熔炼物资"
        if act == "mine":
            if res.get("reached_surface") is True or note.startswith("mine:ascend_surface"):
                return "阶梯脱困重返地表"
            if str(res.get("direction") or "").strip().lower() == "up" or note.startswith(
                "mine:staircase_up"
            ):
                return "向上掘进阶梯"
            raw_blk = normalize_item_alias(str(res.get("block") or ""))
            if not raw_blk and note.startswith("mine:"):
                raw_blk = normalize_item_alias(note.split(":", 1)[1].split("x", 1)[0].split("(")[0])
            return f"挖矿{raw_blk}"[:28] if raw_blk else "下矿挖掘"
        if act == "gather":
            raw_blk = normalize_item_alias(str(res.get("block") or ""))
            if not raw_blk and note.startswith("gather:"):
                raw_blk = normalize_item_alias(note.split(":", 1)[1].split("x", 1)[0].split("(")[0])
            return f"采集{raw_blk}"[:28] if raw_blk else "采集资源"
        if act == "hunt":
            raw_mob = normalize_item_alias(str(res.get("target_mob") or ""))
            if not raw_mob and note.startswith("hunted:"):
                raw_mob = normalize_item_alias(note.split(":", 1)[1].split("x", 1)[0])
            return f"狩猎{raw_mob}"[:28] if raw_mob else "野外狩猎"
        if act == "attack":
            raw_mob = normalize_item_alias(str(res.get("target_mob") or ""))
            if not raw_mob and note.startswith("attacked:"):
                raw_mob = normalize_item_alias(note.split(":", 1)[1].split("x", 1)[0])
            return f"击败{raw_mob}"[:28] if raw_mob else "迎战敌怪"
        if act == "farm":
            return "耕作农田"
        if act == "interact":
            mode = str(res.get("mode") or "").strip().lower()
            if not mode and note.startswith("interact:"):
                parts = note.split(":")
                if len(parts) >= 2:
                    mode = parts[1].strip().lower()
            return _INTERACT_MILESTONE_LABELS.get(mode, "世界交互")
        if act == "chest":
            if res.get("mode") == "inspect" or note.startswith("chest:empty"):
                return ""
            return "整理营地箱子"
        if act == "shelter":
            return "离开掩体" if note == "shelter:exited" else "搭建避险掩体"
        if act == "give":
            return "分享物资"
        if act == "guard":
            return "护卫同行"
        if act == "follow":
            return "结伴同行"
        if act == "explore":
            return "外出探索"
        if act == "goto":
            return "长途赶路"
        return f"完成{act}"[:28]

    def record_direct_chat(self, text: str) -> None:
        """Record an outbound direct MC chat line into session recap highlights."""
        if not (self.plugin.snapshot.connected or self._session_started_at is not None):
            return
        clean = _sanitize_text(text, max_tokens=40)
        if not clean:
            return
        self._record_outbound_say(clean, self._now())
        self._append_chat_highlight(f"我:{clean[:44]}")

    def _is_player_spotted_suppressed(self, player: str, now: float) -> bool:
        key = str(player or "").strip().lower()
        if not key:
            return False
        last_spotted = self._player_spotted_at.get(key)
        if (
            last_spotted is not None
            and (now - last_spotted) < self.config.player_spotted_dedupe_seconds
        ):
            return True
        last_chat = self._player_last_chat_at.get(key)
        if (
            last_chat is not None
            and (now - last_chat) < self.config.player_recent_chat_suppress_seconds
        ):
            return True
        return False

    def _note_player_spotted(self, player: str, now: float) -> None:
        key = str(player or "").strip().lower()
        if not key:
            return
        self._player_spotted_at[key] = now
        if len(self._player_spotted_at) > 32:
            oldest = min(self._player_spotted_at, key=self._player_spotted_at.__getitem__)
            self._player_spotted_at.pop(oldest, None)

    def _note_player_chat(self, player: str, now: float) -> None:
        key = str(player or "").strip().lower()
        if not key:
            return
        self._player_last_chat_at[key] = now
        if len(self._player_last_chat_at) > 32:
            oldest = min(self._player_last_chat_at, key=self._player_last_chat_at.__getitem__)
            self._player_last_chat_at.pop(oldest, None)

    def _prune_recent_says(self, now: float) -> None:
        window = max(0.0, float(self.config.duplicate_say_window_seconds))
        cutoff = now - window
        while self._recent_says and self._recent_says[0][0] < cutoff:
            self._recent_says.popleft()

    def _is_duplicate_recent_say(self, candidate: str, now: float) -> bool:
        if not candidate:
            return False
        self._prune_recent_says(now)
        return any(_is_near_duplicate_say(candidate, prev) for _, prev in self._recent_says)

    def _record_outbound_say(self, text: str, now: float) -> None:
        if not text:
            return
        self._prune_recent_says(now)
        self._recent_says.append((now, text))

    def _record_turn_recap(
        self,
        *,
        chat_batch: list[tuple[str, str]] | None = None,
        event_batch: list[dict[str, Any]] | None = None,
        clean_say: str = "",
        action: str = "",
        action_ok: bool = False,
        outcome_note: str = "",
        last_res: dict[str, Any] | None = None,
    ) -> None:
        say_safe = _sanitize_text(clean_say, max_tokens=40) if clean_say else ""
        chats = list(chat_batch or ())
        if chats:
            last_idx = len(chats) - 1
            for idx, (player, msg) in enumerate(chats):
                speaker = _scrub_patterns(_clean_text(player))[:16] or "玩家"
                msg_clean = _scrub_patterns(_clean_text(msg))
                if not msg_clean:
                    continue
                if idx == last_idx and say_safe:
                    self._append_chat_highlight(f"{speaker}:{msg_clean[:34]}->{say_safe[:40]}")
                else:
                    self._append_chat_highlight(f"{speaker}:{msg_clean[:40]}")
        elif say_safe:
            self._append_chat_highlight(f"我:{say_safe[:44]}")

        if action_ok and action:
            goal_note = self._format_completed_action_milestone(action, outcome_note, last_res)
            if goal_note:
                self._append_milestone(goal_note)

        for ev in event_batch or ():
            etype = str(ev.get("event_type") or "")
            if etype == "mc_rare_find":
                block = _scrub_patterns(_clean_text(str(ev.get("block") or "")))[:32]
                note = f"发现{block}" if block else "发现稀有方块"
            elif etype == "mc_death":
                note = "意外阵亡"
            elif etype == "mc_health_alert":
                note = "血量告急"
            elif etype == "mc_low_food":
                raw_ev_food = ev.get("food")
                if raw_ev_food is None:
                    raw_ev_food = getattr(self.plugin.snapshot, "food", None)
                if (
                    isinstance(raw_ev_food, (int, float))
                    and not isinstance(raw_ev_food, bool)
                    and float(raw_ev_food) >= 16.0
                ):
                    note = ""
                else:
                    note = "食物告急"
            elif etype == "mc_creeper_alert":
                note = "遇到苦力怕预警"
            elif etype == "mc_combat_retreat":
                note = "残血后撤回血"
            else:
                note = ""
            if note:
                self._append_milestone(note)

    def build_session_recap(
        self, *, now: float | None = None, reason: str = "disconnect"
    ) -> dict[str, Any] | None:
        """Build a bounded, sanitized MC session recap payload or return None if trivial."""
        if self._session_recap_flushed:
            return None
        now_ts = self._now() if now is None else float(now)
        started_at = now_ts if self._session_started_at is None else float(self._session_started_at)
        elapsed = max(0.0, now_ts - started_at)
        if (
            not self._session_chat_highlights
            and not self._session_milestones
            and (not self._session_players or elapsed < 60.0)
        ):
            return None

        mins = max(1, round(elapsed / 60.0))
        stage = self.current_progression_stage(self.plugin.snapshot)
        stage_label = _PROGRESSION_STAGE_LABELS.get(stage, stage)

        def _format_summary(players: Sequence[str], chats: Sequence[str]) -> str:
            if players:
                header = f"MC游玩小记（{mins}分钟，{stage_label}，同服: {'、'.join(players)}）"
            else:
                header = f"MC游玩小记（{mins}分钟，{stage_label}）"
            body_parts: list[str] = []
            if chats:
                body_parts.append(f"聊了「{' / '.join(chats)}」")
            if self._session_milestones:
                body_parts.append(f"见闻: {'、'.join(self._session_milestones)}")
            raw = f"{header}：{'；'.join(body_parts)}" if body_parts else header
            cleaned = _COLLAPSE_WS_RE.sub(" ", _scrub_patterns(_clean_text(raw))).strip()
            return cleaned

        summary = _format_summary(self._session_players, self._session_chat_highlights)
        if len(summary) > 240:
            summary = _format_summary(self._session_players[:4], self._session_chat_highlights[-4:])
        if len(summary) > 240:
            summary = summary[:239].rstrip() + "…"

        # Public-safe Chinese patrol_summary: NEVER includes private player chat text.
        patrol_header = (
            f"MC联机游玩{mins}分钟（{stage_label}）"
            if self._session_players
            else f"MC独自游玩{mins}分钟（{stage_label}）"
        )
        raw_patrol = (
            f"{patrol_header}：{'、'.join(self._session_milestones[:5])}"
            if self._session_milestones
            else patrol_header
        )
        patrol_summary = _COLLAPSE_WS_RE.sub(" ", _scrub_patterns(_clean_text(raw_patrol))).strip()
        if len(patrol_summary) > 120:
            patrol_summary = patrol_summary[:119].rstrip() + "…"

        clock_ts = float(self.plugin.clock())
        valid_clock_ts = clock_ts if math.isfinite(clock_ts) and clock_ts >= 0 else time.time()
        wall_ts = self._recap.session_started_wall_ts
        if started_at >= 1_000_000_000:
            started_wall = started_at
        elif (
            wall_ts is not None
            and isinstance(wall_ts, (int, float))
            and math.isfinite(float(wall_ts))
            and float(wall_ts) >= 0
        ):
            started_wall = float(wall_ts)
        else:
            started_wall = max(0.0, valid_clock_ts - elapsed)
        date_ts = started_wall if started_wall >= 1_000_000_000 else valid_clock_ts
        local_date = datetime.fromtimestamp(date_ts, tz=_SHANGHAI_TZ).strftime("%Y-%m-%d")
        started_int = int(started_wall)
        business_key = f"mc-recap:{started_int}"
        topic = f"MC游玩:{local_date}:{started_int}"[:80]
        tags = list(
            dict.fromkeys(t for t in ("minecraft", "MC游玩", *self._session_players[:2]) if t)
        )
        clean_reason = _sanitize_text(reason, max_tokens=16)[:32] or "disconnect"
        payload = {
            "duration_minutes": mins,
            "progression_stage": stage,
            "stage_label": stage_label,
            "players": list(self._session_players),
            "chat_count": len(self._session_chat_highlights),
            "milestone_count": len(self._session_milestones),
            "milestones": list(self._session_milestones),
            "reason": clean_reason,
            "summary": summary,
            "patrol_summary": patrol_summary,
        }
        return {
            "summary": summary,
            "patrol_summary": patrol_summary,
            "business_key": business_key,
            "topic": topic,
            "tags": tags,
            "payload": payload,
        }

    def prepare_session_recap(self, *, reason: str = "disconnect") -> dict[str, Any] | None:
        """Build recap, update persisted progression brief, and clear session recap buffers."""
        recap = self.build_session_recap(reason=reason)
        self._session_recap_flushed = True
        self._session_started_at = None
        self._recap.session_started_wall_ts = None
        self._session_players.clear()
        self._session_chat_highlights.clear()
        self._session_milestones.clear()
        self._recap.session_stage = ""
        if recap is None:
            return None
        self._progression.last_session_summary = recap["patrol_summary"]
        self._progression.last_session_at = round(float(self.plugin.clock()), 1)
        recap_stage = str(recap["payload"].get("progression_stage") or "")
        if recap_stage in _PROGRESSION_STAGE_ORDER:
            self._progression.progression_stage = recap_stage
        self._schedule_progression_save()
        return recap

    async def emit_prepared_session_recap(
        self, recap: dict[str, Any] | None, *, reason: str = "disconnect"
    ) -> bool:
        """Emit a previously prepared session recap world event."""
        if recap is None or not self.plugin.client.connected:
            return False
        try:
            await self.plugin._emit_world_event_safe(
                "mc_session_recap",
                recap["payload"],
                importance="normal",
                business_key=recap["business_key"],
                summary=recap["summary"],
                owner_recap=True,
                chronicle_topic=recap["topic"],
                chronicle_tags=recap["tags"],
            )
            return True
        except Exception as exc:
            log.warning("event=mc_session_recap_emit_failed reason=%s err=%s", reason, exc)
            return False

    async def flush_session_recap(self, *, reason: str = "disconnect") -> bool:
        """Emit session recap world event once and clear session recap buffers."""
        recap = self.prepare_session_recap(reason=reason)
        return await self.emit_prepared_session_recap(recap, reason=reason)

    def on_state_change(self) -> None:
        """Notify the loop of enabled/paused/bridge state transitions."""
        now_ready = self.is_ready()
        if not self._prev_ready and now_ready:
            self._last_decision_at = self._now()
        self._prev_ready = now_ready
        self._wake()

    def on_snapshot(self, snap: Any, *, already_observed: bool = False) -> None:
        """Handle snapshot updates: clear turns on disconnect and wake on connect."""
        connected = bool(getattr(snap, "connected", False))
        if (self._prev_connected and not connected) or (not connected and self.recent_turns):
            self.on_disconnect()
            return
        self._prev_connected = connected
        if not already_observed:
            self.observe_snapshot(snap)
        if getattr(snap, "combat_mode", "evade") == "guard":
            self._evade_backoff_active = False
            self._evade_noop_streak = 0
        now_ready = self.is_ready()
        if not self._prev_ready and now_ready:
            self._last_decision_at = self._now()
        self._prev_ready = now_ready
        self._wake()

    def on_milestone(self, event_type: str, event_data: dict[str, Any] | None = None) -> None:
        """Queue sanitized player chat or world milestone wakes."""
        if not self.plugin.enable_brain:
            return
        etype = _sanitize_text(str(event_type or ""), max_tokens=16)
        data = dict(event_data) if isinstance(event_data, dict) else {}

        if etype == "mc_player_chat":
            raw_player = str(data.get("player") or data.get("username") or "").strip()
            clean_player = _clean_text(raw_player)
            if not _PLAYER_NAME_RE.fullmatch(clean_player):
                clean_player = _sanitize_text(clean_player, max_tokens=10)[:16]
            raw_msg = str(data.get("message") or data.get("text") or "").strip()
            clean_msg = _sanitize_text(raw_msg, max_tokens=60)
            if not clean_msg:
                return
            now = self._now()
            self._note_player_chat(clean_player, now)
            self._pending_chats.append((clean_player, clean_msg))
            if len(self._pending_chats) > 6:
                self._pending_chats = self._pending_chats[-6:]
            if self._chat_first_at is None:
                self._chat_first_at = now
            max_coalesce = self._chat_first_at + max(self.config.chat_debounce_seconds * 2.5, 0.05)
            self._chat_ready_at = min(
                max_coalesce, now + max(0.0, self.config.chat_debounce_seconds)
            )
            self._wake()
            return

        if etype in _HANDLED_MILESTONE_EVENTS:
            if etype == "mc_low_food":
                raw_lf_food = data.get("food")
                if not isinstance(raw_lf_food, (int, float)) or isinstance(raw_lf_food, bool):
                    raw_lf_food = getattr(self.plugin.snapshot, "food", None)
                if (
                    isinstance(raw_lf_food, (int, float))
                    and not isinstance(raw_lf_food, bool)
                    and math.isfinite(float(raw_lf_food))
                    and float(raw_lf_food) >= 16.0
                ):
                    return
            if etype == "mc_death":
                self.reset_on_death()
                if data.get("pos") is not None:
                    death_dim = normalize_dimension(data.get("dimension"))
                    cave_entry_pos = self._resolve_underground_cave_entry(
                        data.get("pos"), death_dim
                    )
                    if self.record_waypoint(
                        "last_death",
                        data.get("pos"),
                        dimension=death_dim,
                        entry_pos=cave_entry_pos,
                        via="cave_entry" if cave_entry_pos else "",
                        despawn_at=float(self.plugin.clock()) + _DEATH_DESPAWN_SECONDS,
                    ):
                        self._schedule_waypoints_save()
            elif etype == "mc_rare_find" and data.get("pos") is not None and data.get("block"):
                clean_blk = re.sub(r"[^a-z0-9_]", "_", str(data.get("block") or "").lower())[:24]
                rare_dim = normalize_dimension(data.get("dimension"))
                cave_entry_pos = self._resolve_underground_cave_entry(data.get("pos"), rare_dim)
                if clean_blk and self.record_waypoint(
                    f"rare_{clean_blk}",
                    data.get("pos"),
                    dimension=rare_dim,
                    entry_pos=cave_entry_pos,
                    via="cave_entry" if cave_entry_pos else "",
                ):
                    self._schedule_waypoints_save()
            sanitized: dict[str, Any] = {"event_type": etype}
            raw_ev_player = data.get("player") or data.get("username")
            if raw_ev_player:
                sanitized["player"] = _sanitize_text(str(raw_ev_player), max_tokens=10)[:16]
            if etype == "mc_player_spotted" and self._is_player_spotted_suppressed(
                str(sanitized.get("player") or ""), self._now()
            ):
                self._last_reason = "suppressed:mc_player_spotted"
                return
            if data.get("block"):
                sanitized["block"] = _sanitize_text(str(data["block"]), max_tokens=16)[:48]
            if data.get("dimension"):
                sanitized["dimension"] = normalize_dimension(data["dimension"])
            if data.get("activity"):
                sanitized["activity"] = _sanitize_text(str(data["activity"]), max_tokens=16)
            raw_hp = data.get("health")
            if isinstance(raw_hp, (int, float)) and not isinstance(raw_hp, bool):
                fhp = float(raw_hp)
                if math.isfinite(fhp):
                    sanitized["health"] = fhp
            raw_food = data.get("food")
            if isinstance(raw_food, (int, float)) and not isinstance(raw_food, bool):
                ffood = float(raw_food)
                if math.isfinite(ffood):
                    sanitized["food"] = ffood
            raw_safe_food = data.get("safe_food_count")
            if (
                isinstance(raw_safe_food, int)
                and not isinstance(raw_safe_food, bool)
                and raw_safe_food >= 0
            ):
                sanitized["safe_food_count"] = raw_safe_food
            raw_dist = data.get("distance")
            if isinstance(raw_dist, (int, float)) and not isinstance(raw_dist, bool):
                fdist = float(raw_dist)
                if math.isfinite(fdist) and fdist >= 0:
                    sanitized["distance"] = round(fdist, 1)
            raw_resume_hp = data.get("resume_health")
            if (
                isinstance(raw_resume_hp, int)
                and not isinstance(raw_resume_hp, bool)
                and raw_resume_hp >= 0
            ):
                sanitized["resume_health"] = raw_resume_hp
            if data.get("combat_mode") in ("evade", "guard"):
                sanitized["combat_mode"] = data["combat_mode"]
            if data.get("action"):
                sanitized["action"] = _sanitize_text(str(data["action"]), max_tokens=12)[:32]
            if data.get("reason"):
                sanitized["reason"] = _sanitize_text(str(data["reason"]), max_tokens=12)[:32]
            self._pending_events.append(sanitized)
            if len(self._pending_events) > 5:
                self._pending_events = self._pending_events[-5:]
            self._wake()

    def _next_trigger(self, now: float) -> tuple[str | None, float]:
        if self._pending_chats:
            ready_at = self._chat_ready_at if self._chat_ready_at is not None else now
            cooldown_at = self._last_chat_handled_at + self.config.chat_cooldown_seconds
            target_at = max(ready_at, cooldown_at)
            if now >= target_at:
                return "player_chat", 0.0
            return None, max(0.0, target_at - now)
        if self._pending_events:
            target_at = self._last_event_handled_at + self.config.event_cooldown_seconds
            if now >= target_at:
                return "milestone_event", 0.0
            return None, max(0.0, target_at - now)
        snap = self.plugin.snapshot
        interval = self._compute_cruise_interval(snap, now)
        target_at = max(
            self._last_decision_at + max(0.01, interval),
            self._unavailable_backoff_until,
        )
        if now >= target_at:
            return "cruise", 0.0
        return None, max(0.0, target_at - now)

    async def step_once(self, trigger: str | None = None) -> str:
        """Deterministically run a single due (or explicit) brain cycle for local simulation."""
        if not self.is_ready():
            return "not_ready"
        effective = trigger
        if effective is None:
            effective, _ = self._next_trigger(self._now())
            if effective is None:
                return "idle"
        await self._execute_cycle(effective)
        return effective

    async def _run_loop(self) -> None:
        try:
            while not self._stop_requested:
                seq = self._wake_seq
                if not self.is_ready():
                    if self._wake_seq != seq:
                        continue
                    self._wake_event.clear()
                    if self._wake_seq != seq or self.is_ready() or self._stop_requested:
                        continue
                    await self._wake_event.wait()
                    continue

                now = self._now()
                trigger, wait_seconds = self._next_trigger(now)

                if trigger is not None:
                    await self._execute_cycle(trigger)
                    continue

                if self._wake_seq != seq:
                    continue
                self._wake_event.clear()
                if self._wake_seq != seq or self._stop_requested:
                    continue
                try:
                    await asyncio.wait_for(self._wake_event.wait(), timeout=wait_seconds)
                except TimeoutError:
                    pass
        except asyncio.CancelledError:
            raise

    def _pop_trigger_batch(
        self, trigger: str, now: float
    ) -> tuple[list[tuple[str, str]], list[dict[str, Any]], str]:
        chat_batch: list[tuple[str, str]] = []
        event_batch: list[dict[str, Any]] = []
        speaking_player = ""
        if trigger == "player_chat":
            chat_batch = list(self._pending_chats)
            self._pending_chats.clear()
            self._chat_first_at = None
            self._chat_ready_at = None
            speaking_player = next((p for p, _ in reversed(chat_batch) if p), "")
            if chat_batch:
                self._last_chat_handled_at = now
        elif trigger == "milestone_event":
            event_batch = list(self._pending_events)
            self._pending_events.clear()
            speaking_player = next(
                (str(ev.get("player") or "") for ev in reversed(event_batch) if ev.get("player")),
                "",
            )
            if event_batch:
                self._last_event_handled_at = now
        return chat_batch, event_batch, speaking_player

    async def _execute_cycle(self, trigger: str) -> None:
        async with self._decision_lock:
            if not self.is_ready():
                return
            now = self._now()
            snap = self.plugin.snapshot
            chat_batch, event_batch, speaking_player = self._pop_trigger_batch(trigger, now)
            if trigger == "player_chat" and not chat_batch:
                return
            if trigger == "milestone_event" and not event_batch:
                return

            self._cycle_busy = True
            try:
                await self._execute_cycle_body(
                    trigger=trigger,
                    now=now,
                    snap=snap,
                    chat_batch=chat_batch,
                    event_batch=event_batch,
                    speaking_player=speaking_player,
                )
            finally:
                self._cycle_busy = False

    async def _execute_cycle_body(
        self,
        *,
        trigger: str,
        now: float,
        snap: Any,
        chat_batch: list[tuple[str, str]],
        event_batch: list[dict[str, Any]],
        speaking_player: str,
    ) -> None:
        if trigger == "milestone_event":
            filtered_events: list[dict[str, Any]] = []
            seen_spotted: set[str] = set()
            had_suppressed_spotted = False
            for ev in event_batch:
                if ev.get("event_type") == "mc_player_spotted":
                    ev_player = str(ev.get("player") or "").strip()
                    ev_key = ev_player.lower()
                    if (ev_key and ev_key in seen_spotted) or (
                        self._is_player_spotted_suppressed(ev_player, now)
                    ):
                        had_suppressed_spotted = True
                        continue
                    if ev_key:
                        seen_spotted.add(ev_key)
                filtered_events.append(ev)
            event_batch = filtered_events
            if not event_batch:
                if had_suppressed_spotted:
                    self._last_reason = "suppressed:mc_player_spotted"
                return
            speaking_player = next(
                (str(ev.get("player") or "") for ev in reversed(event_batch) if ev.get("player")),
                "",
            )
            for ev_key in seen_spotted:
                self._note_player_spotted(ev_key, now)
            if await self._try_fast_survival_milestone(event_batch=event_batch, snap=snap, now=now):
                return

        threat_recheck = self._threat_interrupt_pending
        threat_mob = self._last_threat_mob

        if trigger == "cruise":
            if await self._try_sheltered_night_hold(snap=snap, threat_recheck=threat_recheck):
                self._last_decision_at = now
                self._first_cruise_pending = False
                return
            if await self._try_fast_goto_relay_continue(
                snap=snap, now=now, threat_recheck=threat_recheck
            ):
                self._last_decision_at = now
                self._first_cruise_pending = False
                return
            if await self._try_fast_drop_junk(snap=snap, now=now, threat_recheck=threat_recheck):
                self._last_decision_at = now
                self._first_cruise_pending = False
                return

        unavailable_reason = await self._check_budget_and_rate(now, trigger=trigger)
        if unavailable_reason is not None:
            if trigger == "cruise":
                self._unavailable_backoff_until = now + min(
                    15.0, max(1.0, float(self.config.recovery_step_interval_seconds) / 2.0)
                )
            await self._handle_unavailable(
                chat_batch=chat_batch,
                snap=snap,
                speaking_player=speaking_player,
                reason=unavailable_reason,
            )
            return

        screen_status, screen_reason, screen_parsed = await self._screen_if_needed(
            trigger=trigger, snap=snap, chat_batch=chat_batch, event_batch=event_batch
        )
        if screen_status == "blocked":
            self.screen_blocked_count += 1
            self._last_decision_at = now
            self._last_reason = (
                "screen_blocked"
                if screen_reason == "passed_false"
                else f"screen_blocked:{screen_reason}"[:60]
            )
            log.warning(
                "event=mc_brain_screen_blocked trigger=%s reason=%s count=%d",
                trigger,
                screen_reason,
                self.screen_blocked_count,
            )
            await self._push_status_safe()
            return
        if screen_status == "transient":
            if trigger == "cruise":
                self._unavailable_backoff_until = now + min(
                    15.0, max(1.0, float(self.config.recovery_step_interval_seconds) / 2.0)
                )
            await self._handle_unavailable(
                chat_batch=chat_batch,
                snap=snap,
                speaking_player=speaking_player,
                reason=screen_reason,
            )
            return

        routing_hint: dict[str, Any] | None = None
        if trigger == "cruise":
            cruise_outcome, routing_hint = await self._route_cruise_decision(
                screen_parsed,
                snap=snap,
                threat_recheck=threat_recheck,
                threat_mob=threat_mob,
            )
            if cruise_outcome in ("skip", "handled"):
                self._last_decision_at = now
                self._first_cruise_pending = False
                self._recovery_retry_pending = False
                self._threat_interrupt_pending = False
                self._last_threat_mob = ""
                if cruise_outcome == "handled":
                    self._post_death_recovery_pending = False
                return
        elif trigger == "player_chat":
            chat_outcome, routing_hint = await self._route_chat_intent(
                screen_parsed,
                snap=snap,
                chat_batch=chat_batch,
                speaking_player=speaking_player,
            )
            if chat_outcome == "handled":
                return

        gen_payload = self._build_generate_payload(
            trigger=trigger,
            snap=snap,
            chat_batch=chat_batch,
            event_batch=event_batch,
            routing_hint=routing_hint,
        )
        call_bucket = (
            self._urgent_call_times
            if trigger in ("player_chat", "milestone_event")
            else self._call_times
        )
        call_bucket.append(now)
        try:
            raw_out = await self.plugin.client.ai_generate(
                "mc.play",
                gen_payload,
                task_instruction=MC_PLAY_TASK_INSTRUCTION,
                response_schema=MC_PLAY_RESPONSE_SCHEMA,
                budget_lane="proactive",
            )
        except PluginRpcError as exc:
            if trigger == "cruise":
                self._unavailable_backoff_until = now + min(
                    15.0, max(1.0, float(self.config.recovery_step_interval_seconds) / 2.0)
                )
            await self._handle_unavailable(
                chat_batch=chat_batch,
                snap=snap,
                speaking_player=speaking_player,
                reason=exc.code,
            )
            return

        try:
            parsed = json.loads(_strip_json_fences(str(raw_out or "")))
            decision = McBrainDecision.model_validate(parsed)
        except (ValueError, TypeError, ValidationError) as exc:
            log.warning("event=mc_brain_invalid_decision trigger=%s err=%s", trigger, exc)
            self._last_decision_at = now
            self._chain_next_step = False
            self._recovery_retry_pending = True
            self._last_reason = "invalid_decision"
            await self._push_status_safe()
            return

        self._consecutive_cruise_skips = 0
        self._unavailable_backoff_until = 0.0
        self._last_decision_at = now
        if trigger != "player_chat" or decision.action != "none":
            self._first_cruise_pending = False
            self._recovery_retry_pending = False
            self._threat_interrupt_pending = False
            self._last_threat_mob = ""
            self._post_death_recovery_pending = False

        input_summary = (
            "; ".join(f"{p}:{m}" for p, m in chat_batch)
            if chat_batch
            else ",".join(str(ev.get("event_type") or "") for ev in event_batch)
            if event_batch
            else "cruise"
        )
        await self._apply_decision(
            decision,
            snap=snap,
            speaking_player=speaking_player,
            trigger=trigger,
            input_summary=input_summary,
            chat_batch=chat_batch,
            event_batch=event_batch,
        )
