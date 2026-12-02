"""Encrypted per-user affection scoring, 7-tier capability gating, and violation penalties."""

import asyncio
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .affection_rules import (
    ANNOYANCE_COOLDOWN_SECONDS,
    ANNOYANCE_DELTA,
    DEFAULT_FAREWELL,
    GENERIC_USER_RE,
    INBOUND_POKE_PREFIX,
    ONEBOT_USER_RE,
    PLATFORM_ID_RE,
    PROTOCOL_EVENT_PREFIX,
    QQ_USER_RE,
    SILENT_POKE_DEFAULT_PENALTIES,
    SILENT_POKE_LV4_PENALTIES,
    SILENT_POKE_LV5_PENALTIES,
    TIER_CAPS,
    TIER_SPECS,
    VIOLATION_DELTAS,
    AffectionCapabilities,
    AffectionConfig,
    AffectionUpdate,
    _neutral_unlocked_caps,
    _sanitize_nickname,
    _sanitize_reason,
    _validate_platform_user,
    capabilities_for_score,
    clamp_score,
    is_inbound_poke_message,
    is_substantive_speech,
    level_for_score,
    silent_poke_penalty_for,
    tier_matrix_rows,
    validate_platform_user,
)
from .affection_rules import SCHEMA as _RULES_SCHEMA
from .affection_storage import _AffectionStorageMixin
from .config import Settings
from .models import Message
from .security import Rejected
from .social import chat_module, configured_owner_accounts, is_configured_owner_id, is_known_bot_id

_MAX_SCORE_CACHE_ENTRIES = 10_000
_MAX_SUBJECT_CACHE_ENTRIES = 20_000
_MAX_ANNOYANCE_CACHE_ENTRIES = 4_096
LEGACY_AFFECTION_PLATFORMS = frozenset({"onebot", "qq", "telegram"})

_EXTRA_HISTORY_INDEX_DDL = (
    "CREATE INDEX IF NOT EXISTS affection_history_scope_created "
    "ON affection_history(scope, created DESC, id DESC);\n"
)
SCHEMA = _RULES_SCHEMA + _EXTRA_HISTORY_INDEX_DDL

__all__ = [
    "ANNOYANCE_COOLDOWN_SECONDS",
    "ANNOYANCE_DELTA",
    "DEFAULT_FAREWELL",
    "GENERIC_USER_RE",
    "INBOUND_POKE_PREFIX",
    "LEGACY_AFFECTION_PLATFORMS",
    "ONEBOT_USER_RE",
    "PLATFORM_ID_RE",
    "PROTOCOL_EVENT_PREFIX",
    "QQ_USER_RE",
    "SCHEMA",
    "SILENT_POKE_DEFAULT_PENALTIES",
    "SILENT_POKE_LV4_PENALTIES",
    "SILENT_POKE_LV5_PENALTIES",
    "TIER_CAPS",
    "TIER_SPECS",
    "VIOLATION_DELTAS",
    "AffectionCapabilities",
    "AffectionConfig",
    "AffectionManager",
    "AffectionUpdate",
    "_neutral_unlocked_caps",
    "_sanitize_nickname",
    "_sanitize_reason",
    "_validate_platform_user",
    "capabilities_for_score",
    "clamp_score",
    "is_inbound_poke_message",
    "is_substantive_speech",
    "level_for_score",
    "silent_poke_penalty_for",
    "tier_matrix_rows",
    "validate_platform_user",
]


@dataclass
class _ScoreMutation:
    new_score: int
    updates: dict[str, Any] = field(default_factory=dict)
    persist: bool = True
    history_kind: str = ""
    history_reason: str = ""
    allow_zero_history: bool = False
    reason: str = ""
    early_exit: bool = False
    on_commit: Callable[[], None] | None = None


@dataclass
class _ScoreTxResult:
    record: dict[str, Any]
    prev_score: int
    new_score: int
    delta: int
    caps: AffectionCapabilities
    reason: str
    early_exit: bool
    violations_30d: int = 0


