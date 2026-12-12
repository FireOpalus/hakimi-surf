"""KR-side orchestrator for headless Google Colab RVC training & cover generation.

Stdlib-only so it runs cleanly under KR `.venv/bin/python` or system `python3`,
invoking `.colab-venv/bin/colab` (`google-colab-cli`) with `--auth adc`.
"""

from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import math
import os
import queue
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import wave
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
COLAB_VENV_DIR = REPO_ROOT / ".colab-venv"
COLAB_BIN = COLAB_VENV_DIR / "bin" / "colab"
COLAB_PYTHON = COLAB_VENV_DIR / "bin" / "python"
COLAB_NET_SHIM_DIR = Path(__file__).resolve().parent / "colab_net_shim"
COLAB_ADC_PATH = REPO_ROOT / "secrets" / "colab-adc.json"
COLAB_OAUTH_PENDING_PATH = REPO_ROOT / "secrets" / ".colab_oauth_pending.json"
VOICE_ENV_PATH = REPO_ROOT / "secrets" / "voice-gateway.env"
MAIN_ENV_PATH = REPO_ROOT / ".env"
REMOTE_WORKER_PATH = REPO_ROOT / "scripts" / "colab_remote_rvc.py"
REMOTE_WHISPER_WORKER_PATH = REPO_ROOT / "scripts" / "colab_remote_whisper.py"

DATASET_DIR = REPO_ROOT / "data" / "rvc_datasets" / "hakimi_breezeblue"
EXTRA_DRY_DIR = REPO_ROOT / "data" / "rvc_datasets" / "hakimi_extra"
EXTRA_SONGS_DIR = REPO_ROOT / "data" / "rvc_datasets" / "hakimi_extra_songs"
MODEL_DIR = REPO_ROOT / "data" / "rvc_models" / "hakimi"
SOURCES_DIR = REPO_ROOT / "data" / "rvc_sources"
COVERS_DIR = REPO_ROOT / "data" / "rvc_covers"
SUPPORTED_AUDIO_EXTS = frozenset({".wav", ".flac", ".mp3", ".m4a", ".ogg", ".opus"})

DEFAULT_ADMIN_BASE_URL = "http://127.0.0.1:12143"
DEFAULT_CHUNK_MB = 6
DEFAULT_BACKING_GAIN_DB = -14.0
MIN_BACKING_GAIN_DB = -24.0
MAX_BACKING_GAIN_DB = -6.0
DEFAULT_VOLUME_ENVELOPE = 0.25
DEFAULT_SKIP_DEREVERB = False
VALID_COVER_ENGINES: tuple[str, ...] = ("dual", "yingmusic_svc", "seed_vc", "rvc")
DEFAULT_COVER_ENGINE = "dual"
DEFAULT_SVC_STEPS = 35
MIN_SVC_STEPS = 10
MAX_SVC_STEPS = 100
DEFAULT_SVC_CFG = 0.7
STATUS_OK_MARKER = "__HAKIMI_COLAB_STATUS__=OK"
STATUS_ERR_PREFIX = "__HAKIMI_COLAB_STATUS__=ERROR:"
DRIVE_OUTPUTS_PREFIX = "__HAKIMI_DRIVE_OUTPUTS__="
DRIVE_DIRECT_ERROR_PREFIX = "__HAKIMI_DRIVE_DIRECT_ERROR__="
CACHE_STATUS_PREFIX = "__HAKIMI_CACHE_STATUS__="
PROVISION_FALLBACK_IDLE_TIMEOUT_SEC = 50.0
PROVISION_FINAL_IDLE_TIMEOUT_SEC = 120.0

_OAUTH_TOKEN_RE = re.compile(r"(?:ya29\.[A-Za-z0-9._-]+|1//[A-Za-z0-9._-]+)")
_BEARER_RE = re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}")
_SECRET_ENV_KEY_RE = re.compile(r"(?i)(?:TOKEN|SECRET|KEY|AUTH|PASSWORD)")

MIME_BY_EXT = {
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".opus": "audio/opus",
    ".m4a": "audio/mp4",
    ".flac": "audio/flac",
}


@dataclass(frozen=True)
class UtteranceSpec:
    style: str
    instructions: str
    speed: float
    text: str


_STYLE_BALLAD = (
    "温柔甜美的少女声线，气息轻柔饱满，语调带着微微的旋律感和舒缓拉长的尾音，"
    "咬字清晰自然，完全纯净干声，不要混响或背景音乐。"
)
_STYLE_CHEERFUL = (
    "元气灵动的猫耳少女声线，清亮明快、情绪积极上扬，音高自然明亮，元音饱满不尖刺，"
    "吐字清脆有弹性，纯净干声。"
)
_STYLE_EXPRESSIVE = (
    "细腻灵巧的抒情少女声线，声音富于起伏和温柔的拖腔，轻声感叹与清亮高音自然过渡，"
    "咬字温柔圆润，纯净干声。"
)
_STYLE_LYRICAL = (
    "清澈干净的吟诵与长句表达，声线平稳柔和，辅音清晰不过重，元音连贯舒展，"
    "适合训练歌唱音色模型，纯净干声。"
)

_BALLAD_TEXTS = (
    "窗外的雨滴落下来的时候，空气里总是带着微凉的青草香，我就在屋檐下安静地听着雨声呀。",
    "晚风轻轻吹过树梢，把天边的云朵揉成柔软的棉絮，今晚的月亮一定会很亮很温柔吧。",
    "如果觉得累了的话，就把烦恼先放在一边，闭上眼睛听我慢慢给你讲一个温暖的小故事哦。",
    "夜深了，城市里的霓虹灯一盏一盏暗下去，只有这间小小的屋子还亮着暖黄色的灯光呢。",
    "每一片落叶都有自己的归途，就像走失的星星，最终还是会顺着银河找回它发光的位置。",
    "清晨的第一缕阳光照进窗台时，露珠在花瓣上闪闪发亮，连呼吸都变得格外轻盈甜美呀。",
    "记忆里那些闪着光的瞬间，就像玻璃罐子里收集的糖果，每次打开都能闻到甜甜的香气。",
    "你说话的声音很好听，像是夏夜里吹过湖面的晚风，让人听着听着就忍不住想要微笑起来。",
    "不管外面是刮风还是下雨，只要推开这扇门，屋里永远都有热茶和软乎乎的抱枕在等你哦。",
    "时间就像一条安静流淌的小河，把急躁的情绪慢慢冲淡，只留下最温柔最清澈的部分呢。",
    "偶尔停下来看看天边变幻的晚霞吧，橘红色的光影铺满整片天空，真的就像一幅温柔的画。",
    "在安静的午后翻开一页旧书，纸张散发着淡淡的木香，仿佛能听见时光轻轻翻页的声音。",
    "别害怕迷路呀，就算雾气把远方的路标暂时遮住了，我也会一直跟在你身边慢慢陪你走。",
    "听见钢琴弹起熟悉的旋律时，心里紧绷的弦突然就松下来了，整个人都融化在音乐里啦。",
    "雨停之后的天空常常会挂着一道淡淡的彩虹，虽然转瞬即逝，却足够让心情开心一整个下午。",
    "把今天的委屈和疲惫都交给我保管吧，等明天太阳升起的时候，一切都会重新变得明亮起来。",
    "雪花落在手心里的那一刻凉凉的，还没等你看清它的花纹，它就悄悄化作了一滴清亮的水珠。",
    "海浪一遍一遍拍打着细软的沙滩，带走踩出来的脚印，又留下亮晶晶的贝壳作为给你的礼物。",
    "其实幸福并没有那么复杂，可能只是一碗刚出锅的热汤，和一句刚好落进心坎里的晚安呀。",
    "无论走到多远的地方，只要抬头看看同一片星空，就会觉得彼此之间的距离其实一点也不远。",
)

_CHEERFUL_TEXTS = (
    "哇塞，今天的天气也太棒了吧！阳光暖洋洋地洒在身上，简直想立刻出门去兜风或者吃冰淇淋啦！",
    "快看快看，天边那朵云是不是特别像一只正在打盹的小猫咪？连尾巴翘起来的弧度都一模一样呢！",
    "好耶！终于把最麻烦的事情全部搞定啦，现在可以光明正大地躺平，享受一整晚的快乐时光咯！",
    "猜猜我今天发现了什么宝藏小店？他们家的草莓牛奶布丁又香又滑，一口下去幸福感直接爆棚呀！",
    "打起精神来呀！没有什么难题是一顿美味的夜宵解决不了的，如果有，那就再配一杯热可可吧！",
    "叮咚，你的专属元气补给站已经准时上线啦！今天也要元气满满地冲刺，绝对不能偷懒掉队哦！",
    "刚才路过面包店的时候香味飘出好远，刚出炉的可颂酥酥脆脆的，咬下去的时候还会掉渣呢！",
    "哼哼，这可难不倒我哦，只要稍微动动脑筋，这种小机关几秒钟就能轻轻松松破解掉啦！",
    "太厉害了吧！我就知道你一定能做到，这波操作简直完美得无懈可击，必须给你鼓鼓掌才行呀！",
    "周末的计划我已经全部安排妥当啦，先睡到自然醒，再去公园散步晒太阳，想想就觉得好开心！",
    "哎呀，差一点点就踩到水坑里了，还好我反应够快，像小猫一样轻巧地跳到旁边的石板上了呢！",
    "把耳机戴上，音量调到刚刚好，跟着欢快的节拍一起晃动肩膀，所有烦恼瞬间就被甩到九霄云外！",
    "新买的小彩灯串挂起来以后，整个房间立刻变得亮晶晶的，好像把一小片银河搬进了家里一样！",
    "哈哈，你刚才的表情也太有趣了吧，差点让我笑得说不出话来，再重复一遍刚才那个动作给我看嘛！",
    "春天的风软绵绵的，路边的樱花开了一整条街，花瓣随着风飘落下来的时候像下了一场粉色的雪。",
    "只要和你一起聊天，再无聊的等待都会变得特别有意思，时间不知不觉就溜走了好几个小时呢！",
)

_EXPRESSIVE_TEXTS = (
    "呜哇，怎么突然下这么大的雨呀，幸好我们提前跑进了便利店里，不然肯定要被淋成落汤鸡啦。",
    "啊——伸个大大的懒腰真的好舒服啊！连续忙了这么久，终于可以好好喘一口气休息一下了呢。",
    "咦，你有没有听见窗外好像有什么轻轻的响声？该不会是哪只路过的小动物在树枝上跳来跳去吧。",
    "嗯……让我想想看哦，这首歌的副歌部分应该怎么唱才更有感情呢？稍微放慢一点会不会更好呀。",
    "哎呀，别这样看着我啦，被你夸得都快要不好意思了，耳朵尖肯定已经偷偷变红了对不对呀。",
    "呜嗯，这颗柠檬糖比想象中酸好多哦，刚含进嘴里差点整张脸都皱在一起，不过回味又有点甜呢。",
    "啦啦啦，今天心情莫名地好得不得了，就连走路的步子都变得轻飘飘的，像是踩在云朵上一样！",
    "喂喂，可不许趁我不注意偷偷溜走哦，说好了要一直陪着我把这首长长的歌听完的，拉钩盖章！",
    "嘘——别出声，你仔细听听看，风穿过竹林的时候会发出沙沙的声响，好像大自然在轻声唱歌呢。",
    "哦呀，原来答案一直就藏在最显眼的地方呀，我们绕了这么一大圈才发现，真是太不可思议啦！",
    "呼，终于把沉甸甸的行李箱扛上楼梯了，感觉手臂都有点酸软了，快给我倒一杯冰冰凉凉的柠檬水！",
    "唉，有时候也会悄悄觉得有些孤单呢，但只要想到屏幕那头还有你在听我说话，心里马上又暖呼呼的。",
    "哇哦，烟花在夜空中炸开的那一瞬间真是太璀璨了，五颜六色的光点倒映在湖面上，美得让人屏住呼吸！",
    "唔，为什么闹钟总是在梦境最精彩的时候响起来呀，再多给我五分钟嘛，就五分钟绝对不赖床了！",
    "嘿嘿，这个小秘密只有我们两个人知道哦，绝对不能告诉其他任何人，要好好锁在心底的抽屉里。",
    "啊呀，刚才是不是不小心唱走音了？没关系没关系，清清嗓子再来一遍，这次一定给你一个完美的版本！",
)

