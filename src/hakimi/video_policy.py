"""Independent, server-owned limits for opt-in video-file analysis."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

MAX_VIDEO_SECONDS = 15 * 60
MAX_AUDIO_SECONDS_MIN = 60
MAX_AUDIO_SECONDS_DEFAULT = 30 * 60
MAX_AUDIO_SECONDS_CAP = 60 * 60
VideoDailyLimit = Annotated[int, Field(ge=0, le=20)] | Literal["unlimited"]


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

    @classmethod
    def from_settings(cls, settings):
        return cls(
            enabled=settings.enable_video_file_watch,
            max_seconds=settings.max_video_watch_seconds,
            daily_limit=settings.daily_video_watch_limit,
        )
