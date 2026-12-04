"""Strictly anonymous public Bilibili audio search & DASH stream fetcher.

Uses only public unauthenticated endpoints, anonymous `/x/frontend/finger/spi` guest
`buvid3`/`buvid4`, an independent HTTP client, stateless zero-dep WBI signing from
`hakimi_plugin_sdk.bili_wbi`, and a strict CDN domain allowlist.
Never touches patrol modules, account cookies, or shared cooldown state.
"""

from __future__ import annotations

import asyncio
import json
import math
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from hakimi_plugin_sdk.bili_common import (
    API_ORIGIN,
    SPI_PATH,
)
from hakimi_plugin_sdk.bili_wbi import (
    wbi_keys as sdk_wbi_keys,
)
from hakimi_plugin_sdk.bili_wbi import (
    wbi_sign as sdk_wbi_sign,
)
from hakimi_plugin_sdk.song_matching import (
    MAX_SOURCE_DURATION_SEC,
    MIN_SOURCE_DURATION_SEC,
    is_clean_source_candidate,
    parse_duration_seconds,
    score_candidate,
    strip_html_tags,
)

from .common import (
    _ANON_BUVID_VAL_RE,
    _BILI_RISK_API_CODES,
    _BVID_RE,
    _PUBLIC_USER_AGENT,
    DEFAULT_DOWNLOAD_TIMEOUT_SEC,
    DEFAULT_MAX_DOWNLOAD_BYTES,
    MAX_HTTP_JSON_BYTES,
    MAX_SEARCH_LIMIT,
    MIN_DOWNLOAD_BYTES,
    MIN_OUTPUT_BYTES_LIMIT,
    ProviderRiskControlError,
    SongCandidate,
    SongFinderError,
    validate_bili_cdn_url,
)
from .media import _AsyncBufferedFileWriter


def _extract_dash_audio_urls(play_data: dict[str, Any]) -> list[str]:
    dash = play_data["data"].get("dash")
    audio_list = dash.get("audio") if isinstance(dash, dict) else None
    if not isinstance(audio_list, list) or not audio_list:
        return []
    ordered_streams = sorted(
        (s for s in audio_list if isinstance(s, dict)),
        key=lambda s: int(s.get("bandwidth") or 0),
        reverse=True,
    )
    urls: list[str] = []
    for stream in ordered_streams[:3]:
        for key in ("baseUrl", "base_url"):
            u = stream.get(key)
            if isinstance(u, str) and u.strip():
                urls.append(u.strip())
        for key in ("backupUrl", "backup_url"):
            bu = stream.get(key)
            if isinstance(bu, list):
                urls.extend(u.strip() for u in bu if isinstance(u, str) and u.strip())
    return urls


def _filter_validated_cdn_urls(raw_urls: list[str]) -> list[str]:
    validated: list[str] = []
    seen: set[str] = set()
    for raw_url in raw_urls:
        try:
            safe = validate_bili_cdn_url(raw_url)
        except SongFinderError:
            continue
        if safe not in seen:
            seen.add(safe)
            validated.append(safe)
    return validated


