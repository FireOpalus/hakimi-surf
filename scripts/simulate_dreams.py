"""Offline rehearsal. Only the synthetic key and synthetic inputs depend on --seed."""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import random
import re
import tempfile
from collections import Counter
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast, get_args

from pydantic import SecretStr

from hakimi.config import Settings
from hakimi.dreams.composer import MOTIFS
from hakimi.dreams.engine import DreamEngine
from hakimi.dreams.rhythm import slots
from hakimi.dreams.types import DAY, ZONE, Draft, DreamSettings, Kind
from hakimi.event_ledger import EventLedger
from hakimi.roaming_logger import PatrolDiary
from hakimi.store import Store
from hakimi.world_state import WorldStateManager

if TYPE_CHECKING:
    from hakimi.service import Service

START = datetime(2027, 1, 1, tzinfo=ZONE).timestamp()
_WRITE = re.compile(r"\s*(?:INSERT(?: OR \w+)? INTO|UPDATE|DELETE FROM|REPLACE INTO)\s+(\w+)", re.I)


def require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def check_story(draft: Draft, recent: list[Draft]) -> None:
    require(draft.world not in {d.world for d in recent[:7]}, "world repeat")
    require(draft.style not in {d.style for d in recent[:10]}, "story repeat")
    require(not recent or draft.kind != recent[0].kind, "adjacent type repeat")
    require(draft.theme not in {d.theme for d in recent[:2]}, "recent theme repeat")
    require(draft.title not in {d.title for d in recent[:8]}, "title repeat")
    require(draft.ending_index not in {d.ending_index for d in recent[:5]}, "ending repeat")
    require(
        draft.body.split("。", 1)[0] not in {d.body.split("。", 1)[0] for d in recent[:7]},
        "opening repeat",
    )
    used = {i.motif for d in recent[:4] for i in d.images}
    require(not used.intersection(i.motif for i in draft.images), "image repeat")
    require(
        draft.kind != "nightmare" or all(d.kind != "nightmare" for d in recent[:2]),
        "consecutive nightmares",
    )
    previous = next((d for d in recent if d.world == draft.world), None)
    require(draft.chapter == (previous.chapter + 1 if previous else 1), "chapter drift")
    require((draft.chapter > 3) == bool(draft.guest), "guest before end of arc")
    require(draft.guest != draft.world, "self visit")
    require("合成样本" not in draft.body, "raw source leak")


