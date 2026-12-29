"""Observe the world clock. No setters on the world, action catalog or chat paths."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from ..automation_staging import consume_tx
from ..proactive_policy import hours_bounds
from .composer import compose
from .journal import Journal
from .materials import diary_images_tx, public_images
from .prose import polish
from .rhythm import current_slot, draw_slot
from .types import DreamSettings, Stage, Window

if TYPE_CHECKING:
    from ..service import Service

log = logging.getLogger("hakimi")


class DreamEngine:
    def __init__(self, service: Service) -> None:
        self.service = service
        self.store = service.store
        self.journal = Journal(service.store)
        self._observing: tuple[str, float] | None = None
        self._next_prune = 0.0
        self._awake: tuple[float, float, str] | None = None
        self._bedtime: tuple[str, float, str] | None = None

    def window(self, now: float) -> Window | None:
        runtime = self.store.runtime
        kind = runtime.rest_kind(now)
        if kind == "awake":
            return None
        if kind == "day_rest":
            start, end = runtime.day_rest
            anchor = str(int(start))
        elif kind == "sleep":
            local = datetime.fromtimestamp(now, ZoneInfo(self.store.s.bot_timezone))
            left, right = hours_bounds(runtime.rest_hours.rest_hours)
            midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
            if left > right and local.hour * 60 + local.minute < right:
                midnight -= timedelta(days=1)
            start = (midnight + timedelta(minutes=left)).timestamp()
            end = (midnight + timedelta(days=int(left > right), minutes=right)).timestamp()
            anchor = midnight.date().isoformat()
        else:
            return None
        key = self.store.vault.digest("dream-window", self.store.s.namespace, kind, anchor)
        return Window(key, kind, start, end)

    def _ready(self) -> bool:
        return self.service.life_engine.config.enabled and self.service.world_state.experience.ready

    async def _modules_idle(self) -> bool:
        # Bilibili takes the store lock itself. Never poll modules in a transaction.
        try:
            async with asyncio.timeout(2):
                for module in self.service.modules.active():
                    if await module.current_activity():
                        return False
        except Exception:
            return False
        return True

    async def _idle_since_tx(self, now: float, window: Window | None) -> float | None:
        current = self.service.world_state.current
        if (
            not self._ready()
            or current.current_module != "idle"
            or current.focus_level != "LOW"
            or self.service.world_state.experience.audio_activity
            or self.service.voice_companion.has_live_session()
        ):
            return None
        row = await self.store.one(
            "SELECT r.mc_task,r.mc_until,r.bili_until,r.mood_until,w.mood,w.last_proactive_at,"
            "s.last_reply_at,d.started,d.ends,"
            "(SELECT MAX(created) FROM jobs WHERE kind='message' AND created>=?) last_inbound "
            "FROM world_rhythm r "
            "JOIN world_state w ON w.singleton=r.id JOIN world_day_rest d ON d.id=r.id "
            "JOIN world_social_battery s ON s.id=r.id WHERE r.id=1 AND s.active_turns=0 "
            "AND w.current_module='idle' AND w.focus_level='LOW' "
            "AND NOT EXISTS(SELECT 1 FROM jobs WHERE status IN ('pending','working') "
            "AND expires>?) "
            "AND NOT EXISTS(SELECT 1 FROM scheduled_intents WHERE status='executing' "
            "AND expire_at>?)",
            (now - 7200, now, now),
        )
        if (
            not row
            or row["mc_task"]
            or (row["mc_until"] or 0) > now
            or (row["bili_until"] or 0) > now
        ):
            return None
        if (
            window
            and window.kind == "day_rest"
            and not (
                row["started"] <= now < row["ends"] and int(row["started"]) == int(window.start)
            )
        ):
            return None
        if window is None:
            gentle = {"calm", "resting", "sleeping"}
            if (
                (row["mood_until"] or 0) > now
                or row["mood"] not in gentle
                or current.mood not in gentle
                or await self.store.one(
                    "SELECT 1 FROM scheduled_intents WHERE status='pending' AND expire_at>?"
                    " LIMIT 1",
                    (now,),
                )
            ):
                return None
        return max(
            row["last_reply_at"] or 0, row["last_proactive_at"] or 0, row["last_inbound"] or 0
        )

    async def _quiet_tx(self, window: Window, policy: DreamSettings, now: float) -> bool:
        last = await self._idle_since_tx(now, window)
        if last is None:
            self._observing = None
            return False
        if not self._observing or self._observing[0] != window.key or self._observing[1] > now:
            self._observing = window.key, now
        since = max(window.start, self._observing[1], last)
        minutes = policy.nap_quiet_minutes if window.kind == "day_rest" else policy.quiet_minutes
        return now - since >= minutes * 60

    async def _chapter_tx(self, window: Window, stage: Stage, now: float):
        bridge = self.service.automation_bridge
        # Dawn may be on the next calendar day. Use the actual sleep start, not the slot.
        start = datetime.fromtimestamp(window.start, ZoneInfo(self.store.s.bot_timezone))
        for candidate in dict.fromkeys((stage, "first", "deep", "dawn", "nap")):
            item = await bridge.pending_tx(
                "dream_chapter",
                start.date().isoformat(),
                now,
                slot=f"{window.kind}:{candidate}",
            )
            if item:
                return item
        return None

    async def tick(self, now: float | None = None) -> str | None:
        ts = time.time() if now is None else now
        if ts >= self._next_prune:
            await self.journal.prune(ts)
            self._next_prune = ts + 3600
        window = self.window(ts)
        if not window:
            self._observing = self._bedtime = None
            if self._ready():
                state = self.service.world_state.current
                self._awake = ts, state.energy, state.mood
            await self._wake(ts, read_hint=False)
            return None

        async with self.store.lock:
            if not self._ready():
                self._observing = None
                return None
            if not self._bedtime or self._bedtime[0] != window.key:
                # The world clock switches to "sleeping" and restores energy.
                # Prefer the last real awake sample over a later sleep reading.
                state = self.service.world_state.current
                energy, mood = state.energy, state.mood
                if self._awake and 0 <= window.start - self._awake[0] <= 300:
                    _, energy, mood = self._awake
                self._bedtime = window.key, energy, mood
            _, energy, mood = self._bedtime
            policy, revision = await self.journal.settings_tx()
            slot = current_slot(window, policy, ts)
            if not slot or await self.journal.occupied_tx(slot.key):
                self._observing = None
                return None
        if not await self._modules_idle():
            self._observing = None
            return None
        # Keep the true end for wake settlement, even for the first slot.
        visit = replace(window, key=slot.key, start=slot.start)
        async with self.store.lock:
            if not await self._quiet_tx(visit, policy, ts):
                return None
        hit = draw_slot(slot, policy)

        async def still_eligible_tx(at: float) -> bool:
            return (
                self.window(at) == window
                and current_slot(window, policy, at) == slot
                and (await self.journal.settings_tx())[1] == revision
                and not await self.journal.occupied_tx(slot.key)
                and await self._quiet_tx(visit, policy, at)
            )

        bridge = getattr(self.service, "automation_bridge", None)
        if hit and bridge and bridge.enabled:
            # Keep the chapter claim and insertion atomic. A miss still collects all local
            # materials outside the transaction, including when an item just expired.
            async with self.store.transaction():
                ts = time.time() if now is None else now
                chapter = await self._chapter_tx(window, slot.stage, ts)
                if chapter:
                    if not await still_eligible_tx(ts):
                        return None
                    draft = chapter.draft(slot.stage)
                    if now is None and time.time() >= slot.stop:
                        return None
                    entry_id = await self.journal.insert_tx(visit, draft, policy, ts, polished=True)
                    if entry_id:
                        await consume_tx(self.store, chapter.id)
                    return entry_id

        signals = await public_images(self.service, policy, ts) if hit else []
        if not await self._modules_idle():
            self._observing = None
            return None
        async with self.store.transaction():
            ts = time.time() if now is None else now
            if not await still_eligible_tx(ts):
                return None
            if not hit:
                await self.journal.skip_tx(slot.key)
                return None
            signals.extend(await diary_images_tx(self.service.diary, policy, ts))
            recent, echoes = await self.journal.history_tx(ts, policy.echoes)
            draft = compose(
                slot.key,
                signals + echoes,
                recent,
                stage=slot.stage,
                policy=policy,
                energy=energy,
                mood=mood,
            )
            if not draft:
                await self.journal.skip_tx(slot.key)
                return None
            if now is None and time.time() >= slot.stop:
                return None
            entry_id = await self.journal.insert_tx(visit, draft, policy, ts)
        if entry_id and policy.mode == "assisted":
            await polish(self.service, self.journal, entry_id, draft, policy, revision)
        return entry_id

    async def _wake(self, now: float, *, read_hint: bool) -> dict[str, str] | None:
        if not await self.journal.has_wake(now, read_hint=read_hint):
            return None
        idle = self._ready() and await self._modules_idle()
        async with self.store.transaction():
            if self.store.runtime.rest_kind(now) != "awake":
                return None
            policy, _ = await self.journal.settings_tx()
            idle = (
                idle
                and policy.enabled
                and policy.afterglow
                and await self._idle_since_tx(now, None) is not None
            )
            await self.journal.settle_tx(now, idle=idle)
            if idle and read_hint:
                return await self.journal.hint_tx(now)
        return None

    async def inspiration(self, now: float) -> dict[str, str] | None:
        """The first ordinary plan after wake may precede the next worker tick."""
        try:
            return await self._wake(now, read_hint=True)
        except Exception as exc:
            log.warning("event=dream_hint_skipped reason=%s", type(exc).__name__)
            return None

    async def run(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception as exc:
                self._observing = None
                log.warning("event=dream_tick_skipped reason=%s", type(exc).__name__)
            await asyncio.sleep(60)
