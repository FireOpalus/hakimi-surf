import asyncio
import hashlib
import json
import re
import time
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr, ValidationError

from hakimi.affection import (
    TIER_CAPS,
    AffectionConfig,
    AffectionManager,
    capabilities_for_score,
    tier_matrix_rows,
)
from hakimi.affection_admin import router as affection_router
from hakimi.app import create_app
from hakimi.bot_server import assemble_chat_input, prompt_context
from hakimi.config import Settings
from hakimi.context_budget import estimate_tokens
from hakimi.gemini import GeminiGateway
from hakimi.identity import IdentityService
from hakimi.moderation import Moderation
from hakimi.outbound_actions import (
    ACTION_INSTRUCTION,
    CHAT_RESPONSE_FORMAT,
    AffectionTargetDelta,
    ChatActions,
    _sanitize_affection_deltas,
    parse_actions,
)
from hakimi.prefix_runtime import StaticPrefixes
from hakimi.routing import RouteDecision
from hakimi.security import Rejected
from hakimi.service import Service
from tests.fakes import FakeBili, FakeGateway, FakeSender
from tests.test_admin import TOKEN
from tests.test_sdk_contract import decision_response, interaction_response
from tests.test_sdk_contract import sdk_pair as sdk_pair
from tests.test_streaming_v0100 import ActionSender
from tests.test_v20_phase1_modules_and_world_state import V181_STATIC_PREFIX_DIGESTS


def _enable_affection(settings: Settings) -> Settings:
    settings.affection_enabled = True
    return settings


def _member_msg(message, *, user_id="30000", event_id="ev-1", nickname="普通群友", kind="group"):
    return message.model_copy(
        update={
            "user_id": user_id,
            "event_id": event_id,
            "sender_nickname": nickname,
            "kind": kind,
            "conversation_id": "40000" if kind == "group" else user_id,
        }
    )


@pytest.fixture
async def aff_env(settings, store):
    _enable_affection(settings)
    wire = SimpleNamespace(call=AsyncMock(return_value=[]))
    svc = SimpleNamespace(
        s=settings,
        store=store,
        sender=SimpleNamespace(onebot=wire),
        proactive=SimpleNamespace(alert=AsyncMock()),
    )
    clock = [1_700_000_000.0]
    mod = Moderation(svc, clock=lambda: clock[0])
    await mod.initialize()
    aff = AffectionManager(store, clock=lambda: clock[0])
    store.runtime.affection = aff
    store.runtime.moderation = mod
    await aff.initialize()
    return aff, mod, clock


@pytest.fixture
async def affection_api(settings):
    _enable_affection(settings)
    settings.admin_token = SecretStr(TOKEN)
    settings.owner_qq_id = "20000"
    gateway = FakeGateway()
    app = create_app(settings, gateway_factory=lambda *_: gateway, start_workers=False)
    if not any(getattr(r, "path", "").startswith("/admin/api/affection") for r in app.routes):
        app.include_router(affection_router)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:12141",
            headers={"Authorization": "Bearer " + TOKEN},
        ) as client:
            yield app, client, gateway


def test_settings_affection_default_and_env_aliases(tmp_path, monkeypatch):
    key = Fernet.generate_key().decode()
    default_settings = Settings(
        _env_file=None,
        data_dir=tmp_path / "default",
        gemini_api_key="test-gemini-key-never-live",
        encryption_key=key,
    )
    assert default_settings.affection_enabled is True

    monkeypatch.setenv("AFFECTION_ENABLED", "false")
    env_settings = Settings(
        _env_file=None,
        data_dir=tmp_path / "env",
        gemini_api_key="test-gemini-key-never-live",
        encryption_key=key,
    )
    assert env_settings.affection_enabled is False


def test_conftest_settings_isolates_affection(settings):
    assert settings.affection_enabled is False


def test_affection_config_validation():
    cfg = AffectionConfig()
    assert cfg.enabled is True
    assert cfg.initial_score == 50
    assert cfg.daily_positive_cap == 8
    assert cfg.unmute_recovery_score == 25
    assert cfg.farewell_message
    assert cfg.cooldown_recovery_days == 7
    assert cfg.cooldown_recovery_target == 40
    assert cfg.penalize_rate_limit is False
    assert cfg.penalize_poke_ignored is False
    assert cfg.penalize_silent_poke is True
    assert cfg.silent_poke_ignore_after == 3
    assert cfg.silent_poke_reset_minutes == 60
    assert cfg.silent_poke_penalties_default == (1, 2, 3, 4, 5)
    assert cfg.silent_poke_penalties_lv4 == (0, 1, 1, 2, 3)
    assert cfg.silent_poke_penalties_lv5 == (0, 0, 1, 2, 2)
    assert cfg.decouple_safety_violations is True
    assert cfg.violation_injection_delta == -8
    assert cfg.violation_content_delta == -10
    assert cfg.violation_affection_floor == 15

    for bad in (
        {"enabled": "yes"},
        {"initial_score": 0},
        {"initial_score": 101},
        {"daily_positive_cap": -1},
        {"daily_positive_cap": 51},
        {"unmute_recovery_score": 0},
        {"unmute_recovery_score": 61},
        {"farewell_message": "   "},
        {"farewell_message": "x" * 121},
        {"cooldown_recovery_days": -1},
        {"cooldown_recovery_days": 91},
        {"cooldown_recovery_days": True},
        {"cooldown_recovery_target": 19},
        {"cooldown_recovery_target": 61},
        {"cooldown_recovery_target": True},
        {"penalize_rate_limit": "yes"},
        {"penalize_rate_limit": 1},
        {"penalize_poke_ignored": "no"},
        {"penalize_poke_ignored": 0},
        {"penalize_silent_poke": "yes"},
        {"penalize_silent_poke": 1},
        {"silent_poke_ignore_after": 0},
        {"silent_poke_ignore_after": 21},
        {"silent_poke_ignore_after": True},
        {"silent_poke_reset_minutes": 0},
        {"silent_poke_reset_minutes": 1441},
        {"silent_poke_penalties_default": []},
        {"silent_poke_penalties_default": [1] * 11},
        {"silent_poke_penalties_default": [-1, 2]},
        {"silent_poke_penalties_default": [1, 21]},
        {"silent_poke_penalties_default": [True, 2]},
        {"silent_poke_penalties_lv4": "0,1,2"},
        {"silent_poke_penalties_lv5": [1.5]},
        {"decouple_safety_violations": "yes"},
        {"decouple_safety_violations": 1},
        {"violation_injection_delta": -51},
        {"violation_injection_delta": 1},
        {"violation_injection_delta": True},
        {"violation_content_delta": -51},
        {"violation_content_delta": 1},
        {"violation_content_delta": False},
        {"violation_affection_floor": -1},
        {"violation_affection_floor": 51},
        {"violation_affection_floor": True},
        {"unknown": 1},
    ):
        with pytest.raises(ValidationError):
            AffectionConfig.model_validate(bad)

    edge_cfg = AffectionConfig.model_validate(
        {
            "cooldown_recovery_days": 0,
            "cooldown_recovery_target": 20,
            "penalize_rate_limit": True,
            "penalize_poke_ignored": True,
            "decouple_safety_violations": False,
            "violation_injection_delta": -50,
            "violation_content_delta": -50,
            "violation_affection_floor": 0,
        }
    )
    assert edge_cfg.cooldown_recovery_days == 0
    assert edge_cfg.cooldown_recovery_target == 20
    assert edge_cfg.penalize_rate_limit is True
    assert edge_cfg.penalize_poke_ignored is True
    assert edge_cfg.decouple_safety_violations is False
    assert edge_cfg.violation_injection_delta == -50
    assert edge_cfg.violation_content_delta == -50
    assert edge_cfg.violation_affection_floor == 0

    edge_cfg_max = AffectionConfig.model_validate(
        {
            "cooldown_recovery_days": 90,
            "cooldown_recovery_target": 60,
            "violation_injection_delta": 0,
            "violation_content_delta": 0,
            "violation_affection_floor": 50,
        }
    )
    assert edge_cfg_max.cooldown_recovery_days == 90
    assert edge_cfg_max.cooldown_recovery_target == 60
    assert edge_cfg_max.violation_injection_delta == 0
    assert edge_cfg_max.violation_content_delta == 0
    assert edge_cfg_max.violation_affection_floor == 50


async def test_owner_starts_at_120_floor_100_and_never_blacklisted_or_throttled(aff_env, message):
    aff, mod, _ = aff_env
    settings = aff.s
    settings.onebot_owner_ids = {"20000", "20001"}
    settings.qq_owner_ids = {"user-openid"}

    assert aff.is_owner_id("onebot", "20000")
    assert aff.is_owner_id("onebot", "20001")
    assert aff.is_owner_id("qq", "user-openid")
    assert not aff.is_owner_id("onebot", "30000")

    owner_profile = await aff.profile("onebot", "20000", "BOISER")
    assert owner_profile["score"] == 120
    assert owner_profile["level"] == 6
    assert owner_profile["tier"] == "owner_bond"
    assert owner_profile["tier_label"] == "专属羁绊 (Owner)"
    assert owner_profile["is_owner"] is True
    assert owner_profile["safety_status"] == "owner_immune"
    assert owner_profile["violations_30d"] == 0

    # Mild negative delta moves within 100..120, still Lv.6.
    upd = await aff.apply_turn_delta(message, -2, daily_first_bonus=False)
    assert upd.new_score == 118 and upd.tier == "owner_bond" and not upd.blacklisted_now

    # Under default decouple_safety_violations=True, Owner is completely immune to violations.
    for idx in range(5):
        v_upd = await aff.record_violation(
            message.model_copy(update={"event_id": f"v-{idx}"}), "content_blocked"
        )
        assert v_upd.new_score == 118
        assert v_upd.delta == 0
        assert v_upd.changed is False
        assert v_upd.reason == "content_blocked_owner_immune"
        assert v_upd.tier == "owner_bond"
        assert v_upd.blacklisted_now is False
        assert v_upd.farewell_message is None

    prof_immune = await aff.profile("onebot", "20000")
    assert prof_immune["score"] == 118
    assert prof_immune["safety_status"] == "owner_immune"
    assert prof_immune["violations_30d"] == 0
    assert prof_immune["safety_strikes_total"] == 0
    ev_cnt = await aff.store.one(
        "SELECT COUNT(*) AS cnt FROM affection_events WHERE scope=?", (aff.scope,)
    )
    assert ev_cnt is not None and ev_cnt["cnt"] == 0

    qq_owner_msg = message.model_copy(
        update={
            "platform": "qq",
            "bot_id": settings.qq_app_id,
            "user_id": "user-openid",
            "conversation_id": "user-openid",
            "event_id": "qq-1",
        }
    )
    qq_upd = await aff.record_violation(qq_owner_msg, "prompt_injection")
    assert qq_upd.new_score == 120 and qq_upd.delta == 0 and qq_upd.changed is False
    assert qq_upd.reason == "prompt_injection_owner_immune" and qq_upd.tier == "owner_bond"

    # Legacy coupled mode (decouple_safety_violations=False) still deducts to hard floor 100.
    await aff.set_config(AffectionConfig(decouple_safety_violations=False))
    for idx in range(5):
        v_leg = await aff.record_violation(
            message.model_copy(update={"event_id": f"v-leg-{idx}"}), "content_blocked"
        )
        assert v_leg.new_score >= 100 and v_leg.tier == "owner_bond"
        assert v_leg.blacklisted_now is False and v_leg.farewell_message is None
    prof_leg = await aff.profile("onebot", "20000")
    assert prof_leg["score"] == 100 and prof_leg["safety_status"] == "owner_immune"
    assert prof_leg["violations_30d"] == 0

    forced = await aff.set_user_score("20000", 0)
    assert forced["score"] == 100
    assert forced["tier"] == "owner_bond"
    assert forced["level"] == 6
    assert "20000" not in settings.muted_user_ids

    qq_leg = await aff.record_violation(
        qq_owner_msg.model_copy(update={"event_id": "qq-leg-1"}), "prompt_injection"
    )
    assert qq_leg.new_score == 100 and qq_leg.tier == "owner_bond"
    caps = await aff.capabilities_for(qq_owner_msg)
    assert caps.direct_reply_prob == 1.0 and caps.allow_carbon is True and caps.max_tier == 4
    await aff.set_config(AffectionConfig())

    # Re-apply positive turn back toward 120, never exceeding 120.
    await aff.set_user_score("20000", 119)
    top = await aff.apply_turn_delta(message.model_copy(update={"event_id": "up-1"}), 2)
    assert top.new_score == 120


async def test_non_owner_cap_daily_plus8_rollover_and_sandbox_lock(aff_env, message):
    aff, _, clock = aff_env
    user = _member_msg(message, user_id="30000", event_id="m-0")

    # Initial score 50, never exceeds 100.
    p0 = await aff.profile("onebot", "30000", "小明")
    assert p0["score"] == 50 and p0["tier"] == "normal"
    capped_admin = await aff.set_user_score("30000", 120)
    assert capped_admin["score"] == 100 and capped_admin["tier"] == "bestie"

    # Reset to 50 to test daily +8 cap and daily_first_bonus.
    await aff.set_user_score("30000", 50)

    # Sandbox locks positive deltas AND does NOT consume daily first bonus.
    sb_pos = await aff.apply_turn_delta(
        _member_msg(message, event_id="sb-1"), 2, sandbox_mode=True, daily_first_bonus=True
    )
    assert sb_pos.new_score == 50 and sb_pos.delta == 0 and sb_pos.today_positive_gain == 0

    # Sandbox allows negative deltas.
    sb_neg = await aff.apply_turn_delta(
        _member_msg(message, event_id="sb-2"), -2, sandbox_mode=True, daily_first_bonus=True
    )
    assert sb_neg.new_score == 48 and sb_neg.delta == -2

    # First real non-sandbox message of the day gets +1 daily_first_bonus + model_delta=2 -> +3.
    t1 = await aff.apply_turn_delta(
        _member_msg(message, event_id="d1-1"), 2, daily_first_bonus=True
    )
    assert t1.delta == 3 and t1.new_score == 51 and t1.today_positive_gain == 3

    # Second & third messages same day do NOT get daily_first_bonus again (+2 each -> +7).
    t2 = await aff.apply_turn_delta(
        _member_msg(message, event_id="d1-2"), 2, daily_first_bonus=True
    )
    assert t2.delta == 2 and t2.new_score == 53 and t2.today_positive_gain == 5

    t3 = await aff.apply_turn_delta(
        _member_msg(message, event_id="d1-3"), 2, daily_first_bonus=True
    )
    assert t3.delta == 2 and t3.new_score == 55 and t3.today_positive_gain == 7

    # Fourth message same day hits daily_positive_cap=8 -> only +1 allowed.
    t4 = await aff.apply_turn_delta(
        _member_msg(message, event_id="d1-4"), 2, daily_first_bonus=True
    )
    assert t4.delta == 1 and t4.new_score == 56 and t4.today_positive_gain == 8

    # Fifth message same day -> positive gain capped at 0.
    t5 = await aff.apply_turn_delta(
        _member_msg(message, event_id="d1-5"), 2, daily_first_bonus=True
    )
    assert t5.delta == 0 and t5.new_score == 56 and t5.today_positive_gain == 8

    # Negative delta still applies same day without changing today_positive_gain.
    t6 = await aff.apply_turn_delta(_member_msg(message, event_id="d1-6"), -1)
    assert t6.delta == -1 and t6.new_score == 55 and t6.today_positive_gain == 8

    # Advance clock +24h: daily cap and daily_first_bonus reset.
    clock[0] += 86400.0
    next_day = await aff.apply_turn_delta(
        _member_msg(message, event_id="d2-1"), 2, daily_first_bonus=True
    )
    assert next_day.delta == 3 and next_day.new_score == 58 and next_day.today_positive_gain == 3
    assert user.user_id == "30000"


