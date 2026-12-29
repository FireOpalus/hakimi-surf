"""Closed inputs and the only data allowed to reach the composer."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

ZONE = ZoneInfo("Asia/Shanghai")
DAY = 86400
SCENE = "dreams.prose"
Kind = Literal["daily", "nostalgia", "wish", "nightmare", "absurd", "serial", "lucid"]
Stage = Literal["first", "deep", "dawn", "nap"]
Theme = Literal["architecture", "nature", "sound", "painting", "planting", "rest"]
RestKind = Literal["sleep", "day_rest"]
Mood = Literal["curious", "cozy", "relaxed", "playful", "creative", "pleased"]
Origin = Literal["zone0", "patrol", "summary", "ledger", "group", "echo", "builtin"]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, allow_inf_nan=False)


class Weights(Input):
    daily: int = Field(ge=0, le=100)
    nostalgia: int = Field(ge=0, le=100)
    wish: int = Field(ge=0, le=100)
    nightmare: int = Field(ge=0, le=100)
    absurd: int = Field(ge=0, le=100)
    serial: int = Field(ge=0, le=100)
    lucid: int = Field(ge=0, le=100)

    @model_validator(mode="after")
    def can_start(self) -> Weights:
        if not any(v for k, v in self.model_dump().items() if k != "serial"):
            raise ValueError("at least one standalone dream type is required")
        return self


class DreamSettings(Input):
    enabled: bool = True
    mode: Literal["local", "assisted"] = "local"
    naps: bool = True
    night_slots: int = Field(default=2, ge=1, le=4)
    night_probability: float = Field(default=0.78, ge=0, le=1)
    nap_probability: float = Field(default=0.35, ge=0, le=1)
    weights: Weights = Weights(
        daily=26, nostalgia=14, wish=17, nightmare=5, absurd=16, serial=13, lucid=9
    )
    sharing: Literal["private", "spontaneous"] = "private"
    share_cooldown_hours: int = Field(default=36, ge=1, le=168)
    share_probability: float = Field(default=0.32, ge=0, le=1)
    quiet_minutes: int = Field(default=20, ge=5, le=120)
    nap_quiet_minutes: int = Field(default=6, ge=2, le=60)
    retention_days: int = Field(default=30, ge=1, le=365)
    afterglow: bool = True
    zone0: bool = True
    patrol: bool = True
    summaries: bool = True
    wishes: bool = True
    group_activity: bool = True
    echoes: bool = True
    daily_calls: int = Field(default=1, ge=0, le=3)
    daily_usd: float = Field(default=0.06, ge=0, le=1, multiple_of=0.001)
    monthly_usd: float = Field(default=0.90, ge=0, le=10, multiple_of=0.001)

    @property
    def shares(self) -> bool:
        return self.enabled and self.sharing == "spontaneous"


class Preview(Input):
    kind: Kind | None = None
    stage: Stage = "first"
    seed: int | None = Field(default=None, ge=0, le=2**31 - 1)
    world: str | None = Field(default=None, max_length=20)
    style: str | None = Field(default=None, max_length=20)
    motif: str | None = Field(default=None, max_length=20)


class Browse(Input):
    keyword: str = Field(default="", max_length=48)
    limit: int = Field(default=12, ge=1, le=48)
    offset: int = Field(default=0, ge=0, le=100_000)
    rest_kind: RestKind | None = None
    favorite: bool | None = None
    polished: bool | None = None
    shared: bool | None = None
    since: date | None = None
    until: date | None = None

    @field_validator("since", "until", mode="before")
    @classmethod
    def parse_day(cls, value: object) -> date | None:
        if value is None or isinstance(value, date):
            return value
        if isinstance(value, str) and len(value) == 10:
            return date.fromisoformat(value)
        raise ValueError("Expected a calendar date")


@dataclass(frozen=True, slots=True)
class Window:
    key: str
    kind: RestKind
    start: float
    end: float


class Image(Input):
    """One catalog image with a reviewable attribution, never a source excerpt or ID."""

    motif: str
    proof: str = Field(default="", pattern=r"^(?:[0-9a-f]{32})?$", repr=False)
    valid_until: float | None = Field(default=None, repr=False)
    origin: Origin = "builtin"
    day: str = Field(default="", pattern=r"^(?:\d{4}-\d{2}-\d{2})?$")
    event: Literal[
        "",
        "patrol",
        "world_life",
        "mc_strategy_plan",
        "automation_morning_seed",
        "mc_build_plan",
        "self_memo",
    ] = ""


class Draft(Input):
    # Defaults keep the original sealed entries readable without rewriting the book.
    kind: Kind = "daily"
    stage: Stage = "first"
    theme: Theme = "rest"
    chapter: int = Field(default=1, ge=1)
    guest: str | None = None
    ending_index: int = Field(default=0, ge=0)
    title: str
    body: str = Field(min_length=100, max_length=600)
    world: str
    style: str
    mood: Mood
    images: tuple[Image, Image]

    def public_view(self) -> dict[str, object]:
        data = self.model_dump(
            mode="json", exclude={"images": {"__all__": {"proof", "valid_until"}}}
        )
        return {**data, "reality": "fiction"}


class DreamCard(Input):
    reality: Literal["fiction"] = "fiction"
    kind: Literal["daily", "nostalgia", "wish", "absurd", "serial", "lucid"]
    world: str
    motifs: tuple[str, str]
    fragment_index: int = Field(ge=0)
    ending_index: int = Field(ge=0)
    age_days: int = Field(ge=0, le=6)
