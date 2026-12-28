"""Re-evaluate the same bounded projections, never recall by raw ID or text."""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING, Literal

from ..security import Rejected
from .materials import Review, diary_images_tx, public_images
from .types import DreamSettings, Image, Origin

if TYPE_CHECKING:
    from ..service import Service

Status = Literal[
    "builtin",
    "candidate",
    "expired",
    "disabled",
    "withdrawn",
    "outside_sample",
    "unavailable",
    "legacy_match",
]
_SWITCHES: dict[Origin, str] = {
    "zone0": "zone0",
    "ledger": "wishes",
    "patrol": "patrol",
    "summary": "summaries",
    "group": "group_activity",
    "echo": "echoes",
}


def _precheck(image: Image, policy: DreamSettings, cutoff: str, now: float) -> Status | None:
    if image.origin == "builtin":
        return "builtin"
    if not policy.enabled or not getattr(policy, _SWITCHES[image.origin]):
        return "disabled"
    if image.valid_until is not None and now >= image.valid_until:
        return "expired"
    if image.origin in {"patrol", "summary", "group"} and image.day and image.day < cutoff:
        return "expired"
    return None


def _match(image: Image, candidates: list[Image], review: Review) -> Status:
    if image.proof in review.withdrawn or f"{image.origin}:{image.day}" in review.withdrawn:
        return "withdrawn"
    if image.origin in {"patrol", "summary"} and image.day in review.unavailable:
        return "unavailable"
    if image.origin in review.unavailable or image.event in review.unavailable:
        return "unavailable"
    for item in candidates:
        if (image.origin, image.day, image.event, image.motif) != (
            item.origin,
            item.day,
            item.event,
            item.motif,
        ):
            continue
        if not image.proof and item.proof:
            return "legacy_match"
        if image.proof == item.proof:
            return "candidate"
    # Disappearing from a bounded sample alone is not evidence of withdrawal.
    return "outside_sample"


async def verify_images(service: Service, entry_id: str, now: float) -> list[dict[str, str]]:
    journal = service.dreams.journal
    async with service.store.lock:
        images = await journal.images_tx(entry_id, now)
        policy, revision = await journal.settings_tx()
    cutoff = (service.diary.local(now).date() - timedelta(days=8)).isoformat()
    preliminary = [_precheck(i, policy, cutoff, now) for i in images]
    needed = {i.origin for i, s in zip(images, preliminary, strict=True) if not s}
    scoped = policy.model_copy(update={key: k in needed for k, key in _SWITCHES.items()})
    review = Review(images)
    candidates = await public_images(service, scoped, now, review=review)
    async with service.store.lock:
        # Remote reads never hold the store lock. Deletion and policy changes win.
        if (await journal.settings_tx())[1] != revision:
            raise Rejected("dream_revision_conflict")
        if await journal.images_tx(entry_id, now) != images:
            raise Rejected("dream_not_found")
        if needed & {"patrol", "summary", "group"}:
            candidates.extend(await diary_images_tx(service.diary, scoped, now, review=review))
        if scoped.echoes:
            candidates.extend(await journal.echoes_tx(now))
    return [
        {"motif": i.motif, "origin": i.origin, "status": s or _match(i, candidates, review)}
        for i, s in zip(images, preliminary, strict=True)
    ]
