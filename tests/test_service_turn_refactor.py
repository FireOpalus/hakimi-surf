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
            assert payload.get("bili_lookup_available") is True
            assert payload.get("bili_watch_available") is True
            assert payload.get("bili_lookup_requested") is None
            assert payload.get("bili_lookup_owner_browse") is None
            assert payload.get("web_search_available") is None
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


async def test_bili_two_hop_search_then_watch_video_chain(settings, store, message):
    """2-hop search -> watch_video fetches material, runs VideoWatch, and replies naturally."""
    from hakimi.bot_server import assemble_chat_input
    from hakimi.gemini_generate import SchemaRetryGuard
    from hakimi.outbound_actions import BILI_LOOKUP_PUBLIC_MODES, CHAT_RESPONSE_FORMAT

    assert "watch_video" in BILI_LOOKUP_PUBLIC_MODES
    bili_schema = CHAT_RESPONSE_FORMAT["$defs"]["BiliLookup"]
    assert "watch_video" in bili_schema["properties"]["mode"]["enum"]
    assert set(bili_schema["required"]) == {"mode", "query"}
    assert set(CHAT_RESPONSE_FORMAT["required"]) == set(ChatActions.model_fields)

    await store.runtime.set_rest_hours(RestHoursConfig(enabled=False))
    await store.runtime.web_search.save(WebSearchConfig(enabled=True, daily_limit=5))

    video = Video(
        bvid="BV1xx411c7mD",
        mid="54321",
        title="卜肉熊最新评测：开源桌面小工具合集",
        description="本期盘点 3 个超好用的效率小工具",
        author="卜肉熊",
        published_at=1700000000,
    )
    bili_search_calls: list[tuple[str, str, int]] = []
    public_material_calls: list[tuple[str, int]] = []
    analyze_calls: list[tuple[str, int | None, str, bool]] = []

    class _TwoHopGateway(FakeGateway):
        def __init__(self):
            super().__init__()
            self.intent = RouteDecision("chat", tier=1, need_external_lookup=True)
            self.web_search_calls: list[str] = []
            self.chat_gen_count = 0
            self.summary_gen_count = 0

        async def search(self, query, subject, **kwargs):
            self.web_search_calls.append(query)
            return "unexpected google fallback"

        async def generate(self, payload, subject, **kwargs):
            await call_guard(kwargs)
            if kwargs.get("summary"):
                self.summary_gen_count += 1
                assert payload.get("bvid") == video.bvid
                assert payload.get("page") == 2
                assert "字幕实测" in payload.get("subtitle_excerpt", "")
                return "正片第2P实测了窗口平铺与剪贴板工具，结论是轻量稳定。"

            self.chat_gen_count += 1
            if self.chat_gen_count == 1:
                assert payload.get("bili_lookup_available") is True
                assert payload.get("bili_watch_available") is True
                assert payload.get("bili_lookup_requested") is True
                assert "web_search_status" not in payload
                assembled1 = assemble_chat_input(payload, kwargs["message"], settings)
                assert "watch_video" in assembled1
                turn1 = _action_json(
                    bubbles=[""],
                    bili_lookup={"mode": "search_video", "query": "卜肉熊"},
                )
                _, abstained, search_only = SchemaRetryGuard._validate_chat_actions(turn1)
                assert abstained is False and search_only is True
                return turn1

            if self.chat_gen_count == 2:
                assert payload.get("bili_lookup_status") == "grounded"
                assert payload.get("bili_lookup_available") is True
                assert payload.get("bili_watch_available") is True
                assert payload.get("bili_lookup_requested") is None
                assert payload.get("bili_lookup_owner_browse") is None
                assert payload.get("web_search_available") is None
                assert payload.get("web_search_requested") is None
                assert kwargs["route"].tier == 2
                assembled2 = assemble_chat_input(payload, kwargs["message"], settings)
                assert "bili_lookup_findings" in assembled2
                assert "bili_lookup_result_hint" in assembled2
                assert "watch_video" in assembled2
                turn2 = _action_json(
                    bubbles=[""],
                    bili_lookup={"mode": "watch_video", "query": "BV1xx411c7mD p=2"},
                )
                _, abstained, search_only = SchemaRetryGuard._validate_chat_actions(turn2)
                assert abstained is False and search_only is True
                return turn2

            assert self.chat_gen_count == 3
            assert payload.get("bili_lookup_available") is None
            assert payload.get("bili_watch_available") is None
            assert payload.get("bili_watch_status") == "done"
            watch_findings = payload.get("bili_watch_findings") or {}
            assert watch_findings["bvid"] == video.bvid
            assert watch_findings["page"] == 2
            assert "卜肉熊最新评测" in watch_findings["title"]
            assert watch_findings["mode"] == "text"
            assert watch_findings["scope"] == "full_subtitle"
            assert "窗口平铺" in watch_findings["summary"]
            assembled3 = assemble_chat_input(payload, kwargs["message"], settings)
            assert "bili_watch_findings" in assembled3
            assert "bili_watch_result_hint" in assembled3
            return _action_json(
                bubbles=[
                    "帮主人搜到卜肉熊最新那期（BV1xx411c7mD）还看完第2P啦，主要实测了窗口平铺和剪贴板工具，轻量又稳喵~"
                ]
            )

    gw = _TwoHopGateway()
    bili = FakeBili([video])
    svc = Service(settings, store, gw, bili, FakeSender())
    try:

        async def _fake_search(keyword, *, search_type="video", page=1, limit=10):
            del page
            bili_search_calls.append((keyword, search_type, limit))
            return {
                "keyword": keyword,
                "search_type": search_type,
                "items": [
                    {
                        "bvid": video.bvid,
                        "title": video.title,
                        "up": video.author,
                        "views": 64000,
                        "duration": "08:12",
                    }
                ],
            }

        async def _fake_public_material(v, guard=None, *, page=1):
            if guard:
                await guard()
            public_material_calls.append((v.bvid, page))
            return {
                "bvid": v.bvid,
                "page": page,
                "title": v.title,
                "description": v.description,
                "duration": 492,
                "subtitle_excerpt": "字幕实测：第2P展示窗口平铺与剪贴板历史，内存占用极低。",
                "subtitle_complete": True,
                "subtitle_status": "ok",
                "hot_comments_unverified": ["好耶，立刻装上！"],
                "material_scope": "full_subtitle",
            }

        orig_analyze = svc.video_watch.analyze

        async def _spy_analyze(bvid, material, subject, lane, **kwargs):
            analyze_calls.append(
                (bvid, material.get("page"), lane, bool(kwargs.get("force_video", False)))
            )
            return await orig_analyze(bvid, material, subject, lane, **kwargs)

        svc.bili_watcher.search = _fake_search  # type: ignore[method-assign]
        svc.bili_watcher.public_material = _fake_public_material  # type: ignore[method-assign]
        svc.video_watch.analyze = _spy_analyze  # type: ignore[method-assign]

        msg = message.model_copy(
            update={
                "event_id": "evt-bili-2hop-1",
                "text": "帮我去B站搜一下卜肉熊顺便看看最新那期讲了啥",
            }
        )
        await svc.handle_message(_make_job(store, msg, "job-bili-2hop-1"))

        assert gw.chat_gen_count == 3
        assert gw.summary_gen_count == 1
        assert gw.web_search_calls == []
        assert bili_search_calls == [("卜肉熊", "video", 6)]
        assert bili.calls == [video.bvid]
        assert public_material_calls == [(video.bvid, 2)]
        assert analyze_calls == [(video.bvid, 2, "chat", False)]

        reply = await store.claim_reply()
        assert reply is not None
        assert "窗口平铺" in reply["text"]
    finally:
        await svc.stop()


