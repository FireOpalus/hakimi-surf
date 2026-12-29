"""Owner-only, durable proactive delivery. Schedules never poll a language model.

The outbox records submission before transport delivery. An ambiguous acknowledgement
remains available for review. Confirmed delivery is durable so recovery can finish
the separate memory write.
"""

import asyncio
import json
import logging
import random
import time
import uuid
from contextlib import AsyncExitStack
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .automation_staging import consume_tx
from .bot_server import untrusted_input
from .budget_policy import PROACTIVE_LANE, paid_lane_available
from .digest_receipts import DigestReceipts, digest_cost_tx, world_outcome
from .generation_policy import Scenario
from .models import Message
from .modules.actions import Action, ActionCall, DailyAction, DailyReceipt, Outcome
from .modules.scheduling import SocialScheduleOptions
from .output_links import filter_reply_links
from .reply_style import trim_complete_text
from .roaming_logger import redact_public_summary
from .security import Rejected
from .social import (
    bound_owner,
    chat_module,
    confirmed_message_id,
    owner_binding,
    owner_dm_digest,
    owner_dm_scope,
    owner_target,
    owner_target_scope,
)
from .vector_codec import supports_kwarg
from .work_usage import model_work

log = logging.getLogger("hakimi")
TEST_MESSAGE = "BOISER，这是哈基米的主动私信通路测试喵~"


