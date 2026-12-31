"""Shared Minecraft constants, sanitizers, artifact scrubbers, and Pydantic models.

Single source of truth imported by:
- built-in ``hakimi.modules.platforms.minecraft`` (``minecraft_slot``, ``mc_node``)
- standalone ``plugins/minecraft`` remote plugin container (``plugin_main``, ``play_brain*``)

Must remain free of any ``hakimi.*`` imports (stdlib + ``pydantic`` only) so it
works cleanly inside the minimal ``plugins/Dockerfile`` image.
"""

from __future__ import annotations

import hashlib
import html
import json
import math
import re
import time
import unicodedata
from collections.abc import Callable
from datetime import datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

TextSanitizer = Callable[[str, int], str]

# ---------------------------------------------------------------------------
# Text sanitization primitives (stdlib-only)
# ---------------------------------------------------------------------------

_AUTH_HEADER_RE = re.compile(r"(?i)\bauthorization\b\s*[:=]\s*Bearer\s+[A-Za-z0-9._~+/=-]{4,}")
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{4,}")
_SK_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{6,}")
_AIZA_RE = re.compile(r"\bAIza[0-9A-Za-z_-]{8,}")
_CREDENTIAL_KEY_RE = re.compile(
    r"(?i)(?:[\"']?)"
    r"(?:api[_-]?key|apikey|password|passwd|pwd|secret|token|"
    r"sessdata|bili_jct|buvid3|buvid4|access[_-]?token|refresh[_-]?token|authorization)"
    r"(?:[\"']?)\s*[:=]\s*(?:[\"']?)[^\s,;}\"'\]]+(?:[\"']?)"
)
_ROLE_RE = re.compile(r"\[role=", re.IGNORECASE)
_CQ_RE = re.compile(r"\[cq:", re.IGNORECASE)
_AT_BROADCAST_RE = re.compile(r"@(everyone|all|全体成员)", re.IGNORECASE)
_COLLAPSE_WS_RE = re.compile(r"[\r\n\t ]+")


def strip_control_chars(text: str, *, form: Literal["NFC", "NFKC"] = "NFKC") -> str:
    """Normalize unicode and strip control characters except newline/tab."""
    return "".join(
        c
        for c in unicodedata.normalize(form, text)
        if c in "\n\t" or not unicodedata.category(c).startswith("C")
    ).strip()


def _unescape_html_bounded(text: str, *, max_rounds: int = 10) -> str:
    """Decode repeated HTML entities in bounded passes so sanitization stays idempotent."""
    cur = text
    for _ in range(max_rounds):
        if "&" not in cur:
            break
        nxt = html.unescape(cur)
        if nxt == cur:
            break
        cur = nxt
    return cur


def clean_mc_text(text: str) -> str:
    """Normalize NFKC text, decode bounded HTML entities, and strip unsafe control characters."""
    cleaned = strip_control_chars(str(text or ""), form="NFKC")
    if "&" in cleaned:
        cleaned = strip_control_chars(_unescape_html_bounded(cleaned), form="NFKC")
    return cleaned


_LEADING_MC_PREFIX_RE = re.compile(
    r"^\s*在\s*(?:minecraft|我的世界|mc)(?:\s*(?:世界|服务器)?\s*(?:里|中|的))?\s*[，,：:]?\s*",
    re.IGNORECASE,
)


def strip_leading_mc_prefix(text: str) -> str:
    """Strip redundant leading '在Minecraft' / '在 MC' prefixes to prevent nested phrasing."""
    cur = strip_control_chars(str(text or ""), form="NFC")
    if "&" in cur:
        cur = strip_control_chars(_unescape_html_bounded(cur), form="NFC")
    while cur:
        nxt = _LEADING_MC_PREFIX_RE.sub("", cur, count=1).strip()
        if nxt == cur:
            break
        cur = nxt
    return cur


def estimate_tokens(text: str) -> int:
    """Estimate compact token count matching kernel sensor budgeting."""
    wide = sum(ord(c) > 127 for c in text)
    ascii_text = "".join(c if ord(c) < 128 else " " for c in text)
    return math.ceil(wide * 0.68) + sum(
        max(1, math.ceil(len(t) / 4)) for t in re.findall(r"\w+|[^\w\s]", ascii_text)
    )


def truncate_tokens(text: str, limit: int) -> str:
    """Truncate text to fit within ``limit`` estimated tokens."""
    if estimate_tokens(text) <= limit:
        return text
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if estimate_tokens(text[:mid] + "…[节选]") <= limit:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo] + "…[节选]"


def scrub_mc_patterns(text: str) -> str:
    """Scrub credential patterns, fake role tags, CQ codes, and broadcast mentions."""
    cleaned = _AUTH_HEADER_RE.sub("[REDACTED]", text)
    cleaned = _BEARER_RE.sub("[REDACTED]", cleaned)
    cleaned = _SK_RE.sub("[REDACTED]", cleaned)
    cleaned = _AIZA_RE.sub("[REDACTED]", cleaned)
    cleaned = _CREDENTIAL_KEY_RE.sub("[REDACTED]", cleaned)
    cleaned = _ROLE_RE.sub("[untrusted_role=", cleaned)
    cleaned = _CQ_RE.sub("［CQ:", cleaned)
    cleaned = _AT_BROADCAST_RE.sub(r"＠\1", cleaned)
    return cleaned


def clean_mc_chat_highlight(text: Any, *, max_tokens: int = 40) -> str:
    """Clean MC chat highlight text for human-readable Self memories (unescaped & scrubbed)."""
    if max_tokens <= 0:
        return ""
    cleaned = clean_mc_text(str(text or ""))
    if not cleaned:
        return ""
    cleaned = scrub_mc_patterns(cleaned)
    cleaned = _COLLAPSE_WS_RE.sub(" ", cleaned).strip()
    return truncate_tokens(cleaned, max_tokens)


def sanitize_mc_text(text: Any, *, max_tokens: int = 90) -> str:
    """Sanitize untrusted Minecraft sensor/sign/chat text without kernel dependencies."""
    if max_tokens <= 0:
        return ""
    cleaned = clean_mc_text(str(text or ""))
    if not cleaned:
        return ""
    cleaned = scrub_mc_patterns(cleaned)
    cleaned = html.escape(cleaned, quote=False)
    cleaned = _COLLAPSE_WS_RE.sub(" ", cleaned).strip()
    return truncate_tokens(cleaned, max_tokens)


def _apply_text_sanitizer(
    text: Any,
    max_tokens: int,
    text_sanitizer: TextSanitizer | None = None,
) -> str:
    raw = str(text or "")
    if text_sanitizer is not None:
        return text_sanitizer(raw, max_tokens)
    return sanitize_mc_text(raw, max_tokens=max_tokens)


# ---------------------------------------------------------------------------
# Canonical constants, regexes, mode enums & verb classifications
# ---------------------------------------------------------------------------

_MC_EXPLICIT_RE = re.compile(
    r"我的世界|minecraft|\bmc\b|红石|刷铁机|苦力怕|末影龙|末地城|末地传送门|下界要塞",
    re.I,
)
_MC_NON_MC_GAME_RE = re.compile(
    r"明日方舟|终末地|原神|崩坏|星穹铁道|绝区零|鸣潮|英雄联盟|王者荣耀",
    re.I,
)
MC_THEME_RE = re.compile(
    r"我的世界|minecraft|\bmc\b|红石|生电|建筑教程|生存建筑|刷铁机|"
    r"下界(?:传送门|要塞|堡垒|合金|生存|建筑|探险|猪灵|烈焰人|岩|砖|之星)|"
    r"(?<!终)末地|苦力怕",
    re.I,
)


_MC_NON_BUILD_CONTENT_RE = re.compile(
    r"速通|speedrun|周榜|排行榜|榜单|测评|评测|benchmark|跑分|挑战赛|整活|沙雕|"
    r"资讯|新闻|更新日志|快照|版本前瞻|\bbug\b|特性展示|\bpvp\b|起床战争|空岛战争|躲猫猫|"
    r"大逃杀|联机坑队友|模组介绍|mod(?:推荐|评测|盘点)|光影对比|直播回放|切片|"
    r"gpt[-\s]?\d|claude|gemini|deepseek|大模型|ai(?:挑战|玩|打)",
    re.I,
)
_MC_BUILD_INTENT_RE = re.compile(
    r"建筑|盖房|建房|建家|造房|小屋|木屋|别墅|城堡|基地|庄园|村庄|小镇|农场|牧场|仓库|"
    r"储物|灯塔|风车|桥梁|塔楼|神殿|港口|花园|庇护所|营地|红石|刷铁机|刷怪塔|生电|自动机|"
    r"分类机|熔炉组|机器教程|装饰|内饰|造景|地形改造|像素画|雕像|还原|搭建|蓝图|建筑教程|"
    r"生存建筑|传送门(?:建筑|装饰|设计)",
    re.I,
)


def is_mc_theme_text(text: str) -> bool:
    """Return True when video title/summary genuinely refers to Minecraft themes."""
    if not text:
        return False
    if _MC_EXPLICIT_RE.search(text):
        return True
    if _MC_NON_MC_GAME_RE.search(text):
        return False
    return bool(MC_THEME_RE.search(text))


def is_mc_build_inspiration_text(text: str) -> bool:
    """Return True only for Minecraft building, base, farm, or redstone contraption videos."""
    if not text or not is_mc_theme_text(text):
        return False
    if _MC_NON_BUILD_CONTENT_RE.search(text):
        return False
    return bool(_MC_BUILD_INTENT_RE.search(text))


PLAYER_ID_RE = re.compile(r"^[A-Za-z0-9_]{1,16}\Z")
ITEM_ID_RE = re.compile(r"^[a-z0-9_]{1,48}\Z")
ITEM_NAME_RE = ITEM_ID_RE
INVENTORY_ENTRY_RE = re.compile(r"^[a-z0-9_]{1,48}:[1-9][0-9]{0,4}\Z")
BLOCK_TYPE_RE = re.compile(r"^[a-z0-9_:]*\Z")

ITEM_ID_ALIASES: dict[str, str] = {"eye_of_ender": "ender_eye"}

EQUIPMENT_SLOTS: tuple[str, ...] = ("main_hand", "off_hand", "head", "chest", "legs", "feet")
EMPTY_EQUIPMENT: dict[str, str] = {slot: "" for slot in EQUIPMENT_SLOTS}