async def test_bili_direct_one_hop_watch_video_from_followup_context(settings, store, message):
    """Follow-up watch request without a URL runs 1-hop `watch_video` and blocks chaining."""
    from hakimi.bot_server import assemble_chat_input
    from hakimi.video_watch import VideoAnalysis

    await store.runtime.set_rest_hours(RestHoursConfig(enabled=False))

    video = Video(
        bvid="BV1xx411c7mD",
        mid="12345",
        title="科普：猫猫为什么喜欢纸箱",
        description="动物行为学小课堂",
        author="动物观察员",
        published_at=1700000100,
    )
    watch_calls: list[str] = []

    class _OneHopWatchGateway(FakeGateway):
        def __init__(self):
            super().__init__()
            self.intent = RouteDecision("chat", tier=1)
            self.gen_count = 0

        async def generate(self, payload, subject, **kwargs):
            await call_guard(kwargs)
            self.gen_count += 1
            if self.gen_count == 1:
                assert payload.get("bili_lookup_available") is True
                assert payload.get("bili_watch_available") is True
                return _action_json(
                    bubbles=[""],
                    bili_lookup={"mode": "watch_video", "query": video.bvid},
                )
            assert self.gen_count == 2
            assert payload.get("bili_lookup_available") is None
            assert payload.get("bili_watch_available") is None
            assert payload.get("web_search_available") is None
            assert kwargs["route"].tier == 2
            assert payload.get("bili_watch_status") == "done"
            wf = payload.get("bili_watch_findings") or {}
            assert wf["bvid"] == video.bvid
            assert wf["page"] == 1
            assert wf["scope"] == "partial_subtitle"
            assert wf["note"] == "disabled"
            assert "纸箱能降低猫咪压力" in wf["summary"]
            assembled2 = assemble_chat_input(payload, kwargs["message"], settings)
            assert "bili_watch_findings" in assembled2
            assert "bili_watch_result_hint" in assembled2
            # Even if the model tries a second watch_video on Pass 2, it must be stripped.
            return _action_json(
                bubbles=["看完了喵！纸箱能给猫猫安全感还能降压力，难怪本喵也想钻进去~"],
                bili_lookup={"mode": "watch_video", "query": "BV1Q541167Qg"},
            )

    gw = _OneHopWatchGateway()
    bili = FakeBili([video])
    svc = Service(settings, store, gw, bili, FakeSender())
    try:
        # Simulate prior turn mentioning the BV ID; user now refers to it without URL/BV.
        await svc.sessions.remember(
            message,
            "搜个猫猫视频",
            f"搜到一条《{video.title}》（{video.bvid}）！",
        )

        # Fake public_material deliberately omits `page` kwarg to verify supports_kwarg fallback.
        async def _legacy_public_material(v, guard=None):
            if guard:
                await guard()
            return {
                "bvid": v.bvid,
                "title": v.title,
                "description": v.description,
                "subtitle_excerpt": "纸箱能提供封闭感并降低猫咪压力。",
                "material_scope": "partial_subtitle",
            }

        async def _fake_analyze(bvid, material, subject, lane, **kwargs):
            del material, subject, lane, kwargs
            watch_calls.append(bvid)
            return VideoAnalysis(
                text="视频讲解了纸箱能降低猫咪压力并帮助保暖。",
                material_scope="partial_subtitle",
                mode="text",
                reason="disabled",
            )

        svc.bili_watcher.public_material = _legacy_public_material  # type: ignore[method-assign]
        svc.video_watch.analyze = _fake_analyze  # type: ignore[method-assign]

        followup = message.model_copy(
            update={"event_id": "evt-bili-1hop-watch", "text": "帮我看看你刚说的那个视频讲了啥"}
        )
        await svc.handle_message(_make_job(store, followup, "job-bili-1hop-watch"))

        assert gw.gen_count == 2
        assert bili.calls == [video.bvid]
        assert watch_calls == [video.bvid]

        reply = await store.claim_reply()
        assert reply is not None
        assert "纸箱" in reply["text"]
        assert reply["actions"]["bili_lookup"] is None
    finally:
        await svc.stop()