_LYRICAL_TEXTS = (
    "一二三四五六七，七六五四三二一，清晨的微风拂过湖面，泛起一圈又一圈晶莹细碎的波纹。",
    "春花秋月何时了，江水悠悠向东流，高山上的白雪融化成清泉，穿行在幽深静谧的翠绿山谷之间。",
    "波浪起伏的音阶在空中流转，高音清亮穿透云层，中音圆润温暖人心，低音沉稳仿佛大地的呼吸。",
    "蓝天白云映照着碧绿的原野，成群的白鹭振翅飞向远方的芦苇荡，留下一串清脆悦耳的鸣叫声。",
    "雨过天晴的午后空气格外清新，青石板路上倒映着飞檐斗拱的影子，远处传来几声悠扬的古琴曲。",
    "每一声呼吸都要保持平稳放松，吐气均匀绵长，让声音自然地从胸腔共鸣延续到明亮的眉心位置。",
    "繁星点缀在深蓝色的夜幕之上，流星划破天际留下一道银白色的弧线，照亮了沉睡中的宁静山村。",
    "秋天的枫叶红得像燃烧的火炬，风一吹便沙沙作响，踩在厚厚的落叶地毯上发出清脆愉悦的声音。",
    "玻璃窗上的水雾渐渐凝结成细密的水珠，用指尖轻轻画出一颗小小的爱心，窗外世界立刻变得清晰。",
    "长长的走廊尽头是一扇半掩着的木门，温暖的阳光斜斜地铺在地板上，灰尘在光柱里安静地飞舞。",
    "无论是欢快的舞曲还是缓慢的民谣，都要用心去体会字里行间的节奏感，让每一句尾音都自然消散。",
    "远航的船只拉响了低沉的汽笛，白色的浪花在船尾翻涌散开，海鸥盘旋在桅杆上方久久不愿离去。",
    "冬日的暖阳透过薄薄的窗帘洒在书桌上，杯子里的红茶冒出袅袅白烟，带来一份难得的宁静与惬意。",
    "琴键在指尖下流畅地跳跃，从柔和的弱拍渐强到澎湃的高潮，随后又化作如泣如诉的轻声吟唱。",
    "山间的小路弯弯曲曲通向云雾深处，路旁不知名的野花悄悄绽放，散发着淡淡的、若有若无的芬芳。",
    "愿每一个认真生活的夜晚都有美梦相伴，愿每一次勇敢出发的清晨都能迎着微光抵达向往的远方。",
)


def build_corpus_utterances() -> list[UtteranceSpec]:
    specs: list[UtteranceSpec] = []
    groups = (
        ("ballad", _STYLE_BALLAD, 0.92, _BALLAD_TEXTS),
        ("cheerful", _STYLE_CHEERFUL, 1.02, _CHEERFUL_TEXTS),
        ("expressive", _STYLE_EXPRESSIVE, 0.95, _EXPRESSIVE_TEXTS),
        ("lyrical", _STYLE_LYRICAL, 0.90, _LYRICAL_TEXTS),
    )
    for style, instructions, speed, texts in groups:
        for text in texts:
            specs.append(
                UtteranceSpec(
                    style=style,
                    instructions=instructions,
                    speed=speed,
                    text=text,
                )
            )
    return specs


CORPUS_UTTERANCES = build_corpus_utterances()


def _redact_text(text: Any, *extra_secrets: str) -> str:
    """Scrub OAuth tokens, Bearer headers, and explicit secret values from text."""
    out = str(text or "")
    out = _OAUTH_TOKEN_RE.sub("[REDACTED]", out)
    out = _BEARER_RE.sub(r"\1[REDACTED]", out)
    for sec in sorted({s for s in extra_secrets if s and len(s) >= 6}, key=len, reverse=True):
        out = out.replace(sec, "[REDACTED]")
    return out


def _redact_cmd(cmd: list[str], *extra_secrets: str) -> str:
    """Format a command line safely without leaking `--env <SECRET>=<VALUE>` tokens."""
    safe_parts: list[str] = []
    redact_next = False
    for part in cmd:
        if redact_next:
            redact_next = False
            if "=" in part:
                k, v = part.split("=", 1)
                if _SECRET_ENV_KEY_RE.search(k):
                    safe_parts.append(f"{k}=[REDACTED]")
                else:
                    safe_parts.append(f"{k}={_redact_text(v, *extra_secrets)}")
            else:
                safe_parts.append(_redact_text(part, *extra_secrets))
            continue
        if part == "--env":
            redact_next = True
            safe_parts.append(part)
            continue
        if "=" in part:
            k, _ = part.split("=", 1)
            if _SECRET_ENV_KEY_RE.search(k):
                safe_parts.append(f"{k}=[REDACTED]")
                continue
        safe_parts.append(_redact_text(part, *extra_secrets))
    return " ".join(safe_parts)


def log(msg: str) -> None:
    print(f"[colab-rvc] {_redact_text(msg)}", flush=True)


def parse_env_file(path: Path) -> dict[str, str]:
    """Parse KEY=VALUE env files cleanly without leaking values."""
    if not path.is_file():
        return {}
    result: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
            val = val[1:-1]
        if key:
            result[key] = val
    return result


def _write_secret_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2)
        handle.write("\n")
    os.chmod(tmp, 0o600)
    tmp.replace(path)
    os.chmod(path, 0o600)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while buf := handle.read(1024 * 1024):
            digest.update(buf)
    return digest.hexdigest()


def _wav_duration_sec(path: Path) -> float | None:
    try:
        with path.open("rb") as handle:
            if handle.read(4) != b"RIFF":
                return None
        with wave.open(str(path), "rb") as wf:
            frames = wf.getnframes()
            rate = wf.getframerate()
            if rate <= 0:
                return None
            return frames / float(rate)
    except Exception:
        return None


def _breezeblue_tts_post(
    *,
    base_url: str,
    api_key: str,
    voice_id: str,
    model_id: str,
    text: str,
    instructions: str,
    speed: float,
    output_format: str,
    timeout: float = 90.0,
) -> bytes:
    cleaned_base = base_url.strip().rstrip("/") or "https://api.breeze.blue"
    if cleaned_base.endswith("/v1"):
        cleaned_base = cleaned_base[:-3].rstrip("/")
    voice_seg = urllib.parse.quote(voice_id.strip(), safe="")
    fmt_seg = urllib.parse.quote(output_format, safe="")
    url = f"{cleaned_base}/v1/text-to-speech/{voice_seg}?output_format={fmt_seg}"

    body: dict[str, Any] = {
        "text": text,
        "language_code": "zh",
    }
    if model_id.strip():
        body["model_id"] = model_id.strip()
    if instructions.strip():
        body["instructions"] = instructions.strip()
    if abs(speed - 1.0) > 1e-6:
        body["voice_settings"] = {"speed": round(speed, 2)}

    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "audio/wav, application/octet-stream",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read(400).decode("utf-8", errors="replace")
        raise _BreezeHttpError(exc.code, detail) from None


class _BreezeHttpError(RuntimeError):
    def __init__(self, status_code: int, detail: str) -> None:
        self.status_code = status_code
        super().__init__(f"BreezeBlue HTTP {status_code}: {detail[:200]}")


def _safe_archive_filename(path: Path) -> str:
    stem = re.sub(r"[^\w\u4e00-\u9fff-]+", "_", path.stem).strip("_") or "audio"
    return f"{stem}{path.suffix.lower()}"


def _collect_extra_audio(
    extra_dir: Path | None, prefix: str
) -> tuple[list[Path], list[dict[str, Any]]]:
    if extra_dir is None or not extra_dir.is_dir():
        return [], []
    paths = sorted(
        (
            p
            for p in extra_dir.rglob("*")
            if p.is_file()
            and not p.name.startswith(".")
            and p.suffix.lower() in SUPPORTED_AUDIO_EXTS
        ),
        key=lambda p: str(p),
    )
    records: list[dict[str, Any]] = []
    for idx, p in enumerate(paths, start=1):
        st = p.stat()
        records.append(
            {
                "name": p.relative_to(extra_dir).as_posix(),
                "arcname": f"{prefix}/{idx:03d}_{_safe_archive_filename(p)}",
                "size": st.st_size,
                "mtime_ns": st.st_mtime_ns,
            }
        )
    return paths, records


def build_dataset(
    *,
    dataset_dir: Path = DATASET_DIR,
    voice_env_path: Path = VOICE_ENV_PATH,
    force: bool = False,
    min_seconds: float = 300.0,
    tts_fn: Any = None,
    sleep_fn: Any = time.sleep,
    extra_dry_dir: Path | None = None,
    extra_songs_dir: Path | None = None,
    include_tts: bool = True,
) -> dict[str, Any]:
    """Synthesize dry Mandarin WAV clips (optional) + pack extra corpus into dataset.tar.gz."""
    extra_dry_paths, extra_dry_files = _collect_extra_audio(extra_dry_dir, "dry")
    extra_songs_paths, extra_songs_files = _collect_extra_audio(extra_songs_dir, "songs")
    if not include_tts and (len(extra_dry_paths) + len(extra_songs_paths)) < 1:
        raise ValueError(
            "include_tts=False requires at least 1 audio file in extra_dry_dir or extra_songs_dir."
        )

    dataset_dir.mkdir(parents=True, exist_ok=True)
    clips_dir = dataset_dir / "clips"
    clips_dir.mkdir(parents=True, exist_ok=True)
    tar_path = dataset_dir / "dataset.tar.gz"
    manifest_path = dataset_dir / "dataset_manifest.json"

    if not force and tar_path.is_file() and manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            tts_ok = (
                (
                    int(manifest.get("tts_clip_count", manifest.get("clip_count", 0)))
                    >= len(CORPUS_UTTERANCES)
                    and float(manifest.get("total_duration_sec", 0.0)) >= min_seconds
                )
                if include_tts
                else (len(extra_dry_files) + len(extra_songs_files)) >= 1
            )
            if (
                manifest.get("include_tts") is include_tts
                and tts_ok
                and manifest.get("extra_dry_files") == extra_dry_files
                and manifest.get("extra_songs_files") == extra_songs_files
                and _sha256_file(tar_path) == manifest.get("dataset_tar_sha256")
            ):
                log(
                    f"Dataset already built and verified ({manifest['clip_count']} clips, "
                    f"{manifest['total_duration_sec']:.1f}s); skipping synthesis."
                )
                return manifest
        except Exception:
            pass

    chosen_format = "none"
    sample_rate = 0
    total_duration = 0.0
    voice_id = ""
    model_id = ""
    tts_clips: list[Path] = []

    if include_tts:
        env = parse_env_file(voice_env_path)
        api_key = env.get("BREEZEBLUE_API_KEY", "").strip()
        voice_id = env.get("BREEZEBLUE_VOICE_ID", "").strip()
        model_id = env.get("BREEZEBLUE_MODEL_ID", "breeze-tts-2").strip() or "breeze-tts-2"
        base_url = env.get("BREEZEBLUE_BASE_URL", "https://api.breeze.blue").strip()
        if not api_key or not voice_id:
            raise RuntimeError(
                f"Missing BREEZEBLUE_API_KEY or BREEZEBLUE_VOICE_ID in {voice_env_path}"
            )

        caller = tts_fn or _breezeblue_tts_post
        chosen_format = "wav_48000"
        synthesized_count = 0
        skipped_count = 0
        utterances = CORPUS_UTTERANCES

        for idx, spec in enumerate(utterances, start=1):
            clip_path = clips_dir / f"utt_{idx:03d}.wav"
            tts_clips.append(clip_path)
            if not force and clip_path.is_file():
                existing_dur = _wav_duration_sec(clip_path)
                if existing_dur is not None and existing_dur >= 1.5:
                    if sample_rate == 0:
                        with wave.open(str(clip_path), "rb") as wf:
                            sample_rate = wf.getframerate()
                    total_duration += existing_dur
                    skipped_count += 1
                    continue

            raw_wav = b""
            last_err: Exception | None = None
            for attempt in range(4):
                try:
                    raw_wav = caller(
                        base_url=base_url,
                        api_key=api_key,
                        voice_id=voice_id,
                        model_id=model_id,
                        text=spec.text,
                        instructions=spec.instructions,
                        speed=spec.speed,
                        output_format=chosen_format,
                    )
                    break
                except _BreezeHttpError as exc:
                    last_err = exc
                    if idx == 1 and chosen_format == "wav_48000" and 400 <= exc.status_code < 429:
                        log(
                            "BreezeBlue rejected output_format=wav_48000; "
                            "falling back to wav (24kHz)."
                        )
                        chosen_format = "wav"
                        continue
                    if exc.status_code in {429, 500, 502, 503, 504} and attempt < 3:
                        delay = 1.5 * (2**attempt)
                        log(
                            f"Utterance {idx} hit HTTP {exc.status_code}; "
                            f"retrying in {delay:.1f}s..."
                        )
                        sleep_fn(delay)
                        continue
                    raise
                except Exception as exc:
                    last_err = exc
                    if attempt < 3:
                        delay = 1.5 * (2**attempt)
                        log(
                            f"Utterance {idx} error ({type(exc).__name__}); "
                            f"retrying in {delay:.1f}s..."
                        )
                        sleep_fn(delay)
                        continue
                    raise

            if not raw_wav:
                raise RuntimeError(f"Empty audio returned for utterance {idx}: {last_err}")

            tmp_clip = clip_path.with_suffix(".wav.tmp")
            tmp_clip.write_bytes(raw_wav)
            dur = _wav_duration_sec(tmp_clip)
            if dur is None or dur < 1.0:
                tmp_clip.unlink(missing_ok=True)
                raise RuntimeError(f"Invalid WAV response for utterance {idx} (dur={dur})")
            tmp_clip.replace(clip_path)

            if sample_rate == 0:
                with wave.open(str(clip_path), "rb") as wf:
                    sample_rate = wf.getframerate()
            total_duration += dur
            synthesized_count += 1
            if idx % 10 == 0 or idx == len(utterances):
                log(
                    f"Dataset progress: {idx}/{len(utterances)} clips "
                    f"(new={synthesized_count}, cached={skipped_count}, "
                    f"total={total_duration:.1f}s)"
                )
            sleep_fn(0.35)

        if total_duration < min_seconds:
            raise RuntimeError(
                f"Total dataset duration {total_duration:.1f}s is below required {min_seconds:.1f}s"
            )

    tmp_tar = tar_path.with_suffix(".tar.gz.tmp")
    with tarfile.open(tmp_tar, "w:gz") as tf:
        for clip in tts_clips:
            tf.add(clip, arcname=clip.name)
        for src_path, rec in zip(extra_dry_paths, extra_dry_files, strict=True):
            tf.add(src_path, arcname=rec["arcname"])
        for src_path, rec in zip(extra_songs_paths, extra_songs_files, strict=True):
            tf.add(src_path, arcname=rec["arcname"])
    tmp_tar.replace(tar_path)

    manifest = {
        "clip_count": len(tts_clips) + len(extra_dry_files) + len(extra_songs_files),
        "tts_clip_count": len(tts_clips),
        "include_tts": include_tts,
        "extra_dry_files": extra_dry_files,
        "extra_songs_files": extra_songs_files,
        "total_duration_sec": round(total_duration, 2),
        "sample_rate": sample_rate,
        "voice_id": voice_id,
        "model_id": model_id,
        "output_format": chosen_format,
        "dataset_tar_bytes": tar_path.stat().st_size,
        "dataset_tar_sha256": _sha256_file(tar_path),
    }
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    log(
        f"Dataset archive ready: {tar_path} "
        f"({manifest['clip_count']} clips, extra_dry={len(extra_dry_files)}, "
        f"extra_songs={len(extra_songs_files)}, tts={include_tts}, {sample_rate}Hz)"
    )
    return manifest


