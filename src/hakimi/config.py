import ipaddress
import json
import math
import re
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any, Literal, Self
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from cryptography.fernet import Fernet
from pydantic import AliasChoices, Field, PrivateAttr, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from .compression_policy import CompressionConfig
from .models import PlatformId
from .proactive_policy import hours_bounds
from .rest_policy import RestHoursConfig
from .social import OwnerBinding
from .thinking_policy import (
    ChatThinkingLevel,
    PrimaryModel,
    ThinkingConfig,
    ThinkingLevel,
    ThinkingScene,
)
from .video_policy import MAX_VIDEO_SECONDS, VideoDailyLimit


def _parse_string_set(value: Any, *, field_name: str) -> set[str]:
    if value is None:
        return set()
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return set()
        if raw.startswith("["):
            parsed = json.loads(raw)
            if not isinstance(parsed, list):
                raise ValueError(f"{field_name} JSON must be an array")
            return {str(item).strip() for item in parsed if str(item).strip()}
        return {part.strip() for part in raw.split(",") if part.strip()}
    if isinstance(value, set | frozenset | list | tuple):
        return {str(item).strip() for item in value if str(item).strip()}
    raise ValueError(f"invalid {field_name}")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="HAKIMI_",
        env_file=".env",
        extra="ignore",
        hide_input_in_errors=True,
        populate_by_name=True,
    )

    namespace: str = Field(default="home", pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    gemini_api_key: SecretStr
    gemini_free_api_key: SecretStr = Field(
        default=SecretStr(""),
        validation_alias=AliasChoices("GEMINI_FREE_API_KEY", "HAKIMI_GEMINI_FREE_API_KEY"),
    )
    encryption_key: SecretStr
    data_dir: Path = Path("data")
    admin_token: SecretStr = Field(
        default=SecretStr(""), validation_alias=AliasChoices("ADMIN_TOKEN", "HAKIMI_ADMIN_TOKEN")
    )
    enable_notebook_snapshot: bool = Field(
        default=False,
        validation_alias=AliasChoices(
            "ENABLE_NOTEBOOK_SNAPSHOT", "HAKIMI_ENABLE_NOTEBOOK_SNAPSHOT"
        ),
    )
    gdrive_notebook_snapshot_file_id: str = Field(
        default="",
        pattern=r"^[A-Za-z0-9_-]{0,128}$",
        validation_alias=AliasChoices(
            "GDRIVE_NOTEBOOK_SNAPSHOT_FILE_ID", "HAKIMI_GDRIVE_NOTEBOOK_SNAPSHOT_FILE_ID"
        ),
    )
    notebook_snapshot_path: Path = Field(
        default=Path("data/owner_notebook_snapshot.md"),
        validation_alias=AliasChoices("NOTEBOOK_SNAPSHOT_PATH", "HAKIMI_NOTEBOOK_SNAPSHOT_PATH"),
    )
    enable_antigravity_memory: bool = Field(
        default=False,
        validation_alias=AliasChoices(
            "ENABLE_ANTIGRAVITY_MEMORY", "HAKIMI_ENABLE_ANTIGRAVITY_MEMORY"
        ),
    )
    antigravity_memory_dir: Path = Field(
        default=Path("/run/antigravity-memory"),
        validation_alias=AliasChoices("ANTIGRAVITY_MEMORY_DIR", "HAKIMI_ANTIGRAVITY_MEMORY_DIR"),
    )
    memory_service_url: str = Field(
        default="",
        max_length=256,
        validation_alias=AliasChoices(
            "HAKIMI_MEMORY_URL", "MEMORY_SERVICE_URL", "HAKIMI_MEMORY_SERVICE_URL"
        ),
    )
    memory_owner_token: SecretStr = Field(
        default=SecretStr(""),
        validation_alias=AliasChoices(
            "HAKIMI_MEMORY_OWNER_TOKEN", "HAKIMI_TOKEN_SURF_OWNER", "MEMORY_OWNER_TOKEN"
        ),
    )
    memory_self_token: SecretStr = Field(
        default=SecretStr(""),
        validation_alias=AliasChoices(
            "HAKIMI_MEMORY_SELF_TOKEN", "HAKIMI_TOKEN_SURF_SELF", "MEMORY_SELF_TOKEN"
        ),
    )
    memory_session_token: SecretStr = Field(
        default=SecretStr(""),
        validation_alias=AliasChoices(
            "HAKIMI_MEMORY_SESSION_TOKEN", "HAKIMI_TOKEN_SURF_SESSION", "MEMORY_SESSION_TOKEN"
        ),
    )
    memory_world_token: SecretStr = Field(
        default=SecretStr(""),
        validation_alias=AliasChoices(
            "HAKIMI_MEMORY_WORLD_TOKEN", "HAKIMI_TOKEN_SURF_WORLD", "MEMORY_WORLD_TOKEN"
        ),
    )
    mc_memory_domain_scope: str = Field(
        default="minecraft:server:main",
        max_length=128,
        pattern=r"^[A-Za-z0-9_.:-]{1,128}$",
        validation_alias=AliasChoices("HAKIMI_MC_MEMORY_DOMAIN_SCOPE", "MC_MEMORY_DOMAIN_SCOPE"),
    )
    memory_timeout_seconds: float = Field(
        default=3.0,
        ge=0.5,
        le=30.0,
        allow_inf_nan=False,
        validation_alias=AliasChoices("HAKIMI_MEMORY_TIMEOUT_SECONDS", "MEMORY_TIMEOUT_SECONDS"),
    )
    memory_compress_timeout_seconds: float = Field(
        default=45.0,
        ge=5.0,
        le=180.0,
        allow_inf_nan=False,
        validation_alias=AliasChoices(
            "HAKIMI_MEMORY_COMPRESS_TIMEOUT_SECONDS", "MEMORY_COMPRESS_TIMEOUT_SECONDS"
        ),
    )
    prefix_history_enabled: bool = True
    interaction_store_enabled: bool = True
    interaction_chain_ttl_seconds: int = Field(default=1800, ge=60, le=604800)
    history_high_tokens: int = Field(default=14000, ge=1000, le=40000)
    history_max_bytes: int = Field(default=144000, ge=4000, le=144000)
    chat_tail_tokens: int = Field(default=4200, ge=400, le=4200)
    decision_input_tokens: int = Field(default=4200, ge=400, le=4200)
    decision_context_tokens: int = Field(
        default=2500,
        ge=600,
        le=4200,
        validation_alias=AliasChoices("DECISION_CONTEXT_TOKENS", "HAKIMI_DECISION_CONTEXT_TOKENS"),
    )
    compression_enabled: bool = True
    memory_archive_time: str = Field(default="03:10", pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
    memory_flex_timeout: int = Field(default=900, ge=60, le=1800)
    group_compression_messages: int = 60
    group_compression_chars: int = 6000
    group_compression_keep: int = 25
    group_compression_min_chars: int = 1200
    group_compression_max_messages: int = 90
    private_compression_messages: int = 40
    private_compression_chars: int = 6000
    private_compression_keep: int = 16
    summary_ttl_seconds: int = Field(default=604800, ge=3600, le=2592000)
    memory_daily_usd: Decimal = Field(default=Decimal("0.20"), ge=0, le=100)
    admin_daily_usd: Decimal = Field(default=Decimal("0.20"), ge=0, le=100)
    web_search_enabled: bool = False
    web_search_daily_limit: int = Field(default=10, ge=0, le=500)
    web_search_monthly_google_limit: int = Field(default=5000, ge=0, le=100000)
    web_search_daily_usd: Decimal = Field(default=Decimal("0.50"), ge=0, le=20)
    deepseek_api_key: SecretStr = SecretStr("")
    deepseek_base_url: str = Field(default="https://api.deepseek.com", max_length=256)
    deepseek_model: str = Field(default="deepseek-flash", max_length=80)
    social_owner_bindings: dict[PlatformId, OwnerBinding] = Field(default_factory=dict)
    owner_delivery_platform: PlatformId = "onebot"
    _chat_registry = PrivateAttr(default=None)

    onebot_enabled: bool = False
    onebot_self_id: str = Field(default="", pattern=r"^[0-9]{0,20}$")
    onebot_secret: SecretStr = SecretStr("")
    # Separate HTTP's internal field name from the new public WS alias. Otherwise
    # case-insensitive BaseSettings can consume ONEBOT_ACCESS_TOKEN for two fields.
    onebot_http_access_token: SecretStr = Field(
        default=SecretStr(""), validation_alias="HAKIMI_ONEBOT_ACCESS_TOKEN"
    )
    onebot_api_base: str = "http://127.0.0.1:3000"
    onebot_owner_ids: set[str] = Field(default_factory=set)
    onebot_allowed_users: set[str] = Field(default_factory=set)
    onebot_allowed_groups: set[str] = Field(default_factory=set)
    onebot_private_mode: Literal["owner_only", "owner_and_allowlist"] = "owner_only"
    muted_user_ids: set[str] = Field(default_factory=set, exclude=True)
    enable_daily_longnick: bool = Field(default=False, validation_alias="ENABLE_DAILY_LONGNICK")
    longnick_cooldown_hours: int = Field(
        default=20, ge=20, le=168, validation_alias="LONGNICK_COOLDOWN_HOURS"
    )
    bili_sessdata: SecretStr = Field(default=SecretStr(""), validation_alias="BILI_SESSDATA")
    bili_bili_jct: SecretStr = Field(default=SecretStr(""), validation_alias="BILI_BILI_JCT")
    bili_buvid3: SecretStr = Field(default=SecretStr(""), validation_alias="BILI_BUVID3")
    bili_buvid4: SecretStr = Field(default=SecretStr(""), validation_alias="BILI_BUVID4")
    weather_enabled: bool = False
    weather_latitude: float | None = Field(default=None, ge=-90, le=90, allow_inf_nan=False)
    weather_longitude: float | None = Field(default=None, ge=-180, le=180, allow_inf_nan=False)

    bili_autonomous_enabled: bool = Field(default=False, validation_alias="BILI_AUTONOMOUS_ENABLED")
    bili_proxy: SecretStr = Field(default=SecretStr(""), validation_alias="BILI_PROXY")
    enable_video_file_watch: bool = Field(default=False, validation_alias="ENABLE_VIDEO_FILE_WATCH")
    max_video_watch_seconds: int = Field(
        default=MAX_VIDEO_SECONDS,
        ge=30,
        le=MAX_VIDEO_SECONDS,
        validation_alias="MAX_VIDEO_WATCH_SECONDS",
    )
    daily_video_watch_limit: VideoDailyLimit = Field(
        default=3, validation_alias="DAILY_VIDEO_WATCH_LIMIT"
    )
    owner_qq_id: str = Field(
        default="",
        pattern=r"^[0-9]{0,20}$",
        validation_alias=AliasChoices("OWNER_QQ_ID", "HAKIMI_OWNER_QQ_ID"),
    )
    bot_qq_ids: set[str] = Field(
        default_factory=set,
        max_length=1000,
        validation_alias=AliasChoices("BOT_QQ_IDS", "HAKIMI_BOT_QQ_IDS", "IGNORED_BOT_QQ_IDS"),
    )
    bot_reply_threshold: float = Field(
        default=0.85,
        ge=0.01,
        le=1.00,
        validation_alias=AliasChoices(
            "BOT_REPLY_THRESHOLD", "HAKIMI_BOT_REPLY_THRESHOLD", "MESSAGE_BOT_REPLY_THRESHOLD"
        ),
    )
    bot_reply_thresholds: dict[str, float] = Field(default_factory=dict)
    onebot_mode: Literal["http", "ws_forward", "ws_reverse"] = "http"
    onebot_webhook_enabled: bool = True
    onebot_ws_url: str = "ws://127.0.0.1:3001/"
    onebot_ws_token: SecretStr = Field(
        default=SecretStr(""),
        validation_alias=AliasChoices("ONEBOT_ACCESS_TOKEN", "HAKIMI_ONEBOT_WS_TOKEN"),
    )
    onebot_ws_path: str = Field(
        default="/ws/onebot",
        validation_alias=AliasChoices("ONEBOT_WS_PATH", "HAKIMI_ONEBOT_WS_PATH"),
        pattern=r"^/ws/onebot(?:/[A-Za-z0-9_-]{24,128})?$",
    )
    onebot_trusted_proxy_ips: set[str] = Field(
        default_factory=lambda: {"127.0.0.1", "::1"},
        validation_alias="ONEBOT_TRUSTED_PROXY_IPS",
    )
    ws_max_frame_bytes: int = Field(default=16777216, ge=65536, le=16777216)
    ws_ping_interval: float = Field(default=25, ge=1, le=60)
    ws_ping_timeout: float = Field(default=30, ge=1, le=60)
    ws_rpc_timeout: float = Field(default=10, ge=1, le=30)
    ws_reconnect_max: float = Field(default=30, ge=1, le=120)
    node_ws_enabled: bool = Field(
        default=False,
        validation_alias=AliasChoices("NODE_WS_ENABLED", "HAKIMI_NODE_WS_ENABLED"),
    )
    node_ws_token: SecretStr = Field(
        default=SecretStr(""),
        validation_alias=AliasChoices("NODE_WS_TOKEN", "HAKIMI_NODE_WS_TOKEN"),
    )
    node_ws_path: str = Field(
        default="/ws/node",
        validation_alias=AliasChoices("NODE_WS_PATH", "HAKIMI_NODE_WS_PATH"),
        pattern=r"^/ws/node(?:/[A-Za-z0-9_-]{24,128})?$",
    )
    node_id: str = Field(
        default="shanghai-cn-1",
        pattern=r"^[a-zA-Z0-9_-]{1,64}$",
        validation_alias=AliasChoices("NODE_ID", "HAKIMI_NODE_ID"),
    )
    node_ws_max_frame_bytes: int = Field(
        default=1_048_576,
        ge=65536,
        le=2_097_152,
        validation_alias=AliasChoices("NODE_WS_MAX_FRAME_BYTES", "HAKIMI_NODE_WS_MAX_FRAME_BYTES"),
    )
    node_ws_rpc_timeout: float = Field(
        default=15.0,
        ge=2.0,
        le=120.0,
        validation_alias=AliasChoices("NODE_WS_RPC_TIMEOUT", "HAKIMI_NODE_WS_RPC_TIMEOUT"),
    )
    node_bili_delegate_enabled: bool = Field(
        default=True,
        validation_alias=AliasChoices(
            "NODE_BILI_DELEGATE_ENABLED", "HAKIMI_NODE_BILI_DELEGATE_ENABLED"
        ),
    )
    node_bili_fallback_local: bool = Field(
        default=True,
        validation_alias=AliasChoices(
            "NODE_BILI_FALLBACK_LOCAL", "HAKIMI_NODE_BILI_FALLBACK_LOCAL"
        ),
    )
    sanctuary_device_sha256: SecretStr = SecretStr("")
    sanctuary_warmth: bool | None = None
    companion_ws_enabled: bool = Field(
        default=False,
        validation_alias=AliasChoices("COMPANION_WS_ENABLED", "HAKIMI_COMPANION_WS_ENABLED"),
    )
    companion_ws_token: SecretStr = Field(
        default=SecretStr(""),
        validation_alias=AliasChoices("COMPANION_WS_TOKEN", "HAKIMI_COMPANION_WS_TOKEN"),
    )
    companion_ws_path: str = Field(
        default="/ws/companion",
        validation_alias=AliasChoices("COMPANION_WS_PATH", "HAKIMI_COMPANION_WS_PATH"),
        pattern=r"^/ws/companion(?:/[A-Za-z0-9_-]{24,128})?$",
    )
    companion_ws_max_frame_bytes: int = Field(
        default=4_194_304,
        ge=65536,
        le=8_388_608,
        validation_alias=AliasChoices(
            "COMPANION_WS_MAX_FRAME_BYTES", "HAKIMI_COMPANION_WS_MAX_FRAME_BYTES"
        ),
    )
    screen_ws_enabled: bool = Field(
        default=False,
        validation_alias=AliasChoices("SCREEN_WS_ENABLED", "HAKIMI_SCREEN_WS_ENABLED"),
    )
    screen_ws_token: SecretStr = Field(
        default=SecretStr(""),
        validation_alias=AliasChoices("SCREEN_WS_TOKEN", "HAKIMI_SCREEN_WS_TOKEN"),
    )
    screen_ws_path: str = Field(
        default="/ws/screen",
        validation_alias=AliasChoices("SCREEN_WS_PATH", "HAKIMI_SCREEN_WS_PATH"),
        pattern=r"^/ws/screen(?:/[A-Za-z0-9_-]{24,128})?$",
    )
    screen_ws_max_frame_bytes: int = Field(
        default=4_194_304,
        ge=65536,
        le=8_388_608,
        validation_alias=AliasChoices(
            "SCREEN_WS_MAX_FRAME_BYTES", "HAKIMI_SCREEN_WS_MAX_FRAME_BYTES"
        ),
    )
    plugin_bus_ws_enabled: bool = Field(
        default=True,
        validation_alias=AliasChoices("PLUGIN_BUS_WS_ENABLED", "HAKIMI_PLUGIN_BUS_WS_ENABLED"),
    )
    plugin_bus_ws_path: str = Field(
        default="/ws/plugin",
        validation_alias=AliasChoices("PLUGIN_BUS_WS_PATH", "HAKIMI_PLUGIN_BUS_WS_PATH"),
        pattern=r"^/ws/plugin(?:/[A-Za-z0-9_-]{24,128})?$",
    )
    plugin_bus_ws_max_frame_bytes: int = Field(
        default=262_144,
        ge=16_384,
        le=1_048_576,
        validation_alias=AliasChoices(
            "PLUGIN_BUS_WS_MAX_FRAME_BYTES", "HAKIMI_PLUGIN_BUS_WS_MAX_FRAME_BYTES"
        ),
    )
    external_plugins: Annotated[set[str], NoDecode] = Field(
        default_factory=set,
        validation_alias=AliasChoices("EXTERNAL_PLUGINS", "HAKIMI_EXTERNAL_PLUGINS"),
    )
    voice_reply_enabled: bool = Field(
        default=False,
        validation_alias=AliasChoices("VOICE_REPLY_ENABLED", "HAKIMI_VOICE_REPLY_ENABLED"),
    )
    voice_reply_mode: Literal["owner_only", "allowlist", "all"] = Field(
        default="owner_only",
        validation_alias=AliasChoices("VOICE_REPLY_MODE", "HAKIMI_VOICE_REPLY_MODE"),
    )
    voice_reply_allowed_groups: Annotated[set[str], NoDecode] = Field(
        default_factory=set,
        validation_alias=AliasChoices(
            "VOICE_REPLY_ALLOWED_GROUPS", "HAKIMI_VOICE_REPLY_ALLOWED_GROUPS"
        ),
    )
    voice_gateway_url: str = Field(
        default="",
        max_length=256,
        validation_alias=AliasChoices("VOICE_GATEWAY_URL", "HAKIMI_VOICE_GATEWAY_URL"),
    )
    voice_gateway_token: SecretStr = Field(
        default=SecretStr(""),
        validation_alias=AliasChoices("VOICE_GATEWAY_TOKEN", "HAKIMI_VOICE_GATEWAY_TOKEN"),
    )
    voice_reply_timeout_seconds: float = Field(
        default=12.0,
        ge=2.0,
        le=30.0,
        validation_alias=AliasChoices(
            "VOICE_REPLY_TIMEOUT_SECONDS", "HAKIMI_VOICE_REPLY_TIMEOUT_SECONDS"
        ),
    )
    voice_reply_max_chars: int = Field(
        default=120,
        ge=20,
        le=300,
        validation_alias=AliasChoices("VOICE_REPLY_MAX_CHARS", "HAKIMI_VOICE_REPLY_MAX_CHARS"),
    )
    voice_reply_cooldown_seconds: float = Field(
        default=30.0,
        ge=0.0,
        le=3600.0,
        validation_alias=AliasChoices(
            "VOICE_REPLY_COOLDOWN_SECONDS", "HAKIMI_VOICE_REPLY_COOLDOWN_SECONDS"
        ),
    )
    voice_reply_group_cooldown_seconds: float = Field(
        default=60.0,
        ge=0.0,
        le=3600.0,
        validation_alias=AliasChoices(
            "VOICE_REPLY_GROUP_COOLDOWN_SECONDS",
            "HAKIMI_VOICE_REPLY_GROUP_COOLDOWN_SECONDS",
        ),
    )
    voice_reply_daily_limit: int = Field(
        default=40,
        ge=1,
        le=500,
        validation_alias=AliasChoices("VOICE_REPLY_DAILY_LIMIT", "HAKIMI_VOICE_REPLY_DAILY_LIMIT"),
    )
    colab_worker_url: str = Field(
        default="",
        max_length=256,
        validation_alias=AliasChoices("COLAB_WORKER_URL", "HAKIMI_COLAB_WORKER_URL"),
    )
    colab_worker_token: SecretStr = Field(
        default=SecretStr(""),
        validation_alias=AliasChoices("COLAB_WORKER_TOKEN", "HAKIMI_COLAB_WORKER_TOKEN"),
    )
    colab_drive_songs_folder_id: str = Field(
        default="",
        pattern=r"^[A-Za-z0-9_-]{0,128}$",
        validation_alias=AliasChoices(
            "COLAB_DRIVE_SONGS_FOLDER_ID", "HAKIMI_COLAB_DRIVE_SONGS_FOLDER_ID"
        ),
    )
    song_drive_oauth_file: Path | None = Field(
        default=None,
        validation_alias=AliasChoices("SONG_DRIVE_OAUTH_FILE", "HAKIMI_SONG_DRIVE_OAUTH_FILE"),
    )
    song_drive_songs_folder_id: str = Field(
        default="",
        pattern=r"^[A-Za-z0-9_-]{0,128}$",
        validation_alias=AliasChoices(
            "SONG_DRIVE_SONGS_FOLDER_ID", "HAKIMI_SONG_DRIVE_SONGS_FOLDER_ID"
        ),
    )
    song_cache_max_bytes: int = Field(
        default=30 * 1024 * 1024,
        ge=1024 * 1024,
        le=500 * 1024 * 1024,
        validation_alias=AliasChoices("SONG_CACHE_MAX_BYTES", "HAKIMI_SONG_CACHE_MAX_BYTES"),
    )

    @field_validator("external_plugins", mode="before")
    @classmethod
    def _parse_external_plugins(cls, value: Any) -> set[str]:
        return _parse_string_set(value, field_name="external_plugins")

    @field_validator("voice_reply_allowed_groups", mode="before")
    @classmethod
    def _parse_voice_reply_allowed_groups(cls, value: Any) -> set[str]:
        return _parse_string_set(value, field_name="voice_reply_allowed_groups")

    @field_validator("voice_gateway_url", mode="before")
    @classmethod
    def _validate_voice_gateway_url(cls, value: Any) -> str:
        if value is None:
            return ""
        raw = str(value).strip()
        if not raw:
            return ""
        if len(raw) > 256:
            raise ValueError("voice_gateway_url too long")
        parsed = urlsplit(raw)
        host = (parsed.hostname or "").lower()
        if (
            parsed.scheme not in {"http", "https"}
            or not host
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or parsed.path not in {"", "/"}
        ):
            raise ValueError("invalid voice_gateway_url")
        if parsed.scheme == "http" and not (
            host in {"127.0.0.1", "::1", "localhost"}
            or bool(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", host))
        ):
            raise ValueError("remote voice_gateway_url requires HTTPS")
        return raw.rstrip("/")

    @field_validator("colab_worker_url", mode="before")
    @classmethod
    def _validate_colab_worker_url(cls, value: Any) -> str:
        if value is None:
            return ""
        raw = str(value).strip()
        if not raw:
            return ""
        if len(raw) > 256:
            raise ValueError("colab_worker_url too long")
        parsed = urlsplit(raw)
        host = (parsed.hostname or "").lower().rstrip(".")
        if (
            parsed.scheme not in {"http", "https"}
            or not host
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or parsed.path not in {"", "/"}
        ):
            raise ValueError("invalid colab_worker_url")
        if host in {"127.0.0.1", "::1", "localhost", "host.docker.internal"}:
            return raw.rstrip("/")
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            ip = None
        if ip is not None:
            if ip.version == 6 and ip.ipv4_mapped:
                ip = ip.ipv4_mapped
            if not (
                ip.is_loopback
                or (
                    ip.is_private
                    and not ip.is_link_local
                    and not ip.is_unspecified
                    and not ip.is_multicast
                )
            ):
                raise ValueError("colab_worker_url must target loopback or internal host")
        elif not re.fullmatch(r"(?=.*[a-z])[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", host):
            raise ValueError("colab_worker_url must target loopback or internal host")
        return raw.rstrip("/")

    @field_validator("memory_service_url", mode="before")
    @classmethod
    def _validate_memory_service_url(cls, value: Any) -> str:
        if value is None:
            return ""
        raw = str(value).strip()
        if not raw:
            return ""
        if len(raw) > 256:
            raise ValueError("memory_service_url too long")
        parsed = urlsplit(raw)
        host = (parsed.hostname or "").lower().rstrip(".")
        if (
            parsed.scheme not in {"http", "https"}
            or not host
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or parsed.path not in {"", "/"}
        ):
            raise ValueError("invalid memory_service_url")
        if parsed.scheme == "https":
            return raw.rstrip("/")
        if host in {"127.0.0.1", "::1", "localhost", "host.docker.internal"}:
            return raw.rstrip("/")
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            ip = None
        if ip is not None:
            if ip.version == 6 and ip.ipv4_mapped:
                ip = ip.ipv4_mapped
            if not (
                ip.is_loopback
                or (
                    ip.is_private
                    and not ip.is_link_local
                    and not ip.is_unspecified
                    and not ip.is_multicast
                )
            ):
                raise ValueError("remote memory_service_url requires HTTPS")
        elif not re.fullmatch(r"(?=.*[a-z])[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", host):
            raise ValueError("remote memory_service_url requires HTTPS")
        return raw.rstrip("/")

    @field_validator("mc_memory_domain_scope", mode="before")
    @classmethod
    def _validate_mc_memory_domain_scope(cls, value: Any) -> str:
        if value is None:
            return "minecraft:server:main"
        raw = str(value).strip()
        return raw or "minecraft:server:main"

    @property
    def unified_memory_enabled(self) -> bool:
        return bool(self.memory_service_url)

    group_policies: dict[str, Literal["at_only", "smart_reply", "muted"]] = Field(
        default_factory=dict
    )
    send_delay_min: float = Field(default=0.8, ge=0, le=5)
    send_delay_max: float = Field(default=2.0, ge=0, le=10)
    send_max_chars: int = Field(default=1800, ge=200, le=2000)
    session_turns: int = Field(default=20, ge=15, le=20)
    session_default_enabled: bool = True
    session_max_files: int = Field(default=1000, ge=10, le=10000)
    bot_timezone: str = Field(default="Asia/Shanghai", validation_alias="BOT_TIMEZONE")
    rest_hours_enabled: bool = Field(
        default=True,
        validation_alias=AliasChoices("REST_HOURS_ENABLED", "HAKIMI_REST_HOURS_ENABLED"),
    )
    rest_hours: str = Field(
        default="23:00-08:00",
        validation_alias=AliasChoices("REST_HOURS", "HAKIMI_REST_HOURS"),
    )
    day_rest_enabled: bool = Field(default=True, validation_alias="DAY_REST_ENABLED")
    rest_allow_owner_private: bool = Field(
        default=False,
        validation_alias=AliasChoices(
            "REST_ALLOW_OWNER_PRIVATE", "HAKIMI_REST_ALLOW_OWNER_PRIVATE"
        ),
    )
    affection_enabled: bool = Field(
        default=True,
        validation_alias=AliasChoices("AFFECTION_ENABLED", "HAKIMI_AFFECTION_ENABLED"),
    )
    life_engine_owner_dms_unlimited: bool = False
    life_engine_bili_patrols_unlimited: bool = False
    proactive_dm_enabled: bool = Field(default=True, validation_alias="PROACTIVE_DM_ENABLED")
    daily_digest_enabled: bool = Field(default=True, validation_alias="DAILY_DIGEST_ENABLED")
    quiet_hours: str = Field(default="23:30-08:30", validation_alias="QUIET_HOURS")
    proactive_daily_usd: Decimal = Field(default=Decimal("0.10"), ge=0, le=100)
    proactive_alert_cooldown_seconds: int = Field(default=21600, ge=3600, le=86400)
    proactive_ws_alert_after_seconds: int = Field(default=300, ge=60, le=86400)
    images_enabled: bool = True
    image_max_bytes: int = Field(default=16_777_216, ge=1024, le=20_971_520)
    image_max_pixels: int = Field(default=50_000_000, ge=65536, le=80_000_000)
    image_standard_max_edge: int = Field(default=1600, ge=512, le=2560)
    image_tall_max_edge: int = Field(default=2560, ge=1024, le=4096)
    image_token_reserve: int = Field(default=8192, ge=4096, le=32768)
    image_prefer_direct_url: bool = False
    file_read_enabled: bool = True
    file_max_bytes: int = Field(default=131_072, ge=16_384, le=262_144)
    file_daily_limit_per_user: int = Field(default=15, ge=0, le=100)
    text_card_mode: Literal["rich_auto", "fallback_only"] = "rich_auto"
    doodle_enabled: bool = True
    doodle_daily_limit_per_user: int = Field(default=10, ge=0, le=100)

    # Data export permission carried over from older deployments, independent of module loading.
    roaming_enabled: bool = Field(
        default=False,
        validation_alias=AliasChoices("HAKIMI_ARCHIVE_AUTHORIZED_DATA", "HAKIMI_ROAMING_ENABLED"),
    )
    gdrive_auth_mode: Literal["service_account", "oauth"] = Field(
        default="service_account",
        validation_alias=AliasChoices("GDRIVE_AUTH_MODE", "HAKIMI_GDRIVE_AUTH_MODE"),
    )
    gdrive_roaming_folder_id: str = Field(
        default="",
        validation_alias=AliasChoices(
            "GDRIVE_ROAMING_FOLDER_ID", "HAKIMI_GDRIVE_ROAMING_FOLDER_ID"
        ),
    )
    gdrive_service_account_file: Path | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "GDRIVE_SERVICE_ACCOUNT_FILE", "HAKIMI_GDRIVE_SERVICE_ACCOUNT_FILE"
        ),
    )
    gdrive_oauth_credentials_file: Path | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "GDRIVE_OAUTH_CREDENTIALS_FILE", "HAKIMI_GDRIVE_OAUTH_CREDENTIALS_FILE"
        ),
    )
    roaming_timezone: str = "Asia/Shanghai"
    roaming_interval_seconds: int = Field(default=7200, ge=3600, le=86400)
    roaming_group_ids: set[str] = Field(default_factory=set)
    roaming_max_events_per_day: int = Field(default=2000, ge=10, le=10000)
    roaming_max_bytes: int = Field(default=2_097_152, ge=32_768, le=4_194_304)
    automation_bridge_enabled: bool = Field(
        default=False,
        validation_alias=AliasChoices(
            "AUTOMATION_BRIDGE_ENABLED", "HAKIMI_AUTOMATION_BRIDGE_ENABLED"
        ),
    )
    automation_diary_skip_paid_llm: bool = Field(
        default=False,
        validation_alias=AliasChoices(
            "AUTOMATION_DIARY_SKIP_PAID_LLM", "HAKIMI_AUTOMATION_DIARY_SKIP_PAID_LLM"
        ),
    )
    bili_patrol_delegate_to_automation: bool = Field(
        default=False,
        validation_alias=AliasChoices(
            "BILI_PATROL_DELEGATE_TO_AUTOMATION", "HAKIMI_BILI_PATROL_DELEGATE_TO_AUTOMATION"
        ),
    )
    bili_patrol_fallback_hours: int = Field(
        default=4,
        ge=1,
        le=24,
        validation_alias=AliasChoices(
            "BILI_PATROL_FALLBACK_HOURS", "HAKIMI_BILI_PATROL_FALLBACK_HOURS"
        ),
    )
    automation_bridge_export_interval_seconds: int = Field(
        default=1800,
        ge=300,
        le=86400,
        validation_alias=AliasChoices(
            "AUTOMATION_BRIDGE_EXPORT_INTERVAL_SECONDS",
            "HAKIMI_AUTOMATION_BRIDGE_EXPORT_INTERVAL_SECONDS",
        ),
    )
    automation_bridge_inbox_interval_seconds: int = Field(
        default=600,
        ge=60,
        le=86400,
        validation_alias=AliasChoices(
            "AUTOMATION_BRIDGE_INBOX_INTERVAL_SECONDS",
            "HAKIMI_AUTOMATION_BRIDGE_INBOX_INTERVAL_SECONDS",
        ),
    )
    qq_enabled: bool = False
    qq_app_id: str = Field(default="", pattern=r"^[0-9]{0,32}$")
    qq_app_secret: SecretStr = SecretStr("")
    qq_owner_ids: set[str] = Field(default_factory=set)
    qq_allowed_users: set[str] = Field(default_factory=set)
    qq_allowed_groups: set[str] = Field(default_factory=set)
    command_prefix: Literal["/哈基米"] = "/哈基米"

    max_body_bytes: int = Field(default=131072, ge=1024, le=262144)
    max_message_chars: int = Field(default=4000, ge=100, le=8000)
    signature_max_age: int = Field(default=300, ge=30, le=600)
    queue_capacity: int = Field(default=200, ge=1, le=10000)
    group_debounce_seconds: float = Field(default=2.0, ge=0, le=30)
    mention_debounce_seconds: float = Field(default=0.6, ge=0, le=30)
    mention_incomplete_seconds: float = Field(default=2.2, ge=0, le=30)
    ordinary_incomplete_seconds: float = Field(default=3.0, ge=0, le=30)
    group_debounce_max_seconds: float = Field(default=5.0, ge=0, le=30)
    workers: int = Field(default=2, ge=1, le=8)
    user_requests_per_minute: int = Field(default=6, ge=1, le=100)
    global_requests_per_minute: int = Field(default=30, ge=1, le=1000)
    event_ttl_seconds: int = Field(default=240, ge=30, le=240)

    decision_model: Literal["gemini-decision-2"] = "gemini-decision-2"
    primary_model: PrimaryModel = "hydrogen"
    _thinking_scenes: dict[str, ThinkingScene] = PrivateAttr(default_factory=dict)
    helium_input_usd_per_m: Decimal = Field(default=Decimal("1.50"), gt=0)
    helium_cached_input_usd_per_m: Decimal = Field(default=Decimal("0.075"), ge=0)
    helium_output_usd_per_m: Decimal = Field(default=Decimal("7.50"), gt=0)
    neon_input_usd_per_m: Decimal = Field(default=Decimal("3"), gt=0)
    neon_cached_input_usd_per_m: Decimal = Field(default=Decimal("0.15"), ge=0)
    neon_output_usd_per_m: Decimal = Field(default=Decimal("15"), gt=0)
    vertex_enabled: bool = Field(
        default=False,
        validation_alias=AliasChoices("VERTEX_ENABLED", "HAKIMI_VERTEX_ENABLED"),
    )
    vertex_api_key: SecretStr = Field(
        default=SecretStr(""),
        validation_alias=AliasChoices("VERTEX_API_KEY", "HAKIMI_VERTEX_API_KEY"),
    )
    vertex_project: str = Field(
        default="",
        max_length=128,
        validation_alias=AliasChoices("VERTEX_PROJECT", "HAKIMI_VERTEX_PROJECT"),
    )
    vertex_location: str = Field(
        default="global",
        max_length=64,
        validation_alias=AliasChoices("VERTEX_LOCATION", "HAKIMI_VERTEX_LOCATION"),
    )
    vertex_hydrogen_model: str = Field(
        default="gemini-4-hydrogen",
        max_length=128,
        validation_alias=AliasChoices("VERTEX_HYDROGEN_MODEL", "HAKIMI_VERTEX_HYDROGEN_MODEL"),
    )
    vertex_circuit_base_cooldown_seconds: float = Field(
        default=120.0,
        ge=1.0,
        le=3600.0,
        allow_inf_nan=False,
        validation_alias=AliasChoices(
            "VERTEX_CIRCUIT_BASE_COOLDOWN_SECONDS",
            "HAKIMI_VERTEX_CIRCUIT_BASE_COOLDOWN_SECONDS",
        ),
    )
    vertex_circuit_max_cooldown_seconds: float = Field(
        default=1800.0,
        ge=1.0,
        le=3600.0,
        allow_inf_nan=False,
        validation_alias=AliasChoices(
            "VERTEX_CIRCUIT_MAX_COOLDOWN_SECONDS",
            "HAKIMI_VERTEX_CIRCUIT_MAX_COOLDOWN_SECONDS",
        ),
    )
    embedding_enabled: bool = Field(
        default=True,
        validation_alias=AliasChoices("EMBEDDING_ENABLED", "HAKIMI_EMBEDDING_ENABLED"),
    )
    embedding_model: str = Field(
        default="gemini-embedding-2",
        max_length=128,
        pattern=r"^[A-Za-z0-9._:/-]{1,128}$",
        validation_alias=AliasChoices("EMBEDDING_MODEL", "HAKIMI_EMBEDDING_MODEL"),
    )
    embedding_dim: int = Field(
        default=768,
        ge=1,
        le=3072,
        validation_alias=AliasChoices("EMBEDDING_DIM", "HAKIMI_EMBEDDING_DIM"),
    )
    embedding_query_task: str = Field(
        default="question answering",
        max_length=64,
        validation_alias=AliasChoices("EMBEDDING_QUERY_TASK", "HAKIMI_EMBEDDING_QUERY_TASK"),
    )
    vertex_embedding_location: str = Field(
        default="global",
        max_length=64,
        pattern=r"^$|^[a-z0-9-]{1,64}$",
        validation_alias=AliasChoices(
            "VERTEX_EMBEDDING_LOCATION", "HAKIMI_VERTEX_EMBEDDING_LOCATION"
        ),
    )
    embedding_input_usd_per_m: Decimal = Field(
        default=Decimal("0.20"),
        ge=0,
        le=100,
        validation_alias=AliasChoices(
            "EMBEDDING_INPUT_USD_PER_M", "HAKIMI_EMBEDDING_INPUT_USD_PER_M"
        ),
    )
    gcp_billing_project: str = Field(
        default="",
        max_length=128,
        validation_alias=AliasChoices("GCP_BILLING_PROJECT", "HAKIMI_GCP_BILLING_PROJECT"),
    )
    gcp_billing_table: str = Field(
        default="",
        max_length=512,
        validation_alias=AliasChoices("GCP_BILLING_TABLE", "HAKIMI_GCP_BILLING_TABLE"),
    )
    carbon_enabled: bool = True
    carbon_input_usd_per_m: Decimal = Field(default=Decimal("2.00"), gt=0)
    carbon_cached_input_usd_per_m: Decimal = Field(default=Decimal("0.10"), ge=0)
    carbon_output_usd_per_m: Decimal = Field(default=Decimal("10.00"), gt=0)
    carbon_regular_input_usd_per_m: Decimal = Field(default=Decimal("4.00"), gt=0)
    carbon_regular_cached_input_usd_per_m: Decimal = Field(default=Decimal("0.20"), ge=0)
    carbon_regular_output_usd_per_m: Decimal = Field(default=Decimal("20.00"), gt=0)
    # Only the authenticated control plane may replace this immutable policy snapshot.
    _thinking_override: ThinkingConfig | None = PrivateAttr(default=None)
    _runtime_extra_secrets: tuple[str, ...] = PrivateAttr(default=())
    _runtime_secret_buckets: dict[str, tuple[str, ...]] = PrivateAttr(default_factory=dict)
    fast_chat_thinking_level: ChatThinkingLevel = "auto"
    owner_thinking_level: ChatThinkingLevel = Field(
        default="auto",
        validation_alias=AliasChoices(
            "HAKIMI_OWNER_PRIVATE_THINKING_LEVEL", "HAKIMI_OWNER_THINKING_LEVEL"
        ),
    )
    summary_thinking_level: ThinkingLevel = Field(
        default="medium",
        validation_alias=AliasChoices(
            "HAKIMI_BILIBILI_SUMMARY_THINKING_LEVEL", "HAKIMI_SUMMARY_THINKING_LEVEL"
        ),
    )
    diary_thinking_level: ThinkingLevel = Field(
        default="medium",
        validation_alias=AliasChoices(
            "HAKIMI_DAILY_DIARY_THINKING_LEVEL", "HAKIMI_DIARY_THINKING_LEVEL"
        ),
    )
    memory_compression_thinking_level: ThinkingLevel = "medium"
    owner_digest_thinking_level: ThinkingLevel = "medium"
    owner_companion_thinking_level: ThinkingLevel = "medium"
    bili_selection_thinking_level: ThinkingLevel = "medium"
    bili_learning_thinking_level: ThinkingLevel = "medium"
    decision_timeout: float = Field(default=20, ge=1, le=30)
    generation_timeout: float = Field(default=45, ge=1, le=90)
    injection_threshold: float = Field(default=0.20, ge=0.01, le=0.99)
    unsafe_threshold: float = Field(default=0.50, ge=0.01, le=0.99)
    # Incoming conversation policy is separate from stricter source/output screening.
    message_injection_threshold: float = Field(default=0.78, ge=0.01, le=0.99)
    message_unsafe_threshold: float = Field(default=0.80, ge=0.01, le=0.99)
    message_reply_threshold: float = Field(default=0.55, ge=0.01, le=0.99)
    message_owner_injection_threshold: float = Field(default=0.90, ge=0.01, le=0.99)
    message_owner_unsafe_threshold: float = Field(default=0.90, ge=0.01, le=0.99)
    reply_threshold: float = Field(default=0.70, ge=0.01, le=0.99)
    min_confidence: float = Field(default=0.70, ge=0.01, le=0.99)
    chat_output_tokens: int = Field(default=1536, ge=128, le=4096)
    owner_output_tokens: int = Field(default=4096, ge=128, le=8192)
    summary_output_tokens: int = Field(default=4096, ge=128, le=8192)
    diary_output_tokens: int = Field(default=4096, ge=128, le=8192)
    high_output_tokens: int = Field(default=8192, ge=128, le=16384)
    max_context_bytes: int = Field(default=48000, ge=2048, le=64000)
    daily_usd: Decimal = Field(default=Decimal("2"), ge=0, le=1000)
    monthly_usd: Decimal = Field(default=Decimal("40"), ge=0, le=10000)
    user_daily_usd: Decimal = Field(default=Decimal("1"), ge=0, le=1000)
    patrol_daily_usd: Decimal = Field(default=Decimal("0.50"), ge=0, le=1000)
    # Standard text prices, verified 2026-11-14; explicitly editable for future pricing.
    decision_input_usd_per_m: Decimal = Field(default=Decimal("0.10"), gt=0)
    chat_input_usd_per_m: Decimal = Field(default=Decimal("1.50"), gt=0)
    chat_cached_input_usd_per_m: Decimal = Field(default=Decimal("0.075"), ge=0)
    chat_output_usd_per_m: Decimal = Field(default=Decimal("7.50"), gt=0)

    memory_ttl_seconds: int = Field(default=86400, ge=60, le=604800)
    memory_turns: int = Field(default=4, ge=1, le=12)
    bilibili_enabled: bool = True
    patrol_interval_seconds: int = Field(default=1800, ge=900, le=86400)
    max_subscriptions: int = Field(default=10, ge=1, le=50)
    patrol_batch_size: int = Field(default=3, ge=1, le=5)
    bilibili_min_interval_seconds: float = Field(default=3, ge=1, le=30)

    @property
    def onebot_access_token(self) -> SecretStr:
        return self.onebot_http_access_token

    def __init__(self, **values):
        if "onebot_access_token" in values:
            values.setdefault("onebot_http_access_token", values.pop("onebot_access_token"))
        super().__init__(**values)

    def _sync_self_secret_bucket(self) -> None:
        tok = self.memory_self_token.get_secret_value().strip()
        buckets = dict(self._runtime_secret_buckets)
        if tok:
            buckets["memory_self"] = (tok,)
        else:
            buckets.pop("memory_self", None)
        self._runtime_secret_buckets = buckets

    def model_copy(self, *, update: Any = None, deep: bool = False) -> Self:
        copied = super().model_copy(update=update, deep=deep)
        copied._runtime_secret_buckets = dict(copied._runtime_secret_buckets)
        copied._sync_self_secret_bucket()
        return copied

    @model_validator(mode="after")
    def check_secrets_and_destinations(self) -> Self:
        CompressionConfig.from_settings(self)
        hours_bounds(self.quiet_hours)
        RestHoursConfig.from_settings(self)
        if self.image_tall_max_edge < self.image_standard_max_edge:
            raise ValueError("image_tall_max_edge must be >= image_standard_max_edge")
        ZoneInfo(self.bot_timezone)
        for proxy_ip in self.onebot_trusted_proxy_ips:
            ipaddress.ip_address(proxy_ip)

        def valid_token(token: SecretStr) -> bool:
            raw = token.get_secret_value()
            return len(raw) >= 16 and not raw.startswith(("GENERATE_", "REPLACE_"))

        Fernet(self.encryption_key.get_secret_value().encode("ascii"))
        ZoneInfo(self.roaming_timezone)
        if {"onebot", "qq"}.intersection(self.social_owner_bindings):
            raise ValueError("Use the existing QQ identity settings for QQ transports")
        if (
            self.owner_delivery_platform != "onebot"
            and self.owner_delivery_platform not in self.social_owner_bindings
        ):
            raise ValueError("Owner delivery requires an explicitly bound account")
        if self.owner_qq_id:
            self.onebot_owner_ids.add(self.owner_qq_id)
        if self.owner_qq_id and self.owner_qq_id == self.onebot_self_id:
            raise ValueError("OWNER_QQ_ID must differ from the bot's own QQ ID")
        if any(not re.fullmatch(r"[0-9]{1,20}", identity) for identity in self.bot_qq_ids):
            raise ValueError("BOT_QQ_IDS must contain numeric IDs as strings")
        if self.bot_qq_ids & {self.owner_qq_id, self.onebot_self_id}:
            raise ValueError("BOT_QQ_IDS must exclude OWNER_QQ_ID and the assistant itself")
        if (
            isinstance(self.bot_reply_threshold, bool)
            or not math.isfinite(self.bot_reply_threshold)
            or not (0.01 <= self.bot_reply_threshold <= 1.00)
        ):
            raise ValueError("bot_reply_threshold must be between 0.01 and 1.00")
        if len(self.bot_reply_thresholds) > 1000 or any(
            not re.fullmatch(r"[1-9][0-9]{0,19}", key)
            or isinstance(val, bool)
            or not math.isfinite(val)
            or not (0.01 <= val <= 1.00)
            for key, val in self.bot_reply_thresholds.items()
        ):
            raise ValueError("bot_reply_thresholds must map valid QQ IDs to 0.01..1.00")
        if set(self.bot_reply_thresholds) & {self.owner_qq_id, self.onebot_self_id}:
            raise ValueError("bot_reply_thresholds must exclude OWNER_QQ_ID and assistant itself")
        if self.chat_cached_input_usd_per_m > self.chat_input_usd_per_m:
            raise ValueError("cached input price must not exceed standard input price")
        if self.helium_cached_input_usd_per_m > self.helium_input_usd_per_m:
            raise ValueError("cached input price must not exceed standard input price")
        if self.send_delay_max < self.send_delay_min:
            raise ValueError("send_delay_max must be >= send_delay_min")
        if self.vertex_circuit_max_cooldown_seconds < self.vertex_circuit_base_cooldown_seconds:
            raise ValueError(
                "vertex_circuit_max_cooldown_seconds must be >= "
                "vertex_circuit_base_cooldown_seconds"
            )
        if self.onebot_enabled and self.onebot_mode != "http":
            if (
                not valid_token(self.onebot_ws_token)
                or len(self.onebot_ws_token.get_secret_value()) < 32
            ):
                raise ValueError("WebSocket requires OneBot and a >=32-character access token")
            ws = urlsplit(self.onebot_ws_url)
            if (
                ws.scheme not in {"ws", "wss"}
                or not ws.hostname
                or ws.username
                or ws.password
                or ws.query
                or ws.fragment
                or ws.path not in {"", "/"}
            ):
                raise ValueError("Use a universal OneBot WS URL without query credentials")
            if ws.scheme == "ws" and ws.hostname not in {"127.0.0.1", "localhost", "::1", "onebot"}:
                raise ValueError("Remote OneBot WS requires wss")
        if self.node_ws_enabled:
            if (
                not valid_token(self.node_ws_token)
                or len(self.node_ws_token.get_secret_value()) < 32
            ):
                raise ValueError("Node WebSocket requires a >=32-character access token")
            if self.node_ws_path == self.onebot_ws_path:
                raise ValueError("node_ws_path must differ from onebot_ws_path")
        if any(
            not re.fullmatch(r"[a-z][a-z0-9_]{0,47}:[A-Za-z0-9_-]{1,128}", key)
            for key in self.group_policies | dict.fromkeys(self.roaming_group_ids)
        ):
            raise ValueError("Group keys must use platform:group_id")
        if len(
            self.gemini_api_key.get_secret_value()
        ) < 8 or self.gemini_api_key.get_secret_value().startswith("REPLACE_"):
            raise ValueError("HAKIMI_GEMINI_API_KEY is required")
        if self.onebot_enabled:
            if not self.onebot_self_id or not self.onebot_owner_ids:
                raise ValueError("OneBot requires self_id and owner_ids")
            if self.onebot_webhook_enabled and not valid_token(self.onebot_secret):
                raise ValueError("OneBot webhook secret must contain at least 16 characters")
            if self.onebot_mode == "http" and not valid_token(self.onebot_access_token):
                raise ValueError("OneBot HTTP access token must contain at least 16 characters")
            ids = self.onebot_owner_ids | self.onebot_allowed_users | self.onebot_allowed_groups
            if any(not re.fullmatch(r"[0-9]{1,20}", identity) for identity in ids):
                raise ValueError("OneBot allowlists must contain numeric IDs as strings")
        if self.qq_enabled and (
            not self.qq_app_id or not self.qq_owner_ids or not valid_token(self.qq_app_secret)
        ):
            raise ValueError("QQ requires app_id, app_secret and owner_ids")
        u = urlsplit(self.onebot_api_base)
        if u.scheme not in {"http", "https"} or not u.hostname:
            raise ValueError("invalid OneBot API base")
        if u.username or u.password or u.query or u.fragment or u.path not in {"", "/"}:
            raise ValueError("OneBot API base must be an origin without credentials")
        if u.scheme == "http" and u.hostname not in {"localhost", "127.0.0.1", "::1", "onebot"}:
            raise ValueError(
                "remote OneBot APIs require HTTPS; 'onebot' is a private Docker service"
            )
        self._sync_self_secret_bucket()
        return self


_BILI_EXTERNAL_ALIASES = frozenset({"bilibili", "bilibili_surf"})


def is_external_plugin(settings: Settings | None, module_id: str) -> bool:
    """Return True when `module_id` matches `settings.external_plugins` (with Bili alias)."""
    if settings is None or not isinstance(module_id, str) or not module_id:
        return False
    raw = getattr(settings, "external_plugins", ()) or ()
    configured = {raw} if isinstance(raw, str) else set(raw)
    if module_id in _BILI_EXTERNAL_ALIASES:
        return bool(configured & _BILI_EXTERNAL_ALIASES)
    return module_id in configured
