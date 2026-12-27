"""Closed inputs and the only data allowed to reach the composer."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, field_validator

ZONE = ZoneInfo("Asia/Shanghai")
DAY = 86400
SCENE = "dreams.prose"
RestKind = Literal["sleep", "day_rest"]
Mood = Literal["curious", "cozy", "relaxed", "playful", "creative", "pleased"]
Origin = Literal["zone0", "patrol", "summary", "ledger", "group", "echo", "builtin"]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, allow_inf_nan=False)


class DreamSettings(Input):
    enabled: bool = True
    mode: Literal["local", "assisted"] = "local"
    naps: bool = True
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


class Preview(Input):
    seed: int | None = Field(default=None, ge=0, le=2**31 - 1)
    world: str | None = Field(default=None, max_length=20)
    style: str | None = Field(default=None, max_length=20)
    motif: str | None = Field(default=None, max_length=20)


class Browse(Input):
    limit: int = Field(default=12, ge=1, le=48)
    offset: int = Field(default=0, ge=0, le=100_000)
    rest_kind: RestKind | None = None
    favorite: bool | None = None
    polished: bool | None = None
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
    title: str
    body: str = Field(min_length=100, max_length=260)
    world: str
    style: str
    mood: Mood
    images: tuple[Image, Image]

    def public_view(self) -> dict[str, object]:
        return {**self.model_dump(mode="json"), "reality": "fiction"}
