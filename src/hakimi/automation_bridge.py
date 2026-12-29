"""Google Drive bidirectional exchange bridge for Antigravity Cloud Automations.

Strictly operates inside `GDRIVE_ROAMING_FOLDER_ID` via `FolderDrive` automation helpers
(`automation-export-v1.json` and `automation-inbox-v1.json`). Never touches
`Antigravity_Memory` and never leaks private chats, owner-private ledger entries, or secrets.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
import time
from collections.abc import Callable
from contextlib import nullcontext
from datetime import date, datetime, timedelta
from typing import Annotated, Any, ClassVar, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from hakimi_plugin_sdk.mc_common import resolve_mc_strategy

from . import automation_staging, bili_automation
from .bili_drafts import MAX_DRAFT_TEXT_CHARS, MAX_PENDING_DRAFTS, MAX_SOURCE_REF_CHARS
from .digest_receipts import digest_cost_tx
from .dreams.composer import MOTIFS, STORIES, WORLDS
from .dreams.materials import diary_images_tx, public_images
from .dreams.prose import valid_fiction_text
from .dreams.types import Draft, Image, Kind, Mood, RestKind, Stage, Theme
from .gemini_wire import WireLifePlan
from .life_agenda import (
    MORNING_INTENT_LIMIT,
    PUBLIC_PLAN_MOODS,
    REVISION_INTENT_LIMIT,
    agenda_items,
    public_action_owners,
    public_plan_scope,
)
from .memory_compressor import check_memory_text
from .minecraft_bridge import public_mc_recap
from .modules.base import sanitize_sensor_text
from .plugin_bus.protocol import _VAULT_KV_PREFIX, ensure_plugin_kv_state_table
from .proactive_policy import minute_of_day
from .reply_style import trim_complete_text
from .roaming_logger import SCHEMA as ROAMING_SCHEMA
from .roaming_logger import format_chat_entry, redact_public_summary
from .security import CREDENTIAL_RE, Rejected, clean_text, configured_secrets, safe_output
from .sqlite_ddl import exec_ddl_statements
from .work_usage import model_work

log = logging.getLogger("hakimi")

EXPORT_SLOT = "export"
EXPORT_FILENAME = "automation-export-v1.json"
INBOX_SLOT = "inbox"
INBOX_FILENAME = "automation-inbox-v1.json"

MAX_EXPORT_BYTES = 200 * 1024
MAX_INBOX_ITEMS = 20
ADMIN_CONFIG_KEY = "automation_bridge"
ADMIN_CONFIG_VAULT_CTX = "admin:" + ADMIN_CONFIG_KEY

MC_STRATEGY_KV_PLUGIN_ID = "minecraft"
MC_STRATEGY_KV_KEY = "automation_strategy_v1"
_MC_SAFE_KV_KEYS = (
    "mc_waypoints",
    "mc_progression_state",
    "mc_camp_memory",
    MC_STRATEGY_KV_KEY,
)
_MC_PROGRESS_FIELDS = (
    "progression_stage",
    "highest_stage",
    "gear_summary",
    "last_session_summary",
    "last_session_at",
    "pending_build_ideas",
    "visited_dimensions",
    "survival_task",
    "stationary_session",
)
VALID_INBOX_KINDS = frozenset(
    {
        "diary_summary",
        "mc_strategy",
        "bili_draft",
        "world_morning_seed",
        "world_morning_plan",
        "world_revision_plan",
        "bili_study_note",
        "bili_watch_result",
        "owner_digest",
        "dream_chapter",
    }
)
VALID_RECEIPT_STATUSES = frozenset({"applied", "rejected", "skipped", "failed"})

_ITEM_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}\Z")
_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\Z")
_BVID_RE = re.compile(r"^BV[A-Za-z0-9]{6,20}\Z")
_SAFE_DETAIL_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,96}\Z")
_TARGET_POS_KEYS = frozenset({"x", "y", "z", "dimension", "label", "name"})
_SENSITIVE_KEY_RE = re.compile(
    r"(?i)(?:secret|token|cookie|password|passwd|api[_ -]?key|sessdata|bili_jct|authorization|"
    r"private[_ -]?key)"
)
_INLINE_CRED_RE = re.compile(
    r"(?i)(?:api[_ -]?key|password|passwd|token|secret|密钥|密码|sessdata|bili_jct|"
    r"cookie|authorization)(?:\\*[\"'])?\s*[:=：]\s*[^\r\n]+|"
    r"-----BEGIN .*PRIVATE KEY-----|\bsk-[A-Za-z0-9]{16,}"
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS automation_inbox_receipts (
  item_id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  status TEXT NOT NULL,
  sha256 TEXT NOT NULL,
  processed_at REAL NOT NULL,
  detail TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_automation_inbox_receipts_processed
  ON automation_inbox_receipts(processed_at DESC);
CREATE TABLE IF NOT EXISTS automation_bridge_state (
  id INTEGER PRIMARY KEY CHECK(id = 1),
  export_file_id TEXT NOT NULL DEFAULT '',
  export_sha256 TEXT NOT NULL DEFAULT '',
  last_export_at REAL,
  last_export_error TEXT NOT NULL DEFAULT '',
  inbox_file_id TEXT NOT NULL DEFAULT '',
  inbox_sha256 TEXT NOT NULL DEFAULT '',
  last_inbox_poll_at REAL,
  last_inbox_error TEXT NOT NULL DEFAULT '',
  updated_at REAL NOT NULL DEFAULT 0
);
"""


