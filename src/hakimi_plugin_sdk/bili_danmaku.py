"""Pure-Python stdlib protobuf parser and highlight summarizer for Bilibili danmaku.

Decodes ``/x/v2/dm/web/seg.so`` (``DmSegMobileReply`` / ``DanmakuElem``) without
any third-party protobuf runtime or ``hakimi.*`` imports, matching the compact
``{total_sampled, density_peaks, top_danmaku}`` schema returned by DX4600's
``node_agent/bili_danmaku.py``.
"""

from __future__ import annotations

import json
import math
import re
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Sequence
from typing import Any

MAX_SEG_BYTES = 2 * 1024 * 1024
MAX_PARSED_ELEMS = 5000
MAX_HIGHLIGHT_JSON_BYTES = 7_500
# Skip advanced/scripted danmaku modes (7=special, 8=code, 9=BAS) that carry JSON/code blobs.
_SKIP_MODES: frozenset[int] = frozenset({7, 8, 9})
_WS_RE = re.compile(r"\s+")


def _clean_dm_text(text: Any, *, max_len: int = 80) -> str:
    raw = "".join(
        c
        for c in unicodedata.normalize("NFKC", str(text or ""))
        if c == " " or not unicodedata.category(c).startswith("C")
    )
    cleaned = _WS_RE.sub(" ", raw).strip()
    return cleaned[:max_len]


def _format_mmss(seconds: int) -> str:
    sec = max(0, int(seconds))
    mins, rem = divmod(sec, 60)
    if mins >= 60:
        hours, mins = divmod(mins, 60)
        return f"{hours}:{mins:02d}:{rem:02d}"
    return f"{mins:02d}:{rem:02d}"


def _read_varint(buf: memoryview, pos: int, end: int) -> tuple[int, int] | None:
    result = 0
    shift = 0
    for _ in range(10):
        if pos >= end:
            return None
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, pos
        shift += 7
    return None


def _to_signed_int32(val: int) -> int:
    val &= 0xFFFFFFFF
    return val - 0x100000000 if val >= 0x80000000 else val


def _skip_field(buf: memoryview, pos: int, end: int, wire_type: int) -> int | None:
    if wire_type == 0:
        res = _read_varint(buf, pos, end)
        return res[1] if res is not None else None
    if wire_type == 1:
        return pos + 8 if pos + 8 <= end else None
    if wire_type == 2:
        res = _read_varint(buf, pos, end)
        if res is None:
            return None
        length, next_pos = res
        if length < 0 or next_pos + length > end:
            return None
        return next_pos + length
    if wire_type == 5:
        return pos + 4 if pos + 4 <= end else None
    return None


def _parse_danmaku_elem(buf: memoryview, start: int, end: int) -> dict[str, Any] | None:
    pos = start
    progress_ms = 0
    mode = 1
    content = ""
    weight = 0

    while pos < end:
        tag_res = _read_varint(buf, pos, end)
        if tag_res is None:
            return None
        tag, pos = tag_res
        field_num = tag >> 3
        wire_type = tag & 0x07
        if field_num <= 0:
            return None

        if field_num == 2 and wire_type == 0:
            val_res = _read_varint(buf, pos, end)
            if val_res is None:
                return None
            raw_prog, pos = val_res
            prog = _to_signed_int32(raw_prog)
            progress_ms = prog if 0 <= prog <= 86_400_000 else 0
        elif field_num == 3 and wire_type == 0:
            val_res = _read_varint(buf, pos, end)
            if val_res is None:
                return None
            raw_mode, pos = val_res
            mode = _to_signed_int32(raw_mode)
        elif field_num == 7 and wire_type == 2:
            len_res = _read_varint(buf, pos, end)
            if len_res is None:
                return None
            length, pos = len_res
            if length < 0 or pos + length > end:
                return None
            try:
                content = bytes(buf[pos : pos + length]).decode("utf-8", errors="replace")
            except Exception:
                content = ""
            pos += length
        elif field_num == 9 and wire_type == 0:
            val_res = _read_varint(buf, pos, end)
            if val_res is None:
                return None
            raw_w, pos = val_res
            w = _to_signed_int32(raw_w)
            weight = max(0, min(w, 100))
        else:
            skipped = _skip_field(buf, pos, end, wire_type)
            if skipped is None:
                return None
            pos = skipped

    if mode in _SKIP_MODES:
        return None
    cleaned = _clean_dm_text(content, max_len=80)
    if not cleaned:
        return None
    return {
        "progress_ms": progress_ms,
        "mode": mode,
        "content": cleaned,
        "weight": weight,
    }


