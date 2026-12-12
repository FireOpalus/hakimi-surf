"""Resident system module for dual-track QQ/Bilibili video watching and Colab Whisper."""

from __future__ import annotations

import inspect
from typing import TYPE_CHECKING, Any

from ..song_drive import SongDriveStore
from ..video_watch import LOCAL_FAILURE_SQL, VideoWatch
from ..video_whisper import (
    WHISPER_ALLOWED_GPUS,
    WHISPER_DEFAULT_GPU,
    WHISPER_FALLBACK_GPUS,
    WHISPER_JOB_TYPE,
    WHISPER_TIMEOUT_SECONDS,
    on_whisper_job_completed,
    prepare_whisper_dispatch,
    validate_whisper_transcribe_payload,
    whisper_status_snapshot,
)
from . import SystemModule

if TYPE_CHECKING:
    from ..modules import ModuleRegistry
    from . import SystemResources


def _filter_supported_kwargs(fn: Any, kwargs: dict[str, Any]) -> dict[str, Any]:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return kwargs
    params = sig.parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return kwargs
    return {
        key: value
        for key, value in kwargs.items()
        if key in params
        and params[key].kind
        in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    }


class Module(SystemModule):
    module_id = "video_watch"
    display_name = "双轨看片引擎"
    description = (
        "协调跨 QQ 与 B 站字幕优先、受限原片下载、境内关键帧拼图兜底、每日配额控制，"
        "以及 >15 分钟无字幕长视频的 Colab Whisper 异步转写与回流。"
    )
    requires = ("colab_compute", "event_ledger")
    admin_panel = "bili-account"

    def __init__(self, resources: SystemResources, registry: ModuleRegistry) -> None:
        super().__init__(resources, registry)
        self._registry = registry
        self._hook_registered = False
        self._standalone_drive: SongDriveStore | None = None
        existing = getattr(resources.service, "video_watch", None)
        self.watch = (
            existing
            if isinstance(existing, VideoWatch)
            else VideoWatch(
                resources.service,
                settings=resources.settings,
                store=resources.store,
            )
        )

    def _target(self) -> VideoWatch:
        current = getattr(self.resources.service, "video_watch", None)
        return current if isinstance(current, VideoWatch) else self.watch

    @property
    def colab_compute(self) -> Any | None:
        """Optional handle to ColabComputeHub for long-video Whisper transcription."""
        systems = getattr(self._registry, "systems", None)
        if isinstance(systems, dict):
            colab_mod = systems.get("colab_compute")
            compute = getattr(colab_mod, "compute", None)
            if compute is not None:
                return compute
        return getattr(self.resources.service, "colab_compute", None)

    @property
    def song_drive(self) -> Any | None:
        """Resolve SongDriveStore via song_studio, service override, or standalone fallback."""
        svc_drive = getattr(self.resources.service, "song_drive", None)
        if svc_drive is not None:
            return svc_drive
        systems = getattr(self._registry, "systems", None)
        if isinstance(systems, dict):
            song_mod = systems.get("song_studio")
            drive = getattr(song_mod, "drive", None)
            if drive is not None:
                return drive
        if self._standalone_drive is None:
            self._standalone_drive = SongDriveStore(self.resources.settings, self.resources.store)
        return self._standalone_drive

    def colab_available(self) -> bool:
        """Return whether an optional Colab compute backend is registered and configured."""
        compute = self.colab_compute
        if compute is None:
            return False
        configured_fn = getattr(compute, "configured", None)
        if callable(configured_fn):
            try:
                return bool(configured_fn())
            except Exception:
                return False
        return True

    async def _prepare_whisper_dispatch(self, job: dict[str, Any]) -> dict[str, Any]:
        return await prepare_whisper_dispatch(self.song_drive, job)

    async def _on_whisper_completed(self, job: dict[str, Any]) -> None:
        await on_whisper_job_completed(self._target(), self.song_drive, job)

    async def initialize(self) -> None:
        await self._target().initialize()
        compute = self.colab_compute
        if not self._hook_registered and compute is not None:
            register_fn = getattr(compute, "register_job_type", None)
            if callable(register_fn):
                register_fn(
                    WHISPER_JOB_TYPE,
                    **_filter_supported_kwargs(
                        register_fn,
                        {
                            "validator": validate_whisper_transcribe_payload,
                            "pre_dispatch": self._prepare_whisper_dispatch,
                            "on_complete": self._on_whisper_completed,
                            "owner_module": self.module_id,
                            "default_gpu": WHISPER_DEFAULT_GPU,
                            "fallback_gpus": WHISPER_FALLBACK_GPUS,
                            "allowed_gpus": WHISPER_ALLOWED_GPUS,
                            "timeout_seconds": WHISPER_TIMEOUT_SECONDS,
                        },
                    ),
                )
                self._hook_registered = True
            elif callable(getattr(compute, "register_completion_hook", None)):
                compute.register_completion_hook(WHISPER_JOB_TYPE, self._on_whisper_completed)
                self._hook_registered = True

    async def _readonly_snapshot(self, watch: VideoWatch) -> dict[str, Any]:
        """Read-only status fallback before initialize() so status() never mutates storage."""
        used = 0
        pending = 0
        whisper_pending = 0
        store = getattr(watch, "store", None)
        if store is not None and getattr(store, "db", None) is not None:
            async with store.lock:
                tables = {
                    row[0]
                    for row in await store.all(
                        "SELECT name FROM sqlite_master WHERE type='table' "
                        "AND name IN ('video_watch_attempts', 'gemini_video_files', "
                        "'video_whisper_tasks')"
                    )
                }
                if "video_watch_attempts" in tables:
                    used_row = await store.one(
                        "SELECT COUNT(*) FROM video_watch_attempts "
                        f"WHERE day=? AND {LOCAL_FAILURE_SQL}",
                        (watch.day(),),
                    )
                    if used_row:
                        used = int(used_row[0] or 0)
                if "gemini_video_files" in tables:
                    pending_row = await store.one("SELECT COUNT(*) FROM gemini_video_files")
                    if pending_row:
                        pending = int(pending_row[0] or 0)
            if "video_whisper_tasks" in tables:
                whisper_pending, _ = await whisper_status_snapshot(store)
        cfg = watch.config
        return {
            "config": cfg.model_dump(),
            "source": "sqlite" if watch.overridden else "env",
            "attempts_today": used,
            "remaining_today": (
                None if cfg.daily_limit == "unlimited" else max(0, cfg.daily_limit - used)
            ),
            "remote_cleanup_pending": pending,
            "whisper_pending_count": whisper_pending,
        }

    async def status(self) -> dict[str, Any]:
        watch = self._target()
        store = getattr(watch, "store", None)
        if watch.initialized and store is not None and getattr(store, "db", None) is not None:
            raw = await watch.status()
        else:
            raw = await self._readonly_snapshot(watch)

        cfg = (
            raw.get("config") if isinstance(raw.get("config"), dict) else watch.config.model_dump()
        )
        enabled = bool(cfg.get("enabled", False))
        daily_limit = cfg.get("daily_limit", watch.config.daily_limit)
        max_seconds = cfg.get("max_seconds", watch.config.max_seconds)
        colab_whisper_enabled = bool(
            cfg.get("colab_whisper_enabled", watch.config.colab_whisper_enabled)
        )
        whisper_model = str(cfg.get("whisper_model", watch.config.whisper_model))
        whisper_max_seconds = int(cfg.get("whisper_max_seconds", watch.config.whisper_max_seconds))
        attempts_today = int(raw.get("attempts_today", 0) or 0)
        remaining_today = raw.get("remaining_today")
        remote_cleanup_pending = int(raw.get("remote_cleanup_pending", 0) or 0)
        whisper_pending_count = int(raw.get("whisper_pending_count", 0) or 0)
        colab_avail = self.colab_available()

        if not enabled:
            state = "disabled"
            parts = ["原片看片未开启（仅字幕与热评摘要）"]
            if remote_cleanup_pending:
                parts.append(f"待清理远端文件 {remote_cleanup_pending}")
            if colab_avail:
                parts.append("Colab 转写就绪")
            if whisper_pending_count:
                parts.append(f"转写排队 {whisper_pending_count}")
            detail = " · ".join(parts)
        else:
            state = "ready"
            quota_text = (
                f"今日已用 {attempts_today} 次（不限）"
                if daily_limit == "unlimited"
                else f"今日 {attempts_today}/{daily_limit}（剩余 {remaining_today}）"
            )
            parts = [f"已开启 · {quota_text}", f"单片上限 {max_seconds}s"]
            if remote_cleanup_pending:
                parts.append(f"待清理远端文件 {remote_cleanup_pending}")
            if colab_avail and colab_whisper_enabled:
                parts.append("Colab 转写就绪")
            if whisper_pending_count:
                parts.append(f"转写排队 {whisper_pending_count}")
            detail = " · ".join(parts)

        result: dict[str, Any] = {
            "state": state,
            "detail": detail,
            "enabled": enabled,
            "initialized": bool(watch.initialized),
            "source": raw.get("source", "sqlite" if watch.overridden else "env"),
            "daily_limit": daily_limit,
            "max_seconds": max_seconds,
            "attempts_today": attempts_today,
            "remaining_today": remaining_today,
            "remote_cleanup_pending": remote_cleanup_pending,
            "busy": bool(watch.video_lock.locked()),
            "colab_registered": self.colab_compute is not None,
            "colab_available": colab_avail,
            "colab_whisper_enabled": colab_whisper_enabled,
            "whisper_model": whisper_model,
            "whisper_max_seconds": whisper_max_seconds,
            "whisper_pending_count": whisper_pending_count,
        }
        if remote_cleanup_pending >= 3:
            result["last_error"] = "cleanup_pending"
        return result
