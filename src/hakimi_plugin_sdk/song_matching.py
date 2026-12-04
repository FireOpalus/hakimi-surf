"""Pure-Python zero-dependency song candidate filtering, ranking, and fallback helpers.

Single source of truth shared by the isolated ``song_finder`` remote plugin container
and the core ``song_remote`` orchestration layer. Must remain stdlib-only and free of
any ``hakimi.*`` or patrol-module imports.
"""

from __future__ import annotations

import html
import math
import re
from collections.abc import Sequence
from typing import Any

MIN_SOURCE_DURATION_SEC = 60
MAX_SOURCE_DURATION_SEC = 600

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_BVID_RE = re.compile(r"^BV[1-9A-HJ-NP-Za-km-z]{10}\Z")

_ASCII_NOISY_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(pat, re.IGNORECASE)
    for pat in (
        r"\bcover\b",
        r"\bremix\b",
        r"\bnightcore\b",
        r"\b8d\b",
        r"\bdj\b",
        r"\bkaraoke\b",
        r"\bktv\b",
        r"\binstrumental\b",
        r"\bacapella\b",
        r"\blive\b",
        r"\bconcert\b",
        r"\breaction\b",
        r"#?shorts\b",
        r"\bslowed\b",
        r"\breverb\b",
        r"\bspeed\s*up\b",
        r"\bsped\s*up\b",
        r"\btutorial\b",
        r"\bpiano\s*ver\b",
        r"\bmashup\b",
        r"\bmedley\b",
        r"\b1\s*hour\b",
        r"\bloop\b",
        r"[【\[\(（]\s*ai(?:\s|[\u4e00-\u9fff]|[\]】\)）])",
        r"\bai\s*(?:cover|ver\.?|version|voice|vocal|singer|svc|rvc)\b",
        r"\b(?:so-?vits|diff-?svc|rvc)\b",
    )
)

_CASE_SENSITIVE_NOISY_PATTERNS: tuple[re.Pattern[str], ...] = (
    # Catch uppercase "AI suis" / "AI孙燕姿" / "AI_xxx" covers without rejecting
    # romaji "Ai no Uta", "Aimer", "AIR", "GAI", or artist credits like "AI - Story".
    re.compile(r"(?<![A-Za-z0-9])AI(?=\s+[^\s-]|[\u4e00-\u9fff]|[_·])"),
)

_CJK_NOISY_KEYWORDS: tuple[str, ...] = (
    "翻唱",
    "ai翻唱",
    "ai版",
    "ai演唱",
    "ai歌手",
    "ai合成",
    "ai调教",
    "伴奏",
    "消音",
    "纯音乐",
    "现场",
    "演唱会",
    "反应",
    "升调",
    "降调",
    "教学",
    "吉他弹唱",
    "钢琴版",
    "翻自",
    "合唱版",
    "串烧",
    "合集",
    "联唱",
    "混剪",
    "鬼畜",
    "循环",
    "1小时",
    "一小时",
    "人声消除",
)

_POSITIVE_TITLE_MARKERS: tuple[str, ...] = (
    "official audio",
    "official music video",
    "official mv",
    "官方",
    "原版",
    "无损",
    "高音质",
    "hi-res",
    "flac",
)


def strip_html_tags(raw: Any) -> str:
    """Unescape HTML entities, strip HTML tags, and collapse whitespace."""
    text = html.unescape(str(raw or ""))
    return " ".join(_HTML_TAG_RE.sub("", text).split()).strip()


def _parse_clock_duration(cleaned: str) -> float | None:
    parts = cleaned.split(":")
    if len(parts) not in (2, 3):
        return None
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return None
    if any(n < 0 for n in nums):
        return None
    if len(nums) == 2:
        return float(nums[0] * 60 + nums[1])
    return float(nums[0] * 3600 + nums[1] * 60 + nums[2])