def parse_dm_seg_mobile_reply(
    data: bytes | bytearray | memoryview, *, max_elems: int = MAX_PARSED_ELEMS
) -> list[dict[str, Any]]:
    """Decode Bilibili ``DmSegMobileReply`` protobuf bytes into normalized elem dicts.

    Malformed or non-protobuf inputs (e.g. HTML/JSON error pages) gracefully return ``[]``.
    """
    if not data or len(data) > MAX_SEG_BYTES:
        return []
    view = memoryview(data)
    end = len(view)
    pos = 0
    elems: list[dict[str, Any]] = []
    cap = max(1, min(int(max_elems), MAX_PARSED_ELEMS))

    while pos < end and len(elems) < cap:
        tag_res = _read_varint(view, pos, end)
        if tag_res is None:
            return elems if elems else []
        tag, pos = tag_res
        field_num = tag >> 3
        wire_type = tag & 0x07
        if field_num <= 0:
            return elems if elems else []

        if field_num == 1 and wire_type == 2:
            len_res = _read_varint(view, pos, end)
            if len_res is None:
                return elems if elems else []
            length, pos = len_res
            if length < 0 or pos + length > end:
                return elems if elems else []
            parsed = _parse_danmaku_elem(view, pos, pos + length)
            if parsed is not None:
                elems.append(parsed)
            pos += length
        else:
            skipped = _skip_field(view, pos, end, wire_type)
            if skipped is None:
                return elems if elems else []
            pos = skipped

    return elems