class ColabConnectionLostError(RuntimeError):
    """Raised when `colab` reports a dropped Jupyter WebSocket connection."""


class JobCancelledError(RuntimeError):
    """Raised when cooperative cancellation is requested via `cancel_event`."""


def _check_cancelled(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise JobCancelledError("cancelled")


def _sleep_cancellable(seconds: float, cancel_event: threading.Event | None) -> None:
    if seconds <= 0:
        _check_cancelled(cancel_event)
        return
    if cancel_event is None:
        time.sleep(seconds)
        return
    if cancel_event.wait(seconds):
        raise JobCancelledError("cancelled")


def _accepts_kwarg(fn: Callable[..., Any], name: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    return name in sig.parameters or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )


def _cancel_kwargs(fn: Callable[..., Any], cancel_event: threading.Event | None) -> dict[str, Any]:
    if cancel_event is not None and _accepts_kwarg(fn, "cancel_event"):
        return {"cancel_event": cancel_event}
    return {}


def _ensure_colab_installed() -> None:
    if not COLAB_BIN.is_file() or not COLAB_PYTHON.is_file():
        raise RuntimeError(
            f"google-colab-cli not installed at {COLAB_VENV_DIR}. "
            "Run: python3 -m venv .colab-venv && .colab-venv/bin/pip install google-colab-cli"
        )


def _colab_base_env() -> dict[str, str]:
    env = os.environ.copy()
    env["GOOGLE_APPLICATION_CREDENTIALS"] = str(COLAB_ADC_PATH)
    env["PYTHONWARNINGS"] = "ignore"
    prefer_ipv4 = env.setdefault("HAKIMI_COLAB_PREFER_IPV4", "1")
    if prefer_ipv4.strip() != "0" and COLAB_NET_SHIM_DIR.is_dir():
        shim = str(COLAB_NET_SHIM_DIR)
        existing_py = env.get("PYTHONPATH", "").strip()
        parts = [p for p in existing_py.split(os.pathsep) if p] if existing_py else []
        if shim not in parts:
            env["PYTHONPATH"] = os.pathsep.join([shim, *parts])
    return env


def _terminate_proc(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=2.0)
    except Exception:
        try:
            proc.kill()
            proc.wait(timeout=2.0)
        except Exception:
            pass


def _stream_process_with_watchdog(
    cmd: list[str],
    *,
    env: dict[str, str],
    stdin_text: str | None = None,
    idle_timeout: float | None = 600.0,
    conn_lost_grace: float = 3.0,
    stream: bool = True,
    redact_secrets: tuple[str, ...] = (),
    cancel_event: threading.Event | None = None,
) -> tuple[int, str]:
    _check_cancelled(cancel_event)
    proc = subprocess.Popen(
        cmd,
        env=env,
        stdin=subprocess.PIPE if stdin_text is not None else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
        bufsize=1,
    )
    if stdin_text is not None and proc.stdin is not None:
        try:
            proc.stdin.write(stdin_text)
            proc.stdin.close()
        except BrokenPipeError:
            pass

    q: queue.Queue[str | None] = queue.Queue()

    def _reader() -> None:
        assert proc.stdout is not None
        try:
            for line in iter(proc.stdout.readline, ""):
                q.put(line)
        except Exception:
            pass
        finally:
            q.put(None)

    thread = threading.Thread(target=_reader, daemon=True)
    thread.start()

    lines: list[str] = []
    conn_lost = False
    conn_lost_deadline: float | None = None
    last_activity = time.monotonic()

    def _close_stdout() -> None:
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except Exception:
                pass

    while True:
        if cancel_event is not None and cancel_event.is_set():
            _terminate_proc(proc)
            _close_stdout()
            raise JobCancelledError("cancelled")
        now = time.monotonic()
        wait_sec: float | None = None
        if idle_timeout is not None:
            idle_remaining = (last_activity + idle_timeout) - now
            if idle_remaining <= 0:
                if conn_lost:
                    break
                _terminate_proc(proc)
                _close_stdout()
                raise TimeoutError(
                    f"Command stalled for {idle_timeout}s: {_redact_cmd(cmd, *redact_secrets)}"
                ) from None
            wait_sec = idle_remaining
        if conn_lost_deadline is not None:
            remaining = conn_lost_deadline - now
            if remaining <= 0:
                break
            wait_sec = min(remaining, wait_sec) if wait_sec is not None else remaining
        if cancel_event is not None:
            wait_sec = min(wait_sec, 0.25) if wait_sec is not None else 0.25
        try:
            item = q.get(timeout=wait_sec)
        except queue.Empty:
            if cancel_event is not None and cancel_event.is_set():
                _terminate_proc(proc)
                _close_stdout()
                raise JobCancelledError("cancelled") from None
            now_after = time.monotonic()
            if conn_lost_deadline is not None and now_after >= conn_lost_deadline:
                break
            if idle_timeout is not None and now_after - last_activity >= idle_timeout:
                if conn_lost:
                    break
                _terminate_proc(proc)
                _close_stdout()
                raise TimeoutError(
                    f"Command stalled for {idle_timeout}s: {_redact_cmd(cmd, *redact_secrets)}"
                ) from None
            continue

        if item is None:
            break
        last_activity = time.monotonic()
        safe_item = _redact_text(item, *redact_secrets)
        if stream:
            sys.stdout.write(safe_item)
            sys.stdout.flush()
        lines.append(safe_item)
        if not conn_lost and "Connection was lost." in item:
            conn_lost = True
            conn_lost_deadline = time.monotonic() + conn_lost_grace

    if conn_lost:
        _terminate_proc(proc)
        _close_stdout()
        raise ColabConnectionLostError("Colab WebSocket connection was lost.")

    try:
        rc = proc.wait(timeout=10.0)
    except subprocess.TimeoutExpired:
        _terminate_proc(proc)
        rc = proc.wait()
    _close_stdout()
    return rc, "".join(lines)


def _run_colab(
    args: list[str],
    *,
    require_adc: bool = True,
    check: bool = True,
    stream: bool = True,
    stdin_text: str | None = None,
    idle_timeout: float | None = 600.0,
    redact_secrets: tuple[str, ...] = (),
    cancel_event: threading.Event | None = None,
) -> tuple[int, str]:
    _check_cancelled(cancel_event)
    _ensure_colab_installed()
    if require_adc and not COLAB_ADC_PATH.is_file():
        raise RuntimeError(
            f"Colab ADC credentials missing at {COLAB_ADC_PATH}. "
            "Run `auth --start` and `auth --code <CODE>` first."
        )
    cmd = [str(COLAB_BIN), "--auth", "adc", *args]
    env = _colab_base_env()
    rc, output = _stream_process_with_watchdog(
        cmd,
        env=env,
        stdin_text=stdin_text,
        idle_timeout=idle_timeout,
        stream=stream,
        redact_secrets=redact_secrets,
        cancel_event=cancel_event,
    )
    if check and rc != 0:
        detail = ""
        if output and not stream:
            lines = [ln.strip() for ln in output.splitlines() if ln.strip()]
            if lines:
                detail = f": {_redact_text(lines[-1], *redact_secrets)[:240]}"
        raise RuntimeError(f"colab {_redact_cmd(args, *redact_secrets)} failed (exit {rc}){detail}")
    return rc, output


def auth_start(
    *,
    pending_path: Path = COLAB_OAUTH_PENDING_PATH,
    colab_python: Path = COLAB_PYTHON,
) -> str:
    """Generate a Google OAuth URL and persist PKCE code_verifier for `auth --code`."""
    _ensure_colab_installed()
    script = """import json, os, sys
from importlib import resources
from google_auth_oauthlib.flow import InstalledAppFlow
from colab_cli.auth import PUBLIC_SCOPES, REMOTE_REDIRECT_URI

cfg_path = os.path.expanduser("~/.colab-cli-oauth-config.json")
if os.path.exists(cfg_path):
    with open(cfg_path, encoding="utf-8") as f:
        client_config = json.load(f)
else:
    cfg_res = resources.files("colab_cli").joinpath("oauth_config.json")
    client_config = json.loads(cfg_res.read_text())

flow = InstalledAppFlow.from_client_config(client_config, PUBLIC_SCOPES)
flow.redirect_uri = REMOTE_REDIRECT_URI
auth_url, state = flow.authorization_url(prompt="consent", token_usage="remote")
print(json.dumps({"auth_url": auth_url, "code_verifier": flow.code_verifier, "state": state}))
"""
    proc = subprocess.run(
        [str(colab_python), "-c", script],
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    _write_secret_json(
        pending_path,
        {
            "code_verifier": payload["code_verifier"],
            "state": payload["state"],
        },
    )
    auth_url = str(payload["auth_url"])
    print("\n=== Google Colab OAuth Authorization URL ===")
    print(auth_url)
    print("============================================\n", flush=True)
    return auth_url


def auth_exchange_code(
    code: str,
    *,
    pending_path: Path = COLAB_OAUTH_PENDING_PATH,
    adc_path: Path = COLAB_ADC_PATH,
    colab_python: Path = COLAB_PYTHON,
) -> None:
    """Exchange pasted OAuth code using saved PKCE code_verifier into secrets/colab-adc.json."""
    _ensure_colab_installed()
    cleaned_code = code.strip()
    if not cleaned_code:
        raise ValueError("Authorization code cannot be empty")
    if not pending_path.is_file():
        raise FileNotFoundError(
            f"Pending OAuth state not found at {pending_path}. Run `auth --start` first."
        )
    pending = json.loads(pending_path.read_text(encoding="utf-8"))

    script = """import json, os, sys
from importlib import resources
from google_auth_oauthlib.flow import InstalledAppFlow
from colab_cli.auth import PUBLIC_SCOPES, REMOTE_REDIRECT_URI

code = sys.stdin.read().strip()
code_verifier = sys.argv[1]

cfg_path = os.path.expanduser("~/.colab-cli-oauth-config.json")
if os.path.exists(cfg_path):
    with open(cfg_path, encoding="utf-8") as f:
        client_config = json.load(f)
else:
    cfg_res = resources.files("colab_cli").joinpath("oauth_config.json")
    client_config = json.loads(cfg_res.read_text())

flow = InstalledAppFlow.from_client_config(
    client_config, PUBLIC_SCOPES, autogenerate_code_verifier=False
)
flow.redirect_uri = REMOTE_REDIRECT_URI
flow.code_verifier = code_verifier
flow.oauth2session.scope = None
token = flow.fetch_token(code=code)
flow.oauth2session.scope = token.get("scope")
creds = flow.credentials
if not creds.refresh_token:
    raise RuntimeError("Google did not return a refresh_token; please retry auth --start.")

adc = {
    "type": "authorized_user",
    "client_id": creds.client_id,
    "client_secret": creds.client_secret,
    "refresh_token": creds.refresh_token,
    "token_uri": creds.token_uri or "https://oauth2.googleapis.com/token",
    "scopes": list(creds.scopes or PUBLIC_SCOPES),
}
print(json.dumps(adc))
"""
    proc = subprocess.run(
        [str(colab_python), "-c", script, str(pending["code_verifier"])],
        input=cleaned_code,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"OAuth token exchange failed: {proc.stderr.strip()}")
    adc_payload = json.loads(proc.stdout.strip().splitlines()[-1])
    _write_secret_json(adc_path, adc_payload)
    pending_path.unlink(missing_ok=True)
    log(f"Saved Colab ADC credentials to {adc_path} (mode 0600).")
    _run_colab(["whoami"])
    _run_colab(["usage"], check=False)


def _parse_prefixed_json(output: str, prefix: str) -> dict[str, Any] | None:
    for line in reversed(output.splitlines()):
        stripped = line.strip()
        if stripped.startswith(prefix):
            raw = stripped[len(prefix) :].strip()
            try:
                parsed = json.loads(raw)
                return parsed if isinstance(parsed, dict) else None
            except ValueError:
                return None
    return None


def _push_remote_secrets_file(
    session: str,
    secret_env: dict[str, str],
    *,
    redact_secrets: tuple[str, ...] = (),
    cancel_event: threading.Event | None = None,
) -> str:
    """Push sensitive env vars via a 0600 file so tokens stay out of /proc/<pid>/cmdline."""
    remote_path = f"/tmp/.hakimi_sec_{uuid.uuid4().hex}.json"
    with tempfile.TemporaryDirectory(prefix="hakimi_sec_") as tmp:
        local_path = Path(tmp) / "secrets.json"
        _write_secret_json(local_path, secret_env)
        _run_colab(
            ["upload", "-s", session, str(local_path), remote_path],
            check=True,
            stream=False,
            idle_timeout=60.0,
            redact_secrets=redact_secrets,
            **_cancel_kwargs(_run_colab, cancel_event),
        )
    return remote_path


def exec_remote_worker(
    session: str,
    action: str,
    env_vars: dict[str, str] | None = None,
    *,
    cancel_event: threading.Event | None = None,
    remote_script_path: Path | None = None,
) -> str:
    """Execute a remote Colab worker script on the session and verify sentinel."""
    _check_cancelled(cancel_event)
    script_path = remote_script_path if remote_script_path is not None else REMOTE_WORKER_PATH
    base_args = ["exec", "-s", session, "--timeout", "0", "--env", f"HAKIMI_COLAB_ACTION={action}"]
    secret_env: dict[str, str] = {}
    secrets_list: list[str] = []
    for k, v in (env_vars or {}).items():
        val = str(v)
        if _SECRET_ENV_KEY_RE.search(k):
            secret_env[k] = val
            if len(val) >= 6:
                secrets_list.append(val)
        else:
            base_args.extend(["--env", f"{k}={val}"])
    redact_secrets = tuple(secrets_list)

    max_attempts = 3 if action in {"setup", "reassemble", "split"} else 1
    output = ""
    for attempt in range(1, max_attempts + 1):
        _check_cancelled(cancel_event)
        args = list(base_args)
        if secret_env:
            remote_sec_path = _push_remote_secrets_file(
                session,
                secret_env,
                redact_secrets=redact_secrets,
                cancel_event=cancel_event,
            )
            args.extend(["--env", f"HAKIMI_SECRETS_FILE={remote_sec_path}"])
        args.extend(["-f", str(script_path)])
        try:
            _, output = _run_colab(
                args,
                check=True,
                stream=True,
                idle_timeout=600.0,
                redact_secrets=redact_secrets,
                **_cancel_kwargs(_run_colab, cancel_event),
            )
            break
        except (ColabConnectionLostError, TimeoutError) as exc:
            if attempt >= max_attempts:
                raise
            log(
                f"Transient Colab failure during '{action}' "
                f"(attempt {attempt}/{max_attempts}: {_redact_text(exc, *redact_secrets)}); "
                "retrying in 5s..."
            )
            _sleep_cancellable(5.0, cancel_event)

    for line in reversed(output.splitlines()):
        if line.startswith(STATUS_ERR_PREFIX):
            err_tail = _redact_text(line[len(STATUS_ERR_PREFIX) :], *redact_secrets)
            raise RuntimeError(f"Remote worker action '{action}' failed: {err_tail}")
    if STATUS_OK_MARKER not in output:
        raise RuntimeError(f"Remote worker action '{action}' did not emit {STATUS_OK_MARKER}")
    return output


def probe_warm_session(session: str) -> dict[str, Any]:
    """Check whether a warm-kept Colab session is responsive and setup-ready per capability."""
    code = (
        "import json\n"
        "from pathlib import Path\n"
        "sep_ready = (\n"
        "    (Path('/content/.hakimi_sep_setup_done').is_file() "
        "or Path('/content/.hakimi_setup_done').is_file())\n"
        "    and Path('/content/sep-venv/bin/python').exists()\n"
        ")\n"
        "svc_ready = (\n"
        "    Path('/content/.hakimi_svc_setup_done').is_file()\n"
        "    and Path('/content/svc-venv/bin/python').exists()\n"
        ")\n"
        "rvc_ready = (\n"
        "    Path('/content/.hakimi_setup_done').is_file()\n"
        "    and Path('/content/rvc-venv/bin/python').exists()\n"
        "    and Path('/content/sep-venv/bin/python').exists()\n"
        ")\n"
        "whisper_ready = (\n"
        "    Path('/content/.hakimi_whisper_setup_done').is_file()\n"
        "    and Path('/content/whisper-venv/bin/python').exists()\n"
        ")\n"
        "ready = bool(rvc_ready or (sep_ready and svc_ready))\n"
        "payload = json.dumps({\n"
        "    'ok': True,\n"
        "    'setup_ready': ready,\n"
        "    'sep_ready': sep_ready,\n"
        "    'svc_ready': svc_ready,\n"
        "    'rvc_ready': rvc_ready,\n"
        "    'whisper_ready': whisper_ready,\n"
        "})\n"
        "print('__HAKIMI_WARM_PROBE__=' + payload, flush=True)\n"
    )
    unhealthy = {
        "healthy": False,
        "setup_ready": False,
        "sep_ready": False,
        "svc_ready": False,
        "rvc_ready": False,
    }
    try:
        rc, out = _run_colab(
            ["exec", "-s", session, "--timeout", "25"],
            stdin_text=code,
            stream=False,
            idle_timeout=25.0,
            check=False,
        )
    except Exception:
        return unhealthy
    if rc != 0:
        return unhealthy
    parsed = _parse_prefixed_json(out, "__HAKIMI_WARM_PROBE__=")
    if not parsed or not parsed.get("ok"):
        return unhealthy
    setup_ready = bool(parsed.get("setup_ready"))
    res: dict[str, Any] = {
        "healthy": True,
        "setup_ready": setup_ready,
        "sep_ready": bool(parsed.get("sep_ready", setup_ready)),
        "svc_ready": bool(parsed.get("svc_ready", False)),
        "rvc_ready": bool(parsed.get("rvc_ready", setup_ready)),
    }
    if "whisper_ready" in parsed:
        res["whisper_ready"] = bool(parsed.get("whisper_ready"))
    return res


def _ensure_remote_dirs(
    session: str,
    remote_dirs: list[str],
    *,
    cancel_event: threading.Event | None = None,
) -> None:
    literal = json.dumps(remote_dirs)
    code = f"import os\nfor d in {literal}: os.makedirs(d, exist_ok=True)\n"
    last_err: Exception | None = None
    for attempt in range(1, 4):
        _check_cancelled(cancel_event)
        try:
            _run_colab(
                ["exec", "-s", session, "--timeout", "60"],
                stdin_text=code,
                stream=False,
                idle_timeout=60.0,
                **_cancel_kwargs(_run_colab, cancel_event),
            )
            return
        except JobCancelledError:
            raise
        except Exception as exc:
            last_err = exc
            if attempt < 3:
                log(f"Creating remote dirs failed (attempt {attempt}/3: {exc}); retrying in 4s...")
                _sleep_cancellable(4.0, cancel_event)
    raise RuntimeError(f"Failed creating remote dirs: {last_err}")


def upload_file_chunked(
    session: str,
    local_path: Path,
    remote_path: str,
    *,
    chunk_mb: int = DEFAULT_CHUNK_MB,
    tag: str | None = None,
    cancel_event: threading.Event | None = None,
) -> None:
    """Upload a file to Colab, chunking with SHA-256 verification when larger than chunk_mb."""
    _check_cancelled(cancel_event)
    if not local_path.is_file():
        raise FileNotFoundError(f"Local file to upload not found: {local_path}")
    remote_parent = str(Path(remote_path).parent)
    chunk_bytes = max(1, int(chunk_mb)) * 1024 * 1024
    size = local_path.stat().st_size

    if size <= chunk_bytes:
        _ensure_remote_dirs(session, [remote_parent], cancel_event=cancel_event)
        log(f"Uploading {local_path.name} ({size} B) -> {remote_path}...")
        _run_colab(
            ["upload", "-s", session, str(local_path), remote_path],
            idle_timeout=90.0,
            **_cancel_kwargs(_run_colab, cancel_event),
        )
        return

    safe_tag = re.sub(r"[^A-Za-z0-9_.-]+", "_", tag or local_path.stem)
    remote_chunk_dir = f"/content/in_chunks/{safe_tag}"
    _ensure_remote_dirs(session, [remote_parent, remote_chunk_dir], cancel_event=cancel_event)
    expected_sha = _sha256_file(local_path)

    with tempfile.TemporaryDirectory(prefix="hakimi_up_") as tmp:
        tmp_dir = Path(tmp)
        parts: list[Path] = []
        with local_path.open("rb") as src:
            idx = 0
            while data := src.read(chunk_bytes):
                part = tmp_dir / f"part_{idx:03d}"
                part.write_bytes(data)
                parts.append(part)
                idx += 1

        log(f"Uploading {local_path.name} ({size} B) in {len(parts)} chunk(s)...")
        for i, part in enumerate(parts, start=1):
            _check_cancelled(cancel_event)
            log(f"  chunk {i}/{len(parts)}: {part.name} ({part.stat().st_size} B)")
            _run_colab(
                ["upload", "-s", session, str(part), f"{remote_chunk_dir}/{part.name}"],
                idle_timeout=90.0,
                **_cancel_kwargs(_run_colab, cancel_event),
            )

    exec_remote_worker(
        session,
        "reassemble",
        {
            "HAKIMI_CHUNK_DIR": remote_chunk_dir,
            "HAKIMI_OUTPUT_PATH": remote_path,
            "HAKIMI_EXPECTED_SHA256": expected_sha,
        },
        **_cancel_kwargs(exec_remote_worker, cancel_event),
    )


def download_chunked_dir(
    session: str,
    remote_chunk_dir: str,
    local_output_path: Path,
    *,
    cancel_event: threading.Event | None = None,
) -> Path:
    """Download a remote chunked directory, reassemble, and verify SHA-256."""
    _check_cancelled(cancel_event)
    local_output_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="hakimi_dl_") as tmp:
        tmp_dir = Path(tmp)
        manifest_local = tmp_dir / "manifest.json"
        _run_colab(
            ["download", "-s", session, f"{remote_chunk_dir}/manifest.json", str(manifest_local)],
            idle_timeout=90.0,
            **_cancel_kwargs(_run_colab, cancel_event),
        )
        manifest = json.loads(manifest_local.read_text(encoding="utf-8"))
        chunks: list[str] = list(manifest["chunks"])
        expected_sha = str(manifest["sha256"])

        tmp_out = tmp_dir / "reassembled.bin"
        digest = hashlib.sha256()
        with tmp_out.open("wb") as dst:
            for idx, part_name in enumerate(chunks, start=1):
                _check_cancelled(cancel_event)
                part_local = tmp_dir / part_name
                log(f"Downloading {manifest['filename']} chunk {idx}/{len(chunks)}...")
                _run_colab(
                    ["download", "-s", session, f"{remote_chunk_dir}/{part_name}", str(part_local)],
                    idle_timeout=90.0,
                    **_cancel_kwargs(_run_colab, cancel_event),
                )
                data = part_local.read_bytes()
                digest.update(data)
                dst.write(data)

        actual_sha = digest.hexdigest()
        if actual_sha.lower() != expected_sha.lower():
            raise ValueError(
                f"Download SHA-256 mismatch for {local_output_path.name}: "
                f"expected {expected_sha}, got {actual_sha}"
            )
        shutil.move(str(tmp_out), str(local_output_path))
    log(f"Downloaded & verified {local_output_path} ({local_output_path.stat().st_size} B)")
    return local_output_path


def _wait_kernel_ready(
    session: str,
    *,
    retries: int = 3,
    cancel_event: threading.Event | None = None,
) -> None:
    """Wait briefly for a newly-booted Colab runtime's Jupyter kernel WebSocket."""
    _sleep_cancellable(4.0, cancel_event)
    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        _check_cancelled(cancel_event)
        try:
            _, out = _run_colab(
                ["exec", "-s", session, "--timeout", "60"],
                stdin_text='print("__READY__", flush=True)\n',
                stream=False,
                idle_timeout=60.0,
                **_cancel_kwargs(_run_colab, cancel_event),
            )
            if "__READY__" in out:
                log(f"Colab kernel warmup confirmed for '{session}'.")
                return
            last_err = RuntimeError(f"Kernel warmup output missing __READY__: {out[:200]}")
        except JobCancelledError:
            raise
        except Exception as exc:
            last_err = exc
        if attempt < retries:
            log(f"Kernel warmup attempt {attempt}/{retries} failed ({last_err}); retrying in 5s...")
            _sleep_cancellable(5.0, cancel_event)
    raise RuntimeError(f"Colab kernel failed warmup after {retries} attempts: {last_err}")


def provision_gpu(
    session: str,
    *,
    gpu: str = "L4",
    strict_gpu: bool = False,
    high_mem: bool = False,
    cancel_event: threading.Event | None = None,
) -> str:
    """Provision a Colab GPU runtime, supporting comma-separated fallbacks (e.g. H100,A100)."""
    _check_cancelled(cancel_event)
    if "," in gpu:
        candidates = [part.strip() for part in gpu.split(",") if part.strip()]
        if not candidates:
            raise ValueError(f"Invalid --gpu specification: {gpu!r}")
    else:
        candidates = [gpu] if (strict_gpu or gpu.upper() == "T4") else [gpu, "T4"]
    last_err: Exception | None = None
    for idx, accel in enumerate(candidates):
        _check_cancelled(cancel_event)
        is_last = idx == len(candidates) - 1
        prov_idle_timeout = (
            PROVISION_FINAL_IDLE_TIMEOUT_SEC if is_last else PROVISION_FALLBACK_IDLE_TIMEOUT_SEC
        )
        cmd = ["new", "-s", session, "--gpu", accel]
        if high_mem and accel.upper() != "L4":
            cmd.append("--high-mem")
        created = False
        try:
            log(f"Provisioning Colab session '{session}' with GPU={accel}...")
            _run_colab(
                cmd,
                idle_timeout=prov_idle_timeout,
                **_cancel_kwargs(_run_colab, cancel_event),
            )
            created = True
            _wait_kernel_ready(session, retries=3, cancel_event=cancel_event)
            return accel
        except JobCancelledError:
            if created:
                stop_session(session)
            raise
        except Exception as exc:
            last_err = exc
            log(f"Failed provisioning GPU={accel}: {exc}")
            if created:
                stop_session(session)
    raise RuntimeError(f"Could not provision Colab GPU ({candidates}): {last_err}")


_STOP_SESSION_LOCK = threading.Lock()
_STOPPING_SESSIONS: set[str] = set()


def stop_session(session: str) -> None:
    clean_session = str(session or "").strip()
    if not clean_session:
        return
    with _STOP_SESSION_LOCK:
        if clean_session in _STOPPING_SESSIONS:
            log(
                f"Stop already in progress for Colab session '{clean_session}'; skipping duplicate."
            )
            return
        _STOPPING_SESSIONS.add(clean_session)
    log(f"Stopping Colab session '{clean_session}'...")
    try:
        rc, output = _run_colab(["stop", "-s", clean_session], check=False, idle_timeout=90.0)
        if rc != 0:
            low = output.lower()
            if "not found" in low or "no active session" in low:
                log(f"Colab session '{clean_session}' already terminated.")
            else:
                tail = output.strip().splitlines()[-1] if output.strip() else f"exit={rc}"
                log(f"Warning: colab stop returned {rc}: {tail[:240]}")
    except Exception as exc:
        log(f"Warning: colab stop failed ({exc})")
    finally:
        with _STOP_SESSION_LOCK:
            _STOPPING_SESSIONS.discard(clean_session)


def parse_colab_usage() -> dict[str, Any]:
    """Query Colab ADC account CU balance and active sessions safely (never returns tokens)."""
    try:
        _ensure_colab_installed()
    except Exception as exc:
        return {
            "reachable": False,
            "compute_units": None,
            "usage_rate": None,
            "active_sessions": 0,
            "sessions": [],
            "error": str(exc)[:160],
        }
    if not COLAB_ADC_PATH.is_file():
        return {
            "reachable": False,
            "compute_units": None,
            "usage_rate": None,
            "active_sessions": 0,
            "sessions": [],
            "error": "colab_adc_missing",
        }
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            fut_u = pool.submit(_run_colab, ["usage"], check=False, stream=False, idle_timeout=30.0)
            fut_s = pool.submit(
                _run_colab, ["sessions"], check=False, stream=False, idle_timeout=30.0
            )
            rc_u, out_u = fut_u.result()
            rc_s, out_s = fut_s.result()
    except Exception as exc:
        return {
            "reachable": False,
            "compute_units": None,
            "usage_rate": None,
            "active_sessions": 0,
            "sessions": [],
            "error": f"colab_cli_error:{type(exc).__name__}",
        }

    cu_balance: float | None = None
    usage_rate: float | None = None
    active_assignments = 0
    if m_cu := re.search(r"Current balance:\s*([0-9]+(?:\.[0-9]+)?)", out_u):
        cu_balance = float(m_cu.group(1))
    if m_rate := re.search(r"Usage rate:\s*([0-9]+(?:\.[0-9]+)?)", out_u):
        usage_rate = float(m_rate.group(1))
    if m_act := re.search(r"Active assignments:\s*([0-9]+)", out_u):
        active_assignments = int(m_act.group(1))

    sessions: list[str] = []
    if rc_s == 0:
        for line in out_s.splitlines():
            clean = line.strip()
            if not clean or clean.startswith(("[colab]", "Name", "-", "=")):
                continue
            token = clean.split()[0]
            if re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", token) and token.lower() not in {
                "no",
                "active",
                "session",
            }:
                sessions.append(token)

    return {
        "reachable": rc_u == 0,
        "compute_units": cu_balance,
        "usage_rate": usage_rate,
        "active_sessions": max(active_assignments, len(sessions)),
        "sessions": sessions,
        "error": None if rc_u == 0 else "colab_usage_failed",
    }


