"""Shared constants, validation, candidate ranking, and circuit breaker for song_finder.

Strictly isolated from patrol modules and `hakimi.*` kernel code so it runs standalone
inside the minimal `plugins/song_finder/Dockerfile` container.
"""

from __future__ import annotations

import asyncio
import html
import math
import os
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

MIN_SOURCE_DURATION_SEC = 60
MAX_SOURCE_DURATION_SEC = 600
HARD_MIN_DURATION_SEC = 15
HARD_MAX_DURATION_SEC = 900
DEFAULT_MAX_DOWNLOAD_BYTES = 40 * 1024 * 1024
DEFAULT_MAX_OUTPUT_BYTES = 40 * 1024 * 1024
MIN_OUTPUT_BYTES_LIMIT = 65_536
MIN_DOWNLOAD_BYTES = 8192
MAX_QUERY_LEN = 160
MAX_SEARCH_LIMIT = 10
DEFAULT_COOLDOWN_SECONDS = 600.0
MAX_COOLDOWN_SECONDS = 3600.0
DEFAULT_MIN_INTERVAL_SECONDS = 1.0
MAX_HTTP_JSON_BYTES = 4 * 1024 * 1024
DEFAULT_DOWNLOAD_TIMEOUT_SEC = 120.0
_DOWNLOAD_WRITE_BUFFER_BYTES = 262_144

VALID_PROVIDERS: tuple[str, ...] = ("youtube", "bilibili_public")
DEFAULT_PROVIDER_ORDER: tuple[str, ...] = ("bilibili_public", "youtube")
SUPPORTED_OUTPUT_FORMATS: frozenset[str] = frozenset({"m4a", "mp3", "flac"})
MIME_BY_FORMAT: dict[str, str] = {
    "m4a": "audio/mp4",
    "mp3": "audio/mpeg",
    "flac": "audio/flac",
}

_PUBLIC_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_SAFE_SUBPROCESS_ENV_KEYS = (
    "PATH",
    "LANG",
    "LC_ALL",
    "TZ",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "TMPDIR",
)

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_SCHEME_RE = re.compile(r"(?i)(?:://|\b(?:file|ftp|data|javascript|php|gopher|dict):)")
_LOCAL_PATH_RE = re.compile(r"(?:^|\s)(?:[/\\~]|\.{1,2}[/\\]|[A-Za-z]:[/\\])")
_TRAVERSAL_RE = re.compile(r"(?:^|[/\\])\.\.(?:[/\\]|$)")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_BVID_RE = re.compile(r"^BV[1-9A-HJ-NP-Za-km-z]{10}\Z")
_YOUTUBE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}\Z")
_CANDIDATE_ID_RE = re.compile(r"^(youtube|bilibili_public):([A-Za-z0-9_-]{4,32})\Z")
_ANON_BUVID_VAL_RE = re.compile(r"^[A-Za-z0-9_.%+/=-]{8,160}\Z")
_YOUTUBE_HOSTS = frozenset(
    {
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "music.youtube.com",
        "youtu.be",
    }
)
_DNS_LABEL_HOST_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$"
)
_AKAMAI_UPOS_RE = re.compile(r"^upos-[a-z0-9-]+\.akamaized\.net\Z")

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

_RISK_STDERR_MARKERS: tuple[str, ...] = (
    "http error 429",
    "http error 403",
    "http error 412",
    "too many requests",
    "sign in to confirm",
    "confirm you're not a bot",
    "confirm you’re not a bot",
    "rate-limit",
    "rate limit",
    "blocked",
    "captcha",
)

_BILI_RISK_API_CODES = frozenset({-352, -412, -403, -429, -509})
_PROPAGATABLE_FETCH_ERRORS = frozenset(
    {
        "download_too_large",
        "duration_out_of_range",
        "transcode_failed",
        "ssrf_blocked",
    }
)


class SongFinderError(Exception):
    """Typed constant-code error raised by song_finder providers or validation."""

    def __init__(self, code: str, message: str = "", *, provider: str = "") -> None:
        self.code = str(code or "source_not_found").strip() or "source_not_found"
        self.message = str(message or self.code)
        self.provider = provider
        super().__init__(self.message)


class ProviderRiskControlError(SongFinderError):
    """Raised when one specific upstream provider triggers anti-bot / rate-limit risk control."""

    def __init__(self, provider: str, reason: str = "provider_risk_control") -> None:
        super().__init__(reason, f"{provider}:{reason}", provider=provider)


