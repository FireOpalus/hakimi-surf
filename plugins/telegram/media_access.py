"""Short-lived Telegram media grants for jobs that outlive a plugin process."""

from __future__ import annotations

import asyncio
import hashlib
import re
from collections import OrderedDict
from collections.abc import Callable
from typing import Any

from hakimi_plugin_sdk import HakimiPluginClient, PluginRpcError

from .helpers import _MAX_SEEN_MEDIA_IDS

_STATE_KEY = "tg_media_grants"
_TTL_SECONDS = 15 * 60
# Unaddressed group photos may be requested later in the live chat history.
# Never extend the persisted grant on a restart or for other media kinds.
_LIVE_IMAGE_SECONDS = 30 * 60
# Tolerate bounded backward NTP clock steps without invalidating active grants.
_MAX_CLOCK_SKEW_SECONDS = 60
# Each SHA-256 hex digest and UTC expiry takes 80 bytes including JSON separators.
# Leave room for the account and envelope in the bus's default 16 KiB KV slot.
_SAVED_LIMIT = 192


class MediaGrants:
    def __init__(self, client: HakimiPluginClient, bot_id: str, clock: Callable[[], float]):
        self._client = client
        self._bot_id = bot_id
        self._clock = clock
        self._expires: dict[str, int] | None = None
        self._live_images: OrderedDict[str, float] = OrderedDict()
        self._lock = asyncio.Lock()

    def _key(self, kind: str, media_id: str) -> str:
        return hashlib.sha256(f"{self._bot_id}:{kind}:{media_id}".encode()).hexdigest()

    async def _load(self) -> dict[str, int]:
        # Load on first media use only. A broken KV read must not pause text chat.
        if self._expires is None:
            try:
                state = await self._client.state_get(_STATE_KEY)
            except PluginRpcError as exc:
                if exc.code != "state_corrupt":
                    raise
                state = None
            saved = (
                state.get("expires")
                if isinstance(state, dict) and state.get("bot_id") == self._bot_id
                else None
            )
            self._expires = {}
            if isinstance(saved, dict) and len(saved) <= _SAVED_LIMIT:
                now = self._clock()
                self._expires = {
                    key: end
                    for key, end in saved.items()
                    if isinstance(key, str)
                    and re.fullmatch("[0-9a-f]{64}", key)
                    and type(end) is int
                    and now < end <= now + _TTL_SECONDS
                }
        return self._expires

    async def remember(self, parsed: dict[str, Any]) -> None:
        images = [self._key("image", ref["file"]) for ref in parsed.get("images", ())]
        keys = images + [
            self._key(kind, ref[field])
            for name, kind, field in (
                ("audios", "audio", "file"),
                ("files", "file", "file_id"),
            )
            for ref in parsed.get(name, ())
        ]
        if not keys:
            return
        async with self._lock:
            await self._persist(keys)
            end = self._clock() + _LIVE_IMAGE_SECONDS
            for key in images:
                self._live_images[key] = end
                self._live_images.move_to_end(key)
            while len(self._live_images) > _MAX_SEEN_MEDIA_IDS:
                self._live_images.popitem(last=False)

    async def _persist(self, keys: list[str]) -> None:
        existing = await self._load()
        now = int(self._clock())
        # The in-process hint cache is larger than the durable window. An
        # older ID used again must be brought back into the saved window.
        saved = set(list(existing)[-_SAVED_LIMIT:])
        if all(
            key in saved
            and now + _TTL_SECONDS // 2
            < existing[key]
            <= now + _TTL_SECONDS + _MAX_CLOCK_SKEW_SECONDS
            for key in keys
        ):
            return
        updated = {
            key: end
            for key, end in existing.items()
            if now < end <= now + _TTL_SECONDS + _MAX_CLOCK_SKEW_SECONDS
        }
        for key in keys:
            updated.pop(key, None)
            updated[key] = now + _TTL_SECONDS
        entries = list(updated.items())
        # Publish only after durable acknowledgement. A failed write must
        # leave the next poll free to retry the same grant.
        await self._client.state_set(
            _STATE_KEY,
            {"bot_id": self._bot_id, "expires": dict(entries[-_SAVED_LIMIT:])},
        )
        self._expires = dict(entries[-_MAX_SEEN_MEDIA_IDS:])

    async def allows(self, kind: str, media_id: str) -> bool:
        async with self._lock:
            grants = await self._load()
            now = self._clock()
            key = self._key(kind, media_id)
            if kind == "image" and key in self._live_images:
                return (
                    now
                    <= self._live_images[key]
                    <= now + _LIVE_IMAGE_SECONDS + _MAX_CLOCK_SKEW_SECONDS
                )
            return now < grants.get(key, 0) <= now + _TTL_SECONDS + _MAX_CLOCK_SKEW_SECONDS