def summarize_danmaku(
    elems: Sequence[dict[str, Any]],
    *,
    duration: float | None = None,
    max_items: int = 20,
    max_peaks: int = 5,
    bucket_seconds: int | None = None,
) -> dict[str, Any]:
    """Build bounded ``{total_sampled, density_peaks, top_danmaku}`` highlights (< 8 KiB)."""
    valid_elems: list[dict[str, Any]] = []
    for item in elems:
        if not isinstance(item, dict):
            continue
        text = _clean_dm_text(item.get("content", ""), max_len=80)
        if not text:
            continue
        raw_ms = item.get("progress_ms", item.get("progress", 0))
        progress_ms = (
            int(raw_ms)
            if isinstance(raw_ms, (int, float))
            and not isinstance(raw_ms, bool)
            and math.isfinite(float(raw_ms))
            and 0 <= raw_ms <= 86_400_000
            else 0
        )
        raw_w = item.get("weight", 0)
        weight = (
            int(raw_w)
            if isinstance(raw_w, (int, float))
            and not isinstance(raw_w, bool)
            and math.isfinite(float(raw_w))
            and raw_w >= 0
            else 0
        )
        valid_elems.append(
            {"progress_ms": progress_ms, "content": text, "weight": min(weight, 100)}
        )

    total = len(valid_elems)
    if total == 0:
        return {"total_sampled": 0, "density_peaks": [], "top_danmaku": []}

    if bucket_seconds is None:
        if duration is not None and math.isfinite(duration) and duration > 600:
            bucket_sec = 30
        elif duration is not None and math.isfinite(duration) and duration <= 120:
            bucket_sec = 10
        else:
            bucket_sec = 15
    else:
        bucket_sec = max(5, min(int(bucket_seconds), 60))

    buckets: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for elem in valid_elems:
        sec = elem["progress_ms"] // 1000
        b_idx = sec // bucket_sec
        buckets[b_idx].append(elem)

    ranked_buckets = sorted(buckets.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    peaks: list[dict[str, Any]] = []
    for b_idx, b_elems in ranked_buckets[: max(1, min(int(max_peaks), 8))]:
        start_sec = b_idx * bucket_sec
        counts = Counter(e["content"] for e in b_elems)
        best_weight: dict[str, int] = {}
        for e in b_elems:
            c = e["content"]
            if e["weight"] > best_weight.get(c, -1):
                best_weight[c] = e["weight"]
        sample_texts = sorted(
            counts.keys(),
            key=lambda txt: (-counts[txt], -best_weight.get(txt, 0), txt),
        )[:3]
        peaks.append(
            {
                "time": _format_mmss(start_sec),
                "start_sec": start_sec,
                "count": len(b_elems),
                "samples": [s[:60] for s in sample_texts],
            }
        )
    peaks.sort(key=lambda p: p["start_sec"])

    # Aggregate unique danmaku by normalized lowercase key to cluster repeated memes.
    clusters: dict[str, dict[str, Any]] = {}
    for elem in valid_elems:
        txt = elem["content"]
        norm = txt.lower()
        entry = clusters.get(norm)
        if entry is None:
            clusters[norm] = {
                "text": txt,
                "count": 1,
                "max_weight": elem["weight"],
                "first_ms": elem["progress_ms"],
            }
        else:
            entry["count"] += 1
            if elem["weight"] > entry["max_weight"]:
                entry["max_weight"] = elem["weight"]
                entry["text"] = txt
            if elem["progress_ms"] < entry["first_ms"]:
                entry["first_ms"] = elem["progress_ms"]

    ranked_dm = sorted(
        clusters.values(),
        key=lambda c: (
            -(c["count"] * 3 + c["max_weight"]),
            -c["count"],
            -c["max_weight"],
            c["first_ms"],
        ),
    )
    cap_items = max(1, min(int(max_items), 30))
    top_danmaku: list[str] = []
    for cluster in ranked_dm[:cap_items]:
        ts = _format_mmss(cluster["first_ms"] // 1000)
        line = f"[{ts}] {cluster['text'][:64]}"
        if cluster["count"] > 1:
            line = f"{line} (x{cluster['count']})"
        top_danmaku.append(line)

    result: dict[str, Any] = {
        "total_sampled": total,
        "density_peaks": peaks,
        "top_danmaku": top_danmaku,
    }
    return _bound_highlights_size(result)


def _bound_highlights_size(result: dict[str, Any]) -> dict[str, Any]:
    while len(
        json.dumps(result, ensure_ascii=False).encode("utf-8")
    ) > MAX_HIGHLIGHT_JSON_BYTES and (result["top_danmaku"] or result["density_peaks"]):
        if result["top_danmaku"]:
            result["top_danmaku"] = result["top_danmaku"][:-1]
        elif result["density_peaks"]:
            result["density_peaks"] = result["density_peaks"][:-1]
    return result


def normalize_danmaku_highlights(raw: Any, *, max_items: int = 20) -> dict[str, Any] | None:
    """Validate and sanitize a ``bili.danmaku_sample`` payload into canonical schema."""
    if not isinstance(raw, dict):
        return None
    raw_total = raw.get("total_sampled", 0)
    total = (
        int(raw_total)
        if isinstance(raw_total, (int, float))
        and not isinstance(raw_total, bool)
        and math.isfinite(float(raw_total))
        and raw_total >= 0
        else 0
    )

    peaks: list[dict[str, Any]] = []
    for item in (raw.get("density_peaks") or [])[:8]:
        if not isinstance(item, dict):
            continue
        raw_sec = item.get("start_sec", item.get("time_sec", item.get("sec", 0)))
        start_sec = (
            int(raw_sec)
            if isinstance(raw_sec, (int, float))
            and not isinstance(raw_sec, bool)
            and math.isfinite(float(raw_sec))
            and raw_sec >= 0
            else 0
        )
        raw_time = _clean_dm_text(item.get("time", ""), max_len=16) or _format_mmss(start_sec)
        raw_count = item.get("count", 0)
        count = (
            int(raw_count)
            if isinstance(raw_count, (int, float))
            and not isinstance(raw_count, bool)
            and raw_count >= 0
            else 0
        )
        raw_samples = item.get("samples") or item.get("top") or []
        samples = [
            cleaned
            for s in (raw_samples[:3] if isinstance(raw_samples, list) else [])
            if (cleaned := _clean_dm_text(s, max_len=60))
        ]
        peaks.append(
            {
                "time": raw_time,
                "start_sec": start_sec,
                "count": count,
                "samples": samples,
            }
        )

    top_dm: list[str] = []
    cap = max(1, min(int(max_items), 30))
    for item in (raw.get("top_danmaku") or [])[:cap]:
        if isinstance(item, str):
            line = _clean_dm_text(item, max_len=96)
        elif isinstance(item, dict):
            txt = _clean_dm_text(item.get("content", item.get("text", "")), max_len=64)
            if not txt:
                continue
            ts = _clean_dm_text(item.get("time", ""), max_len=16)
            if not ts and isinstance(item.get("progress_ms"), (int, float)):
                ts = _format_mmss(int(item["progress_ms"]) // 1000)
            cnt = item.get("count")
            line = f"[{ts}] {txt}" if ts else txt
            if isinstance(cnt, int) and not isinstance(cnt, bool) and cnt > 1:
                line = f"{line} (x{cnt})"
        else:
            continue
        if line and line not in top_dm:
            top_dm.append(line)

    if total == 0 and not peaks and not top_dm:
        return None
    return _bound_highlights_size(
        {
            "total_sampled": max(total, len(top_dm)),
            "density_peaks": peaks,
            "top_danmaku": top_dm,
        }
    )


def format_danmaku_highlights(highlights: dict[str, Any] | None, *, max_chars: int = 1200) -> str:
    """Render normalized danmaku highlights into a compact Chinese summary string."""
    normalized = normalize_danmaku_highlights(highlights)
    if normalized is None:
        return ""
    lines: list[str] = [f"采样弹幕 {normalized['total_sampled']} 条"]
    peaks = normalized.get("density_peaks") or []
    if peaks:
        peak_parts: list[str] = []
        for p in peaks[:5]:
            sample_str = " / ".join(p.get("samples") or [])
            if sample_str:
                peak_parts.append(f"{p['time']}({p['count']}条: {sample_str})")
            else:
                peak_parts.append(f"{p['time']}({p['count']}条)")
        lines.append("高能弹幕峰值: " + "；".join(peak_parts))
    top_dm = normalized.get("top_danmaku") or []
    if top_dm:
        lines.append("热词/代表弹幕: " + " | ".join(top_dm[:15]))
    rendered = "\n".join(lines)
    return rendered[: max(64, int(max_chars))]


__all__ = [
    "MAX_HIGHLIGHT_JSON_BYTES",
    "MAX_PARSED_ELEMS",
    "MAX_SEG_BYTES",
    "format_danmaku_highlights",
    "normalize_danmaku_highlights",
    "parse_dm_seg_mobile_reply",
    "summarize_danmaku",
]