async def test_bili_watch_video_validation_anti_loop_and_graceful_failure(settings, store, message):
    """Strict BV validation, Hop-2 search anti-loop, and graceful degradation on watch errors."""
    from hakimi.outbound_actions import parse_actions

    # 1. `allow_bili_watch` defaults to False and gates `watch_video` strictly per hop
    raw_valid = _action_json(
        bubbles=[""], bili_lookup={"mode": "watch_video", "query": "BV1xx411c7mD"}
    )
    parsed_gated, _ = parse_actions(
        raw_valid,
        public=False,
        settings=settings,
        allow_bili_lookup=True,
    )
    assert parsed_gated.bili_lookup is None

    # 2. Normalization of valid BV + page variants
    for raw_q, expected_q in (
        ("BV1xx411c7mD", "BV1xx411c7mD"),
        ("BV1xx411c7mD#p=1", "BV1xx411c7mD"),
        ("BV1xx411c7mD#p=2", "BV1xx411c7mD#p=2"),
        ("BV1xx411c7mD p=12", "BV1xx411c7mD#p=12"),
        ("BV1xx411c7mD#P=999", "BV1xx411c7mD#p=999"),
    ):
        parsed_ok, _ = parse_actions(
            _action_json(bubbles=[""], bili_lookup={"mode": "watch_video", "query": raw_q}),
            public=True,
            settings=settings,
            allow_bili_lookup=True,
            allow_bili_watch=True,
        )
        assert parsed_ok.bili_lookup is not None
        assert parsed_ok.bili_lookup.mode == "watch_video"
        assert parsed_ok.bili_lookup.query == expected_q

    # 3. Strict rejection of URLs, free text, invalid pages, bad BV IDs, and secrets
    secret_val = settings.gemini_api_key.get_secret_value()
    for bad_q in (
        None,
        "",
        "https://www.bilibili.com/video/BV1xx411c7mD",
        "https://evil.example/BV1xx411c7mD",
        "BV1xx411c7mD?p=2",
        "BV1xx411c7mD#p=0",
        "BV1xx411c7mD#p=1000",
        "BV1xx411c7mD 看看讲了啥",
        "BV1xx411c7mD\np=2",
        "bv1xx411c7mD",
        "BV100411c7mD",
        "BV1short",
        f"BV1xx411c7mD {secret_val}",
    ):
        parsed_bad, _ = parse_actions(
            _action_json(bubbles=[""], bili_lookup={"mode": "watch_video", "query": bad_q}),
            public=False,
            settings=settings,
            allow_bili_lookup=True,
            allow_bili_watch=True,
        )
        assert parsed_bad.bili_lookup is None, f"expected rejection for {bad_q!r}"

    await store.runtime.set_rest_hours(RestHoursConfig(enabled=False))

    # 4. Hop 2 anti-loop: non-watch `bili_lookup` (e.g. second `search_video`) on Pass 2 is stripped
    search_hits = 0

    class _Hop2LoopAttemptGateway(FakeGateway):
        def __init__(self):
            super().__init__()
            self.intent = RouteDecision("chat", tier=1)
            self.gen_count = 0

        async def generate(self, payload, subject, **kwargs):
            await call_guard(kwargs)
            self.gen_count += 1
            if self.gen_count == 1:
                return _action_json(
                    bubbles=[""], bili_lookup={"mode": "search_video", "query": "猫猫"}
                )
            # Pass 2 tries to chain another search_video instead of watch_video -> must NOT loop!
            return _action_json(
                bubbles=["搜到啦，这期看起来很有意思喵~"],
                bili_lookup={"mode": "search_video", "query": "二次搜索"},
            )

    gw_loop = _Hop2LoopAttemptGateway()
    svc_loop = Service(settings, store, gw_loop, FakeBili(), FakeSender())
    try:

        async def _fake_search(keyword, *, search_type="video", page=1, limit=10):
            nonlocal search_hits
            del keyword, search_type, page, limit
            search_hits += 1
            return {"items": [{"bvid": "BV1xx411c7mD", "title": "猫猫日常", "up": "UP"}]}

        svc_loop.bili_watcher.search = _fake_search  # type: ignore[method-assign]
        msg_loop = message.model_copy(
            update={"event_id": "evt-bili-antiloop", "text": "帮我去B站搜一下猫猫"}
        )
        await svc_loop.handle_message(_make_job(store, msg_loop, "job-bili-antiloop"))
        assert gw_loop.gen_count == 2
        assert search_hits == 1
        reply_loop = await store.claim_reply()
        assert reply_loop is not None
        assert reply_loop["actions"]["bili_lookup"] is None
    finally:
        await svc_loop.stop()

    # 5. Graceful degradation on `bili_account_cooling_down` and `daily_limit`
    for err_code, fail_in_material in (
        ("bili_account_cooling_down", True),
        ("daily_limit", False),
    ):
        video = Video(
            bvid="BV1xx411c7mD",
            mid="12345",
            title="测试视频",
            description="简介",
            author="UP",
            published_at=1700000200,
        )

        class _WatchFailGateway(FakeGateway):
            def __init__(self, expected_err: str, target_bvid: str):
                super().__init__()
                self.expected_err = expected_err
                self.target_bvid = target_bvid
                self.intent = RouteDecision("chat", tier=1)
                self.gen_count = 0

            async def generate(self, payload, subject, **kwargs):
                await call_guard(kwargs)
                self.gen_count += 1
                if self.gen_count == 1:
                    return _action_json(
                        bubbles=[""],
                        bili_lookup={"mode": "watch_video", "query": self.target_bvid},
                    )
                assert payload.get("bili_watch_status") == self.expected_err
                assert "bili_watch_findings" not in payload
                return _action_json(bubbles=[f"暂时看不了这个视频（{self.expected_err}）喵~"])

        gw_fail = _WatchFailGateway(err_code, video.bvid)
        svc_fail = Service(settings, store, gw_fail, FakeBili([video]), FakeSender())
        try:
            if fail_in_material:

                async def _fail_material(v, guard=None, *, page=1, _code=err_code):
                    del v, guard, page
                    raise Rejected(_code)

                svc_fail.bili_watcher.public_material = _fail_material  # type: ignore[method-assign]
            else:

                async def _ok_material(v, guard=None, *, page=1):
                    del guard, page
                    return {"bvid": v.bvid, "title": v.title, "material_scope": "metadata_only"}

                async def _fail_analyze(bvid, material, subject, lane, _code=err_code, **kwargs):
                    del bvid, material, subject, lane, kwargs
                    raise Rejected(_code)

                svc_fail.bili_watcher.public_material = _ok_material  # type: ignore[method-assign]
                svc_fail.video_watch.analyze = _fail_analyze  # type: ignore[method-assign]

            msg_fail = message.model_copy(
                update={
                    "event_id": f"evt-watch-fail-{err_code}",
                    "text": "帮我看看你刚才提到的那个视频",
                }
            )
            await svc_fail.handle_message(_make_job(store, msg_fail, f"job-watch-fail-{err_code}"))
            assert gw_fail.gen_count == 2
            assert svc_fail.counters["bili_watch_failed"] == 1
            reply_fail = await store.claim_reply()
            assert reply_fail is not None
            assert err_code in reply_fail["text"]
        finally:
            await svc_fail.stop()


