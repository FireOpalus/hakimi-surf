"""Models, constants, prompt instructions, and text sanitization helpers for `McPlayBrain`."""

from __future__ import annotations

import math
import re
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from hakimi_plugin_sdk.mc_common import (
    _COLLAPSE_WS_RE,
    BLOCK_TYPE_RE,
    FARM_MODES,
    INTERACT_MODES,
    ITEM_NAME_RE,
    MINE_MODES,
    PLAYER_ID_RE,
    PROGRESSION_STAGE_LABELS,
    PROGRESSION_STAGE_ORDER,
    SMELT_MODES,
    DecisionMode,
    clean_mc_text,
    normalize_dimension,
    normalize_item_alias,
    sanitize_mc_text,
    scrub_mc_patterns,
    strip_control_chars,
)

from .play_brain_prompts import (
    _ALL_DECISION_MODES,
    _CHAT_DETAIL_HINTS,
    _LOCAL_EVADE_KEYWORDS,
    _LOCAL_FOLLOW_KEYWORDS,
    _LOCAL_GREETING_KEYWORDS,
    _LOCAL_GUARD_KEYWORDS,
    _LOCAL_STOP_KEYWORDS,
    _MACRO_STRATEGY_MAX_CHARS,
    _MACRO_STRATEGY_MAX_MATERIALS,
    _MACRO_STRATEGY_MAX_STEPS,
    _SAY_DEDUPE_STRIP_RE,
    _TARGET_Y_UNSET,
    MC_PLAY_ALLOWED_ACTIONS,
    MC_PLAY_RESPONSE_SCHEMA,
    MC_PLAY_TASK_INSTRUCTION,
    _is_near_duplicate_say,
    _normalize_say_for_dedupe,
    _sanitize_chat_say,
    _strip_json_fences,
    sanitize_macro_strategy,
)

_BLOCK_TYPE_RE = BLOCK_TYPE_RE
_FARM_MODES = FARM_MODES
_INTERACT_MODES = INTERACT_MODES
_ITEM_NAME_RE = ITEM_NAME_RE
_MINE_MODES = MINE_MODES
_PLAYER_NAME_RE = PLAYER_ID_RE
_PROGRESSION_STAGE_LABELS = PROGRESSION_STAGE_LABELS
_PROGRESSION_STAGE_ORDER = PROGRESSION_STAGE_ORDER
_SMELT_MODES = SMELT_MODES
_clean_text = clean_mc_text
_sanitize_text = sanitize_mc_text
_scrub_patterns = scrub_mc_patterns
_strip_control_chars = strip_control_chars
normalize_item_alias = normalize_item_alias


_MC_CRUISE_GATE_TEMPLATE = "mc_cruise_gate"
_MC_CHAT_INTENT_TEMPLATE = "mc_chat_intent"

