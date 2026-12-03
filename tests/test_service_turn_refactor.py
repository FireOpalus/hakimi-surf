"""Targeted unit tests for P0-6 (`TurnContext` 5-phase refactor) and P0-1 ①."""

from __future__ import annotations

import copy
import inspect
import json
import time
from types import SimpleNamespace

import pytest

from hakimi.generation_policy import Scenario
from hakimi.models import Message, Video
from hakimi.outbound_actions import Anchor, ChatActions, Sticker
from hakimi.rest_policy import RestHoursConfig
from hakimi.routing import RouteDecision
from hakimi.security import Rejected
from hakimi.service import Service
from hakimi.service_turn import (
    TurnContext,
    _callable_supports_kwarg,
    _ServiceTurnMixin,
    _supports_kwarg_cached,
)
from hakimi.web_search import WebSearchConfig
from tests.fakes import FakeBili, FakeGateway, FakeSender, call_guard, recorded_kwargs


def _action_json(
    *,
    bubbles: list[str] | None = None,
    abstain: bool = False,
    search_query: str | None = None,
    bili_lookup: dict[str, object] | None = None,
    emoji_like: str | None = None,
    affection_delta: int = 0,
    audio_gist: str | None = None,
) -> str:
    return json.dumps(
        {
            "abstain": abstain,
            "bubbles": bubbles if bubbles is not None else ["好的喵~"],
            "anchor": {"reply_id": None, "mentions": []},
            "sticker": {"label": None, "timing": "after_text"},
            "image_digest": None,
            "emoji_like": emoji_like,
            "poke_qq": None,
            "save_meme_label": None,
            "set_longnick": None,
            "affection_delta": affection_delta,
            "affection_deltas": None,
            "audio_gist": audio_gist,
            "search_query": search_query,
            "bili_lookup": bili_lookup,
        },
        ensure_ascii=False,
    )


def _make_job(store, msg: Message, job_id: str = "job-refactor-1") -> dict:
    return {
        "id": job_id,
        "kind": "message",
        "scope": store.session_scope(msg),
        "subject": store.subject(msg),
        "expires": time.time() + 600,
        "payload": msg.model_dump(),
    }


async def test_handle_message_executes_five_phases_with_turn_context(settings, store, message):
    await store.runtime.set_rest_hours(RestHoursConfig(enabled=False))
    gw = FakeGateway()
    svc = Service(settings, store, gw, FakeBili(), FakeSender())
    try:
        phase_log: list[tuple[str, bool]] = []

        orig_p1 = svc._phase_admit_and_screen
        orig_p2 = svc._phase_load_media_and_files
        orig_p3 = svc._phase_gather_context
        orig_p4 = svc._phase_generate_turn
        orig_p5 = svc._phase_finalize_turn

        async def spy_p1(job, turn):
            ctx = await orig_p1(job, turn)
            phase_log.append(("p1", isinstance(ctx, TurnContext)))
            return ctx

        async def spy_p2(ctx):
            phase_log.append(("p2", isinstance(ctx, TurnContext)))
            return await orig_p2(ctx)

        async def spy_p3(ctx):
            phase_log.append(("p3", isinstance(ctx, TurnContext)))
            return await orig_p3(ctx)

        async def spy_p4(ctx):
            phase_log.append(("p4", isinstance(ctx, TurnContext)))
            return await orig_p4(ctx)

        async def spy_p5(ctx, outcome):
            phase_log.append(("p5", isinstance(ctx, TurnContext)))
            return await orig_p5(ctx, outcome)

        svc._phase_admit_and_screen = spy_p1  # type: ignore[method-assign]
        svc._phase_load_media_and_files = spy_p2  # type: ignore[method-assign]
        svc._phase_gather_context = spy_p3  # type: ignore[method-assign]
        svc._phase_generate_turn = spy_p4  # type: ignore[method-assign]
        svc._phase_finalize_turn = spy_p5  # type: ignore[method-assign]

        await svc.handle_message(_make_job(store, message))
        assert phase_log == [
            ("p1", True),
            ("p2", True),
            ("p3", True),
            ("p4", True),
            ("p5", True),
        ]
        reply = await store.claim_reply()
        assert reply is not None
        assert reply["text"] == "这是基于已有信息的简短回复。"
    finally:
        await svc.stop()


