"""Ten local arcs. A visitor brings a piece of their world, then takes a souvenir home."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class World:
    arrival: str
    return_visit: str
    discovery: str
    resident: str
    souvenir: str


WORLDS = {
    "云端车站": World(
        "我在一团云上等末班车。检票的小燕子塞给我半张车票，终点那一栏缺了一角。",
        "云端车站的长椅底下，贴着我的另一半车票。拼起来一看，终点居然是昨天。",
        "开往昨天的车进站了。我终于把落在座位上的那场风接了回来，胡须全吹乱了。",
        "检票的小燕子",
        "一张能乘风的车票",
    ),
    "潮汐书店": World(
        "退潮后，沙滩上开出一家书店。我翻一页书，海就涨一寸，只好夹进一根胡须。",
        "又是那家潮汐书店。胡须还夹在原处，左右两页的海水竟然分出了两种颜色。",
        "书店的两片海终于合拢了。原来有一只小鲸鱼，等了很久才等到我把书翻过去。",
        "编目录的小鲸鱼",
        "一页会涨潮的书",
    ),
    "方块花园": World(
        "梦里的花园连露水都有八个角。我用尾巴画了个圆，园丁蹲下来，在里面点了颗籽。",
        "方块花园里，我画的圈已经长出一根弯弯的芽。园丁每天用直尺量它，越量越愁。",
        "园丁把直尺折成了秋千。那根弯芽终于放心，开出整个方块花园的第一朵圆花。",
        "背着直尺的园丁",
        "一颗有棱角的种子",
    ),
    "雨巷影院": World(
        "小巷尽头的雨丝密得刚好够当银幕。我坐下才发现，银幕上有个空座位一直在等谁。",
        "雨巷影院又放起上回的片子。我试着钻到雨幕后，空座位下面藏着一只湿透的猫。",
        "银幕里的猫跳上了膝头。我就这么抱着自己的影子，第一次把那场雨看到了散场。",
        "放电影的影子猫",
        "一小卷没淋湿的雨",
    ),
    "月面厨房": World(
        "月亮背面藏着一间厨房。面粉浮在半空，食谱写着，和面还缺一小勺地心引力。",
        "我回到月面厨房，从围裙口袋摸出一枚沉甸甸的哈欠。面团被它压出了一个小坑。",
        "月面厨房的面包出炉了。我趴在窗边对了半天，面包上的坑刚好嵌进月亮的缺口。",
        "月亮背面的面包师",
        "一勺失重的面粉",
    ),
    "玻璃森林": World(
        "森林里每片叶子都是薄玻璃。我收起爪子走得小心，身后还是多响了一串脚步声。",
        "回到玻璃森林，我走三步就停一次。那串脚步也停了，最后怯生生地多走了半步。",
        "多出来的半步里钻出一只透明的小鹿。我总算能看见它了，原来它一直在等我带路。",
        "走慢半步的小鹿",
        "一片收着脚步声的叶子",
    ),
    "雪夜邮局": World(
        "雪下得很厚，邮局只剩一个窗口亮着。值夜的白兔递来一封信，信封上只有爪印。",
        "邮局的白兔把印泥推给我。我试了四只爪子，都比雪夜那封信上的印子大一圈。",
        "我在雪地里碰见小时候的自己。她举起小爪子，对上了信封上的印子，却把信留给我。",
        "值夜班的白兔",
        "一枚还没化的邮戳",
    ),
    "水下天台": World(
        "推开天台的门，迎面游来一群鱼。水下的晾衣绳上挂满被单，只有一条还在打呼噜。",
        "再爬上水下天台，那条被单还在睡。我凑近去听，呼噜里夹着大海换气的声音。",
        "晾衣绳突然轻了。睡够了的大海从被单里醒来，把整片天台轻轻托出了水面。",
        "替大海晒被子的鱼",
        "一角有阳光味的被单",
    ),
    "风筝小镇": World(
        "镇上的房子都拴着线，风一吹便往高处飘。我坐在烟囱上，看见一根线断了。",
        "风筝小镇空了一块。我顺着断线往上爬，屋顶不肯下来，说它还没看过一次日出。",
        "我陪屋顶看完日出才一起降落。小镇的地上正好空着一块，连影子都替它留着。",
        "会放风筝的瓦匠",
        "一截拴过屋顶的线",
    ),
    "凌晨画室": World(
        "推开画室的窗，整座城还是铅笔稿。我用爪尖蹭了蹭远处的山，不小心擦掉一条街。",
        "凌晨的画室里，那条街怎么都画不回去。我吹走橡皮屑，底下竟有一长串小脚印。",
        "跟着脚印找过去，才发现整条街都搬进了画框。我把框挂低一点，好让大家出门。",
        "指尖沾灰的小画家",
        "一块能擦去远山的橡皮",
    ),
}


def opening(world: str, chapter: int) -> tuple[str, str | None]:
    host = WORLDS[world]
    if chapter <= 3:
        return (host.arrival, host.return_visit, host.discovery)[chapter - 1], None
    # Two visits per directed route, staggered by the host's place in the atlas.
    names = tuple(WORLDS)
    route, leaving = divmod(chapter - 4, 2)
    guest = names[(names.index(world) + 1 + route % (len(names) - 1)) % len(names)]
    visitor = WORLDS[guest]
    scene = (route + names.index(world)) % 4
    if leaving:
        departures = (
            f"在{world}送别{visitor.resident}时，我把{host.souvenir}装进行囊。"
            f"它说要带回{guest}，换我下次去做客。",
            f"{world}的早晨静悄悄的。{visitor.resident}要回{guest}了。"
            f"它送我的{visitor.souvenir}还在桌上，我悄悄回赠了{host.souvenir}。",
            f"从{world}去{guest}的路有多远呢？我陪{visitor.resident}走到路口，"
            f"它揣好{host.souvenir}，说等口袋里这份礼物想家了就回来。",
            f"{world}又只剩我一个了。{visitor.resident}临走时借走了{host.souvenir}，"
            f"要我去{guest}取。说好了，给我留个靠窗的位置。",
        )
        return departures[scene], guest
    arrivals = (
        f"{world}今天有客人。{visitor.resident}从{guest}赶来，"
        f"带了{visitor.souvenir}，一路上都小心捧着。",
        f"{world}的门被轻轻敲了两下。门外是{visitor.resident}，"
        f"怀里揣着从{guest}带来的{visitor.souvenir}，冻得直跺脚。",
        f"我在{world}捡到{visitor.souvenir}。沿着来路找过去，"
        f"正好碰见从{guest}来玩的{visitor.resident}，急得快哭了。",
        f"今夜{world}多了一副碗筷。坐在对面的是{guest}的{visitor.resident}，"
        f"它把{visitor.souvenir}推到我面前，说这是见面礼。",
    )
    return arrivals[scene], guest
