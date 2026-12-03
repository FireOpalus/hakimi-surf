"""Authenticated control plane; credential values never appear in GET responses."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from hakimi_plugin_sdk.bili_auth import QR_KEY_RE
from hakimi_plugin_sdk.bili_common import MID_RE, BiliPolicy, CredentialUpdate

from .admin_common import body, domain_lock, invalid_input_http_error, require_component, service
from .bili_drafts import (
    DRAFT_ID_RE,
    MAX_DRAFT_IMAGES,
    MAX_DRAFT_TEXT_CHARS,
    MAX_REJECT_REASON_CHARS,
    MAX_SOURCE_REF_CHARS,
    MAX_TOPIC_HINT_CHARS,
    VALID_DRAFT_STATUSES,
)
from .security import Rejected
from .video_policy import VideoWatchConfig

router = APIRouter(prefix="/admin/api/bili-account")

_MAX_DRAFT_CREATE_BODY_BYTES = 28 * 1024 * 1024

_BILI_UNAVAILABLE_CODES = frozenset(
    {
        "bilibili_module_unavailable",
        "bilibili_unavailable",
        "plugin_disconnected",
        "plugin_rpc_timeout",
    }
)
_DRAFT_BAD_REQUEST_CODES = frozenset(
    {
        "bili_draft_text_empty",
        "bili_draft_text_too_long",
        "bili_draft_too_many_images",
        "bili_draft_image_invalid",
        "bili_draft_image_format",
        "bili_draft_image_dimensions",
        "bili_draft_image_too_large",
        "invalid_draft_status",
    }
)
_DRAFT_NOT_FOUND_CODES = frozenset({"bili_draft_not_found", "bili_draft_image_not_found"})


class QrPollRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    qrcode_key: str = Field(pattern=QR_KEY_RE.pattern)


class DraftImageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    data_b64: str = Field(min_length=1)
    mime_type: str = Field(default="image/jpeg", max_length=64)


class DraftCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    text: str = Field(min_length=1, max_length=MAX_DRAFT_TEXT_CHARS)
    topic_hint: str = Field(default="", max_length=MAX_TOPIC_HINT_CHARS)
    source_ref: str = Field(default="", max_length=MAX_SOURCE_REF_CHARS)
    images: list[DraftImageRequest] = Field(default_factory=list, max_length=MAX_DRAFT_IMAGES)


class DraftUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    text: str = Field(min_length=1, max_length=MAX_DRAFT_TEXT_CHARS)


class DraftRejectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    reason: str = Field(default="", max_length=MAX_REJECT_REASON_CHARS)


async def _call_bili(coro):
    try:
        return await coro
    except Rejected as exc:
        if str(exc) in _BILI_UNAVAILABLE_CODES:
            raise HTTPException(503, "bilibili_module_unavailable") from None
        raise


async def _call_draft(coro):
    try:
        return await coro
    except Rejected as exc:
        code = str(exc)
        if code in _DRAFT_NOT_FOUND_CODES:
            raise HTTPException(404, code) from None
        if code in _DRAFT_BAD_REQUEST_CODES:
            raise HTTPException(400, code) from None
        raise


async def _read_large_json_body(
    request: Request,
    model: type[BaseModel],
    *,
    max_bytes: int = _MAX_DRAFT_CREATE_BODY_BYTES,
) -> Any:
    from .app import json_object

    if request.headers.get("content-encoding", "identity") != "identity":
        raise HTTPException(415, "compressed requests are not supported")
    if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
        raise HTTPException(415, "application/json required")
    raw = bytearray()
    try:
        async with asyncio.timeout(10):
            async for chunk in request.stream():
                raw.extend(chunk)
                if len(raw) > max_bytes:
                    raise HTTPException(413, "request too large")
    except TimeoutError:
        raise HTTPException(408, "request timed out") from None
    try:
        return model.model_validate(json_object(bytes(raw)))
    except ValidationError as exc:
        raise invalid_input_http_error(exc) from None


async def _read_optional_json_body(request: Request, model: type[BaseModel]) -> Any:
    from .app import json_object

    raw = bytearray()
    max_bytes = int(getattr(request.app.state.settings, "max_body_bytes", 131072))
    try:
        async with asyncio.timeout(5):
            async for chunk in request.stream():
                raw.extend(chunk)
                if len(raw) > max_bytes:
                    raise HTTPException(413, "request too large")
    except TimeoutError:
        raise HTTPException(408, "request timed out") from None
    if not raw.strip():
        return model()
    if request.headers.get("content-encoding", "identity") != "identity":
        raise HTTPException(415, "compressed requests are not supported")
    if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
        raise HTTPException(415, "application/json required")
    try:
        return model.model_validate(json_object(bytes(raw)))
    except ValidationError as exc:
        raise invalid_input_http_error(exc) from None


async def _enrich_account_status(svc: Any, result: Any) -> Any:
    if not isinstance(result, dict):
        return result
    out = dict(result)
    out.setdefault("coin_balance", None)
    out.setdefault("auto_followed_count", 0)
    drafts = getattr(svc, "bili_drafts", None)
    if drafts is not None and hasattr(drafts, "pending_count"):
        out["pending_drafts_count"] = int(await drafts.pending_count())
    else:
        out.setdefault("pending_drafts_count", 0)
    return out


def _validate_draft_id(draft_id: str) -> str:
    if not isinstance(draft_id, str) or not DRAFT_ID_RE.fullmatch(draft_id):
        raise HTTPException(400, "invalid_admin_input")
    return draft_id


@router.get("")
async def status(request: Request):
    svc = service(request)
    res = await svc.bili_watcher.status()
    return await _enrich_account_status(svc, res)


@router.put("")
async def policy(request: Request):
    value = await body(request, BiliPolicy)
    svc = service(request)
    async with domain_lock(request, "bili_account"):
        res = await _call_bili(svc.bili_watcher.set_policy(value))
    return await _enrich_account_status(svc, res)


@router.delete("")
async def reset(request: Request):
    svc = service(request)
    async with domain_lock(request, "bili_account"):
        res = await _call_bili(svc.bili_watcher.set_policy(None))
    return await _enrich_account_status(svc, res)


@router.post("/credentials")
async def credentials(request: Request):
    value = await body(request, CredentialUpdate)
    async with domain_lock(request, "bili_account"):
        return await _call_bili(service(request).bili_watcher.update_credentials(value))


@router.get("/video-watch")
async def video_watch_status(request: Request):
    svc = service(request)
    res = await svc.video_watch.status()
    if isinstance(res, dict) and "nas_media_ready" not in res:
        nt = getattr(svc, "node_transport", None)
        caps = getattr(nt, "capabilities", ()) if nt is not None else ()
        res = {
            **res,
            "nas_media_ready": bool(
                nt is not None
                and nt.connected()
                and getattr(svc.s, "node_bili_delegate_enabled", True)
                and "bili.video_fetch" in caps
            ),
        }
    return res


@router.put("/video-watch")
async def video_watch_config(request: Request):
    value = await body(request, VideoWatchConfig)
    async with domain_lock(request, "bili_account"):
        return await service(request).video_watch.set_config(value)


@router.delete("/video-watch")
async def video_watch_reset(request: Request):
    async with domain_lock(request, "bili_account"):
        return await service(request).video_watch.set_config(None)


@router.get("/follows")
async def list_follows(request: Request):
    svc = service(request)
    watcher = svc.bili_watcher
    if hasattr(watcher, "list_follows"):
        return await _call_bili(watcher.list_follows())
    cur_pol = getattr(watcher, "policy", None)
    max_total = int(getattr(cur_pol, "max_auto_follow_total", 20))
    return {"items": [], "total": 0, "max_total": max_total}


@router.delete("/follows/{mid}")
async def unfollow_up(request: Request, mid: str):
    if not isinstance(mid, str) or not MID_RE.fullmatch(mid):
        raise HTTPException(400, "invalid_mid")
    svc = service(request)
    watcher = svc.bili_watcher
    if not hasattr(watcher, "unfollow_up"):
        raise HTTPException(503, "bilibili_module_unavailable")
    async with domain_lock(request, "bili_account"):
        res = await _call_bili(watcher.unfollow_up(mid))
    if isinstance(res, dict):
        return {
            "ok": True,
            "mid": mid,
            "status": str(res.get("status") or "unfollowed"),
        }
    return {"ok": True, "mid": mid, "status": "unfollowed"}


@router.get("/drafts")
async def list_drafts(request: Request, status: str | None = None):
    if status is not None and status != "" and status not in VALID_DRAFT_STATUSES:
        raise HTTPException(400, "invalid_admin_input")
    drafts = require_component(
        getattr(service(request), "bili_drafts", None),
        "bili_drafts_unavailable",
    )
    return await _call_draft(drafts.list_drafts(status=status or None))


@router.post("/drafts")
async def create_draft(request: Request):
    value = await _read_large_json_body(request, DraftCreateRequest)
    drafts = require_component(
        getattr(service(request), "bili_drafts", None),
        "bili_drafts_unavailable",
    )
    async with domain_lock(request, "bili_drafts"):
        draft = await _call_draft(
            drafts.create_draft(
                text=value.text,
                source="admin",
                topic_hint=value.topic_hint,
                source_ref=value.source_ref,
                images=[img.model_dump() for img in value.images],
                budget_lane="admin",
            )
        )
    return {"draft": draft}


@router.put("/drafts/{draft_id}")
async def update_draft(request: Request, draft_id: str):
    _validate_draft_id(draft_id)
    value = await body(request, DraftUpdateRequest)
    drafts = require_component(
        getattr(service(request), "bili_drafts", None),
        "bili_drafts_unavailable",
    )
    async with domain_lock(request, "bili_drafts"):
        draft = await _call_draft(
            drafts.update_draft(draft_id, text=value.text, budget_lane="admin")
        )
    return {"draft": draft}


@router.delete("/drafts/{draft_id}")
async def delete_draft(request: Request, draft_id: str):
    _validate_draft_id(draft_id)
    drafts = require_component(
        getattr(service(request), "bili_drafts", None),
        "bili_drafts_unavailable",
    )
    async with domain_lock(request, "bili_drafts"):
        await _call_draft(drafts.delete_draft(draft_id))
    return {"ok": True, "id": draft_id}


@router.get("/drafts/{draft_id}/image/{idx}")
async def draft_image(request: Request, draft_id: str, idx: int):
    _validate_draft_id(draft_id)
    if idx < 0 or idx >= MAX_DRAFT_IMAGES:
        raise HTTPException(404, "bili_draft_image_not_found")
    drafts = require_component(
        getattr(service(request), "bili_drafts", None),
        "bili_drafts_unavailable",
    )
    raw, mime = await _call_draft(drafts.get_image_bytes(draft_id, idx))
    return Response(raw, media_type=mime)


@router.post("/drafts/{draft_id}/approve")
async def approve_draft(request: Request, draft_id: str):
    request.app.state.admin_auth.costly()
    _validate_draft_id(draft_id)
    drafts = require_component(
        getattr(service(request), "bili_drafts", None),
        "bili_drafts_unavailable",
    )
    async with domain_lock(request, "bili_drafts"):
        draft = await _call_draft(drafts.approve_and_publish(draft_id, approved_by="admin"))
    return {"draft": draft}


@router.post("/drafts/{draft_id}/reject")
async def reject_draft(request: Request, draft_id: str):
    _validate_draft_id(draft_id)
    value = await _read_optional_json_body(request, DraftRejectRequest)
    drafts = require_component(
        getattr(service(request), "bili_drafts", None),
        "bili_drafts_unavailable",
    )
    async with domain_lock(request, "bili_drafts"):
        draft = await _call_draft(drafts.reject_draft(draft_id, reason=value.reason))
    return {"draft": draft}


@router.post("/check-inbox")
async def check_inbox(request: Request):
    request.app.state.admin_auth.costly()
    svc = service(request)
    reason = svc.modules.inactive_reason("bilibili_surf")
    if reason == "module_not_registered":
        raise HTTPException(503, "bilibili_module_unavailable")
    if reason:
        raise HTTPException(409, "module_disabled")
    watcher = svc.bili_watcher
    if not hasattr(watcher, "poll_inbox"):
        raise HTTPException(503, "bilibili_module_unavailable")
    async with domain_lock(request, "bili_account"):
        return await _call_bili(watcher.poll_inbox())


@router.post("/qr-start")
async def qr_start(request: Request):
    request.app.state.admin_auth.costly()
    lock = request.app.state.admin_action_lock
    if lock.locked():
        raise HTTPException(409, "admin_action_busy")
    async with lock:
        return await _call_bili(service(request).bili_watcher.qr_start())


@router.post("/qr-poll")
async def qr_poll(request: Request):
    value = await body(request, QrPollRequest)
    async with domain_lock(request, "bili_account"):
        return await _call_bili(service(request).bili_watcher.qr_poll(value.qrcode_key))


@router.post("/refresh")
async def refresh_cookie(request: Request):
    request.app.state.admin_auth.costly()
    lock = request.app.state.admin_action_lock
    if lock.locked():
        raise HTTPException(409, "admin_action_busy")
    async with lock:
        return await _call_bili(service(request).bili_watcher.refresh_cookie(force=True))


@router.post("/{action}")
async def action(request: Request, action: str):
    request.app.state.admin_auth.costly()
    lock = request.app.state.admin_action_lock
    if lock.locked():
        raise HTTPException(409, "admin_action_busy")
    async with lock:
        svc = service(request)
        watcher = svc.bili_watcher
        if action in {"test", "run"}:
            reason = svc.modules.inactive_reason("bilibili_surf")
            if reason == "module_not_registered":
                raise HTTPException(503, "bilibili_module_unavailable")
            if reason:
                raise HTTPException(409, "module_disabled")
        if action == "test":
            return await _call_bili(watcher.nav())
        if action == "run":
            return await _call_bili(watcher.run_once())
        raise HTTPException(404)
