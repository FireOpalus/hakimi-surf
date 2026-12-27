"""Standalone hot-plug Telegram social chat plugin."""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import logging
import os
import time
from collections import OrderedDict
from typing import Any, Literal

import httpx

from hakimi_plugin_sdk import (
    BlobResult,
    HakimiPluginClient,
    PluginRpcError,
    PluginRuntimeConfig,
    resolve_plugin_connection_env,
    run_plugin_main,
)

from .delivery import (
    handle_chat_delivery,
    handle_config_update,
    handle_document_delivery,
    handle_media_delivery,
    handle_media_fetch,
    handle_react_delivery,
    handle_typing_delivery,
    handle_voice_delivery,
    validate_config_id_list,
)
from .helpers import (
    _ALLOWED_AUDIO_EXTENSIONS,
    _AUDIO_CMD_PREFIXES,
    _B23_PATH_RE,
    _MAX_CONFIG_IDS,
    _MAX_FETCH_BYTES,
    _MAX_INBOUND_AUDIOS,
    _MAX_INBOUND_FILES,
    _MAX_INBOUND_IMAGES,
    _MAX_OUTBOUND_MEDIA_B64_CHARS,
    _MAX_OUTBOUND_MEDIA_BYTES,
    _MAX_PHOTO_FILE_BYTES,
    _MAX_QUOTED_TEXT_CHARS,
    _MAX_SEEN_MEDIA_IDS,
    _MAX_TEXT_CHARS,
    _NUMERIC_ID_RE,
    _TELEGRAM_CAPABILITIES,
    _TG_EMOJI_ID_FALLBACK,
    _TG_REACTION_EMOJI_MAP,
    _detect_image_magic,
    _extract_bili_entity_urls,
    _format_sender_name,
    _guess_audio_ext,
    _is_learn_song_caption,
    _map_tg_reaction_emoji,
    _parse_id_set,
    _parse_reply_id,
    _sanitize_filename_stem,
    _sanitize_media_filename,
    _utf16_slice,
)
from .inbound import (
    extract_media_from_message,
    normalize_command_and_mention,
    parse_telegram_update,
)
from .media_access import MediaGrants
from .tg_api import DEFAULT_TG_API_BASE, TelegramApiError, TelegramBotApi

log = logging.getLogger("hakimi_plugin_telegram")


