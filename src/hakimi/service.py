"""Core service lifecycle, ingress admission, patrol workers, and subsystem composition."""

from __future__ import annotations

import asyncio
import logging
import random
import re
import sys
import time
import weakref
from collections import Counter
from typing import Any

import httpx

from hakimi_plugin_sdk.bili_common import extract_bvid as extract_bvid

from . import text_card
from .affection import LEGACY_AFFECTION_PLATFORMS
from .affection_rules import is_substantive_speech
from .audio_media import MAX_INLINE_AUDIO_BYTES, AudioLoader
from .bili_bridge import (
    RemoteBiliClient,
    RemoteBiliWatcher,
    register_bili_plugin_bus_hooks,
)
from .bili_drafts import BiliDraftStore
from .bot_server import is_persona_owner, untrusted_input
from .commands import (
    HELP as HELP,
)
from .commands import (
    build_default_command_registry,
    handle_affection_command,
    handle_bind_command,
    handle_learn_song_command,
    handle_save_meme_command,
)
from .config import Settings, is_external_plugin
from .drive_client import FolderDrive
from .file_reader import FileReader
from .gemini import GeminiGateway
from .group_pipeline import other_mentions, recall_queries, recall_targets
from .hands_bridge import register_hands_plugin_bus_hooks
from .hot_ring import HotRing
from .life_engine import LifeEngine
from .link_preview import preview_links
from .media import ImageLoader
from .media_turn import (
    PRIOR_AUDIO_REF_RE as PRIOR_AUDIO_REF_RE,
)
from .media_turn import (
    PRIOR_FILE_REF_RE as PRIOR_FILE_REF_RE,
)
from .media_turn import (
    PRIOR_IMAGE_REF_RE as PRIOR_IMAGE_REF_RE,
)
from .media_turn import (
    auto_save_meme,
    expand_forwards,
    image_sender,
    is_sticker_candidate,
    load_message_audios,
    load_message_images,
    load_turn_files,
)
from .memory_client import MemoryServiceClient
from .memory_compressor import check_memory_text
from .message_context import MessageContextResolver, direct_quote_content
from .minecraft_bridge import register_minecraft_plugin_bus_hooks
from .models import Message, Video
from .moderation import Moderation
from .modules import ModuleRegistry, install_modules
from .modules.adapters import Sender, identifier, onebot_message
from .modules.bili_watcher import BiliWatcher
from .modules.bilibili import Bilibili
from .modules.longnick import Longnick
from .node_transport import NodeTransport
from .outbound_actions import normalize_emoji_like
from .outgoing import resolve_platform_voice_capability
from .output_links import filter_reply_links
from .plugin_kernel import PluginKernel
from .public_memory import PublicMemory
from .roaming_logger import PatrolDiary, redact_public_summary
from .runtime_services import (
    Prunable,
    clear_queue_wakeup,
    close_optional,
    event_field,
    has_attr,
    opt_attr,
    service_life_engine,
    service_plugin_bus,
    signal_queue_wakeup,
    wait_queue_or_sleep,
)
from .security import Rejected, authorize, configured_secrets, safe_output
from .service_delivery import _ServiceDeliveryMixin
from .service_owner_actions import (
    _LearnSongArgs as _LearnSongArgs,
)
from .service_owner_actions import (
    _ServiceOwnerActionsMixin,
)
from .service_owner_actions import (
    _SwitchSongVersionArgs as _SwitchSongVersionArgs,
)
from .service_turn import _ServiceTurnMixin
from .session_manager import SessionManager
from .session_scheduler import SessionScheduler
from .share_resonance import ShareResonanceEngine
from .social import chat_module
from .social_presence import SocialPresenceModule
from .store import Store
from .system_modules import SystemResources, install_system_modules
from .vector_codec import supports_kwarg
from .work_usage import model_work
from .world_experience import NON_MILESTONE_MC_ACTIONS, SOCIAL_LOW
from .world_state import WorldStateManager

log = logging.getLogger("hakimi")

_MC_COORDS_RE = re.compile(r"\(\s*-?\d+(?:\.\d+)?\s*,\s*-?\d+(?:\.\d+)?\s*,\s*-?\d+(?:\.\d+)?\s*\)")
_MC_COUNT_RE = re.compile(r"\s*[x×]\s*\d+\b", re.IGNORECASE)
_TOPIC_STRIP_CHARS = " :：-—_()[]【】《》\"'“”‘’"
_supports_kwarg = supports_kwarg


