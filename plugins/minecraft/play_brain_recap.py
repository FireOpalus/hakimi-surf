"""Session recap buffers, player/say deduplication, and milestone formatting."""

from __future__ import annotations

import logging
import math
import re
import time
from collections.abc import Sequence
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from hakimi_plugin_sdk.mc_common import (
    clean_mc_chat_highlight,
    localize_mc_terms,
    strip_leading_mc_prefix,
)

from .play_brain_models import (
    _COLLAPSE_WS_RE,
    _MAX_DAILY_RECAP_CHATS,
    _MAX_DAILY_RECAP_MILESTONES,
    _MAX_DAILY_RECAP_PLAYERS,
    _PLAYER_NAME_RE,
    _PROGRESSION_STAGE_LABELS,
    _PROGRESSION_STAGE_ORDER,
    _ROUTINE_DAILY_MILESTONES,
    _ROUTINE_RECAP_ACTIONS,
    DailyRecapState,
    _clean_text,
    _is_near_duplicate_say,
    _sanitize_text,
    _scrub_patterns,
    normalize_item_alias,
)

log = logging.getLogger("hakimi_plugin_minecraft")
_SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
_INTERACT_MILESTONE_LABELS: dict[str, str] = {
    "light_portal": "点燃下界传送门",
    "enter_portal": "穿越传送门",
    "throw_eye": "投掷末影之眼",
    "fill_water": "打满水桶",
    "place_water": "放置水源",
    "pickup_water": "收回水源",
    "reclaim_bed": "收回床铺",
    "reclaim_station": "收回工作站",
}
_ROUTINE_EXTRA_MILESTONES: frozenset[str] = frozenset(
    {
        "合成火把",
        "获取火把",
        "合成木棍",
        "获取木棍",
        "合成橡木板",
        "获取橡木板",
        "合成石镐",
        "获取石镐",
        "收回工作站",
        "收回床铺",
    }
)
_RARE_HIGHLIGHT_KEYWORDS: tuple[str, ...] = (
    "深层钻石矿",
    "钻石矿",
    "深层绿宝石矿",
    "绿宝石矿",
    "远古残骸",
    "末地传送门框架",
    "深层金矿",
    "下界金矿",
    "金矿",
    "黑曜石",
    "刷怪笼",
    "钻石",
)
_BASIC_DISCOVERY_EXCLUSIONS: frozenset[str] = frozenset(
    {
        "铁矿",
        "深层铁矿",
        "煤矿",
        "深层煤矿",
        "铜矿",
        "深层铜矿",
        "石头",
        "圆石",
        "深板岩",
        "深板岩圆石",
        "花岗岩",
        "闪长岩",
        "安山岩",
        "凝灰岩",
        "沙砾",
        "泥土",
        "沙子",
        "橡木原木",
        "白桦木",
        "白桦原木",
        "云杉原木",
        "猪",
        "牛",
        "绵羊",
        "鸡",
        "鸡肉",
        "小麦",
        "小麦种子",
        "僵尸",
        "蜘蛛",
        "骷髅",
    }
)
_ROUTINE_COMBAT_MOBS: frozenset[str] = frozenset(
    {
        "僵尸",
        "僵尸村民",
        "溺尸",
        "尸壳",
        "蜘蛛",
        "洞穴蜘蛛",
        "骷髅",
        "流浪者",
        "沼骸",
        "史莱姆",
    }
)
_STAGE_ACTION_MILESTONES: frozenset[str] = frozenset(
    {"点燃下界传送门", "穿越传送门", "投掷末影之眼"}
)
_STAGE_PROMOTION_RE = re.compile(
    r"(晋升至?(?:木器开荒|石器阶段|铁器阶段|营地建设|钻石阶段|下界筹备|下界探索|末地筹备|末地决战|"
    r"[\u4e00-\u9fffA-Za-z0-9]{2,10})|"
    r"解锁(?:石器阶段|铁器阶段|营地建设|钻石阶段|下界筹备|下界探索|末地筹备|末地决战|"
    r"石器|铁器|钻石|下界|末地))"
)
_COUNT_SUFFIX_RE = re.compile(r"(?:\s*[x×]\s*\d+|\s*[（(]\d+次[）)])$", re.IGNORECASE)
_CAMP_KEYWORDS: tuple[str, ...] = ("整理营地箱子", "耕作农田", "小床", "箱子", "熔炉", "工作台")
_MONOLOGUE_STRIP_RE = re.compile(r"[\s，。！？、,.!?~～…「」『』()（）:：]+")
_PUBLIC_UNSAFE_RE = re.compile(
    r"(?i)(?:\b[xyz]\s*[:=]\s*-?\d+|-?\d+\s*,\s*-?\d+\s*,\s*-?\d+|"
    r"https?://|www\.|\b\d{1,3}(?:\.\d{1,3}){3}\b|同服\s*[:：]|聊了「|\[REDACTED\])"
)


def _clean_chat_entry(raw: Any) -> str:
    return _COLLAPSE_WS_RE.sub(" ", _scrub_patterns(_clean_text(str(raw or "")))).strip()


def _external_players(players: Sequence[str], *, bot_username: str = "") -> list[str]:
    """Return deduplicated player names, excluding only an explicit runtime bot username."""
    bot_clean = str(bot_username or "").strip()
    out: list[str] = []
    for raw in players:
        clean = str(raw or "").strip()
        if not clean:
            continue
        if bot_clean and clean == bot_clean:
            continue
        if clean not in out:
            out.append(clean)
    return out


def _split_chat_highlights(entries: Sequence[str]) -> tuple[list[str], list[str]]:
    """Conservatively classify untagged legacy chat lines as external ``peer_chats``.

    Speaker nicknames are never used to infer bot identity; outbound bot monologues
    must flow through explicit ``self_monologues`` fields instead.
    """
    peer_chats: list[str] = []
    for raw in entries:
        clean = _clean_chat_entry(raw)
        if clean and clean not in peer_chats:
            peer_chats.append(clean)
    return peer_chats, []