VALID_COMBAT_MODES: frozenset[str] = frozenset({"evade", "guard"})
VALID_REFLEX_MODES: frozenset[str] = frozenset(
    {
        "auto_eat",
        "manual_hold",
        "shield_ready",
        "shield_raised",
        "auto_torch",
        "sheltered",
        "combat_retreat",
        "evade_active",
        "hazard_fire",
        "hazard_water",
        "hazard_lava",
        "hazard_suffocation",
        "hazard_void",
        "hazard_freeze",
        "hazard_contact",
        "hazard_powder_snow",
        "hazard_cactus",
        "hazard_berry_bush",
        "unstuck_blacklist",
    }
)

CombatMode = Literal["evade", "guard"]
TimeOfDay = Literal["", "day", "sunset", "night", "sunrise"]
ImportanceLevel = Literal["low", "normal", "high"]

MineMode = Literal["vein", "staircase", "branch"]
SmeltMode = Literal["smelt", "collect", "status"]
ChestMode = Literal["deposit", "withdraw", "inspect"]
ShelterMode = Literal["auto", "enter", "exit"]
FarmMode = Literal["auto", "harvest", "plant", "till"]
InteractMode = Literal[
    "fill_water",
    "place_water",
    "pickup_water",
    "light_portal",
    "enter_portal",
    "throw_eye",
    "reclaim_bed",
    "reclaim_station",
]
DecisionMode = Literal[
    "",
    "deposit",
    "withdraw",
    "inspect",
    "auto",
    "enter",
    "exit",
    "smelt",
    "collect",
    "status",
    "vein",
    "staircase",
    "branch",
    "harvest",
    "plant",
    "till",
    "fill_water",
    "place_water",
    "pickup_water",
    "light_portal",
    "enter_portal",
    "throw_eye",
    "reclaim_bed",
    "reclaim_station",
]

MINE_MODES: frozenset[str] = frozenset({"vein", "staircase", "branch"})
SMELT_MODES: frozenset[str] = frozenset({"smelt", "collect", "status"})
CHEST_MODES: frozenset[str] = frozenset({"deposit", "withdraw", "inspect"})
SHELTER_MODES: frozenset[str] = frozenset({"auto", "enter", "exit"})
FARM_MODES: frozenset[str] = frozenset({"auto", "harvest", "plant", "till"})
INTERACT_MODES: frozenset[str] = frozenset(
    {
        "fill_water",
        "place_water",
        "pickup_water",
        "light_portal",
        "enter_portal",
        "throw_eye",
        "reclaim_bed",
        "reclaim_station",
    }
)
ALL_GOAL_MODES: frozenset[str] = (
    MINE_MODES | SMELT_MODES | CHEST_MODES | SHELTER_MODES | FARM_MODES | INTERACT_MODES
)
ALL_DECISION_MODES: tuple[str, ...] = (
    "",
    "deposit",
    "withdraw",
    "inspect",
    "auto",
    "enter",
    "exit",
    "smelt",
    "collect",
    "status",
    "vein",
    "staircase",
    "branch",
    "harvest",
    "plant",
    "till",
    "fill_water",
    "place_water",
    "pickup_water",
    "light_portal",
    "enter_portal",
    "throw_eye",
    "reclaim_bed",
    "reclaim_station",
)

MC_TACTICAL_DOWNGRADE_EVENTS: frozenset[str] = frozenset(
    {
        "mc_health_alert",
        "mc_death",
        "mc_creeper_alert",
        "mc_combat_retreat",
        "mc_low_food",
    }
)

BRIDGE_FLAG_KEYS: tuple[str, ...] = ("bridge_ready", "mc_enabled", "mc_configured", "paused")
NON_SNAPSHOT_KEYS: frozenset[str] = frozenset(
    {
        "bridge_ready",
        "mc_enabled",
        "mc_configured",
        "paused",
        "phase",
        "snapshot",
        "milestone",
        "reason",
        "accepted",
        "ok",
    }
)
SNAPSHOT_FIELD_KEYS: frozenset[str] = frozenset(
    {
        "connected",
        "dimension",
        "pos",
        "health",
        "food",
        "activity",
        "active_task",
        "nearby_entities",
        "nearby_players",
        "recent_chat_or_sign",
        "equipment",
        "inventory_summary",
        "inventory_counts",
        "pickaxe_uses",
        "exit_terrain",
        "pending_smelt",
        "free_slots",
        "safe_food_count",
        "in_water",
        "in_shelter",
        "sky_exposed",
        "sky_light",
        "combat_mode",
        "guard_target",
        "time_of_day",
        "nearby_resources",
        "reflex_modes",
        "manual_hold",
        "last_death_pos",
        "last_death_dimension",
        "last_death_at",
        "cave_entry_pos",
        "wearing_gold_armor",
        "has_water_bucket",
        "is_sleeping",
        "nearby_bed_pos",
        "shared_homes",
        "sheltered_bed_pos",
        "inside_home",
        "ripe_crops",
        "updated_at",
    }
)
STATUS_SYNC_KEYS: tuple[str, ...] = (
    "snapshot",
    "bridge_ready",
    "mc_enabled",
    "mc_configured",
    "paused",
    "connected",
    "activity",
    "phase",
    "combat_mode",
    "guard_target",
)
# Note: `intent` is intentionally excluded (kept in KR brain/session state, never sent to CN).
MC_ALLOWED_DISPATCH_FIELDS: tuple[str, ...] = (
    "action_type",
    "topic",
    "block_type",
    "item_name",
    "fuel_name",
    "target_mob",
    "mode",
    "crop",
    "station_type",
    "count",
    "max_stacks",
    "radius",
    "target_y",
    "xz_only",
    "max_distance",
    "x",
    "y",
    "z",
    "target_player",
    "message",
    "intent_note",
    "mood",
    "gate_condition",
)
OPTIONAL_EMPTY_STR_FIELDS: frozenset[str] = frozenset(
    {
        "topic",
        "block_type",
        "item_name",
        "fuel_name",
        "target_mob",
        "crop",
        "mode",
        "station_type",
        "target_player",
    }
)

EFFORTFUL_VERBS: frozenset[str] = frozenset(
    {
        "explore",
        "goto",
        "mine",
        "gather",
        "craft",
        "acquire",
        "smelt",
        "hunt",
        "attack",
        "sleep",
        "chest",
        "drop_junk",
        "place",
        "give",
        "shelter",
        "farm",
        "interact",
        "follow",
    }
)
OWNER_CHAT_VERBS: frozenset[str] = frozenset({"connect", "disconnect"})
MACRO_PLANNER_VERBS: frozenset[str] = frozenset({"build_plan"})
MICRO_GAME_VERBS: frozenset[str] = frozenset(
    {
        "explore",
        "mine",
        "gather",
        "craft",
        "acquire",
        "smelt",
        "hunt",
        "attack",
        "farm",
        "interact",
        "sleep",
        "chest",
        "drop_junk",
        "place",
        "give",
        "shelter",
        "guard",
        "evade",
        "goto",
        "follow",
        "chat",
        "observe",
        "look_signs",
        "stop",
        "idle",
    }
)
ADMIN_ONLY_VERBS: frozenset[str] = frozenset({"status", "pause", "resume"})
UNCERTAIN_REASONS: frozenset[str] = frozenset(
    {
        "mc_rpc_timeout",
        "mc_invalid_response",
        "node_rpc_timeout",
        "node_disconnected",
        "mc_invalid_receipt",
        "node_invalid_response",
        "mc_bridge_timeout",
        "mc_bridge_disconnected",
        "mc_bridge_invalid_response",
        "node_rpc_failed",
        "plugin_rpc_timeout",
        "plugin_disconnected",
    }
)

