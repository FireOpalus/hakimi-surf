"""Companion v1. Paired-device projection, no chat, model or action authority."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import re
import time
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import datetime
from sqlite3 import Row
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from hakimi_plugin_sdk.mc_common import PROGRESSION_STAGE_LABELS

from .companion_protocol import (
    MOODS,
    Activity,
    Capability,
    Highlight,
    Interaction,
    Keepsake,
    Letters,
    Minecraft,
    Note,
    Receipt,
    Status,
)
from .dreams.rhythm import slots
from .dreams.types import DAY, ZONE, DreamSettings
from .minecraft_bridge import public_mc_recap
from .security import configured_secrets
from .world_experience import MC_TASKS

if TYPE_CHECKING:
    from .service import Service

log = logging.getLogger("hakimi")
PREFIX = "/companion/v1"
_TOKEN = re.compile(r"Bearer (hs1_[A-Za-z0-9_-]{32,96})")
_LINES: dict[Activity, str] = {
    "unknown": "小屋还没收到近况。",
    "idle": "正闲着，尾巴慢悠悠地晃。",
    "busy": "手头还有点事，等我忙完呀。",
    "sleeping": "已经蜷成一小团睡着啦。",
    "napping": "打个小盹，给耳朵也放会儿假。",
    "dreaming": "睡得正香，梦里不知跑到哪儿去了。",
    "minecraft": "正在方块世界里冒险。",
    "bili_patrol": "正在 B 站巡逻，看看今天有什么新鲜事。",
    "chatting": "正聊着天呢。",
    "voice": "正在用语音说话。",
    "singing": "正在唱歌，听见了吗？",
    "studying": "正在用功，先让我专心一小会儿。",
    "warmth": "小灯亮着，我在这儿陪你。",
}
_NOTES: dict[Note, tuple[str, ...]] = {
    "rest": ("留了一小块枕头给你。累了就来挤一挤。", "今天先到这里也很好，剩下的明天一起想。"),
    "practice": ("学会一点点也值得翘尾巴。", "慢慢来，我陪你把这一小段练完。"),
    "adventure": ("走得再远，也记得给回家的路点盏灯呀。", "背包满了就歇一歇，小屋一直都在。"),
    "company": ("桌边给你留了个位置，发会儿呆也行。", "把手伸过来，分你一点肉垫的温度。"),
}
_HIGHLIGHTS: dict[str, Highlight] = {
    "mc_progression_milestone": "progression",
    "mc_rare_find": "rare_find",
    "mc_session_recap": "session",
}
_RECEIPTS = """
CREATE TABLE IF NOT EXISTS sanctuary_receipts (
    digest TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK(kind IN ('pet','focus_complete')),
    received_at REAL NOT NULL
)
"""


def _stage(value: object) -> str | None:
    return value if isinstance(value, str) and value in PROGRESSION_STAGE_LABELS else None


def _live_mc(data: dict[str, Any], row: Row | None, now: float) -> tuple[bool | None, str | None]:
    if data.get("connected") is False or data.get("bridge_ready") is False:
        return False, None
    stamp = data.get("updated_at")
    if (
        data.get("connected") is not True
        or data.get("bridge_ready") is not True
        or type(stamp) not in (int, float)
        or not 0 <= now - stamp < 40
        or row is None
        or row["mc_task"] not in MC_TASKS
        or not row["mc_seen"] <= now < row["mc_until"]
    ):
        return None, None
    brain = data.get("brain")
    return True, _stage(brain.get("progression_stage")) if isinstance(brain, dict) else None


def _activity(
    row: Row | None,
    now: float,
    *,
    audio: str | None,
    voice: bool,
    playing: bool,
    patrol: bool,
    studying: bool,
    rest: str | None,
    dreaming: bool,
    warmth: bool | None,
) -> Activity:
    if audio == "singing":
        return "singing"
    if audio == "voice" or voice:
        return "voice"
    if row and row["active_turns"]:
        return "chatting"
    if playing:
        return "minecraft"
    if patrol:
        return "bili_patrol"
    if studying or (row and row["bili_until"] > now):
        return "studying"
    if row is None:
        return "unknown"
    if row["current_module"] != "minecraft" and (
        row["current_module"] != "idle" or row["focus_level"] != "LOW"
    ):
        return "busy"
    if dreaming:
        return "dreaming"
    if rest == "sleep":
        return "sleeping"
    if rest == "day_rest":
        return "napping"
    return "warmth" if warmth else "idle"


class Sanctuary:
    def __init__(self, service: Service) -> None:
        self.service = service
        self.store = service.store
        self._requests: deque[float] = deque()

    async def initialize(self) -> None:
        async with self.store.transaction():
            await self.store.db.execute(_RECEIPTS)

    @property
    def paired(self) -> bool:
        digest = self.service.s.sanctuary_device_sha256.get_secret_value()
        return bool(re.fullmatch("[a-f0-9]{64}", digest)) and not any(
            secret and hmac.compare_digest(hashlib.sha256(secret.encode()).hexdigest(), digest)
            for secret in (
                *configured_secrets(self.service.s),
                self.service.s.memory_self_token.get_secret_value(),
            )
        )

    def authorize(self, request: Request) -> None:
        digest = self.service.s.sanctuary_device_sha256.get_secret_value()
        if not digest:
            raise HTTPException(404)
        if not self.paired:
            raise HTTPException(503, "pairing_unavailable")
        headers = request.headers.getlist("authorization")
        match = _TOKEN.fullmatch(headers[0]) if len(headers) == 1 else None
        if not match or not hmac.compare_digest(
            hashlib.sha256(match[1].encode("ascii")).hexdigest(), digest
        ):
            raise HTTPException(401, "device_required", headers={"WWW-Authenticate": "Bearer"})
        if (
            request.scope["query_string"]
            or "cookie" in request.headers
            or "origin" in request.headers
        ):
            raise HTTPException(400, "device_request_required")
        now = time.monotonic()
        while self._requests and self._requests[0] <= now - 60:
            self._requests.popleft()
        if len(self._requests) >= 120:
            raise HTTPException(429, "device_busy")
        self._requests.append(now)

    async def _patrol(self) -> bool:
        module = self.service.modules.get("bilibili_surf")
        if module is None or module.inactive_reason is not None:
            return False
        # Local patrol acquires store.lock. Remote modules use their cached push.
        try:
            async with asyncio.timeout(0.5):
                return await module.current_activity() == "bili_patrol"
        except Exception:
            return False

    async def _learning_tx(self, now: float) -> bool:
        for kind in ("rvc_cover", "rvc_train"):
            spec = self.service.colab_compute.get_job_type_spec(kind)
            if spec and await self.store.one(
                "SELECT 1 FROM colab_jobs WHERE status='running' AND job_type=? "
                "AND started_at>? AND started_at<=? LIMIT 1",
                (kind, now - spec["timeout_seconds"], now),
            ):
                return True
        return False

    async def _dreaming_tx(self, now: float, policy: DreamSettings) -> bool:
        # A five-minute visual cue after an actual draw, never during a missed slot.
        window = self.service.dreams.window(now)
        if window:
            for slot in slots(window, policy):
                if await self.store.one(
                    "SELECT 1 FROM dream_entries WHERE window=? AND payload IS NOT NULL "
                    "AND created_at>? AND created_at<=? AND wake_at>? AND expires_at>?",
                    (slot.key, now - 300, now, now, now),
                ):
                    return True
        return False

    async def _minecraft_tx(self, data: dict[str, Any], row: Row | None, now: float) -> Minecraft:
        world = self.service.world_state
        today = datetime.fromtimestamp(now, ZONE).date().isoformat()
        online, stage = _live_mc(data, row, now)
        last_stage = minutes = None
        highlight: Highlight | None = None
        events = await self.store.all(
            "SELECT * FROM global_events WHERE source_module='minecraft' AND event_type "
            "IN ('mc_session_recap','mc_progression_milestone','mc_rare_find') "
            "AND created_at>? AND created_at<=? ORDER BY created_at DESC,rowid DESC LIMIT 24",
            (now - 7 * DAY, now),
        )
        for event in events:
            try:
                public = world.public_event_from_row(event)
                safe = public_mc_recap(public.payload)
            except (ValueError, KeyError, TypeError):
                continue
            if safe is None:
                continue
            kind = public.event_type
            if kind == "mc_progression_milestone":
                last_stage = last_stage or _stage(public.payload.get("stage"))
            last_stage = last_stage or _stage(safe.get("progression_stage"))
            if highlight is None or highlight == "session":
                highlight = _HIGHLIGHTS[kind]
            if kind == "mc_session_recap" and safe.get("recap_date") == today and minutes is None:
                total = safe.get("daily_total_minutes")
                if type(total) is int and 0 <= total <= 1440:
                    minutes = total
        return Minecraft(
            online=online,
            stage=stage,
            last_public_stage=last_stage,
            highlight=highlight,
            today_minutes=minutes,
            deaths=None,
        )

    async def status(self) -> Status:
        svc = self.service
        exp = svc.world_state.experience
        patrol = await self._patrol()
        async with self.store.lock:
            now = svc.world_state.clock()
            policy, _ = await svc.dreams.journal.settings_tx()
            capabilities: list[Capability] = ["keepsake", "interaction"]
            if policy.shares:
                capabilities.append("dreams")
            row, battery = await exp.vitals_tx(now)
            rest = self.store.runtime.rest_kind(now) if row else None
            dreaming = bool(row and rest != "awake" and await self._dreaming_tx(now, policy))
            module = svc.modules.get("minecraft")
            reader = getattr(module, "status_dict", None)
            data = reader() if reader and module.inactive_reason is None else {}
            mc = await self._minecraft_tx(data, row, now)
            activity = _activity(
                row,
                now,
                audio=exp.audio_activity,
                voice=svc.voice_companion.has_live_session(),
                playing=bool(mc.online and data.get("paused") is not True),
                patrol=patrol,
                studying=await self._learning_tx(now),
                rest=rest,
                dreaming=dreaming,
                warmth=svc.s.sanctuary_warmth,
            )
            energy = row["energy"] if row else None
            tag = exp.circadian_tag(now, energy=energy) if energy is not None else None
            return Status(
                activity=activity,
                status_line=_LINES[activity],
                capabilities=capabilities,
                energy=energy,
                social_battery=battery,
                mood=row["mood"] if row and row["mood"] in MOODS else None,
                rhythm=tag or None,
                rest=rest,
                sleeping=activity in {"sleeping", "napping", "dreaming"} if row else None,
                dreaming=activity == "dreaming" if row else None,
                warmth=svc.s.sanctuary_warmth,
                mc=mc,
            )

    async def keepsake(self) -> Keepsake:
        view = await self.status()
        kind: Note = "company"
        if view.sleeping:
            kind = "rest"
        elif view.activity in {"singing", "studying"}:
            kind = "practice"
        elif view.mc.online or view.mc.highlight:
            kind = "adventure"
        options = _NOTES[kind]
        index = int(self.service.world_state.clock() // (6 * 3600)) % len(options)
        return Keepsake(kind=kind, text=options[index])

    async def receive(self, event: Interaction) -> Receipt:
        digest = self.store.vault.digest("sanctuary-v1", self.service.s.namespace, event.id)
        async with self.store.transaction():
            now = self.service.world_state.clock()
            previous = await self.store.one(
                "SELECT kind FROM sanctuary_receipts WHERE digest=? AND received_at>?",
                (digest, now - 7 * DAY),
            )
            if previous:
                if previous["kind"] != event.kind:
                    raise HTTPException(409, "interaction_id_conflict")
                return Receipt(duplicate=True)
            counts = await self.store.one(
                "SELECT COUNT(*) AS total, SUM(received_at>?) AS recent FROM sanctuary_receipts "
                "WHERE received_at>?",
                (now - 60, now - DAY),
            )
            if counts["total"] >= 256 or (counts["recent"] or 0) >= 12:
                raise HTTPException(429, "interaction_limit")
            await self.store.db.execute(
                "DELETE FROM sanctuary_receipts WHERE received_at<=?", (now - 7 * DAY,)
            )
            await self.store.db.execute(
                "INSERT INTO sanctuary_receipts VALUES(?,?,?)", (digest, event.kind, now)
            )
            return Receipt(duplicate=False)


def _device(request: Request) -> Sanctuary:
    return request.app.state.service.sanctuary


async def _authorize(request: Request) -> None:
    _device(request).authorize(request)


async def companion_response(
    request: Request,
    call_next: Callable[[Request], Awaitable[Response]],
) -> Response:
    try:
        response = await call_next(request)
    except Exception as exc:
        log.warning("event=companion_unavailable exc=%s", type(exc).__name__)
        response = JSONResponse({"detail": "companion_unavailable"}, status_code=503)
    response.headers.update(
        {
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
        }
    )
    return response


router = APIRouter(prefix=PREFIX, dependencies=[Depends(_authorize)])


@router.get("/status")
async def status(request: Request) -> Status:
    return await _device(request).status()


@router.get("/dreams")
async def dreams(request: Request) -> Letters:
    svc = _device(request).service
    cards = await svc.dreams.journal.cards(svc.world_state.clock())
    if cards is None:
        raise HTTPException(404)
    return Letters(cards=cards)


@router.get("/keepsake")
async def keepsake(request: Request) -> Keepsake:
    return await _device(request).keepsake()


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError("duplicate fields")
    return values


@router.post("/interaction")
async def interaction(request: Request) -> Receipt:
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise HTTPException(415, "json_required")
    payload = bytearray()
    async for chunk in request.stream():
        if len(chunk) + len(payload) > 512:
            raise HTTPException(413, "interaction_too_large")
        payload.extend(chunk)
    try:
        event = Interaction.model_validate(json.loads(payload.decode(), object_pairs_hook=_unique))
    except ValueError:
        raise HTTPException(400, "invalid_interaction") from None
    return await _device(request).receive(event)
