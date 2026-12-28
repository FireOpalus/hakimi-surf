"""One spontaneous decision on creation. Polling has no write path."""

from __future__ import annotations

import random

from .composer import CARD_ENDINGS, MOTIFS, STORIES, WORLDS
from .types import DAY, Draft, DreamCard, DreamSettings

MIN_CLARITY = 0.55
LETTER_TTL = 7 * DAY


def project_card(draft: Draft, age: float, clarity: float) -> DreamCard | None:
    if (
        draft.kind == "nightmare"
        or draft.world not in WORLDS
        or draft.style not in STORIES
        or any(i.motif not in MOTIFS for i in draft.images)
        or not 0 <= draft.ending_index < len(CARD_ENDINGS)
        or not 0 <= age < LETTER_TTL
        or clarity < MIN_CLARITY
    ):
        return None
    return DreamCard(
        kind=draft.kind,
        world=draft.world,
        motifs=(draft.images[0].motif, draft.images[1].motif),
        fragment_index=tuple(STORIES).index(draft.style),
        ending_index=draft.ending_index,
        age_days=int(age // DAY),
    )


def wants_to_share(policy: DreamSettings, key: str, draft: Draft) -> bool:
    return (
        policy.shares
        and project_card(draft, 0, 1) is not None
        and random.Random("letter:" + key).random() < policy.share_probability
    )
