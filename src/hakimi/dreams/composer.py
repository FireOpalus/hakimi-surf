"""Local Chinese prose. Only catalog nouns, never upstream strings, enter a sentence."""

from __future__ import annotations

import random
from collections.abc import Sequence
from secrets import randbits
from typing import get_args

from .types import Draft, DreamSettings, Image, Kind, Mood, Preview, Stage, Theme
from .worlds import WORLDS, opening

# Each miniature has its own movement, choice and consequence.
STORIES: dict[str, tuple[Mood, str, str]] = {
    "寻路": (
        "curious",
        "{a}画的地图",
        "地上有幅用{a}拼成的地图，尽头画着{b}。我跟着箭头转了三圈，"
        "才发现地图也在跟着我转。索性闭上眼倒退两步，刚好踩到那条没画出来的小路。",
    ),
    "交换": (
        "pleased",
        "拿{a}换什么",
        "有人拿{b}来换我的{a}。我想了想，只肯把影子换给它。"
        "我们把两道影子埋进土里，轮流浇水。冒出来的第一片小叶子，竟长得像一双握在一起的手。",
    ),
    "漂流": (
        "relaxed",
        "漂向{b}",
        "一阵风把我吹得和{a}一样小。我们挤在半只核桃壳里，"
        "顺着一条银线漂向远处的{b}。划到一半才发觉，那条线是我自己垂下去的胡须。",
    ),
    "合奏": (
        "playful",
        "{b}慢了半拍",
        "耳边忽然响起一支小曲，是{a}在唱，{b}在和。"
        "我跟着打拍子，每次都慢一点。到最后它们也故意慢下来，三个声音终于在同一个地方笑出了声。",
    ),
    "修补": (
        "creative",
        "藏在{a}里的光",
        "夜色裂了一条缝，亮光漏得到处都是。我从{a}的影子里抽出一根细线，"
        "照着{b}的样子缝了几针。最后特意空了一针，给迷路的小飞虫留盏灯。",
    ),
    "来信": (
        "cozy",
        "寄给{b}的信",
        "怀里多了封画着{a}的信，收信人那一栏只写着{b}。"
        "我对着风念了一遍地址，信纸就自己折好翅膀。它飞出去很远，又折回来碰了碰我的鼻尖。",
    ),
    "变身": (
        "curious",
        "镜子里的{b}",
        "镜子里没有我，只有{a}。我往左歪头，它就变成{b}，往右一歪又变了回去。"
        "等我忍不住笑起来，镜子那边悄悄伸出一只和我一样的爪子，贴着我不动了。",
    ),
    "倒带": (
        "relaxed",
        "{a}落下以前",
        "有谁把时间往回拨了一点，{a}从地上跳回半空，连{b}的影子都在往后跑。"
        "我赶紧把刚刚没看清的那一瞬又看了一遍。原来风经过耳朵的时候，真的会弯腰。",
    ),
    "藏身": (
        "cozy",
        "住在{b}旁边",
        "我在{b}旁边找到一扇只有猫能进的小门。门后住着{a}，它往里挪了挪，"
        "给我腾出一小块暖烘烘的位置。我们谁也没说话，只听外面的世界渐渐安静下来。",
    ),
}

