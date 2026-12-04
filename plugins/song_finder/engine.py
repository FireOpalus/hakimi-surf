"""Multi-provider music source resolver with isolated per-provider risk-control failover."""

from __future__ import annotations

import math
import re
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .common import (
    _PROPAGATABLE_FETCH_ERRORS,
    DEFAULT_MAX_DOWNLOAD_BYTES,
    DEFAULT_MAX_OUTPUT_BYTES,
    MAX_SEARCH_LIMIT,
    MAX_SOURCE_DURATION_SEC,
    MIME_BY_FORMAT,
    MIN_OUTPUT_BYTES_LIMIT,
    MIN_SOURCE_DURATION_SEC,
    VALID_PROVIDERS,
    FetchedSongSource,
    ProviderCircuitBreaker,
    ProviderRiskControlError,
    SongCandidate,
    SongFinderError,
    _validate_query_fragment,
    parse_candidate_id,
    parse_provider_order,
    safe_audio_filename,
    sanitize_search_query,
    validate_duration_bounds,
    validate_output_format,
)
from .media import transcode_clean_audio
from .provider_bilibili import BilibiliPublicProvider
from .provider_youtube import YouTubeProvider


def _pure_title_fallback_query(
    clean_query: str,
    *,
    query: str,
    title: str,
    artist: str,
) -> str:
    """Return a pure-title fallback query when `artist` narrowed the primary query."""
    clean_a = _validate_query_fragment(artist, allow_empty=True)
    if not clean_a:
        return ""
    clean_t = _validate_query_fragment(title, allow_empty=True)
    clean_q = _validate_query_fragment(query, allow_empty=True)
    clean_a_low = clean_a.lower()
    clean_query_low = clean_query.lower()
    for candidate in (clean_t, clean_q):
        if (
            candidate
            and candidate.lower() != clean_query_low
            and clean_a_low not in candidate.lower()
        ):
            return candidate
    stripped = re.sub(
        rf"(?i)(?:^|\s+){re.escape(clean_a)}(?:\s+|$)",
        " ",
        clean_query,
    )
    stripped = " ".join(stripped.split()).strip()
    if stripped and stripped.lower() != clean_query_low and not stripped.startswith("-"):
        return stripped
    return ""