def _resolve_daily_chats(daily: DailyRecapState) -> tuple[list[str], list[str]]:
    """Return normalized ``(peer_chats, self_monologues)`` from explicit daily recap fields.

    Any legacy untagged ``daily.chat_highlights`` entries are conservatively merged into
    ``peer_chats`` so nickname-spoofed peer messages can never become self monologues.
    """
    peer_chats: list[str] = []
    for raw in (*daily.peer_chats, *daily.chat_highlights):
        clean = _clean_chat_entry(raw)
        if clean and clean not in peer_chats:
            peer_chats.append(clean)
    self_monologues: list[str] = []
    for raw in daily.self_monologues:
        clean = _clean_chat_entry(raw)
        if clean and clean not in self_monologues:
            self_monologues.append(clean)
    return peer_chats, self_monologues


def _extract_stage_promotion_phrase(milestone: str) -> str:
    """Extract normalized '晋升...' / '晋升至...' / '解锁...' phrase after stripping MC prefix."""
    stripped = strip_leading_mc_prefix(localize_mc_terms(str(milestone or "").strip()))
    match = _STAGE_PROMOTION_RE.search(stripped)
    if match is None:
        return ""
    return match.group(1).rstrip("啦咯了呀呢哦啊！!。.~～")


def _is_notable_combat_milestone(milestone: str) -> bool:
    """Return True only for notable/boss mob defeats, excluding routine zombie/spider/skeleton."""
    loc = _COUNT_SUFFIX_RE.sub(
        "", strip_leading_mc_prefix(localize_mc_terms(str(milestone or "").strip()))
    ).strip(" ！!。.")
    if not loc.startswith("击败"):
        return False
    target = loc[2:].strip()
    return bool(target) and target not in _ROUTINE_COMBAT_MOBS


def _is_routine_milestone(milestone: str) -> bool:
    loc = strip_leading_mc_prefix(localize_mc_terms(str(milestone or "").strip())).strip(" ！!。.")
    return not loc or loc in _ROUTINE_DAILY_MILESTONES or loc in _ROUTINE_EXTRA_MILESTONES


def _is_notable_monologue(text: str) -> bool:
    clean = _clean_text(str(text or ""))
    if not clean:
        return False
    core = _MONOLOGUE_STRIP_RE.sub("", clean)
    return len(core) >= 3


_ANY_MC_PREFIX_RE = re.compile(r"在\s*(?:minecraft|我的世界|mc)", re.IGNORECASE)
_NESTED_MC_RE = re.compile(
    r"(?:在\s*(?:minecraft|我的世界|mc)(?:\s*(?:世界|服务器)?\s*(?:里|中|的))?\s*)",
    re.IGNORECASE,
)


def _localized_unique_milestones(milestones: Sequence[str]) -> list[str]:
    out: list[str] = []
    for item in milestones:
        raw_str = str(item or "").strip()
        clean = strip_leading_mc_prefix(localize_mc_terms(raw_str))
        clean = _COLLAPSE_WS_RE.sub(" ", _scrub_patterns(clean)).strip(" ；;。！!")
        if not clean:
            continue
        had_mc_prefix = bool(_ANY_MC_PREFIX_RE.search(raw_str))
        promo = _extract_stage_promotion_phrase(clean)
        if promo and had_mc_prefix:
            clean = promo
        elif had_mc_prefix and _ANY_MC_PREFIX_RE.search(clean):
            clean = _COLLAPSE_WS_RE.sub(" ", _NESTED_MC_RE.sub("", clean)).strip(" ；;。！!")
        if clean and clean not in out:
            out.append(clean)
    return out


def _extract_rare_label(text: str) -> str:
    loc = _COUNT_SUFFIX_RE.sub(
        "", strip_leading_mc_prefix(localize_mc_terms(str(text or "").strip()))
    ).strip(" ！!。.")
    if _extract_stage_promotion_phrase(loc) and not any(
        k in loc for k in ("矿", "残骸", "黑曜石", "刷怪笼", "框架", "发现", "挖矿")
    ):
        return ""
    for kw in _RARE_HIGHLIGHT_KEYWORDS:
        if kw in loc:
            return kw
    if loc.startswith("发现"):
        rest = loc[2:].lstrip("了：: ").strip("！!。.")
        if rest.startswith("稀有方块"):
            rest = rest[4:].lstrip("：: ").strip() or "稀有方块"
        if rest and rest not in _BASIC_DISCOVERY_EXCLUSIONS:
            return rest
    return ""


def _natural_rare_phrase(ms: str) -> str:
    cleaned = strip_leading_mc_prefix(ms).strip("！!。.")
    if cleaned.startswith("挖矿") and len(cleaned) > 2:
        return f"挖到了{cleaned[2:]}"
    if cleaned.startswith("发现了稀有方块"):
        target = cleaned[len("发现了稀有方块") :].lstrip("：: ").strip()
        return f"发现了{target}" if target else "发现了稀有方块"
    return cleaned


def _is_high_signal_daily_recap(daily: DailyRecapState) -> bool:
    """Return False when a daily recap contains only routine survival telemetry noise."""
    if _external_players(daily.players):
        return True
    peer_chats, self_monologues = _resolve_daily_chats(daily)
    if peer_chats:
        return True
    if any(_is_notable_monologue(m) for m in self_monologues):
        return True
    return any(not _is_routine_milestone(m) for m in daily.milestones)