RARE_BLOCK_LABELS: dict[str, str] = {
    "diamond_ore": "钻石矿",
    "deepslate_diamond_ore": "深层钻石矿",
    "emerald_ore": "绿宝石矿",
    "deepslate_emerald_ore": "深层绿宝石矿",
    "ancient_debris": "远古残骸",
    "spawner": "刷怪笼",
    "obsidian": "黑曜石",
    "gold_ore": "金矿",
    "deepslate_gold_ore": "深层金矿",
    "iron_ore": "铁矿",
    "deepslate_iron_ore": "深层铁矿",
    "nether_quartz_ore": "下界石英矿",
    "end_portal_frame": "末地传送门框架",
}
MC_TERM_LABELS: dict[str, str] = {
    **RARE_BLOCK_LABELS,
    # Ores & minerals
    "coal_ore": "煤矿",
    "deepslate_coal_ore": "深层煤矿",
    "copper_ore": "铜矿",
    "deepslate_copper_ore": "深层铜矿",
    "redstone_ore": "红石矿",
    "deepslate_redstone_ore": "深层红石矿",
    "lapis_ore": "青金石矿",
    "deepslate_lapis_ore": "深层青金石矿",
    "nether_gold_ore": "下界金矿",
    "raw_iron": "粗铁",
    "raw_gold": "粗金",
    "raw_copper": "粗铜",
    "iron_ingot": "铁锭",
    "gold_ingot": "金锭",
    "copper_ingot": "铜锭",
    "netherite_ingot": "下界合金锭",
    "netherite_scrap": "下界合金碎片",
    "diamond": "钻石",
    "emerald": "绿宝石",
    "coal": "煤炭",
    "charcoal": "木炭",
    "redstone": "红石",
    "lapis_lazuli": "青金石",
    "quartz": "下界石英",
    "flint": "燧石",
    "glowstone_dust": "萤石粉",
    "blaze_rod": "烈焰棒",
    "blaze_powder": "烈焰粉",
    "ender_pearl": "末影珍珠",
    "ender_eye": "末影之眼",
    "eye_of_ender": "末影之眼",
    "ghast_tear": "恶魂之泪",
    "nether_star": "下界之星",
    "iron_nugget": "铁粒",
    "gold_nugget": "金粒",
    # Tools, weapons & gear
    "wooden_pickaxe": "木镐",
    "stone_pickaxe": "石镐",
    "iron_pickaxe": "铁镐",
    "golden_pickaxe": "金镐",
    "diamond_pickaxe": "钻石镐",
    "netherite_pickaxe": "下界合金镐",
    "wooden_sword": "木剑",
    "stone_sword": "石剑",
    "iron_sword": "铁剑",
    "golden_sword": "金剑",
    "diamond_sword": "钻石剑",
    "netherite_sword": "下界合金剑",
    "wooden_axe": "木斧",
    "stone_axe": "石斧",
    "iron_axe": "铁斧",
    "golden_axe": "金斧",
    "diamond_axe": "钻石斧",
    "netherite_axe": "下界合金斧",
    "wooden_shovel": "木铲",
    "stone_shovel": "石铲",
    "iron_shovel": "铁铲",
    "golden_shovel": "金铲",
    "diamond_shovel": "钻石铲",
    "netherite_shovel": "下界合金铲",
    "wooden_hoe": "木锄",
    "stone_hoe": "石锄",
    "iron_hoe": "铁锄",
    "golden_hoe": "金锄",
    "diamond_hoe": "钻石锄",
    "netherite_hoe": "下界合金锄",
    "bow": "弓",
    "crossbow": "弩",
    "arrow": "箭",
    "shield": "盾牌",
    "shears": "剪刀",
    "flint_and_steel": "打火石",
    "fishing_rod": "钓鱼竿",
    "bucket": "铁桶",
    "water_bucket": "水桶",
    "lava_bucket": "岩浆桶",
    "milk_bucket": "牛奶桶",
    "compass": "指南针",
    "clock": "时钟",
    "leather_helmet": "皮革头盔",
    "leather_chestplate": "皮革胸甲",
    "leather_leggings": "皮革护腿",
    "leather_boots": "皮革靴子",
    "iron_helmet": "铁头盔",
    "iron_chestplate": "铁胸甲",
    "iron_leggings": "铁护腿",
    "iron_boots": "铁靴子",
    "golden_helmet": "金头盔",
    "golden_chestplate": "金胸甲",
    "golden_leggings": "金护腿",
    "golden_boots": "金靴子",
    "diamond_helmet": "钻石头盔",
    "diamond_chestplate": "钻石胸甲",
    "diamond_leggings": "钻石护腿",
    "diamond_boots": "钻石靴子",
    "netherite_helmet": "下界合金头盔",
    "netherite_chestplate": "下界合金胸甲",
    "netherite_leggings": "下界合金护腿",
    "netherite_boots": "下界合金靴子",
    # Food & crops
    "cooked_porkchop": "熟猪排",
    "porkchop": "生猪排",
    "cooked_beef": "熟牛肉",
    "beef": "生牛肉",
    "cooked_mutton": "熟羊肉",
    "mutton": "生羊肉",
    "cooked_chicken": "熟鸡肉",
    "chicken": "鸡",
    "cooked_rabbit": "熟兔肉",
    "rabbit": "兔子",
    "cooked_cod": "熟鳕鱼",
    "cod": "鳕鱼",
    "cooked_salmon": "熟鲑鱼",
    "salmon": "鲑鱼",
    "baked_potato": "烤马铃薯",
    "potato": "马铃薯",
    "bread": "面包",
    "apple": "苹果",
    "golden_apple": "金苹果",
    "enchanted_golden_apple": "附魔金苹果",
    "carrot": "胡萝卜",
    "golden_carrot": "金胡萝卜",
    "wheat": "小麦",
    "wheat_seeds": "小麦种子",
    "melon_slice": "西瓜片",
    "sweet_berries": "甜浆果",
    "glow_berries": "发光浆果",
    "pumpkin_pie": "南瓜派",
    "cookie": "曲奇",
    "beetroot": "甜菜根",
    "dried_kelp": "干海带",
    "kelp": "海带",
    "sugar_cane": "甘蔗",
    "honey_bottle": "蜂蜜瓶",
    "rotten_flesh": "腐肉",
    # Wood, building blocks, beds & camp stations
    "oak_log": "橡木原木",
    "birch_log": "白桦木",
    "spruce_log": "云杉原木",
    "jungle_log": "丛林原木",
    "acacia_log": "金合欢原木",
    "dark_oak_log": "深色橡木原木",
    "mangrove_log": "红树原木",
    "cherry_log": "樱花原木",
    "oak_planks": "橡木板",
    "birch_planks": "白桦木板",
    "spruce_planks": "云杉木板",
    "jungle_planks": "丛林木板",
    "acacia_planks": "金合欢木板",
    "dark_oak_planks": "深色橡木板",
    "cherry_planks": "樱花木板",
    "bamboo_planks": "竹板",
    "stick": "木棍",
    "cobblestone": "圆石",
    "cobblestone_stairs": "圆石楼梯",
    "cobblestone_slab": "圆石台阶",
    "cobbled_deepslate": "深板岩圆石",
    "deepslate": "深板岩",
    "granite": "花岗岩",
    "diorite": "闪长岩",
    "andesite": "安山岩",
    "tuff": "凝灰岩",
    "calcite": "方解石",
    "stone_bricks": "石砖",
    "smooth_stone": "平滑石头",
    "stone": "石头",
    "sandstone": "砂岩",
    "red_sand": "红沙",
    "sand": "沙子",
    "gravel": "沙砾",
    "grass_block": "草方块",
    "dirt": "泥土",
    "oak_fence": "橡木栅栏",
    "oak_slab": "橡木台阶",
    "oak_stairs": "橡木楼梯",
    "oak_sapling": "橡树树苗",
    "birch_sapling": "白桦树苗",
    "spruce_sapling": "云杉树苗",
    "glass_pane": "玻璃板",
    "glass": "玻璃",
    "blackstone": "黑石",
    "basalt": "玄武岩",
    "glowstone": "萤石",
    "magma_block": "岩浆块",
    "netherrack": "下界岩",
    "soul_sand": "灵魂沙",
    "end_stone": "末地石",
    "white_wool": "白色羊毛",
    "brown_wool": "棕色羊毛",
    "black_wool": "黑色羊毛",
    "gray_wool": "灰色羊毛",
    "wool": "羊毛",
    "white_bed": "白色小床",
    "red_bed": "红色小床",
    "brown_bed": "棕色小床",
    "blue_bed": "蓝色小床",
    "pink_bed": "粉色小床",
    "purple_bed": "紫色小床",
    "yellow_bed": "黄色小床",
    "green_bed": "绿色小床",
    "black_bed": "黑色小床",
    "gray_bed": "灰色小床",
    "light_gray_bed": "淡灰色小床",
    "orange_bed": "橙色小床",
    "cyan_bed": "青色小床",
    "light_blue_bed": "淡蓝色小床",
    "lime_bed": "黄绿色小床",
    "magenta_bed": "品红色小床",
    "bed": "小床",
    "crafting_table": "工作台",
    "blast_furnace": "高炉",
    "furnace": "熔炉",
    "smoker": "烟熏炉",
    "trapped_chest": "陷阱箱",
    "ender_chest": "末影箱",
    "chest": "箱子",
    "barrel": "木桶",
    "soul_torch": "灵魂火把",
    "redstone_torch": "红石火把",
    "torch": "火把",
    "lantern": "灯笼",
    "campfire": "营火",
    "ladder": "梯子",
    "oak_door": "橡木门",
    "birch_door": "白桦木门",
    "spruce_door": "云杉木门",
    "iron_door": "铁门",
    "enchanting_table": "附魔台",
    "anvil": "铁砧",
    "grindstone": "砂轮",
    "smithing_table": "锻造台",
    "brewing_stand": "酿造台",
    "bookshelf": "书架",
    "book": "书",
    "paper": "纸",
    "leather": "皮革",
    "string": "线",
    "bone_meal": "骨粉",
    "bone": "骨头",
    "gunpowder": "火药",
    "slime_ball": "粘液球",
    "feather": "羽毛",
    "egg": "鸡蛋",
    "oak_boat": "橡木船",
    "boat": "小船",
    "rail": "铁轨",
    "minecart": "矿车",
    "sticky_piston": "粘性活塞",
    "piston": "活塞",
    "hopper": "漏斗",
    "repeater": "红石中继器",
    "comparator": "红石比较器",
    "observer": "侦测器",
    "lever": "拉杆",
    # Mobs
    "zombie_villager": "僵尸村民",
    "zombified_piglin": "僵尸猪灵",
    "zombie": "僵尸",
    "drowned": "溺尸",
    "husk": "尸壳",
    "wither_skeleton": "凋灵骷髅",
    "skeleton": "骷髅",
    "stray": "流浪者",
    "bogged": "沼骸",
    "creeper": "苦力怕",
    "cave_spider": "洞穴蜘蛛",
    "spider": "蜘蛛",
    "enderman": "末影人",
    "witch": "女巫",
    "pillager": "掠夺者",
    "vindicator": "卫道士",
    "evoker": "唤魔者",
    "ravager": "劫掠兽",
    "phantom": "幻翼",
    "blaze": "烈焰人",
    "ghast": "恶魂",
    "hoglin": "疣猪兽",
    "zoglin": "僵尸疣猪兽",
    "piglin_brute": "猪灵蛮兵",
    "piglin": "猪灵",
    "magma_cube": "岩浆怪",
    "slime": "史莱姆",
    "warden": "监守者",
    "breeze": "旋风人",
    "silverfish": "蠹虫",
    "endermite": "末影螨",
    "shulker": "潜影贝",
    "elder_guardian": "远古守卫者",
    "guardian": "守卫者",
    "ender_dragon": "末影龙",
    "wither": "凋灵",
    "vex": "恼鬼",
    "sheep": "绵羊",
    "cow": "牛",
    "mooshroom": "哞菇",
    "pig": "猪",
    "wolf": "狼",
    "horse": "马",
    "villager": "村民",
    "iron_golem": "铁傀儡",
    "glow_squid": "发光鱿鱼",
    "squid": "鱿鱼",
    "bee": "蜜蜂",
    "fox": "狐狸",
    "panda": "熊猫",
    "axolotl": "美西螈",
}
_MC_TERM_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:minecraft:)?("
    + "|".join(re.escape(term) for term in sorted(MC_TERM_LABELS, key=len, reverse=True))
    + r")(?![A-Za-z0-9_])"
)


def localize_mc_terms(text: str) -> str:
    """Decode HTML entities and replace raw lowercase Minecraft IDs with natural Chinese labels."""
    if not text:
        return ""
    raw = str(text)
    if "&" in raw:
        raw = _unescape_html_bounded(raw)
    return _MC_TERM_RE.sub(lambda m: MC_TERM_LABELS[m.group(1)], raw)


PROGRESSION_STAGE_ORDER: dict[str, int] = {
    "wood": 0,
    "stone": 1,
    "iron": 2,
    "shelter_camp": 3,
    "diamond": 4,
    "nether_prep": 5,
    "nether": 6,
    "end_prep": 7,
    "end_boss": 8,
}
PROGRESSION_STAGE_LABELS: dict[str, str] = {
    "wood": "木器开荒",
    "stone": "石器阶段",
    "iron": "铁器阶段",
    "shelter_camp": "营地建设",
    "diamond": "钻石阶段",
    "nether_prep": "下界筹备",
    "nether": "下界探索",
    "end_prep": "末地筹备",
    "end_boss": "末地决战",
}

