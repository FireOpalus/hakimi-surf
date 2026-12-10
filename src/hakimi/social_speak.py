"""Platform-agnostic JIT proactive social speaking for any authenticated chat transport."""

from __future__ import annotations

import asyncio
import inspect
import json
from typing import Any

from .bot_server import is_persona_owner
from .budget_policy import PROACTIVE_LANE
from .generation_policy import Scenario
from .models import Message
from .modules.actions import ActionCall, Outcome
from .modules.base import sanitize_sensor_text
from .outgoing import deliver_proactive_jit
from .routing import RouteDecision
from .security import authorize
from .social import RecipientResolver, owner_binding, owner_target, resolve_owner_scope

JIT_TRIGGER_MESSAGE = (
    "[系统主动意图触发：这是你自己先前排定的主动发言时刻。请结合 "
    "jit_proactive_intent、待分享见闻与近期上下文，用自然松弛的口语开口；"
    "若 jit_proactive_intent 含 recently_shared_topics，说明那些话题近期已在其他频道或之前分享过，"
    "除非当前上下文刚有人主动提起，否则绝不重复提及；"
    "私聊可自然开启新话头或挂念日常，群聊若正逢严肃争执或完全插不上嘴可将 abstain 设为 true]"
)
HANDS_DIRECT_REPLY_TRIGGER_GROUP = (
    "[系统任务回流触发：BOISER 刚才在这个群里让你去做的公开调研/资料整理已经完成了。"
    "请结合 jit_proactive_intent.module_material 里的完整调研结论，用自然清晰的公开群聊口吻"
    "直接把核心结论与关键来源整理好发回群里给大家看；保持公开人设、不要泄露任何私密记忆，"
    "这是明确交付结果，不要把 abstain 设为 true]"
)
HANDS_DIRECT_REPLY_TRIGGER_OWNER = (
    "[系统任务回流触发：BOISER 刚才在私聊里让你去做的调研/整理任务已经完成了。"
    "请结合 jit_proactive_intent.module_material 里的完整结果，用自然贴心的私聊口吻"
    "直接向 BOISER 汇报核心结论、关键来源与产物路径（如有），不要把 abstain 设为 true]"
)


def resolve_social_message(
    service: Any,
    target_scope: str,
    *,
    event_id: str,
    created_at: float,
) -> Message | None:
    """Resolve any active verified Owner scope or `<platform>:<gid>` group scope to Message."""
    scope = str(target_scope or "").strip()
    if not scope or scope.startswith("channel:"):
        return None
    modules = getattr(service, "modules", None)
    owner_hit = RecipientResolver(service.s, modules).resolve_owner(scope)
    if owner_hit is not None:
        plat, _binding, _canonical = owner_hit
        if modules is not None:
            mod = modules.chat_platforms.get(plat)
            if mod is None or mod.inactive_reason is not None:
                return None
        return owner_target(service.s, plat, created_at, event_id)
    if scope in {"owner", "owner_dm"} or scope.startswith(("owner:", "boundowner:", "private:")):
        return None
    plat, sep, gid = scope.partition(":")
    gid = gid.strip()
    if not sep or not gid or modules is None:
        return None
    mod = modules.chat_platforms.get(plat)
    if mod is None or mod.inactive_reason is not None:
        return None
    if mod.normalize_recipient(scope) != scope:
        return None
    policies = getattr(service.s, "group_policies", {}) or {}
    if policies.get(scope, "at_only") == "muted":
        return None
    bot_id = str(mod.bot_id_for(plat) or "").strip()
    if not bot_id:
        binding = owner_binding(service.s, plat)
        bot_id = binding.bot_id if binding is not None else mod.module_id
    if not bot_id:
        return None
    return Message(
        platform=plat,
        bot_id=bot_id,
        event_id=event_id,
        user_id="0",
        conversation_id=gid,
        kind="group",
        text="",
        addressed=True,
        created_at=created_at,
    )


