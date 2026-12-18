"""Three-stage provider cascade, continuation chain, and wire-payload helpers."""

from __future__ import annotations

import asyncio
import base64
import json
import time
from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Any, Literal

from google.genai import types

from .bot_server import assemble_chat_input, untrusted_input
from .context_budget import estimate_tokens
from .gemini_lease import CallSpec
from .gemini_stream import StreamConsumer
from .gemini_wire import (
    VERTEX_PRIORITY_PAYGO_HEADERS,
    VERTEX_PRIORITY_PRICE_MULTIPLIER,
    VERTEX_STANDARD_PAYGO_HEADERS,
    GenerationTimeout,
    _extract_usage_fields,
)
from .generation_policy import GenerationPlan, Scenario
from .provider_diagnostics import MAX_ATTEMPTS, SAFETY_UPSTREAM_CODES
from .security import Rejected
from .streaming import StreamProgress, cancellable, upstream_http_status
from .thinking_policy import PrimaryModel, wire_model_id

_NON_CHAIN_400_CODES = SAFETY_UPSTREAM_CODES | {"INVALID_IMAGE"}


@dataclass
class _RouteTarget:
    use_vertex: bool
    vertex_client: Any
    model: str
    system_digest: str
    provider_name: str
    try_interactions: bool
    allow_404_gc_fallback: bool
    vertex_headers: dict[str, str] | None
    price_multiplier: Decimal


@dataclass
class _WirePayload:
    prev_id: str | None
    turns: int
    wire_data: str
    reserve_data: str
    wire_state: dict[str, Any]
    model_input: Any
    cached_prefix: int
    chain_input_floor: int = 0
    chain_media_tokens: int = 0
    prior_chain_media_tokens: int = 0


