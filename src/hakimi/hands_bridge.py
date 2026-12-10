"""Modular `PluginBus` DomainHook delivering Hermes `hands` results back to origin chats.

When BOISER invokes `hands.dispatch` directly in an authorized group (via `@`) or in
private chat, the kernel attaches a server-verified `reply_scope` to `action.run`.
Once `hakimi-plugin-hands` finishes and emits `hands_task_completed` or
`hands_task_failed` with that `reply_scope`, this hook delivers the result straight
back to that exact group or Owner DM via `speak_proactive` (preserving public group
persona with zero private-memory leakage, and consuming the ledger row on success).
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any

from .bot_server import is_persona_owner
from .modules.actions import ActionCall, NoArgs
from .modules.base import sanitize_sensor_text
from .plugin_bus import DomainHook, register_default_domain_hook
from .security import authorize
from .social_speak import resolve_social_message, speak_proactive

log = logging.getLogger("hakimi")

_BUSY_RETRY_ATTEMPTS = 4
_BUSY_RETRY_DELAY_SECONDS = 5.0
_HANDS_DIRECT_EVENTS = frozenset({"hands_task_completed", "hands_task_failed"})
_HANDS_DIRECT_REPLY_TRIGGER_GROUP = (
    "[系统任务回流触发：BOISER 刚才在这个群里让你去做的公开调研/资料整理已经完成了。"
    "请结合 jit_proactive_intent.module_material 里的完整调研结论，用自然清晰的公开群聊口吻"
    "直接把核心结论与关键来源整理好发回群里给大家看；保持公开人设、不要泄露任何私密记忆，"
    "这是明确交付结果，不要把 abstain 设为 true]"
)
_HANDS_DIRECT_REPLY_TRIGGER_OWNER = (
    "[系统任务回流触发：BOISER 刚才在私聊里让你去做的调研/整理任务已经完成了。"
    "请结合 jit_proactive_intent.module_material 里的完整结果，用自然贴心的私聊口吻"
    "直接向 BOISER 汇报核心结论、关键来源与产物路径（如有），不要把 abstain 设为 true]"
)


def _is_target_session_busy(service: Any, target_msg: Any) -> bool:
    store = getattr(service, "store", None)
    if store is None or not hasattr(store, "session_scope"):
        return False
    scope = store.session_scope(target_msg)
    ingress = getattr(getattr(service, "ingress_scheduler", None), "entries", ())
    dialogue = getattr(getattr(service, "dialogue_scheduler", None), "entries", ())
    if scope in ingress or scope in dialogue:
        return True
    if target_msg.kind == "private":
        owner_lock = getattr(service, "owner_dialogue_lock", None)
        if owner_lock is not None and owner_lock.locked():
            return True
    return False


async def _deliver_hands_direct_reply(
    service: Any,
    *,
    event_type: str,
    reply_scope: str,
    business_key: str,
    evidence_payload: dict[str, Any],
    intent_note: str,
    clock_fn: Any,
) -> None:
    now = float(clock_fn()) if callable(clock_fn) else 0.0
    delivery_id = f"hands_direct_{uuid.uuid4().hex[:10]}"
    target_msg = resolve_social_message(
        service,
        reply_scope,
        event_id=f"hands:{delivery_id}",
        created_at=now,
    )
    if target_msg is None or not authorize(target_msg, service.s):
        log.info(
            "event=hands_direct_reply_done scope_kind=invalid "
            "status=gated_skip reason=unauthorized_scope"
        )
        return

    modules = getattr(service, "modules", None)
    mod = modules.chat_platforms.get(target_msg.platform) if modules is not None else None
    if (
        mod is None
        or mod.inactive_reason is not None
        or not mod.chat_connected(target_msg.platform)
    ):
        log.info(
            "event=hands_direct_reply_done scope_kind=%s "
            "status=not_dispatched reason=platform_offline",
            target_msg.kind,
        )
        return

    for attempt in range(_BUSY_RETRY_ATTEMPTS):
        if not _is_target_session_busy(service, target_msg):
            break
        if attempt + 1 < _BUSY_RETRY_ATTEMPTS:
            await asyncio.sleep(_BUSY_RETRY_DELAY_SECONDS)

    now = float(clock_fn()) if callable(clock_fn) else now
    target_msg = resolve_social_message(
        service,
        reply_scope,
        event_id=f"hands:{delivery_id}",
        created_at=now,
    )
    if target_msg is None or not authorize(target_msg, service.s):
        return

    private_owner = target_msg.kind == "private" and is_persona_owner(target_msg, service.s)
    ticket: dict[str, Any] = {
        "id": delivery_id,
        "action_name": "social.speak",
        "target_module": "hands",
        "action_type": "hands_direct_reply",
        "target_scope": reply_scope,
        "origin": "owner_chat",
        "direct_reply": True,
        "material_max_tokens": 900,
        "trigger_message": (
            _HANDS_DIRECT_REPLY_TRIGGER_OWNER
            if private_owner
            else _HANDS_DIRECT_REPLY_TRIGGER_GROUP
        ),
        "intent_note": {"note": intent_note},
        "gate_condition": {},
    }
    call = ActionCall(
        ticket=ticket,
        args=NoArgs(),
        now=now,
        evidence={
            "event_type": event_type,
            "source_module": "hands",
            "payload": evidence_payload,
        },
        still_allowed=lambda: bool(authorize(target_msg, service.s)),
    )
    try:
        outcome = await speak_proactive(service, target_msg, call)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.warning(
            "event=hands_direct_reply_done scope_kind=%s status=not_dispatched reason=%s",
            target_msg.kind,
            type(exc).__name__,
        )
        return

    log.info(
        "event=hands_direct_reply_done scope_kind=%s status=%s reason=%s",
        target_msg.kind,
        outcome.status,
        outcome.reason,
    )
    if outcome.status == "done" and business_key:
        ledger = getattr(service, "event_ledger", None)
        if ledger is not None and hasattr(ledger, "consume"):
            ledger_ref = (
                business_key if business_key.startswith("hands:") else f"hands:{business_key}"
            )
            try:
                await ledger.consume(
                    ledger_ref,
                    consumer="hands",
                    allow_owner_private=False,
                    allowed_sources={"hands"},
                    now=float(clock_fn()) if callable(clock_fn) else None,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                pass


async def _hands_on_world_event(
    bus: Any,
    session: Any,
    event_type: str,
    raw_payload: dict[str, Any],
    frame: dict[str, Any],
) -> None:
    if event_type not in _HANDS_DIRECT_EVENTS:
        return
    raw_scope = str(raw_payload.get("reply_scope") or "").strip()
    if not raw_scope:
        return
    service = getattr(bus, "service", None)
    if service is None:
        return
    settings = getattr(bus, "s", getattr(service, "s", None))
    reply_scope = sanitize_sensor_text(raw_scope, settings, max_tokens=24)[:128].strip()
    if not reply_scope:
        return

    title = sanitize_sensor_text(
        str(raw_payload.get("title") or "调研任务"), settings, max_tokens=24
    )[:64]
    task_id = sanitize_sensor_text(str(raw_payload.get("task_id") or ""), settings, max_tokens=16)[
        :40
    ]
    raw_report = str(
        frame.get("report_text") or raw_payload.get("result_excerpt") or frame.get("summary") or ""
    )
    clean_report = sanitize_sensor_text(raw_report, settings, max_tokens=820)
    clean_error = sanitize_sensor_text(
        str(raw_payload.get("error") or ""), settings, max_tokens=24
    )[:64]
    business_key = sanitize_sensor_text(
        str(frame.get("business_key") or raw_payload.get("business_key") or ""),
        settings,
        max_tokens=40,
    )[:128]

    evidence_payload: dict[str, Any] = {
        "task_id": task_id,
        "title": title,
        "mode": str(raw_payload.get("mode") or "task")[:16],
        "model": str(raw_payload.get("model") or "")[:48],
    }
    if event_type == "hands_task_completed":
        evidence_payload["report"] = clean_report
        intent_note = (
            f"BOISER 刚才委托的调研任务「{title}」已完成，请把核心结论和来源清晰整理后发回当前会话"
        )
    else:
        evidence_payload["error"] = clean_error or "execution_failed"
        intent_note = (
            f"BOISER 刚才委托的调研任务「{title}」后台执行失败（{evidence_payload['error']}），"
            "请简短如实告知并询问是否重试"
        )

    coro = _deliver_hands_direct_reply(
        service,
        event_type=event_type,
        reply_scope=reply_scope,
        business_key=business_key,
        evidence_payload=evidence_payload,
        intent_note=intent_note,
        clock_fn=getattr(bus, "clock", None),
    )
    bg_fn = getattr(service, "background", None)
    if callable(bg_fn):
        bg_fn(coro)
    else:
        asyncio.create_task(coro)


def build_hands_domain_hook() -> DomainHook:
    """Build the modular `PluginBus` DomainHook for the Hermes `hands` plugin."""
    return DomainHook(
        plugin_id="hands",
        on_world_event=_hands_on_world_event,
    )


def register_hands_plugin_bus_hooks(bus: Any | None = None) -> DomainHook:
    """Register Hermes `hands` `PluginBus` hooks globally or on a specific `PluginBus`."""
    hook = build_hands_domain_hook()
    if bus is None:
        register_default_domain_hook(hook)
    else:
        bus.register_domain_hook(hook)
    return hook


register_hands_plugin_bus_hooks()
