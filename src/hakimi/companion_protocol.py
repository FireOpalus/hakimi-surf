"""Closed wire models for one paired, read-mostly pixel house."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from pydantic.json_schema import models_json_schema

from hakimi_plugin_sdk.mc_common import PROGRESSION_STAGE_LABELS

from .dreams.composer import CARD_ENDINGS, MOTIFS, STORIES, WORLDS
from .dreams.types import DreamCard
from .life_agenda import PUBLIC_PLAN_MOODS

Activity = Literal[
    "unknown",
    "idle",
    "busy",
    "sleeping",
    "napping",
    "dreaming",
    "minecraft",
    "bili_patrol",
    "chatting",
    "voice",
    "singing",
    "studying",
    "warmth",
]
Capability = Literal["keepsake", "interaction", "dreams"]
Highlight = Literal["progression", "rare_find", "session"]
Note = Literal["rest", "adventure", "practice", "company"]
MOODS = PUBLIC_PLAN_MOODS | {"sleeping", "resting"}


class Wire(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        strict=True,
        frozen=True,
        allow_inf_nan=False,
        json_schema_serialization_defaults_required=True,
    )


class Envelope(Wire):
    protocol: Literal["companion/v1"] = "companion/v1"


class Minecraft(Wire):
    online: bool | None
    stage: str | None
    last_public_stage: str | None
    highlight: Highlight | None
    today_minutes: int | None = Field(ge=0, le=1440)
    deaths: int | None = Field(ge=0)


class Status(Envelope):
    activity: Activity
    status_line: str = Field(min_length=1, max_length=60)
    capabilities: list[Capability] = Field(max_length=3)
    energy: float | None = Field(ge=0, le=100)
    social_battery: float | None = Field(ge=0, le=100)
    mood: str | None
    rhythm: Literal["just_woke_up", "bedtime_drowsy", "late_night_catch"] | None
    rest: Literal["awake", "sleep", "day_rest"] | None
    sleeping: bool | None
    dreaming: bool | None
    warmth: bool | None
    mc: Minecraft


class Letters(Envelope):
    cards: list[DreamCard] = Field(max_length=3)


class Keepsake(Envelope):
    kind: Note
    text: str = Field(min_length=1, max_length=80)


class Interaction(Wire):
    id: str = Field(
        pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
    )
    kind: Literal["pet", "focus_complete"]


class Receipt(Envelope):
    accepted: Literal[True] = True
    duplicate: bool


def protocol_schema() -> dict[str, Any]:
    """Publish both directions and the exact local card catalog without any journal data."""
    endpoints = {
        "GET /companion/v1/status": Status,
        "GET /companion/v1/dreams": Letters,
        "GET /companion/v1/keepsake": Keepsake,
        "POST /companion/v1/interaction": Receipt,
    }
    refs, schema = models_json_schema(
        [(model, "serialization") for model in endpoints.values()] + [(Interaction, "validation")],
        title="Hakimi Companion v1",
    )
    responses = {route: refs[model, "serialization"] for route, model in endpoints.items()}
    request = refs[Interaction, "validation"]
    schema.update(
        {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "oneOf": [*responses.values(), request],
            "x-responses": responses,
            "x-interaction-request": request,
        }
    )
    defs = schema["$defs"]
    for field in ("stage", "last_public_stage"):
        defs["Minecraft"]["properties"][field]["enum"] = [None, *PROGRESSION_STAGE_LABELS]
    defs["Status"]["properties"]["mood"]["enum"] = [None, *sorted(MOODS)]
    card = defs["DreamCard"]
    props = card["properties"]
    card["required"] = list(props)
    props["world"]["enum"] = list(WORLDS)
    for item in props["motifs"]["prefixItems"]:
        item["enum"] = list(MOTIFS)
    props["fragment_index"]["maximum"] = len(STORIES) - 1
    props["ending_index"]["maximum"] = len(CARD_ENDINGS) - 1
    schema["x-dream-card-catalog"] = {
        "fragments": list(STORIES),
        "endings": list(CARD_ENDINGS),
    }
    return schema
