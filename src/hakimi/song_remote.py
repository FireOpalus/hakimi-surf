"""Drive storage and isolated `song_finder` remote bridge helpers for SongLibrary."""

from __future__ import annotations

import asyncio
import copy
import logging
import os
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

from hakimi_plugin_sdk.song_matching import (
    pure_title_fallback_query,
    rank_bilibili_search_items,
)

from .security import Rejected
from .song_schemas import (
    _INBOX_STREAM_CHUNK_BYTES,
    _INBOX_STREAM_THRESHOLD_BYTES,
    _SONG_FINDER_CANDIDATE_ID_RE,
    _SONG_FINDER_UNAVAILABLE_ERRORS,
    ALLOWED_SONG_EXTENSIONS,
    MAX_LEARN_UPLOAD_BYTES,
    MAX_REF_VOICE_UPLOAD_BYTES,
    RVC_COVER_ALLOWED_GPUS,
    RVC_COVER_DEFAULT_GPU,
    RVC_COVER_FALLBACK_GPUS,
    RVC_COVER_TIMEOUT_SECONDS,
    SONG_FINDER_FETCH_ACTION,
    SONG_FINDER_MAX_AUDIO_BYTES,
    SONG_FINDER_PLUGIN_ID,
    SONG_FINDER_SEARCH_ACTION,
    SONG_FINDER_SEARCH_TIMEOUT_SECONDS,
    SONG_FINDER_TIMEOUT_SECONDS,
    SONG_FINDER_VALID_STRATEGIES,
    _accepts_kwarg,
    _safe_learn_upload_name,
    _sanitize_drive_id,
    _sha256_hex,
    normalize_song_source_candidate,
    validate_song_meta,
    validate_song_title,
)

log = logging.getLogger("hakimi")

_BILI_SEARCH_PLUGIN_ID = "bilibili_surf"
_BILI_SEARCH_RPC_METHOD = "bili.search"
_BILI_SEARCH_FETCH_LIMIT = 12
_BILI_SEARCH_KEYWORD_MAX_LEN = 80
_SAFE_REASON_CODE_RE = re.compile(r"^[a-z0-9_.-]{1,48}\Z")
_BILI_FETCH_STOP_ERRORS = frozenset({"all_providers_in_cooldown", "song_finder_remote_unavailable"})
_BILI_FETCH_CANDIDATE_RETRY_ERRORS = frozenset(
    {
        "source_not_found",
        "duration_out_of_range",
        "download_too_large",
        "transcode_failed",
        "ssrf_blocked",
    }
)


def probe_cache_context(library: Any) -> tuple[Any, ...]:
    """Build a cache invalidation key representing the active Drive configuration."""
    drive = library.drive
    if drive is None:
        return (0, False, "", "none")
    return (
        id(drive),
        library._drive_configured(),
        str(getattr(drive, "drive_songs_folder_id", "") or ""),
        str(getattr(drive, "config_source", "") or ""),
    )


async def cached_drive_probe(
    library: Any,
    key: str,
    fetcher: Callable[[], Awaitable[dict[str, Any]]],
    *,
    force_refresh: bool = False,
    should_cache: Callable[[dict[str, Any]], bool] | None = None,
) -> dict[str, Any]:
    """Double-checked TTL probe cache with generation-guarded writeback."""
    now = time.monotonic()
    ctx = library._probe_cache_context()
    if not force_refresh:
        cached = library._probe_cache.get(key)
        if cached is not None and cached[1] == ctx and now < cached[0]:
            return copy.deepcopy(cached[2])
    async with library._probe_cache_locks[key]:
        now = time.monotonic()
        ctx = library._probe_cache_context()
        if not force_refresh:
            cached = library._probe_cache.get(key)
            if cached is not None and cached[1] == ctx and now < cached[0]:
                return copy.deepcopy(cached[2])
        gen = library._probe_cache_gen[key]
        result = await fetcher()
        cacheable = should_cache(result) if should_cache is not None else True
        if library._probe_cache_gen[key] == gen and cacheable:
            library._probe_cache[key] = (
                time.monotonic() + library._probe_cache_ttl_seconds,
                library._probe_cache_context(),
                copy.deepcopy(result),
            )
        return result


async def upload_inbox_bytes(
    library: Any,
    filename: str,
    raw: bytes | bytearray | memoryview,
    *,
    mime_type: str,
    stream_threshold_bytes: int = _INBOX_STREAM_THRESHOLD_BYTES,
) -> dict[str, Any]:
    """Upload raw track bytes to Drive `inbox/` via direct Drive or legacy compute fallback."""
    if library._use_direct_drive("upload_drive_inbox"):
        total_len = len(raw)
        stream_fn = getattr(library.drive, "upload_inbox_stream", None)
        if total_len > stream_threshold_bytes and callable(stream_fn):

            async def _chunk_stream() -> AsyncIterator[bytes]:
                view = memoryview(raw)
                for offset in range(0, total_len, _INBOX_STREAM_CHUNK_BYTES):
                    yield bytes(view[offset : offset + _INBOX_STREAM_CHUNK_BYTES])

            res = await stream_fn(
                filename,
                _chunk_stream(),
                mime_type=mime_type,
                content_length=total_len,
            )
        else:
            payload = raw if isinstance(raw, bytes) else bytes(raw)
            res = await library.drive.upload_inbox_bytes(filename, payload, mime_type=mime_type)
        library.invalidate_drive_probe_cache("inbox", "storage")
        return res
    legacy_fn = getattr(library.compute, "upload_drive_inbox", None)
    if callable(legacy_fn):
        payload = raw if isinstance(raw, bytes) else bytes(raw)
        res = await legacy_fn(filename, payload, mime_type=mime_type)
        library.invalidate_drive_probe_cache("inbox", "storage")
        return res
    raise Rejected("song_drive_not_configured")


