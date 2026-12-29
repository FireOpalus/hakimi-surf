"""Unified privacy-guarded memory hub for cross-module writes and recalls."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .bot_server import is_persona_owner, untrusted_input
from .config import Settings
from .memory_client import MemoryServiceClient, MemoryServiceError
from .models import Message
from .modules.base import sanitize_sensor_text
from .owner_memory import OwnerMemoryStore
from .reply_style import trim_complete_text
from .security import Rejected, clean_text, configured_secrets, redact_secrets, safe_output
from .social import owner_target
from .vector_codec import supports_kwarg

log = logging.getLogger("hakimi")

_PLATFORM_ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,47}$")
_DUAL_CATEGORIES = frozenset({"event", "milestone", "slang", "habit", "consensus", "open_question"})
_CHAT_CLOUD_KEYS = ("owner_core_memory", "owner_recalled_memories")
_PLANNER_HISTORY_MAX_AGE_SECONDS = 129600.0
_CAPABILITY_SEAL = object()
_MAX_BG_WRITES = 64

_supports_kwarg = supports_kwarg


def _normalize_recall_text(text: Any) -> str:
    raw = clean_text(str(text or "")).lower()
    return re.sub(r"[\s\W_]+", "", raw)


def _char_bigrams(norm: str) -> set[str]:
    if len(norm) < 2:
        return set()
    return {norm[i : i + 2] for i in range(len(norm) - 1)}


def _is_text_duplicate(text_a: Any, text_b: Any) -> bool:
    norm_a = _normalize_recall_text(text_a)
    norm_b = _normalize_recall_text(text_b)
    if not norm_a or not norm_b:
        return False
    if norm_a == norm_b:
        return True
    shorter = min(len(norm_a), len(norm_b))
    if shorter >= 10 and (norm_a in norm_b or norm_b in norm_a):
        return True
    if shorter >= 12:
        bg_a = _char_bigrams(norm_a)
        bg_b = _char_bigrams(norm_b)
        union = len(bg_a | bg_b)
        if union > 0 and (len(bg_a & bg_b) / union) >= 0.80:
            return True
    return False


def _extract_lineage_id(item: dict[str, Any]) -> str:
    direct = item.get("lineage_id")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    meta = item.get("metadata")
    if isinstance(meta, dict):
        nested = meta.get("lineage_id")
        if isinstance(nested, str) and nested.strip():
            return nested.strip()
    tags = item.get("tags")
    if isinstance(tags, Sequence) and not isinstance(tags, str | bytes):
        for tag in tags:
            if not isinstance(tag, str):
                continue
            cleaned = tag.strip()
            if cleaned.startswith("lineage:") and len(cleaned) > 8:
                return cleaned[8:].strip()
            if cleaned.startswith("lin:") and len(cleaned) > 4:
                return cleaned[4:].strip()
    return ""


def _recall_entry_text(item: dict[str, Any]) -> str:
    val = item.get("excerpt") if item.get("excerpt") is not None else item.get("text")
    return str(val or "").strip()


def _dedupe_recall_entries(
    entries: Sequence[dict[str, Any]],
    *,
    max_items: int = 6,
) -> list[dict[str, Any]]:
    """Deduplicate recalled memories by shared ``lineage_id`` (merging) and text overlap."""
    merged: list[dict[str, Any]] = []
    lineage_to_idx: dict[str, int] = {}

    for raw in entries:
        if not isinstance(raw, dict):
            continue
        text = _recall_entry_text(raw)
        if not text:
            continue
        item = dict(raw)
        lineage = _extract_lineage_id(item)
        if lineage:
            item["lineage_id"] = lineage

        if lineage and lineage in lineage_to_idx:
            target = merged[lineage_to_idx[lineage]]
            text_key = "excerpt" if "excerpt" in target else "text"
            cur_text = _recall_entry_text(target)
            if _is_text_duplicate(cur_text, text):
                if len(text) > len(cur_text):
                    target[text_key] = trim_complete_text(text, 480)
            else:
                target[text_key] = trim_complete_text(f"{cur_text} | {text}", 480)
            if not target.get("title") and item.get("title"):
                target["title"] = item["title"]
            if not target.get("topic") and item.get("topic"):
                target["topic"] = item["topic"]
            if not target.get("date") and item.get("date"):
                target["date"] = item["date"]
            target["lineage_id"] = lineage
            continue

        dup_found = False
        for idx, existing in enumerate(merged):
            cur_text = _recall_entry_text(existing)
            if _is_text_duplicate(cur_text, text):
                text_key = "excerpt" if "excerpt" in existing else "text"
                if len(text) > len(cur_text):
                    existing[text_key] = trim_complete_text(text, 480)
                if lineage and not _extract_lineage_id(existing):
                    existing["lineage_id"] = lineage
                    lineage_to_idx[lineage] = idx
                dup_found = True
                break
        if dup_found:
            continue

        if len(merged) >= max_items:
            continue
        merged.append(item)
        if lineage:
            lineage_to_idx[lineage] = len(merged) - 1
    return merged


def _prune_duplicate_dual_chronicles(
    dual_data: Any,
    recalled_memories: Sequence[dict[str, Any]],
) -> Any:
    """Strip Zone 1 ``chronicle_recall`` items already covered by ``owner_recalled_memories``."""
    if not isinstance(dual_data, dict) or not recalled_memories:
        return dual_data
    chronicles = dual_data.get("chronicle_recall")
    if not isinstance(chronicles, list) or not chronicles:
        return dual_data
    ref_texts: list[str] = []
    for item in recalled_memories:
        if not isinstance(item, dict):
            continue
        txt = _recall_entry_text(item)
        title = str(item.get("title") or item.get("topic") or "").strip()
        if txt:
            ref_texts.append(txt)
        if title and txt:
            ref_texts.append(f"{title} {txt}")
    if not ref_texts:
        return dual_data
    kept: list[Any] = []
    for entry in chronicles:
        c_text = (
            entry
            if isinstance(entry, str)
            else str(entry.get("text") or "")
            if isinstance(entry, dict)
            else ""
        )
        if c_text and any(_is_text_duplicate(c_text, ref) for ref in ref_texts):
            continue
        kept.append(entry)
    return {**dual_data, "chronicle_recall": kept}


@dataclass(frozen=True, slots=True)
class MemoryCapability:
    """Unforgeable per-turn memory access token minted strictly via capability_for()."""

    is_owner: bool
    is_private: bool
    can_read_owner_private: bool
    can_write_owner_private: bool
    can_read_cloud_memory: bool
    surface: Literal["private", "group", "public_task"]
    platform: str
    session_scope: str
    _seal: object = field(repr=False, compare=False)

    def __post_init__(self) -> None:
        if self._seal is not _CAPABILITY_SEAL:
            raise PermissionError("MemoryCapability must be constructed via capability_for()")


def capability_for(
    message: Message | None,
    settings: Settings,
    *,
    sandbox: bool = False,
) -> MemoryCapability:
    """Mint a protocol-verified MemoryCapability using is_persona_owner() only."""
    if sandbox or message is None:
        return MemoryCapability(
            is_owner=False,
            is_private=False,
            can_read_owner_private=False,
            can_write_owner_private=False,
            can_read_cloud_memory=False,
            surface="public_task",
            platform="",
            session_scope="",
            _seal=_CAPABILITY_SEAL,
        )
    verified_owner = bool(is_persona_owner(message, settings))
    is_priv = bool(
        message.kind == "private"
        and isinstance(message.conversation_id, str)
        and message.conversation_id == message.user_id
    )
    owner_priv = verified_owner and is_priv
    can_cloud = owner_priv and bool(getattr(settings, "enable_antigravity_memory", False))
    surface: Literal["private", "group", "public_task"] = (
        "private" if message.kind == "private" else "group"
    )
    scope = f"{message.platform}:{message.kind}:{message.conversation_id}"
    return MemoryCapability(
        is_owner=verified_owner,
        is_private=is_priv,
        can_read_owner_private=owner_priv,
        can_write_owner_private=owner_priv,
        can_read_cloud_memory=can_cloud,
        surface=surface,
        platform=str(message.platform or ""),
        session_scope=scope,
        _seal=_CAPABILITY_SEAL,
    )


@dataclass(frozen=True)
class ExperienceWriteResult:
    """Result flags and IDs returned by ``MemoryHub.record_experience``."""

    recap_written: bool = False
    ledger_event_id: str | None = None
    chronicle_written: bool = False
    owner_memory_id: str | None = None


class MemoryHub:
    """Resident facade unifying cross-surface memory writes and context recalls."""

    def __init__(
        self,
        settings: Settings,
        service: Any,
        *,
        owner_memory: OwnerMemoryStore | None = None,
        memory_client: MemoryServiceClient | None = None,
        embedder: Any = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.s = settings
        self.settings = settings
        self.service = service
        self._explicit_owner_memory = owner_memory
        self._explicit_memory_client = memory_client
        self._lazy_owner_memory: OwnerMemoryStore | None = None
        self._embedder = embedder
        self.clock = clock
        self._writes: int = 0
        self._recalls: int = 0
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._closed: bool = False

    def _memory_client(self) -> MemoryServiceClient | None:
        if self._explicit_memory_client is not None:
            return self._explicit_memory_client
        mc = getattr(self.service, "memory_client", None)
        return mc if isinstance(mc, MemoryServiceClient) else None

    @staticmethod
    def _source_client_for_platform(platform: str) -> str:
        mapping = {
            "onebot": "qq_private",
            "qq": "qq_private",
            "telegram": "tg_private",
            "voice_companion": "voice",
            "voice": "voice",
        }
        return mapping.get(str(platform or "").strip().lower(), str(platform or "hakimi_surf"))

    def capability_for(
        self,
        message: Message | None,
        *,
        sandbox: bool = False,
    ) -> MemoryCapability:
        """Verify protocol-layer Owner identity and mint an unforgeable MemoryCapability."""
        return capability_for(message, self.s, sandbox=sandbox)

    def _embedder_client(self) -> Any:
        if self._embedder is not None:
            return self._embedder
        ai = getattr(self.service, "ai", None)
        sessions = self._sessions()
        for holder, attr in (
            (self.service, "embedder"),
            (self.service, "embeddings"),
            (ai, "embeddings"),
            (ai, "embedder"),
            (sessions, "embedder"),
            (sessions, "embeddings"),
        ):
            cand = getattr(holder, attr, None) if holder is not None else None
            if cand is not None:
                return cand
        return None

    def _owner_memory(self) -> OwnerMemoryStore | None:
        if self._explicit_owner_memory is not None:
            return self._explicit_owner_memory
        svc_om = getattr(self.service, "owner_memory", None)
        if svc_om is not None:
            return svc_om
        if self._lazy_owner_memory is None:
            store = getattr(self.service, "store", None)
            vault = getattr(store, "vault", None) if store is not None else None
            mc = self._memory_client()
            remote_owner = (
                mc.owner_client(system_trusted=True)
                if mc is not None and mc.owner_enabled
                else None
            )
            self._lazy_owner_memory = OwnerMemoryStore(
                self.s,
                vault=vault,
                embedder=self._embedder_client(),
                clock=lambda: self.clock(),
                remote_client=remote_owner,
            )
        elif self._lazy_owner_memory.embedder is None:
            emb = self._embedder_client()
            if emb is not None:
                self._lazy_owner_memory.embedder = emb
        return self._lazy_owner_memory

    @property
    def owner_memory(self) -> OwnerMemoryStore | None:
        """Public accessor for Zone 2 OwnerMemoryStore (used by ShareResonanceEngine)."""
        return self._owner_memory()

    def _schedule_owner_memory_write(
        self,
        owner_mem: Any,
        *,
        source: str,
        topic: str,
        text: str,
        category: str,
        tags: tuple[str, ...],
        now: float,
    ) -> bool:
        """Offload Zone 2 SQLite write off the asyncio event loop; sync fallback if no loop."""
        if self._closed or owner_mem is None:
            return False
        has_sync = hasattr(owner_mem, "record_sync")
        has_async = hasattr(owner_mem, "record")
        if not has_sync and not has_async:
            return False
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        if loop is not None:
            if len(self._bg_tasks) >= _MAX_BG_WRITES:
                log.warning(
                    "event=memory_hub_bg_write_dropped reason=queue_full category=%s",
                    category,
                )
                return False

            async def _run_write() -> None:
                try:
                    if getattr(owner_mem, "is_remote", False) and has_async:
                        await owner_mem.record(
                            source,
                            topic,
                            text,
                            category=category,
                            tags=tags,
                            now=now,
                        )
                    elif has_sync:
                        await asyncio.to_thread(
                            owner_mem.record_sync,
                            source,
                            topic,
                            text,
                            category=category,
                            tags=tags,
                            now=now,
                        )
                    else:
                        await owner_mem.record(
                            source,
                            topic,
                            text,
                            category=category,
                            tags=tags,
                            now=now,
                        )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    log.debug(
                        "event=memory_hub_owner_bg_write_failed category=%s exc=%s",
                        category,
                        type(exc).__name__,
                    )

            task = loop.create_task(_run_write(), name=f"memory-hub-{category}")
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)
            return True

        if not has_sync:
            return False
        try:
            return bool(
                owner_mem.record_sync(
                    source,
                    topic,
                    text,
                    category=category,
                    tags=tags,
                    now=now,
                )
            )
        except Exception as exc:
            log.debug(
                "event=memory_hub_owner_sync_write_failed category=%s exc=%s",
                category,
                type(exc).__name__,
            )
            return False

    def _schedule_owner_event_write(
        self,
        *,
        cap: MemoryCapability | None,
        system_trusted: bool = False,
        dedupe_key: str,
        source_client: str,
        conversation_id: str,
        user_text: str,
        assistant_text: str,
        tag: str,
        now: float,
    ) -> bool:
        """Offload immutable Layer 0 Zone 2 event ingest to hakimi-memory off the chat turn."""
        if self._closed:
            return False
        mc = self._memory_client()
        if mc is None or not mc.owner_enabled:
            return False
        try:
            owner_client = mc.owner_client(cap, system_trusted=system_trusted)
        except PermissionError:
            return False
        if owner_client is None:
            return False
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False
        if len(self._bg_tasks) >= _MAX_BG_WRITES:
            log.warning("event=memory_hub_bg_event_dropped reason=queue_full")
            return False

        async def _run_event() -> None:
            try:
                await owner_client.record_event(
                    dedupe_key=dedupe_key,
                    source_client=source_client,
                    conversation_id=conversation_id,
                    user_text=user_text,
                    assistant_text=assistant_text,
                    tag=tag,
                    now=now,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.debug(
                    "event=memory_hub_owner_event_write_failed source=%s exc=%s",
                    source_client,
                    type(exc).__name__,
                )

        task = loop.create_task(_run_event(), name=f"memory-hub-event-{source_client}")
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return True

    async def drain_background_writes(
        self,
        *,
        max_wait: float = 5.0,
        cancel_on_timeout: bool = False,
    ) -> int:
        """Await tracked offloaded Zone 2 writes cleanly (bounded by max_wait seconds)."""
        drained = 0
        deadline = time.monotonic() + max(0.0, float(max_wait))
        while self._bg_tasks:
            pending = tuple(self._bg_tasks)
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                if cancel_on_timeout:
                    for task in pending:
                        task.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)
                break
            done, still = await asyncio.wait(pending, timeout=remaining)
            for task in done:
                drained += 1
                if not task.cancelled():
                    _ = task.exception()
            if still:
                if cancel_on_timeout:
                    for task in still:
                        task.cancel()
                    await asyncio.gather(*still, return_exceptions=True)
                break
        return drained

    async def close(self, *, max_wait: float = 5.0) -> None:
        """Drain background writes and release lazy Zone 2 resources cleanly."""
        self._closed = True
        await self.drain_background_writes(max_wait=max_wait, cancel_on_timeout=True)
        if self._lazy_owner_memory is not None:
            await self._lazy_owner_memory.close()

    def _sessions(self) -> Any:
        return getattr(self.service, "sessions", None)

    def _public_memory(self) -> Any:
        return getattr(self.service, "public_memory", None)

    def _event_ledger(self) -> Any:
        return getattr(self.service, "event_ledger", None)

    def _identity(self) -> Any:
        return getattr(self.service, "identity", None)

    def _notebook(self) -> Any:
        return getattr(self.service, "notebook", None)

    def _cloud_memory(self) -> Any:
        return getattr(self.service, "cloud_memory", None)

    def _all_secrets(self) -> list[str]:
        seen: dict[str, None] = {}
        svc_secrets = getattr(self.service, "secrets", None)
        if svc_secrets:
            for raw in svc_secrets:
                if isinstance(raw, str) and raw:
                    seen[raw] = None
        for raw in configured_secrets(self.s):
            if raw:
                seen[raw] = None
        raw_self = getattr(self.s, "memory_self_token", None)
        if raw_self is not None:
            self_val = (
                raw_self.get_secret_value()
                if hasattr(raw_self, "get_secret_value")
                else str(raw_self)
            )
            if self_val:
                seen[self_val] = None
        return list(seen)

    def _has_configured_owner(self) -> bool:
        return bool(self.s.owner_qq_id or getattr(self.s, "social_owner_bindings", None))

    def _configured_owner_platforms(self) -> list[str]:
        preferred = getattr(self.s, "owner_delivery_platform", "onebot") or "onebot"
        ordered: list[str] = [preferred]
        if "onebot" not in ordered:
            ordered.append("onebot")
        bindings = getattr(self.s, "social_owner_bindings", None) or {}
        for plat in bindings:
            if plat not in ordered and plat != "qq":
                ordered.append(plat)
        return ordered

    def _resolve_owner_targets(self, ts: float, event_id: str) -> list[tuple[str, Message, bool]]:
        """Return `(platform, message, is_verified_binding)` for all configured owner platforms."""
        targets: list[tuple[str, Message, bool]] = []
        bindings = getattr(self.s, "social_owner_bindings", None) or {}
        for plat in self._configured_owner_platforms():
            msg = owner_target(self.s, plat, ts, event_id)
            if msg is not None:
                targets.append((plat, msg, True))
                continue
            if plat != "onebot" and plat != "qq":
                binding = bindings.get(plat)
                if binding is not None:
                    fallback = Message(
                        platform=plat,
                        bot_id=binding.bot_id,
                        user_id=binding.user_id,
                        conversation_id=binding.user_id,
                        kind="private",
                        text="",
                        addressed=True,
                        event_id=event_id,
                        created_at=ts,
                    )
                    targets.append((plat, fallback, True))
        return targets

    def _is_verified_private_owner(self, message: Message | None) -> bool:
        return self.capability_for(message).can_read_owner_private

    def status_counts(self) -> dict[str, int]:
        return {"writes": self._writes, "recalls": self._recalls}

    def record_turn_recap(self, message: Message, reply_text: str) -> bool:
        """Record a concise private-owner chat turn recap into the cross-surface ring and Zone 2."""
        cap = self.capability_for(message)
        identity = self._identity()
        owner_mem = self._owner_memory()
        if (
            not cap.can_write_owner_private
            or not isinstance(message.platform, str)
            or not _PLATFORM_ID_RE.fullmatch(message.platform)
            or (
                (identity is None or not hasattr(identity, "record_owner_recap"))
                and owner_mem is None
            )
        ):
            return False
        user_raw = " ".join(str(message.text or "").split())
        reply_raw = " ".join(str(reply_text or "").split())
        secrets = self._all_secrets()
        try:
            user_scrubbed = (
                safe_output(clean_text(user_raw), secrets, limit=300) if user_raw else ""
            )
            reply_scrubbed = (
                safe_output(clean_text(reply_raw), secrets, limit=300) if reply_raw else ""
            )
        except Rejected:
            return False
        user_part = (
            sanitize_sensor_text(user_scrubbed, self.s, max_tokens=45)[:35].strip()
            if user_scrubbed
            else ""
        )
        reply_part = (
            sanitize_sensor_text(reply_scrubbed, self.s, max_tokens=45)[:38].strip()
            if reply_scrubbed
            else ""
        )
        if user_part and reply_part:
            summary = f"{user_part} -> {reply_part}"
        else:
            summary = reply_part or user_part
        if not summary:
            return False
        ts = float(self.clock())
        wrote = False
        if identity is not None and hasattr(identity, "record_owner_recap"):
            identity.record_owner_recap(message.platform, summary, message=message)
            wrote = True
        mc = self._memory_client()
        if mc is not None and mc.owner_enabled:
            try:
                full_user = (
                    safe_output(clean_text(user_raw), secrets, limit=4000) if user_raw else ""
                )
                full_reply = (
                    safe_output(clean_text(reply_raw), secrets, limit=4000) if reply_raw else ""
                )
            except Rejected:
                full_user, full_reply = user_scrubbed, reply_scrubbed
            if message.event_id:
                ev_dedupe = f"surf:{message.platform}:{message.conversation_id}:{message.event_id}"
            else:
                mat = (
                    f"{message.platform}|{message.conversation_id}|{int(ts)}|"
                    f"{full_user[:160]}|{full_reply[:160]}"
                )
                ev_dedupe = "surf:" + hashlib.sha256(mat.encode("utf-8")).hexdigest()[:32]
            ev_user = full_user.strip() or f"[{message.platform} turn]"
            ev_reply = full_reply.strip() or "(recorded)"
            if self._schedule_owner_event_write(
                cap=cap,
                dedupe_key=ev_dedupe,
                source_client=self._source_client_for_platform(message.platform),
                conversation_id=str(message.conversation_id or ""),
                user_text=ev_user,
                assistant_text=ev_reply,
                tag=message.platform,
                now=ts,
            ):
                wrote = True
        elif owner_mem is not None and self._schedule_owner_memory_write(
            owner_mem,
            source=f"chat:{message.platform}",
            topic=f"{message.platform}_turn",
            text=summary,
            category="turn_recap",
            tags=(message.platform,),
            now=ts,
        ):
            wrote = True
        if wrote:
            self._writes += 1
        return wrote

    def record_quick_recap(
        self,
        platform: str,
        summary: str,
        *,
        message: Message | None = None,
        now: float | None = None,
        private_owner: bool = False,
    ) -> bool:
        """Scrub, sanitize, and record a short owner-private surface recap into ring and Zone 2."""
        identity = self._identity()
        owner_mem = self._owner_memory()
        if (identity is None or not hasattr(identity, "record_owner_recap")) and owner_mem is None:
            return False
        if not private_owner:
            return False
        if message is not None:
            if not self.capability_for(message).can_write_owner_private:
                return False
        elif not self._has_configured_owner():
            return False
        if not isinstance(platform, str) or not _PLATFORM_ID_RE.fullmatch(platform):
            return False
        try:
            scrubbed = safe_output(clean_text(str(summary or "")), self._all_secrets(), limit=260)
        except Rejected:
            return False
        cleaned = sanitize_sensor_text(scrubbed, self.s, max_tokens=90) if scrubbed else ""
        if not cleaned:
            return False
        ts = float(self.clock() if now is None else now)
        wrote = False
        if identity is not None and hasattr(identity, "record_owner_recap"):
            identity.record_owner_recap(
                platform,
                cleaned,
                now=ts,
                message=message,
                private_owner=True,
            )
            wrote = True
        mc = self._memory_client()
        if mc is not None and mc.owner_enabled:
            if " -> " in scrubbed:
                raw_u, raw_a = scrubbed.split(" -> ", 1)
                u_part = sanitize_sensor_text(raw_u, self.s, max_tokens=60)
                a_part = sanitize_sensor_text(raw_a, self.s, max_tokens=60)
            else:
                u_part, a_part = f"[{platform} recap]", cleaned
            ev_user = u_part.strip() or f"[{platform} recap]"
            ev_reply = a_part.strip() or cleaned.strip()
            mat = f"{platform}|{int(ts)}|{cleaned[:160]}"
            ev_dedupe = "surf-quick:" + hashlib.sha256(mat.encode("utf-8")).hexdigest()[:32]
            msg_cap = self.capability_for(message) if message is not None else None
            if self._schedule_owner_event_write(
                cap=msg_cap,
                system_trusted=(message is None),
                dedupe_key=ev_dedupe,
                source_client=self._source_client_for_platform(platform),
                conversation_id=str(getattr(message, "conversation_id", "") or platform),
                user_text=ev_user,
                assistant_text=ev_reply,
                tag=platform,
                now=ts,
            ):
                wrote = True
        elif owner_mem is not None and self._schedule_owner_memory_write(
            owner_mem,
            source=platform,
            topic=f"{platform}_recap",
            text=cleaned,
            category="recap",
            tags=(platform,),
            now=ts,
        ):
            wrote = True
        if wrote:
            self._writes += 1
        return wrote

    def _clean_tags(
        self,
        raw_tags: Sequence[str] | Any,
        *,
        fallback_source: str,
        secrets: list[str],
    ) -> list[str]:
        if isinstance(raw_tags, str | bytes) or not isinstance(raw_tags, Sequence):
            raw_tags = ()
        cleaned: list[str] = []
        for raw_tag in raw_tags:
            if not isinstance(raw_tag, str):
                continue
            try:
                scrubbed = safe_output(clean_text(raw_tag), secrets, limit=40)
            except Rejected:
                continue
            tag = sanitize_sensor_text(scrubbed, self.s, max_tokens=10)[:24].strip()
            if tag and tag not in cleaned:
                cleaned.append(tag)
                if len(cleaned) >= 6:
                    break
        if not cleaned and fallback_source:
            cleaned.append(fallback_source[:24])
        return cleaned

    async def record_experience(
        self,
        source: str,
        summary: str,
        *,
        visibility: Literal["public", "owner_private"] = "owner_private",
        event_type: str | None = None,
        payload: dict[str, Any] | None = None,
        target_module: str = "",
        dedupe_key: str | None = None,
        due_at: float | None = None,
        ttl_seconds: float = 48 * 3600.0,
        write_recap: bool = False,
        recap_platform: str | None = None,
        write_ledger: bool = False,
        chronicle_topic: str | None = None,
        chronicle_text: str | None = None,
        chronicle_tags: Sequence[str] = (),
        chronicle_source_id: str | None = None,
        chronicle_category: Literal[
            "event",
            "milestone",
            "fact",
            "preference",
            "slang",
            "habit",
            "consensus",
            "open_question",
        ] = "event",
        owner_message: Message | None = None,
        entities: Sequence[str] = (),
        links: Sequence[Any] = (),
        valid_from: float | None = None,
        valid_until: float | None = None,
        supersedes_topic: str | None = None,
        write_owner_memory: bool = True,
        now: float | None = None,
    ) -> ExperienceWriteResult:
        """Persist sanitized experience into ledger, recap ring, DualMemory, and Zone 2."""
        if visibility not in {"public", "owner_private"}:
            return ExperienceWriteResult()

        ts = float(self.clock() if now is None else now)
        secrets = self._all_secrets()
        clean_source = sanitize_sensor_text(clean_text(str(source or "")), self.s, max_tokens=24)[
            :64
        ].strip()
        if not clean_source:
            return ExperienceWriteResult()

        try:
            scrubbed_summary = safe_output(clean_text(str(summary or "")), secrets, limit=260)
        except Rejected:
            return ExperienceWriteResult()

        clean_summary = sanitize_sensor_text(scrubbed_summary, self.s, max_tokens=110)
        clean_recap = sanitize_sensor_text(scrubbed_summary, self.s, max_tokens=90)
        if not clean_summary:
            return ExperienceWriteResult()

        ledger_event_id: str | None = None
        if write_ledger and event_type:
            ledger = self._event_ledger()
            if ledger is not None and hasattr(ledger, "post"):
                try:
                    ev = await ledger.post(
                        clean_source,
                        event_type,
                        clean_summary,
                        payload=payload,
                        target_module=target_module,
                        dedupe_key=dedupe_key,
                        visibility=visibility,
                        due_at=due_at,
                        ttl_seconds=ttl_seconds,
                        now=ts,
                    )
                    ev_id = getattr(ev, "id", None)
                    if isinstance(ev_id, str) and ev_id:
                        ledger_event_id = ev_id
                    elif isinstance(ev, str) and ev:
                        ledger_event_id = ev
                except Exception as exc:
                    log.warning("event=memory_hub_ledger_post_failed exc=%s", type(exc).__name__)
                    ledger_event_id = None

        recap_written = False
        chronicle_written = False
        owner_memory_id: str | None = None

        # Hard privacy barrier: owner recaps, Owner DualMemory, and Zone 2 OwnerMemoryStore
        # never accept public events or non-owner targets. Antigravity_Memory is strictly read-only.
        owner_cap = self.capability_for(owner_message) if owner_message is not None else None
        allow_owner_private = (
            visibility == "owner_private"
            and self._has_configured_owner()
            and (owner_cap is None or owner_cap.can_write_owner_private)
        )
        if allow_owner_private:
            recap_target = (recap_platform or clean_source or "").strip()
            identity = self._identity()
            if (
                write_recap
                and clean_recap
                and identity is not None
                and hasattr(identity, "record_owner_recap")
                and _PLATFORM_ID_RE.fullmatch(recap_target)
            ):
                identity.record_owner_recap(
                    recap_target,
                    clean_recap,
                    now=ts,
                    private_owner=True,
                )
                recap_written = True

            owner_mem = self._owner_memory()
            owner_mem_active = bool(
                write_owner_memory and owner_mem is not None and hasattr(owner_mem, "record")
            )
            clean_topic = ""
            clean_chronicle_text = ""
            clean_tags = self._clean_tags(
                chronicle_tags,
                fallback_source=clean_source,
                secrets=secrets,
            )
            if isinstance(chronicle_topic, str) and chronicle_topic.strip():
                try:
                    scrubbed_topic = safe_output(clean_text(chronicle_topic), secrets, limit=80)
                except Rejected:
                    scrubbed_topic = ""
                clean_topic = (
                    sanitize_sensor_text(scrubbed_topic, self.s, max_tokens=24)[:80].strip()
                    if scrubbed_topic
                    else ""
                )
                if chronicle_text is not None:
                    try:
                        scrubbed_ct = safe_output(
                            clean_text(str(chronicle_text)), secrets, limit=480
                        )
                    except Rejected:
                        scrubbed_ct = ""
                    clean_chronicle_text = (
                        sanitize_sensor_text(scrubbed_ct, self.s, max_tokens=420)[:500].strip()
                        if scrubbed_ct
                        else ""
                    )
                else:
                    clean_chronicle_text = sanitize_sensor_text(
                        scrubbed_summary, self.s, max_tokens=420
                    )[:500].strip()

                sessions = self._sessions()
                dual_mem = getattr(sessions, "dual", None) if sessions is not None else None
                if (
                    clean_topic
                    and clean_chronicle_text
                    and dual_mem is not None
                    and hasattr(dual_mem, "record_chronicle")
                ):
                    # Only target an explicit verified Owner chat session when Zone 2 owner_mem
                    # is active, preventing background/plugin experiences from polluting TG/QQ
                    # private Zone 1 chronicles.
                    target_msg = owner_message
                    if target_msg is None and not owner_mem_active:
                        for plat in self._configured_owner_platforms():
                            candidate = owner_target(self.s, plat, ts, f"hub:{clean_source}")
                            if candidate is not None:
                                target_msg = candidate
                                break
                    if (
                        target_msg is not None
                        and self.capability_for(target_msg).can_write_owner_private
                    ):
                        effective_category = (
                            chronicle_category
                            if chronicle_category in _DUAL_CATEGORIES
                            else "event"
                        )
                        effective_source_id = (
                            chronicle_source_id
                            or f"hub:{clean_source}:{dedupe_key or event_type or 'exp'}"
                        )[:80]
                        try:
                            chronicle_written = bool(
                                await dual_mem.record_chronicle(
                                    target_msg,
                                    topic=clean_topic,
                                    text=clean_chronicle_text,
                                    category=effective_category,
                                    tags=clean_tags,
                                    source_id=effective_source_id,
                                    created_at=ts,
                                )
                            )
                        except Exception as exc:
                            log.warning(
                                "event=memory_hub_chronicle_write_failed exc=%s",
                                type(exc).__name__,
                            )
                            chronicle_written = False

            if owner_mem_active and owner_mem is not None:
                om_topic = clean_topic or (event_type or clean_source)
                om_text = clean_chronicle_text or clean_summary
                om_dedupe = f"{clean_source}:{dedupe_key}" if dedupe_key else None
                try:
                    owner_memory_id = await owner_mem.record(
                        clean_source,
                        om_topic,
                        om_text,
                        category=chronicle_category,
                        tags=clean_tags,
                        entities=entities,
                        links=links,
                        valid_from=valid_from,
                        valid_until=valid_until,
                        supersedes_topic=supersedes_topic,
                        dedupe_key=om_dedupe,
                        now=ts,
                    )
                except Exception as exc:
                    log.warning(
                        "event=memory_hub_owner_memory_write_failed exc=%s",
                        type(exc).__name__,
                    )
                    owner_memory_id = None

        if (
            ledger_event_id is not None
            or recap_written
            or chronicle_written
            or owner_memory_id is not None
        ):
            self._writes += 1

        return ExperienceWriteResult(
            recap_written=recap_written,
            ledger_event_id=ledger_event_id,
            chronicle_written=chronicle_written,
            owner_memory_id=owner_memory_id,
        )

    def _clean_short_list(
        self,
        raw_items: Sequence[str] | Any,
        *,
        secrets: list[str],
        max_items: int,
        max_chars: int,
        max_tokens: int,
    ) -> list[str]:
        if isinstance(raw_items, str | bytes) or not isinstance(raw_items, Sequence):
            return []
        cleaned: list[str] = []
        for raw in raw_items:
            if not isinstance(raw, str):
                continue
            normalized = clean_text(raw)
            if not normalized:
                continue
            try:
                scrubbed = safe_output(normalized, secrets, limit=max_chars)
            except Rejected:
                continue
            val = sanitize_sensor_text(scrubbed, self.s, max_tokens=max_tokens)[:max_chars].strip()
            if val and val not in cleaned:
                cleaned.append(val)
                if len(cleaned) >= max_items:
                    break
        return cleaned

    async def record_self_experience(
        self,
        source: str,
        topic: str,
        text: str,
        *,
        event_type: str = "experience",
        domain_scope: str = "",
        visibility_tier: Literal["self_personal", "self_social"] = "self_personal",
        raw_summary: str = "",
        category: str = "experience",
        tags: Sequence[str] = (),
        entities: Sequence[str] = (),
        participants: Sequence[str] = (),
        chat_highlights: Sequence[str] = (),
        public_summary: str | None = None,
        project_to_public: bool = True,
        tainted_by_owner: bool = False,
        lineage_id: str | None = None,
        dedupe_key: str | None = None,
        write_recap: bool = False,
        recap_platform: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Write an independent Self experience without polluting TG/QQ Zone 1 chronicles."""
        ts = float(self.clock() if now is None else now)
        secrets = self._all_secrets()
        clean_source = sanitize_sensor_text(clean_text(str(source or "")), self.s, max_tokens=24)[
            :64
        ].strip()
        if not clean_source:
            return {"recorded": False, "reason": "invalid_source", "chronicle_written": False}

        try:
            scrubbed_topic = safe_output(clean_text(str(topic or "")), secrets, limit=120)
            scrubbed_text = safe_output(clean_text(str(text or "")), secrets, limit=1800)
        except Rejected:
            return {"recorded": False, "reason": "rejected_content", "chronicle_written": False}

        clean_topic = sanitize_sensor_text(scrubbed_topic, self.s, max_tokens=36)[:120].strip()
        clean_text_val = sanitize_sensor_text(scrubbed_text, self.s, max_tokens=600)[:2000].strip()
        if not clean_topic or not clean_text_val:
            return {"recorded": False, "reason": "empty_content", "chronicle_written": False}

        clean_raw_summary = ""
        raw_sum_norm = clean_text(str(raw_summary or ""))
        if raw_sum_norm:
            try:
                scrubbed_raw = safe_output(raw_sum_norm, secrets, limit=900)
            except Rejected:
                return {
                    "recorded": False,
                    "reason": "rejected_content",
                    "chronicle_written": False,
                }
            clean_raw_summary = sanitize_sensor_text(scrubbed_raw, self.s, max_tokens=240)[
                :1000
            ].strip()

        clean_event_type = (
            sanitize_sensor_text(
                clean_text(str(event_type or "experience")), self.s, max_tokens=16
            )[:64].strip()
            or "experience"
        )
        clean_category = (
            sanitize_sensor_text(clean_text(str(category or "experience")), self.s, max_tokens=12)[
                :32
            ].strip()
            or "experience"
        )
        clean_domain = clean_text(str(domain_scope or ""))[:128].strip()
        clean_tier: Literal["self_personal", "self_social"] = (
            "self_social" if visibility_tier == "self_social" else "self_personal"
        )
        clean_tags = self._clean_tags(tags, fallback_source=clean_source, secrets=secrets)
        clean_entities = self._clean_short_list(
            entities, secrets=secrets, max_items=24, max_chars=48, max_tokens=16
        )
        clean_participants = self._clean_short_list(
            participants, secrets=secrets, max_items=32, max_chars=48, max_tokens=16
        )
        clean_chats = self._clean_short_list(
            chat_highlights, secrets=secrets, max_items=32, max_chars=240, max_tokens=80
        )

        effective_tainted = bool(tainted_by_owner)
        effective_project_to_public = bool(project_to_public) and not effective_tainted
        clean_public_summary: str | None = None
        if effective_project_to_public and public_summary is not None:
            pub_norm = clean_text(str(public_summary))
            if pub_norm:
                try:
                    scrubbed_pub = safe_output(pub_norm, secrets, limit=360)
                    cand_pub = sanitize_sensor_text(scrubbed_pub, self.s, max_tokens=120)[
                        :360
                    ].strip()
                    if cand_pub:
                        clean_public_summary = cand_pub
                    else:
                        effective_project_to_public = False
                except Rejected:
                    clean_public_summary = None
                    effective_project_to_public = False
            else:
                effective_project_to_public = False
        else:
            effective_project_to_public = False

        clean_dedupe = clean_text(str(dedupe_key))[:256].strip() if dedupe_key else None
        effective_lineage_id = clean_text(str(lineage_id))[:128].strip() if lineage_id else None
        if effective_tainted and not effective_lineage_id:
            mat = f"{clean_source}|{clean_dedupe or clean_topic}|{int(ts)}|{clean_text_val[:120]}"
            effective_lineage_id = "lin_" + hashlib.sha256(mat.encode("utf-8")).hexdigest()[:20]

        recap_written = False
        if write_recap and self._has_configured_owner():
            recap_target = (recap_platform or clean_source or "").strip()
            identity = self._identity()
            if (
                identity is not None
                and hasattr(identity, "record_owner_recap")
                and _PLATFORM_ID_RE.fullmatch(recap_target)
            ):
                recap_text = sanitize_sensor_text(
                    clean_raw_summary or clean_text_val, self.s, max_tokens=90
                )
                if recap_text:
                    identity.record_owner_recap(
                        recap_target,
                        recap_text,
                        now=ts,
                        private_owner=True,
                    )
                    recap_written = True

        self_resp: dict[str, Any] = {}
        mc = self._memory_client()
        self_client: Any = None
        owner_client: Any = None
        if mc is not None:
            self_client = mc.self_client() if mc.self_enabled else None
            owner_client = (
                mc.owner_client(system_trusted=True)
                if self_client is None and mc.owner_enabled
                else None
            )
            call_kwargs: dict[str, Any] = {
                "source": clean_source,
                "topic": clean_topic,
                "text": clean_text_val,
                "event_type": clean_event_type,
                "domain_scope": clean_domain,
                "visibility_tier": clean_tier,
                "raw_summary": clean_raw_summary,
                "category": clean_category,
                "tags": clean_tags,
                "entities": clean_entities,
                "participants": clean_participants,
                "chat_highlights": clean_chats,
                "public_summary": clean_public_summary,
                "project_to_public": effective_project_to_public,
                "tainted_by_owner": effective_tainted,
                "lineage_id": effective_lineage_id,
                "dedupe_key": clean_dedupe,
                "now": ts,
            }
            try:
                if self_client is not None:
                    self_resp = await self_client.record_experience(**call_kwargs)
                elif owner_client is not None and hasattr(owner_client, "record_self_experience"):
                    self_resp = await owner_client.record_self_experience(**call_kwargs)
            except Exception as exc:
                log.warning(
                    "event=memory_hub_self_experience_write_failed source=%s exc=%s",
                    clean_source,
                    type(exc).__name__,
                )
                self_resp = {}

        resp_lineage = self_resp.get("lineage_id")
        if isinstance(resp_lineage, str) and resp_lineage.strip():
            effective_lineage_id = resp_lineage.strip()

        owner_memory_id: str | None = None
        if effective_tainted and self._has_configured_owner():
            owner_mem = self._owner_memory()
            if owner_mem is not None and hasattr(owner_mem, "record"):
                om_tags = list(clean_tags[:7])
                if effective_lineage_id:
                    lin_tag = f"lineage:{effective_lineage_id}"
                    if len(lin_tag) > 32:
                        lin_tag = f"lin:{effective_lineage_id}"[:32]
                    if lin_tag not in om_tags:
                        om_tags.append(lin_tag)
                om_dedupe = (
                    f"{clean_source}:{clean_dedupe}"[:128]
                    if clean_dedupe
                    else (f"lineage:{effective_lineage_id}"[:128] if effective_lineage_id else None)
                )
                om_kwargs: dict[str, Any] = {
                    "category": clean_category,
                    "tags": om_tags,
                    "entities": clean_entities[:16],
                    "dedupe_key": om_dedupe,
                    "now": ts,
                }
                if effective_lineage_id and supports_kwarg(owner_mem.record, "lineage_id"):
                    om_kwargs["lineage_id"] = effective_lineage_id
                try:
                    owner_memory_id = await owner_mem.record(
                        clean_source,
                        clean_topic[:80],
                        (clean_raw_summary or clean_text_val)[:600],
                        **om_kwargs,
                    )
                except Exception as exc:
                    log.warning(
                        "event=memory_hub_tainted_owner_write_failed source=%s exc=%s",
                        clean_source,
                        type(exc).__name__,
                    )
                    owner_memory_id = None
        elif (
            self_client is None
            and owner_client is None
            and not effective_tainted
            and self._has_configured_owner()
        ):
            # Local standalone SQLite mode only (remote hakimi-memory completely unconfigured):
            # persist into local OwnerMemoryStore while NEVER touching Zone 1 DualMemory.
            owner_mem = self._owner_memory()
            if (
                owner_mem is not None
                and hasattr(owner_mem, "record")
                and getattr(owner_mem, "_remote_client", None) is None
            ):
                om_dedupe = f"{clean_source}:{clean_dedupe}"[:128] if clean_dedupe else None
                try:
                    owner_memory_id = await owner_mem.record(
                        clean_source,
                        clean_topic[:80],
                        (clean_text_val or clean_raw_summary)[:600],
                        category=clean_category,
                        tags=clean_tags[:8],
                        entities=clean_entities[:16],
                        dedupe_key=om_dedupe,
                        now=ts,
                    )
                except Exception as exc:
                    log.warning(
                        "event=memory_hub_standalone_self_fallback_failed source=%s exc=%s",
                        clean_source,
                        type(exc).__name__,
                    )
                    owner_memory_id = None

        recorded = bool(
            self_resp.get("fact_id")
            or self_resp.get("event_id")
            or owner_memory_id is not None
            or recap_written
        )
        if recorded:
            self._writes += 1

        return {
            "recorded": recorded,
            "event_id": self_resp.get("event_id"),
            "fact_id": self_resp.get("fact_id"),
            "lineage_id": effective_lineage_id,
            "effective_tier": self_resp.get("effective_tier") or clean_tier,
            "domain_scope": self_resp.get("domain_scope") or clean_domain,
            "public_projected": bool(self_resp.get("public_projected", False)),
            "public_experience_id": self_resp.get("public_experience_id"),
            "public_reject_reason": self_resp.get("public_reject_reason"),
            "owner_memory_id": owner_memory_id,
            "recap_written": recap_written,
            "chronicle_written": False,
        }

    async def recall_self_memories(
        self,
        *,
        domain_scope: str,
        query: str = "",
        limit: int = 4,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        """Domain-scoped Self recall for autonomous plugins (enforces include_all_domains=False)."""
        mc = self._memory_client()
        if mc is None:
            return []
        self_client = mc.self_client() if mc.self_enabled else None
        owner_client = (
            mc.owner_client(system_trusted=True)
            if self_client is None and mc.owner_enabled
            else None
        )
        if self_client is None and owner_client is None:
            return []

        ts = float(self.clock() if now is None else now)
        clean_domain = clean_text(str(domain_scope or ""))[:128].strip()
        clean_query = sanitize_sensor_text(clean_text(str(query or "")), self.s, max_tokens=100)[
            :500
        ]
        bounded_limit = max(1, min(int(limit), 10))
        try:
            if self_client is not None:
                raw_items = await self_client.recall(
                    clean_query,
                    caller_domain=clean_domain,
                    include_all_domains=False,
                    limit=bounded_limit,
                    now=ts,
                )
            else:
                assert owner_client is not None
                raw_items = await owner_client.recall_self(
                    clean_query,
                    caller_domain=clean_domain,
                    include_all_domains=False,
                    limit=bounded_limit,
                    now=ts,
                )
        except Exception as exc:
            log.debug(
                "event=memory_hub_self_recall_failed domain=%s exc=%s",
                clean_domain,
                type(exc).__name__,
            )
            return []

        secrets = self._all_secrets()
        cleaned_items: list[dict[str, Any]] = []
        for raw in raw_items or ():
            if not isinstance(raw, dict):
                continue
            raw_text = str(raw.get("text") or raw.get("summary") or "").strip()
            if not raw_text:
                continue
            redacted = redact_secrets(clean_text(raw_text), self.s, neutralize_role_tags=True)
            try:
                scrubbed = safe_output(redacted, secrets, limit=400)
            except Rejected:
                continue
            item: dict[str, Any] = {
                "id": str(raw.get("id") or ""),
                "source": str(raw.get("source") or ""),
                "topic": redact_secrets(
                    clean_text(str(raw.get("topic") or raw.get("title") or "")),
                    self.s,
                    neutralize_role_tags=True,
                )[:120],
                "text": scrubbed,
                "category": str(raw.get("category") or "experience"),
                "visibility_tier": str(raw.get("visibility_tier") or "self_personal"),
                "domain_scope": str(raw.get("domain_scope") or ""),
                "score": float(raw.get("score") or 0.0),
            }
            if lid := _extract_lineage_id(raw):
                item["lineage_id"] = lid
            if isinstance(raw.get("participants"), list):
                item["participants"] = [
                    redact_secrets(clean_text(str(p)), self.s, neutralize_role_tags=True)[:48]
                    for p in raw["participants"][:16]
                    if str(p).strip()
                ]
            cleaned_items.append(item)
            if len(cleaned_items) >= bounded_limit:
                break
        self._recalls += 1
        return cleaned_items

    async def _read_owner_recent_session(
        self,
        owner_msg: Message | None,
        *,
        limit: int = 8,
        require_enabled: bool = True,
        include_summary: bool = False,
        verified_binding: bool = False,
    ) -> dict[str, Any]:
        """Read recent owner session state without creating missing SQLite files."""
        if not verified_binding and not self._is_verified_private_owner(owner_msg):
            return {}
        if owner_msg is None or owner_msg.kind != "private":
            return {}
        sessions = self._sessions()
        if sessions is None:
            return {}
        path_fn = getattr(sessions, "path", None)
        if callable(path_fn) and not path_fn(owner_msg).exists():
            return {}
        try:
            if hasattr(sessions, "database") and hasattr(sessions, "vault"):
                async with sessions.database(owner_msg, preserve_history=True, readonly=True) as (
                    db,
                    key,
                ):
                    async with db.execute("SELECT enabled FROM session_meta") as cur:
                        row_en = await cur.fetchone()
                    enabled = bool(row_en and row_en[0])
                    if not enabled:
                        return {"enabled": False, "rolling_summary": "", "recent_messages": []}
                    summary_raw = ""
                    if include_summary:
                        async with db.execute("SELECT summary FROM rolling_state") as cur:
                            sum_row = await cur.fetchone()
                        if sum_row and sum_row[0]:
                            summary_raw = sessions.vault.open(key, sum_row[0])
                    async with db.execute(
                        "SELECT payload FROM recent_messages ORDER BY id DESC LIMIT ?",
                        (int(limit),),
                    ) as cur:
                        msg_rows = await cur.fetchall()
                    recent_msgs = [sessions.vault.open(key, r[0]) for r in reversed(msg_rows)]
                return {
                    "enabled": True,
                    "rolling_summary": str(summary_raw or ""),
                    "recent_messages": recent_msgs,
                }
            if hasattr(sessions, "snapshot"):
                snap = await sessions.snapshot(owner_msg)
                if not isinstance(snap, dict):
                    return {}
                enabled = bool(snap.get("enabled", not require_enabled))
                if not enabled:
                    return {"enabled": False, "rolling_summary": "", "recent_messages": []}
                return {
                    "enabled": True,
                    "rolling_summary": str(snap.get("rolling_summary") or ""),
                    "recent_messages": list(snap.get("recent_messages") or [])[-int(limit) :],
                }
        except Exception as exc:
            log.debug("event=memory_hub_session_read_failed exc=%s", type(exc).__name__)
            return {}
        return {}

    def _recall_owner_notebook(
        self,
        audience: Message,
        *,
        mode: str,
        max_chars: int | None = None,
        swallow_errors: bool = False,
    ) -> Any | None:
        notebook = self._notebook()
        if notebook is None or not hasattr(notebook, "for_message"):
            return None
        try:
            snap = notebook.for_message(audience)
        except Exception as exc:
            if not swallow_errors:
                raise
            log.debug(
                "event=memory_hub_notebook_read_failed mode=%s exc=%s",
                mode,
                type(exc).__name__,
            )
            return None
        if not snap:
            return None
        return str(snap)[:max_chars] if max_chars is not None else snap

    async def _recall_cloud_memory(
        self,
        audience: Message,
        cap: MemoryCapability,
        query: str,
        *,
        mode: str,
        recall: bool,
        query_vector: bytes | None,
        swallow_errors: bool = False,
    ) -> dict[str, Any]:
        """Read-only recall from Antigravity_Memory; strictly guarded by capability."""
        cloud_memory = self._cloud_memory()
        if (
            not cap.can_read_cloud_memory
            or cloud_memory is None
            or not hasattr(cloud_memory, "for_message")
        ):
            return {}
        cloud_kwargs: dict[str, Any] = {"recall": recall}
        if query_vector is not None and supports_kwarg(cloud_memory.for_message, "query_vector"):
            cloud_kwargs["query_vector"] = query_vector
        try:
            cloud_mem = await asyncio.to_thread(
                cloud_memory.for_message, audience, query, **cloud_kwargs
            )
        except Exception as exc:
            if not swallow_errors:
                raise
            log.debug(
                "event=memory_hub_cloud_read_failed mode=%s exc=%s",
                mode,
                type(exc).__name__,
            )
            return {}
        if not isinstance(cloud_mem, dict) or not cloud_mem:
            return {}
        return {key: val for key in _CHAT_CLOUD_KEYS if (val := cloud_mem.get(key))}

    async def _recall_unified_owner_context(
        self,
        audience: Message,
        cap: MemoryCapability,
        query: str,
        *,
        mode: str,
        recall: bool,
        max_notebook_chars: int,
        recent_limit: int,
        ts: float,
    ) -> dict[str, Any]:
        """Recall unified Zone 2 notebook, cross-client timeline & resonance via hakimi-memory."""
        if not cap.can_read_owner_private:
            return {}
        mc = self._memory_client()
        if mc is None or not mc.owner_enabled:
            return {}
        try:
            owner_client = mc.owner_client(cap)
        except PermissionError:
            return {}
        if owner_client is None:
            return {}
        client_tag = (
            mode
            if mode in {"voice", "screen", "planner"}
            else self._source_client_for_platform(audience.platform)
        )
        try:
            ctx = await owner_client.session_context(
                client=client_tag,
                max_chars=max(4000, max_notebook_chars * 3),
                max_notebook_chars=max_notebook_chars,
                recent_limit=recent_limit,
                include_resonance=(mode == "chat"),
                include_world_highlights=False,
                query=query if (recall or str(query or "").strip()) else None,
            )
        except MemoryServiceError as exc:
            log.debug(
                "event=memory_hub_unified_context_failed mode=%s code=%s status=%s",
                mode,
                exc.code,
                exc.status_code,
            )
            return {}

        out: dict[str, Any] = {}
        core: dict[str, Any] = {}
        notebook_md = str(ctx.get("notebook") or "").strip()
        if notebook_md:
            trimmed_nb = trim_complete_text(notebook_md, max_notebook_chars)
            core["pinned_vows_and_memos"] = trimmed_nb
            if mode in {"voice", "screen"}:
                out["owner_notebook_snapshot"] = trimmed_nb

        recent_raw = ctx.get("recent")
        if isinstance(recent_raw, list) and recent_raw:
            cross_turns: list[dict[str, str]] = []
            for item in recent_raw:
                if not isinstance(item, dict):
                    continue
                src_client = str(item.get("source_client") or "")
                # In chat mode, avoid duplicating turns already in the local hot window for the
                # same chat platform; keep Antigravity/OpenClaw/Voice/other platforms visible.
                if mode == "chat" and src_client == client_tag:
                    continue
                dlg = item.get("dialogue") if isinstance(item.get("dialogue"), dict) else {}
                u_txt = trim_complete_text(str(dlg.get("user") or ""), 130)
                a_txt = trim_complete_text(str(dlg.get("assistant") or ""), 150)
                if not u_txt and not a_txt:
                    continue
                cross_turns.append(
                    {
                        "at": str(item.get("timestamp") or "")[:16],
                        "badge": str(item.get("source_badge") or ""),
                        "tag": str(item.get("tag") or src_client)[:24],
                        "boiser": u_txt,
                        "hakimi": a_txt,
                    }
                )
            if cross_turns:
                core["recent_computer_chats"] = cross_turns[-6:]
        if core:
            out["owner_core_memory"] = core

        resonance_raw = ctx.get("resonance")
        if mode == "chat" and isinstance(resonance_raw, list) and resonance_raw:
            out["owner_resonance_hints"] = [
                {
                    "source": str(item.get("source") or ""),
                    "title": str(item.get("title") or ""),
                    "summary": trim_complete_text(str(item.get("summary") or ""), 200),
                }
                for item in resonance_raw[:3]
                if isinstance(item, dict) and (item.get("title") or item.get("summary"))
            ]

        recalled_facts = ctx.get("recalled_facts")
        if recall and isinstance(recalled_facts, list) and recalled_facts:
            formatted_facts: list[dict[str, Any]] = []
            for item in recalled_facts[:4]:
                if not isinstance(item, dict) or not item.get("text"):
                    continue
                entry: dict[str, Any] = {
                    "source": str(item.get("source") or item.get("layer") or "hakimi-memory"),
                    "date": str(item.get("date") or ""),
                    "title": str(item.get("topic") or item.get("title") or ""),
                    "excerpt": trim_complete_text(str(item.get("text") or ""), 400),
                }
                if lid := _extract_lineage_id(item):
                    entry["lineage_id"] = lid
                formatted_facts.append(entry)
            if formatted_facts:
                out["owner_recalled_memories"] = formatted_facts
        return out

    _dedupe_recall_entries = staticmethod(_dedupe_recall_entries)
    _prune_duplicate_dual_chronicles = staticmethod(_prune_duplicate_dual_chronicles)

    def _format_recall_date(self, item: dict[str, Any]) -> str:
        raw_date = item.get("date")
        if isinstance(raw_date, str) and raw_date.strip():
            return raw_date.strip()[:32]
        raw_ts = item.get("created_at") or item.get("updated_at")
        if isinstance(raw_ts, int | float) and not isinstance(raw_ts, bool) and raw_ts > 0:
            try:
                zone = ZoneInfo(str(getattr(self.s, "bot_timezone", "Asia/Shanghai")))
            except ZoneInfoNotFoundError:
                zone = UTC
            return datetime.fromtimestamp(float(raw_ts), tz=zone).date().isoformat()
        return ""

    async def _recall_owner_self_memories(
        self,
        cap: MemoryCapability | None,
        query: str,
        *,
        mode: str,
        query_vector: bytes | None,
        limit: int,
        ts: float,
        system_trusted: bool = False,
    ) -> list[dict[str, Any]]:
        """Recall all-domain Self memories for verified Owner private contexts only."""
        if cap is not None:
            if not cap.can_read_owner_private:
                return []
        elif not system_trusted:
            return []
        mc = self._memory_client()
        if mc is None:
            return []

        raw_items: list[dict[str, Any]] = []
        try:
            owner_client = (
                mc.owner_client(cap, system_trusted=system_trusted) if mc.owner_enabled else None
            )
            if owner_client is not None and hasattr(owner_client, "recall_self"):
                raw_items = await owner_client.recall_self(
                    query,
                    include_all_domains=True,
                    limit=limit,
                    query_vector=query_vector,
                    now=ts,
                )
            elif mc.self_enabled and (self_client := mc.self_client()) is not None:
                raw_items = await self_client.recall(
                    query,
                    include_all_domains=True,
                    limit=limit,
                    query_vector=query_vector,
                    now=ts,
                )
        except Exception as exc:
            log.debug(
                "event=memory_hub_owner_self_recall_failed mode=%s exc=%s",
                mode,
                type(exc).__name__,
            )
            return []

        secrets = self._all_secrets()
        cleaned: list[dict[str, Any]] = []
        for raw in raw_items or ():
            if not isinstance(raw, dict):
                continue
            raw_text = str(raw.get("text") or raw.get("excerpt") or "").strip()
            if not raw_text:
                continue
            redacted = redact_secrets(clean_text(raw_text), self.s, neutralize_role_tags=True)
            try:
                scrubbed = safe_output(redacted, secrets, limit=400)
            except Rejected:
                continue
            title = redact_secrets(
                clean_text(str(raw.get("topic") or raw.get("title") or raw.get("source") or "")),
                self.s,
                neutralize_role_tags=True,
            )[:80]
            lid = _extract_lineage_id(raw)
            if mode == "chat":
                entry: dict[str, Any] = {
                    "source": "self",
                    "date": self._format_recall_date(raw),
                    "title": title,
                    "excerpt": trim_complete_text(scrubbed, 400),
                }
            else:
                entry = {
                    "id": str(raw.get("id") or ""),
                    "source": "self",
                    "origin_source": str(raw.get("source") or ""),
                    "category": str(raw.get("category") or "experience"),
                    "topic": title,
                    "text": trim_complete_text(scrubbed, 400),
                    "score": float(raw.get("score") or 0.0),
                }
            if lid:
                entry["lineage_id"] = lid
            cleaned.append(entry)
            if len(cleaned) >= limit:
                break
        return cleaned

    async def public_experience_summaries(
        self, *, now: float, limit: int = 16, since: float | None = None
    ) -> list[str]:
        """Bounded, query-free Zone 0 projection. No embeddings or private fallback."""
        mc = self._memory_client()
        world = mc.world_client() if mc is not None and mc.world_enabled else None
        if world is None:
            return []
        limit = max(1, min(limit, 32))
        items = await world.recall_public_experiences("", limit=limit, now=now)
        return [
            item["summary"][:320]
            for item in items[:limit]
            if isinstance(item, dict)
            and item.get("visibility", "public") == "public"
            and not item.get("tainted_by_owner")
            and not item.get("private_first")
            and isinstance(item.get("summary"), str)
            and (
                since is None
                or (
                    type(item.get("created_at")) in (int, float)
                    and since <= item["created_at"] <= now
                )
            )
        ]

    async def _recall_public_self_experiences(
        self,
        query: str,
        *,
        query_vector: bytes | None,
        limit: int,
        ts: float,
    ) -> list[str]:
        """Recall sanitized Zone 0 public Self experiences for Group/Friend chat only."""
        if not str(query or "").strip():
            return []
        mc = self._memory_client()
        world_client = mc.world_client() if (mc is not None and mc.world_enabled) else None
        if world_client is None or not hasattr(world_client, "recall_public_experiences"):
            return []
        try:
            raw_items = await world_client.recall_public_experiences(
                query,
                query_vector=query_vector,
                limit=limit,
                now=ts,
            )
        except Exception as exc:
            log.debug(
                "event=memory_hub_public_self_recall_failed exc=%s",
                type(exc).__name__,
            )
            return []

        secrets = self._all_secrets()
        summaries: list[str] = []
        for raw in raw_items or ():
            if isinstance(raw, dict):
                raw_text = str(raw.get("summary") or raw.get("text") or "").strip()
            elif isinstance(raw, str):
                raw_text = raw.strip()
            else:
                continue
            if not raw_text:
                continue
            try:
                scrubbed = safe_output(clean_text(raw_text), secrets, limit=320)
            except Rejected:
                continue
            cleaned = sanitize_sensor_text(scrubbed, self.s, max_tokens=110)[:320].strip()
            if not cleaned:
                continue
            if any(_is_text_duplicate(cleaned, existing) for existing in summaries):
                continue
            summaries.append(cleaned)
            if len(summaries) >= limit:
                break
        return summaries

    async def _recall_ledger_events(
        self,
        *,
        mode: str,
        limit: int,
        ts: float,
    ) -> list[dict[str, Any]]:
        ledger = self._event_ledger()
        if ledger is None or not hasattr(ledger, "read"):
            return []
        try:
            items = await ledger.read(include_owner_private=True, limit=limit, now=ts)
        except Exception as exc:
            log.debug(
                "event=memory_hub_ledger_read_failed mode=%s exc=%s",
                mode,
                type(exc).__name__,
            )
            return []
        if not items:
            return []
        return [{"key": it.dedupe_key, "summary": it.summary} for it in items[:limit]]

    async def _recall_owner_memories(
        self,
        query: str,
        *,
        mode: str,
        query_vector: bytes | None,
        limit: int,
        ts: float,
        require_query_or_recall: bool = False,
        recall: bool = False,
    ) -> list[dict[str, Any]]:
        owner_mem = self._owner_memory()
        if owner_mem is None or not hasattr(owner_mem, "recall"):
            return []
        if require_query_or_recall and not (
            recall or bool(str(query or "").strip()) or query_vector is not None
        ):
            return []
        if self._bg_tasks:
            await self.drain_background_writes(max_wait=1.0)
        try:
            hits = await owner_mem.recall(
                query,
                query_vector=query_vector,
                limit=limit,
                now=ts,
            )
        except Exception as exc:
            log.debug(
                "event=memory_hub_owner_memory_recall_failed mode=%s exc=%s",
                mode,
                type(exc).__name__,
            )
            return []
        return list(hits) if hits else []

    def _format_owner_memory_chat_entries(
        self,
        raw_items: Sequence[Any],
    ) -> list[dict[str, Any]]:
        """Sanitize and format local OwnerMemoryStore hits for ``owner_recalled_memories``."""
        secrets = self._all_secrets()
        cleaned: list[dict[str, Any]] = []
        for raw in raw_items or ():
            if not isinstance(raw, dict):
                continue
            raw_text = str(raw.get("text") or raw.get("excerpt") or "").strip()
            if not raw_text:
                continue
            redacted_text = redact_secrets(clean_text(raw_text), self.s, neutralize_role_tags=True)
            try:
                scrubbed_text = safe_output(redacted_text, secrets, limit=400)
            except Rejected:
                continue

            raw_source = str(raw.get("source") or "owner_memory").strip() or "owner_memory"
            redacted_source = redact_secrets(
                clean_text(raw_source), self.s, neutralize_role_tags=True
            )
            try:
                scrubbed_source = (
                    safe_output(redacted_source, secrets, limit=64) if redacted_source else ""
                )
            except Rejected:
                scrubbed_source = "owner_memory"
            source = scrubbed_source or "owner_memory"

            raw_title = str(raw.get("topic") or raw.get("title") or source).strip()
            redacted_title = redact_secrets(
                clean_text(raw_title), self.s, neutralize_role_tags=True
            )
            try:
                title = safe_output(redacted_title, secrets, limit=80) if redacted_title else ""
            except Rejected:
                continue

            entry: dict[str, Any] = {
                "source": source,
                "date": self._format_recall_date(raw),
                "title": title,
                "excerpt": trim_complete_text(scrubbed_text, 400),
            }
            if lid := _extract_lineage_id(raw):
                entry["lineage_id"] = clean_text(lid)[:128]
            cleaned.append(entry)
        return cleaned

    @staticmethod
    def _format_voice_turns(recent_messages: Sequence[Any], *, limit: int = 6) -> list[str]:
        turns: list[str] = []
        for item in recent_messages:
            if not isinstance(item, dict):
                continue
            txt = str(item.get("text") or "").strip()
            if not txt or txt.startswith(("[协议事件", "/")):
                continue
            prefix = "BOISER: " if item.get("role") == "user" else "我: "
            turns.append(prefix + clean_text(txt)[:140])
        return turns[-limit:] if turns else []

    async def _collect_planner_session_context(
        self,
        targets: list[tuple[str, Message, bool]],
        *,
        ts: float,
    ) -> tuple[bool, list[tuple[float, int, int, str]], list[str]]:
        turn_records: list[tuple[float, int, int, str]] = []
        summaries: list[str] = []
        any_enabled = False
        for plat_idx, (_plat, target_msg, verified_binding) in enumerate(targets):
            snap = await self._read_owner_recent_session(
                target_msg,
                limit=8,
                require_enabled=True,
                include_summary=True,
                verified_binding=verified_binding,
            )
            if not snap or not snap.get("enabled"):
                continue
            any_enabled = True
            for msg_idx, item in enumerate(snap.get("recent_messages", [])[-8:]):
                if not isinstance(item, dict):
                    continue
                created = item.get("created_at")
                created_ts = (
                    float(created)
                    if isinstance(created, int | float)
                    and not isinstance(created, bool)
                    and created > 0
                    else 0.0
                )
                if created_ts > 0 and created_ts < ts - _PLANNER_HISTORY_MAX_AGE_SECONDS:
                    continue
                raw_text = str(item.get("text") or "").strip()
                if not raw_text or raw_text.startswith(("[协议事件", "/")):
                    continue
                prefix = "BOISER: " if item.get("role") == "user" else "我: "
                cleaned = sanitize_sensor_text(raw_text, self.s, max_tokens=45)
                if cleaned:
                    turn_records.append((created_ts, plat_idx, msg_idx, prefix + cleaned))
            summary_clean = sanitize_sensor_text(
                str(snap.get("rolling_summary") or ""),
                self.s,
                max_tokens=80,
            )
            if summary_clean and summary_clean not in summaries:
                summaries.append(summary_clean)
        return any_enabled, turn_records, summaries

    async def _recall_chat_context(
        self,
        audience: Message | None,
        cap: MemoryCapability,
        query: str,
        *,
        recall: bool,
        related_user_ids: Sequence[str],
        allow_dual_profile: bool,
        query_vector: bytes | None,
        now: float | None,
        ts: float,
    ) -> dict[str, Any] | None:
        if audience is None:
            return None
        out: dict[str, Any] = {}
        sessions = self._sessions()
        dual_mem = getattr(sessions, "dual", None) if sessions is not None else None
        if dual_mem is not None and hasattr(dual_mem, "prefetch"):
            prefetch_kwargs: dict[str, Any] = {
                "recall": recall,
                "related_user_ids": related_user_ids,
            }
            if supports_kwarg(dual_mem.prefetch, "allow_dual_profile"):
                prefetch_kwargs["allow_dual_profile"] = allow_dual_profile
            if query_vector is not None and supports_kwarg(dual_mem.prefetch, "query_vector"):
                prefetch_kwargs["query_vector"] = query_vector
            dual_data = await dual_mem.prefetch(audience, query, **prefetch_kwargs)
            if not allow_dual_profile and isinstance(dual_data, dict):
                dual_data = {
                    k: v
                    for k, v in dual_data.items()
                    if k not in {"speaker_profile", "member_profiles", "mentioned_profiles"}
                }
            out["dual_memory_data"] = dual_data

        if not cap.can_read_owner_private:
            if recall and str(query or "").strip():
                pub_self = await self._recall_public_self_experiences(
                    query,
                    query_vector=query_vector,
                    limit=3,
                    ts=ts,
                )
                if pub_self:
                    dual_box = (
                        dict(out["dual_memory_data"])
                        if isinstance(out.get("dual_memory_data"), dict)
                        else {}
                    )
                    dual_box["public_self_recall"] = pub_self
                    out["dual_memory_data"] = dual_box
            return out

        mc = self._memory_client()
        unified_owner = bool(mc is not None and mc.owner_enabled)

        if not unified_owner:
            if snap := self._recall_owner_notebook(audience, mode="chat"):
                out["owner_notebook_snapshot"] = snap

        public_memory = self._public_memory()
        if public_memory is not None and hasattr(public_memory, "recent_for"):
            public_history = list(await public_memory.recent_for(audience) or ())
            while (
                public_history
                and len(untrusted_input({"background": public_history}).encode())
                > self.s.max_context_bytes // 2
            ):
                public_history.pop()
            if public_history:
                out["近期群聊巡逻记忆（只读背景）"] = public_history

        if unified_owner:
            out.update(
                await self._recall_unified_owner_context(
                    audience,
                    cap,
                    query,
                    mode="chat",
                    recall=recall,
                    max_notebook_chars=1800,
                    recent_limit=12,
                    ts=ts,
                )
            )
        else:
            out.update(
                await self._recall_cloud_memory(
                    audience,
                    cap,
                    query,
                    mode="chat",
                    recall=recall,
                    query_vector=query_vector,
                )
            )

        om_chat_hits: list[dict[str, Any]] = []
        if not unified_owner:
            if om_hits := await self._recall_owner_memories(
                query,
                mode="chat",
                query_vector=query_vector,
                limit=4,
                ts=ts,
                require_query_or_recall=True,
                recall=recall,
            ):
                out["owner_memories"] = om_hits
                om_chat_hits = self._format_owner_memory_chat_entries(om_hits)

        self_chat_hits: list[dict[str, Any]] = []
        if recall:
            self_chat_hits = await self._recall_owner_self_memories(
                cap,
                query,
                mode="chat",
                query_vector=query_vector,
                limit=4,
                ts=ts,
            )

        existing_recalled = out.get("owner_recalled_memories")
        if om_chat_hits or self_chat_hits or (recall and existing_recalled):
            combined_recalled = [
                *(existing_recalled if isinstance(existing_recalled, list) else []),
                *om_chat_hits,
                *self_chat_hits,
            ]
            deduped_recalled = _dedupe_recall_entries(combined_recalled, max_items=6)
            if deduped_recalled:
                out["owner_recalled_memories"] = deduped_recalled

        if isinstance(out.get("dual_memory_data"), dict) and out.get("owner_recalled_memories"):
            out["dual_memory_data"] = _prune_duplicate_dual_chronicles(
                out["dual_memory_data"], out["owner_recalled_memories"]
            )

        identity = self._identity()
        if identity is not None and hasattr(identity, "owner_other_surface_recent"):
            other_recent = identity.owner_other_surface_recent(
                audience.platform,
                now=now,
                message=audience,
            )
            if other_recent:
                out["owner_other_surface_recent"] = other_recent
        return out

    async def _recall_voice_context(
        self,
        audience: Message | None,
        cap: MemoryCapability,
        query: str,
        *,
        query_vector: bytes | None,
        ts: float,
    ) -> dict[str, Any] | None:
        if not cap.can_read_owner_private or audience is None:
            return None
        out: dict[str, Any] = {}
        mc = self._memory_client()
        if mc is not None and mc.owner_enabled:
            out.update(
                await self._recall_unified_owner_context(
                    audience,
                    cap,
                    query,
                    mode="voice",
                    recall=False,
                    max_notebook_chars=800,
                    recent_limit=8,
                    ts=ts,
                )
            )
        else:
            if snap := self._recall_owner_notebook(
                audience, mode="voice", max_chars=800, swallow_errors=True
            ):
                out["owner_notebook_snapshot"] = snap

            out.update(
                await self._recall_cloud_memory(
                    audience,
                    cap,
                    query,
                    mode="voice",
                    recall=False,
                    query_vector=query_vector,
                    swallow_errors=True,
                )
            )

        sess = await self._read_owner_recent_session(
            audience,
            limit=6,
            require_enabled=False,
            include_summary=False,
        )
        if turns := self._format_voice_turns(sess.get("recent_messages", []), limit=6):
            out["recent_qq_turns"] = turns

        sessions = self._sessions()
        dual_mem = getattr(sessions, "dual", None) if sessions is not None else None
        if dual_mem is not None and hasattr(dual_mem, "prefetch"):
            path_fn = getattr(sessions, "path", None)
            if (
                getattr(dual_mem, "is_remote", False)
                or not callable(path_fn)
                or path_fn(audience).exists()
            ):
                try:
                    dual = await dual_mem.prefetch(
                        audience,
                        query or "语音伴随",
                        recall=True,
                    )
                    if isinstance(dual, dict) and (
                        dual.get("speaker_profile") or dual.get("chronicle_recall")
                    ):
                        out["owner_dual_memory"] = dual
                except Exception as exc:
                    log.debug(
                        "event=memory_hub_dual_prefetch_failed mode=voice exc=%s",
                        type(exc).__name__,
                    )

        if ledger_items := await self._recall_ledger_events(mode="voice", limit=6, ts=ts):
            out["pending_ledger_events"] = ledger_items

        om_hits = await self._recall_owner_memories(
            query or "语音伴随",
            mode="voice",
            query_vector=query_vector,
            limit=3,
            ts=ts,
        )
        self_hits = await self._recall_owner_self_memories(
            cap,
            query or "语音伴随",
            mode="voice",
            query_vector=query_vector,
            limit=3,
            ts=ts,
        )
        merged_voice = _dedupe_recall_entries([*om_hits, *self_hits], max_items=5)
        if merged_voice:
            out["owner_memories"] = merged_voice
            if isinstance(out.get("owner_dual_memory"), dict):
                out["owner_dual_memory"] = _prune_duplicate_dual_chronicles(
                    out["owner_dual_memory"], merged_voice
                )
        return out

    async def _recall_screen_context(
        self,
        audience: Message | None,
        cap: MemoryCapability,
        query: str,
        *,
        query_vector: bytes | None,
        ts: float,
    ) -> dict[str, Any] | None:
        if not cap.can_read_owner_private or audience is None:
            return None
        out: dict[str, Any] = {}
        mc = self._memory_client()
        if mc is not None and mc.owner_enabled:
            out.update(
                await self._recall_unified_owner_context(
                    audience,
                    cap,
                    query,
                    mode="screen",
                    recall=False,
                    max_notebook_chars=600,
                    recent_limit=4,
                    ts=ts,
                )
            )
        elif snap := self._recall_owner_notebook(
            audience, mode="screen", max_chars=600, swallow_errors=True
        ):
            out["owner_notebook_snapshot"] = snap
        if ledger_items := await self._recall_ledger_events(mode="screen", limit=4, ts=ts):
            out["pending_ledger_events"] = ledger_items
        om_hits = await self._recall_owner_memories(
            query,
            mode="screen",
            query_vector=query_vector,
            limit=2,
            ts=ts,
        )
        self_hits = await self._recall_owner_self_memories(
            cap,
            query,
            mode="screen",
            query_vector=query_vector,
            limit=2,
            ts=ts,
        )
        merged_screen = _dedupe_recall_entries([*om_hits, *self_hits], max_items=4)
        if merged_screen:
            out["owner_memories"] = merged_screen
        return out

    async def _recall_planner_context(
        self,
        audience: Message | None,
        cap: MemoryCapability,
        query: str,
        *,
        query_vector: bytes | None,
        ts: float,
    ) -> dict[str, Any] | None:
        if audience is not None:
            if not cap.can_read_owner_private:
                return None
            targets = [(audience.platform, audience, False)]
        else:
            targets = self._resolve_owner_targets(ts, "planner-owner-ctx")
            if not targets:
                return None

        any_enabled, turn_records, summaries = await self._collect_planner_session_context(
            targets, ts=ts
        )
        if not any_enabled:
            return None
        out: dict[str, Any] = {}
        if turn_records:
            turn_records.sort(key=lambda rec: (rec[0], rec[1], rec[2]))
            out["recent_turns"] = [rec[3] for rec in turn_records[-5:]]
        if summaries:
            combined_summary = " | ".join(summaries)
            out["rolling_summary"] = sanitize_sensor_text(
                combined_summary,
                self.s,
                max_tokens=120 if len(summaries) > 1 else 80,
            )
        om_hits = await self._recall_owner_memories(
            query,
            mode="planner",
            query_vector=query_vector,
            limit=3,
            ts=ts,
        )
        self_hits = await self._recall_owner_self_memories(
            cap if audience is not None else None,
            query,
            mode="planner",
            query_vector=query_vector,
            limit=3,
            ts=ts,
            system_trusted=(audience is None),
        )
        merged_planner = _dedupe_recall_entries([*om_hits, *self_hits], max_items=5)
        if merged_planner:
            out["owner_memories"] = merged_planner
        return out

    async def recall_context(
        self,
        audience: Message | None,
        query: str = "",
        *,
        mode: Literal["chat", "voice", "screen", "planner"] = "chat",
        recall: bool = False,
        sandbox: bool = False,
        related_user_ids: Sequence[str] = (),
        allow_dual_profile: bool = True,
        query_vector: bytes | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Recall audience-authorized context slices for chat, voice, screen, or planner."""
        if sandbox:
            return {}
        ts = float(self.clock() if now is None else now)
        cap = self.capability_for(audience, sandbox=sandbox)

        if mode == "chat":
            result = await self._recall_chat_context(
                audience,
                cap,
                query,
                recall=recall,
                related_user_ids=related_user_ids,
                allow_dual_profile=allow_dual_profile,
                query_vector=query_vector,
                now=now,
                ts=ts,
            )
        elif mode == "voice":
            result = await self._recall_voice_context(
                audience, cap, query, query_vector=query_vector, ts=ts
            )
        elif mode == "screen":
            result = await self._recall_screen_context(
                audience, cap, query, query_vector=query_vector, ts=ts
            )
        elif mode == "planner":
            result = await self._recall_planner_context(
                audience, cap, query, query_vector=query_vector, ts=ts
            )
        else:
            return {}

        if result is None:
            return {}
        self._recalls += 1
        return result
