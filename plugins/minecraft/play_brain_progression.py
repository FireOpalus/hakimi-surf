"""Progression stage tracking, build-idea ring, ledger sync, and cave descent observation."""

from __future__ import annotations

import asyncio
import logging
import math
import re
from typing import Any

from hakimi_plugin_sdk.mc_common import (
    build_plan_dedupe_key,
    localize_mc_terms,
    strip_leading_mc_prefix,
)

from .play_brain_models import (
    _COLLAPSE_WS_RE,
    _DAILY_RECAP_DATE_RE,
    _DEATH_DESPAWN_SECONDS,
    _MAX_DAILY_RECAP_CHATS,
    _MAX_DAILY_RECAP_MILESTONES,
    _MAX_DAILY_RECAP_PLAYERS,
    _MAX_PENDING_BUILD_IDEAS,
    _MILESTONE_WORTHY_STAGES,
    _PLAYER_NAME_RE,
    _PROGRESSION_STAGE_LABELS,
    _PROGRESSION_STAGE_ORDER,
    _PROGRESSION_STATE_KEY,
    DailyRecapState,
    _clean_text,
    _sanitize_text,
    _scrub_patterns,
    normalize_dimension,
    normalize_item_alias,
)
from .play_brain_objectives import SurvivalObjective
from .play_brain_recap import (
    _merge_daily_milestones,
    _merge_unique_bounded,
    _pick_higher_stage,
    _resolve_daily_chats,
)

log = logging.getLogger("hakimi_plugin_minecraft")

_GEAR_SUMMARY_PRIORITY: tuple[str, ...] = (
    "netherite_pickaxe",
    "diamond_pickaxe",
    "iron_pickaxe",
    "stone_pickaxe",
    "wooden_pickaxe",
    "diamond_sword",
    "iron_sword",
    "shield",
    "diamond_chestplate",
    "iron_chestplate",
    "golden_helmet",
    "golden_boots",
    "water_bucket",
    "flint_and_steel",
    "ender_eye",
    "blaze_rod",
    "obsidian",
)


_STAGE_PUBLIC_FLAVORS: dict[str, str] = {
    "stone": "在 MC 里终于解锁石器阶段啦，告别木头工具咯~",
    "iron": "在 MC 里终于解锁铁器阶段啦，挖矿干活顺手多了~",
    "shelter_camp": "在 MC 里搭好自己的小营地啦，晚上终于能安心落脚~",
    "diamond": "在 MC 里终于解锁钻石阶段啦，闪闪发光超有成就感~",
    "nether_prep": "在 MC 里已经做好下界筹备啦，准备去新维度探险~",
    "nether": "在 MC 里踏进下界探索啦，岩浆和奇景都超震撼~",
    "end_prep": "在 MC 里进入末地筹备阶段啦，离终极冒险又近一步~",
    "end_boss": "在 MC 里迎来末地决战阶段啦，深呼吸准备迎战~",
}


_STAGE_LABEL_TO_KEY: dict[str, str] = {v: k for k, v in _PROGRESSION_STAGE_LABELS.items()}
_PROG_STAGE_PROMO_RE = re.compile(
    r"(晋升至?(?:木器开荒|石器阶段|铁器阶段|营地建设|钻石阶段|下界筹备|下界探索|末地筹备|末地决战|"
    r"[\u4e00-\u9fffA-Za-z0-9]{2,10}))"
)
_NESTED_MC_PREFIX_RE = re.compile(
    r"(在\s*(?:MC|Minecraft|我的世界)[^，。！？；;]{0,20}?)"
    r"(?:在\s*(?:MC|Minecraft|我的世界)(?:\s*(?:世界|服务器)?\s*(?:里|中|的))?)",
    re.IGNORECASE,
)


def _collapse_nested_mc_prefix(text: str) -> str:
    cur = text
    for _ in range(4):
        nxt = _NESTED_MC_PREFIX_RE.sub(r"\1", cur)
        if nxt == cur:
            break
        cur = nxt
    return cur


def _normalize_progression_public_summary(text: str, *, stage: str = "") -> str:
    """Normalize progression public_summary for '晋升至...' and '在Minecraft' prefix cleanup."""
    cleaned = _COLLAPSE_WS_RE.sub(
        " ", _scrub_patterns(_clean_text(localize_mc_terms(text)))
    ).strip()
    if not cleaned:
        return ""
    has_legacy_mc = bool(re.search(r"在\s*minecraft", cleaned, re.IGNORECASE))
    collapsed = _collapse_nested_mc_prefix(cleaned)
    had_nested_mc = collapsed != cleaned
    cleaned = collapsed
    stripped = strip_leading_mc_prefix(cleaned).strip(" ！!。.")
    promo_m = _PROG_STAGE_PROMO_RE.search(stripped)
    if promo_m and (has_legacy_mc or had_nested_mc or stripped.startswith(("晋升", "生存晋升"))):
        promo = promo_m.group(1).rstrip("啦咯了呀呢哦啊！!。.~～")
        target_label = re.sub(r"^晋升至?", "", promo).strip()
        stage_key = _STAGE_LABEL_TO_KEY.get(target_label) or str(stage or "").strip().lower()
        if stage_key in _STAGE_PUBLIC_FLAVORS:
            return _STAGE_PUBLIC_FLAVORS[stage_key][:140]
        return f"在 MC 生存冒险中顺利{promo}啦~"[:140]
    if (has_legacy_mc or had_nested_mc) and stripped:
        return f"在 MC {stripped}"[:140]
    return cleaned[:140]


