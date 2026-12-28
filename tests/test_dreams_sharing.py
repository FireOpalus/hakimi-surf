"""Opt-in at creation, independent cooldown, minimal read-only projection."""

from __future__ import annotations

import asyncio

import pytest

from hakimi.dreams.composer import preview
from hakimi.dreams.journal import Journal
from hakimi.dreams.types import DAY, Browse, DreamSettings, Preview
from hakimi.store import Store
from tests.test_dreams import NIGHT, seed

OPEN = DreamSettings(sharing="spontaneous", share_probability=1.0)
GOOD = preview(Preview(kind="wish", seed=22))


async def test_opt_in_only_on_new_clear_non_nightmares(store: Store) -> None:
    journal = Journal(store)
    await journal.initialize()
    await seed(journal, NIGHT, "old", GOOD)
    assert await journal.cards(NIGHT) is None
    await journal.save(OPEN, 0, NIGHT)
    assert await journal.cards(NIGHT) == []
    nightmare = preview(Preview(kind="nightmare"))
    await seed(journal, NIGHT, "bad", nightmare, OPEN)
    assert not await store.one("SELECT 1 FROM dream_share_clock")
    zero = OPEN.model_copy(update={"share_probability": 0.0})
    await journal.save(zero, 1, NIGHT)
    await seed(journal, NIGHT, "chance", GOOD, zero)
    assert await journal.cards(NIGHT) == []
    short = OPEN.model_copy(update={"retention_days": 1})
    await journal.save(short, 2, NIGHT)
    await seed(journal, NIGHT, "clear", GOOD, short)
    changes = store.db.total_changes
    assert await journal.cards(NIGHT - 1) == []
    cards = await journal.cards(NIGHT + DAY * 0.45)
    assert cards and len(cards) == 1
    assert set(cards[0].model_dump()) == {
        "kind",
        "world",
        "motifs",
        "fragment_index",
        "ending_index",
        "age_days",
        "reality",
    }
    assert cards[0].reality == "fiction" and cards[0].age_days == 0
    assert await journal.cards(NIGHT + DAY * 0.46) == []
    assert store.db.total_changes == changes


@pytest.mark.parametrize("operation", ["delete", "revoke", "private", "disable"])
async def test_cooldown_survives_admin_revocation_and_rollback(
    store: Store, operation: str
) -> None:
    journal = Journal(store)
    await journal.initialize()
    await journal.save(OPEN, 0, NIGHT)
    entry = await seed(journal, NIGHT, "first", GOOD, OPEN)
    assert (await journal.detail(entry, NIGHT))["shared"]
    if operation == "delete":
        await journal.delete(entry)
    elif operation == "revoke":
        await journal.revoke(entry, NIGHT)
        await journal.revoke(entry, NIGHT)
        assert not (await journal.detail(entry, NIGHT))["shared"]
    else:
        policy = (
            DreamSettings()
            if operation == "private"
            else OPEN.model_copy(update={"enabled": False})
        )
        await journal.save(policy, 1, NIGHT)
        assert await journal.cards(NIGHT) is None
        await journal.save(OPEN, 2, NIGHT)
    restarted = Journal(store)
    await restarted.initialize()
    for i, delta in enumerate((-3600, 0, DAY, 36 * 3600 - 1)):
        await seed(restarted, NIGHT + delta, f"blocked-{i}", GOOD, OPEN)
    assert await restarted.cards(NIGHT + 36 * 3600) == []
    await asyncio.gather(
        *(seed(restarted, NIGHT + 36 * 3600, f"again-{i}", GOOD, OPEN) for i in range(4))
    )
    cards = await restarted.cards(NIGHT + 36 * 3600)
    assert cards and len(cards) == 1


async def test_newest_three_do_not_backfill_after_withdrawal_and_expire_despite_pin(
    store: Store,
) -> None:
    journal = Journal(store)
    await journal.initialize()
    open_daily = OPEN.model_copy(update={"share_cooldown_hours": 24})
    await journal.save(open_daily, 0, NIGHT)
    for i in range(5):
        entry = await seed(journal, NIGHT + i * DAY, str(i), GOOD, open_daily)
        await journal.favorite(entry, True, NIGHT + i * DAY)
    now = NIGHT + 4 * DAY
    cards = await journal.cards(now)
    assert cards and [c.age_days for c in cards] == [0, 1, 2]
    await journal.revoke(entry, now)
    cards = await journal.cards(now)
    assert cards and [c.age_days for c in cards] == [1, 2]
    assert await journal.cards(now + 6 * DAY) == []


async def test_admin_offer_filter_tracks_revocation_and_temporary_hidden_cards(
    store: Store,
) -> None:
    journal = Journal(store)
    await journal.initialize()
    short = OPEN.model_copy(update={"retention_days": 1})
    await journal.save(short, 0, NIGHT)
    private = await seed(journal, NIGHT - 1, "private", GOOD)
    selected = await seed(journal, NIGHT, "selected", GOOD, short)
    now = NIGHT + 0.5 * DAY
    assert await journal.cards(now) == []  # below the 55% threshold, still revocable
    active = await journal.browse(Browse(shared=True, keyword=GOOD.title), now)
    assert active["total"] == 1 and active["items"][0]["shared"]
    assert active["items"][0]["id"] == selected
    hidden = await journal.browse(Browse(shared=False), now)
    assert hidden["total"] == 1 and hidden["items"][0]["id"] == private
    await journal.revoke(selected, now)
    assert (await journal.browse(Browse(shared=True), now))["total"] == 0
    assert not any(item["shared"] for item in (await journal.browse(Browse(), now))["items"])
