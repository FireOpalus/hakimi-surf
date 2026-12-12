"""World rhythm, daytime rest limits, closing windows, and timer slot scheduling mixin."""

from __future__ import annotations

import asyncio
import math
from datetime import date, datetime, timedelta
from datetime import time as day_time

from .life_engine_config import LifeEngineConfig, _facade_attr, _zone
from .modules.actions import HourlyAction
from .proactive_policy import minute_of_day
from .world_experience import MAX_DAY_REST_MINUTES
from .world_state import IntentTicketCreate


class _LifeEngineScheduleMixin:
    """Day-rest window bounds, rhythm/rest policy updates, closing windows, and module slots."""

    def day_rest_limit(self, now):
        """First minute unavailable for a daytime nap, including the reserved daily report."""
        runtime = self.store.runtime
        if not self.config.enabled or not runtime.rest_hours.day_rest_enabled:
            return now
        max_day_rest = _facade_attr("MAX_DAY_REST_MINUTES", MAX_DAY_REST_MINUTES)
        end = now + max_day_rest * 60
        zone = _facade_attr("_zone", _zone)(self.s.bot_timezone)
        rest_cfg = runtime.rest_hours
        local_now = datetime.fromtimestamp(now, zone)
        start_day = local_now.date()
        today_closing = self.closing_window(start_day)
        if rest_cfg.active(local_now) or (
            today_closing is not None and today_closing[0] <= now < today_closing[1]
        ):
            return now
        first_minute = (int(now // 60) + 1) * 60
        if first_minute >= end:
            return end
        best = end
        start_min = end_min = 0
        if rest_cfg.enabled:
            if rest_cfg.active(datetime.fromtimestamp(first_minute, zone)):
                return first_minute
            minute_fn = _facade_attr("minute_of_day", minute_of_day)
            start_min, end_min = map(minute_fn, rest_cfg.rest_hours.split("-"))
        end_day = datetime.fromtimestamp(end, zone).date()
        day = start_day
        while day <= end_day:
            if rest_cfg.enabled:
                candidates: list[float] = [
                    datetime(
                        day.year,
                        day.month,
                        day.day,
                        start_min // 60,
                        start_min % 60,
                        tzinfo=zone,
                        fold=fold,
                    ).timestamp()
                    for fold in (0, 1)
                ]
                if start_min > end_min:
                    candidates.extend(
                        datetime(
                            day.year, day.month, day.day, 0, 0, tzinfo=zone, fold=fold
                        ).timestamp()
                        for fold in (0, 1)
                    )
                for raw_ts in candidates:
                    cand = math.ceil(raw_ts / 60.0) * 60
                    if first_minute <= cand < best and rest_cfg.active(
                        datetime.fromtimestamp(cand, zone)
                    ):
                        best = cand
            win = today_closing if day == start_day else self.closing_window(day)
            if win is not None:
                w_start, w_end = win
                lo = max(first_minute, ((w_start + 59) // 60) * 60)
                if lo < w_end and lo < best:
                    best = lo
            day += timedelta(days=1)
        return best

    async def trim_day_rest(self, now):
        start, end = self.store.runtime.day_rest
        if start <= now < end:
            limit = self.day_rest_limit(now)
            if limit < end:
                async with self.store.transaction():
                    await self.store.db.execute(
                        "UPDATE world_day_rest SET ends=MIN(ends,?) WHERE id=1 AND started=?",
                        (limit, start),
                    )
                await self.service.world_state.refresh()

    async def set_rhythm(self, schedule, rest):
        """Commit waking and outbound schedules together, preserving module preferences."""
        await self.initialize()
        runtime = self.store.runtime
        cfg_cls = _facade_attr("LifeEngineConfig", LifeEngineConfig)
        async with self._config_lock, runtime.rest_hours_lock:
            now = self.clock()
            fields = self.env_config.model_dump(exclude={"module_settings", "action_modes"})
            if schedule is not None and schedule.keys() - fields.keys():
                raise ValueError("unknown_schedule_field")
            if schedule is not None and "quiet_hours" not in schedule and rest is not None:
                schedule = {**schedule, "quiet_hours": rest.rest_hours}
            cfg = cfg_cls.model_validate(
                {**self.config.model_dump(), **(fields if schedule is None else schedule)}
            )
            overridden = schedule is not None or cfg != self.env_config
            await self.service.world_state.experience.advance(now)
            async with self.store.transaction():
                if overridden:
                    await self.store.db.execute(
                        "INSERT OR REPLACE INTO admin_config VALUES ('life_engine',?)",
                        (self.store.vault.seal("admin:life_engine", cfg.model_dump()),),
                    )
                else:
                    await self.store.db.execute("DELETE FROM admin_config WHERE key='life_engine'")
                await runtime.persist_rest_hours(rest)
            self.config = cfg
            self.overridden = overridden
            runtime.apply_rest_override(rest)
            await self.trim_day_rest(now)
            await self.planner.sync_wake(now)
        self.wakeup.set()

    async def set_rest_policy(self, value):
        async with self._config_lock:
            now = self.clock()
            await self.service.world_state.experience.advance(now)
            await self.store.runtime.set_rest_hours(value)
            await self.trim_day_rest(now)
            if self.planner.journal.ready:
                await self.planner.sync_wake(now)
        self.wakeup.set()
        return self.store.runtime.rest_hours_status(now)

    def closing_window(self, local_day: date) -> tuple[int, int] | None:
        windows = self.planner.calendar(local_day, social=True).windows
        if windows:
            start, end = windows[-1]
            return int(max(start, end - 900)), int(end)
        return None

    def closing_due(self, stamp: float) -> bool:
        window = self.closing_window(
            datetime.fromtimestamp(stamp, _facade_attr("_zone", _zone)(self.s.bot_timezone)).date()
        )
        return bool(window and window[0] <= stamp < window[1])

    # Public 2.1 compatibility entry points for the QQ delivery service.
    digest_window = closing_window
    digest_due = closing_due

    async def next_digest_at(self, now):
        from .life_config_compat import next_owner_digest

        return await next_owner_digest(self, now)

    def slot_window(self, module, slot, day):
        at = slot.effective_time(module.scheduling(self.config))
        if at is None:
            return self.closing_window(day)
        start = datetime.combine(
            day, day_time.fromisoformat(at), _facade_attr("_zone", _zone)(self.s.bot_timezone)
        ).timestamp()
        return start, start + slot.ttl

    def slot_occurrences(self, module, slot, now):
        local = datetime.fromtimestamp(now, _facade_attr("_zone", _zone)(self.s.bot_timezone))
        if isinstance(slot, HourlyAction):
            start = int(local.replace(minute=0, second=0, microsecond=0).timestamp())
            for stamp in (start, start + 3600):
                day = datetime.fromtimestamp(stamp, local.tzinfo).date()
                yield day, stamp, stamp + 3600, f"timer:{slot.name}:hour:{stamp}"
            return
        for day in (local.date(), local.date() + timedelta(days=1)):
            if window := self.slot_window(module, slot, day):
                start, end = window
                yield day, start, end, f"timer:{slot.name}:{day}:{slot.at or int(start)}"

    async def next_slot_at(self, module, slot, now):
        if not self.config.enabled or (slot.enabled and not slot.enabled()):
            return None
        if not self.slot_available(module, slot):
            return None
        for day, start, end, key in self.slot_occurrences(module, slot, now):
            if now >= end or (slot.attempted and await slot.attempted(day.isoformat())):
                continue
            async with self.store.lock:
                finished = await self.store.one(
                    "SELECT 1 FROM scheduled_intents WHERE dedupe_key=? "
                    "AND status NOT IN ('pending','executing')",
                    (key,),
                )
            if not finished:
                return max(now, start)
        return None

    def slot_available(self, module, slot):
        spec = self.catalog.actions.get(slot.name)
        if not spec or self.catalog.owners[slot.name] != module.module_id:
            return False
        try:
            self.resolve(
                dict(
                    action_name=slot.name,
                    target_module=module.module_id,
                    action_type=slot.name,
                    target_scope=slot.target_scope,
                    origin="timer",
                )
            )
        except ValueError:
            return False
        return True

    async def schedule_due(self, now: float) -> None:
        local = datetime.fromtimestamp(now, _facade_attr("_zone", _zone)(self.s.bot_timezone))
        day = local.date().isoformat()
        journal = self.planner.journal
        poll = await journal.observe_tick(day, now)
        readers = {}
        for module in self.service.modules.active():
            for slot in self.service.modules.schedules_for(module):
                if poll and slot.receipts:
                    readers[slot.name] = slot.receipts
                occurrence = next(self.slot_occurrences(module, slot, now), None)
                if occurrence is None:
                    continue
                _, start, end, key = occurrence
                if not start <= now < end:
                    continue
                if not self.slot_available(module, slot) or (slot.enabled and not slot.enabled()):
                    continue
                if slot.receipts and await journal.observe_slot(day, slot, start, end):
                    readers[slot.name] = slot.receipts
                ticket = IntentTicketCreate(
                    action_name=slot.name,
                    target_module=module.module_id,
                    action_type=slot.name,
                    origin="timer",
                    target_scope=slot.target_scope,
                    execute_after=start,
                    expire_at=end,
                    dedupe_key=key,
                )
                await self.service.world_state.enqueue_intent(ticket, now=now)
        if readers:
            await asyncio.gather(*(journal.sample_receipts(k, read) for k, read in readers.items()))