_ARTIFACT_ITEM_KEYS: tuple[str, ...] = (
    "block",
    "item_name",
    "output_item",
    "used_fuel",
    "required_tool",
    "best_tool",
    "target_mob",
    "threat_mob",
    "blocker_item",
    "station_type",
    "sleep_error_detail",
)
_ARTIFACT_INT_KEYS: tuple[str, ...] = (
    "crafted_count",
    "acquired_count",
    "owned_count",
    "smelted_count",
    "remaining_in_furnace",
    "collected_count",
    "uncollected_count",
    "dug_count",
    "requested_count",
    "hunted_count",
    "attacked_count",
    "killed_count",
    "harvested_count",
    "planted_count",
    "moved_count",
    "moved_blocks",
    "segments_completed",
    "given_count",
    "tossed_count",
    "free_slots",
    "wood_shortfall_planks",
    "wood_shortfall_logs",
    "blacklisted_skipped",
)
_ARTIFACT_FLOAT_KEYS: tuple[str, ...] = ("remaining_distance", "bearing_deg")
_ARTIFACT_BOOL_KEYS: tuple[str, ...] = (
    "partial",
    "used_table",
    "used_furnace",
    "used_cave_breadcrumb",
    "slept",
    "placed_bed",
    "bed_reclaimed",
    "is_sleeping",
    "placed_chest",
    "sheltered",
    "in_shelter",
    "shallow",
    "already_evading",
    "already_owned",
    "threats_nearby",
    "interrupted",
    "reached_surface",
)
_ARTIFACT_POS_KEYS: tuple[str, ...] = (
    "pos",
    "bed_pos",
    "chest_pos",
    "furnace_pos",
    "workbench_pos",
    "farm_pos",
    "station_pos",
    "placed_pos",
    "shelter_pos",
)


# ---------------------------------------------------------------------------
# Canonical sanitizers & helpers
# ---------------------------------------------------------------------------


def fmt_num(val: int | float) -> str:
    """Format an int/float compactly without trailing ``.0``."""
    fval = float(val)
    return str(int(fval)) if fval.is_integer() else str(round(fval, 1))


def normalize_item_alias(raw: str) -> str:
    """Strip optional ``minecraft:`` prefix, lowercase, and map legacy aliases."""
    val = raw.strip().lower()
    if val.startswith("minecraft:"):
        val = val[10:]
    return ITEM_ID_ALIASES.get(val, val)


def normalize_item_id(raw: Any) -> str:
    """Return canonical Minecraft item/block/mob ID, or empty string if invalid."""
    if not isinstance(raw, str):
        return ""
    cleaned = normalize_item_alias(raw)
    return cleaned if ITEM_ID_RE.fullmatch(cleaned) else ""


def normalize_dimension(raw: Any, *, text_sanitizer: TextSanitizer | None = None) -> str:
    """Normalize dimension names (strip ``minecraft:`` prefix, map legacy aliases)."""
    text = _apply_text_sanitizer(raw, 12, text_sanitizer).strip().lower()
    if not text:
        return ""
    if text.startswith("minecraft:"):
        text = text[10:]
    if text in {"overworld", "world"}:
        return "overworld"
    if text in {"the_nether", "nether"}:
        return "the_nether"
    if text in {"the_end", "end"}:
        return "the_end"
    return text


def normalize_pos(
    pos: Any,
    *,
    allow_str: bool = False,
    text_sanitizer: TextSanitizer | None = None,
) -> tuple[float, float, float] | str | None:
    """Normalize a 3D coordinate from dict or 3-sequence, strictly rejecting booleans."""
    if pos is None:
        return None
    if isinstance(pos, dict) and all(k in pos for k in ("x", "y", "z")):
        vals = (pos["x"], pos["y"], pos["z"])
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in vals):
            return None
        x, y, z = float(vals[0]), float(vals[1]), float(vals[2])
        if math.isfinite(x) and math.isfinite(y) and math.isfinite(z):
            return (x, y, z)
        return None
    if isinstance(pos, (list, tuple)) and len(pos) == 3:
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in pos):
            return None
        x, y, z = float(pos[0]), float(pos[1]), float(pos[2])
        if math.isfinite(x) and math.isfinite(y) and math.isfinite(z):
            return (x, y, z)
        return None
    if allow_str and isinstance(pos, str):
        return _apply_text_sanitizer(pos, 16, text_sanitizer) or None
    return None


def serialize_pos(
    raw_pos: tuple[float, float, float] | str | None,
    *,
    text_sanitizer: TextSanitizer | None = None,
) -> list[float] | str | None:
    """Serialize a sanitized snapshot coordinate for status JSON payloads."""
    if isinstance(raw_pos, tuple):
        return [float(v) for v in raw_pos]
    if isinstance(raw_pos, str):
        return _apply_text_sanitizer(raw_pos, 16, text_sanitizer) or None
    return None


def sanitize_equipment(raw: Any, *, connected: bool = True) -> dict[str, str]:
    """Sanitize the 6 equipment slots into canonical item IDs."""
    out = dict(EMPTY_EQUIPMENT)
    if not connected or not isinstance(raw, dict):
        return out
    for slot in EQUIPMENT_SLOTS:
        out[slot] = normalize_item_id(raw.get(slot))
    return out


def sanitize_inventory_summary(raw: Any, *, connected: bool = True) -> list[str]:
    """Sanitize up to 16 ``item:count`` inventory summary entries, deduped by canonical item."""
    if not connected or not isinstance(raw, (list, tuple)):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for entry in raw:
        if len(out) >= 16:
            break
        if not isinstance(entry, str):
            continue
        stripped = entry.strip()
        item_part, sep, count_part = stripped.rpartition(":")
        if not sep:
            continue
        clean_item = normalize_item_id(item_part)
        if not clean_item or clean_item in seen:
            continue
        formatted = f"{clean_item}:{count_part.strip()}"
        if INVENTORY_ENTRY_RE.fullmatch(formatted):
            seen.add(clean_item)
            out.append(formatted)
    return out


def sanitize_nearby_resources(raw: Any, *, connected: bool = True) -> list[str]:
    """Sanitize up to 12 deduplicated nearby resource block/item IDs."""
    if not connected or not isinstance(raw, (list, tuple)):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for entry in raw:
        if len(out) >= 12:
            break
        clean = normalize_item_id(entry)
        if not clean or clean in seen:
            continue
        seen.add(clean)
        out.append(clean)
    return out


def sanitize_reflex_modes(raw: Any, *, connected: bool = True) -> list[str]:
    """Sanitize up to 8 deduplicated active Layer 0 reflex mode flags."""
    if not connected or not isinstance(raw, (list, tuple)):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for entry in raw:
        if len(out) >= 8:
            break
        if not isinstance(entry, str):
            continue
        clean = entry.strip().lower()
        if clean in VALID_REFLEX_MODES and clean not in seen:
            seen.add(clean)
            out.append(clean)
    return out


def sanitize_time_of_day(raw: Any, *, connected: bool = True) -> TimeOfDay:
    """Sanitize time-of-day literal, clearing to empty string when offline."""
    if not connected or not isinstance(raw, str):
        return ""
    cleaned = raw.strip().lower()
    if cleaned == "day":
        return "day"
    if cleaned == "sunset":
        return "sunset"
    if cleaned == "night":
        return "night"
    if cleaned == "sunrise":
        return "sunrise"
    return ""


def sanitize_active_task(
    raw: Any,
    *,
    connected: bool = True,
    text_sanitizer: TextSanitizer | None = None,
) -> str:
    """Sanitize bounded active task name, clearing when offline."""
    if not connected:
        return ""
    return _apply_text_sanitizer(raw, 12, text_sanitizer)[:24].strip().lower()


def sanitize_missing_materials(raw: Any) -> list[dict[str, Any]]:
    """Sanitize structured missing-materials lists from craft/smelt/acquire receipts."""
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[dict[str, Any]] = []
    for entry in raw:
        if len(out) >= 16:
            break
        if not isinstance(entry, dict):
            continue
        item = normalize_item_id(entry.get("item"))
        if not item:
            continue
        need = entry.get("need")
        have = entry.get("have")
        shortfall = entry.get("shortfall")
        if any(
            isinstance(v, bool) or not isinstance(v, int) or v < 0 for v in (need, have, shortfall)
        ):
            continue
        out.append({"item": item, "need": need, "have": have, "shortfall": shortfall})
    return out


def downgrade_tactical_importance(
    event_type: str,
    importance: ImportanceLevel,
) -> ImportanceLevel:
    """Downgrade high-importance tactical reflex alerts to normal; never upgrade low."""
    if event_type in MC_TACTICAL_DOWNGRADE_EVENTS and importance == "high":
        return "normal"
    return importance


def build_plan_dedupe_key(topic: str) -> str:
    """Return canonical event_ledger/world_event dedupe key for a build idea topic."""
    dedupe_hash = hashlib.sha256(topic.encode("utf-8")).hexdigest()[:12]
    return f"mc-build-plan:{dedupe_hash}"


def enrich_mc_milestone_payload(
    event_type: str,
    payload: dict[str, Any],
    *,
    default_dimension: str = "",
    text_sanitizer: TextSanitizer | None = None,
) -> dict[str, Any]:
    """Attach a public-safe Chinese ``patrol_summary`` for MC milestone events when absent."""
    out = dict(payload)
    if str(out.get("patrol_summary") or "").strip():
        return out
    if event_type == "mc_rare_find":
        blk = (
            normalize_item_id(out.get("block"))
            or _apply_text_sanitizer(out.get("block"), 12, text_sanitizer)[:32]
        )
        dim = normalize_dimension(
            out.get("dimension") or default_dimension,
            text_sanitizer=text_sanitizer,
        )
        dim_prefix = {"the_nether": "在 MC 下界", "the_end": "在 MC 末地"}.get(dim, "在 MC ")
        blk_label = RARE_BLOCK_LABELS.get(blk) or MC_TERM_LABELS.get(blk, blk)
        patrol_summary = (
            f"{dim_prefix}发现了稀有方块：{blk_label}"
            if blk_label
            else f"{dim_prefix}发现了稀有方块"
        )
        out["patrol_summary"] = patrol_summary
        if not str(out.get("summary") or "").strip():
            out["summary"] = patrol_summary
    elif event_type == "mc_progression_milestone":
        raw_stage = str(out.get("stage") or "").strip().lower()
        stage_label = PROGRESSION_STAGE_LABELS.get(raw_stage, raw_stage)
        raw_summary = str(out.get("summary") or "").strip()
        if raw_summary:
            patrol_summary = _apply_text_sanitizer(raw_summary, 40, text_sanitizer)[:120]
        elif stage_label:
            patrol_summary = f"在 MC 生存中晋升至{stage_label}！"
        else:
            patrol_summary = "在 MC 达成新的生存里程碑！"
        out["patrol_summary"] = patrol_summary
        if not raw_summary:
            out["summary"] = patrol_summary
    return out


