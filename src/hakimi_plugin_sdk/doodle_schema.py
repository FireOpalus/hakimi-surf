"""Single-source declarative canvas DSL schema and sanitizers for 「小猫随手涂鸦板」.

Shared directly between ``hakimi-bot`` (kernel validation & secret scrubbing) and the
isolated ``plugins/doc_render`` container (zero-GPU, Pillow-only rendering). Keep this
module strictly self-contained (stdlib + Pydantic only; no ``hakimi.*`` imports).
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Iterable
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

DOODLE_MIN_WIDTH = 320
DOODLE_MAX_WIDTH = 1200
DOODLE_DEFAULT_WIDTH = 768
DOODLE_MIN_HEIGHT = 320
DOODLE_MAX_HEIGHT = 1600
DOODLE_DEFAULT_HEIGHT = 768
DOODLE_MAX_PIXELS = 1_440_000  # 2x SSAA <= 5,760,000 < MAX_RENDER_PIXELS (8,640,000)

DOODLE_MAX_PAYLOAD_BYTES = 16_384
DOODLE_MAX_ELEMENTS = 64
DOODLE_MAX_TOTAL_VERTICES = 1024
DOODLE_MAX_TOTAL_TEXT_CHARS = 1200
DOODLE_MAX_OUTPUT_BYTES = 2_500_000
DOODLE_MAX_SMOOTH_SUBDIV_VERTICES = 256
DOODLE_MAX_TITLE_CHARS = 48
DOODLE_MAX_TEXT_CHARS = 160
DOODLE_SIGNATURE_TEXT = "吉米奈喵 · 随手涂鸦"

DOODLE_THEMES: tuple[str, ...] = ("cream", "lavender", "notebook", "night", "pink")
DOODLE_LAYOUTS: tuple[str, ...] = ("single", "grid_2x2", "strip_4")
DOODLE_FORMATS: tuple[str, ...] = ("png", "jpeg")
DOODLE_STAMP_KINDS: tuple[str, ...] = (
    "cat_head",
    "cat_ears",
    "paw",
    "star",
    "sparkle",
    "heart",
    "sweat",
    "anger",
    "music_note",
    "fish",
    "zzz",
    "question",
    "exclaim",
    "blush",
    "crown",
)
DOODLE_EXPRESSIONS: tuple[str, ...] = (
    "happy",
    "smug",
    "shock",
    "cry",
    "sleepy",
    "angry",
    "uwu",
)

DoodleTheme = Literal["cream", "lavender", "notebook", "night", "pink"]
DoodleLayout = Literal["single", "grid_2x2", "strip_4"]
DoodleFormat = Literal["png", "jpeg"]
DoodleStampKind = Literal[
    "cat_head",
    "cat_ears",
    "paw",
    "star",
    "sparkle",
    "heart",
    "sweat",
    "anger",
    "music_note",
    "fish",
    "zzz",
    "question",
    "exclaim",
    "blush",
    "crown",
]
DoodleExpression = Literal["happy", "smug", "shock", "cry", "sleepy", "angry", "uwu"]
BubbleTail = Literal[
    "none", "bottom_left", "bottom_right", "top_left", "top_right", "left", "right"
]
BubbleStyle = Literal["speech", "thought", "shout"]
TextAlign = Literal["left", "center", "right"]

HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

HexColor = Annotated[str, Field(pattern=r"^#[0-9a-fA-F]{6}$")]
Coord = Annotated[float, Field(ge=0.0, le=1000.0)]
PointCoord = Annotated[list[Coord], Field(min_length=2, max_length=2)]

DOODLE_MOOD_ALIASES: dict[str, DoodleExpression] = {
    "happy": "happy",
    "开心": "happy",
    "快乐": "happy",
    "笑": "happy",
    "高兴": "happy",
    "早安": "happy",
    "smug": "smug",
    "得意": "smug",
    "坏笑": "smug",
    "嚣张": "smug",
    "哼哼": "smug",
    "shock": "shock",
    "震惊": "shock",
    "惊讶": "shock",
    "惊": "shock",
    "啊": "shock",
    "cry": "cry",
    "哭": "cry",
    "哭哭": "cry",
    "委屈": "cry",
    "泪目": "cry",
    "难过": "cry",
    "sleepy": "sleepy",
    "困": "sleepy",
    "困倦": "sleepy",
    "睡觉": "sleepy",
    "晚安": "sleepy",
    "摸鱼": "sleepy",
    "angry": "angry",
    "生气": "angry",
    "气鼓鼓": "angry",
    "怒": "angry",
    "炸毛": "angry",
    "uwu": "uwu",
    "贴贴": "uwu",
    "撒娇": "uwu",
    "可爱": "uwu",
    "卖萌": "uwu",
    "喜欢": "uwu",
}


def resolve_doodle_mood(raw: str | None) -> DoodleExpression | None:
    """Resolve an English or Chinese mood keyword to a canonical ``DoodleExpression``."""
    if not isinstance(raw, str):
        return None
    return DOODLE_MOOD_ALIASES.get(raw.strip().lower())


def _clean_doodle_text(value: str, *, max_len: int) -> str:
    cleaned = _CONTROL_CHAR_RE.sub("", value).replace("\r\n", "\n").replace("\r", "\n").strip()
    return cleaned[:max_len].strip()


class _DoodleBase(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class _ElementBase(_DoodleBase):
    panel: int | None = Field(default=None, ge=0, le=3)


class StrokeElement(_ElementBase):
    type: Literal["stroke"] = "stroke"
    points: list[PointCoord] = Field(min_length=2, max_length=64)
    color: HexColor = "#3b2c59"
    width: float = Field(default=6.0, ge=1.0, le=32.0)
    smooth: bool = True
    dashed: bool = False


class LineElement(_ElementBase):
    type: Literal["line"] = "line"
    x1: Coord
    y1: Coord
    x2: Coord
    y2: Coord
    color: HexColor = "#3b2c59"
    width: float = Field(default=5.0, ge=1.0, le=32.0)
    arrow: bool = False


class RectElement(_ElementBase):
    type: Literal["rect"] = "rect"
    x: Coord
    y: Coord
    w: float = Field(gt=0.0, le=1000.0)
    h: float = Field(gt=0.0, le=1000.0)
    radius: float = Field(default=0.0, ge=0.0, le=500.0)
    fill: HexColor | None = None
    stroke: HexColor | None = "#3b2c59"
    stroke_width: float = Field(default=4.0, ge=0.0, le=32.0)


class EllipseElement(_ElementBase):
    type: Literal["ellipse"] = "ellipse"
    cx: Coord
    cy: Coord
    rx: float = Field(gt=0.0, le=500.0)
    ry: float = Field(gt=0.0, le=500.0)
    fill: HexColor | None = None
    stroke: HexColor | None = "#3b2c59"
    stroke_width: float = Field(default=4.0, ge=0.0, le=32.0)


class PolygonElement(_ElementBase):
    type: Literal["polygon"] = "polygon"
    points: list[PointCoord] = Field(min_length=3, max_length=32)
    fill: HexColor | None = None
    stroke: HexColor | None = "#3b2c59"
    stroke_width: float = Field(default=4.0, ge=0.0, le=32.0)


class ArcElement(_ElementBase):
    type: Literal["arc"] = "arc"
    cx: Coord
    cy: Coord
    rx: float = Field(gt=0.0, le=500.0)
    ry: float = Field(gt=0.0, le=500.0)
    start_deg: float = Field(ge=-720.0, le=720.0)
    end_deg: float = Field(ge=-720.0, le=720.0)
    color: HexColor = "#3b2c59"
    width: float = Field(default=5.0, ge=1.0, le=32.0)


class SpeechBubbleElement(_ElementBase):
    type: Literal["speech_bubble"] = "speech_bubble"
    x: Coord
    y: Coord
    w: float = Field(ge=60.0, le=1000.0)
    h: float = Field(ge=40.0, le=1000.0)
    text: str = Field(min_length=1, max_length=DOODLE_MAX_TEXT_CHARS)
    tail: BubbleTail = "bottom_left"
    style: BubbleStyle = "speech"
    fill: HexColor = "#ffffff"
    stroke: HexColor = "#4b3670"
    text_color: HexColor = "#2c2040"
    font_size: int = Field(default=24, ge=14, le=48)

    @field_validator("text")
    @classmethod
    def _non_blank_text(cls, value: str) -> str:
        cleaned = _clean_doodle_text(value, max_len=DOODLE_MAX_TEXT_CHARS)
        if not cleaned:
            raise ValueError("speech_bubble text must not be blank")
        return cleaned


class TextElement(_ElementBase):
    type: Literal["text"] = "text"
    x: Coord
    y: Coord
    text: str = Field(min_length=1, max_length=DOODLE_MAX_TEXT_CHARS)
    color: HexColor = "#2c2040"
    font_size: int = Field(default=26, ge=12, le=64)
    align: TextAlign = "left"
    max_width: float | None = Field(default=None, ge=40.0, le=1000.0)

    @field_validator("text")
    @classmethod
    def _non_blank_text(cls, value: str) -> str:
        cleaned = _clean_doodle_text(value, max_len=DOODLE_MAX_TEXT_CHARS)
        if not cleaned:
            raise ValueError("text element must not be blank")
        return cleaned


class StampElement(_ElementBase):
    type: Literal["stamp"] = "stamp"
    kind: DoodleStampKind
    cx: Coord
    cy: Coord
    size: float = Field(default=160.0, ge=20.0, le=400.0)
    color: HexColor | None = None
    accent_color: HexColor | None = None
    expression: DoodleExpression = "happy"


DoodleElement = Annotated[
    StrokeElement
    | LineElement
    | RectElement
    | EllipseElement
    | PolygonElement
    | ArcElement
    | SpeechBubbleElement
    | TextElement
    | StampElement,
    Field(discriminator="type"),
]


class DoodleSpec(_DoodleBase):
    """Strictly bounded declarative sketch specification rendered by ``doc_render``."""

    width: int = Field(default=DOODLE_DEFAULT_WIDTH, ge=DOODLE_MIN_WIDTH, le=DOODLE_MAX_WIDTH)
    height: int = Field(default=DOODLE_DEFAULT_HEIGHT, ge=DOODLE_MIN_HEIGHT, le=DOODLE_MAX_HEIGHT)
    format: DoodleFormat = "png"
    theme: DoodleTheme = "cream"
    background: HexColor | None = None
    layout: DoodleLayout = "single"
    title: str = Field(default="", max_length=DOODLE_MAX_TITLE_CHARS)
    signature: bool = True
    elements: list[DoodleElement] = Field(min_length=1, max_length=DOODLE_MAX_ELEMENTS)

    @field_validator("title")
    @classmethod
    def _clean_title(cls, value: str) -> str:
        return _clean_doodle_text(value, max_len=DOODLE_MAX_TITLE_CHARS).replace("\n", " ")

    @model_validator(mode="after")
    def _enforce_global_bounds(self) -> Self:
        if self.width * self.height > DOODLE_MAX_PIXELS:
            raise ValueError("canvas pixel count exceeds DOODLE_MAX_PIXELS")

        total_vertices = 0
        total_text_chars = len(self.title)
        for elem in self.elements:
            if self.layout == "single" and elem.panel not in (None, 0):
                raise ValueError("panel index > 0 requires grid_2x2 or strip_4 layout")
            if isinstance(elem, (StrokeElement, PolygonElement)):
                total_vertices += len(elem.points)
                for pt in elem.points:
                    if not (math.isfinite(pt[0]) and math.isfinite(pt[1])):
                        raise ValueError("non-finite point coordinate")
            elif isinstance(elem, LineElement):
                total_vertices += 2
            elif isinstance(elem, (SpeechBubbleElement, TextElement)):
                total_text_chars += len(elem.text)

        if total_vertices > DOODLE_MAX_TOTAL_VERTICES:
            raise ValueError("total vertex count exceeds DOODLE_MAX_TOTAL_VERTICES")
        if total_text_chars > DOODLE_MAX_TOTAL_TEXT_CHARS:
            raise ValueError("total text length exceeds DOODLE_MAX_TOTAL_TEXT_CHARS")
        return self


def _reject_json_constant(_value: str) -> Any:
    raise ValueError("non-finite JSON constant forbidden")


def _contains_secret(text: str, secrets: tuple[str, ...]) -> bool:
    return any(s and len(s) >= 8 and s in text for s in secrets)


def sanitize_doodle_spec_json(
    raw_json: str,
    *,
    secrets: Iterable[str] = (),
    scrub_fn: Callable[[str, int], str] | None = None,
) -> str | None:
    """Validate, bound-check, secret-scrub, and canonicalize a ``DoodleSpec`` JSON string.

    Returns compact canonical JSON on success, or ``None`` if invalid, oversized, or
    containing any configured secret.
    """
    if not isinstance(raw_json, str):
        return None
    stripped = raw_json.strip()
    if not stripped or len(stripped.encode("utf-8")) > DOODLE_MAX_PAYLOAD_BYTES:
        return None

    secret_tuple = tuple(s for s in secrets if isinstance(s, str) and len(s) >= 8)
    if secret_tuple and _contains_secret(stripped, secret_tuple):
        return None

    try:
        parsed = json.loads(stripped, parse_constant=_reject_json_constant)
    except (ValueError, TypeError, RecursionError):
        return None
    if not isinstance(parsed, dict):
        return None

    try:
        spec = DoodleSpec.model_validate(parsed)
    except ValidationError:
        return None

    # Scrub title and all element text fields before returning canonical JSON.
    updates: dict[str, Any] = {}
    if spec.title:
        title = _clean_doodle_text(spec.title, max_len=DOODLE_MAX_TITLE_CHARS).replace("\n", " ")
        if scrub_fn is not None:
            try:
                title = scrub_fn(title, DOODLE_MAX_TITLE_CHARS)
            except Exception:
                return None
            title = _clean_doodle_text(title, max_len=DOODLE_MAX_TITLE_CHARS).replace("\n", " ")
        if secret_tuple and _contains_secret(title, secret_tuple):
            return None
        updates["title"] = title

    scrubbed_elements: list[DoodleElement] = []
    for elem in spec.elements:
        if isinstance(elem, (SpeechBubbleElement, TextElement)):
            txt = _clean_doodle_text(elem.text, max_len=DOODLE_MAX_TEXT_CHARS)
            if scrub_fn is not None:
                try:
                    txt = scrub_fn(txt, DOODLE_MAX_TEXT_CHARS)
                except Exception:
                    return None
                txt = _clean_doodle_text(txt, max_len=DOODLE_MAX_TEXT_CHARS)
            if not txt or (secret_tuple and _contains_secret(txt, secret_tuple)):
                return None
            scrubbed_elements.append(elem.model_copy(update={"text": txt}))
        else:
            scrubbed_elements.append(elem)

    if updates or scrubbed_elements:
        try:
            spec = DoodleSpec.model_validate(
                {
                    **spec.model_dump(),
                    **updates,
                    "elements": [e.model_dump() for e in scrubbed_elements],
                }
            )
        except ValidationError:
            return None

    canonical = spec.model_dump_json(exclude_none=True)
    if len(canonical.encode("utf-8")) > DOODLE_MAX_PAYLOAD_BYTES:
        return None
    if secret_tuple and _contains_secret(canonical, secret_tuple):
        return None
    return canonical


_PRESET_MOOD_DEFAULTS: dict[
    DoodleExpression, tuple[DoodleTheme, str, str, list[dict[str, Any]]]
] = {
    "happy": (
        "cream",
        "今天也要元气满满喵~",
        "开心随手涂鸦",
        [
            {
                "type": "stamp",
                "kind": "sparkle",
                "cx": 210,
                "cy": 330,
                "size": 78,
                "color": "#f59e0b",
            },
            {"type": "stamp", "kind": "star", "cx": 790, "cy": 340, "size": 72, "color": "#a855f7"},
            {"type": "stamp", "kind": "paw", "cx": 195, "cy": 770, "size": 68, "color": "#f472b6"},
            {
                "type": "stamp",
                "kind": "heart",
                "cx": 805,
                "cy": 760,
                "size": 64,
                "color": "#fb7185",
            },
        ],
    ),
    "smug": (
        "lavender",
        "哼哼，这波操作满分喵~",
        "得意猫猫",
        [
            {
                "type": "stamp",
                "kind": "crown",
                "cx": 500,
                "cy": 295,
                "size": 105,
                "color": "#f59e0b",
            },
            {
                "type": "stamp",
                "kind": "sparkle",
                "cx": 215,
                "cy": 410,
                "size": 84,
                "color": "#8b5cf6",
            },
            {
                "type": "stamp",
                "kind": "sparkle",
                "cx": 785,
                "cy": 410,
                "size": 76,
                "color": "#f59e0b",
            },
            {"type": "stamp", "kind": "star", "cx": 775, "cy": 770, "size": 68, "color": "#ec4899"},
        ],
    ),
    "shock": (
        "notebook",
        "？！不是吧这也能行？！",
        "大震惊",
        [
            {
                "type": "stamp",
                "kind": "exclaim",
                "cx": 210,
                "cy": 360,
                "size": 92,
                "color": "#ef4444",
            },
            {
                "type": "stamp",
                "kind": "question",
                "cx": 790,
                "cy": 360,
                "size": 92,
                "color": "#3b82f6",
            },
            {
                "type": "stamp",
                "kind": "sweat",
                "cx": 755,
                "cy": 545,
                "size": 74,
                "color": "#38bdf8",
            },
        ],
    ),
    "cry": (
        "lavender",
        "呜呜呜，求摸摸安慰喵…",
        "委屈猫猫",
        [
            {
                "type": "stamp",
                "kind": "sweat",
                "cx": 230,
                "cy": 460,
                "size": 68,
                "color": "#38bdf8",
            },
            {
                "type": "stamp",
                "kind": "sweat",
                "cx": 770,
                "cy": 460,
                "size": 68,
                "color": "#38bdf8",
            },
            {"type": "stamp", "kind": "fish", "cx": 225, "cy": 775, "size": 95, "color": "#93c5fd"},
            {
                "type": "stamp",
                "kind": "heart",
                "cx": 780,
                "cy": 770,
                "size": 66,
                "color": "#f472b6",
            },
        ],
    ),
    "sleepy": (
        "night",
        "困成一团猫饼了…晚安喵",
        "星夜打盹",
        [
            {"type": "stamp", "kind": "zzz", "cx": 765, "cy": 355, "size": 105, "color": "#c4b5fd"},
            {"type": "stamp", "kind": "star", "cx": 200, "cy": 340, "size": 66, "color": "#fde047"},
            {
                "type": "stamp",
                "kind": "sparkle",
                "cx": 810,
                "cy": 725,
                "size": 64,
                "color": "#f9a8d4",
            },
            {"type": "stamp", "kind": "paw", "cx": 215, "cy": 760, "size": 70, "color": "#a78bfa"},
        ],
    ),
    "angry": (
        "cream",
        "气鼓鼓！不许再欺负猫猫！",
        "炸毛警告",
        [
            {
                "type": "stamp",
                "kind": "anger",
                "cx": 745,
                "cy": 370,
                "size": 88,
                "color": "#ef4444",
            },
            {
                "type": "stamp",
                "kind": "exclaim",
                "cx": 225,
                "cy": 385,
                "size": 84,
                "color": "#f97316",
            },
            {"type": "stamp", "kind": "paw", "cx": 790, "cy": 765, "size": 74, "color": "#fb7185"},
        ],
    ),
    "uwu": (
        "pink",
        "贴贴！最喜欢一起玩啦喵~",
        "贴贴猫猫",
        [
            {
                "type": "stamp",
                "kind": "heart",
                "cx": 210,
                "cy": 360,
                "size": 84,
                "color": "#f43f5e",
            },
            {
                "type": "stamp",
                "kind": "heart",
                "cx": 790,
                "cy": 360,
                "size": 84,
                "color": "#ec4899",
            },
            {
                "type": "stamp",
                "kind": "music_note",
                "cx": 205,
                "cy": 755,
                "size": 76,
                "color": "#a855f7",
            },
            {
                "type": "stamp",
                "kind": "sparkle",
                "cx": 790,
                "cy": 755,
                "size": 76,
                "color": "#f59e0b",
            },
        ],
    ),
}


def build_preset_doodle_spec(
    expression: str = "happy",
    caption: str = "",
    *,
    theme: DoodleTheme | None = None,
    title: str = "",
    layout: DoodleLayout = "single",
) -> DoodleSpec:
    """Build a deterministic, 0-Token chibi Hakimi preset ``DoodleSpec``."""
    mood: DoodleExpression = resolve_doodle_mood(expression) or "happy"
    default_theme, default_caption, default_title, accents = _PRESET_MOOD_DEFAULTS[mood]
    chosen_theme: DoodleTheme = theme if theme in DOODLE_THEMES else default_theme
    clean_caption = _clean_doodle_text(caption, max_len=DOODLE_MAX_TEXT_CHARS) or default_caption
    clean_title = _clean_doodle_text(title, max_len=DOODLE_MAX_TITLE_CHARS) or default_title

    is_night = chosen_theme == "night"
    bubble_fill = "#2a2540" if is_night else "#ffffff"
    bubble_stroke = "#b794f6" if is_night else "#5b3f8c"
    bubble_text = "#f5f3ff" if is_night else "#2c2040"
    bubble_style: BubbleStyle = (
        "shout" if mood in {"shock", "angry"} else "thought" if mood == "sleepy" else "speech"
    )
    frame_stroke = "#473c6e" if is_night else "#d7c7ec"
    ground_fill = "#25203a" if is_night else "#f3eafb"

    if layout in {"grid_2x2", "strip_4"}:
        panel_moods: list[tuple[DoodleExpression, str, DoodleStampKind]] = [
            (mood, clean_caption[:32], "sparkle"),
            ("smug" if mood != "smug" else "happy", "先瞄一眼喵~", "star"),
            ("uwu" if mood != "uwu" else "shock", "好像很有意思！", "heart"),
            ("sleepy" if mood != "sleepy" else "happy", "画完收工~", "paw"),
        ]
        elements: list[dict[str, Any]] = []
        for idx, (p_mood, p_text, p_stamp) in enumerate(panel_moods):
            elements.extend(
                [
                    {
                        "type": "speech_bubble",
                        "panel": idx,
                        "x": 90,
                        "y": 40,
                        "w": 820,
                        "h": 240,
                        "text": p_text,
                        "tail": "bottom_left",
                        "style": "speech",
                        "fill": bubble_fill,
                        "stroke": bubble_stroke,
                        "text_color": bubble_text,
                        "font_size": 24,
                    },
                    {
                        "type": "stamp",
                        "panel": idx,
                        "kind": "cat_head",
                        "cx": 480,
                        "cy": 635,
                        "size": 310,
                        "expression": p_mood,
                    },
                    {
                        "type": "stamp",
                        "panel": idx,
                        "kind": p_stamp,
                        "cx": 825,
                        "cy": 540,
                        "size": 95,
                        "color": "#f59e0b",
                    },
                ]
            )
        height = 1280 if layout == "strip_4" else 880
        width = 640 if layout == "strip_4" else 880
        return DoodleSpec.model_validate(
            {
                "width": width,
                "height": height,
                "theme": chosen_theme,
                "layout": layout,
                "title": clean_title,
                "signature": True,
                "elements": elements,
            }
        )

    elements = [
        {
            "type": "rect",
            "x": 45,
            "y": 35,
            "w": 910,
            "h": 920,
            "radius": 42,
            "fill": None,
            "stroke": frame_stroke,
            "stroke_width": 4,
        },
        {
            "type": "ellipse",
            "cx": 500,
            "cy": 845,
            "rx": 240,
            "ry": 44,
            "fill": ground_fill,
            "stroke": None,
            "stroke_width": 0,
        },
        {
            "type": "speech_bubble",
            "x": 115,
            "y": 72,
            "w": 770,
            "h": 205,
            "text": clean_caption,
            "tail": "bottom_left",
            "style": bubble_style,
            "fill": bubble_fill,
            "stroke": bubble_stroke,
            "text_color": bubble_text,
            "font_size": 28,
        },
        {
            "type": "stamp",
            "kind": "cat_head",
            "cx": 500,
            "cy": 595,
            "size": 360,
            "expression": mood,
        },
        *accents,
    ]
    return DoodleSpec.model_validate(
        {
            "width": DOODLE_DEFAULT_WIDTH,
            "height": DOODLE_DEFAULT_HEIGHT,
            "theme": chosen_theme,
            "layout": "single",
            "title": clean_title,
            "signature": True,
            "elements": elements,
        }
    )


def build_diary_mood_doodle_spec(day: str, summary_text: str) -> DoodleSpec:
    """Build a read-only mood doodle summarizing a day's patrol diary text."""
    clean_day = _clean_doodle_text(str(day or ""), max_len=24) or "今日"
    compact = " ".join(_clean_doodle_text(str(summary_text or ""), max_len=400).split())
    lower = compact.lower()

    mood: DoodleExpression = "happy"
    theme: DoodleTheme = "notebook"
    if any(k in lower for k in ("困", "晚安", "小憩", "睡觉", "打盹", "安静", "平静")):
        mood, theme = "sleepy", "night"
    elif any(k in lower for k in ("震惊", "离谱", "好家伙", "意外", "突发")):
        mood, theme = "shock", "notebook"
    elif any(k in lower for k in ("委屈", "难过", "失败", "报错", "故障", "翻车")):
        mood, theme = "cry", "lavender"
    elif any(k in lower for k in ("气", "炸毛", "拦截", "攻击")):
        mood, theme = "angry", "cream"
    elif any(k in lower for k in ("喜欢", "可爱", "贴贴", "感动", "治愈", "唱歌", "翻唱")):
        mood, theme = "uwu", "pink"
    elif any(k in lower for k in ("搞定", "完成", "成就", "通关", "满分", "上线")):
        mood, theme = "smug", "lavender"

    if compact:
        # Take first concise clause up to 72 chars so bubble remains legible and crisp.
        snippet = compact[:72]
        if len(compact) > 72:
            snippet = snippet.rstrip("，。；、,.; ") + "…"
    else:
        snippet = "今天巡逻风平浪静，猫猫先在纸上按个小爪印喵~"

    return build_preset_doodle_spec(
        mood,
        snippet,
        theme=theme,
        title=f"巡逻日记涂鸦 · {clean_day}",
    )