def parse_duration_seconds(raw: Any) -> float | None:
    """Parse numeric seconds or 'mm:ss'/'hh:mm:ss' duration strings safely."""
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int | float):
        val = float(raw)
        return val if math.isfinite(val) and val > 0 else None
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    if ":" in cleaned:
        return _parse_clock_duration(cleaned)
    try:
        val = float(cleaned)
        return val if math.isfinite(val) and val > 0 else None
    except ValueError:
        return None


def _parse_non_negative_views(raw: Any) -> int | None:
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        return raw if raw >= 0 else None
    if isinstance(raw, float):
        return int(raw) if math.isfinite(raw) and raw >= 0 else None
    if isinstance(raw, str):
        cleaned = raw.strip()
        if cleaned.isdigit():
            return int(cleaned)
    return None


def is_clean_source_candidate(
    info: dict[str, Any],
    *,
    min_duration_sec: float = float(MIN_SOURCE_DURATION_SEC),
    max_duration_sec: float = float(MAX_SOURCE_DURATION_SEC),
) -> bool:
    """Filter candidate metadata to reject covers, live clips, DJ remixes, shorts, and medleys."""
    if not isinstance(info, dict):
        return False
    if info.get("is_live") or info.get("was_live"):
        return False
    age_limit = info.get("age_limit")
    if isinstance(age_limit, int | float) and not isinstance(age_limit, bool) and age_limit >= 18:
        return False
    dur = parse_duration_seconds(info.get("duration"))
    if dur is None or dur < min_duration_sec or dur > max_duration_sec:
        return False
    raw_title = strip_html_tags(info.get("title") or "")
    if not raw_title:
        return False
    if any(pat.search(raw_title) for pat in _CASE_SENSITIVE_NOISY_PATTERNS):
        return False
    title = raw_title.lower()
    webpage_url = str(info.get("webpage_url") or info.get("url") or "").lower()
    if "/shorts/" in webpage_url:
        return False
    if any(bad in title for bad in _CJK_NOISY_KEYWORDS):
        return False
    return not any(pat.search(title) for pat in _ASCII_NOISY_PATTERNS)


