"""Exercise private chat batching through the real decision and generation clients."""

import asyncio
import json
import time

import httpx
import pytest

from hakimi.gemini import GeminiGateway
from hakimi.life_engine import LifeEngine
from tests.test_sdk_contract import decision_response, interaction_response, wire_input_text
from tests.test_sdk_contract import sdk_pair as sdk_pair
from tests.test_service import service as service
from tests.test_service import videos as videos
from tests.test_telegram_inbound_ack import _connection, _update, _wait_until
from tests.test_telegram_inbound_ack import telegram_owner as telegram_owner

pytestmark = pytest.mark.parametrize("phase", ["debounce", "generating", "fits", "catalog"])


@pytest.fixture(autouse=True)
def query_catalog(phase, monkeypatch):
    # The same two medium texts fit unless the service has extra read-only questions.
    if phase in {"catalog", "fits"}:
        queries = (
            {f"local.read{i}": "查询这个站点的天气和温度" * 6 for i in range(5)}
            if phase == "catalog"
            else {}
        )
        monkeypatch.setattr(LifeEngine, "query_options", lambda self, *, message: queries)


async def exercise_batch(svc, send, sdk_pair, monkeypatch, phase):
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    if phase != "generating":
        svc.s.group_debounce_seconds = 1
        svc.s.group_debounce_max_seconds = 3
    decisions, generations = [], []

    def handler(request):
        text = wire_input_text(json.loads(request.content))
        if request.url.path.endswith("decisions"):
            if text.startswith("<readonly_recent_group_context>"):
                decisions.append(text)
            return httpx.Response(200, json=decision_response())
        generations.append(text)
        return httpx.Response(200, json=interaction_response())

    gate = GeminiGateway(svc.s, svc.store, *sdk_pair(handler))
    svc.ai.screen = gate.screen
    entered, resume = asyncio.Event(), asyncio.Event()

    async def generate(*args, **kwargs):
        if phase == "generating" and not entered.is_set():
            entered.set()
            await resume.wait()
        return await gate.generate(*args, **kwargs)

    svc.ai.generate = generate
    body = "参考材料" * (500 if phase in {"fits", "catalog"} else 600)
    first, second = "帮我总结一下" + body, "还有第二部分" + body
    await send(1, first)
    if phase != "generating":
        await send(2, second)
        now += 4
    job = await svc.store.claim()
    if phase == "generating":
        async with asyncio.timeout(4), asyncio.TaskGroup() as tasks:
            tasks.create_task(svc.process(job))
            await entered.wait()
            await send(2, second)
            resume.set()
    else:
        await svc.process(job)
    assert await svc.deliver_once()
    if phase != "fits":
        job = await svc.store.claim()
        assert job["payload"]["text"] == second
        await svc.process(job)
        assert await svc.deliver_once()
    assert not await svc.store.one("SELECT 1 FROM jobs WHERE status<>'done'")
    for requests in (decisions, generations):
        assert len(requests) == (1 if phase == "fits" else 2)
        assert first in requests[0] and second in requests[-1]


async def test_qq_private_batch(service, message, sdk_pair, monkeypatch, phase):
    async def send(mid, text):
        incoming = message.model_copy(
            update={
                "event_id": str(mid),
                "user_id": "30000",
                "conversation_id": "30000",
                "text": text,
                "created_at": time.time(),
            }
        )
        assert await service.accept(incoming) == "accepted"

    await exercise_batch(service, send, sdk_pair, monkeypatch, phase)
    assert len(service.sender.sent) == (1 if phase == "fits" else 2)


async def test_telegram_private_batch(telegram_owner, sdk_pair, monkeypatch, phase):
    plugin, svc = telegram_owner

    async def send(mid, text):
        update = _update(mid)
        update["message"]["text"] = text
        assert await plugin._process_poll_batch([update]) == (mid + 1, False)

    async with _connection(plugin, svc):
        await _wait_until(plugin._can_poll)
        await exercise_batch(svc, send, sdk_pair, monkeypatch, phase)
        assert len(plugin.api.sent_messages) == (1 if phase == "fits" else 2)