_HANDLED_MILESTONE_EVENTS = frozenset(
    {
        "mc_health_alert",
        "mc_death",
        "mc_rare_find",
        "mc_player_spotted",
        "mc_low_food",
        "mc_creeper_alert",
        "mc_combat_retreat",
    }
)
_FAST_SURVIVAL_MILESTONES = frozenset({"mc_low_food", "mc_creeper_alert", "mc_combat_retreat"})
_EVADE_FAST_MILESTONES = frozenset({"mc_health_alert", "mc_death"})
_HUNTABLE_MOBS = frozenset({"cow", "pig", "sheep", "chicken", "rabbit", "mooshroom"})
_COOKABLE_RAW_FOODS = frozenset(
    {"beef", "porkchop", "mutton", "chicken", "rabbit", "cod", "salmon", "potato", "kelp"}
)
_RAW_SAFE_FOODS = frozenset(
    {"beef", "porkchop", "mutton", "rabbit", "cod", "salmon", "potato", "tropical_fish"}
)
_READY_SAFE_FOODS = frozenset(
    {
        "bread",
        "cooked_beef",
        "cooked_porkchop",
        "cooked_mutton",
        "cooked_chicken",
        "cooked_rabbit",
        "cooked_cod",
        "cooked_salmon",
        "baked_potato",
        "apple",
        "golden_apple",
        "enchanted_golden_apple",
        "carrot",
        "golden_carrot",
        "melon_slice",
        "sweet_berries",
        "glow_berries",
        "pumpkin_pie",
        "cookie",
        "beetroot",
        "beetroot_soup",
        "mushroom_stew",
        "rabbit_stew",
        "dried_kelp",
        "honey_bottle",
    }
)
_ALL_SAFE_FOODS = _READY_SAFE_FOODS | _RAW_SAFE_FOODS
_HOSTILE_ENTITY_TOKENS = (
    "zombie",
    "zombie_villager",
    "skeleton",
    "wither_skeleton",
    "creeper",
    "spider",
    "cave_spider",
    "enderman",
    "witch",
    "pillager",
    "vindicator",
    "evoker",
    "ravager",
    "drowned",
    "husk",
    "stray",
    "phantom",
    "blaze",
    "ghast",
    "hoglin",
    "zoglin",
    "piglin",
    "piglin_brute",
    "slime",
    "magma_cube",
    "warden",
    "breeze",
    "bogged",
    "creaking",
    "silverfish",
    "endermite",
    "shulker",
    "guardian",
    "elder_guardian",
    "ender_dragon",
    "wither",
    "vex",
)
_ATTACKABLE_HOSTILE_MOBS = frozenset(_HOSTILE_ENTITY_TOKENS)
_RANGED_HOSTILE_MOBS = frozenset(
    {
        "skeleton",
        "stray",
        "bogged",
        "witch",
        "pillager",
        "evoker",
        "blaze",
        "ghast",
        "guardian",
        "elder_guardian",
        "shulker",
        "breeze",
    }
)
_AERIAL_HOSTILE_MOBS = frozenset({"phantom", "ghast", "blaze", "vex", "ender_dragon", "wither"})
_ENTITY_DIST_TAG_RE = re.compile(r"^(\d+(?:\.\d+)?)m$")
_ENTITY_UP_TAG_RE = re.compile(r"^(?:up\+?|\+)(\d+)$")
_ENTITY_DOWN_TAG_RE = re.compile(r"^(?:down-?|-)(\d+)$")
_CHAINABLE_ACTIONS = frozenset(
    {
        "gather",
        "mine",
        "craft",
        "acquire",
        "smelt",
        "hunt",
        "attack",
        "farm",
        "interact",
        "place",
        "chest",
        "drop_junk",
        "sleep",
        "goto",
    }
)
_WAYPOINTS_STATE_KEY = "mc_waypoints"
_CAMP_MEMORY_STATE_KEY = "mc_camp_memory"
_PROGRESSION_STATE_KEY = "mc_progression_state"
_AUTOMATION_STRATEGY_STATE_KEY = "automation_strategy_v1"
_MAX_WAYPOINTS = 24
_MAX_CHEST_RECORDS = 8
_MAX_PENDING_BUILD_IDEAS = 5
_ACTION_LOG_LIMIT = 30
_MILESTONE_WORTHY_STAGES: frozenset[str] = frozenset(
    {"stone", "iron", "shelter_camp", "diamond", "nether_prep", "nether", "end_prep", "end_boss"}
)
_ROUTINE_RECAP_ACTIONS: frozenset[str] = frozenset(
    {"observe", "look_signs", "place", "drop_junk", "evade", "sleep", "stay", "none", "idle"}
)
_ROUTINE_DAILY_MILESTONES: frozenset[str] = frozenset(
    {
        "食物告急",
        "血量告急",
        "残血后撤回血",
        "搭建避险掩体",
        "离开掩体",
        "外出探索",
        "长途赶路",
        "遇到苦力怕预警",
    }
)
_MAX_DAILY_RECAP_PLAYERS = 8
_MAX_DAILY_RECAP_CHATS = 8
_MAX_DAILY_RECAP_MILESTONES = 12
_DAILY_RECAP_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_WAYPOINT_NAME_RE = re.compile(r"^[a-z0-9_]{1,32}$")
_PINNED_WAYPOINTS = frozenset(
    {"home", "camp_bed", "bedroom", "last_death", "chest", "furnace", "workbench", "farm"}
)
_CAMP_STATION_PROTECT_RADIUS = 40.0
_RARE_IRON_PICK_BLOCKS = frozenset(
    {
        "diamond_ore",
        "deepslate_diamond_ore",
        "emerald_ore",
        "deepslate_emerald_ore",
        "gold_ore",
        "deepslate_gold_ore",
        "redstone_ore",
        "deepslate_redstone_ore",
    }
)
_RARE_DIAMOND_PICK_BLOCKS = frozenset({"obsidian", "ancient_debris"})
_THREAT_INTERRUPT_REASONS = frozenset(
    {
        "interrupted_by_threat",
        "interrupted_by_damage",
        "interrupted_by_hazard",
        "interrupted_by_low_health",
    }
)
_SHELTER_BLOCKED_REASONS = frozenset(
    {
        "sheltered_no_space",
        "in_shelter",
        "no_place_space",
    }
)
_PARTIAL_PROGRESS_REASONS = frozenset(
    {
        "goto_partial_progress",
        "partial_progress",
        "time_budget_reached",
        "step_limit_reached",
        "partial_gather",
        "smelt_timeout",
    }
)
_GOTO_RELAY_PLAN_PREFIX = "继续分段前往("
_DEATH_DESPAWN_SECONDS = 300.0
_HOME_BED_OVERWRITE_RADIUS = 32.0