async def test_bili_stripped_empty_lookup_recovers_instead_of_blank_reply(settings, store, message):
    """Stripped Hop-1/Hop-2 lookup with empty bubbles recovers cleanly via one final LLM pass."""
    await store.runtime.set_rest_hours(RestHoursConfig(enabled=False))

    # 1. Hop-1 `bubbles=[""]` + invalid `watch_video` URL -> Pass 2 recovers with real text
    class _Hop1BadUrlGateway(FakeGateway):
        def __init__(self):
            super().__init__()
            self.intent = RouteDecision("chat", tier=1)
            self.gen_count = 0

        async def generate(self, payload, subject, **kwargs):
            await call_guard(kwargs)
            self.gen_count += 1
            if self.gen_count == 1:
                return _action_json(
                    bubbles=[""],
                    bili_lookup={
                        "mode": "watch_video",
                        "query": "https://www.bilibili.com/video/BV1xx411c7mD",
                    },
                )
            assert self.gen_count == 2
            assert payload.get("bili_lookup_available") is None
            assert payload.get("bili_watch_available") is None
            assert payload.get("web_search_available") is None
            assert payload.get("bili_watch_status") == "invalid_bvid"
            return _action_json(bubbles=["抱歉没拿到有效 BV 号，发我 BV 号就能帮你看喵~"])

    gw1 = _Hop1BadUrlGateway()
    bili1 = FakeBili()
    svc1 = Service(settings, store, gw1, bili1, FakeSender())
    try:
        analyze_hits1 = 0

        async def _forbid_analyze1(*args, **kwargs):
            nonlocal analyze_hits1
            del args, kwargs
            analyze_hits1 += 1
            raise AssertionError("video_watch.analyze must not run on stripped invalid URL")

        svc1.video_watch.analyze = _forbid_analyze1  # type: ignore[method-assign]
        msg1 = message.model_copy(
            update={"event_id": "evt-hop1-bad-url", "text": "帮我看看你刚说的那个视频"}
        )
        await svc1.handle_message(_make_job(store, msg1, "job-hop1-bad-url"))
        assert gw1.gen_count == 2
        assert bili1.calls == []
        assert analyze_hits1 == 0
        reply1 = await store.claim_reply()
        assert reply1 is not None
        assert "有效 BV 号" in reply1["text"]
    finally:
        await svc1.stop()

    # 2. Hop-2 `bubbles=[""]` + invalid `watch_video` URL OR disallowed `search_video` -> Pass 3
    for case_name, bad_hop2_lookup, expect_invalid_bvid in (
        (
            "hop2-bad-url",
            {"mode": "watch_video", "query": "https://www.bilibili.com/video/BV1xx411c7mD"},
            True,
        ),
        (
            "hop2-disallowed-search",
            {"mode": "search_video", "query": "重复搜索"},
            False,
        ),
    ):

        class _Hop2RecoverGateway(FakeGateway):
            def __init__(self, hop2_payload: dict[str, object], expect_err: bool):
                super().__init__()
                self.hop2_payload = hop2_payload
                self.expect_err = expect_err
                self.intent = RouteDecision("chat", tier=1)
                self.gen_count = 0

            async def generate(self, payload, subject, **kwargs):
                await call_guard(kwargs)
                self.gen_count += 1
                if self.gen_count == 1:
                    return _action_json(
                        bubbles=[""],
                        bili_lookup={"mode": "search_video", "query": "卜肉熊"},
                    )
                if self.gen_count == 2:
                    assert payload.get("bili_lookup_status") == "grounded"
                    assert payload.get("bili_lookup_available") is True
                    assert payload.get("bili_watch_available") is True
                    return _action_json(bubbles=[""], bili_lookup=self.hop2_payload)
                assert self.gen_count == 3
                assert payload.get("bili_lookup_available") is None
                assert payload.get("bili_watch_available") is None
                assert payload.get("bili_lookup_findings") is not None
                if self.expect_err:
                    assert payload.get("bili_watch_status") == "invalid_bvid"
                else:
                    assert "bili_watch_status" not in payload
                return _action_json(bubbles=["搜到卜肉熊这期《工具合集》（BV1xx411c7mD）啦喵~"])

        gw2 = _Hop2RecoverGateway(bad_hop2_lookup, expect_invalid_bvid)
        svc2 = Service(settings, store, gw2, FakeBili(), FakeSender())
        try:
            search_calls2 = 0
            watch_calls2 = 0

            async def _fake_search2(keyword, *, search_type="video", page=1, limit=10):
                nonlocal search_calls2
                del keyword, search_type, page, limit
                search_calls2 += 1
                return {"items": [{"bvid": "BV1xx411c7mD", "title": "工具合集", "up": "卜肉熊"}]}

            async def _forbid_watch2(*args, **kwargs):
                nonlocal watch_calls2
                del args, kwargs
                watch_calls2 += 1
                raise AssertionError("_execute_bili_watch must not run on stripped Hop-2 lookup")

            svc2.bili_watcher.search = _fake_search2  # type: ignore[method-assign]
            svc2.video_watch.analyze = _forbid_watch2  # type: ignore[method-assign]

            msg2 = message.model_copy(
                update={
                    "event_id": f"evt-{case_name}",
                    "text": "帮我去B站搜一下卜肉熊顺便看看最新那期讲了啥",
                }
            )
            await svc2.handle_message(_make_job(store, msg2, f"job-{case_name}"))
            assert gw2.gen_count == 3
            assert search_calls2 == 1
            assert watch_calls2 == 0
            reply2 = await store.claim_reply()
            assert reply2 is not None
            assert "BV1xx411c7mD" in reply2["text"]
        finally:
            await svc2.stop()


