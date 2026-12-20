"""Pure-Python X / Twitter single-tweet URL matcher and FixTweet/VxTwitter parser.

Shared between the out-of-process `plugins/web_tools` container and the main
`hakimi` engine so both layers enforce identical URL, media, and text bounds.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

X_TWEET_HOSTS = frozenset(
    {
        "x.com",
        "www.x.com",
        "mobile.x.com",
        "twitter.com",
        "www.twitter.com",
        "mobile.twitter.com",
        "fxtwitter.com",
        "www.fxtwitter.com",
        "fixupx.com",
        "www.fixupx.com",
        "vxtwitter.com",
        "www.vxtwitter.com",
        "fixvx.com",
        "www.fixvx.com",
    }
)

X_TWEET_PROVIDERS = frozenset({"fxtwitter", "vxtwitter"})

_SCREEN_NAME_RE = re.compile(r"^[A-Za-z0-9_]{1,32}$")
_TWEET_ID_RE = re.compile(r"^[0-9]{1,25}$")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_TAG_ESCAPE_RE = re.compile(r"\[(AT|MEME|CQ):", re.I)

_ALLOWED_MEDIA_HOST = "pbs.twimg.com"
_ALLOWED_MEDIA_PREFIXES = (
    "/media/",
    "/ext_tw_video_thumb/",
    "/amplify_video_thumb/",
    "/tweet_video_thumb/",
    "/card_img/",
    "/article_cover_img/",
)
_ALLOWED_TRAILING_SEGMENTS = frozenset(
    {"photo", "video", "analytics", "quotes", "retweets", "likes", "media_tags"}
)

X_TITLE_MAX_CHARS = 120
X_DESCRIPTION_MAX_CHARS = 160
X_SUMMARY_MAX_CHARS = 900
X_MAX_MEDIA_URLS = 2


@dataclass(frozen=True)
class XTweetRef:
    """Validated reference to a single public X / Twitter status."""

    screen_name: str
    tweet_id: str
    canonical_url: str

    @property
    def fxtwitter_api_url(self) -> str:
        if self.screen_name == "i":
            return f"https://api.fxtwitter.com/status/{self.tweet_id}"
        return f"https://api.fxtwitter.com/{self.screen_name}/status/{self.tweet_id}"

    @property
    def vxtwitter_api_url(self) -> str:
        return f"https://api.vxtwitter.com/{self.screen_name}/status/{self.tweet_id}"


@dataclass(frozen=True)
class XTweetPreview:
    """Bounded, sanitized structured preview for a single X / Twitter status."""

    tweet_id: str
    canonical_url: str
    provider: str
    title: str
    description: str
    summary: str
    media_urls: tuple[str, ...] = ()

    def to_preview_dict(self) -> dict[str, Any]:
        return {
            "url": self.canonical_url,
            "title": self.title,
            "description": self.description,
            "x_tweet_id": self.tweet_id,
            "x_summary": self.summary,
            "x_media_urls": list(self.media_urls),
            "provider": self.provider,
        }


def _clean_line(value: Any, limit: int) -> str:
    if not isinstance(value, str) or not value:
        return ""
    cleaned = _CONTROL_CHARS_RE.sub(" ", value)
    cleaned = _TAG_ESCAPE_RE.sub(lambda m: f"［{m.group(1)}:", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(1, limit - 1)].rstrip() + "…"


def _clean_multiline(value: Any, limit: int) -> str:
    if not isinstance(value, str) or not value:
        return ""
    cleaned = _CONTROL_CHARS_RE.sub("", value.replace("\r\n", "\n").replace("\r", "\n"))
    cleaned = _TAG_ESCAPE_RE.sub(lambda m: f"［{m.group(1)}:", cleaned)
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in cleaned.split("\n")]
    compact = "\n".join(line for line in lines if line).strip()
    if len(compact) <= limit:
        return compact
    return compact[: max(1, limit - 1)].rstrip() + "…"


def parse_x_tweet_url(url: str) -> XTweetRef | None:
    """Return a validated `XTweetRef` if `url` points to a single X/Twitter status."""
    if not isinstance(url, str):
        return None
    raw = url.strip()
    if not raw or len(raw) > 2048 or any(ch.isspace() for ch in raw):
        return None
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return None
    scheme = (parsed.scheme or "").lower()
    if scheme not in {"http", "https"}:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    host = (parsed.hostname or "").lower().rstrip(".")
    if host not in X_TWEET_HOSTS:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    if port is not None and port not in {80, 443}:
        return None

    segments = [seg for seg in (parsed.path or "").split("/") if seg]
    screen_name = ""
    tweet_id = ""
    rest: list[str] = []

    if len(segments) >= 4 and segments[0].lower() == "i" and segments[1].lower() == "web":
        if segments[2].lower() in {"status", "statuses"}:
            screen_name = "i"
            tweet_id = segments[3]
            rest = segments[4:]
    elif len(segments) >= 3 and segments[1].lower() in {"status", "statuses"}:
        screen_name = "i" if segments[0].lower() == "i" else segments[0]
        tweet_id = segments[2]
        rest = segments[3:]
    else:
        return None

    if not _SCREEN_NAME_RE.fullmatch(screen_name) or not _TWEET_ID_RE.fullmatch(tweet_id):
        return None

    if rest:
        if rest[0].lower() not in _ALLOWED_TRAILING_SEGMENTS or len(rest) > 2:
            return None
        if len(rest) == 2 and not rest[1].isdigit():
            return None

    canonical = f"https://x.com/{screen_name}/status/{tweet_id}"
    return XTweetRef(screen_name=screen_name, tweet_id=tweet_id, canonical_url=canonical)


def normalize_x_media_url(raw: Any) -> str:
    """Validate and normalize a public `pbs.twimg.com` image URL for safe fetching."""
    if not isinstance(raw, str):
        return ""
    candidate = raw.strip()
    if not candidate or len(candidate) > 512 or any(ch.isspace() for ch in candidate):
        return ""
    try:
        parsed = urlsplit(candidate)
    except ValueError:
        return ""
    if (parsed.scheme or "").lower() != "https":
        return ""
    if parsed.username is not None or parsed.password is not None or parsed.fragment:
        return ""
    try:
        port = parsed.port
    except ValueError:
        return ""
    if port is not None and port != 443:
        return ""
    host = (parsed.hostname or "").lower().rstrip(".")
    if host != _ALLOWED_MEDIA_HOST:
        return ""
    path = parsed.path or ""
    if ".." in path or not any(path.startswith(prefix) for prefix in _ALLOWED_MEDIA_PREFIXES):
        return ""

    query_pairs = parse_qsl(parsed.query, keep_blank_values=False)
    normalized_pairs: list[tuple[str, str]] = []
    for key, val in query_pairs:
        if key == "name" and val.lower() == "orig":
            normalized_pairs.append(("name", "large"))
        else:
            normalized_pairs.append((key, val))
    query = urlencode(normalized_pairs) if normalized_pairs else ""
    return urlunsplit(("https", host, path, query, ""))


def _format_count(value: Any) -> str:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return ""
    num = int(value)
    if num < 0:
        return ""
    if num >= 100_000_000:
        return f"{num / 100_000_000:.1f}亿"
    if num >= 10_000:
        return f"{num / 10_000:.1f}万"
    return str(num)


def _format_stats(*, likes: Any, retweets: Any, replies: Any, views: Any = None) -> str:
    parts: list[str] = []
    if likes_s := _format_count(likes):
        parts.append(f"赞 {likes_s}")
    if rt_s := _format_count(retweets):
        parts.append(f"转 {rt_s}")
    if rep_s := _format_count(replies):
        parts.append(f"评 {rep_s}")
    if views_s := _format_count(views):
        parts.append(f"浏览 {views_s}")
    return " · ".join(parts)


def _dedupe_media_urls(urls: list[str]) -> tuple[str, ...]:
    out: list[str] = []
    for raw in urls:
        clean = normalize_x_media_url(raw)
        if clean and clean not in out:
            out.append(clean)
            if len(out) >= X_MAX_MEDIA_URLS:
                break
    return tuple(out)


def _extract_article_snippet(article: Any) -> str:
    if not isinstance(article, dict):
        return ""
    title = _clean_line(article.get("title"), 120)
    preview = _clean_multiline(article.get("preview_text") or article.get("previewText"), 360)
    if not preview:
        content = article.get("content")
        blocks = content.get("blocks") if isinstance(content, dict) else None
        if isinstance(blocks, list):
            chunks = [
                _clean_line(b.get("text"), 180)
                for b in blocks[:6]
                if isinstance(b, dict) and b.get("text")
            ]
            preview = _clean_multiline("\n".join(c for c in chunks if c), 360)
    if title and preview:
        return f"长文《{title}》：{preview}"
    if title:
        return f"长文《{title}》"
    return preview


def _build_preview(
    *,
    ref: XTweetRef,
    provider: str,
    author_name: str,
    author_handle: str,
    created_at: str,
    replying_to: str,
    text: str,
    article_snippet: str,
    quote_line: str,
    poll_line: str,
    community_note: str,
    media_notes: list[str],
    media_urls: tuple[str, ...],
    possibly_sensitive: bool,
    stats_line: str,
) -> XTweetPreview | None:
    handle = author_handle or ("" if ref.screen_name == "i" else ref.screen_name)
    if author_name and handle:
        author_label = f"{author_name} (@{handle})"
    elif handle:
        author_label = f"@{handle}"
    elif author_name:
        author_label = author_name
    else:
        author_label = "X 用户"

    core_body = text or article_snippet or quote_line
    if not core_body and not media_notes and not poll_line:
        return None

    title = _clean_line(f"{author_label} on X", X_TITLE_MAX_CHARS)
    desc_source = text or article_snippet or quote_line or "；".join(media_notes) or poll_line
    description = _clean_line(desc_source, X_DESCRIPTION_MAX_CHARS)

    summary_lines: list[str] = []
    header = f"X 推文｜{author_label}"
    if created_at:
        header += f"（{created_at}）"
    summary_lines.append(header)
    if replying_to:
        summary_lines.append(f"回复 @{replying_to}")
    if text:
        summary_lines.append(f"正文：{text}")
    if article_snippet:
        summary_lines.append(article_snippet)
    if quote_line:
        summary_lines.append(f"引用推文：{quote_line}")
    if poll_line:
        summary_lines.append(f"投票：{poll_line}")
    if media_notes:
        summary_lines.append("媒体：" + "；".join(media_notes))
    if possibly_sensitive and not media_urls:
        summary_lines.append("备注：该推文含敏感媒体标记，已跳过自动抓图")
    if community_note:
        summary_lines.append(f"社区注释：{community_note}")
    if stats_line:
        summary_lines.append(f"互动：{stats_line}")

    summary = _clean_multiline("\n".join(summary_lines), X_SUMMARY_MAX_CHARS)
    canonical_handle = handle if _SCREEN_NAME_RE.fullmatch(handle) else ref.screen_name
    canonical_url = f"https://x.com/{canonical_handle}/status/{ref.tweet_id}"

    return XTweetPreview(
        tweet_id=ref.tweet_id,
        canonical_url=canonical_url,
        provider=provider,
        title=title,
        description=description,
        summary=summary,
        media_urls=() if possibly_sensitive else media_urls,
    )


def _extract_fx_media(tweet: dict[str, Any], *, sensitive: bool) -> tuple[list[str], list[str]]:
    media = tweet.get("media")
    if not isinstance(media, dict):
        return [], []
    notes: list[str] = []
    photo_urls: list[str] = []
    thumb_urls: list[str] = []

    photos = media.get("photos")
    if isinstance(photos, list) and photos:
        alt_snippets: list[str] = []
        for item in photos[:4]:
            if not isinstance(item, dict):
                continue
            if not sensitive and isinstance(item.get("url"), str):
                photo_urls.append(item["url"])
            alt = _clean_line(item.get("altText") or item.get("alt_text"), 80)
            if alt:
                alt_snippets.append(alt)
        note = f"含 {len(photos)} 张图片"
        if alt_snippets:
            note += f"（图片说明：{' / '.join(alt_snippets[:2])}）"
        notes.append(note)

    videos = media.get("videos")
    if isinstance(videos, list) and videos:
        durations: list[str] = []
        for item in videos[:2]:
            if not isinstance(item, dict):
                continue
            if not sensitive and isinstance(item.get("thumbnail_url"), str):
                thumb_urls.append(item["thumbnail_url"])
            dur = item.get("duration")
            if isinstance(dur, int | float) and not isinstance(dur, bool) and dur > 0:
                durations.append(f"{int(round(dur))}s")
        note = f"含 {len(videos)} 段视频"
        if durations:
            note += f"（{'/'.join(durations)}）"
        notes.append(note)

    external = media.get("external")
    if isinstance(external, dict):
        ext_title = _clean_line(external.get("title") or external.get("url"), 80)
        if ext_title:
            notes.append(f"外链卡片：{ext_title}")

    return notes, photo_urls + thumb_urls


def parse_fxtwitter_payload(data: Any, ref: XTweetRef) -> XTweetPreview | None:
    """Parse JSON returned by `api.fxtwitter.com` into a bounded `XTweetPreview`."""
    if not isinstance(data, dict):
        return None
    tweet = data.get("tweet")
    if not isinstance(tweet, dict):
        return None
    if data.get("code") not in (None, 200):
        return None

    author = tweet.get("author") if isinstance(tweet.get("author"), dict) else {}
    author_name = _clean_line(author.get("name"), 60)
    author_handle = _clean_line(author.get("screen_name"), 32).lstrip("@")
    created_at = _clean_line(tweet.get("created_at"), 40)
    replying_to = _clean_line(tweet.get("replying_to"), 32).lstrip("@")
    text = _clean_multiline(tweet.get("text"), 520)
    article_snippet = _extract_article_snippet(tweet.get("article"))
    possibly_sensitive = bool(tweet.get("possibly_sensitive"))

    media_notes, raw_media_urls = _extract_fx_media(tweet, sensitive=possibly_sensitive)

    quote_line = ""
    quote = tweet.get("quote")
    if isinstance(quote, dict):
        q_author = quote.get("author") if isinstance(quote.get("author"), dict) else {}
        q_handle = _clean_line(q_author.get("screen_name"), 32).lstrip("@")
        q_name = _clean_line(q_author.get("name"), 40)
        q_label = f"@{q_handle}" if q_handle else q_name
        q_text = _clean_line(quote.get("text"), 220) or _extract_article_snippet(
            quote.get("article")
        )
        if q_label and q_text:
            quote_line = f"{q_label}：{q_text}"
        elif q_text:
            quote_line = q_text
        if not raw_media_urls and not possibly_sensitive and not quote.get("possibly_sensitive"):
            _q_notes, q_urls = _extract_fx_media(quote, sensitive=False)
            raw_media_urls.extend(q_urls)

    poll_line = ""
    poll = tweet.get("poll")
    if isinstance(poll, dict) and isinstance(poll.get("choices"), list):
        choices: list[str] = []
        for choice in poll["choices"][:4]:
            if not isinstance(choice, dict):
                continue
            label = _clean_line(choice.get("label"), 40)
            pct = choice.get("percentage")
            if label:
                if isinstance(pct, int | float) and not isinstance(pct, bool):
                    choices.append(f"{label}({pct:.0f}%)")
                else:
                    choices.append(label)
        poll_line = " / ".join(choices)

    cn_raw = tweet.get("community_note")
    community_note = ""
    if isinstance(cn_raw, dict):
        community_note = _clean_line(cn_raw.get("text"), 180)
    elif isinstance(cn_raw, str):
        community_note = _clean_line(cn_raw, 180)

    stats_line = _format_stats(
        likes=tweet.get("likes"),
        retweets=tweet.get("retweets"),
        replies=tweet.get("replies"),
        views=tweet.get("views"),
    )

    return _build_preview(
        ref=ref,
        provider="fxtwitter",
        author_name=author_name,
        author_handle=author_handle,
        created_at=created_at,
        replying_to=replying_to,
        text=text,
        article_snippet=article_snippet,
        quote_line=quote_line,
        poll_line=poll_line,
        community_note=community_note,
        media_notes=media_notes,
        media_urls=_dedupe_media_urls(raw_media_urls),
        possibly_sensitive=possibly_sensitive,
        stats_line=stats_line,
    )


def _extract_vx_media(data: dict[str, Any], *, sensitive: bool) -> tuple[list[str], list[str]]:
    notes: list[str] = []
    photo_urls: list[str] = []
    thumb_urls: list[str] = []
    extended = data.get("media_extended")
    photo_count = 0
    video_count = 0
    alt_snippets: list[str] = []

    if isinstance(extended, list) and extended:
        for item in extended[:4]:
            if not isinstance(item, dict):
                continue
            mtype = str(item.get("type") or "").lower()
            if mtype == "image":
                photo_count += 1
                if not sensitive and isinstance(item.get("url"), str):
                    photo_urls.append(item["url"])
                alt = _clean_line(item.get("altText"), 80)
                if alt:
                    alt_snippets.append(alt)
            elif mtype in {"video", "gif"}:
                video_count += 1
                if not sensitive and isinstance(item.get("thumbnail_url"), str):
                    thumb_urls.append(item["thumbnail_url"])
    elif isinstance(data.get("mediaURLs"), list) and data["mediaURLs"]:
        for raw_u in data["mediaURLs"][:4]:
            if isinstance(raw_u, str):
                photo_count += 1
                if not sensitive:
                    photo_urls.append(raw_u)

    if photo_count:
        note = f"含 {photo_count} 张图片"
        if alt_snippets:
            note += f"（图片说明：{' / '.join(alt_snippets[:2])}）"
        notes.append(note)
    if video_count:
        notes.append(f"含 {video_count} 段视频/动图")
    return notes, photo_urls + thumb_urls


def parse_vxtwitter_payload(data: Any, ref: XTweetRef) -> XTweetPreview | None:
    """Parse JSON returned by `api.vxtwitter.com` into a bounded `XTweetPreview`."""
    if not isinstance(data, dict):
        return None
    if data.get("error"):
        return None
    if not (data.get("tweetID") or data.get("text") or data.get("user_screen_name")):
        return None

    author_name = _clean_line(data.get("user_name"), 60)
    author_handle = _clean_line(data.get("user_screen_name"), 32).lstrip("@")
    created_at = _clean_line(data.get("date"), 40)
    replying_to = _clean_line(data.get("replyingTo"), 32).lstrip("@")
    text = _clean_multiline(data.get("text"), 520)
    article_snippet = _extract_article_snippet(data.get("article"))
    possibly_sensitive = bool(data.get("possibly_sensitive"))

    media_notes, raw_media_urls = _extract_vx_media(data, sensitive=possibly_sensitive)

    quote_line = ""
    qrt = data.get("qrt")
    if isinstance(qrt, dict):
        q_handle = _clean_line(qrt.get("user_screen_name"), 32).lstrip("@")
        q_name = _clean_line(qrt.get("user_name"), 40)
        q_label = f"@{q_handle}" if q_handle else q_name
        q_text = _clean_line(qrt.get("text"), 220)
        if q_label and q_text:
            quote_line = f"{q_label}：{q_text}"
        elif q_text:
            quote_line = q_text
        if not raw_media_urls and not possibly_sensitive and not qrt.get("possibly_sensitive"):
            _q_notes, q_urls = _extract_vx_media(qrt, sensitive=False)
            raw_media_urls.extend(q_urls)

    poll_line = ""
    poll = data.get("pollData")
    if isinstance(poll, dict) and isinstance(poll.get("options"), list):
        choices: list[str] = []
        for choice in poll["options"][:4]:
            if not isinstance(choice, dict):
                continue
            label = _clean_line(choice.get("label") or choice.get("name"), 40)
            pct = choice.get("percentage")
            if label:
                if isinstance(pct, int | float) and not isinstance(pct, bool):
                    choices.append(f"{label}({pct:.0f}%)")
                else:
                    choices.append(label)
        poll_line = " / ".join(choices)

    cn_raw = data.get("communityNote")
    community_note = ""
    if isinstance(cn_raw, dict):
        community_note = _clean_line(cn_raw.get("text"), 180)
    elif isinstance(cn_raw, str):
        community_note = _clean_line(cn_raw, 180)

    stats_line = _format_stats(
        likes=data.get("likes"),
        retweets=data.get("retweets"),
        replies=data.get("replies"),
    )

    return _build_preview(
        ref=ref,
        provider="vxtwitter",
        author_name=author_name,
        author_handle=author_handle,
        created_at=created_at,
        replying_to=replying_to,
        text=text,
        article_snippet=article_snippet,
        quote_line=quote_line,
        poll_line=poll_line,
        community_note=community_note,
        media_notes=media_notes,
        media_urls=_dedupe_media_urls(raw_media_urls),
        possibly_sensitive=possibly_sensitive,
        stats_line=stats_line,
    )