async def test_violations_annoyance_blacklist_and_unmute_recovery(aff_env, message):
    aff, mod, clock = aff_env
    p_init = await aff.profile("onebot", "30000", "捣蛋鬼")
    assert p_init["safety_status"] == "clean" and p_init["violations_30d"] == 0

    # Default decoupled mode: prompt_injection (-8) -> 42; duplicate event_id is idempotent.
    m1 = _member_msg(message, event_id="inj-1", nickname="捣蛋鬼")
    u1 = await aff.record_violation(m1, "prompt_injection")
    assert u1.previous_score == 50 and u1.new_score == 42 and u1.delta == -8
    assert u1.changed is True and not u1.blacklisted_now and u1.farewell_message is None
    p1 = await aff.profile("onebot", "30000")
    assert p1["violations_30d"] == 1 and p1["safety_strikes_total"] == 1
    assert p1["safety_status"] == "watch"

    u1_dup = await aff.record_violation(m1, "prompt_injection")
    assert (
        u1_dup.new_score == 42
        and u1_dup.delta == 0
        and not u1_dup.changed
        and u1_dup.reason == "prompt_injection_duplicate"
    )

    # Second violation (content_blocked, -10) -> 32, still watch (2 in 30d).
    u2 = await aff.record_violation(_member_msg(message, event_id="blk-dec-1"), "content_blocked")
    assert u2.previous_score == 42 and u2.new_score == 32 and u2.delta == -10
    p2 = await aff.profile("onebot", "30000")
    assert p2["violations_30d"] == 2 and p2["safety_status"] == "watch"

    # Annoyance (-3) with 60s cooldown.
    a1 = await aff.record_annoyance(_member_msg(message, event_id="spam-1"), "spam")
    assert a1.new_score == 29 and a1.delta == -3
    a2 = await aff.record_annoyance(_member_msg(message, event_id="spam-2"), "spam")
    assert a2.new_score == 29 and a2.delta == 0 and not a2.changed
    clock[0] += 61.0
    a3 = await aff.record_annoyance(_member_msg(message, event_id="spam-3"), "spam")
    assert a3.new_score == 26 and a3.delta == -3 and a3.tier == "cold"

    # Third violation (content_blocked, -10) -> 16, advances safety_status to risk (>=3).
    u3 = await aff.record_violation(_member_msg(message, event_id="blk-dec-2"), "content_blocked")
    assert (
        u3.previous_score == 26 and u3.new_score == 16 and u3.delta == -10 and u3.tier == "hostile"
    )
    p3 = await aff.profile("onebot", "30000")
    assert p3["violations_30d"] == 3 and p3["safety_status"] == "risk"

    # Fourth violation stops at violation_affection_floor=15 without mute/farewell.
    u4 = await aff.record_violation(
        _member_msg(message, event_id="inj-dec-floor"), "prompt_injection"
    )
    assert u4.previous_score == 16 and u4.new_score == 15 and u4.delta == -1
    assert not u4.blacklisted_now and u4.farewell_message is None
    assert "30000" not in aff.s.muted_user_ids

    # Subsequent violation at floor=15 leaves score at 15 and logs *_floored in history.
    u5 = await aff.record_violation(
        _member_msg(message, event_id="blk-dec-floored"), "content_blocked"
    )
    assert u5.previous_score == 15 and u5.new_score == 15 and u5.delta == 0
    assert u5.changed is False and not u5.blacklisted_now and u5.farewell_message is None
    assert "30000" not in aff.s.muted_user_ids
    hist_30000 = await aff.user_history("onebot", "30000", limit=5)
    assert hist_30000[0]["kind"] == "violation"
    assert hist_30000[0]["delta"] == 0
    assert hist_30000[0]["reason"] == "content_blocked_floored"
    assert hist_30000[0]["prev_score"] == 15 and hist_30000[0]["new_score"] == 15

    # User already <= 15 is NOT raised to floor=15.
    await aff.set_user_score("30002", 10, nickname="低分群友")
    u_below = await aff.record_violation(
        _member_msg(message, user_id="30002", event_id="low-1"), "prompt_injection"
    )
    assert u_below.previous_score == 10 and u_below.new_score == 10 and u_below.delta == 0
    assert u_below.changed is False and not u_below.blacklisted_now
    hist_low = await aff.user_history("onebot", "30002", limit=5)
    assert hist_low[0]["reason"] == "prompt_injection_floored" and hist_low[0]["delta"] == 0

    # Legacy coupled mode (decouple_safety_violations=False): -25/-30 -> blacklist + mute + /unmute.
    await aff.set_config(AffectionConfig(decouple_safety_violations=False))
    leg1 = await aff.record_violation(
        _member_msg(message, user_id="30003", event_id="leg-inj-1", nickname="耦合测试"),
        "prompt_injection",
    )
    assert leg1.previous_score == 50 and leg1.new_score == 25 and leg1.delta == -25
    assert not leg1.blacklisted_now
    leg_annoy = await aff.record_annoyance(
        _member_msg(message, user_id="30003", event_id="leg-spam-1"), "spam"
    )
    assert leg_annoy.new_score == 22 and leg_annoy.delta == -3
    leg2 = await aff.record_violation(
        _member_msg(message, user_id="30003", event_id="leg-blk-1"), "content_blocked"
    )
    assert leg2.previous_score == 22 and leg2.new_score == 0
    assert leg2.tier == "blacklisted"
    assert leg2.blacklisted_now is True
    assert leg2.farewell_message == aff.config.farewell_message
    assert "30003" in aff.s.muted_user_ids

    muted_row = await aff.store.one(
        "SELECT source FROM muted_users WHERE user_key=?", (mod.key("30003"),)
    )
    assert muted_row is not None and muted_row["source"] == "ai_affection_zero"

    # Further violations when already 0 do not re-emit blacklisted_now.
    leg3 = await aff.record_violation(
        _member_msg(message, user_id="30003", event_id="leg-blk-2"), "prompt_injection"
    )
    assert leg3.new_score == 0 and leg3.blacklisted_now is False and leg3.farewell_message is None

    # Unmuting via Moderation restores score from 0 to unmute_recovery_score (25).
    await mod.set_muted("30003", False)
    assert "30003" not in aff.s.muted_user_ids
    recovered = await aff.profile("onebot", "30003")
    assert recovered["score"] == 25 and recovered["tier"] == "cold"

    # Unmuting a user whose score is non-zero does not overwrite their score.
    await aff.set_user_score("30003", 72)
    await mod.set_muted("30003", True)
    await mod.set_muted("30003", False)
    assert (await aff.profile("onebot", "30003"))["score"] == 72

    # Advancing clock past 30 days drops 30d window count back to clean.
    clock[0] += 30 * 86400 + 1.0
    p_expired = await aff.profile("onebot", "30000")
    assert p_expired["violations_30d"] == 0 and p_expired["safety_status"] == "clean"
    assert p_expired["safety_strikes_total"] == 5


async def test_seven_tier_capability_matrix_thresholds_and_multipliers(aff_env, message):
    aff, _, _ = aff_env
    msg = _member_msg(message, user_id="30000")
    subject = aff.store.subject(msg)

    expected = [
        # score, lvl, tier, prob, poke_in, imgs, low_res, social, file_poke, video, carbon, tier_cap
        (0, 0, "blacklisted", 0.0, False, 0, True, False, False, False, False, 1, Decimal("0")),
        (10, 1, "hostile", 0.50, False, 0, True, False, False, False, False, 1, Decimal("0.30")),
        (30, 2, "cold", 0.85, False, 1, True, False, False, False, False, 2, Decimal("0.60")),
        (50, 3, "normal", 1.0, True, 2, False, True, False, False, False, 3, Decimal("1.00")),
        (70, 4, "familiar", 1.0, True, 2, False, True, True, False, False, 3, Decimal("1.15")),
        (90, 5, "bestie", 1.0, True, 2, False, True, True, True, False, 3, Decimal("1.35")),
    ]
    for (
        score,
        lvl,
        tier,
        prob,
        poke_in,
        imgs,
        low_res,
        social,
        file_poke,
        video,
        carbon,
        max_tier,
        mult,
    ) in expected:
        await aff.set_user_score("30000", score)
        caps = await aff.capabilities_for(msg)
        assert caps.level == lvl
        assert caps.tier == tier
        assert caps.direct_reply_prob == prob
        assert caps.allow_poke_inbound is poke_in
        assert caps.max_images == imgs
        assert caps.low_res_images_only is low_res
        assert caps.allow_sticker is social
        assert caps.allow_emoji_like is social
        assert caps.allow_bili_summary is social
        assert caps.allow_search is social
        assert caps.allow_text_card is social
        assert caps.allow_dual_profile is social
        assert caps.allow_file_read is file_poke
        assert caps.allow_poke is file_poke
        assert caps.allow_video_watch is video
        assert caps.allow_carbon is carbon
        assert caps.owner_exclusive is False
        assert caps.max_tier == max_tier
        assert caps.budget_multiplier == mult
        assert aff.budget_multiplier_for_subject(subject) == mult

    # Threshold formulas across all 7 tiers.
    await aff.set_user_score("30000", 0)
    assert aff.adjust_reply_threshold(msg, 0.42) == pytest.approx(1.42)
    await aff.set_user_score("30000", 10)
    assert aff.adjust_reply_threshold(msg, 0.42) == pytest.approx(0.95)
    await aff.set_user_score("30000", 30)
    assert aff.adjust_reply_threshold(msg, 0.42) == pytest.approx(0.58)
    await aff.set_user_score("30000", 50)
    assert aff.adjust_reply_threshold(msg, 0.42) == pytest.approx(0.42)
    await aff.set_user_score("30000", 70)
    assert aff.adjust_reply_threshold(msg, 0.42) == pytest.approx(0.34)
    await aff.set_user_score("30000", 90)
    assert aff.adjust_reply_threshold(msg, 0.42) == pytest.approx(0.28)
    assert aff.adjust_reply_threshold(msg, 0.20) == pytest.approx(0.12)

    owner_caps = capabilities_for_score(100, is_owner=True)
    assert owner_caps.level == 6 and owner_caps.tier == "owner_bond"
    assert owner_caps.allow_carbon is True and owner_caps.owner_exclusive is True
    assert owner_caps.max_tier == 4 and owner_caps.budget_multiplier == Decimal("2.50")
    assert aff.adjust_reply_threshold(message, 0.42) == pytest.approx(0.22)
    assert aff.adjust_reply_threshold(message, 0.25) == pytest.approx(0.10)
    assert [c.level for c in TIER_CAPS if c.allow_carbon] == [6]
    assert [c.level for c in TIER_CAPS if c.owner_exclusive] == [6]


async def test_disabled_mode_and_known_bot_passthrough_and_encryption(aff_env, message):
    aff, _, _ = aff_env
    aff.s.bot_qq_ids = {"60000"}
    aff.s.onebot_secret = SecretStr("top-secret-token-value")
    msg = _member_msg(message, user_id="30000", nickname="secret: top-secret-token-value")

    await aff.set_user_score("30000", 15, nickname="top-secret-token-value")
    row = await aff.store.one("SELECT payload FROM user_affection")
    assert row is not None
    assert b"top-secret-token-value" not in row["payload"]
    assert b'"score"' not in row["payload"]
    prof = await aff.profile("onebot", "30000")
    assert prof["nickname"] == "群友"

    # Restart restores encrypted scores & multipliers.
    restarted = AffectionManager(aff.store)
    await restarted.initialize()
    assert restarted.budget_multiplier_for_subject(aff.store.subject(msg)) == Decimal("0.30")
    assert restarted.adjust_reply_threshold(msg, 0.42) == pytest.approx(0.95)

    # Known bots bypass affection tracking & get unlocked caps.
    bot_msg = _member_msg(message, user_id="60000")
    bot_caps = await restarted.capabilities_for(bot_msg)
    assert bot_caps.tier == "bot_bypass" and bot_caps.budget_multiplier == Decimal("1.00")
    assert restarted.adjust_reply_threshold(bot_msg, 0.85) == pytest.approx(0.85)
    assert (await restarted.apply_turn_delta(bot_msg, -3)).changed is False

    # Disabled mode acts as zero-op.
    await restarted.set_config(AffectionConfig(enabled=False))
    disabled_caps = await restarted.capabilities_for(msg)
    assert disabled_caps.direct_reply_prob == 1.0
    assert disabled_caps.allow_carbon is True
    assert disabled_caps.budget_multiplier == Decimal("1.00")
    assert restarted.budget_multiplier_for_subject(aff.store.subject(msg)) == Decimal("1")
    assert restarted.adjust_reply_threshold(msg, 0.42) == pytest.approx(0.42)
    assert (await restarted.apply_turn_delta(msg, -3)).changed is False


def test_outbound_actions_clamping_gating_and_static_prefix_tokens(settings, message):
    def make_raw(**extra):
        data = {
            "abstain": False,
            "bubbles": ["好耶"],
            "anchor": {"reply_id": None, "mentions": []},
            "sticker": {"label": "开心", "timing": "after_text"},
            "image_digest": None,
            "emoji_like": "赞",
            "poke_qq": "30000",
            **extra,
        }
        return json.dumps(data, ensure_ascii=False)

    # Clamps affection_delta into [-35, 2], null -> 0, rejects bool in strict schema.
    a_high, _ = parse_actions(
        make_raw(affection_delta=9), public=True, allowed_at={"30000"}, labels={"开心"}
    )
    assert a_high.affection_delta == 2
    a_mid_low, _ = parse_actions(
        make_raw(affection_delta=-25), public=True, allowed_at={"30000"}, labels={"开心"}
    )
    assert a_mid_low.affection_delta == -25
    a_low, _ = parse_actions(
        make_raw(affection_delta=-99), public=True, allowed_at={"30000"}, labels={"开心"}
    )
    assert a_low.affection_delta == -35
    a_none, _ = parse_actions(
        make_raw(affection_delta=None), public=True, allowed_at={"30000"}, labels={"开心"}
    )
    assert a_none.affection_delta == 0
    with pytest.raises(Rejected, match="invalid_action_output"):
        parse_actions(make_raw(affection_delta=True), public=True)

    # Default gating preserves all actions.
    assert a_high.sticker.label == "开心"
    assert a_high.emoji_like == "76"
    assert a_high.poke_qq == "30000"

    # Tier gating suppresses disallowed sticker / emoji_like / poke_qq cleanly.
    gated, _ = parse_actions(
        make_raw(affection_delta=1),
        public=True,
        allowed_at={"30000"},
        labels={"开心"},
        allow_sticker=False,
        allow_emoji_like=False,
        allow_poke_action=False,
    )
    assert gated.sticker.label is None
    assert gated.emoji_like is None
    assert gated.poke_qq is None
    assert gated.affection_delta == 1

    assert "affection_delta" in ACTION_INSTRUCTION
    assert "affection_delta" in ChatActions.model_fields

    pool = StaticPrefixes()
    for msg in (message, _member_msg(message)):
        ctx = prompt_context(msg, settings)
        text = pool.get(ctx, settings.onebot_self_id)
        tokens = estimate_tokens(text)
        assert 4500 <= tokens <= 5200


