"""Kernel-side public Bilibili lookup proxy (`RemoteBiliClient`)."""

from __future__ import annotations

from typing import Any

from hakimi_plugin_sdk.bili_common import BVID_RE, MID_RE

from .bili_bridge_common import _RPC_TRANSPORT_ERRORS, _facade_attr, _to_video
from .models import Video
from .plugin_bus import RemoteModuleProxy
from .security import Rejected, clean_text


class RemoteBiliClient:
    """Kernel-side proxy delegating public Bilibili lookups to external `bilibili_surf`."""

    def __init__(self, service: Any) -> None:
        self.svc = service
        self.s = service.s
        self.last_request: float = 0.0
        self.blocked_until: float = 0.0

    def _resolve_proxy(self) -> RemoteModuleProxy:
        mod = self.svc.modules.get("bilibili_surf")
        if mod is not None and not getattr(mod, "enabled", True):
            raise Rejected("module_disabled")
        if not getattr(self.svc.s, "bilibili_enabled", True):
            raise Rejected("bilibili_disabled")
        if not isinstance(mod, RemoteModuleProxy) or not mod._session.ready or mod._session.closed:
            raise Rejected("bilibili_unavailable")
        return mod

    async def _call_rpc(
        self, method: str, params: dict[str, Any], *, rpc_timeout: float = 15.0
    ) -> Any:
        proxy = self._resolve_proxy()
        transport_errors = _facade_attr("_RPC_TRANSPORT_ERRORS", _RPC_TRANSPORT_ERRORS)
        try:
            return await proxy.call_raw_rpc(method, params, timeout=rpc_timeout)
        except Rejected as exc:
            if str(exc) in transport_errors:
                raise Rejected("bilibili_unavailable") from None
            raise

    async def resolve_short(self, url: str) -> str | None:
        self._resolve_proxy()
        if not isinstance(url, str) or not url.strip():
            raise Rejected("invalid_bilibili_short_link")
        res = await self._call_rpc("bili.resolve_short", {"url": url})
        if res is None:
            return None
        if isinstance(res, dict):
            raw_bvid = res.get("bvid")
        elif isinstance(res, str):
            raw_bvid = res
        else:
            raise Rejected("bilibili_short_link_unavailable")
        if raw_bvid is None or raw_bvid == "":
            return None
        if not isinstance(raw_bvid, str) or not BVID_RE.fullmatch(raw_bvid):
            raise Rejected("bilibili_short_link_target_forbidden")
        return raw_bvid

    async def video(self, bvid: str) -> Video:
        if not isinstance(bvid, str) or not BVID_RE.fullmatch(bvid):
            raise Rejected("invalid_bvid")
        res = await self._call_rpc("bili.video", {"bvid": bvid})
        to_video = _facade_attr("_to_video", _to_video)
        return to_video(res, expected_bvid=bvid)

    async def updates(self, mid: str) -> list[Video]:
        if not isinstance(mid, str) or not MID_RE.fullmatch(mid):
            raise Rejected("invalid_mid")
        res = await self._call_rpc("bili.updates", {"mid": mid})
        if not isinstance(res, dict) or not isinstance(res.get("videos"), list):
            raise Rejected("bilibili_schema_changed")
        to_video = _facade_attr("_to_video", _to_video)
        videos: dict[str, Video] = {}
        for item in res["videos"][:50]:
            video = to_video(item)
            if video.mid != mid:
                raise Rejected("bilibili_schema_changed")
            videos[video.bvid] = video
        return sorted(videos.values(), key=lambda v: v.published_at, reverse=True)

    async def live_info(self, room_id: str) -> dict[str, Any]:
        if not isinstance(room_id, str) or not MID_RE.fullmatch(room_id):
            raise Rejected("invalid_room_id")
        res = await self._call_rpc("bili.live_info", {"room_id": room_id})
        if not isinstance(res, dict):
            raise Rejected("bilibili_schema_changed")
        status = res.get("live_status")
        if isinstance(status, bool) or status not in {0, 1, 2}:
            raise Rejected("invalid_live_status")
        return {
            "room_id": room_id,
            "live_status": int(status),
            "title": clean_text(str(res.get("title", "")))[:120],
            "area": clean_text(str(res.get("area", "")))[:40],
        }

    async def live_status(self, room_id: str) -> int:
        return int((await self.live_info(room_id))["live_status"])