async def test_chat_turn_skips_dead_pending_resonance_shares_query(settings, store, message):
    await store.runtime.set_rest_hours(RestHoursConfig(enabled=False))
    gw = FakeGateway()
    svc = Service(settings, store, gw, FakeBili(), FakeSender())
    try:
        engage_calls: list[str] = []
        pending_calls = 0

        class _SpyResonance:
            ready = True

            async def check_inbound_engagement(self, scope: str, *, now: float | None = None):
                engage_calls.append(scope)

            async def pending_for_context(
                self, scope: str, *, limit: int = 2, now: float | None = None
            ):
                nonlocal pending_calls
                pending_calls += 1
                return [{"id": "should-never-be-queried", "experience": {"ref": "BV1DEAD0001"}}]

        svc.share_resonance = _SpyResonance()  # type: ignore[assignment]

        # Owner DM turn
        await svc.handle_message(_make_job(store, message, "job-res-dm"))
        # Group turn
        gid = next(iter(settings.onebot_allowed_groups))
        grp = message.model_copy(
            update={
                "event_id": "evt-res-grp",
                "kind": "group",
                "conversation_id": gid,
                "addressed": True,
            }
        )
        await svc.handle_message(_make_job(store, grp, "job-res-grp"))

        assert pending_calls == 0
        assert engage_calls == [f"owner:{settings.owner_qq_id}", f"onebot:{gid}"]
        gen_payloads = [c[1] for c in gw.calls if c[0] == "generate"]
        assert len(gen_payloads) == 2
        for payload in gen_payloads:
            assert "pending_resonance_shares" not in payload
    finally:
        await svc.stop()


async def test_admission_blocks_before_any_model_call_and_enforces_group_public_persona(
    settings, store, message
):
    await store.runtime.set_rest_hours(RestHoursConfig(enabled=False))
    gw = FakeGateway()
    svc = Service(settings, store, gw, FakeBili(), FakeSender())
    try:
        later_phase_hits = 0
        orig_p2 = svc._phase_load_media_and_files

        async def spy_p2(ctx):
            nonlocal later_phase_hits
            later_phase_hits += 1
            return await orig_p2(ctx)

        svc._phase_load_media_and_files = spy_p2  # type: ignore[method-assign]

        # 1) Unauthorized stranger DM -> short-circuits before any model call or Phase 2
        stranger = message.model_copy(
            update={
                "event_id": "evt-stranger",
                "user_id": "999999",
                "conversation_id": "999999",
                "text": "你好",
            }
        )
        await svc.handle_message(_make_job(store, stranger, "job-unauth"))
        assert gw.calls == []
        assert later_phase_hits == 0

        # 2) Non-owner /deep in allowed group -> rejected before any model call
        gid = next(iter(settings.onebot_allowed_groups))
        grp_deep = message.model_copy(
            update={
                "event_id": "evt-grp-deep",
                "kind": "group",
                "conversation_id": gid,
                "text": "/deep 解释一下",
                "addressed": True,
            }
        )
        with pytest.raises(Rejected, match="owner_private_only"):
            await svc.handle_message(_make_job(store, grp_deep, "job-grp-deep"))
        assert gw.calls == []
        assert later_phase_hits == 0

        # 3) Owner speaking in group ALWAYS uses public persona (FAST_CHAT), NOT OWNER_PRIVATE
        captured_ctx: list[TurnContext] = []
        orig_p3 = svc._phase_gather_context

        async def spy_p3(ctx):
            await orig_p3(ctx)
            captured_ctx.append(ctx)

        svc._phase_gather_context = spy_p3  # type: ignore[method-assign]
        owner_grp = message.model_copy(
            update={
                "event_id": "evt-owner-grp",
                "kind": "group",
                "conversation_id": gid,
                "text": "群里打个招呼",
                "addressed": True,
            }
        )
        await svc.handle_message(_make_job(store, owner_grp, "job-owner-grp"))
        assert captured_ctx[-1].public is True
        gen_call_grp = [c for c in gw.calls if c[0] == "generate"][-1]
        assert gen_call_grp[3]["scenario"] == Scenario.FAST_CHAT

        # 4) Owner DM uses private persona (OWNER_PRIVATE)
        owner_dm = message.model_copy(update={"event_id": "evt-owner-dm", "text": "私聊说两句"})
        await svc.handle_message(_make_job(store, owner_dm, "job-owner-dm"))
        assert captured_ctx[-1].public is False
        gen_call_dm = [c for c in gw.calls if c[0] == "generate"][-1]
        assert gen_call_dm[3]["scenario"] == Scenario.OWNER_PRIVATE
    finally:
        await svc.stop()