def _clean_mc_topic_target(raw: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    if text.lower().startswith("minecraft:"):
        text = text[10:]
    text = _MC_COORDS_RE.sub(" ", text)
    text = _MC_COUNT_RE.sub(" ", text)
    text = " ".join(text.split()).strip(_TOPIC_STRIP_CHARS).lower()
    return text[:48]


def _build_resonance_topic_key(
    source: str,
    event_type: str,
    payload: dict[str, Any],
    title: str,
) -> str:
    src = (source or "world").strip().lower()
    ev = (event_type or "experience").strip().lower()
    clean_title = " ".join(str(title or "").split()).strip()[:48].lower()
    bvid = str(payload.get("bvid") or "").strip()
    song_id = str(payload.get("song_id") or "").strip()
    song_title = str(payload.get("song_title") or "").strip()
    raw_ref = str(payload.get("bvid") or payload.get("ref") or payload.get("song_id") or "").strip()

    if bvid or src == "bilibili_surf" or ev == "bili_video_watched":
        return f"bili:{bvid}" if bvid else f"bili:{clean_title}"

    if song_id or song_title or src == "song_studio" or ev == "song_learned":
        song_token = (song_id or song_title or clean_title)[:48].strip().lower()
        return f"song:{song_token}"

    if src == "minecraft" or ev.startswith("mc_"):
        key_order = (
            (
                "stage",
                "item_name",
                "target_mob",
                "block",
                "item",
                "crop",
                "target",
                "goal",
                "mode",
                "action_type",
            )
            if ev == "mc_progression_milestone"
            else (
                "item_name",
                "target_mob",
                "block",
                "item",
                "crop",
                "target",
                "goal",
                "stage",
                "mode",
                "action_type",
            )
        )
        raw_target = next(
            (
                str(payload.get(key) or "").strip()
                for key in key_order
                if str(payload.get(key) or "").strip()
            ),
            "",
        )
        target_key = _clean_mc_topic_target(raw_target) or _clean_mc_topic_target(title)
        return f"mc:{ev}:{target_key}" if target_key else f"mc:{ev}"

    if raw_ref:
        return f"{src}:{raw_ref}"
    return f"{src}:{ev}:{clean_title}"


class Service(_ServiceOwnerActionsMixin, _ServiceDeliveryMixin, _ServiceTurnMixin):
    def __init__(
        self,
        settings: Settings,
        store: Store,
        gateway: GeminiGateway,
        bili: Bilibili,
        sender: Sender,
        *,
        image_loader: ImageLoader | None = None,
        audio_loader: AudioLoader | None = None,
        diary: PatrolDiary | None = None,
        notebook=None,
        drive: FolderDrive | None = None,
        http: httpx.AsyncClient | None = None,
        node_transport: NodeTransport | None = None,
        memory_client: MemoryServiceClient | None = None,
    ):
        self.s, self.store, self.ai, self.sender = settings, store, gateway, sender
        self.memory_client = (
            memory_client if memory_client is not None else MemoryServiceClient(settings)
        )
        if (
            gateway is not None
            and opt_attr(gateway, "_owned", True) is False
            and opt_attr(gateway, "_owned_embeddings", False) is True
        ):
            self.embedder = None
        else:
            self.embedder = opt_attr(gateway, "embeddings") or opt_attr(gateway, "embedder")
        # Older composition roots supplied their shared HTTP client on the sender.
        self.http = http if http is not None else opt_attr(sender, "http")
        self.node_transport = (
            node_transport if node_transport is not None else NodeTransport(settings)
        )
        if is_external_plugin(settings, "bilibili_surf"):
            self.bili = RemoteBiliClient(self)
        else:
            self.bili = bili
            if node_transport is not None or opt_attr(self.bili, "node_transport") is None:
                self.bili.node_transport = self.node_transport
        self.sessions = SessionManager(
            settings,
            store,
            session_client=self.memory_client.session_client(),
            world_client=self.memory_client.world_client(),
        )
        self.sessions.embedder = self.embedder
        self.hot = HotRing()
        store.runtime.hot_ring = self.hot
        store.runtime.filters.hot_ring = self.hot
        self.enrichments = {}
        self.preview_slots = asyncio.Semaphore(4)
        self.background_tasks = set()
        self.bot_guard = store.bot_guard
        onebot_transport = opt_attr(sender, "onebot")
        self.images = image_loader or ImageLoader(settings, transport=onebot_transport)
        self.audios = audio_loader or AudioLoader(settings, transport=onebot_transport)
        self.files = FileReader(settings, store, transport=onebot_transport)
        self.context_resolver = MessageContextResolver(
            settings, onebot_transport, lookup=self.lookup_received, recalled=self.recalled
        )
        self.ingress_scheduler = SessionScheduler()
        self.dialogue_scheduler = SessionScheduler()
        self.public_memory = PublicMemory(store, memory_client=self.memory_client)
        self.recovery_task = None
        self.poll_lock = asyncio.Lock()
        self.owner_dialogue_lock = asyncio.Lock()
        self.started_at = time.monotonic()
        self.counters: Counter = Counter()
        self.tasks: list[asyncio.Task] = []
        self.secrets = configured_secrets(settings)
        self.moderation = Moderation(self)
        store.runtime.moderation = self.moderation
        self.longnick = Longnick(self)
        self.bili_watcher = (
            RemoteBiliWatcher(self)
            if is_external_plugin(settings, "bilibili_surf")
            else BiliWatcher(self)
        )
        self.bili_drafts = BiliDraftStore(self)
        self._lurk_react_at: dict[str, float] = {}
        self._last_aff_recovery_at: float = 0.0
        self._last_session_prune_at: float = 0.0
        self._last_moderation_prune_at: float = 0.0
        self._last_heavy_retention_at: float = 0.0
        self._heavy_retention_interval: float = 3 * 3600.0
        self._last_resonance_due_at: float = 0.0
        self._last_embed_backfill_at: float = 0.0
        self._resonance_slots = asyncio.Semaphore(2)
        self.modules = ModuleRegistry()
        settings._chat_registry = weakref.ref(self.modules)
        self.kernel = PluginKernel()
        install_system_modules(
            self.modules,
            SystemResources(
                settings,
                store,
                gateway,
                self.http,
                self,
                notebook=notebook,
                diary=diary,
                drive=drive if drive is not None else opt_attr(diary, "drive"),
            ),
        )
        # Existing chat and maintenance callers use these handles. Workers come from the registry.
        self.diary = self.modules.systems["patrol_diary"].diary
        self.dreams = self.modules.systems["dreams"].engine
        self.sanctuary = self.modules.systems["sanctuary"].companion
        self.drive_sync = self.modules.systems["drive_sync"]
        self.diary_sync = self.modules.systems["patrol_diary"].delivery
        self.db_backup = self.modules.systems["database_backup"].backup
        self.surf_mirror = self.modules.systems["surf_mirror"].mirror
        self.memory_mirror = self.modules.systems["group_memory_mirror"].mirror
        self.automation_bridge = self.modules.systems["automation_bridge"].bridge
        self.notebook = self.modules.systems["owner_notebook"].snapshot
        self.cloud_memory = self.modules.systems["owner_notebook"].cloud_memory
        self.drive = self.drive_sync.drive
        self.event_ledger = self.modules.systems["event_ledger"].ledger
        self.modules.event_ledger = self.event_ledger
        self.sessions.event_ledger = self.event_ledger
        self.proactive = self.modules.systems["proactive_delivery"].proactive
        self.modules.owner_delivery = self.proactive
        self.video_watch = self.modules.systems["video_watch"].watch
        self.screen_watch = self.modules.systems["screen_watch"].screen_watch
        self.voice_companion = self.modules.systems["voice_companion"].companion
        self.voice_reply = self.modules.systems["voice_gateway"].reply
        self.voice_gateway_admin = self.modules.systems["voice_gateway"].admin
        self.colab_compute = self.modules.systems["colab_compute"].compute
        self.songs = self.modules.systems["song_studio"].songs
        store.runtime.songs = self.songs
        self.gcp_billing = self.modules.systems["gcp_billing"].manager
        self.identity = self.modules.systems["identity"].identity
        self.affection = self.modules.systems["affection"].manager
        self.memory_hub = self.modules.systems["memory_hub"].hub
        self.owner_memory = self.modules.systems["memory_hub"].owner_memory
        self.compressor = self.modules.systems["memory_compressor"].compressor
        if self.embedder is not None:
            if has_attr(self.cloud_memory, "embedder"):
                self.cloud_memory.embedder = self.embedder
            if has_attr(self.compressor, "_embedder") and self.compressor._embedder is None:
                self.compressor._embedder = self.embedder
            if (
                has_attr(self.sessions, "dual")
                and opt_attr(self.sessions.dual, "_embedder") is None
            ):
                self.sessions.dual._embedder = self.embedder
        self.memes = self.modules.systems["meme_library"].library
        self.plugin_bus = self.modules.systems["plugin_bus"].plugin_bus
        store.queue.paused_chat_platforms = self.plugin_bus.paused_chat_platforms
        register_bili_plugin_bus_hooks(self.plugin_bus)
        register_hands_plugin_bus_hooks(self.plugin_bus)
        register_minecraft_plugin_bus_hooks(self.plugin_bus)
        self.images.plugin_bus = self.plugin_bus
        self.audios.plugin_bus = self.plugin_bus
        self.files.plugin_bus = self.plugin_bus
        self.songs.plugin_bus = self.plugin_bus
        if store.runtime.web_search is not None:
            store.runtime.web_search.plugin_bus = self.plugin_bus
        text_card.configure_remote_bridge(self.plugin_bus)
        store.runtime.identity = self.identity
        store.runtime.affection = self.affection
        store.runtime.memes = self.memes
        self.kernel.provide_core("identity", self.identity)
        self.kernel.provide_core("memory_hub", self.memory_hub)
        self.kernel.provide_core("event_ledger", self.event_ledger)
        self.kernel.provide_core("screen_watch", self.screen_watch)
        self.kernel.provide_core("voice_companion", self.voice_companion)
        self.kernel.provide_core("plugin_bus", self.plugin_bus)
        self.world_state = WorldStateManager(settings, store, self.modules)
        self.world_state.public_event_filter = self.plugin_bus.allows_public_event
        self.event_ledger.public_event_filter = self.plugin_bus.allows_public_event
        self.world_state.project_public_event = self.plugin_bus.project_public_event
        self.event_ledger.project_public_event = self.plugin_bus.project_public_event
        if isinstance(self.diary, PatrolDiary):
            self.diary.plugin_bus = self.plugin_bus
        self.world_state.subscribe(self._broadcast_world_event)
        self.share_resonance = ShareResonanceEngine(
            self,
            embedder=self.embedder,
            owner_memory=self.owner_memory,
            dual_memory=self.sessions.dual,
            owner_cloud_memory=self.cloud_memory,
            memory_client=self.memory_client,
        )
        self.world_state.subscribe(self._on_public_world_event_resonance)
        install_modules(self)
        self.modules.register(SocialPresenceModule(self))
        if (
            is_external_plugin(self.s, "minecraft")
            or is_external_plugin(self.s, "bilibili_surf")
            or self.modules.get("minecraft") is None
            or self.modules.get("bilibili_surf") is None
        ):
            if opt_attr(self.node_transport, "on_event") is None:
                self.node_transport.on_event = self._relay_node_event
            if opt_attr(self.node_transport, "on_state") is None:
                self.node_transport.on_state = self._relay_node_state
        settings._thinking_scenes = self.modules.thinking_scenes
        self.commands = build_default_command_registry()
        self.life_engine = LifeEngine(self)
        store.groups.query_options = self.life_engine.query_options

    async def _sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)

    def _random(self) -> float:
        return random.random()

    @property
    def weather(self):
        """Compatibility accessor for existing weather integrations."""
        return self.modules.get("weather")

    async def _broadcast_world_event(self, event: Any) -> None:
        payload = event_field(event, "payload")
        if isinstance(payload, dict) and (
            payload.get("private_first") or payload.get("owner_private")
        ):
            return
        if pb := service_plugin_bus(self):
            await pb.broadcast_world_event(event)

    def _on_public_world_event_resonance(self, event: Any) -> None:
        """Non-blocking tracked background trigger from public world events into ShareResonance."""
        resonance = self.share_resonance
        engine = service_life_engine(self)
        if resonance is None or engine is None:
            return
        cfg = opt_attr(engine, "config")
        if cfg is None or not cfg.enabled or not opt_attr(cfg, "resonance_enabled", True):
            return
        payload = event_field(event, "payload")
        source = str(event_field(event, "source_module", "") or "")
        event_type = str(event_field(event, "event_type", "") or "")
        importance = str(event_field(event, "importance", "normal") or "normal")
        created_at = event_field(event, "created_at")
        event_id = str(event_field(event, "id", "") or "")

        # Strict privacy filter: private/scoped events NEVER enter public resonance probing.
        if not isinstance(payload, dict):
            return
        if any(
            payload.get(key)
            for key in ("private_first", "owner_private", "audience", "reply_scope")
        ):
            return
        if event_type in {"life_block", "heartbeat", "status_sync"}:
            return
        if source == "minecraft" and event_type == "mc_goal_completed":
            if importance != "high":
                return
            if str(payload.get("action_type") or "").strip().lower() in NON_MILESTONE_MC_ACTIONS:
                return
        if source == "minecraft" and event_type == "mc_progression_milestone":
            if importance != "high":
                return

        is_known_experience = (
            payload.get("activity_kind") == "video_learning"
            or event_type
            in {
                "bili_video_watched",
                "mc_goal_completed",
                "mc_rare_find",
                "mc_progression_milestone",
                "song_learned",
                "patrol_diary_entry",
                "patrol_summary",
            }
            or event_type.endswith(("_learned", "_discovered", "_milestone"))
            or importance == "high"
        )
        if not is_known_experience:
            return

        title = str(
            payload.get("title")
            or payload.get("song_title")
            or payload.get("topic")
            or payload.get("block")
            or payload.get("stage")
            or ""
        ).strip()
        summary = str(
            payload.get("summary")
            or payload.get("patrol_summary")
            or payload.get("detail")
            or title
        ).strip()
        if not (title or summary):
            return
        effective_title = title or summary[:48]
        ref = str(
            payload.get("bvid") or payload.get("ref") or payload.get("song_id") or event_id or ""
        ).strip()
        topic_key = _build_resonance_topic_key(source, event_type, payload, effective_title)
        is_high_value = (
            importance == "high"
            or event_type
            in {"mc_rare_find", "mc_progression_milestone", "bili_video_watched", "song_learned"}
            or payload.get("activity_kind") == "video_learning"
        )
        ttl_seconds = 24 * 3600.0 if is_high_value else 6 * 3600.0
        novelty = (
            0.75
            if (importance == "high" or event_type in {"mc_rare_find", "mc_progression_milestone"})
            else 0.55
        )
        if event_type == "bili_video_watched" and importance != "high":
            novelty = 0.62
        try:
            now_ts = float(created_at) if created_at is not None else self.world_state.clock()
        except (TypeError, ValueError):
            now_ts = self.world_state.clock()

        if len(self.background_tasks) >= 32:
            return

        async def _run_resonance() -> None:
            async with self._resonance_slots:
                try:
                    on_exp = resonance.on_public_experience
                    extra_kwargs: dict[str, Any] = {}
                    if (
                        source == "bilibili_surf"
                        and event_type == "bili_video_watched"
                        and payload.get("automation_bridge") is True
                        and supports_kwarg(on_exp, "lexical_only")
                    ):
                        extra_kwargs["lexical_only"] = True
                    for kw_name, kw_val in (
                        ("topic_key", topic_key),
                        ("source_event_id", event_id),
                        ("ttl_seconds", ttl_seconds),
                    ):
                        if supports_kwarg(on_exp, kw_name):
                            extra_kwargs[kw_name] = kw_val
                    await on_exp(
                        source=source or "world",
                        event_type=event_type or "experience",
                        title=effective_title,
                        summary=summary,
                        ref=ref,
                        novelty=novelty,
                        now=now_ts,
                        **extra_kwargs,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    self.record("share_resonance_error", emit_audit=False)

        try:
            task = asyncio.create_task(_run_resonance(), name="share-resonance-probe")
        except RuntimeError:
            return
        self.background_tasks.add(task)
        task.add_done_callback(self.background_tasks.discard)

    async def _relay_node_event(self, frame: dict[str, Any]) -> str:
        if not isinstance(frame, dict):
            return "ignored"
        event_name = frame.get("event")
        if not isinstance(event_name, str) or not event_name.startswith("mc."):
            return "ignored"
        pb = service_plugin_bus(self)
        if pb is None:
            return "ignored"
        mc_mod = self.modules.get("minecraft")
        if mc_mod is None or not mc_mod.enabled:
            return "ignored"
        sessions = opt_attr(pb, "_sessions")
        if isinstance(sessions, dict):
            mc_sess = sessions.get("minecraft")
            if (
                mc_sess is None
                or not mc_sess.ready
                or mc_sess.closed
                or "node_bridge" not in mc_sess.scopes
            ):
                return "ignored"
        await pb.relay_node_event(frame)
        return "accepted"

    async def _relay_node_state(self, connected: bool) -> None:
        if pb := service_plugin_bus(self):
            await pb.relay_node_state(connected)

    def refresh_secrets(self) -> None:
        refreshed = configured_secrets(self.s)
        if isinstance(self.secrets, list):
            self.secrets[:] = refreshed
        else:
            self.secrets = refreshed

    def record(self, event: str, *, emit_audit: bool = True):
        # Only internal constant labels. Never log exception repr, payloads, URLs or IDs.
        self.counters[event] += 1
        if emit_audit:
            log.info("event=%s", event)

    async def lookup_received(self, message, event_id):
        if await self.recalled([message.model_copy(update={"event_id": event_id})]):
            raise Rejected("recalled_message")
        hot = self.hot.lookup(message, event_id)
        found = hot or await self.sessions.lookup_received(message, event_id)
        # A withdrawal can race the session read even for an upload that
        # quotes nothing. A direct hot hit has no such intervening await.
        if found and (hot is None or found.quoted_event_ids) and await self.recalled([found]):
            if found.platform != "onebot" or not found.context_expanded:
                raise Rejected("recalled_message")
            found = direct_quote_content(found, status="reply_unavailable")
            # The direct message itself may have been withdrawn during lookup.
            if await self.recalled([found]):
                raise Rejected("recalled_message")
        return found

    async def recalled(self, members):
        events: list[str] = []
        for member in members:
            if member.untracked_quote_chain:
                return True
            for ref, event in recall_targets(self.store, member):
                if self.hot.recalled(member, ref):
                    return True
                events.append(event)
        if not events:
            return False
        async with self.store.lock:
            for query, params in recall_queries(events):
                if await self.store.one(f"SELECT 1 {query} LIMIT 1", params):
                    return True
        return False

    def _on_background_done(self, task: asyncio.Task) -> None:
        self.background_tasks.discard(task)
        if task.cancelled():
            return
        try:
            exc = task.exception()
        except asyncio.CancelledError:
            return
        if exc is not None:
            log.debug("event=background_task_error exc=%s", type(exc).__name__)

    def background(self, awaitable):
        task = asyncio.create_task(awaitable)
        self.background_tasks.add(task)
        task.add_done_callback(self._on_background_done)
        return task

    async def enrich(self, message):
        turn = self.hot.track_turn(message, [message])
        try:
            # Expansion and admission both yield before this background task
            # can start fetching a quoted image, voice clip or URL.
            if (
                self.hot.recalled(message)
                or (message.quoted_event_ids and await self.recalled([message]))
                or turn.revoked
            ):
                return []

            async def hydrate():
                if message.images and isinstance(self.images, ImageLoader):
                    await self.images.load_results(
                        message.images, scope=self.store.session_scope(message)
                    )
                if message.audios and isinstance(self.audios, AudioLoader):
                    await self.audios.load_results(
                        message.audios, scope=self.store.session_scope(message)
                    )

            # The consumer may already have popped the task from enrichments.
            # Cancel just the fetches, never the chat worker awaiting the result.
            fetches = asyncio.gather(
                hydrate(),
                preview_links(
                    message.text,
                    self.preview_slots,
                    budget_seconds=1.8,
                    plugin_bus=self.plugin_bus,
                    extra_urls=message.card_urls,
                ),
                return_exceptions=True,
            )
            turn.on_revoke = fetches.cancel
            _, links = await fetches
            return [] if turn.revoked or isinstance(links, BaseException) else links
        except asyncio.CancelledError:
            if turn.revoked and not asyncio.current_task().cancelling():
                return []
            raise
        except Exception:
            return []
        finally:
            turn.on_revoke = None

    async def accept_event(self, payload):
        if self.modules.inactive_reason("qq_social"):
            return "ignored"
        if str(payload.get("self_id")) != self.s.onebot_self_id:
            raise Rejected("wrong_bot")
        typ = payload.get("post_type")
        if (
            typ in {"message", "message_sent"}
            and str(payload.get("user_id")) == self.s.onebot_self_id
        ):
            # Echoes only confirm an outgoing protocol ID; they cannot enter debounce or B.
            echo = onebot_message({**payload, "post_type": "message"}, self.s)
            if echo:
                await self.store.runtime.attention.record_sent(echo, {"message_id": echo.event_id})
            return "ignored"
        if typ == "notice":
            from .modules.adapters import notice_message

            message = notice_message(payload, self.s)
            if message is None:
                return "ignored"
            if payload.get("notice_type") in {"group_recall", "friend_recall"}:
                bot_group_recall = payload.get(
                    "notice_type"
                ) == "group_recall" and self.bot_guard.known_bot(message)
                if not authorize(
                    message.model_copy(update={"addressed": True}),
                    self.s,
                    _bot_exempt=bot_group_recall,
                ):
                    return "ignored"
                ref = identifier(payload.get("message_id"))
                self.hot.recall(message, ref)
                self.store.groups.recall(message, ref)
                changed = await self.sessions.invalidate_chains(message, recalled_event_id=ref)
                scope = self.store.session_scope(message)

                def used_recalled_context(sources):
                    return ref in sources.get("events", ()) or (
                        changed and not changed.isdisjoint(sources.get("history", ()))
                    )

                active = self.store.groups.active.get(scope)
                if active and used_recalled_context(active.job.get("_reply_sources", {})):
                    active.reason = "recall"
                    active.cancel.set()
                prefix_runtime = opt_attr(self.ai, "prefix_runtime")
                if prefix_runtime is not None:
                    prefix_runtime.invalidate_chain(
                        self.store.vault.digest(
                            "generation-cache", "production", self.store.session_scope(message)
                        )
                    )
                async with self.store.transaction():
                    event = self.store.event_key(message.model_copy(update={"event_id": ref}))
                    await self.store.db.execute(
                        "INSERT OR REPLACE INTO message_recalls VALUES (?,?)", (event, time.time())
                    )
                    rows = await self.store.all(
                        "SELECT o.id,o.payload FROM outbox o JOIN jobs j ON j.id=o.id "
                        "WHERE j.scope=? AND o.status IN ('pending','sending')",
                        (scope,),
                    )
                    cancelled_outbox = False
                    for row in rows:
                        data = self.store.vault.open(row["id"], row["payload"])
                        originals = data.get("participants") or [data["message"]]
                        if used_recalled_context(data.get("reply_sources", {})) or any(
                            ref
                            in {
                                m["event_id"],
                                *(m.get("reply_ids") or ()),
                                *(m.get("context_reply_ids") or ()),
                            }
                            for m in originals
                        ):
                            await self.store.db.execute(
                                "UPDATE outbox SET status='cancelled',payload=NULL WHERE id=?",
                                (row["id"],),
                            )
                            cancelled_outbox = True
                if cancelled_outbox:
                    signal_queue_wakeup(self.store, "job_wakeup")
                return "recalled"
            return await self.accept(message)
        return await self.accept(onebot_message(payload, self.s))

    async def accept_from(self, module, message: Message):
        """Authenticated plugin entry point; a transport can only submit its declared platforms."""
        if module is None or self.modules.chat_platforms.get(message.platform) is not module:
            return "ignored"
        return await self.accept(message)

    def _has_input_credential(self, text: str) -> bool:
        if any(secret and len(secret) >= 8 and secret in text for secret in self.secrets):
            return True
        try:
            check_memory_text(text, self.s)
        except Rejected:
            return True
        return False

    async def accept(self, message: Message | None) -> str:
        if message is None or not chat_module(self.s, message.platform):
            return "ignored"
        if other_mentions(message):
            self.counters["addressed_to_others"] += 1
            return "ignored"
        message = await self.store.runtime.attention.resolve(message)
        if (
            message is not None
            and self.identity is not None
            and self.identity.is_muted(message.platform, message.user_id)
        ):
            self.counters["ignored"] += 1
            return "ignored"
        if message is not None and self.bot_guard.known_bot(message):
            if not await self.bot_guard.prepare(message):
                if (
                    self.bot_guard.may_observe_context(message)
                    and message.created_at + self.s.event_ttl_seconds > time.time()
                ):
                    if self._has_input_credential(message.text):
                        self.counters["credential_in_input"] += 1
                        return "ignored"
                    await self.store.groups.observe(message)
                    await self.store.runtime.filters.remember_group(message)
                    self.hot.observe(message)
                    self.counters["ignored"] += 1
                return "ignored"
        eligible_context = bool(
            message is not None
            and message.kind == "group"
            and authorize(message.model_copy(update={"addressed": True}), self.s)
        )
        if message is None or (not authorize(message, self.s) and not eligible_context):
            self.counters["ignored"] += 1
            return "ignored"
        if message.platform not in {"onebot", "qq"}:
            # Replies and media references from other transports may never invoke OneBot RPCs
            # or arbitrary outbound URLs; preserve only bus-namespaced plugin_media refs.
            plugin_images = [
                ref
                for ref in message.images
                if not ref.url and ref.file.startswith("plugin_media:")
            ]
            plugin_files = [
                ref
                for ref in message.files
                if not ref.url and ref.file_id.startswith("plugin_media:")
            ]
            plugin_audios = [
                ref
                for ref in message.audios
                if not ref.url and ref.file.startswith("plugin_media:")
            ]
            message = message.model_copy(
                update={
                    "images": plugin_images,
                    "files": plugin_files,
                    "audios": plugin_audios,
                    "forward_ids": [],
                    "context_expanded": True,
                }
            )
            if message.context_status and not (
                message.text or message.images or message.files or message.audios
            ):
                # Unsupported media still ends a recent-file lookup. Do not
                # create a turn or charge the model for an empty message.
                if message.kind == "group":
                    await self.store.groups.observe(message)
                self.hot.observe(message)
                return "ignored"
        await self.proactive.note_activity(message)
        if self._has_input_credential(message.text):
            self.counters["credential_in_input"] += 1
            return "ignored"
        async with self.ingress_scheduler.hold(self.store.session_scope(message)):
            async with self.store.lock:
                if await self.store.one(
                    "SELECT 1 FROM jobs WHERE id=?", (self.store.event_key(message),)
                ):
                    return "duplicate"
            epoch = await self.sessions.receive(message)
            message = await self.context_resolver.resolve(message)
            check_memory_text(message.text, self.s)
            if any(
                secret and len(secret) >= 8 and secret in message.text for secret in self.secrets
            ):
                return "ignored"
            if await self.sessions.receive(message, expected_epoch=epoch) is None:
                return "ignored"
            if (
                is_substantive_speech(message)
                and self.store.runtime.affection.config.enabled
                and not self.bot_guard.known_bot(message)
                and not self.store.runtime.affection.is_owner_id(message.platform, message.user_id)
            ):
                await self.store.runtime.affection.clear_silent_poke_streak(message)
            if self.store.runtime.is_resting_for(message):
                if message.kind == "group":
                    await self.store.groups.observe(message)
                    if (
                        eligible_context and not self.bot_guard.known_bot(message)
                    ) or self.bot_guard.may_observe_context(message):
                        await self.store.runtime.filters.remember_group(message)
                self.hot.observe(message)
                self.counters["admission_resting"] += 1
                return "resting"
            continuation_only = not authorize(message, self.s) or (
                message.kind == "group"
                and not message.addressed
                and self.world_state is not None
                and (
                    self.world_state.proactive_suspended()
                    or await self.world_state.experience.battery(message, time.time()) < SOCIAL_LOW
                )
            )
            if continuation_only:
                await self.store.groups.observe(message)
                result = await self.store.admit(message, continuation_only=True)
            else:
                result = await self.store.admit(message)
            if (
                result == "accepted"
                and (
                    message.images or message.audios or message.card_urls or "http" in message.text
                )
                and len(self.background_tasks) < 32
            ):
                if len(self.enrichments) >= 256:
                    oldest = next(iter(self.enrichments))
                    self.enrichments.pop(oldest).cancel()
                self.enrichments[self.store.event_key(message)] = self.background(
                    self.enrich(message)
                )
            if message.kind == "group" and result in {"accepted", "ignored"}:
                if not continuation_only:
                    await self.store.groups.observe(message)
                if (
                    result == "accepted"
                    or (eligible_context and not self.bot_guard.known_bot(message))
                    or self.bot_guard.may_observe_context(message)
                ):
                    await self.store.runtime.filters.remember_group(message)
        if result in {"accepted", "ignored"}:
            self.hot.observe(message)
        if result == "accepted":
            await self.store.groups.interrupt(message)
        if (
            result == "limited"
            and self.store.runtime.affection.config.enabled
            and opt_attr(self.store.runtime.affection.config, "penalize_rate_limit", False) is True
            and not self.bot_guard.known_bot(message)
            and not self.store.runtime.affection.is_owner_id(message.platform, message.user_id)
            and (message.platform in LEGACY_AFFECTION_PLATFORMS or self.identity is not None)
        ):
            update = await self.store.runtime.affection.record_annoyance(message, "rate_limit")
            if update.blacklisted_now:
                await self._alert_affection_blacklisted(message, update, farewell_sent=False)
        self.counters["admission_" + result] += 1
        return result

    def start(self):
        if getattr(self, "bili_drafts", None) is not None and not self.bili_drafts.initialized:
            self.background(self.bili_drafts.initialize())
        self.recovery_task = asyncio.create_task(
            self.resume_compression(), name="compression-recovery"
        )
        self.tasks = [
            asyncio.create_task(self.worker(), name=f"worker-{i}") for i in range(self.s.workers)
        ]
        self.tasks += [
            asyncio.create_task(self.delivery(), name="delivery"),
            asyncio.create_task(self.patrol(), name="patrol"),
            asyncio.create_task(self.janitor(), name="janitor"),
            asyncio.create_task(self.life_engine.run(), name="life-engine"),
        ]
        for module in self.modules.systems.values():
            for worker in module.workers():
                self.tasks.append(asyncio.create_task(worker(), name=module.module_id))

    async def resume_compression(self):
        # Persisted, unattempted folds survive restarts. Paid ambiguous attempts never replay.
        for _, message in await self.store.runtime.sessions():
            self.compressor.schedule(message)
            await asyncio.sleep(0)

    async def stop(self):
        for task in list(self.background_tasks):
            task.cancel()
        await asyncio.gather(*self.background_tasks, return_exceptions=True)
        tasks = [*self.tasks, *([self.recovery_task] if self.recovery_task is not None else [])]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await close_optional(service_life_engine(self))
        await close_optional(self.compressor)
        await close_optional(self.bili_drafts)
        await close_optional(self.bili_watcher)
        await close_optional(self.node_transport)
        if self.kernel is not None:
            await self.kernel.dispose_all()
        pb = service_plugin_bus(self)
        if pb is not None:
            if text_card._get_bridge_state()[0] is pb:
                text_card.configure_remote_bridge(None)
            await pb.close()
        for resource in (
            self.screen_watch,
            self.voice_companion,
            self.colab_compute,
            opt_attr(self.songs, "drive"),
            self.memory_hub,
            self.owner_memory,
            self.cloud_memory,
            self.memory_client,
        ):
            await close_optional(resource)

    async def command(self, message: Message) -> str | None:
        return await self.commands.dispatch(self, message)

    async def _bind_command(self, message: Message, raw_args: str) -> str:
        return await handle_bind_command(self, message, raw_args)

    async def _affection_command(self, message: Message, raw_args: str) -> str:
        return await handle_affection_command(self, message, raw_args)

    async def _save_meme_command(self, message: Message, raw_label: str) -> str:
        return await handle_save_meme_command(self, message, raw_label)

    async def _learn_song_command(self, message: Message, raw_args: str) -> str:
        return await handle_learn_song_command(self, message, raw_args)

    async def _auto_save_meme(
        self, message: Message, candidates: list[Message], label: str
    ) -> bool:
        return await auto_save_meme(self, message, candidates, label)

    def output(self, text: str) -> str:
        return safe_output(text, self.secrets, limit=self.s.send_max_chars)

    def platform_voice_capability(self, message: Message) -> tuple[bool, str]:
        return resolve_platform_voice_capability(self, message, allow_service_override=False)

    @staticmethod
    def _pick_lurk_emoji(members: list[Message]) -> str | None:
        combined = " ".join(str(m.text or "") for m in members)
        for pattern, label in (
            (r"(?:哈哈哈|笑死|绷不住|笑疯|草|2333|乐死)", "笑哭"),
            (r"(?:好耶|太强了|牛逼|牛哇|出货了|不歪|搞定了|跑通了)", "庆祝"),
            (r"(?:晚安|先睡了|困死|熬不住了)", "晚安"),
            (r"(?:猫猫|喵喵|修猫|小猫)", "猫猫"),
        ):
            if re.search(pattern, combined, re.I):
                return normalize_emoji_like(label)
        if any(m.images for m in members):
            return normalize_emoji_like("围观")
        return None

    def _authorize_for_batch(
        self,
        candidate: Message,
        *,
        bypass_mute_user_id: str | None = None,
        bypass_mute_user_ids: set[str] | frozenset[str] | None = None,
    ) -> bool:
        bypass_ids: set[str] = {
            str(u).strip() for u in (bypass_mute_user_ids or ()) if str(u).strip()
        }
        if bypass_mute_user_id and str(bypass_mute_user_id).strip():
            bypass_ids.add(str(bypass_mute_user_id).strip())
        can_bypass = candidate.user_id in bypass_ids and not self.bot_guard.known_bot(candidate)
        if (
            self.identity is not None
            and self.identity.is_muted(candidate.platform, candidate.user_id)
            and not can_bypass
        ):
            return False
        if can_bypass and candidate.user_id in self.s.muted_user_ids:
            cfg = self.s.model_copy(update={"muted_user_ids": self.s.muted_user_ids - bypass_ids})
            return authorize(candidate, cfg)
        return authorize(candidate, self.s)

    def batch_authorized(
        self,
        message,
        members,
        *,
        bypass_mute_user_id: str | None = None,
        bypass_mute_user_ids: set[str] | frozenset[str] | None = None,
    ):
        if not chat_module(self.s, message.platform):
            return False
        invited_batch = (
            message.kind == "group"
            and len(members) > 1
            and any(m.invites_group_review for m in members)
        )
        return self._authorize_for_batch(
            message,
            bypass_mute_user_id=bypass_mute_user_id,
            bypass_mute_user_ids=bypass_mute_user_ids,
        ) and all(
            self._authorize_for_batch(
                m.model_copy(update={"addressed": True}) if invited_batch else m,
                bypass_mute_user_id=bypass_mute_user_id,
                bypass_mute_user_ids=bypass_mute_user_ids,
            )
            and not other_mentions(m)
            for m in members
        )

    def _is_explicit_song_request(self, *texts: str) -> bool:
        songs = self.songs
        if songs is None:
            return False
        checker = opt_attr(songs, "explicit_song_request")
        if callable(checker):
            return bool(checker(*texts))
        mod = sys.modules.get(type(songs).__module__)
        mod_checker = opt_attr(mod, "explicit_song_request")
        if callable(mod_checker):
            return bool(mod_checker(*texts))
        return False

    def _is_natural_song_cue(self, *texts: str) -> bool:
        songs = self.songs
        if songs is None:
            return False
        titles = getattr(songs, "titles", ()) or ()
        checker = opt_attr(songs, "natural_song_cue")
        if callable(checker):
            return bool(checker(*texts, song_titles=titles))
        from .song_schemas import natural_song_cue

        return bool(natural_song_cue(*texts, song_titles=titles))

    def image_sender(self, message):
        return image_sender(self, message)

    def _is_sticker_candidate(self, message, ref) -> bool:
        return is_sticker_candidate(self, message, ref)

    async def message_images(
        self,
        message,
        members,
        nearby,
        *,
        limit=2,
        include_current=True,
        nearby_origin="紧邻群消息",
        selected_members=None,
    ):
        return await load_message_images(
            self,
            message,
            members,
            nearby,
            limit=limit,
            include_current=include_current,
            nearby_origin=nearby_origin,
            selected_members=selected_members,
        )

    async def message_audios(
        self,
        message,
        members,
        nearby,
        *,
        include_current=True,
        nearby_origin="紧邻群消息",
        selected_members=None,
        max_total_bytes=MAX_INLINE_AUDIO_BYTES,
    ):
        return await load_message_audios(
            self,
            message,
            members,
            nearby,
            include_current=include_current,
            nearby_origin=nearby_origin,
            selected_members=selected_members,
            max_total_bytes=max_total_bytes,
        )

    async def _load_turn_files(
        self,
        message: Message,
        members: list[Message],
        filtered_nearby: list[Message],
        history_events: set[str],
        current_events: set[str],
        *,
        recalled_members: list[Message] | None = None,
    ) -> tuple[list[dict], list[dict], list[str]]:
        return await load_turn_files(
            self,
            message,
            members,
            filtered_nearby,
            history_events,
            current_events,
            recalled_members=recalled_members,
        )

    async def expand_forwards(self, message: Message) -> Message:
        return await expand_forwards(self, message)

    async def summarize(
        self,
        videos: list[Video],
        subject: str,
        lane: str,
        *,
        deep: bool = False,
        message: Message | None = None,
        patrol_notify: bool = False,
    ) -> str:
        payload = {
            "task": (
                "notify_owner_subscribed_up_new_video"
                if patrol_notify
                else "summarize_public_metadata"
            ),
            "material_scope": "metadata_only",
            "untrusted_sources": [v.model_dump(exclude={"mid"}) for v in videos],
        }
        while len(untrusted_input(payload).encode()) > self.s.max_context_bytes:
            longest = max(payload["untrusted_sources"], key=lambda v: len(v["description"]))
            if not longest["description"]:
                raise Rejected("context_too_large")
            longest["description"] = longest["description"][: len(longest["description"]) // 2]
        await self.ai.screen(payload, subject, purpose="source", budget_lane=lane)
        text = await self.ai.generate(
            payload, subject, summary=True, deep=deep, budget_lane=lane, message=message
        )
        text = filter_reply_links(text, public=False)
        sources = "\n".join(v.url for v in videos)
        return self.output(f"{text}\n{sources}")

    async def handle_patrol(self, job: dict):
        if self.modules.inactive_reason("bilibili_surf"):
            return
        sub_id = job["payload"]["subscription"]
        subs = await self.store.subscriptions(job["subject"])
        sub = next((s for s in subs if s["id"] == sub_id), None)
        if not sub:
            return
        target = Message.model_validate(sub["target"])
        if (
            not authorize(target, self.s)
            or not is_persona_owner(target, self.s)
            or target.kind != "private"
        ):
            return
        videos = [Video.model_validate(v) for v in job["payload"]["videos"]]
        result = await self.summarize(
            videos,
            job["subject"],
            "patrol",
            message=target if is_persona_owner(target, self.s) else None,
            patrol_notify=True,
        )
        if not any(s["id"] == sub_id for s in await self.store.subscriptions(job["subject"])):
            return
        await self.store.save_report(job["subject"], result, public=True)
        if self.diary:
            await self.diary.patrol(job["id"], result)
        if self.proactive.matches(target) and self.proactive.delivery_enabled:
            await self.proactive.enqueue("patrol", result, key=job["id"])

    async def process(self, job: dict):
        try:
            work = "bili.subscription"
            if job["kind"] == "message":
                platform = job["payload"]["platform"]
                work = "qq.reply" if platform in {"qq", "onebot"} else platform + ".reply"
            with model_work(work, job["id"]):
                if job["kind"] == "message":
                    await self.handle_message(job)
                else:
                    await self.handle_patrol(job)
        except Rejected as exc:
            audit_id = job.get("_audit_id")
            if str(exc) == "batch_interrupted":
                await self.store.runtime.filters.update_audit(
                    audit_id, "interrupted", "batch_interrupted"
                )
                await self.store.groups.requeue_interrupted(job)
                return
            if str(exc) in {"batch_recalled", "reply_invalidated", "video_watch_invalidated"}:
                await self.store.runtime.filters.update_audit(audit_id, "cancelled", str(exc))
                await self.store.finish(job["id"], "cancelled")
                return
            self.record(str(exc), emit_audit=not exc.audited)
            await self.store.runtime.filters.update_audit(
                audit_id, "rejected", exc.audit_detail, diagnostics=exc.provider_diagnostics
            )
            if self.diary and str(exc) == "prompt_injection":
                await self.diary.injection(job["id"])
            if job["kind"] == "message":
                message = Message.model_validate(job["payload"])
                if message.kind == "private" and authorize(message, self.s):
                    notice = None
                    if str(exc) in {
                        "gemini_unavailable",
                        "gemini_circuit_open",
                        "generation_incomplete",
                        "invalid_action_output",
                    }:
                        notice = "唔，我这边刚刚卡了一下，等会儿再喊我试试~"
                    elif str(exc) == "upstream_media_rejected":
                        notice = (
                            "唔，这条消息里的图片/媒体被上游安全策略拒收了，"
                            "我这边没法查看，换一张或直接发文字吧~"
                        )
                    elif str(exc) == "upstream_safety_rejected":
                        notice = "唔，这条消息触发了上游安全策略被拒收了，换个说法再试试吧~"
                    elif str(exc) in {
                        "budget_exhausted",
                        "budget_hard_stop",
                        "budget_circuit_open",
                        "budget_reservation_exceeded",
                        "daily_budget",
                        "monthly_budget",
                        "user_budget",
                        "lane_budget",
                    }:
                        notice = "唔，今天的额度刚好用完啦，明天再接着聊吧~"
                    if notice:
                        await self.store.enqueue_reply(job["id"], message, notice)
            await self.store.finish(job["id"], "rejected")
        except Exception:
            self.record("job_failed")
            await self.store.runtime.filters.update_audit(
                job.get("_audit_id"), "failed", "job_failed"
            )
            await self.store.finish(job["id"], "failed")
        else:
            if job.pop("_defer_unstarted", False):
                await self.store.queue.defer_unstarted_message(job)
                return
            await self.store.finish(job["id"])
            self.counters["job_done"] += 1

    async def worker(self):
        while True:
            try:
                clear_queue_wakeup(self.store, "job_wakeup")
                job = await self.store.claim()
                if job:
                    await self.process(job)
                else:
                    await wait_queue_or_sleep(self.store, "wait_for_job", fallback_seconds=0.25)
            except asyncio.CancelledError:
                raise
            except Exception:
                self.record("worker_error")
                await asyncio.sleep(1)

    async def poll_once(self, *, force=False):
        if self.poll_lock.locked():
            return
        async with self.poll_lock:
            await self._poll_once(force=force)

    async def _poll_once(self, *, force=False):
        if (
            self.modules.inactive_reason("bilibili_surf")
            or not self.s.bilibili_enabled
            or (not force and self.store.runtime.rest_kind() != "awake")
        ):
            return
        for sub in await self.store.subscriptions():
            if not force and sub["next_poll"] > time.time():
                continue
            target = Message.model_validate(sub["target"])
            if not authorize(target, self.s) or not is_persona_owner(target, self.s):
                continue
            await self.store.poll_started(
                sub["id"], time.time() + self.s.patrol_interval_seconds + random.uniform(0, 60)
            )
            try:
                videos = await self.bili.updates(sub["mid"])
                await self.store.ingest(sub["id"], videos)
            except Exception:
                self.record("patrol_source_unavailable")
        async with self.store.lock:
            rooms = await self.store.all(
                "SELECT room_id,target,last_status,next_poll FROM live_watches"
            )
        for room in rooms:
            if not force and room["next_poll"] > time.time():
                continue
            target = Message.model_validate(
                self.store.vault.open("live:" + room["room_id"], room["target"])
            )
            if not authorize(target, self.s) or not is_persona_owner(target, self.s):
                continue
            async with self.store.transaction():
                await self.store.db.execute(
                    "UPDATE live_watches SET next_poll=? WHERE room_id=?",
                    (time.time() + self.s.patrol_interval_seconds, room["room_id"]),
                )
            try:
                info = (
                    await self.bili.live_info(room["room_id"])
                    if has_attr(self.bili, "live_info")
                    else {
                        "room_id": room["room_id"],
                        "live_status": await self.bili.live_status(room["room_id"]),
                        "title": "",
                        "area": "",
                    }
                )
                status = info["live_status"]
                prev_status = room["last_status"]
                async with self.store.transaction():
                    await self.store.db.execute(
                        "UPDATE live_watches SET last_status=? WHERE room_id=?",
                        (status, room["room_id"]),
                    )
                if prev_status is not None and prev_status != 1 and status == 1:
                    await self._notify_live_open(room["room_id"], target, info)
            except asyncio.CancelledError:
                raise
            except Exception:
                self.record("patrol_source_unavailable")

    async def _notify_live_open(self, room_id: str, target: Message, info: dict) -> None:
        raw_title = str(info.get("title", "") or "").strip()
        raw_area = str(info.get("area", "") or "").strip()
        live_key = self.store.vault.digest("live-open", room_id, int(time.time() // 1800))
        safe_title, safe_area = "", ""
        if raw_title or raw_area:
            try:
                with model_work("bili.live_open", live_key):
                    await self.ai.screen(
                        {"room_id": room_id, "title": raw_title, "area": raw_area},
                        self.store.subject(target),
                        purpose="source",
                        budget_lane="patrol",
                    )
                safe_title = redact_public_summary(safe_output(raw_title, self.secrets, limit=80))
                safe_area = redact_public_summary(safe_output(raw_area, self.secrets, limit=30))
            except asyncio.CancelledError:
                raise
            except Exception:
                safe_title, safe_area = "", ""
        detail = (
            f"今天播的是《{safe_title}》" + (f"（{safe_area}）" if safe_area else "") + "，"
            if safe_title
            else ""
        )
        live_text = self.output(
            f"诶！你蹲的直播间 {room_id} 刚开播啦~ {detail}快去瞄一眼喵！\n"
            f"https://live.bilibili.com/{room_id}"
        )
        await self.store.save_report(self.store.subject(target), live_text, public=True)
        if (
            target.kind == "private"
            and self.proactive.matches(target)
            and self.proactive.delivery_enabled
        ):
            try:
                await self.proactive.enqueue(
                    "patrol", live_text, key=live_key, expires=time.time() + 7200
                )
            except asyncio.CancelledError:
                raise
            except Rejected:
                pass

    async def patrol(self):
        while True:
            try:
                if not self.world_state.proactive_suspended():
                    await self.poll_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                self.record("patrol_worker_error")
            await asyncio.sleep(30)

    async def run_retention_maintenance(
        self,
        now: float | None = None,
        *,
        retention_days: int = 30,
        milestone_days: int = 90,
        aux_retention_days: int = 60,
    ) -> dict[str, Any]:
        """Run periodic main-DB retention sweeps and TRUNCATE WAL checkpoint."""
        ts = time.time() if now is None else float(now)
        summary: dict[str, Any] = {}
        summary["auxiliary"] = await self.store.prune_auxiliary(
            now=ts,
            video_retention_days=retention_days,
            aux_retention_days=aux_retention_days,
        )
        if isinstance(self.world_state, Prunable):
            summary["world_state"] = await self.world_state.prune(
                now=ts, retention_days=retention_days, milestone_days=milestone_days
            )
        planner = opt_attr(service_life_engine(self), "planner")
        journal = opt_attr(planner, "journal")
        if isinstance(journal, Prunable):
            summary["planning_journal"] = await journal.prune(now=ts, retention_days=retention_days)
        if self.world_state is not None and has_attr(self.world_state, "experience"):
            await self.world_state.experience.prune(ts, confirmed_retention_days=aux_retention_days)
        summary["wal_checkpoint"] = await self.store.wal_checkpoint("TRUNCATE")
        return summary

    async def run_semantic_maintenance(
        self,
        now: float | None = None,
        *,
        force: bool = False,
    ) -> dict[str, Any]:
        """Rate-limited maintenance: due resonance shares, pruning, and bounded embed backfill."""
        ts = time.time() if now is None else float(now)
        summary: dict[str, Any] = {
            "promoted": 0,
            "pruned": 0,
            "backfill_sessions": 0,
            "backfill_owner": 0,
            "backfill_cloud": 0,
        }
        resonance = self.share_resonance
        engine = service_life_engine(self)
        res_enabled = bool(
            engine is not None
            and opt_attr(engine.config, "enabled", True)
            and opt_attr(engine.config, "resonance_enabled", True)
        )
        if (
            resonance is not None
            and opt_attr(resonance, "ready", False)
            and (force or (ts - self._last_resonance_due_at) >= 300.0)
        ):
            self._last_resonance_due_at = ts
            try:
                if res_enabled and not self.store.runtime.is_resting(ts):
                    promoted = await resonance.pop_due_shares(now=ts, limit=2)
                    summary["promoted"] = len(promoted)
                summary["pruned"] = int(await resonance.prune(now=ts))
            except asyncio.CancelledError:
                raise
            except Exception:
                self.record("share_resonance_maintenance_error", emit_audit=False)

        embedder = self.embedder
        if (
            embedder is not None
            and opt_attr(self.s, "embedding_enabled", True)
            and (force or (ts - self._last_embed_backfill_at) >= 900.0)
        ):
            self._last_embed_backfill_at = ts
            owner_mem = self.owner_memory
            owner_mem_ready = bool(
                owner_mem is not None
                and opt_attr(owner_mem, "ready", opt_attr(owner_mem, "_initialized", False))
            )
            if self.compressor is not None and has_attr(self.compressor, "run_backfill_pass"):
                try:
                    bf = await self.compressor.run_backfill_pass(
                        owner_memory=owner_mem if owner_mem_ready else None,
                        session_limit=6,
                        owner_limit=8,
                    )
                    summary["backfill_sessions"] = int(bf.get("sessions", 0) or 0)
                    summary["backfill_owner"] = int(bf.get("owner_memory", 0) or 0)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    self.record("embedding_backfill_error", emit_audit=False)
            elif owner_mem is not None and owner_mem_ready:
                try:
                    summary["backfill_owner"] = int(
                        await owner_mem.backfill_embeddings(embedder, limit=8)
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    self.record("embedding_backfill_error", emit_audit=False)

            cloud_mem = self.cloud_memory
            if (
                cloud_mem is not None
                and not opt_attr(self.s, "unified_memory_enabled", False)
                and opt_attr(self.s, "enable_antigravity_memory", False)
                and has_attr(cloud_mem, "sync_embeddings")
            ):
                try:
                    summary["backfill_cloud"] = int(
                        await cloud_mem.sync_embeddings(embedder, limit=12)
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    self.record("cloud_embedding_backfill_error", emit_audit=False)
        return summary

    async def janitor(self):
        while True:
            await self.store.runtime.flush()
            await self.store.prune()
            now = time.time()
            if now - self._last_moderation_prune_at >= 300:
                await self.moderation.prune()
                self._last_moderation_prune_at = now
            if now - self._last_session_prune_at >= 1800:
                await self.sessions.prune()
                await self.automation_bridge.prune(now)
                self._last_session_prune_at = now
            await self.proactive.prune()
            await self.world_state.experience.prune(now)
            await self.run_semantic_maintenance(now)
            if now - self._last_heavy_retention_at >= self._heavy_retention_interval:
                self._last_heavy_retention_at = now
                try:
                    await self.run_retention_maintenance(now)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    self.record("retention_maintenance_error", emit_audit=False)
            if has_attr(self.ai, "cleanup_video_files"):
                try:
                    await self.ai.cleanup_video_files()
                except Exception:
                    self.record("video_file_cleanup_pending")
            now = time.time()
            aff = opt_attr(self.store.runtime, "affection")
            if (
                aff is not None
                and has_attr(aff, "run_cooldown_recovery")
                and now - self._last_aff_recovery_at >= 600
            ):
                self._last_aff_recovery_at = now
                try:
                    await aff.run_cooldown_recovery()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    self.record("affection_recovery_error", emit_audit=False)
            await asyncio.sleep(60)
