"""Modular `PluginBus` DomainHook delivering Hermes `hands` results back to origin chats.

When BOISER invokes `hands.dispatch` directly in an authorized group (via `@`) or in
private chat, or subscribes a periodic Topic Radar (`hands_topic_updated`), the kernel
attaches a server-verified `reply_scope` to `action.run`. Once `hakimi-plugin-hands`
finishes and emits `hands_task_completed`, `hands_task_failed`, or `hands_topic_updated`
with that `reply_scope`, this hook delivers the summary straight back to that exact group
or Owner DM via `speak_proactive` (preserving public group persona with zero
private-memory leakage), pulls any bounded outbox artifacts via `hands.artifacts.fetch`,
and consumes the ledger row on success.
"""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from pathlib import PurePosixPath
from typing import Any

from .bot_server import is_persona_owner
from .modules.actions import ActionCall, NoArgs
from .modules.base import sanitize_sensor_text
from .outgoing import send_platform_document, send_platform_image
from .plugin_bus import DomainHook, register_default_domain_hook
from .security import Rejected, authorize, clean_text, configured_secrets
from .social_speak import resolve_social_message, speak_proactive

log = logging.getLogger("hakimi")

_BUSY_RETRY_ATTEMPTS = 4
_BUSY_RETRY_DELAY_SECONDS = 5.0
_MAX_HANDS_ARTIFACTS = 4
_MAX_ARTIFACT_FETCH_BYTES = 10 * 1024 * 1024
_ARTIFACT_FETCH_TIMEOUT = 30.0
_ARTIFACT_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,80}\Z")
_ARTIFACT_MIME_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9.+-]{0,31}/[A-Za-z0-9][A-Za-z0-9.+-]{0,95}\Z"
)
_MAX_ARTIFACT_FILENAME_LEN = 120
_HANDS_DIRECT_EVENTS = frozenset(
    {"hands_task_completed", "hands_task_failed", "hands_topic_updated"}
)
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
_HANDS_TOPIC_UPDATE_TRIGGER_GROUP = (
    "[系统周期专题雷达更新触发：你定时追踪的公开专题刚检测到了新的实质进展。"
    "请结合 jit_proactive_intent.module_material 里的最新简报与来源，用自然清晰的公开群聊口吻"
    "把核心变化与关键信息发回群里分享；如有附带图表或文件可简短说明随后附上；"
    "保持公开人设、不要泄露任何私密记忆，这是明确的专题播报，不要把 abstain 设为 true]"
)
_HANDS_TOPIC_UPDATE_TRIGGER_OWNER = (
    "[系统周期专题雷达更新触发：你帮 BOISER 定时追踪的专题刚检测到了新的实质进展。"
    "请结合 jit_proactive_intent.module_material 里的最新简报与来源，用自然贴心的私聊口吻"
    "向 BOISER 汇报核心变化与关键出处；如有附带图表或文件可简短说明随后附上，"
    "不要把 abstain 设为 true]"
)


def _sanitize_artifact_filename(raw: Any, settings: Any = None) -> str:
    cleaned = clean_text(str(raw or ""))
    if not cleaned:
        return ""
    if settings is not None:
        for secret in configured_secrets(settings):
            if secret and len(secret) >= 6 and secret in cleaned:
                return ""
    base = PurePosixPath(cleaned.replace("\\", "/")).name.strip()
    if (
        not base
        or base in {".", ".."}
        or base.startswith(".")
        or ".." in base
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in base)
    ):
        return ""
    lower = base.lower()
    if "[role=" in lower or "[cq:" in lower:
        return ""
    suffix = PurePosixPath(base).suffix
    if len(suffix) > 16 or suffix == base:
        suffix = ""
    if len(base) > _MAX_ARTIFACT_FILENAME_LEN:
        max_stem = _MAX_ARTIFACT_FILENAME_LEN - len(suffix)
        stem = (base[: len(base) - len(suffix)] if suffix else base)[:max_stem].rstrip(" .")
        if not stem:
            return ""
        base = f"{stem}{suffix}"
        if base.startswith(".") or ".." in base:
            return ""
    return base


def _sanitize_artifact_mime(raw: Any) -> str:
    candidate = str(raw or "").split(";", 1)[0].strip().lower()
    if _ARTIFACT_MIME_RE.fullmatch(candidate):
        return candidate
    return "application/octet-stream"


def _parse_artifacts(raw_artifacts: Any, settings: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_artifacts, list):
        return []
    parsed: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for item in raw_artifacts:
        if len(parsed) >= _MAX_HANDS_ARTIFACTS:
            break
        if not isinstance(item, dict):
            continue
        aid = str(item.get("artifact_id") or "").strip()
        if not aid or aid in seen_ids or not _ARTIFACT_ID_RE.fullmatch(aid):
            continue
        kind = str(item.get("kind") or "").strip().lower()
        if kind not in {"image", "document"}:
            continue
        filename = _sanitize_artifact_filename(item.get("filename"), settings)
        if not filename:
            continue
        mime_type = _sanitize_artifact_mime(item.get("mime_type"))
        raw_size = item.get("byte_size")
        byte_size = (
            raw_size
            if isinstance(raw_size, int)
            and not isinstance(raw_size, bool)
            and 0 <= raw_size <= _MAX_ARTIFACT_FETCH_BYTES
            else 0
        )
        seen_ids.add(aid)
        parsed.append(
            {
                "artifact_id": aid,
                "filename": filename,
                "mime_type": mime_type,
                "byte_size": byte_size,
                "kind": kind,
            }
        )
    return parsed


