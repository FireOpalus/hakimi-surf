"""Bounded OneBot v11 Array/CQ parsing. Parsed content is always untrusted data."""

import html
import json
import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from urllib.parse import urlsplit

from hakimi_plugin_sdk.bili_common import BV_RE, extract_url_bvid

from .audio_media import valid_record_file_id, validate_audio_url
from .models import AudioRef, FileRef, ImageRef
from .net_safety import validate_public_url
from .security import Rejected, clean_text

BV = BV_RE
URL = re.compile(r"https?://[^\s\"'<>\\，。！？）]+")
CQ = re.compile(r"\[CQ:([a-z_]+)((?:,[^\]]*)?)\]")
MAX_FORWARD_NODES = 40
MAX_FORWARD_CHARS = 20000
FORWARDED_MEDIA_ORIGIN = "转发记录（作者声明）"
_CARD_PRIMARY_URL_KEYS = frozenset({"jumpurl", "qqdocurl", "docurl", "targeturl", "weburl"})
_CARD_SECONDARY_URL_KEYS = frozenset({"link", "url"})
_CARD_IMAGE_KEYS = frozenset(
    {
        "preview",
        "picurl",
        "pic_url",
        "cover",
        "coverurl",
        "cover_url",
        "thumburl",
        "thumb_url",
        "imgurl",
        "img_url",
    }
)
_CARD_URL_FORBID_RE = re.compile(r"[\s<>\[\]\"'\\\x00-\x1f]")
_CARD_HOST_PATH_RE = re.compile(r"^[a-z0-9-]+(?:\.[a-z0-9-]+)+/\S+$", re.I)
_CARD_NON_PHOTO_EXT_RE = re.compile(r"\.(?:ico|svg)$", re.I)
_CARD_IMAGE_EXT_RE = re.compile(r"\.(?:jpe?g|png|webp|gif|bmp|ico|svg)$", re.I)
_LOCAL_FS_PREFIXES = (
    "/etc/",
    "/proc/",
    "/sys/",
    "/root/",
    "/home/",
    "/var/",
    "/tmp/",
    "/app/",
    "/run/",
    "/usr/",
    "/dev/",
)


def sanitize_filename(raw) -> str:
    cleaned = clean_text(str(raw or "")).replace("\\", "/")
    name = PurePosixPath(cleaned).name.strip()
    if name in {"", ".", ".."}:
        return ""
    return name[:120]


def valid_file_id(raw) -> str:
    if not isinstance(raw, str):
        return ""
    value = raw.strip()
    if (
        not re.fullmatch(r"[A-Za-z0-9_./=+\-]{1,1024}", value)
        or value in {".", "..", "/"}
        or ".." in value.split("/")
        or value.startswith(_LOCAL_FS_PREFIXES)
    ):
        return ""
    return value


def parse_file_ref(data: dict) -> FileRef | None:
    if not isinstance(data, dict):
        return None
    name = sanitize_filename(data.get("file_name") or data.get("name") or data.get("file"))
    file_id = valid_file_id(data.get("file_id") or data.get("id") or data.get("file"))
    raw_url = data.get("url", "")
    url = ""
    if isinstance(raw_url, str) and len(raw_url) <= 4096:
        parsed = urlsplit(raw_url)
        if (
            parsed.scheme in {"https", "http"}
            and parsed.hostname
            and not parsed.username
            and not parsed.password
        ):
            url = raw_url
    raw_size = data.get("file_size", data.get("size"))
    size = (
        int(raw_size)
        if not isinstance(raw_size, bool) and re.fullmatch(r"[0-9]{1,15}", str(raw_size or ""))
        else None
    )
    raw_busid = data.get("busid")
    busid = (
        int(raw_busid)
        if not isinstance(raw_busid, bool) and re.fullmatch(r"[0-9]{1,10}", str(raw_busid or ""))
        else None
    )
    ref = FileRef(name=name, file_id=file_id, url=url, file_size=size, busid=busid)
    return ref if ref.identity else None