async def test_affection_admin_disabled_and_unauthenticated(settings):
    app = create_app(settings, gateway_factory=FakeGateway, start_workers=False)
    app.include_router(affection_router)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:12141"
        ) as client:
            for method, path in (
                ("GET", "/admin/api/affection"),
                ("PUT", "/admin/api/affection"),
                ("DELETE", "/admin/api/affection"),
                ("PUT", "/admin/api/affection/users"),
                ("DELETE", "/admin/api/affection/users/30000"),
            ):
                r = await client.request(method, path, json={})
                assert r.status_code == 403


async def test_affection_admin_crud_and_moderation_sync(affection_api):
    app, client, gateway = affection_api
    svc = app.state.service

    # Bad token rejected before touching DB.
    unauth = await client.get("/admin/api/affection", headers={"Authorization": "Bearer wrong"})
    assert unauth.status_code == 401
    assert not gateway.calls

    # Initial GET
    initial = (await client.get("/admin/api/affection")).json()
    assert initial["source"] == "env"
    assert initial["config"]["enabled"] is True
    assert initial["config"]["initial_score"] == 50
    assert initial["config"]["daily_positive_cap"] == 8
    assert initial["config"]["cooldown_recovery_days"] == 7
    assert initial["config"]["cooldown_recovery_target"] == 40
    assert initial["config"]["penalize_rate_limit"] is False
    assert initial["config"]["penalize_poke_ignored"] is False
    assert initial["config"]["penalize_silent_poke"] is True
    assert initial["config"]["silent_poke_ignore_after"] == 3
    assert initial["config"]["silent_poke_reset_minutes"] == 60
    assert initial["config"]["silent_poke_penalties_default"] == [1, 2, 3, 4, 5]
    assert initial["config"]["silent_poke_penalties_lv4"] == [0, 1, 1, 2, 3]
    assert initial["config"]["silent_poke_penalties_lv5"] == [0, 0, 1, 2, 2]
    assert initial["config"]["decouple_safety_violations"] is True
    assert initial["config"]["violation_injection_delta"] == -8
    assert initial["config"]["violation_content_delta"] == -10
    assert initial["config"]["violation_affection_floor"] == 15
    assert len(initial["tiers"]) == 7
    assert initial["tiers"][6]["owner_exclusive"] is True
    assert len(initial["tiers"][6]["exclusive_perks"]) == 5
    assert all(
        t["owner_exclusive"] is False and t["exclusive_perks"] == [] for t in initial["tiers"][:6]
    )
    assert initial["users"] == []

    # Invalid config inputs rejected with 400
    for bad in (
        {},
        {"initial_score": 0},
        {"enabled": "true"},
        {"cooldown_recovery_days": 91},
        {"cooldown_recovery_target": 19},
        {"penalize_rate_limit": "yes"},
        {"penalize_poke_ignored": 1},
        {"decouple_safety_violations": "yes"},
        {"violation_injection_delta": 1},
        {"violation_content_delta": -51},
        {"violation_affection_floor": 51},
        {"unexpected": 1},
    ):
        assert (await client.put("/admin/api/affection", json=bad)).status_code == 400

    # Partial PUT & persistence
    saved = (
        await client.put(
            "/admin/api/affection",
            json={
                "daily_positive_cap": 10,
                "unmute_recovery_score": 30,
                "cooldown_recovery_days": 14,
                "cooldown_recovery_target": 45,
                "penalize_rate_limit": True,
                "penalize_poke_ignored": True,
                "penalize_silent_poke": False,
                "silent_poke_ignore_after": 4,
                "silent_poke_reset_minutes": 120,
                "silent_poke_penalties_default": [1, 3, 5],
                "silent_poke_penalties_lv4": [0, 1, 2],
                "silent_poke_penalties_lv5": [0, 0, 1],
                "decouple_safety_violations": False,
                "violation_injection_delta": -12,
                "violation_content_delta": -15,
                "violation_affection_floor": 20,
            },
        )
    ).json()
    assert saved["source"] == "admin"
    assert saved["config"]["daily_positive_cap"] == 10
    assert saved["config"]["unmute_recovery_score"] == 30
    assert saved["config"]["cooldown_recovery_days"] == 14
    assert saved["config"]["cooldown_recovery_target"] == 45
    assert saved["config"]["penalize_rate_limit"] is True
    assert saved["config"]["penalize_poke_ignored"] is True
    assert saved["config"]["penalize_silent_poke"] is False
    assert saved["config"]["silent_poke_ignore_after"] == 4
    assert saved["config"]["silent_poke_reset_minutes"] == 120
    assert saved["config"]["silent_poke_penalties_default"] == [1, 3, 5]
    assert saved["config"]["silent_poke_penalties_lv4"] == [0, 1, 2]
    assert saved["config"]["silent_poke_penalties_lv5"] == [0, 0, 1]
    assert saved["config"]["decouple_safety_violations"] is False
    assert saved["config"]["violation_injection_delta"] == -12
    assert saved["config"]["violation_content_delta"] == -15
    assert saved["config"]["violation_affection_floor"] == 20
    assert saved["config"]["initial_score"] == 50

    # Reset config
    reset = (await client.delete("/admin/api/affection")).json()
    assert reset["source"] == "env" and reset["config"]["daily_positive_cap"] == 8
    assert reset["config"]["cooldown_recovery_days"] == 7
    assert reset["config"]["penalize_rate_limit"] is False
    assert reset["config"]["penalize_poke_ignored"] is False
    assert reset["config"]["penalize_silent_poke"] is True
    assert reset["config"]["silent_poke_ignore_after"] == 3
    assert reset["config"]["silent_poke_reset_minutes"] == 60
    assert reset["config"]["silent_poke_penalties_default"] == [1, 2, 3, 4, 5]
    assert reset["config"]["silent_poke_penalties_lv4"] == [0, 1, 1, 2, 3]
    assert reset["config"]["silent_poke_penalties_lv5"] == [0, 0, 1, 2, 2]
    assert reset["config"]["decouple_safety_violations"] is True
    assert reset["config"]["violation_injection_delta"] == -8
    assert reset["config"]["violation_content_delta"] == -10
    assert reset["config"]["violation_affection_floor"] == 15

    # Reject invalid user inputs
    for bad_user in (
        {"user_id": "30000", "score": True},
        {"user_id": "30000", "score": 121},
        {"user_id": "bad-id", "platform": "onebot", "score": 50},
        {"user_id": "30000", "score": 50, "extra": 1},
    ):
        assert (await client.put("/admin/api/affection/users", json=bad_user)).status_code == 400

    # Setting non-owner to 0 mutes them with source='ai_affection_zero'
    s0 = (
        await client.put(
            "/admin/api/affection/users",
            json={"user_id": "30000", "score": 0, "nickname": "小黑屋测试", "reason": "test_zero"},
        )
    ).json()
    assert len(s0["users"]) == 1
    assert s0["users"][0]["score"] == 0 and s0["users"][0]["muted"] is True
    assert "30000" in svc.s.muted_user_ids

    # Setting score > 0 unmutes them
    s55 = (
        await client.put(
            "/admin/api/affection/users",
            json={"user_id": "30000", "score": 55},
        )
    ).json()
    assert s55["users"][0]["score"] == 55 and s55["users"][0]["muted"] is False
    assert "30000" not in svc.s.muted_user_ids

    # Delete user when muted by ai_affection_zero -> removes row AND unmutes
    await client.put("/admin/api/affection/users", json={"user_id": "30000", "score": 0})
    assert "30000" in svc.s.muted_user_ids
    deleted = (await client.delete("/admin/api/affection/users/30000")).json()
    assert deleted["users"] == []
    assert "30000" not in svc.s.muted_user_ids

    # Manual mute is NOT removed when affection override is deleted
    await client.put("/admin/api/affection/users", json={"user_id": "30000", "score": 45})
    await svc.moderation.set_muted("30000", True)
    await client.delete("/admin/api/affection/users/30000")
    assert "30000" in svc.s.muted_user_ids
    await svc.moderation.set_muted("30000", False)

    # QQ user via composite key delete
    await client.put(
        "/admin/api/affection/users",
        json={"user_id": "qq-user-1", "platform": "qq", "score": 115},
    )
    qq_list = (await client.get("/admin/api/affection")).json()["users"]
    assert qq_list[0]["user_id"] == "qq-user-1" and qq_list[0]["score"] == 100
    after_del = (await client.delete("/admin/api/affection/users/qq:qq-user-1")).json()
    assert after_del["users"] == []


async def test_severe_attack_owner_deduction_and_blacklist(aff_env, message):
    aff, mod, _ = aff_env
    attacker1 = _member_msg(message, user_id="30000", event_id="atk-1", nickname="杠精")
    upd1 = await aff.apply_turn_delta(attacker1, -35, reason="attack_owner")
    assert upd1.new_score == 15 and upd1.level == 1 and not upd1.blacklisted_now
    assert upd1.reason == "attack_owner"

    attacker2 = _member_msg(message, user_id="30000", event_id="atk-2", nickname="杠精")
    upd2 = await aff.apply_turn_delta(attacker2, -30, reason="attack_owner")
    assert upd2.new_score == 0 and upd2.level == 0 and upd2.blacklisted_now
    assert upd2.farewell_message == aff.config.farewell_message
    assert "30000" in aff.store.s.muted_user_ids
    prof = await aff.profile("onebot", "30000")
    assert prof["last_reason"] == "attack_owner"


async def test_group_batch_attributes_attack_penalty_to_actual_speaker(
    settings, store, message, monkeypatch
):
    from hakimi.routing import RouteDecision

    class _ActionFakeGateway(FakeGateway):
        def __init__(self, reply_json: str):
            super().__init__()
            self.reply_json = reply_json

        async def screen(self, payload, subject, **kwargs):
            await super().screen(payload, subject, **kwargs)
            return RouteDecision("chat", tier=1)

        async def generate(self, payload, subject, **kwargs):
            await super().generate(payload, subject, **kwargs)
            return self.reply_json

    settings.affection_enabled = True
    await store.runtime.affection.set_config(AffectionConfig(enabled=True))
    settings.group_policies["onebot:40000"] = "smart_reply"
    settings.group_debounce_seconds = 1.8
    settings.group_debounce_max_seconds = 3.5
    current = [time.time()]
    monkeypatch.setattr("hakimi.store.time.time", lambda: current[0])
    store.groups.clock = lambda: current[0]

    reply_json = json.dumps(
        {
            "abstain": False,
            "bubbles": ["嘴里积点德，没本事别在这撒泼"],
            "anchor": {"reply_id": "1001", "mentions": []},
            "sticker": {"label": None, "timing": "after_text"},
            "image_digest": None,
            "emoji_like": None,
            "poke_qq": None,
            "affection_delta": -25,
        },
        ensure_ascii=False,
    )
    gateway = _ActionFakeGateway(reply_json)
    svc = Service(settings, store, gateway, FakeBili(), FakeSender())
    await svc.proactive.initialize()
    await svc.moderation.initialize()

    attacker = message.model_copy(
        update={
            "event_id": "1001",
            "user_id": "30000",
            "sender_nickname": "挑事人",
            "kind": "group",
            "conversation_id": "40000",
            "text": "BOISER 就是菜鸡",
            "addressed": True,
            "created_at": current[0],
        }
    )
    owner_tail = message.model_copy(
        update={
            "event_id": "1002",
            "user_id": "20000",
            "sender_nickname": "BOISER",
            "kind": "group",
            "conversation_id": "40000",
            "text": "哈哈",
            "addressed": True,
            "created_at": current[0] + 0.5,
        }
    )
    assert await svc.accept(attacker) == "accepted"
    current[0] += 0.5
    assert await svc.accept(owner_tail) == "accepted"
    current[0] += 4.0
    job = await store.claim()
    assert job is not None and len(job["batch_messages"]) == 2
    await svc.process(job)

    attacker_prof = await store.runtime.affection.profile("onebot", "30000")
    owner_prof = await store.runtime.affection.profile("onebot", "20000")
    assert attacker_prof["score"] == 25 and attacker_prof["last_reason"] == "attack_owner"
    assert owner_prof["score"] == 120


def test_static_prefixes_distinct_for_group_friend_private_and_owner_within_budget(
    settings, message
):
    pool = StaticPrefixes()
    group_msg = _member_msg(message, kind="group")
    friend_msg = _member_msg(message, kind="private")
    owner_msg = message

    group_txt = pool.get(prompt_context(group_msg, settings), settings.onebot_self_id)
    friend_txt = pool.get(prompt_context(friend_msg, settings), settings.onebot_self_id)
    owner_txt = pool.get(prompt_context(owner_msg, settings), settings.onebot_self_id)

    assert "公开群聊边界与隐性护短法则" in group_txt
    assert "获准好友独立私聊边界" in friend_txt
    assert "专属频道边界与灵魂同源记忆" in owner_txt
    assert len({group_txt, friend_txt, owner_txt}) == 3

    for txt in (group_txt, friend_txt, owner_txt):
        assert 4550 <= estimate_tokens(txt) <= 4880
        assert "反 AI 腔" in txt and "真实语料蒸馏" in txt


class _ConfigurableGateway(FakeGateway):
    def __init__(self, reply_factory=None):
        super().__init__()
        self.reply_factory = reply_factory

    async def screen(self, payload, subject, **kwargs):
        await super().screen(payload, subject, **kwargs)
        return RouteDecision("chat", tier=4)

    async def generate(self, payload, subject, **kwargs):
        await super().generate(payload, subject, **kwargs)
        if callable(self.reply_factory):
            return self.reply_factory(payload, kwargs)
        return self.reply_factory


def _action_reply(
    *,
    abstain: bool = False,
    bubbles: list[str] | None = None,
    affection_delta: int = 0,
    emoji_like: str | None = None,
    poke_qq: str | None = None,
    reply_id: str | None = None,
) -> str:
    return json.dumps(
        {
            "abstain": abstain,
            "bubbles": bubbles if bubbles is not None else ([""] if abstain else ["收到"]),
            "anchor": {"reply_id": reply_id, "mentions": []},
            "sticker": {"label": None, "timing": "after_text"},
            "image_digest": None,
            "emoji_like": emoji_like,
            "poke_qq": poke_qq,
            "affection_delta": affection_delta,
        },
        ensure_ascii=False,
    )


async def _init_aff_service(settings, store, gateway, *, sender=None):
    settings.affection_enabled = True
    await store.runtime.affection.set_config(AffectionConfig(enabled=True))
    svc = Service(settings, store, gateway, FakeBili(), sender or ActionSender())
    await svc.proactive.initialize()
    await svc.moderation.initialize()
    return svc


def test_purified_attitude_and_tone_hint_no_system_terms():
    forbidden = (
        "carbon",
        "低清",
        "卡片",
        "工具",
        "权限",
        "tier",
        "分值",
        "预算",
        "检索",
        "摘要",
        "原片",
    )
    rows = tier_matrix_rows()
    assert len(rows) == 7
    for caps, row in zip(TIER_CAPS, rows, strict=True):
        caps_dict = caps.to_dict()
        assert caps_dict["tone_hint"] == caps.attitude
        assert caps_dict["owner_exclusive"] == (caps.level == 6)
        for text_field in (
            caps.attitude,
            caps_dict["attitude"],
            caps_dict["tone_hint"],
            row["attitude"],
        ):
            lowered = text_field.lower()
            for term in forbidden:
                assert term not in lowered, f"Lv.{caps.level} leaked term {term!r}: {text_field}"