async def download_drive_song(library: Any, file_id: str, *, max_bytes: int | None = None) -> bytes:
    """Download an archived chorus or full audio file from Google Drive."""
    if library._use_direct_drive("download_drive_song"):
        if max_bytes is not None and _accepts_kwarg(library.drive.download_song, "max_bytes"):
            return await library.drive.download_song(file_id, max_bytes=max_bytes)
        return await library.drive.download_song(file_id)
    legacy_fn = getattr(library.compute, "download_drive_song", None)
    if library._compute_configured() and callable(legacy_fn):
        if max_bytes is not None and _accepts_kwarg(legacy_fn, "max_bytes"):
            return await legacy_fn(file_id, max_bytes=max_bytes)
        return await legacy_fn(file_id)
    raise Rejected("song_unavailable")


async def list_inbox(library: Any, *, force_refresh: bool = False) -> dict[str, Any]:
    """List pending original tracks in `Hakimi_Songs/inbox/` directly via SongDriveStore."""
    if library.drive is None:
        raise Rejected("song_drive_not_configured")

    async def _fetch() -> dict[str, Any]:
        tree = await library.drive.ensure_folder_tree()
        items = await library.drive.list_inbox()
        return {"items": items, "folders": tree.as_dict()}

    return await cached_drive_probe(library, "inbox", _fetch, force_refresh=force_refresh)


async def upload_inbox_stream(
    library: Any,
    filename: str,
    stream: AsyncIterator[bytes],
    *,
    mime_type: str = "application/octet-stream",
    content_length: int | None = None,
    max_bytes: int = MAX_LEARN_UPLOAD_BYTES,
) -> dict[str, Any]:
    """Stream an original track into `Hakimi_Songs/inbox/` directly via SongDriveStore."""
    if library.drive is None:
        raise Rejected("song_drive_not_configured")
    res = await library.drive.upload_inbox_stream(
        filename,
        stream,
        mime_type=mime_type,
        content_length=content_length,
        max_bytes=max_bytes,
    )
    library.invalidate_drive_probe_cache("inbox", "storage")
    return res


async def list_voices(library: Any, *, force_refresh: bool = False) -> dict[str, Any]:
    """List Zero-shot reference voice audio files and RVC models in `Hakimi_Songs/models/`."""
    if library.drive is None:
        raise Rejected("song_drive_not_configured")
    return await cached_drive_probe(
        library,
        "voices",
        library.drive.list_models_assets,
        force_refresh=force_refresh,
    )


async def upload_ref_voice_stream(
    library: Any,
    filename: str,
    stream: AsyncIterator[bytes],
    *,
    mime_type: str = "application/octet-stream",
    content_length: int | None = None,
    max_bytes: int = MAX_REF_VOICE_UPLOAD_BYTES,
) -> dict[str, Any]:
    """Stream a Zero-shot reference voice audio file into `Hakimi_Songs/models/` (<= 20 MiB)."""
    if library.drive is None:
        raise Rejected("song_drive_not_configured")
    res = await library.drive.upload_ref_voice_stream(
        filename,
        stream,
        mime_type=mime_type,
        content_length=content_length,
        max_bytes=max_bytes,
    )
    library.invalidate_drive_probe_cache("voices", "storage")
    return res


async def drive_storage_status(
    library: Any, *, probe: bool = False, force_refresh: bool = False
) -> dict[str, Any]:
    """Return Drive storage configuration and resolved folder tree independent of Colab."""
    if library.drive is None:
        return {
            "configured": False,
            "source": "none",
            "drive_songs_folder_id": "",
            "folders": None,
            "error": None,
        }
    if not probe:
        return await library.drive.status_overview(probe=False)

    async def _fetch() -> dict[str, Any]:
        if force_refresh and _accepts_kwarg(library.drive.status_overview, "force_refresh"):
            return await library.drive.status_overview(probe=True, force_refresh=True)
        return await library.drive.status_overview(probe=True)

    return await cached_drive_probe(
        library,
        "storage",
        _fetch,
        force_refresh=force_refresh,
        should_cache=lambda res: not res.get("error"),
    )


async def set_drive_folder_id(library: Any, folder_id: str | None) -> dict[str, Any]:
    """Persist or reset the `Hakimi_Songs/` root folder ID override via SongDriveStore."""
    if library.drive is None:
        raise Rejected("song_drive_not_configured")
    library.invalidate_drive_probe_cache()
    res = await library.drive.set_folder_id(folder_id)
    library.invalidate_drive_probe_cache()
    return res


