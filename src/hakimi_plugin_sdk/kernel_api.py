"""Typed kernel RPC and outbound world/chat frame helpers for ``HakimiPluginClient``."""

from __future__ import annotations

import time
import uuid
from collections.abc import Sequence
from typing import Any, Literal

from .models import _UNSET, _as_result_dict


class _KernelApiMixin:
    """Outbound kernel RPC & one-way event methods mixed into ``HakimiPluginClient``."""

    async def _send_live_frame(self, frame: dict[str, Any]) -> None:
        raise NotImplementedError

    async def _kernel_request(
        self,
        frame: dict[str, Any],
        *,
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> Any:
        raise NotImplementedError

    def set_status_cache(
        self,
        status: dict[str, Any],
        *,
        configuration_issue: str | None = None,
        unavailable_actions: dict[str, str | None] | None = None,
    ) -> None:
        raise NotImplementedError

    async def state_get(self, key: str) -> Any:
        """Read plugin-scoped KV state from the kernel."""
        res = await self._kernel_request({"type": "state.get", "key": key})
        if isinstance(res, dict):
            if res.get("found") is False:
                return None
            return res.get("value")
        return res

    async def state_set(self, key: str, value: Any) -> None:
        """Persist plugin-scoped KV state in the kernel."""
        await self._kernel_request({"type": "state.set", "key": key, "value": value})

    async def state_delete(self, key: str) -> None:
        """Delete a plugin-scoped KV key in the kernel."""
        await self._kernel_request({"type": "state.delete", "key": key})

    async def ledger_consume(
        self,
        ref: str,
        *,
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> bool:
        """Consume a plugin-owned pending `event_ledger` row by event ID or dedupe key."""
        clean_ref = str(ref or "").strip()
        if not clean_ref:
            return False
        res = await self._kernel_request(
            {"type": "ledger.consume", "ref": clean_ref},
            timeout=timeout,
        )
        if isinstance(res, dict):
            return bool(res.get("consumed", False))
        return bool(res)

    async def recall_self_memory(
        self,
        query: str = "",
        *,
        limit: int = 4,
        timeout: float | None = 5.0,  # noqa: ASYNC109
    ) -> list[dict[str, Any]]:
        """Recall domain-pinned Self memories for this plugin (``sensors`` scope)."""
        clean_query = str(query or "").strip()[:240]
        if isinstance(limit, bool):
            bounded_limit = 4
        else:
            try:
                bounded_limit = max(1, min(6, int(limit)))
            except (TypeError, ValueError):
                bounded_limit = 4
        res = await self._kernel_request(
            {
                "type": "self.recall",
                "query": clean_query,
                "limit": bounded_limit,
            },
            timeout=timeout,
        )
        if isinstance(res, dict):
            items = res.get("items", [])
            if isinstance(items, list):
                return [dict(item) for item in items if isinstance(item, dict)]
        elif isinstance(res, list):
            return [dict(item) for item in res if isinstance(item, dict)]
        return []

    async def node_call(
        self,
        action: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> dict[str, Any]:
        """Invoke a CN node bridge action through the kernel (``node_bridge`` scope)."""
        res = await self._kernel_request(
            {"type": "node.call", "action": action, "params": dict(params or {})},
            timeout=timeout,
        )
        return _as_result_dict(res)

    async def ai_budget_check(
        self,
        lane: str = "patrol",
        *,
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> dict[str, Any]:
        """Check whether the requested paid AI budget lane is currently available."""
        res = await self._kernel_request(
            {"type": "ai.budget_check", "budget_lane": lane},
            timeout=timeout,
        )
        return _as_result_dict(res)

    async def ai_screen(
        self,
        payload: dict[str, Any],
        *,
        budget_lane: str = "patrol",
        purpose: str = "source",
        images: list[dict[str, Any]] | None = None,
        decision_template: str | None = None,
        timeout: float = 45.0,  # noqa: ASYNC109
    ) -> dict[str, Any]:
        """Run the kernel AI safety gate on external content (``thinking_scenes`` scope).

        When ``decision_template`` is provided, the kernel validates it against its static
        plugin-scoped whitelist and merges the template's questions into the same
        ``decisions.create`` call, returning structured ``"decisions"`` only if safety passes.
        """
        frame: dict[str, Any] = {
            "type": "ai.screen",
            "payload": dict(payload),
            "budget_lane": budget_lane,
            "purpose": purpose,
        }
        if decision_template is not None:
            if not isinstance(decision_template, str) or not decision_template.strip():
                raise ValueError("decision_template must be a non-empty string")
            frame["decision_template"] = decision_template.strip()
        if images:
            frame["images"] = [dict(item) if isinstance(item, dict) else item for item in images]
        res = await self._kernel_request(frame, timeout=timeout)
        return _as_result_dict(res)

    async def ai_generate(
        self,
        scenario: str,
        payload: dict[str, Any] | None = None,
        *,
        prompt: str | None = None,
        task_instruction: str | None = None,
        response_schema: dict[str, Any] | None = None,
        budget_lane: str = "proactive",
        images: list[dict[str, Any]] | None = None,
        timeout: float = 95.0,  # noqa: ASYNC109
    ) -> str:
        """Request model generation via a declared thinking scene (``thinking_scenes`` scope)."""
        frame: dict[str, Any] = {
            "type": "ai.generate",
            "scenario": scenario,
            "payload": dict(payload or {}),
            "budget_lane": budget_lane,
        }
        if prompt is not None:
            frame["prompt"] = prompt
        if isinstance(task_instruction, str) and task_instruction.strip():
            frame["task_instruction"] = task_instruction
        if response_schema is not None:
            frame["response_schema"] = dict(response_schema)
        if images:
            frame["images"] = [dict(item) if isinstance(item, dict) else item for item in images]
        res = await self._kernel_request(frame, timeout=timeout)
        if isinstance(res, dict):
            return str(res.get("text") or "")
        return str(res or "")

    async def ai_video_analyze(
        self,
        bvid: str,
        material: dict[str, Any],
        *,
        budget_lane: str = "patrol",
        force_video: bool = False,
        timeout: float = 720.0,  # noqa: ASYNC109
    ) -> dict[str, Any]:
        """Run kernel video analysis for a Bilibili video (``thinking_scenes`` scope)."""
        res = await self._kernel_request(
            {
                "type": "ai.video_analyze",
                "bvid": bvid,
                "material": dict(material),
                **({"force_video": True} if force_video else {}),
                "budget_lane": budget_lane,
            },
            timeout=timeout,
        )
        return _as_result_dict(res)

    async def bili_patrol_exchange(
        self, candidates: list[dict[str, Any]] | None = None
    ) -> dict[str, Any]:
        """Poll delegated decisions or offer one public batch to the kernel."""
        frame: dict[str, Any] = {"type": "bili.patrol_exchange"}
        if candidates is not None:
            frame["candidates"] = candidates
        return _as_result_dict(await self._kernel_request(frame, timeout=None))

    async def bili_memory_preferences(
        self,
        *,
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> dict[str, Any]:
        """Fetch sanitized Bilibili memory preferences and optional private topic handle."""
        res = await self._kernel_request(
            {"type": "bili.memory_preferences"},
            timeout=timeout,
        )
        return _as_result_dict(res)

    async def bili_commit_private_topic(
        self,
        handle: str,
        bvid: str,
        *,
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> dict[str, Any]:
        """Commit a served private Bilibili video topic handle in the kernel."""
        res = await self._kernel_request(
            {"type": "bili.private_topic_commit", "handle": handle, "bvid": bvid},
            timeout=timeout,
        )
        return _as_result_dict(res)

    async def bili_draft_create(
        self,
        payload: dict[str, Any],
        *,
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> dict[str, Any]:
        """Request kernel creation of a ``pending_approval`` Bilibili dynamic draft."""
        frame = {k: v for k, v in dict(payload).items() if k not in {"type", "id"}}
        frame["type"] = "bili.draft_create"
        res = await self._kernel_request(frame, timeout=timeout)
        return _as_result_dict(res)

    async def bili_owner_dm_video(
        self,
        payload: dict[str, Any],
        *,
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> dict[str, Any]:
        """Forward a verified Owner Bilibili DM video share to the kernel for watching."""
        frame = {k: v for k, v in dict(payload).items() if k not in {"type", "id"}}
        frame["type"] = "bili.owner_dm_video"
        res = await self._kernel_request(frame, timeout=timeout)
        return _as_result_dict(res)

    async def notify_owner(self, text: str, *, code: str = "notify") -> None:
        """Send an owner notification alert through the kernel (``owner_notify`` scope)."""
        await self._send_live_frame({"type": "owner.notify", "text": text, "code": code})

    async def push_status(
        self,
        status: dict[str, Any],
        *,
        configuration_issue: str | None = None,
        unavailable_actions: dict[str, str | None] | None = None,
        current_activity: str | None = _UNSET,
    ) -> None:
        """Push updated admin/runtime status and optional configuration metadata."""
        self.set_status_cache(
            status,
            configuration_issue=configuration_issue,
            unavailable_actions=unavailable_actions,
        )
        frame: dict[str, Any] = {
            "type": "plugin.status",
            "status": dict(status),
            "configuration_issue": configuration_issue,
        }
        if unavailable_actions is not None:
            frame["unavailable_actions"] = dict(unavailable_actions)
        if current_activity is not _UNSET:
            frame["current_activity"] = current_activity
        await self._send_live_frame(frame)

    async def emit_world_event(
        self,
        event_type: str,
        payload: dict[str, Any],
        *,
        importance: str = "normal",
        business_key: str | None = None,
        summary: str | None = None,
        report_text: str | None = None,
        mood_longnick: str | None = None,
        visibility: str | None = None,
        ttl_seconds: float | None = None,
        owner_recap: bool = False,
        chronicle_topic: str | None = None,
        chronicle_text: str | None = None,
        chronicle_dedupe_key: str | None = None,
        chronicle_tags: Sequence[str] | None = None,
        write_ledger: bool = False,
        participants: Sequence[str] | None = None,
        chat_highlights: Sequence[str] | None = None,
        public_summary: str | None = None,
        tainted_by_owner: bool = False,
        lineage_id: str | None = None,
        self_category: str | None = None,
    ) -> None:
        """Emit a one-way ``world.event`` frame (``sensors`` scope)."""
        frame: dict[str, Any] = {
            "type": "world.event",
            "event_type": event_type,
            "payload": dict(payload),
            "importance": importance,
        }
        if business_key is not None:
            frame["business_key"] = business_key
        if summary is not None:
            frame["summary"] = summary
        if report_text is not None:
            frame["report_text"] = report_text
        if mood_longnick is not None:
            frame["mood_longnick"] = mood_longnick
        if visibility is not None:
            frame["visibility"] = visibility
        if ttl_seconds is not None:
            frame["ttl_seconds"] = float(ttl_seconds)
        if owner_recap:
            frame["owner_recap"] = True
        if chronicle_topic is not None:
            frame["chronicle_topic"] = chronicle_topic
        if chronicle_text is not None:
            frame["chronicle_text"] = chronicle_text
        if chronicle_dedupe_key is not None:
            frame["chronicle_dedupe_key"] = chronicle_dedupe_key
        if chronicle_tags is not None:
            frame["chronicle_tags"] = list(chronicle_tags)
        if write_ledger:
            frame["write_ledger"] = True
        if participants is not None:
            frame["participants"] = list(participants)
        if chat_highlights is not None:
            frame["chat_highlights"] = list(chat_highlights)
        if public_summary is not None:
            frame["public_summary"] = public_summary
        if tainted_by_owner:
            frame["tainted_by_owner"] = True
        if lineage_id is not None:
            frame["lineage_id"] = lineage_id
        if self_category is not None:
            frame["self_category"] = self_category
        await self._send_live_frame(frame)

    async def report_activity(
        self,
        active_task: str = "",
        *,
        disconnected: bool = False,
        updated_at: float | None = None,
        kind: str | None = None,
        active: bool | None = None,
    ) -> None:
        """Report current world activity snapshot (``sensors`` scope)."""
        frame: dict[str, Any] = {
            "type": "world.activity",
            "active_task": active_task,
            "disconnected": bool(disconnected),
            "updated_at": time.time() if updated_at is None else float(updated_at),
        }
        if kind is not None:
            frame["kind"] = kind
        if active is not None:
            frame["active"] = bool(active)
        await self._send_live_frame(frame)

    async def emit_chat_inbound(
        self,
        *,
        platform: str,
        user_id: str,
        text: str = "",
        kind: Literal["private", "group"] = "private",
        conversation_id: str = "",
        bot_id: str = "",
        event_id: str = "",
        addressed: bool | None = None,
        created_at: float | None = None,
        sender_nickname: str = "",
        group_name: str = "",
        command_text: str | None = None,
        forwarded: bool = False,
        contains_forward: bool = False,
        context_status: Sequence[Literal["reply_unavailable", "forward_unavailable", "truncated"]]
        | None = None,
        reply_ids: Sequence[str] | None = None,
        attention_reason: str = "",
        images: Sequence[dict[str, Any]] | None = None,
        files: Sequence[dict[str, Any]] | None = None,
        audios: Sequence[dict[str, Any]] | None = None,
        wait_for_ack: bool = False,
    ) -> str | None:
        """Emit chat input. Optionally wait up to rpc_timeout for its admission status."""
        frame: dict[str, Any] = {
            "type": "chat.inbound",
            "platform": platform,
            "kind": kind,
            "user_id": user_id,
            "conversation_id": conversation_id or user_id,
            "text": text,
            "created_at": time.time() if created_at is None else float(created_at),
        }
        if bot_id:
            frame["bot_id"] = bot_id
        if event_id:
            frame["event_id"] = event_id
        if addressed is not None:
            frame["addressed"] = bool(addressed)
        if sender_nickname:
            frame["sender_nickname"] = sender_nickname
        if group_name:
            frame["group_name"] = group_name
        if command_text is not None:
            frame["command_text"] = command_text
        if forwarded:
            frame["forwarded"] = True
        if contains_forward:
            frame["contains_forward"] = True
        if context_status:
            frame["context_status"] = list(context_status)
        if reply_ids:
            frame["reply_ids"] = list(reply_ids)
        if attention_reason:
            frame["attention_reason"] = attention_reason
        if images:
            frame["images"] = [dict(item) for item in images]
        if files:
            frame["files"] = [dict(item) for item in files]
        if audios:
            frame["audios"] = [dict(item) for item in audios]
        if wait_for_ack:
            return await self._kernel_request(frame)
        frame["id"] = uuid.uuid4().hex
        await self._send_live_frame(frame)
        return None

    async def enqueue_reaction(
        self,
        action_name: str,
        note: str,
        *,
        ttl: int = 7200,
        arguments: dict[str, Any] | None = None,
        legacy_module: str = "",
        legacy_verb: str = "",
        source_event_id: str = "",
    ) -> None:
        """Enqueue a reaction intent in the kernel (``actions`` + ``sensors`` scopes)."""
        await self._send_live_frame(
            {
                "type": "world.reaction",
                "action_name": action_name,
                "note": note,
                "ttl": int(ttl),
                "arguments": dict(arguments or {}),
                "legacy_module": legacy_module,
                "legacy_verb": legacy_verb,
                "source_event_id": source_event_id,
            }
        )