# Named images are also the complete vocabulary accepted by preview.
MOTIFS = (
    "星星",
    "贝壳",
    "雪花",
    "毛线",
    "纸船",
    "风铃",
    "麦穗",
    "积木",
    "小灯",
    "羽毛",
    "唱片",
    "枫叶",
    "雨伞",
    "齿轮",
    "茶杯",
    "花瓣",
    "松果",
    "胶片",
    "铃铛",
    "画笔",
)
ENDINGS = (
    "我还想再看一眼，先醒的却是耳朵。",
    "醒来把爪子摊开，掌心还留着一点暖意。",
    "我翻了个身，枕边仿佛还有很轻的回声。",
    "睁开眼，尾巴尖还在跟着梦里的风轻轻摆。",
    "半梦半醒间，我又偷偷往那边挪了一点。",
    "我把脸埋回枕头，想等下一阵风。",
    "醒来时，窗帘上恰好也有这么一小块亮光。",
    "我差点就记住了那里的气味。",
)
# Stable indexes for Companion. Append only, including the fragment order in STORIES.
FALSE_WAKE = (
    "我以为醒了，伸手一摸，枕头下却还是刚才那条路。",
    "闹钟响了。我坐起来关掉太阳，才发现自己还在梦里。",
    "睁开眼，天花板正慢慢游走。哦，还得再醒一次。",
    "我明明已经叠好了被子，为什么床头还坐着另一个睡着的我？",
)
CUTS = (
    "还差一点点，就在我伸手的那一刻——",
    "我刚想好要怎么回答，忽然就……",
    "我吸了一口气，正准备大声喊出那个——",
    "等一下，我还没看清那到底是什……",
)
UNSETTLED = (
    "醒来数了两遍脚趾。窗帘没动，我还不太敢闭眼。",
    "睁开眼，我很久都没敢把尾巴伸出被窝。",
    "耳朵还竖着。等了好一会儿，才听清那是我的心跳。",
    "我醒得太快，爪子还紧紧攥着被角。",
)
ALL_ENDINGS = ENDINGS + FALSE_WAKE + CUTS + UNSETTLED

VOICES: dict[Kind, tuple[str, ...]] = {
    "daily": (
        "手上的事忙完，我照例挪了张凳子，给自己留五分钟发呆。",
        "明明只是路过，还是顺手把歪掉的东西扶正，又坐下来歇了歇。",
        "趁水还没烧开，我低头理了理袖口。今天好像也就这么过去了。",
    ),
    "nostalgia": (
        "一股旧木头晒热的味道钻过来。我忽然很想念那个脚还挨不到地的下午。",
        "这里以前好像更大。原来我踮着脚才能够到的地方，现在一伸手就过了头。",
        "有谁用我小时候的小名叫我。那声音隔了好多层棉布，回过头又舍不得答应。",
    ),
    "wish": (
        "我把藏了好久的心愿写在手心。要是能把这一刻再留一会儿就好了。",
        "我对着空空的口袋许愿，希望下一次分别以前，能有时间好好说再见。",
        "今天我想试试做那个先伸手的。哪怕只有一次，也想让怕生的我勇敢一点。",
    ),
    "nightmare": (
        "忽然，所有声音一起断了。我想叫一声，却只吐出一小团白气。",
        "灯一盏一盏熄灭，我开始往回跑，脚下却像踩进了黏稠的糖浆。",
        "我闻到一股潮冷的味道。怎么走都在原地，连影子也不肯跟我了。",
    ),
    "absurd": (
        "这时我的左耳宣布辞职，跳下来当了裁判。右耳不服，把整片天空吹了个越位。",
        "一双袜子拦住我，坚持要给星期二量体温。我翻了翻口袋，只掏出半个星期六。",
        "重力大概去吃午饭了。我倒挂在一声喷嚏上，底下排队的人都在等我打完。",
    ),
    "serial": (
        "上次醒来前没说完的那半句话，居然还悬在原处。我踮起脚，轻轻接上后半句。",
        "我认得这个拐角。上回在这里打了个盹，这一回，我决定走过那道光再停下来。",
        "那枚小爪印居然还在。我把掌心按上去，没做完的梦就从指缝里接着往下长。",
    ),
    "lucid": (
        "我忽然知道自己在做梦。为了试试看，我把地平线往上推了一寸，果然没掉下来。",
        "数到第六根胡须时，我想起来了，这里归我做主。那就让风停在半空，听我一次。",
        "钟面露出了背面。我认出这是梦，索性给自己画了双翅膀，想醒的时候再醒。",
    ),
}
# Fear changes the outcome of the scene itself, even if the same two images recur.
SHADOWS = {
    "寻路": "我追着{a}拼的箭头跑，尽头只有{b}。每过一个路口，身后的那段路就被悄悄卷走了。",
    "交换": "我用{a}换回了{b}，才发觉自己的名字也被换走了。有人一直在叫我，我却怎么也应不出声。",
    "漂流": "脚下的{a}漏了水。不远处的{b}一点点往下沉，我拼命伸出爪子，水面却离我越来越远。",
    "合奏": "{a}敲一下，{b}就响两下。我捂住耳朵想等它们停下来，没想到第三声竟是从胸口传来的。",
    "修补": "我把{a}缝进天上的裂口，{b}却从背后掉了下去。我扯住线头，那条缝反而越张越大。",
    "来信": "信纸上印着{a}和{b}。我每念一个字，纸就空白一点，最后连自己的手指都开始变得透明。",
    "变身": "镜子里的{a}变成了{b}，只有我没变。可我明明往后退了一步，镜子里的我却往前走了两步。",
    "倒带": "{a}落回枝头，{b}退回远处。所有东西都在往回走，只有我被留在原地，一点点变小。",
    "藏身": "我躲在{a}后面，门外的{b}越靠越近。平时怎么都藏不住的尾巴，这次却怎么也摸不到了。",
}
THEMES: dict[str, Theme] = {
    "寻路": "architecture",
    "交换": "planting",
    "漂流": "nature",
    "合奏": "sound",
    "修补": "architecture",
    "来信": "painting",
    "变身": "nature",
    "倒带": "painting",
    "藏身": "rest",
}