def _safe_nonneg_int(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value


def _extract_chain_tokens(result: Any) -> int:
    fields = _extract_usage_fields(result)
    if fields is None:
        return 0
    incoming, outgoing, thoughts, _, total = fields
    if any(isinstance(x, bool) or not isinstance(x, int) or x < 0 for x in (incoming, outgoing)):
        return 0
    return max(incoming + outgoing + _safe_nonneg_int(thoughts), _safe_nonneg_int(total))


def _turn_media_tokens(gateway: Any, prepared: Any) -> int:
    return (
        len(prepared.images) * gateway.s.image_token_reserve
        + prepared.audio_token_reserve
        + (prepared.video.tokens if prepared.video else 0)
    )


@dataclass
class _FailureInfo:
    detail: dict[str, Any] | None
    code: str | None
    unavailable_before_stream: bool
    rate_limited: bool


@dataclass
class _Stage1Failure:
    primary_exc: Rejected | GenerationTimeout
    primary_detail: dict[str, Any] | None
    incident: dict[str, Any]
    rate_limited: bool
    primary_429_eligible: bool
    is_half_open_probe: bool
    circuit_epoch: int


@dataclass
class _Stage2Result:
    completed: bool
    result: Any = None
    fallback_parent_detail: dict[str, Any] | None = None


def _resolve_active_chain(
    gateway: Any,
    prepared: Any,
    active_plan: GenerationPlan,
    rows: list[dict],
    *,
    active_system_digest: str,
    allow_chain: bool,
    developer_fallback: bool,
    force_no_chain: bool,
    try_interactions: bool,
) -> tuple[str | None, dict[str, Any] | None, list[dict], float | None, int]:
    if not (
        prepared.stateful_chat
        and allow_chain
        and not developer_fallback
        and not force_no_chain
        and try_interactions
    ):
        return None, None, rows, None, 1

    chain = (prepared.req.payload.get("interaction_chains") or {}).get(active_plan.model_lane)
    max_chain_turns = gateway._max_chain_turns()
    is_valid = (
        isinstance(chain, dict)
        and chain.get("expires", 0) > time.time()
        and chain.get("epoch") == prepared.epoch
        and chain.get("trim_version") == prepared.trim_version
        and chain.get("system_digest") == active_system_digest
        and chain.get("interaction_id")
        and int(chain.get("turns", 1)) < max_chain_turns
    )
    if not is_valid:
        return None, None, rows, None, 1

    prev_id = str(chain["interaction_id"])
    covered_seq = int(chain.get("covered_seq", 0))
    wire_rows = [r for r in rows if int(r.get("seq", 0)) > covered_seq]
    older = [r for r in rows if int(r.get("seq", 0)) <= covered_seq]
    prev_created_at: float | None = None
    if older:
        ts = older[-1].get("created_at")
        if isinstance(ts, (int, float)) and not isinstance(ts, bool) and ts > 0:
            prev_created_at = float(ts)
    return prev_id, chain, wire_rows, prev_created_at, int(chain.get("turns", 1)) + 1


def _build_audio_blocks(prepared: Any) -> list[dict[str, Any]]:
    audio_blocks: list[dict[str, Any]] = []
    if prepared.normalized_audio_labels is not None:
        for label, audio in zip(
            prepared.normalized_audio_labels, prepared.audio_items, strict=True
        ):
            audio_blocks.append({"type": "text", "text": label})
            audio_blocks.append(audio.block())
        return audio_blocks
    audio_blocks.extend(a.block() for a in prepared.audio_items)
    return audio_blocks


def resolve_chain_wire_payload(
    gateway: Any,
    prepared: Any,
    active_plan: GenerationPlan,
    rows: list[dict],
    *,
    active_system_digest: str,
    allow_chain: bool,
    developer_fallback: bool,
    force_no_chain: bool,
    try_interactions: bool,
) -> _WirePayload:
    """Resolve optional continuation chain state and assemble wire/reservation inputs."""
    req = prepared.req
    payload = req.payload
    prev_id, chain, wire_rows, prev_created_at, turns = _resolve_active_chain(
        gateway,
        prepared,
        active_plan,
        rows,
        active_system_digest=active_system_digest,
        allow_chain=allow_chain,
        developer_fallback=developer_fallback,
        force_no_chain=force_no_chain,
        try_interactions=try_interactions,
    )

    wire_state: dict[str, Any] = {}
    if prepared.chat:
        active_meme_labels = (
            list(prepared.memes.labels)
            if (prepared.allow_memes and prepared.memes is not None)
            else None
        )
        wire_data = assemble_chat_input(
            payload,
            req.message,
            gateway.s,
            sandbox_mode=getattr(req.route, "sandbox_mode", False),
            recall=req.route is None or getattr(req.route, "need_memory_recall", False),
            history=wire_rows,
            prev_created_at=prev_created_at,
            meme_labels=active_meme_labels,
            continuation=bool(prev_id),
            prev_digests=chain.get("context_digests") if prev_id and chain else None,
            seen_nearby=chain.get("seen_nearby") if prev_id and chain else None,
            out_state=wire_state,
        )
        reserve_data = (
            wire_data
            if not prev_id
            else assemble_chat_input(
                payload,
                req.message,
                gateway.s,
                sandbox_mode=getattr(req.route, "sandbox_mode", False),
                recall=req.route is None or getattr(req.route, "need_memory_recall", False),
                history=rows,
                meme_labels=active_meme_labels,
            )
        )
    else:
        wire_data = untrusted_input(payload)
        limit = (
            gateway.s.history_max_bytes
            if (
                prepared.scenario == Scenario.MEMORY_COMPRESSION
                and gateway.s.prefix_history_enabled
            )
            else gateway.s.max_context_bytes
        )
        if len(wire_data.encode()) > limit:
            raise Rejected("context_too_large")
        reserve_data = wire_data

    audio_blocks = _build_audio_blocks(prepared)
    model_input: Any = (
        [{"type": "text", "text": wire_data}, prepared.video.block()]
        if prepared.video
        else [
            {"type": "text", "text": wire_data},
            *(i.block() for i in prepared.images),
            *audio_blocks,
        ]
        if prepared.chat or prepared.images or prepared.audio_items
        else wire_data
    )
    cached_prefix = (
        max(0, estimate_tokens(reserve_data) - estimate_tokens(wire_data)) if prev_id else 0
    )
    turn_media_tokens = _turn_media_tokens(gateway, prepared)
    chain_input_floor = 0
    prior_chain_media_tokens = 0
    chain_media_tokens = turn_media_tokens
    if prev_id and isinstance(chain, dict):
        prev_chain_tokens = _safe_nonneg_int(chain.get("chain_tokens"))
        prev_chain_media = _safe_nonneg_int(chain.get("chain_media_tokens"))
        chain_media_tokens = prev_chain_media + turn_media_tokens
        if prev_chain_tokens > 0:
            schema_bytes = (
                len(json.dumps(prepared.active_response_schema, ensure_ascii=False).encode("utf-8"))
                if prepared.active_response_schema is not None
                else 0
            )
            chain_input_floor = (
                prev_chain_tokens + len(wire_data.encode("utf-8")) + schema_bytes + 4096
            )
        else:
            prior_chain_media_tokens = prev_chain_media
    return _WirePayload(
        prev_id=prev_id,
        turns=turns,
        wire_data=wire_data,
        reserve_data=reserve_data,
        wire_state=wire_state,
        model_input=model_input,
        cached_prefix=cached_prefix,
        chain_input_floor=chain_input_floor,
        chain_media_tokens=chain_media_tokens,
        prior_chain_media_tokens=prior_chain_media_tokens,
    )


def build_chain_commit(
    prepared: Any, executor: ProviderCascadeExecutor, result: Any
) -> dict[str, Any]:
    """Build the interaction-chain commit metadata for `generation_trace`."""
    covered_seq = max((int(r.get("seq", 0)) for r in executor.used_rows), default=0)
    commit: dict[str, Any] = {
        "lane": executor.used_lane,
        "interaction_id": result.id,
        "epoch": prepared.epoch,
        "trim_version": prepared.trim_version,
        "system_digest": executor.used_system_digest,
        "covered_seq": covered_seq,
        "turns": executor.used_turns,
        "context_digests": executor.used_wire_state.get("context_digests"),
        "seen_nearby": executor.used_wire_state.get("seen_nearby"),
    }
    chain_tokens = _extract_chain_tokens(result)
    if chain_tokens > 0:
        commit["chain_tokens"] = chain_tokens
    used_chain_media = _safe_nonneg_int(getattr(executor, "used_chain_media_tokens", 0))
    if used_chain_media > 0:
        commit["chain_media_tokens"] = used_chain_media
    return commit


@dataclass
class ProviderCascadeExecutor:
    """Executes single and 3-stage cascaded calls (Vertex Standard -> Priority -> Developer)."""

    gateway: Any
    prepared: Any
    allow_chain: bool = True
    used_lane: str = ""
    used_rows: list[dict] = field(default_factory=list)
    used_turns: int = 1
    used_chain_media_tokens: int = 0
    used_wire_state: dict[str, Any] = field(default_factory=dict)
    used_system_digest: str = ""
    used_provider: str = "gemini_paid"
    vertex_interactions_404: bool = False
    attempts: list[dict] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.used_lane = self.prepared.initial_plan.model_lane
        self.used_rows = self.prepared.req.payload.get("recent_messages", [])
        self.used_system_digest = self.gateway.store.vault.digest(
            "static-prefix", self.prepared.system
        )

    def _resolve_route_target(
        self,
        *,
        developer_fallback: bool,
        skip_vertex: bool,
        vertex_tier: Literal["standard", "priority"],
        model_override: PrimaryModel | None = None,
    ) -> tuple[_RouteTarget, PrimaryModel]:
        prepared = self.prepared
        use_vertex = (
            not developer_fallback
            and not skip_vertex
            and not prepared.use_flex_archive
            and prepared.video is None
            and self.gateway._should_use_vertex()
        )
        vertex_client = self.gateway.vertex_chat_client if use_vertex else None
        if vertex_tier == "priority":
            if not use_vertex or vertex_client is None:
                raise Rejected("vertex_unavailable")
        elif use_vertex and vertex_client is None:
            if self.gateway._vertex_fallback_available():
                use_vertex = False
            else:
                raise Rejected("vertex_unavailable")

        effective_model: PrimaryModel = model_override or prepared.selected_model
        if (
            not use_vertex
            and model_override is None
            and effective_model == "helium"
            and hasattr(self.gateway, "_developer_helium_404_cached")
            and self.gateway._developer_helium_404_cached()
        ):
            effective_model = "hydrogen"

        model = wire_model_id(effective_model)
        if use_vertex:
            vertex_loc = (
                self.gateway.routing.config.vertex_location or "global"
            ).strip() or "global"
            system_digest = self.gateway.store.vault.digest(
                "static-prefix", prepared.system, f"vertex:{vertex_loc}:{model}"
            )
            proto = self.gateway.routing.config.vertex_protocol
            return (
                _RouteTarget(
                    use_vertex=True,
                    vertex_client=vertex_client,
                    model=model,
                    system_digest=system_digest,
                    provider_name="vertex_paid",
                    try_interactions=proto != "generate_content"
                    and not (proto == "auto" and self.vertex_interactions_404),
                    allow_404_gc_fallback=proto == "auto",
                    vertex_headers=(
                        dict(VERTEX_PRIORITY_PAYGO_HEADERS)
                        if vertex_tier == "priority"
                        else dict(VERTEX_STANDARD_PAYGO_HEADERS)
                    ),
                    price_multiplier=(
                        VERTEX_PRIORITY_PRICE_MULTIPLIER
                        if vertex_tier == "priority"
                        else Decimal(1)
                    ),
                ),
                effective_model,
            )
        return (
            _RouteTarget(
                use_vertex=False,
                vertex_client=None,
                model=model,
                system_digest=self.gateway.store.vault.digest("static-prefix", prepared.system),
                provider_name="gemini_paid",
                try_interactions=True,
                allow_404_gc_fallback=False,
                vertex_headers=None,
                price_multiplier=Decimal(1),
            ),
            effective_model,
        )

    def _build_vertex_gc_contents(self, reserve_data: str) -> Any:
        prepared = self.prepared
        if not (prepared.images or prepared.audio_items):
            return reserve_data
        parts = [types.Part.from_text(text=reserve_data)]
        for img in prepared.images:
            parts.append(
                types.Part.from_bytes(data=base64.b64decode(img.data), mime_type=img.mime_type)
            )
        if prepared.normalized_audio_labels is not None:
            for label, audio in zip(
                prepared.normalized_audio_labels, prepared.audio_items, strict=True
            ):
                parts.append(types.Part.from_text(text=label))
                parts.append(
                    types.Part.from_bytes(data=audio.raw_bytes(), mime_type=audio.mime_type)
                )
        else:
            for audio in prepared.audio_items:
                parts.append(
                    types.Part.from_bytes(data=audio.raw_bytes(), mime_type=audio.mime_type)
                )
        return [types.Content(role="user", parts=parts)]

    async def _call_vertex_generate_content(
        self,
        target: _RouteTarget,
        active_plan: GenerationPlan,
        reserve_data: str,
        progress: StreamProgress | None,
    ) -> Any:
        prepared = self.prepared
        gc_thinking = (
            "high" if active_plan.thinking_level == "xhigh" else active_plan.thinking_level
        )
        config_kwargs: dict[str, Any] = {
            "system_instruction": prepared.system,
            "max_output_tokens": active_plan.output_tokens,
            "automatic_continuation": False,
            "thinking_config": types.ThinkingConfig(thinking_level=gc_thinking),
            "http_options": types.HttpOptions(
                timeout=int(prepared.deadline_seconds * 1000),
                retry_options=types.HttpRetryOptions(attempts=1),
                headers=target.vertex_headers,
            ),
        }
        if prepared.active_response_schema is not None:
            config_kwargs["response_mime_type"] = "application/json"
            config_kwargs["response_json_schema"] = prepared.active_response_schema
        # Omit cache_control: _GenerateContentConfig_to_vertex raises ValueError on Vertex.
        gc_config = types.GenerateContentConfig(**config_kwargs)
        gc_contents = self._build_vertex_gc_contents(reserve_data)
        if prepared.use_stream:
            stream = await target.vertex_client.aio.models.generate_content_stream(
                model=target.model, contents=gc_contents, config=gc_config
            )
            return await self.gateway._consume_generate_content_stream(stream, progress)
        resp = await target.vertex_client.aio.models.generate_content(
            model=target.model, contents=gc_contents, config=gc_config
        )
        return self.gateway._normalize_generate_content([resp])

    async def _call_interactions(
        self,
        client: Any,
        target: _RouteTarget,
        active_plan: GenerationPlan,
        wire: _WirePayload,
        progress: StreamProgress | None,
        *,
        extra_kwargs: dict[str, Any],
    ) -> Any:
        prepared = self.prepared
        kwargs: dict[str, Any] = {
            "model": target.model,
            "system_instruction": prepared.system,
            "input": wire.model_input,
            "tools": [],
            "store": prepared.stateful_chat,
            "background": False,
            "stream": prepared.use_stream,
            "automatic_continuation": False,
            "generation_config": {
                "max_output_tokens": active_plan.output_tokens,
                "thinking_level": active_plan.thinking_level,
                "thinking_summaries": "none",
                "tool_choice": "none",
            },
            **extra_kwargs,
        }
        if not prepared.cache_write_enabled and not target.use_vertex:
            kwargs["cache_control"] = {"mode": "off"}
        if wire.prev_id:
            kwargs["previous_interaction_id"] = wire.prev_id
        if prepared.active_response_schema is not None:
            kwargs["response_format"] = {
                "type": "text",
                "mime_type": "application/json",
                "schema": prepared.active_response_schema,
            }
        response = await client.aio.interactions.create(**kwargs)
        if prepared.use_stream:
            return await StreamConsumer.consume_interactions_stream(response, progress)
        return response

    def _build_operation(
        self,
        target: _RouteTarget,
        active_plan: GenerationPlan,
        wire: _WirePayload,
        rows: list[dict],
        progress: StreamProgress | None,
        call_state: dict[str, bool],
    ):
        prepared = self.prepared
        req = prepared.req

        async def operation() -> Any:
            if prepared.chat and active_plan.model_lane == "carbon":
                self.gateway.prefix_runtime.carbon_dispatched(prepared.scope, req.payload, rows)
            call_state["dispatched"] = True
            if progress is not None:
                progress.dispatched = True
            if target.use_vertex:
                if not target.try_interactions:
                    return await self._call_vertex_generate_content(
                        target, active_plan, wire.reserve_data, progress
                    )
                vertex_extra: dict[str, Any] = {"extra_headers": target.vertex_headers}
                if prepared.long_audio:
                    vertex_extra["timeout"] = max(int(self.gateway.s.generation_timeout), 90)
                try:
                    return await self._call_interactions(
                        target.vertex_client,
                        target,
                        active_plan,
                        wire,
                        progress,
                        extra_kwargs=vertex_extra,
                    )
                except Exception as exc:
                    if (
                        target.allow_404_gc_fallback
                        and not wire.prev_id
                        and self.gateway._http_status(exc) == 404
                        and not (progress and progress.started)
                    ):
                        self.vertex_interactions_404 = True
                        return await self._call_vertex_generate_content(
                            target, active_plan, wire.reserve_data, progress
                        )
                    raise

            client = (
                self.gateway._flex_chat_client()
                if prepared.use_flex_archive
                else self.gateway.chat_client
            )
            dev_extra: dict[str, Any] = (
                {"timeout": self.gateway.s.memory_flex_timeout, "service_tier": "flex"}
                if prepared.use_flex_archive
                else {"timeout": 120}
                if prepared.video is not None
                else {"timeout": max(int(self.gateway.s.generation_timeout), 90)}
                if prepared.long_audio
                else {}
            )
            return await self._call_interactions(
                client,
                target,
                active_plan,
                wire,
                progress,
                extra_kwargs=dev_extra,
            )

        async def controlled_operation() -> Any:
            if prepared.use_stream:
                return await cancellable(operation, req.cancel_event)
            return await operation()

        return controlled_operation

    def _build_call_spec(
        self,
        target: _RouteTarget,
        active_plan: GenerationPlan,
        wire: _WirePayload,
        controlled_operation: Any,
        *,
        vertex_tier: Literal["standard", "priority"],
        progress: StreamProgress | None,
        call_state: dict[str, bool],
    ) -> CallSpec:
        prepared = self.prepared
        req = prepared.req
        context_limit = (
            self.gateway.s.history_max_bytes + 48000
            if prepared.chat
            else self.gateway.s.history_max_bytes + 12000
            if prepared.scenario == Scenario.MEMORY_COMPRESSION
            and self.gateway.s.prefix_history_enabled
            else None
        )
        return CallSpec(
            subject=req.subject,
            budget_lane=req.budget_lane,
            model_lane=active_plan.model_lane,
            input_payload={"input": wire.reserve_data, "system_instruction": prepared.system},
            output_cap=active_plan.output_tokens,
            deadline_seconds=prepared.deadline_seconds,
            operation=controlled_operation,
            attempts=self.attempts,
            work_kind="world.plan" if req.life_plan else str(prepared.scenario),
            digest_review=prepared.review,
            stream_retryable=prepared.use_stream,
            image_tokens=_turn_media_tokens(self.gateway, prepared) + wire.prior_chain_media_tokens,
            before_call=req.before_call,
            context_limit=context_limit,
            fallback_media_tokens=(
                sum(1120 if i.resolution == "high" else 560 for i in prepared.images)
                + prepared.audio_token_reserve
                + (prepared.video.tokens if prepared.video else 0)
            ),
            cached_prefix_tokens=wire.cached_prefix,
            chain_input_floor=wire.chain_input_floor,
            stream_progress=progress,
            call_state=call_state,
            thinking_level=active_plan.thinking_level,
            price_multiplier=target.price_multiplier,
            provider=target.provider_name,
            service_tier=vertex_tier if target.use_vertex else None,
            vertex_fallback_eligible=target.use_vertex
            and self.gateway._vertex_fallback_available(),
            cache_write_enabled=prepared.cache_write_enabled or target.use_vertex,
        )

    async def _maybe_retry_stale_chain(
        self,
        exc: Rejected,
        active_plan: GenerationPlan,
        progress: StreamProgress | None,
        *,
        prev_id: str | None,
        force_no_chain: bool,
        before_call_attempts: int,
        developer_fallback: bool,
        skip_vertex: bool,
        vertex_tier: Literal["standard", "priority"],
        dispatch_state: dict[str, bool] | None,
    ) -> Any:
        last_attempt = self.attempts[-1] if len(self.attempts) > before_call_attempts else None
        stale_status = last_attempt.get("http_status") if last_attempt is not None else None
        stale_code = last_attempt.get("upstream_code") if last_attempt is not None else None
        can_retry = (
            prev_id
            and not force_no_chain
            and str(exc) == "gemini_unavailable"
            and stale_status in {400, 404}
            and stale_code not in _NON_CHAIN_400_CODES
            and not (progress and progress.started)
        )
        if not can_retry:
            raise exc

        self.allow_chain = False
        cancel_event = self.prepared.req.cancel_event
        if cancel_event is not None and cancel_event.is_set():
            if last_attempt is not None:
                last_attempt["fallback"] = "cancelled"
            raise asyncio.CancelledError from None
        if progress is not None:
            progress.dispatched = False
            progress.error_code = None
        try:
            retry_result = await self._dispatch_once(
                active_plan,
                progress,
                developer_fallback=developer_fallback,
                skip_vertex=skip_vertex,
                vertex_tier=vertex_tier,
                force_no_chain=True,
                dispatch_state=dispatch_state,
            )
        except asyncio.CancelledError:
            if last_attempt is not None:
                last_attempt["fallback"] = "cancelled"
            raise
        except BaseException:
            if last_attempt is not None:
                last_attempt["fallback"] = "failed"
            raise
        if last_attempt is not None:
            last_attempt["fallback"] = (
                "succeeded" if getattr(retry_result, "status", None) == "completed" else "failed"
            )
        return retry_result

    async def _observe_cache_usage(
        self,
        result: Any,
        active_plan: GenerationPlan,
        rows: list[dict],
        active_system_digest: str,
    ) -> None:
        prepared = self.prepared
        req = prepared.req
        usage = self.gateway._usage(
            result, active_plan.model_lane, thinking_level=active_plan.thinking_level
        )
        if prepared.chat and usage is None:
            self.gateway.prefix_runtime.cache.pop((prepared.scope, active_plan.model_lane), None)
        if prepared.chat and usage:
            marker = (
                *self.gateway.prefix_runtime.marker(req.payload),
                rows[0].get("seq", 0) if rows and active_plan.model_lane == "carbon" else 0,
                active_system_digest,
                active_plan.thinking_level,
            )
            eligible, busted = self.gateway.prefix_runtime.observe(
                prepared.scope, active_plan.model_lane, marker, usage
            )
            if eligible:
                await self.gateway.store.record_cache_usage(active_plan.model_lane, usage)
            if busted:
                await self.gateway.store.runtime.event("cache_prefix_busted", req.audit_source)

    async def _dispatch_once(
        self,
        active_plan: GenerationPlan,
        progress: StreamProgress | None,
        *,
        developer_fallback: bool = False,
        skip_vertex: bool = False,
        vertex_tier: Literal["standard", "priority"] = "standard",
        force_no_chain: bool = False,
        dispatch_state: dict[str, bool] | None = None,
        model_override: PrimaryModel | None = None,
    ) -> Any:
        prepared = self.prepared
        req = prepared.req
        target, effective_model = self._resolve_route_target(
            developer_fallback=developer_fallback,
            skip_vertex=skip_vertex,
            vertex_tier=vertex_tier,
            model_override=model_override,
        )
        if effective_model == "hydrogen" and active_plan.model_lane in {"helium", "helium_flex"}:
            active_plan = replace(
                active_plan,
                model_lane="memory_flex" if prepared.use_flex_archive else "hydrogen",
            )
        rows = req.payload.get("recent_messages", [])
        if prepared.chat and active_plan.model_lane == "carbon":
            rows = self.gateway.prefix_runtime.carbon_history(prepared.scope, req.payload)
        self.used_lane = active_plan.model_lane
        self.used_rows = rows
        self.used_system_digest = target.system_digest
        self.used_provider = target.provider_name

        wire = resolve_chain_wire_payload(
            self.gateway,
            prepared,
            active_plan,
            rows,
            active_system_digest=target.system_digest,
            allow_chain=self.allow_chain,
            developer_fallback=developer_fallback,
            force_no_chain=force_no_chain,
            try_interactions=target.try_interactions,
        )
        self.used_turns = wire.turns
        self.used_chain_media_tokens = wire.chain_media_tokens
        if prepared.chat:
            self.used_wire_state = wire.wire_state

        if req.generation_trace is not None:
            req.generation_trace.update(
                model=target.model,
                provider=target.provider_name,
                model_lane=active_plan.model_lane,
                thinking_level=active_plan.thinking_level,
                sandbox_mode=getattr(req.route, "sandbox_mode", False),
            )
            if target.use_vertex:
                req.generation_trace["vertex_service_tier"] = vertex_tier
            else:
                req.generation_trace.pop("vertex_service_tier", None)

        call_state = dispatch_state if dispatch_state is not None else {"dispatched": False}
        call_state["dispatched"] = False
        controlled_operation = self._build_operation(
            target, active_plan, wire, rows, progress, call_state
        )
        call_spec = self._build_call_spec(
            target,
            active_plan,
            wire,
            controlled_operation,
            vertex_tier=vertex_tier,
            progress=progress,
            call_state=call_state,
        )
        before_call_attempts = len(self.attempts)
        try:
            result = await call_spec.dispatch_via(self.gateway._call)
        except Rejected as exc:
            last_attempt = self.attempts[-1] if len(self.attempts) > before_call_attempts else None
            if (
                not target.use_vertex
                and effective_model == "helium"
                and model_override is None
                and not wire.prev_id
                and str(exc) == "gemini_unavailable"
                and last_attempt is not None
                and last_attempt.get("http_status") == 404
                and not (progress and progress.started)
            ):
                if hasattr(self.gateway, "_mark_developer_helium_404"):
                    self.gateway._mark_developer_helium_404()
                cancel_event = req.cancel_event
                if cancel_event is not None and cancel_event.is_set():
                    last_attempt["fallback"] = "cancelled"
                    raise asyncio.CancelledError from None
                if progress is not None:
                    progress.dispatched = False
                    progress.error_code = None
                try:
                    retry_result = await self._dispatch_once(
                        active_plan,
                        progress,
                        developer_fallback=developer_fallback,
                        skip_vertex=skip_vertex,
                        vertex_tier=vertex_tier,
                        force_no_chain=True,
                        dispatch_state=dispatch_state,
                        model_override="hydrogen",
                    )
                except asyncio.CancelledError:
                    last_attempt["fallback"] = "cancelled"
                    raise
                except BaseException:
                    last_attempt["fallback"] = "failed"
                    raise
                last_attempt["fallback"] = (
                    "succeeded"
                    if getattr(retry_result, "status", None) == "completed"
                    else "failed"
                )
                return retry_result
            return await self._maybe_retry_stale_chain(
                exc,
                active_plan,
                progress,
                prev_id=wire.prev_id,
                force_no_chain=force_no_chain,
                before_call_attempts=before_call_attempts,
                developer_fallback=developer_fallback,
                skip_vertex=skip_vertex,
                vertex_tier=vertex_tier,
                dispatch_state=dispatch_state,
            )

        if (
            not target.use_vertex
            and effective_model == "helium"
            and hasattr(self.gateway, "_clear_developer_helium_404")
        ):
            self.gateway._clear_developer_helium_404()
        await self._observe_cache_usage(result, active_plan, rows, target.system_digest)
        return result

    def _failure_info(
        self,
        exc: BaseException,
        progress: StreamProgress | None,
        prev_attempt_count: int,
    ) -> _FailureInfo:
        last = self.attempts[-1] if len(self.attempts) > prev_attempt_count else None
        code = progress.error_code if progress else None
        if not code and last is not None:
            if last.get("http_status") is not None:
                code = str(last["http_status"])
            elif last.get("upstream_code"):
                code = str(last["upstream_code"])
        unavailable_before_stream = str(exc) == "gemini_unavailable" and not (
            progress and progress.started
        )
        rate_limited = (
            upstream_http_status(code) == 429
            or (last is not None and last.get("http_status") == 429)
            or (last is not None and upstream_http_status(last.get("upstream_code")) == 429)
            or (isinstance(exc, Rejected) and exc.detail == "rate_limited")
        )
        return _FailureInfo(
            detail=last,
            code=code,
            unavailable_before_stream=unavailable_before_stream,
            rate_limited=rate_limited,
        )

    async def _dispatch_circuit_open(
        self,
        active_plan: GenerationPlan,
        primary: StreamProgress | None,
        cooldown_remaining: float,
    ) -> Any:
        skip_entry: dict[str, Any] = {
            "stage": "generation",
            "provider": "vertex_paid",
            "model_lane": active_plan.model_lane,
            "cause": "circuit_open",
            "cooldown_ms": (
                max(1, round(cooldown_remaining * 1000)) if cooldown_remaining > 0 else 0
            ),
            "timeout_ms": round(self.prepared.deadline_seconds * 1000),
            "elapsed_ms": 0,
        }
        self.attempts.append(skip_entry)
        del self.attempts[:-MAX_ATTEMPTS]
        skip_state = {"dispatched": False}
        try:
            result = await self._dispatch_once(
                active_plan,
                primary,
                skip_vertex=True,
                dispatch_state=skip_state,
            )
        except asyncio.CancelledError:
            skip_entry["fallback"] = "cancelled"
            raise
        except BaseException:
            dispatched = skip_state["dispatched"] or bool(primary and primary.dispatched)
            skip_entry["fallback"] = "failed" if dispatched else "not_dispatched"
            raise
        skip_entry["fallback"] = (
            "succeeded" if getattr(result, "status", None) == "completed" else "failed"
        )
        return result

    async def _try_stage1_primary(
        self,
        active_plan: GenerationPlan,
        primary: StreamProgress | None,
        *,
        route_key: str,
        is_half_open_probe: bool,
        circuit_epoch: int,
        probe_token: int | None,
    ) -> tuple[Any, _Stage1Failure | None]:
        before_primary = len(self.attempts)
        try:
            primary_result = await self._dispatch_once(active_plan, primary, vertex_tier="standard")
        except (Rejected, GenerationTimeout) as exc:
            info = self._failure_info(exc, primary, before_primary)
            if is_half_open_probe and self.used_provider == "vertex_paid" and info.rate_limited:
                self.gateway._trip_vertex_circuit(
                    route_key,
                    expected_epoch=circuit_epoch,
                    probe_token=probe_token,
                )
            if not info.code and not (
                self.used_provider == "vertex_paid" and info.unavailable_before_stream
            ):
                raise
            incident: dict[str, Any] = {
                "provider": self.used_provider,
                "code": info.code or "unknown",
            }
            if self.prepared.req.generation_trace is not None:
                self.prepared.req.generation_trace["provider_incident"] = incident
            if self.used_provider != "vertex_paid":
                raise
            if primary and primary.output_text:
                incident["fallback"] = "partial_output"
                if info.detail is not None:
                    info.detail["fallback"] = "partial_output"
                raise
            primary_429_eligible = info.rate_limited and str(exc) in {
                "stream_provider_error",
                "gemini_unavailable",
            }
            if not primary_429_eligible and not info.unavailable_before_stream:
                incident["fallback"] = "ineligible"
                if info.detail is not None:
                    info.detail["fallback"] = "ineligible"
                raise
            return None, _Stage1Failure(
                primary_exc=exc,
                primary_detail=info.detail,
                incident=incident,
                rate_limited=info.rate_limited,
                primary_429_eligible=primary_429_eligible,
                is_half_open_probe=is_half_open_probe,
                circuit_epoch=circuit_epoch,
            )
        else:
            if self.used_provider == "vertex_paid":
                self.gateway._record_vertex_success(
                    route_key,
                    expected_epoch=circuit_epoch,
                    probe_token=probe_token,
                )
            return primary_result, None
        finally:
            if is_half_open_probe:
                self.gateway._release_vertex_probe(
                    route_key,
                    expected_epoch=circuit_epoch,
                    probe_token=probe_token,
                )

    async def _try_stage2_priority(
        self,
        active_plan: GenerationPlan,
        primary: StreamProgress | None,
        stage1: _Stage1Failure,
    ) -> _Stage2Result:
        prepared = self.prepared
        cancel_event = prepared.req.cancel_event
        incident = stage1.incident
        primary_detail = stage1.primary_detail
        priority_progress = (
            StreamProgress(on_text=prepared.live_delta) if prepared.use_stream else None
        )
        priority_state = {"dispatched": False}
        before_priority = len(self.attempts)
        incident["fallback"] = "failed"
        incident["fallback_target"] = "vertex_priority"
        try:
            if cancel_event is not None and cancel_event.is_set():
                raise asyncio.CancelledError
            priority_result = await self._dispatch_once(
                active_plan,
                priority_progress,
                vertex_tier="priority",
                force_no_chain=bool(primary and primary.started),
                dispatch_state=priority_state,
            )
        except asyncio.CancelledError:
            incident["fallback"] = "cancelled"
            if primary_detail is not None:
                primary_detail["fallback"] = "cancelled"
            raise
        except (Rejected, GenerationTimeout) as priority_exc:
            return self._handle_stage2_failure(
                priority_exc,
                priority_progress,
                priority_state,
                before_priority,
                active_plan.model_lane,
                stage1,
            )
        else:
            if getattr(priority_result, "status", None) == "completed":
                incident["fallback"] = "succeeded"
                if primary_detail is not None:
                    primary_detail["fallback"] = "succeeded"
            else:
                incident["fallback_detail"] = "generation_incomplete"
                if primary_detail is not None:
                    primary_detail["fallback"] = "failed"
            return _Stage2Result(completed=True, result=priority_result)

    def _handle_stage2_failure(
        self,
        priority_exc: Rejected | GenerationTimeout,
        priority_progress: StreamProgress | None,
        priority_state: dict[str, bool],
        before_priority: int,
        route_key: str,
        stage1: _Stage1Failure,
    ) -> _Stage2Result:
        incident = stage1.incident
        primary_detail = stage1.primary_detail
        p_info = self._failure_info(priority_exc, priority_progress, before_priority)
        priority_dispatched = priority_state["dispatched"] or bool(
            priority_progress and priority_progress.dispatched
        )
        if not priority_dispatched:
            if (
                str(priority_exc) in {"vertex_unavailable", "budget_exhausted"}
                and self.gateway._vertex_fallback_available()
            ):
                if primary_detail is not None:
                    primary_detail["fallback"] = "failed"
                return _Stage2Result(completed=False, fallback_parent_detail=primary_detail)
            incident["fallback"] = "not_dispatched"
            incident["fallback_detail"] = (
                priority_exc.audit_detail if isinstance(priority_exc, Rejected) else "timeout"
            )
            if primary_detail is not None:
                primary_detail["fallback"] = "not_dispatched"
            raise priority_exc

        if priority_progress and priority_progress.output_text:
            incident["fallback"] = "partial_output"
            if primary_detail is not None:
                primary_detail["fallback"] = "failed"
            if p_info.detail is not None:
                p_info.detail["fallback"] = "partial_output"
            raise priority_exc

        if p_info.rate_limited and self.gateway._vertex_fallback_available():
            self.gateway._trip_vertex_circuit(route_key, expected_epoch=stage1.circuit_epoch)
        priority_429_eligible = p_info.rate_limited and str(priority_exc) in {
            "stream_provider_error",
            "gemini_unavailable",
        }
        if not (priority_429_eligible or p_info.unavailable_before_stream):
            incident["fallback"] = "ineligible"
            if p_info.code:
                incident["fallback_code"] = p_info.code
            incident["fallback_detail"] = (
                priority_exc.audit_detail if isinstance(priority_exc, Rejected) else "timeout"
            )
            if primary_detail is not None:
                primary_detail["fallback"] = "failed"
            if p_info.detail is not None:
                p_info.detail["fallback"] = "ineligible"
            raise priority_exc
        if not self.gateway._vertex_fallback_available():
            incident["fallback"] = "disabled"
            incident.pop("fallback_target", None)
            if primary_detail is not None:
                primary_detail["fallback"] = "failed"
            if p_info.detail is not None:
                p_info.detail["fallback"] = "disabled"
            raise priority_exc
        if primary_detail is not None:
            primary_detail["fallback"] = "failed"
        return _Stage2Result(
            completed=False, fallback_parent_detail=p_info.detail or primary_detail
        )

    async def _run_stage3_developer(
        self,
        active_plan: GenerationPlan,
        stage1: _Stage1Failure,
        fallback_parent_detail: dict[str, Any] | None,
    ) -> Any:
        prepared = self.prepared
        cancel_event = prepared.req.cancel_event
        incident = stage1.incident
        backup = StreamProgress(on_text=prepared.live_delta) if prepared.use_stream else None
        backup_state = {"dispatched": False}
        incident["fallback"] = "failed"
        incident["fallback_target"] = "gemini_paid"
        try:
            if cancel_event is not None and cancel_event.is_set():
                raise asyncio.CancelledError
            result = await self._dispatch_once(
                active_plan,
                backup,
                developer_fallback=True,
                dispatch_state=backup_state,
            )
        except asyncio.CancelledError:
            incident["fallback"] = "cancelled"
            raise
        except (Rejected, GenerationTimeout) as backup_exc:
            backup_dispatched = backup_state["dispatched"] or bool(backup and backup.dispatched)
            if not backup_dispatched:
                incident["fallback"] = "not_dispatched"
            if backup and backup.error_code:
                incident["fallback_code"] = backup.error_code
            elif self.attempts and self.attempts[-1].get("provider") == "gemini_paid":
                last_backup = self.attempts[-1]
                if last_backup.get("http_status") is not None:
                    incident["fallback_code"] = str(last_backup["http_status"])
                elif last_backup.get("upstream_code"):
                    incident["fallback_code"] = str(last_backup["upstream_code"])
            incident["fallback_detail"] = (
                backup_exc.audit_detail if isinstance(backup_exc, Rejected) else "timeout"
            )
            if stage1.rate_limited and isinstance(backup_exc, GenerationTimeout):
                raise Rejected("generation_incomplete") from None
            raise
        else:
            if getattr(result, "status", None) != "completed":
                incident["fallback_detail"] = "generation_incomplete"
                if stage1.rate_limited:
                    raise Rejected("generation_incomplete")
            else:
                incident["fallback"] = "succeeded"
            return result
        finally:
            if fallback_parent_detail is not None:
                fallback_parent_detail["fallback"] = incident["fallback"]

    async def dispatch(self, active_plan: GenerationPlan) -> Any:
        """Execute a generation plan through the Vertex circuit and 3-stage fallback cascade."""
        prepared = self.prepared
        primary = StreamProgress(on_text=prepared.live_delta) if prepared.use_stream else None
        would_use_vertex = (
            not prepared.use_flex_archive
            and prepared.video is None
            and self.gateway._should_use_vertex()
            and self.gateway.vertex_chat_client is not None
        )
        route_key = active_plan.model_lane
        circuit_mode: Literal["closed", "open", "half_open"] = "closed"
        cooldown_remaining = 0.0
        circuit_epoch = self.gateway._vertex_circuit_epoch
        probe_token: int | None = None
        if would_use_vertex and self.gateway._vertex_fallback_available():
            circuit_mode, cooldown_remaining, circuit_epoch, probe_token = (
                self.gateway._acquire_vertex_circuit(route_key)
            )

        if circuit_mode == "open":
            return await self._dispatch_circuit_open(active_plan, primary, cooldown_remaining)

        primary_result, stage1 = await self._try_stage1_primary(
            active_plan,
            primary,
            route_key=route_key,
            is_half_open_probe=circuit_mode == "half_open",
            circuit_epoch=circuit_epoch,
            probe_token=probe_token,
        )
        if stage1 is None:
            return primary_result

        if stage1.primary_429_eligible and not stage1.is_half_open_probe:
            stage2 = await self._try_stage2_priority(active_plan, primary, stage1)
            if stage2.completed:
                return stage2.result
            fallback_parent_detail = stage2.fallback_parent_detail
        elif not self.gateway._vertex_fallback_available():
            stage1.incident["fallback"] = "disabled"
            if stage1.primary_detail is not None:
                stage1.primary_detail["fallback"] = "disabled"
            raise stage1.primary_exc
        else:
            fallback_parent_detail = stage1.primary_detail

        return await self._run_stage3_developer(active_plan, stage1, fallback_parent_detail)