class TelegramPlugin:
    """Stateful out-of-process Telegram Bot plugin wrapping HakimiPluginClient."""

    def __init__(
        self,
        *,
        ws_url: str,
        token: str,
        bot_token: str,
        owner_user_id: str = "",
        allowed_users: set[str] | None = None,
        allowed_groups: set[str] | None = None,
        proactive_groups: set[str] | None = None,
        private_mode: Literal["owner_only", "owner_and_allowlist"] = "owner_only",
        poll_timeout: int = 25,
        api_base: str = DEFAULT_TG_API_BASE,
        http: httpx.AsyncClient | None = None,
        api: TelegramBotApi | None = None,
        clock: Any = None,
        connect_factory: Any = None,
        reconnect_min: float = 1.0,
        reconnect_max: float = 30.0,
        enable_polling: bool = True,
    ) -> None:
        clean_owner = str(owner_user_id or "").strip()
        if clean_owner and not _NUMERIC_ID_RE.fullmatch(clean_owner):
            raise ValueError("TG_OWNER_USER_ID must be a numeric Telegram user ID")
        self.owner_user_id = clean_owner
        # Let the kernel detect a changed local DM contact after a reconnect
        # without publishing the Telegram user ID or a guessable hash of it.
        self._env_contact_revision = (
            hmac.digest(bot_token.encode(), f"env-contact:{clean_owner}".encode(), "sha256").hex()
            if clean_owner
            else ""
        )
        self.allowed_users: set[str] = {
            u for u in (allowed_users or set()) if _NUMERIC_ID_RE.fullmatch(u)
        }
        self.allowed_groups: set[str] = {
            g for g in (allowed_groups or set()) if _NUMERIC_ID_RE.fullmatch(g)
        }
        if proactive_groups is None:
            self.proactive_groups: set[str] = set(self.allowed_groups)
        else:
            self.proactive_groups = {
                g
                for g in proactive_groups
                if _NUMERIC_ID_RE.fullmatch(g) and g in self.allowed_groups
            }
        self.private_mode: Literal["owner_only", "owner_and_allowlist"] = (
            "owner_and_allowlist" if private_mode == "owner_and_allowlist" else "owner_only"
        )
        self.memory_mirror_enabled: bool = False
        self._config_source: Literal["env", "admin"] = "env"
        self._env_defaults: dict[str, Any] = {
            "allowed_groups": sorted(self.allowed_groups),
            "proactive_groups": sorted(self.proactive_groups),
            "private_mode": self.private_mode,
            "allowed_users": sorted(self.allowed_users),
            "memory_mirror_enabled": False,
        }
        self._tg_connected: bool = False
        self.poll_timeout = max(5, min(int(poll_timeout), 50))
        self.enable_polling = bool(enable_polling)
        self._reconnect_min = max(0.01, float(reconnect_min))
        self._reconnect_max = max(self._reconnect_min, float(reconnect_max))
        self.clock = clock if clock is not None else time.time

        self._owns_api = api is None
        self.api = (
            api if api is not None else TelegramBotApi(bot_token, api_base=api_base, http=http)
        )
        self.bot_id: str = ""
        self.bot_username: str = ""
        self._offset: int | None = None
        self._module_enabled: bool = True
        self._poll_welcome: dict[str, Any] | None = None
        self._identity_publish_lock = asyncio.Lock()
        self._stopped: bool = False
        self._bootstrap_task: asyncio.Task[None] | None = None
        self._bootstrap_retry_after: float | None = None
        self._poll_task: asyncio.Task[None] | None = None
        self._media_registry: OrderedDict[str, tuple[str, str]] = OrderedDict()
        self._media_grants: MediaGrants | None = None
        self._rx_count: int = 0
        self._tx_count: int = 0
        self._last_error: str = ""

        config = PluginRuntimeConfig(
            ws_url=ws_url,
            plugin_id="telegram",
            token=token,
            display_name="Telegram 社交",
            description="Telegram Bot 收发消息、媒体拉取、语音泡泡、翻唱歌曲投递与自主冒泡",
            scopes=("chat", "media", "sensors"),
            node_region="KR",
            chat_platforms=("telegram",),
            capabilities=(*_TELEGRAM_CAPABILITIES, "chat_config_sync"),
            voice_format="ogg_opus",
            attention_level="LOW",
            reconnect_min=reconnect_min,
            reconnect_max=reconnect_max,
        )
        self.client = HakimiPluginClient(
            config,
            initial_status=self._status_snapshot(connected=False),
            connect_factory=connect_factory,
        )
        self._bind_handlers()

    def _bind_handlers(self) -> None:
        self.client.on_connect(self._on_connect)
        self.client.on_switch(self._on_switch)
        self.client.sensor(self._sensor_summary)
        self.client.on_chat_delivery(self._handle_chat_delivery)
        self.client.on_voice_delivery(self._handle_voice_delivery)
        self.client.on_media_delivery(self._handle_media_delivery)
        self.client.on_document_delivery(self._handle_document_delivery)
        self.client.on_react_delivery(self._handle_react_delivery)
        self.client.on_typing_delivery(self._handle_typing_delivery)
        self.client.on_media_fetch(self._handle_media_fetch)
        self.client.on_config_update(self._handle_config_update)

    def _status_snapshot(self, *, connected: bool) -> dict[str, Any]:
        return {
            "connected": bool(connected),
            "bot_id": self.bot_id if connected else "",
            "bot_username": self.bot_username if connected else "",
            "owner_configured": bool(self.owner_user_id),
            "env_contact_revision": self._env_contact_revision,
            "private_mode": self.private_mode,
            "allowed_groups": sorted(self.allowed_groups),
            "allowed_users": sorted(self.allowed_users),
            "allowed_groups_count": len(self.allowed_groups),
            "proactive_groups": sorted(self.proactive_groups),
            "memory_mirror_enabled": bool(self.memory_mirror_enabled),
            "config_source": self._config_source,
            "capabilities": list(_TELEGRAM_CAPABILITIES),
            "env_defaults": {
                "allowed_groups": list(self._env_defaults["allowed_groups"]),
                "proactive_groups": list(self._env_defaults["proactive_groups"]),
                "private_mode": self._env_defaults["private_mode"],
                "allowed_users": list(self._env_defaults["allowed_users"]),
                "memory_mirror_enabled": bool(self._env_defaults["memory_mirror_enabled"]),
            },
            "rx_count": self._rx_count,
            "tx_count": self._tx_count,
            "last_error": self._last_error,
        }

    def _remember_media(self, file_id: str, kind: str, filename_hint: str = "") -> None:
        if not file_id:
            return
        self._media_registry[file_id] = (kind, filename_hint)
        self._media_registry.move_to_end(file_id)
        while len(self._media_registry) > _MAX_SEEN_MEDIA_IDS:
            self._media_registry.popitem(last=False)

    def _private_allowed(self, user_id: str) -> bool:
        if not user_id or not _NUMERIC_ID_RE.fullmatch(user_id):
            return False
        if self.owner_user_id and user_id == self.owner_user_id:
            return True
        if self.private_mode == "owner_and_allowlist" and user_id in self.allowed_users:
            return True
        return False

    def _group_allowed(self, chat_id: str) -> bool:
        return bool(chat_id and chat_id in self.allowed_groups)

    def _delivery_allowed(self, params: dict[str, Any]) -> tuple[str, str]:
        if str(params.get("platform") or "") != "telegram":
            raise PluginRpcError("delivery_not_authorized", "platform mismatch")
        welcome = getattr(self.client, "welcome_payload", None)
        if (
            self._poll_welcome is not welcome
            or (welcome is not None and (not self._can_poll() or "bot_id" not in params))
            or params.get("bot_id", self.bot_id) != self.bot_id
        ):
            raise PluginRpcError("delivery_not_authorized", "bot identity mismatch")
        kind = str(params.get("kind") or "")
        conv_id = str(params.get("conversation_id") or "").strip()
        user_id = str(params.get("user_id") or "").strip()
        if kind == "private":
            if (
                not conv_id
                or (user_id and user_id != conv_id)
                or not self._private_allowed(conv_id)
            ):
                raise PluginRpcError("delivery_not_authorized", "private recipient not allowlisted")
            return kind, conv_id
        if kind == "group":
            if not self._group_allowed(conv_id):
                raise PluginRpcError("delivery_not_authorized", "group recipient not allowlisted")
            return kind, conv_id
        raise PluginRpcError("delivery_not_authorized", "unsupported chat kind")

    async def close(self) -> None:
        self._stopped = True
        for task in (self._bootstrap_task, self._poll_task):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        await self.client.stop()
        if self._owns_api:
            await self.api.close()

    async def _on_switch(self, enabled: bool) -> None:
        self._module_enabled = bool(enabled)

    async def _push_or_cache_status(
        self,
        *,
        connected: bool,
        configuration_issue: str | None,
    ) -> bool:
        snapshot = self._status_snapshot(connected=connected)
        if self.client.connected:
            try:
                await self.client.push_status(
                    snapshot,
                    configuration_issue=configuration_issue,
                )
                return True
            except Exception:
                return False
        else:
            self.client.set_status_cache(
                snapshot,
                configuration_issue=configuration_issue,
            )
            return False

    async def _complete_bootstrap(self) -> Literal["ready", "auth_failed", "transient"]:
        welcome = getattr(self.client, "welcome_payload", None)
        try:
            me = await self.api.get_me()
            bot_id = str(me["id"])
            if not _NUMERIC_ID_RE.fullmatch(bot_id) or bot_id.startswith("-"):
                raise ValueError("invalid Telegram bot ID")
            if welcome is not getattr(self.client, "welcome_payload", None):
                return "transient"
            if self.bot_id != bot_id:
                # A previous getUpdates (or its ACK) belongs exclusively to that bot.
                # Drain it before replacing the identity used by parse_update.
                if self._poll_task is not None and not self._poll_task.done():
                    self._poll_task.cancel()
                    await asyncio.gather(self._poll_task, return_exceptions=True)
                self._offset = None
                self._media_registry.clear()
                self._media_grants = MediaGrants(self.client, bot_id, self.clock)
            self.bot_id = bot_id
            self.bot_username = str(me.get("username") or "").strip()
            self._last_error = ""
            self._tg_connected = True
            self._bootstrap_retry_after = None
        except asyncio.CancelledError:
            raise
        except TelegramApiError as exc:
            self._last_error = exc.code
            self._tg_connected = False
            if exc.code == "tg_unauthorized":
                log.warning("event=tg_get_me_failed code=%s", exc.code)
                await self._push_or_cache_status(
                    connected=False,
                    configuration_issue="tg_bot_auth_failed",
                )
                return "auth_failed"
            self._bootstrap_retry_after = exc.retry_after
            log.warning("event=tg_get_me_transient_failed code=%s", exc.code)
            await self._push_or_cache_status(
                connected=False,
                configuration_issue=None,
            )
            return "transient"
        except Exception as exc:
            self._last_error = type(exc).__name__
            self._tg_connected = False
            self._bootstrap_retry_after = None
            log.warning("event=tg_get_me_transient_failed err=%s", type(exc).__name__)
            await self._push_or_cache_status(
                connected=False,
                configuration_issue=None,
            )
            return "transient"

        # Publish the verified identity before any resumed inbound frame. An
        # existing same-account poll already owns its cursor, while a new poller
        # still waits below for its saved offset.
        # Keep config.update from queuing a stale offline snapshot behind getMe.
        # Do not hold this lock over Telegram I/O or the reverse state RPC.
        async with self._identity_publish_lock:
            if welcome is not getattr(self.client, "welcome_payload", None):
                return "transient"
            if not await self._push_or_cache_status(connected=True, configuration_issue=None):
                self._poll_welcome = None
                self._tg_connected = False
                return "transient"
            self._poll_welcome = welcome
        try:
            # A legacy integer has no verified owner. Replay unconfirmed updates
            # through kernel deduplication instead of skipping another bot's mail.
            cursor = await self.client.state_get("tg_update_offset")
            saved_offset = cursor.get("offset") if isinstance(cursor, dict) else None
            if (
                isinstance(saved_offset, int)
                and not isinstance(saved_offset, bool)
                and saved_offset >= 0
                and cursor.get("bot_id") == self.bot_id
            ):
                if self._offset is None or saved_offset > self._offset:
                    self._offset = saved_offset
        except Exception:
            pass

        log.info(
            "event=tg_connected bot_id=%s bot_username=%s owner_configured=%s groups=%d",
            self.bot_id,
            self.bot_username,
            bool(self.owner_user_id),
            len(self.allowed_groups),
        )
        if self.enable_polling and (self._poll_task is None or self._poll_task.done()):
            self._poll_task = asyncio.create_task(self._poll_loop(), name="tg-poll-loop")
        return "ready"

    async def _bootstrap_loop(self) -> None:
        backoff = self._reconnect_min
        while not self._stopped:
            sleep_for = (
                self._bootstrap_retry_after if self._bootstrap_retry_after is not None else backoff
            )
            self._bootstrap_retry_after = None
            await asyncio.sleep(sleep_for)
            if self._stopped:
                return
            if not self.client.connected:
                continue
            outcome = await self._complete_bootstrap()
            if outcome in {"ready", "auth_failed"}:
                return
            backoff = min(backoff * 2.0, self._reconnect_max)

    async def _on_connect(self, welcome: dict[str, Any]) -> None:
        self._module_enabled = bool(welcome.get("enabled", True))
        if self._bootstrap_task is not None and not self._bootstrap_task.done():
            self._bootstrap_task.cancel()
            await asyncio.gather(self._bootstrap_task, return_exceptions=True)
        self._bootstrap_retry_after = None
        outcome = await self._complete_bootstrap()
        if outcome == "transient":
            self._bootstrap_task = asyncio.create_task(
                self._bootstrap_loop(), name="tg-bootstrap-loop"
            )

    async def _sensor_summary(self, _params: dict[str, Any] | None = None) -> str:
        state = "在线" if (self.bot_id and not self._last_error) else "异常"
        handle = f"(@{self.bot_username})" if self.bot_username else ""
        return (
            f"Telegram:{state}{handle} 授权群:{len(self.allowed_groups)} "
            f"收信:{self._rx_count} 发信:{self._tx_count}"
        )

    def _normalize_command_and_mention(
        self,
        raw_text: str,
        entities: list[dict[str, Any]],
        *,
        kind: Literal["private", "group"],
        reply_to_bot: bool,
    ) -> tuple[str, str | None, bool, str]:
        return normalize_command_and_mention(
            raw_text,
            entities,
            bot_id=self.bot_id,
            bot_username=self.bot_username,
            kind=kind,
            reply_to_bot=reply_to_bot,
        )

    def _extract_media_from_message(
        self,
        msg: dict[str, Any],
        *,
        sender_id: str,
        sender_nickname: str,
        is_learn_song: bool,
        is_reply: bool,
        images: list[dict[str, Any]],
        files: list[dict[str, Any]],
        audios: list[dict[str, Any]],
    ) -> list[str]:
        return extract_media_from_message(
            msg,
            sender_id=sender_id,
            sender_nickname=sender_nickname,
            is_learn_song=is_learn_song,
            is_reply=is_reply,
            images=images,
            files=files,
            audios=audios,
            remember_media=self._remember_media,
        )

    def parse_update(self, update: dict[str, Any]) -> dict[str, Any] | None:
        """Convert one Telegram Update dict into ``chat.inbound`` kwargs, or None if dropped."""
        return parse_telegram_update(
            update,
            bot_id=self.bot_id,
            bot_username=self.bot_username,
            private_allowed=self._private_allowed,
            group_allowed=self._group_allowed,
            remember_media=self._remember_media,
            clock=self.clock,
        )

    def _can_poll(self) -> bool:
        # A long poll can outlive its WS. Wait for this session's switch and
        # verified getMe identity before filtering or confirming a returned batch.
        return (
            self.client.connected
            and self._module_enabled
            and getattr(self.client, "module_enabled", True)
            and self._poll_welcome is getattr(self.client, "welcome_payload", None)
        )

    async def _emit_parsed_update(self, parsed: dict[str, Any]) -> bool:
        if not self._can_poll():
            return False
        if parsed.get("images") or parsed.get("files") or parsed.get("audios"):
            if self._media_grants is None or parsed["bot_id"] != self.bot_id:
                return False
            # A job may be claimed as soon as chat.inbound reaches the host.
            # Make its media recoverable first, then recheck any concurrent reset.
            await self._media_grants.remember(parsed)
            if (
                not self._can_poll()
                or parsed["bot_id"] != self.bot_id
                or (parsed["kind"] == "private" and not self._private_allowed(parsed["user_id"]))
                or (
                    parsed["kind"] == "group" and not self._group_allowed(parsed["conversation_id"])
                )
            ):
                return False
        status = await self.client.emit_chat_inbound(**parsed, wait_for_ack=True)
        # Policy decisions are final for this update. Only confirm known terminal
        # outcomes so that backpressure or a missing acknowledgement cannot lose it.
        if status not in {"accepted", "duplicate", "ignored", "limited", "resting"}:
            log.warning(
                "event=tg_inbound_retry reason=%s", "full" if status == "full" else "unknown_ack"
            )
            return False
        self._rx_count += 1
        return True

    async def process_update(self, update: dict[str, Any]) -> bool:
        """Parse one Telegram update and forward it over the plugin bus if admitted."""
        parsed = self.parse_update(update)
        if parsed is None:
            return False
        return await self._emit_parsed_update(parsed)

    async def _process_poll_batch(self, updates: list[dict[str, Any]]) -> tuple[int | None, bool]:
        max_offset: int | None = None
        batch_failed = False
        custom_process = (
            "process_update" in self.__dict__
            or type(self).process_update is not TelegramPlugin.process_update
        )
        for upd in updates:
            if not self._can_poll():
                return max_offset, True
            try:
                # A resumed poll must filter against any config already queued
                # behind getMe, including its reset marker. Never lock across ACKs.
                async with self._identity_publish_lock:
                    if not self._can_poll():
                        return max_offset, True
                    parsed = self.parse_update(upd)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("event=tg_update_parse_failed err=%s", type(exc).__name__)
                parsed = None
            if parsed is not None:
                try:
                    emitted = (
                        await self.process_update(upd)
                        if custom_process
                        else await self._emit_parsed_update(parsed)
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    log.warning("event=tg_update_process_failed err=%s", type(exc).__name__)
                    return max_offset, True
                if not emitted:
                    return max_offset, True
            uid = upd.get("update_id")
            if isinstance(uid, int) and not isinstance(uid, bool):
                next_off = uid + 1
                if max_offset is None or next_off > max_offset:
                    max_offset = next_off
        return max_offset, batch_failed

    async def _poll_loop(self) -> None:
        backoff = self._reconnect_min
        while not self._stopped:
            if not self._can_poll() or not self.bot_id:
                await asyncio.sleep(min(1.0, self._reconnect_min))
                continue
            try:
                updates = await self.api.get_updates(
                    offset=self._offset,
                    timeout=self.poll_timeout,
                )
                if self._can_poll() and (self._last_error or not self._tg_connected):
                    self._last_error = ""
                    self._tg_connected = True
                    with contextlib.suppress(Exception):
                        await self.client.push_status(
                            self._status_snapshot(connected=True),
                            configuration_issue=None,
                        )
            except asyncio.CancelledError:
                raise
            except TelegramApiError as exc:
                self._last_error = exc.code
                sleep_for = exc.retry_after if exc.retry_after is not None else backoff
                log.warning("event=tg_poll_error code=%s sleep=%.1f", exc.code, sleep_for)
                backoff = min(backoff * 2.0, self._reconnect_max)
                await asyncio.sleep(sleep_for)
                continue
            except Exception as exc:
                self._last_error = type(exc).__name__
                log.warning("event=tg_poll_exception err=%s", type(exc).__name__)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2.0, self._reconnect_max)
                continue

            if not updates:
                backoff = self._reconnect_min
                continue

            max_offset, batch_failed = await self._process_poll_batch(updates)
            if max_offset is not None and (self._offset is None or max_offset > self._offset):
                self._offset = max_offset
                if self.client.connected:
                    with contextlib.suppress(Exception):
                        await self.client.state_set(
                            "tg_update_offset", {"bot_id": self.bot_id, "offset": self._offset}
                        )

            if batch_failed:
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2.0, self._reconnect_max)
            else:
                backoff = self._reconnect_min

    async def _handle_chat_delivery(self, params: dict[str, Any]) -> dict[str, Any]:
        return await handle_chat_delivery(self, params)

    async def _handle_voice_delivery(self, params: dict[str, Any]) -> dict[str, Any]:
        return await handle_voice_delivery(self, params)

    async def _handle_media_delivery(self, params: dict[str, Any]) -> dict[str, Any]:
        return await handle_media_delivery(self, params)

    async def _handle_document_delivery(self, params: dict[str, Any]) -> dict[str, Any]:
        return await handle_document_delivery(self, params)

    async def _handle_react_delivery(self, params: dict[str, Any]) -> dict[str, Any]:
        return await handle_react_delivery(self, params)

    async def _handle_typing_delivery(self, params: dict[str, Any]) -> dict[str, Any]:
        return await handle_typing_delivery(self, params)

    async def _handle_media_fetch(self, params: dict[str, Any]) -> BlobResult:
        return await handle_media_fetch(self, params)

    @staticmethod
    def _validate_config_id_list(raw: Any, *, field_name: str) -> set[str]:
        return validate_config_id_list(raw, field_name=field_name)

    async def _handle_config_update(self, params: dict[str, Any]) -> dict[str, Any]:
        async with self._identity_publish_lock:
            return await handle_config_update(self, params)