def adjusted_weights(
    policy: DreamSettings,
    stage: Stage,
    energy: float | None,
    mood: str,
    recent: Sequence[Draft],
    *,
    continuation: bool,
) -> dict[Kind, float]:
    weights: dict[Kind, float] = {k: float(getattr(policy.weights, k)) for k in get_args(Kind)}
    if not continuation or not policy.echoes:
        weights["serial"] = 0
    if stage == "first":
        weights["daily"] *= 1.8
    elif stage == "deep":
        weights["absurd"] *= 1.6
        weights["nostalgia"] *= 1.3
    elif stage == "dawn":
        weights["lucid"] *= 2.4
        weights["serial"] *= 1.8
    else:
        weights["absurd"] *= 1.7
        weights["serial"] *= 0.5
    if energy is not None and energy < 30:
        weights["nightmare"] *= 1.4
        weights["nostalgia"] *= 1.25
    if mood in {"curious", "creative", "excited", "playful"}:
        weights["lucid"] *= 1.5
        weights["wish"] *= 1.4
    elif mood in {"sad", "lonely", "tired", "anxious"}:
        weights["nostalgia"] *= 1.6
        weights["nightmare"] *= 1.15
    elif mood in {"cozy", "pleased", "relaxed"}:
        weights["daily"] *= 1.35
        weights["nightmare"] *= 0.6
    for draft, penalty in zip(recent, (0.12, 0.45, 0.75), strict=False):
        weights[draft.kind] *= penalty
    if any(d.kind == "nightmare" for d in recent[:2]):
        weights["nightmare"] = 0
    return weights


def _images(
    rng: random.Random, signals: Sequence[Image], recent: Sequence[Draft], stage: Stage, kind: Kind
) -> tuple[Image, Image]:
    used = {i.motif for d in recent[:4] for i in d.images}
    pool = [s for s in signals if s.motif in MOTIFS and s.motif not in used]
    rng.shuffle(pool)
    if stage == "first":
        pool.sort(key=lambda i: i.origin in {"echo", "ledger"})
    elif kind in {"wish", "nostalgia"}:
        preferred = "ledger" if kind == "wish" else "echo"
        pool.sort(key=lambda i: i.origin != preferred)
    fallback = [Image(motif=m) for m in MOTIFS if m not in used]
    rng.shuffle(fallback)
    first = pool[0] if pool else fallback.pop()
    others = [s for s in pool if s.motif != first.motif]
    second = next((s for s in others if s.origin != first.origin), None)
    return first, second or (others + [i for i in fallback if i.motif != first.motif])[0]


