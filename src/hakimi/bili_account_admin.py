"""Authenticated control plane; credential values never appear in GET responses."""

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from hakimi_plugin_sdk.bili_auth import QR_KEY_RE
from hakimi_plugin_sdk.bili_common import BiliPolicy, CredentialUpdate

from .admin_common import body, domain_lock, service
from .security import Rejected
from .video_policy import VideoWatchConfig

router = APIRouter(prefix="/admin/api/bili-account")


class QrPollRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    qrcode_key: str = Field(pattern=QR_KEY_RE.pattern)


_BILI_UNAVAILABLE_CODES = frozenset(
    {
        "bilibili_module_unavailable",
        "bilibili_unavailable",
        "plugin_disconnected",
        "plugin_rpc_timeout",
    }
)


async def _call_bili(coro):
    try:
        return await coro
    except Rejected as exc:
        if str(exc) in _BILI_UNAVAILABLE_CODES:
            raise HTTPException(503, "bilibili_module_unavailable") from None
        raise


@router.get("")
async def status(request: Request):
    return await service(request).bili_watcher.status()


@router.put("")
async def policy(request: Request):
    value = await body(request, BiliPolicy)
    async with domain_lock(request, "bili_account"):
        return await _call_bili(service(request).bili_watcher.set_policy(value))


@router.delete("")
async def reset(request: Request):
    async with domain_lock(request, "bili_account"):
        return await _call_bili(service(request).bili_watcher.set_policy(None))


@router.post("/credentials")
async def credentials(request: Request):
    value = await body(request, CredentialUpdate)
    async with domain_lock(request, "bili_account"):
        return await _call_bili(service(request).bili_watcher.update_credentials(value))


@router.get("/video-watch")
async def video_watch_status(request: Request):
    return await service(request).video_watch.status()


@router.put("/video-watch")
async def video_watch_config(request: Request):
    value = await body(request, VideoWatchConfig)
    async with domain_lock(request, "bili_account"):
        return await service(request).video_watch.set_config(value)


@router.delete("/video-watch")
async def video_watch_reset(request: Request):
    async with domain_lock(request, "bili_account"):
        return await service(request).video_watch.set_config(None)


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
