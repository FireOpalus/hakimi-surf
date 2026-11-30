"""Card dimensions, theme palettes, Pillow pixel limit, and render result types."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from PIL import Image

CARD_WIDTH = 960
MIN_CARD_WIDTH = 320
MAX_CARD_WIDTH = 1440
MAX_CARD_HEIGHT = 4400
MIN_CARD_HEIGHT = 320
HARD_MAX_CARD_HEIGHT = 6000
MAX_RENDER_PIXELS = MAX_CARD_WIDTH * HARD_MAX_CARD_HEIGHT  # 8,640,000 px (~25 MiB RGB)
MAX_CARD_BYTES = 4_500_000
MAX_INPUT_CHARS = 8000

CJK_FONT_PATHS = (
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
)
MONO_FONT_PATHS = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
    *CJK_FONT_PATHS,
)


def apply_pillow_pixel_limit(limit: int = MAX_RENDER_PIXELS) -> int:
    """Apply process-wide Pillow pixel cap (intended for standalone ``doc_render`` process)."""
    bounded = min(max(1, int(limit)), MAX_RENDER_PIXELS)
    Image.MAX_IMAGE_PIXELS = bounded
    return bounded


@dataclass(frozen=True)
class CardPalette:
    outer_bg: str
    card_bg: str
    card_border: str
    accent: str
    divider: str
    heading: str
    body: str
    bold: str
    muted: str
    code_bg: str
    code_border: str
    code_header_bg: str
    code_lang: str
    code_text: str
    inline_code_bg: str
    inline_code_text: str
    quote_bg: str
    quote_bar: str
    quote_text: str
    table_header_bg: str
    table_odd_bg: str
    table_even_bg: str
    table_border: str
    table_header_text: str
    table_text: str


CARD_THEMES: dict[str, CardPalette] = {
    "lavender": CardPalette(
        outer_bg="#f2eef9",
        card_bg="#ffffff",
        card_border="#e3dce9",
        accent="#7355bc",
        divider="#eee9f4",
        heading="#221b33",
        body="#282238",
        bold="#1a1428",
        muted="#807994",
        code_bg="#1e1b29",
        code_border="#352f47",
        code_header_bg="#2a2438",
        code_lang="#b7add2",
        code_text="#ebe6f7",
        inline_code_bg="#efeaf8",
        inline_code_text="#543a99",
        quote_bg="#f6f2fc",
        quote_bar="#7e61c4",
        quote_text="#4b4360",
        table_header_bg="#ebe4f7",
        table_odd_bg="#ffffff",
        table_even_bg="#f8f6fc",
        table_border="#d8cfe8",
        table_header_text="#281e40",
        table_text="#2e2840",
    ),
    "light": CardPalette(
        outer_bg="#f1f5f9",
        card_bg="#ffffff",
        card_border="#dbe3ec",
        accent="#2563eb",
        divider="#e2e8f0",
        heading="#0f172a",
        body="#1e293b",
        bold="#0f172a",
        muted="#64748b",
        code_bg="#0f172a",
        code_border="#334155",
        code_header_bg="#1e293b",
        code_lang="#cbd5e1",
        code_text="#f1f5f9",
        inline_code_bg="#e2e8f0",
        inline_code_text="#1d4ed8",
        quote_bg="#f8fafc",
        quote_bar="#3b82f6",
        quote_text="#475569",
        table_header_bg="#e2e8f0",
        table_odd_bg="#ffffff",
        table_even_bg="#f8fafc",
        table_border="#cbd5e1",
        table_header_text="#0f172a",
        table_text="#1e293b",
    ),
    "dark": CardPalette(
        outer_bg="#12111a",
        card_bg="#1b1926",
        card_border="#2f2b42",
        accent="#a78bfa",
        divider="#2c283e",
        heading="#f5f3ff",
        body="#e2ddf5",
        bold="#ffffff",
        muted="#9b92b8",
        code_bg="#110f19",
        code_border="#332e48",
        code_header_bg="#1d1a2c",
        code_lang="#c4b5fd",
        code_text="#ede9fe",
        inline_code_bg="#2b2540",
        inline_code_text="#c4b5fd",
        quote_bg="#242034",
        quote_bar="#8b5cf6",
        quote_text="#c7c0dd",
        table_header_bg="#2b2540",
        table_odd_bg="#1b1926",
        table_even_bg="#221e30",
        table_border="#3a3354",
        table_header_text="#f5f3ff",
        table_text="#e2ddf5",
    ),
}


class CardRenderError(Exception):
    """Constant-code card rendering validation or size failure."""

    def __init__(self, code: str, message: str = "") -> None:
        self.code = code
        self.message = message or code
        super().__init__(self.code)


@dataclass(frozen=True)
class RenderedCard:
    """Bounded rendered card image and metadata."""

    image_bytes: bytes
    width: int
    height: int
    format: Literal["png", "jpeg"]
    mime_type: str
    filename: str
    byte_size: int
    truncated: bool

    def to_metadata(self) -> dict[str, Any]:
        return {
            "width": self.width,
            "height": self.height,
            "format": self.format,
            "byte_size": self.byte_size,
            "truncated": self.truncated,
        }