# ---------------------------------------------------------------------------
# Canonical Pydantic Snapshot & Action Argument Models
# ---------------------------------------------------------------------------


class PendingSmelt(BaseModel):
    """Remaining items from an input transfer verified by the current MC connection."""

    model_config = ConfigDict(extra="forbid")

    item_name: str
    count: int = Field(ge=1, le=16, strict=True)
    pos: tuple[float, float, float]
    needs_fuel: bool = Field(default=False, strict=True)


class MinecraftSnapshot(BaseModel):
    """Sanitized snapshot of the remote CN Mineflayer agent."""

    model_config = ConfigDict(extra="forbid")

    connected: bool = False
    dimension: str = ""
    pos: tuple[float, float, float] | str | None = None
    health: float | None = Field(default=None, ge=0)
    food: float | None = Field(default=None, ge=0)
    active_task: str = ""
    activity: str = ""
    nearby_entities: list[str] = Field(default_factory=list)
    nearby_players: tuple[str, ...] = ()
    recent_chat_or_sign: str = ""
    equipment: dict[str, str] = Field(default_factory=lambda: dict(EMPTY_EQUIPMENT))
    inventory_summary: list[str] = Field(default_factory=list, max_length=16)
    # Full counts stay inside the controller. Only the top 16 entries go into prompts.
    inventory_counts: dict[str, int] | None = Field(default=None, max_length=36)
    pickaxe_uses: int | None = None
    exit_terrain: int | None = None
    pending_smelt: PendingSmelt | None = None
    free_slots: int | None = Field(default=None, ge=0, le=36)
    safe_food_count: int | None = Field(default=None, ge=0, le=2304)
    in_water: bool = False
    in_shelter: bool = False
    sky_exposed: bool | None = None
    sky_light: int | None = Field(default=None, ge=0, le=15)
    combat_mode: CombatMode = "evade"
    guard_target: str = Field(default="", max_length=16)
    time_of_day: TimeOfDay = ""
    nearby_resources: list[str] = Field(default_factory=list, max_length=12)
    reflex_modes: list[str] = Field(default_factory=list, max_length=8)
    last_death_pos: tuple[float, float, float] | None = None
    last_death_dimension: str = ""
    last_death_at: float | None = Field(default=None, ge=0)
    cave_entry_pos: tuple[float, float, float] | None = None
    wearing_gold_armor: bool = False
    has_water_bucket: bool = False
    is_sleeping: bool = False
    nearby_bed_pos: tuple[float, float, float] | None = None
    shared_homes: bool = False
    sheltered_bed_pos: tuple[float, float, float] | None = None
    inside_home: bool = False
    ripe_crops: list[Literal["wheat", "carrots", "potatoes", "beetroots"]] | None = Field(
        default=None, max_length=4
    )
    updated_at: float = 0.0

    @field_validator("equipment")
    @classmethod
    def _validate_equipment(cls, value: dict[str, str]) -> dict[str, str]:
        if not isinstance(value, dict):
            raise ValueError("invalid_equipment")
        if set(value) - set(EQUIPMENT_SLOTS):
            raise ValueError("unknown_equipment_slot")
        normalized: dict[str, str] = {}
        for slot in EQUIPMENT_SLOTS:
            raw_item = value.get(slot, "")
            if not isinstance(raw_item, str):
                raise ValueError("invalid_equipment_item")
            if raw_item and not ITEM_ID_RE.fullmatch(raw_item):
                raise ValueError("invalid_equipment_item")
            normalized[slot] = raw_item
        return normalized

    @field_validator("pending_smelt", mode="before")
    @classmethod
    def _clean_pending_smelt(cls, raw: Any) -> PendingSmelt | None:
        if isinstance(raw, PendingSmelt):
            raw = raw.model_dump()
        if not isinstance(raw, dict):
            return None
        name = normalize_item_id(raw.get("item_name"))
        pos = normalize_pos(raw.get("pos"))
        count = raw.get("count")
        if (
            not name
            or not isinstance(pos, tuple)
            or not all(v.is_integer() and abs(v) <= 30_000_000 for v in pos)
            or not -64 <= pos[1] <= 320
            or type(count) is not int
            or not 1 <= count <= 16
        ):
            return None
        return PendingSmelt(
            item_name=name, pos=pos, count=count, needs_fuel=raw.get("needs_fuel") is True
        )

    @field_validator("inventory_counts", mode="before")
    @classmethod
    def _clean_inventory_counts(cls, raw: Any) -> dict[str, int] | None:
        if not isinstance(raw, dict) or len(raw) > 36:
            return None
        result = {}
        for key, count in raw.items():
            name = normalize_item_id(key) if isinstance(key, str) else ""
            if not name or type(count) is not int or not 1 <= count <= 2304 or name in result:
                return None
            result[name] = count
        return result

    @field_validator("pickaxe_uses", "exit_terrain", mode="before")
    @classmethod
    def _clean_exit_measurement(cls, raw: Any, info: Any) -> int | None:
        limit = 100_000 if info.field_name == "pickaxe_uses" else 0xFFFFFFFF
        return raw if type(raw) is int and 0 <= raw <= limit else None

    @field_validator("inventory_summary")
    @classmethod
    def _validate_inventory_summary(cls, value: list[str]) -> list[str]:
        if len(value) > 16:
            raise ValueError("inventory_summary_too_long")
        for entry in value:
            if not isinstance(entry, str) or not INVENTORY_ENTRY_RE.fullmatch(entry):
                raise ValueError("invalid_inventory_entry")
        return value

    @field_validator(
        "health",
        "food",
        "free_slots",
        "safe_food_count",
        "sky_light",
        "last_death_at",
        mode="before",
    )
    @classmethod
    def _reject_bool_numeric(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("numeric_bool_forbidden")
        return value

    @field_validator(
        "pos",
        "last_death_pos",
        "cave_entry_pos",
        "nearby_bed_pos",
        "sheltered_bed_pos",
        mode="before",
    )
    @classmethod
    def _reject_bool_coords(cls, value: Any) -> Any:
        if isinstance(value, (list, tuple)) and any(isinstance(v, bool) for v in value):
            raise ValueError("coord_bool_forbidden")
        return value

    @field_validator("guard_target")
    @classmethod
    def _validate_guard_target(cls, value: str) -> str:
        if value and not PLAYER_ID_RE.fullmatch(value):
            raise ValueError("invalid_guard_target")
        return value

    @field_validator("nearby_resources")
    @classmethod
    def _validate_nearby_resources(cls, value: list[str]) -> list[str]:
        if len(value) > 12:
            raise ValueError("nearby_resources_too_long")
        for entry in value:
            if not isinstance(entry, str) or not ITEM_ID_RE.fullmatch(entry):
                raise ValueError("invalid_nearby_resource")
        return value

    @field_validator("reflex_modes")
    @classmethod
    def _validate_reflex_modes(cls, value: list[str]) -> list[str]:
        if len(value) > 8:
            raise ValueError("reflex_modes_too_long")
        for entry in value:
            if not isinstance(entry, str) or entry not in VALID_REFLEX_MODES:
                raise ValueError("invalid_reflex_mode")
        return value


def sanitize_snapshot_dict(
    raw: dict[str, Any] | MinecraftSnapshot,
    *,
    now: float | None = None,
    text_sanitizer: TextSanitizer | None = None,
) -> MinecraftSnapshot:
    """Sanitize a raw snapshot payload or model into a canonical ``MinecraftSnapshot``."""
    raw_dict = raw.model_dump() if isinstance(raw, MinecraftSnapshot) else dict(raw)
    if isinstance(raw_dict.get("snapshot"), dict) and not any(
        k in raw_dict for k in SNAPSHOT_FIELD_KEYS
    ):
        source = dict(raw_dict["snapshot"])
    else:
        source = raw_dict
    data = {k: v for k, v in source.items() if k not in NON_SNAPSHOT_KEYS}
    connected = bool(data.get("connected", False))
    dimension = (
        normalize_dimension(data.get("dimension"), text_sanitizer=text_sanitizer)
        if connected
        else ""
    )
    pos = (
        normalize_pos(data.get("pos"), allow_str=True, text_sanitizer=text_sanitizer)
        if connected
        else None
    )

    raw_health = data.get("health")
    health = (
        float(raw_health)
        if connected
        and isinstance(raw_health, (int, float))
        and not isinstance(raw_health, bool)
        and math.isfinite(float(raw_health))
        and float(raw_health) >= 0
        else None
    )
    raw_food = data.get("food")
    food = (
        float(raw_food)
        if connected
        and isinstance(raw_food, (int, float))
        and not isinstance(raw_food, bool)
        and math.isfinite(float(raw_food))
        and float(raw_food) >= 0
        else None
    )
    activity = _apply_text_sanitizer(data.get("activity"), 20, text_sanitizer)
    active_task = sanitize_active_task(
        data.get("active_task"), connected=connected, text_sanitizer=text_sanitizer
    )

    raw_entities = data.get("nearby_entities") or []
    entities: list[str] = []
    if connected:
        if isinstance(raw_entities, (list, tuple)):
            for item in raw_entities[:5]:
                clean_item = _apply_text_sanitizer(item, 20, text_sanitizer)
                if clean_item:
                    entities.append(clean_item)
        elif isinstance(raw_entities, str) and raw_entities.strip():
            clean_item = _apply_text_sanitizer(raw_entities, 20, text_sanitizer)
            if clean_item:
                entities.append(clean_item)

    raw_players = data.get("nearby_players") or []
    players: list[str] = []
    if connected:
        if isinstance(raw_players, (list, tuple)):
            for item in raw_players[:6]:
                clean_player = _apply_text_sanitizer(item, 10, text_sanitizer)
                if clean_player and clean_player not in players:
                    players.append(clean_player)
        elif isinstance(raw_players, str) and raw_players.strip():
            clean_player = _apply_text_sanitizer(raw_players, 10, text_sanitizer)
            if clean_player:
                players.append(clean_player)

    recent_chat_or_sign = ""
    if connected:
        raw_chat = data.get("recent_chat_or_sign")
        if isinstance(raw_chat, (list, tuple)):
            joined = " / ".join(str(x) for x in raw_chat if x is not None)
        else:
            joined = str(raw_chat or "")
        recent_chat_or_sign = _apply_text_sanitizer(joined, 20, text_sanitizer)

    raw_ts = data.get("updated_at")
    default_ts = time.time() if now is None else float(now)
    updated_at = (
        float(raw_ts)
        if isinstance(raw_ts, (int, float))
        and not isinstance(raw_ts, bool)
        and math.isfinite(float(raw_ts))
        else default_ts
    )

    equipment = sanitize_equipment(data.get("equipment"), connected=connected)
    inventory_summary = sanitize_inventory_summary(
        data.get("inventory_summary"), connected=connected
    )
    raw_free = data.get("free_slots")
    free_slots = (
        raw_free
        if connected
        and isinstance(raw_free, int)
        and not isinstance(raw_free, bool)
        and 0 <= raw_free <= 36
        else None
    )
    raw_safe_food = data.get("safe_food_count")
    safe_food_count = (
        raw_safe_food
        if connected
        and isinstance(raw_safe_food, int)
        and not isinstance(raw_safe_food, bool)
        and 0 <= raw_safe_food <= 2304
        else None
    )
    in_water = bool(data.get("in_water")) if connected else False
    # v3 always sends the verified value. Only older clients omit this field.
    in_shelter = connected and data.get("in_shelter") is True
    raw_sky_exposed = data.get("sky_exposed")
    sky_exposed = raw_sky_exposed if connected and isinstance(raw_sky_exposed, bool) else None
    raw_sky_light = data.get("sky_light")
    sky_light = (
        raw_sky_light
        if connected
        and isinstance(raw_sky_light, int)
        and not isinstance(raw_sky_light, bool)
        and 0 <= raw_sky_light <= 15
        else None
    )
    raw_mode = data.get("combat_mode")
    combat_mode: CombatMode = "guard" if raw_mode == "guard" else "evade"
    raw_guard_target = data.get("guard_target")
    guard_target = (
        raw_guard_target.strip()
        if connected
        and combat_mode == "guard"
        and isinstance(raw_guard_target, str)
        and PLAYER_ID_RE.fullmatch(raw_guard_target.strip())
        else ""
    )
    time_of_day = sanitize_time_of_day(data.get("time_of_day"), connected=connected)
    nearby_resources = sanitize_nearby_resources(data.get("nearby_resources"), connected=connected)
    reflex_modes = sanitize_reflex_modes(data.get("reflex_modes"), connected=connected)
    # Node agent v2.4.1 filters newer reflex modes, but forwards top-level
    # snapshot fields. An explicit release also clears a stale partial snapshot.
    if connected and isinstance(data.get("manual_hold"), bool):
        reflex_modes = [mode for mode in reflex_modes if mode != "manual_hold"]
        if data["manual_hold"]:
            reflex_modes = ["manual_hold", *reflex_modes[:7]]
    if connected and "in_shelter" not in data:
        in_shelter = "sheltered" in reflex_modes
    raw_death_pos = (
        normalize_pos(data.get("last_death_pos"), allow_str=False) if connected else None
    )
    last_death_pos = raw_death_pos if isinstance(raw_death_pos, tuple) else None
    last_death_dimension = (
        normalize_dimension(data.get("last_death_dimension"), text_sanitizer=text_sanitizer)
        if connected
        else ""
    )
    raw_death_at = data.get("last_death_at")
    last_death_at = (
        float(raw_death_at)
        if connected
        and isinstance(raw_death_at, (int, float))
        and not isinstance(raw_death_at, bool)
        and math.isfinite(float(raw_death_at))
        and float(raw_death_at) >= 0
        else None
    )
    raw_cave_pos = normalize_pos(data.get("cave_entry_pos"), allow_str=False) if connected else None
    cave_entry_pos = raw_cave_pos if isinstance(raw_cave_pos, tuple) else None
    wearing_gold_armor = bool(data.get("wearing_gold_armor")) if connected else False
    has_water_bucket = bool(data.get("has_water_bucket")) if connected else False
    is_sleeping = bool(data.get("is_sleeping")) if connected else False
    raw_bed_pos = normalize_pos(data.get("nearby_bed_pos"), allow_str=False) if connected else None
    nearby_bed_pos = raw_bed_pos if isinstance(raw_bed_pos, tuple) else None
    shared_homes = data.get("shared_homes") is True
    survey = connected and shared_homes and dimension == "overworld" and isinstance(pos, tuple)
    bedroom = normalize_pos(data.get("sheltered_bed_pos"), allow_str=False) if survey else None
    if not (
        isinstance(bedroom, tuple)
        and all(float(v).is_integer() for v in bedroom)
        and -64 <= bedroom[1] <= 320
        and max(abs(bedroom[0]), abs(bedroom[2])) <= 30_000_000
        and math.dist(pos, bedroom) <= 82
    ):
        bedroom = None
    raw_ripe = data.get("ripe_crops")
    ripe = None
    if (
        connected
        and isinstance(raw_ripe, list)
        and len(raw_ripe) <= 4
        and all(name in ("wheat", "carrots", "potatoes", "beetroots") for name in raw_ripe)
    ):
        ripe = list(dict.fromkeys(raw_ripe))

    return MinecraftSnapshot(
        connected=connected,
        dimension=dimension,
        pos=pos,
        health=health,
        food=food,
        activity=activity,
        active_task=active_task,
        nearby_entities=entities,
        nearby_players=tuple(players),
        recent_chat_or_sign=recent_chat_or_sign,
        equipment=equipment,
        inventory_summary=inventory_summary,
        inventory_counts=data.get("inventory_counts") if connected else None,
        pickaxe_uses=data.get("pickaxe_uses") if connected else None,
        exit_terrain=data.get("exit_terrain") if connected else None,
        pending_smelt=data.get("pending_smelt") if connected else None,
        free_slots=free_slots,
        safe_food_count=safe_food_count,
        in_water=in_water,
        in_shelter=in_shelter,
        sky_exposed=sky_exposed,
        sky_light=sky_light,
        combat_mode=combat_mode,
        guard_target=guard_target,
        time_of_day=time_of_day,
        nearby_resources=nearby_resources,
        reflex_modes=reflex_modes,
        last_death_pos=last_death_pos,
        last_death_dimension=last_death_dimension,
        last_death_at=last_death_at,
        cave_entry_pos=cave_entry_pos,
        wearing_gold_armor=wearing_gold_armor,
        has_water_bucket=has_water_bucket,
        is_sleeping=is_sleeping,
        nearby_bed_pos=nearby_bed_pos,
        shared_homes=shared_homes,
        sheltered_bed_pos=bedroom,
        inside_home=survey and data.get("inside_home") is True,
        ripe_crops=ripe,
        updated_at=updated_at,
    )


def sanitize_goal_artifacts(
    data: dict[str, Any],
    *,
    base_flags: dict[str, Any] | None = None,
    text_sanitizer: TextSanitizer | None = None,
) -> dict[str, Any]:
    """Strictly scrub and bound all untrusted CN bridge goal receipt artifacts."""
    artifacts: dict[str, Any] = dict(base_flags) if base_flags else {}
    if not isinstance(data, dict):
        return artifacts

    if data.get("outcome") in ("completed", "progressed", "blocked", "interrupted"):
        artifacts["outcome"] = data["outcome"]
    if "accepted" in data:
        artifacts["accepted"] = data["accepted"] is True
    if "phase" in data:
        artifacts["phase"] = _apply_text_sanitizer(data["phase"], 12, text_sanitizer)

    for item_key in _ARTIFACT_ITEM_KEYS:
        if clean_id := normalize_item_id(data.get(item_key)):
            artifacts[item_key] = clean_id

    if data.get("mode") in ALL_GOAL_MODES:
        artifacts["mode"] = data["mode"]
    if data.get("direction") in ("up", "down"):
        artifacts["direction"] = data["direction"]

    for int_key in _ARTIFACT_INT_KEYS:
        raw_int = data.get(int_key)
        if isinstance(raw_int, int) and not isinstance(raw_int, bool) and raw_int >= 0:
            artifacts[int_key] = raw_int

    raw_current_y = data.get("current_y")
    if (
        isinstance(raw_current_y, int)
        and not isinstance(raw_current_y, bool)
        and -2048 <= raw_current_y <= 2048
    ):
        artifacts["current_y"] = raw_current_y

    for float_key in _ARTIFACT_FLOAT_KEYS:
        raw_flt = data.get(float_key)
        if (
            isinstance(raw_flt, (int, float))
            and not isinstance(raw_flt, bool)
            and math.isfinite(float(raw_flt))
        ):
            artifacts[float_key] = round(float(raw_flt), 2)

    raw_heading = data.get("heading")
    if isinstance(raw_heading, str) and raw_heading.strip():
        clean_heading = _apply_text_sanitizer(raw_heading.strip(), 6, text_sanitizer)[:12]
        if clean_heading:
            artifacts["heading"] = clean_heading
    elif (
        isinstance(raw_heading, (int, float))
        and not isinstance(raw_heading, bool)
        and math.isfinite(float(raw_heading))
    ):
        artifacts["heading"] = round(float(raw_heading), 2)

    for bool_key in _ARTIFACT_BOOL_KEYS:
        if isinstance(data.get(bool_key), bool):
            artifacts[bool_key] = data[bool_key]

    raw_steps = data.get("steps_completed")
    if isinstance(raw_steps, int) and not isinstance(raw_steps, bool) and raw_steps >= 0:
        artifacts["steps_completed"] = raw_steps
    elif isinstance(raw_steps, (list, tuple)):
        artifacts["steps_completed"] = [
            _apply_text_sanitizer(step, 10, text_sanitizer)[:36]
            for step in raw_steps[:8]
            if str(step or "").strip()
        ]

    for pos_key in _ARTIFACT_POS_KEYS:
        norm_p = normalize_pos(data.get(pos_key), allow_str=False)
        if isinstance(norm_p, tuple):
            artifacts[pos_key] = [int(round(v)) for v in norm_p]

    raw_fled = data.get("fled_to")
    if isinstance(raw_fled, dict) and "x" in raw_fled and "z" in raw_fled:
        raw_fled = (
            [raw_fled["x"], raw_fled["y"], raw_fled["z"]]
            if "y" in raw_fled
            else [raw_fled["x"], raw_fled["z"]]
        )
    if (
        isinstance(raw_fled, (list, tuple))
        and len(raw_fled) in (2, 3)
        and all(
            isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))
            for v in raw_fled
        )
    ):
        artifacts["fled_to"] = [int(round(float(v))) for v in raw_fled]

    if isinstance(data.get("signs"), (list, tuple)):
        artifacts["signs"] = [
            _apply_text_sanitizer(s, 20, text_sanitizer)[:80]
            for s in data["signs"][:8]
            if str(s or "").strip()
        ]

    if isinstance(data.get("rare_blocks"), (list, tuple)):
        clean_rare: list[dict[str, Any]] = []
        for rb in data["rare_blocks"][:8]:
            if not isinstance(rb, dict):
                continue
            blk = normalize_item_id(rb.get("block"))
            rpos = normalize_pos(rb.get("pos"), allow_str=False)
            if blk and isinstance(rpos, tuple):
                clean_rare.append({"block": blk, "pos": [int(round(v)) for v in rpos]})
        if clean_rare:
            artifacts["rare_blocks"] = clean_rare

    if isinstance(data.get("chest_summary"), (list, tuple)):
        artifacts["chest_summary"] = sanitize_inventory_summary(
            data.get("chest_summary"), connected=True
        )
    if isinstance(data.get("tossed_items"), (list, tuple)):
        artifacts["tossed_items"] = sanitize_inventory_summary(
            data.get("tossed_items"), connected=True
        )
    if isinstance(data.get("equipped_items"), (list, tuple)):
        artifacts["equipped_items"] = [
            cid for raw_it in data["equipped_items"][:16] if (cid := normalize_item_id(raw_it))
        ]
    if "missing_materials" in data:
        artifacts["missing_materials"] = sanitize_missing_materials(data.get("missing_materials"))
    if data.get("combat_mode") in VALID_COMBAT_MODES:
        artifacts["combat_mode"] = data["combat_mode"]
    if isinstance(data.get("guard_target"), str):
        gt = data["guard_target"].strip()
        artifacts["guard_target"] = gt if PLAYER_ID_RE.fullmatch(gt) else ""

    return artifacts