async def rehearse(
    store: Store, days: int, rng: random.Random, night_slots: int = 2
) -> dict[str, object]:
    world = WorldStateManager(store.s, store, clock=lambda: START)
    await world.initialize()
    diary = PatrolDiary(store.s, store)
    ledger = EventLedger(store.s, store)
    await diary.initialize()
    await ledger.initialize()

    async def synthetic_images(*, now: float) -> list[str]:
        return ["合成样本 " + " ".join(rng.sample(MOTIFS, 5))]

    service = cast(
        "Service",
        SimpleNamespace(
            store=store,
            world_state=world,
            diary=diary,
            event_ledger=ledger,
            ai=None,
            modules=SimpleNamespace(active=tuple),
            voice_companion=SimpleNamespace(has_live_session=lambda: False),
            life_engine=SimpleNamespace(config=SimpleNamespace(enabled=True)),
            memory_hub=SimpleNamespace(public_experience_summaries=synthetic_images),
        ),
    )
    engine = DreamEngine(service)
    policy = DreamSettings(night_slots=night_slots)
    await engine.journal.initialize()
    if night_slots != DreamSettings().night_slots:
        await engine.journal.save(policy, 0, START)
    writes: Counter[str] = Counter()

    def count_writes(sql: str) -> None:
        if match := _WRITE.match(sql):
            writes[match[1].lower()] += 1

    await store.db.set_trace_callback(count_writes)
    kinds: Counter[str] = Counter()
    phases: Counter[str] = Counter()
    worlds: Counter[str] = Counter()
    routes: set[tuple[str, str]] = set()
    bodies: set[str] = set()
    max_chapter = misses = opportunities = 0
    for day in range(days):
        base = START + day * DAY
        for hour in (13, 23):
            start = base + hour * 3600
            if hour == 13:
                # Only the fixture sets nap times. The dream engine is a clock reader.
                await store.db.execute(
                    "UPDATE world_day_rest SET started=?, ends=? WHERE id=1", (start, start + 1800)
                )
                await world.refresh()
            awake = world.current
            world.current = awake.model_copy(
                update={
                    "energy": rng.randrange(10, 95),
                    "mood": rng.choice(["curious", "sad", "pleased", "calm"]),
                }
            )
            await engine.tick(start - 1)
            world.current = awake
            window = engine.window(start)
            if not window:
                raise RuntimeError("missing synthetic sleep")
            for slot in slots(window, policy):
                opportunities += 1
                minutes = policy.nap_quiet_minutes if slot.stage == "nap" else policy.quiet_minutes
                now = slot.start + 60 * minutes
                await engine.tick(slot.start)
                recent, _ = await engine.journal.history_tx(now, True)
                entry = await engine.tick(now)
                require(await engine.journal.occupied_tx(slot.key), "missing slot receipt")
                require(not await engine.tick(now + 1), "duplicate roll")
                if not entry:
                    misses += 1
                    continue
                draft = (await engine.journal.history_tx(now, True))[0][0]
                check_story(draft, recent)
                require(draft.body not in bodies, "duplicate story")
                bodies.add(draft.body)
                kinds[draft.kind] += 1
                phases[draft.stage] += 1
                worlds[draft.world] += 1
                max_chapter = max(max_chapter, draft.chapter)
                if draft.guest:
                    routes.add((draft.world, draft.guest))
            await engine.tick(window.end)
    await store.db.set_trace_callback(None)
    require(writes["world_day_rest"] == days, "nap schedule changed")
    unexpected = {k for k in writes if not k.startswith("dream_")} - {"world_day_rest"}
    require(not unexpected, f"unexpected write to {sorted(unexpected)}")
    for table in (
        "ledger",
        "dream_passes",
        "dream_letters",
        "memory",
        "roaming_events",
        "event_ledger",
        "global_events",
        "jobs",
        "outbox",
        "scheduled_intents",
    ):
        require(not await store.one(f"SELECT 1 FROM {table} LIMIT 1"), f"nonempty {table}")
    require(len(bodies) + misses == opportunities, "missing opportunity")
    if days >= 120:
        require(set(kinds) == set(get_args(Kind)), "missing dream type")
        require(bool(routes) and max_chapter >= 5, "no visitor return")
        require(misses > 0, "no blank slots")
        if night_slots >= 3:
            require(phases["deep"] > 0, "no deep sleep draw")
    return {
        "days": days,
        "night_slots": night_slots,
        "opportunities": opportunities,
        "dreams": len(bodies),
        "blank": misses,
        "kinds": dict(kinds),
        "stages": dict(phases),
        "worlds": len(worlds),
        "max_chapter": max_chapter,
        "routes": len(routes),
        "memory_writes": writes["memory"],
        "paid_reservations": writes["ledger"],
        "duplicates": sum(kinds.values()) - len(bodies),
    }


async def simulate(days: int, seed: int, night_slots: int = 2) -> dict[str, object]:
    rng = random.Random(seed)
    with tempfile.TemporaryDirectory(prefix="dream-rehearsal-") as temp:
        # No .env, user credentials, external client or production file path.
        config = Settings.model_construct(
            data_dir=Path(temp),
            gemini_api_key=SecretStr("offline"),
            encryption_key=SecretStr(base64.urlsafe_b64encode(rng.randbytes(32)).decode("ascii")),
            rest_hours_enabled=True,
        )
        store = Store(config)
        await store.open()
        try:
            return {"seed": seed, **await rehearse(store, days, rng, night_slots)}
        finally:
            await store.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=180)
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--night-slots", type=int, choices=range(1, 5), default=2)
    args = parser.parse_args()
    if not 1 <= args.days <= 3650:
        parser.error("days must be between 1 and 3650")
    print(
        json.dumps(
            asyncio.run(simulate(args.days, args.seed, args.night_slots)),
            ensure_ascii=False,
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    main()