def parse_audio_ref(data: dict) -> AudioRef | None:
    if not isinstance(data, dict):
        return None
    file_id = valid_record_file_id(data.get("file", ""))
    raw_url = data.get("url", "")
    url = ""
    if isinstance(raw_url, str) and raw_url:
        try:
            url = validate_audio_url(raw_url)
        except Rejected:
            url = ""
    raw_size = data.get("file_size", data.get("size"))
    size = (
        int(raw_size)
        if not isinstance(raw_size, bool) and re.fullmatch(r"[0-9]{1,15}", str(raw_size or ""))
        else None
    )
    raw_duration = data.get("duration", data.get("seconds"))
    duration: float | None = None
    if raw_duration is not None and not isinstance(raw_duration, bool):
        try:
            parsed_duration = float(raw_duration)
            if 0 < parsed_duration <= 86400:
                duration = parsed_duration
        except (TypeError, ValueError):
            duration = None
    ref = AudioRef(url=url, file=file_id, file_size=size, duration=duration)
    return ref if ref.identity else None


@dataclass
class RichMessage:
    text: str = ""
    command_text: str = ""
    addressed: bool = False
    mentioned_ids: list[str] = field(default_factory=list)
    reply_ids: list[str] = field(default_factory=list)
    images: list[ImageRef] = field(default_factory=list)
    files: list[FileRef] = field(default_factory=list)
    audios: list[AudioRef] = field(default_factory=list)
    video_ids: list[str] = field(default_factory=list)
    short_urls: list[str] = field(default_factory=list)
    card_urls: list[str] = field(default_factory=list)
    forward_ids: list[str] = field(default_factory=list)
    truncated: bool = False
    has_forward: bool = False


def cq_segments(raw: str) -> list[dict]:
    """Recognize real CQ tags before decoding entities, so escaped tags cannot @ the bot."""
    segments, pos = [], 0
    for match in CQ.finditer(raw):
        if match.start() > pos:
            segments.append(
                {"type": "text", "data": {"text": html.unescape(raw[pos : match.start()])}}
            )
        data = {}
        for pair in match[2].lstrip(",").split(","):
            key, sep, value = pair.partition("=")
            if sep:
                data[key] = html.unescape(value)
        segments.append({"type": match[1], "data": data})
        pos = match.end()
    if pos < len(raw):
        segments.append({"type": "text", "data": {"text": html.unescape(raw[pos:])}})
    return segments


_extract_bili_url_bvid = extract_url_bvid


def normalize_public_card_url(raw: str) -> str:
    """Validate and normalize a non-Bilibili-video public URL extracted from a share card."""
    if not isinstance(raw, str) or not raw:
        return ""
    candidate = html.unescape(raw).strip().rstrip("。，）)】]》")
    if not candidate:
        return ""
    if candidate.startswith("//"):
        candidate = "https:" + candidate
    checked = validate_public_url(
        candidate,
        schemes=("https", "http"),
        max_length=2048,
        allow_fragment=True,
        allow_ip_literal=False,
        require_dotted_domain=True,
        forbid_chars_re=_CARD_URL_FORBID_RE,
    )
    if not checked:
        return ""
    parsed = urlsplit(checked)
    host = (parsed.hostname or "").lower().rstrip(".")
    if host == "b23.tv" or _extract_bili_url_bvid(checked):
        return ""
    return checked


def normalize_public_card_image_url(raw: str) -> str:
    """Validate and normalize a public cover/thumbnail image URL from a share card."""
    if not isinstance(raw, str) or not raw:
        return ""
    candidate = html.unescape(raw).strip()
    if not candidate:
        return ""
    if candidate.startswith("//"):
        candidate = "https:" + candidate
    elif "://" not in candidate and _CARD_HOST_PATH_RE.fullmatch(candidate):
        candidate = "https://" + candidate
    checked = validate_public_url(
        candidate,
        schemes=("https", "http"),
        max_length=2048,
        allow_fragment=False,
        allow_ip_literal=False,
        require_dotted_domain=True,
        forbid_chars_re=_CARD_URL_FORBID_RE,
    )
    if not checked:
        return ""
    if _CARD_NON_PHOTO_EXT_RE.search(urlsplit(checked).path or ""):
        return ""
    return checked


