"""Choose one safe leg from observed spatial memory. No world-specific routes."""

from __future__ import annotations

import math
from typing import Any

from .play_brain_objectives import Position


def shared_home(brain: Any) -> Position | None:
    if brain._waypoints.get("home", {}).get("via") == "shared_home":
        return brain._camp_pos("home")
    return None


def bedroom_target(brain: Any, snap: Any) -> Position | None:
    """Prefer live evidence. Never approach a missing or occupied bed from memory nearby."""
    if not snap.shared_homes:
        return None
    if snap.sheltered_bed_pos is not None:
        return snap.sheltered_bed_pos
    target = shared_home(brain)
    if not target:
        candidate = brain._waypoints.get("bedroom", {})
        if not 0 <= brain.plugin.clock() - candidate.get("updated_at", 0) < 86400:
            return None
        target = brain._camp_pos("bedroom")
    if target and math.dist(snap.pos, target) > 16:
        return target
    return None


def survey_target(brain: Any, snap: Any) -> Position | None:
    """Check old surface landmarks, one walk at a time, while provisioned and healthy."""
    if (
        not snap.shared_homes
        or snap.inside_home
        or shared_home(brain)
        or snap.sky_exposed is not True
        or snap.time_of_day not in ("day", "sunrise")
        or snap.health < 16
        or snap.food < 17
        or (snap.safe_food_count or 0) < 2
        or brain._has_nearby_hostile(snap)
    ):
        return None
    task = brain._objective
    now = brain.plugin.clock()
    room = bedroom_target(brain, snap)
    if (
        room
        and not task.recently_surveyed(room, now, radius=1)
        and math.dist(snap.pos, room) <= 128
    ):
        return room
    if room or not brain._camp_pos("home"):
        return None
    sites = []
    for name in brain._waypoints:
        if name not in {
            "camp_bed",
            "furnace",
            "workbench",
            "chest",
            "farm",
            "farm_outpost",
        } and not name.startswith("chest_"):
            continue
        site = brain._camp_pos(name)
        if not site or task.recently_surveyed(site, now) or task.field_empty(site, now):
            continue
        distance = math.dist(snap.pos, site)
        if distance <= 12:
            task.mark_surveyed(site, now)
        elif (
            distance <= min(256, brain.config.max_goto_distance)
            and abs(site[1] - snap.pos[1]) <= 40
        ):
            sites.append(site)
    return min(sites, key=lambda p: math.dist(snap.pos, p), default=None)