def stop_all_sessions(extra_sessions: list[str] | None = None) -> dict[str, Any]:
    """Terminate all active Colab sessions reported by `colab sessions` plus known targets."""
    usage = parse_colab_usage()
    targets: list[str] = []
    for name in [*(usage.get("sessions") or []), *(extra_sessions or []), "hakimi-rvc"]:
        clean = str(name or "").strip()
        if clean and clean not in targets:
            targets.append(clean)
    stopped: list[str] = []
    for sess in targets:
        try:
            rc, _ = _run_colab(["stop", "-s", sess], check=False, stream=False, idle_timeout=60.0)
            if rc == 0:
                stopped.append(sess)
        except Exception:
            pass
    return {"terminated_sessions": len(stopped), "sessions": stopped}


def _validate_backing_gain_db(value: float) -> float:
    """Validate finite non-bool numeric backing_gain_db and clamp to [-24.0, -6.0] dB."""
    if isinstance(value, bool):
        raise ValueError("backing_gain_db must be numeric, not bool")
    try:
        val = float(value)
    except (TypeError, ValueError):
        raise ValueError("backing_gain_db must be a finite float") from None
    if not math.isfinite(val):
        raise ValueError("backing_gain_db must be finite")
    return max(MIN_BACKING_GAIN_DB, min(MAX_BACKING_GAIN_DB, val))