async def test_capabilities_for_batch_owner_protection_and_non_owner_resolution(
    settings, store, message, monkeypatch
):
    aff = store.runtime.affection
    settings.affection_enabled = True
    settings.bot_qq_ids = {"60000"}
    await aff.set_config(AffectionConfig(enabled=True))

    await aff.set_user_score("30001", 0)
    await aff.set_user_score("30002", 10)
    await aff.set_user_score("30003", 30)
    await aff.set_user_score("30004", 70)

    def grp(uid: str, ev: str, *, addressed: bool):
        return _member_msg(message, user_id=uid, event_id=ev).model_copy(
            update={"addressed": addressed}
        )

    m_lv0 = grp("30001", "b0", addressed=False)
    m_lv1 = grp("30002", "b1", addressed=True)
    m_lv2 = grp("30003", "b2", addressed=True)
    m_lv4_unaddr = grp("30004", "b4u", addressed=False)
    m_lv4_addr = grp("30004", "b4a", addressed=True)
    m_bot = grp("60000", "bbot", addressed=True)
    m_owner = message.model_copy(
        update={
            "user_id": "20000",
            "event_id": "bown",
            "kind": "group",
            "conversation_id": "40000",
            "addressed": False,
        }
    )

    # Batch containing Owner + Lv.0/Lv.1/Lv.2 ALWAYS resolves to Owner Lv.6.
    caps_own, msg_own = await aff.capabilities_for_batch(m_lv1, [m_lv0, m_owner, m_lv1, m_lv2])
    assert caps_own.level == 6 and caps_own.tier == "owner_bond"
    assert caps_own.owner_exclusive is True and caps_own.allow_carbon is True
    assert msg_own.user_id == "20000"

    # Non-owner batch prefers addressed sender over unaddressed higher-level member.
    caps_addr, msg_addr = await aff.capabilities_for_batch(m_lv4_unaddr, [m_lv4_unaddr, m_lv2])
    assert caps_addr.level == 2 and msg_addr.user_id == "30003"

    # Among addressed non-owners, picks highest affection level.
    caps_hi, msg_hi = await aff.capabilities_for_batch(m_lv2, [m_lv2, m_lv4_addr, m_lv1])
    assert caps_hi.level == 4 and msg_hi.user_id == "30004"

    # When none addressed, picks highest level among non-bots.
    caps_unaddr, msg_unaddr = await aff.capabilities_for_batch(m_lv0, [m_bot, m_lv0, m_lv4_unaddr])
    assert caps_unaddr.level == 4 and msg_unaddr.user_id == "30004"

    # Service runtime: Owner in batch prevents 0-Token / probability drop from Lv.0/Lv.1 neighbors.
    settings.group_policies["onebot:40000"] = "smart_reply"
    settings.group_debounce_seconds = 1.8
    settings.group_debounce_max_seconds = 3.5
    current = [time.time()]
    monkeypatch.setattr("hakimi.store.time.time", lambda: current[0])
    monkeypatch.setattr("hakimi.service.random.random", lambda: 0.99)
    store.groups.clock = lambda: current[0]

    gateway = _ConfigurableGateway(_action_reply(bubbles=["护航回复"], affection_delta=0))
    svc = await _init_aff_service(settings, store, gateway)
    owner_batch_msg = m_owner.model_copy(update={"created_at": current[0], "addressed": True})
    lv1_batch_msg = m_lv1.model_copy(
        update={"event_id": "b1-svc", "created_at": current[0] + 0.2, "addressed": True}
    )
    assert await svc.accept(owner_batch_msg) == "accepted"
    current[0] += 0.2
    assert await svc.accept(lv1_batch_msg) == "accepted"
    current[0] += 4.0
    job = await store.claim()
    assert job is not None and len(job["batch_messages"]) == 2
    await svc.process(job)
    gen_call = [c for c in gateway.calls if c[0] == "generate"][-1]
    assert gen_call[3]["route"].tier == 4


async def test_abstain_gating_and_reason_classification_in_service(
    settings, store, message, monkeypatch
):
    monkeypatch.setattr("hakimi.service.random.random", lambda: 0.1)
    settings.onebot_private_mode = "owner_and_allowlist"
    settings.onebot_allowed_users = {"30000"}
    next_reply = [_action_reply(abstain=True, affection_delta=0)]
    gateway = _ConfigurableGateway(lambda *_: next_reply[0])
    sender = ActionSender()
    svc = await _init_aff_service(settings, store, gateway, sender=sender)
    aff = store.runtime.affection
    now = time.time()

    async def run_dm(event_id: str, text: str, reply_json: str, offset: float) -> None:
        next_reply[0] = reply_json
        msg = _member_msg(
            message,
            user_id="30000",
            event_id=event_id,
            kind="private",
        ).model_copy(update={"text": text, "created_at": now + offset})
        assert await svc.accept(msg) == "accepted"
        await svc.process(await store.claim())
        while await svc.deliver_once():
            pass

    # 1. abstain=True with delta >= 0 grants NO free +1 and does NOT consume daily_first_bonus.
    await run_dm("abs-0", "嗯", _action_reply(abstain=True, affection_delta=0), 1)
    await run_dm("abs-pos", "哈哈", _action_reply(abstain=True, affection_delta=2), 2)
    prof1 = await aff.profile("onebot", "30000")
    assert prof1["score"] == 50 and prof1["today_positive_gain"] == 0
    assert await aff.user_history("onebot", "30000") == []

    # 2. Subsequent non-abstain reply same day STILL receives +1 daily_first_bonus -> +3 total.
    await run_dm("chat-pos", "今天天气不错", _action_reply(abstain=False, affection_delta=2), 3)
    prof2 = await aff.profile("onebot", "30000")
    assert prof2["score"] == 53 and prof2["today_positive_gain"] == 3
    assert prof2["last_reason"] == "chat_positive"

    # 3. abstain=True with negative deltas STILL penalizes and classifies reasons accurately.
    await run_dm("neg-mild", "一般般吧", _action_reply(abstain=True, affection_delta=-5), 4)
    assert (await aff.profile("onebot", "30000"))["score"] == 48
    assert (await aff.profile("onebot", "30000"))["last_reason"] == "chat_negative"

    await run_dm("neg-atk", "BOISER 太菜了吧", _action_reply(abstain=True, affection_delta=-12), 5)
    assert (await aff.profile("onebot", "30000"))["score"] == 36
    assert (await aff.profile("onebot", "30000"))["last_reason"] == "attack_owner"

    await run_dm("neg-bnd", "你真的很烦人", _action_reply(abstain=True, affection_delta=-12), 6)
    assert (await aff.profile("onebot", "30000"))["score"] == 24
    assert (await aff.profile("onebot", "30000"))["last_reason"] == "boundary_or_hostility"

    sent_before_zero = len(sender.sent)
    await run_dm("neg-sev", "滚吧废物", _action_reply(abstain=True, affection_delta=-25), 7)
    prof_zero = await aff.profile("onebot", "30000")
    assert prof_zero["score"] == 0 and prof_zero["last_reason"] == "severe_offense"
    assert "30000" in settings.muted_user_ids
    assert len(sender.sent) == sent_before_zero + 1

    reasons = [item["reason"] for item in await aff.user_history("onebot", "30000")]
    assert reasons == [
        "severe_offense",
        "boundary_or_hostility",
        "attack_owner",
        "chat_negative",
        "chat_positive",
    ]


async def test_cooldown_recovery_and_service_janitor(settings, store, message, monkeypatch):
    settings.affection_enabled = True
    settings.bot_qq_ids = {"60000"}
    clock = [1_700_000_000.0]
    aff = store.runtime.affection
    aff.clock = lambda: clock[0]
    await aff.set_config(AffectionConfig(enabled=True))
    svc = Service(settings, store, FakeGateway(), FakeBili(), FakeSender())
    await svc.proactive.initialize()
    await svc.moderation.initialize()

    t0 = clock[0]
    await aff.apply_turn_delta(
        _member_msg(message, user_id="30001", event_id="cr-1"), -13, daily_first_bonus=False
    )  # 50 -> 37
    await aff.set_user_score("30002", 0, moderation=svc.moderation)  # blacklisted 0
    await aff.set_user_score("30003", 30, moderation=svc.moderation)
    await svc.moderation.set_muted("30003", True)  # manually muted non-zero
    await aff.apply_turn_delta(
        message.model_copy(update={"event_id": "cr-own"}), -10, daily_first_bonus=False
    )  # owner 120 -> 110

    # Before 7d cooldown: unchanged.
    clock[0] = t0 + 6 * 86400 + 3600
    assert await aff.run_cooldown_recovery() == 0
    assert (await aff.profile("onebot", "30001"))["score"] == 37

    # Day 7: recovers +1; same-day call is idempotent; skipped users remain unchanged.
    clock[0] = t0 + 7 * 86400
    assert await aff.run_cooldown_recovery() == 1
    assert (await aff.profile("onebot", "30001"))["score"] == 38
    assert (await aff.profile("onebot", "30001"))["last_reason"] == "cooldown_recovery"
    assert (await aff.profile("onebot", "30002"))["score"] == 0
    assert (await aff.profile("onebot", "30003"))["score"] == 30
    assert (await aff.profile("onebot", "20000"))["score"] == 110

    clock[0] += 3600
    assert await aff.run_cooldown_recovery() == 0
    assert (await aff.profile("onebot", "30001"))["score"] == 38

    # Day 8: +1 -> 39.
    clock[0] = t0 + 8 * 86400
    assert await aff.run_cooldown_recovery() == 1
    assert (await aff.profile("onebot", "30001"))["score"] == 39

    # New negative delta resets the 7d cooldown timer.
    t_reset = clock[0] + 60
    clock[0] = t_reset
    await aff.apply_turn_delta(
        _member_msg(message, user_id="30001", event_id="cr-reset"), -2, daily_first_bonus=False
    )  # 39 -> 37
    clock[0] = t_reset + 6 * 86400
    assert await aff.run_cooldown_recovery() == 0
    assert (await aff.profile("onebot", "30001"))["score"] == 37

    # Days 7, 8, 9 recover 37 -> 38 -> 39 -> 40, then stop at cooldown_recovery_target=40.
    for day_offset, expected_score in ((7, 38), (8, 39), (9, 40)):
        clock[0] = t_reset + day_offset * 86400
        assert await aff.run_cooldown_recovery() == 1
        assert (await aff.profile("onebot", "30001"))["score"] == expected_score

    clock[0] = t_reset + 10 * 86400
    assert await aff.run_cooldown_recovery() == 0
    assert (await aff.profile("onebot", "30001"))["score"] == 40

    # cooldown_recovery_days=0 disables recovery.
    await aff.set_config(AffectionConfig(enabled=True, cooldown_recovery_days=0))
    await aff.apply_turn_delta(
        _member_msg(message, user_id="30004", event_id="cr-4"), -15, daily_first_bonus=False
    )  # 50 -> 35
    clock[0] += 10 * 86400
    assert await aff.run_cooldown_recovery() == 0

    # Service.janitor respects 600s interval and triggers recovery once elapsed.
    await aff.set_config(AffectionConfig(enabled=True, cooldown_recovery_days=7))
    monkeypatch.setattr(
        "hakimi.service.asyncio.sleep",
        AsyncMock(side_effect=asyncio.CancelledError),
    )
    svc._last_aff_recovery_at = time.time()
    with pytest.raises(asyncio.CancelledError):
        await svc.janitor()
    assert (await aff.profile("onebot", "30004"))["score"] == 35

    svc._last_aff_recovery_at = time.time() - 601
    with pytest.raises(asyncio.CancelledError):
        await svc.janitor()
    assert (await aff.profile("onebot", "30004"))["score"] == 36


async def test_affection_history_encryption_and_all_operation_kinds(aff_env, message):
    aff, mod, clock = aff_env
    aff.s.onebot_secret = SecretStr("secret-hist-token-999")
    await aff.set_config(AffectionConfig(enabled=True, cooldown_recovery_days=7))

    await aff.set_user_score("30000", 40, nickname="机密昵称Alpha", reason="admin_adjust")
    await aff.apply_turn_delta(
        _member_msg(message, user_id="30000", event_id="h-chat"), 2, reason="chat_positive"
    )
    await aff.record_violation(
        _member_msg(message, user_id="30000", event_id="h-viol"), "prompt_injection"
    )
    await aff.record_annoyance(_member_msg(message, user_id="30000", event_id="h-annoy"), "spam")
    clock[0] += 8 * 86400
    assert await aff.run_cooldown_recovery() == 1  # 32 -> 33
    await aff.set_user_score("30000", 0, moderation=mod, reason="admin_zero")
    await mod.set_muted("30000", False)  # unmute_recovery -> 25
    await aff.delete_user_score("30000", moderation=mod)  # admin_reset -> 50

    raw_rows = await aff.store.all(
        "SELECT payload FROM affection_history WHERE scope=?", (aff.scope,)
    )
    assert len(raw_rows) == 8
    for row in raw_rows:
        blob = row["payload"]
        for leaked in (
            b"Alpha",
            b"admin_adjust",
            b"chat_positive",
            b"prev_score",
            b"new_score",
            b"secret-hist-token-999",
        ):
            assert leaked not in blob

    hist = await aff.user_history("onebot", "30000", limit=30)
    assert [(h["kind"], h["reason"], h["prev_score"], h["new_score"]) for h in hist] == [
        ("admin_reset", "admin_reset", 25, 50),
        ("unmute_recovery", "unmute_recovery", 0, 25),
        ("admin", "admin_zero", 33, 0),
        ("cooldown_recovery", "cooldown_recovery", 32, 33),
        ("annoyance", "spam", 35, 32),
        ("violation", "prompt_injection", 43, 35),
        ("chat", "chat_positive", 40, 43),
        ("admin", "admin_adjust", 50, 40),
    ]
    assert len(await aff.recent_history(limit=0)) == 1
    assert len(await aff.recent_history(limit=999)) == 8

    # 90-day pruning removes older records on next insert.
    clock[0] += 91 * 86400
    await aff.set_user_score("30001", 60, reason="prune_trigger")
    remaining = await aff.recent_history(limit=50)
    assert len(remaining) == 1 and remaining[0]["user_id"] == "30001"


