"""Bounded, restartable survival objectives. Never deserialize a command or chat text."""

from __future__ import annotations

import math
import re
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .play_brain_models import McBrainDecision, normalize_dimension, normalize_item_alias

Coordinate = Annotated[float, Field(ge=-30_000_000, le=30_000_000, allow_inf_nan=False)]
Height = Annotated[float, Field(ge=-64, le=320, allow_inf_nan=False)]
Position = tuple[Coordinate, Height, Coordinate]
GoalKey = Annotated[str, Field(pattern=r"^[a-z0-9_.,:-]{0,96}$")]
Stage = Literal[
    "idle",
    "plan",
    "recover",
    "food",
    "safe",
    "camp",
    "tools",
    "iron",
    "ready",
    "relocate",
    "survey",
]
Outcome = Literal["", "completed", "progressed", "blocked", "interrupted"]
_LIMIT = 16
_RETRY_SECONDS = 300.0
_RETRY_RADIUS = 8.0
_EXIT_RECHECK_SECONDS = (30 * 60, 2 * 3600, 6 * 3600)


class Blockage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: GoalKey
    dimension: Literal["overworld", "the_nether", "the_end"]
    pos: Position
    failures: int = Field(default=1, ge=1, le=2, strict=True)
    updated: float = Field(ge=0, allow_inf_nan=False)

    def should_wait(self, snap: Any) -> bool:
        # A crop scan already checked every ripe target in reach. With food
        # in reserve, give this field time to grow instead of retrying in 6 s.
        return self.failures >= 2 or (
            self.key.startswith("farm:harvest:")
            and (getattr(snap, "safe_food_count", None) or 0) > 0
            and (getattr(snap, "health", None) or 0) > 10
            and (getattr(snap, "food", None) or 0) >= 16
        )


class CaveExit(BaseModel):
    """Only objective and observations survive a reconnect, never executable commands."""

    model_config = ConfigDict(extra="forbid")

    entry: Position | None = None
    pos: Position
    terrain: int | None = Field(default=None, ge=0, le=0xFFFFFFFF, strict=True)
    tools: int = Field(default=0, ge=0, le=100_000)
    can_craft: bool = False
    tried_walk: bool = False
    tried_craft: bool = False
    blocked_steps: int = Field(default=0, ge=0, le=2)
    tried_move: bool = False
    recheck_at: float = Field(default=0, ge=0, allow_inf_nan=False)
    backoff: int = Field(default=0, ge=0, le=len(_EXIT_RECHECK_SECONDS), strict=True)

    def recheck_due(self, now: float) -> bool:
        # Old blocked saves have no deadline. Give them one fresh survey.
        return self.tried_move and not 0 < self.recheck_at - now <= _EXIT_RECHECK_SECONDS[-1]

    def defer_survey(self, now: float) -> None:
        self.backoff = min(len(_EXIT_RECHECK_SECONDS), self.backoff + 1)
        self.recheck_at = now + _EXIT_RECHECK_SECONDS[self.backoff - 1]


class SiteVisit(BaseModel):
    """A physically observed overworld site, independent of the bot's later location."""

    model_config = ConfigDict(extra="forbid")
    pos: Position
    updated: float = Field(ge=0, allow_inf_nan=False)