def _validate_bool_flag(name: str, value: Any) -> None:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a boolean")


def _validate_cover_engine(engine: str) -> str:
    norm = str(engine or "").strip().lower()
    if norm not in VALID_COVER_ENGINES:
        raise ValueError(f"Unsupported cover engine: {engine!r}")
    return norm


def _validate_svc_steps(steps: int | None) -> int | None:
    if steps is None:
        return None
    if isinstance(steps, bool) or not isinstance(steps, int):
        raise ValueError("svc_steps must be an integer, not bool")
    if not (MIN_SVC_STEPS <= steps <= MAX_SVC_STEPS):
        raise ValueError(f"svc_steps must be between {MIN_SVC_STEPS} and {MAX_SVC_STEPS}")
    return steps


@dataclass
class _SetupCacheOutcome:
    weight_cache_hit: bool | None = None
    weight_cache_written: bool = False
    weight_cache_has_sep: bool = False
    weight_cache_has_svc: bool = False
    venv_cache_hit: bool | None = None
    venv_cache_written: bool = False


@dataclass
class _CoverLocalResolvers:
    source_path: Path | None = None
    pth_path: Path | None = None
    index_path: Path | None = None
    ref_audio_path: Path | None = None
    ensure_local_source_fn: Callable[[], Path] | None = None
    ensure_local_model_fn: Callable[[], tuple[Path, Path]] | None = None
    ensure_local_ref_fn: Callable[[], Path] | None = None

    def resolve_source(self) -> Path:
        if self.source_path is not None and self.source_path.is_file():
            return self.source_path
        if self.ensure_local_source_fn is not None:
            self.source_path = self.ensure_local_source_fn()
            return self.source_path
        raise FileNotFoundError("Local source audio unavailable for WS fallback")

    def resolve_model(self) -> tuple[Path, Path]:
        if (
            self.pth_path is not None
            and self.index_path is not None
            and self.pth_path.is_file()
            and self.index_path.is_file()
        ):
            return self.pth_path, self.index_path
        if self.ensure_local_model_fn is not None:
            self.pth_path, self.index_path = self.ensure_local_model_fn()
            return self.pth_path, self.index_path
        raise FileNotFoundError("Local RVC model files unavailable for WS fallback")

    def resolve_ref(self) -> Path:
        if self.ref_audio_path is not None and self.ref_audio_path.is_file():
            return self.ref_audio_path
        if self.ensure_local_ref_fn is not None:
            self.ref_audio_path = self.ensure_local_ref_fn()
            return self.ref_audio_path
        raise FileNotFoundError("Local SVC reference voice unavailable for WS fallback")


@dataclass
class _CoverTransferPlan:
    is_rvc: bool
    remote_pth: str
    remote_idx: str
    remote_ref: str
    remote_source: str
    use_direct_model: bool
    use_direct_ref: bool
    use_direct_source: bool
    use_direct_outputs: bool

    @property
    def has_direct_input(self) -> bool:
        return self.use_direct_source or self.use_direct_model or self.use_direct_ref


def _validate_cover_params(
    *,
    skip_backing: bool,
    skip_dereverb: bool,
    backing_gain_db: float,
    svc_steps: int | None,
    svc_cfg: float,
) -> tuple[float, int | None, float]:
    _validate_bool_flag("skip_backing", skip_backing)
    _validate_bool_flag("skip_dereverb", skip_dereverb)
    clamped_backing_gain_db = _validate_backing_gain_db(backing_gain_db)
    validated_steps = _validate_svc_steps(svc_steps)
    if isinstance(svc_cfg, bool) or not math.isfinite(float(svc_cfg)):
        raise ValueError("svc_cfg must be a finite float")
    clamped_svc_cfg = max(0.0, min(1.5, float(svc_cfg)))
    return clamped_backing_gain_db, validated_steps, clamped_svc_cfg