async def test_bvid_branch_resolves_short_url_and_bypasses_chat_generation(
    settings, store, message
):
    await store.runtime.set_rest_hours(RestHoursConfig(enabled=False))
    video = Video(
        bvid="BV1xx411c7mD",
        mid="12345",
        title="公开科普视频",
        description="物理小实验",
        author="UP",
        published_at=1000,
    )
    gw = FakeGateway()
    bili = FakeBili([video])

    async def resolve_short(url: str) -> str:
        assert url == "https://b23.tv/abc123"
        return video.bvid

    bili.resolve_short = resolve_short  # type: ignore[attr-defined]
    svc = Service(settings, store, gw, bili, FakeSender())
    svc.bili_watcher.public_material = svc.bili.material  # type: ignore[method-assign]
    try:
        chat_gen_called = False

        async def forbid_chat_gen(_ctx):
            nonlocal chat_gen_called
            chat_gen_called = True
            raise AssertionError("bvid turn must not enter _run_chat_generation")

        svc._run_chat_generation = forbid_chat_gen  # type: ignore[method-assign]

        msg = message.model_copy(
            update={
                "event_id": "evt-b23-short",
                "text": "帮我看看这个视频 https://b23.tv/abc123",
                "short_urls": ["https://b23.tv/abc123"],
            }
        )
        await svc.handle_message(_make_job(store, msg, "job-b23"))
        assert not chat_gen_called
        assert bili.calls == [video.bvid]
        assert [c[0] for c in gw.calls] == ["screen", "screen", "generate"]
        assert gw.calls[2][3]["summary"] is True
        reply = await store.claim_reply()
        assert reply is not None
        assert reply["text"] == "这是基于已有信息的简短回复。"
    finally:
        await svc.stop()


async def test_model_web_search_rewrite_loop_and_cached_search_kwarg_fallback(
    settings, store, message
):
    await store.runtime.set_rest_hours(RestHoursConfig(enabled=False))
    await store.runtime.web_search.save(WebSearchConfig(enabled=True, daily_limit=5))

    class _RewriteGateway(FakeGateway):
        def __init__(self):
            super().__init__()
            self.intent = RouteDecision("chat", tier=1)
            self.search_calls: list[tuple[str, bool]] = []
            self.gen_count = 0

        async def generate(self, payload, subject, **kwargs):
            await call_guard(kwargs)
            self.calls.append(
                ("generate", copy.deepcopy(payload), subject, recorded_kwargs(kwargs))
            )
            self.gen_count += 1
            if self.gen_count == 1:
                assert payload.get("web_search_available") is True
                return _action_json(bubbles=[""], search_query="Python 3.13 新特性")
            assert payload.get("web_search_status") == "grounded"
            assert "Python 3.13" in payload.get("web_search_findings", "")
            assert kwargs["route"].tier == 2
            return _action_json(bubbles=["查到啦，Python 3.13 引入了自由线程实验支持！"])

        async def search(self, query, subject, *, before_call=None, cancel_event=None):
            # Deliberately omits `search_trace` kwarg to exercise cached supports_kwarg fallback!
            del subject, cancel_event
            if before_call is not None:
                await before_call()
            self.search_calls.append((query, True))
            return "Python 3.13 官方发布说明：实验性自由线程与 JIT。"

    gw = _RewriteGateway()
    svc = Service(settings, store, gw, FakeBili(), FakeSender())
    try:
        # Force fallback branch (controller without execute_search) to test _callable_supports_kwarg
        orig_controller = store.runtime.web_search
        store.runtime.web_search = SimpleNamespace(config=orig_controller.config)  # type: ignore[assignment]
        invalidate_calls = 0
        orig_inv = svc.sessions.invalidate_chains

        async def spy_inv(msg):
            nonlocal invalidate_calls
            invalidate_calls += 1
            return await orig_inv(msg)

        svc.sessions.invalidate_chains = spy_inv  # type: ignore[method-assign]

        try:
            msg = message.model_copy(
                update={"event_id": "evt-ws-rewrite", "text": "Python 3.13 最近有什么更新？"}
            )
            await svc.handle_message(_make_job(store, msg, "job-ws-rewrite"))
        finally:
            store.runtime.web_search = orig_controller  # type: ignore[assignment]

        assert gw.gen_count == 2
        assert len(gw.search_calls) == 1
        assert "Python 3.13" in gw.search_calls[0][0]
        assert invalidate_calls == 1

        reply = await store.claim_reply()
        assert reply is not None
        assert "Python 3.13" in reply["text"]

        # Verify cached reflection helper cleanly distinguishes search_trace support & caches hits
        _supports_kwarg_cached.cache_clear()
        assert _callable_supports_kwarg(gw.search, "search_trace") is False
        assert _callable_supports_kwarg(gw.search, "search_trace") is False
        info = _supports_kwarg_cached.cache_info()
        assert info.hits >= 1

        def _with_trace(q, s, *, search_trace=None):
            del q, s, search_trace

        assert _callable_supports_kwarg(_with_trace, "search_trace") is True
    finally:
        await svc.stop()