__all__ = [
    "DOODLE_DEFAULT_HEIGHT",
    "DOODLE_DEFAULT_WIDTH",
    "DOODLE_EXPRESSIONS",
    "DOODLE_FORMATS",
    "DOODLE_LAYOUTS",
    "DOODLE_MAX_ELEMENTS",
    "DOODLE_MAX_HEIGHT",
    "DOODLE_MAX_OUTPUT_BYTES",
    "DOODLE_MAX_PAYLOAD_BYTES",
    "DOODLE_MAX_PIXELS",
    "DOODLE_MAX_SMOOTH_SUBDIV_VERTICES",
    "DOODLE_MAX_TEXT_CHARS",
    "DOODLE_MAX_TITLE_CHARS",
    "DOODLE_MAX_TOTAL_TEXT_CHARS",
    "DOODLE_MAX_TOTAL_VERTICES",
    "DOODLE_MAX_WIDTH",
    "DOODLE_MIN_HEIGHT",
    "DOODLE_MIN_WIDTH",
    "DOODLE_MOOD_ALIASES",
    "DOODLE_SIGNATURE_TEXT",
    "DOODLE_STAMP_KINDS",
    "DOODLE_THEMES",
    "HEX_COLOR_RE",
    "ArcElement",
    "DoodleElement",
    "DoodleExpression",
    "DoodleFormat",
    "DoodleLayout",
    "DoodleSpec",
    "DoodleStampKind",
    "DoodleTheme",
    "EllipseElement",
    "LineElement",
    "PolygonElement",
    "RectElement",
    "SpeechBubbleElement",
    "StampElement",
    "StrokeElement",
    "TextElement",
    "build_diary_mood_doodle_spec",
    "build_preset_doodle_spec",
    "resolve_doodle_mood",
    "sanitize_doodle_spec_json",
]
