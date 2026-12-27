"""Local Chinese prose. Only catalog nouns, never upstream strings, enter a sentence."""

from __future__ import annotations

import random
from collections.abc import Sequence
from secrets import randbits

from .types import Draft, Image, Mood, Preview

# The second phrase returns to the opening scene after the impossible event.
WORLDS = {
    "云端车站": (
        "我在一团云上等末班车。检票的小燕子说，今晚的车次都按风的方向排。",
        "站台轻轻晃了一下，广播里传来一声很长的哈欠。",
    ),
    "潮汐书店": (
        "退潮后，沙滩上开出一家书店，门口挂着还在滴水的营业牌。翻一页书，海就涨一寸。",
        "书店快打烊了，海水把脚印一行行读了回去。",
    ),
    "方块花园": (
        "梦里的花园一切都是方的，连露水也有八个角。我把尾巴盘成圆圈，吓了园丁一跳。",
        "天快亮时，那些方方的花终于开出了一朵圆的。",
    ),
    "雨巷影院": (
        "小巷尽头有家露天影院，雨丝密得刚好够当银幕。我抖抖耳尖，挑了个不漏雨的座位。",
        "散场时雨停了，片尾最后一个字还挂在檐下。",
    ),
    "月面厨房": (
        "月亮背面藏着一间小厨房。面粉浮在半空里，我尽量忍着没打喷嚏。",
        "烤箱叮了一声，窗外的地球刚好转到清晨。",
    ),
    "玻璃森林": (
        "森林里每一片叶子都是薄玻璃，走快了会叮叮当当。我踮起脚，连胡须都收得很小心。",
        "有一片叶子落下来，替我把刚才的声音又放了一遍。",
    ),
    "雪夜邮局": (
        "雪下得很厚，邮局只剩一个窗口还亮着。值夜班的白兔把围巾分了一半给我。",
        "临走前，白兔在雪地上盖了一枚天亮的邮戳。",
    ),
    "水下天台": (
        "我爬了好久的楼梯，推开天台的门，迎面游来一群鱼。奇怪，在水里也能闻见晒过的被子。",
        "鱼群从晾衣绳间穿过去，鳞片上全是早晨的光。",
    ),
    "风筝小镇": (
        "镇上的房子都拴着线，风一吹就飘到屋主喜欢的高度。我坐在最低的烟囱上晃脚。",
        "风小了，屋顶们挨个落回原处，只有我的还舍不得下来。",
    ),
    "凌晨画室": (
        "推开画室的窗，整座城还是铅笔稿。我用爪尖蹭了一下远处的山，指缝里沾满了灰。",
        "晨光从窗沿漫进来，慢慢把街道涂成了蜂蜜色。",
    ),
}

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
        "两道影子郑重地握了握手，各自跑到新主人脚边，走起路来竟比从前更合拍。",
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


def compose(
    seed: str | int,
    signals: Sequence[Image] = (),
    recent: Sequence[Draft] = (),
    *,
    world: str | None = None,
    style: str | None = None,
) -> Draft:
    """Recent is newest first. Keep provenance only for actually used images."""
    rng = random.Random(seed)
    world = world or rng.choice([w for w in WORLDS if w not in {d.world for d in recent[:7]}])
    used = {image.motif for d in recent[:4] for image in d.images}
    pool = [s for s in signals if s.motif in MOTIFS and s.motif not in used]
    rng.shuffle(pool)
    fallback = [Image(motif=m) for m in MOTIFS if m not in used]
    rng.shuffle(fallback)
    first = pool[0] if pool else fallback.pop()
    others = [s for s in pool if s.motif != first.motif]
    second = next((s for s in others if s.origin != first.origin), None)
    second = second or (
        others[0] if others else next(s for s in fallback if s.motif != first.motif)
    )
    start, finish = WORLDS[world]
    a, b = first.motif, second.motif
    # Each recent story eliminates at most one of the nine distinct title patterns.
    styles = {d.style for d in recent[:6]}
    titles = {d.title for d in recent[:8]}
    style = style or rng.choice(
        [
            name
            for name, (_, pattern, _) in STORIES.items()
            if name not in styles and pattern.format(a=a, b=b) not in titles
        ]
    )
    mood, title, story = STORIES[style]
    ending = rng.choice([e for e in ENDINGS if not any(d.body.endswith(e) for d in recent[:5])])
    return Draft(
        title=title.format(a=a, b=b),
        world=world,
        style=style,
        mood=mood,
        images=(first, second),
        body=start + story.format(a=a, b=b) + finish + ending,
    )


def preview(options: Preview) -> Draft:
    if (
        (options.world is not None and options.world not in WORLDS)
        or (options.style is not None and options.style not in STORIES)
        or (options.motif is not None and options.motif not in MOTIFS)
    ):
        raise ValueError("unknown_dream_option")
    return compose(
        randbits(31) if options.seed is None else options.seed,
        [Image(motif=options.motif)] if options.motif else [],
        world=options.world,
        style=options.style,
    )
