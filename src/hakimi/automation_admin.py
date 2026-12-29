"""Authenticated control plane for the Google Drive Automation Bridge."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .admin_common import body, domain_lock, invalid_input_http_error, require_component, service
from .automation_bridge import VALID_INBOX_KINDS, VALID_RECEIPT_STATUSES
from .security import Rejected

router = APIRouter(prefix="/admin/api/automation-bridge")


class AutomationSyncBody(BaseModel):
    """Optional on-demand sync trigger body."""

    model_config = ConfigDict(extra="forbid", strict=True)

    export: bool = True
    inbox: bool = True
    force: bool = True


class AutomationReceiptsQueryBody(BaseModel):
    """Paginated/filtered receipt query payload (admin routes disallow URL query strings)."""

    model_config = ConfigDict(extra="forbid", strict=True)

    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=10000)
    kind: str | None = None
    status: str | None = None


class AutomationConfigBody(BaseModel):
    """Runtime persisted configuration update for the Automation Bridge."""

    model_config = ConfigDict(extra="forbid", strict=True)

    automation_bridge_enabled: bool | None = None
    automation_diary_skip_paid_llm: bool | None = None
    bili_patrol_delegate_to_automation: bool | None = None
    bili_patrol_fallback_hours: int | None = Field(default=None, ge=1, le=24)
    automation_bridge_export_interval_seconds: int | None = Field(default=None, ge=300, le=86400)
    automation_bridge_inbox_interval_seconds: int | None = Field(default=None, ge=60, le=86400)
    reset: bool = False


def _bridge(request: Request) -> Any:
    svc = service(request)
    return require_component(
        getattr(svc, "automation_bridge", None),
        "automation_bridge_unavailable",
    )


def _raise_bridge_http_error(exc: Rejected) -> None:
    code = str(exc).strip() or "automation_bridge_error"
    if code in {"automation_inbox_invalid", "credential_in_memory", "automation_export_too_large"}:
        raise HTTPException(400, code) from None
    if code in {"drive_etag_conflict", "automation_bridge_disabled"}:
        raise HTTPException(409, code) from None
    raise HTTPException(503, code) from None


@router.get("/status")
async def automation_bridge_status(request: Request):
    bridge = _bridge(request)
    return await bridge.status()


@router.get("/export")
async def automation_bridge_export(request: Request):
    bridge = _bridge(request)
    try:
        return await bridge.build_export_payload()
    except Rejected as exc:
        _raise_bridge_http_error(exc)


@router.post("/ingest")
async def automation_bridge_ingest(request: Request):
    from .app import json_object, read_body

    bridge = _bridge(request)
    await bridge.initialize()
    if not bridge.enabled:
        raise HTTPException(409, "automation_bridge_disabled")
    raw = await read_body(request, request.app.state.settings)
    parsed = json_object(raw)
    async with domain_lock(request, "automation_bridge"):
        try:
            return await bridge.ingest_payload(
                parsed,
                source="local_api",
                require_enabled=True,
            )
        except Rejected as exc:
            _raise_bridge_http_error(exc)


@router.post("/sync")
async def automation_bridge_sync(request: Request):
    from .app import json_object, read_body

    bridge = _bridge(request)
    content_type = request.headers.get("content-type", "").split(";")[0].strip()
    if not content_type:
        if request.headers.get("content-encoding", "identity") != "identity":
            raise HTTPException(415, "compressed requests are not supported")
        raw_empty = bytearray()
        async for chunk in request.stream():
            raw_empty.extend(chunk)
            if raw_empty:
                raise HTTPException(415, "application/json required")
        payload = AutomationSyncBody()
    else:
        raw = await read_body(request, request.app.state.settings)
        if not raw or not raw.strip():
            payload = AutomationSyncBody()
        else:
            try:
                payload = AutomationSyncBody.model_validate(json_object(raw))
            except ValidationError as exc:
                raise invalid_input_http_error(exc) from None
    if not payload.export and not payload.inbox:
        raise HTTPException(400, "invalid_admin_input")

    result: dict[str, Any] = {}
    async with domain_lock(request, "automation_bridge"):
        try:
            if payload.export:
                result["export"] = await bridge.sync_export(force=payload.force)
            if payload.inbox:
                result["inbox"] = await bridge.poll_inbox(force=payload.force)
        except Rejected as exc:
            _raise_bridge_http_error(exc)
    return result


@router.get("/receipts")
async def automation_bridge_receipts(request: Request):
    bridge = _bridge(request)
    return await bridge.list_receipts(limit=50, offset=0)


@router.post("/receipts/query")
async def automation_bridge_receipts_query(request: Request):
    bridge = _bridge(request)
    payload = await body(request, AutomationReceiptsQueryBody)
    clean_kind = (
        payload.kind.strip() if isinstance(payload.kind, str) and payload.kind.strip() else None
    )
    if clean_kind is not None and clean_kind not in VALID_INBOX_KINDS:
        raise HTTPException(400, "invalid_admin_input", headers={"X-Invalid-Field": "kind"})
    clean_status = (
        payload.status.strip()
        if isinstance(payload.status, str) and payload.status.strip()
        else None
    )
    if clean_status is not None and clean_status not in VALID_RECEIPT_STATUSES:
        raise HTTPException(400, "invalid_admin_input", headers={"X-Invalid-Field": "status"})
    return await bridge.list_receipts(
        limit=payload.limit,
        offset=payload.offset,
        kind=clean_kind,
        status=clean_status,
    )


@router.post("/config")
async def automation_bridge_config(request: Request):
    bridge = _bridge(request)
    payload = await body(request, AutomationConfigBody)
    has_updates = any(
        val is not None
        for val in (
            payload.automation_bridge_enabled,
            payload.automation_diary_skip_paid_llm,
            payload.bili_patrol_delegate_to_automation,
            payload.bili_patrol_fallback_hours,
            payload.automation_bridge_export_interval_seconds,
            payload.automation_bridge_inbox_interval_seconds,
        )
    )
    if not payload.reset and not has_updates:
        raise HTTPException(400, "invalid_admin_input")
    async with domain_lock(request, "automation_bridge"):
        config = await bridge.update_config(
            automation_bridge_enabled=payload.automation_bridge_enabled,
            automation_diary_skip_paid_llm=payload.automation_diary_skip_paid_llm,
            bili_patrol_delegate_to_automation=payload.bili_patrol_delegate_to_automation,
            bili_patrol_fallback_hours=payload.bili_patrol_fallback_hours,
            automation_bridge_export_interval_seconds=payload.automation_bridge_export_interval_seconds,
            automation_bridge_inbox_interval_seconds=payload.automation_bridge_inbox_interval_seconds,
            reset=payload.reset,
        )
    return {"status": "saved", "config": config}
