"""Public projection contracts, including legacy withdrawals and independent switches."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import SecretStr

from hakimi.config import Settings
from hakimi.dreams.composer import MOTIFS, compose
from hakimi.dreams.journal import Journal, local_day
from hakimi.dreams.materials import diary_images_tx, motifs, public_images
from hakimi.dreams.types import DAY, DreamSettings
from hakimi.event_ledger import EventLedger
from hakimi.memory_client import MemoryServiceClient
from hakimi.memory_hub import MemoryHub
from hakimi.roaming_logger import PatrolDiary
from hakimi.store import Store
from tests.test_dreams import NIGHT, seed


@pytest.mark.parametrize(
    "text",
    [
        "service category scatter concatenate notification",
        "星期三去上海",
        "上海市星期开会",
        "icebox CATalog nice education",
        "cat_1 ice2 _star",
        "背包里的雪花",
        '重要动态 {"item":"ice"}',
    ],
)
def test_no_accidental_tokens_in_services_places_and_dates(text: str) -> None:
    assert not motifs(text)


def test_complete_word_and_deliberate_chinese_phrases() -> None:
    assert motifs("一只Cat在ICE上。") == ("雪花", "毛线")
    assert motifs("星期三的上海，海边的星星") == ("星星", "贝壳")
    for name in MOTIFS:
        assert name in motifs(name)


async def test_zone0_only_real_world_client_summary_projection(settings: Settings) -> None:
    requests: list[httpx.Request] = []
    token = "fake-world-credential"
    config = settings.model_copy(
        update={
            "memory_service_url": "http://world.test",
            "memory_world_token": SecretStr(token),
        }
    )

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "summary": "两周前的冰块，临时测试串",
                        "text": "星星",
                        "id": "do-not-copy",
                        "created_at": NIGHT - 15 * DAY,
                    },
                    {"text": "小猫"},
                    {"summary": "麦穗", "visibility": "owner_private"},
                    {"summary": "海浪", "tainted_by_owner": True},
                ]
            },
        )

    client = MemoryServiceClient(config, transport=httpx.MockTransport(respond))
    hub = MemoryHub(config, None, memory_client=client)
    try:
        service = SimpleNamespace(memory_hub=hub)
        images = await public_images(service, DreamSettings(wishes=False), NIGHT)
        assert [(i.motif, i.origin) for i in images] == [("雪花", "zone0")]
        assert "临时测试串" not in compose("public", images).model_dump_json()
        assert len(requests) == 1
        req = requests[0]
        assert req.url.path == "/v1/world/experiences/recall"
        assert req.headers["authorization"] == "Bearer " + token
        assert json.loads(req.content) == {"query": "", "limit": 16, "now": NIGHT}
        assert not await public_images(service, DreamSettings(zone0=False, wishes=False), NIGHT)
        assert len(requests) == 1
    finally:
        await client.close()


async def test_real_ledger_producers_only_public_pending_no_consume(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ledger = EventLedger(store.s, store)
    producers = [
        ("automation_bridge", "mc_strategy_plan", "MC战略计划 把灯塔建好", "小灯"),
        ("automation_bridge", "automation_morning_seed", "晨间生活愿望 喝茶", "茶杯"),
        ("minecraft", "mc_build_plan", "MC待建灵感 风铃", "风铃"),
        ("planner", "self_memo", "明天听音乐", "唱片"),
    ]
    for source, kind, summary, _ in producers:
        await ledger.post(
            source,
            kind,
            summary,
            payload={"inventory": "毛线", "target_pos": "雪花"},
            now=NIGHT,
            wake_planner=False,
        )
    await ledger.post("minecraft", "mc_strategy_plan", "雨伞", now=NIGHT)
    await ledger.post("planner", "self_memo", "星星", now=NIGHT - 5 * DAY, ttl_seconds=100)
    private = await ledger.post(
        "planner", "self_memo", "贝壳", visibility="owner_private", now=NIGHT
    )
    done = await ledger.post("planner", "self_memo", "羽毛", now=NIGHT)
    await store.db.execute("UPDATE event_ledger SET status='consumed' WHERE id=?", (done.id,))
    before = [tuple(row) for row in await store.all("SELECT * FROM event_ledger")]
    original = store.vault.open
    opened: list[str] = []

    def observe(context: str, blob: bytes) -> object:
        opened.append(context)
        return original(context, blob)

    monkeypatch.setattr(store.vault, "open", observe)
    broken = AsyncMock(side_effect=TimeoutError)
    svc = SimpleNamespace(
        event_ledger=ledger, memory_hub=SimpleNamespace(public_experience_summaries=broken)
    )
    for zone0 in (True, False):
        images = await public_images(svc, DreamSettings(zone0=zone0), NIGHT + 1)
        assert {(i.event, i.motif) for i in images} == {(p[1], p[3]) for p in producers}
        assert all(i.origin == "ledger" for i in images)
    assert broken.await_count == 1
    assert all(private.id not in key and done.id not in key for key in opened)
    assert len(opened) == 2 * len(producers)
    assert before == [tuple(row) for row in await store.all("SELECT * FROM event_ledger")]


async def _summary(diary: PatrolDiary, now: float, summary: str, *, public: bool = True) -> str:
    store = diary.store
    day = diary.local(now).date().isoformat()
    key = store.vault.digest("daily-summary", store.s.namespace, day)
    await store.db.execute(
        "INSERT INTO roaming_summaries VALUES (?,?,?,'done',?)",
        (day, "source", store.vault.seal(key, summary), now),
    )
    if public:
        await store.db.execute("INSERT INTO roaming_public_summaries VALUES (?)", (day,))
    return key


async def test_withheld_ids_chat_rows_nonpublic_summaries_and_day_cutoff(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    diary = PatrolDiary(store.s, store)
    await diary.initialize()
    await store.db.execute("CREATE TABLE life_plan_runs(id TEXT,day TEXT,plan_mood TEXT)")
    await store.db.execute(
        "INSERT INTO life_plan_runs VALUES('a',?,'legacy free text')", (local_day(NIGHT),)
    )
    await diary.world_event("life-block:a", "idle", "life_block", "毛线", now=NIGHT)
    hidden = store.vault.digest("diary-event", "life-block:a", "world_event")
    assert hidden in await diary.withheld_milestone_keys_tx(local_day(NIGHT))
    await diary.patrol("clean", "雨伞", now=NIGHT)
    await diary.patrol("edge", "花园", now=NIGHT - 8 * DAY)
    await diary.patrol("expired", "松果", now=NIGHT - 9 * DAY)
    await diary._record("secret", "private_chat", "雪花", event_kind="chat_private", now=NIGHT)
    await diary._record("group", "group_chat", "贝壳", event_kind="chat_group", now=NIGHT)
    withdrawn = await _summary(diary, NIGHT, "星星")
    await _summary(diary, NIGHT - DAY, "风铃")
    private = await _summary(diary, NIGHT - 2 * DAY, "茶杯", public=False)
    original = store.vault.open
    opened: list[str] = []

    def observe(context: str, blob: bytes) -> object:
        opened.append(context)
        return original(context, blob)

    monkeypatch.setattr(store.vault, "open", observe)
    async with store.lock:
        images = await diary_images_tx(diary, DreamSettings(), NIGHT)
        assert {i.motif for i in images} == {"雨伞", "花瓣", "铃铛", "风铃"}
        assert len(opened) == 3 and not {hidden, withdrawn, private}.intersection(opened)
        images = await diary_images_tx(diary, DreamSettings(patrol=False), NIGHT)
        assert {i.motif for i in images} == {"铃铛", "风铃"}
        images = await diary_images_tx(
            diary, DreamSettings(summaries=False, group_activity=False), NIGHT
        )
        assert {i.motif for i in images} == {"雨伞", "花瓣"}
        monkeypatch.setattr(
            diary, "withheld_milestone_keys_tx", AsyncMock(side_effect=RuntimeError)
        )
        images = await diary_images_tx(diary, DreamSettings(), NIGHT)
        assert [i.origin for i in images] == ["group"]


async def test_cross_week_echo_only_catalog_and_never_deleted(store: Store) -> None:
    journal = Journal(store)
    await journal.initialize()
    entry = await seed(journal, NIGHT - 14 * DAY)
    _, echo = await journal.history_tx(NIGHT, True)
    assert len(echo) == 2
    assert all(i.origin == "echo" and i.motif in MOTIFS for i in echo)
    assert not (await journal.history_tx(NIGHT, False))[1]
    await journal.delete(entry)
    assert not (await journal.history_tx(NIGHT, True))[1]