def build_telegram_plugin_from_env(**overrides: Any) -> TelegramPlugin:
    """Create a TelegramPlugin instance from environment variables."""
    ws_url, token = resolve_plugin_connection_env(
        "HAKIMI_PLUGIN_TELEGRAM_TOKEN", overrides=overrides
    )
    bot_token = (os.getenv("TG_BOT_TOKEN") or "").strip()
    if not bot_token and "bot_token" not in overrides and "api" not in overrides:
        raise RuntimeError("TG_BOT_TOKEN is required")

    allowed_groups = _parse_id_set(os.getenv("TG_ALLOWED_GROUPS"))
    raw_proactive = os.getenv("TG_PROACTIVE_GROUPS")
    proactive_groups = (
        _parse_id_set(raw_proactive)
        if raw_proactive is not None and raw_proactive.strip()
        else None
    )
    raw_mode = (os.getenv("TG_PRIVATE_MODE") or "owner_only").strip().lower()
    private_mode: Literal["owner_only", "owner_and_allowlist"] = (
        "owner_and_allowlist" if raw_mode == "owner_and_allowlist" else "owner_only"
    )
    poll_timeout_raw = (os.getenv("TG_POLL_TIMEOUT") or "25").strip()
    try:
        poll_timeout = int(poll_timeout_raw)
    except ValueError:
        poll_timeout = 25

    kwargs: dict[str, Any] = {
        "ws_url": ws_url,
        "token": token,
        "bot_token": bot_token,
        "owner_user_id": (os.getenv("TG_OWNER_USER_ID") or "").strip(),
        "allowed_users": _parse_id_set(os.getenv("TG_ALLOWED_USERS")),
        "allowed_groups": allowed_groups,
        "proactive_groups": proactive_groups,
        "private_mode": private_mode,
        "poll_timeout": poll_timeout,
        "api_base": (os.getenv("TG_API_BASE") or DEFAULT_TG_API_BASE).strip(),
    }
    kwargs.update(overrides)
    return TelegramPlugin(**kwargs)