def resolve_social_target(
    service: Any,
    platform: str,
    bot_id: str,
    target_scope: str,
    *,
    event_id: str,
    created_at: float,
) -> Message | None:
    """Resolve a canonical proactive scope (`boundowner:...` or `<plat>:<gid>`) to Message."""
    scope = str(target_scope or "").strip()
    if not scope or scope.startswith("channel:"):
        return None
    modules = getattr(service, "modules", None)
    if scope in {"owner", "owner_dm"} or scope.startswith(("owner:", "boundowner:", "private:")):
        owner_hit = RecipientResolver(service.s, modules).resolve_owner(scope)
        if owner_hit is None:
            return None
        hit_plat, _, _ = owner_hit
        if hit_plat != platform:
            return None
        if modules is not None:
            mod = modules.chat_platforms.get(platform)
            if mod is None or mod.inactive_reason is not None:
                return None
        return owner_target(service.s, platform, created_at, event_id)
    prefix = f"{platform}:"
    if scope.startswith(prefix):
        gid = scope[len(prefix) :].strip()
        if not gid or not bot_id:
            return None
        if service.s.group_policies.get(scope, "at_only") == "muted":
            return None
        if modules is not None:
            mod = modules.chat_platforms.get(platform)
            if mod is not None and (
                mod.inactive_reason is not None or mod.normalize_recipient(scope) != scope
            ):
                return None
        return Message(
            platform=platform,
            bot_id=bot_id,
            event_id=event_id,
            user_id="0",
            conversation_id=gid,
            kind="group",
            text="",
            addressed=True,
            created_at=created_at,
        )
    return None