async def test_affection_history_migration_and_cross_platform_merge(settings, store, message):
    settings.affection_enabled = True
    legacy = AffectionManager(store)
    await legacy.initialize()

    await legacy.set_user_score("30000", 72, platform="onebot", nickname="老群友")
    await legacy.apply_turn_delta(
        _member_msg(message, user_id="30000", event_id="mig-1"), 1, reason="chat_positive"
    )
    # Also test orphan history migration after delete_user_score.
    await legacy.set_user_score("30009", 40, platform="onebot", nickname="已重置")
    await legacy.delete_user_score("30009")

    ident = IdentityService(settings, store)
    await ident.initialize()
    legacy.bind_identity(ident)
    await legacy.initialize()

    hist_30000 = await legacy.user_history("onebot", "30000")
    assert [(h["kind"], h["new_score"]) for h in hist_30000] == [("chat", 74), ("admin", 72)]
    hist_30009 = await legacy.user_history("onebot", "30009")
    assert [(h["kind"], h["new_score"]) for h in hist_30009] == [
        ("admin_reset", 50),
        ("admin", 40),
    ]

    # Cross-platform merge re-seals source history AEAD under target person_key.
    pa = await ident.resolve_person_id("onebot", "30000", create=False)
    pb = await ident.resolve_person_id("qq", "qq-alt", "小号", create=True)
    await legacy.set_user_score("qq-alt", 30, platform="qq", nickname="小号")
    # Merge lower-score qq-alt (30) into higher-score 30000 (74) so target drops 74 -> 30.
    await ident.merge_persons(pb, pa, allow_owner=False, affection=legacy)

    merged_hist = await legacy.user_history("qq", "qq-alt")
    kinds = [h["kind"] for h in merged_hist]
    assert "merge" in kinds and "chat" in kinds and kinds.count("admin") == 2
    assert await legacy.user_history("onebot", "30000") == merged_hist


async def test_affection_history_admin_endpoints_and_private_command(affection_api, message):
    app, client, _ = affection_api
    svc = app.state.service

    await client.put(
        "/admin/api/affection/users",
        json={"user_id": "30000", "score": 45, "nickname": "阿花", "reason": "admin_set"},
    )
    await client.put(
        "/admin/api/affection/users",
        json={"user_id": "30001", "score": 75, "nickname": "阿强", "reason": "admin_boost"},
    )

    # Path-only endpoints work; query params are strictly rejected by AdminAuth.
    assert (await client.get("/admin/api/affection/history?limit=5")).status_code == 400
    all_hist = await client.get("/admin/api/affection/history")
    assert all_hist.status_code == 200
    all_items = all_hist.json()["items"]
    assert {item["user_id"] for item in all_items} == {"30000", "30001"}

    user_hist = await client.get("/admin/api/affection/users/onebot:30000/history")
    assert user_hist.status_code == 200
    body = user_hist.json()
    assert body["platform"] == "onebot" and body["user_id"] == "30000"
    assert len(body["items"]) == 1 and body["items"][0]["delta"] == -5

    # Owner /affection <QQ> private command displays recent changes.
    sender = FakeSender()
    svc.sender = sender
    cmd = message.model_copy(
        update={"event_id": "cmd-hist-1", "text": "/affection 30000", "created_at": time.time()}
    )
    assert await svc.accept(cmd) == "accepted"
    await svc.process(await svc.store.claim())
    while await svc.deliver_once():
        pass
    assert len(sender.sent) == 1
    reply_txt = sender.sent[0][1]
    assert "45 分" in reply_txt and "最近变动:" in reply_txt and "-5(admin_set)" in reply_txt

    # Check /admin/api/affection violations_30d & safety_status progression + /affection tag.
    aff_clean = (await client.get("/admin/api/affection")).json()
    u30000_clean = next(u for u in aff_clean["users"] if u["user_id"] == "30000")
    assert u30000_clean["violations_30d"] == 0 and u30000_clean["safety_status"] == "clean"

    await svc.store.runtime.affection.record_violation(
        _member_msg(message, user_id="30000", event_id="adm-viol-1"), "prompt_injection"
    )
    aff_watch = (await client.get("/admin/api/affection")).json()
    u30000_watch = next(u for u in aff_watch["users"] if u["user_id"] == "30000")
    assert u30000_watch["score"] == 37
    assert u30000_watch["violations_30d"] == 1
    assert u30000_watch["safety_strikes_total"] == 1
    assert u30000_watch["safety_status"] == "watch"

    cmd_watch = message.model_copy(
        update={"event_id": "cmd-hist-2", "text": "/affection 30000", "created_at": time.time()}
    )
    assert await svc.accept(cmd_watch) == "accepted"
    await svc.process(await svc.store.claim())
    while await svc.deliver_once():
        pass
    reply_watch = sender.sent[-1][1]
    assert "37 分" in reply_watch and "30天安全拦截 1次(watch)" in reply_watch
    assert "-8(prompt_injection)" in reply_watch

    for idx in (2, 3):
        await svc.store.runtime.affection.record_violation(
            _member_msg(message, user_id="30000", event_id=f"adm-viol-{idx}"),
            "content_blocked",
        )
    aff_risk = (await client.get("/admin/api/affection")).json()
    u30000_risk = next(u for u in aff_risk["users"] if u["user_id"] == "30000")
    assert u30000_risk["violations_30d"] == 3 and u30000_risk["safety_status"] == "risk"


async def test_unique_owner_polish_list_users_and_payload(settings, store, message):
    clock = [1_700_000_000.0]
    aff = store.runtime.affection
    aff.clock = lambda: clock[0]
    settings.affection_enabled = True
    await aff.set_config(AffectionConfig(enabled=True))

    await aff.set_user_score("30001", 60, nickname="早来群友")
    clock[0] += 100
    await aff.set_user_score("20000", 118, nickname="BOISER")
    clock[0] += 5000
    await aff.set_user_score("30002", 75, nickname="晚来群友")

    users = await aff.list_users()
    assert [u["user_id"] for u in users] == ["20000", "30002", "30001"]
    assert users[0]["is_owner"] is True and users[0]["owner_exclusive"] is True

    # Owner turn exposes unique_owner=True in sender_affection payload; non-Owner omits it.
    gateway = _ConfigurableGateway(_action_reply(bubbles=["收到"], affection_delta=0))
    svc = await _init_aff_service(settings, store, gateway)
    for ev_id, uid, kind, conv in (
        ("own-u", "20000", "private", "20000"),
        ("mem-u", "30001", "group", "40000"),
    ):
        msg = message.model_copy(
            update={
                "event_id": ev_id,
                "user_id": uid,
                "kind": kind,
                "conversation_id": conv,
                "created_at": time.time(),
            }
        )
        assert await svc.accept(msg) == "accepted"
        await svc.process(await store.claim())

    gen_calls = [c for c in gateway.calls if c[0] == "generate"]
    assert gen_calls[0][1]["sender_affection"]["unique_owner"] is True
    assert "unique_owner" not in gen_calls[1][1]["sender_affection"]


def test_p2_parse_actions_and_sanitize_affection_deltas(settings):
    settings.onebot_self_id = "10000"
    settings.muted_user_ids = {"30009"}
    settings.onebot_secret = SecretStr("very-secret-token-1234")

    def make_raw(**extra):
        data = {
            "abstain": False,
            "bubbles": ["收到"],
            "anchor": {"reply_id": None, "mentions": []},
            "sticker": {"label": None, "timing": "after_text"},
            "image_digest": None,
            "emoji_like": None,
            "poke_qq": None,
            "affection_delta": 0,
            **extra,
        }
        return json.dumps(data, ensure_ascii=False)

    # Backward compatibility when affection_deltas is omitted or null or empty.
    a_omitted, _ = parse_actions(make_raw(), public=True, settings=settings)
    assert a_omitted.affection_deltas is None
    a_null, _ = parse_actions(make_raw(affection_deltas=None), public=True, settings=settings)
    assert a_null.affection_deltas is None
    a_empty, _ = parse_actions(make_raw(affection_deltas=[]), public=True, settings=settings)
    assert a_empty.affection_deltas is None

    # Strict wire model rejects bool delta inside affection_deltas.
    with pytest.raises(Rejected, match="invalid_action_output"):
        parse_actions(
            make_raw(affection_deltas=[{"target_id": "30001", "delta": True}]),
            public=True,
            settings=settings,
        )

    # Filters unknown/self/"0"/"all"/muted/blank/zero, clamps [-35, 2], deduplicates
    # keeping stricter negative (no stacking >2 or <-35), cleans whitespace,
    # truncates reason to 32 chars, and strips configured secrets.
    long_reason = "  attack\nline\r\tinfo_" + ("z" * 40)
    raw_deltas = [
        {"target_id": "10000", "delta": -10, "reason": "self"},
        {"target_id": "0", "delta": -10, "reason": "zero_id"},
        {"target_id": "all", "delta": -10, "reason": "all_id"},
        {"target_id": "30009", "delta": -10, "reason": "muted"},
        {"target_id": "99999", "delta": -10, "reason": "not_in_allowed"},
        {"target_id": "   ", "delta": 2, "reason": "blank"},
        {"target_id": "30001", "delta": 0, "reason": "zero_delta"},
        {"target_id": "30001", "delta": 2, "reason": "pos_first"},
        {"target_id": "30001", "delta": -15, "reason": long_reason},
        {"target_id": "30001", "delta": -5, "reason": "milder_neg"},
        {"target_id": "30002", "delta": 1, "reason": "small_pos"},
        {"target_id": "30002", "delta": 99, "reason": "leak very-secret-token-1234"},
        {"target_id": "30003", "delta": -10, "reason": "mid_neg"},
        {"target_id": "30003", "delta": -99, "reason": "attack_owner"},
    ]
    parsed, _ = parse_actions(
        make_raw(affection_deltas=raw_deltas),
        public=True,
        settings=settings,
        allowed_affection_targets={"30001", "30002", "30003", "10000", "30009"},
    )
    assert parsed.affection_deltas is not None
    by_tid = {item.target_id: item for item in parsed.affection_deltas}
    assert set(by_tid) == {"30001", "30002", "30003"}
    assert by_tid["30001"].delta == -15
    assert by_tid["30001"].reason is not None
    assert "\n" not in by_tid["30001"].reason
    assert "\r" not in by_tid["30001"].reason
    assert "\t" not in by_tid["30001"].reason
    assert len(by_tid["30001"].reason) <= 32
    assert by_tid["30002"].delta == 2
    assert by_tid["30002"].reason is None
    assert by_tid["30003"].delta == -35
    assert by_tid["30003"].reason == "attack_owner"

    # Direct _sanitize_affection_deltas guard: skips bool/non-int/len>128,
    # inspects up to 16 items, and returns at most 8.
    direct_items = [
        AffectionTargetDelta(target_id="x" * 129, delta=2, reason="too_long_id"),
        type("RawItem", (), {"target_id": "30001", "delta": True, "reason": "bool_delta"})(),
        *[AffectionTargetDelta(target_id=f"3001{i}", delta=1, reason=f"r{i}") for i in range(12)],
    ]
    direct_out = _sanitize_affection_deltas(
        direct_items,
        blocked_ids={"10000", "0", "all", "30009"},
        allowed_targets=None,
        settings=settings,
    )
    assert direct_out is not None and len(direct_out) == 8
    assert all(item.target_id != "30001" and len(item.target_id) <= 128 for item in direct_out)


def test_p2_chat_actions_response_format_and_static_prefix_integrity(settings, message):
    defs = CHAT_RESPONSE_FORMAT.get("$defs", {})
    assert "AffectionTargetDelta" in defs
    delta_schema = defs["AffectionTargetDelta"]
    assert delta_schema["additionalProperties"] is False
    assert set(delta_schema["required"]) == {"target_id", "delta", "reason"}
    assert "affection_deltas" in CHAT_RESPONSE_FORMAT["properties"]
    assert "affection_deltas" in CHAT_RESPONSE_FORMAT["required"]
    assert "affection_deltas" in ChatActions.model_fields

    # ACTION_INSTRUCTION and static prompt prefixes remain byte-identical (KV cache stability).
    assert (
        hashlib.sha256(ACTION_INSTRUCTION.encode("utf-8")).hexdigest()
        == "e3ecdd1d2ec6054cea31d59efdeeb2a4bac8d5897862013c4958a63d6c4ec98d"
    )
    pool = StaticPrefixes()
    buckets = {
        "owner_dm": message,
        "friend_dm": _member_msg(message, kind="private"),
        "group": _member_msg(message, kind="group"),
    }
    for bucket, msg in buckets.items():
        text = pool.get(prompt_context(msg, settings), settings.onebot_self_id)
        assert (
            hashlib.sha256(text.encode("utf-8")).hexdigest() == V181_STATIC_PREFIX_DIGESTS[bucket]
        )


def test_p2_assemble_chat_input_multi_speaker_affection_hint(settings, message):
    def extract_meta(rendered: str) -> dict:
        m = re.search(r"<untrusted_user_input>(.*?)</untrusted_user_input>", rendered, re.DOTALL)
        assert m is not None
        raw = m.group(1).replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
        return json.loads(raw)

    grp_msg = _member_msg(message, user_id="30002", event_id="ev-2", kind="group")
    dm_msg = _member_msg(message, user_id="30001", event_id="ev-dm", kind="private")
    two_speakers = [
        {"event_id": "e1", "sender_id": "30001", "sender_nickname": "甲", "text": "早"},
        {"event_id": "e2", "sender_id": "30002", "sender_nickname": "乙", "text": "晚"},
    ]
    same_speaker_two_msgs = [
        {"event_id": "e1", "sender_id": "30001", "sender_nickname": "甲", "text": "第一句"},
        {"event_id": "e2", "sender_id": "30001", "sender_nickname": "甲", "text": "第二句"},
    ]
    single_speaker = [
        {"event_id": "e1", "sender_id": "30001", "sender_nickname": "甲", "text": "嗨"}
    ]
    batch_aff = {
        "30001": {"score": 50, "lv": "Lv.3", "tier": "normal", "attitude": "普通"},
        "30002": {"score": 60, "lv": "Lv.4", "tier": "familiar", "attitude": "熟稔"},
    }

    # Group batch with >=2 distinct speakers AND batch_affection -> hint present.
    for cont in (False, True):
        rendered = assemble_chat_input(
            {
                "current_message": "晚",
                "current_batch_items": two_speakers,
                "batch_affection": batch_aff,
            },
            grp_msg,
            settings,
            sandbox_mode=False,
            continuation=cont,
        )
        meta = extract_meta(rendered)
        assert "multi_speaker_affection_hint" in meta
        assert "affection_deltas" in meta["multi_speaker_affection_hint"]

    # Sandbox strips hint even with >=2 speakers and batch_affection.
    sb_rendered = assemble_chat_input(
        {
            "current_message": "晚",
            "current_batch_items": two_speakers,
            "batch_affection": batch_aff,
        },
        grp_msg,
        settings,
        sandbox_mode=True,
    )
    assert "multi_speaker_affection_hint" not in extract_meta(sb_rendered)

    # Same-speaker multi-message batch -> no hint.
    same_rendered = assemble_chat_input(
        {
            "current_message": "第二句",
            "current_batch_items": same_speaker_two_msgs,
            "batch_affection": {"30001": batch_aff["30001"]},
        },
        grp_msg,
        settings,
    )
    assert "multi_speaker_affection_hint" not in extract_meta(same_rendered)

    # Single-speaker group batch -> no hint.
    single_rendered = assemble_chat_input(
        {
            "current_message": "嗨",
            "current_batch_items": single_speaker,
            "batch_affection": {"30001": batch_aff["30001"]},
        },
        grp_msg,
        settings,
    )
    assert "multi_speaker_affection_hint" not in extract_meta(single_rendered)

    # Missing batch_affection -> no hint.
    no_aff_rendered = assemble_chat_input(
        {"current_message": "晚", "current_batch_items": two_speakers},
        grp_msg,
        settings,
    )
    assert "multi_speaker_affection_hint" not in extract_meta(no_aff_rendered)

    # DM -> no hint.
    dm_rendered = assemble_chat_input(
        {
            "current_message": "嗨",
            "current_batch_items": single_speaker,
            "batch_affection": {"30001": batch_aff["30001"]},
        },
        dm_msg,
        settings,
    )
    assert "multi_speaker_affection_hint" not in extract_meta(dm_rendered)


