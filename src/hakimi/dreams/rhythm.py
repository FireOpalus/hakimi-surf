"""Opportunities on the existing sleep clock, never a queue of missed draws."""

from __future__ import annotations

import random
from dataclasses import dataclass

from .types import DreamSettings, Stage, Window


@dataclass(frozen=True, slots=True)
class Slot:
    key: str
    stage: Stage
    start: float
    stop: float


def slots(window: Window, policy: DreamSettings) -> tuple[Slot, ...]:
    duration = window.end - window.start
    if not policy.enabled:
        return ()
    if window.kind == "day_rest":
        if not policy.naps or duration <= policy.nap_quiet_minutes * 60:
            return ()
        return (Slot(window.key, "nap", window.start, window.end),)
    quiet = policy.quiet_minutes * 60
    if duration <= quiet:
        return ()
    # Leave at least a sleep cycle (or the longer configured quiet time plus
    # observation margin) per draw. Keep the final opportunity close to wake.
    count = min(policy.night_slots, max(1, int(duration // max(5400, quiet + 1800))))
    width = min(duration / count, quiet + 2700)
    stride = (duration - width) / max(1, count - 1)
    result: list[Slot] = []
    for index in range(count):
        start = window.start + index * stride
        stage: Stage = "first" if index == 0 else "dawn" if index == count - 1 else "deep"
        # Keep the old night key and the default dawn key stable. Adding a deep
        # opportunity in Admin must not turn a failed dawn draw into a new one.
        suffix = 1 if stage == "dawn" else index + 1
        key = window.key if index == 0 else f"{window.key}.{suffix}"
        result.append(Slot(key, stage, start, min(start + width, window.end)))
    return tuple(result)


def current_slot(window: Window, policy: DreamSettings, now: float) -> Slot | None:
    return next((s for s in slots(window, policy) if s.start <= now < s.stop), None)


def draw_slot(slot: Slot, policy: DreamSettings) -> bool:
    chance = policy.nap_probability if slot.stage == "nap" else policy.night_probability
    # The sleep key is a keyed digest. Retries, competing workers and restarts
    # all see the same draw, independent of composition and sharing.
    return random.Random("draw:" + slot.key).random() < chance