def _resolve_effective_cover_engine(
    engine: str | None,
    *,
    resolvers: _CoverLocalResolvers,
    drive_ref_audio_file_id: str,
    drive_pth_file_id: str,
    drive_index_file_id: str,
) -> str:
    if engine is not None and str(engine).strip():
        return _validate_cover_engine(engine)
    has_ref_hint = bool(
        resolvers.ref_audio_path is not None
        or drive_ref_audio_file_id
        or resolvers.ensure_local_ref_fn is not None
    )
    has_rvc_hint = bool(
        resolvers.pth_path is not None
        or resolvers.index_path is not None
        or drive_pth_file_id
        or drive_index_file_id
        or resolvers.ensure_local_model_fn is not None
    )
    return "rvc" if (has_rvc_hint and not has_ref_hint) else DEFAULT_COVER_ENGINE


def _is_profile_setup_ready(
    is_rvc: bool,
    *,
    reused_setup_ready: bool,
    reused_sep_ready: bool | None,
    reused_svc_ready: bool | None,
    reused_rvc_ready: bool | None,
) -> bool:
    if is_rvc:
        return reused_rvc_ready if reused_rvc_ready is not None else reused_setup_ready
    eff_sep = reused_sep_ready if reused_sep_ready is not None else reused_setup_ready
    eff_svc = reused_svc_ready if reused_svc_ready is not None else reused_setup_ready
    return bool(eff_sep and eff_svc)


def _build_setup_env(
    *,
    setup_mode: str,
    drive_access_token: str,
    cache_folder_id: str,
    cache_weights_file_id: str,
    cache_weights_sha256: str,
    include_venv_cache: bool,
    cache_venv_enabled: bool,
    cache_venv_file_id: str = "",
    cache_venv_sha256: str = "",
    cache_venv_fingerprint: str = "",
    cache_writeback: bool = False,
) -> dict[str, str]:
    setup_env: dict[str, str] = {"HAKIMI_SETUP_MODE": setup_mode}
    if not (drive_access_token and (cache_folder_id or cache_weights_file_id)):
        return setup_env
    setup_env["HAKIMI_DRIVE_ACCESS_TOKEN"] = drive_access_token
    optional_pairs = (
        ("HAKIMI_CACHE_FOLDER_ID", cache_folder_id),
        ("HAKIMI_CACHE_WEIGHTS_FILE_ID", cache_weights_file_id),
        ("HAKIMI_CACHE_WEIGHTS_SHA256", cache_weights_sha256),
        ("HAKIMI_CACHE_VENV_ENABLED", "1" if (include_venv_cache and cache_venv_enabled) else ""),
        ("HAKIMI_CACHE_VENV_FILE_ID", cache_venv_file_id if include_venv_cache else ""),
        ("HAKIMI_CACHE_VENV_SHA256", cache_venv_sha256 if include_venv_cache else ""),
        ("HAKIMI_CACHE_VENV_FINGERPRINT", cache_venv_fingerprint if include_venv_cache else ""),
        ("HAKIMI_CACHE_WRITEBACK", "1" if cache_writeback else ""),
    )
    for key, val in optional_pairs:
        if val:
            setup_env[key] = val
    return setup_env


def _parse_setup_cache_status(setup_out: str) -> _SetupCacheOutcome:
    c_stat = _parse_prefixed_json(setup_out, CACHE_STATUS_PREFIX) or {}
    return _SetupCacheOutcome(
        weight_cache_hit=(
            bool(c_stat.get("weight_cache_hit"))
            if c_stat.get("weight_cache_hit") is not None
            else None
        ),
        weight_cache_written=bool(c_stat.get("weight_cache_written")),
        weight_cache_has_sep=bool(c_stat.get("weight_cache_has_sep_models")),
        weight_cache_has_svc=bool(c_stat.get("weight_cache_has_svc_models")),
        venv_cache_hit=(
            bool(c_stat.get("venv_cache_hit")) if c_stat.get("venv_cache_hit") is not None else None
        ),
        venv_cache_written=bool(c_stat.get("venv_cache_written")),
    )


def _run_remote_setup_stage(
    session: str,
    *,
    setup_mode: str,
    drive_access_token: str,
    cache_folder_id: str,
    cache_weights_file_id: str,
    cache_weights_sha256: str,
    include_venv_cache: bool,
    cache_venv_enabled: bool,
    cache_venv_file_id: str = "",
    cache_venv_sha256: str = "",
    cache_venv_fingerprint: str = "",
    cache_writeback: bool = False,
    cancel_event: threading.Event | None = None,
) -> _SetupCacheOutcome:
    setup_env = _build_setup_env(
        setup_mode=setup_mode,
        drive_access_token=drive_access_token,
        cache_folder_id=cache_folder_id,
        cache_weights_file_id=cache_weights_file_id,
        cache_weights_sha256=cache_weights_sha256,
        include_venv_cache=include_venv_cache,
        cache_venv_enabled=cache_venv_enabled,
        cache_venv_file_id=cache_venv_file_id,
        cache_venv_sha256=cache_venv_sha256,
        cache_venv_fingerprint=cache_venv_fingerprint,
        cache_writeback=cache_writeback,
    )
    setup_out = exec_remote_worker(
        session, "setup", setup_env, **_cancel_kwargs(exec_remote_worker, cancel_event)
    )
    return _parse_setup_cache_status(setup_out)


def _make_acceleration_dict(
    *,
    drive_direct: bool,
    drive_direct_fallback: bool,
    warm_reused: bool,
    cache: _SetupCacheOutcome,
) -> dict[str, Any]:
    return {
        "drive_direct": drive_direct,
        "drive_direct_fallback": drive_direct_fallback,
        "warm_reused": warm_reused,
        "weight_cache_hit": cache.weight_cache_hit,
        "weight_cache_written": cache.weight_cache_written,
        "venv_cache_hit": cache.venv_cache_hit,
        "venv_cache_written": cache.venv_cache_written,
    }


def _upload_rvc_model_ws(
    session: str,
    resolvers: _CoverLocalResolvers,
    *,
    model_name: str,
    remote_pth: str,
    remote_idx: str,
    cancel_event: threading.Event | None = None,
) -> None:
    loc_pth, loc_idx = resolvers.resolve_model()
    upload_file_chunked(
        session,
        loc_pth,
        remote_pth,
        tag=f"{model_name}_pth",
        **_cancel_kwargs(upload_file_chunked, cancel_event),
    )
    upload_file_chunked(
        session,
        loc_idx,
        remote_idx,
        tag=f"{model_name}_idx",
        **_cancel_kwargs(upload_file_chunked, cancel_event),
    )


def _upload_ref_voice_ws(
    session: str,
    resolvers: _CoverLocalResolvers,
    *,
    cancel_event: threading.Event | None = None,
) -> str:
    loc_ref = resolvers.resolve_ref()
    remote_ref = f"/content/out/hakimi_ref{loc_ref.suffix or '.wav'}"
    upload_file_chunked(
        session,
        loc_ref,
        remote_ref,
        tag="svc_ref_audio",
        **_cancel_kwargs(upload_file_chunked, cancel_event),
    )
    return remote_ref


def _upload_source_ws(
    session: str,
    resolvers: _CoverLocalResolvers,
    *,
    cancel_event: threading.Event | None = None,
) -> str:
    loc_src = resolvers.resolve_source()
    remote_source = f"/content/work/source_song{loc_src.suffix or '.m4a'}"
    upload_file_chunked(
        session,
        loc_src,
        remote_source,
        tag="source_song",
        **_cancel_kwargs(upload_file_chunked, cancel_event),
    )
    return remote_source


def _stage_cover_inputs(
    session: str,
    *,
    is_rvc: bool,
    model_name: str,
    resolvers: _CoverLocalResolvers,
    drive_access_token: str,
    drive_source_file_id: str,
    drive_source_ext: str,
    drive_pth_file_id: str,
    drive_index_file_id: str,
    drive_ref_audio_file_id: str,
    drive_ref_audio_ext: str,
    drive_songs_folder_id: str,
    cancel_event: threading.Event | None = None,
) -> _CoverTransferPlan:
    remote_pth = f"/content/out/{model_name}.pth"
    remote_idx = f"/content/out/{model_name}.index"
    ref_ext = drive_ref_audio_ext if drive_ref_audio_ext.startswith(".") else ".wav"
    remote_ref = f"/content/out/hakimi_ref{ref_ext}"

    use_direct_model = bool(
        is_rvc and drive_access_token and drive_pth_file_id and drive_index_file_id
    )
    use_direct_ref = bool(not is_rvc and drive_access_token and drive_ref_audio_file_id)
    use_direct_source = bool(drive_access_token and drive_source_file_id)
    use_direct_outputs = bool(drive_access_token and drive_songs_folder_id)

    if is_rvc and not use_direct_model:
        _upload_rvc_model_ws(
            session,
            resolvers,
            model_name=model_name,
            remote_pth=remote_pth,
            remote_idx=remote_idx,
            cancel_event=cancel_event,
        )
    if not is_rvc and not use_direct_ref:
        remote_ref = _upload_ref_voice_ws(session, resolvers, cancel_event=cancel_event)

    if use_direct_source:
        ext = drive_source_ext if drive_source_ext.startswith(".") else ".m4a"
        remote_source = f"/content/work/source_song{ext}"
    else:
        remote_source = _upload_source_ws(session, resolvers, cancel_event=cancel_event)

    return _CoverTransferPlan(
        is_rvc=is_rvc,
        remote_pth=remote_pth,
        remote_idx=remote_idx,
        remote_ref=remote_ref,
        remote_source=remote_source,
        use_direct_model=use_direct_model,
        use_direct_ref=use_direct_ref,
        use_direct_source=use_direct_source,
        use_direct_outputs=use_direct_outputs,
    )


def _attach_drive_and_cache_cover_env(
    cover_env: dict[str, str],
    *,
    plan: _CoverTransferPlan,
    drive_access_token: str,
    drive_source_file_id: str,
    drive_pth_file_id: str,
    drive_index_file_id: str,
    drive_ref_audio_file_id: str,
    drive_songs_folder_id: str,
    cover_prefix: str,
    song_title: str,
    cache_folder_id: str,
    cache_writeback: bool,
    warm_reused: bool,
    cache: _SetupCacheOutcome,
) -> None:
    if drive_access_token and (plan.has_direct_input or plan.use_direct_outputs):
        cover_env["HAKIMI_DRIVE_ACCESS_TOKEN"] = drive_access_token
    if plan.use_direct_source:
        cover_env["HAKIMI_DRIVE_SOURCE_FILE_ID"] = drive_source_file_id
    if plan.use_direct_model:
        cover_env["HAKIMI_DRIVE_PTH_FILE_ID"] = drive_pth_file_id
        cover_env["HAKIMI_DRIVE_INDEX_FILE_ID"] = drive_index_file_id
    if plan.use_direct_ref:
        cover_env["HAKIMI_DRIVE_REF_VOICE_FILE_ID"] = drive_ref_audio_file_id
    if plan.use_direct_outputs:
        cover_env["HAKIMI_DRIVE_SONGS_FOLDER_ID"] = drive_songs_folder_id
        cover_env["HAKIMI_COVER_PREFIX"] = cover_prefix or "cover"
        if song_title:
            cover_env["HAKIMI_SONG_TITLE"] = song_title[:80]

    # BS-RoFormer separation weights (`sep_models`, ~3 GB) are worth caching on Drive,
    # whereas `svc_hf_cache` (~8-10 GB across YingMusic-SVC + Seed-VC) pulls directly
    # from HuggingFace on Colab in ~45s and is far slower / ENOSPC-prone to pack & upload
    # via Drive. Treat the weight cache as complete once `sep_models` already hit.
    cache_complete = bool(cache.weight_cache_hit and cache.weight_cache_has_sep)
    if (
        cache_writeback
        and drive_access_token
        and cache_folder_id
        and not warm_reused
        and not cache_complete
    ):
        cover_env["HAKIMI_DRIVE_ACCESS_TOKEN"] = drive_access_token
        cover_env["HAKIMI_CACHE_FOLDER_ID"] = cache_folder_id
        cover_env["HAKIMI_CACHE_WRITEBACK"] = "1"
        cover_env["HAKIMI_CACHE_WEIGHTS_WRITEBACK_AFTER_COVER"] = "1"