def _title_overlap_bonus(title_low: str, target_low: str) -> float:
    """Measure exact or partial CJK/word overlap between song title target and candidate title."""
    if not target_low:
        return 0.0
    if target_low in title_low:
        return 3.0
    cjk_unique = {ch for ch in target_low if "\u4e00" <= ch <= "\u9fff"}
    if len(cjk_unique) >= 2:
        matched = sum(1 for ch in cjk_unique if ch in title_low)
        if matched >= max(2, (len(cjk_unique) + 1) // 2):
            return 1.5
    words = {w for w in re.findall(r"[a-z0-9]{3,}", target_low)}
    if words:
        matched_w = sum(1 for w in words if w in title_low)
        if matched_w >= max(1, (len(words) + 1) // 2):
            return 1.5
    return 0.0


def score_candidate(
    *,
    title: str,
    uploader: str,
    duration_sec: float,
    query: str,
    title_hint: str = "",
    artist: str = "",
    views: int | None = None,
) -> float:
    """Rank clean candidates preferring official/original studio audio matching query and artist."""
    score = 0.0
    title_low = title.lower()
    uploader_low = uploader.lower()
    query_low = query.strip().lower()
    hint_low = title_hint.strip().lower()
    artist_low = artist.strip().lower()

    title_target = hint_low
    if not title_target:
        if artist_low and artist_low in query_low:
            stripped = re.sub(
                rf"(?i)(?:^|\s+){re.escape(artist_low)}(?=\s|$)",
                " ",
                query_low,
            )
            title_target = " ".join(stripped.split()).strip() or query_low
        else:
            title_target = query_low

    title_bonus = _title_overlap_bonus(title_low, title_target)
    score += title_bonus
    if query_low and query_low != title_target and query_low in title_low:
        score += 1.5
    if title_target and title_bonus == 0.0:
        score -= 3.5
    if artist_low:
        if artist_low in title_low:
            score += 2.0
        if artist_low in uploader_low:
            score += 2.5
    if uploader_low.endswith("- topic") or "vevo" in uploader_low:
        score += 3.0
    for marker in _POSITIVE_TITLE_MARKERS:
        if marker in title_low:
            score += 1.5
            break
    if 150.0 <= duration_sec <= 320.0:
        score += 0.5
    parsed_views = _parse_non_negative_views(views)
    if parsed_views is not None:
        if parsed_views >= 1_000_000:
            score += 1.5
        elif parsed_views >= 100_000:
            score += 1.0
        elif parsed_views >= 10_000:
            score += 0.5
    return score


def pure_title_fallback_query(
    query: str,
    *,
    title: str = "",
    artist: str = "",
) -> str:
    """Return a pure-title fallback query when ``artist`` narrowed the primary query."""
    clean_query = " ".join(str(query or "").split()).strip()
    clean_a = " ".join(str(artist or "").split()).strip()
    if not clean_query or not clean_a:
        return ""
    clean_a_low = clean_a.lower()
    clean_query_low = clean_query.lower()
    if clean_a_low not in clean_query_low:
        return ""
    clean_t = " ".join(str(title or "").split()).strip()
    if (
        clean_t
        and not clean_t.startswith("-")
        and clean_t.lower() != clean_query_low
        and clean_a_low not in clean_t.lower()
    ):
        return clean_t
    stripped = re.sub(
        rf"(?i)(?:^|\s+){re.escape(clean_a)}(?=\s|$)",
        " ",
        clean_query,
    )
    stripped = " ".join(stripped.split()).strip()
    if stripped and stripped.lower() != clean_query_low and not stripped.startswith("-"):
        return stripped
    return ""


def rank_bilibili_search_items(
    items: Sequence[dict[str, Any]],
    *,
    query: str,
    title_hint: str = "",
    artist: str = "",
    limit: int = 6,
    min_duration_sec: float = float(MIN_SOURCE_DURATION_SEC),
    max_duration_sec: float = float(MAX_SOURCE_DURATION_SEC),
) -> list[dict[str, Any]]:
    """Filter and score raw Bilibili search items into normalized public candidate dicts."""
    if isinstance(limit, bool) or int(limit) <= 0:
        return []
    cap = int(limit)
    ranked: list[tuple[float, dict[str, Any]]] = []
    seen_bvids: set[str] = set()

    for row in items:
        if not isinstance(row, dict):
            continue
        bvid = str(row.get("bvid") or "").strip()
        if not _BVID_RE.fullmatch(bvid) or bvid in seen_bvids:
            continue
        title = strip_html_tags(row.get("title") or "")
        uploader = strip_html_tags(row.get("author") or row.get("uploader") or "")
        dur = parse_duration_seconds(row.get("duration"))
        if dur is None:
            continue
        url = f"https://www.bilibili.com/video/{bvid}"
        candidate_info = {
            "title": title,
            "duration": dur,
            "webpage_url": url,
        }
        if not is_clean_source_candidate(
            candidate_info,
            min_duration_sec=min_duration_sec,
            max_duration_sec=max_duration_sec,
        ):
            continue
        raw_views = row.get("views") if row.get("views") is not None else row.get("play")
        views = _parse_non_negative_views(raw_views)
        raw_score = score_candidate(
            title=title,
            uploader=uploader,
            duration_sec=dur,
            query=query,
            title_hint=title_hint,
            artist=artist,
            views=views,
        )
        seen_bvids.add(bvid)
        ranked.append(
            (
                raw_score,
                {
                    "candidate_id": f"bilibili_public:{bvid}",
                    "provider": "bilibili_public",
                    "title": title,
                    "uploader": uploader,
                    "duration_sec": round(dur, 1),
                    "url": url,
                    "score": round(raw_score, 2),
                },
            )
        )

    ranked.sort(key=lambda pair: pair[0], reverse=True)
    return [cand for _, cand in ranked[:cap]]


__all__ = [
    "MAX_SOURCE_DURATION_SEC",
    "MIN_SOURCE_DURATION_SEC",
    "is_clean_source_candidate",
    "parse_duration_seconds",
    "pure_title_fallback_query",
    "rank_bilibili_search_items",
    "score_candidate",
    "strip_html_tags",
]
