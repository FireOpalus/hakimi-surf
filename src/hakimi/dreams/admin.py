"""Admin-only journal and read-only StarMap v1 projection."""

from __future__ import annotations

import time
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import Field

from ..admin_common import body, service
from ..security import Rejected
from .composer import MOTIFS, STORIES, WORLDS, preview
from .journal import Journal
from .types import Browse, DreamSettings, Input, Preview
from .verify import verify_images

router = APIRouter(prefix="/admin/api/dreams")


class Save(Input):
    settings: DreamSettings
    revision: int = Field(ge=0)


class Favorite(Input):
    favorite: bool


def _journal(request: Request) -> Journal:
    return service(request).dreams.journal


@contextmanager
def _errors() -> Iterator[None]:
    try:
        yield
    except Rejected as exc:
        status = {"dream_cooldown": 409, "dream_not_found": 404, "dream_revision_conflict": 409}
        if str(exc) in status:
            raise HTTPException(status[str(exc)], str(exc)) from None
        raise HTTPException(503, "dream_journal_unavailable") from None


@router.get("/overview")
async def overview(request: Request) -> dict[str, Any]:
    data = await _journal(request).overview(time.time())
    return {
        **data,
        "defaults": DreamSettings().model_dump(),
        "worlds": list(WORLDS),
        "styles": list(STORIES),
        "motifs": list(MOTIFS),
    }


@router.put("/settings")
async def settings(request: Request) -> dict[str, int]:
    data: Save = await body(request, Save)
    with _errors():
        revision = await _journal(request).save(data.settings, data.revision, time.time())
    return {"revision": revision}


@router.post("/preview")
async def preview_local(request: Request) -> dict[str, object]:
    options: Preview = await body(request, Preview)
    try:
        return preview(options).public_view()
    except ValueError:
        raise HTTPException(400, "unknown_dream_option") from None


@router.post("/entries/query")
async def query(request: Request) -> dict[str, Any]:
    data: Browse = await body(request, Browse)
    if data.since and data.until and data.since > data.until:
        raise HTTPException(400, "invalid_date_range")
    return await _journal(request).browse(data, time.time())


@router.get("/entries/{entry_id}")
async def detail(request: Request, entry_id: str) -> dict[str, Any]:
    with _errors():
        return await _journal(request).detail(entry_id, time.time())


@router.get("/entries/{entry_id}/verify")
async def verify(request: Request, entry_id: str) -> dict[str, list[dict[str, str]]]:
    with _errors():
        return {"items": await verify_images(service(request), entry_id, time.time())}


@router.put("/entries/{entry_id}/favorite")
async def favorite(request: Request, entry_id: str) -> dict[str, bool]:
    data: Favorite = await body(request, Favorite)
    with _errors():
        await _journal(request).favorite(entry_id, data.favorite, time.time())
    return {"ok": True}


@router.post("/entries/{entry_id}/rewarm")
async def rewarm(request: Request, entry_id: str) -> dict[str, bool]:
    with _errors():
        await _journal(request).rewarm(entry_id, time.time())
    return {"ok": True}


@router.delete("/entries/{entry_id}/share")
async def revoke_share(request: Request, entry_id: str) -> dict[str, bool]:
    with _errors():
        await _journal(request).revoke(entry_id, time.time())
    return {"ok": True}


@router.delete("/entries/{entry_id}")
async def delete(request: Request, entry_id: str) -> dict[str, bool]:
    await _journal(request).delete(entry_id)
    return {"ok": True}


@router.get("/galaxy")
async def galaxy(request: Request) -> dict[str, Any]:
    now = time.time()
    rows = await _journal(request).projection(now)
    clusters: Counter[str] = Counter()
    previous: dict[str, str] = {}
    nodes, edges = [], []
    for record in rows:
        world = record.pop("world")
        motif = record["label"]
        if world not in WORLDS or motif not in MOTIFS:
            continue
        clusters[world] += 1
        node_id = record["id"]
        nodes.append(
            {
                **record,
                "kind": "dream",
                "reality": "fiction",
                "tags": ["fiction", motif],
                "cluster": world,
                "cluster_label": world,
            }
        )
        if motif in previous:
            edges.append(
                {
                    "id": f"motif:{node_id}",
                    "kind": "motif",
                    "weight": 1,
                    "source": node_id,
                    "target": previous[motif],
                }
            )
        previous[motif] = node_id
    return {
        "protocol_version": "starmap/v1",
        "source_id": "dreams",
        "tier": "galaxy",
        "generated_at": datetime.fromtimestamp(now, UTC).isoformat().replace("+00:00", "Z"),
        "nodes": nodes,
        "edges": edges,
        "clusters": [
            {"id": name, "label": name, "count": count, "color": "#8a84d8"}
            for name, count in clusters.items()
        ],
        "counts": {"nodes": len(nodes), "edges": len(edges), "by_kind": {"dream": len(nodes)}},
    }