class McNoArgs(BaseModel):
    """Strict base model for Minecraft action arguments."""

    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class ConnectArgs(McNoArgs):
    intent: str = Field(default="", max_length=80)


class DisconnectArgs(McNoArgs):
    pass


class BuildArgs(McNoArgs):
    topic: str = Field(default="", max_length=80)


class GatherArgs(McNoArgs):
    block_type: str = Field(default="", max_length=48, pattern=r"^[a-z0-9_:]*$")
    count: int = Field(default=1, ge=1, le=8)


class MineArgs(McNoArgs):
    block_type: str = Field(default="", max_length=48, pattern=r"^[a-z0-9_:]*$")
    count: int = Field(default=1, ge=1, le=16)
    mode: MineMode = "vein"
    target_y: int | None = Field(default=None, ge=-64, le=320)


class CraftArgs(McNoArgs):
    item_name: str = Field(min_length=1, max_length=64)
    count: int = Field(default=1, ge=1, le=16)

    @field_validator("item_name")
    @classmethod
    def _validate_item_name(cls, value: str) -> str:
        cleaned = normalize_item_id(value)
        if not cleaned:
            raise ValueError("invalid_item_name")
        return cleaned


class AcquireArgs(CraftArgs):
    """Arguments for 0-Token recursive resource gathering & crafting (``mc.acquire``)."""