_TRANSIENT_AI_ERRORS = frozenset(
    {
        "budget_exhausted",
        "budget_hard_stop",
        "budget_check_failed",
        "ai_unavailable",
        "ai_backpressure",
        "ai_screen_failed",
        "ai_generate_failed",
        "vertex_unavailable",
        "gemini_circuit_open",
        "plugin_rpc_timeout",
        "plugin_disconnected",
        "node_disconnected",
        "node_not_dispatched",
        "module_disabled",
        "kernel_rpc_failed",
        "generation_incomplete",
        "timeout",
        "upstream_timeout",
    }
)


def _is_transient_ai_error(code: str) -> bool:
    norm = str(code or "").strip().lower()
    if norm in _TRANSIENT_AI_ERRORS:
        return True
    return any(
        tok in norm for tok in ("timeout", "unavailable", "budget", "disconnected", "circuit")
    )


def _is_threat_interrupt_reason(reason: Any) -> bool:
    norm = str(reason or "").strip().lower()
    if not norm:
        return False
    return norm in _THREAT_INTERRUPT_REASONS or norm.startswith("interrupted_")


@dataclass(frozen=True, slots=True)
class ParsedNearbyEntity:
    """Structured view of a legacy or spatially tagged `nearby_entities` entry."""

    name: str
    dist_m: float | None = None
    dy: int | None = None
    blocked: bool = False
    neutral: bool = False
    fusing: bool = False

    @property
    def is_hostile(self) -> bool:
        if not self.name or self.neutral:
            return False
        return self.name in _ATTACKABLE_HOSTILE_MOBS or any(
            tok in self.name for tok in _HOSTILE_ENTITY_TOKENS
        )

    @property
    def is_creeper(self) -> bool:
        return "creeper" in self.name


def _parse_nearby_entity(raw: Any) -> ParsedNearbyEntity:
    """Parse legacy (`creeper`, `enderman(neutral)`) and tagged (`creeper(9m,blocked)`) entries."""
    text = str(raw or "").strip().lower()
    if not text:
        return ParsedNearbyEntity(name="")
    paren_idx = text.find("(")
    if paren_idx == -1:
        return ParsedNearbyEntity(name=normalize_item_alias(text))
    name = normalize_item_alias(text[:paren_idx].strip())
    inner = text[paren_idx + 1 :].strip()
    if inner.endswith(")"):
        inner = inner[:-1].strip()
    elif ")" in inner:
        inner = inner.split(")", 1)[0].strip()
    dist_m: float | None = None
    dy: int | None = None
    blocked = False
    neutral = False
    fusing = False
    for raw_tag in inner.split(","):
        tag = raw_tag.strip()
        if not tag:
            continue
        if tag == "neutral":
            neutral = True
            continue
        if tag == "blocked":
            blocked = True
            continue
        if tag == "fusing":
            fusing = True
            continue
        dist_match = _ENTITY_DIST_TAG_RE.fullmatch(tag)
        if dist_match is not None:
            parsed_dist = float(dist_match.group(1))
            if math.isfinite(parsed_dist):
                dist_m = parsed_dist
            continue
        up_match = _ENTITY_UP_TAG_RE.fullmatch(tag)
        if up_match is not None:
            dy = int(up_match.group(1))
            continue
        down_match = _ENTITY_DOWN_TAG_RE.fullmatch(tag)
        if down_match is not None:
            dy = -int(down_match.group(1))
            continue
    return ParsedNearbyEntity(
        name=name,
        dist_m=dist_m,
        dy=dy,
        blocked=blocked,
        neutral=neutral,
        fusing=fusing,
    )