@dataclass(frozen=True)
class SongCandidate:
    """Normalized clean audio candidate produced by a provider."""

    provider: str
    source_id: str
    title: str
    uploader: str
    duration_sec: float
    url: str
    score: float = 0.0

    @property
    def candidate_id(self) -> str:
        return f"{self.provider}:{self.source_id}"

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "provider": self.provider,
            "title": self.title,
            "uploader": self.uploader,
            "duration_sec": round(self.duration_sec, 1),
            "url": self.url,
            "score": round(self.score, 2),
        }


@dataclass(frozen=True)
class FetchedSongSource:
    """Validated, transcoded clean original audio payload ready for inbox upload."""

    provider: str
    source_id: str
    title: str
    uploader: str
    duration_sec: float
    audio_format: str
    mime_type: str
    filename: str
    data: bytes
    sha256: str
    byte_size: int
    skipped_providers: dict[str, str] = field(default_factory=dict)


def _clean_subprocess_env() -> dict[str, str]:
    """Build a minimal allowlisted subprocess environment (no credentials or unrelated env vars)."""
    env: dict[str, str] = {
        "HOME": "/tmp",
        "XDG_CACHE_HOME": "/tmp/.cache",
        "XDG_CONFIG_HOME": "/tmp/.config",
        "TMPDIR": "/tmp",
    }
    for key in _SAFE_SUBPROCESS_ENV_KEYS:
        val = os.environ.get(key)
        if val:
            env[key] = val
    return env


def _validate_query_fragment(raw: Any, *, allow_empty: bool) -> str:
    if raw is None:
        if allow_empty:
            return ""
        raise SongFinderError("invalid_query", "query must be a string")
    if not isinstance(raw, str):
        raise SongFinderError("invalid_query", "query field must be a string")
    if _CONTROL_CHAR_RE.search(raw):
        raise SongFinderError("invalid_query", "control characters are forbidden")
    stripped = raw.strip()
    if not stripped:
        if allow_empty:
            return ""
        raise SongFinderError("invalid_query", "query cannot be empty")
    if stripped.startswith("-"):
        raise SongFinderError("invalid_query", "leading option flag is forbidden")
    if _SCHEME_RE.search(stripped):
        raise SongFinderError("invalid_query", "URL or URI scheme is forbidden in search query")
    if _LOCAL_PATH_RE.search(stripped) or _TRAVERSAL_RE.search(stripped):
        raise SongFinderError("invalid_query", "local file path is forbidden in search query")
    normalized = " ".join(stripped.split()).strip()
    if normalized.startswith("-"):
        raise SongFinderError("invalid_query", "leading option flag is forbidden")
    return normalized


def sanitize_search_query(query: str, *, title: str = "", artist: str = "") -> str:
    """Validate and normalize a song search query, rejecting paths, URLs, and option flags."""
    clean_q = _validate_query_fragment(query, allow_empty=bool(title and isinstance(title, str)))
    clean_t = _validate_query_fragment(title, allow_empty=True)
    clean_a = _validate_query_fragment(artist, allow_empty=True)

    primary = clean_q or clean_t
    if not primary:
        raise SongFinderError("invalid_query", "query cannot be empty")
    if clean_a and clean_a.lower() not in primary.lower():
        combined = f"{clean_a} {primary}".strip()
    else:
        combined = primary
    if len(combined) > MAX_QUERY_LEN:
        raise SongFinderError("invalid_query", "query exceeds max length")
    if combined.startswith("-"):
        raise SongFinderError("invalid_query", "leading option flag is forbidden")
    return combined


def validate_proxy_url(raw: str | None) -> str | None:
    """Validate optional outbound proxy URL for yt-dlp without leaking credentials."""
    if raw is None:
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    if (
        cleaned.startswith("-")
        or _CONTROL_CHAR_RE.search(cleaned)
        or any(c.isspace() for c in cleaned)
    ):
        raise SongFinderError("invalid_query", "invalid proxy URL characters")
    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() not in {"http", "https", "socks5", "socks5h"} or not parsed.hostname:
        raise SongFinderError("invalid_query", "unsupported proxy scheme or missing host")
    return cleaned