def _accepts_kwarg(fn: Any, name: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    return any(
        p.kind == inspect.Parameter.VAR_KEYWORD
        or (
            p.name == name
            and p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
        )
        for p in sig.parameters.values()
    )


def _sanitize_resonance_bundle(
    bundle: dict[str, Any], settings: Any
) -> tuple[str, dict[str, Any], list[dict[str, Any]]]:
    """Sanitize a target-scoped resonance bundle into material, experience, and 1-2 memories."""
    raw_exp = bundle.get("experience")
    exp = raw_exp if isinstance(raw_exp, dict) else {}
    exp_source = sanitize_sensor_text(str(exp.get("source") or ""), settings, max_tokens=16)
    exp_event_type = sanitize_sensor_text(str(exp.get("event_type") or ""), settings, max_tokens=20)
    exp_title = sanitize_sensor_text(str(exp.get("title") or ""), settings, max_tokens=48)
    exp_summary = sanitize_sensor_text(str(exp.get("summary") or ""), settings, max_tokens=140)
    exp_ref = sanitize_sensor_text(str(exp.get("ref") or ""), settings, max_tokens=24)

    experience_obj: dict[str, Any] = {}
    if exp_source:
        experience_obj["source"] = exp_source
    if exp_event_type:
        experience_obj["event_type"] = exp_event_type
    if exp_title:
        experience_obj["title"] = exp_title
    if exp_summary:
        experience_obj["summary"] = exp_summary
    if exp_ref:
        experience_obj["ref"] = exp_ref

    exp_parts: list[str] = []
    if exp_source:
        exp_parts.append(f"见闻({exp_source})")
    if exp_title:
        exp_parts.append(exp_title)
    if exp_summary and exp_summary != exp_title:
        exp_parts.append(exp_summary)
    if exp_ref:
        exp_parts.append(exp_ref)
    exp_material = " ".join(exp_parts)

    sanitized_memories: list[dict[str, Any]] = []
    raw_memories = bundle.get("memories")
    if isinstance(raw_memories, (list, tuple)):
        for mem in raw_memories[:2]:
            if not isinstance(mem, dict):
                continue
            mem_source = sanitize_sensor_text(str(mem.get("source") or ""), settings, max_tokens=16)
            mem_topic = sanitize_sensor_text(str(mem.get("topic") or ""), settings, max_tokens=28)
            mem_text = sanitize_sensor_text(str(mem.get("text") or ""), settings, max_tokens=80)
            if not (mem_topic or mem_text):
                continue
            entry: dict[str, Any] = {}
            if mem_source:
                entry["source"] = mem_source
            if mem_topic:
                entry["topic"] = mem_topic
            if mem_text:
                entry["text"] = mem_text
            if mem.get("score") is not None:
                try:
                    entry["score"] = round(float(mem["score"]), 3)
                except (TypeError, ValueError):
                    pass
            raw_entities = mem.get("entities")
            if isinstance(raw_entities, (list, tuple)):
                clean_entities = [
                    ent
                    for raw_ent in raw_entities[:4]
                    if (ent := sanitize_sensor_text(str(raw_ent or ""), settings, max_tokens=16))
                ]
                if clean_entities:
                    entry["entities"] = clean_entities
            sanitized_memories.append(entry)

    return exp_material, experience_obj, sanitized_memories


async def speak_proactive(
    service: Any,
    target_msg: Message | None,
    call: ActionCall,
) -> Outcome:
    """Generate and deliver a JIT proactive turn over any authenticated chat module."""
    ticket, ts = call.ticket, call.now
    ws = service.world_state
    intent_id = ticket["id"]
    action_type = ticket["action_type"]
    target_module = call.evidence.get("source_module") or ticket["target_module"]
    desktop_context_hint = call.desktop_hint

    if target_msg is None or not authorize(target_msg, service.s):
        return Outcome("gated_skip", "unauthorized_scope")

    private_owner = target_msg.kind == "private" and is_persona_owner(target_msg, service.s)
    gate_cond = (
        ticket.get("gate_condition") if isinstance(ticket.get("gate_condition"), dict) else {}
    )
    resonance_share_id = str(gate_cond.get("resonance_share_id") or "").strip()
    ticket_scope = str(ticket.get("target_scope") or "").strip()
    resonance_engine = getattr(service, "share_resonance", None)
    resonance_bundle: dict[str, Any] | None = None
    resonance_exp_material = ""
    resonance_experience: dict[str, Any] = {}
    resonance_memories: list[dict[str, Any]] = []

    if resonance_share_id:
        if target_msg.kind == "group":
            expected_scope = f"{target_msg.platform}:{target_msg.conversation_id}"
            if ticket_scope and ticket_scope != expected_scope:
                return Outcome("gated_skip", "resonance_scope_mismatch")
        else:
            if not private_owner:
                return Outcome("gated_skip", "unauthorized_scope")
            owner_match = resolve_owner_scope(ticket_scope, service.s) if ticket_scope else None
            if owner_match is None or owner_match[0] != target_msg.platform:
                return Outcome("gated_skip", "resonance_scope_mismatch")
            expected_scope = ticket_scope
        if resonance_engine is None or not hasattr(resonance_engine, "load_share_for_scope"):
            return Outcome("gated_skip", "resonance_unavailable")
        load_fn = resonance_engine.load_share_for_scope
        if _accepts_kwarg(load_fn, "now"):
            resonance_bundle = await load_fn(resonance_share_id, expected_scope, now=ts)
        else:
            resonance_bundle = await load_fn(resonance_share_id, expected_scope)
        if not isinstance(resonance_bundle, dict):
            return Outcome("gated_skip", "resonance_share_unavailable")
        if target_msg.kind == "group" and resonance_bundle.get("is_owner"):
            return Outcome("gated_skip", "resonance_scope_mismatch")
        resonance_exp_material, resonance_experience, resonance_memories = (
            _sanitize_resonance_bundle(resonance_bundle, service.s)
        )

    selected_news = {}
    if ticket.get("source_event_id") or gate_cond.get("share_news"):
        selected_news = await ws.experience.reserve_news(target_msg, ticket, ts)
        if selected_news is None:
            return Outcome("gated_skip", "news_already_shared_or_expired")

    module = service.modules.get(target_module)
    if module and module.inactive_reason:
        return Outcome("gated_skip", module.inactive_reason)
    parts = [await module.social_material(ticket)] if module else []
    if call.evidence:
        parts.append(
            "事件:"
            + call.evidence["event_type"]
            + " "
            + json.dumps(call.evidence["payload"], ensure_ascii=False, separators=(",", ":"))
        )
    if resonance_exp_material:
        parts.append(resonance_exp_material)
    direct_hands_reply = action_type == "hands_direct_reply"
    material_limit = 900 if direct_hands_reply else (220 if resonance_bundle is not None else 90)
    material_summary = sanitize_sensor_text(
        " | ".join(filter(None, parts)), service.s, max_tokens=material_limit
    )
    session = await service.sessions.snapshot(target_msg)
    recent = list(session.get("recent_messages", []))[-10:]
    if not recent and target_msg.kind == "group" and getattr(service, "hot", None):
        ring = service.hot.rings.get(service.hot.key(target_msg))
        if ring:
            for seq, item, _ in list(ring.messages.values())[-10:]:
                if service.hot.recalled(target_msg, item.event_id):
                    continue
                recent.append(
                    {
                        "seq": seq,
                        "role": "assistant" if item.user_id == item.bot_id else "user",
                        "text": item.text,
                        "speaker": item.sender_nickname
                        or ("吉米奈喵" if item.user_id == item.bot_id else "群友"),
                        "user_id": item.user_id,
                        "event_id": item.event_id,
                        "created_at": item.created_at,
                    }
                )

    batch_affection: dict[str, dict[str, Any]] = {}
    aff = getattr(service.store.runtime, "affection", None)
    if aff is not None and aff.config.enabled:
        seen_uids: set[str] = set()
        excluded_bots = {"0", target_msg.bot_id}
        if target_msg.platform in {"onebot", "qq"}:
            excluded_bots.update(getattr(service.s, "bot_qq_ids", ()))
        for item in reversed(recent):
            uid = str(item.get("user_id", "")).strip()
            if not uid or uid in seen_uids or uid in excluded_bots:
                continue
            seen_uids.add(uid)
            try:
                prof = await aff.profile(target_msg.platform, uid)
                batch_affection[uid] = {
                    "score": prof["score"],
                    "lv": prof["lv"],
                    "tier": prof["tier"],
                    "attitude": prof["attitude"],
                }
            except Exception:
                continue
            if len(batch_affection) >= 6:
                break

    ws_summary = await ws.chat_sensor_payload(target_msg)
    jit_intent: dict[str, Any] = {
        "intent_id": intent_id,
        "target_module": target_module,
        "action_type": action_type,
        "mood": ticket.get("mood") or ws.current.mood,
        "intent_note": ticket.get("intent_note") or {},
    }
    if material_summary:
        jit_intent["module_material"] = material_summary
    if resonance_experience:
        jit_intent["resonance_experience"] = resonance_experience
    if resonance_memories:
        jit_intent["resonance_memories"] = resonance_memories
    if desktop_context_hint:
        jit_intent["desktop_context_hint"] = desktop_context_hint
    exp_mgr = getattr(ws, "experience", None)
    if not resonance_share_id and exp_mgr is not None and getattr(exp_mgr, "ready", False):
        recent_titles_fn = getattr(exp_mgr, "recent_shared_titles", None)
        if callable(recent_titles_fn):
            raw_recent_titles = await recent_titles_fn(ts, limit=5)
            cleaned_titles = [
                clean_t
                for raw_t in raw_recent_titles
                if (clean_t := sanitize_sensor_text(str(raw_t or ""), service.s, max_tokens=28))
            ]
            if cleaned_titles:
                jit_intent["recently_shared_topics"] = cleaned_titles

    trigger_text = (
        (HANDS_DIRECT_REPLY_TRIGGER_OWNER if private_owner else HANDS_DIRECT_REPLY_TRIGGER_GROUP)
        if direct_hands_reply
        else JIT_TRIGGER_MESSAGE
    )
    payload: dict[str, Any] = {
        "current_message": trigger_text,
        "current_sender": {
            "nickname": "BOISER" if private_owner else "系统主动触发",
            "user_id": target_msg.user_id,
        },
        "surface": target_msg.kind,
        "directly_addressed": True,
        "recent_messages": recent,
        "rolling_summary": session.get("rolling_summary", ""),
        "session_epoch": session["epoch"],
        "session_enabled": False,
        "history_revision": session.get("history_revision", 0),
        "interaction_chains": {},
        "allowed_reply_ids": [],
        "jit_proactive_intent": jit_intent,
    }
    news = [selected_news] if selected_news else await ws.experience.news(target_msg, ts, limit=2)
    if news:
        payload["unshared_world_news"] = news
    if batch_affection:
        payload["batch_affection"] = batch_affection
    if ws_summary:
        payload["world_state_summary"] = ws_summary

    payload.update(await service.modules.context_data(limit=3, now=ts, message=target_msg))
    if (
        isinstance(payload.get("recent_bili_surfed"), list)
        and payload["recent_bili_surfed"]
        and exp_mgr is not None
        and getattr(exp_mgr, "ready", False)
    ):
        shared_refs_fn = getattr(exp_mgr, "shared_public_refs", None)
        if callable(shared_refs_fn):
            shared_refs = await shared_refs_fn(ts)
            if shared_refs:
                allowed_refs = {
                    str(ref_v).strip()
                    for ref_v in (
                        selected_news.get("ref") if isinstance(selected_news, dict) else "",
                        resonance_experience.get("ref"),
                    )
                    if str(ref_v or "").strip()
                }
                blocked_refs = shared_refs - allowed_refs
                if blocked_refs:
                    filtered_surfed = [
                        item
                        for item in payload["recent_bili_surfed"]
                        if not (
                            isinstance(item, dict)
                            and str(item.get("bvid") or "").strip() in blocked_refs
                        )
                    ]
                    if filtered_surfed:
                        payload["recent_bili_surfed"] = filtered_surfed
                    else:
                        payload.pop("recent_bili_surfed", None)

    if private_owner:
        cloud_mem = getattr(service, "cloud_memory", None)
        if cloud_mem is not None:
            mem_data = await asyncio.to_thread(cloud_mem.for_message, target_msg, "", recall=False)
            if mem_data:
                payload.update(mem_data)
        notebook = getattr(service, "notebook", None)
        if notebook is not None:
            snap = notebook.for_message(target_msg)
            if snap:
                payload["owner_notebook_snapshot"] = snap
        dual_data = await service.sessions.dual.prefetch(
            target_msg,
            "",
            recall=True,
            related_user_ids=[target_msg.user_id],
        )
    else:
        dual_data = await service.sessions.dual.prefetch(
            target_msg,
            "",
            recall=False,
            related_user_ids=list(batch_affection.keys()),
        )
    if dual_data:
        payload["dual_memory_data"] = dual_data

    route = RouteDecision("chat", tier=1, need_memory_recall=private_owner)
    scenario = Scenario.OWNER_PRIVATE if private_owner else Scenario.FAST_CHAT
    subject = service.store.subject(target_msg)
    if not authorize(target_msg, service.s):
        return Outcome("gated_skip", "unauthorized_scope")
    if not call.still_allowed():
        return Outcome("gated_skip", "action_no_longer_eligible")
    try:
        raw_reply = await service.ai.generate(
            payload,
            subject,
            scenario=scenario,
            message=target_msg,
            route=route,
            budget_lane=PROACTIVE_LANE,
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        return Outcome("not_dispatched", f"gen_failed:{type(exc).__name__}"[:48])

    def _life_clock() -> float:
        engine = getattr(service, "life_engine", None)
        clock_fn = getattr(engine, "clock", None) if engine is not None else None
        return float(clock_fn()) if callable(clock_fn) else float(ts)

    async def owner_available() -> bool:
        from .social_policy import SocialProactivePolicy

        return not await SocialProactivePolicy(
            service,
            target_msg.platform,
            lambda: target_msg.bot_id,
        ).owner_recently_active(ticket, max(ts, _life_clock()))

    res = await deliver_proactive_jit(
        service,
        target_msg,
        raw_reply,
        reply_id=f"jit:{intent_id}",
        intent_id=None if direct_hands_reply else intent_id,
        still_allowed=call.still_allowed,
        before_delivery=(owner_available if (private_owner and not direct_hands_reply) else None),
        allow_direct_group_reply=direct_hands_reply,
    )
    status = str(res.get("status", "not_dispatched"))
    if status == "sent":
        delivered_at = max(ts, _life_clock())
        if resonance_engine is not None:
            try:
                if resonance_share_id and hasattr(resonance_engine, "mark_delivered"):
                    mark_fn = resonance_engine.mark_delivered
                    if _accepts_kwarg(mark_fn, "now"):
                        await mark_fn(resonance_share_id, now=delivered_at)
                    else:
                        await mark_fn(resonance_share_id)
                elif ticket_scope and hasattr(resonance_engine, "record_shared"):
                    rec_fn = resonance_engine.record_shared
                    if _accepts_kwarg(rec_fn, "now"):
                        await rec_fn(ticket_scope, now=delivered_at)
                    else:
                        await rec_fn(ticket_scope)
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
        if resonance_share_id and isinstance(resonance_bundle, dict):
            exp_mgr = getattr(ws, "experience", None)
            mark_news_fn = (
                getattr(exp_mgr, "mark_news_shared", None) if exp_mgr is not None else None
            )
            if callable(mark_news_fn):
                raw_exp = resonance_bundle.get("experience")
                exp_data = raw_exp if isinstance(raw_exp, dict) else {}
                src_event_id = str(resonance_bundle.get("source_event_id") or "").strip()
                exp_source = str(
                    exp_data.get("source") or resonance_experience.get("source") or ""
                ).strip()
                exp_ref = str(exp_data.get("ref") or resonance_experience.get("ref") or "").strip()
                exp_title = str(
                    exp_data.get("title") or resonance_experience.get("title") or ""
                ).strip()
                if src_event_id or exp_ref or exp_title:
                    try:
                        await mark_news_fn(
                            event_id=src_event_id,
                            source=exp_source,
                            ref=exp_ref,
                            title=exp_title,
                            now=delivered_at,
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        pass
        return Outcome("done", "proactive_sent", {"delivery": res})
    if status in ("not_dispatched", "uncertain"):
        return Outcome(status, status, {"delivery": res})
    return Outcome("gated_skip", status, {"delivery": res})