def _build_cover_env(
    *,
    effective_engine: str,
    plan: _CoverTransferPlan,
    pitch: int,
    index_rate: float,
    protect: float,
    volume_envelope: float,
    clamped_backing_gain_db: float,
    skip_backing: bool,
    skip_dereverb: bool,
    start_sec: str,
    duration_sec: float,
    chorus_anchor: str,
    fallback_start_sec: float,
    clamped_svc_cfg: float,
    validated_steps: int | None,
    drive_access_token: str,
    drive_source_file_id: str,
    drive_pth_file_id: str,
    drive_index_file_id: str,
    drive_ref_audio_file_id: str,
    drive_songs_folder_id: str,
    cover_prefix: str,
    song_title: str,
    cache_folder_id: str,
    cache_writeback: bool,
    warm_reused: bool,
    cache: _SetupCacheOutcome,
    time_budget_sec: float | None = None,
) -> dict[str, str]:
    cover_env: dict[str, str] = {
        "HAKIMI_COVER_ENGINE": effective_engine,
        "HAKIMI_SOURCE_AUDIO": plan.remote_source,
        "HAKIMI_PITCH": str(pitch),
        "HAKIMI_INDEX_RATE": str(index_rate),
        "HAKIMI_PROTECT": str(protect),
        "HAKIMI_VOLUME_ENVELOPE": str(volume_envelope),
        "HAKIMI_BACKING_GAIN_DB": f"{clamped_backing_gain_db:.1f}",
        "HAKIMI_SKIP_BACKING": "1" if skip_backing else "0",
        "HAKIMI_SKIP_DEREVERB": "1" if skip_dereverb else "0",
        "HAKIMI_START_SEC": str(start_sec),
        "HAKIMI_DURATION_SEC": str(duration_sec),
        "HAKIMI_CHORUS_ANCHOR": chorus_anchor,
        "HAKIMI_FALLBACK_START_SEC": str(fallback_start_sec),
        "HAKIMI_SVC_CFG": str(clamped_svc_cfg),
    }
    if validated_steps is not None:
        cover_env["HAKIMI_SVC_STEPS"] = str(validated_steps)
    if time_budget_sec is not None and math.isfinite(time_budget_sec) and time_budget_sec > 0:
        cover_env["HAKIMI_COVER_TIME_BUDGET_SEC"] = f"{time_budget_sec:.0f}"
    if plan.is_rvc:
        cover_env["HAKIMI_PTH_PATH"] = plan.remote_pth
        cover_env["HAKIMI_INDEX_PATH"] = plan.remote_idx
    else:
        cover_env["HAKIMI_REF_AUDIO"] = plan.remote_ref
    _attach_drive_and_cache_cover_env(
        cover_env,
        plan=plan,
        drive_access_token=drive_access_token,
        drive_source_file_id=drive_source_file_id,
        drive_pth_file_id=drive_pth_file_id,
        drive_index_file_id=drive_index_file_id,
        drive_ref_audio_file_id=drive_ref_audio_file_id,
        drive_songs_folder_id=drive_songs_folder_id,
        cover_prefix=cover_prefix,
        song_title=song_title,
        cache_folder_id=cache_folder_id,
        cache_writeback=cache_writeback,
        warm_reused=warm_reused,
        cache=cache,
    )
    return cover_env


def _exec_cover_with_input_fallback(
    session: str,
    cover_env: dict[str, str],
    plan: _CoverTransferPlan,
    resolvers: _CoverLocalResolvers,
    *,
    model_name: str,
    cancel_event: threading.Event | None = None,
) -> tuple[str, bool]:
    """Execute remote `cover`; fall back transparently to WS chunk uploads on Drive input error."""
    try:
        cover_out = exec_remote_worker(
            session, "cover", cover_env, **_cancel_kwargs(exec_remote_worker, cancel_event)
        )
        return cover_out, False
    except RuntimeError as exc:
        if isinstance(exc, JobCancelledError):
            raise
        if not (plan.has_direct_input and "drive_direct_input_failed:" in str(exc)):
            raise

    log("Direct Drive input transfer failed; safely falling back to WS chunked upload.")
    if plan.use_direct_model:
        _upload_rvc_model_ws(
            session,
            resolvers,
            model_name=model_name,
            remote_pth=plan.remote_pth,
            remote_idx=plan.remote_idx,
            cancel_event=cancel_event,
        )
        cover_env.pop("HAKIMI_DRIVE_PTH_FILE_ID", None)
        cover_env.pop("HAKIMI_DRIVE_INDEX_FILE_ID", None)
    if plan.use_direct_ref:
        plan.remote_ref = _upload_ref_voice_ws(session, resolvers, cancel_event=cancel_event)
        cover_env["HAKIMI_REF_AUDIO"] = plan.remote_ref
        cover_env.pop("HAKIMI_DRIVE_REF_VOICE_FILE_ID", None)
    if plan.use_direct_source:
        plan.remote_source = _upload_source_ws(session, resolvers, cancel_event=cancel_event)
        cover_env["HAKIMI_SOURCE_AUDIO"] = plan.remote_source
        cover_env.pop("HAKIMI_DRIVE_SOURCE_FILE_ID", None)
    plan.use_direct_source = False
    plan.use_direct_model = False
    plan.use_direct_ref = False
    cover_out = exec_remote_worker(
        session, "cover", cover_env, **_cancel_kwargs(exec_remote_worker, cancel_event)
    )
    return cover_out, True