def validate_youtube_url(url: str) -> str:
    """Allowlist YouTube HTTPS watch/video URLs before passing to yt-dlp."""
    if not isinstance(url, str):
        raise SongFinderError("ssrf_blocked", "source URL must be a string")
    cleaned = url.strip()
    if (
        not cleaned
        or cleaned.startswith("-")
        or _CONTROL_CHAR_RE.search(cleaned)
        or any(c.isspace() for c in cleaned)
    ):
        raise SongFinderError("ssrf_blocked", "invalid source URL")
    parsed = urlsplit(cleaned)
    host = (parsed.hostname or "").lower()
    if (
        parsed.scheme.lower() != "https"
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port not in (None, 443)
        or host not in _YOUTUBE_HOSTS
    ):
        raise SongFinderError("ssrf_blocked", "disallowed YouTube host")
    if "/shorts/" in parsed.path.lower():
        raise SongFinderError("ssrf_blocked", "YouTube shorts disallowed")
    return cleaned


def validate_bili_cdn_url(url: str) -> str:
    """Strict independent SSRF domain allowlist for public audio CDN hosts."""
    if not isinstance(url, str):
        raise SongFinderError("ssrf_blocked", "CDN URL must be a string")
    cleaned = url.strip()
    if not cleaned or _CONTROL_CHAR_RE.search(cleaned) or any(c.isspace() for c in cleaned):
        raise SongFinderError("ssrf_blocked", "invalid CDN URL")
    parsed = urlsplit(cleaned)
    host = (parsed.hostname or "").lower().rstrip(".")
    if (
        parsed.scheme.lower() != "https"
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port not in (None, 443)
        or not host
        or not _DNS_LABEL_HOST_RE.fullmatch(host)
    ):
        raise SongFinderError("ssrf_blocked", "disallowed CDN URL structure")

    allowed = (
        host.endswith(".bilivideo.com")
        or host.endswith(".bilivideo.cn")
        or bool(_AKAMAI_UPOS_RE.fullmatch(host))
    )
    if not allowed:
        raise SongFinderError("ssrf_blocked", "CDN host outside strict allowlist")
    return cleaned


def parse_candidate_id(raw: str | None) -> tuple[str, str]:
    """Strictly parse a candidate identifier (`<provider>:<source_id>`) for targeted download."""
    if not isinstance(raw, str):
        raise SongFinderError("invalid_query", "candidate_id must be a string")
    cleaned = raw.strip()
    match = _CANDIDATE_ID_RE.fullmatch(cleaned)
    if not match:
        raise SongFinderError("invalid_query", "invalid candidate_id format")
    provider, source_id = match.group(1), match.group(2)
    if provider == "bilibili_public":
        if not _BVID_RE.fullmatch(source_id):
            raise SongFinderError("invalid_query", "invalid bilibili bvid")
    elif provider == "youtube":
        if not _YOUTUBE_ID_RE.fullmatch(source_id):
            raise SongFinderError("invalid_query", "invalid youtube video id")
    else:
        raise SongFinderError("invalid_query", "unsupported candidate provider")
    return provider, source_id


def parse_provider_order(raw: str | Sequence[str] | None) -> tuple[str, ...]:
    """Parse configured provider priority chain into valid unique provider IDs."""
    if raw is None:
        return DEFAULT_PROVIDER_ORDER
    items = raw.split(",") if isinstance(raw, str) else list(raw)
    out: list[str] = []
    for item in items:
        clean = str(item or "").strip().lower()
        if clean in VALID_PROVIDERS and clean not in out:
            out.append(clean)
    return tuple(out) if out else DEFAULT_PROVIDER_ORDER


def validate_output_format(raw: str | None) -> str:
    fmt = str(raw or "m4a").strip().lower().lstrip(".")
    if fmt not in SUPPORTED_OUTPUT_FORMATS:
        raise SongFinderError("invalid_query", f"unsupported format: {fmt}")
    return fmt


def validate_duration_bounds(
    min_duration_sec: int | float | None,
    max_duration_sec: int | float | None,
    *,
    default_min: float = float(MIN_SOURCE_DURATION_SEC),
    default_max: float = float(MAX_SOURCE_DURATION_SEC),
) -> tuple[float, float]:
    lo = default_min if min_duration_sec is None else min_duration_sec
    hi = default_max if max_duration_sec is None else max_duration_sec
    if isinstance(lo, bool) or isinstance(hi, bool):
        raise SongFinderError("invalid_query", "duration bounds must be numeric")
    try:
        lo_f = float(lo)
        hi_f = float(hi)
    except (TypeError, ValueError):
        raise SongFinderError("invalid_query", "duration bounds must be numeric") from None
    if (
        not math.isfinite(lo_f)
        or not math.isfinite(hi_f)
        or lo_f < HARD_MIN_DURATION_SEC
        or hi_f > HARD_MAX_DURATION_SEC
        or lo_f >= hi_f
    ):
        raise SongFinderError("invalid_query", "duration bounds out of range")
    return lo_f, hi_f