def _ending(rng: random.Random, kind: Kind, stage: Stage, recent: Sequence[Draft]) -> int:
    used = {d.ending_index for d in recent[:5]}
    pool = ENDINGS
    if stage == "nap" and rng.random() < 0.65:
        pool = CUTS
    elif stage == "dawn" and rng.random() < 0.35:
        pool = FALSE_WAKE
    elif kind == "nightmare":
        pool = UNSETTLED
    options = [ALL_ENDINGS.index(s) for s in pool if ALL_ENDINGS.index(s) not in used]
    return rng.choice(options or [i for i in range(len(ENDINGS)) if i not in used])


_DEFAULT = DreamSettings()


def compose(
    seed: str | int,
    signals: Sequence[Image] = (),
    recent: Sequence[Draft] = (),
    *,
    world: str | None = None,
    style: str | None = None,
    kind: Kind | None = None,
    stage: Stage = "first",
    policy: DreamSettings = _DEFAULT,
    energy: float | None = None,
    mood: str = "",
) -> Draft | None:
    """Newest first. If only nightmares are allowed, take a break after a bad night."""
    rng = random.Random(seed)
    seen = {d.world for d in recent[:7]}
    worlds = [w for w in WORLDS if w not in seen]
    history = {d.world: d.chapter for d in reversed(recent)} if policy.echoes else {}
    returns = [w for w in worlds if w in history]
    if kind is None:
        weights = adjusted_weights(policy, stage, energy, mood, recent, continuation=bool(returns))
        if not any(weights.values()):
            # A nightmare-only policy must not get stuck forever behind a pinned entry.
            if rng.random() >= 0.1:
                return None
            kind = "nightmare"
        else:
            kind = rng.choices(list(weights), weights=list(weights.values()))[0]
    world = world or rng.choice(returns if kind == "serial" and returns else worlds)
    chapter = history.get(world, int(kind == "serial")) + 1
    start, guest = opening(world, chapter)
    first, second = _images(rng, signals, recent, stage, kind)
    a, b = first.motif, second.motif
    if not style:
        styles = {d.style for d in recent[:6]}
        titles = {d.title for d in recent[:8]}
        themes = {d.theme for d in recent[:2]}
        options = [
            name
            for name, (_, pattern, _) in STORIES.items()
            if name not in styles and pattern.format(a=a, b=b) not in titles
        ]
        style = rng.choice([k for k in options if THEMES[k] not in themes] or options)
    feeling, title, story = STORIES[style]
    if kind == "nightmare":
        feeling, story = "relaxed", SHADOWS[style]
    voice = rng.choice(VOICES[kind])
    ending = _ending(rng, kind, stage, recent)
    return Draft(
        title=title.format(a=a, b=b),
        kind=kind,
        stage=stage,
        theme="rest" if kind == "nightmare" else THEMES[style],
        chapter=chapter,
        guest=guest,
        world=world,
        style=style,
        mood=feeling,
        images=(first, second),
        ending_index=ending,
        body=start + voice + story.format(a=a, b=b) + ALL_ENDINGS[ending],
    )


def preview(options: Preview) -> Draft:
    if (
        (options.world is not None and options.world not in WORLDS)
        or (options.style is not None and options.style not in STORIES)
        or (options.motif is not None and options.motif not in MOTIFS)
    ):
        raise ValueError("unknown_dream_option")
    draft = compose(
        randbits(31) if options.seed is None else options.seed,
        [Image(motif=options.motif)] if options.motif else [],
        world=options.world,
        style=options.style,
        kind=options.kind,
        stage=options.stage,
    )
    assert draft is not None  # Default weights always allow standalone fiction.
    return draft