def _is_immediate_hostile(ent: ParsedNearbyEntity) -> bool:
    """True when `ent` is an immediate unblocked threat rather than a distant or covered mob."""
    if not ent.is_hostile:
        return False
    if ent.fusing:
        return True
    aerial = ent.name in _AERIAL_HOSTILE_MOBS
    if ent.dist_m is None:
        if ent.blocked:
            return False
        if ent.dy is not None and abs(ent.dy) >= 4 and not aerial:
            return False
        return True
    if ent.dist_m < 5.0:
        return True
    if ent.blocked:
        return False
    ranged = ent.name in _RANGED_HOSTILE_MOBS
    if ent.dy is not None and abs(ent.dy) >= 4 and not ranged and not aerial:
        return False
    max_immediate_dist = 20.0 if aerial else (14.0 if ranged else 9.0)
    return ent.dist_m <= max_immediate_dist


def _is_creeper_guard_blocker(ent: ParsedNearbyEntity) -> bool:
    """Conservative creeper check for guard/fast-path safety: allow only when blocked and >= 8m."""
    if not ent.is_creeper:
        return False
    if ent.fusing or not ent.blocked:
        return True
    return ent.dist_m is None or ent.dist_m < 8.0


@dataclass
class NavigationState:
    """Spatial relay and surface/cave descent tracking for `McPlayBrain`."""

    goto_relay: dict[str, Any] | None = None
    last_surface_pos: tuple[float, float, float] | None = None
    last_surface_dim: str = ""
    underground_active: bool = False
    active_cave_entry: list[int] | None = None
    active_cave_dim: str = ""
    nav_interrupt_times: deque[tuple[float, str]] = field(default_factory=lambda: deque(maxlen=12))
    consecutive_explore_count: int = 0

    def reset_on_disconnect(self) -> None:
        self.goto_relay = None
        self.last_surface_pos = None
        self.last_surface_dim = ""
        self.underground_active = False
        self.active_cave_entry = None
        self.active_cave_dim = ""
        self.nav_interrupt_times.clear()
        self.consecutive_explore_count = 0

    def reset_on_death(self) -> None:
        self.goto_relay = None
        self.nav_interrupt_times.clear()
        self.consecutive_explore_count = 0

    def reset_on_dimension_change(self, new_dim: str) -> None:
        if self.goto_relay and normalize_dimension(self.goto_relay.get("dimension")) != new_dim:
            self.goto_relay = None
        if self.last_surface_dim and self.last_surface_dim != new_dim:
            self.last_surface_pos = None
            self.last_surface_dim = ""
            self.underground_active = False
            self.active_cave_entry = None
            self.active_cave_dim = ""
        if new_dim != "overworld":
            self.nav_interrupt_times.clear()


@dataclass
class FailureTracker:
    """Bounded consecutive/repeated action failure tracking."""

    consecutive_failures: int = 0
    last_failure_key: str = ""
    same_failure_streak: int = 0
    recent_failure_counts: dict[str, tuple[int, float]] = field(default_factory=dict)

    def reset(self) -> None:
        self.consecutive_failures = 0
        self.last_failure_key = ""
        self.same_failure_streak = 0
        self.recent_failure_counts.clear()

    def clear_streak(self) -> None:
        self.consecutive_failures = 0
        self.last_failure_key = ""
        self.same_failure_streak = 0

    def reset_on_death(self) -> None:
        self.reset()

    def reset_on_disconnect(self) -> None:
        self.reset()