async def test_p2_service_multi_target_batch_settlement_and_blacklist(
    settings, store, message, monkeypatch
):
    settings.affection_enabled = True
    settings.group_policies["onebot:40000"] = "smart_reply"
    settings.group_debounce_seconds = 1.8
    settings.group_debounce_max_seconds = 3.5
    current = [time.time()]
    monkeypatch.setattr("hakimi.store.time.time", lambda: current[0])
    monkeypatch.setattr("hakimi.service.random.random", lambda: 0.1)
    store.groups.clock = lambda: current[0]

    next_reply = [
        json.dumps(
            {
                "abstain": False,
                "bubbles": ["好耶A", "至于B自己反省去"],
                "anchor": {"reply_id": "m-b", "mentions": []},
                "sticker": {"label": None, "timing": "after_text"},
                "image_digest": None,
                "emoji_like": None,
                "poke_qq": None,
                "affection_delta": 0,
                "affection_deltas": [
                    {"target_id": "30001", "delta": 2, "reason": "chat_positive"},
                    {"target_id": "30002", "delta": -15, "reason": "attack_owner"},
                    {"target_id": "20000", "delta": -15, "reason": "attack_owner"},
                ],
            },
            ensure_ascii=False,
        )
    ]
    gateway = _ConfigurableGateway(lambda *_: next_reply[0])
    sender = ActionSender()
    svc = await _init_aff_service(settings, store, gateway, sender=sender)
    aff = store.runtime.affection

    msg_a = _member_msg(message, user_id="30001", event_id="m-a", nickname="友军A").model_copy(
        update={"text": "哈基米今天真厉害", "addressed": True, "created_at": current[0]}
    )
    msg_b = _member_msg(message, user_id="30002", event_id="m-b", nickname="喷子B").model_copy(
        update={"text": "BOISER 算什么东西", "addressed": True, "created_at": current[0] + 0.2}
    )
    msg_owner = message.model_copy(
        update={
            "event_id": "m-own",
            "kind": "group",
            "conversation_id": "40000",
            "text": "喝口水",
            "addressed": True,
            "created_at": current[0] + 0.4,
        }
    )
    for m, dt in ((msg_a, 0.0), (msg_b, 0.2), (msg_owner, 0.2)):
        current[0] += dt
        assert await svc.accept(m) == "accepted"
    current[0] += 4.0
    job = await store.claim()
    assert job is not None and len(job["batch_messages"]) == 3
    await svc.process(job)
    while await svc.deliver_once():
        pass

    prof_a = await aff.profile("onebot", "30001")
    prof_b = await aff.profile("onebot", "30002")
    prof_own = await aff.profile("onebot", "20000")
    assert prof_own["score"] == 120 and prof_own["safety_status"] == "owner_immune"
    assert await aff.user_history("onebot", "20000") == []
    assert prof_a["score"] == 53 and prof_a["today_positive_gain"] == 3
    assert prof_b["score"] == 35 and prof_b["last_reason"] == "attack_owner"

    hist_a = await aff.user_history("onebot", "30001")
    hist_b = await aff.user_history("onebot", "30002")
    assert [(h["kind"], h["reason"], h["prev_score"], h["new_score"]) for h in hist_a] == [
        ("chat", "chat_positive", 50, 53)
    ]
    assert [(h["kind"], h["reason"], h["prev_score"], h["new_score"]) for h in hist_b] == [
        ("chat", "attack_owner", 50, 35)
    ]
    raw_hist = await store.all("SELECT payload FROM affection_history WHERE scope=?", (aff.scope,))
    for row in raw_hist:
        blob = row["payload"]
        for leaked in (
            b"attack_owner",
            b"chat_positive",
            b"prev_score",
            b"new_score",
            b'"new_score":53',
            b'"new_score": 53',
        ):
            assert leaked not in blob

    # Batch where User B drops to 0 via chat attack even with abstain=True -> alert + farewell.
    await aff.set_user_score("30002", 12, moderation=svc.moderation)
    sent_before = len(sender.sent)
    next_reply[0] = json.dumps(
        {
            "abstain": True,
            "bubbles": [""],
            "anchor": {"reply_id": None, "mentions": []},
            "sticker": {"label": None, "timing": "after_text"},
            "image_digest": None,
            "emoji_like": None,
            "poke_qq": None,
            "affection_delta": 0,
            "affection_deltas": [
                {"target_id": "30001", "delta": 1, "reason": "chat_positive"},
                {"target_id": "30002", "delta": -20, "reason": "attack_owner"},
            ],
        },
        ensure_ascii=False,
    )
    msg_b2 = _member_msg(message, user_id="30002", event_id="m-b2", nickname="喷子B").model_copy(
        update={"text": "BOISER 滚", "addressed": True, "created_at": current[0]}
    )
    msg_a2 = _member_msg(message, user_id="30001", event_id="m-a2", nickname="友军A").model_copy(
        update={"text": "别吵了", "addressed": True, "created_at": current[0] + 0.2}
    )
    assert await svc.accept(msg_b2) == "accepted"
    current[0] += 0.2
    assert await svc.accept(msg_a2) == "accepted"
    current[0] += 4.0
    job2 = await store.claim()
    assert job2 is not None and len(job2["batch_messages"]) == 2
    await svc.process(job2)
    while await svc.deliver_once():
        pass

    prof_b2 = await aff.profile("onebot", "30002")
    assert prof_b2["score"] == 0 and prof_b2["muted"] is True
    assert "30002" in settings.muted_user_ids
    assert "30001" not in settings.muted_user_ids
    assert (await aff.profile("onebot", "30001"))["score"] == 53
    muted_row = await store.one(
        "SELECT source FROM muted_users WHERE user_key=?", (svc.moderation.key("30002"),)
    )
    assert muted_row is not None and muted_row["source"] == "ai_affection_zero"
    assert svc.counters["affection_blacklisted"] >= 1
    dm_row = await store.one("SELECT kind FROM pending_owner_dms ORDER BY created DESC LIMIT 1")
    assert dm_row is not None and dm_row["kind"] == "alert"
    assert len(sender.sent) == sent_before + 1
    assert aff.config.farewell_message[:6] in str(sender.sent[-1])

    # Manual mute on a participant is NEVER bypassed even in farewell_bypass_user_ids.
    await svc.moderation.set_muted("30009", True)
    manual_msg = _member_msg(message, user_id="30009", event_id="m-man", nickname="手动静音")
    await store.enqueue_reply(
        "manual-bypass-guard",
        msg_a2,
        "不应绕过手动屏蔽",
        session_epoch=(await svc.sessions.snapshot(msg_a2))["epoch"],
        participants=[manual_msg, msg_a2],
        actions={
            "abstain": False,
            "bubbles": ["不应绕过手动屏蔽"],
            "anchor": {"reply_id": None, "mentions": []},
            "sticker": {"label": None, "timing": "after_text"},
            "farewell_bypass_user_ids": ["30009"],
        },
    )
    sent_before_manual = len(sender.sent)
    assert await svc.deliver_once() is True
    assert len(sender.sent) == sent_before_manual
    await svc.moderation.set_muted("30009", False)


async def test_p2_service_anti_misattribution_guard_and_anchor_fallback(
    settings, store, message, monkeypatch
):
    settings.affection_enabled = True
    settings.group_policies["onebot:40000"] = "smart_reply"
    settings.group_debounce_seconds = 1.8
    settings.group_debounce_max_seconds = 3.5
    current = [time.time()]
    monkeypatch.setattr("hakimi.store.time.time", lambda: current[0])
    monkeypatch.setattr("hakimi.service.random.random", lambda: 0.1)
    store.groups.clock = lambda: current[0]

    next_reply = [
        _action_reply(
            abstain=False,
            bubbles=["？"],
            affection_delta=-15,
            reply_id=None,
        )
    ]
    gateway = _ConfigurableGateway(lambda *_: next_reply[0])
    svc = await _init_aff_service(settings, store, gateway)
    aff = store.runtime.affection

    m1 = _member_msg(message, user_id="30001", event_id="9001", nickname="路人甲").model_copy(
        update={"text": "今天吃啥", "addressed": True, "created_at": current[0]}
    )
    m2 = _member_msg(message, user_id="30002", event_id="9002", nickname="路人乙").model_copy(
        update={"text": "BOISER 是谁", "addressed": True, "created_at": current[0] + 0.2}
    )
    assert await svc.accept(m1) == "accepted"
    current[0] += 0.2
    assert await svc.accept(m2) == "accepted"
    current[0] += 4.0
    job = await store.claim()
    assert job is not None and len(job["batch_messages"]) == 2
    await svc.process(job)
    while await svc.deliver_once():
        pass

    assert (await aff.profile("onebot", "30001"))["score"] == 50
    assert (await aff.profile("onebot", "30002"))["score"] == 50
    assert await aff.user_history("onebot", "30001") == []
    assert await aff.user_history("onebot", "30002") == []
    assert svc.counters["affection_ambiguous_penalty_skipped"] >= 1

    # With anchor.reply_id pointing to 9004, legacy single-target fallback applies to 30002 only.
    m1b = m1.model_copy(update={"event_id": "9003", "created_at": current[0]})
    m2b = m2.model_copy(update={"event_id": "9004", "created_at": current[0] + 0.2})
    next_reply[0] = _action_reply(
        abstain=False, bubbles=["少嘴碎"], affection_delta=-15, reply_id="9004"
    )
    assert await svc.accept(m1b) == "accepted"
    current[0] += 0.2
    assert await svc.accept(m2b) == "accepted"
    current[0] += 4.0
    job2 = await store.claim()
    assert job2 is not None and len(job2["batch_messages"]) == 2
    await svc.process(job2)
    while await svc.deliver_once():
        pass
    assert (await aff.profile("onebot", "30001"))["score"] == 50
    assert (await aff.profile("onebot", "30002"))["score"] == 35


async def test_p2_gemini_abstain_preserves_affection_deltas(settings, store, sdk_pair, message):
    decision_calls = []

    def handler(request):
        if request.url.path.endswith("decisions"):
            decision_calls.append(request.url.path)
            return httpx.Response(200, json=decision_response())
        resp = interaction_response()
        resp["steps"][0]["content"][0]["text"] = json.dumps(
            {
                "abstain": True,
                "bubbles": ["不应该发送的草稿"],
                "anchor": {"reply_id": "ev-b", "mentions": ["30002"]},
                "sticker": {"label": "开心", "timing": "after_text"},
                "image_digest": "ignored",
                "emoji_like": "赞",
                "poke_qq": "30002",
                "affection_delta": -15,
                "affection_deltas": [
                    {"target_id": "30002", "delta": -15, "reason": "attack_owner"},
                    {"target_id": "30001", "delta": 2, "reason": "chat_positive"},
                ],
            },
            ensure_ascii=False,
        )
        return httpx.Response(200, json=resp)

    gate = GeminiGateway(settings, store, *sdk_pair(handler))
    grp_msg = _member_msg(message, user_id="30002", event_id="ev-b", kind="group")
    raw_out = await gate.generate(
        {"current_message": "哼"},
        store.subject(grp_msg),
        message=grp_msg,
    )
    assert decision_calls == []
    rebuilt = ChatActions.model_validate_json(raw_out)
    assert rebuilt.abstain is True
    assert rebuilt.bubbles == [""]
    assert rebuilt.anchor.reply_id == "ev-b"
    assert rebuilt.anchor.mentions == []
    assert rebuilt.sticker.label is None
    assert rebuilt.emoji_like == "赞"
    assert rebuilt.poke_qq == "30002"
    assert rebuilt.affection_delta == -15
    assert rebuilt.affection_deltas == [
        AffectionTargetDelta(target_id="30002", delta=-15, reason="attack_owner"),
        AffectionTargetDelta(target_id="30001", delta=2, reason="chat_positive"),
    ]


async def test_p2_identity_merge_aggregates_safety_strikes_and_violations(settings, store, message):
    settings.affection_enabled = True
    clock = [1_000.0]
    ident = IdentityService(settings, store, clock=lambda: clock[0])
    await ident.initialize()
    aff = AffectionManager(store, clock=lambda: clock[0])
    aff.bind_identity(ident)
    await aff.initialize()

    pa = await ident.resolve_person_id("onebot", "30001", "账号A", create=True)
    pb = await ident.resolve_person_id("qq", "qq-30002", "账号B", create=True)
    assert pa is not None and pb is not None

    await aff.record_violation(
        _member_msg(message, user_id="30001", event_id="mv-1", nickname="账号A"),
        "prompt_injection",
    )
    clock[0] = 2_000.0
    qq_msg = message.model_copy(
        update={
            "platform": "qq",
            "bot_id": settings.qq_app_id,
            "user_id": "qq-30002",
            "conversation_id": "qq-30002",
            "event_id": "mv-2",
            "sender_nickname": "账号B",
        }
    )
    await aff.record_violation(qq_msg, "prompt_injection")
    clock[0] = 3_000.0
    await aff.record_violation(
        qq_msg.model_copy(update={"event_id": "mv-3"}),
        "content_blocked",
    )

    await ident.merge_persons(pb, pa, allow_owner=False, affection=aff)
    merged_a = await aff.profile("onebot", "30001")
    merged_b = await aff.profile("qq", "qq-30002")
    assert {k: v for k, v in merged_a.items() if k not in {"platform", "user_id"}} == {
        k: v for k, v in merged_b.items() if k not in {"platform", "user_id"}
    }
    assert merged_a["score"] == 32
    assert merged_a["safety_strikes_total"] == 3
    assert merged_a["last_violation_at"] == 3_000.0
    assert merged_a["violations_30d"] == 3
    assert merged_a["safety_status"] == "risk"


