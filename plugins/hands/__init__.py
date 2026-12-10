"""Standalone hot-plug Hermes Agent remote execution plugin (`hands`)."""

from __future__ import annotations

from .hermes_client import HermesApiClient, HermesChatResult, HermesClientError
from .plugin_main import HandsPlugin, build_hands_plugin_from_env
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