def extract_bili_links(value: str, *, limit: int = 5) -> tuple[list[str], list[str]]:
    """Extract canonical BV IDs and validated `https://b23.tv/<id>` short URLs from text."""
    video_ids: list[str] = []
    short_urls: list[str] = []
    if not isinstance(value, str) or not value:
        return video_ids, short_urls
    candidates = BV.findall(URL.sub(" ", value))
    unescaped = html.unescape(value)
    for raw in URL.findall(unescaped):
        cleaned_url = raw.rstrip("。，）)】]》")
        bvid = _extract_bili_url_bvid(cleaned_url)
        if bvid:
            candidates.append(bvid)
    for bvid in candidates:
        if bvid not in video_ids and len(video_ids) < limit:
            video_ids.append(bvid)
    for raw in URL.findall(unescaped):
        try:
            parsed = urlsplit(raw.rstrip("。，）)】]》"))
            port = parsed.port
        except ValueError:
            continue
        if (
            parsed.scheme in {"https", "http"}
            and (parsed.hostname or "").lower() == "b23.tv"
            and not parsed.username
            and not parsed.password
            and (
                (parsed.scheme == "https" and port in {None, 443})
                or (parsed.scheme == "http" and port in {None, 80})
            )
            and re.fullmatch(r"/[A-Za-z0-9]{1,32}", parsed.path)
        ):
            url = "https://b23.tv" + parsed.path
            if url not in short_urls and len(short_urls) < limit:
                short_urls.append(url)
    return video_ids, short_urls


