"""Fetch only bounded public QQ CDN images; pin validated DNS results at connect time."""

import asyncio
import base64
import hashlib
import io
import re
import warnings
from dataclasses import dataclass
from urllib.parse import urlsplit

import aiohttp
from PIL import Image, ImageOps

from .config import Settings
from .media_fetch_base import (
    BROWSER_AGENT as BROWSER_AGENT,
)
from .media_fetch_base import (
    MediaFetchBase,
    MediaHTTPFailure,
    check_declared_byte_size,
    create_pinned_media_session,
    decode_bounded_base64_payload,
    fetch_bounded_http_media,
)
from .media_fetch_base import (
    PublicResolver as PublicResolver,
)
from .models import ImageRef
from .net_safety import validate_public_url
from .security import Rejected

MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_CARD_PREVIEW_IMAGE_BYTES = 5 * 1024 * 1024
HTTP_IMAGE_TIMEOUT = 12
CARD_PREVIEW_IMAGE_TIMEOUT = 6
MIN_CARD_PREVIEW_LONG_EDGE = 120
MIN_CARD_PREVIEW_SHORT_EDGE = 64
MAX_ENCODED_JPEG_BYTES = 800 * 1024
HTTP_FALLBACK_HOSTS = {"multimedia.nt.qq.com.cn", "gchat.qpic.cn"}
STATIC_QQ_IMAGE_HOSTS = frozenset({"gxh.vip.qq.com"})
_NAPCAT_FAILFAST_CODES = frozenset(
    {
        "onebot_rpc_timeout",
        "onebot_disconnected",
        "onebot_unavailable",
        "module_disabled",
    }
)
_ALLOWED_IMAGE_CONTENT_TYPES = frozenset({"image/jpeg", "image/png", "image/webp", "image/gif"})
_ALLOWED_CARD_PREVIEW_CONTENT_TYPES = _ALLOWED_IMAGE_CONTENT_TYPES | {"image/jpg"}


def _allowed_image_host(scheme: str, host: str, *, allow_http: bool) -> bool:
    if scheme == "http" and not (allow_http and host in HTTP_FALLBACK_HOSTS):
        return False
    return host.endswith(".qpic.cn") or host in {
        "multimedia.nt.qq.com",
        "multimedia.nt.qq.com.cn",
        *STATIC_QQ_IMAGE_HOSTS,
    }


def _is_static_qq_image_url(url: str) -> bool:
    if not url:
        return False
    try:
        validate_image_url(url)
    except Rejected:
        return False
    return (urlsplit(url).hostname or "").lower() in STATIC_QQ_IMAGE_HOSTS


def validate_image_url(url: str, *, allow_http: bool = False) -> str:
    schemes = ("https", "http") if allow_http else ("https",)
    checked = validate_public_url(
        url,
        schemes=schemes,
        max_length=4096,
        allow_fragment=False,
        allow_ip_literal=False,
        host_validator=lambda scheme, host: _allowed_image_host(
            scheme, host, allow_http=allow_http
        ),
    )
    if checked is None:
        raise Rejected("image_origin_forbidden")
    return checked


def validate_public_image_url(url: str) -> str:
    """Validate a public HTTPS/HTTP share-card cover image URL with strict SSRF guards."""
    checked = validate_public_url(
        url,
        schemes=("https", "http"),
        max_length=2048,
        allow_fragment=False,
        allow_ip_literal=False,
        require_dotted_domain=True,
    )
    if checked is None:
        raise Rejected("image_origin_forbidden")
    return checked


@dataclass(frozen=True)
class ModelImage:
    data: str
    mime_type: str = "image/jpeg"
    thumbnail: str = ""
    digest: str = ""
    resolution: str = "low"
    tiles: tuple[str, ...] = ()
    tile_thumbnails: tuple[str, ...] = ()

    def gate(self):
        return ModelImage(self.thumbnail or self.data, self.mime_type, digest=self.digest)

    def block(self) -> dict:
        return {
            "type": "image",
            "data": self.data,
            "mime_type": self.mime_type,
            "resolution": self.resolution,
        }

    def tile_images(self) -> list["ModelImage"]:
        if len(self.tiles) != 2:
            return [self]
        return [
            ModelImage(
                self.tiles[idx],
                self.mime_type,
                thumbnail=(
                    self.tile_thumbnails[idx] if idx < len(self.tile_thumbnails) else self.thumbnail
                ),
                digest=self.digest if idx == 0 else "",
                resolution=self.resolution,
            )
            for idx in range(2)
        ]

    def memory_bytes(self) -> int:
        return (
            len(self.data)
            + len(self.thumbnail)
            + sum(len(t) for t in self.tiles)
            + sum(len(t) for t in self.tile_thumbnails)
        )