@dataclass
class ShelterState:
    """Defense backoff, threat interrupt, and death recovery flags."""

    evade_backoff_active: bool = False
    evade_noop_streak: int = 0
    threat_interrupt_pending: bool = False
    last_threat_mob: str = ""
    post_death_recovery_pending: bool = False
    urgent_shelter_retry_pending: bool = False
    last_shelter_fail_reason: str = ""
    recent_death_times: deque[float] = field(default_factory=lambda: deque(maxlen=8))
    last_death_chat_at: float = -1e9
    last_death_escalate_at: float = -1e9

    def reset_on_death(self) -> None:
        self.evade_backoff_active = False
        self.evade_noop_streak = 0
        self.threat_interrupt_pending = False
        self.last_threat_mob = ""
        self.post_death_recovery_pending = True
        self.urgent_shelter_retry_pending = False
        self.last_shelter_fail_reason = ""

    def reset_on_disconnect(self) -> None:
        self.evade_backoff_active = False
        self.evade_noop_streak = 0
        self.threat_interrupt_pending = False
        self.last_threat_mob = ""
        self.post_death_recovery_pending = False
        self.urgent_shelter_retry_pending = False
        self.last_shelter_fail_reason = ""
        self.recent_death_times.clear()


@dataclass
class CampMemory:
    """Persistent waypoints and multi-chest contents cache."""

    waypoints: dict[str, dict[str, Any]] = field(default_factory=dict)
    chest_contents: dict[str, list[str]] = field(default_factory=dict)
    recent_temp_station: str = ""


@dataclass
class DailyRecapState:
    """Persisted per-day (Asia/Shanghai) rolled-up MC play recap accumulator."""

    date: str = ""
    session_count: int = 0
    total_minutes: int = 0
    highest_stage: str = ""
    players: list[str] = field(default_factory=list)
    chat_highlights: list[str] = field(default_factory=list)
    peer_chats: list[str] = field(default_factory=list)
    self_monologues: list[str] = field(default_factory=list)
    milestones: list[str] = field(default_factory=list)
    last_business_key: str = ""


@dataclass
class ProgressionState:
    """Persistent cross-session Minecraft progression, recap brief, and build ideas."""

    progression_stage: str = ""
    highest_stage: str = ""
    gear_summary: str = ""
    last_session_summary: str = ""
    last_session_at: float = 0.0
    pending_build_ideas: list[str] = field(default_factory=list)
    visited_dimensions: list[str] = field(default_factory=list)
    daily_recap: DailyRecapState = field(default_factory=DailyRecapState)


@dataclass
class RecapBuffer:
    """Session-scoped recap highlights and milestones."""

    session_started_at: float | None = None
    session_started_wall_ts: float | None = None
    session_players: list[str] = field(default_factory=list)
    session_chat_highlights: list[str] = field(default_factory=list)
    session_peer_chats: list[str] = field(default_factory=list)
    session_self_monologues: list[str] = field(default_factory=list)
    session_milestones: list[str] = field(default_factory=list)
    session_stage: str = ""
    session_recap_flushed: bool = False

    def reset_on_disconnect(self) -> None:
        self.session_started_at = None
        self.session_started_wall_ts = None
        self.session_players.clear()
        self.session_chat_highlights.clear()
        self.session_peer_chats.clear()
        self.session_self_monologues.clear()
        self.session_milestones.clear()
        self.session_stage = ""
        self.session_recap_flushed = False


@dataclass
class McBrainConfig:
    """Configuration parameters for the real-time Layer 2 Minecraft brain."""

    chat_debounce_seconds: float = 0.4
    chat_cooldown_seconds: float = 2.5
    event_cooldown_seconds: float = 8.0
    survival_tasks: bool = True
    survival_step_interval_seconds: float = 6.0
    cruise_interval_seconds: float = 45.0
    solo_cruise_interval_seconds: float = 90.0
    evade_cruise_multiplier: float = 2.5
    sheltered_cruise_multiplier: float = 3.0
    initial_cruise_delay_seconds: float = 15.0
    chained_step_interval_seconds: float = 15.0
    solo_chained_step_interval_seconds: float = 35.0
    recovery_step_interval_seconds: float = 30.0
    solo_recovery_step_interval_seconds: float = 45.0
    threat_interrupt_interval_seconds: float = 12.0
    post_death_recovery_interval_seconds: float = 12.0
    goto_auto_continue_interval_seconds: float = 2.0
    max_calls_per_10m: int = 12
    max_urgent_calls_per_10m: int | None = None
    max_goto_distance: float = 2048.0
    goto_segment_distance: float = 44.0
    goto_y_converge_horiz: float = 16.0
    max_goto_relay_segments: int = 64
    max_goto_relay_stalls: int = 2
    max_history_turns: int = 3
    max_recent_chats: int = 3
    decision_min_confidence: float = 0.65
    decision_direct_action_confidence: float = 0.75
    creeper_alert_cooldown_seconds: float = 20.0
    low_food_cooldown_seconds: float = 300.0
    combat_retreat_cooldown_seconds: float = 20.0
    drop_junk_cooldown_seconds: float = 60.0
    drop_junk_no_junk_cooldown_seconds: float = 300.0
    player_spotted_dedupe_seconds: float = 1800.0
    player_recent_chat_suppress_seconds: float = 600.0
    duplicate_say_window_seconds: float = 120.0
    failure_window_seconds: float = 600.0
    max_failure_backoff_seconds: float = 420.0
    node_disconnect_grace_seconds: float = 15.0
    macro_strategy_refresh_seconds: float = 300.0
    pure_virtual_clock: bool = False