async def test_finalize_chat_actions_turn_uses_turn_context_and_handles_abstain_and_commit(
    settings, store, message
):
    # Refactored signature accepts (self, ctx, *, actions, folded) -> 4 parameters (down from 27)
    sig = inspect.signature(_ServiceTurnMixin._finalize_chat_actions_turn)
    assert list(sig.parameters) == ["self", "ctx", "actions", "folded"]

    await store.runtime.set_rest_hours(RestHoursConfig(enabled=False))

    class _JsonGateway(FakeGateway):
        def __init__(self, next_reply: str, *, trace_update: dict | None = None):
            super().__init__()
            self.next_reply = next_reply
            self.trace_update = trace_update or {}

        async def generate(self, payload, subject, **kwargs):
            await call_guard(kwargs)
            if "generation_trace" in kwargs and self.trace_update:
                kwargs["generation_trace"].update(self.trace_update)
            self.calls.append(
                ("generate", copy.deepcopy(payload), subject, recorded_kwargs(kwargs))
            )
            return self.next_reply

    # 1) Normal JSON action turn with chain_commit -> enqueued cleanly with chain_commit metadata
    gw_ok = _JsonGateway(
        _action_json(bubbles=["第一句", "第二句"]),
        trace_update={"chain_commit": {"response_id": "resp_123"}},
    )
    svc = Service(settings, store, gw_ok, FakeBili(), FakeSender())
    try:
        await svc.handle_message(_make_job(store, message, "job-fin-ok"))
        reply = await store.claim_reply()
        assert reply is not None
        assert reply["text"] == "第一句\n第二句"
        actions_data = reply["actions"]
        assert actions_data["chain_commit"]["response_id"] == "resp_123"
        assert actions_data["chain_commit"]["source_ids"] == [message.event_id]
    finally:
        await svc.stop()

    # 2) Pure abstain with chain_invalidate -> no reply queued, chain invalidated, audit abstained
    gw_abs = _JsonGateway(
        _action_json(bubbles=[""], abstain=True),
        trace_update={"chain_invalidate": True},
    )
    svc2 = Service(settings, store, gw_abs, FakeBili(), FakeSender())
    try:
        inv_count = 0
        orig_inv = svc2.sessions.invalidate_chains

        async def spy_inv(msg):
            nonlocal inv_count
            inv_count += 1
            return await orig_inv(msg)

        svc2.sessions.invalidate_chains = spy_inv  # type: ignore[method-assign]
        msg2 = message.model_copy(update={"event_id": "evt-abstain-1", "text": "嗯嗯"})
        job2 = _make_job(store, msg2, "job-fin-abs")
        await svc2.handle_message(job2)
        assert inv_count == 1
        assert await store.claim_reply() is None
    finally:
        await svc2.stop()

    # 3) Direct _finalize_chat_actions_turn call with TurnContext + blacklist farewell override
    svc3 = Service(settings, store, FakeGateway(), FakeBili(), FakeSender())
    try:
        bl_alerted: list[str] = []

        async def fake_alert(target, upd):
            del upd
            bl_alerted.append(target.user_id)

        svc3._alert_affection_blacklisted = fake_alert  # type: ignore[method-assign]

        class _FakeAff:
            config = SimpleNamespace(enabled=True, farewell_message="再见了喵")

            async def apply_turn_delta(self, target, delta, **_kw):
                del target, delta
                return SimpleNamespace(blacklisted_now=True, farewell_message="拉黑告别语")

        gid = next(iter(settings.onebot_allowed_groups))
        bl_msg = message.model_copy(
            update={
                "kind": "group",
                "conversation_id": gid,
                "user_id": "30001",
                "event_id": "evt-bl-1",
                "addressed": True,
            }
        )
        snap = await svc3.sessions.snapshot(bl_msg)
        ctx = TurnContext(
            job=_make_job(store, bl_msg, "job-fin-bl"),
            turn=None,  # type: ignore[arg-type]
            message=bl_msg,
            members=[bl_msg],
            watermark="wm-1",
            aff=_FakeAff(),
            caps=SimpleNamespace(allow_text_card=True),
            caps_msg=bl_msg,
            aff_active=True,
            direct_chat=True,
            direct=bl_msg.text,
            deep=False,
            public=True,
            session=snap,
            audit_id="audit-bl-1",
            allowed_reply=[bl_msg.event_id],
        )
        actions = ChatActions(
            abstain=True,
            bubbles=[""],
            anchor=Anchor(),
            sticker=Sticker(),
            image_digest=None,
            affection_delta=-10,
        )
        await svc3._finalize_chat_actions_turn(ctx, actions=actions, folded="should-clear")
        assert bl_alerted == [bl_msg.user_id]
        reply_bl = await store.claim_reply()
        assert reply_bl is not None
        assert reply_bl["text"] == "拉黑告别语"
        actions_bl = reply_bl["actions"]
        assert actions_bl["folded"] is None
        assert actions_bl["farewell_bypass_mute"] is True
        assert actions_bl["farewell_bypass_user_ids"] == [bl_msg.user_id]
    finally:
        await svc3.stop()