class SmeltArgs(McNoArgs):
    item_name: str = Field(default="", max_length=64)
    count: int = Field(default=1, ge=1, le=16)
    fuel_name: str = Field(default="", max_length=64)
    mode: SmeltMode = "smelt"

    @field_validator("item_name")
    @classmethod
    def _validate_item_name(cls, value: str) -> str:
        if not value.strip():
            return ""
        cleaned = normalize_item_id(value)
        if not cleaned:
            raise ValueError("invalid_item_name")
        return cleaned

    @field_validator("fuel_name")
    @classmethod
    def _validate_fuel_name(cls, value: str) -> str:
        if not value.strip():
            return ""
        cleaned = normalize_item_id(value)
        if not cleaned:
            raise ValueError("invalid_fuel_name")
        return cleaned

    @model_validator(mode="after")
    def _require_item_for_smelt(self) -> SmeltArgs:
        if self.mode == "smelt" and not self.item_name:
            raise ValueError("invalid_item_name")
        return self


class HuntArgs(McNoArgs):
    target_mob: str = Field(default="", max_length=32)
    count: int = Field(default=1, ge=1, le=5)

    @field_validator("target_mob")
    @classmethod
    def _validate_target_mob(cls, value: str) -> str:
        if not value.strip():
            return ""
        cleaned = normalize_item_id(value)
        if not cleaned:
            raise ValueError("invalid_target_mob")
        return cleaned


class AttackArgs(McNoArgs):
    target_mob: str = Field(default="", max_length=32)
    count: int = Field(default=1, ge=1, le=5)
    max_distance: float | None = Field(default=None, ge=4.0, le=32.0)

    @field_validator("target_mob")
    @classmethod
    def _validate_target_mob(cls, value: str) -> str:
        if not value.strip():
            return ""
        cleaned = normalize_item_id(value)
        if not cleaned:
            raise ValueError("invalid_target_mob")
        return cleaned


class ChestArgs(McNoArgs):
    mode: ChestMode = "deposit"
    item_name: str = Field(default="", max_length=64)
    count: int = Field(default=16, ge=1, le=64)

    @field_validator("item_name")
    @classmethod
    def _validate_item_name(cls, value: str) -> str:
        if not value.strip():
            return ""
        cleaned = normalize_item_id(value)
        if not cleaned:
            raise ValueError("invalid_item_name")
        return cleaned


class DropJunkArgs(McNoArgs):
    max_stacks: int | None = Field(default=None, ge=1, le=12)


class PlaceArgs(McNoArgs):
    item_name: str = Field(min_length=1, max_length=64)
    x: float | None = Field(default=None, ge=-30000000, le=30000000)
    y: float | None = Field(default=None, ge=-2048, le=2048)
    z: float | None = Field(default=None, ge=-30000000, le=30000000)

    @field_validator("item_name")
    @classmethod
    def _validate_item_name(cls, value: str) -> str:
        cleaned = normalize_item_id(value)
        if not cleaned:
            raise ValueError("invalid_item_name")
        return cleaned


class GiveArgs(McNoArgs):
    target_player: str = Field(min_length=1, max_length=16, pattern=r"^[A-Za-z0-9_]{1,16}$")
    item_name: str = Field(min_length=1, max_length=64)
    count: int = Field(default=1, ge=1, le=64)

    @field_validator("item_name")
    @classmethod
    def _validate_item_name(cls, value: str) -> str:
        cleaned = normalize_item_id(value)
        if not cleaned:
            raise ValueError("invalid_item_name")
        return cleaned


class ShelterArgs(McNoArgs):
    mode: ShelterMode = "auto"


class GuardArgs(McNoArgs):
    target_player: str = Field(default="", max_length=16)

    @field_validator("target_player")
    @classmethod
    def _validate_target_player(cls, value: str) -> str:
        cleaned = value.strip()
        if cleaned and not PLAYER_ID_RE.fullmatch(cleaned):
            raise ValueError("invalid_target_player")
        return cleaned


class FarmArgs(McNoArgs):
    mode: FarmMode = "auto"
    crop: str = Field(default="", max_length=48)
    count: int = Field(default=8, ge=1, le=16)
    radius: int | None = Field(default=None, ge=2, le=24)

    @field_validator("crop")
    @classmethod
    def _validate_crop(cls, value: str) -> str:
        if not value.strip():
            return ""
        cleaned = normalize_item_id(value)
        if not cleaned:
            raise ValueError("invalid_crop")
        return cleaned


class InteractArgs(McNoArgs):
    mode: InteractMode
    item_name: str = Field(default="", max_length=64)
    station_type: str = Field(default="", max_length=64)
    x: float | None = Field(default=None, ge=-30000000, le=30000000)
    y: float | None = Field(default=None, ge=-2048, le=2048)
    z: float | None = Field(default=None, ge=-30000000, le=30000000)

    @field_validator("item_name", "station_type")
    @classmethod
    def _validate_item_name(cls, value: str) -> str:
        if not value.strip():
            return ""
        cleaned = normalize_item_id(value)
        if not cleaned:
            raise ValueError("invalid_item_name")
        return cleaned


class PositionArgs(McNoArgs):
    x: float = Field(ge=-30000000, le=30000000)
    y: float | None = Field(default=None, ge=-2048, le=2048)
    z: float = Field(ge=-30000000, le=30000000)
    xz_only: bool = False
    max_distance: float | None = Field(default=None, ge=1.0, le=2048.0)

    @model_validator(mode="after")
    def _require_y_unless_xz_only(self) -> PositionArgs:
        if not self.xz_only and self.y is None:
            raise ValueError("missing_y_coordinate")
        return self


class FollowArgs(McNoArgs):
    target_player: str = Field(min_length=1, max_length=16, pattern=r"^[A-Za-z0-9_]{1,16}$")


