"""Standalone yt-dlp YouTube clean audio search & download provider."""

from __future__ import annotations

import asyncio
import json
import re
import shutil
from pathlib import Path
from typing import Any

from .common import (
    _YOUTUBE_ID_RE,
    DEFAULT_MAX_DOWNLOAD_BYTES,
    MAX_SEARCH_LIMIT,
    MAX_SOURCE_DURATION_SEC,
    MIN_DOWNLOAD_BYTES,
    MIN_OUTPUT_BYTES_LIMIT,
    MIN_SOURCE_DURATION_SEC,
    ProviderRiskControlError,
    SongCandidate,
    SongFinderError,
    _stderr_indicates_risk,
    _strip_html,
    is_clean_source_candidate,
    parse_duration_seconds,
    score_candidate,
    validate_proxy_url,
    validate_youtube_url,
)
from .media import _find_yt_download_match, _run_exec


class YouTubeProvider:
    """Standalone yt-dlp YouTube clean audio search & download provider."""

    provider_id = "youtube"

    def __init__(
        self,
        *,
        yt_dlp_bin: str = "",
        proxy_url: str | None = None,
        max_download_bytes: int = DEFAULT_MAX_DOWNLOAD_BYTES,
        min_duration_sec: float = float(MIN_SOURCE_DURATION_SEC),
        max_duration_sec: float = float(MAX_SOURCE_DURATION_SEC),
        search_pool: int = 8,
    ) -> None:
        self.yt_dlp_bin = yt_dlp_bin.strip() or shutil.which("yt-dlp") or "yt-dlp"
        self.proxy_url = validate_proxy_url(proxy_url)
        self.max_download_bytes = max(MIN_OUTPUT_BYTES_LIMIT, int(max_download_bytes))
        self.min_duration_sec = float(min_duration_sec)
        self.max_duration_sec = float(max_duration_sec)
        self.search_pool = max(3, min(15, int(search_pool)))

    def _base_flags(self) -> list[str]:
        flags = [
            self.yt_dlp_bin,
            "--no-playlist",
            "--no-config",
            "--no-warnings",
            "--socket-timeout",
            "15",
        ]
        if self.proxy_url:
            flags.extend(["--proxy", self.proxy_url])
        return flags

    def _parse_search_item(
        self,
        item: dict[str, Any],
        *,
        clean_query: str,
        title_hint: str,
        artist: str,
        min_d: float,
        max_d: float,
    ) -> tuple[SongCandidate | None, bool]:
        if not is_clean_source_candidate(item, min_duration_sec=min_d, max_duration_sec=max_d):
            return None, False
        raw_vid = str(item.get("id") or "").strip()
        vid_id = re.sub(r"[^A-Za-z0-9_-]", "", raw_vid)[:24] or "yt"
        raw_url = str(item.get("webpage_url") or item.get("url") or "").strip()
        if (not raw_url or "://" not in raw_url) and _YOUTUBE_ID_RE.fullmatch(raw_vid):
            raw_url = f"https://www.youtube.com/watch?v={raw_vid}"
        try:
            safe_url = validate_youtube_url(raw_url)
        except SongFinderError:
            return None, True
        title = _strip_html(item.get("title") or "")
        uploader = _strip_html(item.get("uploader") or item.get("channel") or "")
        dur = parse_duration_seconds(item.get("duration")) or 0.0
        return (
            SongCandidate(
                provider=self.provider_id,
                source_id=vid_id,
                title=title,
                uploader=uploader,
                duration_sec=dur,
                url=safe_url,
                score=score_candidate(
                    title=title,
                    uploader=uploader,
                    duration_sec=dur,
                    query=clean_query,
                    title_hint=title_hint,
                    artist=artist,
                ),
            ),
            False,
        )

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
        search_expr = f"ytsearch{self.search_pool}:{clean_query}"
        cmd = [
            *self._base_flags(),
            "--flat-playlist",
            "--dump-json",
            "--skip-download",
            "--ignore-errors",
            "--",
            search_expr,
        ]
        rc, stdout, stderr = await _run_exec(cmd, timeout_sec=45.0, error_code="source_not_found")
        stderr_text = stderr.decode("utf-8", errors="ignore")
        candidates: list[SongCandidate] = []
        ssrf_blocked_hits = 0
        for raw_line in stdout.decode("utf-8", errors="ignore").splitlines():
            line = raw_line.strip()
            if not line.startswith("{"):
                continue
            try:
                item = json.loads(line)
            except ValueError:
                continue
            cand, ssrf_hit = self._parse_search_item(
                item,
                clean_query=clean_query,
                title_hint=title_hint,
                artist=artist,
                min_d=min_d,
                max_d=max_d,
            )
            if ssrf_hit:
                ssrf_blocked_hits += 1
            elif cand is not None:
                candidates.append(cand)

        if not candidates:
            if _stderr_indicates_risk(stderr_text):
                raise ProviderRiskControlError(self.provider_id, "youtube_risk_control")
            if ssrf_blocked_hits > 0:
                raise SongFinderError("ssrf_blocked", provider=self.provider_id)
            if rc != 0:
                return []
        candidates.sort(key=lambda c: c.score, reverse=True)
        return candidates[: max(1, min(MAX_SEARCH_LIMIT, int(limit)))]

    async def download(
        self,
        candidate: SongCandidate,
        work_dir: Path,
        *,
        max_download_bytes: int | None = None,
    ) -> Path:
        safe_url = validate_youtube_url(candidate.url)
        cap = (
            min(self.max_download_bytes, int(max_download_bytes))
            if max_download_bytes is not None and int(max_download_bytes) > 0
            else self.max_download_bytes
        )
        vid = re.sub(r"[^A-Za-z0-9_-]", "", candidate.source_id)[:24] or "yt"
        out_template = work_dir / f"yt_{vid}.%(ext)s"
        cmd = [
            *self._base_flags(),
            "-f",
            "bestaudio[ext=m4a]/bestaudio",
            "--max-filesize",
            str(cap),
            "-o",
            str(out_template),
            "--",
            safe_url,
        ]
        rc, _, stderr = await _run_exec(cmd, timeout_sec=120.0, error_code="source_not_found")
        stderr_text = stderr.decode("utf-8", errors="ignore")
        if rc != 0:
            if _stderr_indicates_risk(stderr_text):
                raise ProviderRiskControlError(self.provider_id, "youtube_risk_control")
            if "file is larger than max-filesize" in stderr_text.lower():
                raise SongFinderError("download_too_large", provider=self.provider_id)
            raise SongFinderError("source_not_found", provider=self.provider_id)

        found_match = await asyncio.to_thread(_find_yt_download_match, work_dir, vid)
        if found_match is None:
            if "file is larger than max-filesize" in stderr_text.lower():
                raise SongFinderError("download_too_large", provider=self.provider_id)
            raise SongFinderError("source_not_found", provider=self.provider_id)
        chosen, size = found_match
        if size < MIN_DOWNLOAD_BYTES:
            raise SongFinderError("transcode_failed", provider=self.provider_id)
        if size > cap:
            raise SongFinderError("download_too_large", provider=self.provider_id)
        return chosen
