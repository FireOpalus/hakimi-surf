"""The planning day and the execution windows on the bot's local calendar."""

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

from .proactive_policy import hours_bounds, minute_of_day, within_hours

MORNING_INTENT_LIMIT = 6
REVISION_INTENT_LIMIT = 3
# Older plans did not record whether the model had access to private memories.
PUBLIC_PLAN_MOODS = frozenset(
    "calm focused curious excited relaxed pleased happy sleepy playful creative cozy".split()
)
GROUP_SCRUBBED_INTENT_NOTE = "去群里看看大家在聊什么，顺势自然接话或结合公开见闻互动"


def public_plan_scope(scope: str) -> bool:
    """Only untargeted actions and canonical platform group addresses."""
    return not scope or (
        not scope.startswith(("owner", "boundowner", "private", "channel:", "dm:"))
        and re.fullmatch(r"[a-z][a-z0-9_]{0,31}:-?[0-9]{1,32}", scope) is not None
    )


def public_action_owners(engine) -> dict[str, str]:
    modules = {
        m.module_id
        for m in engine.service.modules.active()
        if "owner_context_only" not in getattr(m, "capabilities", ())
    }
    return {
        name: owner
        for name, owner in engine.catalog.owners.items()
        if owner in modules and not engine.catalog.actions[name].owner_only
    }


def public_agenda_item(item, actions: dict[str, str]) -> bool:
    return bool(
        not item.get("owner_directed")
        and not item.get("private_note", True)
        and item.get("target_module")
        and actions.get(item["action_name"]) == item["target_module"]
    )


async def agenda_items(
    store, day: str, *, public_actions: dict[str, str] | None = None
) -> list[dict]:
    """Read the itinerary and live execution status within the caller's SQLite lock."""
    rows = await store.all(
        "SELECT i.id,i.action_name,i.execute_after,i.expire_at,i.status,i.result_reason,"
        "i.target_module,i.target_scope,"
        "json_type(i.gate_condition_json,'$.private_note') IS NOT 'false' AS private_note,"
        "CASE WHEN i.target_scope NOT LIKE 'owner:%' AND "
        "i.target_scope NOT LIKE 'boundowner:%' AND "
        "json_extract(i.gate_condition_json,'$.private_note') IS NOT 0 THEN '' "
        "ELSE json_extract(i.intent_note_json,'$.note') END AS note, "
        "(i.target_scope LIKE 'owner:%' OR i.target_scope LIKE 'boundowner:%') "
        "AS owner_directed "
        "FROM life_agenda_items a JOIN scheduled_intents i ON i.id=a.intent_id "
        "WHERE a.day=? AND i.origin='planner' "
        "AND (?=0 OR (owner_directed=0 AND private_note=0)) "
        "ORDER BY i.execute_after,i.rowid",
        (day, int(public_actions is not None)),
    )
    result = []
    for row in rows:
        item = dict(row)
        if not public_plan_scope(item.pop("target_scope")):
            item["private_note"] = True
        if public_actions is None or public_agenda_item(item, public_actions):
            result.append(item)
    return result


@dataclass(frozen=True)
class AgendaDay:
    day: date
    zone: ZoneInfo
    wake: float
    windows: tuple[tuple[float, float], ...]

    def morning_due_at(self, now: float) -> float | None:
        if self.windows and now < self.windows[-1][1]:
            return max(now, self.wake)
        return None

    def window(
        self, *, at: str, earliest: float, relative: float, ttl: float
    ) -> tuple[float, float] | None:
        """An absolute request must fit. A relative suggestion can wait for opening."""
        times = []
        if at:
            try:
                minute = minute_of_day(at)
            except ValueError:
                return None
            local = datetime.combine(self.day, time(minute // 60, minute % 60), self.zone)
            for fold in (0, 1):
                stamp = local.replace(fold=fold).timestamp()
                if datetime.fromtimestamp(stamp, self.zone).strftime("%H:%M") == at:
                    times.append(stamp)
        for start, end in self.windows:
            for stamp in times if at else [max(start, relative)]:
                if start <= stamp < end and stamp >= earliest:
                    return stamp, min(end, stamp + ttl)
        return None


@lru_cache(maxsize=64)
def agenda_day(day: date, zone: ZoneInfo, rest: str | None, quiet: str | None = None) -> AgendaDay:
    """Sleep bounds all actions. Quiet hours further limit outbound social actions."""
    quiet_span = hours_bounds(quiet) if quiet else None
    rest_span = hours_bounds(rest) if rest else None
    wake_minute = rest_span[1] if rest_span else 0
    midnight = datetime.combine(day, time.min, zone)
    wake = (midnight + timedelta(minutes=wake_minute)).timestamp()
    tomorrow = int((midnight + timedelta(days=1)).timestamp())
    windows = []
    opened = None
    for stamp in range(int(midnight.timestamp()), tomorrow, 60):
        wall = datetime.fromtimestamp(stamp, zone)
        minute = wall.hour * 60 + wall.minute
        if not (quiet_span and within_hours(minute, quiet_span)) and not (
            rest_span and within_hours(minute, rest_span)
        ):
            if opened is None:
                opened = stamp
        elif opened is not None:
            windows.append((opened, stamp))
            opened = None
    if opened is not None:
        windows.append((opened, tomorrow))
    return AgendaDay(day, zone, wake, tuple(windows))
