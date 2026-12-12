"""PluginBus draft-creation and Owner Bilibili DM video frame handlers."""

from __future__ import annotations

import asyncio
import inspect
import json
import time
import uuid
from typing import Any

from hakimi_plugin_sdk.bili_common import BVID_RE, MID_RE

from .bili_bridge_common import (
    _MAX_OWNER_DM_SEEN,
    _OWNER_DM_SEEN_TTL_SECONDS,
    _clean_policy_dict,
    _env_policy_dict,
    _extract_frame_body,
    _facade_attr,
    log,
)
from .budget_policy import PATROL_LANE
from .output_links import filter_reply_links
from .security import Rejected, clean_text, configured_secrets, safe_output
from .social import owner_target
from .work_usage import model_work


async def _load_bus_bili_policy(bus: Any) -> dict[str, Any]:
    """Read current validated BiliPolicy directly from kernel store for frame-level gating."""
    watcher = getattr(bus.service, "bili_watcher", None)
    if watcher is not None and hasattr(watcher, "load_effective_policy"):
        return await watcher.load_effective_policy()
    env_policy_fn = _facade_attr("_env_policy_dict", _env_policy_dict)
    clean_policy_fn = _facade_attr("_clean_policy_dict", _clean_policy_dict)
    env_policy = env_policy_fn(bus.s)
    async with bus.store.lock:
        if await bus.table_exists("plugin_kv_state"):
            row = await bus.store.one(
                "SELECT payload FROM plugin_kv_state WHERE plugin_id=? AND state_key=?",
                ("bilibili_surf", "policy"),
            )
            if row is not None:
                try:
                    saved = bus.store.vault.open("plugin-kv:bilibili_surf:policy", row[0])
                except Exception:
                    saved = None
                if isinstance(saved, dict):
                    cleaned = {
                        k: v for k, v in saved.items() if k not in {"times", "jitter_minutes"}
                    }
                    return clean_policy_fn(cleaned, env_policy)
        if await bus.table_exists("admin_config"):
            row = await bus.store.one("SELECT payload FROM admin_config WHERE key='bili_account'")
            if row is not None:
                try:
                    saved = bus.store.vault.open("admin:bili_account", row[0])
                except Exception:
                    saved = None
                if isinstance(saved, dict):
                    cleaned = {
                        k: v for k, v in saved.items() if k not in {"times", "jitter_minutes"}
                    }
                    return clean_policy_fn(cleaned, env_policy)
    return env_policy


async def _handle_bili_draft_create(bus: Any, session: Any, frame: dict[str, Any]) -> None:
    if session.plugin_id != "bilibili_surf" or session.proxy is None:
        raise Rejected("plugin_scope_rejected")
    req_id = frame.get("id")
    if not isinstance(req_id, str) or not req_id.strip() or len(req_id) > 128:
        raise Rejected("plugin_invalid_schema")
    if not session.proxy.enabled:
        await bus.send_frame(
            session,
            {"type": "kernel.result", "id": req_id, "ok": False, "error": "module_disabled"},
        )
        return

    load_policy_fn = _facade_attr("_load_bus_bili_policy", _load_bus_bili_policy)
    policy = await load_policy_fn(bus)
    if not policy.get("allow_dynamic_draft", False):
        await bus.send_frame(
            session,
            {
                "type": "kernel.result",
                "id": req_id,
                "ok": False,
                "error": "bili_dynamic_draft_disabled",
            },
        )
        return

    drafts = getattr(bus.service, "bili_drafts", None)
    if drafts is None:
        await bus.send_frame(
            session,
            {
                "type": "kernel.result",
                "id": req_id,
                "ok": False,
                "error": "bili_drafts_unavailable",
            },
        )
        return

    extract_body_fn = _facade_attr("_extract_frame_body", _extract_frame_body)
    body = extract_body_fn(frame, "text")
    raw_text = body.get("text")
    raw_source = str(body.get("source") or "patrol").strip().lower()
    if raw_source in {"admin", "owner_private", "owner_chat"}:
        raw_source = "plugin"
    raw_images = body.get("images")
    if raw_images is not None and not isinstance(raw_images, list):
        await bus.send_frame(
            session,
            {
                "type": "kernel.result",
                "id": req_id,
                "ok": False,
                "error": "bili_draft_image_invalid",
            },
        )
        return
    daily_limit = max(1, min(5, int(policy.get("daily_draft_limit", 2))))

    try:
        draft = await drafts.create_draft(
            text=raw_text,
            source=raw_source,
            topic_hint=str(body.get("topic_hint") or ""),
            source_ref=str(body.get("source_ref") or ""),
            images=raw_images,
            budget_lane=PATROL_LANE,
            daily_limit=daily_limit,
            daily_limit_exclude_sources=("admin", "owner_chat"),
        )
    except Rejected as exc:
        await bus.send_frame(
            session,
            {"type": "kernel.result", "id": req_id, "ok": False, "error": str(exc)},
        )
        return
    except Exception:
        await bus.send_frame(
            session,
            {
                "type": "kernel.result",
                "id": req_id,
                "ok": False,
                "error": "bili_draft_create_failed",
            },
        )
        return

    await bus.send_frame(
        session,
        {"type": "kernel.result", "id": req_id, "ok": True, "result": {"draft": draft}},
    )


