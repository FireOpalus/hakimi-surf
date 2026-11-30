"""Standalone lightweight runtime SDK for out-of-process Hakimi remote plugins."""

from .client import (
    ActionSpec,
    HakimiPluginClient,
    PluginRpcError,
    PluginRuntimeConfig,
    ThinkingSceneSpec,
)
from .http_utils import (
    BoundedHttpError,
    bounded_json,
    read_bounded_json_response,
)
from .protocol import (
    BLOB_CHUNK_RAW_BYTES,
    BLOB_HARD_MAX_BYTES,
    BLOB_INLINE_MAX_BYTES,
    BlobResult,
    ToolCallResult,
)
from .runner import (
    DEFAULT_PLUGIN_WS_URL,
    configure_plugin_logging,
    parse_bool_env,
    parse_positive_float_env,
    parse_positive_int_env,
    resolve_plugin_connection_env,
    run_plugin_main,
)

__all__ = [
    "BLOB_CHUNK_RAW_BYTES",
    "BLOB_HARD_MAX_BYTES",
    "BLOB_INLINE_MAX_BYTES",
    "DEFAULT_PLUGIN_WS_URL",
    "ActionSpec",
    "BlobResult",
    "BoundedHttpError",
    "HakimiPluginClient",
    "PluginRpcError",
    "PluginRuntimeConfig",
    "ThinkingSceneSpec",
    "ToolCallResult",
    "bounded_json",
    "configure_plugin_logging",
    "parse_bool_env",
    "parse_positive_float_env",
    "parse_positive_int_env",
    "read_bounded_json_response",
    "resolve_plugin_connection_env",
    "run_plugin_main",
]
