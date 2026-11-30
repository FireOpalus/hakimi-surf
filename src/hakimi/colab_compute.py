"""Loopback-isolated Google Colab generic GPU compute scheduler."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from .colab_analytics import (
    _ACCELERATION_SAMPLE_LIMIT,
    _DEFAULT_WARM_ALLOWED_GPUS,
    _accumulate_acceleration,
    _default_warm_pool,
    _first_present,
    _normalize_warm_pool,
    _normalize_warm_sessions,
    _safe_float,
    _safe_int,
    assemble_analytics,
    build_status_summary,
    live_warm_sessions,
    query_analytics_base,
    query_today_usage,
    untracked_sessions,
)
from .config import Settings
from .security import Rejected, configured_secrets
from .sqlite_ddl import exec_ddl_statements
from .store import Store

log = logging.getLogger("hakimi")

GpuType = Literal["H100", "A100", "G4", "L4", "T4"]
VALID_GPUS: tuple[GpuType, ...] = ("H100", "A100", "G4", "L4", "T4")
MAX_QUEUED_JOBS = 20

_CONFIG_KEY = "colab_compute_config"
_VAULT_CFG_CTX = "admin:colab_compute_config"
_JOB_ID_RE = re.compile(r"^[a-f0-9]{16,64}$")
_JOB_TYPE_RE = re.compile(r"^[a-z][a-z0-9_]{1,31}$")
_OAUTH_TOKEN_RE = re.compile(r"(?:ya29\.[A-Za-z0-9._-]+|1//[A-Za-z0-9._-]+)")
_BEARER_TOKEN_RE = re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}")
_WORKER_400_DETAIL_CODES = frozenset(
    {
        "colab_invalid_job",
        "drive_context_required",
        "colab_drive_not_configured",
        "song_source_required",
    }
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS colab_jobs (
  id TEXT PRIMARY KEY,
  job_type TEXT NOT NULL,
  status TEXT NOT NULL,
  requester TEXT NOT NULL DEFAULT 'owner',
  preferred_gpu TEXT NOT NULL DEFAULT 'L4',
  fallback_gpus TEXT,
  assigned_gpu TEXT,
  payload BLOB NOT NULL,
  result BLOB,
  error_code TEXT,
  error TEXT,
  cu_used REAL NOT NULL DEFAULT 0.0,
  created_at REAL NOT NULL,
  started_at REAL,
  finished_at REAL,
  updated_at REAL NOT NULL,
  day TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_colab_jobs_status ON colab_jobs(status, created_at);
CREATE INDEX IF NOT EXISTS idx_colab_jobs_day ON colab_jobs(day, created_at);
"""

__all__ = [
    "ColabComputeHub",
    "ColabConfig",
    "GpuType",
    "MAX_QUEUED_JOBS",
    "SCHEMA",
    "VALID_GPUS",
    "_ACCELERATION_SAMPLE_LIMIT",
    "_DEFAULT_WARM_ALLOWED_GPUS",
    "_accumulate_acceleration",
    "_default_warm_pool",
    "_first_present",
    "_normalize_warm_pool",
    "_normalize_warm_sessions",
    "_safe_float",
    "_safe_int",
]


def _reject_bool_num(value: Any, *, name: str) -> Any:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be numeric, not bool")
    return value