async def _send_owner_bili_dm_reply(
    service: Any,
    *,
    owner_uid: str,
    text: str,
    now: float,
) -> None:
    """Optional Bilibili DM reply strictly restricted to verified `owner_bili_uid`."""
    if not MID_RE.fullmatch(owner_uid):
        return
    nt = getattr(service, "node_transport", None)
    if nt is None or not nt.connected():
        return
    watcher = getattr(service, "bili_watcher", None)
    if watcher is None:
        return
    try:
        if hasattr(watcher, "publish_credentials"):
            cookies = await watcher.publish_credentials()
        else:
            cookies = dict(getattr(watcher, "creds", {}) or {})
    except Exception:
        return
    bili_jct = str(cookies.get("bili_jct") or "")
    if not cookies.get("sessdata") or not bili_jct:
        return
    self_mid = ""
    if hasattr(watcher, "_load_account_state_from_store"):
        try:
            acc_state = await watcher._load_account_state_from_store() or {}
            acc = acc_state.get("account")
            if isinstance(acc, dict):
                self_mid = str(acc.get("mid") or "").strip()
        except Exception:
            self_mid = ""
    elif isinstance(getattr(watcher, "account", None), dict):
        self_mid = str(watcher.account.get("mid") or "").strip()
    if not MID_RE.fullmatch(self_mid):
        return
    cfg_secrets_fn = _facade_attr("configured_secrets", configured_secrets)
    safe_out_fn = _facade_attr("safe_output", safe_output)
    dm_secrets = list(getattr(service, "secrets", ()) or ())
    for item in cfg_secrets_fn(service.s):
        if item and item not in dm_secrets:
            dm_secrets.append(item)
    for cookie_val in cookies.values():
        if isinstance(cookie_val, str) and cookie_val and cookie_val not in dm_secrets:
            dm_secrets.append(cookie_val)
    try:
        short_reply = safe_out_fn(clean_text(text), dm_secrets, limit=240)
    except Rejected:
        return
    if not short_reply:
        return
    dev_id = str(uuid.uuid5(uuid.NAMESPACE_DNS, f"hakimi-bili-dm-{self_mid}")).upper()
    try:
        await nt.call(
            "bili.request",
            {
                "origin": "vc",
                "method": "POST",
                "path": "/web_im/v1/web_im/send_msg",
                "post": {
                    "msg[sender_uid]": self_mid,
                    "msg[receiver_id]": owner_uid,
                    "msg[receiver_type]": "1",
                    "msg[msg_type]": "1",
                    "msg[msg_status]": "0",
                    "msg[dev_id]": dev_id,
                    "msg[timestamp]": str(int(now)),
                    "msg[content]": json.dumps({"content": short_reply}, ensure_ascii=False),
                    "csrf": bili_jct,
                    "csrf_token": bili_jct,
                },
                "cookies": cookies,
            },
            timeout=20.0,
        )
    except Exception:
        log.info("event=bili_owner_dm_reply_failed")


