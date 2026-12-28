"""Local, receipt-based drives, a shared social battery and audience-scoped discoveries."""

from __future__ import annotations

import html
import re
from collections.abc import Iterator
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, time, timedelta
from math import trunc
from sqlite3 import Row
from typing import Any
from zoneinfo import ZoneInfo

from .modules.base import sanitize_sensor_text
from .proactive_policy import hours_bounds

MC_ONLINE_TASKS = frozenset({"online", "companion"})
MC_WORK_TASKS = frozenset(
    {
        "goto",
        "explore",
        "mine",
        "gather",
        "follow",
        "craft",
        "smelt",
        "acquire",
        "hunt",
        "sleep",
        "chest",
        "place",
        "give",
        "shelter",
        "drop_junk",
        "attack",
        "farm",
        "interact",
        "guard",
        "evade",
        "observe",
        "look_signs",
    }
)
MC_TASKS = MC_WORK_TASKS | MC_ONLINE_TASKS
MC_DAY_REST_EXIT_GRACE_SECONDS = 45.0
NEWS_TTL = 48 * 3600
MC_ROUTINE_NEWS_TTL = 6 * 3600
_MC_PROACTIVE_RE = re.compile(
    r"方块世界|minecraft|\bmc\b|原木|木头|木板|木棍|木镐|石镐|铁镐|钻石镐|木剑|石剑|铁剑|钻石剑|"
    r"挖矿|采矿|矿洞|工作台|熔炉|箱子|烤肉|苦力怕|骷髅|僵尸|末影人|蜘蛛|小木屋|掩体|出生点|重生点|"
    r"下界|地狱|末地|黑曜石|盾牌|水桶|铁甲|钻石甲|金甲|种植|烈焰棒|末影之眼",
    re.I,
)
_MC_TITLE_KEYWORDS: tuple[tuple[re.Pattern[str], re.Pattern[str]], ...] = (
    (re.compile(r"_log|_planks|\blog\b", re.I), re.compile(r"木头|原木|木板|砍树|砍了")),
    (re.compile(r"\bstick\b", re.I), re.compile(r"木棍")),
    (re.compile(r"pickaxe", re.I), re.compile(r"木镐|石镐|铁镐|钻石镐|镐")),
    (re.compile(r"sword", re.I), re.compile(r"木剑|石剑|铁剑|钻石剑|剑")),
    (re.compile(r"cobblestone|\bstone\b", re.I), re.compile(r"石头|圆石")),
    (re.compile(r"coal", re.I), re.compile(r"煤")),
    (re.compile(r"iron", re.I), re.compile(r"铁")),
    (re.compile(r"diamond", re.I), re.compile(r"钻")),
    (re.compile(r"furnace|熔炉", re.I), re.compile(r"熔炉")),
    (re.compile(r"crafting_table|工作台", re.I), re.compile(r"工作台")),
    (re.compile(r"chest|barrel|箱子", re.I), re.compile(r"箱子|木桶")),
    (re.compile(r"bread|wheat|hay_block", re.I), re.compile(r"面包|小麦|干草")),
    (
        re.compile(r"beef|pork|mutton|chicken|steak", re.I),
        re.compile(r"烤肉|牛排|猪排|羊肉|鸡肉|肉"),
    ),
    (re.compile(r"nether|the_nether|下界|地狱", re.I), re.compile(r"下界|地狱")),
    (re.compile(r"the_end|end_prep|end_boss|ender_dragon|末地", re.I), re.compile(r"末地|末影龙")),
    (re.compile(r"obsidian|黑曜石", re.I), re.compile(r"黑曜石")),
    (re.compile(r"shield|盾牌", re.I), re.compile(r"盾牌|盾")),
    (re.compile(r"water_bucket|bucket|水桶", re.I), re.compile(r"水桶")),
    (
        re.compile(r"iron_(?:helmet|chestplate|leggings|boots|armor)|铁甲|铁护甲|铁套", re.I),
        re.compile(r"铁甲|铁护甲|铁套"),
    ),
    (
        re.compile(r"diamond_(?:helmet|chestplate|leggings|boots|armor)|钻石甲|钻甲|钻石套", re.I),
        re.compile(r"钻石甲|钻甲|钻石套"),
    ),
    (
        re.compile(r"golden_(?:helmet|chestplate|leggings|boots|armor)|金甲|金靴|金护甲", re.I),
        re.compile(r"金甲|金靴|金护甲"),
    ),
    (re.compile(r"farm|seed|crop|plant|种植|种田|农田", re.I), re.compile(r"种植|种田|农田")),
    (re.compile(r"blaze_rod|blaze|烈焰棒", re.I), re.compile(r"烈焰棒|烈焰人")),
    (re.compile(r"ender_eye|eye_of_ender|末影之眼", re.I), re.compile(r"末影之眼")),
)
_URL_RE = re.compile(r"https?://\S+", re.I)
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_ASCII_TOKEN_RE = re.compile(r"[a-z0-9]+", re.I)
_INTEREST_SUFFIX_RE = re.compile(r"(?:…\[节选\]|\[节选\]|…|\.{2,}|\s)+$")
_EDGE_ZH_PARTICLES = "的了着过吗呢啊吧呀哦哇嘛啦呗哈嗯诶哎喔"
_GENERIC_ZH_WORDS = frozenset(
    {
        "视频",
        "今天",
        "刚刚",
        "这个",
        "那个",
        "一个",
        "大家",
        "什么",
        "觉得",
        "不错",
        "好玩",
        "真的",
        "一下",
        "还是",
        "可以",
        "推荐",
        "最近",
        "看到",
        "刷到",
        "哈哈",
        "哈哈哈",
        "哈哈哈哈",
        "呵呵",
        "嘿嘿",
        "呜呜",
        "刚才",
        "现在",
        "昨天",
        "明天",
        "每日",
        "每天",
        "时候",
        "时间",
        "之前",
        "之后",
        "以前",
        "以后",
        "已经",
        "一直",
        "正在",
        "终于",
        "突然",
        "其实",
        "本来",
        "原来",
        "居然",
        "竟然",
        "确实",
        "就是",
        "然后",
        "接着",
        "但是",
        "不过",
        "因为",
        "所以",
        "如果",
        "虽然",
        "而且",
        "或者",
        "关于",
        "如何",
        "怎么",
        "为什么",
        "多少",
        "一些",
        "一点",
        "一次",
        "这样",
        "那样",
        "这么",
        "那么",
        "非常",
        "特别",
        "超级",
        "有点",
        "好看",
        "好听",
        "有趣",
        "厉害",
        "离谱",
        "震惊",
        "太棒",
        "超赞",
        "绝了",
        "笑死",
        "泪目",
        "感觉",
        "以为",
        "好像",
        "应该",
        "可能",
        "大概",
        "需要",
        "想要",
        "喜欢",
        "知道",
        "明白",
        "理解",
        "发现",
        "希望",
        "准备",
        "打算",
        "开始",
        "结束",
        "完成",
        "继续",
        "不是",
        "没有",
        "不要",
        "不能",
        "不会",
        "自己",
        "我们",
        "你们",
        "他们",
        "别人",
        "这里",
        "那里",
        "哪里",
        "东西",
        "事情",
        "问题",
        "地方",
        "内容",
        "方式",
        "方法",
        "过程",
        "结果",
        "原因",
        "意思",
        "情况",
        "状态",
        "日常",
        "记录",
        "分享",
        "搬运",
        "转载",
        "合集",
        "系列",
        "最新",
        "更新",
        "完整",
        "完整版",
        "官方",
        "中字",
        "熟肉",
        "生肉",
        "原版",
        "高清",
        "蓝光",
        "教程",
        "攻略",
        "测评",
        "评测",
        "盘点",
        "解说",
        "实况",
        "直播",
        "回放",
        "录播",
        "切片",
        "打卡",
        "开箱",
        "试玩",
        "体验",
        "展示",
        "介绍",
        "科普",
        "安利",
        "必看",
        "全网",
        "爆火",
        "来了",
        "动画",
        "番剧",
        "音乐",
        "歌曲",
        "翻唱",
        "听到",
        "聊到",
        "说到",
        "提到",
        "遇到",
        "碰到",
    }
)
_GENERIC_ZH_RE = re.compile(
    "|".join(re.escape(word) for word in sorted(_GENERIC_ZH_WORDS, key=len, reverse=True))
)
_GENERIC_EN_WORDS = frozenset(
    {
        "video",
        "videos",
        "music",
        "audio",
        "song",
        "songs",
        "cover",
        "remix",
        "official",
        "live",
        "vlog",
        "news",
        "test",
        "demo",
        "game",
        "games",
        "play",
        "show",
        "time",
        "good",
        "best",
        "nice",
        "very",
        "just",
        "this",
        "that",
        "with",
        "from",
        "have",
        "been",
        "what",
        "when",
        "where",
        "here",
        "there",
        "haha",
        "hehe",
        "hello",
        "world",
        "today",
        "about",
        "after",
        "again",
        "every",
        "first",
        "final",
        "great",
        "happy",
        "funny",
        "daily",
        "share",
        "watch",
        "movie",
        "anime",
        "study",
        "learn",
        "check",
        "start",
        "still",
        "never",
        "maybe",
        "might",
        "could",
        "would",
        "should",
        "other",
        "which",
        "while",
        "their",
        "these",
        "those",
        "super",
        "really",
        "please",
        "thanks",
        "thank",
        "think",
        "people",
        "thing",
        "story",
        "guide",
        "review",
        "update",
        "channel",
        "episode",
        "shorts",
        "part",
        "full",
        "bilibili",
        "youtube",
        "1080p",
        "2160p",
        "4k60",
    }
)