class ChatArgs(McNoArgs):
    message: str = Field(min_length=1, max_length=120)

    @field_validator("message")
    @classmethod
    def _validate_message(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("empty_chat_message")
        if cleaned.startswith("/"):
            raise ValueError("mc_command_forbidden")
        return cleaned


def mc_args_json_schema(args_cls: type[BaseModel]) -> dict[str, Any]:
    """Derive a flat PluginBus-compatible JSON Schema dict directly from an ``*Args`` model."""
    if not args_cls.model_fields:
        return {}
    raw = args_cls.model_json_schema()
    raw_props = raw.get("properties")
    if not isinstance(raw_props, dict) or not raw_props:
        return {}
    clean_props: dict[str, Any] = {}
    for fname, raw_spec in raw_props.items():
        if not isinstance(raw_spec, dict):
            continue
        spec = dict(raw_spec)
        # Flatten Pydantic v2 Optional `anyOf: [branch, {"type": "null"}]` for PluginBus schema.
        any_of = spec.pop("anyOf", None)
        if isinstance(any_of, list):
            non_null = [b for b in any_of if isinstance(b, dict) and b.get("type") != "null"]
            if non_null:
                merged = dict(non_null[0])
                for key, val in spec.items():
                    if key not in merged:
                        merged[key] = val
                spec = merged
        prop: dict[str, Any] = {}
        for key in (
            "type",
            "enum",
            "minimum",
            "maximum",
            "minLength",
            "maxLength",
            "description",
        ):
            if key in spec and spec[key] is not None:
                prop[key] = spec[key]
        if "default" in spec and spec["default"] is not None:
            prop["default"] = spec["default"]
        clean_props[fname] = prop
    required = [k for k in (raw.get("required") or []) if k in clean_props]
    return {
        "type": "object",
        "properties": clean_props,
        "required": required,
        "additionalProperties": False,
    }


_STRATEGY_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_STRATEGY_TZ = ZoneInfo("Asia/Shanghai")
_STRATEGY_INACTIVE_STATUSES = frozenset(
    {"completed", "done", "cancelled", "canceled", "expired", "dismissed"}
)
_MACRO_STRATEGY_MAX_STEPS = 6
_MACRO_STRATEGY_MAX_MATERIALS = 8
_MACRO_STRATEGY_DEFAULT_TTL_HOURS = 36.0
_MACRO_STRATEGY_MAX_TTL_HOURS = 168.0


def _sanitize_strategy_text(raw: Any, *, max_tokens: int, max_chars: int) -> str:
    if not isinstance(raw, str):
        return ""
    cleaned = sanitize_mc_text(raw, max_tokens=max_tokens)[:max_chars].strip()
    cleaned = cleaned.lstrip("/").strip()
    return cleaned


def _parse_strategy_materials(raw: Any) -> dict[str, int]:
    out: dict[str, int] = {}
    if isinstance(raw, dict):
        items: list[tuple[Any, Any]] = list(raw.items())
    elif isinstance(raw, list):
        items = []
        for entry in raw:
            if isinstance(entry, str) and entry.strip():
                if ":" in entry:
                    k, v = entry.split(":", 1)
                    items.append((k, v))
                else:
                    items.append((entry, 1))
    else:
        return out
    for raw_k, raw_v in items:
        if len(out) >= _MACRO_STRATEGY_MAX_MATERIALS:
            break
        if not isinstance(raw_k, str):
            continue
        clean_k = sanitize_mc_text(raw_k, max_tokens=8).strip().lower()
        norm_k = normalize_item_alias(clean_k)
        if not norm_k or not ITEM_NAME_RE.fullmatch(norm_k):
            continue
        if isinstance(raw_v, bool):
            continue
        cnt: int | None = None
        if isinstance(raw_v, int):
            cnt = raw_v
        elif isinstance(raw_v, float) and math.isfinite(raw_v):
            cnt = int(round(raw_v))
        elif isinstance(raw_v, str) and raw_v.strip().isdecimal():
            try:
                cnt = int(raw_v.strip())
            except ValueError:
                continue
        if cnt is None or cnt <= 0:
            continue
        out[norm_k] = min(9999, cnt)
    return out


def _strategy_number(raw: Any) -> float | None:
    if not isinstance(raw, (int, float)) or isinstance(raw, bool):
        return None
    try:
        number = float(raw)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _parse_strategy_timestamp(raw: Any) -> float | None:
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, (int, float)):
        val = _strategy_number(raw)
        return val if val is not None and val > 0.0 else None
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            num = float(text)
        except ValueError:
            num = math.nan
        if math.isfinite(num) and num > 0.0:
            return num
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_STRATEGY_TZ)
        ts = dt.timestamp()
        return ts if math.isfinite(ts) and ts > 0.0 else None
    return None


def resolve_mc_strategy(
    raw: Any, *, now: float | None
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Return the active KV document and its usable prompt fields, or neither."""
    if raw is None:
        return None
    if isinstance(raw, str):
        if len(raw) > 8192:
            return None
        try:
            raw = json.loads(raw)
        except (ValueError, RecursionError):
            return None
    if not isinstance(raw, dict):
        return None

    data: dict[str, Any] = dict(raw)
    if isinstance(raw.get("payload"), dict) and (
        raw.get("event_type") == "mc_strategy_plan" or "title" not in raw
    ):
        merged = {
            k: raw[k]
            for k in (
                "day",
                "created_at",
                "updated_at",
                "expires_at",
                "ttl_hours",
                "ttl_seconds",
                "status",
            )
            if k in raw
        }
        merged.update(raw["payload"])
        data = merged

    status = str(data.get("status") or "").strip().lower()
    if status in _STRATEGY_INACTIVE_STATUSES:
        return None

    cur_now = _strategy_number(now)
    raw_expires = data.get("expires_at")
    if raw_expires is not None and raw_expires != "":
        exp_ts = _parse_strategy_timestamp(raw_expires)
        if exp_ts is None:
            return None
        if cur_now is not None and cur_now > exp_ts:
            return None
    else:
        ttl_sec: float | None = None
        raw_ttl_sec = _strategy_number(data.get("ttl_seconds"))
        raw_ttl_hrs = _strategy_number(data.get("ttl_hours"))
        if raw_ttl_sec is not None and raw_ttl_sec > 0:
            ttl_sec = min(raw_ttl_sec, _MACRO_STRATEGY_MAX_TTL_HOURS * 3600.0)
        elif raw_ttl_hrs is not None and raw_ttl_hrs > 0:
            ttl_sec = min(raw_ttl_hrs, _MACRO_STRATEGY_MAX_TTL_HOURS) * 3600.0

        base_ts: float | None = None
        for ts_key in ("updated_at", "applied_at", "stored_at", "created_at"):
            cand = _parse_strategy_timestamp(data.get(ts_key))
            if cand is not None:
                base_ts = cand
                break
        if base_ts is not None:
            eff_ttl = ttl_sec if ttl_sec is not None else _MACRO_STRATEGY_DEFAULT_TTL_HOURS * 3600.0
            if cur_now is not None and cur_now > base_ts + eff_ttl:
                return None
        else:
            raw_day = str(data.get("day") or "").strip()
            if raw_day and _STRATEGY_DATE_RE.fullmatch(raw_day):
                try:
                    day_start = (
                        datetime.fromisoformat(raw_day).replace(tzinfo=_STRATEGY_TZ).timestamp()
                    )
                except ValueError:
                    day_start = None
                if day_start is not None:
                    eff_ttl = (
                        ttl_sec
                        if ttl_sec is not None
                        else _MACRO_STRATEGY_DEFAULT_TTL_HOURS * 3600.0
                    )
                    if cur_now is not None and cur_now > day_start + eff_ttl:
                        return None

    title = _sanitize_strategy_text(data.get("title"), max_tokens=20, max_chars=48)
    objective = _sanitize_strategy_text(data.get("objective"), max_tokens=40, max_chars=100)
    steps: list[str] = []
    raw_steps = data.get("steps")
    if isinstance(raw_steps, list):
        for item in raw_steps:
            if len(steps) >= _MACRO_STRATEGY_MAX_STEPS:
                break
            clean_step = _sanitize_strategy_text(item, max_tokens=24, max_chars=56)
            if clean_step and clean_step not in steps:
                steps.append(clean_step)
    materials = _parse_strategy_materials(data.get("materials"))

    if not (title or objective or steps or materials):
        return None

    block: dict[str, Any] = {}
    if title:
        block["title"] = title
    if objective:
        block["objective"] = objective
    if steps:
        block["steps"] = steps
    if materials:
        block["materials"] = materials
    return data, block


__all__ = [
    "resolve_mc_strategy",
    "ADMIN_ONLY_VERBS",
    "ALL_DECISION_MODES",
    "ALL_GOAL_MODES",
    "BLOCK_TYPE_RE",
    "BRIDGE_FLAG_KEYS",
    "CHEST_MODES",
    "EFFORTFUL_VERBS",
    "EMPTY_EQUIPMENT",
    "EQUIPMENT_SLOTS",
    "FARM_MODES",
    "INTERACT_MODES",
    "INVENTORY_ENTRY_RE",
    "ITEM_ID_ALIASES",
    "ITEM_ID_RE",
    "ITEM_NAME_RE",
    "MACRO_PLANNER_VERBS",
    "MC_ALLOWED_DISPATCH_FIELDS",
    "MC_TACTICAL_DOWNGRADE_EVENTS",
    "MC_TERM_LABELS",
    "MC_THEME_RE",
    "MICRO_GAME_VERBS",
    "MINE_MODES",
    "NON_SNAPSHOT_KEYS",
    "OPTIONAL_EMPTY_STR_FIELDS",
    "OWNER_CHAT_VERBS",
    "PLAYER_ID_RE",
    "PROGRESSION_STAGE_LABELS",
    "PROGRESSION_STAGE_ORDER",
    "RARE_BLOCK_LABELS",
    "SHELTER_MODES",
    "SMELT_MODES",
    "SNAPSHOT_FIELD_KEYS",
    "STATUS_SYNC_KEYS",
    "UNCERTAIN_REASONS",
    "VALID_COMBAT_MODES",
    "VALID_REFLEX_MODES",
    "AcquireArgs",
    "AttackArgs",
    "BuildArgs",
    "ChatArgs",
    "ChestArgs",
    "ChestMode",
    "CombatMode",
    "ConnectArgs",
    "DecisionMode",
    "DisconnectArgs",
    "DropJunkArgs",
    "FarmArgs",
    "FarmMode",
    "FollowArgs",
    "GatherArgs",
    "GiveArgs",
    "GuardArgs",
    "HuntArgs",
    "ImportanceLevel",
    "InteractArgs",
    "InteractMode",
    "McNoArgs",
    "MineArgs",
    "MineMode",
    "MinecraftSnapshot",
    "PlaceArgs",
    "PositionArgs",
    "ShelterArgs",
    "ShelterMode",
    "SmeltArgs",
    "SmeltMode",
    "TextSanitizer",
    "TimeOfDay",
    "build_plan_dedupe_key",
    "clean_mc_chat_highlight",
    "clean_mc_text",
    "downgrade_tactical_importance",
    "enrich_mc_milestone_payload",
    "estimate_tokens",
    "fmt_num",
    "is_mc_build_inspiration_text",
    "is_mc_theme_text",
    "localize_mc_terms",
    "mc_args_json_schema",
    "normalize_dimension",
    "normalize_item_alias",
    "normalize_item_id",
    "normalize_pos",
    "sanitize_active_task",
    "sanitize_equipment",
    "sanitize_goal_artifacts",
    "sanitize_inventory_summary",
    "sanitize_mc_text",
    "sanitize_missing_materials",
    "sanitize_nearby_resources",
    "sanitize_reflex_modes",
    "sanitize_snapshot_dict",
    "sanitize_time_of_day",
    "scrub_mc_patterns",
    "serialize_pos",
    "strip_control_chars",
    "strip_leading_mc_prefix",
    "truncate_tokens",
]