class SongFinderEngine:
    """Multi-provider music source resolver with isolated per-provider risk-control failover."""

    def __init__(
        self,
        *,
        youtube: YouTubeProvider | None = None,
        bilibili_public: BilibiliPublicProvider | None = None,
        provider_order: str | Sequence[str] | None = None,
        circuit_breaker: ProviderCircuitBreaker | None = None,
        max_download_bytes: int = DEFAULT_MAX_DOWNLOAD_BYTES,
        max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
        min_duration_sec: float = float(MIN_SOURCE_DURATION_SEC),
        max_duration_sec: float = float(MAX_SOURCE_DURATION_SEC),
        ffmpeg_bin: str = "ffmpeg",
        ffprobe_bin: str = "ffprobe",
    ) -> None:
        self.max_download_bytes = max(MIN_OUTPUT_BYTES_LIMIT, int(max_download_bytes))
        self.max_output_bytes = max(MIN_OUTPUT_BYTES_LIMIT, int(max_output_bytes))
        self.min_duration_sec = float(min_duration_sec)
        self.max_duration_sec = float(max_duration_sec)
        self.ffmpeg_bin = ffmpeg_bin
        self.ffprobe_bin = ffprobe_bin
        self.provider_order = parse_provider_order(provider_order)
        self.circuit_breaker = circuit_breaker or ProviderCircuitBreaker()
        self.providers: dict[str, Any] = {
            "youtube": youtube
            if youtube is not None
            else YouTubeProvider(
                max_download_bytes=self.max_download_bytes,
                min_duration_sec=self.min_duration_sec,
                max_duration_sec=self.max_duration_sec,
            ),
            "bilibili_public": bilibili_public
            if bilibili_public is not None
            else BilibiliPublicProvider(
                max_download_bytes=self.max_download_bytes,
                min_duration_sec=self.min_duration_sec,
                max_duration_sec=self.max_duration_sec,
            ),
        }

    async def close(self) -> None:
        bili = self.providers.get("bilibili_public")
        if bili is not None and hasattr(bili, "close"):
            await bili.close()

    def _resolve_chain(self, strategy: str | None) -> tuple[str, ...]:
        mode = str(strategy or "auto").strip().lower() or "auto"
        if mode == "auto":
            return self.provider_order
        if mode in self.providers:
            return (mode,)
        raise SongFinderError("invalid_query", f"unknown strategy: {mode}")

    def status_snapshot(self) -> dict[str, Any]:
        return {
            "provider_order": list(self.provider_order),
            "providers": self.circuit_breaker.snapshot(VALID_PROVIDERS),
            "max_download_bytes": self.max_download_bytes,
            "max_output_bytes": self.max_output_bytes,
        }

    async def search(
        self,
        query: str,
        *,
        title: str = "",
        artist: str = "",
        strategy: str = "auto",
        limit: int = 5,
    ) -> dict[str, Any]:
        clean_query = sanitize_search_query(query, title=title, artist=artist)
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or not (1 <= limit <= MAX_SEARCH_LIMIT)
        ):
            raise SongFinderError("invalid_query", "limit must be between 1 and 10")
        chain = self._resolve_chain(strategy)
        skipped: dict[str, str] = {}
        all_candidates: list[SongCandidate] = []
        provider_used = ""
        empty_providers: list[str] = []
        fallback_attempted = False

        for prov_name in chain:
            if self.circuit_breaker.is_open(prov_name):
                rem = int(math.ceil(self.circuit_breaker.remaining_cooldown(prov_name)))
                skipped[prov_name] = f"cooldown:{rem}s"
                continue
            prov = self.providers[prov_name]
            await self.circuit_breaker.pace(prov_name)
            try:
                found = await prov.search(
                    clean_query,
                    title_hint=title,
                    artist=artist,
                    limit=limit,
                )
            except ProviderRiskControlError as exc:
                self.circuit_breaker.trip(prov_name, exc.code)
                skipped[prov_name] = f"risk_control:{exc.code}"
                continue
            except SongFinderError as exc:
                skipped[prov_name] = exc.code
                continue

            self.circuit_breaker.record_success(prov_name)
            if not found:
                skipped[prov_name] = "no_clean_candidates"
                empty_providers.append(prov_name)
                continue
            if not provider_used:
                provider_used = prov_name
            all_candidates.extend(found)
            if strategy == "auto":
                break

        if not all_candidates and empty_providers:
            fallback_query = _pure_title_fallback_query(
                clean_query, query=query, title=title, artist=artist
            )
            if fallback_query:
                fallback_attempted = True
                for prov_name in empty_providers:
                    if self.circuit_breaker.is_open(prov_name):
                        rem = int(math.ceil(self.circuit_breaker.remaining_cooldown(prov_name)))
                        skipped[prov_name] = f"cooldown:{rem}s"
                        continue
                    prov = self.providers[prov_name]
                    await self.circuit_breaker.pace(prov_name)
                    try:
                        found = await prov.search(
                            fallback_query,
                            title_hint=title or fallback_query,
                            artist=artist,
                            limit=limit,
                        )
                    except ProviderRiskControlError as exc:
                        self.circuit_breaker.trip(prov_name, exc.code)
                        skipped[prov_name] = f"risk_control:{exc.code}"
                        continue
                    except SongFinderError as exc:
                        skipped[prov_name] = exc.code
                        continue

                    self.circuit_breaker.record_success(prov_name)
                    if not found:
                        skipped[prov_name] = "no_clean_candidates"
                        continue
                    skipped.pop(prov_name, None)
                    if not provider_used:
                        provider_used = prov_name
                    all_candidates.extend(found)
                    if strategy == "auto":
                        break

        all_candidates.sort(key=lambda c: c.score, reverse=True)
        return {
            "candidates": [c.to_public_dict() for c in all_candidates[:limit]],
            "provider_used": provider_used,
            "skipped_providers": skipped,
            "fallback_attempted": fallback_attempted,
        }

    def _resolve_output_cap(self, max_bytes: int | None) -> int:
        if max_bytes is None:
            return self.max_output_bytes
        if isinstance(max_bytes, bool) or not isinstance(max_bytes, int):
            raise SongFinderError("invalid_query", "max_bytes must be an integer")
        if max_bytes < MIN_OUTPUT_BYTES_LIMIT or max_bytes > self.max_output_bytes:
            raise SongFinderError("invalid_query", "max_bytes out of range")
        return max_bytes

    async def _download_and_transcode(
        self,
        prov_name: str,
        prov: Any,
        cand: SongCandidate,
        *,
        fmt: str,
        min_d: float,
        max_d: float,
        cap: int,
    ) -> tuple[bytes, float, str]:
        with tempfile.TemporaryDirectory(prefix="hakimi-sf-") as tmpdir:
            work_dir = Path(tmpdir)
            dl_kwargs: dict[str, Any] = {"max_download_bytes": self.max_download_bytes}
            if prov_name == "bilibili_public":
                dl_kwargs["min_duration_sec"] = min_d
                dl_kwargs["max_duration_sec"] = max_d
            raw_path = await prov.download(cand, work_dir, **dl_kwargs)
            return await transcode_clean_audio(
                raw_path,
                work_dir,
                output_format=fmt,
                min_duration_sec=min_d,
                max_duration_sec=max_d,
                max_output_bytes=cap,
                ffmpeg_bin=self.ffmpeg_bin,
                ffprobe_bin=self.ffprobe_bin,
            )

    async def _fetch_by_candidate_id(
        self,
        clean_candidate: str,
        *,
        clean_query: str,
        clean_title: str,
        strategy: str,
        fmt: str,
        min_d: float,
        max_d: float,
        cap: int,
    ) -> FetchedSongSource:
        prov_name, source_id = parse_candidate_id(clean_candidate)
        chain = self._resolve_chain(strategy)
        if prov_name not in chain:
            raise SongFinderError("invalid_query", "candidate_id does not match strategy")
        if self.circuit_breaker.is_open(prov_name):
            raise SongFinderError("all_providers_in_cooldown", provider=prov_name)
        prov = self.providers[prov_name]
        await self.circuit_breaker.pace(prov_name)
        url = (
            f"https://www.bilibili.com/video/{source_id}"
            if prov_name == "bilibili_public"
            else f"https://www.youtube.com/watch?v={source_id}"
        )
        cand = SongCandidate(
            provider=prov_name,
            source_id=source_id,
            title=clean_title or clean_query or source_id,
            uploader="",
            duration_sec=0.0,
            url=url,
        )
        try:
            audio_bytes, probed_dur, digest = await self._download_and_transcode(
                prov_name, prov, cand, fmt=fmt, min_d=min_d, max_d=max_d, cap=cap
            )
        except ProviderRiskControlError as exc:
            self.circuit_breaker.trip(prov_name, exc.code)
            raise SongFinderError("all_providers_in_cooldown", provider=prov_name) from None
        self.circuit_breaker.record_success(prov_name)
        return FetchedSongSource(
            provider=prov_name,
            source_id=source_id,
            title=cand.title,
            uploader=cand.uploader,
            duration_sec=probed_dur,
            audio_format=fmt,
            mime_type=MIME_BY_FORMAT[fmt],
            filename=safe_audio_filename(clean_title or clean_query or source_id, fmt),
            data=audio_bytes,
            sha256=digest,
            byte_size=len(audio_bytes),
            skipped_providers={},
        )

    async def _try_provider_candidates(
        self,
        prov_name: str,
        prov: Any,
        candidates: list[SongCandidate],
        *,
        title: str,
        query: str,
        fmt: str,
        min_d: float,
        max_d: float,
        cap: int,
        skipped: dict[str, str],
    ) -> tuple[FetchedSongSource | None, bool, str]:
        """Try top candidates for one provider; returns (source, risk_tripped, last_err)."""
        last_dl_err = "source_not_found"
        for cand in candidates[:3]:
            try:
                audio_bytes, probed_dur, digest = await self._download_and_transcode(
                    prov_name, prov, cand, fmt=fmt, min_d=min_d, max_d=max_d, cap=cap
                )
            except ProviderRiskControlError as exc:
                self.circuit_breaker.trip(prov_name, exc.code)
                skipped[prov_name] = f"risk_control:{exc.code}"
                return None, True, last_dl_err
            except SongFinderError as exc:
                last_dl_err = exc.code
                continue

            self.circuit_breaker.record_success(prov_name)
            return (
                FetchedSongSource(
                    provider=prov_name,
                    source_id=cand.source_id,
                    title=cand.title,
                    uploader=cand.uploader,
                    duration_sec=probed_dur,
                    audio_format=fmt,
                    mime_type=MIME_BY_FORMAT[fmt],
                    filename=safe_audio_filename(title or cand.title or query, fmt),
                    data=audio_bytes,
                    sha256=digest,
                    byte_size=len(audio_bytes),
                    skipped_providers=skipped,
                ),
                False,
                last_dl_err,
            )
        return None, False, last_dl_err

    async def fetch_source(
        self,
        query: str = "",
        *,
        title: str = "",
        artist: str = "",
        candidate_id: str = "",
        strategy: str = "auto",
        preferred_format: str = "m4a",
        max_bytes: int | None = None,
        min_duration_sec: int | float | None = None,
        max_duration_sec: int | float | None = None,
    ) -> FetchedSongSource:
        clean_candidate = str(candidate_id or "").strip()
        clean_title = _validate_query_fragment(title, allow_empty=True)
        clean_query = (
            _validate_query_fragment(query, allow_empty=True)
            if clean_candidate
            else sanitize_search_query(query, title=title, artist=artist)
        )
        fmt = validate_output_format(preferred_format)
        min_d, max_d = validate_duration_bounds(
            min_duration_sec,
            max_duration_sec,
            default_min=self.min_duration_sec,
            default_max=self.max_duration_sec,
        )
        cap = self._resolve_output_cap(max_bytes)

        if clean_candidate:
            return await self._fetch_by_candidate_id(
                clean_candidate,
                clean_query=clean_query,
                clean_title=clean_title,
                strategy=strategy,
                fmt=fmt,
                min_d=min_d,
                max_d=max_d,
                cap=cap,
            )

        chain = self._resolve_chain(strategy)
        skipped: dict[str, str] = {}
        cooldown_providers = 0
        specific_errors: list[str] = []
        empty_providers: list[str] = []

        for prov_name in chain:
            if self.circuit_breaker.is_open(prov_name):
                rem = int(math.ceil(self.circuit_breaker.remaining_cooldown(prov_name)))
                skipped[prov_name] = f"cooldown:{rem}s"
                cooldown_providers += 1
                continue
            prov = self.providers[prov_name]
            await self.circuit_breaker.pace(prov_name)
            try:
                candidates = await prov.search(
                    clean_query,
                    title_hint=title,
                    artist=artist,
                    limit=3,
                    min_duration_sec=min_d,
                    max_duration_sec=max_d,
                )
            except ProviderRiskControlError as exc:
                self.circuit_breaker.trip(prov_name, exc.code)
                skipped[prov_name] = f"risk_control:{exc.code}"
                cooldown_providers += 1
                continue
            except SongFinderError as exc:
                skipped[prov_name] = exc.code
                if exc.code in _PROPAGATABLE_FETCH_ERRORS:
                    specific_errors.append(exc.code)
                continue

            if not candidates:
                skipped[prov_name] = "no_clean_candidates"
                empty_providers.append(prov_name)
                continue

            fetched, tripped, last_dl_err = await self._try_provider_candidates(
                prov_name,
                prov,
                candidates,
                title=title,
                query=query,
                fmt=fmt,
                min_d=min_d,
                max_d=max_d,
                cap=cap,
                skipped=skipped,
            )
            if fetched is not None:
                return fetched
            if tripped:
                cooldown_providers += 1
            else:
                skipped[prov_name] = last_dl_err
                if last_dl_err in _PROPAGATABLE_FETCH_ERRORS:
                    specific_errors.append(last_dl_err)

        if empty_providers:
            fallback_query = _pure_title_fallback_query(
                clean_query, query=query, title=title, artist=artist
            )
            if fallback_query:
                for prov_name in empty_providers:
                    if self.circuit_breaker.is_open(prov_name):
                        rem = int(math.ceil(self.circuit_breaker.remaining_cooldown(prov_name)))
                        skipped[prov_name] = f"cooldown:{rem}s"
                        cooldown_providers += 1
                        continue
                    prov = self.providers[prov_name]
                    await self.circuit_breaker.pace(prov_name)
                    try:
                        candidates = await prov.search(
                            fallback_query,
                            title_hint=title or fallback_query,
                            artist=artist,
                            limit=3,
                            min_duration_sec=min_d,
                            max_duration_sec=max_d,
                        )
                    except ProviderRiskControlError as exc:
                        self.circuit_breaker.trip(prov_name, exc.code)
                        skipped[prov_name] = f"risk_control:{exc.code}"
                        cooldown_providers += 1
                        continue
                    except SongFinderError as exc:
                        skipped[prov_name] = exc.code
                        if exc.code in _PROPAGATABLE_FETCH_ERRORS:
                            specific_errors.append(exc.code)
                        continue

                    if not candidates:
                        skipped[prov_name] = "no_clean_candidates"
                        continue

                    fb_skipped = {k: v for k, v in skipped.items() if k != prov_name}
                    fetched, tripped, last_dl_err = await self._try_provider_candidates(
                        prov_name,
                        prov,
                        candidates,
                        title=title,
                        query=query,
                        fmt=fmt,
                        min_d=min_d,
                        max_d=max_d,
                        cap=cap,
                        skipped=fb_skipped,
                    )
                    if fetched is not None:
                        return fetched
                    if tripped:
                        skipped[prov_name] = fb_skipped.get(prov_name, "risk_control")
                        cooldown_providers += 1
                    else:
                        skipped[prov_name] = last_dl_err
                        if last_dl_err in _PROPAGATABLE_FETCH_ERRORS:
                            specific_errors.append(last_dl_err)

        if cooldown_providers == len(chain) and cooldown_providers > 0:
            raise SongFinderError("all_providers_in_cooldown")
        if specific_errors and all(
            reason in _PROPAGATABLE_FETCH_ERRORS
            or reason.startswith(("cooldown:", "risk_control:"))
            for reason in skipped.values()
        ):
            raise SongFinderError(specific_errors[-1])
        raise SongFinderError("source_not_found")