async def test_bili_watch_direct_watched_guard_and_affection_text_only_fallback(
    settings, store, message
):
    """`direct_video_watched` disables watch capability; Lv.3 affection uses text-only summary."""
    from hakimi.affection_rules import AffectionConfig, capabilities_for_score

    await store.runtime.set_rest_hours(RestHoursConfig(enabled=False))
    await store.runtime.affection.set_config(AffectionConfig(enabled=True))

    # 1. `direct_video_watched=True` forces `_bili_lookup_capability` -> `allow_watch=False`
    svc_cap = Service(settings, store, FakeGateway(), FakeBili(), FakeSender())
    try:
        owner_caps = capabilities_for_score(100, is_owner=True)
        base_ctx = TurnContext(
            job=_make_job(store, message, "job-cap-check"),
            turn=None,  # type: ignore[arg-type]
            message=message,
            members=[message],
            watermark="wm-cap",
            aff=store.runtime.affection,
            caps=owner_caps,
            caps_msg=message,
            aff_active=True,
            direct_chat=True,
            direct=message.text,
            deep=False,
            public=False,
            verified_owner_turn=True,
            direct_video_watched=False,
        )
        can_lookup, _, can_watch = svc_cap._bili_lookup_capability(base_ctx, allow_lookup=True)
        assert can_lookup is True
        assert can_watch is True

        base_ctx.direct_video_watched = True
        can_lookup2, _, can_watch2 = svc_cap._bili_lookup_capability(base_ctx, allow_lookup=True)
        assert can_lookup2 is True
        assert can_watch2 is False
    finally:
        await svc_cap.stop()

    # 2. `aff_active=True` with Lv.3 member (`allow_bili_summary=True`, `allow_video_watch=False`)
    #    uses text-only `ai.screen` + `ai.generate(summary=True)` without `video_watch.analyze`.
    video = Video(
        bvid="BV1xx411c7mD",
        mid="99887",
        title="普通群友点播字幕视频",
        description="只读字幕简介测试",
        author="科普UP",
        published_at=1700000300,
    )
    gid = next(iter(settings.onebot_allowed_groups))
    lv3_msg = message.model_copy(
        update={
            "event_id": "evt-lv3-watch",
            "kind": "group",
            "conversation_id": gid,
            "user_id": "34567",
            "addressed": True,
            "attention_reason": "mention",
            "text": "帮我看看你刚说的那个视频讲了啥",
        }
    )
    source_screens: list[dict] = []
    analyze_hits = 0

    class _AffTextOnlyGateway(FakeGateway):
        def __init__(self):
            super().__init__()
            self.intent = RouteDecision("chat", tier=1)
            self.chat_gen_count = 0
            self.summary_gen_count = 0

        async def screen(self, payload, subject, *, purpose="source", **kwargs):
            await call_guard(kwargs)
            if (
                purpose == "source"
                and isinstance(payload, dict)
                and payload.get("bvid") == video.bvid
            ):
                source_screens.append(copy.deepcopy(payload))
            return await super().screen(payload, subject, purpose=purpose, **kwargs)

        async def generate(self, payload, subject, **kwargs):
            await call_guard(kwargs)
            if kwargs.get("summary"):
                self.summary_gen_count += 1
                assert payload.get("bvid") == video.bvid
                assert "完整字幕片段" in payload.get("subtitle_excerpt", "")
                return "字幕要点：视频总结了三个实用 Python 调试技巧。"
            self.chat_gen_count += 1
            if self.chat_gen_count == 1:
                assert payload.get("bili_lookup_available") is True
                assert payload.get("bili_watch_available") is True
                return _action_json(
                    bubbles=[""],
                    bili_lookup={"mode": "watch_video", "query": video.bvid},
                )
            assert self.chat_gen_count == 2
            assert payload.get("bili_watch_status") == "done"
            wf = payload.get("bili_watch_findings") or {}
            assert wf["mode"] == "text"
            assert wf["scope"] == "full_subtitle"
            assert "三个实用 Python 调试技巧" in wf["summary"]
            return _action_json(bubbles=["刚帮你扫完字幕了，里面讲了三个 Python 调试技巧"])

    gw_aff = _AffTextOnlyGateway()
    svc_aff = Service(settings, store, gw_aff, FakeBili([video]), FakeSender())
    try:

        async def _fake_material_aff(v, guard=None, *, page=1):
            del guard, page
            return {
                "bvid": v.bvid,
                "title": v.title,
                "description": v.description,
                "subtitle_excerpt": "完整字幕片段：介绍断点、日志和 profiler 三个调试技巧。",
                "subtitle_complete": True,
                "subtitle_status": "ok",
                "material_scope": "full_subtitle",
            }

        async def _forbid_analyze_aff(*args, **kwargs):
            nonlocal analyze_hits
            del args, kwargs
            analyze_hits += 1
            raise AssertionError("Lv.3 member must NOT call video_watch.analyze")

        svc_aff.bili_watcher.public_material = _fake_material_aff  # type: ignore[method-assign]
        svc_aff.video_watch.analyze = _forbid_analyze_aff  # type: ignore[method-assign]

        lv3_caps = await store.runtime.affection.capabilities_for(lv3_msg)
        assert lv3_caps.allow_bili_summary is True
        assert lv3_caps.allow_video_watch is False

        await svc_aff.handle_message(_make_job(store, lv3_msg, "job-lv3-watch"))

        assert analyze_hits == 0
        assert len(source_screens) == 1
        assert gw_aff.summary_gen_count == 1
        assert gw_aff.chat_gen_count == 2
        reply_aff = await store.claim_reply()
        assert reply_aff is not None
        assert "调试技巧" in reply_aff["text"]
    finally:
        await svc_aff.stop()