def _normalize_progression_chronicle_text(text: str, *, stage: str = "") -> str:
    """Normalize progression chronicle/summary text without duplicated MC prefixes."""
    del stage
    cleaned = _COLLAPSE_WS_RE.sub(
        " ", _scrub_patterns(_clean_text(localize_mc_terms(text)))
    ).strip()
    if not cleaned:
        return ""
    has_legacy_mc = bool(re.search(r"在\s*minecraft", cleaned, re.IGNORECASE))
    collapsed = _collapse_nested_mc_prefix(cleaned)
    had_nested_mc = collapsed != cleaned
    cleaned = collapsed
    stripped = strip_leading_mc_prefix(cleaned).strip(" ！!。.")
    promo_m = _PROG_STAGE_PROMO_RE.search(stripped)
    if promo_m and (has_legacy_mc or had_nested_mc or stripped.startswith(("晋升", "生存晋升"))):
        promo = promo_m.group(1).rstrip("啦咯了呀呢哦啊！!。.~～")
        return f"我在 MC 生存冒险中顺利{promo}啦！"[:240]
    if (has_legacy_mc or had_nested_mc) and stripped:
        return f"我在 MC {stripped}"[:240]
    return cleaned[:240]


def _localize_gear_list(gear_summary: str) -> str:
    items = [
        localize_mc_terms(part.strip())
        for part in str(gear_summary or "").split(",")
        if part.strip()
    ]
    deduped = list(dict.fromkeys(items))
    return "、".join(deduped)


def _stage_rank(stage: str) -> int:
    return _PROGRESSION_STAGE_ORDER.get(str(stage or "").strip(), -1)