class ColabConfig(BaseModel):
    """Runtime-configurable global Colab operational guardrails."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    job_timeout_seconds: int = Field(default=1800, ge=120, le=7200)
    auto_terminate_orphan_minutes: int = Field(default=20, ge=5, le=120)

    @field_validator("enabled", mode="before")
    @classmethod
    def _check_enabled(cls, value: Any) -> bool:
        if not isinstance(value, bool):
            raise ValueError("enabled must be a boolean")
        return value

    @field_validator(
        "job_timeout_seconds",
        "auto_terminate_orphan_minutes",
        mode="before",
    )
    @classmethod
    def _check_int_not_bool(cls, value: Any, info: Any) -> Any:
        return _reject_bool_num(value, name=str(info.field_name))


@dataclass(frozen=True)
class _RegisteredJobSpec:
    job_type: str
    validator: Callable[[dict[str, Any]], dict[str, Any]]
    pre_dispatch: Callable[[dict[str, Any]], Awaitable[dict[str, Any] | None]] | None = None
    owner_module: str = ""
    default_gpu: GpuType = "L4"
    fallback_gpus: tuple[GpuType, ...] = ()
    allowed_gpus: tuple[GpuType, ...] = VALID_GPUS
    timeout_seconds: int | None = None


def _normalize_allowed_gpus(
    allowed_gpus: tuple[GpuType, ...] | list[GpuType] | frozenset[GpuType] | set[GpuType] | None,
) -> tuple[GpuType, ...]:
    if allowed_gpus is None:
        return VALID_GPUS
    if not isinstance(allowed_gpus, (tuple, list, set, frozenset)):
        raise ValueError("allowed_gpus must be a tuple, list, or set of valid GPUs")
    if isinstance(allowed_gpus, (set, frozenset)):
        for item in allowed_gpus:
            if not isinstance(item, str) or item not in VALID_GPUS:
                raise ValueError(f"Invalid GPU in allowed_gpus: {item!r}")
        clean_allowed = tuple(g for g in VALID_GPUS if g in allowed_gpus)
    else:
        dedup: list[GpuType] = []
        for item in allowed_gpus:
            if not isinstance(item, str) or item not in VALID_GPUS:
                raise ValueError(f"Invalid GPU in allowed_gpus: {item!r}")
            if item not in dedup:
                dedup.append(item)  # type: ignore[arg-type]
        clean_allowed = tuple(dedup)
    if not clean_allowed:
        raise ValueError("allowed_gpus must not be empty")
    return clean_allowed


def _normalize_fallback_gpus(
    fallback_gpus: tuple[GpuType, ...] | list[GpuType],
    *,
    default_gpu: GpuType,
    allowed_gpus: tuple[GpuType, ...],
) -> tuple[GpuType, ...]:
    if not isinstance(fallback_gpus, (tuple, list)):
        raise ValueError("fallback_gpus must be a tuple or list of valid GPUs")
    clean: list[GpuType] = []
    for item in fallback_gpus:
        if not isinstance(item, str) or item not in VALID_GPUS:
            raise ValueError(f"Invalid GPU in fallback_gpus: {item!r}")
        if item not in allowed_gpus:
            raise ValueError(f"fallback GPU {item!r} must be in allowed_gpus")
        if item != default_gpu and item not in clean:
            clean.append(item)  # type: ignore[arg-type]
    return tuple(clean)


def _extract_worker_400_code(resp: httpx.Response) -> str:
    try:
        err_data = resp.json()
    except ValueError:
        return "colab_invalid_job"
    if isinstance(err_data, dict):
        detail = str(err_data.get("detail") or "").strip()
        if detail in _WORKER_400_DETAIL_CODES:
            return detail
    return "colab_invalid_job"


class ColabComputeHub:
    """Thin in-process coordinator communicating with `scripts/colab_worker.py` via HTTP."""

    def __init__(
        self,
        settings: Settings,
        store: Store,
        service: Any,
        *,
        http: httpx.AsyncClient | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.s = settings
        self.store = store
        self.service = service
        self._injected_http = http
        self._owned_http: httpx.AsyncClient | None = None
        self._clock = clock
        self._init_lock = asyncio.Lock()
        self._op_lock = asyncio.Lock()
        self._sched_lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self.initialized = False
        self._closed = False
        self._overridden = False
        self.config = self._default_config()
        self._job_types: dict[str, _RegisteredJobSpec] = {}
        self._hooks: dict[str, list[Callable[[dict[str, Any]], Awaitable[None]]]] = {}
        self._in_flight_dispatch_ids: set[str] = set()
        self._dispatch_backoff_until: dict[str, float] = {}
        self._dispatch_backoff_attempts: dict[str, int] = {}

        # Non-blocking cached operational summary for SystemModule.status()
        self._active_jobs = 0
        self._queued_jobs = 0
        self._last_cu_balance: float | None = None
        self._last_error: str | None = None
        self._worker_reachable = False
        self._last_status_poll_at = 0.0
        self._last_status_failed_at = 0.0
        self._last_worker_status: dict[str, Any] | None = None
        self._last_worker_status_ok = False
        self._status_poll_seq = 0
        self._status_applied_seq = 0
        self._status_refresh_task: asyncio.Task[dict[str, Any]] | None = None
        self._status_cache_ttl_seconds: float = 60.0
        self._status_error_cooldown_seconds: float = 15.0
        self._orphan_seen_since: float | None = None
        self._last_warm_sessions: list[dict[str, Any]] = []
        self._last_warm_pool: dict[str, Any] = _default_warm_pool()
        self._analytics_cache: tuple[str, dict[str, Any]] | None = None
        self._analytics_version: int = 0

    def _invalidate_analytics_cache(self) -> None:
        self._analytics_cache = None
        self._analytics_version += 1

    def _default_config(self) -> ColabConfig:
        return ColabConfig()

    def register_job_type(
        self,
        job_type: str,
        *,
        validator: Callable[[dict[str, Any]], dict[str, Any]],
        pre_dispatch: Callable[[dict[str, Any]], Awaitable[dict[str, Any] | None]] | None = None,
        on_complete: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
        owner_module: str = "",
        default_gpu: GpuType = "L4",
        fallback_gpus: tuple[GpuType, ...] | list[GpuType] = (),
        allowed_gpus: (
            tuple[GpuType, ...] | list[GpuType] | frozenset[GpuType] | set[GpuType] | None
        ) = None,
        timeout_seconds: int | None = None,
    ) -> None:
        """Register a whitelisted GPU job type with policy, validator, and lifecycle callbacks."""
        if not isinstance(job_type, str) or not _JOB_TYPE_RE.fullmatch(job_type):
            raise ValueError(f"Invalid Colab job_type: {job_type!r}")
        if not callable(validator):
            raise TypeError("validator must be callable")
        if pre_dispatch is not None and not callable(pre_dispatch):
            raise TypeError("pre_dispatch must be callable or None")
        if on_complete is not None and not callable(on_complete):
            raise TypeError("on_complete must be callable or None")
        if not isinstance(owner_module, str):
            raise TypeError("owner_module must be a string")
        if not isinstance(default_gpu, str) or default_gpu not in VALID_GPUS:
            raise ValueError(f"Invalid default_gpu: {default_gpu!r}")

        clean_allowed = _normalize_allowed_gpus(allowed_gpus)
        if default_gpu not in clean_allowed:
            raise ValueError(f"default_gpu {default_gpu!r} must be in allowed_gpus")
        clean_fallbacks = _normalize_fallback_gpus(
            fallback_gpus, default_gpu=default_gpu, allowed_gpus=clean_allowed
        )

        clean_timeout: int | None = None
        if timeout_seconds is not None:
            if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, int):
                raise ValueError("timeout_seconds must be an integer, not bool")
            if not (120 <= timeout_seconds <= 7200):
                raise ValueError("timeout_seconds must be between 120 and 7200")
            clean_timeout = timeout_seconds

        self._job_types[job_type] = _RegisteredJobSpec(
            job_type=job_type,
            validator=validator,
            pre_dispatch=pre_dispatch,
            owner_module=owner_module.strip()[:64],
            default_gpu=default_gpu,
            fallback_gpus=clean_fallbacks,
            allowed_gpus=clean_allowed,
            timeout_seconds=clean_timeout,
        )
        if on_complete is not None:
            self.register_completion_hook(job_type, on_complete)

    def _spec_to_dict(self, spec: _RegisteredJobSpec) -> dict[str, Any]:
        return {
            "job_type": spec.job_type,
            "owner_module": spec.owner_module,
            "default_gpu": spec.default_gpu,
            "fallback_gpus": list(spec.fallback_gpus),
            "allowed_gpus": list(spec.allowed_gpus),
            "timeout_seconds": (
                spec.timeout_seconds
                if spec.timeout_seconds is not None
                else self.config.job_timeout_seconds
            ),
        }

    def job_type_specs(self) -> list[dict[str, Any]]:
        return [self._spec_to_dict(self._job_types[name]) for name in sorted(self._job_types)]

    def get_job_type_spec(self, job_type: str) -> dict[str, Any] | None:
        if not isinstance(job_type, str):
            return None
        spec = self._job_types.get(job_type)
        return self._spec_to_dict(spec) if spec is not None else None

    def _effective_timeout(self, job_type: str) -> int:
        spec = self._job_types.get(job_type)
        if spec is not None and spec.timeout_seconds is not None:
            return spec.timeout_seconds
        return self.config.job_timeout_seconds

    def is_registered_job_type(self, job_type: str) -> bool:
        return isinstance(job_type, str) and job_type in self._job_types

    def registered_job_types(self) -> tuple[str, ...]:
        return tuple(sorted(self._job_types))

    def _worker_url(self) -> str:
        return str(getattr(self.s, "colab_worker_url", "") or "").strip().rstrip("/")

    def _worker_token(self) -> str:
        raw = getattr(self.s, "colab_worker_token", "")
        if hasattr(raw, "get_secret_value"):
            return str(raw.get_secret_value() or "").strip()
        return str(raw or "").strip()

    def configured(self) -> bool:
        return bool(self._worker_url() and self._worker_token())

    def _local_day(self, ts: float | None = None) -> str:
        now = self._clock() if ts is None else ts
        return datetime.fromtimestamp(now, ZoneInfo(self.s.bot_timezone)).date().isoformat()

    def _scrub(self, text: Any) -> str:
        out = " ".join(str(text or "").split())
        out = _OAUTH_TOKEN_RE.sub("[REDACTED]", out)
        out = _BEARER_TOKEN_RE.sub(r"\1[REDACTED]", out)
        secrets = list(configured_secrets(self.s))
        tok = self._worker_token()
        if tok:
            secrets.append(tok)
        for sec in sorted({s for s in secrets if s and len(s) >= 6}, key=len, reverse=True):
            out = out.replace(sec, "[REDACTED]")
        return out[:220]

    async def _http(self) -> httpx.AsyncClient:
        if self._injected_http is not None:
            return self._injected_http
        if self._owned_http is None or self._owned_http.is_closed:
            self._owned_http = httpx.AsyncClient(
                timeout=httpx.Timeout(10.0),
                trust_env=False,
                follow_redirects=False,
            )
        return self._owned_http

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        content: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout_sec: float = 8.0,
    ) -> httpx.Response:
        if not self.configured():
            raise Rejected("colab_unconfigured")
        client = await self._http()
        url = f"{self._worker_url()}{path}"
        req_headers = {"Authorization": f"Bearer {self._worker_token()}"}
        if headers:
            req_headers.update(headers)
        try:
            return await client.request(
                method,
                url,
                headers=req_headers,
                json=json_body,
                content=content,
                timeout=httpx.Timeout(timeout_sec),
            )
        except (httpx.HTTPError, TimeoutError, OSError) as exc:
            self._worker_reachable = False
            self._last_error = self._scrub(type(exc).__name__)
            raise Rejected("colab_worker_unavailable") from None

    async def initialize(self) -> None:
        async with self._init_lock:
            if self.initialized:
                return
            async with self.store.transaction():
                await exec_ddl_statements(self.store.db, SCHEMA)
                cols = {
                    str(r["name"]) for r in await self.store.all("PRAGMA table_info(colab_jobs)")
                }
                if "fallback_gpus" not in cols:
                    await self.store.db.execute(
                        "ALTER TABLE colab_jobs ADD COLUMN fallback_gpus TEXT"
                    )
                row = await self.store.one(
                    "SELECT payload FROM admin_config WHERE key=?", (_CONFIG_KEY,)
                )
            default_cfg = self._default_config()
            if row and row[0]:
                try:
                    raw = self.store.vault.open(_VAULT_CFG_CTX, row[0])
                    if isinstance(raw, dict):
                        cleaned_raw = {
                            k: v for k, v in raw.items() if k in ColabConfig.model_fields
                        }
                        merged = {**default_cfg.model_dump(mode="json"), **cleaned_raw}
                        self.config = ColabConfig.model_validate(merged)
                        self._overridden = True
                    else:
                        self.config = default_cfg
                        self._overridden = False
                except Exception:
                    self.config = default_cfg
                    self._overridden = False
            else:
                self.config = default_cfg
                self._overridden = False
            await self._refresh_cached_counts()
            self.initialized = True

    async def _refresh_cached_counts(self) -> None:
        self._invalidate_analytics_cache()
        async with self.store.lock:
            row_active = await self.store.one(
                "SELECT COUNT(*) FROM colab_jobs WHERE status IN ('running', 'dispatching')"
            )
            row_queued = await self.store.one(
                "SELECT COUNT(*) FROM colab_jobs WHERE status='queued'"
            )
        self._active_jobs = int(row_active[0]) if row_active else 0
        self._queued_jobs = int(row_queued[0]) if row_queued else 0

    def _seal_blob(self, job_id: str, kind: str, data: dict[str, Any] | None) -> bytes | None:
        if data is None:
            return None
        return self.store.vault.seal(f"colab:{kind}:{job_id}", data)

    def _open_blob(self, job_id: str, kind: str, blob: bytes | None) -> dict[str, Any] | None:
        if not blob:
            return None
        try:
            opened = self.store.vault.open(f"colab:{kind}:{job_id}", blob)
            return opened if isinstance(opened, dict) else None
        except Exception:
            return None

    def _decode_row_fallbacks(
        self,
        raw_fallbacks: Any,
        *,
        job_type: str,
        preferred_gpu: str,
    ) -> list[str]:
        spec = self._job_types.get(job_type)
        if raw_fallbacks is None:
            if spec is None:
                return []
            out: list[str] = []
            for candidate in (spec.default_gpu, *spec.fallback_gpus):
                if candidate != preferred_gpu and candidate not in out:
                    out.append(candidate)
            return out
        parsed: Any = raw_fallbacks
        if isinstance(raw_fallbacks, (bytes, bytearray)):
            try:
                parsed = json.loads(raw_fallbacks.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                parsed = None
        elif isinstance(raw_fallbacks, str):
            try:
                parsed = json.loads(raw_fallbacks)
            except ValueError:
                parsed = None
        if not isinstance(parsed, list):
            return []
        allowed = spec.allowed_gpus if spec is not None else VALID_GPUS
        out = []
        for item in parsed:
            if (
                isinstance(item, str)
                and item in VALID_GPUS
                and item in allowed
                and item != preferred_gpu
                and item not in out
            ):
                out.append(item)
        return out

    def _row_to_job(self, row: Any) -> dict[str, Any]:
        job_id = str(row["id"])
        job_type = str(row["job_type"])
        preferred_gpu = str(row["preferred_gpu"])
        raw_fb = row["fallback_gpus"] if "fallback_gpus" in row.keys() else None
        payload = self._open_blob(job_id, "payload", row["payload"]) or {}
        result = self._open_blob(job_id, "result", row["result"])
        return {
            "id": job_id,
            "job_type": job_type,
            "status": str(row["status"]),
            "requester": str(row["requester"]),
            "preferred_gpu": preferred_gpu,
            "fallback_gpus": self._decode_row_fallbacks(
                raw_fb, job_type=job_type, preferred_gpu=preferred_gpu
            ),
            "assigned_gpu": row["assigned_gpu"],
            "payload": payload,
            "result": result,
            "error_code": row["error_code"],
            "error": row["error"],
            "cu_used": float(row["cu_used"] or 0.0),
            "created_at": float(row["created_at"]),
            "started_at": float(row["started_at"]) if row["started_at"] is not None else None,
            "finished_at": float(row["finished_at"]) if row["finished_at"] is not None else None,
            "updated_at": float(row["updated_at"]),
        }

    def _live_warm_sessions(self, now: float | None = None) -> list[dict[str, Any]]:
        current = self._clock() if now is None else now
        return live_warm_sessions(self._last_warm_sessions, now=current)

    async def status_summary(self) -> dict[str, Any]:
        """Return fast, non-blocking cached status summary without performing HTTP requests."""
        if not self.initialized:
            await self.initialize()
        is_cfg = self.configured()
        warm_sessions = self._live_warm_sessions() if is_cfg else []
        return build_status_summary(
            configured=is_cfg,
            enabled=self.config.enabled,
            active_jobs=self._active_jobs,
            queued_jobs=self._queued_jobs,
            last_cu_balance=self._last_cu_balance,
            last_error=self._last_error,
            warm_sessions=warm_sessions,
        )

    @staticmethod
    def _unconfigured_worker_status() -> dict[str, Any]:
        return {
            "reachable": False,
            "compute_units": None,
            "active_sessions": 0,
            "untracked_active_sessions": 0,
            "running_job_id": None,
            "warm_sessions": [],
            "supported_job_types": [],
            "error": "colab_unconfigured",
        }

    def _copy_worker_status(
        self,
        raw: dict[str, Any],
        *,
        now: float | None = None,
        refresh_warm_ttl: bool = False,
    ) -> dict[str, Any]:
        copy = dict(raw)
        if refresh_warm_ttl:
            live_warm = self._live_warm_sessions(now=now)
            copy["warm_sessions"] = [dict(item) for item in live_warm]
        else:
            copy["warm_sessions"] = [
                dict(item) for item in (raw.get("warm_sessions") or ()) if isinstance(item, dict)
            ]
        copy["supported_job_types"] = list(raw.get("supported_job_types") or ())
        return copy

    def _clear_cached_worker_sessions(self, *, bump_seq: bool = False) -> None:
        self._last_warm_sessions = []
        self._last_warm_pool = {**self._last_warm_pool, "active_count": 0}
        if bump_seq:
            self._status_poll_seq += 1
            self._status_applied_seq = self._status_poll_seq
        if isinstance(self._last_worker_status, dict):
            self._last_worker_status = {
                **self._last_worker_status,
                "active_sessions": 0,
                "untracked_active_sessions": 0,
                "running_job_id": None,
                "warm_sessions": [],
            }

    def _record_worker_poll_failure(
        self, err: str, *, poll_seq: int | None = None
    ) -> dict[str, Any]:
        now = self._clock()
        result = {
            "reachable": False,
            "compute_units": self._last_cu_balance,
            "active_sessions": 0,
            "untracked_active_sessions": 0,
            "running_job_id": None,
            "warm_sessions": [],
            "supported_job_types": [],
            "error": err,
        }
        if poll_seq is None or poll_seq > self._status_applied_seq:
            had_prev = self._last_worker_status is not None
            prev_types = (
                list(self._last_worker_status.get("supported_job_types") or ())
                if isinstance(self._last_worker_status, dict)
                else []
            )
            self._worker_reachable = False
            self._last_error = err
            self._last_warm_sessions = []
            self._last_warm_pool = {**self._last_warm_pool, "active_count": 0}
            self._last_worker_status = {
                **result,
                "supported_job_types": prev_types,
                "stale": had_prev,
            }
            self._last_worker_status_ok = False
            self._last_status_failed_at = now
            if poll_seq is not None:
                self._status_applied_seq = poll_seq
        return result

    def _cold_start_worker_placeholder(self, now: float) -> dict[str, Any]:
        warm = self._live_warm_sessions(now=now)
        return {
            "reachable": None,
            "compute_units": self._last_cu_balance,
            "active_sessions": len(warm),
            "untracked_active_sessions": 0,
            "running_job_id": None,
            "warm_sessions": [dict(item) for item in warm],
            "supported_job_types": list(self.registered_job_types()),
            "error": self._last_error,
            "refreshing": True,
        }

    def _schedule_worker_status_refresh(self) -> bool:
        """Start a deduplicated background poll of Colab worker status without blocking callers."""
        if self._closed or not self.configured():
            return False
        existing = self._status_refresh_task
        if existing is not None and not existing.done():
            return True

        async def _runner() -> dict[str, Any]:
            try:
                return await self._poll_worker_status()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                err = self._scrub(type(exc).__name__)
                self._last_error = err
                return self._record_worker_poll_failure(err)

        task = asyncio.create_task(_runner(), name="colab-worker-status-refresh")
        self._status_refresh_task = task

        def _cleanup(done: asyncio.Task[dict[str, Any]]) -> None:
            if self._status_refresh_task is done:
                self._status_refresh_task = None
            if not done.cancelled():
                with contextlib.suppress(Exception):
                    done.exception()

        task.add_done_callback(_cleanup)
        return True

    async def _poll_worker_status(self) -> dict[str, Any]:
        if not self.configured():
            self._last_warm_sessions = []
            self._last_warm_pool = _default_warm_pool()
            self._last_worker_status = None
            self._last_worker_status_ok = False
            return self._unconfigured_worker_status()
        self._status_poll_seq += 1
        poll_seq = self._status_poll_seq
        try:
            resp = await self._request("GET", "/v1/status", timeout_sec=5.0)
            if resp.status_code != 200:
                return self._record_worker_poll_failure(
                    f"worker_http_{resp.status_code}", poll_seq=poll_seq
                )
            data = resp.json()
            if not isinstance(data, dict):
                data = {}
            now = self._clock()
            reachable = bool(data.get("reachable", True))
            cu = data.get("compute_units")
            has_cu = isinstance(cu, (int, float)) and not isinstance(cu, bool)
            raw_err = data.get("error")
            clean_err = self._scrub(raw_err) if raw_err else None
            warm_sessions = _normalize_warm_sessions(data.get("warm_sessions"), now=now)
            warm_pool = _normalize_warm_pool(data.get("warm_pool"), active_count=len(warm_sessions))
            raw_types = data.get("supported_job_types")
            supported_types: list[str] = []
            if isinstance(raw_types, (list, tuple)):
                for item in raw_types:
                    cleaned = str(item or "").strip()
                    if _JOB_TYPE_RE.fullmatch(cleaned) and cleaned not in supported_types:
                        supported_types.append(cleaned)
            active_sessions = max(0, _safe_int(data.get("active_sessions"), 0))
            if (
                "untracked_active_sessions" in data
                and data.get("untracked_active_sessions") is not None
            ):
                untracked_active = max(0, _safe_int(data.get("untracked_active_sessions"), 0))
            else:
                untracked_active = max(0, active_sessions - len(warm_sessions))
            result = {
                "reachable": reachable,
                "compute_units": float(cu) if has_cu else None,
                "active_sessions": active_sessions,
                "untracked_active_sessions": untracked_active,
                "running_job_id": data.get("running_job_id"),
                "warm_sessions": [dict(item) for item in warm_sessions],
                "supported_job_types": supported_types,
                "error": clean_err,
            }
            if poll_seq > self._status_applied_seq:
                if has_cu:
                    self._last_cu_balance = float(cu)
                self._worker_reachable = reachable
                self._last_error = clean_err
                self._last_status_poll_at = now
                self._last_warm_sessions = warm_sessions
                self._last_warm_pool = warm_pool
                cached_snapshot = self._copy_worker_status(result)
                if not reachable:
                    if not has_cu and self._last_cu_balance is not None:
                        cached_snapshot["compute_units"] = self._last_cu_balance
                        cached_snapshot["stale"] = True
                    self._last_status_failed_at = now
                self._last_worker_status = cached_snapshot
                self._last_worker_status_ok = reachable
                self._status_applied_seq = poll_seq
            return result
        except Rejected as exc:
            return self._record_worker_poll_failure(str(exc), poll_seq=poll_seq)
        except Exception as exc:
            return self._record_worker_poll_failure(
                self._scrub(type(exc).__name__), poll_seq=poll_seq
            )

    async def _today_usage(self) -> dict[str, Any]:
        return await query_today_usage(self.store, day=self._local_day())

    async def _compute_analytics(
        self,
        warm_sessions: list[dict[str, Any]],
        warm_pool: dict[str, Any],
        *,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        tz = ZoneInfo(self.s.bot_timezone)
        today_date = datetime.fromtimestamp(self._clock(), tz).date()
        today_iso = today_date.isoformat()

        cached = None if force_refresh else self._analytics_cache
        if cached is not None and cached[0] == today_iso:
            base = cached[1]
        else:
            cache_ver = self._analytics_version
            base = await query_analytics_base(
                self.store, today_date=today_date, open_blob=self._open_blob
            )
            if self._analytics_version == cache_ver:
                self._analytics_cache = (today_iso, base)

        return assemble_analytics(base, warm_sessions, warm_pool)

    async def admin_overview(self, *, force_refresh: bool = True) -> dict[str, Any]:
        await self.initialize()
        is_cfg = self.configured()
        worker_cached = False
        worker_cache_age_seconds: float | None = None
        worker_refreshing = False

        if not is_cfg:
            self._last_warm_sessions = []
            self._last_warm_pool = _default_warm_pool()
            self._last_worker_status = None
            self._last_worker_status_ok = False
            worker = self._unconfigured_worker_status()
        elif force_refresh:
            worker = await self._poll_worker_status()
            worker_cached = False
            worker_cache_age_seconds = 0.0
            worker_refreshing = False
        else:
            now = self._clock()
            cached = self._last_worker_status
            if cached is not None:
                cached_at = (
                    self._last_status_poll_at
                    if self._last_worker_status_ok
                    else self._last_status_failed_at
                )
                ttl = (
                    self._status_cache_ttl_seconds
                    if self._last_worker_status_ok
                    else self._status_error_cooldown_seconds
                )
                age = max(0.0, now - cached_at)
                worker = self._copy_worker_status(cached, now=now, refresh_warm_ttl=True)
                worker_cached = True
                worker_cache_age_seconds = round(age, 1)
                if age < ttl:
                    worker_refreshing = bool(
                        self._status_refresh_task is not None
                        and not self._status_refresh_task.done()
                    )
                else:
                    worker_refreshing = self._schedule_worker_status_refresh()
            else:
                worker = self._cold_start_worker_placeholder(now)
                worker_cached = True
                worker_cache_age_seconds = None
                worker_refreshing = self._schedule_worker_status_refresh()
                if not worker_refreshing:
                    worker["refreshing"] = False

        today = await self._today_usage()
        jobs = await self.list_jobs(limit=30)
        warm_sessions = list(worker.get("warm_sessions") or [])
        analytics = await self._compute_analytics(
            warm_sessions, self._last_warm_pool, force_refresh=force_refresh
        )
        return {
            "configured": is_cfg,
            "source": "sqlite" if self._overridden else "default",
            "config": self.config.model_dump(mode="json"),
            "supported_job_types": list(self.registered_job_types()),
            "job_types": self.job_type_specs(),
            "worker": worker,
            "worker_cached": worker_cached,
            "worker_cache_age_seconds": worker_cache_age_seconds,
            "worker_refreshing": worker_refreshing,
            "today": today,
            "jobs": jobs,
            **analytics,
        }

    async def set_config(self, cfg: ColabConfig | None) -> dict[str, Any]:
        await self.initialize()
        async with self._op_lock:
            if cfg is None:
                async with self.store.transaction():
                    await self.store.db.execute(
                        "DELETE FROM admin_config WHERE key=?", (_CONFIG_KEY,)
                    )
                self.config = self._default_config()
                self._overridden = False
            else:
                validated = ColabConfig.model_validate(cfg)
                payload = validated.model_dump(mode="json")
                sealed = self.store.vault.seal(_VAULT_CFG_CTX, payload)
                async with self.store.transaction():
                    await self.store.db.execute(
                        "INSERT OR REPLACE INTO admin_config VALUES (?, ?)", (_CONFIG_KEY, sealed)
                    )
                self.config = validated
                self._overridden = True
        self._wake.set()
        return self.config.model_dump(mode="json")

    def _validate_job_inputs(
        self,
        job_type: str,
        payload: dict[str, Any],
        gpu: str | None,
        fallback_gpus: list[str] | tuple[str, ...] | None,
    ) -> tuple[dict[str, Any], GpuType, list[GpuType]]:
        if (
            not isinstance(job_type, str)
            or job_type not in self._job_types
            or not isinstance(payload, dict)
        ):
            raise Rejected("colab_invalid_job")
        spec = self._job_types[job_type]
        try:
            validated = spec.validator(dict(payload))
        except Rejected:
            raise
        except (ValidationError, ValueError, TypeError):
            raise Rejected("colab_invalid_job") from None
        if isinstance(validated, BaseModel):
            clean_payload = validated.model_dump(mode="json")
        elif isinstance(validated, dict):
            clean_payload = dict(validated)
        else:
            raise Rejected("colab_invalid_job")

        if gpu is None:
            chosen_gpu: GpuType = spec.default_gpu
        else:
            if not isinstance(gpu, str) or gpu not in VALID_GPUS:
                raise Rejected("colab_invalid_job")
            if gpu not in spec.allowed_gpus:
                raise Rejected("colab_gpu_not_allowed")
            chosen_gpu = gpu  # type: ignore[assignment]

        clean_fallbacks: list[GpuType] = []
        if fallback_gpus is not None:
            if not isinstance(fallback_gpus, (list, tuple)):
                raise Rejected("colab_invalid_job")
            for item in fallback_gpus:
                if not isinstance(item, str) or item not in VALID_GPUS:
                    raise Rejected("colab_invalid_job")
                if item not in spec.allowed_gpus:
                    raise Rejected("colab_gpu_not_allowed")
                if item != chosen_gpu and item not in clean_fallbacks:
                    clean_fallbacks.append(item)  # type: ignore[arg-type]
        else:
            for candidate in (spec.default_gpu, *spec.fallback_gpus):
                if candidate != chosen_gpu and candidate not in clean_fallbacks:
                    clean_fallbacks.append(candidate)

        return clean_payload, chosen_gpu, clean_fallbacks

    async def submit_job(
        self,
        job_type: str,
        payload: dict[str, Any],
        *,
        requester: str = "owner",
        gpu: str | None = None,
        fallback_gpus: list[str] | tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        await self.initialize()
        if not self.configured():
            raise Rejected("colab_unconfigured")
        if not self.config.enabled:
            raise Rejected("colab_disabled")

        clean_payload, chosen_gpu, job_fallbacks = self._validate_job_inputs(
            job_type, payload, gpu, fallback_gpus
        )
        clean_requester = str(requester or "owner")[:32]
        now = self._clock()
        day = self._local_day(now)
        job_id = uuid.uuid4().hex

        async with self._op_lock:
            async with self.store.lock:
                row_pending = await self.store.one(
                    "SELECT COUNT(*) FROM colab_jobs "
                    "WHERE status IN ('queued', 'dispatching', 'running')"
                )
            pending_count = int(row_pending[0]) if row_pending and row_pending[0] is not None else 0

            if pending_count >= MAX_QUEUED_JOBS:
                raise Rejected("colab_job_limit_reached")

            sealed_payload = self._seal_blob(job_id, "payload", clean_payload)
            assert sealed_payload is not None
            fallbacks_json = json.dumps(job_fallbacks)
            async with self.store.transaction():
                await self.store.db.execute(
                    "INSERT INTO colab_jobs ("
                    "id, job_type, status, requester, preferred_gpu, fallback_gpus, assigned_gpu, "
                    "payload, result, error_code, error, cu_used, created_at, "
                    "started_at, finished_at, updated_at, day"
                    ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        job_id,
                        job_type,
                        "queued",
                        clean_requester,
                        chosen_gpu,
                        fallbacks_json,
                        None,
                        sealed_payload,
                        None,
                        None,
                        None,
                        0.0,
                        now,
                        None,
                        None,
                        now,
                        day,
                    ),
                )
            await self._refresh_cached_counts()

        self._wake.set()
        return {
            "id": job_id,
            "job_type": job_type,
            "status": "queued",
            "requester": clean_requester,
            "preferred_gpu": chosen_gpu,
            "fallback_gpus": list(job_fallbacks),
            "assigned_gpu": None,
            "payload": clean_payload,
            "result": None,
            "error_code": None,
            "error": None,
            "cu_used": 0.0,
            "created_at": now,
            "started_at": None,
            "finished_at": None,
            "updated_at": now,
        }

    async def list_jobs(self, limit: int = 30) -> list[dict[str, Any]]:
        await self.initialize()
        bounded = max(1, min(int(limit), 100))
        async with self.store.lock:
            rows = await self.store.all(
                "SELECT * FROM colab_jobs ORDER BY created_at DESC LIMIT ?", (bounded,)
            )
        return [self._row_to_job(r) for r in rows]

    def _schedule_dispatch_backoff(self, job_id: str, now: float) -> float:
        attempts = self._dispatch_backoff_attempts.get(job_id, 0) + 1
        delay = min(120.0, 5.0 * (2 ** min(attempts - 1, 5)))
        self._dispatch_backoff_attempts[job_id] = attempts
        self._dispatch_backoff_until[job_id] = now + delay
        return delay

    def _clear_dispatch_backoff(self, job_id: str) -> None:
        self._dispatch_backoff_attempts.pop(job_id, None)
        self._dispatch_backoff_until.pop(job_id, None)

    async def cancel_job(self, job_id: str) -> dict[str, Any]:
        await self.initialize()
        if not isinstance(job_id, str) or not _JOB_ID_RE.fullmatch(job_id):
            raise Rejected("colab_job_not_found")
        async with self._op_lock:
            async with self.store.lock:
                row = await self.store.one("SELECT * FROM colab_jobs WHERE id=?", (job_id,))
            if row is None:
                raise Rejected("colab_job_not_found")
            job = self._row_to_job(row)
            if job["status"] in {"succeeded", "failed", "cancelled"}:
                raise Rejected("colab_job_not_cancellable")
            was_active = job["status"] in {"running", "dispatching"}
            now = self._clock()
            async with self.store.transaction():
                await self.store.db.execute(
                    "UPDATE colab_jobs SET status='cancelled', error_code='cancelled', "
                    "finished_at=?, updated_at=? WHERE id=?",
                    (now, now, job_id),
                )
                row = await self.store.one("SELECT * FROM colab_jobs WHERE id=?", (job_id,))
            self._clear_dispatch_backoff(job_id)
            await self._refresh_cached_counts()
        if was_active and self.configured():
            with contextlib.suppress(Rejected):
                await self._request("POST", f"/v1/jobs/{job_id}/cancel", timeout_sec=8.0)
        assert row is not None
        return self._row_to_job(row)

    async def emergency_terminate_sessions(self) -> dict[str, Any]:
        await self.initialize()
        if not self.configured():
            raise Rejected("colab_unconfigured")
        resp = await self._request("POST", "/v1/sessions/terminate", timeout_sec=20.0)
        if resp.status_code >= 400:
            raise Rejected("colab_worker_unavailable")
        try:
            worker_data = resp.json()
        except ValueError:
            worker_data = {}

        now = self._clock()
        cancelled_jobs = 0
        async with self._op_lock:
            async with self.store.lock:
                running_rows = await self.store.all(
                    "SELECT id FROM colab_jobs WHERE status IN ('running', 'dispatching')"
                )
            if running_rows:
                async with self.store.transaction():
                    for r in running_rows:
                        await self.store.db.execute(
                            "UPDATE colab_jobs SET status='cancelled', "
                            "error_code='emergency_terminated', finished_at=?, updated_at=? "
                            "WHERE id=?",
                            (now, now, r["id"]),
                        )
                        self._clear_dispatch_backoff(str(r["id"]))
                        cancelled_jobs += 1
            await self._refresh_cached_counts()

        self._orphan_seen_since = None
        self._clear_cached_worker_sessions(bump_seq=True)
        return {
            "terminated_sessions": int(worker_data.get("terminated_sessions") or 0),
            "cancelled_jobs": cancelled_jobs or int(worker_data.get("cancelled_jobs") or 0),
            "detail": str(worker_data.get("detail") or "ok")[:120],
        }

    def register_completion_hook(
        self,
        job_type: str,
        callback: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> None:
        hooks = self._hooks.setdefault(job_type, [])
        if callback not in hooks:
            hooks.append(callback)

    async def _fire_hooks(self, job: dict[str, Any]) -> None:
        callbacks = list(self._hooks.get(job["job_type"], ()))
        for cb in callbacks:
            try:
                await cb(job)
            except Exception as exc:
                log.warning("colab completion hook failed (%s)", type(exc).__name__)

    async def _finalize_job(
        self,
        job_id: str,
        *,
        status: Literal["succeeded", "failed", "cancelled"],
        result: dict[str, Any] | None = None,
        error_code: str | None = None,
        error: str | None = None,
        assigned_gpu: str | None = None,
        cu_used: float = 0.0,
    ) -> dict[str, Any] | None:
        now = self._clock()
        clean_err = self._scrub(error) if error else None
        clean_code = self._scrub(error_code)[:64] if error_code else None
        if isinstance(result, dict):
            res_obj = dict(result)
            if res_obj.get("error_code"):
                res_obj["error_code"] = self._scrub(res_obj["error_code"])[:64]
            if status == "failed" and clean_code:
                res_obj.setdefault("error_code", clean_code)
            result = res_obj
        elif status == "failed" and clean_code:
            result = {"error_code": clean_code}
        sealed_res = self._seal_blob(job_id, "result", result)
        async with self.store.transaction():
            await self.store.db.execute(
                "UPDATE colab_jobs SET status=?, assigned_gpu=COALESCE(?, assigned_gpu), "
                "result=?, error_code=?, error=?, cu_used=?, finished_at=?, updated_at=? "
                "WHERE id=?",
                (
                    status,
                    assigned_gpu,
                    sealed_res,
                    clean_code,
                    clean_err,
                    max(0.0, float(cu_used or 0.0)),
                    now,
                    now,
                    job_id,
                ),
            )
            row = await self.store.one("SELECT * FROM colab_jobs WHERE id=?", (job_id,))
        await self._refresh_cached_counts()
        return self._row_to_job(row) if row is not None else None

    async def _finalize_and_collect(
        self,
        job_id: str,
        *,
        status: Literal["succeeded", "failed", "cancelled"],
        finished_to_notify: list[dict[str, Any]],
        result: dict[str, Any] | None = None,
        error_code: str | None = None,
        error: str | None = None,
        assigned_gpu: str | None = None,
        cu_used: float = 0.0,
        hold_op_lock: bool = True,
    ) -> None:
        """Finalize a job, clear dispatch backoff, and queue completion notifications."""
        if hold_op_lock:
            async with self._op_lock:
                done = await self._finalize_job(
                    job_id,
                    status=status,
                    result=result,
                    error_code=error_code,
                    error=error,
                    assigned_gpu=assigned_gpu,
                    cu_used=cu_used,
                )
                self._clear_dispatch_backoff(job_id)
        else:
            done = await self._finalize_job(
                job_id,
                status=status,
                result=result,
                error_code=error_code,
                error=error,
                assigned_gpu=assigned_gpu,
                cu_used=cu_used,
            )
            self._clear_dispatch_backoff(job_id)
        if done is not None and status in {"succeeded", "failed"}:
            finished_to_notify.append(done)

    async def _revert_dispatching_to_queued(self, job_id: str) -> None:
        now = self._clock()
        async with self._op_lock:
            async with self.store.transaction():
                await self.store.db.execute(
                    "UPDATE colab_jobs SET status='queued', updated_at=? "
                    "WHERE id=? AND status='dispatching'",
                    (now, job_id),
                )
            await self._refresh_cached_counts()

    async def _promote_dispatching_to_running(self, job_id: str, started_at: float) -> bool:
        """Transition `'dispatching' -> 'running'`; return False if concurrently cancelled."""
        async with self._op_lock:
            async with self.store.transaction():
                cur = await self.store.db.execute(
                    "UPDATE colab_jobs SET status='running', started_at=?, updated_at=? "
                    "WHERE id=? AND status='dispatching'",
                    (started_at, started_at, job_id),
                )
                promoted = cur.rowcount == 1
            if promoted:
                self._clear_dispatch_backoff(job_id)
            await self._refresh_cached_counts()
        return promoted

    async def _reconcile_dispatching_job(
        self,
        job_id: str,
        *,
        started_at: float,
        finished_to_notify: list[dict[str, Any]],
        revert_on_404: bool = True,
    ) -> bool:
        """Probe `GET /v1/jobs/{job_id}` to avoid duplicate dispatch after HTTP timeout."""
        try:
            probe = await self._request("GET", f"/v1/jobs/{job_id}", timeout_sec=5.0)
        except Rejected:
            self._schedule_dispatch_backoff(job_id, self._clock())
            return False

        if probe.status_code == 200:
            try:
                w_job = probe.json()
            except ValueError:
                w_job = {}
            w_status = str(w_job.get("status") or "") if isinstance(w_job, dict) else ""
            if w_status in {"succeeded", "failed", "cancelled"}:
                await self._finalize_and_collect(
                    job_id,
                    status=w_status,  # type: ignore[arg-type]
                    finished_to_notify=finished_to_notify,
                    result=w_job.get("result"),
                    error_code=w_job.get("error_code"),
                    error=w_job.get("error"),
                    assigned_gpu=w_job.get("assigned_gpu"),
                    cu_used=float(w_job.get("cu_used") or 0.0),
                )
                return True
            promoted = await self._promote_dispatching_to_running(job_id, started_at)
            if not promoted:
                with contextlib.suppress(Rejected):
                    await self._request("POST", f"/v1/jobs/{job_id}/cancel", timeout_sec=8.0)
            return True

        if probe.status_code == 404 and revert_on_404:
            self._schedule_dispatch_backoff(job_id, self._clock())
            await self._revert_dispatching_to_queued(job_id)
            return True

        self._schedule_dispatch_backoff(job_id, self._clock())
        return False

    @staticmethod
    def _untracked_sessions(worker: dict[str, Any]) -> int:
        return untracked_sessions(worker)

    # ------------------------------------------------------------------
    # Scheduler phases (decomposed from scheduler_step)
    # ------------------------------------------------------------------

    async def _load_active_jobs(self) -> list[dict[str, Any]]:
        async with self._op_lock:
            async with self.store.lock:
                active_rows = await self.store.all(
                    "SELECT * FROM colab_jobs "
                    "WHERE status IN ('running', 'dispatching') "
                    "ORDER BY created_at ASC"
                )
            return [self._row_to_job(r) for r in active_rows]

    async def _poll_dispatching_job(
        self,
        job: dict[str, Any],
        *,
        now: float,
        finished_to_notify: list[dict[str, Any]],
    ) -> None:
        job_id = job["id"]
        if job_id in self._in_flight_dispatch_ids:
            return
        effective_timeout = self._effective_timeout(job["job_type"])
        if now - (job["updated_at"] or job["created_at"]) > effective_timeout:
            await self._finalize_and_collect(
                job_id,
                status="failed",
                finished_to_notify=finished_to_notify,
                error_code="job_timeout",
                error=f"Exceeded {effective_timeout}s dispatch timeout",
            )
            return
        if now < self._dispatch_backoff_until.get(job_id, 0.0):
            return
        await self._reconcile_dispatching_job(
            job_id,
            started_at=job["updated_at"] or now,
            finished_to_notify=finished_to_notify,
        )

    async def _poll_running_job(
        self,
        job: dict[str, Any],
        *,
        now: float,
        finished_to_notify: list[dict[str, Any]],
    ) -> None:
        job_id = job["id"]
        started = job["started_at"] or job["created_at"]
        effective_timeout = self._effective_timeout(job["job_type"])
        if now - started > effective_timeout:
            with contextlib.suppress(Rejected):
                await self._request("POST", f"/v1/jobs/{job_id}/cancel", timeout_sec=8.0)
            await self._finalize_and_collect(
                job_id,
                status="failed",
                finished_to_notify=finished_to_notify,
                error_code="job_timeout",
                error=f"Exceeded {effective_timeout}s timeout",
            )
            return

        try:
            resp = await self._request("GET", f"/v1/jobs/{job_id}", timeout_sec=5.0)
        except Rejected:
            return

        if resp.status_code == 404:
            await self._finalize_and_collect(
                job_id,
                status="failed",
                finished_to_notify=finished_to_notify,
                error_code="worker_job_lost",
                error="Worker restarted or lost job state",
            )
            return
        if resp.status_code != 200:
            return

        w_job = resp.json()
        w_status = str(w_job.get("status") or "")
        if w_status in {"succeeded", "failed", "cancelled"}:
            await self._finalize_and_collect(
                job_id,
                status=w_status,  # type: ignore[arg-type]
                finished_to_notify=finished_to_notify,
                result=w_job.get("result"),
                error_code=w_job.get("error_code"),
                error=w_job.get("error"),
                assigned_gpu=w_job.get("assigned_gpu"),
                cu_used=float(w_job.get("cu_used") or 0.0),
            )

    async def _poll_active_jobs(
        self,
        active_jobs: list[dict[str, Any]],
        *,
        now: float,
        finished_to_notify: list[dict[str, Any]],
    ) -> None:
        for job in active_jobs:
            if job["status"] == "dispatching":
                await self._poll_dispatching_job(
                    job, now=now, finished_to_notify=finished_to_notify
                )
            else:
                await self._poll_running_job(job, now=now, finished_to_notify=finished_to_notify)

    async def _check_and_evict_orphan_sessions(self, *, now: float) -> None:
        """Orphan Colab session watchdog when no job is running (runs outside _op_lock)."""
        if self._orphan_seen_since is None and now - self._last_status_poll_at < 60.0:
            return
        in_flight = self._status_refresh_task
        if in_flight is not None and not in_flight.done():
            worker = await asyncio.shield(in_flight)
        else:
            worker = await self._poll_worker_status()

        has_orphan = (
            bool(worker.get("reachable"))
            and self._untracked_sessions(worker) > 0
            and not worker.get("running_job_id")
        )
        if not has_orphan:
            self._orphan_seen_since = None
            return
        if self._orphan_seen_since is None:
            self._orphan_seen_since = now
            return
        if now - self._orphan_seen_since < self.config.auto_terminate_orphan_minutes * 60.0:
            return
        with contextlib.suppress(Rejected):
            await self._request("POST", "/v1/sessions/terminate", timeout_sec=20.0)
            self._clear_cached_worker_sessions(bump_seq=False)
        self._orphan_seen_since = None

    async def _claim_next_queued_job(
        self,
        *,
        now: float,
        finished_to_notify: list[dict[str, Any]],
    ) -> tuple[dict[str, Any], _RegisteredJobSpec] | None:
        """Atomically transition the next eligible queued job to `dispatching` under _op_lock."""
        if not self.config.enabled:
            return None
        async with self._op_lock:
            async with self.store.lock:
                still_active = await self.store.one(
                    "SELECT 1 FROM colab_jobs WHERE status IN ('running', 'dispatching') LIMIT 1"
                )
                next_row = (
                    None
                    if still_active is not None
                    else await self.store.one(
                        "SELECT * FROM colab_jobs WHERE status='queued' "
                        "ORDER BY created_at ASC LIMIT 1"
                    )
                )
            if next_row is None:
                return None

            next_job = self._row_to_job(next_row)
            jid = next_job["id"]
            if now < self._dispatch_backoff_until.get(jid, 0.0):
                return None

            spec = self._job_types.get(next_job["job_type"])
            if spec is None:
                await self._finalize_and_collect(
                    jid,
                    status="failed",
                    finished_to_notify=finished_to_notify,
                    error_code="colab_invalid_job",
                    error="Unregistered job type",
                    hold_op_lock=False,
                )
                return None
            if next_job["preferred_gpu"] not in spec.allowed_gpus:
                await self._finalize_and_collect(
                    jid,
                    status="failed",
                    finished_to_notify=finished_to_notify,
                    error_code="colab_gpu_not_allowed",
                    error="Preferred GPU not allowed for job type",
                    hold_op_lock=False,
                )
                return None

            async with self.store.transaction():
                cur = await self.store.db.execute(
                    "UPDATE colab_jobs SET status='dispatching', "
                    "updated_at=? WHERE id=? AND status='queued'",
                    (now, jid),
                )
                transitioned = cur.rowcount == 1
            if not transitioned:
                return None
            await self._refresh_cached_counts()
            self._in_flight_dispatch_ids.add(jid)
            return next_job, spec

    async def _run_pre_dispatch(
        self,
        claimed_job: dict[str, Any],
        claimed_spec: _RegisteredJobSpec,
        *,
        finished_to_notify: list[dict[str, Any]],
    ) -> tuple[bool, dict[str, Any] | None]:
        """Run optional pre_dispatch hook outside _op_lock and validate its transient context."""
        if claimed_spec.pre_dispatch is None:
            return True, None
        job_id = claimed_job["id"]
        try:
            dispatch_ctx = await claimed_spec.pre_dispatch(dict(claimed_job))
        except Rejected as exc:
            err_code = str(exc) or "colab_pre_dispatch_failed"
            await self._finalize_and_collect(
                job_id,
                status="failed",
                finished_to_notify=finished_to_notify,
                error_code=err_code,
                error=err_code,
            )
            return False, None
        except asyncio.CancelledError:
            await self._revert_dispatching_to_queued(job_id)
            raise
        except Exception as exc:
            await self._finalize_and_collect(
                job_id,
                status="failed",
                finished_to_notify=finished_to_notify,
                error_code="colab_pre_dispatch_failed",
                error=self._scrub(type(exc).__name__),
            )
            return False, None

        if dispatch_ctx is not None and not isinstance(dispatch_ctx, dict):
            await self._finalize_and_collect(
                job_id,
                status="failed",
                finished_to_notify=finished_to_notify,
                error_code="colab_pre_dispatch_failed",
                error="Invalid dispatch context",
            )
            return False, None
        return True, dispatch_ctx

    async def _is_still_dispatching(self, job_id: str) -> bool:
        """Confirm job was not cancelled while pre_dispatch ran outside _op_lock."""
        async with self._op_lock:
            async with self.store.lock:
                st_row = await self.store.one("SELECT status FROM colab_jobs WHERE id=?", (job_id,))
        return st_row is not None and str(st_row["status"]) == "dispatching"

    def _build_dispatch_body(
        self,
        claimed_job: dict[str, Any],
        claimed_spec: _RegisteredJobSpec,
        dispatch_ctx: dict[str, Any] | None,
    ) -> dict[str, Any]:
        gpu_candidates: list[str] = [claimed_job["preferred_gpu"]]
        for fb in claimed_job.get("fallback_gpus") or ():
            if fb in claimed_spec.allowed_gpus and fb not in gpu_candidates:
                gpu_candidates.append(fb)
        body: dict[str, Any] = {
            "job_id": claimed_job["id"],
            "job_type": claimed_job["job_type"],
            "gpu_candidates": gpu_candidates,
            "timeout_seconds": self._effective_timeout(claimed_job["job_type"]),
            "allow_warm_keepalive": bool(self.config.enabled),
            "payload": claimed_job["payload"],
        }
        if dispatch_ctx:
            body["dispatch_context"] = dispatch_ctx
        return body

    async def _handle_dispatch_response(
        self,
        job_id: str,
        disp: httpx.Response,
        *,
        finished_to_notify: list[dict[str, Any]],
    ) -> None:
        if disp.status_code in {200, 202}:
            promoted = await self._promote_dispatching_to_running(job_id, self._clock())
            if not promoted:
                with contextlib.suppress(Rejected):
                    await self._request("POST", f"/v1/jobs/{job_id}/cancel", timeout_sec=8.0)
            return
        if disp.status_code == 400:
            await self._finalize_and_collect(
                job_id,
                status="failed",
                finished_to_notify=finished_to_notify,
                error_code=_extract_worker_400_code(disp),
                error="Worker rejected job payload",
            )
            return
        self._schedule_dispatch_backoff(job_id, self._clock())
        await self._revert_dispatching_to_queued(job_id)

    async def _dispatch_claimed_job(
        self,
        claimed_job: dict[str, Any],
        claimed_spec: _RegisteredJobSpec,
        *,
        finished_to_notify: list[dict[str, Any]],
    ) -> None:
        """Execute pre_dispatch, cancel-race recheck, and HTTP dispatch for a claimed job."""
        job_id = claimed_job["id"]
        dispatch_ctx: dict[str, Any] | None = None
        body: dict[str, Any] = {}
        try:
            ok, dispatch_ctx = await self._run_pre_dispatch(
                claimed_job, claimed_spec, finished_to_notify=finished_to_notify
            )
            if not ok or not await self._is_still_dispatching(job_id):
                return
            body = self._build_dispatch_body(claimed_job, claimed_spec, dispatch_ctx)
            try:
                disp = await self._request("POST", "/v1/jobs", json_body=body, timeout_sec=8.0)
            except Rejected:
                # On HTTP timeout/network ambiguity, probe worker GET /v1/jobs/{id}
                # before ever re-dispatching.
                await self._reconcile_dispatching_job(
                    job_id,
                    started_at=self._clock(),
                    finished_to_notify=finished_to_notify,
                )
            else:
                await self._handle_dispatch_response(
                    job_id, disp, finished_to_notify=finished_to_notify
                )
        finally:
            dispatch_ctx = None
            body.pop("dispatch_context", None)
            self._in_flight_dispatch_ids.discard(job_id)

    async def scheduler_step(self) -> None:
        """Perform one serial scheduling, timeout, orphan-check, and completion-hook pass."""
        await self.initialize()
        if not self.configured() or self._closed:
            return

        finished_to_notify: list[dict[str, Any]] = []
        async with self._sched_lock:
            now = self._clock()
            active_jobs = await self._load_active_jobs()
            if active_jobs:
                self._orphan_seen_since = None
                await self._poll_active_jobs(
                    active_jobs, now=now, finished_to_notify=finished_to_notify
                )
            else:
                await self._check_and_evict_orphan_sessions(now=now)
                claimed = await self._claim_next_queued_job(
                    now=now, finished_to_notify=finished_to_notify
                )
                if claimed is not None:
                    await self._dispatch_claimed_job(
                        claimed[0], claimed[1], finished_to_notify=finished_to_notify
                    )

        for done_job in finished_to_notify:
            await self._fire_hooks(done_job)

    async def run_scheduler(self) -> None:
        await self.initialize()
        if self.configured() and not self._closed:
            self._schedule_worker_status_refresh()
        while not self._closed:
            try:
                await self.scheduler_step()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._last_error = self._scrub(type(exc).__name__)
                log.warning("colab_compute scheduler error (%s)", type(exc).__name__)

            interval = 5.0 if (self._active_jobs > 0 or self._queued_jobs > 0) else 20.0
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=interval)
                self._wake.clear()
            except TimeoutError:
                pass
            except asyncio.CancelledError:
                raise

    async def close(self) -> None:
        self._closed = True
        self._wake.set()
        task = self._status_refresh_task
        self._status_refresh_task = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        if self._owned_http is not None and not self._owned_http.is_closed:
            await self._owned_http.aclose()
            self._owned_http = None
