"""Event ingestion, trigger scheduling, and main play-loop execution for `McPlayBrain`."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
from typing import Any

from pydantic import ValidationError

from hakimi_plugin_sdk import PluginRpcError

from .play_brain_models import (
    _AUTOMATION_STRATEGY_STATE_KEY,
    _DEATH_DESPAWN_SECONDS,
    _HANDLED_MILESTONE_EVENTS,
    _PLAYER_NAME_RE,
    _PROGRESSION_STAGE_LABELS,
    MC_PLAY_RESPONSE_SCHEMA,
    MC_PLAY_TASK_INSTRUCTION,
    McBrainDecision,
    _clean_text,
    _sanitize_text,
    _strip_json_fences,
    normalize_dimension,
)

log = logging.getLogger("hakimi_plugin_minecraft")


class _PlayBrainLoopMixin:
    """Mixin providing snapshot/milestone ingestion, async run loop, and cycle orchestration."""

    def on_state_change(self) -> None:
        """Notify the loop of enabled/paused/bridge state transitions."""
        now_ready = self.is_ready()
        if not self._prev_ready and now_ready:
            self._last_decision_at = self._now()
        self._prev_ready = now_ready
        self._wake()

    def on_snapshot(self, snap: Any, *, already_observed: bool = False) -> None:
        """Handle snapshot updates: clear turns on disconnect and wake on connect."""
        connected = bool(getattr(snap, "connected", False))
        if (self._prev_connected and not connected) or (not connected and self.recent_turns):
            self.on_disconnect()
            return
        self._prev_connected = connected
        if not already_observed:
            self.observe_snapshot(snap)
        if getattr(snap, "combat_mode", "evade") == "guard":
            self._evade_backoff_active = False
            self._evade_noop_streak = 0
        now_ready = self.is_ready()
        if not self._prev_ready and now_ready:
            self._last_decision_at = self._now()
        self._prev_ready = now_ready
        self._wake()

    def on_milestone(self, event_type: str, event_data: dict[str, Any] | None = None) -> None:
        """Queue sanitized player chat or world milestone wakes."""
        if not self.plugin.enable_brain:
            return
        etype = _sanitize_text(str(event_type or ""), max_tokens=16)
        data = dict(event_data) if isinstance(event_data, dict) else {}

        if etype == "mc_player_chat":
            raw_player = str(data.get("player") or data.get("username") or "").strip()
            clean_player = _clean_text(raw_player)
            if not _PLAYER_NAME_RE.fullmatch(clean_player):
                clean_player = _sanitize_text(clean_player, max_tokens=10)[:16]
            raw_msg = str(data.get("message") or data.get("text") or "").strip()
            clean_msg = _sanitize_text(raw_msg, max_tokens=60)
            if not clean_msg:
                return
            now = self._now()
            self._note_player_chat(clean_player, now)
            self._pending_chats.append((clean_player, clean_msg))
            if len(self._pending_chats) > 6:
                self._pending_chats = self._pending_chats[-6:]
            if self._chat_first_at is None:
                self._chat_first_at = now
            max_coalesce = self._chat_first_at + max(self.config.chat_debounce_seconds * 2.5, 0.05)
            self._chat_ready_at = min(
                max_coalesce, now + max(0.0, self.config.chat_debounce_seconds)
            )
            self._wake()
            return

        if etype in _HANDLED_MILESTONE_EVENTS:
            if etype == "mc_low_food":
                raw_lf_food = data.get("food")
                if not isinstance(raw_lf_food, (int, float)) or isinstance(raw_lf_food, bool):
                    raw_lf_food = getattr(self.plugin.snapshot, "food", None)
                if (
                    isinstance(raw_lf_food, (int, float))
                    and not isinstance(raw_lf_food, bool)
                    and math.isfinite(float(raw_lf_food))
                    and float(raw_lf_food) >= 16.0
                ):
                    return
            if etype == "mc_death":
                self.reset_on_death()
                if data.get("pos") is not None:
                    death_dim = normalize_dimension(data.get("dimension"))
                    cave_entry_pos = self._resolve_underground_cave_entry(
                        data.get("pos"), death_dim
                    )
                    if self.record_waypoint(
                        "last_death",
                        data.get("pos"),
                        dimension=death_dim,
                        entry_pos=cave_entry_pos,
                        via="cave_entry" if cave_entry_pos else "",
                        despawn_at=float(self.plugin.clock()) + _DEATH_DESPAWN_SECONDS,
                    ):
                        self._schedule_waypoints_save()
            elif etype == "mc_rare_find" and data.get("pos") is not None and data.get("block"):
                clean_blk = re.sub(r"[^a-z0-9_]", "_", str(data.get("block") or "").lower())[:24]
                rare_dim = normalize_dimension(data.get("dimension"))
                cave_entry_pos = self._resolve_underground_cave_entry(data.get("pos"), rare_dim)
                if clean_blk and self.record_waypoint(
                    f"rare_{clean_blk}",
                    data.get("pos"),
                    dimension=rare_dim,
                    entry_pos=cave_entry_pos,
                    via="cave_entry" if cave_entry_pos else "",
                ):
                    self._schedule_waypoints_save()
            sanitized: dict[str, Any] = {"event_type": etype}
            raw_ev_player = data.get("player") or data.get("username")
            if raw_ev_player:
                sanitized["player"] = _sanitize_text(str(raw_ev_player), max_tokens=10)[:16]
            if etype == "mc_player_spotted" and self._is_player_spotted_suppressed(
                str(sanitized.get("player") or ""), self._now()
            ):
                self._last_reason = "suppressed:mc_player_spotted"
                return
            if data.get("block"):
                sanitized["block"] = _sanitize_text(str(data["block"]), max_tokens=16)[:48]
            if data.get("dimension"):
                sanitized["dimension"] = normalize_dimension(data["dimension"])
            if data.get("activity"):
                sanitized["activity"] = _sanitize_text(str(data["activity"]), max_tokens=16)
            raw_hp = data.get("health")
            if isinstance(raw_hp, (int, float)) and not isinstance(raw_hp, bool):
                fhp = float(raw_hp)
                if math.isfinite(fhp):
                    sanitized["health"] = fhp
            raw_food = data.get("food")
            if isinstance(raw_food, (int, float)) and not isinstance(raw_food, bool):
                ffood = float(raw_food)
                if math.isfinite(ffood):
                    sanitized["food"] = ffood
            raw_safe_food = data.get("safe_food_count")
            if (
                isinstance(raw_safe_food, int)
                and not isinstance(raw_safe_food, bool)
                and raw_safe_food >= 0
            ):
                sanitized["safe_food_count"] = raw_safe_food
            raw_dist = data.get("distance")
            if isinstance(raw_dist, (int, float)) and not isinstance(raw_dist, bool):
                fdist = float(raw_dist)
                if math.isfinite(fdist) and fdist >= 0:
                    sanitized["distance"] = round(fdist, 1)
            raw_resume_hp = data.get("resume_health")
            if (
                isinstance(raw_resume_hp, int)
                and not isinstance(raw_resume_hp, bool)
                and raw_resume_hp >= 0
            ):
                sanitized["resume_health"] = raw_resume_hp
            if data.get("combat_mode") in ("evade", "guard"):
                sanitized["combat_mode"] = data["combat_mode"]
            if data.get("action"):
                sanitized["action"] = _sanitize_text(str(data["action"]), max_tokens=12)[:32]
            if data.get("reason"):
                sanitized["reason"] = _sanitize_text(str(data["reason"]), max_tokens=12)[:32]
            self._pending_events.append(sanitized)
            if len(self._pending_events) > 5:
                self._pending_events = self._pending_events[-5:]
            self._wake()

    def _next_trigger(self, now: float) -> tuple[str | None, float]:
        if self._pending_chats:
            ready_at = self._chat_ready_at if self._chat_ready_at is not None else now
            cooldown_at = self._last_chat_handled_at + self.config.chat_cooldown_seconds
            target_at = max(ready_at, cooldown_at)
            if now >= target_at:
                return "player_chat", 0.0
            return None, max(0.0, target_at - now)
        if self._pending_events:
            target_at = self._last_event_handled_at + self.config.event_cooldown_seconds
            if now >= target_at:
                return "milestone_event", 0.0
            return None, max(0.0, target_at - now)
        snap = self.plugin.snapshot
        interval = self._compute_cruise_interval(snap, now)
        target_at = max(
            self._last_decision_at + max(0.01, interval),
            self._unavailable_backoff_until,
        )
        if now >= target_at:
            return "cruise", 0.0
        return None, max(0.0, target_at - now)

    async def step_once(self, trigger: str | None = None) -> str:
        """Deterministically run a single due (or explicit) brain cycle for local simulation."""
        if not self.is_ready():
            return "not_ready"
        effective = trigger
        if effective is None:
            effective, _ = self._next_trigger(self._now())
            if effective is None:
                return "idle"
        await self._execute_cycle(effective)
        return effective

    async def _run_loop(self) -> None:
        try:
            while not self._stop_requested:
                seq = self._wake_seq
                if not self.is_ready():
                    if self._wake_seq != seq:
                        continue
                    self._wake_event.clear()
                    if self._wake_seq != seq or self.is_ready() or self._stop_requested:
                        continue
                    await self._wake_event.wait()
                    continue

                now = self._now()
                trigger, wait_seconds = self._next_trigger(now)

                if trigger is not None:
                    await self._execute_cycle(trigger)
                    continue

                if self._wake_seq != seq:
                    continue
                self._wake_event.clear()
                if self._wake_seq != seq or self._stop_requested:
                    continue
                try:
                    await asyncio.wait_for(self._wake_event.wait(), timeout=wait_seconds)
                except TimeoutError:
                    pass
        except asyncio.CancelledError:
            raise

    def _pop_trigger_batch(
        self, trigger: str, now: float
    ) -> tuple[list[tuple[str, str]], list[dict[str, Any]], str]:
        chat_batch: list[tuple[str, str]] = []
        event_batch: list[dict[str, Any]] = []
        speaking_player = ""
        if trigger == "player_chat":
            chat_batch = list(self._pending_chats)
            self._pending_chats.clear()
            self._chat_first_at = None
            self._chat_ready_at = None
            speaking_player = next((p for p, _ in reversed(chat_batch) if p), "")
            if chat_batch:
                self._last_chat_handled_at = now
        elif trigger == "milestone_event":
            event_batch = list(self._pending_events)
            self._pending_events.clear()
            speaking_player = next(
                (str(ev.get("player") or "") for ev in reversed(event_batch) if ev.get("player")),
                "",
            )
            if event_batch:
                self._last_event_handled_at = now
        return chat_batch, event_batch, speaking_player

    async def _execute_cycle(self, trigger: str) -> None:
        async with self._decision_lock:
            if not self.is_ready():
                return
            now = self._now()
            snap = self.plugin.snapshot
            chat_batch, event_batch, speaking_player = self._pop_trigger_batch(trigger, now)
            if trigger == "player_chat" and not chat_batch:
                return
            if trigger == "milestone_event" and not event_batch:
                return

            self._cycle_busy = True
            try:
                await self._execute_cycle_body(
                    trigger=trigger,
                    now=now,
                    snap=snap,
                    chat_batch=chat_batch,
                    event_batch=event_batch,
                    speaking_player=speaking_player,
                )
            finally:
                self._cycle_busy = False

    async def load_macro_strategy(self, *, force: bool = False) -> dict[str, Any] | None:
        """Best-effort load active `mc_strategy_plan` from plugin KV (or ledger fallback)."""
        now_clk = float(self.plugin.clock())
        refresh_sec = max(1.0, float(getattr(self.config, "macro_strategy_refresh_seconds", 300.0)))
        if (
            not force
            and self._macro_strategy_fetched
            and 0.0 <= (now_clk - self._macro_strategy_fetched_at) < refresh_sec
        ):
            return self.active_macro_strategy(now=now_clk)

        client = getattr(self.plugin, "client", None)
        if client is None or not getattr(client, "connected", False):
            return self.active_macro_strategy(now=now_clk)

        raw: Any = None
        fetched_ok = False
        state_get = getattr(client, "state_get", None)
        if callable(state_get):
            try:
                async with asyncio.timeout(2.5):
                    raw = await state_get(_AUTOMATION_STRATEGY_STATE_KEY)
                fetched_ok = True
            except asyncio.CancelledError:
                raise
            except PluginRpcError as exc:
                log.warning("event=mc_strategy_kv_read_failed code=%s", exc.code)
            except Exception:
                log.debug("event=mc_strategy_kv_read_unavailable", exc_info=True)

        if raw is None:
            read_ledger = getattr(client, "read_ledger_events", None)
            if callable(read_ledger):
                try:
                    async with asyncio.timeout(2.5):
                        rows = await read_ledger(
                            target_module="minecraft",
                            event_type="mc_strategy_plan",
                            limit=1,
                        )
                    fetched_ok = True
                    if isinstance(rows, list) and rows:
                        raw = rows[0]
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.debug("event=mc_strategy_ledger_read_unavailable", exc_info=True)

        if fetched_ok:
            self._macro_strategy_fetched = True
            self._macro_strategy_fetched_at = now_clk
            self._macro_strategy_raw = raw if isinstance(raw, (dict, str)) else None
        else:
            # Back off briefly on transient errors without wiping an existing cached strategy.
            self._macro_strategy_fetched = True
            self._macro_strategy_fetched_at = now_clk - refresh_sec + min(30.0, refresh_sec)
        return self.active_macro_strategy(now=now_clk)

    async def _maybe_refresh_macro_strategy(self) -> None:
        """Refresh the cached overnight strategy plan when its refresh interval elapses."""
        await self.load_macro_strategy(force=False)

    async def _refresh_self_memories(self, *, query: str, limit: int = 4) -> None:
        """Best-effort recall domain-pinned Self memories without blocking the MC survival loop."""
        client = getattr(self.plugin, "client", None)
        recall_fn = getattr(client, "recall_self_memory", None)
        if not callable(recall_fn):
            return
        clean_query = _sanitize_text(str(query or ""), max_tokens=60)[:240].strip()
        try:
            items = await recall_fn(query=clean_query, limit=limit, timeout=2.5)
        except asyncio.CancelledError:
            raise
        except Exception:
            return
        if not isinstance(items, list):
            return
        merged = list(self._self_memories)
        for raw in items:
            if isinstance(raw, str):
                candidate = raw
            elif isinstance(raw, dict):
                topic = str(raw.get("topic") or raw.get("title") or "").strip()
                body = str(
                    raw.get("text") or raw.get("summary") or raw.get("excerpt") or ""
                ).strip()
                if topic and body and topic not in body:
                    candidate = f"{topic}: {body}"
                else:
                    candidate = body or topic
            else:
                continue
            clean_item = _sanitize_text(candidate, max_tokens=60)[:140].strip()
            if not clean_item:
                continue
            if clean_item in merged:
                merged.remove(clean_item)
            merged.append(clean_item)
        if len(merged) > 5:
            merged = merged[-5:]
        self._self_memories = merged

    async def _maybe_recall_boot_self_memories(self, snap: Any) -> None:
        """Load domain-pinned Self memories once on the first cruise after connect."""
        if self._self_memory_boot_loaded:
            return
        self._self_memory_boot_loaded = True
        stage = self.current_progression_stage(snap)
        stage_label = _PROGRESSION_STAGE_LABELS.get(stage, stage)
        parts: list[str] = []
        intent = _sanitize_text(self.plugin.session_intent, max_tokens=40)
        if intent:
            parts.append(intent)
        if stage_label:
            parts.append(stage_label)
        nearby_players = [
            str(p).strip() for p in (getattr(snap, "nearby_players", ()) or ()) if str(p).strip()
        ][:4]
        if nearby_players:
            parts.append(" ".join(nearby_players))
        query = " ".join(parts) or "Minecraft"
        await self._refresh_self_memories(query=query, limit=4)

    async def _maybe_recall_player_self_memories(
        self,
        *,
        speaking_player: str,
        chat_batch: list[tuple[str, str]],
    ) -> None:
        """Incrementally recall Self memories once per newly speaking player in this session."""
        speaker_clean = str(speaking_player or "").strip()
        speaker_key = speaker_clean.lower()
        if not speaker_key or speaker_key in self._self_memory_queried_players:
            return
        self._self_memory_queried_players.add(speaker_key)
        latest_msg = next(
            (str(m or "").strip() for p, m in reversed(chat_batch) if p == speaker_clean and m),
            "",
        )
        if not latest_msg and chat_batch:
            latest_msg = str(chat_batch[-1][1] or "").strip()
        query = f"{speaker_clean} {latest_msg[:60]}".strip()
        await self._refresh_self_memories(query=query, limit=3)

    async def _execute_cycle_body(
        self,
        *,
        trigger: str,
        now: float,
        snap: Any,
        chat_batch: list[tuple[str, str]],
        event_batch: list[dict[str, Any]],
        speaking_player: str,
    ) -> None:
        epoch = self._death_epoch
        if trigger != "player_chat" and "manual_hold" in snap.reflex_modes:
            self._last_decision_at = now
            self._last_reason = "按玩家指令原地等候"
            return
        if trigger == "milestone_event":
            filtered_events: list[dict[str, Any]] = []
            seen_spotted: set[str] = set()
            had_suppressed_spotted = False
            for ev in event_batch:
                if ev.get("event_type") == "mc_player_spotted":
                    ev_player = str(ev.get("player") or "").strip()
                    ev_key = ev_player.lower()
                    if (ev_key and ev_key in seen_spotted) or (
                        self._is_player_spotted_suppressed(ev_player, now)
                    ):
                        had_suppressed_spotted = True
                        continue
                    if ev_key:
                        seen_spotted.add(ev_key)
                filtered_events.append(ev)
            event_batch = filtered_events
            if not event_batch:
                if had_suppressed_spotted:
                    self._last_reason = "suppressed:mc_player_spotted"
                return
            speaking_player = next(
                (str(ev.get("player") or "") for ev in reversed(event_batch) if ev.get("player")),
                "",
            )
            for ev_key in seen_spotted:
                self._note_player_spotted(ev_key, now)
            if await self._try_survival_task(snap=snap, now=now, event_batch=event_batch):
                return
            if await self._try_fast_survival_milestone(event_batch=event_batch, snap=snap, now=now):
                return

        threat_recheck = self._threat_interrupt_pending
        threat_mob = self._last_threat_mob

        if trigger == "cruise":
            await self._maybe_recall_boot_self_memories(snap)
            await self._maybe_refresh_macro_strategy()
            if await self._try_survival_task(snap=snap, now=now):
                return
            if await self._try_sheltered_night_hold(snap=snap, threat_recheck=threat_recheck):
                self._last_decision_at = now
                self._first_cruise_pending = False
                return
            if await self._try_fast_goto_relay_continue(
                snap=snap, now=now, threat_recheck=threat_recheck
            ):
                self._last_decision_at = now
                self._first_cruise_pending = False
                return
            if await self._try_fast_drop_junk(snap=snap, now=now, threat_recheck=threat_recheck):
                self._last_decision_at = now
                self._first_cruise_pending = False
                return

        unavailable_reason = await self._check_budget_and_rate(now, trigger=trigger)
        if unavailable_reason is not None:
            if trigger == "cruise":
                self._unavailable_backoff_until = now + min(
                    15.0, max(1.0, float(self.config.recovery_step_interval_seconds) / 2.0)
                )
            await self._handle_unavailable(
                chat_batch=chat_batch,
                snap=snap,
                speaking_player=speaking_player,
                reason=unavailable_reason,
            )
            return

        screen_status, screen_reason, screen_parsed = await self._screen_if_needed(
            trigger=trigger, snap=snap, chat_batch=chat_batch, event_batch=event_batch
        )
        if screen_status == "blocked":
            self.screen_blocked_count += 1
            self._last_decision_at = now
            self._last_reason = (
                "screen_blocked"
                if screen_reason == "passed_false"
                else f"screen_blocked:{screen_reason}"[:60]
            )
            log.warning(
                "event=mc_brain_screen_blocked trigger=%s reason=%s count=%d",
                trigger,
                screen_reason,
                self.screen_blocked_count,
            )
            await self._push_status_safe()
            return
        if screen_status == "transient":
            if trigger == "cruise":
                self._unavailable_backoff_until = now + min(
                    15.0, max(1.0, float(self.config.recovery_step_interval_seconds) / 2.0)
                )
            await self._handle_unavailable(
                chat_batch=chat_batch,
                snap=snap,
                speaking_player=speaking_player,
                reason=screen_reason,
            )
            return

        routing_hint: dict[str, Any] | None = None
        if trigger == "cruise":
            cruise_outcome, routing_hint = await self._route_cruise_decision(
                screen_parsed,
                snap=snap,
                threat_recheck=threat_recheck,
                threat_mob=threat_mob,
            )
            if cruise_outcome in ("skip", "handled"):
                self._last_decision_at = now
                self._first_cruise_pending = False
                self._recovery_retry_pending = False
                self._threat_interrupt_pending = False
                self._last_threat_mob = ""
                if cruise_outcome == "handled":
                    self._post_death_recovery_pending = False
                return
        elif trigger == "player_chat":
            chat_outcome, routing_hint = await self._route_chat_intent(
                screen_parsed,
                snap=snap,
                chat_batch=chat_batch,
                speaking_player=speaking_player,
            )
            if chat_outcome == "handled":
                return
            await self._maybe_recall_player_self_memories(
                speaking_player=speaking_player,
                chat_batch=chat_batch,
            )

        await self._maybe_refresh_macro_strategy()
        gen_payload = self._build_generate_payload(
            trigger=trigger,
            snap=snap,
            chat_batch=chat_batch,
            event_batch=event_batch,
            routing_hint=routing_hint,
        )
        call_bucket = (
            self._urgent_call_times
            if trigger in ("player_chat", "milestone_event")
            else self._call_times
        )
        call_bucket.append(now)
        try:
            raw_out = await self.plugin.client.ai_generate(
                "mc.play",
                gen_payload,
                task_instruction=MC_PLAY_TASK_INSTRUCTION,
                response_schema=MC_PLAY_RESPONSE_SCHEMA,
                budget_lane="proactive",
            )
        except PluginRpcError as exc:
            if trigger == "cruise":
                self._unavailable_backoff_until = now + min(
                    15.0, max(1.0, float(self.config.recovery_step_interval_seconds) / 2.0)
                )
            await self._handle_unavailable(
                chat_batch=chat_batch,
                snap=snap,
                speaking_player=speaking_player,
                reason=exc.code,
            )
            return

        try:
            parsed = json.loads(_strip_json_fences(str(raw_out or "")))
            decision = McBrainDecision.model_validate(parsed)
        except (ValueError, TypeError, ValidationError) as exc:
            log.warning("event=mc_brain_invalid_decision trigger=%s err=%s", trigger, exc)
            self._last_decision_at = now
            self._chain_next_step = False
            self._recovery_retry_pending = True
            self._last_reason = "invalid_decision"
            await self._push_status_safe()
            return

        if epoch != self._death_epoch or not self.is_ready():
            return
        self._consecutive_cruise_skips = 0
        self._unavailable_backoff_until = 0.0
        self._last_decision_at = now
        if trigger != "player_chat" or decision.action != "none":
            self._first_cruise_pending = False
            self._recovery_retry_pending = False
            self._threat_interrupt_pending = False
            self._last_threat_mob = ""
            self._post_death_recovery_pending = False

        input_summary = (
            "; ".join(f"{p}:{m}" for p, m in chat_batch)
            if chat_batch
            else ",".join(str(ev.get("event_type") or "") for ev in event_batch)
            if event_batch
            else "cruise"
        )
        await self._apply_decision(
            decision,
            snap=snap,
            speaking_player=speaking_player,
            trigger=trigger,
            input_summary=input_summary,
            chat_batch=chat_batch,
            event_batch=event_batch,
        )


__all__ = ["_PlayBrainLoopMixin"]