async def test_natural_language_bili_search_skips_pre_gate_web_search_and_rewrites(
    settings, store, message
):
    """Natural-language Bilibili requests route to `bili_lookup` instead of Google `web_search`."""
    from hakimi.bot_server import assemble_chat_input
    from hakimi.gemini_generate import SchemaRetryGuard
    from hakimi.outbound_actions import CHAT_RESPONSE_FORMAT

    assert "bili_lookup" in CHAT_RESPONSE_FORMAT["properties"]
    assert "bili_lookup" in CHAT_RESPONSE_FORMAT["required"]
    assert set(CHAT_RESPONSE_FORMAT["required"]) == set(ChatActions.model_fields)

    await store.runtime.set_rest_hours(RestHoursConfig(enabled=False))
    await store.runtime.web_search.save(WebSearchConfig(enabled=True, daily_limit=5))

    bili_search_calls: list[tuple[str, str, int]] = []
    screen_payloads: list[dict] = []

    class _BiliRewriteGateway(FakeGateway):
        def __init__(self):
            super().__init__()
            self.intent = RouteDecision("chat", tier=1, need_external_lookup=True)
            self.web_search_calls: list[str] = []
            self.gen_count = 0

        async def screen(self, payload, subject, *, purpose="source", **kwargs):
            await call_guard(kwargs)
            if isinstance(payload, dict) and "bili_lookup_items" in payload:
                screen_payloads.append(copy.deepcopy(payload))
            return await super().screen(payload, subject, purpose=purpose, **kwargs)

        async def search(self, query, subject, **kwargs):
            self.web_search_calls.append(query)
            return "unexpected google fallback"

        async def generate(self, payload, subject, **kwargs):
            await call_guard(kwargs)
            self.gen_count += 1
            if self.gen_count == 1:
                assert payload.get("bili_lookup_available") is True
                assert payload.get("bili_lookup_requested") is True
                assert payload.get("bili_lookup_owner_browse") is True
                assert "web_search_status" not in payload
                assert payload.get("web_search_requested") is None
                # Verify prompt builder surfaces bili_lookup_hint without editing persona.py
                assembled = assemble_chat_input(payload, kwargs["message"], settings)
                assert "bili_lookup_hint" in assembled
                turn1 = _action_json(
                    bubbles=[""],
                    bili_lookup={"mode": "search_video", "query": "明日方舟界园"},
                )
                _, abstained, search_only = SchemaRetryGuard._validate_chat_actions(turn1)
                assert abstained is False
                assert search_only is True
                return turn1
            assert payload.get("bili_lookup_status") == "grounded"
            findings = payload.get("bili_lookup_findings") or {}
            assert findings["mode"] == "search_video"
            assert findings["items"][0]["bvid"] == "BV1xx411c7mD"
            assert kwargs["route"].tier == 2
            assembled2 = assemble_chat_input(payload, kwargs["message"], settings)
            assert "bili_lookup_findings" in assembled2
            assert "bili_lookup_result_hint" in assembled2
            return _action_json(
                bubbles=["帮你在 B 站搜到啦！有个《界园攻略》（BV1xx411c7mD）超火喵~"]
            )

    gw = _BiliRewriteGateway()
    svc = Service(settings, store, gw, FakeBili(), FakeSender())
    try:

        async def _fake_bili_search(keyword, *, search_type="video", page=1, limit=10):
            del page
            bili_search_calls.append((keyword, search_type, limit))
            return {
                "keyword": keyword,
                "search_type": search_type,
                "items": [
                    {
                        "bvid": "BV1xx411c7mD",
                        "title": "界园全结局保姆级攻略",
                        "up": "罗德岛博士",
                        "views": 128000,
                        "duration": "12:30",
                    }
                ],
            }

        svc.bili_watcher.search = _fake_bili_search  # type: ignore[method-assign]
        msg = message.model_copy(
            update={"event_id": "evt-bili-nl-1", "text": "帮我去B站搜一下明日方舟界园"}
        )
        await svc.handle_message(_make_job(store, msg, "job-bili-nl-1"))

        assert gw.gen_count == 2
        assert gw.web_search_calls == []
        assert bili_search_calls == [("明日方舟界园", "video", 6)]
        assert len(screen_payloads) == 1
        assert screen_payloads[0]["bili_lookup_mode"] == "search_video"

        reply = await store.claim_reply()
        assert reply is not None
        assert "BV1xx411c7mD" in reply["text"]
    finally:
        await svc.stop()