def _scale_box(img: Image.Image, max_long: int, max_short: int) -> Image.Image:
    w, h = img.size
    scale = min(1.0, max_long / max(1, max(w, h)), max_short / max(1, min(w, h)))
    if scale < 1.0:
        return img.resize(
            (max(1, round(w * scale)), max(1, round(h * scale))),
            Image.Resampling.LANCZOS,
        )
    return img


def _encode_jpeg(
    img: Image.Image,
    quality: int,
    *,
    subsampling: int = 0,
    max_bytes: int = MAX_ENCODED_JPEG_BYTES,
) -> bytes:
    img.info.clear()
    attempts = [(quality, subsampling), (78, 0), (72, 2), (65, 2)]
    best = b""
    seen = set()
    for q, sub in attempts:
        if (q, sub) in seen:
            continue
        seen.add((q, sub))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=q, subsampling=sub, optimize=True)
        raw = buf.getvalue()
        if not best or len(raw) < len(best):
            best = raw
        if len(raw) <= max_bytes:
            return raw
    return best


def _make_thumb(img: Image.Image, edge: int) -> str:
    tiny = img.copy()
    tiny.thumbnail((edge, edge), Image.Resampling.LANCZOS)
    tiny.info.clear()
    buf = io.BytesIO()
    tiny.save(buf, format="JPEG", quality=72, optimize=True)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def normalize_image(
    raw: bytes,
    max_pixels: int,
    *,
    standard_max_edge: int = 1600,
    tall_max_edge: int = 2560,
    min_long_edge: int = 0,
    min_short_edge: int = 0,
) -> ModelImage:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(raw)) as source:
                if (
                    source.format not in {"JPEG", "PNG", "WEBP", "GIF"}
                    or source.width * source.height > max_pixels
                    or source.width < 1
                    or source.height < 1
                ):
                    raise Rejected("image_format_or_size")
                orig_raw_w, orig_raw_h = source.width, source.height
                raw_long = max(orig_raw_w, orig_raw_h)
                raw_short = min(orig_raw_w, orig_raw_h)
                if (min_long_edge > 0 and raw_long < min_long_edge) or (
                    min_short_edge > 0 and raw_short < min_short_edge
                ):
                    raise Rejected("card_preview_too_small")
                raw_aspect = raw_long / max(1, min(orig_raw_w, orig_raw_h))
                animated = bool(getattr(source, "is_animated", False))
                if (
                    not animated
                    and source.format == "JPEG"
                    and raw_aspect <= 4.5
                    and raw_long > tall_max_edge * 2
                ):
                    source.draft("RGB", (tall_max_edge, tall_max_edge))
                source.seek(0)
                source.load()
                full = ImageOps.exif_transpose(source).convert("RGB")
                orig_w, orig_h = full.size
                aspect = max(orig_w, orig_h) / max(1, min(orig_w, orig_h))
                tiles: tuple[str, ...] = ()
                tile_thumbnails: tuple[str, ...] = ()
                if animated:
                    if (
                        source.n_frames > 300
                        or source.n_frames * orig_raw_w * orig_raw_h > 64_000_000
                    ):
                        raise Rejected("image_animation_too_long")
                    full.thumbnail((768, 768), Image.Resampling.LANCZOS)
                    source.seek(source.n_frames - 1)
                    last = ImageOps.exif_transpose(source).convert("RGB")
                    last.thumbnail((768, 768), Image.Resampling.LANCZOS)
                    stitched = Image.new(
                        "RGB",
                        (full.width + last.width, max(full.height, last.height)),
                        "white",
                    )
                    stitched.paste(full, (0, 0))
                    stitched.paste(last, (full.width, 0))
                    resized = stitched
                    resized.thumbnail((1152, 768), Image.Resampling.LANCZOS)
                    encoded = _encode_jpeg(resized, 82, subsampling=2)
                    resolution = "medium"
                elif aspect <= 2.2:
                    short_cap = max(384, round(standard_max_edge * 0.75))
                    resized = _scale_box(full, standard_max_edge, short_cap)
                    encoded = _encode_jpeg(resized, 85, subsampling=0)
                    resolution = "high" if raw_long >= 1200 else "medium"
                else:
                    tall_short_cap = min(1080, tall_max_edge)
                    resized = _scale_box(full, tall_max_edge, tall_short_cap)
                    encoded = _encode_jpeg(resized, 86, subsampling=0)
                    resolution = "high"
                    if aspect > 4.5 and max(orig_w, orig_h) > tall_max_edge:
                        overlap = min(96, max(32, max(orig_w, orig_h) // 40))
                        if orig_h >= orig_w:
                            mid = orig_h // 2
                            crops = (
                                full.crop((0, 0, orig_w, min(orig_h, mid + overlap // 2))),
                                full.crop((0, max(0, mid - overlap // 2), orig_w, orig_h)),
                            )
                        else:
                            mid = orig_w // 2
                            crops = (
                                full.crop((0, 0, min(orig_w, mid + overlap // 2), orig_h)),
                                full.crop((max(0, mid - overlap // 2), 0, orig_w, orig_h)),
                            )
                        tile_list = []
                        tile_thumb_list = []
                        for crop in crops:
                            scaled_tile = _scale_box(crop, tall_max_edge, tall_short_cap)
                            tile_bytes = _encode_jpeg(scaled_tile, 86, subsampling=0)
                            tile_list.append(base64.b64encode(tile_bytes).decode("ascii"))
                            tile_thumb_list.append(_make_thumb(scaled_tile, 512))
                        tiles = tuple(tile_list)
                        tile_thumbnails = tuple(tile_thumb_list)
                thumb_b64 = _make_thumb(resized, 512 if aspect > 2.2 else 448)
        return ModelImage(
            base64.b64encode(encoded).decode("ascii"),
            thumbnail=thumb_b64,
            digest=hashlib.sha256(raw).hexdigest(),
            resolution=resolution,
            tiles=tiles,
            tile_thumbnails=tile_thumbnails,
        )
    except (OSError, ValueError, Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise Rejected("invalid_image") from None


class ImageHTTPFailure(MediaHTTPFailure):
    def __init__(self, status):
        super().__init__("image_http_failed", status)


class ImageLoader(MediaFetchBase):
    _media_kind = "image"
    _warn_event = "image_download_failed"
    _http_timeout = HTTP_IMAGE_TIMEOUT
    _legacy_tls = True
    _cache_limit_bytes = 48 * 1024 * 1024
    _cache_max_entries = 1024
    _cache_max_aliases = 4096
    _decode_concurrency = 1

    def __init__(self, settings: Settings, transport=None, *, plugin_bus=None):
        super().__init__(settings, transport, plugin_bus=plugin_bus)
        # Shared by all sessions; only one image transfer can occupy the domestic uplink.
        self.ws_images = asyncio.Semaphore(1)

    def failure_status(self, ref):
        limit = min(self.s.image_max_bytes, MAX_IMAGE_BYTES)
        return "oversized" if ref.file_size and ref.file_size > limit else "unavailable"

    async def load(self, refs: list[ImageRef]) -> list[ModelImage]:
        if not refs:
            return []
        if not self.s.images_enabled or len(refs) > 2:
            raise Rejected("images_disabled_or_excessive")
        images = []
        async with self.download_slots, self._client() as client:
            for ref in refs:
                images.append(await self.cached_one(client, ref, "legacy"))
        return images

    async def _napcat(self, ref):
        if self.transport is None or not re.fullmatch(r"[A-Za-z0-9_.=+\-]{1,1024}", ref.file):
            return None, []
        if ref.file in {".", ".."}:
            return None, []
        urls = []
        maximum = min(self.s.image_max_bytes, MAX_IMAGE_BYTES)
        async with self.ws_images:
            for action in ("get_image", "get_file"):
                try:
                    async with asyncio.timeout(15):
                        value = await self.transport.call(action, {"file": ref.file})
                    if not isinstance(value, dict):
                        raise Rejected("image_rpc_invalid")
                    check_declared_byte_size(
                        value.get("file_size"),
                        max_bytes=maximum,
                        too_large_code="image_too_large",
                    )
                    raw = value.get("base64")
                    if isinstance(raw, str) and raw:
                        decoded = decode_bounded_base64_payload(
                            raw,
                            max_bytes=maximum,
                            too_large_code="image_too_large",
                        )
                        return decoded, urls
                    url = value.get("url")
                    if isinstance(url, str) and url.startswith("https://"):
                        validate_image_url(url)
                        urls.append(url)
                except (Rejected, TimeoutError, OSError, ValueError) as exc:
                    self._warn("napcat", exc)
                    if str(exc) == "image_too_large":
                        raise
                    if isinstance(exc, TimeoutError) or (
                        isinstance(exc, Rejected) and str(exc) in _NAPCAT_FAILFAST_CODES
                    ):
                        break
        return None, urls

    async def _http_one(self, client, url, *, allow_http=False):
        maximum = min(self.s.image_max_bytes, MAX_IMAGE_BYTES)
        return await fetch_bounded_http_media(
            client,
            url,
            url_validator=lambda candidate: validate_image_url(candidate, allow_http=allow_http),
            max_bytes=maximum,
            timeout_seconds=HTTP_IMAGE_TIMEOUT,
            accept="image/jpeg,image/png,image/webp,image/gif",
            http_error_factory=ImageHTTPFailure,
            download_failed_code="image_download_failed",
            too_large_code="image_too_large",
            allowed_content_types=_ALLOWED_IMAGE_CONTENT_TYPES,
            max_redirects=0,
            require_non_empty=False,
        )

    def _card_preview_client(self):
        return create_pinned_media_session(
            total_timeout=CARD_PREVIEW_IMAGE_TIMEOUT,
            legacy_tls=False,
        )

    async def _http_card_preview(self, url: str, *, maximum: int) -> bytes:
        card_max = min(maximum, MAX_CARD_PREVIEW_IMAGE_BYTES)
        async with self._card_preview_client() as preview_client:
            return await fetch_bounded_http_media(
                preview_client,
                url,
                url_validator=validate_public_image_url,
                max_bytes=card_max,
                timeout_seconds=CARD_PREVIEW_IMAGE_TIMEOUT,
                accept="image/jpeg,image/png,image/webp,image/gif",
                http_error_factory=ImageHTTPFailure,
                download_failed_code="image_download_failed",
                too_large_code="image_too_large",
                allowed_content_types=_ALLOWED_CARD_PREVIEW_CONTENT_TYPES,
                max_redirects=2,
                require_non_empty=True,
            )

    @staticmethod
    def _is_http_fallback_retryable(exc: BaseException, url: str) -> bool:
        # Never downgrade redirects, oversized/invalid bodies or rejected origins.
        retryable = isinstance(exc, (TimeoutError, aiohttp.ClientError, OSError)) or (
            isinstance(exc, ImageHTTPFailure) and (exc.status == 403 or exc.status >= 500)
        )
        return retryable and urlsplit(url).hostname in HTTP_FALLBACK_HOSTS

    async def _http_with_fallback(self, client, url: str) -> bytes:
        try:
            return await self._http_one(client, url)
        except (Rejected, TimeoutError, aiohttp.ClientError, OSError, ValueError) as exc:
            self._warn("https", exc)
            if not self._is_http_fallback_retryable(exc, url):
                raise
            return await self._http_one(
                client, "http://" + url.removeprefix("https://"), allow_http=True
            )

    async def _fetch_raw_with_client(self, client, ref, *, maximum: int) -> bytes:
        if ref.file_size and ref.file_size > maximum:
            raise Rejected("image_too_large")
        if getattr(ref, "is_card_preview", False):
            if not ref.url:
                raise Rejected("image_url_unavailable")
            raw = await self._http_card_preview(ref.url, maximum=maximum)
            if len(raw) > min(maximum, MAX_CARD_PREVIEW_IMAGE_BYTES):
                raise Rejected("image_too_large")
            return raw
        if ref.file.startswith("plugin_media:"):
            return await self._fetch_plugin_media(
                ref.file,
                maximum=maximum,
                unavailable_code="image_url_unavailable",
                download_failed_code="image_download_failed",
                too_large_code="image_too_large",
            )
        if _is_static_qq_image_url(ref.url):
            raw = await self._http_with_fallback(client, ref.url)
            if len(raw) > maximum:
                raise Rejected("image_too_large")
            return raw
        if getattr(self.s, "image_prefer_direct_url", False) and ref.url:
            try:
                raw = await self._http_one(client, ref.url)
            except (Rejected, TimeoutError, aiohttp.ClientError, OSError, ValueError) as exc:
                self._warn("https", exc)
                if isinstance(exc, Rejected) and str(exc) in {
                    "image_too_large",
                    "image_origin_forbidden",
                    "image_address_forbidden",
                }:
                    raise
                napcat_raw, refreshed = await self._napcat(ref)
                if napcat_raw is not None:
                    raw = napcat_raw
                else:
                    fresh_url = next((u for u in refreshed if u != ref.url), "")
                    if fresh_url:
                        raw = await self._http_with_fallback(client, fresh_url)
                    elif self._is_http_fallback_retryable(exc, ref.url):
                        raw = await self._http_one(
                            client, "http://" + ref.url.removeprefix("https://"), allow_http=True
                        )
                    else:
                        raise
            if len(raw) > maximum:
                raise Rejected("image_too_large")
            return raw
        raw, refreshed = await self._napcat(ref)
        if raw is not None:
            if len(raw) > maximum:
                raise Rejected("image_too_large")
            return raw
        # Prefer a freshly resolved CDN URL, otherwise use the authenticated event's URL.
        url = next(iter(refreshed), ref.url)
        if not url:
            raise Rejected("image_url_unavailable")
        raw = await self._http_with_fallback(client, url)
        if len(raw) > maximum:
            raise Rejected("image_too_large")
        return raw

    async def fetch_raw(self, ref: ImageRef, *, max_bytes: int | None = None) -> bytes:
        limit = min(max_bytes or MAX_IMAGE_BYTES, self.s.image_max_bytes, MAX_IMAGE_BYTES)
        async with self.download_slots, self._client() as client:
            return await self._fetch_raw_with_client(client, ref, maximum=limit)

    async def _one(self, client, ref):
        maximum = min(self.s.image_max_bytes, MAX_IMAGE_BYTES)
        raw = await self._fetch_raw_with_client(client, ref, maximum=maximum)
        if getattr(ref, "is_card_preview", False):
            return await self.normalize(
                raw,
                min_long_edge=MIN_CARD_PREVIEW_LONG_EDGE,
                min_short_edge=MIN_CARD_PREVIEW_SHORT_EDGE,
            )
        return await self.normalize(raw)

    async def normalize(self, raw, *, min_long_edge: int = 0, min_short_edge: int = 0):
        async with self.decode_slots:
            return await asyncio.to_thread(
                normalize_image,
                raw,
                self.s.image_max_pixels,
                standard_max_edge=self.s.image_standard_max_edge,
                tall_max_edge=self.s.image_tall_max_edge,
                min_long_edge=min_long_edge,
                min_short_edge=min_short_edge,
            )

    def _current_edges(self):
        return (self.s.image_standard_max_edge, self.s.image_tall_max_edge)

    def _cache_variant(self):
        return self._current_edges()

    async def load_results(
        self, refs: list[ImageRef], *, scope="legacy"
    ) -> list[ModelImage | None]:
        """Keep positions for sender attribution; a failed image never aborts ordinary chat."""
        if len(refs) > 2:
            raise Rejected("images_disabled_or_excessive")
        if not refs or not self.s.images_enabled:
            return [None for _ in refs]
        results = []
        async with self.download_slots, self._client() as client:
            for ref in refs:
                try:
                    results.append(await self.cached_one(client, ref, scope))
                except (Rejected, TimeoutError, aiohttp.ClientError, OSError, ValueError) as exc:
                    self._warn("fallback", exc)
                    results.append(None)
        return results
