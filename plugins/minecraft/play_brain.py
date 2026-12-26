"""Real-time Layer 2 Minecraft play brain with mandatory kernel security audit."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections import deque
from typing import TYPE_CHECKING, Any

from .play_brain_actions import _PlayBrainActionsMixin
from .play_brain_camp import _PlayBrainCampMixin
from .play_brain_cruise import _PlayBrainCruiseMixin
from .play_brain_loop import _PlayBrainLoopMixin
from .play_brain_models import (
    _ACTION_LOG_LIMIT,
    _AUTOMATION_STRATEGY_STATE_KEY,
    _MAX_PENDING_BUILD_IDEAS,
    MC_PLAY_ALLOWED_ACTIONS,
    MC_PLAY_RESPONSE_SCHEMA,
    MC_PLAY_TASK_INSTRUCTION,
    CampMemory,
    DailyRecapState,
    FailureTracker,
    McBrainConfig,
    McBrainDecision,
    NavigationState,
    ParsedNearbyEntity,
    ProgressionState,
    RecapBuffer,
    ShelterState,
    _parse_nearby_entity,
    _sanitize_text,
    normalize_dimension,
    sanitize_macro_strategy,
)
from .play_brain_objectives import SurvivalObjective
from .play_brain_progression import _PlayBrainProgressionMixin, _stage_rank
from .play_brain_recap import _PlayBrainRecapMixin
from .play_brain_tasks import _PlayBrainTasksMixin
from .play_brain_watch import ProgressWatch

if TYPE_CHECKING:
    from .plugin_main import MinecraftPlugin

__all__ = [
    "_AUTOMATION_STRATEGY_STATE_KEY",
    "MC_PLAY_ALLOWED_ACTIONS",
    "MC_PLAY_RESPONSE_SCHEMA",
    "MC_PLAY_TASK_INSTRUCTION",
    "CampMemory",
    "DailyRecapState",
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
    "_stage_rank",
    "normalize_dimension",
    "sanitize_macro_strategy",
]

log = logging.getLogger("hakimi_plugin_minecraft")
_STALE_PRE_DEATH_EVENTS = frozenset(
    {"mc_health_alert", "mc_creeper_alert", "mc_combat_retreat", "mc_low_food"}
)


class McPlayBrain(
    _PlayBrainTasksMixin,
    _PlayBrainCampMixin,
    _PlayBrainProgressionMixin,
    _PlayBrainRecapMixin,
    _PlayBrainLoopMixin,
    _PlayBrainCruiseMixin,
    _PlayBrainActionsMixin,
):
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

        self._objective = SurvivalObjective()
        self.watch = ProgressWatch()
        self._death_epoch = 0
        self._vital_wait: tuple[tuple[float, float, int | None], float] | None = None
        self._progression_lock = asyncio.Lock()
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
        self._self_memories: list[str] = []
        self._self_memory_boot_loaded: bool = False
        self._self_memory_queried_players: set[str] = set()
        self._macro_strategy_raw: dict[str, Any] | str | None = None
        self._macro_strategy_fetched: bool = False
        self._macro_strategy_fetched_at: float = -1e9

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
        self._death_epoch += 1
        self._vital_wait = None
        self._objective.interrupt(death=True)
        self.watch = ProgressWatch(excluded=True)
        self._schedule_progression_save()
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
            "survival_task": self._objective.summary(self.plugin.snapshot, self.plugin.clock()),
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
        if self.watch.finish(self.plugin.clock()):
            self._schedule_progression_save()
            if self.watch.history and self.watch.history.count >= 2:
                self._last_reason = f"连续 {self.watch.history.count} 次单人上线位置和物品未变化"
        self._death_epoch += 1  # also invalidate pending replies from a disconnected session
        self._vital_wait = None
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
        self._self_memories.clear()
        self._self_memory_boot_loaded = False
        self._self_memory_queried_players.clear()
        self._macro_strategy_fetched = False
        self._macro_strategy_fetched_at = -1e9
        self._consecutive_cruise_skips = 0
        self._first_cruise_pending = True
        self._last_turn_snapshot = None
        self._chat_first_at = None
        self._chat_ready_at = None
        self._prev_connected = False
        self._prev_ready = False
        self._wake()
