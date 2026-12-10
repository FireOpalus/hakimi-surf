"""Standalone hot-plug Hermes Agent remote execution plugin (`hands`)."""

from __future__ import annotations

from typing import Any

from .hermes_client import HermesApiClient, HermesChatResult, HermesClientError
from .session_store import (
    DEFAULT_MODEL_TIERS,
    CompletedRecord,
    HandsSessionStore,
    TaskRecord,
    TopicRecord,
    detect_sensitive_goal,
)

__all__ = [
    "DEFAULT_MODEL_TIERS",
    "CompletedRecord",
    "HandsPlugin",
    "HandsSessionStore",
    "HermesApiClient",
    "HermesChatResult",
    "HermesClientError",
    "TaskRecord",
    "TopicRecord",
    "build_hands_plugin_from_env",
    "detect_sensitive_goal",
]


def __getattr__(name: str) -> Any:
    if name in {"HandsPlugin", "build_hands_plugin_from_env"}:
        from . import plugin_main

        return getattr(plugin_main, name)
    raise AttributeError(name)
