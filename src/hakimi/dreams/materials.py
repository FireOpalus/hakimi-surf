"""Read-only public projections. Drop the input text before crossing into the journal."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from cryptography.fernet import InvalidToken

from ..security import Rejected
from .types import ZONE, DreamSettings, Image

if TYPE_CHECKING:
    from ..roaming_logger import PatrolDiary
    from ..service import Service
    from ..store import Store

# A single Han character is usually ambiguous (星期三, 上海). English words
# are tokenized separately so that Chinese adjoining a word is a valid boundary.
_WORDS = {
    "星星": "星星 星空 星光 星座 流星 star stars",
    "贝壳": "贝壳 海边 海浪 沙滩 潮汐 shell ocean beach",
    "雪花": "雪花 下雪 冰雪 冰块 雪地 ice snow",
    "毛线": "毛线 小猫 猫咪 猫猫 cat kitten yarn",
    "纸船": "纸船 小船 航行 河流 boat river",
    "风铃": "风铃 微风 晚风 wind breeze",
    "麦穗": "麦穗 小麦 麦田 农田 收获 wheat farm harvest",
    "积木": "积木 方块 建造 搭建 建筑 minecraft build blocks",
    "小灯": "小灯 灯塔 火把 灯笼 灯光 lantern torch lighthouse",
    "羽毛": "羽毛 小鸟 翅膀 飞翔 feather bird",
    "唱片": "唱片 音乐 歌曲 旋律 music song",
    "枫叶": "枫叶 秋天 秋风 maple autumn",
    "雨伞": "雨伞 下雨 雨声 阵雨 rain umbrella",
    "齿轮": "齿轮 机械 矿洞 挖矿 铁矿 红石 gear mining redstone",
    "茶杯": "茶杯 喝茶 下午茶 茶叶 tea teacup",
    "花瓣": "花瓣 花园 开花 花朵 flower garden",
    "松果": "松果 松树 森林 树林 forest pine",
    "胶片": "胶片 电影 视频 影片 movie video film",
    "铃铛": "铃铛 铃声 钟声 bell",
    "画笔": "画笔 绘画 画画 画作 painting drawing",
}
_KEYWORDS = {name: words.split() for name, words in _WORDS.items()}
_WISHES = (
    ("automation_bridge", "mc_strategy_plan"),
    ("automation_bridge", "automation_morning_seed"),
    ("minecraft", "mc_build_plan"),
    ("planner", "self_memo"),
)


def motifs(text: str) -> tuple[str, ...]:
    if not isinstance(text, str) or re.search(r"[{}]|背包|坐标|inventory|target_pos", text, re.I):
        return ()
    english = set(re.findall(r"[a-z0-9_]+", text.lower()))
    return tuple(
        name
        for name, words in _KEYWORDS.items()
        if any((word in english if word.isascii() else word in text) for word in words)
    )


@dataclass(slots=True)
class Review:
    """Per-request evidence for the two images under review. Never persisted."""

    targets: tuple[Image, Image]
    unavailable: set[str] = field(default_factory=set)
    withdrawn: set[str] = field(default_factory=set)


def _proof(store: Store | None, origin: str, key: str) -> str:
    if store is None:
        return ""
    return store.vault.digest("dream-source", store.s.namespace, origin, key)[:32]


async def public_images(
    service: Service,
    policy: DreamSettings,
    now: float,
    *,
    review: Review | None = None,
    since: float | None = None,
) -> list[Image]:
    """Read potentially remote sources outside the SQLite write transaction."""
    images: list[Image] = []
    store = getattr(service, "store", None)
    if policy.zone0:
        try:
            async with asyncio.timeout(3):
                bounds = {"since": since} if since is not None else {}
                texts = await service.memory_hub.public_experience_summaries(now=now, **bounds)
                for text in texts:
                    proof = _proof(store, "zone0", text)
                    images.extend(Image(motif=m, origin="zone0", proof=proof) for m in motifs(text))
        except Exception:
            # A missing public source must never trigger a broader recall.
            if review:
                review.unavailable.add("zone0")
    if policy.wishes:
        for source, kind in _WISHES:
            if review and not any(i.event == kind for i in review.targets):
                continue
            try:
                async with asyncio.timeout(2):
                    events = await service.event_ledger.read(
                        source_module=source,
                        event_type=kind,
                        include_owner_private=False,
                        include_settled=False,
                        limit=4,
                        now=now,
                    )
                    for event in events:
                        if (
                            event.source_module == source
                            and event.event_type == kind
                            and event.visibility == "public"
                            and event.status == "pending"
                            and (since is None or since <= event.created_at)
                            and event.created_at <= now < event.expires_at
                        ):
                            day = datetime.fromtimestamp(event.created_at, ZONE).date().isoformat()
                            images.extend(
                                Image(
                                    motif=m,
                                    origin="ledger",
                                    day=day,
                                    event=kind,
                                    proof=_proof(store, "ledger", event.id),
                                    valid_until=event.expires_at,
                                )
                                for m in motifs(event.summary)
                            )
            except Exception:
                if review:
                    review.unavailable.add(kind)
    return images


async def diary_images_tx(
    diary: PatrolDiary,
    policy: DreamSettings,
    now: float,
    *,
    review: Review | None = None,
    today_only: bool = False,
) -> list[Image]:
    """Use the same snapshot for withdrawals, public markers and local composition."""
    store = diary.store
    today = diary.local(now).date()
    # PatrolDiary.prune drops days strictly older than this inclusive cutoff.
    days = [(today - timedelta(days=i)).isoformat() for i in range(1 if today_only else 9)]
    images: list[Image] = []
    if policy.group_activity:
        rows = await store.all(
            "SELECT kind, MAX(day) day FROM roaming_counts WHERE day BETWEEN ? AND ? "
            "AND kind IN ('group_chat','group_image','group_bilibili') AND n>0 GROUP BY kind",
            (days[-1], days[0]),
        )
        activity = {"group_chat": "铃铛", "group_image": "画笔", "group_bilibili": "胶片"}
        images.extend(
            Image(motif=activity[r["kind"]], origin="group", day=r["day"])
            for r in rows
            if r["day"] in days
        )
    if not (policy.patrol or policy.summaries):
        return images

    def decode(key: str, payload: bytes) -> tuple[str, ...]:
        try:
            return motifs(store.vault.open(key, payload))
        except (InvalidToken, Rejected, ValueError, TypeError, KeyError):
            return ()

    for day in days:
        if review and not any(i.day == day for i in review.targets):
            continue
        rows = []
        summary = None
        if policy.patrol:
            rows = await store.all(
                "SELECT id,payload,event_kind FROM roaming_events WHERE day=? "
                "AND event_kind IN ('patrol','world_life') ORDER BY rowid DESC LIMIT 12",
                (day,),
            )
        if policy.summaries:
            summary = await store.one(
                "SELECT s.payload FROM roaming_public_summaries p "
                "JOIN roaming_summaries s ON s.day=p.day "
                "WHERE p.day=? AND s.status='done' AND s.created<=? AND s.payload IS NOT NULL",
                (day, now),
            )
        if review and policy.summaries and not summary:
            review.withdrawn.add("summary:" + day)
        if not rows and not summary:
            continue
        try:
            hidden = await diary.withheld_milestone_keys_tx(day)
        except Exception:
            if review:
                review.unavailable.add(day)
            continue  # No visibility decision, no material from that day.
        if review and hidden:
            review.withdrawn.add("summary:" + day)
            review.withdrawn.update(_proof(store, "patrol", key) for key in hidden)
        for row in rows:
            if row["id"] not in hidden:
                images.extend(
                    Image(
                        motif=m,
                        origin="patrol",
                        day=day,
                        event=row["event_kind"],
                        proof=_proof(store, "patrol", row["id"]),
                    )
                    for m in decode(row["id"], row["payload"])
                )
        # Even a previously public digest can predate a withdrawal.
        if summary and not hidden:
            key = store.vault.digest("daily-summary", store.s.namespace, day)
            images.extend(
                Image(motif=m, origin="summary", day=day) for m in decode(key, summary[0])
            )
    return images