async def _process_owner_dm_video(
    service: Any,
    *,
    bvid: str,
    page: int,
    title: str,
    seqno: str,
    policy: dict[str, Any],
) -> None:
    sem = getattr(service, "_owner_dm_video_sem", None)
    if sem is None:
        sem = asyncio.Semaphore(1)
        service._owner_dm_video_sem = sem
    async with sem:
        owner_uid = str(policy.get("owner_bili_uid") or "").strip()
        if not policy.get("enable_owner_dm_watch", False) or not MID_RE.fullmatch(owner_uid):
            return
        time_mod = _facade_attr("time", time)
        owner_target_fn = _facade_attr("owner_target", owner_target)
        model_work_fn = _facade_attr("model_work", model_work)
        filter_links_fn = _facade_attr("filter_reply_links", filter_reply_links)
        send_dm_reply_fn = _facade_attr("_send_owner_bili_dm_reply", _send_owner_bili_dm_reply)
        now = time_mod.time()
        owner_msg = owner_target_fn(
            service.s,
            getattr(service.s, "owner_delivery_platform", "onebot"),
            now,
            f"bili-owner-dm:{bvid}",
        )
        if owner_msg is None:
            log.info("event=bili_owner_dm_video_no_owner_target")
            return
        subject = service.store.subject(owner_msg)
        video_obj: Any = {"bvid": bvid, "title": title, "description": ""}
        bili = getattr(service, "bili", None)
        if bili is not None and hasattr(bili, "video"):
            try:
                video_obj = await bili.video(bvid)
            except Exception:
                pass
        watcher = getattr(service, "bili_watcher", None)
        if watcher is None or not hasattr(watcher, "public_material"):
            return
        pm_fn = watcher.public_material
        try:
            pm_params = inspect.signature(pm_fn).parameters
            if "page" in pm_params:
                material = await pm_fn(video_obj, page=page)
            else:
                material = await pm_fn(video_obj)
        except Exception:
            log.info("event=bili_owner_dm_material_failed")
            return
        if not isinstance(material, dict):
            return
        enriched = {
            **material,
            "page": page,
            "owner_dm_share": True,
        }
        if title and not enriched.get("title"):
            enriched["title"] = title
        watch = getattr(service, "video_watch", None)
        if watch is None or not hasattr(watch, "analyze"):
            return
        try:
            with model_work_fn("bili.owner_dm_video", f"{bvid}:p{page}:{seqno or '0'}"):
                analysis = await watch.analyze(
                    bvid,
                    enriched,
                    subject,
                    PATROL_LANE,
                    message=owner_msg,
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            log.info("event=bili_owner_dm_analyze_failed")
            return
        clean_analysis = filter_links_fn(str(analysis.text or ""), public=False)
        if not clean_analysis:
            return
        page_tag = f" P{page}" if page > 1 else ""
        reaction_text = service.output(
            f"收到你在 B 站发来的视频啦（{bvid}{page_tag}）~\n{clean_analysis}"
        )
        if hasattr(service.store, "save_report"):
            try:
                await service.store.save_report(subject, reaction_text, public=False)
            except Exception:
                pass
        proactive = getattr(service, "proactive", None)
        if (
            proactive is not None
            and getattr(proactive, "configured", False)
            and getattr(proactive, "delivery_enabled", False)
        ):
            dm_key = service.store.vault.digest(
                "bili-owner-dm", bvid, page, seqno or int(now // 300)
            )
            try:
                await proactive.enqueue("patrol", reaction_text, key=dm_key, expires=now + 7200)
            except Rejected:
                pass
        if (
            policy.get("allow_owner_dm_reply") is True
            and policy.get("enable_owner_dm_watch") is True
            and MID_RE.fullmatch(owner_uid)
        ):
            await send_dm_reply_fn(
                service,
                owner_uid=owner_uid,
                text=clean_analysis,
                now=now,
            )


async def _handle_bili_owner_dm_video(bus: Any, session: Any, frame: dict[str, Any]) -> None:
    if session.plugin_id != "bilibili_surf" or session.proxy is None:
        raise Rejected("plugin_scope_rejected")
    req_id = frame.get("id")
    if req_id is not None and (
        not isinstance(req_id, str) or not req_id.strip() or len(req_id) > 128
    ):
        raise Rejected("plugin_invalid_schema")

    async def _reply(ok: bool, *, result: Any = None, error: str | None = None) -> None:
        if not isinstance(req_id, str) or not req_id:
            return
        payload_frame: dict[str, Any] = {"type": "kernel.result", "id": req_id, "ok": ok}
        if ok:
            payload_frame["result"] = result
        else:
            payload_frame["error"] = error or "bili_owner_dm_rejected"
        await bus.send_frame(session, payload_frame)

    if not session.proxy.enabled:
        await _reply(False, error="module_disabled")
        return

    load_policy_fn = _facade_attr("_load_bus_bili_policy", _load_bus_bili_policy)
    policy = await load_policy_fn(bus)
    owner_uid = str(policy.get("owner_bili_uid") or "").strip()
    if not policy.get("enable_owner_dm_watch", False) or not MID_RE.fullmatch(owner_uid):
        await _reply(False, error="owner_dm_watch_disabled")
        return

    extract_body_fn = _facade_attr("_extract_frame_body", _extract_frame_body)
    body = extract_body_fn(frame, "bvid")
    raw_sender = body.get("sender_uid")
    if raw_sender is not None and str(raw_sender).strip():
        if str(raw_sender).strip() != owner_uid:
            await _reply(False, error="owner_dm_sender_mismatch")
            return

    bvid = str(body.get("bvid") or "").strip()
    if not BVID_RE.fullmatch(bvid):
        await _reply(False, error="invalid_bvid")
        return

    raw_page = body.get("page", 1)
    if isinstance(raw_page, bool) or not isinstance(raw_page, int) or not (1 <= raw_page <= 999):
        page = 1
    else:
        page = raw_page
    title = clean_text(str(body.get("title") or ""))[:150]
    seqno = clean_text(str(body.get("seqno") or ""))[:64]

    seen: dict[str, float] = getattr(bus.service, "_bili_owner_dm_seen", None)
    if seen is None:
        seen = {}
        bus.service._bili_owner_dm_seen = seen
    dm_ttl = _facade_attr("_OWNER_DM_SEEN_TTL_SECONDS", _OWNER_DM_SEEN_TTL_SECONDS)
    max_seen = _facade_attr("_MAX_OWNER_DM_SEEN", _MAX_OWNER_DM_SEEN)
    now = bus.clock()
    for old_k in [k for k, ts in seen.items() if now - ts > dm_ttl]:
        seen.pop(old_k, None)
    dedupe_key = f"{bvid}:{page}:{seqno}" if seqno else f"{bvid}:{page}"
    if dedupe_key in seen:
        await _reply(True, result={"accepted": True, "deduped": True, "bvid": bvid, "page": page})
        return
    if len(seen) >= max_seen:
        seen.pop(next(iter(seen)))
    seen[dedupe_key] = now

    process_dm_fn = _facade_attr("_process_owner_dm_video", _process_owner_dm_video)
    coro = process_dm_fn(
        bus.service,
        bvid=bvid,
        page=page,
        title=title,
        seqno=seqno,
        policy=policy,
    )
    if hasattr(bus.service, "background"):
        bus.service.background(coro)
    else:
        asyncio.create_task(coro)
    await _reply(True, result={"accepted": True, "deduped": False, "bvid": bvid, "page": page})