def parse_message(message: list | str, bot_id: str, *, max_chars: int = 8000) -> RichMessage:
    result = RichMessage()
    pieces, direct = [], []
    card_preview_images: list[ImageRef] = []
    remaining = 300

    def links(value: str):
        found_bvids, found_shorts = extract_bili_links(value, limit=5)
        for bvid in found_bvids:
            if bvid not in result.video_ids and len(result.video_ids) < 5:
                result.video_ids.append(bvid)
        for url in found_shorts:
            if url not in result.short_urls and len(result.short_urls) < 5:
                result.short_urls.append(url)

    def add_card_url(url: str):
        if url and url not in result.card_urls and len(result.card_urls) < 4:
            result.card_urls.append(url)

    def add(value: str):
        if not isinstance(value, str):
            raise Rejected("invalid_segment")
        pieces.append(value)
        links(value)
        if sum(map(len, pieces)) > max_chars:
            raise Rejected("message_too_large")

    def card(
        value,
        depth=0,
        *,
        primary_urls: list[str] | None = None,
        secondary_urls: list[str] | None = None,
        preview_imgs: list[str] | None = None,
    ):
        nonlocal remaining
        remaining -= 1
        if depth > 8 or remaining < 0:
            raise Rejected("message_too_complex")
        if isinstance(value, dict):
            for key, child in value.items():
                key_l = str(key).lower()
                if isinstance(child, str):
                    links(child)
                    # Preserve instructions hidden in card titles/descriptions for the safety gate.
                    if key_l in {"title", "desc", "description", "prompt", "content", "text"}:
                        add(child)
                    elif primary_urls is not None and key_l in _CARD_PRIMARY_URL_KEYS:
                        if norm := normalize_public_card_url(child):
                            if norm not in primary_urls:
                                primary_urls.append(norm)
                    elif secondary_urls is not None and key_l in _CARD_SECONDARY_URL_KEYS:
                        if norm := normalize_public_card_url(child):
                            if norm not in secondary_urls:
                                secondary_urls.append(norm)
                    elif preview_imgs is not None and key_l in _CARD_IMAGE_KEYS:
                        if img_url := normalize_public_card_image_url(child):
                            if img_url not in preview_imgs:
                                preview_imgs.append(img_url)
                elif isinstance(child, (dict, list)):
                    card(
                        child,
                        depth + 1,
                        primary_urls=primary_urls,
                        secondary_urls=secondary_urls,
                        preview_imgs=preview_imgs,
                    )
        elif isinstance(value, list):
            for child in value:
                card(
                    child,
                    depth + 1,
                    primary_urls=primary_urls,
                    secondary_urls=secondary_urls,
                    preview_imgs=preview_imgs,
                )
        elif isinstance(value, str):
            links(value)

    def walk(raw, depth=0):
        nonlocal remaining
        if depth > 4:
            raise Rejected("message_too_complex")
        if isinstance(raw, str):
            if len(raw) > 65536:
                raise Rejected("message_too_large")
            raw = cq_segments(raw)
        if not isinstance(raw, list):
            raise Rejected("invalid_message")
        for segment in raw:
            remaining -= 1
            if remaining < 0:
                raise Rejected("message_too_complex")
            if not isinstance(segment, dict) or not isinstance(segment.get("data"), dict):
                raise Rejected("invalid_segment")
            kind, data = segment.get("type"), segment["data"]
            if kind == "text":
                text = data.get("text", "")
                add(text)
                if depth == 0:
                    direct.append(text)
            elif kind == "at":
                target = str(data.get("qq", ""))
                if depth == 0 and (target == "all" or re.fullmatch(r"[0-9]{1,20}", target)):
                    if target not in result.mentioned_ids and len(result.mentioned_ids) < 32:
                        result.mentioned_ids.append(target)
                if depth == 0 and str(data.get("qq")) == bot_id:
                    result.addressed = True
                add("[提及机器人]" if str(data.get("qq")) == bot_id else "[提及群友]")
            elif kind in {"image", "mface"}:
                url = data.get("url", "")
                file = data.get("file", "")
                # A native opaque file id is useful over WS; paths/URLs in this field are not.
                file = (
                    file
                    if isinstance(file, str)
                    and re.fullmatch(r"[A-Za-z0-9_.=+\-]{1,1024}", file)
                    and file not in {".", ".."}
                    else ""
                )
                url = url if isinstance(url, str) and url.startswith("https://") else ""
                size = data.get("file_size")
                size = (
                    int(size)
                    if not isinstance(size, bool) and re.fullmatch(r"[0-9]{1,15}", str(size))
                    else None
                )
                sub_raw = data.get("sub_type", data.get("subType"))
                is_sticker = (
                    kind == "mface"
                    or bool(data.get("emoji_id"))
                    or (
                        not isinstance(sub_raw, bool)
                        and re.fullmatch(r"[0-9]{1,4}", str(sub_raw or "")) is not None
                        and int(str(sub_raw)) != 0
                    )
                )
                ref = ImageRef(url=url, file=file, file_size=size, is_sticker=is_sticker)
                if not ref.identity:
                    result.truncated = True
                elif ref.identity not in [i.identity for i in result.images]:
                    if len(result.images) < 2:
                        result.images.append(ref)
                    else:
                        result.truncated = True
                add("[商城贴纸]" if kind == "mface" else "[图片]")
            elif kind == "face":
                face = str(data.get("id", ""))
                label = {
                    "0": "惊讶",
                    "1": "撇嘴",
                    "2": "色",
                    "3": "发呆",
                    "4": "得意",
                    "5": "流泪",
                    "6": "害羞",
                    "9": "大哭",
                    "14": "微笑",
                    "21": "可爱",
                    "24": "饥饿",
                    "28": "憨笑",
                    "30": "奋斗",
                    "32": "疑问",
                    "38": "敲打",
                    "66": "爱心",
                    "76": "赞",
                    "97": "擦汗",
                    "178": "笑哭",
                }.get(face)
                add(
                    "[表情：" + label + "]"
                    if label
                    else "[表情" + (face if face.isdigit() and len(face) <= 6 else "") + "]"
                )
            elif kind == "json":
                content = data.get("data", {})
                if isinstance(content, str):
                    if len(content) > 32768:
                        raise Rejected("card_too_large")
                    try:
                        content = json.loads(content)
                    except (ValueError, RecursionError):
                        raise Rejected("invalid_card") from None
                add("[分享卡片]")
                before_bvids = len(result.video_ids)
                before_shorts = len(result.short_urls)
                primary_urls: list[str] = []
                secondary_urls: list[str] = []
                preview_imgs: list[str] = []
                card(
                    content,
                    primary_urls=primary_urls,
                    secondary_urls=secondary_urls,
                    preview_imgs=preview_imgs,
                )
                page_urls = primary_urls or [
                    u
                    for u in secondary_urls
                    if not _CARD_IMAGE_EXT_RE.search(urlsplit(u).path or "")
                ]
                for url in page_urls[:2]:
                    add_card_url(url)
                is_bili_video_card = (
                    len(result.video_ids) > before_bvids or len(result.short_urls) > before_shorts
                )
                if not is_bili_video_card and preview_imgs:
                    card_preview_images.append(
                        ImageRef(
                            url=preview_imgs[0],
                            is_card_preview=True,
                            origin="分享卡片封面",
                        )
                    )
            elif kind == "share":
                add("[分享卡片]")
                before_bvids = len(result.video_ids)
                before_shorts = len(result.short_urls)
                for text_key in ("title", "content"):
                    val = data.get(text_key)
                    if isinstance(val, str) and val.strip():
                        add(val)
                raw_url = data.get("url")
                if isinstance(raw_url, str) and raw_url.strip():
                    links(raw_url)
                    if norm := normalize_public_card_url(raw_url):
                        add_card_url(norm)
                is_bili_video_card = (
                    len(result.video_ids) > before_bvids or len(result.short_urls) > before_shorts
                )
                raw_img = data.get("image")
                if not is_bili_video_card and isinstance(raw_img, str):
                    if img_url := normalize_public_card_image_url(raw_img):
                        card_preview_images.append(
                            ImageRef(
                                url=img_url,
                                is_card_preview=True,
                                origin="分享卡片封面",
                            )
                        )
            elif kind == "forward":
                result.has_forward = True
                ref = str(data.get("id", ""))
                if re.fullmatch(r"[A-Za-z0-9_.=+\-]{1,256}", ref) and len(result.forward_ids) < 4:
                    result.forward_ids.append(ref)
                else:
                    result.truncated = True
                add("[合并转发]")
            elif kind == "node":
                result.has_forward = True
                add("[转发内容]")
                start = len(pieces)
                # An inline node carries the same unverified origin as a
                # get_forward_msg result. Leave adjacent direct media alone.
                media = (result.files, result.images, result.audios, card_preview_images)
                offsets = [len(refs) for refs in media]
                walk(data.get("content", []), depth + 1)
                for refs, offset in zip(media, offsets, strict=True):
                    for index in range(offset, len(refs)):
                        refs[index] = refs[index].model_copy(
                            update={"origin": FORWARDED_MEDIA_ORIGIN}
                        )
                if not any(part.strip() for part in pieces[start:]):
                    result.truncated = True
            elif kind == "reply":
                ref = str(data.get("id", ""))
                if depth == 0 and re.fullmatch(r"-?[0-9]{1,30}", ref):
                    if ref not in result.reply_ids and len(result.reply_ids) < 2:
                        result.reply_ids.append(ref)
                    elif ref not in result.reply_ids:
                        result.truncated = True
                else:
                    result.truncated = True
                add("[引用消息]")
            elif kind == "file":
                ref = parse_file_ref(data)
                # A display name alone cannot be used to fetch an attachment.
                if ref is None or not (ref.file_id or ref.url):
                    result.truncated = True
                elif ref.identity not in [f.identity for f in result.files]:
                    if len(result.files) < 2:
                        result.files.append(ref)
                    else:
                        result.truncated = True
                label = ref.name if ref and ref.name else ""
                add(f"[文件：{label}]" if label else "[文件]")
            elif kind == "record":
                ref = parse_audio_ref(data)
                if not ref or not ref.identity:
                    result.truncated = True
                elif ref.identity not in [a.identity for a in result.audios]:
                    if len(result.audios) < 64:
                        result.audios.append(ref)
                    else:
                        result.truncated = True
                add("[语音]")
            else:
                # Never execute unknown segments (music, video, xml, location, poke, etc.).
                if kind in {"music", "video"}:
                    result.truncated = True
                add("[其他消息段]")

    walk(message)
    existing_image_ids = {img.identity for img in result.images}
    for preview_ref in card_preview_images:
        if len(result.images) >= 2:
            break
        if preview_ref.identity and preview_ref.identity not in existing_image_ids:
            result.images.append(preview_ref)
            existing_image_ids.add(preview_ref.identity)
    result.text = clean_text("\n".join(pieces))
    result.command_text = clean_text("".join(direct))
    return result