class SurvivalObjective(BaseModel):
    """Anchor is the gathering point. A home waypoint still requires a confirmed bed."""

    model_config = ConfigDict(extra="forbid")

    version: Literal[1] = 1
    anchor: Position | None = None
    phase: Stage = "idle"
    target: GoalKey = ""
    count: int = Field(default=0, ge=0, le=64, strict=True)
    outcome: Outcome = ""
    recovering: bool = Field(default=False, strict=True)
    cave: CaveExit | None = None
    tool_origin: Position | None = None
    suspended: GoalKey = ""
    # Two walks without any new source of food should trigger a replan,
    # even though each individual navigation request made progress.
    food_walks: int = Field(default=0, ge=0, le=2, strict=True)
    last_food_walk: float = Field(default=0.0, ge=0, allow_inf_nan=False)
    stalled: list[Blockage] = Field(default_factory=list, max_length=_LIMIT)
    empty_fields: list[SiteVisit] = Field(default_factory=list, max_length=8)
    surveyed: list[SiteVisit] = Field(default_factory=list, max_length=_LIMIT)

    @classmethod
    def restore(cls, raw: Any, now: float) -> SurvivalObjective:
        if not isinstance(raw, dict) or raw.get("version") != 1:
            return cls()
        try:
            obj = cls.model_validate(raw)
        except ValidationError:
            return cls()
        obj.prune(now)
        return obj

    def prune(self, now: float) -> None:
        self.stalled = [s for s in self.stalled if 0 <= now - s.updated < _RETRY_SECONDS]
        self.empty_fields = [s for s in self.empty_fields if 0 <= now - s.updated < _RETRY_SECONDS]
        self.surveyed = [s for s in self.surveyed if 0 <= now - s.updated < 3600]
        if not 0 <= now - self.last_food_walk < 90:
            self.food_walks = 0
            self.last_food_walk = 0.0

    def field_empty(self, pos: Position, now: float) -> bool:
        return any(
            0 <= now - visit.updated < _RETRY_SECONDS and math.dist(pos, visit.pos) <= 4
            for visit in self.empty_fields
        )

    def check_field(self, pos: Position, now: float, *, empty: bool) -> bool:
        if empty == self.field_empty(pos, now):
            return False
        self.empty_fields = [s for s in self.empty_fields if math.dist(pos, s.pos) > 4]
        if empty:
            self.empty_fields = [*self.empty_fields[-7:], SiteVisit(pos=pos, updated=now)]
        return True

    def recently_surveyed(self, pos: Position, now: float, *, radius: float = 12) -> bool:
        return any(
            0 <= now - visit.updated < 3600 and math.dist(pos, visit.pos) <= radius
            for visit in self.surveyed
        )

    def mark_surveyed(self, pos: Position, now: float) -> None:
        if not self.recently_surveyed(pos, now, radius=1):
            self.surveyed = [*self.surveyed[-(_LIMIT - 1) :], SiteVisit(pos=pos, updated=now)]

    def local(self, snap: Any, now: float) -> list[Blockage]:
        self.prune(now)
        if not isinstance(snap.pos, (tuple, list)) or len(snap.pos) != 3:
            return []
        dim = normalize_dimension(snap.dimension)
        return [
            s
            for s in self.stalled
            if dim == s.dimension and math.dist(s.pos, snap.pos) < _RETRY_RADIUS
        ]

    @staticmethod
    def _is_waiting(blockage: Blockage, snap: Any, now: float) -> bool:
        # The client rotates away from a failed bank. Give it one short
        # cooldown, never the five-minute ordinary exploration blackout.
        if blockage.key == "explore:shore":
            return 0 <= now - blockage.updated < 6
        return blockage.should_wait(snap)

    def failed_here(self, key: str, snap: Any, now: float) -> bool:
        return any(s.key == key for s in self.local(snap, now))

    def blocked(self, key: str, snap: Any, now: float) -> bool:
        return bool(key) and any(
            s.key == key and self._is_waiting(s, snap, now) for s in self.local(snap, now)
        )

    def record(self, key: str, snap: Any, now: float, outcome: Outcome) -> None:
        if (
            not key
            or outcome == "interrupted"
            or not isinstance(snap.pos, (list, tuple))
            or len(snap.pos) != 3
        ):
            return
        dim = normalize_dimension(snap.dimension)
        if (
            dim not in ("overworld", "the_nether", "the_end")
            or not -64 <= snap.pos[1] <= 320
            or max(abs(snap.pos[0]), abs(snap.pos[2])) > 30_000_000
        ):
            return
        prev = next((s for s in self.local(snap, now) if s.key == key), None)
        if prev:
            self.stalled.remove(prev)
        if outcome == "blocked":
            self.stalled.append(
                Blockage(
                    key=key,
                    dimension=dim,
                    pos=prev.pos if prev else snap.pos,
                    failures=2 if prev else 1,
                    updated=now,
                )
            )
            self.stalled = self.stalled[-_LIMIT:]

    def interrupt(self, *, death: bool = False) -> None:
        if (
            self.target
            and self.phase not in ("safe", "recover")
            and self.outcome not in ("completed", "blocked")
        ):
            self.suspended = self.suspended or self.target
        self.recovering |= death
        if death:
            self.cave = None
            self.tool_origin = None
        self.outcome = "interrupted"

    def summary(self, snap: Any, now: float) -> dict[str, Any]:
        self.prune(now)
        data = self.model_dump(
            mode="json",
            exclude={
                "stalled",
                "version",
                "last_food_walk",
                "cave",
                "tool_origin",
                "surveyed",
                "empty_fields",
            },
            exclude_none=True,
        )
        if self.cave:
            data["leaving_cave"] = True
        if self.empty_fields:
            data["empty_fields"] = [list(s.pos) for s in self.empty_fields[-2:]]
        if not self.food_walks:
            data.pop("food_walks", None)
        data["avoid_here"] = [
            s.key for s in self.local(snap, now) if self._is_waiting(s, snap, now)
        ][-5:]
        return data


def goal_key(decision: McBrainDecision, snap: Any) -> str:
    """Attempts differing only by quantity, failure reason or stair length share a limit."""
    action = decision.action
    if action in (
        "idle",
        "stay",
        "none",
        "follow",
        "guard",
        "evade",
        "observe",
        "look_signs",
        "give",
        "attack",
    ):
        return ""
    if action == "explore" and getattr(snap, "in_water", False):
        return "explore:shore"
    if action == "mine" and decision.mode == "staircase":
        up = isinstance(snap.pos, tuple) and decision.target_y > math.floor(snap.pos[1])
        return "mine:staircase:up" if up else "mine:staircase:down"
    if action == "goto":
        coords = (decision.x, decision.y, decision.z)
        if any(abs(v) > 30_000_000 for v in coords):
            return "goto:invalid"
        return "goto:" + ",".join(str(round(v / 4)) for v in coords)
    target = normalize_item_alias(decision.item_name or decision.block_type or decision.target_mob)
    if not re.fullmatch("[a-z0-9_]{0,48}", target):
        return ""
    return ":".join(p for p in (action, decision.mode, target) if p)