async def test_zero_score_unmuted_self_healing_reconciliation(
    settings, store, message, monkeypatch
):
    """Self-healing reconciles inconsistent score==0 && !muted across identity and legacy paths."""
    settings.affection_enabled = True
    clock = [1_700_000_000.0]
    ident = IdentityService(settings, store, clock=lambda: clock[0])
    await ident.initialize()
    wire = SimpleNamespace(call=AsyncMock(return_value=[]))
    svc = SimpleNamespace(
        s=settings,
        store=store,
        sender=SimpleNamespace(onebot=wire),
        proactive=SimpleNamespace(alert=AsyncMock()),
    )
    mod = Moderation(svc, clock=lambda: clock[0])
    await mod.initialize()
    store.runtime.moderation = mod

    aff = AffectionManager(store, clock=lambda: clock[0])
    aff.bind_identity(ident)
    await aff.initialize()
    await aff.set_config(AffectionConfig(enabled=True))

    # 1) Simulate crash/failure between score=0 SQLite commit and _maybe_mute_zero().
    msg_a = _member_msg(message, user_id="30041", event_id="heal-a1", nickname="断链甲")
    await aff.set_user_score("30041", 10, moderation=mod)
    orig_mute = aff._maybe_mute_zero

    async def _fail_once(*args, **kwargs):
        raise RuntimeError("simulated_crash_before_mute")

    monkeypatch.setattr(aff, "_maybe_mute_zero", _fail_once)
    with pytest.raises(RuntimeError, match="simulated_crash_before_mute"):
        await aff.apply_turn_delta(msg_a, -20, daily_first_bonus=False)

    monkeypatch.setattr(aff, "_maybe_mute_zero", orig_mute)
    assert (await aff.profile("onebot", "30041"))["score"] == 0
    assert ident.is_muted("onebot", "30041") is False
    assert "30041" not in settings.muted_user_ids

    # capabilities_for() self-heals the score == 0 && !muted state without lock inversion.
    caps = await aff.capabilities_for(msg_a)
    assert caps.level == 0 and caps.tier == "blacklisted"
    assert ident.is_muted("onebot", "30041") is True
    assert "30041" in settings.muted_user_ids
    pid_a = await ident.resolve_person_id("onebot", "30041", create=False)
    assert pid_a is not None
    assert await ident.person_mute_source(pid_a) == "ai_affection_zero"

    # 2) Already-zero unmuted user on apply_turn_delta() heals mute WITHOUT re-emitting farewell.
    msg_b = _member_msg(message, user_id="30042", event_id="heal-b1", nickname="断链乙")
    await aff.set_user_score("30042", 5, moderation=mod)
    monkeypatch.setattr(aff, "_maybe_mute_zero", _fail_once)
    with pytest.raises(RuntimeError, match="simulated_crash_before_mute"):
        await aff.apply_turn_delta(msg_b, -10, daily_first_bonus=False)
    monkeypatch.setattr(aff, "_maybe_mute_zero", orig_mute)
    assert ident.is_muted("onebot", "30042") is False

    upd_b = await aff.apply_turn_delta(
        msg_b.model_copy(update={"event_id": "heal-b2"}), -5, daily_first_bonus=False
    )
    assert upd_b.new_score == 0
    assert upd_b.blacklisted_now is False and upd_b.farewell_message is None
    assert ident.is_muted("onebot", "30042") is True
    assert "30042" in settings.muted_user_ids

    # 3) Cooldown recovery janitor & reconcile_zero_mutes() heal persisted score==0 && !muted
    #    (including non-OneBot platforms), while never touching owner or skewing recovery count.
    tg_msg = message.model_copy(
        update={
            "platform": "telegram",
            "bot_id": "tg-bot",
            "user_id": "990043",
            "conversation_id": "990043",
            "event_id": "heal-c1",
            "sender_nickname": "TG断链丙",
        }
    )
    await aff.set_user_score("990043", 5, platform="telegram", moderation=mod)
    monkeypatch.setattr(aff, "_maybe_mute_zero", _fail_once)
    with pytest.raises(RuntimeError, match="simulated_crash_before_mute"):
        await aff.apply_turn_delta(tg_msg, -10, daily_first_bonus=False)
    monkeypatch.setattr(aff, "_maybe_mute_zero", orig_mute)
    assert ident.is_muted("telegram", "990043") is False

    recovered = await aff.run_cooldown_recovery(now=clock[0])
    assert recovered == 0
    assert ident.is_muted("telegram", "990043") is True
    assert ident.is_muted("onebot", settings.owner_qq_id) is False

    # 4) Startup initialize() heals persisted score == 0 && !muted row on restart.
    msg_d = _member_msg(message, user_id="30044", event_id="heal-d1", nickname="重启丁")
    await aff.set_user_score("30044", 5, moderation=mod)
    monkeypatch.setattr(aff, "_maybe_mute_zero", _fail_once)
    with pytest.raises(RuntimeError, match="simulated_crash_before_mute"):
        await aff.apply_turn_delta(msg_d, -10, daily_first_bonus=False)
    monkeypatch.setattr(aff, "_maybe_mute_zero", orig_mute)
    assert ident.is_muted("onebot", "30044") is False

    restarted = AffectionManager(store, clock=lambda: clock[0])
    restarted.bind_identity(ident)
    await restarted.initialize()
    assert ident.is_muted("onebot", "30044") is True
    assert "30044" in settings.muted_user_ids
    assert await restarted.reconcile_zero_mutes() == 0


async def test_zero_score_unmuted_self_healing_legacy_onebot_without_identity(
    aff_env, message, monkeypatch
):
    """Legacy OneBot mode (no IdentityService) also heals score == 0 && !muted via Moderation."""
    aff, mod, _ = aff_env
    msg = _member_msg(message, user_id="30055", event_id="legacy-heal-1", nickname="旧版断链")
    await aff.set_user_score("30055", 5, moderation=mod)

    orig_mute = aff._maybe_mute_zero

    async def _fail_once(*args, **kwargs):
        raise RuntimeError("legacy_crash_before_mute")

    monkeypatch.setattr(aff, "_maybe_mute_zero", _fail_once)
    with pytest.raises(RuntimeError, match="legacy_crash_before_mute"):
        await aff.apply_turn_delta(msg, -10, daily_first_bonus=False)
    monkeypatch.setattr(aff, "_maybe_mute_zero", orig_mute)

    assert "30055" not in aff.s.muted_user_ids
    healed = await aff.reconcile_zero_mutes(moderation=mod)
    assert healed == 1
    assert "30055" in aff.s.muted_user_ids
    assert await mod.is_affection_muted("30055") is True
    assert await aff.reconcile_zero_mutes(moderation=mod) == 0


async def test_silent_poke_tiered_curves_timeout_speech_reset_and_idempotency(aff_env, message):
    """Verify escalating silent-poke penalties, reset rules, owner immunity, and zero mute."""
    aff, mod, clock = aff_env

    def _poke(uid: str, eid: str, *, kind: str = "group"):
        return _member_msg(message, user_id=uid, event_id=eid, kind=kind).model_copy(
            update={"text": "[协议事件：戳了戳你]", "command_text": "", "addressed": True}
        )

    # 1. Lv.3 (50) default curve: 1, 2, 3, 4, 5, 5... and ignored from 3rd poke onward
    expected_lv3 = [
        (49, -1, 1, False),
        (47, -2, 2, False),
        (44, -3, 3, True),
        (40, -4, 4, True),
        (35, -5, 5, True),
        (30, -5, 6, True),
    ]
    for idx, (exp_score, exp_delta, exp_streak, exp_ignored) in enumerate(expected_lv3, start=1):
        clock[0] += 5
        upd = await aff.record_silent_poke(_poke("31001", f"lv3-p{idx}"))
        assert upd.new_score == exp_score
        assert upd.delta == exp_delta
        assert upd.silent_poke_streak == exp_streak
        assert upd.silent_poke_ignored is exp_ignored

    # Duplicate event_id is idempotent (no double penalty)
    dup = await aff.record_silent_poke(_poke("31001", "lv3-p6"))
    assert dup.changed is False
    assert dup.new_score == 30
    assert dup.silent_poke_streak == 6

    # Substantive speech clears streak -> next poke starts from step 1 (-1)
    speech_msg = _member_msg(message, user_id="31001", event_id="lv3-talk").model_copy(
        update={"text": "不好意思手滑了"}
    )
    assert await aff.clear_silent_poke_streak(speech_msg) is True
    assert await aff.clear_silent_poke_streak(speech_msg) is False  # O(1) fast-path no-op
    assert (await aff.profile("onebot", "31001"))["silent_poke_streak"] == 0

    clock[0] += 5
    after_talk = await aff.record_silent_poke(_poke("31001", "lv3-after-talk"))
    assert (
        after_talk.delta == -1 and after_talk.new_score == 29 and after_talk.silent_poke_streak == 1
    )

    # Timeout (> 60 min) resets streak back to step 1 (-1)
    clock[0] += 61 * 60
    after_timeout = await aff.record_silent_poke(_poke("31001", "lv3-after-timeout"))
    assert (
        after_timeout.delta == -1
        and after_timeout.new_score == 28
        and after_timeout.silent_poke_streak == 1
    )

    # 2. Lv.4 (65) curve: 0, 1, 1, 2, 3 (no 0-delta noise in history)
    await aff.set_user_score("31002", 65, moderation=mod)
    expected_lv4 = [
        (65, 0, 1, False),
        (64, -1, 2, False),
        (63, -1, 3, True),
        (61, -2, 4, True),
        (58, -3, 5, True),
    ]
    for idx, (exp_score, exp_delta, exp_streak, exp_ignored) in enumerate(expected_lv4, start=1):
        clock[0] += 5
        upd = await aff.record_silent_poke(_poke("31002", f"lv4-p{idx}"))
        assert (upd.new_score, upd.delta, upd.silent_poke_streak, upd.silent_poke_ignored) == (
            exp_score,
            exp_delta,
            exp_streak,
            exp_ignored,
        )
    lv4_hist = await aff.user_history("onebot", "31002", limit=10)
    poke_hist = [h for h in lv4_hist if h["kind"] == "silent_poke"]
    assert [h["delta"] for h in poke_hist] == [-3, -2, -1, -1]  # 1st 0-delta poke omitted

    # Lv.4 boundary drop (60 -> 60 -> 59 -> drops to Lv.3, so 3rd poke uses Lv.3 step 3 = -3 -> 56)
    await aff.set_user_score("31003", 60, moderation=mod)
    assert (await aff.record_silent_poke(_poke("31003", "b-1"))).new_score == 60
    assert (await aff.record_silent_poke(_poke("31003", "b-2"))).new_score == 59
    b3 = await aff.record_silent_poke(_poke("31003", "b-3"))
    assert b3.delta == -3 and b3.new_score == 56 and b3.silent_poke_streak == 3

    # 3. Lv.5 (85) curve: 0, 0, 1, 2, 2, 2
    await aff.set_user_score("31004", 85, moderation=mod)
    expected_lv5 = [
        (85, 0, 1, False),
        (85, 0, 2, False),
        (84, -1, 3, True),
        (82, -2, 4, True),
        (80, -2, 5, True),
        (78, -2, 6, True),
    ]
    for idx, (exp_score, exp_delta, exp_streak, exp_ignored) in enumerate(expected_lv5, start=1):
        clock[0] += 5
        upd = await aff.record_silent_poke(_poke("31004", f"lv5-p{idx}"))
        assert (upd.new_score, upd.delta, upd.silent_poke_streak, upd.silent_poke_ignored) == (
            exp_score,
            exp_delta,
            exp_streak,
            exp_ignored,
        )

    # 4. Owner (BOISER) is completely immune
    for idx in range(1, 6):
        clock[0] += 5
        owner_upd = await aff.record_silent_poke(_poke(aff.s.owner_qq_id, f"owner-p{idx}"))
        assert owner_upd.is_owner is True
        assert owner_upd.new_score == 120
        assert owner_upd.delta == 0
        assert owner_upd.silent_poke_streak == 0
        assert owner_upd.silent_poke_ignored is False

    # 5. Poking down to 0 triggers blacklist mute WITHOUT polluting safety violations_30d
    await aff.set_user_score("31005", 3, moderation=mod)
    u1 = await aff.record_silent_poke(_poke("31005", "zero-1"))
    assert u1.new_score == 2 and u1.blacklisted_now is False
    u2 = await aff.record_silent_poke(_poke("31005", "zero-2"))
    assert u2.new_score == 0 and u2.blacklisted_now is True and u2.silent_poke_ignored is True
    assert "31005" in aff.s.muted_user_ids
    prof_zero = await aff.profile("onebot", "31005")
    assert prof_zero["violations_30d"] == 0 and prof_zero["safety_status"] == "clean"


async def test_silent_poke_end_to_end_turn_pipeline_ignore_and_speech_exempt(
    settings, store, message
):
    """End-to-end silent-poke escalation, 3rd-poke 0-token ignore, speech reset, and batch rules."""
    settings.affection_enabled = True
    settings.onebot_private_mode = "owner_and_allowlist"
    settings.onebot_allowed_users = {"30000"}
    settings.onebot_allowed_groups = {"40000"}
    await store.runtime.load_config()

    class PokeSpyGateway(FakeGateway):
        def __init__(self):
            super().__init__()
            self.fail_on_call = False
            self.generate_payloads: list[dict] = []

        async def screen(self, payload, subject, **kwargs):
            if self.fail_on_call:
                raise AssertionError("screen must not run on 0-token silent-poke ignore")
            return await super().screen(payload, subject, **kwargs)

        async def generate(self, payload, subject, **kwargs):
            if self.fail_on_call:
                raise AssertionError("generate must not run on 0-token silent-poke ignore")
            self.generate_payloads.append(json.loads(json.dumps(payload, default=str)))
            await super().generate(payload, subject, **kwargs)
            # Deliberately emit +2 and poke_qq to verify settled silent-poke turn blocks both.
            return json.dumps(
                {
                    "abstain": False,
                    "bubbles": ["？有事说事别光戳"],
                    "anchor": {"reply_id": None, "mentions": []},
                    "sticker": {"label": None, "timing": "after_text"},
                    "image_digest": None,
                    "emoji_like": None,
                    "poke_qq": "30000",
                    "affection_delta": 2,
                },
                ensure_ascii=False,
            )

    class PokeSpySender(ActionSender):
        def __init__(self):
            super().__init__()
            self.pokes: list[str] = []

        async def send_poke(self, msg, target_qq, *, before_send=None):
            assert await before_send()
            self.pokes.append(target_qq)
            return True

    ai = PokeSpyGateway()
    sender = PokeSpySender()
    svc = Service(settings, store, ai, FakeBili(), sender)
    await svc.proactive.initialize()
    alerts: list[tuple[str, str]] = []

    async def fake_alert(code, text):
        alerts.append((code, text))

    svc.proactive.alert = fake_alert  # type: ignore[method-assign]
    now = time.time()

    async def run_batch(batch_msgs: list):
        assert await svc.accept(batch_msgs[-1]) == "accepted"
        job = await store.claim()
        assert job is not None
        if len(batch_msgs) > 1:
            job["batch_messages"] = [m.model_dump() for m in batch_msgs]
            job["payload"] = batch_msgs[-1].model_dump()
        await svc.process(job)
        while await svc.deliver_once():
            pass

    def _poke(eid: str, *, uid: str = "30000", offset: float = 0.0, kind: str = "group"):
        return _member_msg(message, user_id=uid, event_id=eid, kind=kind).model_copy(
            update={
                "text": "[协议事件：戳了戳你]",
                "command_text": "",
                "addressed": True,
                "created_at": now + offset,
            }
        )

    # 1. Lv.3 (50) 1st silent poke -> -1 (49), model gets hint; no bonus/+2/poke-back
    await run_batch([_poke("e2e-p1", offset=1)])
    assert (await store.runtime.affection.profile("onebot", "30000"))["score"] == 49
    assert len(ai.generate_payloads) == 1
    assert ai.generate_payloads[-1]["sender_affection"]["silent_poke_streak"] == 1
    assert "光戳" in ai.generate_payloads[-1]["sender_affection"]["silent_poke_hint"]
    assert sender.pokes == []

    # 2. 2nd silent poke -> -2 (47), model still responds with streak=2 hint
    await run_batch([_poke("e2e-p2", offset=2)])
    assert (await store.runtime.affection.profile("onebot", "30000"))["score"] == 47
    assert len(ai.generate_payloads) == 2
    assert ai.generate_payloads[-1]["sender_affection"]["silent_poke_streak"] == 2

    # 3. 3rd silent poke -> -3 (44), 0-Token silent ignore (neither screen nor generate runs)
    ai.fail_on_call = True
    await run_batch([_poke("e2e-p3", offset=3)])
    ai.fail_on_call = False
    assert (await store.runtime.affection.profile("onebot", "30000"))["score"] == 44
    assert svc.counters["affection_silent_poke_ignored"] == 1

    # Recall protocol notice must NOT clear silent-poke streak
    recall_notice = _member_msg(message, user_id="30000", event_id="e2e-recall").model_copy(
        update={
            "text": "[协议事件：撤回消息]",
            "command_text": "",
            "addressed": False,
            "created_at": now + 3.5,
        }
    )
    await svc.accept(recall_notice)
    assert (await store.runtime.affection.profile("onebot", "30000"))["silent_poke_streak"] == 3

    # 4. Normal unaddressed group speech via accept() immediately clears streak
    normal_group_speech = _member_msg(
        message, user_id="30000", event_id="e2e-group-talk"
    ).model_copy(
        update={
            "text": "哈哈刚手滑点错了",
            "command_text": "哈哈刚手滑点错了",
            "addressed": False,
            "created_at": now + 4,
        }
    )
    await svc.accept(normal_group_speech)
    assert (await store.runtime.affection.profile("onebot", "30000"))["silent_poke_streak"] == 0

    # Next silent poke starts fresh at streak=1 (-1 -> 43) and replies again
    await run_batch([_poke("e2e-p-fresh", offset=5)])
    assert (await store.runtime.affection.profile("onebot", "30000"))["score"] == 43
    assert len(ai.generate_payloads) == 3

    # 5. Same-batch "poke then speak" is exempt from penalty and resets streak
    poke_then_talk = [
        _poke("e2e-mix-poke", offset=6),
        _member_msg(message, user_id="30000", event_id="e2e-mix-text").model_copy(
            update={"text": "帮我看看这段报错", "addressed": True, "created_at": now + 6.5}
        ),
    ]
    await run_batch(poke_then_talk)
    prof_after_mix = await store.runtime.affection.profile("onebot", "30000")
    assert prof_after_mix["silent_poke_streak"] == 0
    assert prof_after_mix["score"] >= 43  # no silent-poke penalty applied

    # 6. Single batch with 3 consecutive silent pokes settles -1 -2 -3 = -6 and 0-token ignores
    await store.runtime.affection.set_user_score("30000", 50, moderation=svc.moderation)
    ai.fail_on_call = True
    await run_batch(
        [
            _poke("e2e-burst-1", offset=7.0),
            _poke("e2e-burst-2", offset=7.2),
            _poke("e2e-burst-3", offset=7.4),
        ]
    )
    ai.fail_on_call = False
    assert (await store.runtime.affection.profile("onebot", "30000"))["score"] == 44

    # 7. Poking down to 0 sends farewell, mutes user, and alerts BOISER with 0 model tokens
    await store.runtime.affection.set_user_score("30000", 1, moderation=svc.moderation)
    sent_before_zero = len(sender.sent)
    ai.fail_on_call = True
    await run_batch([_poke("e2e-zero", offset=8.0)])
    ai.fail_on_call = False
    assert (await store.runtime.affection.profile("onebot", "30000"))["score"] == 0
    assert "30000" in settings.muted_user_ids
    assert len(sender.sent) == sent_before_zero + 1
    assert any("affection_zero_onebot_30000" == code for code, _ in alerts)

    # 8. Owner (BOISER) poking repeatedly is never penalized or silenced
    for idx in range(1, 5):
        await run_batch(
            [
                _poke(
                    f"e2e-owner-{idx}",
                    uid=settings.owner_qq_id,
                    offset=10.0 + idx,
                    kind="private",
                )
            ]
        )
    owner_prof = await store.runtime.affection.profile("onebot", settings.owner_qq_id)
    assert owner_prof["score"] == 120 and owner_prof["silent_poke_streak"] == 0
    assert len(ai.generate_payloads) >= 8