class McBrainDecision(BaseModel):
    """Strict structured decision parsed from `mc.play` model output."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    say: str = Field(default="", max_length=120)
    action: Literal[
        "none",
        "stay",
        "follow",
        "gather",
        "mine",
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
        "explore",
        "goto",
        "look_signs",
        "observe",
        "idle",
    ] = "none"
    target_player: str = Field(default="", max_length=16)
    target_mob: str = Field(default="", max_length=32)
    mode: DecisionMode = ""
    block_type: str = Field(default="", max_length=48)
    item_name: str = Field(default="", max_length=48)
    fuel_name: str = Field(default="", max_length=48)
    count: int = Field(default=0, ge=0, le=64)
    target_y: int = Field(default=_TARGET_Y_UNSET, ge=_TARGET_Y_UNSET, le=320)
    x: float = 0.0
    y: float = 0.0
    z: float = 0.0
    reason: str = Field(default="", max_length=60)
    next_goal: str = Field(default="", max_length=60)

    @field_validator(
        "say",
        "action",
        "target_player",
        "target_mob",
        "mode",
        "block_type",
        "item_name",
        "fuel_name",
        "reason",
        "next_goal",
        mode="before",
    )
    @classmethod
    def _require_str(cls, value: Any) -> str:
        if not isinstance(value, str):
            raise ValueError("expected_string")
        return value

    @field_validator("count", "target_y", mode="before")
    @classmethod
    def _require_int_count(cls, value: Any) -> int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("expected_integer")
        return value

    @field_validator("x", "y", "z", mode="before")
    @classmethod
    def _require_finite_num(cls, value: Any) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("expected_number")
        fval = float(value)
        if not math.isfinite(fval):
            raise ValueError("non_finite_coordinate")
        return fval


__all__ = [
    "_ALL_DECISION_MODES",
    "_AUTOMATION_STRATEGY_STATE_KEY",
    "_CHAT_DETAIL_HINTS",
    "_COLLAPSE_WS_RE",
    "_LOCAL_EVADE_KEYWORDS",
    "_LOCAL_FOLLOW_KEYWORDS",
    "_LOCAL_GREETING_KEYWORDS",
    "_LOCAL_GUARD_KEYWORDS",
    "_LOCAL_STOP_KEYWORDS",
    "_MACRO_STRATEGY_MAX_CHARS",
    "_MACRO_STRATEGY_MAX_MATERIALS",
    "_MACRO_STRATEGY_MAX_STEPS",
    "_SAY_DEDUPE_STRIP_RE",
    "_TARGET_Y_UNSET",
    "MC_PLAY_ALLOWED_ACTIONS",
    "MC_PLAY_RESPONSE_SCHEMA",
    "MC_PLAY_TASK_INSTRUCTION",
    "CampMemory",
    "DailyRecapState",
    "FailureTracker",
    "McBrainConfig",
    "McBrainDecision",
    "NavigationState",
    "ParsedNearbyEntity",
    "ProgressionState",
    "RecapBuffer",
    "ShelterState",
    "_is_creeper_guard_blocker",
    "_is_immediate_hostile",
    "_is_near_duplicate_say",
    "_normalize_say_for_dedupe",
    "_parse_nearby_entity",
    "_sanitize_chat_say",
    "_strip_json_fences",
    "sanitize_macro_strategy",
]