def parse_forward(data: dict, bot_id: str, *, include_authors: bool = False) -> RichMessage:
    if not isinstance(data, dict):
        raise Rejected("invalid_forward")
    nodes = data.get("messages", data.get("message", []))
    if not isinstance(nodes, list):
        raise Rejected("forward_too_large")
    if include_authors:
        result = RichMessage()
        lines = []
        for node in nodes[:MAX_FORWARD_NODES]:
            if not isinstance(node, dict):
                raise Rejected("invalid_forward")
            sender = node.get("sender") or {}
            if not isinstance(sender, dict):
                sender = {}
            uid = str(sender.get("user_id", node.get("user_id", "")))
            uid = uid if re.fullmatch(r"[1-9][0-9]{0,19}", uid) else "未知"
            name = clean_text(str(sender.get("nickname", node.get("nickname", "群友"))))[:80]
            name = re.sub(r"[\r\n\[\]]", " ", name)
            if uid == bot_id:
                name = "吉米奈喵"
            author = "我自己(吉米奈喵)" if uid == bot_id else f"{name}(QQ:{uid})"
            rich = parse_message(node.get("content", node.get("message", [])), bot_id)
            # Author labels are not message content. Nested references are
            # deliberately not followed and may hide the requested attachment.
            if not rich.text:
                result.truncated = True
                continue
            lines.append(f"[转发记录 - {author}]: {rich.text}")
            for ref in rich.images:
                if ref.identity not in [i.identity for i in result.images]:
                    if len(result.images) < 2:
                        result.images.append(
                            ref.model_copy(
                                update={
                                    "sender_id": uid if uid != "未知" else "",
                                    "sender_nickname": name,
                                    "origin": FORWARDED_MEDIA_ORIGIN,
                                }
                            )
                        )
                    else:
                        result.truncated = True
            for ref in rich.files:
                if ref.identity not in [f.identity for f in result.files]:
                    if len(result.files) < 2:
                        result.files.append(
                            ref.model_copy(
                                update={
                                    "sender_id": uid if uid != "未知" else "",
                                    "sender_nickname": name,
                                    "origin": FORWARDED_MEDIA_ORIGIN,
                                }
                            )
                        )
                    else:
                        result.truncated = True
            for ref in rich.audios:
                if ref.identity not in [a.identity for a in result.audios]:
                    if len(result.audios) < 64:
                        result.audios.append(
                            ref.model_copy(
                                update={
                                    "sender_id": uid if uid != "未知" else "",
                                    "sender_nickname": name,
                                    "origin": FORWARDED_MEDIA_ORIGIN,
                                }
                            )
                        )
                    else:
                        result.truncated = True
            if rich.truncated or rich.forward_ids or rich.reply_ids:
                result.truncated = True
            for dest, values, cap in (
                (result.video_ids, rich.video_ids, 5),
                (result.short_urls, rich.short_urls, 5),
                (result.card_urls, rich.card_urls, 4),
            ):
                for value in values:
                    if len(dest) < cap and value not in dest:
                        dest.append(value)
            if sum(map(len, lines)) > MAX_FORWARD_CHARS - 500:
                result.truncated = True
                break
        body = "\n".join(lines)
        if len(nodes) > MAX_FORWARD_NODES or len(body) > MAX_FORWARD_CHARS:
            result.truncated = True
        result.text = body[:MAX_FORWARD_CHARS]
        return result
    segments = []
    for node in nodes[:15]:
        if not isinstance(node, dict):
            raise Rejected("invalid_forward")
        segments.append(
            {"type": "node", "data": {"content": node.get("content", node.get("message", []))}}
        )
    # All content remains nested: no quoted @ or slash command becomes an instruction.
    result = parse_message(segments, bot_id, max_chars=24000)
    if not result.text or len(nodes) > 15 or result.forward_ids:
        result.truncated = True
    return result