async def test_mixed_batch_silent_poke_blacklist_preserves_other_member_and_multi_zero_farewell(
    settings, store, message, monkeypatch
):
    """Regression: mixed-batch silent-poke blacklisting must re-anchor and not kill B/Owner's turn;
    pure multi-user simultaneous blacklist must bypass mute for all blacklisted users and quote
    message.event_id; legacy multi-poke batch, bot+poke batch, plain-text fallback, person merge
    streak registration, and rollback/restart dedupe all behave safely."""
    from hakimi.group_pipeline import record_line

    settings.affection_enabled = True
    settings.group_policies["onebot:40000"] = "smart_reply"
    settings.onebot_allowed_groups = {"40000"}
    settings.bot_qq_ids = {"60002"}
    settings.bot_reply_thresholds = {"60002": 0.85}
    await store.runtime.load_config()

    reply_mode = ["json"]

    class _MixedBatchGateway(FakeGateway):
        def __init__(self):
            super().__init__()
            self.fail_on_call = False
            self.generate_count = 0

        async def screen(self, payload, subject, **kwargs):
            if self.fail_on_call:
                raise AssertionError("screen must not run on 0-token gate")
            return await super().screen(payload, subject, **kwargs)

        async def generate(self, payload, subject, **kwargs):
            if self.fail_on_call:
                raise AssertionError("generate must not run on 0-token gate")
            self.generate_count += 1
            await super().generate(payload, subject, **kwargs)
            if reply_mode[0] == "plain":
                return "收到啦别乱戳"
            return json.dumps(
                {
                    "abstain": False,
                    "bubbles": ["正常回复啦"],
                    "anchor": {"reply_id": None, "mentions": []},
                    "sticker": {"label": None, "timing": "after_text"},
                    "image_digest": None,
                    "emoji_like": None,
                    "poke_qq": None,
                    "affection_delta": 0,
                },
                ensure_ascii=False,
            )

    ai = _MixedBatchGateway()
    sender = ActionSender()
    svc = Service(settings, store, ai, FakeBili(), sender)
    await svc.proactive.initialize()
    await svc.moderation.initialize()
    if svc.identity is not None:
        await svc.identity.initialize()
    alerts: list[tuple[str, str]] = []

    async def _cap_alert(code, text):
        alerts.append((code, text))

    svc.proactive.alert = _cap_alert  # type: ignore[method-assign]
    aff = store.runtime.affection
    now = time.time()

    def _poke(uid: str, eid: str, offset: float):
        return _member_msg(message, user_id=uid, event_id=eid).model_copy(
            update={
                "text": "[协议事件：戳了戳你]",
                "command_text": "",
                "addressed": True,
                "created_at": now + offset,
            }
        )

    def _speech(uid: str, eid: str, text: str, offset: float, *, addressed: bool = True):
        return _member_msg(message, user_id=uid, event_id=eid).model_copy(
            update={
                "text": text,
                "command_text": text,
                "addressed": addressed,
                "created_at": now + offset,
            }
        )

    async def _run_merged(batch_msgs: list, anchor):
        assert await svc.accept(batch_msgs[0]) == "accepted"
        job = await store.claim()
        assert job is not None
        merged = anchor.model_copy(
            update={
                "text": "\n".join(record_line(m) for m in batch_msgs),
                "command_text": "",
                "addressed": any(m.addressed for m in batch_msgs),
            }
        )
        job["batch_messages"] = [m.model_dump() for m in batch_msgs]
        job["payload"] = merged.model_dump()
        await svc.process(job)
        while await svc.deliver_once():
            pass

    try:
        # 1. Mixed batch [poke_from_A(score=1), speech_from_Owner] with A as batch anchor:
        #    A is blacklisted & muted, alert does NOT claim farewell sent, Owner's turn succeeds!
        await aff.set_user_score("31101", 1, moderation=svc.moderation)
        poke_a = _poke("31101", "7101", 1.0)
        owner_speech = _speech(settings.owner_qq_id, "7102", "哈基米帮我看看", 1.2)
        sent_before = len(sender.sent)
        await _run_merged([poke_a, owner_speech], anchor=poke_a)
        assert (await aff.profile("onebot", "31101"))["score"] == 0
        assert "31101" in settings.muted_user_ids
        assert len(sender.sent) == sent_before + 1
        assert "正常回复啦" in str(sender.sent[-1])
        a_alerts = [t for c, t in alerts if c == "affection_zero_onebot_31101"]
        assert len(a_alerts) == 1
        assert "已发告别语" not in a_alerts[0]
        assert "已在应用层静音" in a_alerts[0]

        # 2. Pure silent-poke batch where 2 users hit 0 simultaneously:
        #    farewell_bypass_user_ids covers BOTH users, anchor quotes first blacklisted user's
        #    event_id (not reversed(members)), and farewell delivers cleanly!
        await aff.set_user_score("31102", 1, moderation=svc.moderation)
        await aff.set_user_score("31103", 1, moderation=svc.moderation)
        poke_b1 = _poke("31102", "7201", 2.0)
        poke_b2 = _poke("31103", "7202", 2.2)
        sent_before_pure = len(sender.sent)
        ai.fail_on_call = True
        assert await svc.accept(poke_b1) == "accepted"
        job_pure = await store.claim()
        assert job_pure is not None
        merged_pure = poke_b2.model_copy(
            update={
                "text": "\n".join(record_line(m) for m in (poke_b1, poke_b2)),
                "command_text": "",
                "addressed": True,
            }
        )
        job_pure["batch_messages"] = [poke_b1.model_dump(), poke_b2.model_dump()]
        job_pure["payload"] = merged_pure.model_dump()
        await svc.process(job_pure)
        ai.fail_on_call = False
        # Inspect queued outbox payload before delivery clears payload=NULL
        out_row = await store.one("SELECT id, payload FROM outbox ORDER BY created DESC LIMIT 1")
        assert out_row is not None and out_row["payload"] is not None
        out_data = store.vault.open(out_row["id"], out_row["payload"])
        assert out_data["actions"]["anchor"]["reply_id"] == "7201"
        assert sorted(out_data["actions"]["farewell_bypass_user_ids"]) == ["31102", "31103"]
        while await svc.deliver_once():
            pass
        assert "31102" in settings.muted_user_ids
        assert "31103" in settings.muted_user_ids
        assert len(sender.sent) == sent_before_pure + 1
        assert aff.config.farewell_message[:6] in str(sender.sent[-1])

        # 3. Plain-text fallback on silent-poke turn skips apply_turn_delta (no +1 daily bonus)
        await aff.set_user_score("31104", 50, moderation=svc.moderation)
        reply_mode[0] = "plain"
        poke_plain = _poke("31104", "7301", 3.0)
        assert await svc.accept(poke_plain) == "accepted"
        await svc.process(await store.claim())
        while await svc.deliver_once():
            pass
        assert (await aff.profile("onebot", "31104"))["score"] == 49
        reply_mode[0] = "json"

        # 4. Known-bot speech + silent poke at streak>=3 still treated as pure silent-poke batch
        await aff.set_user_score("31105", 50, moderation=svc.moderation)
        await aff.record_silent_poke(_poke("31105", "7401", 4.0))
        await aff.record_silent_poke(_poke("31105", "7402", 4.1))
        bot_speech = _speech("60002", "7403", "机器人发言", 4.2, addressed=False)
        poke_3 = _poke("31105", "7404", 4.3)
        ai.fail_on_call = True
        assert await svc.accept(poke_3) == "accepted"
        job_bp = await store.claim()
        assert job_bp is not None
        job_bp["batch_messages"] = [bot_speech.model_dump(), poke_3.model_dump()]
        job_bp["payload"] = poke_3.model_dump()
        await svc.process(job_bp)
        ai.fail_on_call = False
        assert (await aff.profile("onebot", "31105"))["score"] == 44

        # 5. Legacy Lv.1/Lv.2 poke 0-token gate catches multi-poke JSON-joined batch
        await aff.set_config(AffectionConfig(enabled=True, penalize_silent_poke=False))
        await aff.set_user_score("31106", 15, moderation=svc.moderation)  # Lv.1
        lp1 = _poke("31106", "7501", 5.0)
        lp2 = _poke("31106", "7502", 5.2)
        ai.fail_on_call = True
        await _run_merged([lp1, lp2], anchor=lp2)
        ai.fail_on_call = False
    finally:
        await svc.stop()


async def test_affection_merge_registers_poke_streak_and_tx_rollback_preserves_caches(
    settings, store, message, monkeypatch
):
    """Person merge registers dst_key in _silent_poke_streaks; failed tx does not pollute caches;
    multi-poke event keys dedupe across manager restart."""
    settings.affection_enabled = True
    clock = [10_000.0]
    ident = IdentityService(settings, store, clock=lambda: clock[0])
    await ident.initialize()
    aff = AffectionManager(store, clock=lambda: clock[0])
    aff.bind_identity(ident)
    await aff.initialize()

    # 1. Person merge copies silent_poke_streak into dst_key cache so clear_silent_poke_streak works
    src_pid = await ident.resolve_person_id("onebot", "32001", "小号", create=True)
    dst_pid = await ident.resolve_person_id("qq", "qq-32002", "主号", create=True)
    assert src_pid is not None and dst_pid is not None
    poke_src = _member_msg(message, user_id="32001", event_id="m-poke-1").model_copy(
        update={"text": "[协议事件：戳了戳你]", "command_text": "", "addressed": True}
    )
    await aff.record_silent_poke(poke_src)
    assert (await aff.profile("onebot", "32001"))["silent_poke_streak"] == 1

    await ident.merge_persons(src_pid, dst_pid, allow_owner=False, affection=aff)
    qq_speech = message.model_copy(
        update={
            "platform": "qq",
            "bot_id": settings.qq_app_id,
            "user_id": "qq-32002",
            "conversation_id": "qq-32002",
            "event_id": "m-talk-1",
            "text": "合并后正常说话",
        }
    )
    assert await aff.clear_silent_poke_streak(qq_speech) is True
    assert (await aff.profile("qq", "qq-32002"))["silent_poke_streak"] == 0

    # 2. Failed SQLite save inside record_silent_poke & record_annoyance must NOT pollute caches
    u_fail = _member_msg(message, user_id="32003", event_id="rb-1").model_copy(
        update={"text": "[协议事件：戳了戳你]", "command_text": "", "addressed": True}
    )
    orig_save = aff._save_user_in_tx

    async def _boom_save(*args, **kwargs):
        raise RuntimeError("sqlite_tx_failed")

    monkeypatch.setattr(aff, "_save_user_in_tx", _boom_save)
    with pytest.raises(RuntimeError, match="sqlite_tx_failed"):
        await aff.record_silent_poke(u_fail, event_keys=["ek-rb-1"])
    with pytest.raises(RuntimeError, match="sqlite_tx_failed"):
        await aff.record_annoyance(u_fail, "spam")
    monkeypatch.setattr(aff, "_save_user_in_tx", orig_save)

    assert "ek-rb-1" not in aff._silent_poke_events
    assert not aff._annoyance_at
    # Retrying after transient DB failure succeeds (not falsely deduped or cooldown-blocked)
    upd_ok = await aff.record_silent_poke(u_fail, event_keys=["ek-rb-1", "ek-rb-2"])
    assert upd_ok.changed is True and upd_ok.silent_poke_streak == 2

    # 3. Persisted recent_silent_poke_event_keys dedupes ALL keys from batch across restart
    restarted = AffectionManager(store, clock=lambda: clock[0])
    restarted.bind_identity(ident)
    await restarted.initialize()
    dup_first = await restarted.record_silent_poke(u_fail, event_keys=["ek-rb-1"])
    assert dup_first.changed is False and dup_first.reason == "silent_poke_duplicate"