def _format_daily_recap_topic(daily: DailyRecapState) -> str:
    """Craft a memorable, localized Chinese topic for a high-signal daily MC Self memory."""
    stage_label = _PROGRESSION_STAGE_LABELS.get(
        daily.highest_stage, daily.highest_stage or "木器开荒"
    )
    participants = _external_players(daily.players)
    peer_chats, self_monologues = _resolve_daily_chats(daily)
    loc_ms = _localized_unique_milestones(daily.milestones)
    high_ms = [m for m in loc_ms if not _is_routine_milestone(m)]

    first_dim = next((m for m in high_ms if m.startswith("首次踏入")), "")
    if first_dim:
        raw = f"MC冒险：{first_dim}"
    else:
        rare_ms = next((m for m in high_ms if bool(_extract_rare_label(m))), "")
        if rare_ms:
            rare_label = _extract_rare_label(rare_ms)
            if rare_ms.startswith("挖矿") and rare_label:
                raw = f"MC矿洞开采{rare_label}"
            elif rare_label:
                raw = f"MC探矿发现{rare_label}"
            else:
                raw = f"MC探险：{rare_ms}"
        else:
            stage_ms = ""
            for m in high_ms:
                promo = _extract_stage_promotion_phrase(m)
                if promo:
                    stage_ms = promo
                    break
                if m in _STAGE_ACTION_MILESTONES:
                    stage_ms = m
                    break
            if stage_ms:
                raw = (
                    f"MC生存{stage_ms}"
                    if stage_ms.startswith(("晋升", "解锁"))
                    else f"MC冒险：{stage_ms}"
                )
            else:
                adv_ms = next((m for m in high_ms if _is_notable_combat_milestone(m)), "")
                if adv_ms:
                    raw = f"MC冒险：{adv_ms}"
                elif participants:
                    peer_label = (
                        participants[0]
                        if len(participants) == 1
                        else f"{participants[0]}等{len(participants)}人"
                    )
                    raw = (
                        f"和{peer_label}在MC联机{high_ms[0]}"
                        if high_ms
                        else f"和{peer_label}在MC联机冒险"
                    )
                elif peer_chats:
                    raw = f"MC联机：{high_ms[0]}" if high_ms else f"MC联机冒险（{stage_label}）"
                else:
                    notable_monos = [
                        localize_mc_terms(m) for m in self_monologues if _is_notable_monologue(m)
                    ]
                    if notable_monos:
                        rare_in_mono = _extract_rare_label(notable_monos[0])
                        if rare_in_mono:
                            raw = f"MC探险发现{rare_in_mono}"
                        else:
                            short_mono = notable_monos[0][:18].rstrip("，。！？,.!?~～…")
                            raw = f"MC独行小记：{short_mono}"
                    else:
                        camp_ms = next(
                            (m for m in high_ms if any(kw in m for kw in _CAMP_KEYWORDS)),
                            "",
                        )
                        if camp_ms:
                            raw = f"MC营地整备：{camp_ms}"
                        elif high_ms:
                            raw = f"MC{stage_label}：{high_ms[0]}"
                        else:
                            raw = f"MC冒险见闻（{stage_label}）"
    return _COLLAPSE_WS_RE.sub(" ", _scrub_patterns(_clean_text(localize_mc_terms(raw)))).strip()[
        :80
    ]


def _merge_unique_bounded(
    existing: Sequence[str],
    incoming: Sequence[str],
    *,
    limit: int,
    keep_tail: bool,
) -> list[str]:
    merged: list[str] = []
    for item in (*existing, *incoming):
        clean = str(item or "").strip()
        if clean and clean not in merged:
            merged.append(clean)
    if len(merged) <= limit:
        return merged
    return merged[-limit:] if keep_tail else merged[:limit]


def _merge_daily_milestones(
    existing: Sequence[str],
    incoming: Sequence[str],
    *,
    limit: int = _MAX_DAILY_RECAP_MILESTONES,
) -> list[str]:
    """Deduplicate daily milestones, prioritizing high-signal achievements over routine alerts."""
    deduped: list[str] = []
    for item in (*existing, *incoming):
        clean = str(item or "").strip()
        if clean and clean not in deduped:
            deduped.append(clean)
    high_signal = [m for m in deduped if not _is_routine_milestone(m)]
    routine = [m for m in deduped if _is_routine_milestone(m)]
    if len(high_signal) >= limit:
        return high_signal[-limit:]
    rem = limit - len(high_signal)
    return high_signal + routine[-rem:]


def _pick_higher_stage(stage_a: str, stage_b: str) -> str:
    rank_a = _PROGRESSION_STAGE_ORDER.get(str(stage_a or "").strip(), -1)
    rank_b = _PROGRESSION_STAGE_ORDER.get(str(stage_b or "").strip(), -1)
    if rank_b > rank_a:
        return str(stage_b or "").strip()
    return str(stage_a or stage_b or "").strip()


def _merge_daily_recap_state(
    current: DailyRecapState,
    *,
    local_date: str,
    duration_minutes: int,
    stage: str,
    players: Sequence[str],
    chat_highlights: Sequence[str] = (),
    peer_chats: Sequence[str] | None = None,
    self_monologues: Sequence[str] | None = None,
    milestones: Sequence[str] = (),
    business_key: str = "",
) -> DailyRecapState:
    """Compute a new merged DailyRecapState for `local_date` without mutating `current`."""
    mins = max(1, int(duration_minutes))
    inc_peer_chats: Sequence[str] = chat_highlights if peer_chats is None else peer_chats
    inc_self_monologues: Sequence[str] = () if self_monologues is None else self_monologues
    if current.date == local_date:
        same_session = bool(business_key and current.last_business_key == business_key)
        sess_count = (
            max(1, int(current.session_count))
            if same_session
            else min(99, max(0, int(current.session_count)) + 1)
        )
        total_mins = (
            min(1440, max(mins, int(current.total_minutes)))
            if same_session
            else min(1440, max(0, int(current.total_minutes)) + mins)
        )
        cur_peer_chats, cur_self_monologues = _resolve_daily_chats(current)
        merged_peer_chats = _merge_unique_bounded(
            cur_peer_chats,
            inc_peer_chats,
            limit=_MAX_DAILY_RECAP_CHATS,
            keep_tail=True,
        )
        merged_self_monologues = _merge_unique_bounded(
            cur_self_monologues,
            inc_self_monologues,
            limit=_MAX_DAILY_RECAP_CHATS,
            keep_tail=True,
        )
        return DailyRecapState(
            date=local_date,
            session_count=sess_count,
            total_minutes=total_mins,
            highest_stage=_pick_higher_stage(current.highest_stage, stage),
            players=_merge_unique_bounded(
                current.players, players, limit=_MAX_DAILY_RECAP_PLAYERS, keep_tail=False
            ),
            chat_highlights=list(merged_peer_chats),
            peer_chats=merged_peer_chats,
            self_monologues=merged_self_monologues,
            milestones=_merge_daily_milestones(
                current.milestones, milestones, limit=_MAX_DAILY_RECAP_MILESTONES
            ),
            last_business_key=business_key or current.last_business_key,
        )
    new_peer_chats = _merge_unique_bounded(
        (), inc_peer_chats, limit=_MAX_DAILY_RECAP_CHATS, keep_tail=True
    )
    new_self_monologues = _merge_unique_bounded(
        (), inc_self_monologues, limit=_MAX_DAILY_RECAP_CHATS, keep_tail=True
    )
    return DailyRecapState(
        date=local_date,
        session_count=1,
        total_minutes=min(1440, mins),
        highest_stage=str(stage or "").strip(),
        players=_merge_unique_bounded((), players, limit=_MAX_DAILY_RECAP_PLAYERS, keep_tail=False),
        chat_highlights=list(new_peer_chats),
        peer_chats=new_peer_chats,
        self_monologues=new_self_monologues,
        milestones=_merge_daily_milestones((), milestones, limit=_MAX_DAILY_RECAP_MILESTONES),
        last_business_key=business_key,
    )