def _strip_html(raw: Any) -> str:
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
    raw_title = _strip_html(info.get("title") or "")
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
                rf"(?i)(?:^|\s+){re.escape(artist_low)}(?:\s+|$)",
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
    return score


def safe_audio_filename(title: str, audio_format: str) -> str:
    """Produce a safe inbox filename with validated extension."""
    fmt = validate_output_format(audio_format)
    stem = re.sub(r"[^\w\u4e00-\u9fff-]+", "_", title).strip("_")
    stem = (stem or "source_track")[:60]
    return f"{stem}.{fmt}"


def _stderr_indicates_risk(stderr_text: str) -> bool:
    low = stderr_text.lower()
    return any(marker in low for marker in _RISK_STDERR_MARKERS)


@dataclass
class _ProviderCircuitState:
    cooldown_until: float = 0.0
    consecutive_risk_hits: int = 0
    last_error: str = ""
    last_tripped_at: float = 0.0
    last_request_at: float = 0.0
    rate_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class ProviderCircuitBreaker:
    """Strictly isolated per-provider anti-bot cooldown and rate-limit tracker."""

    def __init__(
        self,
        *,
        base_cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS,
        max_cooldown_seconds: float = MAX_COOLDOWN_SECONDS,
        min_interval_seconds: float = DEFAULT_MIN_INTERVAL_SECONDS,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.base_cooldown_seconds = max(1.0, float(base_cooldown_seconds))
        self.max_cooldown_seconds = max(self.base_cooldown_seconds, float(max_cooldown_seconds))
        self.min_interval_seconds = max(0.0, float(min_interval_seconds))
        self._clock = clock
        self._states: dict[str, _ProviderCircuitState] = {}

    def _state(self, provider: str) -> _ProviderCircuitState:
        state = self._states.get(provider)
        if state is None:
            state = _ProviderCircuitState()
            self._states[provider] = state
        return state

    def is_open(self, provider: str) -> bool:
        return self.remaining_cooldown(provider) > 0.0

    def remaining_cooldown(self, provider: str) -> float:
        state = self._states.get(provider)
        if state is None:
            return 0.0
        rem = state.cooldown_until - self._clock()
        return rem if rem > 0.0 else 0.0

    def trip(self, provider: str, reason: str) -> float:
        state = self._state(provider)
        now = self._clock()
        state.consecutive_risk_hits += 1
        duration = min(
            self.base_cooldown_seconds * (2 ** (state.consecutive_risk_hits - 1)),
            self.max_cooldown_seconds,
        )
        state.cooldown_until = now + duration
        state.last_tripped_at = now
        state.last_error = str(reason or "provider_risk_control")[:80]
        return duration

    def record_success(self, provider: str) -> None:
        state = self._state(provider)
        state.consecutive_risk_hits = 0
        state.last_error = ""
        state.cooldown_until = 0.0

    async def pace(self, provider: str) -> None:
        if self.min_interval_seconds <= 0.0:
            return
        state = self._state(provider)
        async with state.rate_lock:
            now = self._clock()
            wait_for = self.min_interval_seconds - (now - state.last_request_at)
            if wait_for > 0.0:
                await asyncio.sleep(wait_for)
            state.last_request_at = self._clock()

    def snapshot(self, providers: Sequence[str] = VALID_PROVIDERS) -> dict[str, dict[str, Any]]:
        now = self._clock()
        out: dict[str, dict[str, Any]] = {}
        for name in providers:
            state = self._states.get(name)
            if state is None:
                out[name] = {
                    "cooling_down": False,
                    "cooldown_remaining_sec": 0,
                    "consecutive_risk_hits": 0,
                    "last_error": "",
                }
            else:
                rem = max(0.0, state.cooldown_until - now)
                out[name] = {
                    "cooling_down": rem > 0.0,
                    "cooldown_remaining_sec": int(math.ceil(rem)),
                    "consecutive_risk_hits": state.consecutive_risk_hits,
                    "last_error": state.last_error,
                }
        return out
