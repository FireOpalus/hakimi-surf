"""Independent, server-owned limits for opt-in video-file analysis."""

import os
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

MAX_VIDEO_SECONDS = 15 * 60
MAX_AUDIO_SECONDS_MIN = 60
MAX_AUDIO_SECONDS_DEFAULT = 30 * 60
MAX_AUDIO_SECONDS_CAP = 60 * 60
WHISPER_MIN_SECONDS_MIN = 300
WHISPER_MIN_SECONDS_MAX = 3600
WHISPER_MAX_SECONDS_MIN = 900
WHISPER_MAX_SECONDS_DEFAULT = 3600
WHISPER_MAX_SECONDS_CAP = 7200
WhisperModelSize = Literal["small", "medium", "large-v3-turbo"]
VideoDailyLimit = Annotated[int, Field(ge=0, le=20)] | Literal["unlimited"]

_VALID_WHISPER_MODELS = frozenset({"small", "medium", "large-v3-turbo"})


def _read_optional_bool(settings, attr: str, env_name: str, default: bool) -> bool:
    val = getattr(settings, attr, None)
    if isinstance(val, bool):
        return val
    raw = os.environ.get(env_name, "").strip().lower()
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    return default


def _read_optional_int(
    settings,
    attr: str,
    env_name: str,
    default: int,
    *,
    lo: int,
    hi: int,
) -> int:
    val = getattr(settings, attr, None)
    if isinstance(val, int) and not isinstance(val, bool) and lo <= val <= hi:
        return val
    raw = os.environ.get(env_name, "").strip()
    if raw:
        try:
            parsed = int(raw)
        except ValueError:
            return default
        if lo <= parsed <= hi:
            return parsed
    return default


def _read_optional_whisper_model(
    settings, attr: str, env_name: str, default: WhisperModelSize
) -> WhisperModelSize:
    val = getattr(settings, attr, None)
    if isinstance(val, str) and val.strip() in _VALID_WHISPER_MODELS:
        return val.strip()  # type: ignore[return-value]
    raw = os.environ.get(env_name, "").strip().lower()
    if raw in _VALID_WHISPER_MODELS:
        return raw  # type: ignore[return-value]
    return default


class VideoWatchConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    enabled: bool = False
    max_seconds: int = Field(default=MAX_VIDEO_SECONDS, ge=30, le=MAX_VIDEO_SECONDS)
    daily_limit: VideoDailyLimit = 3
    prefer_nas_media: bool = True
    allow_long_audio_keyframes: bool = True
    max_audio_seconds: int = Field(
        default=MAX_AUDIO_SECONDS_DEFAULT,
        ge=MAX_AUDIO_SECONDS_MIN,
        le=MAX_AUDIO_SECONDS_CAP,
    )
    colab_whisper_enabled: bool = True
    whisper_min_seconds: int = Field(
        default=MAX_VIDEO_SECONDS,
        ge=WHISPER_MIN_SECONDS_MIN,
        le=WHISPER_MIN_SECONDS_MAX,
    )
    whisper_max_seconds: int = Field(
        default=WHISPER_MAX_SECONDS_DEFAULT,
        ge=WHISPER_MAX_SECONDS_MIN,
        le=WHISPER_MAX_SECONDS_CAP,
    )
    whisper_model: WhisperModelSize = "large-v3-turbo"

    @model_validator(mode="after")
    def _check_whisper_bounds(self) -> "VideoWatchConfig":
        if self.whisper_min_seconds > self.whisper_max_seconds:
            raise ValueError("whisper_min_seconds must not exceed whisper_max_seconds")
        return self

    @classmethod
    def from_settings(cls, settings):
        whisper_min = _read_optional_int(
            settings,
            "video_watch_whisper_min_seconds",
            "VIDEO_WATCH_WHISPER_MIN_SECONDS",
            MAX_VIDEO_SECONDS,
            lo=WHISPER_MIN_SECONDS_MIN,
            hi=WHISPER_MIN_SECONDS_MAX,
        )
        whisper_max = _read_optional_int(
            settings,
            "video_watch_whisper_max_seconds",
            "VIDEO_WATCH_WHISPER_MAX_SECONDS",
            WHISPER_MAX_SECONDS_DEFAULT,
            lo=WHISPER_MAX_SECONDS_MIN,
            hi=WHISPER_MAX_SECONDS_CAP,
        )
        if whisper_min > whisper_max:
            whisper_min = min(MAX_VIDEO_SECONDS, whisper_max)
        return cls(
            enabled=settings.enable_video_file_watch,
            max_seconds=settings.max_video_watch_seconds,
            daily_limit=settings.daily_video_watch_limit,
            colab_whisper_enabled=_read_optional_bool(
                settings,
                "video_watch_colab_whisper_enabled",
                "VIDEO_WATCH_COLAB_WHISPER_ENABLED",
                True,
            ),
            whisper_min_seconds=whisper_min,
            whisper_max_seconds=whisper_max,
            whisper_model=_read_optional_whisper_model(
                settings,
                "video_watch_whisper_model",
                "VIDEO_WATCH_WHISPER_MODEL",
                "large-v3-turbo",
            ),
        )