def _format_public_daily_summary(
    daily: DailyRecapState,
    *,
    multiplayer: bool | None = None,
) -> str | None:
    """Render a selective, lively, player/chat-free public summary, or None if not public-worthy.

    Physically never interpolates ``daily.players`` or external peer chat text.
    """
    loc_ms = _localized_unique_milestones(daily.milestones)
    first_dim_ms = [m for m in loc_ms if m.startswith("首次踏入")]
    rare_ms = [m for m in loc_ms if bool(_extract_rare_label(m))]
    stage_ms: list[str] = []
    for m in loc_ms:
        promo = _extract_stage_promotion_phrase(m)
        if promo:
            if promo not in stage_ms:
                stage_ms.append(promo)
        elif m in _STAGE_ACTION_MILESTONES and m not in stage_ms:
            stage_ms.append(m)
    notable_combat_ms = [m for m in loc_ms if _is_notable_combat_milestone(m)]

    raw: str | None = None
    if first_dim_ms:
        if rare_ms:
            raw = f"在 MC 冒险时{first_dim_ms[0]}，还{_natural_rare_phrase(rare_ms[0])}了，超震撼~"
        elif stage_ms:
            raw = f"在 MC 冒险时{first_dim_ms[0]}并{stage_ms[0]}啦，新世界好刺激~"
        else:
            raw = f"在 MC 冒险时{first_dim_ms[0]}啦，新世界超刺激~"
    elif rare_ms:
        rare_phrase = _natural_rare_phrase(rare_ms[0])
        if stage_ms:
            raw = f"在 MC 探险时顺利{stage_ms[0]}，还{rare_phrase}啦，收获满满超开心~"
        elif "阶梯脱困重返地表" in loc_ms:
            raw = f"在 MC 地下探险{rare_phrase}，还挖阶梯顺利重返地表啦~"
        else:
            raw = f"在 MC 探险时{rare_phrase}啦，收获满满超开心~"
    elif stage_ms:
        raw = f"在 MC 生存冒险中顺利{stage_ms[0]}啦，感觉越来越顺手咯~"
    elif notable_combat_ms:
        raw = f"在 MC 冒险时成功{notable_combat_ms[0]}啦，感觉自己变厉害了~"
    else:
        # Only allow solo self-monologue highlights when strictly solo (zero peers & peer chats).
        peer_chats, self_monologues = _resolve_daily_chats(daily)
        is_solo = (
            multiplayer is not True and not _external_players(daily.players) and not peer_chats
        )
        if is_solo:
            for mono in self_monologues:
                if not _is_notable_monologue(mono):
                    continue
                mono_clean = strip_leading_mc_prefix(
                    _COLLAPSE_WS_RE.sub(
                        " ", _scrub_patterns(_clean_text(localize_mc_terms(mono)))
                    ).strip()
                )
                if not mono_clean:
                    continue
                rare_in_mono = _extract_rare_label(mono_clean)
                if rare_in_mono:
                    raw = f"在 MC 独自探险时发现了{rare_in_mono}，收获满满超开心~"
                    break
                if _PUBLIC_UNSAFE_RE.search(mono_clean):
                    continue
                trimmed = mono_clean[:72].rstrip("，。！？,.!?~～…")
                if trimmed:
                    raw = f"在 MC 独自探险时忍不住感叹：{trimmed}~"
                    break

    if not raw:
        return None
    cleaned = _COLLAPSE_WS_RE.sub(" ", _scrub_patterns(_clean_text(localize_mc_terms(raw)))).strip()
    if not cleaned or _PUBLIC_UNSAFE_RE.search(cleaned):
        return None
    if len(cleaned) > 180:
        cleaned = cleaned[:179].rstrip() + "…"
    return cleaned