async def test_bili_lookup_privacy_gate_and_graceful_failure(settings, store, message):
    """Owner browse modes stay private-only; secrets & upstream errors fail closed cleanly."""
    from hakimi.outbound_actions import parse_actions

    # 1. Public group strips owner-only browse mode even if allow_bili_lookup=True
    raw_toview = _action_json(bubbles=[""], bili_lookup={"mode": "toview", "query": None})
    parsed_pub, _ = parse_actions(
        raw_toview,
        public=True,
        settings=settings,
        allow_bili_lookup=True,
        allow_bili_owner_browse=False,
    )
    assert parsed_pub.bili_lookup is None

    # 2. Owner private allows toview; secrets in search query are rejected
    parsed_owner, _ = parse_actions(
        raw_toview,
        public=False,
        settings=settings,
        allow_bili_lookup=True,
        allow_bili_owner_browse=True,
    )
    assert parsed_owner.bili_lookup is not None
    assert parsed_owner.bili_lookup.mode == "toview"

    secret_val = settings.gemini_api_key.get_secret_value()
    assert len(secret_val) >= 8
    raw_secret = _action_json(
        bubbles=[""], bili_lookup={"mode": "search_video", "query": f"test {secret_val}"}
    )
    parsed_sec, _ = parse_actions(
        raw_secret,
        public=False,
        settings=settings,
        allow_bili_lookup=True,
        allow_bili_owner_browse=True,
    )
    assert parsed_sec.bili_lookup is None

    # 3. Group turn with Owner speaker still denies owner browse (public group isolation)
    await store.runtime.set_rest_hours(RestHoursConfig(enabled=False))

    class _CooldownGateway(FakeGateway):
        def __init__(self):
            super().__init__()
            self.intent = RouteDecision("chat", tier=1)
            self.gen_count = 0

        async def generate(self, payload, subject, **kwargs):
            await call_guard(kwargs)
            self.gen_count += 1
            if self.gen_count == 1:
                assert payload.get("bili_lookup_available") is True
                assert payload.get("bili_lookup_owner_browse") is None
                return _action_json(bubbles=[""], bili_lookup={"mode": "trending", "query": "游戏"})
            assert payload.get("bili_lookup_status") == "bili_account_cooling_down"
            return _action_json(bubbles=["小号现在正在冷却中，过会儿再帮你刷热门喵~"])

    gw = _CooldownGateway()
    svc = Service(settings, store, gw, FakeBili(), FakeSender())
    try:
        trending_calls: list[int | None] = []

        async def _fake_trending(*, rid=None, limit=15):
            del limit
            trending_calls.append(rid)
            raise Rejected("bili_account_cooling_down")

        svc.bili_watcher.trending = _fake_trending  # type: ignore[method-assign]
        gid = next(iter(settings.onebot_allowed_groups))
        grp_msg = message.model_copy(
            update={
                "kind": "group",
                "conversation_id": gid,
                "event_id": "evt-bili-grp-1",
                "addressed": True,
                "attention_reason": "mention",
                "text": "帮我看看B站游戏排行榜",
            }
        )
        await svc.handle_message(_make_job(store, grp_msg, "job-bili-grp-1"))

        assert gw.gen_count == 2
        assert trending_calls == [4]  # 游戏分区 rid=4
        reply = await store.claim_reply()
        assert reply is not None
        assert "冷却" in reply["text"]
    finally:
        await svc.stop()