def _select_trigger_message(*, event_type: str, private_owner: bool) -> str:
    if event_type == "hands_topic_updated":
        return (
            _HANDS_TOPIC_UPDATE_TRIGGER_OWNER
            if private_owner
            else _HANDS_TOPIC_UPDATE_TRIGGER_GROUP
        )
    return _HANDS_DIRECT_REPLY_TRIGGER_OWNER if private_owner else _HANDS_DIRECT_REPLY_TRIGGER_GROUP


async def _deliver_hands_artifacts(
    service: Any,
    bus: Any,
    target_msg: Any,
    artifacts: list[dict[str, Any]],
) -> None:
    if not artifacts:
        return
    effective_bus = (
        bus
        if (bus is not None and hasattr(bus, "invoke_rpc_blob"))
        else getattr(service, "plugin_bus", None)
    )
    if effective_bus is None or not hasattr(effective_bus, "invoke_rpc_blob"):
        return
    if not authorize(target_msg, service.s):
        return

    async def _still_ok() -> bool:
        return bool(authorize(target_msg, service.s))

    settings = getattr(service, "s", None)
    for item in artifacts[:_MAX_HANDS_ARTIFACTS]:
        aid = str(item.get("artifact_id") or "").strip()
        item_kind = str(item.get("kind") or "document").strip().lower()
        if not aid:
            continue
        try:
            res = await effective_bus.invoke_rpc_blob(
                "hands",
                "hands.artifacts.fetch",
                {"artifact_id": aid},
                max_response_blob_bytes=_MAX_ARTIFACT_FETCH_BYTES,
                timeout=_ARTIFACT_FETCH_TIMEOUT,
            )
            raw_blob = getattr(res, "blob", None)
            if not isinstance(raw_blob, (bytes, bytearray)) or not raw_blob:
                log.warning(
                    "event=hands_artifact_delivered scope_kind=%s kind=%s "
                    "status=failed reason=empty_blob",
                    target_msg.kind,
                    item_kind,
                )
                continue
            res_data = res.data if isinstance(getattr(res, "data", None), dict) else {}
            eff_kind = str(res_data.get("kind") or item_kind or "document").strip().lower()
            eff_filename = _sanitize_artifact_filename(
                res_data.get("filename") or getattr(res, "blob_filename", ""),
                settings,
            ) or str(item.get("filename") or "")
            eff_mime = _sanitize_artifact_mime(
                res_data.get("mime_type")
                or getattr(res, "blob_mime_type", "")
                or item.get("mime_type")
            )
            if eff_kind == "image":
                await send_platform_image(
                    service,
                    target_msg,
                    bytes(raw_blob),
                    mime_type=eff_mime,
                    filename=eff_filename or "artifact.png",
                    before_send=_still_ok,
                    proactive=True,
                )
            else:
                await send_platform_document(
                    service,
                    target_msg,
                    bytes(raw_blob),
                    filename=eff_filename or "artifact.bin",
                    mime_type=eff_mime,
                    before_send=_still_ok,
                    proactive=True,
                )
            log.info(
                "event=hands_artifact_delivered scope_kind=%s kind=%s status=done",
                target_msg.kind,
                eff_kind,
            )
        except asyncio.CancelledError:
            raise
        except Rejected as exc:
            reason = str(exc) if re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", str(exc)) else "rejected"
            log.warning(
                "event=hands_artifact_delivered scope_kind=%s kind=%s status=failed reason=%s",
                target_msg.kind,
                item_kind,
                reason,
            )
        except Exception as exc:
            log.warning(
                "event=hands_artifact_delivered scope_kind=%s kind=%s status=failed reason=%s",
                target_msg.kind,
                item_kind,
                type(exc).__name__,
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
    bus: Any = None,
    artifacts: list[dict[str, Any]] | None = None,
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
        "trigger_message": _select_trigger_message(
            event_type=event_type,
            private_owner=private_owner,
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
    if outcome.status == "done":
        if artifacts:
            await _deliver_hands_artifacts(service, bus, target_msg, list(artifacts))
        if business_key:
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

    topic_key = sanitize_sensor_text(
        str(raw_payload.get("topic_key") or ""), settings, max_tokens=16
    )[:64]
    artifacts = _parse_artifacts(raw_payload.get("artifacts"), settings)

    evidence_payload: dict[str, Any] = {
        "task_id": task_id,
        "title": title,
        "mode": str(raw_payload.get("mode") or ("topic" if topic_key else "task"))[:16],
        "model": str(raw_payload.get("model") or "")[:48],
    }
    if topic_key:
        evidence_payload["topic_key"] = topic_key
    if artifacts:
        evidence_payload["artifacts"] = [
            {
                "filename": item["filename"],
                "kind": item["kind"],
                "byte_size": item["byte_size"],
            }
            for item in artifacts
        ]
    if event_type == "hands_task_completed":
        evidence_payload["report"] = clean_report
        intent_note = (
            f"BOISER 刚才委托的调研任务「{title}」已完成，请把核心结论和来源清晰整理后发回当前会话"
        )
    elif event_type == "hands_topic_updated":
        evidence_payload["report"] = clean_report
        intent_note = (
            f"周期专题雷达「{title}」检测到新进展，请把最新变化和关键来源清晰整理后发回当前会话"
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
        bus=bus,
        artifacts=artifacts,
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