class _PlayBrainProgressionMixin:
    """Mixin managing progression tiers, build ideas, milestones, and surface/cave tracking."""

    def current_progression_stage(self, snap: Any | None = None) -> str:
        """Return live progression stage when online, or persisted cached stage when offline."""
        target = self.plugin.snapshot if snap is None else snap
        if bool(getattr(target, "connected", False)):
            return self._compute_progression_stage(target)
        if self._progression.progression_stage in _PROGRESSION_STAGE_ORDER:
            return self._progression.progression_stage
        if self._progression.highest_stage in _PROGRESSION_STAGE_ORDER:
            return self._progression.highest_stage
        return self._compute_progression_stage(target)

    def _build_gear_summary(self, snap: Any) -> str:
        """Build a concise, canonical-ID-only gear summary from equipment and inventory."""
        seen: list[str] = []
        raw_eq = getattr(snap, "equipment", None)
        if isinstance(raw_eq, dict):
            for slot in ("main_hand", "off_hand", "chest", "head", "legs", "feet"):
                raw_item = raw_eq.get(slot)
                if isinstance(raw_item, str) and raw_item.strip():
                    item_id = normalize_item_alias(raw_item)
                    if item_id and item_id not in seen:
                        seen.append(item_id)
        owned = self._owned_item_ids(snap)
        for notable in _GEAR_SUMMARY_PRIORITY:
            if len(seen) >= 5:
                break
            if notable in owned and notable not in seen:
                seen.append(notable)
        if not seen:
            return ""
        return _sanitize_text(",".join(seen[:5]), max_tokens=20)[:80]

    def _enqueue_ledger_consume(self, dedupe_key: str) -> None:
        key = str(dedupe_key or "").strip()
        if not key or key in self._pending_ledger_consumes:
            return
        self._pending_ledger_consumes.append(key)
        if len(self._pending_ledger_consumes) > 16:
            self._pending_ledger_consumes = self._pending_ledger_consumes[-16:]

    async def _consume_ledger_key(self, dedupe_key: str) -> bool:
        ledger_consume = getattr(self.plugin.client, "ledger_consume", None)
        if not callable(ledger_consume) or not getattr(self.plugin.client, "connected", False):
            return False
        try:
            return bool(await ledger_consume(dedupe_key))
        except Exception as exc:
            log.warning("event=mc_ledger_consume_failed key=%s err=%s", dedupe_key, exc)
            return False

    async def flush_pending_ledger_consumes(self) -> int:
        """Best-effort consume evicted/cleared build-plan ledger rows when bus is online."""
        if not self._pending_ledger_consumes:
            return 0
        ledger_consume = getattr(self.plugin.client, "ledger_consume", None)
        if not callable(ledger_consume) or not getattr(self.plugin.client, "connected", False):
            return 0

        def active(key: str) -> bool:
            # A new idea with the same topic refreshes the same ledger row.
            # Recheck after each await: another dispatch may have restored it.
            return any(
                build_plan_dedupe_key(topic) == key
                for topic in self._progression.pending_build_ideas
            )

        pending = list(self._pending_ledger_consumes)
        self._pending_ledger_consumes.clear()
        consumed = 0
        failed: list[str] = []
        for key in pending:
            if active(key):
                continue
            if not getattr(self.plugin.client, "connected", False):
                failed.append(key)
                continue
            try:
                if await ledger_consume(key):
                    consumed += 1
            except Exception as exc:
                log.warning("event=mc_ledger_consume_failed key=%s err=%s", key, exc)
                failed.append(key)
        if failed:
            existing = set(self._pending_ledger_consumes)
            requeued = [k for k in failed if k not in existing and not active(k)]
            self._pending_ledger_consumes = (requeued + self._pending_ledger_consumes)[-16:]
        return consumed

    def record_build_idea(self, topic: str) -> str:
        """Record a deduplicated building inspiration in the bounded ring (max 5)."""
        clean = _sanitize_text(str(topic or ""), max_tokens=25)[:80].strip()
        if not clean:
            return ""
        ring = [item for item in self._progression.pending_build_ideas if item != clean]
        ring.append(clean)
        if len(ring) > _MAX_PENDING_BUILD_IDEAS:
            evicted = ring[:-_MAX_PENDING_BUILD_IDEAS]
            for old_topic in evicted:
                self._enqueue_ledger_consume(build_plan_dedupe_key(old_topic))
            ring = ring[-_MAX_PENDING_BUILD_IDEAS:]
        self._progression.pending_build_ideas = ring
        return clean

    async def consume_build_idea(self, topic: str) -> bool:
        """Remove a completed/discarded build idea and best-effort consume its ledger row."""
        clean = _sanitize_text(str(topic or ""), max_tokens=25)[:80].strip()
        if not clean:
            return False
        before = len(self._progression.pending_build_ideas)
        self._progression.pending_build_ideas = [
            item for item in self._progression.pending_build_ideas if item != clean
        ]
        removed = len(self._progression.pending_build_ideas) < before
        if removed:
            self._enqueue_ledger_consume(build_plan_dedupe_key(clean))
            await self.save_progression_state()
            await self.flush_pending_ledger_consumes()
            await self._push_status_safe(mark_idle=False)
        return removed

    async def clear_build_ideas(self) -> int:
        """Clear all pending build ideas and best-effort consume their event_ledger rows."""
        ideas = list(self._progression.pending_build_ideas)
        if not ideas:
            return 0
        self._progression.pending_build_ideas.clear()
        for idea in ideas:
            self._enqueue_ledger_consume(build_plan_dedupe_key(idea))
        await self.save_progression_state()
        await self.flush_pending_ledger_consumes()
        await self._push_status_safe(mark_idle=False)
        return len(ideas)

    def _apply_loaded_progression(self, raw_prog: dict[str, Any]) -> None:
        self.watch.restore(raw_prog.get("stationary_session"), self.plugin.clock())
        if (
            self._objective.phase == "idle"
            and not self._objective.anchor
            and not self._objective.stalled
        ):
            restored = SurvivalObjective.restore(raw_prog.get("survival_task"), self.plugin.clock())
            restored.recovering |= self._objective.recovering
            self._objective = restored
            self._post_death_recovery_pending |= restored.recovering
        raw_stage = str(raw_prog.get("progression_stage") or "").strip().lower()
        if raw_stage in _PROGRESSION_STAGE_ORDER:
            if not self._progression.progression_stage or (
                not getattr(self.plugin.snapshot, "connected", False)
                and _stage_rank(raw_stage) > _stage_rank(self._progression.progression_stage)
            ):
                self._progression.progression_stage = raw_stage
        raw_highest = str(raw_prog.get("highest_stage") or "").strip().lower()
        if raw_highest in _PROGRESSION_STAGE_ORDER and _stage_rank(raw_highest) > _stage_rank(
            self._progression.highest_stage
        ):
            self._progression.highest_stage = raw_highest
        if _stage_rank(self._progression.progression_stage) > _stage_rank(
            self._progression.highest_stage
        ):
            self._progression.highest_stage = self._progression.progression_stage
        raw_gear = raw_prog.get("gear_summary")
        if isinstance(raw_gear, str) and raw_gear.strip() and not self._progression.gear_summary:
            self._progression.gear_summary = _sanitize_text(raw_gear, max_tokens=20)[:80]
        raw_last_at = raw_prog.get("last_session_at")
        loaded_last_at = (
            float(raw_last_at)
            if isinstance(raw_last_at, (int, float))
            and not isinstance(raw_last_at, bool)
            and math.isfinite(float(raw_last_at))
            and float(raw_last_at) >= 0.0
            else 0.0
        )
        raw_last = raw_prog.get("last_session_summary")
        if isinstance(raw_last, str) and raw_last.strip():
            if (
                not self._progression.last_session_summary
                or loaded_last_at >= self._progression.last_session_at
            ):
                self._progression.last_session_summary = _sanitize_text(raw_last, max_tokens=40)[
                    :140
                ]
                self._progression.last_session_at = max(
                    self._progression.last_session_at, loaded_last_at
                )
        elif loaded_last_at > self._progression.last_session_at:
            self._progression.last_session_at = loaded_last_at
        raw_ideas = raw_prog.get("pending_build_ideas")
        if isinstance(raw_ideas, list):
            loaded_ideas: list[str] = []
            for item in raw_ideas:
                if not isinstance(item, str):
                    continue
                clean = _sanitize_text(item, max_tokens=25)[:80].strip()
                if clean and clean not in loaded_ideas:
                    loaded_ideas.append(clean)
            if loaded_ideas:
                existing_ideas = list(self._progression.pending_build_ideas)
                merged_ideas = [
                    it for it in loaded_ideas if it not in existing_ideas
                ] + existing_ideas
                self._progression.pending_build_ideas = merged_ideas[-_MAX_PENDING_BUILD_IDEAS:]
        raw_dims = raw_prog.get("visited_dimensions")
        if isinstance(raw_dims, list):
            for d in raw_dims:
                nd = normalize_dimension(d)
                if (
                    nd in ("the_nether", "the_end")
                    and nd not in self._progression.visited_dimensions
                ):
                    self._progression.visited_dimensions.append(nd)
        raw_daily = raw_prog.get("daily_recap")
        if isinstance(raw_daily, dict):
            self._apply_loaded_daily_recap(raw_daily)

    def _apply_loaded_daily_recap(self, raw_daily: dict[str, Any]) -> None:
        raw_date = str(raw_daily.get("date") or "").strip()
        if not _DAILY_RECAP_DATE_RE.fullmatch(raw_date):
            return
        cur = self._progression.daily_recap
        if cur.date and raw_date < cur.date:
            return

        raw_cnt = raw_daily.get("session_count")
        sess_cnt = (
            max(0, min(99, int(raw_cnt)))
            if isinstance(raw_cnt, int) and not isinstance(raw_cnt, bool)
            else 0
        )
        raw_mins = raw_daily.get("total_minutes")
        total_mins = (
            max(0, min(1440, int(raw_mins)))
            if isinstance(raw_mins, int) and not isinstance(raw_mins, bool)
            else 0
        )
        raw_stage = str(raw_daily.get("highest_stage") or "").strip().lower()
        highest_stage = raw_stage if raw_stage in _PROGRESSION_STAGE_ORDER else ""

        loaded_players: list[str] = []
        raw_players = raw_daily.get("players")
        if isinstance(raw_players, list):
            for rp in raw_players[:_MAX_DAILY_RECAP_PLAYERS]:
                if not isinstance(rp, str):
                    continue
                scrubbed = _scrub_patterns(_clean_text(rp))
                clean_p = (
                    scrubbed
                    if _PLAYER_NAME_RE.fullmatch(scrubbed)
                    else _sanitize_text(scrubbed, max_tokens=8)[:16].strip()
                )
                if clean_p and clean_p not in loaded_players:
                    loaded_players.append(clean_p)

        def _load_chat_list(raw_val: Any) -> list[str]:
            out: list[str] = []
            if isinstance(raw_val, list):
                for rc in raw_val[-_MAX_DAILY_RECAP_CHATS:]:
                    if not isinstance(rc, str):
                        continue
                    clean_c = _COLLAPSE_WS_RE.sub(" ", _scrub_patterns(_clean_text(rc))).strip()[
                        :100
                    ]
                    if clean_c and clean_c not in out:
                        out.append(clean_c)
            return out

        loaded_legacy_chats = _load_chat_list(raw_daily.get("chat_highlights"))
        loaded_peer_chats = _merge_unique_bounded(
            _load_chat_list(raw_daily.get("peer_chats")),
            loaded_legacy_chats,
            limit=_MAX_DAILY_RECAP_CHATS,
            keep_tail=True,
        )
        loaded_self_monologues = _load_chat_list(raw_daily.get("self_monologues"))

        loaded_milestones: list[str] = []
        raw_ms = raw_daily.get("milestones")
        if isinstance(raw_ms, list):
            for rm in raw_ms[:_MAX_DAILY_RECAP_MILESTONES]:
                if not isinstance(rm, str):
                    continue
                clean_m = _COLLAPSE_WS_RE.sub(" ", _scrub_patterns(_clean_text(rm))).strip()[:40]
                if clean_m and clean_m not in loaded_milestones:
                    loaded_milestones.append(clean_m)

        raw_bkey = raw_daily.get("last_business_key")
        last_bkey = (
            _sanitize_text(raw_bkey, max_tokens=16)[:80].strip()
            if isinstance(raw_bkey, str) and raw_bkey.strip()
            else ""
        )

        if not cur.date or raw_date > cur.date:
            self._progression.daily_recap = DailyRecapState(
                date=raw_date,
                session_count=sess_cnt,
                total_minutes=total_mins,
                highest_stage=highest_stage,
                players=loaded_players,
                chat_highlights=list(loaded_peer_chats),
                peer_chats=loaded_peer_chats,
                self_monologues=loaded_self_monologues,
                milestones=_merge_daily_milestones(
                    (), loaded_milestones, limit=_MAX_DAILY_RECAP_MILESTONES
                ),
                last_business_key=last_bkey,
            )
            return

        # Same date: merge persisted KV with live in-memory state without losing either side.
        cur_peer_chats, cur_self_monologues = _resolve_daily_chats(cur)
        merged_peer_chats = _merge_unique_bounded(
            loaded_peer_chats,
            cur_peer_chats,
            limit=_MAX_DAILY_RECAP_CHATS,
            keep_tail=True,
        )
        merged_self_monologues = _merge_unique_bounded(
            loaded_self_monologues,
            cur_self_monologues,
            limit=_MAX_DAILY_RECAP_CHATS,
            keep_tail=True,
        )
        self._progression.daily_recap = DailyRecapState(
            date=raw_date,
            session_count=max(cur.session_count, sess_cnt),
            total_minutes=max(cur.total_minutes, total_mins),
            highest_stage=_pick_higher_stage(cur.highest_stage, highest_stage),
            players=_merge_unique_bounded(
                loaded_players, cur.players, limit=_MAX_DAILY_RECAP_PLAYERS, keep_tail=False
            ),
            chat_highlights=list(merged_peer_chats),
            peer_chats=merged_peer_chats,
            self_monologues=merged_self_monologues,
            milestones=_merge_daily_milestones(
                loaded_milestones, cur.milestones, limit=_MAX_DAILY_RECAP_MILESTONES
            ),
            last_business_key=cur.last_business_key or last_bkey,
        )

    def _has_progression_data(self) -> bool:
        p = self._progression
        return bool(
            p.progression_stage
            or p.highest_stage
            or p.gear_summary
            or p.last_session_summary
            or p.pending_build_ideas
            or p.visited_dimensions
            or self._objective.anchor
            or self._objective.cave
            or self._objective.tool_origin
            or self._objective.target
            or self._objective.suspended
            or self._objective.recovering
            or self._objective.stalled
            or self._objective.empty_fields
            or self._objective.surveyed
            or self.watch.history
            or p.daily_recap.date
        )

    async def save_progression_state(self) -> bool:
        """Serialize snapshots so an older background save cannot undo death recovery."""
        async with self._progression_lock:
            return await self._save_progression_locked()

    async def _save_progression_locked(self) -> bool:
        state_set = getattr(self.plugin.client, "state_set", None)
        if not callable(state_set) or not getattr(self.plugin.client, "connected", False):
            return False
        p = self._progression
        payload: dict[str, Any] = {
            "progression_stage": p.progression_stage,
            "highest_stage": p.highest_stage,
            "gear_summary": p.gear_summary,
            "last_session_summary": p.last_session_summary,
            "last_session_at": float(p.last_session_at or 0.0),
            "pending_build_ideas": list(p.pending_build_ideas[:_MAX_PENDING_BUILD_IDEAS]),
            "visited_dimensions": list(p.visited_dimensions[:4]),
            "survival_task": self._objective.model_dump(mode="json"),
        }
        if self.watch.history:
            payload["stationary_session"] = self.watch.history.model_dump(mode="json")
        dr = p.daily_recap
        if dr.date and _DAILY_RECAP_DATE_RE.fullmatch(dr.date):
            peer_chats, self_monologues = _resolve_daily_chats(dr)
            payload["daily_recap"] = {
                "date": dr.date,
                "session_count": max(0, min(99, int(dr.session_count))),
                "total_minutes": max(0, min(1440, int(dr.total_minutes))),
                "highest_stage": dr.highest_stage,
                "players": list(dr.players[:_MAX_DAILY_RECAP_PLAYERS]),
                "chat_highlights": list(peer_chats[-_MAX_DAILY_RECAP_CHATS:]),
                "peer_chats": list(peer_chats[-_MAX_DAILY_RECAP_CHATS:]),
                "self_monologues": list(self_monologues[-_MAX_DAILY_RECAP_CHATS:]),
                "milestones": list(dr.milestones[:_MAX_DAILY_RECAP_MILESTONES]),
                "last_business_key": dr.last_business_key[:80],
            }
        try:
            await state_set(_PROGRESSION_STATE_KEY, payload)
            return True
        except Exception:
            return False

    def _schedule_progression_save(self) -> None:
        if not getattr(self.plugin.client, "connected", False):
            return
        if not callable(getattr(self.plugin.client, "state_set", None)):
            return
        try:
            loop = asyncio.get_running_loop()
            task = loop.create_task(self.save_progression_state(), name="mc-save-progression")
        except RuntimeError:
            return
        self._waypoint_save_tasks.add(task)
        task.add_done_callback(self._waypoint_save_tasks.discard)

    def _track_progression_from_snapshot(self, snap: Any, cur_dim: str) -> None:
        """Update persisted progression state and enqueue high-importance stage/dim milestones."""
        cur_stage = self._compute_progression_stage(snap)
        cur_gear = self._build_gear_summary(snap)
        prog_dirty = False
        if cur_stage != self._progression.progression_stage:
            self._progression.progression_stage = cur_stage
            prog_dirty = True
        if cur_gear != self._progression.gear_summary:
            self._progression.gear_summary = cur_gear
            prog_dirty = True

        if not self._recap.session_stage:
            self._recap.session_stage = cur_stage
        elif _stage_rank(cur_stage) > _stage_rank(self._recap.session_stage):
            self._recap.session_stage = cur_stage
            stage_label = _PROGRESSION_STAGE_LABELS.get(cur_stage, cur_stage)
            self._append_milestone(f"晋升{stage_label}")

        prev_highest = self._progression.highest_stage
        stage_upgraded = cur_stage in _MILESTONE_WORTHY_STAGES and _stage_rank(
            cur_stage
        ) > _stage_rank(prev_highest)
        first_dim = (
            cur_dim in ("the_nether", "the_end")
            and cur_dim not in self._progression.visited_dimensions
        )
        if first_dim:
            self._progression.visited_dimensions.append(cur_dim)
            dim_zh = "下界" if cur_dim == "the_nether" else "末地"
            self._append_milestone(f"首次踏入{dim_zh}")
            prog_dirty = True
        if stage_upgraded:
            self._progression.highest_stage = cur_stage
            prog_dirty = True

        if stage_upgraded or first_dim:
            stage_label = _PROGRESSION_STAGE_LABELS.get(cur_stage, cur_stage)
            gear_zh = _localize_gear_list(cur_gear)
            if first_dim:
                dim_zh = "下界" if cur_dim == "the_nether" else "末地"
                title = f"MC首次踏入{dim_zh}"
                topic = f"MC首次踏入{dim_zh}"[:80]
                public_raw = (
                    f"在 MC 里首次踏入{dim_zh}啦，顺势迈入{stage_label}，新维度探险开启~"
                    if stage_upgraded
                    else f"在 MC 里首次踏入{dim_zh}啦，新维度探险开启~"
                )
                chronicle_base = (
                    f"我第一次踏进了 MC 的{dim_zh}，顺势迈入{stage_label}！"
                    if stage_upgraded
                    else f"我第一次踏进了 MC 的{dim_zh}！"
                )
                bkey = f"mc-stage:{cur_stage}" if stage_upgraded else f"mc-dim:{cur_dim}"
            else:
                title = f"MC生存晋升：{stage_label}"
                topic = f"MC解锁{stage_label}"[:80]
                public_raw = _STAGE_PUBLIC_FLAVORS.get(
                    cur_stage, f"在 MC 里终于解锁{stage_label}啦，冒险越来越顺手~"
                )
                chronicle_base = f"我在 MC 生存冒险中终于解锁{stage_label}啦！"
                bkey = f"mc-stage:{cur_stage}"
            public_summary = _COLLAPSE_WS_RE.sub(
                " ", _scrub_patterns(_clean_text(localize_mc_terms(public_raw)))
            ).strip()[:140]
            chronicle_raw = (
                f"{chronicle_base}当时手里备齐了{gear_zh}，挖矿探险更有底气了~"
                if gear_zh
                else f"{chronicle_base}挖矿探险更有底气了~"
            )
            chronicle_text = _COLLAPSE_WS_RE.sub(
                " ", _scrub_patterns(_clean_text(localize_mc_terms(chronicle_raw)))
            ).strip()[:240]
            summary_raw = f"{public_summary}（装备：{gear_zh}）" if gear_zh else public_summary
            summary_text = _COLLAPSE_WS_RE.sub(
                " ", _scrub_patterns(_clean_text(localize_mc_terms(summary_raw)))
            ).strip()[:160]
            existing_keys = {item["business_key"] for item in self._pending_progression_milestones}
            if bkey not in existing_keys:
                self._pending_progression_milestones.append(
                    {
                        "business_key": bkey,
                        "summary": summary_text,
                        "chronicle_text": chronicle_text,
                        "public_summary": public_summary,
                        "self_category": "milestone",
                        "topic": topic,
                        "tags": ["minecraft", "MC里程碑", cur_stage],
                        "payload": {
                            "stage": cur_stage,
                            "stage_label": stage_label,
                            "previous_stage": prev_highest or "wood",
                            "dimension": cur_dim,
                            "first_dimension_entry": bool(first_dim),
                            "title": title,
                            "summary": summary_text,
                            "patrol_summary": public_summary,
                        },
                    }
                )
                if len(self._pending_progression_milestones) > 8:
                    self._pending_progression_milestones = self._pending_progression_milestones[-8:]

        if prog_dirty:
            self._schedule_progression_save()

    async def flush_stall_alert(self) -> None:
        watch = self.watch
        record = watch.history
        if not record or not record.pending or watch.emitting or not self.plugin.client.connected:
            return
        watch.emitting = True
        try:
            await self.plugin._emit_world_event_safe(
                "mc_survival_stalled",
                {
                    "sessions": record.count,
                    "pos": list(record.pos),
                    "leaving_cave": bool(self._objective.cave),
                    "retry_after_seconds": self.watch.delay(self.plugin.clock()),
                    "summary": f"连续 {record.count} 次单人上线，位置和背包未变，已放缓自动上线",
                },
                importance="normal",
                business_key=f"mc-stalled-{int(record.ended)}",
            )
        except Exception:
            log.warning("event=mc_stall_alert_deferred")
            return
        finally:
            watch.emitting = False
        record.pending = False
        record.last_alert = self.plugin.clock()
        self._schedule_progression_save()

    async def flush_progression_milestones(self) -> int:
        """Emit queued `mc_progression_milestone` high-importance world events."""
        await self.flush_stall_alert()
        if not self._pending_progression_milestones or not self.plugin.client.connected:
            return 0
        pending = list(self._pending_progression_milestones)
        self._pending_progression_milestones.clear()
        emitted = 0
        failed: list[dict[str, Any]] = []
        for item in pending:
            if not self.plugin.client.connected:
                failed.append(item)
                continue
            try:
                payload = dict(item["payload"])
                stage_hint = str(payload.get("stage") or "").strip().lower()
                raw_pub = item.get("public_summary") or payload.get("patrol_summary")
                public_summary = (
                    _normalize_progression_public_summary(str(raw_pub), stage=stage_hint) or None
                    if isinstance(raw_pub, str) and raw_pub.strip()
                    else None
                )
                if public_summary:
                    payload["patrol_summary"] = public_summary
                else:
                    payload.pop("patrol_summary", None)
                raw_summary = item.get("summary")
                summary_text = (
                    _normalize_progression_chronicle_text(str(raw_summary), stage=stage_hint)[:160]
                    if isinstance(raw_summary, str) and raw_summary.strip()
                    else ""
                )
                raw_chron = item.get("chronicle_text") or summary_text
                chronicle_text = (
                    _normalize_progression_chronicle_text(str(raw_chron), stage=stage_hint)
                    if isinstance(raw_chron, str) and raw_chron.strip()
                    else None
                )
                await self.plugin._emit_world_event_safe(
                    "mc_progression_milestone",
                    payload,
                    importance="high",
                    business_key=item["business_key"],
                    summary=summary_text,
                    owner_recap=True,
                    chronicle_topic=item["topic"],
                    chronicle_text=chronicle_text,
                    chronicle_tags=item["tags"],
                    public_summary=public_summary,
                    self_category=item.get("self_category") or "milestone",
                )
                emitted += 1
            except Exception as exc:
                log.warning(
                    "event=mc_progression_milestone_emit_failed key=%s err=%s",
                    item.get("business_key"),
                    exc,
                )
                failed.append(item)
        if failed:
            existing_keys = {it["business_key"] for it in self._pending_progression_milestones}
            requeued = [it for it in failed if it["business_key"] not in existing_keys]
            self._pending_progression_milestones = (
                requeued + self._pending_progression_milestones
            )[-8:]
        return emitted

    def observe_snapshot(self, snap: Any) -> bool:
        """Track progression, open-surface -> cave descent, and `cave_entry` landmark."""
        if not bool(getattr(snap, "connected", False)):
            return False
        cur_dim = normalize_dimension(getattr(snap, "dimension", "")) or "overworld"
        self._nav.reset_on_dimension_change(cur_dim)
        self._track_progression_from_snapshot(snap, cur_dim)

        # Ingest explicit L0 cave_entry_pos & last_death_pos if reported on snapshot.
        dirty_l0 = cur_dim == "overworld" and self._remember_bedroom(snap)
        raw_l0_cave = getattr(snap, "cave_entry_pos", None)
        indoors = getattr(snap, "inside_home", False)
        if cur_dim == "overworld" and not indoors and raw_l0_cave is not None:
            l0_cave = self._coerce_waypoint_pos(raw_l0_cave)
            if l0_cave is not None and self._active_cave_entry != l0_cave:
                self._active_cave_entry = l0_cave
                self._active_cave_dim = cur_dim
                if self.record_waypoint("cave_entry", l0_cave, dimension=cur_dim):
                    dirty_l0 = True
        raw_l0_bed = getattr(snap, "nearby_bed_pos", None)
        if (
            cur_dim == "overworld"
            and bool(getattr(snap, "is_sleeping", False))
            and raw_l0_bed is not None
        ):
            l0_bed = self._coerce_waypoint_pos(raw_l0_bed)
            if l0_bed is not None:
                already_known_bed = False
                for bed_key in ("home", "camp_bed"):
                    bwp = self._waypoints.get(bed_key)
                    bdim = (
                        normalize_dimension(bwp.get("dimension") or "overworld") or "overworld"
                        if isinstance(bwp, dict)
                        else ""
                    )
                    if (
                        isinstance(bwp, dict)
                        and bdim == cur_dim
                        and isinstance(bwp.get("pos"), list)
                        and len(bwp["pos"]) == 3
                        and math.dist(
                            (float(l0_bed[0]), float(l0_bed[1]), float(l0_bed[2])),
                            (float(bwp["pos"][0]), float(bwp["pos"][1]), float(bwp["pos"][2])),
                        )
                        <= 4.5
                    ):
                        already_known_bed = True
                        break
                if not already_known_bed or indoors:
                    _, bed_dirty = self._record_slept_bed(l0_bed, snap)
                    if bed_dirty:
                        dirty_l0 = True
        raw_l0_death = getattr(snap, "last_death_pos", None)
        if raw_l0_death is not None:
            l0_death_coords = self._coerce_waypoint_pos(raw_l0_death)
            death_dim = normalize_dimension(getattr(snap, "last_death_dimension", "")) or cur_dim
            raw_death_at = getattr(snap, "last_death_at", None)
            despawn_at = (
                float(raw_death_at) + _DEATH_DESPAWN_SECONDS
                if isinstance(raw_death_at, (int, float))
                and not isinstance(raw_death_at, bool)
                and math.isfinite(float(raw_death_at))
                else None
            )
            existing_death = self._waypoints.get("last_death")
            existing_pos = existing_death.get("pos") if isinstance(existing_death, dict) else None
            existing_dim = (
                normalize_dimension(existing_death.get("dimension"))
                if isinstance(existing_death, dict)
                else ""
            )
            existing_despawn = (
                existing_death.get("despawn_at") if isinstance(existing_death, dict) else None
            )
            death_changed = l0_death_coords is not None and (
                existing_pos != l0_death_coords
                or existing_dim != death_dim
                or (
                    despawn_at is not None
                    and (
                        not isinstance(existing_despawn, (int, float))
                        or abs(float(existing_despawn) - despawn_at) > 1.0
                    )
                )
            )
            if death_changed and self.record_waypoint(
                "last_death", l0_death_coords, dimension=death_dim, despawn_at=despawn_at
            ):
                dirty_l0 = True

        if cur_dim != "overworld":
            if dirty_l0:
                self._schedule_waypoints_save()
            return dirty_l0

        pos = getattr(snap, "pos", None)
        if not (
            isinstance(pos, (list, tuple))
            and len(pos) == 3
            and all(isinstance(v, (int, float)) and math.isfinite(float(v)) for v in pos)
        ):
            if dirty_l0:
                self._schedule_waypoints_save()
            return dirty_l0
        x, y, z = float(pos[0]), float(pos[1]), float(pos[2])

        # Never treat digging a cramped night shelter pit as a cave entrance descent.
        if self._is_sheltered(snap) or indoors:
            if dirty_l0:
                self._schedule_waypoints_save()
            return dirty_l0

        in_water = bool(getattr(snap, "in_water", False))
        sky_exposed = getattr(snap, "sky_exposed", None)
        sky_light = getattr(snap, "sky_light", None)
        has_sky_exposed = isinstance(sky_exposed, bool)
        has_sky_light = isinstance(sky_light, int) and not isinstance(sky_light, bool)

        if has_sky_exposed:
            is_open_surface = sky_exposed and y >= 54.0
        elif has_sky_light:
            is_open_surface = sky_light >= 12 and y >= 54.0
        else:
            is_open_surface = y >= 60.0

        if is_open_surface and not in_water:
            self._last_surface_pos = (x, y, z)
            self._last_surface_dim = cur_dim
            self._underground_active = False
            self._active_cave_entry = None
            self._active_cave_dim = ""
            self._nav.nav_interrupt_times.clear()
            if dirty_l0:
                self._schedule_waypoints_save()
            return dirty_l0

        if self._last_surface_pos is None or self._last_surface_dim != cur_dim:
            if dirty_l0:
                self._schedule_waypoints_save()
            return dirty_l0

        sx, sy, sz = self._last_surface_pos
        drop_y = sy - y
        horiz = math.hypot(x - sx, z - sz)
        if has_sky_exposed:
            is_underground = (not sky_exposed) and (drop_y >= 6.0 or (y <= 52.0 and drop_y >= 4.0))
        elif has_sky_light:
            is_underground = sky_light <= 4 and (drop_y >= 6.0 or (y <= 52.0 and drop_y >= 4.0))
        else:
            is_underground = y <= 52.0 and drop_y >= 8.0

        if is_underground and horiz <= 96.0:
            if not self._underground_active:
                self._underground_active = True
                entry_coords = [int(round(sx)), int(round(sy)), int(round(sz))]
                self._active_cave_entry = entry_coords
                self._active_cave_dim = cur_dim
                if self.record_waypoint("cave_entry", entry_coords, dimension=cur_dim):
                    self._schedule_waypoints_save()
                    return True
        if dirty_l0:
            self._schedule_waypoints_save()
        return dirty_l0

    def _resolve_underground_cave_entry(
        self, pos_raw: Any, dimension: str = ""
    ) -> list[int] | None:
        """Return matching surface `cave_entry` coords if `pos_raw` is an underground landmark."""
        coords = self._coerce_waypoint_pos(pos_raw)
        if coords is None:
            return None
        dim = (
            normalize_dimension(dimension or getattr(self.plugin.snapshot, "dimension", ""))
            or "overworld"
        )
        if dim != "overworld":
            return None
        px, py, pz = coords
        snap = self.plugin.snapshot
        sky_exposed = getattr(snap, "sky_exposed", None)
        is_underground_target = (
            py <= 52
            or self._underground_active
            or (isinstance(sky_exposed, bool) and (not sky_exposed) and py <= 56)
        )
        if not is_underground_target:
            return None
        if self._active_cave_entry and self._active_cave_dim == dim:
            return list(self._active_cave_entry)
        if (
            self._last_surface_pos is not None
            and self._last_surface_dim == dim
            and (self._last_surface_pos[1] - py) >= 6.0
            and math.hypot(px - self._last_surface_pos[0], pz - self._last_surface_pos[2]) <= 128.0
        ):
            entry_coords = [int(round(v)) for v in self._last_surface_pos]
            self.record_waypoint("cave_entry", entry_coords, dimension=dim)
            self._active_cave_entry = entry_coords
            self._active_cave_dim = dim
            self._underground_active = True
            return list(entry_coords)
        existing = self._waypoints.get("cave_entry")
        if (
            isinstance(existing, dict)
            and (normalize_dimension(existing.get("dimension") or "overworld") or "overworld")
            == dim
            and isinstance(existing.get("pos"), list)
            and len(existing["pos"]) == 3
        ):
            ex, _ey, ez = existing["pos"]
            if math.hypot(px - float(ex), pz - float(ez)) <= 256.0:
                return list(existing["pos"])
        return None


__all__ = [
    "_GEAR_SUMMARY_PRIORITY",
    "_PlayBrainProgressionMixin",
    "_normalize_progression_chronicle_text",
    "_normalize_progression_public_summary",
    "_stage_rank",
]
