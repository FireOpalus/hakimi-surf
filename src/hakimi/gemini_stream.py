"""Streaming normalization and bounded chunk consumption for `GeminiGateway`."""

from __future__ import annotations

import inspect
from types import SimpleNamespace
from typing import Any

from .security import Rejected
from .streaming import StreamProgress, consume_stream

_MAX_STREAM_TEXT_CHARS = 16000
_BLOCKED_FINISH_REASONS = frozenset(
    {
        "SAFETY",
        "PROHIBITED_CONTENT",
        "BLOCKLIST",
        "SPII",
        "IMAGE_SAFETY",
        "IMAGE_PROHIBITED_CONTENT",
    }
)
_INCOMPLETE_FINISH_REASONS = frozenset(
    {
        "MAX_TOKENS",
        "RECITATION",
        "LANGUAGE",
        "MALFORMED_FUNCTION_CALL",
        "MALFORMED_RESPONSE",
        "OTHER",
    }
)
_FORBIDDEN_PART_FIELDS = (
    "inline_data",
    "file_data",
    "function_response",
    "code_execution_result",
)


class StreamConsumer:
    """Normalizes `generateContent` chunks/streams and delegates `interactions` streams."""

    @staticmethod
    def _has_forbidden_part_field(part: Any) -> bool:
        return any(getattr(part, field, None) is not None for field in _FORBIDDEN_PART_FIELDS)

    @classmethod
    def _has_non_text_output(cls, part: Any) -> bool:
        return (
            getattr(part, "function_call", None) is not None
            or getattr(part, "executable_code", None) is not None
            or cls._has_forbidden_part_field(part)
        )

    @classmethod
    def _collect_chunk_parts(
        cls,
        chunk: Any,
        text_parts: list[str],
        length: int,
    ) -> tuple[Any, int]:
        candidates = getattr(chunk, "candidates", None) or []
        if not candidates:
            feedback = getattr(chunk, "prompt_feedback", None)
            if feedback is not None and getattr(feedback, "block_reason", None):
                raise Rejected("content_blocked")
            return None, length

        cand = candidates[0]
        finish_reason = getattr(cand, "finish_reason", None)
        content = getattr(cand, "content", None)
        parts = getattr(content, "parts", None) or []
        for part in parts:
            if getattr(part, "thought", False):
                continue
            if (
                getattr(part, "function_call", None) is not None
                or getattr(part, "executable_code", None) is not None
            ):
                raise Rejected("unexpected_model_action")
            part_text = getattr(part, "text", None)
            if part_text is not None:
                if not isinstance(part_text, str):
                    raise Rejected("unexpected_model_content")
                length += len(part_text)
                if length > _MAX_STREAM_TEXT_CHARS:
                    raise Rejected("invalid_output")
                text_parts.append(part_text)
                continue
            if cls._has_forbidden_part_field(part):
                raise Rejected("unexpected_model_content")
        return finish_reason, length

    @staticmethod
    def _resolve_status(finish_reason: Any, assembled: str) -> str:
        raw_reason = (
            getattr(finish_reason, "name", None)
            or getattr(finish_reason, "value", None)
            or str(finish_reason or "")
        )
        reason = str(raw_reason).upper().split(".")[-1]
        if reason in _BLOCKED_FINISH_REASONS:
            raise Rejected("content_blocked")
        if reason in _INCOMPLETE_FINISH_REASONS:
            return "incomplete"
        if assembled or reason == "STOP":
            return "completed"
        return "incomplete"

    @classmethod
    def normalize_generate_content(cls, chunks: list[Any]) -> Any:
        text_parts: list[str] = []
        finish_reason: Any = None
        usage_metadata: Any = None
        service_tier: Any = None
        length = 0
        for chunk in chunks:
            um = getattr(chunk, "usage_metadata", None)
            if um is not None:
                usage_metadata = um
            tier = getattr(chunk, "service_tier", None)
            if tier is not None:
                service_tier = tier
            chunk_finish, length = cls._collect_chunk_parts(chunk, text_parts, length)
            if chunk_finish is not None:
                finish_reason = chunk_finish

        assembled = "".join(text_parts)
        status = cls._resolve_status(finish_reason, assembled)
        return SimpleNamespace(
            id=None,
            status=status,
            usage=None,
            usage_metadata=usage_metadata,
            service_tier=service_tier,
            steps=[
                SimpleNamespace(
                    type="model_output",
                    content=[SimpleNamespace(type="text", text=assembled)],
                )
            ]
            if assembled
            else [],
        )

    @classmethod
    async def consume_generate_content_stream(
        cls, stream: Any, progress: StreamProgress | None = None
    ) -> Any:
        chunks: list[Any] = []
        length = 0
        try:
            async for chunk in stream:
                if progress is not None:
                    progress.started = True
                chunks.append(chunk)
                candidates = getattr(chunk, "candidates", None) or []
                if not candidates:
                    continue
                parts = getattr(getattr(candidates[0], "content", None), "parts", None) or []
                for part in parts:
                    if getattr(part, "thought", False):
                        if progress is not None:
                            progress.thought_steps += 1
                        continue
                    if cls._has_non_text_output(part):
                        if progress is not None:
                            progress.has_non_text_output = True
                        continue
                    part_text = getattr(part, "text", None)
                    if isinstance(part_text, str) and part_text:
                        length += len(part_text)
                        if length > _MAX_STREAM_TEXT_CHARS:
                            raise Rejected("invalid_output")
                        if progress is not None:
                            await progress.emit_text(part_text)
            return cls.normalize_generate_content(chunks)
        finally:
            await cls._close_stream(stream)

    @staticmethod
    async def consume_interactions_stream(
        stream: Any, progress: StreamProgress | None = None
    ) -> Any:
        return await consume_stream(stream, progress)

    @staticmethod
    async def _close_stream(stream: Any) -> None:
        close = getattr(stream, "aclose", None) or getattr(stream, "close", None)
        if close:
            value = close()
            if inspect.isawaitable(value):
                await value