class AffectionManager(_AffectionStorageMixin):
    def __init__(self, store: Any, *, clock: Any = time.time):
        self.store = store
        self.s: Settings = store.s
        self.clock = clock
        self.env_config = AffectionConfig.from_settings(self.s)
        self.config = self.env_config
        self.overridden = False
        self.initialized = False
        self.init_lock = asyncio.Lock()
        self._lock = asyncio.Lock()
        self._identity: Any = None
        self._migrated_to_person = False
        self._user_scores: OrderedDict[str, tuple[int, bool]] = OrderedDict()
        self._person_scores: OrderedDict[str, int] = OrderedDict()
        self._subject_multipliers: OrderedDict[str, Decimal] = OrderedDict()
        self._annoyance_at: OrderedDict[str, float] = OrderedDict()
        self._silent_poke_streaks: OrderedDict[str, tuple[int, float]] = OrderedDict()
        self._silent_poke_events: OrderedDict[str, float] = OrderedDict()

    def _put_user_score(self, user_key: str, value: tuple[int, bool]) -> None:
        self._user_scores[user_key] = value
        self._user_scores.move_to_end(user_key)
        while len(self._user_scores) > _MAX_SCORE_CACHE_ENTRIES:
            oldest_key, oldest_val = self._user_scores.popitem(last=False)
            if oldest_val[1]:
                # Keep owner score pinned; evict the next non-owner entry if any.
                self._user_scores[oldest_key] = oldest_val
                for k, v in list(self._user_scores.items()):
                    if not v[1]:
                        self._user_scores.pop(k, None)
                        break
                else:
                    break

    def _put_person_score(self, person_id: str, score: int) -> None:
        self._person_scores[person_id] = score
        self._person_scores.move_to_end(person_id)
        while len(self._person_scores) > _MAX_SCORE_CACHE_ENTRIES:
            oldest_pid, oldest_score = self._person_scores.popitem(last=False)
            if oldest_pid == "owner":
                self._person_scores[oldest_pid] = oldest_score
                for k in list(self._person_scores):
                    if k != "owner":
                        self._person_scores.pop(k, None)
                        break
                else:
                    break

    def _put_subject_multiplier(self, subject: str, mult: Decimal) -> None:
        self._subject_multipliers[subject] = mult
        self._subject_multipliers.move_to_end(subject)
        while len(self._subject_multipliers) > _MAX_SUBJECT_CACHE_ENTRIES:
            self._subject_multipliers.popitem(last=False)

    def _prune_annoyance_cache(self, now: float) -> None:
        while self._annoyance_at:
            first_key, first_ts = next(iter(self._annoyance_at.items()))
            if (now - first_ts) >= ANNOYANCE_COOLDOWN_SECONDS:
                self._annoyance_at.pop(first_key, None)
            else:
                break
        if len(self._annoyance_at) > _MAX_ANNOYANCE_CACHE_ENTRIES:
            expired = [
                k
                for k, ts in self._annoyance_at.items()
                if (now - ts) >= ANNOYANCE_COOLDOWN_SECONDS
            ]
            for k in expired:
                self._annoyance_at.pop(k, None)
            while len(self._annoyance_at) > _MAX_ANNOYANCE_CACHE_ENTRIES:
                self._annoyance_at.popitem(last=False)

    def _record_annoyance_ts(self, user_key: str, now: float) -> None:
        self._prune_annoyance_cache(now)
        self._annoyance_at[user_key] = now
        self._annoyance_at.move_to_end(user_key)
        while len(self._annoyance_at) > _MAX_ANNOYANCE_CACHE_ENTRIES:
            self._annoyance_at.popitem(last=False)

    def _put_silent_poke_streak(self, user_key: str, streak: int, now: float) -> None:
        if streak <= 0:
            self._silent_poke_streaks.pop(user_key, None)
            return
        self._silent_poke_streaks[user_key] = (int(streak), float(now))
        self._silent_poke_streaks.move_to_end(user_key)
        while len(self._silent_poke_streaks) > _MAX_ANNOYANCE_CACHE_ENTRIES:
            self._silent_poke_streaks.popitem(last=False)

    def _remember_silent_poke_event(self, event_key: str, now: float) -> None:
        if not event_key:
            return
        self._silent_poke_events[event_key] = float(now)
        self._silent_poke_events.move_to_end(event_key)
        while len(self._silent_poke_events) > _MAX_ANNOYANCE_CACHE_ENTRIES:
            self._silent_poke_events.popitem(last=False)

    def bind_identity(self, identity: Any) -> None:
        """Bind an IdentityService so affection tracks unified cross-platform person_ids."""
        self._identity = identity

    def _get_identity(self) -> Any:
        if self._identity is not None:
            return self._identity
        runtime = getattr(self.store, "runtime", None)
        return getattr(runtime, "identity", None) if runtime is not None else None

    @property
    def scope(self) -> str:
        return self.store.vault.digest(
            "affection", self.s.namespace, self.s.onebot_self_id, self.s.qq_app_id
        )

    def _bot_id(self, platform: str) -> str:
        if platform == "onebot":
            return self.s.onebot_self_id
        if platform == "qq":
            return self.s.qq_app_id
        binding = self.s.social_owner_bindings.get(platform)
        if binding is not None and binding.bot_id:
            return binding.bot_id
        mod = chat_module(self.s, platform)
        if mod is not None and hasattr(mod, "bot_id_for"):
            resolved = str(mod.bot_id_for(platform) or "").strip()
            if resolved:
                return resolved
        if platform == "telegram":
            return "telegram"
        return ""

    def _legacy_user_key(self, platform: str, user_id: str) -> str:
        return self.store.vault.digest("affection-user", self.scope, platform, user_id)

    def _person_key(self, person_id: str) -> str:
        return self.store.vault.digest("affection-person", self.scope, person_id)

    def _user_key(self, platform: str, user_id: str) -> str:
        identity = self._get_identity()
        if identity is not None:
            pid = identity.cached_person_id(platform, user_id)
            if pid is not None:
                return self._person_key(pid)
        return self._legacy_user_key(platform, user_id)

    def _subject(self, platform: str, user_id: str, bot_id: str | None = None) -> str:
        resolved_bot = bot_id if bot_id is not None else self._bot_id(platform)
        return self.store.vault.digest("subject", self.s.namespace, platform, resolved_bot, user_id)

    def _today_str(self, now: float | None = None) -> str:
        stamp = self.clock() if now is None else now
        try:
            tz = ZoneInfo(self.s.bot_timezone)
        except ZoneInfoNotFoundError:
            tz = ZoneInfo("UTC")
        return datetime.fromtimestamp(stamp, UTC).astimezone(tz).date().isoformat()

    def is_owner_id(self, platform: str, user_id: str) -> bool:
        uid = str(user_id or "").strip()
        if not uid:
            return False
        if is_configured_owner_id(self.s, platform, uid):
            return True
        identity = self._get_identity()
        return bool(identity is not None and identity.is_owner_account(platform, uid))

    def _is_known_bot(self, platform: str, user_id: str, bot_id: str = "") -> bool:
        uid = str(user_id or "").strip()
        if not uid:
            return False
        if is_known_bot_id(self.s, platform, uid, bot_id):
            return True
        resolved = self._bot_id(platform)
        return bool(resolved and uid == resolved)

    def _seed_owner_caches(self, identity: Any = None, *, identity_ready: bool = False) -> None:
        owner_caps = TIER_CAPS[6]
        for plat, uid in configured_owner_accounts(self.s):
            uk = self._user_key(plat, uid)
            if uk not in self._user_scores:
                self._put_user_score(uk, (120, True))
            subj = self._subject(plat, uid)
            if subj not in self._subject_multipliers:
                self._put_subject_multiplier(subj, owner_caps.budget_multiplier)
            binding = self.s.social_owner_bindings.get(plat)
            if binding is not None and binding.user_id == uid:
                subj_b = self._subject(plat, binding.user_id, binding.bot_id)
                if subj_b not in self._subject_multipliers:
                    self._put_subject_multiplier(subj_b, owner_caps.budget_multiplier)
        if identity is not None and (identity_ready or getattr(identity, "initialized", False)):
            ok = self._person_key("owner")
            if ok not in self._user_scores:
                self._put_user_score(ok, (120, True))
            if "owner" not in self._person_scores:
                self._put_person_score("owner", self._user_scores[ok][0])
            for plat, uid in identity.linked_accounts_cached("owner"):
                subj = self._subject(plat, uid)
                if subj not in self._subject_multipliers:
                    self._put_subject_multiplier(subj, owner_caps.budget_multiplier)

    def _update_caches(
        self,
        platform: str,
        user_id: str,
        score: int,
        *,
        is_owner: bool,
        bot_id: str | None = None,
        person_id: str | None = None,
        identity: Any = None,
    ) -> AffectionCapabilities:
        bounded = clamp_score(score, is_owner=is_owner)
        caps = capabilities_for_score(bounded, is_owner=is_owner)
        if person_id is not None and identity is not None:
            pk = self._person_key(person_id)
            self._put_user_score(pk, (bounded, is_owner))
            self._put_person_score(person_id, bounded)
            accounts = list(identity.linked_accounts_cached(person_id))
            if platform and user_id and (platform, user_id) not in accounts:
                accounts.append((platform, user_id))
            for plat, uid in accounts:
                self._put_subject_multiplier(self._subject(plat, uid), caps.budget_multiplier)
                if (
                    bot_id is not None
                    and plat == platform
                    and uid == user_id
                    and bot_id != self._bot_id(plat)
                ):
                    self._put_subject_multiplier(
                        self._subject(plat, uid, bot_id), caps.budget_multiplier
                    )
            return caps
        uk = self._legacy_user_key(platform, user_id)
        self._put_user_score(uk, (bounded, is_owner))
        self._put_subject_multiplier(
            self._subject(platform, user_id, bot_id), caps.budget_multiplier
        )
        if bot_id is not None and bot_id != self._bot_id(platform):
            self._put_subject_multiplier(self._subject(platform, user_id), caps.budget_multiplier)
        return caps

    async def _reload_caches_unlocked(
        self, identity: Any = None, *, identity_ready: bool = False
    ) -> None:
        async with self.store.lock:
            user_rows = await self.store.all(
                "SELECT user_key, subject, payload FROM user_affection WHERE scope=? "
                "ORDER BY updated DESC LIMIT ?",
                (self.scope, _MAX_SCORE_CACHE_ENTRIES),
            )
        next_scores: OrderedDict[str, tuple[int, bool]] = OrderedDict()
        next_person_scores: OrderedDict[str, int] = OrderedDict()
        next_mults: OrderedDict[str, Decimal] = OrderedDict()
        next_poke_streaks: OrderedDict[str, tuple[int, float]] = OrderedDict()
        ident_usable = identity is not None and (
            identity_ready or getattr(identity, "initialized", False)
        )
        for row in reversed(user_rows):
            data = self.store.vault.open("affection:" + row["user_key"], row["payload"])
            if not isinstance(data, dict):
                continue
            platform = str(data.get("platform", "onebot"))
            uid = str(data.get("user_id", ""))
            pid = str(data.get("person_id", "")) if data.get("person_id") else ""
            is_owner = (pid == "owner") or (bool(uid) and self.is_owner_id(platform, uid))
            default_score = 120 if is_owner else self.config.initial_score
            score = clamp_score(int(data.get("score", default_score)), is_owner=is_owner)
            caps = capabilities_for_score(score, is_owner=is_owner)
            next_scores[row["user_key"]] = (score, is_owner)
            if not is_owner:
                streak_val = max(0, int(data.get("silent_poke_streak", 0) or 0))
                if streak_val > 0:
                    last_poke_ts = max(0.0, float(data.get("last_silent_poke_at", 0.0) or 0.0))
                    next_poke_streaks[row["user_key"]] = (streak_val, last_poke_ts)
            if pid:
                next_person_scores[pid] = score
            if uid:
                next_mults[row["subject"]] = caps.budget_multiplier
                next_mults[self._subject(platform, uid)] = caps.budget_multiplier
            if pid and ident_usable:
                for plat, acc_uid in identity.linked_accounts_cached(pid):
                    next_mults[self._subject(plat, acc_uid)] = caps.budget_multiplier
        while len(next_mults) > _MAX_SUBJECT_CACHE_ENTRIES:
            next_mults.popitem(last=False)
        while len(next_poke_streaks) > _MAX_ANNOYANCE_CACHE_ENTRIES:
            next_poke_streaks.popitem(last=False)
        self._user_scores = next_scores
        self._person_scores = next_person_scores
        self._subject_multipliers = next_mults
        self._silent_poke_streaks = next_poke_streaks
        self._seed_owner_caches(identity, identity_ready=identity_ready)

    async def initialize(self) -> None:
        identity = self._get_identity()
        did_init = False
        async with self.init_lock:
            if self.initialized:
                if (
                    identity is not None
                    and getattr(identity, "initialized", False)
                    and not self._migrated_to_person
                ):
                    await self._migrate_to_identity_unlocked(identity)
                return
            self.env_config = AffectionConfig.from_settings(self.s)
            async with self.store.transaction():
                for stmt in SCHEMA.split(";"):
                    sql = stmt.strip()
                    if sql:
                        await self.store.db.execute(sql)
            async with self.store.lock:
                cfg_row = await self.store.one(
                    "SELECT payload FROM admin_config WHERE key='affection'"
                )
            if cfg_row:
                saved = self.store.vault.open("admin:affection", cfg_row[0])
                merged = (
                    {**self.env_config.model_dump(), **saved} if isinstance(saved, dict) else saved
                )
                self.config = AffectionConfig.model_validate(merged)
                self.overridden = True
            else:
                self.config = self.env_config
                self.overridden = False

            await self._reload_caches_unlocked(identity)
            if identity is not None and getattr(identity, "initialized", False):
                await self._migrate_to_identity_unlocked(identity)
            self.initialized = True
            did_init = True

        # Self-heal any inconsistent score == 0 && !muted records outside init_lock/_lock.
        if (
            did_init
            and self.config.enabled
            and any(score == 0 and not own for score, own in self._user_scores.values())
        ):
            ident_ready = identity is not None and getattr(identity, "initialized", False)
            mod_ready = (
                identity is None and getattr(self.store.runtime, "moderation", None) is not None
            )
            if ident_ready or mod_ready:
                await self.reconcile_zero_mutes(_ensure_identity=False)

    async def person_scores_snapshot(self) -> dict[str, int]:
        await self.initialize()
        await self._ensure_identity_ready()
        snapshot = dict(self._person_scores)
        snapshot.setdefault("owner", 120)
        return snapshot

    async def refresh_person_caches(self, person_id: str) -> None:
        await self.initialize()
        identity = await self._ensure_identity_ready()
        if identity is None:
            return
        is_owner = person_id == "owner"
        pk = self._person_key(person_id)
        async with self.store.lock:
            row = await self.store.one(
                "SELECT payload FROM user_affection WHERE user_key=? AND scope=?",
                (pk, self.scope),
            )
        if row:
            opened = self.store.vault.open("affection:" + pk, row["payload"])
            if isinstance(opened, dict):
                score = clamp_score(
                    int(opened.get("score", 120 if is_owner else self.config.initial_score)),
                    is_owner=is_owner,
                )
                self._update_caches(
                    str(opened.get("platform", "onebot")),
                    str(opened.get("user_id", "")),
                    score,
                    is_owner=is_owner,
                    person_id=person_id,
                    identity=identity,
                )
                return
        accounts = identity.linked_accounts_cached(person_id)
        default_score = 120 if is_owner else self.config.initial_score
        caps = capabilities_for_score(default_score, is_owner=is_owner)
        self._put_user_score(pk, (default_score, is_owner))
        for plat, uid in accounts:
            self._put_subject_multiplier(self._subject(plat, uid), caps.budget_multiplier)

    async def profile(
        self,
        platform: str,
        user_id: str,
        nickname: str = "",
        *,
        subject: str | None = None,
    ) -> dict[str, Any]:
        del subject
        await self.initialize()
        uid = _validate_platform_user(platform, user_id)
        identity = await self._ensure_identity_ready()
        pid = (
            await identity.resolve_person_id(platform, uid, nickname, create=False)
            if identity is not None
            else None
        )
        now = float(self.clock())
        today = self._today_str(now)
        is_owner = (pid == "owner") or self.is_owner_id(platform, uid)
        user_key = (
            self._person_key(pid) if pid is not None else self._legacy_user_key(platform, uid)
        )
        violations_30d = 0
        async with self.store.lock:
            record, _ = await self._load_user_unlocked(
                platform, uid, nickname, today, person_id=pid
            )
            if not is_owner:
                row = await self.store.one(
                    "SELECT COUNT(*) AS cnt FROM affection_events "
                    "WHERE scope=? AND user_key=? AND created>=?",
                    (self.scope, user_key, now - 30 * 86400),
                )
                violations_30d = int(row["cnt"]) if row else 0
        if pid is not None and identity is not None:
            self._update_caches(
                platform,
                uid,
                record["score"],
                is_owner=is_owner,
                person_id=pid,
                identity=identity,
            )
        elif identity is None:
            self._update_caches(platform, uid, record["score"], is_owner=is_owner)
        return self._build_profile_dict(record, person_id=pid, violations_30d=violations_30d)

    async def capabilities_for(self, message: Message) -> AffectionCapabilities:
        await self.initialize()
        identity = await self._ensure_identity_ready()
        if not self.config.enabled or (
            identity is None and message.platform not in LEGACY_AFFECTION_PLATFORMS
        ):
            is_owner = self.is_owner_id(message.platform, message.user_id)
            return _neutral_unlocked_caps(
                tier="owner_bond" if is_owner else "disabled",
                tier_label="专属羁绊 (Owner)" if is_owner else "功能未启用",
            )
        if self._is_known_bot(message.platform, message.user_id, message.bot_id):
            return _neutral_unlocked_caps(tier="bot_bypass", tier_label="Bot 豁免")

        pid = (
            await identity.resolve_person_id(
                message.platform,
                message.user_id,
                message.sender_nickname,
                create=True,
                source="auto",
            )
            if identity is not None
            else None
        )
        is_owner = (pid == "owner") or self.is_owner_id(message.platform, message.user_id)
        uk = (
            self._person_key(pid)
            if pid is not None
            else self._legacy_user_key(message.platform, message.user_id)
        )
        cached = self._user_scores.get(uk)
        if cached is not None:
            self._user_scores.move_to_end(uk)
            score = cached[0]
            caps = capabilities_for_score(score, is_owner=is_owner)
            self._put_subject_multiplier(
                self._subject(message.platform, message.user_id, message.bot_id),
                caps.budget_multiplier,
            )
            if score == 0 and not is_owner:
                await self._reconcile_zero_mute(
                    message.platform,
                    message.user_id,
                    message.sender_nickname,
                    person_id=pid,
                    identity=identity,
                )
            return caps
        today = self._today_str()
        async with self.store.lock:
            record, _ = await self._load_user_unlocked(
                message.platform,
                message.user_id,
                message.sender_nickname,
                today,
                person_id=pid,
            )
        caps = self._update_caches(
            message.platform,
            message.user_id,
            record["score"],
            is_owner=is_owner,
            bot_id=message.bot_id,
            person_id=pid,
            identity=identity,
        )
        if int(record["score"]) == 0 and not is_owner:
            await self._reconcile_zero_mute(
                message.platform,
                message.user_id,
                record["nickname"],
                person_id=pid,
                identity=identity,
            )
        return caps

    async def capabilities_for_batch(
        self, message: Message, members: list[Message] | None = None
    ) -> tuple[AffectionCapabilities, Message]:
        await self.initialize()
        await self._ensure_identity_ready()
        if not self.config.enabled or not members or len(members) <= 1:
            return (await self.capabilities_for(message), message)
        for owner_msg in reversed(members):
            if self.is_owner_id(owner_msg.platform, owner_msg.user_id):
                return (await self.capabilities_for(owner_msg), owner_msg)
        non_bots = [m for m in members if not self._is_known_bot(m.platform, m.user_id, m.bot_id)]
        if not non_bots:
            return (await self.capabilities_for(message), message)
        addressed = [m for m in non_bots if m.addressed]
        pool = addressed if addressed else non_bots
        best_caps: AffectionCapabilities | None = None
        best_msg: Message | None = None
        for candidate in reversed(pool):
            caps = await self.capabilities_for(candidate)
            if best_caps is None or caps.level > best_caps.level:
                best_caps = caps
                best_msg = candidate
        if best_caps is None or best_msg is None:
            return (await self.capabilities_for(message), message)
        return (best_caps, best_msg)

    def budget_multiplier_for_subject(self, subject: str) -> Decimal:
        if not self.config.enabled:
            return Decimal("1")
        mult = self._subject_multipliers.get(subject)
        if mult is not None:
            self._subject_multipliers.move_to_end(subject)
            return mult
        return Decimal("1")

    def adjust_reply_threshold(self, message: Message | None, base_threshold: float) -> float:
        base = float(base_threshold)
        if not self.config.enabled or message is None:
            return base
        if self._is_known_bot(message.platform, message.user_id, message.bot_id):
            return base
        is_owner = self.is_owner_id(message.platform, message.user_id)
        uk = self._user_key(message.platform, message.user_id)
        cached = self._user_scores.get(uk)
        if cached is not None:
            self._user_scores.move_to_end(uk)
        score = (
            cached[0] if cached is not None else (120 if is_owner else self.config.initial_score)
        )
        lvl = level_for_score(score, is_owner=is_owner)
        if lvl == 0:
            return round(base + 1.0, 4)
        if lvl == 1:
            return 0.95
        if lvl == 2:
            return round(min(0.95, base + 0.16), 4)
        if lvl == 3:
            return round(base, 4)
        if lvl == 4:
            return round(max(0.15, base - 0.08), 4)
        if lvl == 5:
            return round(max(0.12, base - 0.14), 4)
        return round(max(0.10, base - 0.20), 4)

    def _is_currently_muted(
        self,
        platform: str,
        user_id: str,
        *,
        person_id: str | None = None,
        identity: Any = None,
        muted_uids: set[str] | None = None,
    ) -> bool:
        if person_id == "owner" or self.is_owner_id(platform, user_id):
            return False
        muted_set = set(self.s.muted_user_ids) if muted_uids is None else muted_uids
        if platform == "onebot" and user_id in muted_set:
            return True
        ident = identity if identity is not None else self._get_identity()
        if ident is None:
            return False
        if ident.is_muted(platform, user_id):
            return True
        if person_id is not None:
            if getattr(ident, "_person_muted", {}).get(person_id, False):
                return True
            if any(
                (p == "onebot" and u in muted_set) or ident.is_muted(p, u)
                for p, u in ident.linked_accounts_cached(person_id)
            ):
                return True
        return False

    async def _maybe_mute_zero(
        self,
        platform: str,
        user_id: str,
        nickname: str,
        moderation: Any = None,
        *,
        person_id: str | None = None,
    ) -> bool:
        if person_id == "owner" or self.is_owner_id(platform, user_id):
            return False
        mod = (
            moderation
            if moderation is not None
            else getattr(self.store.runtime, "moderation", None)
        )
        identity = self._get_identity()
        if identity is not None and person_id is not None:
            await identity.set_person_muted(
                person_id, True, moderation=mod, source="ai_affection_zero"
            )
            return True
        if platform != "onebot" or mod is None:
            return False
        if hasattr(mod, "mute_by_affection"):
            await mod.mute_by_affection(user_id, nickname)
            return True
        if hasattr(mod, "set_muted"):
            await mod.set_muted(user_id, True)
            return True
        return False

    async def _reconcile_zero_mute(
        self,
        platform: str,
        user_id: str,
        nickname: str = "",
        *,
        person_id: str | None = None,
        identity: Any = None,
        moderation: Any = None,
    ) -> bool:
        """Self-heal an inconsistent score == 0 && !muted state outside self._lock."""
        if not self.config.enabled:
            return False
        if (
            person_id == "owner"
            or self.is_owner_id(platform, user_id)
            or self._is_known_bot(platform, user_id)
        ):
            return False
        ident = identity if identity is not None else self._get_identity()
        if self._is_currently_muted(platform, user_id, person_id=person_id, identity=ident):
            return False
        resolved_pid = person_id
        if resolved_pid is None and ident is not None and getattr(ident, "initialized", False):
            resolved_pid = await ident.resolve_person_id(
                platform, user_id, nickname, create=True, source="auto"
            )
            if resolved_pid == "owner":
                return False
        return await self._maybe_mute_zero(
            platform, user_id, nickname, moderation=moderation, person_id=resolved_pid
        )

    def _zero_unmuted_entry(
        self, opened: Any, *, identity: Any, muted_uids: set[str]
    ) -> tuple[str, str, str, str | None] | None:
        if not isinstance(opened, dict):
            return None
        plat = str(opened.get("platform", "onebot"))
        uid = str(opened.get("user_id", ""))
        if not uid:
            return None
        pid = str(opened["person_id"]) if opened.get("person_id") else None
        if (
            pid == "owner"
            or self.is_owner_id(plat, uid)
            or self._is_known_bot(plat, uid)
            or uid == self._bot_id(plat)
        ):
            return None
        score = clamp_score(int(opened.get("score", self.config.initial_score)), is_owner=False)
        if score != 0:
            return None
        if self._is_currently_muted(
            plat, uid, person_id=pid, identity=identity, muted_uids=muted_uids
        ):
            return None
        return plat, uid, str(opened.get("nickname", "")), pid

    async def reconcile_zero_mutes(
        self, *, moderation: Any = None, _ensure_identity: bool = True
    ) -> int:
        """Scan persisted rows and self-heal any non-owner record stuck at score == 0 && !muted."""
        if not self.initialized:
            await self.initialize()
        if not self.config.enabled:
            return 0
        identity = await self._ensure_identity_ready() if _ensure_identity else self._get_identity()
        muted_uids = set(self.s.muted_user_ids)
        async with self.store.lock:
            rows = await self.store.all(
                "SELECT user_key, payload FROM user_affection WHERE scope=?",
                (self.scope,),
            )
        to_heal = [
            entry
            for row in rows
            if (
                entry := self._zero_unmuted_entry(
                    self.store.vault.open("affection:" + str(row["user_key"]), row["payload"]),
                    identity=identity,
                    muted_uids=muted_uids,
                )
            )
            is not None
        ]
        healed = 0
        for plat, uid, nickname, pid in to_heal:
            if await self._reconcile_zero_mute(
                plat, uid, nickname, person_id=pid, identity=identity, moderation=moderation
            ):
                healed += 1
        return healed

    async def _resolve_message_actor(self, message: Message) -> tuple[Any, str | None, bool, bool]:
        await self.initialize()
        identity = await self._ensure_identity_ready()
        platform, uid = message.platform, message.user_id
        is_bot = self._is_known_bot(platform, uid, message.bot_id)
        pid = (
            await identity.resolve_person_id(
                platform, uid, message.sender_nickname, create=True, source="auto"
            )
            if identity is not None and not is_bot
            else None
        )
        is_owner = (pid == "owner") or self.is_owner_id(platform, uid)
        return identity, pid, is_owner, is_bot

    def _skipped_update(
        self, platform: str, user_id: str, *, is_owner: bool, reason: str
    ) -> AffectionUpdate:
        score = 120 if is_owner else self.config.initial_score
        caps = capabilities_for_score(score, is_owner=is_owner)
        return AffectionUpdate(
            user_id=user_id,
            platform=platform,
            previous_score=score,
            new_score=score,
            delta=0,
            tier=caps.tier,
            tier_label=caps.tier_label,
            level=caps.level,
            is_owner=is_owner,
            changed=False,
            reason=reason,
            today_positive_gain=0,
        )

    async def _mutate_score_tx(
        self,
        *,
        platform: str,
        user_id: str,
        nickname: str,
        now: float,
        today: str,
        is_owner: bool,
        person_id: str | None,
        identity: Any,
        mutate: Callable[[dict[str, Any], bool, Any], _ScoreMutation],
        bot_id: str | None = None,
        pre_tx: Callable[[], Awaitable[Any]] | None = None,
        count_violations_30d: bool = False,
    ) -> _ScoreTxResult:
        """Shared transactional score mutation template (always acquires self._lock -> store.tx)."""
        user_key = (
            self._person_key(person_id)
            if person_id is not None
            else self._legacy_user_key(platform, user_id)
        )
        violations_30d = 0
        async with self._lock:
            async with self.store.transaction():
                pre_result = await pre_tx() if pre_tx is not None else None
                record, existed = await self._load_user_unlocked(
                    platform, user_id, nickname, today, person_id=person_id
                )
                prev_score = int(record["score"])
                mutation = mutate(record, existed, pre_result)
                new_score = int(mutation.new_score)
                actual_delta = new_score - prev_score
                if not mutation.early_exit and mutation.persist:
                    record.update(mutation.updates)
                    await self._save_user_in_tx(
                        platform, user_id, record, bot_id=bot_id, person_id=person_id
                    )
                if (
                    not mutation.early_exit
                    and mutation.history_kind
                    and (actual_delta != 0 or mutation.allow_zero_history)
                ):
                    await self._append_history_in_tx(
                        user_key=user_key,
                        platform=platform,
                        user_id=user_id,
                        person_id=person_id,
                        nickname=record["nickname"],
                        prev_score=prev_score,
                        new_score=new_score,
                        kind=mutation.history_kind,
                        reason=mutation.history_reason or mutation.reason,
                        now=now,
                        allow_zero=mutation.allow_zero_history,
                    )
                if count_violations_30d and not is_owner:
                    ev_row = await self.store.one(
                        "SELECT COUNT(*) AS cnt FROM affection_events "
                        "WHERE scope=? AND user_key=? AND created>=?",
                        (self.scope, user_key, now - 30 * 86400),
                    )
                    violations_30d = int(ev_row["cnt"]) if ev_row else 0
            caps = self._update_caches(
                platform,
                user_id,
                new_score,
                is_owner=is_owner,
                bot_id=bot_id,
                person_id=person_id,
                identity=identity,
            )
            if mutation.on_commit is not None:
                mutation.on_commit()
        return _ScoreTxResult(
            record=record,
            prev_score=prev_score,
            new_score=new_score,
            delta=actual_delta,
            caps=caps,
            reason=mutation.reason,
            early_exit=mutation.early_exit,
            violations_30d=violations_30d,
        )

    async def _finalize_message_update(
        self,
        tx: _ScoreTxResult,
        *,
        platform: str,
        user_id: str,
        is_owner: bool,
        person_id: str | None,
        identity: Any,
    ) -> AffectionUpdate:
        if tx.early_exit:
            return AffectionUpdate(
                user_id=user_id,
                platform=platform,
                previous_score=tx.prev_score,
                new_score=tx.prev_score,
                delta=0,
                tier=tx.caps.tier,
                tier_label=tx.caps.tier_label,
                level=tx.caps.level,
                is_owner=is_owner,
                changed=False,
                reason=tx.reason,
                today_positive_gain=int(tx.record["today_positive_gain"]),
            )
        blacklisted_now = (not is_owner) and tx.prev_score > 0 and tx.new_score == 0
        if blacklisted_now:
            await self._maybe_mute_zero(
                platform, user_id, tx.record["nickname"], person_id=person_id
            )
        elif not is_owner and tx.new_score == 0:
            await self._reconcile_zero_mute(
                platform, user_id, tx.record["nickname"], person_id=person_id, identity=identity
            )
        return AffectionUpdate(
            user_id=user_id,
            platform=platform,
            previous_score=tx.prev_score,
            new_score=tx.new_score,
            delta=tx.delta,
            tier=tx.caps.tier,
            tier_label=tx.caps.tier_label,
            level=tx.caps.level,
            is_owner=is_owner,
            changed=tx.delta != 0,
            blacklisted_now=blacklisted_now,
            farewell_message=self.config.farewell_message if blacklisted_now else None,
            reason=tx.reason,
            today_positive_gain=int(tx.record["today_positive_gain"]),
        )

    async def apply_turn_delta(
        self,
        message: Message,
        model_delta: int,
        *,
        sandbox_mode: bool = False,
        daily_first_bonus: bool = True,
        reset_silent_poke: bool = True,
        reason: str = "chat",
    ) -> AffectionUpdate:
        identity, pid, is_owner, is_bot = await self._resolve_message_actor(message)
        platform, uid = message.platform, message.user_id
        if not self.config.enabled or is_bot:
            return self._skipped_update(platform, uid, is_owner=is_owner, reason="skipped")

        clamped_model = (
            0
            if isinstance(model_delta, bool) or not isinstance(model_delta, int)
            else max(-35, min(2, model_delta))
        )
        now = float(self.clock())
        today = self._today_str(now)
        clean_reason = _sanitize_reason(reason, self.s, default="chat")
        user_key = (
            self._person_key(pid) if pid is not None else self._legacy_user_key(platform, uid)
        )

        def _mutate(record: dict[str, Any], existed: bool, _pre: Any) -> _ScoreMutation:
            prev_score = int(record["score"])
            today_gain = int(record["today_positive_gain"])
            first_day = str(record["daily_first_day"])

            if prev_score == 0 and not is_owner:
                new_score = 0
                new_today_gain = today_gain
                next_first_day = first_day
            else:
                if sandbox_mode:
                    desired_delta = min(0, clamped_model)
                    next_first_day = first_day
                else:
                    first_bonus = (
                        1
                        if (daily_first_bonus and clamped_model >= 0 and first_day != today)
                        else 0
                    )
                    desired_delta = clamped_model + first_bonus
                    next_first_day = (
                        today if (daily_first_bonus and clamped_model >= 0) else first_day
                    )
                if desired_delta > 0:
                    remaining_cap = max(0, self.config.daily_positive_cap - today_gain)
                    effective_delta = min(desired_delta, remaining_cap)
                else:
                    effective_delta = desired_delta
                new_score = clamp_score(prev_score + effective_delta, is_owner=is_owner)
                new_today_gain = today_gain + max(0, new_score - prev_score)

            actual_delta = new_score - prev_score
            changed = actual_delta != 0
            had_poke_streak = int(record.get("silent_poke_streak", 0) or 0) > 0
            updates: dict[str, Any] = {
                "score": new_score,
                "daily_day": today,
                "today_positive_gain": new_today_gain,
                "daily_first_day": next_first_day,
                "last_reason": clean_reason if (changed or not existed) else record["last_reason"],
                "last_delta": actual_delta if changed else record.get("last_delta", 0),
                "updated_at": now,
            }
            clear_streak = reset_silent_poke and had_poke_streak
            if clear_streak:
                updates["silent_poke_streak"] = 0
                updates["last_silent_poke_at"] = 0.0
            if actual_delta < 0:
                updates["last_negative_at"] = now
                updates["last_recovery_day"] = ""
            return _ScoreMutation(
                new_score=new_score,
                updates=updates,
                persist=existed or not sandbox_mode or changed or clear_streak,
                history_kind="chat" if changed else "",
                history_reason=clean_reason,
                reason=clean_reason,
                on_commit=(
                    (lambda: self._silent_poke_streaks.pop(user_key, None))
                    if clear_streak
                    else None
                ),
            )

        tx = await self._mutate_score_tx(
            platform=platform,
            user_id=uid,
            nickname=message.sender_nickname,
            now=now,
            today=today,
            is_owner=is_owner,
            person_id=pid,
            identity=identity,
            mutate=_mutate,
            bot_id=message.bot_id,
        )
        return await self._finalize_message_update(
            tx, platform=platform, user_id=uid, is_owner=is_owner, person_id=pid, identity=identity
        )

    async def record_violation(
        self,
        message: Message,
        kind: Literal["prompt_injection", "content_blocked"],
    ) -> AffectionUpdate:
        if kind not in VIOLATION_DELTAS:
            raise Rejected("invalid_affection_violation")
        identity, pid, is_owner, is_bot = await self._resolve_message_actor(message)
        platform, uid = message.platform, message.user_id
        if not self.config.enabled or is_bot:
            return self._skipped_update(platform, uid, is_owner=is_owner, reason=kind)

        now = float(self.clock())
        today = self._today_str(now)
        if is_owner and self.config.decouple_safety_violations:
            async with self.store.lock:
                record, _ = await self._load_user_unlocked(
                    platform, uid, message.sender_nickname, today, person_id=pid
                )
            prev_score = int(record["score"])
            caps = self._update_caches(
                platform,
                uid,
                prev_score,
                is_owner=True,
                bot_id=message.bot_id,
                person_id=pid,
                identity=identity,
            )
            return AffectionUpdate(
                user_id=uid,
                platform=platform,
                previous_score=prev_score,
                new_score=prev_score,
                delta=0,
                tier=caps.tier,
                tier_label=caps.tier_label,
                level=caps.level,
                is_owner=True,
                changed=False,
                blacklisted_now=False,
                reason=f"{kind}_owner_immune",
                today_positive_gain=int(record["today_positive_gain"]),
            )

        if self.config.decouple_safety_violations:
            raw_delta = (
                self.config.violation_injection_delta
                if kind == "prompt_injection"
                else self.config.violation_content_delta
            )
        else:
            raw_delta = VIOLATION_DELTAS[kind]
        user_key = (
            self._person_key(pid) if pid is not None else self._legacy_user_key(platform, uid)
        )
        event_key = self.store.vault.digest("affection-violation", self.store.event_key(message))

        async def _insert_violation_event() -> bool:
            await self.store.db.execute(
                "DELETE FROM affection_events WHERE created<?", (now - 30 * 86400,)
            )
            cur = await self.store.db.execute(
                "INSERT OR IGNORE INTO affection_events"
                "(event_key,scope,user_key,kind,delta,created) VALUES (?,?,?,?,?,?)",
                (event_key, self.scope, user_key, kind, raw_delta, now),
            )
            return cur.rowcount == 1

        def _mutate(record: dict[str, Any], _existed: bool, is_fresh: bool) -> _ScoreMutation:
            prev_score = int(record["score"])
            if not is_fresh:
                return _ScoreMutation(
                    new_score=prev_score,
                    persist=False,
                    reason=f"{kind}_duplicate",
                    early_exit=True,
                )
            if is_owner:
                new_score = clamp_score(prev_score + raw_delta, is_owner=True)
            elif self.config.decouple_safety_violations:
                floor = int(self.config.violation_affection_floor)
                new_score = (
                    prev_score
                    if prev_score <= floor
                    else max(floor, clamp_score(prev_score + raw_delta, is_owner=False))
                )
            else:
                new_score = clamp_score(prev_score + raw_delta, is_owner=False)
            actual_delta = new_score - prev_score
            updates: dict[str, Any] = {
                "score": new_score,
                "safety_strikes_total": int(record.get("safety_strikes_total", 0) or 0) + 1,
                "last_violation_at": now,
                "last_negative_at": now,
                "last_recovery_day": "",
                "updated_at": now,
            }
            if actual_delta != 0:
                updates["last_reason"] = kind
                updates["last_delta"] = actual_delta
            floored_zero = (
                actual_delta == 0 and self.config.decouple_safety_violations and not is_owner
            )
            return _ScoreMutation(
                new_score=new_score,
                updates=updates,
                persist=True,
                history_kind="violation" if (actual_delta != 0 or floored_zero) else "",
                history_reason=kind if actual_delta != 0 else f"{kind}_floored",
                allow_zero_history=floored_zero,
                reason=kind,
            )

        tx = await self._mutate_score_tx(
            platform=platform,
            user_id=uid,
            nickname=message.sender_nickname,
            now=now,
            today=today,
            is_owner=is_owner,
            person_id=pid,
            identity=identity,
            mutate=_mutate,
            bot_id=message.bot_id,
            pre_tx=_insert_violation_event,
        )
        return await self._finalize_message_update(
            tx, platform=platform, user_id=uid, is_owner=is_owner, person_id=pid, identity=identity
        )

    async def record_annoyance(self, message: Message, reason: str = "spam") -> AffectionUpdate:
        identity, pid, is_owner, is_bot = await self._resolve_message_actor(message)
        platform, uid = message.platform, message.user_id
        clean_reason = _sanitize_reason(reason, self.s, default="spam")
        if not self.config.enabled or is_bot:
            return self._skipped_update(platform, uid, is_owner=is_owner, reason=clean_reason)

        now = float(self.clock())
        today = self._today_str(now)
        user_key = (
            self._person_key(pid) if pid is not None else self._legacy_user_key(platform, uid)
        )

        def _mutate(record: dict[str, Any], _existed: bool, _pre: Any) -> _ScoreMutation:
            prev_score = int(record["score"])
            last_at = max(
                float(record.get("last_annoyance_at", 0.0) or 0.0),
                self._annoyance_at.get(user_key, 0.0),
            )
            if now - last_at < ANNOYANCE_COOLDOWN_SECONDS:
                return _ScoreMutation(
                    new_score=prev_score,
                    persist=False,
                    reason=f"{clean_reason}_cooldown",
                    early_exit=True,
                )
            new_score = clamp_score(prev_score + ANNOYANCE_DELTA, is_owner=is_owner)
            actual_delta = new_score - prev_score
            updates: dict[str, Any] = {
                "score": new_score,
                "last_annoyance_at": now,
                "last_reason": clean_reason,
                "last_delta": actual_delta,
                "updated_at": now,
            }
            if actual_delta < 0:
                updates["last_negative_at"] = now
                updates["last_recovery_day"] = ""
            return _ScoreMutation(
                new_score=new_score,
                updates=updates,
                persist=True,
                history_kind="annoyance" if actual_delta != 0 else "",
                history_reason=clean_reason,
                reason=clean_reason,
                on_commit=lambda: self._record_annoyance_ts(user_key, now),
            )

        tx = await self._mutate_score_tx(
            platform=platform,
            user_id=uid,
            nickname=message.sender_nickname,
            now=now,
            today=today,
            is_owner=is_owner,
            person_id=pid,
            identity=identity,
            mutate=_mutate,
            bot_id=message.bot_id,
        )
        return await self._finalize_message_update(
            tx, platform=platform, user_id=uid, is_owner=is_owner, person_id=pid, identity=identity
        )

    async def clear_silent_poke_streak(self, message: Message) -> bool:
        """Reset a user's consecutive silent-poke streak when they send substantive speech.

        Uses an O(1) in-memory fast path so normal chat turns for users without an active
        streak perform zero SQLite reads or writes.
        """
        if not self.initialized or not self.config.enabled or not self._silent_poke_streaks:
            return False
        platform, uid = message.platform, message.user_id
        if self._is_known_bot(platform, uid, message.bot_id) or self.is_owner_id(platform, uid):
            return False
        primary_key = self._user_key(platform, uid)
        legacy_key = self._legacy_user_key(platform, uid)
        if (
            primary_key not in self._silent_poke_streaks
            and legacy_key not in self._silent_poke_streaks
        ):
            return False

        identity, pid, is_owner, is_bot = await self._resolve_message_actor(message)
        if not self.config.enabled or is_bot or is_owner:
            return False
        user_key = (
            self._person_key(pid) if pid is not None else self._legacy_user_key(platform, uid)
        )
        now = float(self.clock())
        today = self._today_str(now)
        cleared = False
        async with self._lock:
            async with self.store.transaction():
                record, existed = await self._load_user_unlocked(
                    platform, uid, message.sender_nickname, today, person_id=pid
                )
                if existed and (
                    int(record.get("silent_poke_streak", 0) or 0) > 0
                    or float(record.get("last_silent_poke_at", 0.0) or 0.0) > 0.0
                ):
                    record["silent_poke_streak"] = 0
                    record["last_silent_poke_at"] = 0.0
                    await self._save_user_in_tx(
                        platform,
                        uid,
                        record,
                        bot_id=message.bot_id,
                        person_id=pid,
                    )
                    cleared = True
            self._silent_poke_streaks.pop(user_key, None)
            self._silent_poke_streaks.pop(legacy_key, None)
        return cleared

    async def record_silent_poke(
        self,
        message: Message,
        *,
        count: int = 1,
        event_keys: list[str] | None = None,
    ) -> AffectionUpdate:
        """Apply tiered escalating affection penalty for silent pokes (poking without talking).

        - Owner (BOISER) and known bots are completely immune.
        - Non-owners follow per-level escalating penalty curves (Lv.1-3 default, Lv.4, Lv.5).
        - Re-evaluates the user's current level on every poke step so tier drops apply naturally.
        - Resets streak automatically after `silent_poke_reset_minutes` of inactivity.
        - Deduplicates replayed events via `event_keys` without touching `affection_events`.
        """
        identity, pid, is_owner, is_bot = await self._resolve_message_actor(message)
        platform, uid = message.platform, message.user_id
        if not self.config.enabled or is_bot:
            return self._skipped_update(platform, uid, is_owner=is_owner, reason="silent_poke_skip")
        if is_owner:
            prof = await self.profile(platform, uid, message.sender_nickname)
            return AffectionUpdate(
                user_id=uid,
                platform=platform,
                previous_score=int(prof["score"]),
                new_score=int(prof["score"]),
                delta=0,
                tier=str(prof["tier"]),
                tier_label=str(prof["tier_label"]),
                level=int(prof["level"]),
                is_owner=True,
                changed=False,
                reason="silent_poke_owner_immune",
                today_positive_gain=int(prof["today_positive_gain"]),
                silent_poke_streak=0,
                silent_poke_ignored=False,
            )
        if not self.config.penalize_silent_poke:
            return self._skipped_update(
                platform, uid, is_owner=False, reason="silent_poke_disabled"
            )

        now = float(self.clock())
        today = self._today_str(now)
        user_key = (
            self._person_key(pid) if pid is not None else self._legacy_user_key(platform, uid)
        )
        if event_keys is not None:
            deduped_keys: list[str] = []
            seen_local: set[str] = set()
            for raw_key in event_keys:
                key_str = str(raw_key or "").strip()[:128]
                if key_str and key_str not in seen_local:
                    seen_local.add(key_str)
                    deduped_keys.append(key_str)
                if len(deduped_keys) >= 20:
                    break
            keys = deduped_keys
        else:
            step_count = max(1, min(20, int(count)))
            base_key = self.store.vault.digest("silent-poke", self.store.event_key(message))
            keys = [base_key] if step_count == 1 else [f"{base_key}:{i}" for i in range(step_count)]
        if not keys:
            return self._skipped_update(platform, uid, is_owner=False, reason="silent_poke_empty")

        meta: dict[str, Any] = {"streak": 0, "ignored": False}

        def _mutate(record: dict[str, Any], _existed: bool, _pre: Any) -> _ScoreMutation:
            prev_score = int(record["score"])
            prev_streak = max(0, int(record.get("silent_poke_streak", 0) or 0))
            last_poke_at = max(0.0, float(record.get("last_silent_poke_at", 0.0) or 0.0))
            last_persisted_ek = str(record.get("last_silent_poke_event_key", "") or "")
            window_sec = float(self.config.silent_poke_reset_minutes) * 60.0
            if last_poke_at > 0.0 and (now - last_poke_at) >= window_sec:
                prev_streak = 0

            persisted_recent_list = [
                str(ek or "").strip()[:128]
                for ek in (record.get("recent_silent_poke_event_keys") or ())
                if str(ek or "").strip()
            ]
            if last_persisted_ek and last_persisted_ek not in persisted_recent_list:
                persisted_recent_list.append(last_persisted_ek)
            persisted_recent = set(persisted_recent_list)

            fresh_keys = [
                ek
                for ek in keys
                if ek not in self._silent_poke_events and ek not in persisted_recent
            ]
            if not fresh_keys:
                prev_caps = capabilities_for_score(prev_score, is_owner=False)
                meta["streak"] = prev_streak
                meta["ignored"] = (
                    (prev_score == 0)
                    or (not prev_caps.allow_poke_inbound)
                    or (prev_streak >= self.config.silent_poke_ignore_after)
                )
                return _ScoreMutation(
                    new_score=prev_score,
                    persist=False,
                    reason="silent_poke_duplicate",
                    early_exit=True,
                )

            if prev_score == 0:
                remembered_zero = list(fresh_keys)

                def _commit_zero() -> None:
                    for ek in remembered_zero:
                        self._remember_silent_poke_event(ek, now)

                meta["streak"] = prev_streak
                meta["ignored"] = True
                return _ScoreMutation(
                    new_score=0,
                    persist=False,
                    reason="silent_poke_blacklisted",
                    early_exit=True,
                    on_commit=_commit_zero,
                )

            cur_score = prev_score
            streak = prev_streak
            last_ek = last_persisted_ek
            processed_keys: list[str] = []
            for ek in fresh_keys:
                processed_keys.append(ek)
                last_ek = ek
                if cur_score <= 0:
                    break
                streak += 1
                cur_level = level_for_score(cur_score, is_owner=False)
                step_delta = silent_poke_penalty_for(cur_level, streak, self.config)
                cur_score = clamp_score(cur_score + step_delta, is_owner=False)

            actual_delta = cur_score - prev_score
            reason_tag = f"silent_poke_x{streak}"
            new_caps = capabilities_for_score(cur_score, is_owner=False)
            meta["streak"] = streak
            meta["ignored"] = (
                (cur_score == 0)
                or (not new_caps.allow_poke_inbound)
                or (streak >= self.config.silent_poke_ignore_after)
            )
            for ek in processed_keys:
                if ek not in persisted_recent_list:
                    persisted_recent_list.append(ek)
            persisted_recent_list = persisted_recent_list[-24:]

            def _commit_silent_poke() -> None:
                for ek in processed_keys:
                    self._remember_silent_poke_event(ek, now)
                self._put_silent_poke_streak(user_key, streak, now)

            updates: dict[str, Any] = {
                "score": cur_score,
                "silent_poke_streak": streak,
                "last_silent_poke_at": now,
                "last_silent_poke_event_key": last_ek,
                "recent_silent_poke_event_keys": persisted_recent_list,
                "updated_at": now,
            }
            if actual_delta < 0:
                updates["last_reason"] = reason_tag
                updates["last_delta"] = actual_delta
                updates["last_negative_at"] = now
                updates["last_recovery_day"] = ""
            return _ScoreMutation(
                new_score=cur_score,
                updates=updates,
                persist=True,
                history_kind="silent_poke" if actual_delta != 0 else "",
                history_reason=reason_tag,
                reason=reason_tag,
                on_commit=_commit_silent_poke,
            )

        tx = await self._mutate_score_tx(
            platform=platform,
            user_id=uid,
            nickname=message.sender_nickname,
            now=now,
            today=today,
            is_owner=False,
            person_id=pid,
            identity=identity,
            mutate=_mutate,
            bot_id=message.bot_id,
        )
        base_upd = await self._finalize_message_update(
            tx, platform=platform, user_id=uid, is_owner=False, person_id=pid, identity=identity
        )
        return replace(
            base_upd,
            silent_poke_streak=int(meta["streak"]),
            silent_poke_ignored=bool(meta["ignored"]),
        )

    async def _recover_unmuted_user(
        self,
        *,
        user_key: str,
        default_platform: str,
        default_user_id: str,
        person_id: str | None,
        identity: Any,
    ) -> None:
        now = float(self.clock())
        today = self._today_str(now)
        async with self._lock:
            async with self.store.transaction():
                row = await self.store.one(
                    "SELECT payload FROM user_affection WHERE user_key=?", (user_key,)
                )
                if not row:
                    return
                opened = self.store.vault.open("affection:" + user_key, row["payload"])
                if not isinstance(opened, dict):
                    return
                plat = (
                    str(opened.get("platform", default_platform))
                    if person_id is not None
                    else default_platform
                )
                uid = (
                    str(opened.get("user_id", default_user_id))
                    if person_id is not None
                    else default_user_id
                )
                record = self._normalize_record(
                    opened,
                    plat,
                    uid,
                    "",
                    today,
                    is_owner=False,
                    person_id=person_id,
                )
                prev_score = int(record["score"])
                if prev_score != 0:
                    return
                recovered = clamp_score(self.config.unmute_recovery_score, is_owner=False)
                record.update(
                    score=recovered,
                    silent_poke_streak=0,
                    last_silent_poke_at=0.0,
                    last_reason="unmute_recovery",
                    last_delta=recovered,
                    updated_at=now,
                )
                await self._save_user_in_tx(plat, uid, record, person_id=person_id)
                if recovered != prev_score:
                    await self._append_history_in_tx(
                        user_key=user_key,
                        platform=plat,
                        user_id=uid,
                        person_id=person_id,
                        nickname=record["nickname"],
                        prev_score=prev_score,
                        new_score=recovered,
                        kind="unmute_recovery",
                        reason="unmute_recovery",
                        now=now,
                    )
            self._silent_poke_streaks.pop(user_key, None)
            self._update_caches(
                plat,
                uid,
                recovered,
                is_owner=False,
                person_id=person_id,
                identity=identity if person_id is not None else None,
            )

    async def on_unmute_person(self, person_id: str) -> None:
        await self.initialize()
        identity = await self._ensure_identity_ready()
        if identity is None or person_id == "owner":
            return
        await self._recover_unmuted_user(
            user_key=self._person_key(person_id),
            default_platform="onebot",
            default_user_id="",
            person_id=person_id,
            identity=identity,
        )

    async def on_unmute(self, user_id: str, platform: str = "onebot") -> None:
        await self.initialize()
        identity = await self._ensure_identity_ready()
        uid = str(user_id or "").strip()
        if not uid or self.is_owner_id(platform, uid) or self._is_known_bot(platform, uid):
            return
        try:
            uid = _validate_platform_user(platform, uid)
        except Rejected:
            return
        if identity is not None:
            pid = await identity.resolve_person_id(platform, uid, create=False)
            if pid is None:
                return
            await self.on_unmute_person(pid)
            return
        await self._recover_unmuted_user(
            user_key=self._legacy_user_key(platform, uid),
            default_platform=platform,
            default_user_id=uid,
            person_id=None,
            identity=None,
        )

    async def set_user_score(
        self,
        user_id: str,
        score: int,
        *,
        platform: str = "onebot",
        nickname: str = "",
        reason: str = "admin_set",
        moderation: Any = None,
    ) -> dict[str, Any]:
        await self.initialize()
        identity = await self._ensure_identity_ready()
        uid = _validate_platform_user(platform, user_id)
        if uid == self._bot_id(platform):
            raise Rejected("protected_identity")
        if isinstance(score, bool) or not isinstance(score, int):
            raise Rejected("invalid_affection_score")

        pid = (
            await identity.resolve_person_id(platform, uid, nickname, create=True, source="auto")
            if identity is not None
            else None
        )
        is_owner = (pid == "owner") or self.is_owner_id(platform, uid)
        target_score = clamp_score(score, is_owner=is_owner)
        now = float(self.clock())
        today = self._today_str(now)
        clean_reason = _sanitize_reason(reason, self.s, default="admin_set")

        user_key = (
            self._person_key(pid) if pid is not None else self._legacy_user_key(platform, uid)
        )

        def _mutate(record: dict[str, Any], _existed: bool, _pre: Any) -> _ScoreMutation:
            prev_score = int(record["score"])
            actual_delta = target_score - prev_score
            updates: dict[str, Any] = {
                "score": target_score,
                "silent_poke_streak": 0,
                "last_silent_poke_at": 0.0,
                "last_reason": clean_reason,
                "last_delta": actual_delta,
                "updated_at": now,
            }
            self._silent_poke_streaks.pop(user_key, None)
            if actual_delta < 0:
                updates["last_negative_at"] = now
                updates["last_recovery_day"] = ""
            return _ScoreMutation(
                new_score=target_score,
                updates=updates,
                persist=True,
                history_kind="admin" if actual_delta != 0 else "",
                history_reason=clean_reason,
                reason=clean_reason,
            )

        tx = await self._mutate_score_tx(
            platform=platform,
            user_id=uid,
            nickname=nickname,
            now=now,
            today=today,
            is_owner=is_owner,
            person_id=pid,
            identity=identity,
            mutate=_mutate,
            count_violations_30d=True,
        )

        mod = (
            moderation
            if moderation is not None
            else getattr(self.store.runtime, "moderation", None)
        )
        if not is_owner:
            await self._sync_mute_after_admin_score(
                platform,
                uid,
                tx.record["nickname"],
                target_score,
                person_id=pid,
                identity=identity,
                moderation=mod,
            )
        return self._build_profile_dict(tx.record, person_id=pid, violations_30d=tx.violations_30d)

    async def _sync_mute_after_admin_score(
        self,
        platform: str,
        uid: str,
        nickname: str,
        target_score: int,
        *,
        person_id: str | None,
        identity: Any,
        moderation: Any,
    ) -> None:
        if identity is not None and person_id is not None:
            if target_score == 0:
                await identity.set_person_muted(
                    person_id, True, moderation=moderation, source="ai_affection_zero"
                )
            elif target_score > 0 and (
                identity.is_muted(platform, uid)
                or (platform == "onebot" and uid in set(self.s.muted_user_ids))
            ):
                await identity.set_person_muted(person_id, False, moderation=moderation)
        elif platform == "onebot" and moderation is not None:
            if target_score == 0:
                await self._maybe_mute_zero(platform, uid, nickname, moderation=moderation)
            elif target_score > 0 and uid in set(self.s.muted_user_ids):
                if hasattr(moderation, "set_muted"):
                    await moderation.set_muted(uid, False)

    def _clear_deleted_caches_unlocked(
        self,
        platform: str,
        uid: str,
        user_key: str,
        *,
        is_owner: bool,
        person_id: str | None,
        identity: Any,
    ) -> None:
        self._annoyance_at.pop(user_key, None)
        self._silent_poke_streaks.pop(user_key, None)
        if person_id is not None:
            self._person_scores.pop(person_id, None)
        if is_owner:
            self._update_caches(
                platform, uid, 120, is_owner=True, person_id=person_id, identity=identity
            )
            return
        self._user_scores.pop(user_key, None)
        if person_id is not None and identity is not None:
            for plat, acc_uid in identity.linked_accounts_cached(person_id):
                self._subject_multipliers.pop(self._subject(plat, acc_uid), None)
        else:
            self._subject_multipliers.pop(self._subject(platform, uid), None)

    async def _sync_unmute_after_delete(
        self,
        platform: str,
        uid: str,
        *,
        person_id: str | None,
        identity: Any,
        moderation: Any,
    ) -> None:
        if identity is not None and person_id is not None:
            aff_muted = False
            if moderation is not None and callable(getattr(moderation, "is_affection_muted", None)):
                for plat, acc_uid in identity.linked_accounts_cached(person_id):
                    if plat == "onebot" and await moderation.is_affection_muted(acc_uid):
                        aff_muted = True
                        break
            if not aff_muted and hasattr(identity, "person_mute_source"):
                aff_muted = (await identity.person_mute_source(person_id)) == "ai_affection_zero"
            if aff_muted:
                await identity.set_person_muted(person_id, False, moderation=moderation)
        elif platform == "onebot" and moderation is not None:
            is_aff_muted = getattr(moderation, "is_affection_muted", None)
            if callable(is_aff_muted) and await is_aff_muted(uid):
                await moderation.set_muted(uid, False)

    async def delete_user_score(
        self,
        user_id: str,
        *,
        platform: str = "onebot",
        moderation: Any = None,
    ) -> bool:
        await self.initialize()
        identity = await self._ensure_identity_ready()
        uid = _validate_platform_user(platform, user_id)
        pid = (
            await identity.resolve_person_id(platform, uid, create=False)
            if identity is not None
            else None
        )
        if identity is not None and pid is None:
            return False
        user_key = (
            self._person_key(pid) if pid is not None else self._legacy_user_key(platform, uid)
        )
        is_owner = (pid == "owner") or self.is_owner_id(platform, uid)

        now = float(self.clock())
        async with self._lock:
            async with self.store.transaction():
                existing_row = await self.store.one(
                    "SELECT payload FROM user_affection WHERE user_key=? AND scope=?",
                    (user_key, self.scope),
                )
                cur = await self.store.db.execute(
                    "DELETE FROM user_affection WHERE user_key=? AND scope=?",
                    (user_key, self.scope),
                )
                deleted = cur.rowcount > 0
                if deleted and existing_row:
                    opened = self.store.vault.open("affection:" + user_key, existing_row["payload"])
                    if isinstance(opened, dict):
                        default_score = 120 if is_owner else self.config.initial_score
                        prev_score = clamp_score(
                            int(opened.get("score", default_score)), is_owner=is_owner
                        )
                        if prev_score != default_score:
                            await self._append_history_in_tx(
                                user_key=user_key,
                                platform=str(opened.get("platform", platform)),
                                user_id=str(opened.get("user_id", uid)),
                                person_id=pid,
                                nickname=str(opened.get("nickname", "")),
                                prev_score=prev_score,
                                new_score=default_score,
                                kind="admin_reset",
                                reason="admin_reset",
                                now=now,
                            )
            self._clear_deleted_caches_unlocked(
                platform, uid, user_key, is_owner=is_owner, person_id=pid, identity=identity
            )

        mod = (
            moderation
            if moderation is not None
            else getattr(self.store.runtime, "moderation", None)
        )
        if not is_owner:
            await self._sync_unmute_after_delete(
                platform, uid, person_id=pid, identity=identity, moderation=mod
            )
        return deleted

    async def set_config(self, value: AffectionConfig | None) -> dict[str, Any]:
        await self.initialize()
        if value is not None and not isinstance(value, AffectionConfig):
            raise ValueError("Expected a validated AffectionConfig")
        effective = self.env_config if value is None else value
        async with self._lock:
            async with self.store.transaction():
                if value is None:
                    await self.store.db.execute("DELETE FROM admin_config WHERE key='affection'")
                else:
                    await self.store.db.execute(
                        "INSERT INTO admin_config VALUES ('affection',?) ON CONFLICT(key) "
                        "DO UPDATE SET payload=excluded.payload",
                        (self.store.vault.seal("admin:affection", value.model_dump(mode="json")),),
                    )
            self.config = effective
            self.overridden = value is not None
        return await self.status()

    def _check_cooldown_candidate(
        self,
        opened: Any,
        *,
        today: str,
        ref_now: float,
        target: int,
        days_sec: float,
        muted_uids: set[str],
        identity: Any,
    ) -> tuple[str, str, str | None, dict[str, Any], int, int] | None:
        if not isinstance(opened, dict):
            return None
        plat = str(opened.get("platform", "onebot"))
        uid = str(opened.get("user_id", ""))
        if not uid:
            return None
        pid = str(opened["person_id"]) if opened.get("person_id") else None
        is_owner = (pid == "owner") or self.is_owner_id(plat, uid)
        if is_owner or self._is_known_bot(plat, uid) or uid == self._bot_id(plat):
            return None
        record = self._normalize_record(opened, plat, uid, "", today, is_owner=False, person_id=pid)
        score = int(record["score"])
        if score == 0 or score >= target:
            return None
        if self._is_currently_muted(
            plat, uid, person_id=pid, identity=identity, muted_uids=muted_uids
        ):
            return None

        last_neg = float(record.get("last_negative_at", 0.0) or 0.0)
        last_rec_day = str(record.get("last_recovery_day", "") or "")
        updated_at = float(record.get("updated_at", 0.0) or 0.0)
        if last_rec_day == today:
            return None
        if last_neg > 0:
            if (ref_now - last_neg) < days_sec:
                return None
        elif last_rec_day:
            pass
        elif updated_at <= 0 or (ref_now - updated_at) < days_sec:
            return None

        new_score = min(target, score + 1)
        delta = new_score - score
        if delta <= 0:
            return None
        return plat, uid, pid, record, score, new_score

    async def run_cooldown_recovery(self, *, now: float | None = None) -> int:
        await self.initialize()
        if not self.config.enabled or self.config.cooldown_recovery_days <= 0:
            return 0
        identity = await self._ensure_identity_ready()
        target = int(self.config.cooldown_recovery_target)
        days_sec = self.config.cooldown_recovery_days * 86400.0
        ref_now = float(self.clock() if now is None else now)
        today = self._today_str(ref_now)
        muted_uids = set(self.s.muted_user_ids)

        # Phase 1: snapshot candidate rows under read lock, then decrypt & filter without holding
        # either self._lock or a SQLite BEGIN IMMEDIATE write transaction.
        async with self.store.lock:
            rows = await self.store.all(
                "SELECT user_key, payload FROM user_affection WHERE scope=?",
                (self.scope,),
            )

        candidates: list[tuple[str, Any, dict[str, Any]]] = []
        zero_unmuted: list[tuple[str, str, str, str | None]] = []
        for row in rows:
            user_key = str(row["user_key"])
            payload = row["payload"]
            opened = self.store.vault.open("affection:" + user_key, payload)
            if (
                self._check_cooldown_candidate(
                    opened,
                    today=today,
                    ref_now=ref_now,
                    target=target,
                    days_sec=days_sec,
                    muted_uids=muted_uids,
                    identity=identity,
                )
                is not None
            ):
                candidates.append((user_key, payload, opened))
            elif (
                entry := self._zero_unmuted_entry(opened, identity=identity, muted_uids=muted_uids)
            ) is not None:
                zero_unmuted.append(entry)

        recovered_count = 0
        if candidates:
            # Phase 2: open write tx only for rows qualifying for recovery, re-verifying against
            # concurrent updates before writing.
            async with self._lock:
                if not self.config.enabled or self.config.cooldown_recovery_days <= 0:
                    return 0
                cur_target = int(self.config.cooldown_recovery_target)
                cur_days_sec = self.config.cooldown_recovery_days * 86400.0
                cur_muted_uids = set(self.s.muted_user_ids)
                async with self.store.transaction():
                    for user_key, orig_payload, orig_opened in candidates:
                        fresh = await self.store.one(
                            "SELECT payload FROM user_affection WHERE user_key=? AND scope=?",
                            (user_key, self.scope),
                        )
                        if not fresh:
                            continue
                        fresh_payload = fresh["payload"]
                        opened = (
                            orig_opened
                            if fresh_payload == orig_payload
                            else self.store.vault.open("affection:" + user_key, fresh_payload)
                        )
                        checked = self._check_cooldown_candidate(
                            opened,
                            today=today,
                            ref_now=ref_now,
                            target=cur_target,
                            days_sec=cur_days_sec,
                            muted_uids=cur_muted_uids,
                            identity=identity,
                        )
                        if checked is None:
                            continue
                        plat, uid, pid, record, score, new_score = checked
                        delta = new_score - score
                        record.update(
                            score=new_score,
                            last_recovery_day=today,
                            last_reason="cooldown_recovery",
                            last_delta=delta,
                            updated_at=ref_now,
                        )
                        await self._save_user_in_tx(plat, uid, record, person_id=pid)
                        saved_key = (
                            self._person_key(pid)
                            if pid is not None
                            else self._legacy_user_key(plat, uid)
                        )
                        await self._append_history_in_tx(
                            user_key=saved_key,
                            platform=plat,
                            user_id=uid,
                            person_id=pid,
                            nickname=record["nickname"],
                            prev_score=score,
                            new_score=new_score,
                            kind="cooldown_recovery",
                            reason="cooldown_recovery",
                            now=ref_now,
                        )
                        self._update_caches(
                            plat,
                            uid,
                            new_score,
                            is_owner=False,
                            person_id=pid,
                            identity=identity,
                        )
                        recovered_count += 1

        # Phase 3 (outside self._lock): self-heal any inconsistent score == 0 && !muted rows.
        for plat, uid, nickname, pid in zero_unmuted:
            await self._reconcile_zero_mute(plat, uid, nickname, person_id=pid, identity=identity)
        return recovered_count