async def main() -> None:
    """Async CLI entrypoint for the Telegram remote plugin container."""
    # Never let httpx/httpcore log Telegram Bot API request URLs (which embed TG_BOT_TOKEN).
    await run_plugin_main(
        build_telegram_plugin_from_env,
        quiet_loggers=("httpx", "httpcore"),
    )


__all__ = [
    "_ALLOWED_AUDIO_EXTENSIONS",
    "_AUDIO_CMD_PREFIXES",
    "_B23_PATH_RE",
    "_MAX_CONFIG_IDS",
    "_MAX_FETCH_BYTES",
    "_MAX_INBOUND_AUDIOS",
    "_MAX_INBOUND_FILES",
    "_MAX_INBOUND_IMAGES",
    "_MAX_OUTBOUND_MEDIA_B64_CHARS",
    "_MAX_OUTBOUND_MEDIA_BYTES",
    "_MAX_PHOTO_FILE_BYTES",
    "_MAX_QUOTED_TEXT_CHARS",
    "_MAX_SEEN_MEDIA_IDS",
    "_MAX_TEXT_CHARS",
    "_NUMERIC_ID_RE",
    "_TELEGRAM_CAPABILITIES",
    "_TG_EMOJI_ID_FALLBACK",
    "_TG_REACTION_EMOJI_MAP",
    "TelegramPlugin",
    "_detect_image_magic",
    "_extract_bili_entity_urls",
    "_format_sender_name",
    "_guess_audio_ext",
    "_is_learn_song_caption",
    "_map_tg_reaction_emoji",
    "_parse_id_set",
    "_parse_reply_id",
    "_sanitize_filename_stem",
    "_sanitize_media_filename",
    "_utf16_slice",
    "build_telegram_plugin_from_env",
    "main",
]


if __name__ == "__main__":
    asyncio.run(main())
