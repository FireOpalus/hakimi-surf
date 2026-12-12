"""Engagement feedback loop, cooldown math, and immediate ticket gating mixin."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from .models import Message
from .share_resonance_schema import _facade_attr, _safe_intent_note, _zone, log
from .social import is_verified_owner_scope
from .social_policy import DEFAULT_GROUP_COOLDOWN_SECONDS, SocialProactivePolicy
from .vector_codec import supports_kwarg
from .world_experience import SOCIAL_LOW


class _ShareResonanceEngagementMixin:
    """Audience engagement feedback ("捧场正循环"), cooldowns, and ticket enqueue gating."""

    # ------------------------------------------------------------------
    # Engagement state & cooldown math ("捧场正循环")
    # ------------------------------------------------------------------

    def effective_cooldown_seconds(
        self,
        target_scope: str,
        *,
        is_owner: bool,
        streak: int = 0,
        ignore_streak: int = 0,
    ) -> float:
        _ = target_scope
        cfg = self.config
        base = cfg.owner_base_cooldown_seconds if is_owner else cfg.group_base_cooldown_seconds
        if streak > 0:
            factor = max(cfg.min_cooldown_factor, 1.0 - 0.08 * streak)
        elif ignore_streak > 0:
            factor = min(cfg.max_cooldown_factor, 1.0 + 0.35 * ignore_streak)
        else:
            factor = 1.0
        return round(base * factor, 2)

    async def _load_engagement_tx(self, target_scope: str) -> dict[str, Any]:
        row = await self.store.one(
            "SELECT target_scope, last_shared_at, last_engaged_at, streak, ignore_streak, "
            "boost, updated_at FROM share_engagement WHERE target_scope=?",
            (target_scope,),
        )
        if row is None:
            return {
                "target_scope": target_scope,
                "last_shared_at": 0.0,
                "last_engaged_at": 0.0,
                "streak": 0,
                "ignore_streak": 0,
                "boost": 0.0,
                "updated_at": 0.0,
            }
        return {
            "target_scope": str(row["target_scope"]),
            "last_shared_at": float(row["last_shared_at"] or 0.0),
            "last_engaged_at": float(row["last_engaged_at"] or 0.0),
            "streak": int(row["streak"] or 0),
            "ignore_streak": int(row["ignore_streak"] or 0),
            "boost": float(row["boost"] or 0.0),
            "updated_at": float(row["updated_at"] or 0.0),
        }

    async def _apply_lazy_ignore_tx(self, target_scope: str, now: float) -> dict[str, Any]:
        """Lazily apply one ignore penalty if the latest proactive share went unanswered."""
        state = await self._load_engagement_tx(target_scope)
        last_shared = state["last_shared_at"]
        last_engaged = state["last_engaged_at"]
        grace_deadline = last_shared + self.config.ignore_grace_seconds
        if (
            last_shared > 0.0
            and last_engaged < last_shared
            and now >= grace_deadline
            and state["updated_at"] < grace_deadline
        ):
            next_ignore = state["ignore_streak"] + 1
            next_boost = max(
                self.config.boost_min, round(state["boost"] - self.config.boost_negative_step, 4)
            )
            await self.store.db.execute(
                "INSERT INTO share_engagement("
                "target_scope, last_shared_at, last_engaged_at, "
                "streak, ignore_streak, boost, updated_at"
                ") VALUES (?,?,?,?,?,?,?) "
                "ON CONFLICT(target_scope) DO UPDATE SET "
                "streak=0, ignore_streak=excluded.ignore_streak, boost=excluded.boost, "
                "updated_at=excluded.updated_at",
                (target_scope, last_shared, last_engaged, 0, next_ignore, next_boost, now),
            )
            state["streak"] = 0
            state["ignore_streak"] = next_ignore
            state["boost"] = next_boost
            state["updated_at"] = now
        return state

    async def record_shared(self, target_scope: str, *, now: float | None = None) -> None:
        """Record confirmed proactive delivery timestamp for cooldown & engagement tracking."""
        await self._ensure_ready()
        scope = str(target_scope or "").strip()
        if not scope:
            return
        ts = self.clock() if now is None else float(now)
        async with self.store.transaction():
            await self.store.db.execute(
                "INSERT INTO share_engagement("
                "target_scope, last_shared_at, last_engaged_at, "
                "streak, ignore_streak, boost, updated_at"
                ") VALUES (?, ?, 0.0, 0, 0, 0.0, ?) "
                "ON CONFLICT(target_scope) DO UPDATE SET "
                "last_shared_at=MAX(share_engagement.last_shared_at, excluded.last_shared_at), "
                "updated_at=MAX(share_engagement.updated_at, excluded.updated_at)",
                (scope, ts, ts),
            )

    async def check_inbound_engagement(
        self,
        target_scope: str,
        *,
        now: float | None = None,
        receipt_id: str | None = None,
    ) -> bool:
        """Atomically credit engagement when recipient replies within 15 min of a share."""
        await self._ensure_ready()
        scope = str(target_scope or "").strip()
        if not scope:
            return False
        ts = self.clock() if now is None else float(now)
        cfg = self.config

        # Fast read-only precheck avoids opening a write transaction on unrelated turns.
        async with self.store.lock:
            pre = await self._load_engagement_tx(scope)
        pre_shared = pre["last_shared_at"]
        if not (
            pre_shared > 0.0
            and pre["last_engaged_at"] < pre_shared
            and 0.0 <= (ts - pre_shared) <= cfg.engagement_window_seconds
        ):
            return False

        credited_shared_at: float | None = None
        async with self.store.transaction():
            state = await self._load_engagement_tx(scope)
            last_shared = state["last_shared_at"]
            if (
                last_shared > 0.0
                and state["last_engaged_at"] < last_shared
                and 0.0 <= (ts - last_shared) <= cfg.engagement_window_seconds
            ):
                next_streak = state["streak"] + 1
                next_boost = min(cfg.boost_max, round(state["boost"] + cfg.boost_positive_step, 4))
                next_engaged_at = max(state["last_engaged_at"], ts)
                await self.store.db.execute(
                    "INSERT INTO share_engagement("
                    "target_scope, last_shared_at, last_engaged_at, "
                    "streak, ignore_streak, boost, updated_at"
                    ") VALUES (?,?,?,?,?,?,?) "
                    "ON CONFLICT(target_scope) DO UPDATE SET "
                    "last_engaged_at=excluded.last_engaged_at, "
                    "streak=excluded.streak, "
                    "ignore_streak=0, "
                    "boost=excluded.boost, "
                    "updated_at=excluded.updated_at",
                    (scope, last_shared, next_engaged_at, next_streak, 0, next_boost, ts),
                )
                credited_shared_at = last_shared

        if credited_shared_at is None:
            return False

        ws = getattr(self.service, "world_state", None)
        exp = getattr(ws, "experience", None) if ws is not None else None
        if exp is not None and hasattr(exp, "boost_from_engagement"):
            r_key = str(receipt_id or "").strip() or self.store.vault.digest(
                "share-engage-reply", scope, round(credited_shared_at, 3)
            )
            is_owner_fn = _facade_attr("is_verified_owner_scope", is_verified_owner_scope)
            is_owner = is_owner_fn(scope, self.s, include_inactive=True)
            await exp.boost_from_engagement(
                r_key,
                now=ts,
                amount=cfg.engagement_battery_recovery,
                audience_label="owner" if is_owner else "group",
            )
        return True

    # ------------------------------------------------------------------
    # Immediate enqueue gating & ticket creation
    # ------------------------------------------------------------------

    def _speak_action_for_target(
        self, target_msg: Message, *, is_owner: bool
    ) -> tuple[str, str, str]:
        engine = getattr(self.service, "life_engine", None)
        catalog = getattr(engine, "catalog", None) if engine is not None else None
        if catalog is not None and "social.speak" in catalog.actions:
            action_name = "social.speak"
            target_module = catalog.owners.get(action_name, "social_presence")
        else:
            action_name = (
                "qq.speak" if target_msg.platform == "onebot" else f"{target_msg.platform}.speak"
            )
            target_module = (
                catalog.owners.get(action_name, "")
                if catalog is not None
                else ("qq_social" if target_msg.platform == "onebot" else target_msg.platform)
            ) or "social_presence"

        if is_owner:
            if target_module in {"social_presence", "qq_social"}:
                action_type = f"{target_module}_milestone_share"
            else:
                action_type = "speak"
        else:
            action_type = (
                "group_share" if target_module in {"social_presence", "qq_social"} else "speak"
            )
        return action_name, target_module, action_type

    async def _can_receive_now(
        self,
        target_scope: str,
        target_msg: Message,
        *,
        is_owner: bool,
        engagement: dict[str, Any],
        now: float,
    ) -> tuple[bool, str]:
        engine = getattr(self.service, "life_engine", None)
        if engine is None:
            return False, "no_life_engine"
        cfg = getattr(engine, "config", None)
        if cfg is None or not cfg.enabled:
            return False, "engine_disabled"
        if not getattr(cfg, "resonance_enabled", True):
            return False, "resonance_disabled"

        runtime = getattr(self.store, "runtime", None)
        if runtime is not None:
            if runtime.is_resting(now):
                return False, "sleeping"
            if runtime.day_rest_end(now):
                return False, "day_rest"

        zone_fn = _facade_attr("_zone", _zone)
        local_dt = datetime.fromtimestamp(now, zone_fn(self.s.bot_timezone))
        if cfg.quiet(local_dt):
            return False, "quiet_hours"

        cooldown = self.effective_cooldown_seconds(
            target_scope,
            is_owner=is_owner,
            streak=engagement["streak"],
            ignore_streak=engagement["ignore_streak"],
        )
        last_shared = float(engagement.get("last_shared_at") or 0.0)
        if last_shared > 0.0 and 0.0 <= (now - last_shared) < cooldown:
            return False, "cooldown"

        policy_cls = _facade_attr("SocialProactivePolicy", SocialProactivePolicy)
        default_group_cd = _facade_attr(
            "DEFAULT_GROUP_COOLDOWN_SECONDS", DEFAULT_GROUP_COOLDOWN_SECONDS
        )
        social_low = _facade_attr("SOCIAL_LOW", SOCIAL_LOW)

        ws = getattr(self.service, "world_state", None)
        policy = (
            policy_cls(self.service, target_msg.platform, lambda: target_msg.bot_id)
            if not is_owner
            else None
        )
        policy_cd = (
            policy._option_int(cfg, "group_cooldown_seconds", default_group_cd)
            if policy is not None
            else 0
        )
        if ws is not None:
            if not is_owner and hasattr(ws, "group_cooldown_ok"):
                group_scope = self.store.session_scope(target_msg)
                if not await ws.group_cooldown_ok(
                    group_scope, max(cooldown, float(policy_cd)), now
                ):
                    return False, "group_cooldown"
            exp = getattr(ws, "experience", None)
            if exp is not None and getattr(exp, "ready", False):
                if await exp.battery(target_msg, now) < social_low:
                    return False, "social_battery_low"

        action_name, _, _ = self._speak_action_for_target(target_msg, is_owner=is_owner)
        gatekeeper = getattr(engine, "gatekeeper", None)
        if gatekeeper is not None and engine.catalog.get(action_name) is not None:
            if not await gatekeeper.daily_limit_allows(action_name, target_scope, now, cfg):
                return False, "daily_proactive_limit"

        modules = getattr(self.service, "modules", None)
        if modules is not None:
            if modules.normalize_recipient(target_scope) != target_scope:
                return False, "unauthorized_scope"
            if not modules.permits_recipient(target_scope, cfg):
                return False, "recipient_disabled"

        if not is_owner and policy is not None:
            filters = getattr(runtime, "filters", None) if runtime is not None else None
            if filters is not None:
                last_pro_map = getattr(filters, "last_proactive_spoke", None)
                if isinstance(last_pro_map, dict) and hasattr(filters, "_group_scope"):
                    last_pro = float(last_pro_map.get(filters._group_scope(target_msg), 0.0) or 0.0)
                    if 0.0 < last_pro <= now + 5.0 and (now - last_pro) < policy_cd:
                        return False, "group_cooldown"
                if hasattr(filters, "speaking_state"):
                    if await filters.speaking_state(target_msg) != "ready":
                        return False, "group_cooldown"
            if getattr(self.service, "hot", None) is not None:
                if not await policy._group_activity_ok(target_msg, now, cfg):
                    return False, "group_inactive"

        async with self.store.lock:
            has_intents = await self.store.one(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='scheduled_intents'"
            )
            if has_intents:
                in_flight = await self.store.one(
                    "SELECT 1 FROM scheduled_intents "
                    "WHERE target_scope=? AND origin='resonance' "
                    "AND status IN ('pending','executing','uncertain') AND expire_at>? LIMIT 1",
                    (target_scope, now),
                )
                if in_flight is not None:
                    return False, "ticket_in_flight"

        return True, ""

    async def _enqueue_share_ticket(
        self,
        *,
        share_id: str,
        target_scope: str,
        target_msg: Message,
        is_owner: bool,
        experience: dict[str, str],
        expires_at: float,
        now: float,
        source_event_id: str = "",
        dedupe_key: str | None = None,
    ) -> str | None:
        engine = getattr(self.service, "life_engine", None)
        if engine is None or not hasattr(engine, "enqueue_resonance_intent"):
            return None
        action_name, target_module, action_type = self._speak_action_for_target(
            target_msg, is_owner=is_owner
        )
        gate_condition: dict[str, Any] = {"resonance_share_id": share_id}
        if not is_owner:
            gate_condition["untainted_public_share"] = True
        ws = getattr(self.service, "world_state", None)
        mood = getattr(getattr(ws, "current", None), "mood", "") or "pleased"
        safe_note_fn = _facade_attr("_safe_intent_note", _safe_intent_note)
        supports_kwarg_fn = _facade_attr("supports_kwarg", supports_kwarg)
        logger = _facade_attr("log", log)
        note = safe_note_fn(experience.get("title") or experience.get("summary") or "", self.s)
        ticket_expire = max(now + 60.0, min(expires_at, now + self.config.ticket_ttl_seconds))
        enqueue_kwargs: dict[str, Any] = {
            "action_name": action_name,
            "target_module": target_module,
            "target_scope": target_scope,
            "action_type": action_type,
            "execute_after": now,
            "expire_at": ticket_expire,
            "intent_note": note,
            "gate_condition": gate_condition,
            "dedupe_key": dedupe_key or f"resonance:{share_id}",
            "mood": mood,
            "source_module": experience.get("source", ""),
            "now": now,
        }
        if source_event_id and supports_kwarg_fn(
            engine.enqueue_resonance_intent, "source_event_id"
        ):
            enqueue_kwargs["source_event_id"] = source_event_id
        try:
            return await engine.enqueue_resonance_intent(**enqueue_kwargs)
        except ValueError:
            logger.debug(
                "event=share_resonance_enqueue_rejected scope=%s share_id=%s",
                target_scope,
                share_id,
                exc_info=True,
            )
            return None