def _format_daily_recap_summary(daily: DailyRecapState) -> str:
    """Render a bounded, localized first-person daily MC Self memory (<= 360 chars)."""
    stage_label = _PROGRESSION_STAGE_LABELS.get(
        daily.highest_stage, daily.highest_stage or "木器开荒"
    )
    sess_cnt = max(1, int(daily.session_count))
    total_mins = max(1, int(daily.total_minutes))
    dur_part = f"{sess_cnt}次共{total_mins}分钟" if sess_cnt > 1 else f"{total_mins}分钟"
    participants = _external_players(daily.players)
    peer_chats, self_monologues = _resolve_daily_chats(daily)
    loc_peer_chats = [localize_mc_terms(c) for c in peer_chats]
    loc_monos = [localize_mc_terms(m) for m in self_monologues if _is_notable_monologue(m)]
    loc_ms = _localized_unique_milestones(daily.milestones)
    high_ms = [m for m in loc_ms if not _is_routine_milestone(m)]
    display_ms = high_ms or ([] if (participants or loc_peer_chats or loc_monos) else loc_ms)

    def _render(
        players: Sequence[str],
        chats: Sequence[str],
        monos: Sequence[str],
        milestones: Sequence[str],
    ) -> str:
        if players:
            lead = f"{daily.date} 我在 MC 和{'、'.join(players)}联机玩了{dur_part}（{stage_label}）"
        elif chats:
            lead = f"{daily.date} 我在 MC 联机玩了{dur_part}（{stage_label}）"
        else:
            lead = f"{daily.date} 我在 MC 独自玩了{dur_part}（{stage_label}）"
        body_parts: list[str] = []
        if milestones:
            body_parts.append(f"经历了{'、'.join(milestones)}")
        if chats:
            body_parts.append(f"一起聊到了「{' / '.join(chats)}」")
        if monos:
            body_parts.append(f"中途忍不住念叨「{' / '.join(monos)}」")
        raw = f"{lead}，{'；'.join(body_parts)}。" if body_parts else f"{lead}。"
        return _COLLAPSE_WS_RE.sub(
            " ", _scrub_patterns(_clean_text(localize_mc_terms(raw)))
        ).strip()

    text = _render(participants, loc_peer_chats, loc_monos, display_ms)
    if len(text) > 360:
        text = _render(participants[:4], loc_peer_chats[-3:], loc_monos[-2:], display_ms[:6])
    if len(text) > 360:
        text = _render(participants[:3], loc_peer_chats[-2:], loc_monos[-1:], display_ms[:4])
    if len(text) > 360:
        text = text[:359].rstrip() + "…"
    return text