class OwnerProactive:
    def __init__(self, service, *, clock=time.time, rng=None, settings=None, store=None):
        self.service = service
        self.s = settings if settings is not None else service.s
        self.store = store if store is not None else service.store
        self.clock, self.rng = clock, rng or random.SystemRandom()
        self.zone = ZoneInfo(self.s.bot_timezone)
        self.platform = self.s.owner_delivery_platform
        binding = self.s.social_owner_bindings.get(self.platform)
        self.owner, self.bot = (
            (binding.user_id, binding.bot_id)
            if binding
            else (self.s.owner_qq_id, self.s.onebot_self_id)
        )
        self.scope = owner_dm_scope(
            self.s, self.platform, include_inactive=True
        ) or owner_dm_digest(self.s, self.platform, self.bot, self.owner)
        self.action_name = "qq.owner_digest" if self.platform == "onebot" else "social.owner_digest"
        self.target_scope = owner_target_scope(self.s, self.platform, include_inactive=True) or (
            "owner:" + self.owner if self.platform == "onebot" else "boundowner:" + self.scope
        )
        self.digests = DigestReceipts(
            self.store,
            self.scope,
            self.owner,
            action_name=self.action_name,
            target_scope=self.target_scope,
        )
        self.policy_lock = asyncio.Lock()
        self.delivery_lock = asyncio.Lock()
        self._fallback_dialogue_lock = asyncio.Lock()
        self.wakeup = asyncio.Event()
        self.last_worker_error: str | None = None
        self.last_delivery_error: str | None = None

    def _dialogue_lock(self):
        return getattr(self.service, "owner_dialogue_lock", None) or self._fallback_dialogue_lock

    @property
    def delivery_enabled(self):
        return (
            chat_module(self.s, self.platform) is not None
            and self.configured
            and self._policy_enabled()
        )

    def _policy_enabled(self):
        engine = getattr(self.service, "life_engine", None)
        if engine is None:
            return False
        registry = getattr(self.service, "modules", None)
        if registry is not None:
            return registry.owner_delivery_enabled(engine.config, settings=self.s, engine=engine)
        if not getattr(engine, "overridden", False) and engine.config.module_settings == getattr(
            getattr(engine, "env_config", None), "module_settings", None
        ):
            return bool(self.s.proactive_dm_enabled)
        defaults = SocialScheduleOptions.from_settings(self.s).model_dump()
        raw = engine.config.module_settings.get("social_presence", {})
        return bool(
            SocialScheduleOptions.model_validate({**defaults, **raw}).owner_delivery_enabled
        )

    @property
    def configured(self):
        return self._matches_binding(owner_binding(self.s, self.platform))

    def _matches_binding(self, binding):
        return bool(
            self.s.owner_delivery_platform == self.platform
            and binding
            and binding.user_id == self.owner
            and binding.bot_id == self.bot
        )

    def _keep_pending(self):
        if self.delivery_enabled:
            if self.platform == "onebot" or not self.connected():
                return True
            return chat_module(self.s, self.platform).authorize_chat(self.target(), self.s)
        # A disconnected proxy is unregistered. Only preserve existing work for
        # a known, paused transport with the same binding and active policy.
        bus = getattr(self.service, "plugin_bus", None)
        return bool(
            self.platform != "onebot"
            and bus
            and self.platform in bus.paused_chat_platforms()
            and self.platform not in self.service.modules.chat_platforms
            and self._matches_binding(self.s.social_owner_bindings.get(self.platform))
            and self._policy_enabled()
        )

    def target(self):
        target = owner_target(self.s, self.platform, self.clock(), "owner-proactive")
        if target is None or not self.configured:
            raise Rejected("configure_owner_qq_id")
        return target

    def matches(self, message):
        return bool(
            self.configured
            and message.kind == "private"
            and message.platform == self.platform
            and message.bot_id == self.bot
            and message.user_id == message.conversation_id == self.owner
        )

    def matches_payload(self, data):
        return (data.get("platform", "onebot"), data.get("bot"), data.get("owner")) == (
            self.platform,
            self.bot,
            self.owner,
        )

    def external_scope(self, scope):
        return self.platform != "onebot" and scope == self.target_scope and self.configured

    def module_timer(self, module):
        if self.platform not in module.chat_platforms:
            return None
        action = Action(
            name=self.action_name,
            description="汇总当天公开巡逻并投递给已绑定的 Owner",
            social=True,
            owner_only=True,
            budget_lane=PROACTIVE_LANE,
            origins=frozenset({"timer"}),
            reuses_paid_work=self.has_digest_attempt,
            window="closing",
            interrupts_focus=True,
            quotas=(),
            default_mode="active" if self.s.daily_digest_enabled else "off",
            run=self.world_digest,
        )
        slot = DailyAction(
            self.action_name,
            at=None,
            target_scope=self.target_scope,
            label="Owner 每日汇报",
            enabled=lambda: self.configured,
            attempted=self.digest_attempted,
            receipts=self.daily_receipts,
        )
        return action, slot

    async def daily_receipts(self):
        return [
            DailyReceipt(
                day=row["day"],
                stage=row["stage"],
                started=next(
                    (
                        row[k]
                        for k in ("generation_started_at", "generated_at", "queued_at")
                        if row.get(k) is not None
                    ),
                    None,
                ),
                confirmed=row.get("confirmed_at") if row["stage"] == "confirmed" else None,
            )
            for row in await self.digest_history()
        ]

    def local(self, now=None):
        return datetime.fromtimestamp(self.clock() if now is None else now, self.zone)

    def day_bounds(self, now):
        local = self.local(now)
        start = datetime.combine(local.date(), datetime.min.time(), self.zone)
        end = datetime.combine(local.date() + timedelta(days=1), datetime.min.time(), self.zone)
        return start.timestamp(), end.timestamp()

    def connected(self):
        if self.platform != "onebot":
            module = chat_module(self.s, self.platform)
            return bool(module and module.chat_connected(self.platform))
        return self.onebot_connected()

    def onebot_connected(self):
        if not self.s.onebot_enabled:
            return False
        transport = getattr(getattr(self.service, "sender", None), "onebot", None)
        if self.s.onebot_mode == "http":
            return transport is not None
        ready = getattr(transport, "ready", None)
        return bool(ready and ready.is_set())

    async def initialize(self):
        now = self.clock()
        async with self.store.transaction():
            await self.store.db.execute(
                "INSERT OR IGNORE INTO owner_dm_state(scope) VALUES (?)", (self.scope,)
            )
            # An owner/config change invalidates every unsent private body from another scope.
            await self.store.db.execute(
                "UPDATE owner_digest_receipts SET payload=NULL WHERE payload IS NOT NULL AND "
                "id IN (SELECT id FROM proactive_schedule WHERE scope!=?)",
                (self.scope,),
            )
            await self.store.db.execute(
                "UPDATE proactive_schedule SET status='cancelled',reason='owner_changed' "
                "WHERE scope!=? AND status='generated'",
                (self.scope,),
            )
            # Existing queued digests have no known generation timestamp; future submits
            # and confirmations can still be timed without reconstructing historical data.
            await self.store.db.execute(
                "INSERT OR IGNORE INTO owner_digest_receipts(id) SELECT id FROM pending_owner_dms "
                "WHERE kind='digest' AND scope=?",
                (self.scope,),
            )
            await self.digests.enqueue_generated_tx(now)
            # A server restart is also an offline interval; preserve an earlier disconnect.
            await self.store.db.execute(
                "UPDATE owner_dm_state SET online=0,disconnected_at=CASE "
                "WHEN ever_online=1 AND disconnected_at=0 THEN ? ELSE disconnected_at END "
                "WHERE scope=?",
                (now, self.scope),
            )
            await self.store.db.execute(
                "UPDATE pending_owner_dms SET status=CASE status WHEN 'delivered' THEN 'sent' "
                "WHEN 'sending' THEN 'uncertain' ELSE 'cancelled' END,payload=NULL,receipt=NULL,"
                "reason='owner_changed' WHERE scope!=? AND status IN "
                "('pending','sending','delivered')",
                (self.scope,),
            )
            await self.store.db.execute(
                "UPDATE pending_owner_dms SET status='uncertain',payload=NULL,"
                "reason='restart_after_submit' WHERE status='sending'"
            )
            await self.store.db.execute(
                "UPDATE proactive_schedule SET status='failed',reason='generation_interrupted' "
                "WHERE status='generating' AND id NOT IN (SELECT id FROM pending_owner_dms)"
            )
            # Unattempted old timers yield to the world schedule. Paid/ambiguous daily
            # attempts and all delivery receipts retain their original daily idempotency key.
            await self.store.db.execute("DELETE FROM proactive_schedule WHERE status='planned'")
            await self.store.db.execute(
                "UPDATE proactive_schedule SET status='queued' WHERE status='generating' "
                "AND id IN (SELECT id FROM pending_owner_dms)"
            )
            await self.store.db.execute(
                "UPDATE pending_owner_dms SET status='cancelled',payload=NULL, "
                "reason='world_scheduler' "
                "WHERE kind='companion' AND status='pending'"
            )
            if self.configured:
                # Existing authenticated job timestamps cover the first upgrade's recent
                # activity window without opening or disclosing any private message body.
                await self.store.db.execute(
                    "UPDATE owner_dm_state SET last_private_at=MAX(last_private_at,"
                    "COALESCE((SELECT MAX(created) FROM jobs WHERE kind='message' AND scope=?),0)) "
                    "WHERE scope=?",
                    (self.store.session_scope(self.target()), self.scope),
                )
            # Move only old, never-submitted proactive outbox rows into the durable queue.
            for row in await self.store.all("SELECT * FROM outbox WHERE status='pending'"):
                legacy = self.store.vault.open(row["id"], row["payload"])
                if not legacy.get("proactive"):
                    continue
                target = Message.model_validate(legacy["message"])
                allowed = self.delivery_enabled and self.matches(target) and row["expires"] > now
                if allowed:
                    await self._insert(
                        row["id"],
                        "patrol",
                        self.service.output(legacy["text"]),
                        row["expires"],
                        now,
                    )
                await self.store.db.execute(
                    "UPDATE outbox SET status=?,payload=NULL WHERE id=?",
                    ("migrated" if allowed else "cancelled", row["id"]),
                )
            await self.digests.recover_links_tx(now)
        # Remote chat providers can only re-register after startup. Their confirmed
        # deliveries are repaired by the delivery worker once identity is verified.
        async with self._dialogue_lock():
            await self._repair_confirmed()

    async def note_activity(self, message):
        if self.matches(message):
            scope = self.scope
        elif message is not None and message.kind == "private" and bound_owner(message, self.s):
            scope = owner_dm_scope(self.s, message.platform)
            if not scope:
                return
        else:
            return
        async with self.store.transaction():
            await self.store.db.execute(
                "INSERT INTO owner_dm_state(scope,last_private_at) VALUES (?,?) "
                "ON CONFLICT(scope) DO UPDATE SET last_private_at=excluded.last_private_at",
                (scope, self.clock()),
            )

    async def on_connection(self, online: bool, *, platform: str | None = None):
        if platform is not None and platform != self.platform:
            return
        now, lost = self.clock(), 0
        async with self.store.transaction():
            row = await self.store.one("SELECT * FROM owner_dm_state WHERE scope=?", (self.scope,))
            if row and online and row["ever_online"] and row["disconnected_at"]:
                lost = max(0, now - row["disconnected_at"])
            await self.store.db.execute(
                "INSERT INTO owner_dm_state(scope,ever_online,online,disconnected_at) "
                "VALUES (?,?,?,?) ON CONFLICT(scope) DO UPDATE SET "
                "ever_online=MAX(ever_online,excluded.ever_online),online=excluded.online,"
                "disconnected_at=CASE WHEN excluded.online=1 THEN 0 "
                "WHEN disconnected_at=0 THEN excluded.disconnected_at ELSE disconnected_at END",
                (self.scope, int(online), int(online), 0 if online else now),
            )
        if online:
            if lost >= self.s.proactive_ws_alert_after_seconds:
                if self.platform == "onebot":
                    channel_label = "NapCat"
                else:
                    module = chat_module(self.s, self.platform)
                    raw_name = getattr(module, "display_name", "") if module is not None else ""
                    channel_label = " ".join(str(raw_name or "").split())[:48] or self.platform
                await self.alert(
                    "ws_recovered",
                    f"BOISER，{channel_label} 连接已恢复喵。刚才中断约 {int(lost // 60)} 分钟，"
                    "仅补发尚未过期的待发消息。",
                )
            self.wakeup.set()

    def _delivery_reason(self, kind, now, *, automatic=False):
        if not self.configured or not self.delivery_enabled:
            return "disabled"
        if self.platform != "onebot" and not chat_module(self.s, self.platform).authorize_chat(
            self.target(), self.s
        ):
            return "unauthorized_scope"
        if kind == "digest":
            engine = self.service.life_engine
            local = self.local(now)
            if (
                not engine.config.enabled
                or engine.config.action_modes.get(self.action_name) == "off"
                or engine.config.quiet(local)
                or self.store.runtime.is_resting(now)
                or (automatic and not engine.digest_due(now))
            ):
                return "outside_digest_window"
        return None

    async def _generation_reason(self, now, *, automatic):
        if reason := self._delivery_reason("digest", now, automatic=automatic):
            return reason
        budget = await self.store.budget_status()
        if budget["hard_stop"]:
            return "budget_hard_stop"
        if not paid_lane_available(budget, PROACTIVE_LANE):
            return "budget_exhausted"
        return None

    async def _insert(self, key, kind, text, expires, now):
        # Caller holds store transaction. No queue row can choose a destination.
        payload = {"platform": self.platform, "owner": self.owner, "bot": self.bot, "text": text}
        await self.store.db.execute(
            "INSERT OR IGNORE INTO pending_owner_dms"
            "(id,scope,day,kind,payload,created,expires_at,status) VALUES "
            "(?,?,?,?,?,?,?,'pending')",
            (
                key,
                self.scope,
                self.local(now).date().isoformat(),
                kind,
                self.store.vault.seal(key, payload),
                now,
                expires,
            ),
        )

    async def enqueue(self, kind, text, *, key=None, expires=None):
        now = self.clock()
        if kind not in {"test", "patrol", "screen_watch"}:
            raise Rejected("invalid_owner_dm_kind")
        maximum = now + 43200
        expires = min(expires, maximum) if expires is not None else maximum
        key = key or uuid.uuid4().hex
        async with self.policy_lock:
            reason = self._delivery_reason(kind, now)
            if expires is not None and expires <= now:
                reason = "expired"
            if reason:
                raise Rejected(reason)
            async with self.store.transaction():
                await self._insert(
                    key,
                    kind,
                    self.service.output(text),
                    expires or now + 43200,
                    now,
                )
        self.wakeup.set()
        return key

    async def alert(self, code, text, *, daily=False):
        now = self.clock()
        key = self.scope + ":" + code
        if daily:
            key += ":" + self.local(now).date().isoformat()
        async with self.policy_lock:
            if not self.configured or not self.delivery_enabled:
                return None
            async with self.store.transaction():
                row = await self.store.one(
                    "SELECT cooldown_until FROM alert_cooldown WHERE alert_key=?", (key,)
                )
                if row and row[0] > now:
                    return None
                dm_id = uuid.uuid4().hex
                await self._insert(dm_id, "alert", text, now + 43200, now)
                cooldown = (
                    self.day_bounds(now)[1]
                    if daily
                    else now + self.s.proactive_alert_cooldown_seconds
                )
                await self.store.db.execute(
                    "INSERT INTO alert_cooldown VALUES (?,?,?,?,NULL) ON CONFLICT(alert_key) "
                    "DO UPDATE SET "
                    "queued_at=excluded.queued_at,cooldown_until=excluded.cooldown_until,"
                    "dm_id=excluded.dm_id,sent_at=NULL",
                    (key, now, cooldown, dm_id),
                )
        self.wakeup.set()
        return dm_id

    async def check_alerts(self):
        if not self.configured or not self.delivery_enabled:
            return
        budget = await self.store.budget_status()
        for kind, label in (
            ("daily", f"{self.s.bot_timezone} 日预算"),
            ("monthly", f"{self.s.bot_timezone} 自然月预算"),
        ):
            amount, limit = budget[kind], budget[kind + "_limit"]
            if limit <= 0:
                continue
            for level in (100, 85):
                if amount * 100 >= limit * level:
                    await self.alert(
                        f"budget_{kind}_{level}",
                        f"BOISER，{label}已达 {level}% {'硬熔断线' if level == 100 else '预警线'}："
                        f"账本约 ${amount / 1000000:.4f} / ${limit / 1000000:.2f}（含费用预留）。"
                        + ("付费生成已暂停。" if level == 100 else "请留意余量喵。"),
                        daily=True,
                    )
                    break  # Crossing both thresholds at once needs only the stronger alert.
        if budget["circuit"]:
            await self.alert(
                "budget_circuit",
                "BOISER，账本发现实际用量超出保守预留，付费调用已熔断；请在后台检查费用。",
                daily=True,
            )
        async with self.store.lock:
            health = dict(await self.store.all("SELECT provider,failures FROM operational_health"))
        if health.get("bilibili_412", 0) >= 3:
            await self.alert(
                "bilibili_412",
                "BOISER，B 站巡逻已连续至少 3 次遇到 412 风控。"
                "程序已退避，请稍后检查网络与巡逻状态喵。",
            )
        if max(health.get("gemini_chat", 0), health.get("gemini_decision", 0)) >= 5:
            await self.alert(
                "gemini_errors",
                "BOISER，Gemini 同一接口已连续至少 5 次调用失败。请检查 API 可用性、配置与账单。",
            )

    async def _public_digest(self, now):
        day = self.local(now).date().isoformat()
        start, end = self.day_bounds(now)
        payload = {
            "day": day,
            "timezone": self.s.bot_timezone,
            "public_summaries": [],
            "group_activity": {},
        }
        # Read the same public diary data; never call render/generation or any Session here.
        diary = self.service.diary
        if diary and self.s.roaming_timezone == self.s.bot_timezone:
            payload.update(await diary.public_digest(day))
        if not payload["public_summaries"]:
            subject = self.store.subject(self.target())
            async with self.store.lock:
                rows = await self.store.all(
                    "SELECT payload FROM reports WHERE public=1 AND subject=? "
                    "AND created>=? AND created<? "
                    "ORDER BY id DESC LIMIT 10",
                    (subject, start, end),
                )
            payload["public_summaries"] = [
                redact_public_summary(self.store.vault.open(subject, row[0]))[:500]
                for row in reversed(rows)
            ]
        async with self.store.lock:
            cost = await digest_cost_tx(self.store, day, start, end)
        world = getattr(self.service, "world_state", None)
        if world and world.experience.ready:
            await world.experience.filter_digest(payload, now)
        payload["approximate_api_usd_including_reservations"] = cost
        while (
            len(untrusted_input(payload).encode()) > self.s.max_context_bytes
            and payload["public_summaries"]
        ):
            payload["public_summaries"].pop(0)
            payload["omitted_public_summaries"] = payload.get("omitted_public_summaries", 0) + 1
        return payload

    def _digest_text(self, day, generated, cost):
        generated = filter_reply_links(self.service.output(generated), public=False)
        body = trim_complete_text(generated, 450)
        if not body:
            raise Rejected("empty_digest")
        return self.service.output(
            f"{day} 巡逻小报\n{body}\n今日 API 约 ${cost}（本地估算，含预留，不含本次汇报）。"
        )

    async def _offline_digest_tx(self, day, now):
        bridge = getattr(self.service, "automation_bridge", None)
        if not bridge:
            return None
        item = await bridge.pending_tx("owner_digest", day, now, binding=self.scope)
        if item is None:
            return None
        try:
            cost = await digest_cost_tx(self.store, day, *self.day_bounds(now))
            return item, self._digest_text(day, item.body, cost)
        except Rejected:
            return None

    async def _reserve_digest_tx(self, key, day, now, expires, intent_id):
        if await self.store.one(
            "SELECT 1 FROM proactive_schedule WHERE day=? AND kind='digest' "
            "AND status!='planned' AND scope!=?",
            (day, self.scope),
        ):
            return {
                "status": "skipped",
                "reason": "already_attempted_on_other_channel",
                "id": key,
            }
        inserted = await self.store.db.execute(
            "INSERT OR IGNORE INTO proactive_schedule VALUES "
            "(?,?,?,'digest',?,?,'generating',NULL)",
            (key, self.scope, day, now, expires),
        )
        await self.digests.link_tx(key, intent_id)
        if not inserted.rowcount:
            existing = await self.store.one(
                "SELECT status,reason FROM proactive_schedule WHERE id=?", (key,)
            )
            await self.digests.sync_intents_tx(key, now)
            return {"id": key, **dict(existing)}
        return None

    async def prepare_digest(self, *, automatic=False, expires=None, intent_id=None):
        now = self.clock()
        day = self.local(now).date().isoformat()
        key = self.store.vault.digest(self.scope, day, "digest")
        closing = self.service.life_engine.digest_window(self.local(now).date())
        day_end = self.day_bounds(now)[1]
        expires = min(
            day_end,
            closing[1] if closing else day_end,
            expires if expires is not None else day_end,
            now + 43200,
        )
        async with self.policy_lock:
            # Joining the same paid result does not depend on another ledger read.
            async with self.store.transaction():
                row = await self.store.one(
                    "SELECT status,reason FROM proactive_schedule WHERE id=?", (key,)
                )
                if row:
                    await self.digests.link_tx(key, intent_id)
                    await self.digests.sync_intents_tx(key, now)
                    return {"status": row["status"], "reason": row["reason"], "id": key}
                # Keep admission, consumption and the durable result in one transaction.
                # Manual requests keep their original generation semantics.
                offline = await self._offline_digest_tx(day, now) if automatic else None
                if offline:
                    reason = self._delivery_reason("digest", now, automatic=True)
                    if reason or expires <= now:
                        return {"status": "skipped", "reason": reason or "expired", "id": key}
                    if existing := await self._reserve_digest_tx(key, day, now, expires, intent_id):
                        return existing
                    item, text = offline
                    await self._save_digest_tx(key, text, automatic)
                    await consume_tx(self.store, item.id)
            if not offline:
                reason = await self._generation_reason(now, automatic=automatic)
                if reason or expires <= now:
                    return {"status": "skipped", "reason": reason or "expired", "id": key}
                async with self.store.transaction():
                    if existing := await self._reserve_digest_tx(key, day, now, expires, intent_id):
                        return existing
        if offline:
            registry = getattr(self.service, "modules", None)
            nickname = (
                item.daily_longnick
                if (
                    item.daily_longnick
                    and registry
                    and registry.presence_enabled_for(self.platform)
                )
                else None
            )
            return await self._queue_digest(key, nickname)
        daily_longnick = None
        try:
            payload = await self._public_digest(now)
            owner_message = self.target()
            subject = self.store.subject(owner_message)
            registry = getattr(self.service, "modules", None)
            requested_longnick = bool(
                registry is not None
                and hasattr(registry, "presence_enabled_for")
                and registry.presence_enabled_for(self.platform)
            )
            with model_work(self.action_name, key):
                await self.service.ai.screen(
                    payload, subject, purpose="source", budget_lane=PROACTIVE_LANE
                )
                after_screen = self.clock()
                reason = await self._generation_reason(after_screen, automatic=automatic)
                if reason or after_screen >= expires:
                    raise Rejected(reason or "expired")
                generated = await self.service.ai.generate(
                    payload,
                    subject,
                    scenario=Scenario.OWNER_DIGEST,
                    message=owner_message,
                    budget_lane=PROACTIVE_LANE,
                    **({"with_longnick": True} if requested_longnick else {}),
                )
            if requested_longnick:
                try:
                    value = json.loads(generated)
                    if isinstance(value, dict) and isinstance(value.get("digest"), str):
                        generated = value["digest"]
                        daily_longnick = value.get("daily_longnick")
                except (ValueError, TypeError):
                    pass  # A malformed optional signature must not suppress the digest.
            text = self._digest_text(
                day, generated, payload["approximate_api_usd_including_reservations"]
            )
        except asyncio.CancelledError:
            raise  # A paid call without a durable result must never be repeated automatically.
        except Exception as exc:
            reason = (
                str(exc)
                if isinstance(exc, Rejected)
                and str(exc)
                in {
                    "budget_hard_stop",
                    "budget_exhausted",
                    "budget_circuit_open",
                    "disabled",
                    "outside_digest_window",
                    "expired",
                    "prompt_injection",
                    "content_blocked",
                    "gemini_unavailable",
                }
                else "generation_failed"
            )
            async with self.store.transaction():
                await self.store.db.execute(
                    "UPDATE proactive_schedule SET status='failed',reason=? WHERE id=?",
                    (reason, key),
                )
                await self.digests.sync_intents_tx(key, self.clock())
            log.info("event=owner_dm_failed")
            return {"status": "failed", "reason": reason, "id": key}
        async with self.store.transaction():
            await self._save_digest_tx(key, text, automatic)
        return await self._queue_digest(key, daily_longnick)

    async def _save_digest_tx(self, key, text, automatic):
        # The daily result is durable before the queue handoff. Subsequent work is local
        # and can resume after a crash even if this model call just exhausted the budget.
        encrypted = self.store.vault.seal(
            key,
            {
                "platform": self.platform,
                "owner": self.owner,
                "bot": self.bot,
                "text": text,
                "world_digest": automatic,
            },
        )
        await self.store.db.execute(
            "INSERT INTO owner_digest_receipts(id,generated_at,payload) VALUES (?,?,?)",
            (key, self.clock(), encrypted),
        )
        await self.store.db.execute(
            "UPDATE proactive_schedule SET status='generated' WHERE id=?", (key,)
        )

    async def _queue_digest(self, key, daily_longnick):
        async with self.store.transaction():
            await self.digests.enqueue_generated_tx(self.clock(), key)
        self.wakeup.set()
        if daily_longnick is not None:
            registry = getattr(self.service, "modules", None)
            if registry is not None and hasattr(registry, "apply_presence"):
                try:
                    await registry.apply_presence(
                        daily_longnick, kind="digest", platform=self.platform
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.warning("event=owner_digest_longnick_failed")
        return {"status": "queued", "id": key}

    async def world_digest(self, call: ActionCall) -> Outcome:
        if call.ticket["target_scope"] != self.target_scope or not call.still_allowed():
            return Outcome("gated_skip", "unauthorized_scope")
        result = await self.prepare_digest(
            automatic=True, expires=call.ticket["expire_at"], intent_id=call.ticket["id"]
        )
        async with self.store.lock:
            receipt = await self.digests.get_tx(result["id"])
        if receipt:
            return world_outcome(receipt["stage"], qq=self.platform == "onebot")
        return Outcome("gated_skip", result.get("reason") or result["status"])

    async def manual_digest(self):
        result = await self.prepare_digest()
        if result["status"] in {"queued", "generated"}:
            await self.deliver_once()
        async with self.store.lock:
            receipt = await self.digests.get_tx(result["id"], connected=self.connected())
        return {**result, "delivery": await self.delivery_status(result["id"]), "receipt": receipt}

    async def test_dm(self):
        # Fixed template, not even Decisions or a post-send compression call.
        key = await self.enqueue("test", TEST_MESSAGE, expires=self.clock() + 7200)
        await self.deliver_once()
        return {"id": key, "status": await self.delivery_status(key)}

    async def delivery_status(self, key):
        async with self.store.lock:
            row = await self.store.one(
                "SELECT status FROM pending_owner_dms WHERE id=? AND scope=?", (key, self.scope)
            )
        return row[0] if row else "not_queued"

    async def expire_and_disable(self, *, revoked=False):
        now = self.clock()
        async with self.store.lock:
            has_generated = await self.store.one(
                "SELECT 1 FROM proactive_schedule s "
                "JOIN owner_digest_receipts r ON r.id=s.id "
                "WHERE s.scope=? AND s.kind='digest' AND s.status='generated' "
                "AND r.payload IS NOT NULL LIMIT 1",
                (self.scope,),
            )
            if not has_generated:
                if revoked or not self._keep_pending():
                    has_work = await self.store.one(
                        "SELECT 1 FROM pending_owner_dms WHERE scope=? AND status='pending' "
                        "LIMIT 1",
                        (self.scope,),
                    )
                else:
                    has_work = await self.store.one(
                        "SELECT 1 FROM pending_owner_dms "
                        "WHERE scope=? AND status='pending' AND expires_at<=? LIMIT 1",
                        (self.scope, now),
                    )
                if not has_work:
                    return
        async with self.store.transaction():
            await self.digests.enqueue_generated_tx(now)
            changed = await self.store.all(
                "UPDATE pending_owner_dms SET status='expired',payload=NULL,reason='expired' "
                "WHERE status='pending' AND scope=? AND expires_at<=? RETURNING id,kind",
                (self.scope, now),
            )
            if revoked or not self._keep_pending():
                changed += await self.store.all(
                    "UPDATE pending_owner_dms SET status='cancelled',payload=NULL, "
                    "reason='disabled' WHERE scope=? AND status='pending' RETURNING id,kind",
                    (self.scope,),
                )
            for row in changed:
                if row["kind"] == "digest":
                    await self.digests.sync_intents_tx(row["id"], now)

    async def _expire_and_disable(self):
        await self.expire_and_disable()

    def _authorized_connection(self):
        if not self.configured or not self.connected():
            return False
        return self.platform == "onebot" or chat_module(self.s, self.platform).authorize_chat(
            self.target(), self.s
        )

    async def _finish_memory(self, row):
        payload = self.store.vault.open(row["id"], row["payload"])
        if not self.matches_payload(payload):
            raise Rejected("owner_dm_target_forbidden")
        # Keep the receipt in 'delivered' while a remote account is unavailable.
        # Only 'pending' rows can be submitted, and their expiry still runs.
        if self.platform != "onebot" and not self._authorized_connection():
            return
        remembered = await self.service.sessions.remember_assistant(
            self.target(), payload["text"], row["id"], expected_epoch=row["session_epoch"]
        )
        async with self.store.transaction():
            await self.store.db.execute(
                "UPDATE pending_owner_dms SET status='sent',payload=NULL,reason=? WHERE id=?",
                (None if remembered else "memory_reset_or_disabled", row["id"]),
            )
            await self.store.db.execute(
                "UPDATE proactive_schedule SET status='sent' WHERE id=?", (row["id"],)
            )
            await self.store.db.execute(
                "UPDATE alert_cooldown SET sent_at=? WHERE dm_id=?", (row["sent_at"], row["id"])
            )

    async def _repair_confirmed(self):
        async with self.store.lock:
            rows = await self.store.all(
                "SELECT * FROM pending_owner_dms WHERE scope=? AND status='delivered' ORDER "
                "BY created",
                (self.scope,),
            )
        for row in rows:
            await self._finish_memory(row)

    async def repair_before_turn(self, message: Message):
        """A returning remote owner may speak before the delivery worker's next tick.

        The caller already holds the owner dialogue lock. Never acquire the
        delivery lock here, since the delivery worker acquires them in reverse.
        """
        if self.platform != "onebot" and self.matches(message):
            await self._repair_confirmed()

    async def deliver_once(self):
        async with self.delivery_lock:
            async with self.store.lock:
                has_delivered = bool(
                    await self.store.one(
                        "SELECT 1 FROM pending_owner_dms WHERE scope=? AND status='delivered' "
                        "LIMIT 1",
                        (self.scope,),
                    )
                )
            if has_delivered:
                async with self._dialogue_lock():
                    await self._repair_confirmed()
            async with self.policy_lock:
                await self.expire_and_disable()
                if not self.connected():
                    return False
                async with self.store.lock:
                    platform_epoch = self.store.queue.platform_epoch(self.platform)
                    row = await self.store.one(
                        "SELECT * FROM pending_owner_dms WHERE scope=? AND status='pending' "
                        "ORDER BY created,rowid LIMIT 1",
                        (self.scope,),
                    )
                if not row or not self.configured:
                    return False
                # Keep the accepted destination for recording the receipt even
                # if the socket goes away immediately after the ACK.
                target = self.target()
            key = row["id"]
            payload = self.store.vault.open(key, row["payload"])
            if not self.matches_payload(payload):
                raise Rejected("owner_dm_target_forbidden")
            world = getattr(self.service, "world_state", None)
            async with self._dialogue_lock(), AsyncExitStack() as activity:
                if row["kind"] == "digest" and world:
                    await activity.enter_async_context(world.experience.chatting())
                submitted = False

                async def before_send():
                    nonlocal submitted
                    async with self.policy_lock:
                        if not self._authorized_connection():
                            return False
                        epoch = await self.service.sessions.current_epoch(target)
                        async with self.store.transaction():
                            # The proxy may have disconnected while reading the epoch.
                            if (
                                not self.connected()
                                or self.store.queue.platform_epoch(self.platform) != platform_epoch
                            ):
                                return False
                            now = self.clock()
                            reason = self._delivery_reason(
                                row["kind"], now, automatic=payload.get("world_digest", False)
                            )
                            if row["expires_at"] <= now:
                                reason = "expired"
                            if reason:
                                await self.store.db.execute(
                                    "UPDATE pending_owner_dms SET "
                                    "status='skipped',payload=NULL,reason=? WHERE id=?",
                                    (reason, key),
                                )
                                if row["kind"] == "digest":
                                    await self.digests.sync_intents_tx(key, now)
                                return False
                            cur = await self.store.db.execute(
                                "UPDATE pending_owner_dms SET status='sending',session_epoch=? "
                                "WHERE id=? AND status='pending'",
                                (epoch, key),
                            )
                            if cur.rowcount != 1:
                                return False
                            if row["kind"] == "digest":
                                await self.store.db.execute(
                                    "UPDATE owner_digest_receipts SET submitted_at=? WHERE id=?",
                                    (now, key),
                                )
                    submitted = True
                    return True

                try:
                    if self.platform == "onebot":
                        receipt = await self.service.sender.send_owner_dm(
                            int(self.owner), payload["text"], before_send=before_send
                        )
                    else:
                        module = chat_module(self.s, self.platform)
                        if not module or not module.authorize_chat(target, self.s):
                            return False

                        def still_allowed():
                            return (
                                self.store.queue.platform_epoch(self.platform) == platform_epoch
                                and self.clock() < row["expires_at"]
                                and self.delivery_enabled
                                and self._authorized_connection()
                            )

                        gates = {"before_send": before_send}
                        if supports_kwarg(module.send_chat, "still_allowed"):
                            gates["still_allowed"] = still_allowed
                        native = await module.send_chat(target, payload["text"], **gates)
                        if not submitted:
                            # The adapter returned after a possible send without using the gate.
                            # Keep the ambiguous result for review instead of retrying it.
                            submitted = True
                            raise Rejected("chat_missing_submission_gate")
                        receipt = {"message_id": confirmed_message_id(native)}
                    if not submitted:
                        raise Rejected("owner_dm_not_dispatched")
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if isinstance(exc, Rejected) and str(exc) in {
                        "onebot_not_dispatched",
                        "plugin_not_dispatched",
                        "plugin_dispatch_revoked",
                    }:
                        # The transport proves nothing was submitted; retain the durable message.
                        async with self.store.transaction():
                            revoked = (
                                str(exc) == "plugin_dispatch_revoked"
                                or self.store.queue.platform_epoch(self.platform) != platform_epoch
                                or not self._keep_pending()
                            )
                            await self.store.db.execute(
                                "UPDATE pending_owner_dms SET status=?,session_epoch=NULL, "
                                "payload=CASE WHEN ? THEN NULL ELSE payload END, "
                                "reason=CASE WHEN ? THEN 'disabled' ELSE reason END "
                                "WHERE id=? AND status='sending' AND payload IS NOT NULL",
                                ("cancelled" if revoked else "pending", revoked, revoked, key),
                            )
                            if row["kind"] == "digest":
                                await self.store.db.execute(
                                    "UPDATE owner_digest_receipts SET submitted_at=NULL WHERE id=?",
                                    (key,),
                                )
                                if revoked:
                                    await self.digests.sync_intents_tx(key, self.clock())
                        return False
                    if submitted:
                        async with self.store.transaction():
                            await self.store.db.execute(
                                "UPDATE pending_owner_dms SET "
                                "status='uncertain',payload=NULL,reason='send_unconfirmed' "
                                "WHERE id=?",
                                (key,),
                            )
                            if row["kind"] == "digest":
                                await self.digests.sync_intents_tx(key, self.clock())
                        log.info("event=owner_dm_uncertain")
                    return submitted
                shared_public_digest: list[dict[str, str]] = []
                digest_confirmed_at = self.clock()
                async with self.store.transaction():
                    await self.store.db.execute(
                        "UPDATE pending_owner_dms SET status='delivered',sent_at=?,receipt=? "
                        "WHERE id=?",
                        (
                            digest_confirmed_at,
                            self.store.vault.seal("receipt:" + key, receipt),
                            key,
                        ),
                    )
                    if row["kind"] == "digest":
                        await self.digests.sync_intents_tx(key, digest_confirmed_at)
                        if world and world.experience.ready:
                            shared = await world.experience.confirmed_tx(
                                target, key, digest_confirmed_at, [payload["text"]]
                            )
                            if isinstance(shared, list):
                                shared_public_digest = shared
                    confirmed = await self.store.one(
                        "SELECT * FROM pending_owner_dms WHERE id=?", (key,)
                    )
                if shared_public_digest:
                    from .outgoing import _dismiss_shared_group_resonance

                    await _dismiss_shared_group_resonance(
                        self.service, shared_public_digest, digest_confirmed_at
                    )
                await self._finish_memory(confirmed)
            ws = getattr(self.service, "world_state", None)
            if ws is not None and hasattr(ws, "update_state"):
                async with self.store.lock:
                    has_ws = await self.store.one(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='world_state'"
                    )
                if has_ws:
                    await ws.update_state(last_proactive_at=self.clock())
            # No compression here: alert/test delivery must remain strictly zero-token.
            return True

    async def tick(self):
        await self.check_alerts()
        await self.expire_and_disable()

    async def run(self):
        while True:
            try:
                await self.tick()
                self.last_worker_error = None
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.last_worker_error = type(exc).__name__
                log.info("event=owner_dm_worker_error")
            await asyncio.sleep(10)

    async def delivery(self):
        while True:
            try:
                self.wakeup.clear()
                sent = await self.deliver_once()
                self.last_delivery_error = None
                if sent:
                    await asyncio.sleep(2)
                else:
                    try:
                        await asyncio.wait_for(self.wakeup.wait(), 5)
                    except TimeoutError:
                        pass
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.last_delivery_error = type(exc).__name__
                log.info("event=owner_dm_worker_error")
                await asyncio.sleep(5)

    async def status(self):
        now = self.clock()
        day = self.local(now).date().isoformat()
        async with self.store.lock:
            pending = await self.store.all(
                "SELECT kind,status,COUNT(*) AS n FROM pending_owner_dms WHERE scope=? AND "
                "status IN ('pending','uncertain','delivered') GROUP BY kind,status",
                (self.scope,),
            )
            alerts = await self.store.all(
                "SELECT a.alert_key,a.queued_at,a.cooldown_until,a.sent_at,p.status FROM "
                "alert_cooldown a LEFT JOIN pending_owner_dms p ON p.id=a.dm_id WHERE "
                "a.alert_key LIKE ? ORDER BY a.queued_at DESC LIMIT 20",
                (self.scope + ":%",),
            )
        return {
            "scheduler": "life_engine",
            "platform": self.platform,
            "delivery_enabled": self.delivery_enabled,
            "timezone": self.s.bot_timezone,
            "configured": self.configured,
            "connected": self.connected(),
            "day": day,
            "next_digest_at": await self.service.life_engine.next_digest_at(now),
            "digest_history": await self.digest_history(),
            "queue": [dict(row) for row in pending],
            "alerts": [
                {**dict(row), "alert_key": row["alert_key"][len(self.scope) + 1 :]}
                for row in alerts
            ],
            "budget": await self.store.budget_status(),
            "proactive_daily_limit_usd": str(self.s.proactive_daily_usd),
        }

    async def digest_history(self):
        return await self.digests.history(connected=self.connected())

    async def has_digest_attempt(self, now):
        day = self.local(now).date().isoformat()
        if await self.digest_attempted(day):
            return True
        async with self.store.lock:
            return await self._offline_digest_tx(day, now) is not None

    async def digest_attempted(self, day):
        async with self.store.lock:
            return bool(
                await self.store.one(
                    "SELECT 1 FROM proactive_schedule WHERE scope=? AND day=? AND "
                    "kind='digest' AND status!='planned'",
                    (self.scope, day),
                )
            )

    async def prune(self):
        now = self.clock()
        day = self.local(now - 9 * 86400).date().isoformat()
        async with self.store.transaction():
            await self.store.db.execute(
                "DELETE FROM pending_owner_dms WHERE status!='delivered' AND "
                "((kind!='digest' AND created<?) OR (kind='digest' AND day<?))",
                (now - 8 * 86400, day),
            )
            await self.store.db.execute(
                "DELETE FROM alert_cooldown WHERE cooldown_until<?", (now - 8 * 86400,)
            )
            for statement in (
                "DELETE FROM owner_digest_intents WHERE digest_id IN ",
                "DELETE FROM owner_digest_receipts WHERE id IN ",
            ):
                await self.store.db.execute(
                    statement + "(SELECT id FROM proactive_schedule WHERE day<?)", (day,)
                )
            await self.store.db.execute("DELETE FROM proactive_schedule WHERE day<?", (day,))
            await self.store.db.execute("DELETE FROM proactive_days WHERE day<?", (day,))