def _clean_zh_spans(text: str, *, max_len: int = 64) -> list[str]:
    cleaned = _URL_RE.sub(" ", str(text or ""))
    spans: list[str] = []
    for run in _CJK_RUN_RE.findall(cleaned):
        stripped = _GENERIC_ZH_RE.sub(" ", run)
        for piece in stripped.split():
            piece = piece.strip(_EDGE_ZH_PARTICLES)
            if len(piece) >= 2 and piece not in _GENERIC_ZH_WORDS:
                spans.append(piece[:max_len])
    return spans


def _extract_non_mc_title_features(title: str) -> tuple[list[str], list[str]]:
    zh_spans = _clean_zh_spans(title, max_len=64)
    cleaned_low = _URL_RE.sub(" ", str(title or "")).lower()
    ascii_tokens: list[str] = []
    seen: set[str] = set()
    for tok in _ASCII_TOKEN_RE.findall(cleaned_low):
        if (
            len(tok) >= 4
            and tok not in seen
            and tok not in _GENERIC_EN_WORDS
            and any("a" <= ch <= "z" for ch in tok)
        ):
            seen.add(tok)
            ascii_tokens.append(tok)
    return zh_spans, ascii_tokens


INTEREST_TTL = 9000
SOCIAL_LOW = 30
CHAT_SOCIAL_COST = 1.25
OWNER_CHAT_SOCIAL_COST = 0.0
CHAT_ENERGY_COST = 0.2
CHAT_BOREDOM_DELTA = -2
OWNER_CHAT_BOREDOM_DELTA = -3
ENGAGEMENT_SOCIAL_RECOVERY = 3.0
MAX_ENGAGEMENT_SOCIAL_RECOVERY = 6.0
AWAKE_SECONDS_PER_POINT = 600
REST_SECONDS_PER_POINT = 120
HOURLY_RATES = {
    "sleep": (15, -4),
    "day_rest": (10, -4),  # Energy uses piecewise DAY_REST_ENERGY_SEGMENTS; tail is 10/hr.
    "idle": (-2, 24),
    "mc_work": (-8, -6),
    "mc_play": (-4, -10),
}
DAY_REST_ENERGY_SEGMENTS: tuple[tuple[int, int | None, float], ...] = (
    (0, 600, 60.0),  # 0–10 min: 1 pt / 1 min
    (600, 1800, 30.0),  # 10–30 min: 1 pt / 2 min
    (1800, None, 10.0),  # > 30 min: 1 pt / 6 min
)
MAX_DAY_REST_MINUTES = 90
MAX_DAY_REST_PER_DAY = 2
DAY_REST_COOLDOWN_SECONDS = 3 * 3600
DAY_REST_PRE_SLEEP_MINUTES = 120
NON_MILESTONE_MC_ACTIONS = frozenset(
    {
        "chat",
        "observe",
        "goto",
        "follow",
        "shelter",
        "chest",
        "place",
        "drop_junk",
        "farm",
        "interact",
        "evade",
        "sleep",
        "give",
    }
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS world_rhythm (
 id INTEGER PRIMARY KEY CHECK(id=1), settled REAL NOT NULL, energy_fraction REAL DEFAULT 0,
 boredom_fraction REAL DEFAULT 0, tired INTEGER DEFAULT 0, mc_task TEXT DEFAULT '',
 mc_until REAL DEFAULT 0, mc_seen REAL DEFAULT 0, mood_until REAL DEFAULT 0,
 bili_until REAL DEFAULT 0, last_owner_at REAL DEFAULT 0,
 interest_topic TEXT DEFAULT '', interest_until REAL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS world_day_rest (
 id INTEGER PRIMARY KEY CHECK(id=1), started REAL NOT NULL, ends REAL NOT NULL,
 source TEXT NOT NULL, day_key TEXT DEFAULT '', day_count INTEGER DEFAULT 0
);
INSERT OR IGNORE INTO world_day_rest(id,started,ends,source) VALUES (1,0,0,'');
CREATE TABLE IF NOT EXISTS world_changes (
 receipt TEXT PRIMARY KEY, at REAL NOT NULL, reason TEXT NOT NULL, energy_before REAL,
 energy_after REAL, boredom_before INTEGER, boredom_after INTEGER,
 audience_label TEXT, social_before REAL, social_after REAL, seconds REAL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS world_changes_at ON world_changes(at);
CREATE TABLE IF NOT EXISTS world_social (
 scope TEXT PRIMARY KEY, label TEXT NOT NULL, charge REAL NOT NULL, at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS world_social_battery (
 id INTEGER PRIMARY KEY CHECK(id=1), charge REAL NOT NULL CHECK(charge BETWEEN 0 AND 100),
 last_reply_at REAL, active_turns INTEGER NOT NULL DEFAULT 0 CHECK(active_turns>=0)
);
CREATE TABLE IF NOT EXISTS world_news (
 event_id TEXT PRIMARY KEY, at REAL NOT NULL, expires REAL NOT NULL, audience TEXT NOT NULL,
 source TEXT NOT NULL, ref TEXT NOT NULL, title TEXT NOT NULL, shared_at REAL, intent_id TEXT
);
CREATE INDEX IF NOT EXISTS world_news_available ON world_news(audience,shared_at,expires);
CREATE INDEX IF NOT EXISTS world_news_expires ON world_news(expires);
CREATE TRIGGER IF NOT EXISTS world_snapshot_fields
AFTER UPDATE OF current_module,focus_level,mood,energy,boredom,last_proactive_at,updated_at
ON world_state BEGIN
 UPDATE world_state SET snapshot_json=json_set(snapshot_json,
  '$.current_module',NEW.current_module,'$.focus_level',NEW.focus_level,'$.mood',NEW.mood,
  '$.energy',NEW.energy,'$.boredom',NEW.boredom,'$.updated_at',NEW.updated_at,
  '$.last_proactive_at',NEW.last_proactive_at) WHERE singleton=1;
END;
"""


def bounded(value):
    return min(100.0, max(0.0, value))


def energy_parts(points, remainder, delta):
    """Apply whole tenths immediately and carry sub-tenth timed work between ticks."""
    total = bounded(points + remainder + delta)
    if total in (0, 100):
        return total, 0.0
    tenths = trunc(round(delta * 10, 8))
    pending = (remainder + delta) * 10 - tenths
    visible = round(points + (tenths + trunc(round(pending, 8))) / 10, 1)
    return visible, round(total - visible, 12)


def day_rest_energy_delta(started: float, left: float, right: float) -> float:
    """Integrate piecewise daytime nap energy recovery over [left, right] since nap start."""
    if right <= left:
        return 0.0
    t0 = max(0.0, left - started)
    t1 = max(t0, right - started)
    delta = 0.0
    for seg_start, seg_end, hourly_rate in DAY_REST_ENERGY_SEGMENTS:
        lo = max(t0, seg_start)
        hi = t1 if seg_end is None else min(t1, seg_end)
        if hi > lo:
            delta += (hi - lo) * hourly_rate / 3600.0
    return delta


class WorldExperience:
    def __init__(self, world):
        self.world = world
        self.store = world.store
        self.s = world.settings
        self.ready = False
        self.zone = ZoneInfo(self.s.bot_timezone)
        self._mc_day_rest_exit_pending = False
        self._mc_day_rest_exit_grace_until = 0.0
        self._singing = self._speaking = 0

    @contextmanager
    def audio_delivery(self, *, is_song: bool) -> Iterator[None]:
        """Track overlapping live sends in memory, never their content or recipients."""
        if is_song:
            self._singing += 1
        else:
            self._speaking += 1
        try:
            yield
        finally:
            if is_song:
                self._singing -= 1
            else:
                self._speaking -= 1

    @property
    def audio_activity(self) -> str | None:
        return "singing" if self._singing else "voice" if self._speaking else None

    async def initialize_tx(self, now):
        cols = {row[1] for row in await self.store.all("PRAGMA table_info(world_rhythm)")}
        added_owner = False
        if cols:
            if "last_owner_at" not in cols:
                await self.store.db.execute(
                    "ALTER TABLE world_rhythm ADD COLUMN last_owner_at REAL DEFAULT 0"
                )
                added_owner = True
            if "interest_topic" not in cols:
                await self.store.db.execute(
                    "ALTER TABLE world_rhythm ADD COLUMN interest_topic TEXT DEFAULT ''"
                )
            if "interest_until" not in cols:
                await self.store.db.execute(
                    "ALTER TABLE world_rhythm ADD COLUMN interest_until REAL DEFAULT 0"
                )
        rest_cols = {row[1] for row in await self.store.all("PRAGMA table_info(world_day_rest)")}
        if rest_cols:
            if "day_key" not in rest_cols:
                await self.store.db.execute(
                    "ALTER TABLE world_day_rest ADD COLUMN day_key TEXT DEFAULT ''"
                )
            if "day_count" not in rest_cols:
                await self.store.db.execute(
                    "ALTER TABLE world_day_rest ADD COLUMN day_count INTEGER DEFAULT 0"
                )
        first = await self.store.db.execute(
            "INSERT OR IGNORE INTO world_rhythm(id,settled,tired) "
            "SELECT 1,?,energy<30 FROM world_state WHERE singleton=1",
            (now,),
        )
        if not await self.store.one("SELECT 1 FROM world_social_battery WHERE id=1"):
            # Carry forward the last active wallet at the existing world-clock checkpoint.
            legacy = await self.store.one(
                "SELECT charge,at FROM world_social ORDER BY at DESC,scope LIMIT 1"
            )
            rhythm = await self.store.one("SELECT settled FROM world_rhythm WHERE id=1")
            charge = (
                bounded(
                    legacy["charge"] + max(0, rhythm[0] - legacy["at"]) / AWAKE_SECONDS_PER_POINT
                )
                if legacy
                else 100.0
            )
            await self.store.db.execute(
                "INSERT INTO world_social_battery(id,charge,last_reply_at) VALUES (1,?,?)",
                (charge, legacy["at"] if legacy else None),
            )
            # Older databases stored only whole energy points plus a signed remainder.
            row = await self._values()
            visible, remainder = energy_parts(row["energy"], 0, row["energy_fraction"])
            await self.store.db.execute(
                "UPDATE world_state SET energy=? WHERE singleton=1", (visible,)
            )
            await self.store.db.execute(
                "UPDATE world_rhythm SET energy_fraction=?,"
                "tired=(? < 30 OR (tired AND ? < 45)) WHERE id=1",
                (remainder, visible, visible),
            )
        if first.rowcount or added_owner:
            await self.store.db.execute(
                "UPDATE world_rhythm SET last_owner_at=COALESCE("
                "(SELECT last_reply_at FROM world_social_battery WHERE id=1), ?) "
                "WHERE id=1 AND (last_owner_at IS NULL OR last_owner_at<=0)",
                (now,),
            )
        if first.rowcount:
            await self.store.db.execute(
                "INSERT INTO world_changes(receipt,at,reason,energy_before,energy_after,"
                "boredom_before,boredom_after) SELECT 'initial',?,'baseline',energy,energy,"
                "boredom,boredom FROM world_state WHERE singleton=1",
                (now,),
            )
            # Legacy snapshots combined planned activity and actual focus.
            await self.store.db.execute(
                "UPDATE world_state SET current_module='idle',focus_level='LOW' WHERE singleton=1"
            )

        elif not self.ready:
            # End a pre-upgrade forced nap at startup. Account for the time already spent asleep.
            await self.store.db.execute(
                "UPDATE world_day_rest SET ends=MAX(started,?) "
                "WHERE source='low_energy' AND ends>?",
                (now, now),
            )
            # The last checkpoint ends any interrupted turn. Downtime is idle time.
            await self.store.db.execute("UPDATE world_social_battery SET active_turns=0 WHERE id=1")
            await self.advance_tx(now)
            row = await self._values()
            self._mc_day_rest_exit_pending = False
            self._mc_day_rest_exit_grace_until = 0.0
            if row["mc_task"]:
                await self._release_mc_tx(now)
            if row["bili_until"]:
                await self.finish_read_tx()

    def periods(self, start, end, row):
        """Split actual elapsed time at sleep, nap and confirmed work boundaries."""
        rest = self.store.runtime.rest_hours
        cuts = {start, end}
        cuts.update(
            row[key]
            for key in ("mc_until", "bili_until", "started", "ends")
            if start < row[key] < end
        )
        day = datetime.fromtimestamp(start, self.zone).date()
        last = datetime.fromtimestamp(end, self.zone).date()
        minutes = hours_bounds(rest.rest_hours) if rest.enabled else ()
        while day <= last:
            midnight = datetime.combine(day, time.min, self.zone)
            for m in minutes:
                point = (midnight + timedelta(minutes=m)).timestamp()
                if start < point < end:
                    cuts.add(point)
            day += timedelta(days=1)
        points = sorted(cuts)
        for left, right in zip(points, points[1:], strict=False):
            kind = (
                ("mc_play" if row["mc_task"] in MC_ONLINE_TASKS else "mc_work")
                if left < row["mc_until"]
                else "bili_read"
                if left < row["bili_until"]
                else "sleep"
                if rest.active(datetime.fromtimestamp(left, self.zone))
                else "day_rest"
                if rest.day_rest_enabled and row["started"] <= left < row["ends"]
                else "idle"
            )
            yield kind, left, right

    async def vitals_tx(self, now: float) -> tuple[Row | None, float | None]:
        """Read under the caller's lock without settling time, waking or changing drives."""
        row = await self._values() if self.ready else None
        return row, round(self._charge_at(row, now), 1) if row else None

    async def _values(self):
        return await self.store.one(
            "SELECT r.*,w.current_module,w.energy,w.boredom,w.focus_level,w.mood,"
            "d.started,d.ends,d.source,"
            "d.day_key,d.day_count,s.charge,s.last_reply_at,s.active_turns "
            "FROM world_rhythm r JOIN world_state w ON w.singleton=r.id "
            "JOIN world_day_rest d ON d.id=r.id "
            "JOIN world_social_battery s ON s.id=r.id WHERE r.id=1"
        )

    async def _change_tx(
        self, receipt, now, reason, energy_delta=0, boredom_delta=0, *, seconds=0, social=None
    ):
        row = await self._values()
        next_energy, remainder = energy_parts(row["energy"], row["energy_fraction"], energy_delta)
        boredom = bounded(row["boredom"] + row["boredom_fraction"] + boredom_delta)
        next_boredom = round(boredom)
        if receipt or (next_energy, next_boredom) != (row["energy"], row["boredom"]):
            inserted = await self.store.db.execute(
                "INSERT OR IGNORE INTO world_changes VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    receipt or f"time:{now}:{reason}",
                    now,
                    reason,
                    row["energy"],
                    next_energy,
                    row["boredom"],
                    next_boredom,
                    *(social or (None, None, None)),
                    seconds,
                ),
            )
            if not inserted.rowcount:
                return False
        await self.store.db.execute(
            "UPDATE world_rhythm SET energy_fraction=?,boredom_fraction=?,tired=? WHERE id=1",
            (
                remainder,
                boredom - next_boredom,
                next_energy < 30 or (row["tired"] and next_energy < 45),
            ),
        )
        if (next_energy, next_boredom) != (row["energy"], row["boredom"]):
            await self.store.db.execute(
                "UPDATE world_state SET "
                "energy=?,boredom=?,updated_at=MAX(updated_at,?) WHERE singleton=1",
                (next_energy, next_boredom, now),
            )
        return True

    async def advance_tx(self, now):
        row = await self._values()
        start = row["settled"]
        if now < start:
            return
        charge = row["charge"]
        for reason, left, right in self.periods(start, now, row):
            seconds = right - left
            if not row["active_turns"]:
                charge = self._recharge(charge, reason, seconds)
            if reason == "bili_read":
                continue  # Debit reading time only on a confirmed learning receipt.
            energy_rate, boredom_rate = HOURLY_RATES[reason]
            energy_delta = (
                day_rest_energy_delta(row["started"], left, right)
                if reason == "day_rest"
                else energy_rate * seconds / 3600
            )
            boredom_delta = boredom_rate * seconds / 3600
            await self._change_tx(None, right, reason, energy_delta, boredom_delta, seconds=seconds)
        await self.store.db.execute("UPDATE world_rhythm SET settled=? WHERE id=1", (now,))
        if charge != row["charge"]:
            await self.store.db.execute(
                "UPDATE world_social_battery SET charge=? WHERE id=1", (charge,)
            )
        sleep = self.store.runtime.is_resting(now)
        napping = (
            self.store.runtime.rest_hours.day_rest_enabled and row["started"] <= now < row["ends"]
        )
        if not napping:
            self._mc_day_rest_exit_pending = False
        if (
            row["mc_task"]
            and now >= row["mc_until"]
            and not (self._mc_day_rest_exit_pending and napping)
        ):
            await self._release_mc_tx(now)
        if sleep or napping or row["mood_until"] <= now or row["mood"] in {"sleeping", "resting"}:
            mood = "sleeping" if sleep else "resting" if napping else "calm"
            await self.store.db.execute(
                "UPDATE world_state SET mood=? WHERE singleton=1 AND "
                "current_module='idle' AND mood!=?",
                (mood, mood),
            )

    async def advance(self, now):
        if not self.ready:
            return
        async with self.store.transaction():
            await self.advance_tx(now)
        await self.world.refresh()

    def _day_rest_usage(self, row, now: float) -> tuple[str, int, int]:
        today_iso = datetime.fromtimestamp(now, self.zone).date().isoformat()
        count_today = int(row["day_count"] or 0) if (row["day_key"] or "") == today_iso else 0
        cooldown_remaining = 0
        if row["source"] == "planner" and row["ends"] > 0 and row["ends"] <= now:
            elapsed = now - row["ends"]
            if 0 <= elapsed < DAY_REST_COOLDOWN_SECONDS:
                cooldown_remaining = int(DAY_REST_COOLDOWN_SECONDS - elapsed)
        return today_iso, count_today, cooldown_remaining

    def _near_bedtime_for_day_rest(self, now: float) -> bool:
        if DAY_REST_PRE_SLEEP_MINUTES <= 0:
            return False
        rest = self.store.runtime.rest_hours
        if not rest.enabled:
            return False
        local_dt = datetime.fromtimestamp(now, self.zone)
        if rest.active(local_dt):
            return True
        sleep_min, _ = hours_bounds(rest.rest_hours)
        cur_min = local_dt.hour * 60 + local_dt.minute
        mins_until_sleep = (sleep_min - cur_min) % 1440
        return 0 < mins_until_sleep <= DAY_REST_PRE_SLEEP_MINUTES

    async def _can_rest_tx(self, row, now, *, allow_release_mc: bool = False):
        mc_blocking = (not allow_release_mc) and row["mc_until"] > now
        focus_blocking = row["focus_level"] == "HIGH" and not (
            allow_release_mc and row["current_module"] == "minecraft"
        )
        if (
            now < row["settled"]
            or row["started"] <= now < row["ends"]
            or mc_blocking
            or row["bili_until"] > now
            or focus_blocking
            or not self.store.runtime.rest_hours.day_rest_enabled
            or self.store.runtime.is_resting(now)
            or self._near_bedtime_for_day_rest(now)
        ):
            return False
        _, count_today, cooldown_sec = self._day_rest_usage(row, now)
        if count_today >= MAX_DAY_REST_PER_DAY or cooldown_sec > 0:
            return False
        return not await self.store.one(
            "SELECT 1 FROM scheduled_intents WHERE status='executing' AND expire_at>? LIMIT 1",
            (now,),
        )

    async def start_day_rest_tx(self, now, until, *, release_mc: bool = False):
        """The caller owns the transaction and has bounded the nap to the active window."""
        await self.advance_tx(now)
        row = await self._values()
        if until <= now or not await self._can_rest_tx(row, now, allow_release_mc=release_mc):
            return False
        mc_active = bool(
            row["mc_task"] or row["mc_until"] > now or row["current_module"] == "minecraft"
        )
        if release_mc and mc_active:
            # Defer releasing MC state until exit_active_session succeeds so transient exit
            # failures never strand MC online while DB reports idle; guard against in-flight
            # heartbeats killing this freshly committed nap.
            self._mc_day_rest_exit_pending = True
            self._mc_day_rest_exit_grace_until = max(
                self._mc_day_rest_exit_grace_until, now + MC_DAY_REST_EXIT_GRACE_SECONDS
            )
        today_iso, count_today, _ = self._day_rest_usage(row, now)
        await self.store.db.execute(
            "UPDATE world_day_rest SET started=?,ends=?,source='planner',day_key=?,day_count=? "
            "WHERE id=1",
            (now, until, today_iso, count_today + 1),
        )
        await self.store.db.execute(
            "UPDATE world_state SET mood='resting' WHERE singleton=1 AND current_module='idle'"
        )
        return True

    async def release_mc_after_day_rest_exit(self, now: float, *, succeeded: bool) -> None:
        """Finalize or retain MC active state after attempting day_rest session exit."""
        grace_base = max(float(now), float(self.world.clock()))
        if succeeded:
            async with self.store.transaction():
                await self._release_mc_tx(now)
            self._mc_day_rest_exit_pending = False
            self._mc_day_rest_exit_grace_until = max(
                self._mc_day_rest_exit_grace_until, grace_base + MC_DAY_REST_EXIT_GRACE_SECONDS
            )
        else:
            self._mc_day_rest_exit_pending = True
            self._mc_day_rest_exit_grace_until = max(
                self._mc_day_rest_exit_grace_until, grace_base + MC_DAY_REST_EXIT_GRACE_SECONDS
            )
        await self.world.refresh()

    async def end_day_rest_tx(self, now):
        await self.store.db.execute(
            "UPDATE world_day_rest SET ends=? WHERE id=1 AND started<=? AND ends>?", (now, now, now)
        )

    async def finish_read_tx(self):
        await self.store.db.execute("UPDATE world_rhythm SET bili_until=0 WHERE id=1")

    async def bili_reading(self, active, now):
        async with self.store.transaction():
            await self.advance_tx(now)
            if active:
                await self.end_day_rest_tx(now)
            await self.store.db.execute(
                "UPDATE world_rhythm SET bili_until=? WHERE id=1", (now + 3600 if active else 0,)
            )
        await self.world.refresh()

    async def _release_mc_tx(self, now: float | None = None):
        await self.store.db.execute("UPDATE world_rhythm SET mc_task='',mc_until=0 WHERE id=1")
        mood = "calm"
        if now is not None:
            if self.store.runtime.is_resting(now):
                mood = "sleeping"
            else:
                drow = await self.store.one("SELECT started,ends FROM world_day_rest WHERE id=1")
                if (
                    drow is not None
                    and self.store.runtime.rest_hours.day_rest_enabled
                    and drow["started"] <= now < drow["ends"]
                ):
                    mood = "resting"
        await self.store.db.execute(
            "UPDATE world_state SET current_module='idle',focus_level='LOW',mood=? "
            "WHERE singleton=1 AND current_module='minecraft' "
            "AND focus_level IN ('HIGH','MEDIUM')",
            (mood,),
        )

    async def mc_snapshot(self, task, observed, *, disconnected=False):
        now = self.world.clock()
        async with self.store.transaction():
            row = await self._values()
            observed = min(observed, now)
            if not disconnected and observed < row["mc_seen"]:
                return
            await self.store.db.execute("UPDATE world_rhythm SET mc_seen=? WHERE id=1", (observed,))
            task = str(task or "").strip().lower()
            if not task and not row["mc_task"] and not disconnected:
                return
            in_day_rest = (
                self.store.runtime.rest_hours.day_rest_enabled
                and row["started"] <= now < row["ends"]
            )
            if not in_day_rest:
                self._mc_day_rest_exit_pending = False
            active_heartbeat = (not disconnected) and (task in MC_TASKS) and (observed + 40 > now)
            if active_heartbeat and in_day_rest:
                if self._mc_day_rest_exit_pending:
                    # Keep MC marked active while day_rest disconnect is in flight or retrying,
                    # without cancelling the freshly committed nap.
                    await self.advance_tx(now)
                    focus = "MEDIUM" if task in MC_ONLINE_TASKS else "HIGH"
                    mood = "playful" if task in MC_ONLINE_TASKS else "focused"
                    await self.store.db.execute(
                        "UPDATE world_rhythm SET mc_task=?,mc_until=? WHERE id=1",
                        (task, observed + 40),
                    )
                    await self.store.db.execute(
                        "UPDATE world_state SET "
                        "current_module='minecraft',focus_level=?,mood=?,"
                        "updated_at=? WHERE singleton=1",
                        (focus, mood, now),
                    )
                elif now < self._mc_day_rest_exit_grace_until:
                    return
                else:
                    self._mc_day_rest_exit_grace_until = 0.0
                    await self.advance_tx(now)
                    await self.end_day_rest_tx(now)
                    focus = "MEDIUM" if task in MC_ONLINE_TASKS else "HIGH"
                    mood = "playful" if task in MC_ONLINE_TASKS else "focused"
                    await self.store.db.execute(
                        "UPDATE world_rhythm SET mc_task=?,mc_until=? WHERE id=1",
                        (task, observed + 40),
                    )
                    await self.store.db.execute(
                        "UPDATE world_state SET "
                        "current_module='minecraft',focus_level=?,mood=?,"
                        "updated_at=? WHERE singleton=1",
                        (focus, mood, now),
                    )
            else:
                await self.advance_tx(now)
                if task in MC_ONLINE_TASKS and observed + 40 > now and not disconnected:
                    self._mc_day_rest_exit_grace_until = 0.0
                    await self.end_day_rest_tx(now)
                    await self.store.db.execute(
                        "UPDATE world_rhythm SET mc_task=?,mc_until=? WHERE id=1",
                        (task, observed + 40),
                    )
                    await self.store.db.execute(
                        "UPDATE world_state SET "
                        "current_module='minecraft',focus_level='MEDIUM',mood='playful',"
                        "updated_at=? WHERE singleton=1",
                        (now,),
                    )
                elif task in MC_TASKS and observed + 40 > now and not disconnected:
                    self._mc_day_rest_exit_grace_until = 0.0
                    await self.end_day_rest_tx(now)
                    await self.store.db.execute(
                        "UPDATE world_rhythm SET mc_task=?,mc_until=? WHERE id=1",
                        (task, observed + 40),
                    )
                    await self.store.db.execute(
                        "UPDATE world_state SET "
                        "current_module='minecraft',focus_level='HIGH',mood='focused',"
                        "updated_at=? WHERE singleton=1",
                        (now,),
                    )
                elif row["mc_task"] or disconnected:
                    self._mc_day_rest_exit_pending = False
                    await self._release_mc_tx(now)
        await self.world.refresh()

    async def event_tx(self, event):
        data = event.payload
        video = data.get("activity_kind") == "video_learning" or (
            event.source_module,
            event.event_type,
        ) == ("bilibili_surf", "bili_video_watched")
        mc = event.source_module == "minecraft" and event.event_type in {
            "mc_goal_completed",
            "mc_rare_find",
            "mc_progression_milestone",
        }
        if not (video or mc):
            return
        if (
            mc
            and event.event_type == "mc_goal_completed"
            and str(data.get("action_type") or "").strip().lower() in NON_MILESTONE_MC_ACTIONS
        ):
            return
        now = event.created_at
        await self.advance_tx(now)
        seconds = max(0, min(3600, float(data.get("learning_seconds") or 0))) if video else 0
        reason = "video_learned" if video else event.event_type
        if not await self._change_tx(
            "event:" + event.id,
            now,
            reason,
            -2 - seconds / 300 if video else 0,
            -7 - seconds / 600 if video else -6,
            seconds=seconds,
        ):
            return
        await self.store.db.execute(
            "UPDATE world_state SET mood=? WHERE singleton=1 AND focus_level!='HIGH'",
            ("curious" if video else "pleased",),
        )
        await self.store.db.execute(
            "UPDATE world_rhythm SET mood_until=? WHERE id=1", (now + 3600,)
        )
        private = bool(data.get("private_first"))
        audience = data.get("audience", "") if private else ""
        if not private:
            raw_topic = str(
                data.get("title")
                or data.get("summary")
                or data.get("patrol_summary")
                or data.get("block")
                or data.get("stage")
                or ""
            )
            topic = sanitize_sensor_text(raw_topic, self.s, max_tokens=20)
            if topic:
                await self.store.db.execute(
                    "UPDATE world_rhythm SET interest_topic=?,interest_until=? WHERE id=1",
                    (topic, now + INTEREST_TTL),
                )
        if private and not audience:
            return
        title = (
            ""
            if private
            else str(
                data.get("title")
                or data.get("summary")
                or data.get("patrol_summary")
                or data.get("block")
                or data.get("stage")
                or ""
            )[:100]
        )
        news_ttl = MC_ROUTINE_NEWS_TTL if event.event_type == "mc_goal_completed" else NEWS_TTL
        await self.store.db.execute(
            "INSERT OR IGNORE INTO world_news(event_id,at,expires,audience,source,ref,title) "
            "VALUES (?,?,?,?,?,?,?)",
            (
                event.id,
                now,
                now + news_ttl,
                audience,
                event.source_module,
                str(data.get("bvid") or ""),
                title,
            ),
        )

    def audience(self, message):
        from .world_state import private_event_audience

        return (
            private_event_audience(
                self.s, message.user_id, platform=message.platform, bot_id=message.bot_id
            )
            if (
                message.kind == "private"
                and message.user_id == message.conversation_id
                and (message.platform != "onebot" or message.bot_id == self.s.onebot_self_id)
            )
            else ""
        )

    @staticmethod
    def _recharge(charge, kind, seconds):
        interval = (
            REST_SECONDS_PER_POINT if kind in {"sleep", "day_rest"} else AWAKE_SECONDS_PER_POINT
        )
        return bounded(charge + seconds / interval)

    def _charge_at(self, row, now):
        charge = row["charge"]
        if charge < 100 and not row["active_turns"] and now > row["settled"]:
            for kind, start, end in self.periods(row["settled"], now, row):
                charge = self._recharge(charge, kind, end - start)
        return charge

    @asynccontextmanager
    async def chatting(self):
        """Exclude the union of live reply intervals from recharge, across all sessions."""
        if not self.ready:
            yield
            return
        async with self.store.transaction():
            await self.advance_tx(self.world.clock())
            await self.store.db.execute(
                "UPDATE world_social_battery SET active_turns=active_turns+1 WHERE id=1"
            )
        try:
            yield
        finally:
            async with self.store.transaction():
                await self.advance_tx(self.world.clock())
                await self.store.db.execute(
                    "UPDATE world_social_battery SET active_turns=active_turns-1 WHERE id=1"
                )
            await self.world.refresh()

    async def battery(self, message, now):
        """The platform gate may supply its target, but the balance belongs to the bot."""
        if not self.ready:
            return 100
        async with self.store.lock:
            return self._charge_at(await self._values(), now)

    @staticmethod
    def _owner_longing(last_owner_at: float, now: float) -> int:
        if not last_owner_at or last_owner_at <= 0 or now - last_owner_at <= 7200:
            return 0
        hours_apart = (now - last_owner_at) / 3600.0
        return min(100, round((hours_apart - 2.0) * 10))

    def circadian_tag(self, now: float, *, energy: float = 80.0) -> str:
        local_dt = datetime.fromtimestamp(now, self.zone)
        rest = self.store.runtime.rest_hours
        if rest.enabled:
            if rest.active(local_dt):
                return "late_night_catch"
            sleep_min, wake_min = hours_bounds(rest.rest_hours)
            cur_min = local_dt.hour * 60 + local_dt.minute
            if 0 <= (cur_min - wake_min) % 1440 < 25:
                return "just_woke_up"
            if energy < 25 or 0 < (sleep_min - cur_min) % 1440 <= 30:
                return "bedtime_drowsy"
        return "bedtime_drowsy" if energy < 25 else ""

    async def touch_owner_tx(self, now: float) -> None:
        await self.store.db.execute(
            "UPDATE world_rhythm SET last_owner_at=MAX(COALESCE(last_owner_at,0),?) WHERE id=1",
            (now,),
        )

    async def touch_owner(self, now: float | None = None) -> None:
        if not self.ready:
            return
        ts = self.world.clock() if now is None else now
        async with self.store.transaction():
            await self.touch_owner_tx(ts)

    def _classify_message_owner(self, message) -> tuple[bool, bool]:
        if message is None:
            return False, False
        from .bot_server import is_persona_owner
        from .models import Message

        msg_obj = message
        if isinstance(message, dict):
            try:
                msg_obj = Message.model_validate(message)
            except Exception:
                return False, False
        if not isinstance(msg_obj, Message):
            return False, False
        owner_any = bool(is_persona_owner(msg_obj, self.s))
        owner_dm = bool(owner_any and msg_obj.kind == "private")
        return owner_any, owner_dm

    async def spend_chat_tx(self, reply, now, *, message=None):
        # Keep the original receipt namespace so replaying a pre-upgrade ACK is free.
        receipt = "qq:" + reply
        if await self.store.one("SELECT 1 FROM world_changes WHERE receipt=?", (receipt,)):
            return
        await self.advance_tx(now)
        owner_any, owner_dm = self._classify_message_owner(message)
        social_cost = OWNER_CHAT_SOCIAL_COST if owner_dm else CHAT_SOCIAL_COST
        boredom_delta = OWNER_CHAT_BOREDOM_DELTA if owner_dm else CHAT_BOREDOM_DELTA
        charge = (await self.store.one("SELECT charge FROM world_social_battery WHERE id=1"))[0]
        after = bounded(charge - social_cost)
        if await self._change_tx(
            receipt,
            now,
            "chat_delivered",
            -CHAT_ENERGY_COST,
            boredom_delta,
            social=(None, charge, after),
        ):
            await self.store.db.execute(
                "UPDATE world_social_battery SET charge=?,"
                "last_reply_at=MAX(COALESCE(last_reply_at,?),?) WHERE id=1",
                (after, now, now),
            )
            if owner_any:
                await self.touch_owner_tx(now)

    async def boost_from_engagement_tx(
        self,
        receipt_key: str,
        now: float,
        *,
        amount: float = ENGAGEMENT_SOCIAL_RECOVERY,
        audience_label: str | None = None,
    ) -> float:
        """Recover a capped small amount of social battery on warm share engagement (idempotent)."""
        key = str(receipt_key or "").strip()
        if not key:
            return 0.0
        delta = min(MAX_ENGAGEMENT_SOCIAL_RECOVERY, max(0.0, float(amount)))
        if delta <= 0.0:
            return 0.0
        receipt = key if key.startswith("engage:") else f"engage:{key}"
        if await self.store.one("SELECT 1 FROM world_changes WHERE receipt=?", (receipt,)):
            return 0.0
        await self.advance_tx(now)
        row = await self.store.one("SELECT charge FROM world_social_battery WHERE id=1")
        if row is None:
            return 0.0
        before = float(row[0])
        after = bounded(before + delta)
        if not await self._change_tx(
            receipt,
            now,
            "share_engagement",
            0,
            0,
            social=(audience_label, before, after),
        ):
            return 0.0
        if after != before:
            await self.store.db.execute(
                "UPDATE world_social_battery SET charge=? WHERE id=1",
                (after,),
            )
        return round(after - before, 4)

    async def boost_from_engagement(
        self,
        receipt_key: str,
        now: float | None = None,
        *,
        amount: float = ENGAGEMENT_SOCIAL_RECOVERY,
        audience_label: str | None = None,
    ) -> float:
        """Idempotent capped social battery recovery when a proactive share receives warm reply."""
        if not self.ready:
            return 0.0
        ts = self.world.clock() if now is None else float(now)
        async with self.store.transaction():
            recovered = await self.boost_from_engagement_tx(
                receipt_key,
                ts,
                amount=amount,
                audience_label=audience_label,
            )
        if recovered > 0.0:
            await self.world.refresh()
        return recovered

    @staticmethod
    def _non_mc_title_mentioned(
        title: str, texts: list[str] | tuple[str, ...], *, proactive: bool
    ) -> bool:
        if not title or not texts:
            return False
        zh_spans, ascii_tokens = _extract_non_mc_title_features(title)
        if not zh_spans and not ascii_tokens:
            return False

        reply_raw = "\n".join(str(t or "") for t in texts)[:4000]
        reply_low = _URL_RE.sub(" ", reply_raw).lower()
        reply_zh_runs = _clean_zh_spans(reply_raw, max_len=256)
        reply_zh_joined = "\n".join(reply_zh_runs)

        distinct_matches: set[str] = set()
        core_threshold = 4 if proactive else 5

        if reply_zh_joined:
            for span in zh_spans:
                queue = [span]
                while queue:
                    piece = queue.pop()
                    if len(piece) < 2:
                        continue
                    found: tuple[int, int, str] | None = None
                    max_len = len(piece)
                    for length in range(max_len, 1, -1):
                        for start in range(0, max_len - length + 1):
                            sub = piece[start : start + length]
                            if sub not in reply_zh_joined:
                                continue
                            cleaned_sub = sub.strip(_EDGE_ZH_PARTICLES)
                            if (
                                len(cleaned_sub) >= 2
                                and cleaned_sub not in _GENERIC_ZH_WORDS
                                and not _GENERIC_ZH_RE.fullmatch(cleaned_sub)
                            ):
                                found = (start, start + length, cleaned_sub)
                                break
                        if found is not None:
                            break
                    if found is None:
                        continue
                    start, end, cleaned_sub = found
                    if len(cleaned_sub) >= core_threshold:
                        return True
                    distinct_matches.add(cleaned_sub)
                    if len(distinct_matches) >= 2:
                        return True
                    if start >= 2:
                        queue.append(piece[:start])
                    if max_len - end >= 2:
                        queue.append(piece[end:])

        for tok in ascii_tokens:
            if re.search(rf"(?<![a-z0-9]){re.escape(tok)}(?![a-z0-9])", reply_low):
                if len(tok) >= core_threshold:
                    return True
                distinct_matches.add(tok)
                if len(distinct_matches) >= 2:
                    return True
        return False

    @classmethod
    def _news_item_mentioned(cls, item, texts, *, proactive: bool) -> bool:
        if not texts:
            return False
        ref = item["ref"] or ""
        title = item["title"] or ""
        if any(
            (ref and ref in text) or (len(title) >= 4 and title.lower() in text.lower())
            for text in texts
        ):
            return True
        if item["source"] == "minecraft":
            if proactive and any(_MC_PROACTIVE_RE.search(text) for text in texts):
                return True
            for title_pat, reply_pat in _MC_TITLE_KEYWORDS:
                if title_pat.search(title) and any(reply_pat.search(text) for text in texts):
                    return True
            return False
        return cls._non_mc_title_mentioned(title, texts, proactive=proactive)

    @classmethod
    def _interest_matches_news(cls, interest_topic: str, item: dict[str, str]) -> bool:
        topic = str(interest_topic or "").strip()
        if not topic:
            return False
        topic_unescaped = " ".join(html.unescape(topic).split()).strip()
        topic_norm = _INTEREST_SUFFIX_RE.sub("", topic_unescaped).strip()
        if not topic_norm:
            return False
        topic_low = topic_norm.lower()
        ref = str(item.get("ref") or "").strip()
        title = str(item.get("title") or "").strip()
        if ref:
            ref_low = ref.lower()
            if ref_low in topic_low or (len(topic_low) >= 4 and topic_low in ref_low):
                return True
        if title:
            title_norm = " ".join(html.unescape(title).split()).strip()
            title_low = title_norm.lower()
            if (len(title_low) >= 2 and title_low in topic_low) or (
                len(topic_low) >= 2 and topic_low in title_low
            ):
                return True
            if item.get("source") == "minecraft":
                if cls._news_item_mentioned(item, [topic_norm], proactive=False):
                    return True
            elif cls._non_mc_title_mentioned(title_norm, [topic_norm], proactive=True):
                return True
        return False

    async def _clear_matching_interest_tx(self, items: list[dict[str, str]]) -> bool:
        if not items:
            return False
        row = await self.store.one(
            "SELECT interest_topic, interest_until FROM world_rhythm WHERE id=1"
        )
        if row is None:
            return False
        topic = str(row["interest_topic"] or "").strip()
        if not topic:
            return False
        if any(self._interest_matches_news(topic, item) for item in items):
            await self.store.db.execute(
                "UPDATE world_rhythm SET interest_topic='', interest_until=0 WHERE id=1"
            )
            return True
        return False

    async def mark_news_shared_tx(
        self,
        *,
        event_id: str = "",
        source: str = "",
        ref: str = "",
        title: str = "",
        now: float | None = None,
    ) -> list[dict[str, str]]:
        """Mark matching unshared public world_news shared and clear matching interest_lingering."""
        ts = self.world.clock() if now is None else float(now)
        ev_id = str(event_id or "").strip()
        src = str(source or "").strip()
        ref_val = str(ref or "").strip()
        title_val = str(title or "").strip()

        clauses: list[str] = []
        params: list[Any] = [ts]
        if ev_id:
            clauses.append("event_id=?")
            params.append(ev_id)
        if ref_val:
            if src:
                clauses.append("(source=? AND (ref=? OR event_id=?))")
                params.extend([src, ref_val, ref_val])
            else:
                clauses.append("(ref=? OR event_id=?)")
                params.extend([ref_val, ref_val])
        if title_val:
            if src:
                clauses.append("(source=? AND title=?)")
                params.extend([src, title_val])
            else:
                clauses.append("title=?")
                params.append(title_val)
        if not clauses:
            return []

        rows = await self.store.all(
            "SELECT event_id, source, ref, title FROM world_news "
            f"WHERE audience='' AND shared_at IS NULL AND expires>? AND ({' OR '.join(clauses)})",
            tuple(params),
        )
        marked: list[dict[str, str]] = []
        for row in rows:
            cur = await self.store.db.execute(
                "UPDATE world_news SET shared_at=? "
                "WHERE event_id=? AND audience='' AND shared_at IS NULL",
                (ts, row["event_id"]),
            )
            if cur.rowcount:
                marked.append(
                    {
                        "event_id": str(row["event_id"]),
                        "source": str(row["source"]),
                        "ref": str(row["ref"]),
                        "title": str(row["title"]),
                    }
                )
        if marked:
            await self._clear_matching_interest_tx(marked)
        return marked

    async def mark_news_shared(
        self,
        *,
        event_id: str = "",
        source: str = "",
        ref: str = "",
        title: str = "",
        now: float | None = None,
    ) -> list[dict[str, str]]:
        """Public transaction wrapper to mark public world_news shared."""
        if not self.ready:
            return []
        ts = self.world.clock() if now is None else float(now)
        async with self.store.transaction():
            return await self.mark_news_shared_tx(
                event_id=event_id,
                source=source,
                ref=ref,
                title=title,
                now=ts,
            )

    async def confirmed_tx(
        self, message, reply, now, texts, *, dedicated=None
    ) -> list[dict[str, str]]:
        await self.spend_chat_tx(reply, now, message=message)
        audience = self.audience(message)
        proactive = isinstance(reply, str) and reply.startswith("jit:")
        rows = await self.store.all(
            "SELECT event_id,audience,source,ref,title FROM world_news "
            "WHERE shared_at IS NULL AND expires>? AND at<=? AND audience IN ('',?)",
            (now, now, audience),
        )
        shared_public: list[dict[str, str]] = []
        for item in rows:
            if item["event_id"] == dedicated or self._news_item_mentioned(
                item, texts, proactive=proactive
            ):
                cur = await self.store.db.execute(
                    "UPDATE world_news SET shared_at=? WHERE event_id=? AND shared_at IS NULL",
                    (now, item["event_id"]),
                )
                if cur.rowcount and item["audience"] == "":
                    shared_public.append(
                        {
                            "event_id": str(item["event_id"]),
                            "source": str(item["source"]),
                            "ref": str(item["ref"]),
                            "title": str(item["title"]),
                        }
                    )
        if shared_public:
            await self._clear_matching_interest_tx(shared_public)
        return shared_public

    async def reserve_news(self, message, ticket, now):
        """A targeted sharing turn owns one item while its dispatch is in flight."""
        if not self.ready:
            return {}
        event = ticket.get("source_event_id")
        audience = self.audience(message)
        async with self.store.transaction():
            if event and not await self.store.one(
                "SELECT 1 FROM world_news WHERE event_id=?", (event,)
            ):
                return {}  # An existing milestone rule with no discovery attached.
            row = await self.store.one(
                "SELECT event_id,source,ref,title FROM world_news n WHERE shared_at IS NULL "
                "AND expires>? AND audience IN ('',?) AND (? IS NULL OR event_id=?) "
                "AND (intent_id=? OR NOT EXISTS (SELECT 1 FROM scheduled_intents t "
                "WHERE t.id=n.intent_id AND t.status IN ('executing','uncertain') "
                "AND t.expire_at>?)) "
                "ORDER BY (audience!='') DESC,at DESC LIMIT 1",
                (now, audience, event or None, event, ticket["id"], now),
            )
            if not row:
                return None
            await self.store.db.execute(
                "UPDATE world_news SET intent_id=? WHERE event_id=?",
                (ticket["id"], row["event_id"]),
            )
        return {k: row[k] for k in ("source", "ref", "title")}

    async def shared_public_refs(self, now: float) -> set[str]:
        """Return non-empty refs (e.g. BVIDs) of already-shared public world_news items."""
        if not self.ready:
            return set()
        async with self.store.lock:
            rows = await self.store.all(
                "SELECT DISTINCT ref FROM world_news WHERE audience='' "
                "AND shared_at IS NOT NULL AND expires>? AND ref!=''",
                (now,),
            )
        return {str(r["ref"]).strip() for r in rows if str(r["ref"] or "").strip()}

    async def recent_shared_titles(
        self, now: float, *, window_seconds: float = 24 * 3600.0, limit: int = 5
    ) -> list[str]:
        """Return recent already-shared public world_news titles to avoid cross-channel repeats."""
        if not self.ready:
            return []
        cutoff = now - max(60.0, float(window_seconds))
        bounded_limit = max(1, min(int(limit), 12))
        async with self.store.lock:
            rows = await self.store.all(
                "SELECT title FROM world_news WHERE audience='' AND shared_at IS NOT NULL "
                "AND shared_at>=? AND title!='' ORDER BY shared_at DESC LIMIT ?",
                (cutoff, bounded_limit * 2),
            )
        titles: list[str] = []
        seen: set[str] = set()
        for r in rows:
            title = str(r["title"] or "").strip()
            if title and title not in seen:
                seen.add(title)
                titles.append(title)
                if len(titles) >= bounded_limit:
                    break
        return titles

    async def filter_digest(self, payload, now):
        async with self.store.lock:
            shared = await self.store.all(
                "SELECT ref,title FROM world_news WHERE audience='' AND shared_at "
                "IS NOT NULL AND expires>?",
                (now,),
            )
        for field in ("public_summaries", "world_events"):
            if field in payload:
                payload[field] = [
                    entry
                    for entry in payload[field]
                    if not any(
                        (r["ref"] and r["ref"] in entry)
                        or (len(r["title"]) >= 4 and r["title"] in entry)
                        for r in shared
                    )
                ]

    async def news(self, message, now, limit=3):
        if not self.ready:
            return []
        audience = self.audience(message)
        async with self.store.lock:
            rows = await self.store.all(
                "SELECT source,ref,title FROM world_news WHERE audience IN ('',?) "
                "AND shared_at IS NULL AND expires>? AND NOT EXISTS "
                "(SELECT 1 FROM scheduled_intents t WHERE t.id=world_news.intent_id "
                "AND t.status IN ('executing','uncertain') AND t.expire_at>?) "
                "ORDER BY (audience!='') DESC,at DESC LIMIT ?",
                (audience, now, now, limit),
            )
        return [dict(r) for r in rows]

    async def sensor_context(self, now: float) -> dict:
        async with self.store.lock:
            row = await self._values()
            charge = round(self._charge_at(row, now), 1)
        interest = row["interest_topic"] if row["interest_until"] > now else ""
        return {
            "social_battery": charge,
            "owner_longing": self._owner_longing(row["last_owner_at"], now),
            "interest_lingering": interest,
            "circadian_tag": self.circadian_tag(now, energy=row["energy"]),
        }

    async def preferences(self, now, *, allow_release_mc: bool = False):
        async with self.store.lock:
            row = await self._values()
            can_rest = await self._can_rest_tx(row, now, allow_release_mc=allow_release_mc)
            charge = round(self._charge_at(row, now), 1)
            count = (
                await self.store.one(
                    "SELECT COUNT(*) FROM world_news WHERE audience='' AND "
                    "shared_at IS NULL AND expires>? AND NOT EXISTS "
                    "(SELECT 1 FROM scheduled_intents t WHERE "
                    "(t.id=world_news.intent_id OR "
                    "(t.source_event_id!='' AND t.source_event_id=world_news.event_id "
                    "AND (t.action_name='social.speak' OR t.action_name LIKE '%.speak'))) "
                    "AND t.status IN ('pending','executing','uncertain') AND t.expire_at>?)",
                    (now, now),
                )
            )[0]
        interest = row["interest_topic"] if row["interest_until"] > now else ""
        _, count_today, cooldown_sec = self._day_rest_usage(row, now)
        return {
            "day_rest_available": can_rest,
            "day_rest_count_today": count_today,
            "day_rest_remaining_today": max(0, MAX_DAY_REST_PER_DAY - count_today),
            "day_rest_cooldown_minutes": (cooldown_sec + 59) // 60 if cooldown_sec > 0 else 0,
            "public_unshared_count": count,
            "social_battery": charge,
            "owner_longing": self._owner_longing(row["last_owner_at"], now),
            "interest_lingering": interest,
            "circadian_tag": self.circadian_tag(now, energy=row["energy"]),
        }

    async def prune(self, now, *, confirmed_retention_days: int = 60):
        if not self.ready:
            return
        timer_cutoff = now - 14 * 86400
        confirmed_cutoff = now - max(1, int(confirmed_retention_days)) * 86400
        social_cutoff = now - 30 * 86400
        news_cutoff = now - 86400
        async with self.store.lock:
            has_work = bool(
                await self.store.one(
                    "SELECT 1 FROM world_changes WHERE "
                    "(reason IN ('rest','sleep','day_rest','idle','mc_work','mc_play') AND at<?) "
                    "OR (receipt!='initial' AND at<?) LIMIT 1",
                    (timer_cutoff, confirmed_cutoff),
                )
                or await self.store.one(
                    "SELECT 1 FROM world_social WHERE at<? LIMIT 1", (social_cutoff,)
                )
                or await self.store.one(
                    "SELECT 1 FROM world_news WHERE expires<? LIMIT 1", (news_cutoff,)
                )
            )
        if not has_work:
            return
        async with self.store.transaction():
            # Keep confirmed activity within retention; disposable timer samples expire sooner.
            await self.store.db.execute(
                "DELETE FROM world_changes WHERE reason IN "
                "('rest','sleep','day_rest','idle','mc_work','mc_play') AND at<?",
                (timer_cutoff,),
            )
            await self.store.db.execute(
                "DELETE FROM world_changes WHERE receipt!='initial' AND at<?",
                (confirmed_cutoff,),
            )
            await self.store.db.execute("DELETE FROM world_social WHERE at<?", (social_cutoff,))
            await self.store.db.execute("DELETE FROM world_news WHERE expires<?", (news_cutoff,))

    async def view(self, now):
        async with self.store.lock:
            row = await self._values()
            changes = await self.store.all(
                "SELECT * FROM world_changes ORDER BY at DESC,rowid DESC LIMIT 20"
            )
            charge = round(self._charge_at(row, now), 2)
            news = await self.store.all(
                "SELECT source,ref,title,at,audience!='' AS private FROM world_news "
                "WHERE shared_at IS NULL AND expires>? ORDER BY at DESC LIMIT 10",
                (now,),
            )
            total = (
                await self.store.one(
                    "SELECT COUNT(*) FROM world_news WHERE shared_at IS NULL AND expires>?", (now,)
                )
            )[0]
            last = await self.store.one(
                "SELECT reason,at FROM world_changes WHERE reason IN "
                "('video_learned','mc_goal_completed','mc_rare_find','mc_progression_milestone',"
                "'qq_delivered','chat_delivered') "
                "ORDER BY at DESC,rowid DESC LIMIT 1"
            )
            plan = await self.store.one(
                "SELECT started,source,outcome,plan_module,plan_focus,plan_mood,accepted "
                "FROM life_plan_runs "
                "WHERE outcome NOT IN ('running','prepared') ORDER BY started "
                "DESC,rowid DESC LIMIT 1"
            )
        active = None
        if self.world.registry:
            for module in self.world.registry.active():
                active = await module.current_activity()
                if active:
                    break
        mc = row["mc_task"] if row["mc_until"] > now else ""
        interest = row["interest_topic"] if row["interest_until"] > now else ""
        return {
            "plan": dict(plan) if plan else None,
            "actual": {
                "state": ("mc_play" if mc in MC_ONLINE_TASKS else "mc_work")
                if mc
                else "bili_read"
                if row["bili_until"] > now
                else active
                if active
                else "sleep"
                if self.store.runtime.is_resting(now)
                else "day_rest"
                if row["started"] <= now < row["ends"]
                else "chatting"
                if row["active_turns"]
                else "idle",
                "mc_task": mc,
                "day_rest_until": row["ends"] if row["started"] <= now < row["ends"] else None,
                "day_rest_source": row["source"] if row["started"] <= now < row["ends"] else None,
                "last": dict(last) if last else None,
            },
            "low_energy": bool(row["tired"]),
            "owner_longing": self._owner_longing(row["last_owner_at"], now),
            "interest_lingering": interest,
            "circadian_tag": self.circadian_tag(now, energy=row["energy"]),
            "social_battery": {
                "charge": charge,
                "last_reply_at": row["last_reply_at"],
                "chatting": bool(row["active_turns"]),
            },
            # Older admin pages read a list. Expose only the shared balance during rollout.
            "social": [{"label": "共享", "charge": charge, "at": row["last_reply_at"]}],
            "news_count": total,
            "news": [
                {
                    "source": r["source"],
                    "at": r["at"],
                    "label": "私聊专属见闻"
                    if r["private"]
                    else r["title"] or r["ref"] or "MC 新发现",
                }
                for r in news
            ],
            "changes": [{k: r[k] for k in r.keys() if k != "receipt"} for r in changes],
        }
