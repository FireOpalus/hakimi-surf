"""Session recap buffers, player/say deduplication, and milestone formatting."""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Sequence
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from .play_brain_models import (
    _COLLAPSE_WS_RE,
    _PLAYER_NAME_RE,
    _PROGRESSION_STAGE_LABELS,
    _PROGRESSION_STAGE_ORDER,
    _ROUTINE_RECAP_ACTIONS,
    _clean_text,
    _is_near_duplicate_say,
    _sanitize_text,
    _scrub_patterns,
    normalize_item_alias,
)

log = logging.getLogger("hakimi_plugin_minecraft")
_SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
_INTERACT_MILESTONE_LABELS: dict[str, str] = {
    "light_portal": "点燃下界传送门",
    "enter_portal": "穿越传送门",
    "throw_eye": "投掷末影之眼",
    "fill_water": "打满水桶",
    "place_water": "放置水源",
    "pickup_water": "收回水源",
    "reclaim_bed": "收回床铺",
    "reclaim_station": "收回工作站",
}


class _PlayBrainRecapMixin:
    """Mixin managing session recap buffers, say/spotted deduplication, and recap emission."""

    def note_session_connected(self, now: float | None = None) -> None:
        """Record active Minecraft session start timestamp (virtual + wall clock) if unset."""
        if self._session_started_at is None:
            self._session_started_at = self._now() if now is None else float(now)
            if now is not None and math.isfinite(float(now)) and float(now) >= 1_000_000_000:
                self._recap.session_started_wall_ts = float(now)
            else:
                wall_clk = float(self.plugin.clock())
                self._recap.session_started_wall_ts = (
                    wall_clk if math.isfinite(wall_clk) and wall_clk >= 0 else time.time()
                )
            self._first_cruise_pending = True
        self._session_recap_flushed = False

    def note_players(self, players: Sequence[str]) -> None:
        """Record sanitized, deduplicated player names seen during this session."""
        if not players:
            return
        for raw in players:
            if len(self._session_players) >= 8:
                break
            raw_clean = _clean_text(str(raw or ""))
            if not raw_clean:
                continue
            scrubbed = _scrub_patterns(raw_clean)
            if _PLAYER_NAME_RE.fullmatch(scrubbed):
                clean = scrubbed
            else:
                clean = _sanitize_text(scrubbed, max_tokens=8)[:16].strip()
            if clean and clean not in self._session_players:
                self._session_players.append(clean)

    def _append_chat_highlight(self, entry: str) -> None:
        if not entry:
            return
        self._session_chat_highlights.append(entry)
        if len(self._session_chat_highlights) > 8:
            self._session_chat_highlights = self._session_chat_highlights[-8:]

    def _append_milestone(self, text: str) -> None:
        clean = _COLLAPSE_WS_RE.sub(" ", _scrub_patterns(_clean_text(str(text or "")))).strip()[:40]
        if not clean:
            return
        if clean in self._session_milestones:
            return
        self._session_milestones.append(clean)
        if len(self._session_milestones) > 8:
            self._session_milestones = self._session_milestones[-8:]

    @staticmethod
    def _format_completed_action_milestone(
        action: str,
        outcome_note: str = "",
        last_res: dict[str, Any] | None = None,
    ) -> str:
        """Format a concise, public-safe Chinese milestone for a meaningful completed MC goal."""
        act = str(action or "").strip().lower()
        if not act or act in _ROUTINE_RECAP_ACTIONS:
            return ""
        res = last_res if isinstance(last_res, dict) else {}
        note = str(outcome_note or "").strip()
        if act == "acquire":
            if res.get("already_owned") is True or ":already_owned" in note:
                return ""
            raw_item = normalize_item_alias(str(res.get("item_name") or ""))
            if not raw_item and note.startswith("acquired:"):
                raw_item = normalize_item_alias(
                    note.split(":", 1)[1].split("x", 1)[0].split("(")[0]
                )
            return f"获取{raw_item}"[:28] if raw_item else "筹料合成"
        if act == "craft":
            raw_item = normalize_item_alias(str(res.get("item_name") or ""))
            if not raw_item and note.startswith("crafted:"):
                raw_item = normalize_item_alias(note.split(":", 1)[1].split("x", 1)[0])
            return f"合成{raw_item}"[:28] if raw_item else "合成物品"
        if act == "smelt":
            if res.get("mode") == "status" or note.startswith("smelt:status"):
                return ""
            raw_out = normalize_item_alias(
                str(res.get("output_item") or res.get("item_name") or "")
            )
            if not raw_out and note.startswith("smelted:"):
                raw_out = normalize_item_alias(note.split(":", 1)[1].split("x", 1)[0].split("(")[0])
            return f"熔炼{raw_out}"[:28] if raw_out else "熔炼物资"
        if act == "mine":
            if res.get("reached_surface") is True or note.startswith("mine:ascend_surface"):
                return "阶梯脱困重返地表"
            if str(res.get("direction") or "").strip().lower() == "up" or note.startswith(
                "mine:staircase_up"
            ):
                return "向上掘进阶梯"
            raw_blk = normalize_item_alias(str(res.get("block") or ""))
            if not raw_blk and note.startswith("mine:"):
                raw_blk = normalize_item_alias(note.split(":", 1)[1].split("x", 1)[0].split("(")[0])
            return f"挖矿{raw_blk}"[:28] if raw_blk else "下矿挖掘"
        if act == "gather":
            raw_blk = normalize_item_alias(str(res.get("block") or ""))
            if not raw_blk and note.startswith("gather:"):
                raw_blk = normalize_item_alias(note.split(":", 1)[1].split("x", 1)[0].split("(")[0])
            return f"采集{raw_blk}"[:28] if raw_blk else "采集资源"
        if act == "hunt":
            raw_mob = normalize_item_alias(str(res.get("target_mob") or ""))
            if not raw_mob and note.startswith("hunted:"):
                raw_mob = normalize_item_alias(note.split(":", 1)[1].split("x", 1)[0])
            return f"狩猎{raw_mob}"[:28] if raw_mob else "野外狩猎"
        if act == "attack":
            raw_mob = normalize_item_alias(str(res.get("target_mob") or ""))
            if not raw_mob and note.startswith("attacked:"):
                raw_mob = normalize_item_alias(note.split(":", 1)[1].split("x", 1)[0])
            return f"击败{raw_mob}"[:28] if raw_mob else "迎战敌怪"
        if act == "farm":
            return "耕作农田"
        if act == "interact":
            mode = str(res.get("mode") or "").strip().lower()
            if not mode and note.startswith("interact:"):
                parts = note.split(":")
                if len(parts) >= 2:
                    mode = parts[1].strip().lower()
            return _INTERACT_MILESTONE_LABELS.get(mode, "世界交互")
        if act == "chest":
            if res.get("mode") == "inspect" or note.startswith("chest:empty"):
                return ""
            return "整理营地箱子"
        if act == "shelter":
            return "离开掩体" if note == "shelter:exited" else "搭建避险掩体"
        if act == "give":
            return "分享物资"
        if act == "guard":
            return "护卫同行"
        if act == "follow":
            return "结伴同行"
        if act == "explore":
            return "外出探索"
        if act == "goto":
            return "长途赶路"
        return f"完成{act}"[:28]

    def record_direct_chat(self, text: str) -> None:
        """Record an outbound direct MC chat line into session recap highlights."""
        if not (self.plugin.snapshot.connected or self._session_started_at is not None):
            return
        clean = _sanitize_text(text, max_tokens=40)
        if not clean:
            return
        self._record_outbound_say(clean, self._now())
        self._append_chat_highlight(f"我:{clean[:44]}")

    def _is_player_spotted_suppressed(self, player: str, now: float) -> bool:
        key = str(player or "").strip().lower()
        if not key:
            return False
        last_spotted = self._player_spotted_at.get(key)
        if (
            last_spotted is not None
            and (now - last_spotted) < self.config.player_spotted_dedupe_seconds
        ):
            return True
        last_chat = self._player_last_chat_at.get(key)
        if (
            last_chat is not None
            and (now - last_chat) < self.config.player_recent_chat_suppress_seconds
        ):
            return True
        return False

    def _note_player_spotted(self, player: str, now: float) -> None:
        key = str(player or "").strip().lower()
        if not key:
            return
        self._player_spotted_at[key] = now
        if len(self._player_spotted_at) > 32:
            oldest = min(self._player_spotted_at, key=self._player_spotted_at.__getitem__)
            self._player_spotted_at.pop(oldest, None)

    def _note_player_chat(self, player: str, now: float) -> None:
        key = str(player or "").strip().lower()
        if not key:
            return
        self._player_last_chat_at[key] = now
        if len(self._player_last_chat_at) > 32:
            oldest = min(self._player_last_chat_at, key=self._player_last_chat_at.__getitem__)
            self._player_last_chat_at.pop(oldest, None)

    def _prune_recent_says(self, now: float) -> None:
        window = max(0.0, float(self.config.duplicate_say_window_seconds))
        cutoff = now - window
        while self._recent_says and self._recent_says[0][0] < cutoff:
            self._recent_says.popleft()

    def _is_duplicate_recent_say(self, candidate: str, now: float) -> bool:
        if not candidate:
            return False
        self._prune_recent_says(now)
        return any(_is_near_duplicate_say(candidate, prev) for _, prev in self._recent_says)

    def _record_outbound_say(self, text: str, now: float) -> None:
        if not text:
            return
        self._prune_recent_says(now)
        self._recent_says.append((now, text))

    def _record_turn_recap(
        self,
        *,
        chat_batch: list[tuple[str, str]] | None = None,
        event_batch: list[dict[str, Any]] | None = None,
        clean_say: str = "",
        action: str = "",
        action_ok: bool = False,
        outcome_note: str = "",
        last_res: dict[str, Any] | None = None,
    ) -> None:
        say_safe = _sanitize_text(clean_say, max_tokens=40) if clean_say else ""
        chats = list(chat_batch or ())
        if chats:
            last_idx = len(chats) - 1
            for idx, (player, msg) in enumerate(chats):
                speaker = _scrub_patterns(_clean_text(player))[:16] or "玩家"
                msg_clean = _scrub_patterns(_clean_text(msg))
                if not msg_clean:
                    continue
                if idx == last_idx and say_safe:
                    self._append_chat_highlight(f"{speaker}:{msg_clean[:34]}->{say_safe[:40]}")
                else:
                    self._append_chat_highlight(f"{speaker}:{msg_clean[:40]}")
        elif say_safe:
            self._append_chat_highlight(f"我:{say_safe[:44]}")

        if action_ok and action:
            goal_note = self._format_completed_action_milestone(action, outcome_note, last_res)
            if goal_note:
                self._append_milestone(goal_note)

        for ev in event_batch or ():
            etype = str(ev.get("event_type") or "")
            if etype == "mc_rare_find":
                block = _scrub_patterns(_clean_text(str(ev.get("block") or "")))[:32]
                note = f"发现{block}" if block else "发现稀有方块"
            elif etype == "mc_death":
                note = "意外阵亡"
            elif etype == "mc_health_alert":
                note = "血量告急"
            elif etype == "mc_low_food":
                raw_ev_food = ev.get("food")
                if raw_ev_food is None:
                    raw_ev_food = getattr(self.plugin.snapshot, "food", None)
                if (
                    isinstance(raw_ev_food, (int, float))
                    and not isinstance(raw_ev_food, bool)
                    and float(raw_ev_food) >= 16.0
                ):
                    note = ""
                else:
                    note = "食物告急"
            elif etype == "mc_creeper_alert":
                note = "遇到苦力怕预警"
            elif etype == "mc_combat_retreat":
                note = "残血后撤回血"
            else:
                note = ""
            if note:
                self._append_milestone(note)

    def build_session_recap(
        self, *, now: float | None = None, reason: str = "disconnect"
    ) -> dict[str, Any] | None:
        """Build a bounded, sanitized MC session recap payload or return None if trivial."""
        if self._session_recap_flushed:
            return None
        now_ts = self._now() if now is None else float(now)
        started_at = now_ts if self._session_started_at is None else float(self._session_started_at)
        elapsed = max(0.0, now_ts - started_at)
        if (
            not self._session_chat_highlights
            and not self._session_milestones
            and (not self._session_players or elapsed < 60.0)
        ):
            return None

        mins = max(1, round(elapsed / 60.0))
        stage = self.current_progression_stage(self.plugin.snapshot)
        stage_label = _PROGRESSION_STAGE_LABELS.get(stage, stage)

        def _format_summary(players: Sequence[str], chats: Sequence[str]) -> str:
            if players:
                header = f"MC游玩小记（{mins}分钟，{stage_label}，同服: {'、'.join(players)}）"
            else:
                header = f"MC游玩小记（{mins}分钟，{stage_label}）"
            body_parts: list[str] = []
            if chats:
                body_parts.append(f"聊了「{' / '.join(chats)}」")
            if self._session_milestones:
                body_parts.append(f"见闻: {'、'.join(self._session_milestones)}")
            raw = f"{header}：{'；'.join(body_parts)}" if body_parts else header
            cleaned = _COLLAPSE_WS_RE.sub(" ", _scrub_patterns(_clean_text(raw))).strip()
            return cleaned

        summary = _format_summary(self._session_players, self._session_chat_highlights)
        if len(summary) > 240:
            summary = _format_summary(self._session_players[:4], self._session_chat_highlights[-4:])
        if len(summary) > 240:
            summary = summary[:239].rstrip() + "…"

        # Public-safe Chinese patrol_summary: NEVER includes private player chat text.
        patrol_header = (
            f"MC联机游玩{mins}分钟（{stage_label}）"
            if self._session_players
            else f"MC独自游玩{mins}分钟（{stage_label}）"
        )
        raw_patrol = (
            f"{patrol_header}：{'、'.join(self._session_milestones[:5])}"
            if self._session_milestones
            else patrol_header
        )
        patrol_summary = _COLLAPSE_WS_RE.sub(" ", _scrub_patterns(_clean_text(raw_patrol))).strip()
        if len(patrol_summary) > 120:
            patrol_summary = patrol_summary[:119].rstrip() + "…"

        clock_ts = float(self.plugin.clock())
        valid_clock_ts = clock_ts if math.isfinite(clock_ts) and clock_ts >= 0 else time.time()
        wall_ts = self._recap.session_started_wall_ts
        if started_at >= 1_000_000_000:
            started_wall = started_at
        elif (
            wall_ts is not None
            and isinstance(wall_ts, (int, float))
            and math.isfinite(float(wall_ts))
            and float(wall_ts) >= 0
        ):
            started_wall = float(wall_ts)
        else:
            started_wall = max(0.0, valid_clock_ts - elapsed)
        date_ts = started_wall if started_wall >= 1_000_000_000 else valid_clock_ts
        local_date = datetime.fromtimestamp(date_ts, tz=_SHANGHAI_TZ).strftime("%Y-%m-%d")
        started_int = int(started_wall)
        business_key = f"mc-recap:{started_int}"
        topic = f"MC游玩:{local_date}:{started_int}"[:80]
        tags = list(
            dict.fromkeys(t for t in ("minecraft", "MC游玩", *self._session_players[:2]) if t)
        )
        clean_reason = _sanitize_text(reason, max_tokens=16)[:32] or "disconnect"
        payload = {
            "duration_minutes": mins,
            "progression_stage": stage,
            "stage_label": stage_label,
            "players": list(self._session_players),
            "chat_count": len(self._session_chat_highlights),
            "milestone_count": len(self._session_milestones),
            "milestones": list(self._session_milestones),
            "reason": clean_reason,
            "summary": summary,
            "patrol_summary": patrol_summary,
        }
        return {
            "summary": summary,
            "patrol_summary": patrol_summary,
            "business_key": business_key,
            "topic": topic,
            "tags": tags,
            "payload": payload,
        }

    def prepare_session_recap(self, *, reason: str = "disconnect") -> dict[str, Any] | None:
        """Build recap, update persisted progression brief, and clear session recap buffers."""
        recap = self.build_session_recap(reason=reason)
        self._session_recap_flushed = True
        self._session_started_at = None
        self._recap.session_started_wall_ts = None
        self._session_players.clear()
        self._session_chat_highlights.clear()
        self._session_milestones.clear()
        self._recap.session_stage = ""
        if recap is None:
            return None
        self._progression.last_session_summary = recap["patrol_summary"]
        self._progression.last_session_at = round(float(self.plugin.clock()), 1)
        recap_stage = str(recap["payload"].get("progression_stage") or "")
        if recap_stage in _PROGRESSION_STAGE_ORDER:
            self._progression.progression_stage = recap_stage
        self._schedule_progression_save()
        return recap

    async def emit_prepared_session_recap(
        self, recap: dict[str, Any] | None, *, reason: str = "disconnect"
    ) -> bool:
        """Emit a previously prepared session recap world event."""
        if recap is None or not self.plugin.client.connected:
            return False
        try:
            await self.plugin._emit_world_event_safe(
                "mc_session_recap",
                recap["payload"],
                importance="normal",
                business_key=recap["business_key"],
                summary=recap["summary"],
                owner_recap=True,
                chronicle_topic=recap["topic"],
                chronicle_tags=recap["tags"],
            )
            return True
        except Exception as exc:
            log.warning("event=mc_session_recap_emit_failed reason=%s err=%s", reason, exc)
            return False

    async def flush_session_recap(self, *, reason: str = "disconnect") -> bool:
        """Emit session recap world event once and clear session recap buffers."""
        recap = self.prepare_session_recap(reason=reason)
        return await self.emit_prepared_session_recap(recap, reason=reason)


__all__ = ["_INTERACT_MILESTONE_LABELS", "_SHANGHAI_TZ", "_PlayBrainRecapMixin"]
