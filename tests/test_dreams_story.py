"""Exercise story contours independently from the world and paid gateway."""

from __future__ import annotations

from typing import get_args

import pytest
from pydantic import ValidationError

from hakimi.dreams.composer import (
    ALL_ENDINGS,
    CUTS,
    FALSE_WAKE,
    GLIMPSES,
    MOTIFS,
    SHADOWS,
    STORIES,
    THEMES,
    VOICES,
    WORLDS,
    adjusted_weights,
    compose,
    preview,
)
from hakimi.dreams.journal import Journal
from hakimi.dreams.prose import valid_prose
from hakimi.dreams.types import (
    DAY,
    Draft,
    DreamSettings,
    Image,
    Kind,
    Preview,
    Stage,
    Weights,
)
from hakimi.store import Store
from tests.test_dreams import NIGHT, seed


def test_strict_weight_envelope_and_psychology() -> None:
    default = DreamSettings()
    weights = default.weights.model_dump()
    empty = dict.fromkeys(weights, 0)
    for bad in (
        {},
        empty,
        {**empty, "serial": 100},
        {**weights, "foreign": 1},
        *({**weights, "daily": n} for n in (-1, 101, 1.5, True, "5")),
    ):
        with pytest.raises(ValidationError):
            Weights.model_validate(bad)

    def odds(
        stage: Stage = "deep",
        energy: int = 70,
        mood: str = "calm",
        recent: tuple[Draft, ...] = (),
    ) -> dict[Kind, float]:
        return adjusted_weights(default, stage, energy, mood, recent, continuation=True)

    assert odds(energy=15)["nightmare"] > odds()["nightmare"]
    assert odds(mood="sad")["nostalgia"] > odds()["nostalgia"]
    assert odds(mood="curious")["wish"] > odds()["wish"]
    assert odds("first")["daily"] > odds("deep")["daily"]
    assert odds("dawn")["serial"] > odds()["serial"]
    assert odds("dawn")["lucid"] > odds()["lucid"]
    nightmare = preview(Preview(kind="nightmare"))
    assert odds(recent=(nightmare,))["nightmare"] == 0
    only_bad = DreamSettings(weights=Weights.model_validate({**empty, "nightmare": 1}))
    assert compose(7, policy=only_bad, recent=[nightmare]) is None
    day = Image(motif="毛线", origin="group")
    echo = Image(motif="茶杯", origin="echo")
    for n in range(25):
        draft = compose(n, [echo, day], stage="first")
        assert draft and draft.images[0] == day


def test_closed_story_matrix_and_distinct_sleep_endings() -> None:
    assert 20 <= len(MOTIFS) <= 32
    for kind in get_args(Kind):
        for stage in get_args(Stage):
            for n, style in enumerate(STORIES):
                draft = preview(Preview(kind=kind, stage=stage, seed=n, style=style))
                assert draft.kind == kind and draft.stage == stage
                assert any(v in draft.body for v in VOICES[kind])
                assert draft.body.endswith(ALL_ENDINGS[draft.ending_index])
                assert all(i.motif in draft.body for i in draft.images)
                assert valid_prose(draft.body)
                assert draft.chapter == (2 if kind == "serial" else 1)
    for phase, endings in (("dawn", FALSE_WAKE), ("nap", CUTS)):
        count = sum(preview(Preview(stage=phase, seed=i)).body.endswith(endings) for i in range(80))
        assert 0 < count < 80


def test_destination_carries_a_two_visit_route_through_all_worlds() -> None:
    for world in WORLDS:
        history: list[Draft] = []
        for n in range(21):
            draft = compose(n, recent=history, world=world)
            assert draft and draft.chapter == n + 1
            assert valid_prose(draft.body)
            if n < 3:
                assert not draft.guest
            else:
                assert draft.guest and draft.guest != world and draft.guest in draft.body
                if n % 2 == 0:
                    assert draft.guest == history[0].guest
            history.insert(0, draft)
        assert {d.guest for d in history if d.guest} == set(WORLDS) - {world}


async def test_only_live_encrypted_book_moves_the_arc(store: Store) -> None:
    journal = Journal(store)
    await journal.initialize()
    world = "雪夜邮局"

    async def next_page(now: float, echoes: bool = True) -> Draft:
        drafts, _ = await journal.history_tx(now, echoes)
        page = compose(77, recent=drafts, world=world, policy=DreamSettings(echoes=echoes))
        assert page
        return page

    entries: list[str] = []
    for i in range(5):
        ts = NIGHT + i * DAY
        draft = await next_page(ts)
        assert draft.chapter == i + 1
        entries.append(await seed(journal, ts, str(i), draft))
    assert (await next_page(ts, False)).chapter == 1
    await journal.delete(entries[-1])
    await journal.delete(entries[-2])
    assert (await next_page(ts)).chapter == 4
    assert (await next_page(NIGHT + 33 * DAY)).chapter == 1
    assert not await store.one("SELECT 1 FROM memory")


def test_recent_story_shapes_repeat_only_when_policy_leaves_no_choice() -> None:
    assert set(STORIES) == set(GLIMPSES) == set(SHADOWS) == set(THEMES)
    recent: list[Draft] = []
    cuts = 0
    for n in range(500):
        draft = compose(n, recent=recent, stage=get_args(Stage)[n % 4])
        assert draft
        assert not recent or draft.kind != recent[0].kind
        assert draft.theme not in {d.theme for d in recent[:2]}
        assert draft.style not in {d.style for d in recent[:10]}
        if draft.kind != "nightmare" and draft.body.endswith(CUTS):
            a, b = (i.motif for i in draft.images)
            assert GLIMPSES[draft.style].format(a=a, b=b) in draft.body
            assert STORIES[draft.style][2].format(a=a, b=b) not in draft.body
            cuts += 1
        recent.insert(0, draft)
        del recent[64:]
    assert cuts > 40
    weight = dict.fromkeys(get_args(Kind), 0)
    only_one = DreamSettings(weights=Weights.model_validate({**weight, "wish": 1}))
    wish = preview(Preview(kind="wish"))
    repeat = compose(42, recent=[wish], policy=only_one)
    assert repeat and repeat.kind == "wish" and repeat.theme != wish.theme