class BilibiliPublicProvider:
    """Strictly anonymous, zero-cookie public audio search & DASH stream fetcher.

    Uses only public unauthenticated endpoints, an independent HTTP client, independent UA,
    and a strict CDN domain allowlist. Never touches any account credentials or patrol state.
    """

    provider_id = "bilibili_public"

    _SPI_URL = f"{API_ORIGIN}{SPI_PATH}"
    _NAV_URL = f"{API_ORIGIN}/x/web-interface/nav"
    _SEARCH_URL = f"{API_ORIGIN}/x/web-interface/wbi/search/type"
    _VIEW_URL = f"{API_ORIGIN}/x/web-interface/view"
    _PAGELIST_URL = f"{API_ORIGIN}/x/player/pagelist"
    _PLAYURL_URL = f"{API_ORIGIN}/x/player/wbi/playurl"
    _ANON_BUVID_TTL_SEC = 21600.0

    def __init__(
        self,
        *,
        http: httpx.AsyncClient | None = None,
        max_download_bytes: int = DEFAULT_MAX_DOWNLOAD_BYTES,
        min_duration_sec: float = float(MIN_SOURCE_DURATION_SEC),
        max_duration_sec: float = float(MAX_SOURCE_DURATION_SEC),
        download_timeout_sec: float = DEFAULT_DOWNLOAD_TIMEOUT_SEC,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._owns_http = http is None
        self.http = (
            http
            if http is not None
            else httpx.AsyncClient(
                follow_redirects=False,
                trust_env=False,
                timeout=httpx.Timeout(20.0, connect=10.0),
                headers={"User-Agent": _PUBLIC_USER_AGENT},
            )
        )
        self.max_download_bytes = max(MIN_OUTPUT_BYTES_LIMIT, int(max_download_bytes))
        self.min_duration_sec = float(min_duration_sec)
        self.max_duration_sec = float(max_duration_sec)
        self.download_timeout_sec = max(0.05, float(download_timeout_sec))
        self._clock = clock
        self._wbi_keys: tuple[str, str] | None = None
        self._wbi_expires_at: float = 0.0
        self._wbi_lock = asyncio.Lock()
        self._buvid_cookie: str = ""
        self._buvid_expires_at: float = 0.0
        self._buvid_lock = asyncio.Lock()

    async def close(self) -> None:
        if self._owns_http:
            await self.http.aclose()

    def _public_headers(
        self,
        *,
        referer: str = "https://www.bilibili.com/",
        send_buvid: bool = True,
    ) -> dict[str, str]:
        headers = {
            "User-Agent": _PUBLIC_USER_AGENT,
            "Referer": referer,
            "Origin": "https://www.bilibili.com",
            "Accept": "application/json, text/plain, */*",
        }
        if send_buvid and self._buvid_cookie:
            headers["Cookie"] = self._buvid_cookie
        return headers

    async def _ensure_anon_buvid(self) -> str:
        """Fetch strictly anonymous public visitor `buvid3`/`buvid4` via `/x/frontend/finger/spi`.

        Zero account credentials or login cookies are ever read, stored, or forwarded.
        Fails gracefully if the endpoint is unreachable so tests/minimal mocks keep working.
        """
        now = self._clock()
        if self._buvid_cookie and now < self._buvid_expires_at:
            return self._buvid_cookie
        async with self._buvid_lock:
            now = self._clock()
            if self._buvid_cookie and now < self._buvid_expires_at:
                return self._buvid_cookie
            try:
                payload = await self._get_json(self._SPI_URL, send_buvid=False)
            except (SongFinderError, ProviderRiskControlError):
                return self._buvid_cookie
            data = payload.get("data") if isinstance(payload.get("data"), dict) else None
            if not isinstance(data, dict):
                return self._buvid_cookie
            b3 = str(data.get("b_3") or "").strip()
            b4 = str(data.get("b_4") or "").strip()
            if not b3 or not _ANON_BUVID_VAL_RE.fullmatch(b3):
                return self._buvid_cookie
            parts = [f"buvid3={b3}"]
            if b4 and _ANON_BUVID_VAL_RE.fullmatch(b4):
                parts.append(f"buvid4={b4}")
            self._buvid_cookie = "; ".join(parts)
            self._buvid_expires_at = now + self._ANON_BUVID_TTL_SEC
            return self._buvid_cookie

    async def _get_json(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        referer: str = "https://www.bilibili.com/",
        send_buvid: bool = True,
    ) -> dict[str, Any]:
        if hasattr(self.http, "cookies"):
            self.http.cookies.clear()
        try:
            async with self.http.stream(
                "GET",
                url,
                params=params,
                headers=self._public_headers(referer=referer, send_buvid=send_buvid),
                follow_redirects=False,
            ) as resp:
                if resp.status_code in (403, 412, 429):
                    if resp.status_code == 412:
                        self._buvid_cookie = ""
                        self._buvid_expires_at = 0.0
                    raise ProviderRiskControlError(self.provider_id, f"http_{resp.status_code}")
                if 300 <= resp.status_code < 400:
                    raise SongFinderError("ssrf_blocked", provider=self.provider_id)
                if resp.status_code >= 400:
                    raise SongFinderError("source_not_found", provider=self.provider_id)
                buf = bytearray()
                async for chunk in resp.aiter_bytes():
                    buf.extend(chunk)
                    if len(buf) > MAX_HTTP_JSON_BYTES:
                        raise SongFinderError("download_too_large", provider=self.provider_id)
        except SongFinderError:
            raise
        except httpx.HTTPError as exc:
            raise SongFinderError(
                "source_not_found",
                f"http error: {type(exc).__name__}",
                provider=self.provider_id,
            ) from None

        try:
            payload = json.loads(buf)
        except ValueError:
            raise SongFinderError("source_not_found", provider=self.provider_id) from None
        if not isinstance(payload, dict):
            raise SongFinderError("source_not_found", provider=self.provider_id)

        code = payload.get("code")
        if isinstance(code, int) and code in _BILI_RISK_API_CODES:
            raise ProviderRiskControlError(self.provider_id, f"api_code_{code}")
        return payload

    async def _ensure_wbi_keys(self) -> tuple[str, str]:
        now = self._clock()
        if self._wbi_keys and now < self._wbi_expires_at:
            return self._wbi_keys
        async with self._wbi_lock:
            now = self._clock()
            if self._wbi_keys and now < self._wbi_expires_at:
                return self._wbi_keys
            data = await self._get_json(self._NAV_URL)
            try:
                keys = sdk_wbi_keys(data.get("data"))
            except ValueError:
                raise SongFinderError("source_not_found", provider=self.provider_id) from None
            self._wbi_keys = keys
            self._wbi_expires_at = now + 1800.0
            return keys

    def _sign_wbi(self, params: dict[str, Any], keys: tuple[str, str]) -> dict[str, str]:
        try:
            return sdk_wbi_sign(params, keys, self._clock())
        except ValueError:
            raise SongFinderError("source_not_found", provider=self.provider_id) from None

    async def search(
        self,
        clean_query: str,
        *,
        title_hint: str = "",
        artist: str = "",
        limit: int = 5,
        min_duration_sec: float | None = None,
        max_duration_sec: float | None = None,
    ) -> list[SongCandidate]:
        min_d = self.min_duration_sec if min_duration_sec is None else float(min_duration_sec)
        max_d = self.max_duration_sec if max_duration_sec is None else float(max_duration_sec)
        await self._ensure_anon_buvid()
        keys = await self._ensure_wbi_keys()
        params = self._sign_wbi(
            {
                "search_type": "video",
                "keyword": clean_query,
                "order": "totalrank",
                "page": 1,
                "page_size": 12,
            },
            keys,
        )
        payload = await self._get_json(
            self._SEARCH_URL,
            params=params,
            referer="https://search.bilibili.com/",
        )
        if payload.get("code") != 0:
            raise SongFinderError("source_not_found", provider=self.provider_id)

        data = payload.get("data") if isinstance(payload.get("data"), dict) else None
        if isinstance(data, dict) and data.get("v_voucher"):
            self._buvid_cookie = ""
            self._buvid_expires_at = 0.0
            raise ProviderRiskControlError(self.provider_id, "v_voucher")
        rows = data.get("result") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            return []

        candidates: list[SongCandidate] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            bvid = str(row.get("bvid") or "").strip()
            if not _BVID_RE.fullmatch(bvid):
                continue
            title = strip_html_tags(row.get("title") or "")
            uploader = strip_html_tags(row.get("author") or "")
            dur = parse_duration_seconds(row.get("duration"))
            if dur is None:
                continue
            candidate_info = {
                "title": title,
                "duration": dur,
                "webpage_url": f"https://www.bilibili.com/video/{bvid}",
            }
            if not is_clean_source_candidate(
                candidate_info, min_duration_sec=min_d, max_duration_sec=max_d
            ):
                continue
            raw_play = row.get("play")
            views: int | None = None
            if (
                isinstance(raw_play, int | float)
                and not isinstance(raw_play, bool)
                and math.isfinite(raw_play)
                and raw_play >= 0
            ):
                views = int(raw_play)
            elif isinstance(raw_play, str) and raw_play.strip().isdigit():
                views = int(raw_play.strip())
            candidates.append(
                SongCandidate(
                    provider=self.provider_id,
                    source_id=bvid,
                    title=title,
                    uploader=uploader,
                    duration_sec=dur,
                    url=f"https://www.bilibili.com/video/{bvid}",
                    score=score_candidate(
                        title=title,
                        uploader=uploader,
                        duration_sec=dur,
                        query=clean_query,
                        title_hint=title_hint,
                        artist=artist,
                        views=views,
                    ),
                )
            )
        candidates.sort(key=lambda c: c.score, reverse=True)
        return candidates[: max(1, min(MAX_SEARCH_LIMIT, int(limit)))]

    def _extract_cid_and_check_duration(
        self, vinfo: dict[str, Any], *, min_d: float, max_d: float
    ) -> int:
        cid = vinfo.get("cid")
        if not isinstance(cid, int) or isinstance(cid, bool) or cid <= 0:
            pages = vinfo.get("pages")
            if isinstance(pages, list) and pages and isinstance(pages[0], dict):
                cid = pages[0].get("cid")
        if not isinstance(cid, int) or isinstance(cid, bool) or cid <= 0:
            raise SongFinderError("source_not_found", provider=self.provider_id)
        dur = parse_duration_seconds(vinfo.get("duration"))
        if dur is not None and (dur < min_d or dur > max_d):
            raise SongFinderError("duration_out_of_range", provider=self.provider_id)
        return cid

    def _extract_pagelist_cid_and_check_duration(
        self, pages: Any, *, min_d: float, max_d: float
    ) -> int:
        if not isinstance(pages, list) or not pages or not isinstance(pages[0], dict):
            raise SongFinderError("source_not_found", provider=self.provider_id)
        first = pages[0]
        cid = first.get("cid")
        if not isinstance(cid, int) or isinstance(cid, bool) or cid <= 0:
            raise SongFinderError("source_not_found", provider=self.provider_id)
        dur = parse_duration_seconds(first.get("duration"))
        if dur is not None and (dur < min_d or dur > max_d):
            raise SongFinderError("duration_out_of_range", provider=self.provider_id)
        return cid

    async def _resolve_cid(
        self,
        bvid: str,
        *,
        referer: str,
        min_d: float,
        max_d: float,
    ) -> int:
        try:
            view_data = await self._get_json(self._VIEW_URL, params={"bvid": bvid}, referer=referer)
        except SongFinderError as exc:
            if exc.code != "download_too_large":
                raise
            pl_data = await self._get_json(
                self._PAGELIST_URL, params={"bvid": bvid}, referer=referer
            )
            if pl_data.get("code") != 0:
                raise SongFinderError("source_not_found", provider=self.provider_id) from None
            return self._extract_pagelist_cid_and_check_duration(
                pl_data.get("data"), min_d=min_d, max_d=max_d
            )
        if view_data.get("code") != 0 or not isinstance(view_data.get("data"), dict):
            raise SongFinderError("source_not_found", provider=self.provider_id)
        return self._extract_cid_and_check_duration(view_data["data"], min_d=min_d, max_d=max_d)

    async def _resolve_audio_urls(
        self,
        bvid: str,
        *,
        min_duration_sec: float | None = None,
        max_duration_sec: float | None = None,
    ) -> list[str]:
        if not _BVID_RE.fullmatch(bvid):
            raise SongFinderError("invalid_query", provider=self.provider_id)
        min_d = self.min_duration_sec if min_duration_sec is None else float(min_duration_sec)
        max_d = self.max_duration_sec if max_duration_sec is None else float(max_duration_sec)
        await self._ensure_anon_buvid()
        referer = f"https://www.bilibili.com/video/{bvid}"
        cid = await self._resolve_cid(bvid, referer=referer, min_d=min_d, max_d=max_d)

        keys = await self._ensure_wbi_keys()
        play_params = self._sign_wbi(
            {"bvid": bvid, "cid": cid, "fnval": 16, "fnver": 0, "fourk": 0},
            keys,
        )
        play_data = await self._get_json(self._PLAYURL_URL, params=play_params, referer=referer)
        if play_data.get("code") != 0 or not isinstance(play_data.get("data"), dict):
            raise SongFinderError("source_not_found", provider=self.provider_id)

        urls = _extract_dash_audio_urls(play_data)
        if not urls:
            raise SongFinderError("source_not_found", provider=self.provider_id)
        validated = _filter_validated_cdn_urls(urls)
        if not validated:
            raise SongFinderError("ssrf_blocked", provider=self.provider_id)
        return validated

    async def _stream_one_cdn_url(
        self,
        cdn_url: str,
        out_path: Path,
        *,
        referer: str,
        cap: int,
    ) -> str:
        """Stream one DASH CDN URL to `out_path`.

        Returns `"ok"`, `"risk"`, `"redirect"`, or `"miss"`. Raises `download_too_large`.
        """
        await asyncio.to_thread(out_path.unlink, missing_ok=True)
        if hasattr(self.http, "cookies"):
            self.http.cookies.clear()
        headers = {
            "User-Agent": _PUBLIC_USER_AGENT,
            "Referer": referer,
            "Origin": "https://www.bilibili.com",
            "Range": "bytes=0-",
        }
        writer = _AsyncBufferedFileWriter(out_path)
        try:
            async with self.http.stream(
                "GET", cdn_url, headers=headers, follow_redirects=False
            ) as resp:
                if resp.status_code in (403, 412, 429):
                    return "risk"
                if 300 <= resp.status_code < 400:
                    return "redirect"
                if resp.status_code not in (200, 206):
                    return "miss"
                cl_raw = resp.headers.get("content-length")
                if cl_raw:
                    try:
                        if int(cl_raw) > cap:
                            raise SongFinderError("download_too_large", provider=self.provider_id)
                    except ValueError:
                        pass
                total = 0
                async for chunk in resp.aiter_bytes(chunk_size=65536):
                    total += len(chunk)
                    if total > cap:
                        raise SongFinderError("download_too_large", provider=self.provider_id)
                    await writer.write(chunk)
                await writer.finish()
                if total >= MIN_DOWNLOAD_BYTES:
                    return "ok"
                await asyncio.to_thread(out_path.unlink, missing_ok=True)
                return "miss"
        except SongFinderError as exc:
            await writer.abort()
            if exc.code == "download_too_large":
                raise
            return "miss"
        except httpx.HTTPError:
            await writer.abort()
            return "miss"
        except asyncio.CancelledError:
            writer.abort_sync()
            raise
        except BaseException:
            writer.abort_sync()
            raise

    async def download(
        self,
        candidate: SongCandidate,
        work_dir: Path,
        *,
        max_download_bytes: int | None = None,
        min_duration_sec: float | None = None,
        max_duration_sec: float | None = None,
        download_timeout_sec: float | None = None,
    ) -> Path:
        cap = (
            min(self.max_download_bytes, int(max_download_bytes))
            if max_download_bytes is not None and int(max_download_bytes) > 0
            else self.max_download_bytes
        )
        timeout_sec = (
            self.download_timeout_sec
            if download_timeout_sec is None
            else max(0.05, float(download_timeout_sec))
        )
        bvid = candidate.source_id
        urls = await self._resolve_audio_urls(
            bvid,
            min_duration_sec=min_duration_sec,
            max_duration_sec=max_duration_sec,
        )
        referer = f"https://www.bilibili.com/video/{bvid}"
        out_path = work_dir / f"bili_{bvid}.m4s"
        risk_hits = 0
        redirect_hits = 0

        try:
            async with asyncio.timeout(timeout_sec):
                for cdn_url in urls:
                    outcome = await self._stream_one_cdn_url(
                        cdn_url, out_path, referer=referer, cap=cap
                    )
                    if outcome == "ok":
                        return out_path
                    if outcome == "risk":
                        risk_hits += 1
                    elif outcome == "redirect":
                        redirect_hits += 1
        except TimeoutError:
            await asyncio.to_thread(out_path.unlink, missing_ok=True)
            raise SongFinderError(
                "source_not_found", "download timed out", provider=self.provider_id
            ) from None

        await asyncio.to_thread(out_path.unlink, missing_ok=True)
        if risk_hits == len(urls) and risk_hits > 0:
            raise ProviderRiskControlError(self.provider_id, "cdn_risk_control")
        if redirect_hits == len(urls) and redirect_hits > 0:
            raise SongFinderError("ssrf_blocked", provider=self.provider_id)
        raise SongFinderError("source_not_found", provider=self.provider_id)