def _validate_item_id(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("item_id must be a string")
    cleaned = value.strip()
    if not _ITEM_ID_RE.fullmatch(cleaned):
        raise ValueError("invalid item_id")
    return cleaned


def _validate_day(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("day must be a YYYY-MM-DD string")
    cleaned = value.strip()
    if not _DAY_RE.fullmatch(cleaned):
        raise ValueError("invalid day format")
    try:
        if date.fromisoformat(cleaned).isoformat() != cleaned:
            raise ValueError("invalid calendar date")
    except ValueError:
        raise ValueError("invalid calendar date") from None
    return cleaned


def _validate_nonempty_text(value: Any, *, max_len: int, field_name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} cannot be empty")
    if len(cleaned) > max_len:
        raise ValueError(f"{field_name} exceeds {max_len} chars")
    return cleaned


def _validate_optional_text(value: Any, *, max_len: int, field_name: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")
    cleaned = value.strip()
    if len(cleaned) > max_len:
        raise ValueError(f"{field_name} exceeds {max_len} chars")
    return cleaned


def _validate_string_list(
    value: Any,
    *,
    min_items: int = 0,
    max_items: int,
    max_item_len: int,
    field_name: str,
) -> list[str]:
    if value is None:
        items: list[Any] = []
    elif isinstance(value, list):
        items = value
    else:
        raise ValueError(f"{field_name} must be a list")
    if len(items) < min_items or len(items) > max_items:
        raise ValueError(f"{field_name} length must be {min_items}..{max_items}")
    out: list[str] = []
    for raw in items:
        if not isinstance(raw, str):
            raise ValueError(f"{field_name} items must be strings")
        cleaned = raw.strip()
        if not cleaned or len(cleaned) > max_item_len:
            raise ValueError(f"{field_name} item must be 1..{max_item_len} chars")
        out.append(cleaned)
    return out


def _reject_bool_int(value: Any, *, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field_name} must be an integer")
    return value


class DatedItem(BaseModel):
    """New work has an explicit local target day and a timezone-aware creation time."""

    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    id: str
    day: str
    created_at: str = Field(min_length=1, max_length=64)

    _v_id = field_validator("id", mode="before")(_validate_item_id)
    _v_day = field_validator("day", mode="before")(_validate_day)

    @field_validator("created_at")
    @classmethod
    def _timestamp(cls, value: str) -> str:
        if datetime.fromisoformat(value).tzinfo is None:
            raise ValueError("created_at requires a timezone")
        return value

    @property
    def created(self) -> float:
        return datetime.fromisoformat(self.created_at).timestamp()

    def expires(self, zone: ZoneInfo) -> float:
        return self.created + 86400


class OwnerDigestItem(DatedItem):
    kind: Literal["owner_digest"]
    body: str = Field(min_length=1, max_length=450)
    daily_longnick: str | None = Field(default=None, max_length=80)

    def expires(self, zone: ZoneInfo) -> float:
        tomorrow = date.fromisoformat(self.day) + timedelta(days=1)
        return datetime.combine(tomorrow, datetime.min.time(), zone).timestamp()


class BiliWatchResultItem(DatedItem):
    kind: Literal["bili_watch_result"]
    bvid: str
    decision: Literal["watched", "skipped", "needs_native_video"]
    summary: str = Field(default="", max_length=1200)
    highlights: list[Annotated[str, Field(min_length=1, max_length=160)]] = Field(
        default_factory=list, max_length=6
    )
    mood_longnick: str | None = Field(default=None, max_length=80)

    @model_validator(mode="after")
    def _valid_result(self):
        if not _BVID_RE.fullmatch(self.bvid) or not bili_automation.BVID_RE.fullmatch(self.bvid):
            raise ValueError("invalid_bvid")
        if self.decision == "watched" and not self.summary:
            raise ValueError("missing_summary")
        return self


class _PublicWorldPlan(DatedItem):
    intent_limit: ClassVar[int] = MORNING_INTENT_LIMIT
    edit_limit: ClassVar[int] = 0
    plan: WireLifePlan

    @field_validator("plan", mode="before")
    @classmethod
    def _closed_plan(cls, value):
        # WireLifePlan silently upgrades legacy drive fields for old paid checkpoints only.
        if isinstance(value, dict) and value.keys() - WireLifePlan.model_fields.keys():
            raise ValueError("unexpected plan field")
        if (
            cls.edit_limit
            and isinstance(value, dict)
            and isinstance(value.get("agenda_changes"), list)
        ):
            # The exchange calls this field action. WireAgendaChange uses operation.
            changes = []
            for edit in value["agenda_changes"]:
                if isinstance(edit, dict) and "action" in edit:
                    if "operation" in edit:
                        raise ValueError("ambiguous agenda operation")
                    edit = dict(edit)
                    edit["operation"] = edit.pop("action")
                changes.append(edit)
            return {**value, "agenda_changes": changes}
        return value

    @field_validator("plan")
    @classmethod
    def _public_plan(cls, plan: WireLifePlan) -> WireLifePlan:
        if (
            plan.mood not in PUBLIC_PLAN_MOODS
            or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", plan.current_module)
            or len(plan.mood_longnick) > 80
            or len(plan.intents) > cls.intent_limit
            or len(plan.agenda_changes) > cls.edit_limit
            or plan.ledger_consumes
            or len(plan.ledger_posts) > 4
        ):
            raise ValueError("invalid public plan")
        for change in plan.agenda_changes:
            if not _ITEM_ID_RE.fullmatch(change.intent_id):
                raise ValueError("invalid agenda id")
            if change.operation == "move" or change.at_local_time:
                minute_of_day(change.at_local_time)
        for intent in plan.intents:
            if (
                not 1 <= len(intent.intent_note.strip()) <= 120
                or max(map(len, (intent.target_module, intent.target_scope, intent.action_type)))
                > 128
                or not public_plan_scope(intent.target_scope)
                or intent.allow_desktop_care
                or not 0 <= intent.delay_minutes <= 1440
                or not 1 <= intent.ttl_minutes <= 360
            ):
                raise ValueError("invalid public intent")
            if intent.at_local_time:
                minute_of_day(intent.at_local_time)
            # Decode escaped characters before the credential scan and source screen.
            args = _parse_strict_json_object(intent.arguments_json.encode(), public_arguments=True)
            intent.arguments_json = json.dumps(args, ensure_ascii=False, allow_nan=False)
            if len(intent.arguments_json) > 512:
                raise ValueError("oversized arguments")
        for post in plan.ledger_posts:
            if (
                post.visibility != "public"
                or not 1 <= len(post.summary.strip()) <= 300
                or len(post.key) > 64
                or len(post.target_module) > 64
                or not 1 <= post.ttl_hours <= 336
            ):
                raise ValueError("invalid public ledger post")
            if post.due_at_local:
                if len(post.due_at_local) == 5:
                    minute_of_day(post.due_at_local)
                else:
                    datetime.strptime(post.due_at_local, "%Y-%m-%d %H:%M")
        return plan


class WorldMorningPlanItem(_PublicWorldPlan):
    kind: Literal["world_morning_plan"]
    ttl_hours: int = Field(default=24, ge=6, le=36)

    def expires(self, zone: ZoneInfo) -> float:
        return self.created + self.ttl_hours * 3600


class WorldRevisionPlanItem(_PublicWorldPlan):
    kind: Literal["world_revision_plan"]
    intent_limit = REVISION_INTENT_LIMIT
    edit_limit = MORNING_INTENT_LIMIT
    slot: automation_staging.RevisionSlot = "afternoon"
    ttl_hours: int = Field(default=8, ge=1, le=16)
    wake_now: bool = True

    def expires(self, zone: ZoneInfo) -> float:
        tomorrow = date.fromisoformat(self.day) + timedelta(days=1)
        midnight = datetime.combine(tomorrow, datetime.min.time(), zone).timestamp()
        return min(self.created + self.ttl_hours * 3600, midnight)


class DreamChapterItem(DatedItem):
    kind: Literal["dream_chapter"]
    rest_kind: RestKind = "sleep"
    stage: Stage = "first"
    dream_kind: Kind
    theme: Theme
    world: str
    style: str
    mood: Mood
    chapter: int = Field(ge=1)
    guest: str | None = Field(default=None, max_length=60)
    title: str = Field(min_length=1, max_length=60)
    body: str = Field(min_length=100, max_length=600)
    motifs: list[str] = Field(min_length=2, max_length=2)

    @field_validator("world", "style", "motifs")
    @classmethod
    def _catalog(cls, value, info):
        if info.field_name == "motifs":
            if any(m not in MOTIFS for m in value):
                raise ValueError("unknown motif")
        elif value not in (WORLDS if info.field_name == "world" else STORIES):
            raise ValueError("unknown dream world or style")
        return value

    @field_validator("title", "body", "guest")
    @classmethod
    def _fiction(cls, value):
        if value is not None and not valid_fiction_text(value):
            raise ValueError("unsafe fiction")
        return value

    @property
    def slot(self) -> str:
        return f"{self.rest_kind}:{self.stage}"

    def expires(self, zone: ZoneInfo) -> float:
        return self.created + 48 * 3600

    def draft(self, stage: Stage) -> Draft:
        # Only a catalog motif was supplied. Never manufacture proof of a source event.
        return Draft(
            kind=self.dream_kind,
            stage=stage,
            theme=self.theme,
            world=self.world,
            style=self.style,
            mood=self.mood,
            chapter=self.chapter,
            guest=self.guest,
            title=self.title,
            body=self.body,
            images=(Image(motif=self.motifs[0]), Image(motif=self.motifs[1])),
        )


class DiarySummaryItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["diary_summary"]
    id: str
    day: str
    summary: str
    highlights: list[str] = Field(default_factory=list)
    created_at: str = ""

    @field_validator("id", mode="before")
    @classmethod
    def _v_id(cls, value: Any) -> str:
        return _validate_item_id(value)

    @field_validator("day", mode="before")
    @classmethod
    def _v_day(cls, value: Any) -> str:
        return _validate_day(value)

    @field_validator("summary", mode="before")
    @classmethod
    def _v_summary(cls, value: Any) -> str:
        return _validate_nonempty_text(value, max_len=3000, field_name="summary")

    @field_validator("highlights", mode="before")
    @classmethod
    def _v_highlights(cls, value: Any) -> list[str]:
        return _validate_string_list(value, max_items=8, max_item_len=200, field_name="highlights")

    @field_validator("created_at", mode="before")
    @classmethod
    def _v_created_at(cls, value: Any) -> str:
        return _validate_optional_text(value, max_len=64, field_name="created_at")


class McStrategyItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["mc_strategy"]
    id: str
    day: str
    title: str
    objective: str
    steps: list[str]
    materials: dict[str, int | str] = Field(default_factory=dict)
    target_pos: dict[str, int | float | str] | None = None
    ttl_hours: int = Field(default=36, ge=6, le=168)
    created_at: str = ""

    @field_validator("id", mode="before")
    @classmethod
    def _v_id(cls, value: Any) -> str:
        return _validate_item_id(value)

    @field_validator("day", mode="before")
    @classmethod
    def _v_day(cls, value: Any) -> str:
        return _validate_day(value)

    @field_validator("title", mode="before")
    @classmethod
    def _v_title(cls, value: Any) -> str:
        return _validate_nonempty_text(value, max_len=80, field_name="title")

    @field_validator("objective", mode="before")
    @classmethod
    def _v_objective(cls, value: Any) -> str:
        return _validate_nonempty_text(value, max_len=300, field_name="objective")

    @field_validator("steps", mode="before")
    @classmethod
    def _v_steps(cls, value: Any) -> list[str]:
        return _validate_string_list(
            value, min_items=1, max_items=10, max_item_len=120, field_name="steps"
        )

    @field_validator("materials", mode="before")
    @classmethod
    def _v_materials(cls, value: Any) -> dict[str, int | str]:
        if value is None:
            return {}
        if not isinstance(value, dict) or len(value) > 16:
            raise ValueError("materials must be a dict with at most 16 entries")
        out: dict[str, int | str] = {}
        for raw_k, raw_v in value.items():
            if not isinstance(raw_k, str):
                raise ValueError("material keys must be strings")
            k = raw_k.strip()
            if not k or len(k) > 48:
                raise ValueError("material key must be 1..48 chars")
            if isinstance(raw_v, bool):
                raise ValueError("material count must not be bool")
            if isinstance(raw_v, int):
                if not (1 <= raw_v <= 99999):
                    raise ValueError("material count out of range")
                out[k] = raw_v
            elif isinstance(raw_v, str):
                sv = raw_v.strip()
                if not sv or len(sv) > 40:
                    raise ValueError("material string value must be 1..40 chars")
                out[k] = sv
            else:
                raise ValueError("material value must be int or str")
        return out

    @field_validator("target_pos", mode="before")
    @classmethod
    def _v_target_pos(cls, value: Any) -> dict[str, int | float | str] | None:
        if value is None:
            return None
        if not isinstance(value, dict) or not value or len(value) > 6:
            raise ValueError("target_pos must be a non-empty dict with <= 6 keys")
        out: dict[str, int | float | str] = {}
        for raw_k, raw_v in value.items():
            if not isinstance(raw_k, str) or raw_k not in _TARGET_POS_KEYS:
                raise ValueError("invalid target_pos key")
            if raw_k in {"x", "y", "z"}:
                if (
                    isinstance(raw_v, bool)
                    or not isinstance(raw_v, int | float)
                    or not math.isfinite(float(raw_v))
                    or abs(float(raw_v)) > 30_000_000
                ):
                    raise ValueError("invalid coordinate in target_pos")
                out[raw_k] = int(raw_v) if isinstance(raw_v, int) else round(float(raw_v), 2)
            else:
                if not isinstance(raw_v, str):
                    raise ValueError("target_pos label/dimension must be string")
                sv = raw_v.strip()
                if not sv or len(sv) > 40:
                    raise ValueError("target_pos text must be 1..40 chars")
                out[raw_k] = sv
        return out

    @field_validator("ttl_hours", mode="before")
    @classmethod
    def _v_ttl_hours(cls, value: Any) -> int:
        return _reject_bool_int(value, field_name="ttl_hours")

    @field_validator("created_at", mode="before")
    @classmethod
    def _v_created_at(cls, value: Any) -> str:
        return _validate_optional_text(value, max_len=64, field_name="created_at")


class BiliDraftItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["bili_draft"]
    id: str
    text: str
    topic_hint: str = ""
    source_bvids: list[str] = Field(default_factory=list)
    created_at: str = ""

    @field_validator("id", mode="before")
    @classmethod
    def _v_id(cls, value: Any) -> str:
        return _validate_item_id(value)

    @field_validator("text", mode="before")
    @classmethod
    def _v_text(cls, value: Any) -> str:
        return _validate_nonempty_text(value, max_len=800, field_name="text")

    @field_validator("topic_hint", mode="before")
    @classmethod
    def _v_topic_hint(cls, value: Any) -> str:
        return _validate_optional_text(value, max_len=120, field_name="topic_hint")

    @field_validator("source_bvids", mode="before")
    @classmethod
    def _v_source_bvids(cls, value: Any) -> list[str]:
        if value is None:
            return []
        if not isinstance(value, list) or len(value) > 5:
            raise ValueError("source_bvids must be a list of at most 5 BV IDs")
        out: list[str] = []
        for raw in value:
            if not isinstance(raw, str):
                raise ValueError("bvid must be string")
            cleaned = raw.strip()
            if not _BVID_RE.fullmatch(cleaned):
                raise ValueError("invalid bvid format")
            if cleaned not in out:
                out.append(cleaned)
        return out

    @field_validator("created_at", mode="before")
    @classmethod
    def _v_created_at(cls, value: Any) -> str:
        return _validate_optional_text(value, max_len=64, field_name="created_at")


class WorldMorningSeedItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["world_morning_seed"]
    id: str
    day: str
    theme: str
    narrative_seed: str
    suggested_focus: list[str] = Field(default_factory=list)
    ttl_hours: int = Field(default=24, ge=6, le=48)
    created_at: str = ""

    @field_validator("id", mode="before")
    @classmethod
    def _v_id(cls, value: Any) -> str:
        return _validate_item_id(value)

    @field_validator("day", mode="before")
    @classmethod
    def _v_day(cls, value: Any) -> str:
        return _validate_day(value)

    @field_validator("theme", mode="before")
    @classmethod
    def _v_theme(cls, value: Any) -> str:
        return _validate_nonempty_text(value, max_len=80, field_name="theme")

    @field_validator("narrative_seed", mode="before")
    @classmethod
    def _v_narrative_seed(cls, value: Any) -> str:
        return _validate_nonempty_text(value, max_len=400, field_name="narrative_seed")

    @field_validator("suggested_focus", mode="before")
    @classmethod
    def _v_suggested_focus(cls, value: Any) -> list[str]:
        return _validate_string_list(
            value, max_items=5, max_item_len=80, field_name="suggested_focus"
        )

    @field_validator("ttl_hours", mode="before")
    @classmethod
    def _v_ttl_hours(cls, value: Any) -> int:
        return _reject_bool_int(value, field_name="ttl_hours")

    @field_validator("created_at", mode="before")
    @classmethod
    def _v_created_at(cls, value: Any) -> str:
        return _validate_optional_text(value, max_len=64, field_name="created_at")


class BiliStudyNoteItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["bili_study_note"]
    id: str
    bvid: str
    title: str
    summary: str
    tags: list[str] = Field(default_factory=list)
    created_at: str = ""

    @field_validator("id", mode="before")
    @classmethod
    def _v_id(cls, value: Any) -> str:
        return _validate_item_id(value)

    @field_validator("bvid", mode="before")
    @classmethod
    def _v_bvid(cls, value: Any) -> str:
        if not isinstance(value, str):
            raise ValueError("bvid must be string")
        cleaned = value.strip()
        if not _BVID_RE.fullmatch(cleaned):
            raise ValueError("invalid bvid format")
        return cleaned

    @field_validator("title", mode="before")
    @classmethod
    def _v_title(cls, value: Any) -> str:
        return _validate_nonempty_text(value, max_len=160, field_name="title")

    @field_validator("summary", mode="before")
    @classmethod
    def _v_summary(cls, value: Any) -> str:
        return _validate_nonempty_text(value, max_len=1000, field_name="summary")

    @field_validator("tags", mode="before")
    @classmethod
    def _v_tags(cls, value: Any) -> list[str]:
        return _validate_string_list(value, max_items=6, max_item_len=32, field_name="tags")

    @field_validator("created_at", mode="before")
    @classmethod
    def _v_created_at(cls, value: Any) -> str:
        return _validate_optional_text(value, max_len=64, field_name="created_at")


AutomationInboxItem = Annotated[
    DiarySummaryItem
    | McStrategyItem
    | BiliDraftItem
    | WorldMorningSeedItem
    | BiliStudyNoteItem
    | BiliWatchResultItem
    | OwnerDigestItem
    | WorldMorningPlanItem
    | WorldRevisionPlanItem
    | DreamChapterItem,
    Field(discriminator="kind"),
]


class AutomationInboxPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1]
    updated_at: str = ""
    items: list[AutomationInboxItem] = Field(default_factory=list, max_length=MAX_INBOX_ITEMS)

    @field_validator("schema_version", mode="before")
    @classmethod
    def _v_schema_version(cls, value: Any) -> int:
        v = _reject_bool_int(value, field_name="schema_version")
        if v != 1:
            raise ValueError("schema_version must be 1")
        return v

    @field_validator("updated_at", mode="before")
    @classmethod
    def _v_updated_at(cls, value: Any) -> str:
        return _validate_optional_text(value, max_len=64, field_name="updated_at")


def _parse_strict_json_object(raw: bytes, *, public_arguments: bool = False) -> dict[str, Any]:
    def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key, val in pairs:
            if key in out:
                raise ValueError("duplicate_json_key")
            # object_pairs_hook visits every object, including objects nested in arrays.
            if public_arguments and _SENSITIVE_KEY_RE.search(clean_text(key)):
                raise ValueError("sensitive argument")
            out[key] = val
        return out

    def _reject_const(_token: str) -> Any:
        raise ValueError("invalid_json_constant")

    parsed = json.loads(
        raw.decode("utf-8"),
        object_pairs_hook=_unique_pairs,
        parse_constant=_reject_const,
    )
    if not isinstance(parsed, dict):
        raise ValueError("json_root_must_be_object")
    return parsed


def _safe_detail(raw: Any, *, default: str = "") -> str:
    cleaned = str(raw or "").strip()[:96]
    if _SAFE_DETAIL_RE.fullmatch(cleaned):
        return cleaned
    return default


def _compact_ledger_payload(payload: dict[str, Any], *, max_chars: int = 900) -> dict[str, Any]:
    """Ensure a dict serializes safely under EventLedger's 1024-char JSON payload cap."""
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    if len(encoded) <= max_chars:
        return payload

    out = dict(payload)
    # Progressively tighten verbose fields while keeping structure intact.
    if isinstance(out.get("steps"), list):
        out["steps"] = [str(s)[:80] for s in out["steps"][:8]]
    if isinstance(out.get("materials"), dict):
        out["materials"] = dict(list(out["materials"].items())[:10])
    if isinstance(out.get("objective"), str) and len(out["objective"]) > 180:
        out["objective"] = trim_complete_text(out["objective"], 180)
    if isinstance(out.get("summary"), str) and len(out["summary"]) > 360:
        out["summary"] = trim_complete_text(out["summary"], 360)
    if isinstance(out.get("narrative_seed"), str) and len(out["narrative_seed"]) > 240:
        out["narrative_seed"] = trim_complete_text(out["narrative_seed"], 240)

    if len(json.dumps(out, ensure_ascii=False, separators=(",", ":"))) <= max_chars:
        return out

    if isinstance(out.get("steps"), list):
        out["steps"] = [str(s)[:60] for s in out["steps"][:5]]
    if isinstance(out.get("materials"), dict):
        out["materials"] = dict(list(out["materials"].items())[:6])
    if isinstance(out.get("summary"), str) and len(out["summary"]) > 180:
        out["summary"] = trim_complete_text(out["summary"], 180)
    if len(json.dumps(out, ensure_ascii=False, separators=(",", ":"))) <= max_chars:
        return out

    compact: dict[str, Any] = {}
    for key in ("day", "bvid", "title", "theme", "objective", "expires_at"):
        if key in out:
            val = out[key]
            compact[key] = str(val)[:100] if isinstance(val, str) else val
    return compact


class AutomationBridge:
    """Bidirectional Drive JSON exchange engine with 0-LLM export and screened inbox dispatch."""

    def __init__(
        self,
        service: Any,
        *,
        drive: Any = None,
        transfer: Callable[[], Any] = nullcontext,
        diary: Any = None,
        event_ledger: Any = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.svc = service
        self.s = service.s
        self.store = service.store
        self.drive = drive if drive is not None else getattr(service, "drive", None)
        self.transfer = transfer
        self._diary_ref = diary
        self._ledger_ref = event_ledger
        self.clock = clock
        self.zone = ZoneInfo(getattr(self.s, "bot_timezone", "Asia/Shanghai"))
        self._init_lock = asyncio.Lock()
        self._export_lock = asyncio.Lock()
        self._poll_lock = asyncio.Lock()
        self._ingest_lock = asyncio.Lock()
        self._config_lock = asyncio.Lock()
        self._wakeup = asyncio.Event()
        self._initialized = False
        self._config_source: Literal["env", "sqlite"] = "env"
        self._env_config = self._snapshot_settings()

    def _snapshot_settings(self) -> dict[str, Any]:
        return {
            "automation_bridge_enabled": bool(getattr(self.s, "automation_bridge_enabled", False)),
            "bili_patrol_delegate_to_automation": bool(
                getattr(self.s, "bili_patrol_delegate_to_automation", False)
            ),
            "bili_patrol_fallback_hours": max(
                1, min(24, int(getattr(self.s, "bili_patrol_fallback_hours", 4)))
            ),
            "automation_diary_skip_paid_llm": bool(
                getattr(self.s, "automation_diary_skip_paid_llm", False)
            ),
            "automation_bridge_export_interval_seconds": max(
                300,
                min(86400, int(getattr(self.s, "automation_bridge_export_interval_seconds", 1800))),
            ),
            "automation_bridge_inbox_interval_seconds": max(
                60,
                min(86400, int(getattr(self.s, "automation_bridge_inbox_interval_seconds", 600))),
            ),
        }

    @property
    def enabled(self) -> bool:
        return bool(getattr(self.s, "automation_bridge_enabled", False))

    @property
    def export_interval_seconds(self) -> int:
        return max(
            300,
            min(86400, int(getattr(self.s, "automation_bridge_export_interval_seconds", 1800))),
        )

    @property
    def inbox_interval_seconds(self) -> int:
        return max(
            60,
            min(86400, int(getattr(self.s, "automation_bridge_inbox_interval_seconds", 600))),
        )

    def _diary(self) -> Any:
        return getattr(self.svc, "diary", None) or self._diary_ref

    def _event_ledger(self) -> Any:
        return getattr(self.svc, "event_ledger", None) or self._ledger_ref

    def _gateway(self) -> Any:
        return getattr(self.svc, "ai", None)

    def _bili_drafts(self) -> Any:
        return getattr(self.svc, "bili_drafts", None)

    def _all_secrets(self) -> list[str]:
        seen: list[str] = []
        for raw in (
            *(getattr(self.svc, "secrets", None) or ()),
            *configured_secrets(self.s),
        ):
            if isinstance(raw, str) and len(raw) >= 6 and raw not in seen:
                seen.append(raw)
        return sorted(seen, key=len, reverse=True)

    def _scrub_text(self, raw: Any, *, limit: int = 400) -> str:
        text = clean_text(str(raw or ""))
        if not text:
            return ""
        for secret in self._all_secrets():
            if len(secret) >= 6 and secret in text:
                text = text.replace(secret, "[redacted]")
        text = _INLINE_CRED_RE.sub("[redacted]", text)
        text = CREDENTIAL_RE.sub("[redacted]", text)
        if len(text) > limit:
            text = trim_complete_text(text, limit)
        return text

    def _scrub_export_value(
        self,
        value: Any,
        *,
        remaining_depth: int = 6,
        max_str: int = 600,
        max_items: int = 24,
        _secrets: list[str] | None = None,
    ) -> Any:
        # A terminal value below a depth-six list can be a waypoint coordinate,
        # chest item or milestone. Bound recursion only for further containers.
        if value is None or isinstance(value, bool | int | float):
            if isinstance(value, float) and not math.isfinite(value):
                return 0.0
            return value
        if isinstance(value, str):
            return self._scrub_text(value, limit=max_str)
        if remaining_depth < 0:
            return ""
        secrets = self._all_secrets() if _secrets is None else _secrets
        if isinstance(value, dict):
            out: dict[str, Any] = {}
            for raw_k, raw_v in list(value.items())[:max_items]:
                key = str(raw_k)
                if (
                    not key
                    or _SENSITIVE_KEY_RE.search(key)
                    or CREDENTIAL_RE.search(key)
                    or _INLINE_CRED_RE.search(key)
                    or any(s in key for s in secrets)
                ):
                    continue
                out[key[:64]] = self._scrub_export_value(
                    raw_v,
                    remaining_depth=remaining_depth - 1,
                    max_str=max_str,
                    max_items=max_items,
                    _secrets=secrets,
                )
            return out
        if isinstance(value, list | tuple):
            return [
                self._scrub_export_value(
                    item,
                    remaining_depth=remaining_depth - 1,
                    max_str=max_str,
                    max_items=max_items,
                    _secrets=secrets,
                )
                for item in list(value)[:max_items]
            ]
        return self._scrub_text(str(value), limit=max_str)

    async def _table_exists(self, table_name: str) -> bool:
        row = await self.store.one(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table_name,)
        )
        return row is not None

    def _apply_config_dict(self, data: dict[str, Any]) -> None:
        if isinstance(data.get("bili_patrol_delegate_to_automation"), bool):
            self.s.bili_patrol_delegate_to_automation = data["bili_patrol_delegate_to_automation"]
        hours = data.get("bili_patrol_fallback_hours")
        if type(hours) is int:
            self.s.bili_patrol_fallback_hours = max(1, min(24, hours))
        if "automation_bridge_enabled" in data and isinstance(
            data["automation_bridge_enabled"], bool
        ):
            self.s.automation_bridge_enabled = data["automation_bridge_enabled"]
        if "automation_diary_skip_paid_llm" in data and isinstance(
            data["automation_diary_skip_paid_llm"], bool
        ):
            self.s.automation_diary_skip_paid_llm = data["automation_diary_skip_paid_llm"]
        if "automation_bridge_export_interval_seconds" in data:
            raw_exp = data["automation_bridge_export_interval_seconds"]
            if not isinstance(raw_exp, bool) and isinstance(raw_exp, int):
                self.s.automation_bridge_export_interval_seconds = max(300, min(86400, raw_exp))
        if "automation_bridge_inbox_interval_seconds" in data:
            raw_inb = data["automation_bridge_inbox_interval_seconds"]
            if not isinstance(raw_inb, bool) and isinstance(raw_inb, int):
                self.s.automation_bridge_inbox_interval_seconds = max(60, min(86400, raw_inb))

    async def initialize(self) -> None:
        if self._initialized:
            return
        async with self._init_lock:
            if self._initialized:
                return
            async with self.store.transaction():
                await exec_ddl_statements(self.store.db, SCHEMA)
                await exec_ddl_statements(self.store.db, automation_staging.SCHEMA)
                await exec_ddl_statements(self.store.db, bili_automation.SCHEMA)
                await self.store.db.execute(
                    "INSERT OR IGNORE INTO automation_bridge_state(id, updated_at) VALUES (1, 0)"
                )
            raw_blob = None
            if hasattr(self.store, "get_admin_config_blob"):
                raw_blob = await self.store.get_admin_config_blob(ADMIN_CONFIG_KEY)
            else:
                async with self.store.lock:
                    if await self._table_exists("admin_config"):
                        row = await self.store.one(
                            "SELECT payload FROM admin_config WHERE key=?", (ADMIN_CONFIG_KEY,)
                        )
                        raw_blob = bytes(row[0]) if row is not None and row[0] else None
            if raw_blob:
                try:
                    loaded = self.store.vault.open(ADMIN_CONFIG_VAULT_CTX, raw_blob)
                except Exception:
                    loaded = None
                if isinstance(loaded, dict):
                    self._apply_config_dict(loaded)
                    self._config_source = "sqlite"
            self._initialized = True

    async def _load_state(self) -> dict[str, Any]:
        await self.initialize()
        async with self.store.lock:
            row = await self.store.one("SELECT * FROM automation_bridge_state WHERE id=1")
        if row is None:
            return {
                "export_file_id": "",
                "export_sha256": "",
                "last_export_at": None,
                "last_export_error": "",
                "inbox_file_id": "",
                "inbox_sha256": "",
                "last_inbox_poll_at": None,
                "last_inbox_error": "",
                "updated_at": 0.0,
            }
        return dict(row)

    async def _save_state(self, **fields: Any) -> None:
        await self.initialize()
        allowed = {
            "export_file_id",
            "export_sha256",
            "last_export_at",
            "last_export_error",
            "inbox_file_id",
            "inbox_sha256",
            "last_inbox_poll_at",
            "last_inbox_error",
        }
        updates = {k: v for k, v in fields.items() if k in allowed}
        if not updates:
            return
        updates["updated_at"] = self.clock()
        clauses = ", ".join(f"{k}=?" for k in updates)
        async with self.store.transaction():
            await self.store.db.execute(
                "INSERT OR IGNORE INTO automation_bridge_state(id, updated_at) VALUES (1, 0)"
            )
            await self.store.db.execute(
                f"UPDATE automation_bridge_state SET {clauses} WHERE id=1",
                tuple(updates.values()),
            )

    def current_config(self) -> dict[str, Any]:
        return {
            **self._snapshot_settings(),
            "source": self._config_source,
            "environment": dict(self._env_config),
        }

    async def update_config(
        self,
        *,
        automation_bridge_enabled: bool | None = None,
        automation_diary_skip_paid_llm: bool | None = None,
        bili_patrol_delegate_to_automation: bool | None = None,
        bili_patrol_fallback_hours: int | None = None,
        automation_bridge_export_interval_seconds: int | None = None,
        automation_bridge_inbox_interval_seconds: int | None = None,
        reset: bool = False,
    ) -> dict[str, Any]:
        await self.initialize()
        async with self._config_lock:
            runtime = getattr(self.store, "runtime", None)
            if reset:
                if runtime is not None and hasattr(runtime, "delete_config"):
                    await runtime.delete_config(ADMIN_CONFIG_KEY)
                elif hasattr(self.store, "delete_admin_config"):
                    await self.store.delete_admin_config(ADMIN_CONFIG_KEY)
                self._apply_config_dict(self._env_config)
                self._config_source = "env"
                self._wakeup.set()
                return self.current_config()

            merged = self._snapshot_settings()
            if bili_patrol_delegate_to_automation is not None:
                merged["bili_patrol_delegate_to_automation"] = bool(
                    bili_patrol_delegate_to_automation
                )
            if bili_patrol_fallback_hours is not None:
                merged["bili_patrol_fallback_hours"] = max(
                    1, min(24, int(bili_patrol_fallback_hours))
                )
            if automation_bridge_enabled is not None:
                merged["automation_bridge_enabled"] = bool(automation_bridge_enabled)
            if automation_diary_skip_paid_llm is not None:
                merged["automation_diary_skip_paid_llm"] = bool(automation_diary_skip_paid_llm)
            if automation_bridge_export_interval_seconds is not None:
                merged["automation_bridge_export_interval_seconds"] = max(
                    300, min(86400, int(automation_bridge_export_interval_seconds))
                )
            if automation_bridge_inbox_interval_seconds is not None:
                merged["automation_bridge_inbox_interval_seconds"] = max(
                    60, min(86400, int(automation_bridge_inbox_interval_seconds))
                )

            if runtime is not None and hasattr(runtime, "save_config"):
                await runtime.save_config(ADMIN_CONFIG_KEY, merged)
            elif hasattr(self.store, "set_admin_config_blob"):
                sealed = self.store.vault.seal(ADMIN_CONFIG_VAULT_CTX, merged)
                await self.store.set_admin_config_blob(ADMIN_CONFIG_KEY, sealed)
            else:
                sealed = self.store.vault.seal(ADMIN_CONFIG_VAULT_CTX, merged)
                async with self.store.transaction():
                    await self.store.db.execute(
                        "INSERT INTO admin_config VALUES (?,?) ON CONFLICT(key) "
                        "DO UPDATE SET payload=excluded.payload",
                        (ADMIN_CONFIG_KEY, sealed),
                    )
            self._apply_config_dict(merged)
            self._config_source = "sqlite"
            self._wakeup.set()
            return self.current_config()

    # ── 0-LLM Export Builders ────────────────────────────────────────────────

    async def _export_dreams(self, now: float) -> dict[str, Any]:
        block = {
            "enabled": False,
            "mode": "local",
            "worlds": list(WORLDS),
            "styles": list(STORIES),
            "motif_catalog": list(MOTIFS),
            "motifs": [],
            "recent": [],
        }
        journal = getattr(getattr(self.svc, "dreams", None), "journal", None)
        if not journal:
            return block
        try:
            async with self.store.lock:
                if not await self._table_exists("dream_settings"):
                    return block
                policy, revision = await journal.settings_tx()
                block.update(policy.model_dump(include={"enabled", "mode", "naps", "night_slots"}))
                if not policy.enabled:
                    return block
            midnight = datetime.fromtimestamp(now, self.zone).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            images = await public_images(self.svc, policy, now, since=midnight.timestamp())
            async with self.store.lock:
                if (await journal.settings_tx())[1] != revision:
                    return {**block, "enabled": False}
                block["recent"] = await journal.public_progress_tx(now)
                if self._diary() and await self._table_exists("roaming_events"):
                    images.extend(
                        await diary_images_tx(self._diary(), policy, now, today_only=True)
                    )
            block["motifs"] = sorted({i.motif for i in images if i.motif in MOTIFS})
        except Exception:
            log.info("event=automation_dreams_export_unavailable")
        return block

    async def _export_owner_digest(self, today: date) -> dict[str, Any]:
        day = today.isoformat()
        start = datetime.combine(today, datetime.min.time(), self.zone)
        async with self.store.lock:
            cost = await digest_cost_tx(
                self.store, day, start.timestamp(), (start + timedelta(days=1)).timestamp()
            )
            row = await self.store.one(
                "SELECT MAX(r.generated_at) FROM proactive_schedule s "
                "LEFT JOIN owner_digest_receipts r ON r.id=s.id "
                "WHERE s.day=? AND s.kind='digest' AND s.status!='planned' HAVING COUNT(*)>0",
                (day,),
            )
        registry = getattr(self.svc, "modules", None)
        presence = getattr(registry, "presence_enabled_for", None)
        return {
            "day": day,
            "approximate_api_usd_including_reservations": cost,
            "attempted": row is not None,
            "generated": row is not None and row[0] is not None,
            "presence_enabled": bool(presence and presence(self.s.owner_delivery_platform)),
        }

    async def _export_patrol_diary(self, today_str: str, today_date: date) -> dict[str, Any]:
        diary = self._diary()
        today_digest: dict[str, Any] = {
            "day": today_str,
            "group_activity": {},
            "injection_attempts": 0,
            "public_summaries": [],
            "omitted_public_summaries": 0,
        }
        if diary is not None and hasattr(diary, "public_digest"):
            try:
                raw_digest = await diary.public_digest(today_str)
                if isinstance(raw_digest, dict):
                    raw_digest = dict(raw_digest)
                    raw_digest.pop("chat_excerpts", None)
                    today_digest = self._scrub_export_value(raw_digest, max_str=450, max_items=20)
            except Exception:
                pass

        since_day = (today_date - timedelta(days=6)).isoformat()
        recent_summaries: list[dict[str, Any]] = []
        async with self.store.lock:
            has_sum = await self._table_exists("roaming_summaries")
            has_pub = await self._table_exists("roaming_public_summaries")
            if has_sum:
                if has_pub:
                    rows = await self.store.all(
                        "SELECT s.day, s.status, s.created, s.payload, s.source_digest, "
                        "CASE WHEN p.day IS NOT NULL THEN 1 ELSE 0 END AS is_public "
                        "FROM roaming_summaries s "
                        "LEFT JOIN roaming_public_summaries p ON p.day = s.day "
                        "WHERE s.day >= ? ORDER BY s.day DESC LIMIT 7",
                        (since_day,),
                    )
                else:
                    rows = await self.store.all(
                        "SELECT day, status, created, payload, source_digest, 0 AS is_public "
                        "FROM roaming_summaries WHERE day >= ? ORDER BY day DESC LIMIT 7",
                        (since_day,),
                    )
            else:
                rows = []
            # A pre-upgrade daily summary can repeat an old directed milestone.
            # Preserve clean summaries generated from filtered inputs or public exports.
            is_clean_fn = getattr(diary, "summary_is_clean_tx", None)
            withheld = getattr(diary, "withheld_milestone_keys_tx", None)
            restricted_days: set[str] = set()
            for row in rows:
                if not row["is_public"]:
                    continue
                if callable(is_clean_fn):
                    if not await is_clean_fn(row["day"], row):
                        restricted_days.add(row["day"])
                elif callable(withheld) and await withheld(row["day"]):
                    restricted_days.add(row["day"])
        for row in rows:
            day_val = str(row["day"])
            status_val = str(row["status"])
            is_public = bool(row["is_public"]) and day_val not in restricted_days
            entry: dict[str, Any] = {
                "day": day_val,
                "status": status_val,
                "is_public": is_public,
                "created": float(row["created"]),
            }
            if is_public and status_val == "done" and row["payload"] is not None:
                try:
                    key = self.store.vault.digest("daily-summary", self.s.namespace, day_val)
                    opened = str(self.store.vault.open(key, row["payload"]))
                    entry["public_highlight"] = redact_public_summary(
                        self._scrub_text(opened, limit=600)
                    )[:600]
                except Exception:
                    pass
            recent_summaries.append(entry)

        return {
            "public_digest": today_digest,
            "recent_summaries": recent_summaries,
        }

    async def _export_minecraft(self, now: float) -> dict[str, Any]:
        ledger = self._event_ledger()
        active_strategy_plan: dict[str, Any] | None = None
        pending_build_plans: list[dict[str, Any]] = []
        recent_session_recaps: list[dict[str, Any]] = []

        if ledger is not None and hasattr(ledger, "read"):
            try:
                build_items = await ledger.read(
                    event_type="mc_build_plan",
                    include_owner_private=False,
                    include_settled=False,
                    limit=5,
                    now=now,
                )
                for ev in build_items:
                    pending_build_plans.append(
                        self._scrub_export_value(
                            {
                                "id": ev.id,
                                "dedupe_key": ev.dedupe_key,
                                "summary": ev.summary,
                                "payload": ev.payload,
                                "created_at": ev.created_at,
                                "expires_at": ev.expires_at,
                            },
                            max_str=260,
                            max_items=12,
                        )
                    )
            except Exception:
                pass

        kv_metadata: dict[str, Any] = {}
        async with self.store.lock:
            has_kv = await self._table_exists("plugin_kv_state")
            kv_rows = (
                await self.store.all(
                    "SELECT state_key, payload, updated FROM plugin_kv_state "
                    "WHERE plugin_id=? AND state_key IN (?,?,?,?)",
                    (MC_STRATEGY_KV_PLUGIN_ID, *_MC_SAFE_KV_KEYS),
                )
                if has_kv
                else []
            )
            public_recaps = []
            if await self._table_exists("global_events"):
                # Stream the indexed history until five *public* pulses are
                # collected. Hidden entries must not push public ones out.
                async with self.store.db.execute(
                    "SELECT id, created_at, payload_json FROM global_events "
                    "WHERE source_module='minecraft' AND event_type='mc_session_recap' "
                    "ORDER BY created_at DESC, rowid DESC LIMIT 200"
                ) as cursor:
                    async for row in cursor:
                        try:
                            parsed = json.loads(row["payload_json"])
                        except (TypeError, ValueError, RecursionError):
                            continue
                        if isinstance(parsed, dict) and (public := public_mc_recap(parsed)):
                            public_recaps.append((row["id"], row["created_at"], public))
                            if len(public_recaps) == 5:
                                break

        for row in kv_rows:
            skey = str(row["state_key"])
            aad = f"{_VAULT_KV_PREFIX}{MC_STRATEGY_KV_PLUGIN_ID}:{skey}"
            try:
                opened = self.store.vault.open(aad, row["payload"])
            except Exception:
                continue
            if skey == "mc_progression_state":
                if not isinstance(opened, dict):
                    continue
                daily = opened.get("daily_recap")
                opened = {k: opened[k] for k in _MC_PROGRESS_FIELDS if k in opened}
                if isinstance(daily, dict) and (public := public_mc_recap(daily)):
                    opened["daily_recap"] = public
            cleaned_val = self._scrub_export_value(
                opened, max_str=200, max_items=24 if skey == "mc_waypoints" else 16
            )
            kv_metadata[skey] = {
                "updated": float(row["updated"]),
                "value": cleaned_val,
            }
            if skey == MC_STRATEGY_KV_KEY:
                # The installed SDK reads this KV document. Ledger entries are
                # historical evidence, not a second active strategy source.
                strategy = resolve_mc_strategy(opened, now=now)
                if strategy is not None:
                    document, _ = strategy
                    active_strategy_plan = self._scrub_export_value(
                        document, max_str=200, max_items=16
                    )

        for event_id, created_at, public in public_recaps:
            recent_session_recaps.append(
                self._scrub_export_value(
                    {
                        "id": str(event_id),
                        "created_at": float(created_at),
                        "summary": public.get("patrol_summary", ""),
                        "title": public.get("stage_label", ""),
                        "payload": public,
                    },
                    max_str=280,
                    max_items=16,
                )
            )

        # Live session recaps are transient world events. Only use the legacy
        # commitment history if no public pulse is available.
        if not recent_session_recaps and ledger is not None and hasattr(ledger, "read"):
            try:
                recap_items = await ledger.read(
                    source_module="minecraft",
                    event_type="mc_session_recap",
                    include_owner_private=False,
                    include_settled=True,
                    newest_first=True,
                    limit=5,
                    now=now,
                )
                for ev in recap_items:
                    public = public_mc_recap(ev.payload)
                    if not public:
                        continue
                    recent_session_recaps.append(
                        self._scrub_export_value(
                            {
                                "id": ev.id,
                                "status": ev.status,
                                "summary": public.get("patrol_summary", ""),
                                "payload": public,
                                "created_at": ev.created_at,
                            },
                            max_str=280,
                            max_items=12,
                        )
                    )
            except Exception:
                pass

        return {
            "active_strategy_plan": active_strategy_plan,
            "pending_build_plans": pending_build_plans,
            "recent_session_recaps": recent_session_recaps,
            "kv_metadata": kv_metadata,
        }

    async def _export_bilibili(self, now: float) -> dict[str, Any]:
        secrets = self._all_secrets()
        snapshot = getattr(getattr(self.svc, "bili_watcher", None), "public_patrol_snapshot", None)
        watched, runs = await snapshot(now=now) if callable(snapshot) else (None, None)
        async with self.store.lock:
            has_watched = watched is None and await self._table_exists("bili_watched_history")
            has_runs = runs is None and await self._table_exists("bili_patrol_runs")
            has_drafts = await self._table_exists("bili_dynamic_drafts")
            watched_rows = watched or []
            if has_watched:
                has_priority = await self._table_exists("bili_private_share_priority")
                public_only = (
                    "AND NOT EXISTS (SELECT 1 FROM bili_private_share_priority p "
                    "WHERE p.bvid=h.bvid AND p.expires_at>?) "
                    if has_priority
                    else ""
                )
                watched_rows = await self.store.all(
                    "SELECT bvid, created, summary FROM bili_watched_history h "
                    "WHERE status='done' AND summary IS NOT NULL "
                    f"{public_only}ORDER BY created DESC LIMIT 15",
                    (now,) if has_priority else (),
                )
            run_rows = runs or []
            if has_runs:
                run_rows = await self.store.all(
                    "SELECT id, day, slot, status, created, reason "
                    "FROM bili_patrol_runs ORDER BY created DESC LIMIT 10"
                )
            pending_drafts = 0
            created_today = 0
            created_today_automation = 0
            if has_drafts:
                day_start = (
                    datetime.fromtimestamp(now, self.zone)
                    .replace(hour=0, minute=0, second=0, microsecond=0)
                    .timestamp()
                )
                p_row = await self.store.one(
                    "SELECT COUNT(*) FROM bili_dynamic_drafts WHERE status='pending_approval'"
                )
                c_row = await self.store.one(
                    "SELECT COUNT(*) FROM bili_dynamic_drafts WHERE created_at>=?",
                    (day_start,),
                )
                a_row = await self.store.one(
                    "SELECT COUNT(*) FROM bili_dynamic_drafts "
                    "WHERE created_at>=? AND source='automation_bridge'",
                    (day_start,),
                )
                pending_drafts = int(p_row[0]) if p_row is not None else 0
                created_today = int(c_row[0]) if c_row is not None else 0
                created_today_automation = int(a_row[0]) if a_row is not None else 0

        watched_history: list[dict[str, Any]] = []
        for row in watched_rows:
            bvid = str(row["bvid"])
            try:
                raw_sum = (
                    str(self.store.vault.open("bili-learn:" + bvid, row["summary"]))
                    if has_watched
                    else row["summary"]
                )
                scrubbed = safe_output(clean_text(raw_sum), secrets, limit=400)
                public_sum = redact_public_summary(scrubbed)[:400]
            except Exception:
                continue
            watched_history.append(
                {
                    "bvid": bvid,
                    "created": float(row["created"]),
                    "summary": public_sum,
                }
            )

        patrol_runs = [
            {
                "id": str(row["id"]),
                "day": str(row["day"]),
                "slot": str(row["slot"]),
                "status": str(row["status"]),
                "created": float(row["created"]),
                "reason": self._scrub_text(row["reason"], limit=120) if row["reason"] else "",
            }
            for row in run_rows
        ]

        return {
            "watched_history": watched_history,
            "pending_candidates": await bili_automation.pending(self, now),
            "patrol_runs": patrol_runs,
            "drafts_quota": {
                "pending": pending_drafts,
                "max_pending": MAX_PENDING_DRAFTS,
                "created_today": created_today,
                "created_today_automation": created_today_automation,
            },
        }

    def _activity_windows(self, day: date, now: float) -> list[list[str]]:
        engine = getattr(self.svc, "life_engine", None)
        if engine is None:
            return []
        return [
            [
                datetime.fromtimestamp(start, self.zone).strftime("%H:%M"),
                end_dt.strftime("%H:%M")
                if (end_dt := datetime.fromtimestamp(end, self.zone)).date() == day
                else "24:00",
            ]
            for start, end in engine.planner.calendar(day).windows
            if end > now
        ]

    def _tomorrow_planning(self, now: float, public_events: list[dict]) -> dict[str, Any]:
        day = datetime.fromtimestamp(now, self.zone).date() + timedelta(days=1)
        block = {
            "day": day.isoformat(),
            "activity_windows": self._activity_windows(day, now),
            "offered": [],
            "public_ledger": [
                {k: ev[k] for k in ("event_type", "summary", "due_at", "expires_at")}
                for ev in public_events[:10]
            ],
        }
        engine = getattr(self.svc, "life_engine", None)
        if engine and engine.config.enabled:
            public = public_action_owners(engine)
            block["offered"] = [
                {
                    "name": row["name"],
                    "module": row["module"],
                    "description": self._scrub_text(row["description"], limit=90),
                }
                for row in engine.catalog.view(engine.config.action_modes, planner=True)
                if row["audience"] != "owner" and public.get(row["name"]) == row["module"]
            ][:24]
        return block

    async def _today_revision(self, now: float, tomorrow: dict) -> dict[str, Any]:
        local = datetime.fromtimestamp(now, self.zone)
        day = local.date().isoformat()
        block = {
            "day": day,
            "now_local": local.strftime("%H:%M"),
            "activity_windows": self._activity_windows(local.date(), now),
            "current_state": {},
            "offered": tomorrow["offered"],
            "today_agenda": [],
            "public_ledger": tomorrow["public_ledger"],
        }
        engine = getattr(self.svc, "life_engine", None)
        world = getattr(self.svc, "world_state", None)
        if not engine or not world:
            return block
        # Never request a full planner snapshot, sensor payload, or owner context for export.
        public = public_action_owners(engine)
        current = world.current
        state = block["current_state"]
        state.update(
            current_module=current.current_module
            if current.current_module in public.values()
            else "idle",
            focus_level=current.focus_level,
            energy=current.energy,
            boredom=current.boredom,
            day_rest_available=False,
        )
        if current.mood in PUBLIC_PLAN_MOODS:
            state["mood"] = current.mood
        active = engine.active_session_exit() if state["current_module"] != "idle" else None
        if active and public.get(active[1].name) == active[0].module_id:
            state["active_session_exit_action"] = active[1].name
        if world.experience.ready and engine.day_rest_limit(now) > now:
            preferences = await world.experience.preferences(
                now, allow_release_mc=bool(active and active[0].module_id == "minecraft")
            )
            state["day_rest_available"] = preferences["day_rest_available"]
        async with self.store.lock:
            if not await self._table_exists("life_agenda_items"):
                return block
            rows = await agenda_items(self.store, day, public_actions=public)
        # Keep upcoming work editable even after a busy morning.
        future, history = [], []
        for row in rows:
            if row["status"] == "pending" and row["execute_after"] > now:
                future.append(row)
            else:
                history.append(row)
        block["today_agenda"] = [
            {
                "id": row["id"],
                "action": row["action_name"],
                "time": datetime.fromtimestamp(row["execute_after"], self.zone).strftime("%H:%M"),
                "status": row["status"],
                "note": redact_public_summary(self._scrub_text(row["note"], limit=100))[:100],
            }
            for row in (future + history[::-1])[:16]
        ]
        return block

    async def _export_world_state(self, now: float) -> dict[str, Any]:
        recent_runs: list[dict[str, Any]] = []
        ledger = self._event_ledger()
        remote = getattr(ledger, "is_remote", False) is True
        expiring_summary: dict[str, Any] = {
            "total_pending": 0,
            "expiring_24h_total": 0,
            "by_visibility": {"public": 0, "owner_private": 0},
            "expiring_24h_by_type": {},
        }
        async with self.store.lock:
            if await self._table_exists("life_plan_runs"):
                cols = {
                    r["name"] for r in await self.store.all("PRAGMA table_info(life_plan_runs)")
                }
                opt_cols = [c for c in ("plan_module", "plan_focus", "plan_mood") if c in cols]
                select_cols = ", ".join(
                    [
                        "id",
                        "day",
                        "started",
                        "trigger",
                        "source",
                        "outcome",
                        "candidates",
                        "accepted",
                        "avoided",
                        *opt_cols,
                    ]
                )
                run_rows = await self.store.all(
                    f"SELECT {select_cols} FROM life_plan_runs ORDER BY started DESC LIMIT 10"
                )
                for row in run_rows:
                    item: dict[str, Any] = {
                        "id": str(row["id"]),
                        "day": str(row["day"]),
                        "started": float(row["started"]),
                        "trigger": str(row["trigger"]),
                        "source": str(row["source"]),
                        "outcome": str(row["outcome"]),
                        "candidates": int(row["candidates"] or 0),
                        "accepted": int(row["accepted"] or 0),
                        "avoided": int(row["avoided"] or 0),
                    }
                    for oc in opt_cols:
                        if oc == "plan_mood" and row[oc] not in PUBLIC_PLAN_MOODS:
                            continue
                        if row[oc]:
                            item[oc] = self._scrub_text(row[oc], limit=80)
                    recent_runs.append(item)

            # Strictly COUNT-ONLY on event_ledger metadata: NEVER read or decrypt body_blob here.
            if not remote and await self._table_exists("event_ledger"):
                horizon = now + 86400.0
                vis_rows = await self.store.all(
                    "SELECT visibility, COUNT(*) AS cnt, "
                    "COALESCE(SUM(CASE WHEN expires_at <= ? THEN 1 ELSE 0 END), 0) AS exp_cnt "
                    "FROM event_ledger WHERE status='pending' AND expires_at > ? "
                    "GROUP BY visibility",
                    (horizon, now),
                )
                for row in vis_rows:
                    vis = str(row["visibility"])
                    cnt = int(row["cnt"] or 0)
                    exp_cnt = int(row["exp_cnt"] or 0)
                    expiring_summary["total_pending"] += cnt
                    expiring_summary["expiring_24h_total"] += exp_cnt
                    if vis in expiring_summary["by_visibility"]:
                        expiring_summary["by_visibility"][vis] = cnt
                type_rows = await self.store.all(
                    "SELECT event_type, COUNT(*) AS cnt "
                    "FROM event_ledger "
                    "WHERE status='pending' AND expires_at > ? AND expires_at <= ? "
                    "GROUP BY event_type ORDER BY cnt DESC LIMIT 16",
                    (now, horizon),
                )
                expiring_summary["expiring_24h_by_type"] = {
                    str(row["event_type"]): int(row["cnt"] or 0) for row in type_rows
                }

        active_public_events: list[dict[str, Any]] = []
        if remote:
            # The remote world endpoint cannot count private commitments or
            # expirations without fetching their contents. Never query an old
            # local ledger, or ask the owner endpoint for bodies to count.
            expiring_summary = {
                "source": "remote",
                "complete": False,
                "total_pending": None,
                "expiring_24h_total": None,
                "by_visibility": {"public": None, "owner_private": None},
                "expiring_24h_by_type": None,
            }
        if ledger is not None and hasattr(ledger, "read"):
            try:
                if remote:
                    events, public_count = await ledger.remote_public_pending(now=now, limit=20)
                    expiring_summary["by_visibility"]["public"] = public_count
                else:
                    events = await ledger.read(
                        include_owner_private=False,
                        include_settled=False,
                        limit=20,
                        now=now,
                    )
                for ev in events:
                    if ev.visibility != "public" or ev.expires_at <= now:
                        continue
                    summary, payload = ev.summary, ev.payload
                    if ev.event_type == "mc_session_recap":
                        public = public_mc_recap(payload)
                        if not public:
                            continue
                        summary, payload = public.get("patrol_summary", ""), public
                    active_public_events.append(
                        self._scrub_export_value(
                            {
                                "id": ev.id,
                                "dedupe_key": ev.dedupe_key,
                                "source_module": ev.source_module,
                                "target_module": ev.target_module,
                                "event_type": ev.event_type,
                                "due_at": ev.due_at,
                                "expires_at": ev.expires_at,
                                "summary": summary,
                                "payload": payload,
                            },
                            max_str=220,
                            max_items=12,
                        )
                    )
            except Exception:
                pass

        tomorrow = self._tomorrow_planning(now, active_public_events)
        return {
            "recent_life_plan_runs": recent_runs,
            "active_public_events": active_public_events,
            "tomorrow_planning": tomorrow,
            "today_revision": await self._today_revision(now, tomorrow),
            "expiring_commitments_summary": expiring_summary,
        }

    async def _export_ops_telemetry(self, now: float, today_date: date) -> dict[str, Any]:
        yesterday_str = (today_date - timedelta(days=1)).isoformat()
        start_7d_str = (today_date - timedelta(days=6)).isoformat()
        end_7d_str = today_date.isoformat()

        async with self.store.lock:
            has_ledger = await self._table_exists("ledger")
            has_work = await self._table_exists("ledger_work")
            if has_ledger and has_work:
                rows = await self.store.all(
                    "SELECT l.day, l.lane, COALESCE(w.root_kind, '') AS root_kind, "
                    "COUNT(*) AS calls, COALESCE(SUM(l.amount), 0) AS micro_usd "
                    "FROM ledger l LEFT JOIN ledger_work w ON w.id = l.id "
                    "WHERE l.day >= ? GROUP BY l.day, l.lane, COALESCE(w.root_kind, '')",
                    (start_7d_str,),
                )
            elif has_ledger:
                rows = await self.store.all(
                    "SELECT day, lane, '' AS root_kind, "
                    "COUNT(*) AS calls, COALESCE(SUM(amount), 0) AS micro_usd "
                    "FROM ledger WHERE day >= ? GROUP BY day, lane",
                    (start_7d_str,),
                )
            else:
                rows = []

            decision_24h = 0
            decision_7d = 0
            if await self._table_exists("decision_audit"):
                r24 = await self.store.one(
                    "SELECT COUNT(*) FROM decision_audit WHERE at >= ?", (now - 86400.0,)
                )
                r7d = await self.store.one(
                    "SELECT COUNT(*) FROM decision_audit WHERE at >= ?", (now - 7 * 86400.0,)
                )
                decision_24h = int(r24[0]) if r24 is not None else 0
                decision_7d = int(r7d[0]) if r7d is not None else 0

            audit_24h: dict[str, int] = {}
            if await self._table_exists("audit_events"):
                ae_rows = await self.store.all(
                    "SELECT code, COUNT(*) AS cnt FROM audit_events WHERE at >= ? "
                    "GROUP BY code ORDER BY cnt DESC LIMIT 20",
                    (now - 86400.0,),
                )
                audit_24h = {str(r["code"]): int(r["cnt"] or 0) for r in ae_rows}

        def _acc_bucket() -> dict[str, Any]:
            return {
                "total_usd": 0.0,
                "total_calls": 0,
                "by_lane": {},
                "by_root_kind": {},
            }

        def _add_row(bucket: dict[str, Any], lane: str, root_kind: str, calls: int, usd: float):
            bucket["total_calls"] += calls
            bucket["total_usd"] = round(bucket["total_usd"] + usd, 6)
            lane_key = lane or "unknown"
            rk_key = root_kind or "unattributed"
            for group_name, key in (("by_lane", lane_key), ("by_root_kind", rk_key)):
                cur = bucket[group_name].setdefault(key, {"usd": 0.0, "calls": 0})
                cur["calls"] += calls
                cur["usd"] = round(cur["usd"] + usd, 6)

        y_bucket = _acc_bucket()
        w_bucket = _acc_bucket()
        by_day: dict[str, dict[str, Any]] = {}
        for row in rows:
            day_str = str(row["day"])
            lane = str(row["lane"] or "")
            rk = str(row["root_kind"] or "")
            calls = int(row["calls"] or 0)
            usd = round(int(row["micro_usd"] or 0) / 1_000_000.0, 6)
            _add_row(w_bucket, lane, rk, calls, usd)
            d_entry = by_day.setdefault(day_str, {"day": day_str, "usd": 0.0, "calls": 0})
            d_entry["calls"] += calls
            d_entry["usd"] = round(d_entry["usd"] + usd, 6)
            if day_str == yesterday_str:
                _add_row(y_bucket, lane, rk, calls, usd)

        return {
            "yesterday": {"day": yesterday_str, **y_bucket},
            "last_7d": {
                "start_day": start_7d_str,
                "end_day": end_7d_str,
                **w_bucket,
                "by_day": [by_day[k] for k in sorted(by_day)],
            },
            "decision_audit": {
                "last_24h_count": decision_24h,
                "last_7d_count": decision_7d,
            },
            "audit_events_24h": audit_24h,
        }

    async def _export_inbox_ack(self, state: dict[str, Any]) -> dict[str, Any]:
        receipts = await self.list_receipts(limit=20, offset=0)
        return {
            "inbox_file_id": str(state.get("inbox_file_id") or ""),
            "last_poll_at": state.get("last_inbox_poll_at"),
            "last_inbox_sha256": str(state.get("inbox_sha256") or ""),
            "recent_receipts": receipts["items"],
        }

    def _bound_and_verify_export(self, payload: dict[str, Any]) -> tuple[dict[str, Any], bytes]:
        working = dict(payload)

        def _encode(obj: dict[str, Any]) -> bytes:
            return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

        raw = _encode(working)
        if len(raw) > MAX_EXPORT_BYTES:
            # Progressively trim non-essential history lists to strictly guarantee <= 200 KiB.
            trim_steps: tuple[tuple[str, str, int], ...] = (
                ("bilibili", "watched_history", 5),
                ("patrol_diary", "recent_summaries", 3),
                ("world_state", "active_public_events", 8),
                ("inbox_ack", "recent_receipts", 8),
                ("world_state", "recent_life_plan_runs", 4),
                ("world_state.today_revision", "public_ledger", 4),
                ("world_state.today_revision", "today_agenda", 8),
                ("bilibili", "watched_history", 0),
                ("minecraft", "kv_metadata", 0),
                ("patrol_diary", "recent_summaries", 0),
                ("world_state", "active_public_events", 0),
                ("dreams", "recent", 2),
                ("world_state.today_revision", "offered", 8),
                ("world_state.today_revision", "today_agenda", 3),
                ("bilibili", "pending_candidates", 4),
                ("bilibili", "pending_candidates", 1),
            )
            working["truncated"] = True
            for section, field, keep in trim_steps:
                block = working
                for key in section.split("."):
                    block = block.get(key) if isinstance(block, dict) else None
                if isinstance(block, dict) and field in block:
                    val = block[field]
                    if isinstance(val, list):
                        block[field] = val[:keep]
                    elif isinstance(val, dict) and keep == 0:
                        block[field] = {}
                raw = _encode(working)
                if len(raw) <= MAX_EXPORT_BYTES:
                    break
        if len(raw) > MAX_EXPORT_BYTES:
            # Final hard cap on public_digest summaries if still oversized.
            pd = working.get("patrol_diary")
            if isinstance(pd, dict) and isinstance(pd.get("public_digest"), dict):
                pd["public_digest"]["public_summaries"] = []
                pd["public_digest"].pop("world_events", None)
            raw = _encode(working)
        if len(raw) > MAX_EXPORT_BYTES:
            raise Rejected("automation_export_too_large")
        # Final fail-closed credential check before leaving host.
        check_memory_text(raw.decode("utf-8"), self.s)
        return working, raw

    async def build_export_payload(self, *, now: float | None = None) -> dict[str, Any]:
        """Build the 0-LLM sanitized, bounded export JSON payload (<= 200 KiB)."""
        await self.initialize()
        ts = self.clock() if now is None else float(now)
        local_dt = datetime.fromtimestamp(ts, self.zone)
        today_date = local_dt.date()
        today_str = today_date.isoformat()
        state = await self._load_state()

        payload: dict[str, Any] = {
            "schema_version": 1,
            "generated_at": local_dt.isoformat(timespec="seconds"),
            "day": today_str,
            "owner_digest_context": await self._export_owner_digest(today_date),
            "dreams": await self._export_dreams(ts),
            "patrol_diary": await self._export_patrol_diary(today_str, today_date),
            "minecraft": await self._export_minecraft(ts),
            "bilibili": await self._export_bilibili(ts),
            "world_state": await self._export_world_state(ts),
            "ops_telemetry": await self._export_ops_telemetry(ts, today_date),
            "inbox_ack": await self._export_inbox_ack(state),
        }
        # The envelope adds two levels above module data. Keep nested cave exits
        # and stalled objective positions through this final pass.
        scrubbed = self._scrub_export_value(payload, remaining_depth=8)
        bounded, _ = self._bound_and_verify_export(scrubbed)
        return bounded

    def _serialize_bounded_export(self, payload: dict[str, Any]) -> bytes:
        _, raw = self._bound_and_verify_export(payload)
        return raw

    async def sync_export(self, *, force: bool = False, now: float | None = None) -> dict[str, Any]:
        """Serialize and upload `automation-export-v1.json` with 0 LLM calls."""
        await self.initialize()
        if self.drive is None:
            return {"status": "unconfigured"}
        ts = self.clock() if now is None else float(now)
        async with self._export_lock:
            try:
                payload = await self.build_export_payload(now=ts)
                raw = self._serialize_bounded_export(payload)
                digest = hashlib.sha256(raw).hexdigest()
                state = await self._load_state()
                if (
                    not force
                    and state.get("export_file_id")
                    and state.get("export_sha256") == digest
                ):
                    await self._save_state(last_export_at=ts, last_export_error="")
                    return {
                        "status": "unchanged",
                        "file_id": state["export_file_id"],
                        "sha256": digest,
                        "bytes": len(raw),
                    }
                async with self.transfer():
                    head = await self.drive.automation_head(EXPORT_SLOT, EXPORT_FILENAME)
                    file_id = await self.drive.write_automation_json(
                        EXPORT_SLOT, EXPORT_FILENAME, raw, head
                    )
                await self._save_state(
                    export_file_id=file_id,
                    export_sha256=digest,
                    last_export_at=ts,
                    last_export_error="",
                )
                return {
                    "status": "exported",
                    "file_id": file_id,
                    "sha256": digest,
                    "bytes": len(raw),
                }
            except Exception as exc:
                code = _safe_detail(
                    str(exc) if isinstance(exc, Rejected) else "automation_export_failed",
                    default="automation_export_failed",
                )
                await self._save_state(last_export_at=ts, last_export_error=code)
                raise

    # ── Safe Inbox Poll & Dispatch ───────────────────────────────────────────

    async def _claim_receipt(
        self, item_id: str, kind: str, item_sha: str, now: float, *, status: str, detail: str
    ) -> bool:
        async with self.store.transaction():
            cur = await self.store.db.execute(
                "INSERT OR IGNORE INTO automation_inbox_receipts "
                "(item_id, kind, status, sha256, processed_at, detail) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (item_id, kind, status, item_sha, now, _safe_detail(detail)),
            )
            return cur.rowcount == 1

    async def _update_receipt(self, item_id: str, *, status: str, detail: str, now: float) -> None:
        async with self.store.transaction():
            await self._write_receipt(item_id, status=status, detail=detail, now=now)

    async def _write_receipt(self, item_id: str, *, status: str, detail: str, now: float) -> None:
        """Update an existing claim in the caller's transaction."""
        if status not in VALID_RECEIPT_STATUSES:
            status = "failed"
        await self.store.db.execute(
            "UPDATE automation_inbox_receipts SET status=?, processed_at=?, detail=? "
            "WHERE item_id=?",
            (status, now, _safe_detail(detail), item_id),
        )

    def _check_item_secrets(self, item_dict: dict[str, Any]) -> None:
        serialized = json.dumps(item_dict, ensure_ascii=False, separators=(",", ":"))
        check_memory_text(serialized, self.s)
        if CREDENTIAL_RE.search(serialized) or _INLINE_CRED_RE.search(serialized):
            raise Rejected("credential_in_memory")
        for secret in self._all_secrets():
            # Compare the same wire representation for quotes, backslashes and controls.
            if json.dumps(secret, ensure_ascii=False)[1:-1] in serialized:
                raise Rejected("credential_in_memory")

    def _receipt_id(self, raw: str) -> str:
        # A rejected ID is also a plaintext primary key and is returned to API clients.
        if self._scrub_text(raw, limit=80) != raw:
            return "blocked-" + self.store.vault.digest("automation-blocked-id", raw)[:32]
        return raw

    def _prepare_dated(self, item: DatedItem, now: float) -> DatedItem:
        secrets = self._all_secrets()

        def sanitize(value):
            if isinstance(value, str) and value:
                return safe_output(value, secrets, limit=4096)
            if isinstance(value, list):
                return [sanitize(v) for v in value]
            if isinstance(value, dict):
                return {k: sanitize(v) for k, v in value.items()}
            return value

        data = sanitize(item.model_dump(mode="json"))
        # Recheck after Unicode normalization and control-character removal as well.
        self._check_item_secrets(data)
        try:
            cleaned = type(item).model_validate(data)
            if cleaned.created > now + 300 or cleaned.expires(self.zone) <= now:
                raise Rejected("stale_automation_item")
            if isinstance(cleaned, WorldMorningPlanItem):
                today = datetime.fromtimestamp(now, self.zone).date()
                if not today <= date.fromisoformat(cleaned.day) <= today + timedelta(days=1):
                    raise Rejected("invalid_plan_day")
            if isinstance(cleaned, WorldRevisionPlanItem) and (
                cleaned.day != datetime.fromtimestamp(now, self.zone).date().isoformat()
            ):
                raise Rejected("invalid_plan_day")
            if isinstance(cleaned, DreamChapterItem):
                today = datetime.fromtimestamp(now, self.zone).date()
                if abs((date.fromisoformat(cleaned.day) - today).days) > 1:
                    raise Rejected("invalid_dream_day")
            if isinstance(cleaned, OwnerDigestItem) and (
                cleaned.day != datetime.fromtimestamp(now, self.zone).date().isoformat()
                or cleaned.day
                != datetime.fromtimestamp(cleaned.created, self.zone).date().isoformat()
            ):
                raise Rejected("invalid_digest_day")
        except (ValueError, OverflowError, OSError):
            raise Rejected("invalid_automation_item") from None
        return cleaned

    async def _stage(self, item: DatedItem, now: float) -> tuple[str, str]:
        binding = self.svc.proactive.scope if isinstance(item, OwnerDigestItem) else ""
        expires = item.expires(self.zone)
        if expires <= now:
            raise Rejected("stale_automation_item")
        async with self.store.transaction():
            await self.store.db.execute(
                "DELETE FROM automation_staging WHERE expires_at<=?", (now,)
            )
            saved = await automation_staging.put_tx(
                self.store,
                item.model_dump(mode="json"),
                item.created,
                expires,
                slot=getattr(item, "slot", ""),
                binding=binding,
            )
            status, detail = ("applied", "staged") if saved else ("skipped", "superseded")
            await self._write_receipt(item.id, status=status, detail=detail, now=now)
        # Signalling takes the journal's own transaction. The receipt is already durable.
        if saved and isinstance(item, WorldRevisionPlanItem) and item.wake_now and self.enabled:
            try:
                planner = getattr(getattr(self.svc, "life_engine", None), "planner", None)
                if (
                    planner
                    and planner.planning_enabled
                    and self.store.runtime.rest_kind(now) == "awake"
                ):
                    await planner.request_replan(delay_seconds=15.0)
            except Exception:
                log.info("event=automation_revision_wake_unavailable")
        return status, detail

    async def pending_tx(
        self, kind: str, day: str, now: float, *, slot: str = "", binding: str = ""
    ) -> DatedItem | None:
        """Use the caller's store lock. Never initialize, contact Drive or screen here."""
        if not self.enabled or not self._initialized:
            return None
        try:
            data = await automation_staging.read_tx(
                self.store, kind, day, now, slot=slot, binding=binding
            )
            if data is None:
                return None
            self._check_item_secrets(data)
            item = AutomationInboxPayload.model_validate(
                {"schema_version": 1, "items": [data]}
            ).items[0]
            if (
                isinstance(item, DatedItem)
                and item.kind == kind
                and item.day == day
                and getattr(item, "slot", "") == slot
                and item.expires(self.zone) > now
            ):
                return item
        except Exception:
            log.info("event=automation_staging_unavailable")
        return None

    async def prune(self, now: float) -> None:
        if self._initialized:
            async with self.store.transaction():
                await self.store.db.execute(
                    "DELETE FROM automation_staging WHERE expires_at<=?", (now,)
                )

    async def _dispatch_diary_summary(self, item: DiarySummaryItem, now: float) -> tuple[str, str]:
        secrets = self._all_secrets()
        full_summary = item.summary
        if item.highlights:
            hl_lines = [f"- {h}" for h in item.highlights if h not in full_summary]
            if hl_lines:
                candidate = f"{full_summary}\n\n今日亮点：\n" + "\n".join(hl_lines)
                if len(candidate) <= 3000:
                    full_summary = candidate
        cleaned = format_chat_entry(full_summary, secrets, limit=3000)
        check_memory_text(cleaned, self.s)
        if not cleaned.strip():
            raise Rejected("diary_summary_empty")

        diary = self._diary()
        apply_fn = getattr(diary, "apply_external_summary", None) if diary is not None else None
        if callable(apply_fn):
            res = await apply_fn(item.day, cleaned, now=now, source="automation_bridge")
            if isinstance(res, dict) and res.get("status") == "already_done":
                return "skipped", "diary_already_done"
            return "applied", f"diary:{item.day}"

        # Standalone fallback when PatrolDiary.apply_external_summary is not present yet.
        if diary is not None and hasattr(diary, "initialize"):
            await diary.initialize()
        else:
            async with self.store.transaction():
                await exec_ddl_statements(self.store.db, ROAMING_SCHEMA)

        key = self.store.vault.digest("daily-summary", self.s.namespace, item.day)
        source_digest = "ext:" + self.store.vault.digest("diary-external", item.id, cleaned)
        sealed = self.store.vault.seal(key, cleaned)
        async with self.store.transaction():
            existing = await self.store.one(
                "SELECT status FROM roaming_summaries WHERE day=?", (item.day,)
            )
            if existing is not None and existing["status"] == "done":
                await self._write_receipt(
                    item.id, status="skipped", detail="diary_already_done", now=now
                )
                return "skipped", "diary_already_done"
            await self.store.db.execute(
                "INSERT INTO roaming_summaries(day, source_digest, payload, status, created) "
                "VALUES (?, ?, ?, 'done', ?) "
                "ON CONFLICT(day) DO UPDATE SET source_digest=excluded.source_digest, "
                "payload=excluded.payload, status='done', created=excluded.created",
                (item.day, source_digest, sealed, now),
            )
            await self.store.db.execute(
                "INSERT OR IGNORE INTO roaming_public_summaries(day) VALUES (?)",
                (item.day,),
            )
            await self.store.db.execute(
                "INSERT OR IGNORE INTO roaming_days(day) VALUES (?)",
                (item.day,),
            )
            await self._write_receipt(
                item.id, status="applied", detail=f"diary:{item.day}", now=now
            )
        if diary is not None and hasattr(diary, "_mark_day_dirty"):
            diary._mark_day_dirty(item.day)
        return "applied", f"diary:{item.day}"

    async def _dispatch_mc_strategy(self, item: McStrategyItem, now: float) -> tuple[str, str]:
        clean_title = sanitize_sensor_text(item.title, self.s, max_tokens=40)[:80].strip()
        clean_obj = sanitize_sensor_text(item.objective, self.s, max_tokens=120)[:300].strip()
        clean_steps = [
            s
            for raw in item.steps[:10]
            if (s := sanitize_sensor_text(raw, self.s, max_tokens=50)[:120].strip())
        ]
        if not clean_title or not clean_obj or not clean_steps:
            raise Rejected("mc_strategy_empty")

        clean_materials: dict[str, int | str] = {}
        for k, v in list(item.materials.items())[:16]:
            ck = sanitize_sensor_text(k, self.s, max_tokens=20)[:48].strip()
            if not ck:
                continue
            if isinstance(v, int):
                clean_materials[ck] = v
            else:
                cv = sanitize_sensor_text(str(v), self.s, max_tokens=16)[:40].strip()
                if cv:
                    clean_materials[ck] = cv

        clean_pos: dict[str, int | float | str] | None = None
        if isinstance(item.target_pos, dict):
            pos_out: dict[str, int | float | str] = {}
            for k, v in item.target_pos.items():
                if k in {"x", "y", "z"}:
                    pos_out[k] = v
                else:
                    cv = sanitize_sensor_text(str(v), self.s, max_tokens=16)[:40].strip()
                    if cv:
                        pos_out[k] = cv
            if pos_out:
                clean_pos = pos_out

        ttl_seconds = float(item.ttl_hours) * 3600.0
        expires_at = now + ttl_seconds

        strategy_doc: dict[str, Any] = {
            "id": item.id,
            "day": item.day,
            "title": clean_title,
            "objective": clean_obj,
            "steps": clean_steps,
            "materials": clean_materials,
            "target_pos": clean_pos,
            "created_at": now,
            "expires_at": expires_at,
            "source": "automation_bridge",
        }

        # Persist Vault-sealed strategy into canonical `plugin_kv_state` so remote `minecraft`
        # plugin can read it directly via `state.get("automation_strategy_v1")`.
        aad = f"{_VAULT_KV_PREFIX}{MC_STRATEGY_KV_PLUGIN_ID}:{MC_STRATEGY_KV_KEY}"
        sealed_kv = self.store.vault.seal(aad, strategy_doc)
        detail = f"mc_strategy:{item.day}"
        unconfirmed = f"{detail}:ledger_unconfirmed"
        async with self.store.transaction():
            await ensure_plugin_kv_state_table(self.store.db)
            await self.store.db.execute(
                "INSERT INTO plugin_kv_state(plugin_id, state_key, payload, updated) "
                "VALUES (?,?,?,?) "
                "ON CONFLICT(plugin_id, state_key) DO UPDATE SET "
                "payload=excluded.payload, updated=excluded.updated",
                (MC_STRATEGY_KV_PLUGIN_ID, MC_STRATEGY_KV_KEY, sealed_kv, now),
            )
            # The plugin can use this plan as soon as the KV transaction commits.
            # Keep its receipt truthful even if a remote ledger write is interrupted.
            await self._write_receipt(item.id, status="applied", detail=unconfirmed, now=now)

        ledger = self._event_ledger()
        if ledger is None or not hasattr(ledger, "post"):
            return "applied", unconfirmed
        try:
            ledger_payload = _compact_ledger_payload(
                {
                    "day": item.day,
                    "title": clean_title,
                    "objective": clean_obj,
                    "steps": clean_steps,
                    "materials": clean_materials,
                    **({"target_pos": clean_pos} if clean_pos else {}),
                    "expires_at": expires_at,
                }
            )
            await ledger.post(
                "automation_bridge",
                "mc_strategy_plan",
                f"MC战略计划({item.day}): {clean_title} — {clean_obj}"[:220],
                payload=ledger_payload,
                target_module="minecraft",
                dedupe_key=f"automation:mc_strategy:{item.day}",
                ttl_seconds=ttl_seconds,
                visibility="public",
                wake_planner=False,
                now=now,
            )
        except Exception as exc:
            log.warning("event=mc_strategy_ledger_unconfirmed reason=%s", type(exc).__name__)
            return "applied", unconfirmed
        return "applied", detail

    async def _dispatch_bili_draft(self, item: BiliDraftItem) -> tuple[str, str]:
        drafts = self._bili_drafts()
        if drafts is None or not hasattr(drafts, "create_draft"):
            return "failed", "bili_drafts_unavailable"
        draft_text = clean_text(item.text)
        if len(draft_text) > MAX_DRAFT_TEXT_CHARS:
            # NFKC normalization inside clean_text expands '…' (1 char) to '...' (3 chars).
            draft_text = clean_text(trim_complete_text(draft_text, MAX_DRAFT_TEXT_CHARS - 2))
            if len(draft_text) > MAX_DRAFT_TEXT_CHARS:
                draft_text = draft_text[:MAX_DRAFT_TEXT_CHARS].rstrip()
        source_ref = (
            ",".join(item.source_bvids)[:MAX_SOURCE_REF_CHARS]
            if item.source_bvids
            else item.id[:MAX_SOURCE_REF_CHARS]
        )
        try:
            created = await drafts.create_draft(
                text=draft_text,
                source="automation_bridge",
                topic_hint=item.topic_hint,
                source_ref=source_ref,
                budget_lane="patrol",
            )
        except Rejected as exc:
            code = _safe_detail(str(exc), default="bili_draft_rejected")
            if code in {"bili_draft_queue_full", "bili_draft_daily_limit"}:
                return "skipped", code
            return "rejected", code
        draft_id = str(created.get("id") or "")
        return "applied", f"draft:{draft_id}" if draft_id else "draft:created"

    async def _dispatch_world_morning_seed(
        self, item: WorldMorningSeedItem, now: float
    ) -> tuple[str, str]:
        ledger = self._event_ledger()
        if ledger is None or not hasattr(ledger, "post"):
            return "failed", "event_ledger_unavailable"
        clean_theme = sanitize_sensor_text(item.theme, self.s, max_tokens=40)[:80].strip()
        clean_seed = sanitize_sensor_text(item.narrative_seed, self.s, max_tokens=160)[:400].strip()
        clean_focus = [
            f
            for raw in item.suggested_focus[:5]
            if (f := sanitize_sensor_text(raw, self.s, max_tokens=32)[:80].strip())
        ]
        if not clean_theme or not clean_seed:
            raise Rejected("morning_seed_empty")
        seed_payload = _compact_ledger_payload(
            {
                "day": item.day,
                "theme": clean_theme,
                "narrative_seed": clean_seed,
                "suggested_focus": clean_focus,
            }
        )
        await ledger.post(
            "automation_bridge",
            "automation_morning_seed",
            f"晨间生活愿望({item.day}): {clean_theme} — {clean_seed}"[:220],
            payload=seed_payload,
            target_module="planner",
            dedupe_key=f"automation:morning_seed:{item.day}",
            ttl_seconds=float(item.ttl_hours) * 3600.0,
            visibility="public",
            wake_planner=False,
            now=now,
        )
        return "applied", f"morning_seed:{item.day}"

    async def _dispatch_bili_study_note(
        self, item: BiliStudyNoteItem, now: float
    ) -> tuple[str, str]:
        ledger = self._event_ledger()
        if ledger is None or not hasattr(ledger, "post"):
            return "failed", "event_ledger_unavailable"
        secrets = self._all_secrets()
        clean_title = redact_public_summary(safe_output(clean_text(item.title), secrets, limit=160))
        clean_summary = redact_public_summary(
            safe_output(clean_text(item.summary), secrets, limit=1000)
        )
        clean_tags = [
            t
            for raw in item.tags[:6]
            if (t := sanitize_sensor_text(raw, self.s, max_tokens=12)[:32].strip())
        ]
        if not clean_title or not clean_summary:
            raise Rejected("bili_study_note_empty")

        note_payload = _compact_ledger_payload(
            {
                "bvid": item.bvid,
                "title": clean_title[:160],
                "summary": clean_summary[:600],
                "tags": clean_tags,
            }
        )
        await ledger.post(
            "automation_bridge",
            "bili_study_note",
            f"B站研学笔记({item.bvid}): {clean_title}"[:220],
            payload=note_payload,
            target_module="bilibili_surf",
            dedupe_key=f"automation:bili_study:{item.bvid}",
            ttl_seconds=3 * 86400.0,
            visibility="public",
            wake_planner=False,
            now=now,
        )

        # Best-effort public `world_news` registration when WorldExperience table is initialized.
        detail = f"bili_study:{item.bvid}"
        try:
            async with self.store.transaction():
                if await self._table_exists("world_news"):
                    await self.store.db.execute(
                        "INSERT OR IGNORE INTO world_news "
                        "(event_id, at, expires, audience, source, ref, title) "
                        "VALUES (?, ?, ?, '', 'bilibili_surf', ?, ?)",
                        (
                            f"automation:bili_study:{item.bvid}",
                            now,
                            now + 24 * 3600.0,
                            item.bvid,
                            clean_title[:100],
                        ),
                    )
                await self._write_receipt(item.id, status="applied", detail=detail, now=now)
        except Exception as exc:
            log.warning(
                "event=automation_bili_study_world_news_failed bvid=%s error=%s",
                item.bvid,
                type(exc).__name__,
            )
            await self._update_receipt(item.id, status="applied", detail=detail, now=now)
        return "applied", detail

    async def ingest_payload(
        self,
        raw_payload: Any,
        *,
        source: str = "drive_inbox",
        require_enabled: bool = False,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Validate, screen via Decision 2, and idempotently dispatch an inbox payload.

        Works cleanly with or without Google Drive configured (supports both `drive_inbox`
        and direct `local_api` ingestion).
        """
        await self.initialize()
        if require_enabled and not self.enabled:
            raise Rejected("automation_bridge_disabled")
        ts = self.clock() if now is None else float(now)
        clean_source = _safe_detail(source, default="drive_inbox") or "drive_inbox"

        try:
            if isinstance(raw_payload, AutomationInboxPayload):
                payload = raw_payload
            elif isinstance(raw_payload, (bytes, bytearray)):
                parsed = _parse_strict_json_object(bytes(raw_payload))
                payload = AutomationInboxPayload.model_validate(parsed)
            elif isinstance(raw_payload, str):
                parsed = _parse_strict_json_object(raw_payload.encode("utf-8"))
                payload = AutomationInboxPayload.model_validate(parsed)
            elif isinstance(raw_payload, dict):
                payload = AutomationInboxPayload.model_validate(raw_payload)
            else:
                raise ValueError("invalid_payload_type")
            # JSON escapes can represent lone surrogate code points that cannot be
            # serialized for the receipt hash. Reject the batch before any dispatch.
            payload.model_dump_json()
        except (ValueError, ValidationError, RecursionError):
            raise Rejected("automation_inbox_invalid") from None

        async with self._ingest_lock:
            results: list[dict[str, Any]] = []
            counts = {"applied": 0, "rejected": 0, "skipped": 0, "failed": 0}
            subject = self.store.vault.digest("automation-inbox", self.s.namespace)
            gateway = self._gateway()

            for item in payload.items:
                if now is None:
                    ts = self.clock()
                item_dict = item.model_dump(mode="json")
                receipt_id = self._receipt_id(item.id)
                item_sha = hashlib.sha256(
                    json.dumps(item_dict, sort_keys=True, ensure_ascii=False).encode("utf-8")
                ).hexdigest()

                # 1. Durable receipt dedupe BEFORE any paid Decision 2 call.
                async with self.store.lock:
                    existing = await self.store.one(
                        "SELECT status FROM automation_inbox_receipts WHERE item_id=?",
                        (receipt_id,),
                    )
                if existing is not None:
                    counts["skipped"] += 1
                    results.append(
                        {
                            "item_id": receipt_id,
                            "kind": item.kind,
                            "status": "skipped",
                            "detail": "duplicate_item_id",
                        }
                    )
                    continue

                # 2. Local secret/credential scrubbing BEFORE any paid call.
                try:
                    if receipt_id != item.id:
                        raise Rejected("credential_in_memory")
                    self._check_item_secrets(item_dict)
                    if isinstance(item, DatedItem):
                        item = self._prepare_dated(item, ts)
                        item_dict = item.model_dump(mode="json")
                    if isinstance(item, BiliWatchResultItem):
                        async with self.store.lock:
                            await bili_automation.candidate_tx(self, item, ts)
                except Rejected as exc:
                    code = _safe_detail(str(exc), default="credential_in_memory")
                    await self._claim_receipt(
                        receipt_id, item.kind, item_sha, ts, status="rejected", detail=code
                    )
                    counts["rejected"] += 1
                    results.append(
                        {
                            "item_id": receipt_id,
                            "kind": item.kind,
                            "status": "rejected",
                            "detail": code,
                        }
                    )
                    continue

                # 3. Fail closed if screening gateway is unavailable.
                if gateway is None or not hasattr(gateway, "screen"):
                    await self._claim_receipt(
                        item.id,
                        item.kind,
                        item_sha,
                        ts,
                        status="failed",
                        detail="gateway_unavailable",
                    )
                    counts["failed"] += 1
                    results.append(
                        {
                            "item_id": item.id,
                            "kind": item.kind,
                            "status": "failed",
                            "detail": "gateway_unavailable",
                        }
                    )
                    continue

                # 4. Claim durable receipt BEFORE paid screening so crashes never double-pay.
                claimed = await self._claim_receipt(
                    item.id,
                    item.kind,
                    item_sha,
                    ts,
                    status="failed",
                    detail="screening_interrupted",
                )
                if not claimed:
                    counts["skipped"] += 1
                    results.append(
                        {
                            "item_id": item.id,
                            "kind": item.kind,
                            "status": "skipped",
                            "detail": "duplicate_item_id",
                        }
                    )
                    continue

                # 5. Paid Decision 2 screening.
                try:
                    with model_work("automation.inbox_screen", item.id, independent=True):
                        await gateway.screen(
                            item_dict,
                            subject,
                            purpose="source",
                            budget_lane="patrol",
                        )
                except asyncio.CancelledError:
                    raise
                except Rejected as exc:
                    code = _safe_detail(str(exc), default="screen_rejected")
                    await self._update_receipt(item.id, status="rejected", detail=code, now=ts)
                    counts["rejected"] += 1
                    results.append(
                        {
                            "item_id": item.id,
                            "kind": item.kind,
                            "status": "rejected",
                            "detail": code,
                        }
                    )
                    continue
                except Exception:
                    await self._update_receipt(
                        item.id, status="failed", detail="screen_failed", now=ts
                    )
                    counts["failed"] += 1
                    results.append(
                        {
                            "item_id": item.id,
                            "kind": item.kind,
                            "status": "failed",
                            "detail": "screen_failed",
                        }
                    )
                    continue

                # 6. Dispatch verified item.
                receipt_written = False
                try:
                    if isinstance(item, DiarySummaryItem):
                        status, detail = await self._dispatch_diary_summary(item, ts)
                    elif isinstance(item, McStrategyItem):
                        status, detail = await self._dispatch_mc_strategy(item, ts)
                    elif isinstance(item, BiliDraftItem):
                        status, detail = await self._dispatch_bili_draft(item)
                    elif isinstance(item, WorldMorningSeedItem):
                        status, detail = await self._dispatch_world_morning_seed(item, ts)
                    elif isinstance(item, BiliStudyNoteItem):
                        status, detail = await self._dispatch_bili_study_note(item, ts)
                    elif isinstance(item, BiliWatchResultItem):
                        await bili_automation.apply(self, item, self.clock() if now is None else ts)
                        status, detail = "applied", item.decision
                        receipt_written = True
                    elif isinstance(item, DatedItem):
                        status, detail = await self._stage(
                            item, self.clock() if now is None else ts
                        )
                        receipt_written = True
                    else:  # pragma: no cover - exhaustive discriminated union
                        status, detail = "rejected", "unknown_kind"
                except asyncio.CancelledError:
                    raise
                except Rejected as exc:
                    status = "rejected"
                    detail = _safe_detail(str(exc), default="dispatch_rejected")
                except Exception:
                    status = "failed"
                    detail = "dispatch_failed"

                if not receipt_written:
                    await self._update_receipt(item.id, status=status, detail=detail, now=ts)
                counts[status] = counts.get(status, 0) + 1
                results.append(
                    {
                        "item_id": item.id,
                        "kind": item.kind,
                        "status": status,
                        "detail": detail,
                    }
                )

            return {
                "status": "processed",
                "source": clean_source,
                "processed": len(results),
                **counts,
                "results": results,
            }

    async def poll_inbox(self, *, force: bool = False, now: float | None = None) -> dict[str, Any]:
        """Poll `automation-inbox-v1.json`, screen new items via Decision 2, and dispatch safely."""
        await self.initialize()
        if self.drive is None:
            return {"status": "unconfigured", "processed": 0, "results": []}
        ts = self.clock() if now is None else float(now)

        async with self._poll_lock:
            try:
                async with self.transfer():
                    head = await self.drive.automation_head(INBOX_SLOT, INBOX_FILENAME)
                    if head is None:
                        seed_bytes = json.dumps(
                            {"schema_version": 1, "updated_at": "", "items": []},
                            ensure_ascii=False,
                            separators=(",", ":"),
                        ).encode("utf-8")
                        file_id = await self.drive.write_automation_json(
                            INBOX_SLOT, INBOX_FILENAME, seed_bytes, None
                        )
                        seed_sha = hashlib.sha256(seed_bytes).hexdigest()
                        await self._save_state(
                            inbox_file_id=file_id,
                            inbox_sha256=seed_sha,
                            last_inbox_poll_at=ts,
                            last_inbox_error="",
                        )
                        return {
                            "status": "seeded",
                            "file_id": file_id,
                            "sha256": seed_sha,
                            "processed": 0,
                            "results": [],
                        }
                    raw_bytes = await self.drive.read_automation_json(
                        INBOX_SLOT, INBOX_FILENAME, head
                    )
            except Exception as exc:
                code = _safe_detail(
                    str(exc) if isinstance(exc, Rejected) else "automation_inbox_poll_failed",
                    default="automation_inbox_poll_failed",
                )
                await self._save_state(last_inbox_poll_at=ts, last_inbox_error=code)
                raise

            inbox_sha = hashlib.sha256(raw_bytes).hexdigest()
            state = await self._load_state()
            if not force and state.get("inbox_sha256") == inbox_sha:
                await self._save_state(
                    inbox_file_id=head["id"],
                    last_inbox_poll_at=ts,
                    last_inbox_error="",
                )
                return {
                    "status": "unchanged",
                    "file_id": head["id"],
                    "sha256": inbox_sha,
                    "processed": 0,
                    "results": [],
                }

            try:
                outcome = await self.ingest_payload(
                    raw_bytes,
                    source="drive_inbox",
                    require_enabled=False,
                    now=now,
                )
            except Rejected as exc:
                code = _safe_detail(str(exc), default="automation_inbox_invalid")
                await self._save_state(
                    inbox_file_id=head["id"],
                    last_inbox_poll_at=ts,
                    last_inbox_error=code,
                )
                raise

            await self._save_state(
                inbox_file_id=head["id"],
                inbox_sha256=inbox_sha,
                last_inbox_poll_at=ts,
                last_inbox_error="",
            )
            return {
                **outcome,
                "file_id": head["id"],
                "sha256": inbox_sha,
            }

    # ── Status, Receipts, and Background Worker ──────────────────────────────

    async def list_receipts(
        self,
        *,
        limit: int = 20,
        offset: int = 0,
        kind: str | None = None,
        status: str | None = None,
    ) -> dict[str, Any]:
        await self.initialize()
        bounded_limit = max(1, min(100, int(limit)))
        bounded_offset = max(0, int(offset))
        clauses: list[str] = []
        params: list[Any] = []
        if kind:
            clauses.append("kind=?")
            params.append(kind)
        if status:
            clauses.append("status=?")
            params.append(status)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        async with self.store.lock:
            total_row = await self.store.one(
                f"SELECT COUNT(*) FROM automation_inbox_receipts {where}", tuple(params)
            )
            rows = await self.store.all(
                f"SELECT item_id, kind, status, sha256, processed_at, detail "
                f"FROM automation_inbox_receipts {where} "
                "ORDER BY processed_at DESC, item_id DESC LIMIT ? OFFSET ?",
                (*params, bounded_limit, bounded_offset),
            )
        return {
            "items": [
                {
                    "item_id": self._receipt_id(str(r["item_id"])),
                    "kind": str(r["kind"]),
                    "status": str(r["status"]),
                    "sha256": str(r["sha256"]),
                    "processed_at": float(r["processed_at"]),
                    "detail": str(r["detail"] or ""),
                }
                for r in rows
            ],
            "total": int(total_row[0]) if total_row is not None else 0,
            "limit": bounded_limit,
            "offset": bounded_offset,
        }

    async def status(self) -> dict[str, Any]:
        await self.initialize()
        state = await self._load_state()
        counts = {"applied": 0, "rejected": 0, "skipped": 0, "failed": 0, "total": 0}
        now = self.clock()
        queue = {
            "owner_digest": 0,
            "world_morning_plan": 0,
            "world_revision_plan": 0,
            "dream_chapter": 0,
        }
        async with self.store.lock:
            rows = await self.store.all(
                "SELECT status, COUNT(*) AS cnt FROM automation_inbox_receipts GROUP BY status"
            )
            for kind, count in await self.store.all(
                "SELECT kind,COUNT(*) FROM automation_staging "
                "WHERE expires_at>? AND payload IS NOT NULL GROUP BY kind",
                (now,),
            ):
                if kind in queue:
                    queue[kind] = count
            queue.update(await bili_automation.queue_counts_tx(self, now))
        for row in rows:
            st = str(row["status"])
            cnt = int(row["cnt"] or 0)
            if st in counts:
                counts[st] = cnt
            counts["total"] += cnt
        return {
            "enabled": self.enabled,
            "drive_configured": self.drive is not None,
            "file_ids": {
                "export": str(state.get("export_file_id") or ""),
                "inbox": str(state.get("inbox_file_id") or ""),
            },
            "last_export_at": state.get("last_export_at"),
            "last_export_sha256": str(state.get("export_sha256") or ""),
            "last_export_error": str(state.get("last_export_error") or ""),
            "last_inbox_poll_at": state.get("last_inbox_poll_at"),
            "last_inbox_sha256": str(state.get("inbox_sha256") or ""),
            "last_inbox_error": str(state.get("last_inbox_error") or ""),
            "receipts_summary": counts,
            "delegation": queue,
            "config": self.current_config(),
        }

    async def tick(self, *, now: float | None = None) -> dict[str, Any]:
        """Run due background export and inbox poll cycles once (no-op when disabled)."""
        await self.initialize()
        if not self.enabled or self.drive is None:
            return {"status": "disabled"}
        ts = self.clock() if now is None else float(now)
        state = await self._load_state()
        out: dict[str, Any] = {}
        last_exp = state.get("last_export_at")
        if last_exp is None or (ts - float(last_exp)) >= self.export_interval_seconds:
            try:
                out["export"] = await self.sync_export(now=ts)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.info("event=automation_bridge_export_failed")
                out["export"] = {"status": "error"}
        last_inb = state.get("last_inbox_poll_at")
        if last_inb is None or (ts - float(last_inb)) >= self.inbox_interval_seconds:
            try:
                out["inbox"] = await self.poll_inbox(now=now)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.info("event=automation_bridge_poll_failed")
                out["inbox"] = {"status": "error"}
        return out or {"status": "idle"}

    async def run(self) -> None:
        """Resident background loop polling inbox and pushing sanitized exports on schedule."""
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.info("event=automation_bridge_worker_error")
            self._wakeup.clear()
            try:
                await asyncio.wait_for(self._wakeup.wait(), timeout=60.0)
            except TimeoutError:
                pass
