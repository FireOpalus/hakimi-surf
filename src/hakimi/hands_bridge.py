"""Modular `PluginBus` DomainHook delivering Hermes `hands` results back to origin chats.

When BOISER invokes `hands.dispatch` directly in an authorized group (via `@`) or in
private chat, or subscribes a periodic Topic Radar (`hands_topic_updated`), the kernel
attaches a server-verified `reply_scope` to `action.run`. Once `hakimi-plugin-hands`
finishes and emits `hands_task_completed`, `hands_task_failed`, or `hands_topic_updated`
with that `reply_scope`, this hook delivers the summary straight back to that exact group
or Owner DM via `speak_proactive` (preserving public group persona with zero
private-memory leakage), pulls any bounded outbox artifacts via `hands.artifacts.fetch`,
and consumes the ledger row on success.

New planner-owned tasks return only through the planner's private ledger.
Unscoped legacy and admin tasks never infer planner ownership.
"""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from collections.abc import Callable
from pathlib import PurePosixPath
from typing import Any

from hakimi_plugin_sdk.hands_privacy import detect_sensitive_goal
from hakimi_plugin_sdk.hands_results import hands_failure_flags

from .bot_server import is_persona_owner
from .memory_client import MemoryServiceError
from .models import delivery_guard
from .modules.actions import ActionCall, NoArgs
from .modules.base import sanitize_sensor_text
from .outgoing import send_platform_document, send_platform_image
from .plugin_bus import (
    _MAX_KV_VALUE_BYTES,
    DomainHook,
    OwnerChatPolicy,
    StateFallbackProvider,
    register_default_domain_hook,
)
from .security import (
    Rejected,
    authorize,
    clean_text,
    configured_secrets,
    redact_secrets,
    safe_output,
)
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


