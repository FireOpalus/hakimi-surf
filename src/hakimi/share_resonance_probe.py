"""Sanitization, embedding, target discovery, and one-way probing mixin for ShareResonanceEngine."""

from __future__ import annotations

import asyncio
import inspect
from typing import Any

from .models import Message
from .modules.base import sanitize_sensor_text
from .security import redact_secrets
from .share_resonance_schema import _clamp01, _facade_attr, log
from .social import (
    RecipientResolver,
    is_verified_owner_scope,
    owner_binding,
    owner_target,
    owner_target_scope,
)
from .social_speak import resolve_social_message
from .vector_codec import supports_kwarg


class _ShareResonanceProbeMixin:
    """Experience/memory sanitization, embedding, audience discovery, and one-way probing."""

    # ------------------------------------------------------------------
    # Sanitization & embedding
    # ------------------------------------------------------------------

    def _sanitize_experience(
        self,
        *,
        source: str,
        event_type: str,
        title: str,
        summary: str,
        ref: str,
    ) -> dict[str, str]:
        redact_fn = _facade_attr("redact_secrets", redact_secrets)
        sanitize_fn = _facade_attr("sanitize_sensor_text", sanitize_sensor_text)

        def _clean(raw: Any, max_tokens: int) -> str:
            scrubbed = redact_fn(raw, self.s, neutralize_role_tags=True)
            return sanitize_fn(scrubbed, self.s, max_tokens=max_tokens)

        return {
            "source": _clean(source, 16) or "public",
            "event_type": _clean(event_type, 24) or "experience",
            "title": _clean(title, 48),
            "summary": _clean(summary, 140),
            "ref": _clean(ref, 32),
        }

    def _clean_topic_text(self, raw_topic: str) -> str:
        text = str(raw_topic or "").strip()
        if not text:
            return ""
        redact_fn = _facade_attr("redact_secrets", redact_secrets)
        sanitize_fn = _facade_attr("sanitize_sensor_text", sanitize_sensor_text)
        scrubbed = redact_fn(text, self.s, neutralize_role_tags=True)
        return sanitize_fn(scrubbed, self.s, max_tokens=48).strip()

    def _resolve_topic_key(self, raw_topic_key: str, *, fallback: str = "") -> str:
        clean_topic = self._clean_topic_text(raw_topic_key)
        basis = clean_topic or str(fallback or "").strip()
        if not basis:
            return ""
        return self.store.vault.digest("share-resonance-topic", basis)

    def _clean_source_event_id(self, raw_event_id: str) -> str:
        text = str(raw_event_id or "").strip()
        if not text:
            return ""
        redact_fn = _facade_attr("redact_secrets", redact_secrets)
        sanitize_fn = _facade_attr("sanitize_sensor_text", sanitize_sensor_text)
        scrubbed = redact_fn(text, self.s, neutralize_role_tags=True)
        return sanitize_fn(scrubbed, self.s, max_tokens=32).strip()

    def _resolve_ttl_seconds(self, norm_novelty: float, ttl_seconds: float | None) -> float:
        if ttl_seconds is not None:
            try:
                parsed = float(ttl_seconds)
            except (TypeError, ValueError):
                parsed = 0.0
            if parsed == parsed and parsed > 0.0:
                return max(60.0, parsed)
        cfg = self.config
        return cfg.share_ttl_seconds if norm_novelty >= 0.70 else cfg.routine_share_ttl_seconds

    def _sanitize_memory_hit(self, raw: Any) -> dict[str, Any] | None:
        if not isinstance(raw, dict):
            return None
        clamp01_fn = _facade_attr("_clamp01", _clamp01)
        score = clamp01_fn(raw.get("score"), 0.0)
        if score <= 0.0:
            return None
        redact_fn = _facade_attr("redact_secrets", redact_secrets)
        sanitize_fn = _facade_attr("sanitize_sensor_text", sanitize_sensor_text)
        topic = sanitize_fn(
            redact_fn(raw.get("topic") or "", self.s, neutralize_role_tags=True),
            self.s,
            max_tokens=28,
        )
        text = sanitize_fn(
            redact_fn(raw.get("text") or "", self.s, neutralize_role_tags=True),
            self.s,
            max_tokens=90,
        )
        if not (topic or text):
            return None
        source = sanitize_fn(
            redact_fn(raw.get("source") or "", self.s, neutralize_role_tags=True),
            self.s,
            max_tokens=20,
        )
        raw_entities = raw.get("entities") or []
        entities: list[str] = []
        if isinstance(raw_entities, (list, tuple)):
            for item in raw_entities[:6]:
                ent = sanitize_fn(
                    redact_fn(item or "", self.s, neutralize_role_tags=True),
                    self.s,
                    max_tokens=16,
                )
                if ent and ent not in entities:
                    entities.append(ent)
        return {
            "id": sanitize_fn(str(raw.get("id") or ""), self.s, max_tokens=24),
            "source": source,
            "topic": topic,
            "text": text,
            "score": round(score, 4),
            "entities": entities,
        }

    async def _embed_query(self, query_text: str) -> bytes | None:
        embedder = self._get_embedder()
        if embedder is None or not query_text:
            return None
        fn = getattr(embedder, "embed_one", None)
        if not callable(fn):
            return None
        supports_kwarg_fn = _facade_attr("supports_kwarg", supports_kwarg)
        logger = _facade_attr("log", log)
        subject = self.store.vault.digest("share-resonance-embed", self.s.namespace)
        kwargs: dict[str, Any] = {}
        for k, v in (
            ("task_type", "RETRIEVAL_QUERY"),
            ("budget_lane", "proactive"),
            ("subject", subject),
            ("purpose", "share_resonance"),
        ):
            if supports_kwarg_fn(fn, k):
                kwargs[k] = v
        try:
            res = fn(query_text, **kwargs)
            if inspect.isawaitable(res):
                res = await res
            return bytes(res) if isinstance(res, (bytes, bytearray, memoryview)) and res else None
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("event=share_resonance_embed_fallback", exc_info=True)
            return None

    # ------------------------------------------------------------------
    # Target discovery (strictly separated Owner vs Public Groups)
    # ------------------------------------------------------------------

    def _resolve_owner_target(self, now: float) -> tuple[str, Message] | None:
        owner_binding_fn = _facade_attr("owner_binding", owner_binding)
        owner_scope_fn = _facade_attr("owner_target_scope", owner_target_scope)
        is_owner_fn = _facade_attr("is_verified_owner_scope", is_verified_owner_scope)
        resolve_msg_fn = _facade_attr("resolve_social_message", resolve_social_message)
        owner_target_fn = _facade_attr("owner_target", owner_target)
        modules = getattr(self.service, "modules", None)
        preferred = getattr(self.s, "owner_delivery_platform", "") or ""
        order: list[str] = []
        for plat in (preferred, "onebot", *(getattr(self.s, "social_owner_bindings", {}) or {})):
            if not plat or plat == "qq" or plat in order:
                continue
            order.append(plat)
        for plat in order:
            if modules is not None:
                mod = modules.chat_platforms.get(plat)
                if mod is None or mod.inactive_reason is not None:
                    continue
                if owner_binding_fn(self.s, plat) is None:
                    continue
            scope = owner_scope_fn(self.s, plat, include_inactive=(modules is None))
            if not scope or not is_owner_fn(scope, self.s, include_inactive=(modules is None)):
                continue
            msg = (
                resolve_msg_fn(
                    self.service, scope, event_id=f"res:probe:{int(now)}", created_at=now
                )
                if modules is not None
                else owner_target_fn(self.s, plat, now, f"res:probe:{int(now)}")
            )
            if msg is not None and msg.kind == "private":
                return scope, msg
        return None

    def _resolve_group_targets(self, now: float) -> list[tuple[str, Message]]:
        is_owner_fn = _facade_attr("is_verified_owner_scope", is_verified_owner_scope)
        resolve_msg_fn = _facade_attr("resolve_social_message", resolve_social_message)
        message_cls = _facade_attr("Message", Message)
        modules = getattr(self.service, "modules", None)
        policies = getattr(self.s, "group_policies", {}) or {}
        scopes: list[str] = []
        if modules is not None:
            for mod in modules.active():
                for scope in mod.proactive_groups():
                    if scope and scope not in scopes:
                        scopes.append(scope)
        elif getattr(self.s, "onebot_enabled", False) and getattr(self.s, "onebot_self_id", ""):
            for gid in sorted(getattr(self.s, "onebot_allowed_groups", ()) or ()):
                scope = f"onebot:{gid}"
                if policies.get(scope, "at_only") != "muted":
                    scopes.append(scope)

        targets: list[tuple[str, Message]] = []
        for scope in scopes:
            if len(targets) >= self.config.max_probe_groups:
                break
            if is_owner_fn(scope, self.s, include_inactive=True):
                continue
            if policies.get(scope, "at_only") == "muted":
                continue
            if modules is not None:
                msg = resolve_msg_fn(
                    self.service, scope, event_id=f"res:probe:{int(now)}", created_at=now
                )
            else:
                plat, sep, gid = scope.partition(":")
                if not sep or not gid:
                    continue
                bot_id = self.s.onebot_self_id if plat == "onebot" else ""
                if not bot_id:
                    continue
                msg = message_cls(
                    platform=plat,
                    bot_id=bot_id,
                    event_id=f"res:probe:{int(now)}",
                    user_id="0",
                    conversation_id=gid,
                    kind="group",
                    text="",
                    addressed=True,
                    created_at=now,
                )
            if msg is not None and msg.kind == "group":
                targets.append((scope, msg))
        return targets

    def _fallback_message_for_scope(
        self, scope: str, *, is_owner: bool, now: float
    ) -> Message | None:
        resolver_cls = _facade_attr("RecipientResolver", RecipientResolver)
        message_cls = _facade_attr("Message", Message)
        if is_owner:
            hit = resolver_cls(self.s, None).resolve_owner(scope, include_inactive=True)
            if hit is None:
                return None
            plat, binding, _ = hit
            return message_cls(
                platform=plat,
                bot_id=binding.bot_id,
                user_id=binding.user_id,
                conversation_id=binding.user_id,
                kind="private",
                text="",
                addressed=True,
                event_id=f"res:due:{int(now)}",
                created_at=now,
            )
        plat, sep, gid = scope.partition(":")
        if not sep or not gid or plat != "onebot" or not self.s.onebot_self_id:
            return None
        return message_cls(
            platform="onebot",
            bot_id=self.s.onebot_self_id,
            event_id=f"res:due:{int(now)}",
            user_id="0",
            conversation_id=gid,
            kind="group",
            text="",
            addressed=True,
            created_at=now,
        )

    # ------------------------------------------------------------------
    # Strictly one-way probing helpers
    # ------------------------------------------------------------------

    async def _call_probe(
        self,
        obj: Any,
        *args: Any,
        limit: int,
        now: float,
        message: Message | None = None,
    ) -> list[dict[str, Any]]:
        if obj is None:
            return []
        fn = getattr(obj, "probe_resonance", None)
        if not callable(fn):
            return []
        supports_kwarg_fn = _facade_attr("supports_kwarg", supports_kwarg)
        logger = _facade_attr("log", log)
        kwargs: dict[str, Any] = {}
        if supports_kwarg_fn(fn, "limit"):
            kwargs["limit"] = limit
        if supports_kwarg_fn(fn, "now"):
            kwargs["now"] = now
        if message is not None and supports_kwarg_fn(fn, "message"):
            kwargs["message"] = message
        try:
            if inspect.iscoroutinefunction(fn):
                res = await fn(*args, **kwargs)
            else:
                res = await asyncio.to_thread(fn, *args, **kwargs)
                if inspect.isawaitable(res):
                    res = await res
            return list(res) if isinstance(res, (list, tuple)) else []
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("event=share_resonance_probe_failed", exc_info=True)
            return []

    def _merge_hits(self, raw_hits: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
        cleaned: list[dict[str, Any]] = []
        seen: set[str] = set()
        for raw in raw_hits:
            item = self._sanitize_memory_hit(raw)
            if item is None:
                continue
            dedupe = item["id"] or f"{item['topic']}|{item['text'][:64]}"
            if dedupe in seen:
                continue
            seen.add(dedupe)
            cleaned.append(item)
        cleaned.sort(key=lambda item: float(item["score"]), reverse=True)
        return cleaned[: max(1, limit)]

    async def _probe_owner_target(
        self,
        owner_scope: str,
        owner_msg: Message,
        query_text: str,
        query_vector: bytes | None,
        now: float,
    ) -> list[dict[str, Any]]:
        """Probe ONLY verified Owner stores (owner_memory, owner DM dual_memory, cloud_memory)."""
        is_owner_fn = _facade_attr("is_verified_owner_scope", is_verified_owner_scope)
        if owner_msg.kind != "private" or not is_owner_fn(
            owner_scope, self.s, include_inactive=(getattr(self.service, "modules", None) is None)
        ):
            return []
        limit = self.config.max_memories_per_target
        owner_mem = self._get_owner_memory()
        dual_mem = self._get_dual_memory()
        use_legacy_cloud = not getattr(owner_mem, "is_remote", False)
        cloud_mem = self._get_owner_cloud_memory() if use_legacy_cloud else None

        probes = [
            self._call_probe(owner_mem, query_text, query_vector, limit=limit, now=now),
            self._call_probe(dual_mem, owner_msg, query_text, query_vector, limit=limit, now=now),
        ]
        if cloud_mem is not None:
            probes.append(
                self._call_probe(
                    cloud_mem, query_text, query_vector, limit=limit, now=now, message=owner_msg
                )
            )
        results = await asyncio.gather(*probes)
        combined: list[dict[str, Any]] = []
        for batch in results:
            combined.extend(batch)
        return self._merge_hits(combined, limit)

    async def _probe_group_target(
        self,
        group_scope: str,
        group_msg: Message,
        query_text: str,
        query_vector: bytes | None,
        now: float,
    ) -> list[dict[str, Any]]:
        """Probe STRICTLY ONLY this group's own dual_memory — NEVER Owner or other groups."""
        is_owner_fn = _facade_attr("is_verified_owner_scope", is_verified_owner_scope)
        if group_msg.kind != "group" or is_owner_fn(group_scope, self.s, include_inactive=True):
            return []
        dual_mem = self._get_dual_memory()
        if dual_mem is None:
            return []
        raw_hits = await self._call_probe(
            dual_mem,
            group_msg,
            query_text,
            query_vector,
            limit=self.config.max_memories_per_target,
            now=now,
        )
        return self._merge_hits(raw_hits, self.config.max_memories_per_target)