def _parse_direct_cover_outputs(
    cover_out: str,
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    drive_outputs = _parse_prefixed_json(cover_out, DRIVE_OUTPUTS_PREFIX)
    if not isinstance(drive_outputs, dict):
        return None
    chorus_out = drive_outputs.get("chorus")
    if not (
        isinstance(chorus_out, dict)
        and bool(chorus_out.get("file_id"))
        and bool(chorus_out.get("sha256"))
        and int(chorus_out.get("size") or 0) > 0
    ):
        return None
    full_out = drive_outputs.get("full")
    out_drive_map: dict[str, Any] = {
        "chorus": chorus_out,
        "full": full_out if isinstance(full_out, dict) else {},
    }
    cands_out = drive_outputs.get("candidates")
    if isinstance(cands_out, list):
        out_drive_map["candidates"] = cands_out
    meta = dict(drive_outputs.get("meta") or {})
    return out_drive_map, meta


def _download_cover_outputs_ws(
    session: str,
    cover_dir: Path,
    *,
    cancel_event: threading.Event | None = None,
) -> tuple[Path, Path, dict[str, Any], dict[str, dict[str, Path]]]:
    cover_dir.mkdir(parents=True, exist_ok=True)
    full_mp3 = cover_dir / "cover_full.mp3"
    chorus_mp3 = cover_dir / "cover_chorus.mp3"
    meta_json = cover_dir / "cover_meta.json"
    download_chunked_dir(
        session,
        "/content/out_chunks/cover_full",
        full_mp3,
        **_cancel_kwargs(download_chunked_dir, cancel_event),
    )
    download_chunked_dir(
        session,
        "/content/out_chunks/cover_chorus",
        chorus_mp3,
        **_cancel_kwargs(download_chunked_dir, cancel_event),
    )
    _run_colab(
        ["download", "-s", session, "/content/out/cover_meta.json", str(meta_json)],
        idle_timeout=90.0,
        **_cancel_kwargs(_run_colab, cancel_event),
    )
    meta = json.loads(meta_json.read_text(encoding="utf-8"))
    candidate_files: dict[str, dict[str, Path]] = {}
    raw_cands = meta.get("candidates")
    if isinstance(raw_cands, list):
        for cand in raw_cands:
            if not isinstance(cand, dict) or cand.get("status") != "succeeded":
                continue
            eng = str(cand.get("engine") or "").strip()
            c_chorus_dir = str(cand.get("chorus_chunk_dir") or "")
            c_full_dir = str(cand.get("full_chunk_dir") or "")
            if not (eng and c_chorus_dir and c_full_dir):
                continue
            c_chorus_local = cover_dir / f"cover_{eng}_chorus.mp3"
            c_full_local = cover_dir / f"cover_{eng}_full.mp3"
            download_chunked_dir(
                session,
                c_full_dir,
                c_full_local,
                **_cancel_kwargs(download_chunked_dir, cancel_event),
            )
            download_chunked_dir(
                session,
                c_chorus_dir,
                c_chorus_local,
                **_cancel_kwargs(download_chunked_dir, cancel_event),
            )
            candidate_files[eng] = {"full_mp3": c_full_local, "chorus_mp3": c_chorus_local}
    return full_mp3, chorus_mp3, meta, candidate_files


def run_cover_pipeline(
    *,
    session: str,
    gpu_spec: str,
    source_path: Path | None = None,
    pth_path: Path | None = None,
    index_path: Path | None = None,
    ref_audio_path: Path | None = None,
    cover_dir: Path,
    engine: str | None = None,
    svc_steps: int | None = None,
    svc_cfg: float = DEFAULT_SVC_CFG,
    model_name: str = "hakimi",
    pitch: int = 0,
    index_rate: float = 0.15,
    protect: float = 0.42,
    volume_envelope: float = DEFAULT_VOLUME_ENVELOPE,
    backing_gain_db: float = DEFAULT_BACKING_GAIN_DB,
    skip_backing: bool = True,
    skip_dereverb: bool = DEFAULT_SKIP_DEREVERB,
    start_sec: str = "auto",
    duration_sec: float = 50.0,
    chorus_anchor: str = "",
    fallback_start_sec: float = 60.0,
    ensure_local_source_fn: Callable[[], Path] | None = None,
    ensure_local_model_fn: Callable[[], tuple[Path, Path]] | None = None,
    ensure_local_ref_fn: Callable[[], Path] | None = None,
    drive_access_token: str = "",
    drive_source_file_id: str = "",
    drive_source_ext: str = ".m4a",
    drive_pth_file_id: str = "",
    drive_index_file_id: str = "",
    drive_ref_audio_file_id: str = "",
    drive_ref_audio_ext: str = ".wav",
    drive_songs_folder_id: str = "",
    cover_prefix: str = "",
    song_title: str = "",
    cache_folder_id: str = "",
    cache_weights_file_id: str = "",
    cache_weights_sha256: str = "",
    cache_venv_enabled: bool = False,
    cache_venv_file_id: str = "",
    cache_venv_sha256: str = "",
    cache_venv_fingerprint: str = "",
    cache_writeback: bool = False,
    reuse_session: bool = False,
    reused_gpu: str = "",
    reused_setup_ready: bool = False,
    reused_sep_ready: bool | None = None,
    reused_svc_ready: bool | None = None,
    reused_rvc_ready: bool | None = None,
    keep_session_on_success: bool = False,
    cancel_event: threading.Event | None = None,
    deadline_monotonic: float | None = None,
) -> dict[str, Any]:
    """Run Colab SVC/RVC cover with Drive direct transfer, warm session reuse, and weight cache."""
    _check_cancelled(cancel_event)
    clamped_backing_gain_db, validated_steps, clamped_svc_cfg = _validate_cover_params(
        skip_backing=skip_backing,
        skip_dereverb=skip_dereverb,
        backing_gain_db=backing_gain_db,
        svc_steps=svc_steps,
        svc_cfg=svc_cfg,
    )
    resolvers = _CoverLocalResolvers(
        source_path=source_path,
        pth_path=pth_path,
        index_path=index_path,
        ref_audio_path=ref_audio_path,
        ensure_local_source_fn=ensure_local_source_fn,
        ensure_local_model_fn=ensure_local_model_fn,
        ensure_local_ref_fn=ensure_local_ref_fn,
    )
    effective_engine = _resolve_effective_cover_engine(
        engine,
        resolvers=resolvers,
        drive_ref_audio_file_id=drive_ref_audio_file_id,
        drive_pth_file_id=drive_pth_file_id,
        drive_index_file_id=drive_index_file_id,
    )
    is_rvc = effective_engine == "rvc"

    _check_cancelled(cancel_event)
    warm_reused = bool(reuse_session and reused_gpu)
    assigned_gpu = (
        reused_gpu
        if warm_reused
        else provision_gpu(session, gpu=gpu_spec, **_cancel_kwargs(provision_gpu, cancel_event))
    )
    can_keep_session = bool(keep_session_on_success and assigned_gpu in {"L4", "T4"})
    succeeded = False
    cache = _SetupCacheOutcome()
    profile_setup_ready = _is_profile_setup_ready(
        is_rvc,
        reused_setup_ready=reused_setup_ready,
        reused_sep_ready=reused_sep_ready,
        reused_svc_ready=reused_svc_ready,
        reused_rvc_ready=reused_rvc_ready,
    )

    try:
        _check_cancelled(cancel_event)
        if not (warm_reused and profile_setup_ready):
            cache = _run_remote_setup_stage(
                session,
                setup_mode="cover" if is_rvc else "svc",
                drive_access_token=drive_access_token,
                cache_folder_id=cache_folder_id,
                cache_weights_file_id=cache_weights_file_id,
                cache_weights_sha256=cache_weights_sha256,
                include_venv_cache=is_rvc,
                cache_venv_enabled=cache_venv_enabled,
                cache_venv_file_id=cache_venv_file_id,
                cache_venv_sha256=cache_venv_sha256,
                cache_venv_fingerprint=cache_venv_fingerprint,
                cache_writeback=cache_writeback,
                cancel_event=cancel_event,
            )

        _check_cancelled(cancel_event)
        plan = _stage_cover_inputs(
            session,
            is_rvc=is_rvc,
            model_name=model_name,
            resolvers=resolvers,
            drive_access_token=drive_access_token,
            drive_source_file_id=drive_source_file_id,
            drive_source_ext=drive_source_ext,
            drive_pth_file_id=drive_pth_file_id,
            drive_index_file_id=drive_index_file_id,
            drive_ref_audio_file_id=drive_ref_audio_file_id,
            drive_ref_audio_ext=drive_ref_audio_ext,
            drive_songs_folder_id=drive_songs_folder_id,
            cancel_event=cancel_event,
        )
        cover_time_budget_sec = (
            max(60.0, deadline_monotonic - time.monotonic())
            if deadline_monotonic is not None
            else None
        )
        cover_env = _build_cover_env(
            effective_engine=effective_engine,
            plan=plan,
            pitch=pitch,
            index_rate=index_rate,
            protect=protect,
            volume_envelope=volume_envelope,
            clamped_backing_gain_db=clamped_backing_gain_db,
            skip_backing=skip_backing,
            skip_dereverb=skip_dereverb,
            start_sec=start_sec,
            duration_sec=duration_sec,
            chorus_anchor=chorus_anchor,
            fallback_start_sec=fallback_start_sec,
            clamped_svc_cfg=clamped_svc_cfg,
            validated_steps=validated_steps,
            drive_access_token=drive_access_token,
            drive_source_file_id=drive_source_file_id,
            drive_pth_file_id=drive_pth_file_id,
            drive_index_file_id=drive_index_file_id,
            drive_ref_audio_file_id=drive_ref_audio_file_id,
            drive_songs_folder_id=drive_songs_folder_id,
            cover_prefix=cover_prefix,
            song_title=song_title,
            cache_folder_id=cache_folder_id,
            cache_writeback=cache_writeback,
            warm_reused=warm_reused,
            cache=cache,
            time_budget_sec=cover_time_budget_sec,
        )

        _check_cancelled(cancel_event)
        cover_out, drive_direct_fallback = _exec_cover_with_input_fallback(
            session,
            cover_env,
            plan,
            resolvers,
            model_name=model_name,
            cancel_event=cancel_event,
        )
        post_cache = _parse_prefixed_json(cover_out, CACHE_STATUS_PREFIX) or {}
        if post_cache.get("weight_cache_written"):
            cache.weight_cache_written = True

        direct_parsed = _parse_direct_cover_outputs(cover_out)
        if direct_parsed is not None:
            out_drive_map, meta = direct_parsed
            succeeded = True
            return {
                "assigned_gpu": assigned_gpu,
                "full_mp3": None,
                "chorus_mp3": None,
                "candidate_files": {},
                "meta": meta,
                "drive_outputs": out_drive_map,
                "session_kept": can_keep_session,
                "acceleration": _make_acceleration_dict(
                    drive_direct=True,
                    drive_direct_fallback=drive_direct_fallback,
                    warm_reused=warm_reused,
                    cache=cache,
                ),
            }

        if plan.use_direct_outputs:
            drive_direct_fallback = True
            log("Direct Drive cover upload did not complete; falling back to WS chunk download.")
        full_mp3, chorus_mp3, meta, candidate_files = _download_cover_outputs_ws(
            session, cover_dir, cancel_event=cancel_event
        )
        succeeded = True
        return {
            "assigned_gpu": assigned_gpu,
            "full_mp3": full_mp3,
            "chorus_mp3": chorus_mp3,
            "candidate_files": candidate_files,
            "meta": meta,
            "drive_outputs": None,
            "session_kept": can_keep_session,
            "acceleration": _make_acceleration_dict(
                drive_direct=plan.has_direct_input,
                drive_direct_fallback=drive_direct_fallback,
                warm_reused=warm_reused,
                cache=cache,
            ),
        }
    finally:
        if not (succeeded and can_keep_session):
            stop_session(session)


def run_train_pipeline(
    *,
    session: str,
    gpu_spec: str,
    dataset_tar: Path,
    model_name: str = "hakimi",
    epochs: int = 150,
    save_every: int = 30,
    batch_size: int = 12,
    sample_rate: int = 48000,
    model_dir: Path = MODEL_DIR,
    drive_access_token: str = "",
    drive_models_folder_id: str = "",
    cache_folder_id: str = "",
    cache_weights_file_id: str = "",
    cache_weights_sha256: str = "",
    cache_venv_enabled: bool = False,
    cache_writeback: bool = False,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Provision Colab GPU, run setup + RVC training, fetch/upload weights, and always stop."""
    _check_cancelled(cancel_event)
    assigned_gpu = provision_gpu(
        session, gpu=gpu_spec, **_cancel_kwargs(provision_gpu, cancel_event)
    )
    try:
        _check_cancelled(cancel_event)
        cache = _run_remote_setup_stage(
            session,
            setup_mode="all",
            drive_access_token=drive_access_token,
            cache_folder_id=cache_folder_id,
            cache_weights_file_id=cache_weights_file_id,
            cache_weights_sha256=cache_weights_sha256,
            include_venv_cache=True,
            cache_venv_enabled=cache_venv_enabled,
            cache_writeback=cache_writeback,
            cancel_event=cancel_event,
        )

        _check_cancelled(cancel_event)
        upload_file_chunked(
            session,
            dataset_tar,
            "/content/work/dataset.tar.gz",
            tag="dataset",
            **_cancel_kwargs(upload_file_chunked, cancel_event),
        )
        train_env: dict[str, str] = {
            "HAKIMI_MODEL_NAME": model_name,
            "HAKIMI_DATASET_TAR": "/content/work/dataset.tar.gz",
            "HAKIMI_EPOCHS": str(epochs),
            "HAKIMI_SAVE_EVERY": str(save_every),
            "HAKIMI_BATCH_SIZE": str(batch_size),
            "HAKIMI_SAMPLE_RATE": str(sample_rate),
        }
        use_direct_out = bool(drive_access_token and drive_models_folder_id)
        if use_direct_out:
            train_env["HAKIMI_DRIVE_ACCESS_TOKEN"] = drive_access_token
            train_env["HAKIMI_DRIVE_MODELS_FOLDER_ID"] = drive_models_folder_id
        _check_cancelled(cancel_event)
        train_out = exec_remote_worker(
            session, "train", train_env, **_cancel_kwargs(exec_remote_worker, cancel_event)
        )
        drive_outputs = _parse_prefixed_json(train_out, DRIVE_OUTPUTS_PREFIX)
        pth_up = (drive_outputs or {}).get("pth") if isinstance(drive_outputs, dict) else None
        idx_up = (drive_outputs or {}).get("index") if isinstance(drive_outputs, dict) else None
        if (
            isinstance(pth_up, dict)
            and isinstance(idx_up, dict)
            and bool(pth_up.get("file_id"))
            and bool(idx_up.get("file_id"))
        ):
            return {
                "assigned_gpu": assigned_gpu,
                "pth_path": None,
                "index_path": None,
                "drive_outputs": {"pth": pth_up, "index": idx_up},
                "acceleration": _make_acceleration_dict(
                    drive_direct=True,
                    drive_direct_fallback=False,
                    warm_reused=False,
                    cache=cache,
                ),
            }

        model_dir.mkdir(parents=True, exist_ok=True)
        pth_out = model_dir / f"{model_name}.pth"
        idx_out = model_dir / f"{model_name}.index"
        download_chunked_dir(
            session,
            f"/content/out_chunks/{model_name}_pth",
            pth_out,
            **_cancel_kwargs(download_chunked_dir, cancel_event),
        )
        download_chunked_dir(
            session,
            f"/content/out_chunks/{model_name}_index",
            idx_out,
            **_cancel_kwargs(download_chunked_dir, cancel_event),
        )
        return {
            "assigned_gpu": assigned_gpu,
            "pth_path": pth_out,
            "index_path": idx_out,
            "drive_outputs": None,
            "acceleration": _make_acceleration_dict(
                drive_direct=False,
                drive_direct_fallback=use_direct_out,
                warm_reused=False,
                cache=cache,
            ),
        }
    finally:
        stop_session(session)


def upload_song_to_admin(
    *,
    audio_path: Path,
    title: str,
    artist: str = "",
    tags: str = "",
    start_sec: float = 0.0,
    duration_sec: float = 58.0,
    admin_base_url: str = DEFAULT_ADMIN_BASE_URL,
    env_path: Path = MAIN_ENV_PATH,
    token_override: str = "",
) -> dict[str, Any]:
    """Upload finished cover audio to KR SongLibrary `/admin/api/songs/upload`."""
    if not audio_path.is_file():
        raise FileNotFoundError(f"Audio file not found: {audio_path}")
    token = token_override.strip() or parse_env_file(env_path).get("ADMIN_TOKEN", "").strip()
    if not token:
        raise RuntimeError(f"ADMIN_TOKEN not found in {env_path}")

    ext = audio_path.suffix.lower()
    mime = MIME_BY_EXT.get(ext, "application/octet-stream")
    raw_bytes = audio_path.read_bytes()
    url = f"{admin_base_url.rstrip('/')}/admin/api/songs/upload"

    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": mime,
        "Content-Encoding": "identity",
        "X-Song-Title": urllib.parse.quote(title, safe=""),
        "X-Song-Artist": urllib.parse.quote(artist, safe=""),
        "X-Song-Tags": urllib.parse.quote(tags, safe=""),
        "X-Song-Filename": urllib.parse.quote(audio_path.name, safe=""),
        "X-Song-Start": str(start_sec),
        "X-Song-Duration": str(duration_sec),
    }
    req = urllib.request.Request(url, data=raw_bytes, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            return json.loads(body)
    except urllib.error.HTTPError as exc:
        detail = exc.read(400).decode("utf-8", errors="replace")
        raise RuntimeError(f"Song upload failed (HTTP {exc.code}): {detail}") from None


def _slugify(title: str) -> str:
    slug = re.sub(r"[^\w\u4e00-\u9fff-]+", "_", title.strip()).strip("_")
    return slug or f"song_{int(time.time())}"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Host utilities for Google Colab ADC setup and RVC dataset synthesis."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_auth = sub.add_parser("auth", help="One-time OAuth setup for Colab ADC credentials.")
    auth_grp = p_auth.add_mutually_exclusive_group(required=True)
    auth_grp.add_argument("--start", action="store_true", help="Print OAuth consent URL.")
    auth_grp.add_argument("--code", help="Exchange pasted OAuth authorization code.")

    sub.add_parser("whoami", help="Verify Colab ADC auth and compute unit balance.")

    p_ds = sub.add_parser(
        "build-dataset", help="Synthesize dry Mandarin WAV dataset via BreezeBlue."
    )
    p_ds.add_argument("--force", action="store_true", help="Regenerate all clips.")
    p_ds.add_argument("--min-seconds", type=float, default=300.0)
    p_ds.add_argument("--extra-dry-dir", type=Path, default=EXTRA_DRY_DIR)
    p_ds.add_argument("--extra-songs-dir", type=Path, default=EXTRA_SONGS_DIR)
    p_ds.add_argument("--no-tts", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.command == "auth":
        if args.start:
            auth_start()
        else:
            auth_exchange_code(args.code)
        return 0
    if args.command == "whoami":
        _run_colab(["whoami"])
        _run_colab(["usage"], check=False)
        return 0
    if args.command == "build-dataset":
        build_dataset(
            force=args.force,
            min_seconds=args.min_seconds,
            extra_dry_dir=args.extra_dry_dir,
            extra_songs_dir=args.extra_songs_dir,
            include_tts=not args.no_tts,
        )
        return 0
    raise ValueError(f"Unknown command: {args.command}")


if __name__ == "__main__":
    raise SystemExit(main())