def song_finder_remote_only(library: Any) -> bool:
    """Check whether song_finder remote-only mode is enabled."""
    if library._song_finder_remote_only_override is not None:
        return bool(library._song_finder_remote_only_override)
    from_settings = getattr(library.settings, "song_finder_remote_only", None)
    if isinstance(from_settings, bool):
        return from_settings
    return (os.getenv("SONG_FINDER_REMOTE_ONLY") or "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def song_finder_online(plugin_bus: Any) -> bool:
    """Return True when the isolated `song_finder` remote plugin is online and enabled."""
    if plugin_bus is None:
        return False
    has_tool = getattr(plugin_bus, "has_tool", None)
    if callable(has_tool):
        try:
            return bool(
                has_tool(
                    SONG_FINDER_PLUGIN_ID,
                    SONG_FINDER_FETCH_ACTION,
                    require_enabled=True,
                )
            )
        except TypeError:
            return bool(has_tool(SONG_FINDER_PLUGIN_ID, SONG_FINDER_FETCH_ACTION))
    is_online = getattr(plugin_bus, "is_plugin_online", None)
    if callable(is_online):
        try:
            return bool(is_online(SONG_FINDER_PLUGIN_ID, require_enabled=True))
        except TypeError:
            return bool(is_online(SONG_FINDER_PLUGIN_ID))
    return False


def song_finder_status(plugin_bus: Any, *, online: bool) -> dict[str, Any]:
    """Return non-blocking song_finder status (region, provider order, cooldowns)."""
    base: dict[str, Any] = {
        "online": online,
        "node_region": "",
        "provider_order": [],
        "providers": {},
    }
    if not online or plugin_bus is None:
        return base
    getter = getattr(plugin_bus, "get_plugin_runtime_status", None)
    if not callable(getter):
        return base
    try:
        snap = getter(SONG_FINDER_PLUGIN_ID, require_enabled=True)
    except Exception:
        return base
    if not isinstance(snap, dict):
        return base
    raw_status = snap.get("status") if isinstance(snap.get("status"), dict) else {}
    region = str(raw_status.get("node_region") or snap.get("node_region") or "").strip().upper()
    if region not in {"CN", "KR"}:
        region = ""
    order = [
        str(p)
        for p in (raw_status.get("provider_order") or [])
        if isinstance(p, str) and p in {"bilibili_public", "youtube"}
    ]
    providers_out: dict[str, dict[str, Any]] = {}
    raw_providers = raw_status.get("providers")
    if isinstance(raw_providers, dict):
        for pname, pinfo in raw_providers.items():
            if pname not in {"bilibili_public", "youtube"} or not isinstance(pinfo, dict):
                continue
            providers_out[pname] = {
                "cooling_down": bool(pinfo.get("cooling_down", False)),
                "cooldown_remaining_sec": max(0, int(pinfo.get("cooldown_remaining_sec") or 0)),
                "consecutive_risk_hits": max(0, int(pinfo.get("consecutive_risk_hits") or 0)),
                "last_error": str(pinfo.get("last_error") or "")[:80],
            }
    return {
        "online": True,
        "node_region": region,
        "provider_order": order,
        "providers": providers_out,
    }


async def _invoke_song_finder(
    library: Any,
    *,
    action: str,
    args: dict[str, Any],
    max_response_blob_bytes: int,
    timeout_sec: float,
) -> Any:
    bus = library.plugin_bus
    invoke_tool = getattr(bus, "invoke_tool", None) if bus is not None else None
    if not library._song_finder_online() or not callable(invoke_tool):
        raise Rejected("song_finder_remote_unavailable")
    try:
        return await invoke_tool(
            SONG_FINDER_PLUGIN_ID,
            action,
            args,
            max_request_blob_bytes=0,
            max_response_blob_bytes=max_response_blob_bytes,
            timeout=timeout_sec,
        )
    except asyncio.CancelledError:
        raise
    except Rejected as exc:
        reason = str(exc) or "source_not_found"
        if reason in _SONG_FINDER_UNAVAILABLE_ERRORS:
            raise Rejected("song_finder_remote_unavailable") from None
        raise Rejected(reason) from None
    except Exception:
        raise Rejected("song_finder_remote_unavailable") from None


def _pure_title_fallback_query(query: str, title: str, artist: str) -> str:
    """Return a pure-title search query when `artist` was supplied alongside the title."""
    clean_a = " ".join(str(artist or "").split()).strip()
    if not clean_a:
        return ""
    clean_t = " ".join(str(title or "").split()).strip()
    clean_q = " ".join(str(query or "").split()).strip()
    clean_a_low = clean_a.lower()
    for candidate in (clean_t, clean_q):
        if candidate and clean_a_low not in candidate.lower():
            return candidate
    stripped = re.sub(
        rf"(?i)(?:^|\s+){re.escape(clean_a)}(?:\s+|$)",
        " ",
        clean_q or clean_t,
    )
    stripped = " ".join(stripped.split()).strip()
    if (
        stripped
        and stripped.lower() != (clean_q or clean_t).lower()
        and not stripped.startswith("-")
    ):
        return stripped
    return ""


def _parse_search_candidates(raw_cands: Any) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    if not isinstance(raw_cands, list):
        return candidates
    for item in raw_cands[:10]:
        if not isinstance(item, dict):
            continue
        cid = str(item.get("candidate_id") or "").strip()
        if not _SONG_FINDER_CANDIDATE_ID_RE.fullmatch(cid):
            continue
        candidates.append(
            {
                "candidate_id": cid,
                "provider": str(item.get("provider") or "")[:32],
                "title": str(item.get("title") or "")[:160],
                "uploader": str(item.get("uploader") or "")[:80],
                "duration_sec": round(float(item.get("duration_sec") or 0.0), 1),
                "url": str(item.get("url") or "")[:240],
                "score": round(float(item.get("score") or 0.0), 2),
            }
        )
    return candidates


def _sanitize_bili_rpc_reason(exc: Exception) -> str:
    if isinstance(exc, Rejected):
        raw = str(exc).strip().lower()
        if raw and _SAFE_REASON_CODE_RE.fullmatch(raw):
            return raw
        return "rpc_rejected"
    if isinstance(exc, TimeoutError):
        return "timeout"
    return "rpc_error"


def _invoke_with_optional_timeout(
    fn: Callable[..., Awaitable[Any]],
    *args: Any,
    timeout_sec: float,
) -> Awaitable[Any]:
    if _accepts_kwarg(fn, "timeout"):
        return fn(*args, timeout=timeout_sec)
    return fn(*args)


def _resolve_bili_rpc_caller(
    bus: Any,
) -> Callable[[str, dict[str, Any], float], Awaitable[Any]] | None:
    """Resolve an online, enabled `bilibili_surf` read-only RPC caller via `PluginBus`."""
    if bus is None:
        return None
    is_online_fn = getattr(bus, "is_plugin_online", None)
    if callable(is_online_fn):
        try:
            online = bool(is_online_fn(_BILI_SEARCH_PLUGIN_ID, require_enabled=True))
        except TypeError:
            online = bool(is_online_fn(_BILI_SEARCH_PLUGIN_ID))
        if not online:
            return None

    sessions = getattr(bus, "_sessions", None)
    if isinstance(sessions, dict):
        sess = sessions.get(_BILI_SEARCH_PLUGIN_ID)
        if (
            sess is not None
            and getattr(sess, "ready", False)
            and not getattr(sess, "closed", False)
        ):
            proxy = getattr(sess, "proxy", None)
            if proxy is not None and getattr(proxy, "enabled", True):
                rpc_fn = getattr(proxy, "call_raw_rpc", None) or getattr(
                    proxy, "call_custom_rpc", None
                )
                if callable(rpc_fn):

                    async def _call_session_proxy(
                        method: str, params: dict[str, Any], timeout_sec: float
                    ) -> Any:
                        return await _invoke_with_optional_timeout(
                            rpc_fn, method, params, timeout_sec=timeout_sec
                        )

                    return _call_session_proxy

    service = getattr(bus, "service", None)
    modules = getattr(service, "modules", None) if service is not None else None
    get_mod = getattr(modules, "get", None) if modules is not None else None
    if callable(get_mod):
        mod = get_mod(_BILI_SEARCH_PLUGIN_ID)
        if mod is not None and getattr(mod, "enabled", False):
            mod_sess = getattr(mod, "_session", None)
            if mod_sess is None or (
                getattr(mod_sess, "ready", False) and not getattr(mod_sess, "closed", False)
            ):
                rpc_fn = getattr(mod, "call_raw_rpc", None) or getattr(mod, "call_custom_rpc", None)
                if callable(rpc_fn):

                    async def _call_module_proxy(
                        method: str, params: dict[str, Any], timeout_sec: float
                    ) -> Any:
                        return await _invoke_with_optional_timeout(
                            rpc_fn, method, params, timeout_sec=timeout_sec
                        )

                    return _call_module_proxy

    for attr in ("call_plugin_rpc", "call_rpc"):
        direct_fn = getattr(bus, attr, None)
        if callable(direct_fn):

            async def _call_bus_direct(
                method: str,
                params: dict[str, Any],
                timeout_sec: float,
                _fn: Callable[..., Awaitable[Any]] = direct_fn,
            ) -> Any:
                return await _invoke_with_optional_timeout(
                    _fn, _BILI_SEARCH_PLUGIN_ID, method, params, timeout_sec=timeout_sec
                )

            return _call_bus_direct
    return None


def _has_non_bilibili_song_finder_provider(library: Any) -> bool:
    """Return True when `song_finder` can still try a non-Bilibili provider (e.g. YouTube)."""
    status_fn = getattr(library, "song_finder_status", None)
    status = status_fn() if callable(status_fn) else None
    if not isinstance(status, dict) or not status.get("online", False):
        return False
    raw_order = status.get("provider_order")
    if isinstance(raw_order, (list, tuple)) and raw_order:
        return any(
            isinstance(p, str) and p.strip() and p.strip() != "bilibili_public" for p in raw_order
        )
    return True


def _allows_bilibili_search(library: Any, clean_strategy: str) -> bool:
    """Return True when Bilibili search is permitted for the requested strategy/provider order."""
    if clean_strategy == "bilibili_public":
        return True
    if clean_strategy != "auto":
        return False
    status_fn = getattr(library, "song_finder_status", None)
    status = status_fn() if callable(status_fn) else None
    if isinstance(status, dict):
        raw_order = status.get("provider_order")
        if isinstance(raw_order, (list, tuple)) and raw_order:
            return any(isinstance(p, str) and p.strip() == "bilibili_public" for p in raw_order)
    return True


async def _search_via_bilibili_rpc(
    library: Any,
    *,
    query: str,
    title: str,
    artist: str,
    limit: int,
) -> tuple[bool, list[dict[str, Any]], str]:
    """Search Bilibili via read-only `bilibili_surf` plugin-bus RPC (`bili.search`).

    Returns `(rpc_succeeded, ranked_candidates, fallback_reason)`.
    When `rpc_succeeded` is False, callers transparently fall back to `song_finder`.
    """
    settings = getattr(library, "settings", None)
    if settings is not None and not bool(getattr(settings, "bilibili_enabled", True)):
        return False, [], "bilibili_disabled"
    bus = getattr(library, "plugin_bus", None)
    rpc_caller = _resolve_bili_rpc_caller(bus)
    if rpc_caller is None:
        return False, [], "offline"

    clean_q = " ".join(str(query or "").split()).strip()
    clean_t = " ".join(str(title or "").split()).strip()
    clean_a = " ".join(str(artist or "").split()).strip()
    base_q = clean_q or clean_t
    if not base_q:
        return False, [], "invalid_query"
    if clean_a and clean_a.lower() not in base_q.lower():
        raw_primary = f"{clean_a} {base_q}"
    else:
        raw_primary = base_q
    primary_kw = " ".join(raw_primary.split()).strip()[:_BILI_SEARCH_KEYWORD_MAX_LEN].strip()
    if not primary_kw or primary_kw.startswith("-") or "://" in primary_kw:
        return False, [], "invalid_query"

    if clean_t:
        primary_title_hint = clean_t
    elif clean_a and clean_a.lower() in clean_q.lower():
        primary_title_hint = pure_title_fallback_query(clean_q, title="", artist=clean_a)
    else:
        primary_title_hint = clean_q

    timeout_sec = float(SONG_FINDER_SEARCH_TIMEOUT_SECONDS)

    async def _run_bili_search(keyword: str) -> list[dict[str, Any]]:
        res = await rpc_caller(
            _BILI_SEARCH_RPC_METHOD,
            {
                "keyword": keyword,
                "search_type": "video",
                "page": 1,
                "limit": _BILI_SEARCH_FETCH_LIMIT,
            },
            timeout_sec,
        )
        if not isinstance(res, dict) or not isinstance(res.get("items"), list):
            raise Rejected("invalid_response")
        return res["items"]

    try:
        items = await _run_bili_search(primary_kw)
        ranked = rank_bilibili_search_items(
            items,
            query=primary_kw,
            title_hint=primary_title_hint,
            artist=clean_a,
            limit=limit,
        )
        candidates = _parse_search_candidates(ranked)[:limit]

        if clean_a and (not candidates or candidates[0]["score"] <= 0.0):
            fb_raw = pure_title_fallback_query(primary_kw, title=clean_t, artist=clean_a)
            fb_kw = (
                " ".join(str(fb_raw or "").split()).strip()[:_BILI_SEARCH_KEYWORD_MAX_LEN].strip()
            )
            if (
                fb_kw
                and fb_kw.lower() != primary_kw.lower()
                and not fb_kw.startswith("-")
                and "://" not in fb_kw
            ):
                fb_items = await _run_bili_search(fb_kw)
                fb_ranked = rank_bilibili_search_items(
                    fb_items,
                    query=fb_kw,
                    title_hint=clean_t or fb_kw,
                    artist=clean_a,
                    limit=limit,
                )
                fb_candidates = _parse_search_candidates(fb_ranked)[:limit]
                if not candidates:
                    candidates = fb_candidates
                elif fb_candidates:
                    merged: dict[str, dict[str, Any]] = {
                        cand["candidate_id"]: cand for cand in candidates
                    }
                    for cand in fb_candidates:
                        cid = cand["candidate_id"]
                        prev = merged.get(cid)
                        if prev is None or cand["score"] > prev["score"]:
                            merged[cid] = cand
                    candidates = sorted(merged.values(), key=lambda c: c["score"], reverse=True)[
                        :limit
                    ]
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        reason = _sanitize_bili_rpc_reason(exc)
        log.warning("event=song_search_bili_rpc_fallback reason=%s", reason)
        return False, [], reason

    return True, candidates, ""


async def search_remote_sources(
    library: Any,
    query: str,
    *,
    title: str = "",
    artist: str = "",
    strategy: str = "auto",
    limit: int = 6,
) -> dict[str, Any]:
    """Search clean original candidates via `bilibili_surf` RPC with `song_finder` fallback."""
    clean_query = " ".join(str(query or "").split()).strip()
    if not clean_query or len(clean_query) > 160:
        raise Rejected("invalid_query")
    clean_title = validate_song_meta(title, max_len=80) if title else ""
    clean_artist = validate_song_meta(artist, max_len=60) if artist else ""
    clean_strategy = str(strategy or "auto").strip().lower() or "auto"
    if clean_strategy not in SONG_FINDER_VALID_STRATEGIES:
        raise Rejected("invalid_query")
    if isinstance(limit, bool) or not isinstance(limit, int) or not (1 <= limit <= 10):
        raise Rejected("invalid_query")

    if _allows_bilibili_search(library, clean_strategy):
        bili_ok, bili_candidates, _reason = await _search_via_bilibili_rpc(
            library,
            query=clean_query,
            title=clean_title,
            artist=clean_artist,
            limit=limit,
        )
        if bili_ok:
            if bili_candidates:
                return {
                    "query": clean_query,
                    "candidates": bili_candidates,
                    "provider_used": "bilibili_public",
                    "skipped_providers": {},
                    "song_finder": library.song_finder_status(),
                }
            if clean_strategy == "bilibili_public" or not _has_non_bilibili_song_finder_provider(
                library
            ):
                return {
                    "query": clean_query,
                    "candidates": [],
                    "provider_used": "",
                    "skipped_providers": {"bilibili_public": "no_clean_candidates"},
                    "song_finder": library.song_finder_status(),
                }

    args = {
        "query": clean_query,
        "title": clean_title or clean_query[:80],
        "artist": clean_artist,
        "strategy": clean_strategy,
        "limit": limit,
    }
    tool_res = await _invoke_song_finder(
        library,
        action=SONG_FINDER_SEARCH_ACTION,
        args=args,
        max_response_blob_bytes=0,
        timeout_sec=SONG_FINDER_SEARCH_TIMEOUT_SECONDS,
    )
    data = getattr(tool_res, "data", None)
    if not isinstance(data, dict):
        raise Rejected("song_finder_remote_unavailable")

    raw_skipped = data.get("skipped_providers")
    skipped: dict[str, str] = {}
    if isinstance(raw_skipped, dict):
        for k, v in raw_skipped.items():
            if isinstance(k, str) and k in {"bilibili_public", "youtube"}:
                skipped[k] = str(v or "")[:80]
    candidates = _parse_search_candidates(data.get("candidates"))
    provider_used = str(data.get("provider_used") or "")[:32]
    all_risk_or_cooldown = bool(skipped) and all(
        reason.startswith(("cooldown:", "risk_control:")) for reason in skipped.values()
    )
    if (
        not candidates
        and clean_artist
        and not bool(data.get("fallback_attempted"))
        and not all_risk_or_cooldown
    ):
        fallback_query = _pure_title_fallback_query(clean_query, clean_title, clean_artist)
        if fallback_query:
            log.info("event=song_finder_artist_fallback action=%s", SONG_FINDER_SEARCH_ACTION)
            fb_res = await _invoke_song_finder(
                library,
                action=SONG_FINDER_SEARCH_ACTION,
                args={
                    "query": fallback_query,
                    "title": clean_title or fallback_query[:80],
                    "artist": "",
                    "strategy": clean_strategy,
                    "limit": limit,
                },
                max_response_blob_bytes=0,
                timeout_sec=SONG_FINDER_SEARCH_TIMEOUT_SECONDS,
            )
            fb_data = getattr(fb_res, "data", None)
            if isinstance(fb_data, dict):
                candidates = _parse_search_candidates(fb_data.get("candidates"))
                provider_used = str(fb_data.get("provider_used") or "")[:32]
                raw_fb_skipped = fb_data.get("skipped_providers")
                skipped = {}
                if isinstance(raw_fb_skipped, dict):
                    for k, v in raw_fb_skipped.items():
                        if isinstance(k, str) and k in {"bilibili_public", "youtube"}:
                            skipped[k] = str(v or "")[:80]
    return {
        "query": clean_query,
        "candidates": candidates,
        "provider_used": provider_used,
        "skipped_providers": skipped,
        "song_finder": library.song_finder_status(),
    }


async def _unpack_fetched_song_blob(
    tool_res: Any,
    *,
    clean_title: str,
    effective_query: str,
    max_learn_upload_bytes: int,
) -> tuple[bytes, str, str, str, dict[str, Any]]:
    raw_blob = getattr(tool_res, "blob", None)
    meta = getattr(tool_res, "data", None)
    meta_dict = meta if isinstance(meta, dict) else {}
    if not isinstance(raw_blob, (bytes, bytearray, memoryview)) or not raw_blob:
        raise Rejected("source_not_found")

    raw_bytes = raw_blob if isinstance(raw_blob, bytes) else bytes(raw_blob)
    if len(raw_bytes) > SONG_FINDER_MAX_AUDIO_BYTES or len(raw_bytes) > max_learn_upload_bytes:
        raise Rejected("download_too_large")

    expected_sha = str(meta_dict.get("sha256") or "").strip().lower()
    if expected_sha and (await asyncio.to_thread(_sha256_hex, raw_bytes)) != expected_sha:
        raise Rejected("song_finder_remote_unavailable")

    fallback_stem = clean_title or effective_query or "source_track"
    fname_hint = str(
        getattr(tool_res, "blob_filename", "") or meta_dict.get("filename") or ""
    ).strip()
    if not fname_hint:
        fmt_hint = str(meta_dict.get("format") or "m4a").strip().lower().lstrip(".")
        if fmt_hint not in ALLOWED_SONG_EXTENSIONS:
            fmt_hint = "m4a"
        fname_hint = f"{fallback_stem}.{fmt_hint}"

    safe_name, mime_type = _safe_learn_upload_name(fname_hint, fallback_stem)
    provider_name = str(meta_dict.get("provider") or "remote").strip()[:32] or "remote"
    return raw_bytes, safe_name, mime_type, provider_name, meta_dict


async def fetch_remote_song_source(
    library: Any,
    clean_title: str,
    clean_artist: str,
    *,
    query: str = "",
    candidate_id: str = "",
    strategy: str = "auto",
    max_learn_upload_bytes: int = MAX_LEARN_UPLOAD_BYTES,
) -> tuple[bytes, str, str, str, dict[str, Any]]:
    """Fetch clean original audio strictly from the isolated `song_finder` plugin.

    Never falls back to delegating source search to Colab: resource preparation
    must succeed before any GPU job is created in `colab_compute`.
    """
    bus = library.plugin_bus
    invoke_tool = getattr(bus, "invoke_tool", None) if bus is not None else None
    if not library._song_finder_online() or not callable(invoke_tool):
        raise Rejected("song_finder_remote_unavailable")

    clean_strategy = str(strategy or "auto").strip().lower() or "auto"
    if clean_strategy not in SONG_FINDER_VALID_STRATEGIES:
        raise Rejected("invalid_query")
    clean_candidate = str(candidate_id or "").strip()
    if clean_candidate and not _SONG_FINDER_CANDIDATE_ID_RE.fullmatch(clean_candidate):
        raise Rejected("invalid_query")

    effective_query = str(query or clean_title).strip()
    args: dict[str, Any] = {
        "query": effective_query,
        "title": clean_title,
        "artist": clean_artist,
        "strategy": clean_strategy,
        "preferred_format": "m4a",
        "max_bytes": SONG_FINDER_MAX_AUDIO_BYTES,
    }
    if clean_candidate:
        args["candidate_id"] = clean_candidate
    elif _allows_bilibili_search(library, clean_strategy):
        bili_ok, bili_candidates, _reason = await _search_via_bilibili_rpc(
            library,
            query=effective_query,
            title=clean_title,
            artist=clean_artist,
            limit=3,
        )
        if bili_ok:
            if bili_candidates:
                last_err: Rejected | None = None
                for cand in bili_candidates[:3]:
                    cid = str(cand.get("candidate_id") or "").strip()
                    if not cid:
                        continue
                    try:
                        tool_res = await _invoke_song_finder(
                            library,
                            action=SONG_FINDER_FETCH_ACTION,
                            args={**args, "candidate_id": cid},
                            max_response_blob_bytes=SONG_FINDER_MAX_AUDIO_BYTES,
                            timeout_sec=SONG_FINDER_TIMEOUT_SECONDS,
                        )
                        (
                            raw_bytes,
                            safe_name,
                            mime_type,
                            provider_name,
                            meta_dict,
                        ) = await _unpack_fetched_song_blob(
                            tool_res,
                            clean_title=clean_title,
                            effective_query=effective_query,
                            max_learn_upload_bytes=max_learn_upload_bytes,
                        )
                    except Rejected as exc:
                        code = str(exc) or "source_not_found"
                        if code in _BILI_FETCH_STOP_ERRORS:
                            raise
                        if code in _BILI_FETCH_CANDIDATE_RETRY_ERRORS:
                            last_err = exc
                            continue
                        raise
                    if not meta_dict.get("uploader") and cand.get("uploader"):
                        meta_dict = {**meta_dict, "uploader": cand["uploader"]}
                    if not meta_dict.get("title") and cand.get("title"):
                        meta_dict = {**meta_dict, "title": cand["title"]}
                    return raw_bytes, safe_name, mime_type, provider_name, meta_dict
                if last_err is not None:
                    raise last_err
                raise Rejected("source_not_found")
            if clean_strategy == "bilibili_public" or not _has_non_bilibili_song_finder_provider(
                library
            ):
                raise Rejected("source_not_found")

    try:
        tool_res = await _invoke_song_finder(
            library,
            action=SONG_FINDER_FETCH_ACTION,
            args=args,
            max_response_blob_bytes=SONG_FINDER_MAX_AUDIO_BYTES,
            timeout_sec=SONG_FINDER_TIMEOUT_SECONDS,
        )
    except Rejected as exc:
        if str(exc) != "source_not_found" or clean_candidate or not clean_artist:
            raise
        fallback_query = _pure_title_fallback_query(effective_query, clean_title, clean_artist)
        if not fallback_query:
            raise
        log.info("event=song_finder_artist_fallback action=%s", SONG_FINDER_FETCH_ACTION)
        fallback_args = {
            **args,
            "query": fallback_query,
            "title": clean_title or fallback_query[:80],
            "artist": "",
        }
        tool_res = await _invoke_song_finder(
            library,
            action=SONG_FINDER_FETCH_ACTION,
            args=fallback_args,
            max_response_blob_bytes=SONG_FINDER_MAX_AUDIO_BYTES,
            timeout_sec=SONG_FINDER_TIMEOUT_SECONDS,
        )
    return await _unpack_fetched_song_blob(
        tool_res,
        clean_title=clean_title,
        effective_query=effective_query,
        max_learn_upload_bytes=max_learn_upload_bytes,
    )


async def fetch_remote_source_to_inbox(
    library: Any,
    query: str = "",
    *,
    title: str = "",
    artist: str = "",
    candidate_id: str = "",
    strategy: str = "auto",
) -> dict[str, Any]:
    """Download a clean source via `song_finder` into Drive `inbox/` without Colab."""
    clean_candidate = str(candidate_id or "").strip()
    if clean_candidate and not _SONG_FINDER_CANDIDATE_ID_RE.fullmatch(clean_candidate):
        raise Rejected("invalid_query")
    clean_query = " ".join(str(query or "").split()).strip()
    clean_title = validate_song_title(title) if title and str(title).strip() else ""
    if not clean_candidate and not clean_query and not clean_title:
        raise Rejected("invalid_query")
    clean_artist = validate_song_meta(artist, max_len=60) if artist else ""

    if not library._use_direct_drive("upload_drive_inbox") and not callable(
        getattr(library.compute, "upload_drive_inbox", None)
    ):
        raise Rejected("song_drive_not_configured")

    (
        raw_source,
        safe_name,
        mime_type,
        source_provider,
        meta_dict,
    ) = await library._fetch_remote_song_source(
        clean_title or clean_query[:60],
        clean_artist,
        query=clean_query,
        candidate_id=clean_candidate,
        strategy=strategy,
    )
    uploaded = await library._upload_inbox_bytes(safe_name, raw_source, mime_type=mime_type)
    raw_file_id = uploaded.get("file_id") if isinstance(uploaded, dict) else ""
    file_id = _sanitize_drive_id(raw_file_id)
    if not file_id:
        raise Rejected("song_drive_invalid_file")
    out_name = str(uploaded.get("name") or safe_name)
    log.info(
        "event=song_finder_saved_to_inbox provider=%s bytes=%d candidate=%s",
        source_provider,
        len(raw_source),
        bool(clean_candidate),
    )
    return {
        "file_id": file_id,
        "name": out_name,
        "size": len(raw_source),
        "provider": source_provider,
        "title": str(meta_dict.get("title") or clean_title or clean_query)[:160],
        "uploader": str(meta_dict.get("uploader") or "")[:80],
        "duration_sec": round(float(meta_dict.get("duration_sec") or 0.0), 1),
        "song_finder": library.song_finder_status(),
    }


def learn_gpu_policy(compute: Any) -> dict[str, Any]:
    """Return the active GPU policy for `rvc_cover` learning jobs."""
    spec: Any = None
    get_spec = getattr(compute, "get_job_type_spec", None)
    if callable(get_spec):
        spec = get_spec("rvc_cover")
    if isinstance(spec, dict):
        default_gpu = str(spec.get("default_gpu") or RVC_COVER_DEFAULT_GPU).strip().upper()
        raw_fallbacks = spec.get("fallback_gpus")
        fallback_gpus = (
            [str(g).strip().upper() for g in raw_fallbacks if str(g).strip()]
            if isinstance(raw_fallbacks, (list, tuple))
            else list(RVC_COVER_FALLBACK_GPUS)
        )
        raw_allowed = spec.get("allowed_gpus")
        allowed_gpus = (
            [str(g).strip().upper() for g in raw_allowed if str(g).strip()]
            if isinstance(raw_allowed, (list, tuple))
            else list(RVC_COVER_ALLOWED_GPUS)
        )
        raw_timeout = spec.get("timeout_seconds")
        timeout_seconds = (
            int(raw_timeout)
            if (
                isinstance(raw_timeout, int)
                and not isinstance(raw_timeout, bool)
                and raw_timeout > 0
            )
            else RVC_COVER_TIMEOUT_SECONDS
        )
        return {
            "default_gpu": default_gpu or RVC_COVER_DEFAULT_GPU,
            "fallback_gpus": fallback_gpus,
            "allowed_gpus": allowed_gpus or list(RVC_COVER_ALLOWED_GPUS),
            "timeout_seconds": timeout_seconds,
        }
    return {
        "default_gpu": RVC_COVER_DEFAULT_GPU,
        "fallback_gpus": list(RVC_COVER_FALLBACK_GPUS),
        "allowed_gpus": list(RVC_COVER_ALLOWED_GPUS),
        "timeout_seconds": RVC_COVER_TIMEOUT_SECONDS,
    }


async def resolve_learn_ref_voice(
    library: Any,
    *,
    clean_engine: str,
    ref_audio_file_id: str,
    ref_voice: str,
    payload: dict[str, Any],
) -> None:
    """Pre-validate zero-shot reference voice asset in Drive before source preparation."""
    drive = library.drive
    drive_ready = drive is not None and bool(getattr(drive, "configured", lambda: False)())
    if not drive_ready or clean_engine == "rvc":
        return
    resolve_ref_fn = getattr(drive, "resolve_ref_voice", None)
    if not callable(resolve_ref_fn):
        return
    ref_meta = await resolve_ref_fn(file_id=ref_audio_file_id, filename=ref_voice)
    if not isinstance(ref_meta, dict):
        return
    resolved_ref_id = _sanitize_drive_id(ref_meta.get("id") or "")
    resolved_ref_name = str(ref_meta.get("name") or ref_voice).strip()
    if resolved_ref_id:
        payload["ref_audio_file_id"] = resolved_ref_id
    if resolved_ref_name:
        payload["ref_voice"] = resolved_ref_name


async def prepare_learn_source(
    library: Any,
    *,
    clean_title: str,
    clean_artist: str,
    prepared_upload: tuple[bytes | bytearray | memoryview, str, str] | None,
    inbox_filename: str,
    inbox_file_id: str,
    payload: dict[str, Any],
    candidate_id: str = "",
) -> None:
    """Resolve or upload the original source track into Drive `inbox/` for a Colab cover job."""
    if prepared_upload is not None:
        raw, safe_name, mime_type = prepared_upload
        uploaded = await library._upload_inbox_bytes(safe_name, raw, mime_type=mime_type)
        raw_file_id = uploaded.get("file_id") if isinstance(uploaded, dict) else ""
        file_id = _sanitize_drive_id(raw_file_id)
        if not file_id:
            raise Rejected("song_drive_invalid_file")
        payload["inbox_file_id"] = file_id
        payload["inbox_filename"] = str(uploaded.get("name") or safe_name)
        payload["auto_search"] = False
        return

    if inbox_filename or inbox_file_id:
        resolved_inbox_id = inbox_file_id
        resolved_inbox_name = inbox_filename
        drive = library.drive
        drive_ready = drive is not None and bool(getattr(drive, "configured", lambda: False)())
        if drive_ready:
            resolve_inbox_fn = getattr(drive, "resolve_inbox_file", None)
            if callable(resolve_inbox_fn):
                inbox_meta = await resolve_inbox_fn(
                    file_id=inbox_file_id,
                    filename=inbox_filename,
                )
                if isinstance(inbox_meta, dict):
                    resolved_inbox_id = _sanitize_drive_id(inbox_meta.get("id") or inbox_file_id)
                    resolved_inbox_name = str(inbox_meta.get("name") or inbox_filename).strip()
        if resolved_inbox_name:
            payload["inbox_filename"] = resolved_inbox_name
        if resolved_inbox_id:
            payload["inbox_file_id"] = resolved_inbox_id
        payload["auto_search"] = False
        return

    clean_candidate = normalize_song_source_candidate(candidate_id)
    if clean_candidate:
        (
            raw_source,
            safe_name,
            mime_type,
            source_provider,
            _meta_dict,
        ) = await library._fetch_remote_song_source(
            clean_title,
            clean_artist,
            candidate_id=clean_candidate,
        )
    else:
        (
            raw_source,
            safe_name,
            mime_type,
            source_provider,
            _meta_dict,
        ) = await library._fetch_remote_song_source(clean_title, clean_artist)
    uploaded = await library._upload_inbox_bytes(safe_name, raw_source, mime_type=mime_type)
    raw_file_id = uploaded.get("file_id") if isinstance(uploaded, dict) else ""
    file_id = _sanitize_drive_id(raw_file_id)
    if not file_id:
        raise Rejected("song_drive_invalid_file")
    payload["inbox_file_id"] = file_id
    payload["inbox_filename"] = str(uploaded.get("name") or safe_name)
    payload["auto_search"] = False
    log.info(
        "event=song_learn_source_resolved source=song_finder provider=%s bytes=%d candidate=%s",
        source_provider,
        len(raw_source),
        bool(clean_candidate),
    )