class _PlayBrainRecapMixin:
    """Mixin managing session recap buffers, say/spotted deduplication, and recap emission."""

    def note_session_connected(self, now: float | None = None) -> None:
        """Record active Minecraft session start timestamp (virtual + wall clock) if unset."""
        if self._session_started_at is None:
            self._session_started_at = self._now() if now is None else float(now)
            if now is not None and math.isfinite(float(now)) and float(now) >= 1_000_000_000:
                self._recap.session_started_wall_ts = float(now)
            else:
                wall_clk = float(self.plugin.clock())
                self._recap.session_started_wall_ts = (
                    wall_clk if math.isfinite(wall_clk) and wall_clk >= 0 else time.time()
                )
            self._first_cruise_pending = True
        self._session_recap_flushed = False

    def _runtime_bot_username(self) -> str:
        """Return the actual logged-in bot username if exposed on the plugin snapshot."""
        snap = getattr(self.plugin, "snapshot", None)
        for attr in ("bot_username", "username"):
            raw = getattr(snap, attr, None)
            if isinstance(raw, str) and raw.strip():
                clean = _clean_text(raw)
                if clean:
                    return clean
        return ""

    def note_players(self, players: Sequence[str]) -> None:
        """Record sanitized, deduplicated player names seen during this session."""
        if not players:
            return
        bot_username = self._runtime_bot_username()
        for raw in players:
            if len(self._session_players) >= 8:
                break
            raw_clean = _clean_text(str(raw or ""))
            if not raw_clean:
                continue
            scrubbed = _scrub_patterns(raw_clean)
            if _PLAYER_NAME_RE.fullmatch(scrubbed):
                clean = scrubbed
            else:
                clean = _sanitize_text(scrubbed, max_tokens=8)[:16].strip()
            if not clean:
                continue
            if bot_username and clean == bot_username:
                continue
            if clean not in self._session_players:
                self._session_players.append(clean)

    def _append_chat_highlight(self, entry: str) -> None:
        clean = _clean_chat_entry(entry)
        if not clean:
            return
        self._session_chat_highlights.append(clean)
        if len(self._session_chat_highlights) > 8:
            self._session_chat_highlights = self._session_chat_highlights[-8:]

    def _append_peer_chat(self, entry: str) -> None:
        clean = _clean_chat_entry(entry)
        if not clean:
            return
        self._recap.session_peer_chats.append(clean)
        if len(self._recap.session_peer_chats) > 8:
            self._recap.session_peer_chats = self._recap.session_peer_chats[-8:]
        self._append_chat_highlight(clean)

    def _append_self_monologue(self, text: str) -> None:
        clean = _clean_chat_entry(text)
        if not clean:
            return
        self._recap.session_self_monologues.append(clean)
        if len(self._recap.session_self_monologues) > 8:
            self._recap.session_self_monologues = self._recap.session_self_monologues[-8:]
        self._append_chat_highlight(f"我:{clean}")

    def _append_milestone(self, text: str) -> None:
        clean = _COLLAPSE_WS_RE.sub(" ", _scrub_patterns(_clean_text(str(text or "")))).strip()[:40]
        if not clean:
            return
        if clean in self._session_milestones:
            return
        self._session_milestones.append(clean)
        if len(self._session_milestones) > 8:
            self._session_milestones = self._session_milestones[-8:]

    @staticmethod
    def _format_completed_action_milestone(
        action: str,
        outcome_note: str = "",
        last_res: dict[str, Any] | None = None,
    ) -> str:
        """Format a concise, public-safe Chinese milestone for a meaningful completed MC goal."""
        act = str(action or "").strip().lower()
        if not act or act in _ROUTINE_RECAP_ACTIONS:
            return ""
        res = last_res if isinstance(last_res, dict) else {}
        note = str(outcome_note or "").strip()
        if act == "acquire":
            if res.get("already_owned") is True or ":already_owned" in note:
                return ""
            raw_item = normalize_item_alias(str(res.get("item_name") or ""))
            if not raw_item and note.startswith("acquired:"):
                raw_item = normalize_item_alias(
                    note.split(":", 1)[1].split("x", 1)[0].split("(")[0]
                )
            return f"获取{localize_mc_terms(raw_item)}"[:28] if raw_item else "筹料合成"
        if act == "craft":
            raw_item = normalize_item_alias(str(res.get("item_name") or ""))
            if not raw_item and note.startswith("crafted:"):
                raw_item = normalize_item_alias(note.split(":", 1)[1].split("x", 1)[0])
            return f"合成{localize_mc_terms(raw_item)}"[:28] if raw_item else "合成物品"
        if act == "smelt":
            if res.get("mode") == "status" or note.startswith("smelt:status"):
                return ""
            raw_out = normalize_item_alias(
                str(res.get("output_item") or res.get("item_name") or "")
            )
            if not raw_out and note.startswith("smelted:"):
                raw_out = normalize_item_alias(note.split(":", 1)[1].split("x", 1)[0].split("(")[0])
            return f"熔炼{localize_mc_terms(raw_out)}"[:28] if raw_out else "熔炼物资"
        if act == "mine":
            if res.get("reached_surface") is True or note.startswith("mine:ascend_surface"):
                return "阶梯脱困重返地表"
            if str(res.get("direction") or "").strip().lower() == "up" or note.startswith(
                "mine:staircase_up"
            ):
                return "向上掘进阶梯"
            raw_blk = normalize_item_alias(str(res.get("block") or ""))
            if not raw_blk and note.startswith("mine:"):
                raw_blk = normalize_item_alias(note.split(":", 1)[1].split("x", 1)[0].split("(")[0])
            return f"挖矿{localize_mc_terms(raw_blk)}"[:28] if raw_blk else "下矿挖掘"
        if act == "gather":
            raw_blk = normalize_item_alias(str(res.get("block") or ""))
            if not raw_blk and note.startswith("gather:"):
                raw_blk = normalize_item_alias(note.split(":", 1)[1].split("x", 1)[0].split("(")[0])
            return f"采集{localize_mc_terms(raw_blk)}"[:28] if raw_blk else "采集资源"
        if act == "hunt":
            raw_mob = normalize_item_alias(str(res.get("target_mob") or ""))
            if not raw_mob and note.startswith("hunted:"):
                raw_mob = normalize_item_alias(note.split(":", 1)[1].split("x", 1)[0])
            return f"狩猎{localize_mc_terms(raw_mob)}"[:28] if raw_mob else "野外狩猎"
        if act == "attack":
            raw_mob = normalize_item_alias(str(res.get("target_mob") or ""))
            if not raw_mob and note.startswith("attacked:"):
                raw_mob = normalize_item_alias(note.split(":", 1)[1].split("x", 1)[0])
            return f"击败{localize_mc_terms(raw_mob)}"[:28] if raw_mob else "迎战敌怪"
        if act == "farm":
            return "耕作农田"
        if act == "interact":
            mode = str(res.get("mode") or "").strip().lower()
            if not mode and note.startswith("interact:"):
                parts = note.split(":")
                if len(parts) >= 2:
                    mode = parts[1].strip().lower()
            return _INTERACT_MILESTONE_LABELS.get(mode, "世界交互")
        if act == "chest":
            if res.get("mode") == "inspect" or note.startswith("chest:empty"):
                return ""
            return "整理营地箱子"
        if act == "shelter":
            return "离开掩体" if note == "shelter:exited" else "搭建避险掩体"
        if act == "give":
            return "分享物资"
        if act == "guard":
            return "护卫同行"
        if act == "follow":
            return "结伴同行"
        if act == "explore":
            return "外出探索"
        if act == "goto":
            return "长途赶路"
        return f"完成{act}"[:28]

    def record_direct_chat(self, text: str) -> None:
        """Record an outbound direct MC chat line into session recap highlights."""
        if not (self.plugin.snapshot.connected or self._session_started_at is not None):
            return
        clean = clean_mc_chat_highlight(text, max_tokens=40)
        if not clean:
            return
        self._record_outbound_say(clean, self._now())
        self._append_self_monologue(clean[:44])

    def _is_player_spotted_suppressed(self, player: str, now: float) -> bool:
        key = str(player or "").strip().lower()
        if not key:
            return False
        last_spotted = self._player_spotted_at.get(key)
        if (
            last_spotted is not None
            and (now - last_spotted) < self.config.player_spotted_dedupe_seconds
        ):
            return True
        last_chat = self._player_last_chat_at.get(key)
        if (
            last_chat is not None
            and (now - last_chat) < self.config.player_recent_chat_suppress_seconds
        ):
            return True
        return False

    def _note_player_spotted(self, player: str, now: float) -> None:
        key = str(player or "").strip().lower()
        if not key:
            return
        self._player_spotted_at[key] = now
        if len(self._player_spotted_at) > 32:
            oldest = min(self._player_spotted_at, key=self._player_spotted_at.__getitem__)
            self._player_spotted_at.pop(oldest, None)

    def _note_player_chat(self, player: str, now: float) -> None:
        key = str(player or "").strip().lower()
        if not key:
            return
        self._player_last_chat_at[key] = now
        if len(self._player_last_chat_at) > 32:
            oldest = min(self._player_last_chat_at, key=self._player_last_chat_at.__getitem__)
            self._player_last_chat_at.pop(oldest, None)

    def _prune_recent_says(self, now: float) -> None:
        window = max(0.0, float(self.config.duplicate_say_window_seconds))
        cutoff = now - window
        while self._recent_says and self._recent_says[0][0] < cutoff:
            self._recent_says.popleft()

    def _is_duplicate_recent_say(self, candidate: str, now: float) -> bool:
        if not candidate:
            return False
        self._prune_recent_says(now)
        return any(_is_near_duplicate_say(candidate, prev) for _, prev in self._recent_says)

    def _record_outbound_say(self, text: str, now: float) -> None:
        if not text:
            return
        self._prune_recent_says(now)
        self._recent_says.append((now, text))

    def _record_turn_recap(
        self,
        *,
        chat_batch: list[tuple[str, str]] | None = None,
        event_batch: list[dict[str, Any]] | None = None,
        clean_say: str = "",
        action: str = "",
        action_ok: bool = False,
        outcome_note: str = "",
        last_res: dict[str, Any] | None = None,
    ) -> None:
        say_safe = clean_mc_chat_highlight(clean_say, max_tokens=40) if clean_say else ""
        chats = list(chat_batch or ())
        if chats:
            self.note_players([player for player, _ in chats])
            cleaned_chats: list[tuple[str, str]] = []
            for player, msg in chats:
                speaker = _scrub_patterns(_clean_text(player))[:16].strip() or "玩家"
                msg_clean = _scrub_patterns(_clean_text(msg))
                if msg_clean:
                    cleaned_chats.append((speaker, msg_clean))
            last_idx = len(cleaned_chats) - 1
            for idx, (speaker, msg_clean) in enumerate(cleaned_chats):
                if idx == last_idx and say_safe:
                    self._append_peer_chat(f"{speaker}:{msg_clean[:34]}->{say_safe[:40]}")
                else:
                    self._append_peer_chat(f"{speaker}:{msg_clean[:40]}")
        elif say_safe:
            self._append_self_monologue(say_safe[:44])

        if action_ok and action:
            goal_note = self._format_completed_action_milestone(action, outcome_note, last_res)
            if goal_note:
                self._append_milestone(goal_note)

        for ev in event_batch or ():
            etype = str(ev.get("event_type") or "")
            if etype == "mc_rare_find":
                block = _scrub_patterns(_clean_text(str(ev.get("block") or "")))[:32]
                block_label = localize_mc_terms(block)
                note = f"发现{block_label}" if block_label else "发现稀有方块"
            elif etype == "mc_death":
                note = "意外阵亡"
            elif etype == "mc_health_alert":
                note = "血量告急"
            elif etype == "mc_low_food":
                raw_ev_food = ev.get("food")
                if raw_ev_food is None:
                    raw_ev_food = getattr(self.plugin.snapshot, "food", None)
                if (
                    isinstance(raw_ev_food, (int, float))
                    and not isinstance(raw_ev_food, bool)
                    and float(raw_ev_food) >= 16.0
                ):
                    note = ""
                else:
                    note = "食物告急"
            elif etype == "mc_creeper_alert":
                note = "遇到苦力怕预警"
            elif etype == "mc_combat_retreat":
                note = "残血后撤回血"
            else:
                note = ""
            if note:
                self._append_milestone(note)

    def _build_session_recap_with_daily(
        self, *, now: float | None = None, reason: str = "disconnect"
    ) -> tuple[dict[str, Any], DailyRecapState] | None:
        """Build per-session recap + daily-rolled-up chronicle state without mutating buffers."""
        if self._session_recap_flushed:
            return None
        now_ts = self._now() if now is None else float(now)
        started_at = now_ts if self._session_started_at is None else float(self._session_started_at)
        elapsed = max(0.0, now_ts - started_at)
        if (
            not self._session_chat_highlights
            and not self._recap.session_peer_chats
            and not self._recap.session_self_monologues
            and not self._session_milestones
            and (not self._session_players or elapsed < 60.0)
        ):
            return None

        mins = max(1, round(elapsed / 60.0))
        stage = self.current_progression_stage(self.plugin.snapshot)
        stage_label = _PROGRESSION_STAGE_LABELS.get(stage, stage)

        bot_username = self._runtime_bot_username()
        session_players = _external_players(self._session_players, bot_username=bot_username)
        session_milestones = _localized_unique_milestones(self._session_milestones)
        session_peer_chats = list(self._recap.session_peer_chats)
        session_self_monologues = list(self._recap.session_self_monologues)
        if not session_peer_chats and not session_self_monologues and self._session_chat_highlights:
            session_peer_chats = [
                c for c in (_clean_chat_entry(x) for x in self._session_chat_highlights) if c
            ]
        session_chats = [localize_mc_terms(c) for c in self._session_chat_highlights]
        if not session_chats and (session_peer_chats or session_self_monologues):
            session_chats = [
                localize_mc_terms(c)
                for c in (
                    *session_peer_chats,
                    *(f"我:{m}" for m in session_self_monologues),
                )
            ]

        def _format_summary(players: Sequence[str], chats: Sequence[str]) -> str:
            if players:
                header = f"MC游玩小记（{mins}分钟，{stage_label}，同服: {'、'.join(players)}）"
            else:
                header = f"MC游玩小记（{mins}分钟，{stage_label}）"
            body_parts: list[str] = []
            if chats:
                body_parts.append(f"聊了「{' / '.join(chats)}」")
            if session_milestones:
                body_parts.append(f"见闻: {'、'.join(session_milestones)}")
            raw = f"{header}：{'；'.join(body_parts)}" if body_parts else header
            cleaned = _COLLAPSE_WS_RE.sub(
                " ", _scrub_patterns(_clean_text(localize_mc_terms(raw)))
            ).strip()
            return cleaned

        summary = _format_summary(session_players, session_chats)
        if len(summary) > 240:
            summary = _format_summary(session_players[:4], session_chats[-4:])
        if len(summary) > 240:
            summary = summary[:239].rstrip() + "…"

        # Public-safe Chinese patrol_summary for local progression brief (never includes chat text).
        patrol_header = (
            f"MC联机游玩{mins}分钟（{stage_label}）"
            if session_players
            else f"MC独自游玩{mins}分钟（{stage_label}）"
        )
        raw_patrol = (
            f"{patrol_header}：{'、'.join(session_milestones[:5])}"
            if session_milestones
            else patrol_header
        )
        patrol_summary = _COLLAPSE_WS_RE.sub(" ", _scrub_patterns(_clean_text(raw_patrol))).strip()
        if len(patrol_summary) > 120:
            patrol_summary = patrol_summary[:119].rstrip() + "…"

        clock_ts = float(self.plugin.clock())
        valid_clock_ts = clock_ts if math.isfinite(clock_ts) and clock_ts >= 0 else time.time()
        wall_ts = self._recap.session_started_wall_ts
        if started_at >= 1_000_000_000:
            started_wall = started_at
        elif (
            wall_ts is not None
            and isinstance(wall_ts, (int, float))
            and math.isfinite(float(wall_ts))
            and float(wall_ts) >= 0
        ):
            started_wall = float(wall_ts)
        else:
            started_wall = max(0.0, valid_clock_ts - elapsed)
        date_ts = started_wall if started_wall >= 1_000_000_000 else valid_clock_ts
        local_date = datetime.fromtimestamp(date_ts, tz=_SHANGHAI_TZ).strftime("%Y-%m-%d")
        started_int = int(started_wall)
        business_key = f"mc-recap:{started_int}"

        daily_state = _merge_daily_recap_state(
            self._progression.daily_recap,
            local_date=local_date,
            duration_minutes=mins,
            stage=stage,
            players=session_players,
            peer_chats=session_peer_chats,
            self_monologues=session_self_monologues,
            milestones=session_milestones,
            business_key=business_key,
        )
        if bot_username:
            daily_state.players = _external_players(daily_state.players, bot_username=bot_username)
        is_high_signal = _is_high_signal_daily_recap(daily_state)
        participants = _external_players(daily_state.players, bot_username=bot_username)
        raw_peer_chats, _self_monologues = _resolve_daily_chats(daily_state)
        peer_chat_highlights = [localize_mc_terms(c) for c in raw_peer_chats]
        if is_high_signal:
            topic: str | None = _format_daily_recap_topic(daily_state)
            chronicle_dedupe_key: str | None = f"mc-recap:{local_date}"
            chronicle_text: str | None = _format_daily_recap_summary(daily_state)
            public_summary = _format_public_daily_summary(
                daily_state, multiplayer=bool(participants or peer_chat_highlights)
            )
            tags = list(dict.fromkeys(t for t in ("minecraft", "MC游玩", *participants[:2]) if t))
        else:
            topic = None
            chronicle_dedupe_key = None
            chronicle_text = None
            public_summary = None
            tags = ["minecraft", "MC游玩"]
        clean_reason = _sanitize_text(reason, max_tokens=16)[:32] or "disconnect"
        payload: dict[str, Any] = {
            "duration_minutes": mins,
            "progression_stage": stage,
            "stage_label": stage_label,
            "players": list(session_players),
            "chat_count": len(self._session_chat_highlights)
            or (len(session_peer_chats) + len(session_self_monologues)),
            "milestone_count": len(session_milestones),
            "milestones": list(session_milestones),
            "reason": clean_reason,
            "summary": summary,
            "recap_date": local_date,
            "daily_session_count": daily_state.session_count,
            "daily_total_minutes": daily_state.total_minutes,
        }
        if public_summary:
            payload["patrol_summary"] = public_summary
        recap = {
            "summary": summary,
            "patrol_summary": public_summary or patrol_summary,
            "public_summary": public_summary,
            "owner_recap": is_high_signal,
            "high_signal": is_high_signal,
            "participants": participants if is_high_signal else [],
            "chat_highlights": peer_chat_highlights if is_high_signal else [],
            "self_category": "experience",
            "business_key": business_key,
            "topic": topic,
            "chronicle_text": chronicle_text,
            "chronicle_dedupe_key": chronicle_dedupe_key,
            "tags": tags,
            "payload": payload,
        }
        return recap, daily_state

    def build_session_recap(
        self, *, now: float | None = None, reason: str = "disconnect"
    ) -> dict[str, Any] | None:
        """Build a bounded, sanitized MC session recap payload or return None if trivial."""
        built = self._build_session_recap_with_daily(now=now, reason=reason)
        return None if built is None else built[0]

    def prepare_session_recap(self, *, reason: str = "disconnect") -> dict[str, Any] | None:
        """Build recap, commit daily rollup & progression brief, and clear session buffers."""
        built = self._build_session_recap_with_daily(reason=reason)
        self._session_recap_flushed = True
        self._session_started_at = None
        self._recap.session_started_wall_ts = None
        self._session_players.clear()
        self._session_chat_highlights.clear()
        self._recap.session_peer_chats.clear()
        self._recap.session_self_monologues.clear()
        self._session_milestones.clear()
        self._recap.session_stage = ""
        if built is None:
            return None
        recap, daily_state = built
        if not self._progression.daily_recap.date or (
            daily_state.date >= self._progression.daily_recap.date
        ):
            self._progression.daily_recap = daily_state
        self._progression.last_session_summary = recap["patrol_summary"]
        self._progression.last_session_at = round(float(self.plugin.clock()), 1)
        recap_stage = str(recap["payload"].get("progression_stage") or "")
        if recap_stage in _PROGRESSION_STAGE_ORDER:
            self._progression.progression_stage = recap_stage
        self._schedule_progression_save()
        return recap

    async def emit_prepared_session_recap(
        self, recap: dict[str, Any] | None, *, reason: str = "disconnect"
    ) -> bool:
        """Emit a previously prepared session recap world event."""
        if recap is None or not self.plugin.client.connected:
            return False
        owner_recap = bool(recap.get("owner_recap", True))
        try:
            if not owner_recap:
                await self.plugin._emit_world_event_safe(
                    "mc_session_recap",
                    recap["payload"],
                    importance="normal",
                    business_key=recap["business_key"],
                    summary=recap["summary"],
                    owner_recap=False,
                )
                return True
            await self.plugin._emit_world_event_safe(
                "mc_session_recap",
                recap["payload"],
                importance="normal",
                business_key=recap["business_key"],
                summary=recap["summary"],
                owner_recap=True,
                chronicle_topic=recap["topic"],
                chronicle_text=recap.get("chronicle_text"),
                chronicle_dedupe_key=recap.get("chronicle_dedupe_key"),
                chronicle_tags=recap["tags"],
                participants=recap.get("participants"),
                chat_highlights=recap.get("chat_highlights"),
                public_summary=recap.get("public_summary"),
                self_category=recap.get("self_category") or "experience",
            )
            return True
        except Exception as exc:
            log.warning("event=mc_session_recap_emit_failed reason=%s err=%s", reason, exc)
            return False

    async def flush_session_recap(self, *, reason: str = "disconnect") -> bool:
        """Emit session recap world event once and clear session recap buffers."""
        recap = self.prepare_session_recap(reason=reason)
        return await self.emit_prepared_session_recap(recap, reason=reason)


__all__ = [
    "_INTERACT_MILESTONE_LABELS",
    "_SHANGHAI_TZ",
    "_PlayBrainRecapMixin",
    "_external_players",
    "_extract_stage_promotion_phrase",
    "_format_daily_recap_summary",
    "_format_daily_recap_topic",
    "_format_public_daily_summary",
    "_is_high_signal_daily_recap",
    "_is_notable_combat_milestone",
    "_merge_daily_milestones",
    "_merge_daily_recap_state",
    "_resolve_daily_chats",
    "_split_chat_highlights",
]