async def test_bili_lookup_and_song_cues_are_on_demand(settings, store, message):
    from hakimi.bot_server import assemble_chat_input
    from hakimi.service_turn_types import _has_bilibili_natural_cue
    from hakimi.song_schemas import natural_song_cue

    # Bilibili natural cue positives & negatives
    for pos in (
        "帮我去B站搜一下明日方舟",
        "BV1xx411c7mD 讲了啥",
        "看看我的收藏夹",
        "有UP主开播吗",
        "帮我看看你刚说的那个视频讲了啥",
        "小破站最近有啥好玩的",
    ):
        assert _has_bilibili_natural_cue(pos) is True, pos
    for neg in ("早安", "今天中午吃啥", "帮我看看这段Python报错", "天气真不错"):
        assert _has_bilibili_natural_cue(neg) is False, neg
    # History BV follow-up triggers cleanly only when history has a BV/bili link
    hist_with_bv = [{"role": "assistant", "text": "搜到一条《猫猫科普》（BV1xx411c7mD）"}]
    assert _has_bilibili_natural_cue("点开第一个看看", history=hist_with_bv) is True
    assert (
        _has_bilibili_natural_cue("点开第一个看看", history=[{"role": "user", "text": "hi"}])
        is False
    )

    # Song natural cue positives & negatives
    for pos in (
        "你会唱什么歌",
        "歌单里有什么",
        "唱一首晴天",
        "给我唱两句",
        "我想听小星星",
        "唱夜曲副歌1",
    ):
        assert natural_song_cue(pos, song_titles=("小星星", "夜曲")) is True, pos
    for neg in ("群里气氛真好", "今天中午吃什么", "别唱衰了", "他俩在唱双簧"):
        assert natural_song_cue(neg, song_titles=("小星星", "夜曲")) is False, neg

    # Service turn: ordinary chat omits bili_lookup_available & bili_lookup_hint
    await store.runtime.set_rest_hours(RestHoursConfig(enabled=False))
    seen: list[dict[str, object]] = []

    class _SpyBiliGateway(FakeGateway):
        async def generate(self, payload, subject, **kwargs):
            await call_guard(kwargs)
            seen.append(copy.deepcopy(payload))
            return _action_json(bubbles=["早安喵~"])

    svc = Service(settings, store, _SpyBiliGateway(), FakeBili(), FakeSender())
    try:
        plain = message.model_copy(update={"event_id": "evt-bili-idle", "text": "今天中午吃啥"})
        await svc.handle_message(_make_job(store, plain, "job-bili-idle"))
        assert seen[-1].get("bili_lookup_available") is None
        assert "bili_lookup_hint" not in assemble_chat_input(seen[-1], plain, settings)

        # Bilibili follow-up or explicit mention turns bili_lookup_available back on
        bili_msg = message.model_copy(
            update={"event_id": "evt-bili-cue", "text": "看看我收藏夹里最近存了啥"}
        )
        await svc.handle_message(_make_job(store, bili_msg, "job-bili-cue"))
        assert seen[-1].get("bili_lookup_available") is True
        assert "bili_lookup_hint" in assemble_chat_input(seen[-1], bili_msg, settings)
    finally:
        await svc.stop()
