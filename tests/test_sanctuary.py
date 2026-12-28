"""Device-only HTTP surface over the real service, journal and temporary SQLite."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import SecretStr

from hakimi.companion_protocol import Interaction, Keepsake, Letters, Status, protocol_schema
from hakimi.config import Settings
from hakimi.dreams.types import DAY, DreamSettings
from hakimi.sanctuary import PREFIX
from hakimi.security import redact_secrets
from hakimi.service import Service
from tests.test_admin import TOKEN
from tests.test_dreams import dream_app, seed
from tests.test_dreams_sharing import GOOD, OPEN

DEVICE = "hs1_" + "Qx7lDuV9" * 5
DIGEST = SecretStr(hashlib.sha256(DEVICE.encode()).hexdigest())
AUTH = {"Authorization": "Bearer " + DEVICE}
ADMIN = {"Authorization": "Bearer " + TOKEN}
PATHS = ("/status", "/dreams", "/keepsake", "/interaction")
type Pair = tuple[Service, httpx.AsyncClient]


@asynccontextmanager
async def device_api(settings: Settings, *, paired: bool = True) -> AsyncIterator[Pair]:
    config = settings.model_copy(update={"sanctuary_device_sha256": DIGEST}) if paired else settings
    async with dream_app(config) as app:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:12141"
        ) as client:
            yield app.state.service, client


@pytest.fixture
async def pair(settings: Settings) -> AsyncIterator[Pair]:
    async with device_api(settings) as api:
        yield api


def test_published_protocol_matches_closed_models() -> None:
    actual = json.loads((Path(__file__).parents[1] / "docs/companion-v1.schema.json").read_text())
    assert actual == protocol_schema()
    assert {r.split()[-1] for r in actual["x-responses"]} == {PREFIX + p for p in PATHS}
    for model in actual["$defs"].values():
        assert model["additionalProperties"] is False
        assert set(model["required"]) == set(model["properties"])
    assert "nightmare" not in actual["$defs"]["DreamCard"]["properties"]["kind"]["enum"]
    assert DEVICE not in redact_secrets("意外粘贴了" + DEVICE)
    assert DEVICE not in str(DIGEST)


async def test_unpaired_malformed_and_reused_secret_fail_closed(settings: Settings) -> None:
    async with device_api(settings, paired=False) as (svc, client):
        for path in PATHS:
            r = await client.request(
                "POST" if path == "/interaction" else "GET", PREFIX + path, headers=AUTH
            )
            assert r.status_code == 404 and r.headers["cache-control"] == "no-store"
        svc.s.sanctuary_device_sha256 = SecretStr("not-a-digest")
        assert (await client.get(PREFIX + "/status", headers=AUTH)).status_code == 503
        svc.s.sanctuary_device_sha256 = DIGEST
        svc.s.companion_ws_token = SecretStr(DEVICE)
        assert (await client.get(PREFIX + "/status", headers=AUTH)).status_code == 503
        svc.s.companion_ws_token = SecretStr("")
        svc.s.admin_token = SecretStr(DEVICE)
        assert (await client.get(PREFIX + "/status", headers=AUTH)).status_code == 503


async def test_authentication_isolated_no_browser_no_cache(pair: Pair) -> None:
    svc, client = pair
    digest = DIGEST.get_secret_value()
    scrubbed = redact_secrets(f"paired {digest} with {DEVICE}", svc.s)
    assert digest not in scrubbed and DEVICE not in scrubbed
    for path in PATHS:
        for headers in (
            {},
            ADMIN,
            {"Authorization": "Bearer " + DEVICE + "x"},
            {"Authorization": DEVICE},
            {"Authorization": "Bearer hs1_abc"},
        ):
            r = await client.request(
                "POST" if path == "/interaction" else "GET", PREFIX + path, headers=headers
            )
            assert r.status_code == 401 and r.headers["cache-control"] == "no-store"
            assert DEVICE not in r.text
    assert not (await client.get("/admin/api/dreams/overview", headers=AUTH)).is_success
    url = PREFIX + "/status"
    for extra in ({"Origin": "http://localhost"}, {"Cookie": "session=foo"}):
        assert (await client.get(url, headers=AUTH | extra)).status_code == 400
    assert (await client.get(url + "?a=b", headers=AUTH)).status_code == 400
    assert (await client.get(url, headers=list(AUTH.items()) * 2)).status_code == 401
    r = await client.post(url, headers=AUTH)
    assert r.status_code == 405 and r.headers["cache-control"] == "no-store"
    assert not svc.ai.calls


async def test_device_limit_covers_all_routes_and_uses_monotonic_time(
    pair: Pair, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, client = pair
    clock = 100.0
    monkeypatch.setattr("hakimi.sanctuary.time", SimpleNamespace(monotonic=lambda: clock))
    url = PREFIX + "/dreams"
    assert (await client.get(url, headers=ADMIN)).status_code == 401
    for _ in range(120):
        assert (await client.get(url, headers=AUTH)).status_code == 404
    for path in PATHS:
        response = await client.request(
            "POST" if path == "/interaction" else "GET", PREFIX + path, headers=AUTH
        )
        assert response.status_code == 429
        assert response.headers["cache-control"] == "no-store"
    assert not await svc.store.one("SELECT 1 FROM sanctuary_receipts")
    clock += 60
    assert (await client.get(PREFIX + "/status", headers=AUTH)).status_code == 200


async def test_reads_are_scoped_read_only_and_sanitized(
    pair: Pair, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    svc, client = pair
    trace: list[str] = []
    await svc.store.db.set_trace_callback(trace.append)
    try:
        for path, model in (("/status", Status), ("/keepsake", Keepsake)):
            r = await client.get(PREFIX + path, headers=AUTH)
            assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
            assert model.model_validate_json(r.content).protocol == "companion/v1"
            assert "dreams" not in r.text
        assert (await client.get(PREFIX + "/dreams", headers=AUTH)).status_code == 404
    finally:
        await svc.store.db.set_trace_callback(None)
    assert trace and all(sql.lstrip().upper().startswith("SELECT") for sql in trace)
    assert not svc.ai.calls
    monkeypatch.setattr(svc.sanctuary, "status", AsyncMock(side_effect=RuntimeError(DEVICE)))
    r = await client.get(PREFIX + "/status", headers=AUTH)
    assert r.status_code == 503 and r.headers["cache-control"] == "no-store"
    assert DEVICE not in r.text + caplog.text


async def test_cards_enabled_through_admin_revoked_deleted_and_disabled(pair: Pair) -> None:
    svc, client = pair
    journal = svc.dreams.journal
    admin = "/admin/api/dreams"

    async def save(policy: DreamSettings, revision: int) -> None:
        response = await client.put(
            admin + "/settings",
            headers=ADMIN,
            json={"settings": policy.model_dump(), "revision": revision},
        )
        assert response.status_code == 200

    async def cards() -> Letters:
        response = await client.get(PREFIX + "/dreams", headers=AUTH)
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        assert GOOD.body not in response.text and GOOD.title not in response.text
        return Letters.model_validate_json(response.content)

    async def advertised() -> bool:
        r = await client.get(PREFIX + "/status", headers=AUTH)
        return "dreams" in r.json()["capabilities"]

    assert not await advertised()
    await save(OPEN, 0)
    assert await advertised() and not (await cards()).cards
    now = time.time()
    entries = [
        await seed(journal, now - i * 37 * 3600, str(i), GOOD, OPEN) for i in range(3, -1, -1)
    ]
    before = svc.store.db.total_changes
    letters = (await cards()).cards
    assert len(letters) == 3 and all(card.reality == "fiction" for card in letters)
    assert all(ident not in str(letters) for ident in entries)
    assert svc.store.db.total_changes == before
    path = admin + "/entries/"
    assert (await client.delete(path + entries[-1] + "/share", headers=AUTH)).status_code == 401
    assert (await client.delete(path + entries[-1] + "/share", headers=ADMIN)).is_success
    assert len((await cards()).cards) == 2
    assert (await client.delete(path + entries[-2], headers=ADMIN)).is_success
    assert len((await cards()).cards) == 1
    await seed(journal, now, "retry", GOOD, OPEN)
    assert len((await cards()).cards) == 1
    await save(OPEN.model_copy(update={"enabled": False}), 1)
    assert not await advertised()
    assert (await client.get(PREFIX + "/dreams", headers=AUTH)).status_code == 404
    await save(OPEN, 2)
    assert not (await cards()).cards


async def test_post_is_bounded_strict_json_without_echo(pair: Pair) -> None:
    svc, client = pair
    url = PREFIX + "/interaction"
    good = {"id": str(uuid.uuid4()), "kind": "pet"}
    for bad in (
        {"kind": "pet"},
        {**good, "id": 1},
        {**good, "kind": "send"},
        {**good, "id": str(uuid.uuid1())},
        {**good, "action": "send"},
        {"id": good["id"], "kind": "pet", "text": "private-sentinel"},
        [good],
    ):
        r = await client.post(url, headers=AUTH, json=bad)
        assert r.status_code == 400 and "private-sentinel" not in r.text
        assert r.headers["cache-control"] == "no-store"
    assert (await client.post(url, headers=AUTH, content=b"{}")).status_code == 415
    headers = AUTH | {"Content-Type": "application/json"}
    for body in (b"{", b"\xff", b'{"kind":"pet","kind":"pet","id":"' + good["id"].encode() + b'"}'):
        assert (await client.post(url, headers=headers, content=body)).status_code == 400

    async def huge() -> AsyncIterator[bytes]:
        yield b" " * 504
        yield b" " * 10

    assert (await client.post(url, headers=headers, content=huge())).status_code == 413
    assert not await svc.store.one("SELECT 1 FROM sanctuary_receipts")


async def test_retry_concurrent_restart_and_conflict_never_dispatch(settings: Settings) -> None:
    url = PREFIX + "/interaction"
    event = {"kind": "focus_complete", "id": str(uuid.uuid4())}
    async with device_api(settings) as (svc, client):
        trace: list[str] = []
        await svc.store.db.set_trace_callback(trace.append)
        responses = await asyncio.gather(
            *(client.post(url, headers=AUTH, json=event) for _ in range(12))
        )
        await svc.store.db.set_trace_callback(None)
        assert all(r.status_code == 200 and r.json()["accepted"] for r in responses)
        assert sum(r.json()["duplicate"] for r in responses) == 11
        assert not svc.ai.calls and event["id"] not in str(trace)
        writes = [q for q in trace if q.startswith(("INSERT", "UPDATE", "DELETE", "REPLACE"))]
        assert writes and all("sanctuary_receipts" in q for q in writes)
    async with device_api(settings) as (svc, client):
        retry = await client.post(url, headers=AUTH, json=event)
        assert retry.status_code == 200 and retry.json()["duplicate"]
        conflict = await client.post(url, headers=AUTH, json={**event, "kind": "pet"})
        assert conflict.status_code == 409
        rows = await svc.store.all("SELECT * FROM sanctuary_receipts")
        assert len(rows) == 1 and event["id"] not in str(dict(rows[0]))


async def test_burst_daily_limit_retention_and_rollback(pair: Pair) -> None:
    svc, client = pair
    now = time.time()
    svc.world_state.clock = lambda: now

    def event() -> Interaction:
        return Interaction(kind="pet", id=str(uuid.uuid4()))

    async def post(data: Interaction) -> httpx.Response:
        return await client.post(PREFIX + "/interaction", headers=AUTH, json=data.model_dump())

    first = event()
    for item in (first, *(event() for _ in range(11))):
        assert (await post(item)).status_code == 200
    now -= 10
    assert (await post(event())).status_code == 429
    assert (await post(first)).json()["duplicate"]
    now += 80
    for i in range(244):
        await svc.sanctuary.receive(event())
        if i % 12 == 11:
            now += 61
    now += 61
    assert (await post(event())).status_code == 429
    now += DAY
    assert (await post(first)).json()["duplicate"]
    assert (await post(event())).status_code == 200
    now += 7 * DAY
    assert not (await post(first)).json()["duplicate"]
    assert len(await svc.store.all("SELECT * FROM sanctuary_receipts")) == 1