def _failure_state(event_type: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Keep typed radar failure details on both private and direct return paths."""
    if event_type != "hands_task_failed":
        return {}
    state: dict[str, Any] = hands_failure_flags(
        payload.get("error"), not_submitted=payload.get("not_submitted")
    )
    if not payload.get("topic_key"):
        return state
    if isinstance(payload.get("auto_paused"), bool):
        state["auto_paused"] = payload["auto_paused"]
    count = payload.get("consecutive_failures")
    if type(count) is int and 0 < count <= 1_000_000:
        state["consecutive_failures"] = count
    return state


def _select_trigger_message(
    *,
    event_type: str,
    private_owner: bool,
    auto_paused: bool,
    unconfirmed: bool = False,
    not_submitted: bool = False,
) -> str:
    if event_type == "hands_task_failed":
        audience = "用私聊口吻" if private_owner else "保持公开群聊口吻，不要泄露任何私密记忆，"
        status = "执行结果未确认" if unconfirmed else "执行失败"
        if not_submitted:
            status = "准备失败，本次任务未提交执行"
        next_step = "请先核对执行记录，避免重复提交。" if unconfirmed else ""
        if auto_paused:
            next_step += "明确说明周期专题已自动暂停，恢复订阅后才会继续定时巡查。"
        elif not unconfirmed:
            next_step = "询问是否需要重试。"
        return (
            f"[系统任务通知。请{audience}简短说明{status}和可确认的原因。"
            f"{next_step}不要编造调研结论，不要把 abstain 设为 true]"
        )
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
    still_allowed: Callable[[], bool],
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

    async def _still_ok() -> bool:
        return still_allowed()

    settings = getattr(service, "s", None)
    for item in artifacts[:_MAX_HANDS_ARTIFACTS]:
        if not still_allowed():
            return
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
            with delivery_guard(still_allowed):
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


_HANDS_SOURCES = {
    "hands_sessions_v1": ("active_tasks", "task_id"),
    "hands_radar_v1": ("topics", "topic_key"),
}


def hidden_hands_text(value: str, settings) -> bool:
    if not value:
        return False
    return (
        detect_sensitive_goal(value) is not None
        or redact_secrets(value, settings) != value
        or "[REDACTED]" in sanitize_sensor_text(value, settings, max_tokens=4096)
    )


def mask_hands_history(row: dict, settings) -> None:
    # The same task can have independent copies in the session registry,
    # the completion history and the radar. Inspect each before truncation.
    for field in ("title", "summary", "error", "last_summary", "last_error"):
        value = row.get(field)
        if isinstance(value, str) and hidden_hands_text(value, settings):
            row[field] = "[已隐去]"


def _filter_hands_state(bus, key, value):
    """Filter the decrypted read before a restored timer can use host-only secrets."""
    if key not in _HANDS_SOURCES or not isinstance(value, dict):
        return value
    for collection in ("topics", "active_tasks", "recent_completed"):
        rows = value.get(collection)
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            mask_hands_history(row, bus.s)
            if key == "hands_radar_v1" and (
                row.get("title") == "[已隐去]"
                or hidden_hands_text(str(row.get("goal") or ""), bus.s)
            ):
                # Keep the identity, audience and schedule available for
                # removal. Never let a derived title restore a hidden goal.
                row.update(goal="[已隐去]", title="[已隐去]", enabled=False)
    return value


async def _track_hands_sources(_bus, session, key, value):
    """Preserve a delivery token only while the same task or subscription remains authorized."""
    if key not in _HANDS_SOURCES:
        return
    collection, field = _HANDS_SOURCES[key]
    items = value.get(collection) if isinstance(value, dict) else None
    previous = session.domain_state.get(key, {})
    current = {}
    for item in items if isinstance(items, list) else ():
        if not isinstance(item, dict) or not isinstance(ident := item.get(field), str):
            continue
        # Retain no report or task contents. Updating unrelated work and saving
        # post-notification metadata must leave this result deliverable.
        policy = (
            item.get("reply_scope"),
            item.get("enabled", True),
            item.get("planner_owned", False),
            # Replacing the goal under the same topic key supersedes a report
            # still being composed. Keep no copy of the private goal.
            hash(str(item.get("goal", ""))) if key == "hands_radar_v1" else None,
        )
        prior = previous.get(ident)
        current[ident] = prior if prior and prior[0] == policy else (policy, object())
    session.domain_state[key] = current


async def _clear_hands_sources(_bus, session, key):
    if key in _HANDS_SOURCES:
        session.domain_state.pop(key, None)
    return False


def _hands_source_check(
    bus, session, payload, *, check_destination: bool = False
) -> Callable[[], bool] | None:
    scope = payload.get("reply_scope")
    planner_owned = payload.get("planner_owned") is True
    if not scope and not planner_owned:
        return None
    if scope is not None and scope != "" and (not isinstance(scope, str) or len(scope) > 128):
        return lambda: False
    target = (
        resolve_social_message(bus.service, scope, event_id="hands_queued", created_at=bus.clock())
        if isinstance(scope, str) and scope
        else None
    )
    if check_destination and (not scope or target is None):
        return lambda: False
    queue = bus.service.store.queue
    enforce_dest = target is not None and (check_destination or target.kind == "group")
    epoch = queue.platform_epoch(target.platform) if enforce_dest and target is not None else None
    destination = (
        bus.service.modules.chat_platforms.get(target.platform)
        if enforce_dest and target is not None
        else None
    )
    proxy = getattr(session, "proxy", None)
    enabled = getattr(proxy, "enabled", True)
    disable_seq = getattr(proxy, "module_disable_seq", 0)
    state = getattr(session, "domain_state", {})
    key, ident = "", ""
    if "scheduled" in payload and payload.get("topic_key"):
        key, ident = "hands_radar_v1", str(payload["topic_key"])
    elif payload.get("mode") == "task":
        key, ident = "hands_sessions_v1", str(payload.get("task_id") or "")
    source = state.get(key, {}).get(ident)

    def current() -> bool:
        if not (
            enabled
            and not getattr(session, "closed", False)
            and getattr(session, "ready", True)
            and getattr(proxy, "enabled", True)
            and getattr(proxy, "module_disable_seq", 0) == disable_seq
            and (source is None or state.get(key, {}).get(ident) is source)
        ):
            return False
        if enforce_dest and target is not None:
            return (
                queue.platform_epoch(target.platform) == epoch
                and bus.service.modules.chat_platforms.get(target.platform) is destination
            )
        return True

    return current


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
    source_current: Callable[[], bool] | None = None,
) -> None:
    if source_current is not None and not source_current():
        return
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

    queue = service.store.queue
    platform = target_msg.platform
    platform_epoch = queue.platform_epoch(platform)

    def current_grants() -> bool:
        return (
            (source_current is None or source_current())
            and queue.platform_epoch(platform) == platform_epoch
            and modules.chat_platforms.get(platform) is mod
            and mod.chat_connected(platform)
        )

    for attempt in range(_BUSY_RETRY_ATTEMPTS):
        if not current_grants():
            return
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
    if (
        not current_grants()
        or target_msg is None
        or target_msg.platform != platform
        or not authorize(target_msg, service.s)
    ):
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
            auto_paused=evidence_payload.get("auto_paused") is True,
            unconfirmed=evidence_payload.get("result_unconfirmed") is True,
            not_submitted=evidence_payload.get("not_submitted") is True,
        ),
        "intent_note": {"note": intent_note},
        "gate_condition": {},
    }

    def still_allowed() -> bool:
        # A group can still accept replies to incoming messages after it
        # opts out of proactive delivery. Re-resolve the original destination
        # after generation and each file download, including the bot identity.
        if not current_grants():
            return False
        current = resolve_social_message(
            service, reply_scope, event_id=target_msg.event_id, created_at=now
        )
        return (
            current is not None
            and current.session_parts(service.s.namespace)
            == target_msg.session_parts(service.s.namespace)
            and current.user_id == target_msg.user_id
            and authorize(current, service.s)
        )

    call = ActionCall(
        ticket=ticket,
        args=NoArgs(),
        now=now,
        evidence={
            "event_type": event_type,
            "source_module": "hands",
            "payload": evidence_payload,
        },
        still_allowed=still_allowed,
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
            await _deliver_hands_artifacts(service, bus, target_msg, list(artifacts), still_allowed)
        if business_key:
            ledger = getattr(service, "event_ledger", None)
            # Hosts with public-event filtering never post a private result
            # to the public ledger. Older local bridges can still have a
            # pending row. Never send a private business key to a remote ledger.
            if target_msg.kind != "group" and (
                callable(getattr(bus, "allows_public_event", None))
                or getattr(ledger, "is_remote", True)
            ):
                return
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


async def _post_planner_result(
    bus: Any, event_type: str, payload: dict[str, Any], frame: dict[str, Any]
) -> None:
    """Return a planner-initiated run privately without granting Hands ledger access."""
    ledger = getattr(bus.service, "event_ledger", None)
    key, summary = frame.get("business_key"), frame.get("summary")
    if (
        ledger is None
        or frame.get("write_ledger") is not True
        or not isinstance(key, str)
        or not key.startswith("hands:")
        or not isinstance(summary, str)
    ):
        return
    now = bus.clock()
    # Only the planner can settle this memo. Its future due time also wakes
    # the planner, unlike a self-memo posted for the current planning turn.
    ref = bus.service.store.vault.digest("hands-planner", key)[:24]
    evidence = {
        k: payload[k] for k in ("task_id", "topic_key", "error") if isinstance(payload.get(k), str)
    }
    evidence.update(_failure_state(event_type, payload))
    if evidence.get("result_unconfirmed"):
        summary = f"执行结果未确认（{evidence['error']}），请先核对执行记录，避免重复派单。"
        if evidence.get("auto_paused"):
            summary += "专题已自动暂停。"
    try:
        await ledger.post(
            "planner",
            event_type,
            safe_output(summary, bus.all_secrets(), limit=420),
            payload=evidence,
            target_module="planner",
            dedupe_key=f"hands:{ref}",
            visibility="owner_private",
            now=now,
            due_at=now + 1,
        )
    except (MemoryServiceError, PermissionError, Rejected, ValueError) as exc:
        # The owner ledger may not be configured. Never fall back to a public event.
        log.warning("event=hands_planner_result_skipped reason=%s", type(exc).__name__)


async def _hands_on_world_event(
    bus: Any,
    session: Any,
    event_type: str,
    raw_payload: dict[str, Any],
    frame: dict[str, Any],
) -> None:
    if event_type not in _HANDS_DIRECT_EVENTS:
        return
    if raw_payload.get("planner_owned") is True:
        if "reply_scope" not in raw_payload:
            await _post_planner_result(bus, event_type, raw_payload, frame)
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
        evidence_payload.update(_failure_state(event_type, raw_payload))
        kind = "周期专题雷达" if topic_key else "调研任务"
        unconfirmed = evidence_payload.get("result_unconfirmed") is True
        status = "执行结果未确认" if unconfirmed else "执行失败"
        if evidence_payload.get("not_submitted"):
            status = "准备失败，本次任务未提交执行"
        intent_note = f"{kind}「{title}」{status}（{evidence_payload['error']}）。"
        if unconfirmed:
            intent_note += "请先核对执行记录，避免重复提交。"
        if evidence_payload.get("auto_paused"):
            count = evidence_payload.get("consecutive_failures")
            failures = f"连续失败 {count} 次" if count else "连续失败达到上限"
            if unconfirmed:
                failures = f"连续 {count} 次未取得结果" if count else "连续未取得结果"
            intent_note += f"{failures}，已自动暂停。请告知需恢复订阅才能继续定时巡查。"
        elif not unconfirmed:
            intent_note += "请简短如实告知并询问是否重试。"

    source_current = _hands_source_check(bus, session, raw_payload, check_destination=True)
    if source_current is not None and not source_current():
        return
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
        source_current=source_current,
    )
    bg_fn = getattr(service, "background", None)
    if callable(bg_fn):
        bg_fn(coro)
    else:
        asyncio.create_task(coro)


def _allow_public_event(bus: Any, event_type: str, payload: dict[str, Any]) -> bool:
    # Direct results can contain owner attachments, task names and research excerpts.
    # An absent, stale or unresolvable destination is never evidence of a public request.
    if event_type not in _HANDS_DIRECT_EVENTS:
        return True
    scope = payload.get("reply_scope")
    if payload.get("planner_owned") is True or not isinstance(scope, str) or not scope:
        return False
    target = resolve_social_message(
        bus.service, scope, event_id="hands_public_check", created_at=bus.clock()
    )
    return target is not None and target.kind == "group" and authorize(target, bus.s)


def _owner_chat_policy(action: str, args: dict[str, Any]) -> OwnerChatPolicy:
    # A push opt-out must not prevent the originating chat from stopping
    # existing work. Starting, resuming and running still need a destination.
    stopping = action == "hands.close_task" or (
        action == "hands.unsubscribe_topic" and args.get("action", "delete") in ("pause", "delete")
    )
    return OwnerChatPolicy(
        requires_delivery=not stopping, accepts_attachments=action == "hands.dispatch"
    )


def build_hands_domain_hook() -> DomainHook:
    """Build the modular `PluginBus` DomainHook for the Hermes `hands` plugin."""
    return DomainHook(
        plugin_id="hands",
        # With 20 active tasks and 20 topics even the recovery metadata can
        # outgrow the legacy limit. Leave every other plugin's budget unchanged.
        state_fallback=StateFallbackProvider(
            plugin_id="hands",
            max_kv_value_bytes=_MAX_KV_VALUE_BYTES,
            on_state_set=_track_hands_sources,
            on_state_delete=_clear_hands_sources,
            filter_stored_state=_filter_hands_state,
        ),
        on_world_event=_hands_on_world_event,
        world_event_guard=_hands_source_check,
        owner_chat_policy=_owner_chat_policy,
        allow_public_event=_allow_public_event,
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
