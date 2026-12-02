"""Standalone hot-plug Minecraft bridge plugin (CN node, HIGH attention)."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import logging
import math
import os
import time
from typing import Any, Literal

import httpx
from pydantic import BaseModel, ValidationError

from hakimi_plugin_sdk import (
    ActionSpec,
    HakimiPluginClient,
    PluginRpcError,
    PluginRuntimeConfig,
    ThinkingSceneSpec,
    parse_bool_env,
    resolve_plugin_connection_env,
    run_plugin_main,
)
from hakimi_plugin_sdk.mc_common import (
    ADMIN_ONLY_VERBS as _ADMIN_ONLY_VERBS,
)
from hakimi_plugin_sdk.mc_common import (
    BRIDGE_FLAG_KEYS as _BRIDGE_FLAG_KEYS,
)
from hakimi_plugin_sdk.mc_common import (
    EFFORTFUL_VERBS as _EFFORTFUL_VERBS,
)
from hakimi_plugin_sdk.mc_common import (
    MACRO_PLANNER_VERBS as _MACRO_PLANNER_VERBS,
)
from hakimi_plugin_sdk.mc_common import (
    MC_ALLOWED_DISPATCH_FIELDS as _MC_ALLOWED_DISPATCH_FIELDS,
)
from hakimi_plugin_sdk.mc_common import (
    MC_THEME_RE as _MC_THEME,
)
from hakimi_plugin_sdk.mc_common import (
    MICRO_GAME_VERBS as _MICRO_GAME_VERBS,
)
from hakimi_plugin_sdk.mc_common import (
    NON_SNAPSHOT_KEYS as _NON_SNAPSHOT_KEYS,
)
from hakimi_plugin_sdk.mc_common import (
    OWNER_CHAT_VERBS as _OWNER_CHAT_VERBS,
)
from hakimi_plugin_sdk.mc_common import (
    SNAPSHOT_FIELD_KEYS as _SNAPSHOT_FIELD_KEYS,
)
from hakimi_plugin_sdk.mc_common import (
    STATUS_SYNC_KEYS as _STATUS_SYNC_KEYS,
)
from hakimi_plugin_sdk.mc_common import (
    UNCERTAIN_REASONS as _UNCERTAIN_REASONS,
)
from hakimi_plugin_sdk.mc_common import (
    AcquireArgs,
    AttackArgs,
    BuildArgs,
    ChatArgs,
    ChestArgs,
    ConnectArgs,
    CraftArgs,
    DisconnectArgs,
    DropJunkArgs,
    FarmArgs,
    FollowArgs,
    GatherArgs,
    GiveArgs,
    GuardArgs,
    HuntArgs,
    InteractArgs,
    MineArgs,
    MinecraftSnapshot,
    PlaceArgs,
    PositionArgs,
    ShelterArgs,
    SmeltArgs,
    build_plan_dedupe_key,
    downgrade_tactical_importance,
    enrich_mc_milestone_payload,
    fmt_num,
    mc_args_json_schema,
    sanitize_goal_artifacts,
    sanitize_snapshot_dict,
    serialize_pos,
)
from hakimi_plugin_sdk.mc_common import (
    McNoArgs as NoArgs,
)

from .play_brain import McBrainConfig, McPlayBrain, _sanitize_text

log = logging.getLogger("hakimi_plugin_minecraft")

_HEALTH_ALERT_COOLDOWN_SECONDS = 60.0
_DISPATCH_GOAL_RPC_TIMEOUT = 46.0

_BRAIN_MILESTONE_EVENTS = frozenset(
    {
        "mc_player_chat",
        "mc_health_alert",
        "mc_death",
        "mc_rare_find",
        "mc_player_spotted",
        "mc_low_food",
        "mc_creeper_alert",
        "mc_combat_retreat",
    }
)
_WAKE_FAILED_IDLE_ACTIVITIES = frozenset({"待机", "已暂停", "连接已断开", "离线"})
_fmt_num = fmt_num

_ACTION_SPECS: dict[str, tuple[str, dict[str, Any], type[BaseModel]]] = {
    verb: (desc, mc_args_json_schema(args_cls), args_cls)
    for verb, (desc, args_cls) in {
        "connect": (
            "登录进入 Minecraft 服务器上线游玩（白天精力充沛、想自己挖矿盖房探索或"
            "陪玩家玩时均可安排；如服务端休眠会自动唤醒）",
            ConnectArgs,
        ),
        "disconnect": (
            "主动退出 Minecraft 服务器下线待机休息（玩够了、精力偏低或准备换其他活动时使用）",
            DisconnectArgs,
        ),
        "build_plan": ("在记事本里记下接下来想在 Minecraft 里搭的建筑点子", BuildArgs),
        "explore": ("在 Minecraft 世界里四处探索地形与新发现", NoArgs),
        "mine": ("在游戏里挖掘指定矿石或方块", MineArgs),
        "gather": ("在游戏里收集指定资源方块", GatherArgs),
        "craft": (
            "在游戏里合成指定工具、武器、护甲或物品（支持2x2和3x3工作台）",
            CraftArgs,
        ),
        "acquire": (
            "0-Token 自动递归筹料、烧炼并合成目标生存装备或道具"
            "（木/石/铁器、熔炉、火把、盾牌、面包、熟肉、床等）",
            AcquireArgs,
        ),
        "smelt": (
            "在游戏里用熔炉烧炼粗矿、生肉或原木等物品（自动寻炉或合成放置熔炉与燃料）",
            SmeltArgs,
        ),
        "hunt": (
            "在游戏里狩猎附近常见食用被动动物获取肉类与羊毛（严禁伤害玩家、村民与宠物）",
            HuntArgs,
        ),
        "attack": (
            "主动击杀指定敌对怪物获取掉落物（如烈焰人、末影人、骷髅；严禁攻击玩家与中立/保护生物）",
            AttackArgs,
        ),
        "farm": (
            "在游戏里收割成熟作物、补种种子或耕地维护农田",
            FarmArgs,
        ),
        "interact": (
            "执行白名单世界交互（装水/放水/收水、点燃或进入传送门、投掷末影之眼、回收床或工作站）",
            InteractArgs,
        ),
        "sleep": ("在游戏里寻找或放置床并入睡跳过黑夜与设置重生点", NoArgs),
        "chest": ("在游戏里操作附近箱子或木桶存入、取出或查看物资", ChestArgs),
        "drop_junk": (
            "安全丢弃背包中多余的泥土、枯叶、腐肉、花岗岩等低价值杂物腾出空格"
            "（严禁丢弃工具、武器、护甲、安全食物与关键物资）",
            DropJunkArgs,
        ),
        "place": (
            "在游戏里安全放置白名单照明、功能或基础方块（火把、工作台、熔炉、箱子、床等）",
            PlaceArgs,
        ),
        "give": ("在游戏里走到指定允许玩家身边并递出指定物品", GiveArgs),
        "shelter": (
            "夜晚无床遇险时就地挖建1x1x2安全掩体并封顶苟到天亮，或白天挖开离开掩体",
            ShelterArgs,
        ),
        "guard": ("在游戏里切换为贴身护卫模式保护玩家并击退敌对怪物", GuardArgs),
        "evade": ("在游戏里切换为安全躲避模式避免交战并优先保命", NoArgs),
        "goto": ("在游戏里前往指定坐标位置", PositionArgs),
        "follow": ("在游戏里跟随指定玩家一起行动", FollowArgs),
        "chat": ("在游戏公屏里发一句短消息和在线玩家搭话（不可发/指令）", ChatArgs),
        "observe": ("在游戏里环顾观察周围环境与生物", NoArgs),
        "look_signs": ("在游戏里查看附近的告示牌文字", NoArgs),
        "stop": ("停下当前正在执行的 Minecraft 动作", NoArgs),
        "idle": ("在已连线的游戏世界里原地待机歇会儿", NoArgs),
        "status": ("读取桥接与游戏实时状态", NoArgs),
        "pause": ("暂停游戏自主动作", NoArgs),
        "resume": ("恢复游戏自主动作", NoArgs),
    }.items()
}
_LONG_ACTION_VERBS = frozenset({"connect", "acquire", "smelt", "craft", "goto", "mine"})
_ACTION_TIMEOUT_LONG_SECONDS = 55.0
_ACTION_TIMEOUT_GOAL_SECONDS = 50.0
_ACTION_TIMEOUT_ADMIN_SECONDS = 20.0
_OWNER_CHAT_ORIGINS = ["planner", "owner_chat", "rule", "timer", "legacy", "admin"]
_MACRO_PLANNER_ORIGINS = ["planner", "rule", "timer", "legacy", "admin"]
_MICRO_GAME_ORIGINS = ["rule", "legacy", "admin"]


class MinecraftPlugin:
    """Out-of-process Minecraft capability plugin wrapping HakimiPluginClient."""

    def __init__(
        self,
        *,
        ws_url: str,
        token: str,
        mc_bridge_url: str = "",
        mc_bridge_token: str = "",
        bridge_transport: Any = None,
        http: httpx.AsyncClient | None = None,
        clock: Any = None,
        connect_factory: Any = None,
        reconnect_min: float = 1.0,
        reconnect_max: float = 30.0,
        enable_brain: bool = False,
        brain_config: McBrainConfig | None = None,
    ) -> None:
        self.mc_bridge_url = mc_bridge_url.strip()
        self._mc_bridge_token = mc_bridge_token.strip()
        self.bridge_transport = bridge_transport
        self._owns_http = http is None
        self.http = http if http is not None else httpx.AsyncClient(follow_redirects=False)
        self.clock = clock if clock is not None else time.time

        self.enabled: bool = True
        self.node_online: bool = bool(self.mc_bridge_url or self.bridge_transport is not None)
        self.snapshot = MinecraftSnapshot()
        self._has_snapshot = False
        self.bridge_ready: bool = False
        self.mc_enabled: bool = False
        self.mc_configured: bool = False
        self._has_bridge_config_flags: bool = False
        self.paused: bool = False
        self.enable_brain: bool = bool(enable_brain)
        self.session_intent: str = ""
        self._sync_lock = asyncio.Lock()
        self._snapshot_seq: int = 0
        self._last_health_alert_at: float = -1e9
        self._node_disconnect_grace_task: asyncio.Task[None] | None = None
        self._in_node_disconnect_grace: bool = False
        self._grace_prev_connected: bool = False
        self._pending_disconnect_drop: bool = False
        self._pending_disconnect_players: tuple[str, ...] = ()
        self._wake_pending: bool = False
        self.brain = McPlayBrain(self, config=brain_config)
        if (
            self.bridge_transport is not None
            and getattr(self.bridge_transport, "on_event", None) is None
            and hasattr(self.bridge_transport, "on_event")
        ):
            self.bridge_transport.on_event = self._on_node_event

        if self.enable_brain:
            scopes: tuple[str, ...] = ("actions", "sensors", "node_bridge", "thinking_scenes")
            thinking_scenes: tuple[ThinkingSceneSpec, ...] = (
                ThinkingSceneSpec(
                    key="mc.play",
                    label="MC 实时游玩",
                    default="low",
                    levels=("low", "medium", "high"),
                    output_tokens=2048,
                ),
            )
        else:
            scopes = ("actions", "sensors", "node_bridge")
            thinking_scenes = ()

        config = PluginRuntimeConfig(
            ws_url=ws_url,
            plugin_id="minecraft",
            token=token,
            display_name="Minecraft",
            description="游戏连接、活动目标与建造计划",
            scopes=scopes,
            capabilities=("context_data",),
            node_region="CN",
            admin_panel="minecraft",
            attention_level="HIGH",
            event_subscriptions=("bili_video_watched", "bili_mc_inspiration"),
            session_exit_action="mc.disconnect",
            reconnect_min=reconnect_min,
            reconnect_max=reconnect_max,
        )
        action_specs = tuple(
            self._build_action_spec(verb, desc, schema)
            for verb, (desc, schema, _) in _ACTION_SPECS.items()
        )
        self.client = HakimiPluginClient(
            config,
            actions=action_specs,
            thinking_scenes=thinking_scenes,
            initial_status=self.status_dict(),
            connect_factory=connect_factory,
        )
        self._bind_handlers()

    def _build_action_spec(self, verb: str, description: str, schema: dict[str, Any]) -> ActionSpec:
        admin_only = verb in _ADMIN_ONLY_VERBS
        if admin_only:
            origins = ["admin"]
        elif verb in _OWNER_CHAT_VERBS:
            origins = list(_OWNER_CHAT_ORIGINS)
        elif verb in _MACRO_PLANNER_VERBS:
            origins = list(_MACRO_PLANNER_ORIGINS)
        elif verb in _MICRO_GAME_VERBS:
            origins = list(_MICRO_GAME_ORIGINS)
        else:
            raise ValueError(f"unclassified_mc_verb:{verb}")

        async def _run(params: dict[str, Any]) -> dict[str, Any]:
            return await self._handle_action(verb, params)

        if admin_only:
            timeout_seconds = _ACTION_TIMEOUT_ADMIN_SECONDS
        elif verb in _LONG_ACTION_VERBS:
            timeout_seconds = _ACTION_TIMEOUT_LONG_SECONDS
        else:
            timeout_seconds = _ACTION_TIMEOUT_GOAL_SECONDS

        return ActionSpec(
            name=f"mc.{verb}",
            description=description,
            arguments=schema,
            origins=origins,
            effortful=verb in _EFFORTFUL_VERBS,
            interrupts_focus=False,
            window="any",
            aliases=[] if admin_only else [["minecraft", verb, False]],
            timeout_seconds=timeout_seconds,
            handler=_run,
        )

    def _bind_handlers(self) -> None:
        self.client.on_connect(self._on_connect)
        self.client.sensor(self._sensor_summary)
        self.client.rpc("mc.goal")(self._rpc_goal)
        self.client.rpc("context.read")(self._rpc_context_read)
        self.client.on_node_event(self._on_node_event)
        self.client.on_node_state(self._on_node_state)
        self.client.on_switch(self._on_switch)
        self.client.on_world_event(self._on_world_event)

    def _cancel_node_disconnect_grace(self) -> None:
        task = self._node_disconnect_grace_task
        self._node_disconnect_grace_task = None
        if task is not None and not task.done():
            task.cancel()

    async def close(self) -> None:
        self._cancel_node_disconnect_grace()
        self._in_node_disconnect_grace = False
        self._grace_prev_connected = False
        self._pending_disconnect_drop = False
        self._pending_disconnect_players = ()
        self._wake_pending = False
        await self.brain.stop()
        await self.client.stop()
        if self._owns_http:
            await self.http.aclose()

    def _update_bridge_flags(self, raw: Any) -> None:
        if not isinstance(raw, dict):
            return
        nested = raw.get("snapshot")
        if isinstance(nested, dict):
            for key in _BRIDGE_FLAG_KEYS:
                if key in nested:
                    setattr(self, key, bool(nested[key]))
                    if key in ("mc_enabled", "mc_configured"):
                        self._has_bridge_config_flags = True
        for key in _BRIDGE_FLAG_KEYS:
            if key in raw:
                setattr(self, key, bool(raw[key]))
                if key in ("mc_enabled", "mc_configured"):
                    self._has_bridge_config_flags = True

    def _sanitize_snapshot(self, raw: dict[str, Any] | MinecraftSnapshot) -> MinecraftSnapshot:
        return sanitize_snapshot_dict(raw, now=float(self.clock()))

    def apply_snapshot(
        self,
        raw: dict[str, Any] | MinecraftSnapshot,
        *,
        observe_brain: bool = True,
    ) -> MinecraftSnapshot:
        """Sanitize and store a remote Mineflayer snapshot synchronously."""
        self._update_bridge_flags(raw)
        sanitized = self._sanitize_snapshot(raw)
        self.snapshot = sanitized
        self._has_snapshot = True
        self._snapshot_seq += 1
        if observe_brain:
            self.brain.observe_snapshot(sanitized)
        return sanitized

    def ingest_rpc_snapshot(self, data: dict[str, Any] | None) -> MinecraftSnapshot:
        """Synchronously apply bridge flags and snapshot returned in an RPC receipt."""
        if not isinstance(data, dict):
            return self.snapshot
        prev_connected = self.snapshot.connected
        prev_players = self.snapshot.nearby_players
        was_initialized = self._has_snapshot
        had_grace = self._grace_prev_connected
        self._update_bridge_flags(data)
        raw_snap = data.get("snapshot")
        curr: MinecraftSnapshot | None = None
        if isinstance(raw_snap, dict):
            if "connected" in raw_snap:
                merged_snap = dict(raw_snap)
            else:
                merged_snap = {**self.snapshot.model_dump(), **raw_snap}
            for flag in _BRIDGE_FLAG_KEYS:
                if flag in data and flag not in merged_snap:
                    merged_snap[flag] = data[flag]
            curr = self.apply_snapshot(merged_snap)
        else:
            stripped = {k: v for k, v in data.items() if k not in _NON_SNAPSHOT_KEYS}
            snapshot_fields = {k: v for k, v in stripped.items() if k in _SNAPSHOT_FIELD_KEYS}
            if snapshot_fields:
                merged = {**self.snapshot.model_dump(), **snapshot_fields}
                curr = self.apply_snapshot(merged)
        if curr is None:
            return self.snapshot
        if curr.connected:
            self._pending_disconnect_drop = False
            self._pending_disconnect_players = ()
            self._wake_pending = False
            self.brain.note_players(curr.nearby_players)
        elif (was_initialized or had_grace) and (prev_connected or had_grace):
            # Latch mid-action disconnect so recap/mc_disconnected are never swallowed.
            self._pending_disconnect_drop = True
            self._pending_disconnect_players = prev_players
        return curr

    async def flush_pending_disconnect(self, *, reason: str = "disconnected") -> bool:
        """Finalize a mid-action disconnect latched by ``ingest_rpc_snapshot``."""
        if not self._pending_disconnect_drop or self.snapshot.connected:
            self._pending_disconnect_drop = False
            self._pending_disconnect_players = ()
            return False
        self._pending_disconnect_drop = False
        self._pending_disconnect_players = ()
        self._in_node_disconnect_grace = False
        self._grace_prev_connected = False
        self._wake_pending = False
        self._cancel_node_disconnect_grace()
        await self._execute_disconnect_teardown(reason=reason)
        if self.client.connected:
            await self.client.report_activity("", disconnected=True)
        return True

    def apply_status(self, raw: dict[str, Any]) -> MinecraftSnapshot:
        """Apply bridge status flags and optional snapshot without altering _has_snapshot."""
        if not isinstance(raw, dict):
            return self.snapshot
        self._update_bridge_flags(raw)
        nested = raw.get("snapshot")
        if isinstance(nested, dict):
            sanitized = self._sanitize_snapshot(nested)
            self.snapshot = sanitized
            self._has_snapshot = True
            self._snapshot_seq += 1
            self.brain.observe_snapshot(sanitized)
            return sanitized
        stripped = {k: v for k, v in raw.items() if k not in _NON_SNAPSHOT_KEYS}
        snapshot_fields = {k: v for k, v in stripped.items() if k in _SNAPSHOT_FIELD_KEYS}
        if snapshot_fields:
            merged = {**self.snapshot.model_dump(), **snapshot_fields}
            sanitized = self._sanitize_snapshot(merged)
            self.snapshot = sanitized
            self._snapshot_seq += 1
            if sanitized.connected:
                self._has_snapshot = True
            self.brain.observe_snapshot(sanitized)
        return self.snapshot

    def _macro_importance(
        self,
        event_type: str,
        raw_importance: Literal["low", "normal", "high"],
    ) -> Literal["low", "normal", "high"]:
        """Downgrade high-importance tactical reflexes so they never wake LifeBlockPlanner."""
        return downgrade_tactical_importance(event_type, raw_importance)

    def _enrich_rare_find_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Attach a safe, public-ready Chinese `patrol_summary` to `mc_rare_find` payloads."""
        return enrich_mc_milestone_payload(
            "mc_rare_find",
            payload,
            default_dimension=self.snapshot.dimension,
        )

    async def _emit_world_event_safe(
        self,
        event_type: str,
        payload: dict[str, Any] | None = None,
        *,
        importance: Literal["low", "normal", "high"] = "normal",
        business_key: str | None = None,
        **extra: Any,
    ) -> None:
        if not self.client.connected:
            return
        out_payload = enrich_mc_milestone_payload(
            event_type,
            dict(payload) if payload is not None else {},
            default_dimension=self.snapshot.dimension,
        )
        emit_fn = self.client.emit_world_event
        kwargs: dict[str, Any] = {
            "importance": importance,
            "business_key": business_key,
        }
        if extra:
            try:
                sig = inspect.signature(emit_fn)
            except (TypeError, ValueError):
                sig = None
            if sig is None or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            ):
                kwargs.update(extra)
            else:
                for k, v in extra.items():
                    if k in sig.parameters:
                        kwargs[k] = v
        await emit_fn(event_type, out_payload, **kwargs)

    async def _emit_milestone(
        self,
        event_type: str,
        payload: dict[str, Any] | None = None,
        *,
        importance: Literal["low", "normal", "high"] = "normal",
        business_key: str | None = None,
    ) -> None:
        if not self.client.connected:
            return
        macro_imp = self._macro_importance(event_type, importance)
        await self._emit_world_event_safe(
            event_type,
            payload if payload is not None else {},
            importance=macro_imp,
            business_key=business_key,
        )

    def _clear_stale_wake_intent_if_idle(self, activity: str) -> None:
        """Clear stale wake state & `session_intent` when wake/connect falls back to idle."""
        if (
            not self.snapshot.connected
            and not self._in_node_disconnect_grace
            and (self.session_intent or self._wake_pending)
            and str(activity or "").strip() in _WAKE_FAILED_IDLE_ACTIVITIES
        ):
            self.session_intent = ""
            self._wake_pending = False
            if (
                self.brain._session_started_at is not None
                and not self.brain._session_chat_highlights
                and not self.brain._session_milestones
            ):
                self.brain._session_started_at = None
                self.brain._recap.session_started_wall_ts = None

    async def _handle_idle_disconnected_milestone(
        self, event_data: dict[str, Any], *, had_players: bool
    ) -> None:
        """Preserve exact idle-disconnect recap reason and sleep Paper cleanly when solo."""
        idle_reason = (
            _sanitize_text(str(event_data.get("reason") or ""), max_tokens=16)[:32]
            or "idle_disconnected"
        )
        await self.brain.flush_session_recap(reason=idle_reason)
        if (
            not had_players
            and not self.snapshot.nearby_players
            and self.bridge_ready
            and self.node_online
        ):
            try:
                await self.dispatch_goal(
                    {
                        "action_type": "disconnect",
                        "sleep_server": True,
                        "recap_reason": idle_reason,
                    }
                )
            except Exception as exc:
                log.warning(
                    "event=mc_idle_disconnect_sleep_server_failed reason=%s err=%s",
                    idle_reason,
                    exc,
                )

    async def update_snapshot(
        self,
        raw: dict[str, Any] | MinecraftSnapshot,
        *,
        milestone: dict[str, Any] | None = None,
        clear_wake_intent: bool = True,
    ) -> MinecraftSnapshot:
        """Sanitize snapshot, update local state, and emit transition milestones."""
        prev = self.snapshot
        was_initialized = self._has_snapshot
        had_grace = self._grace_prev_connected
        had_pending_drop = self._pending_disconnect_drop
        pending_players = self._pending_disconnect_players
        self._pending_disconnect_drop = False
        self._pending_disconnect_players = ()
        prev_players = prev.nearby_players or pending_players
        effective_prev_connected = prev.connected or had_grace or had_pending_drop
        curr = self.apply_snapshot(raw)
        resumed_from_grace = False
        if curr.connected:
            resumed_from_grace = had_grace
            self._in_node_disconnect_grace = False
            self._grace_prev_connected = False
            self._wake_pending = False
            self._cancel_node_disconnect_grace()
            self.brain.note_session_connected()
            self.brain.note_players(curr.nearby_players)
        elif effective_prev_connected:
            self._in_node_disconnect_grace = False
            self._grace_prev_connected = False
            self._wake_pending = False
            self._cancel_node_disconnect_grace()
            self.session_intent = ""
        elif clear_wake_intent:
            self._clear_stale_wake_intent_if_idle(curr.activity)

        explicit = milestone or (raw.get("milestone") if isinstance(raw, dict) else None)
        is_disconnect_drop = (
            (was_initialized or had_grace or had_pending_drop)
            and effective_prev_connected
            and not curr.connected
        )
        prepared_recap: dict[str, Any] | None = None
        prepared_recap_reason = "disconnected"
        if is_disconnect_drop:
            if (
                isinstance(explicit, dict)
                and _sanitize_text(str(explicit.get("event_type") or ""), max_tokens=16)
                == "mc_idle_disconnected"
            ):
                ep = explicit.get("payload") if isinstance(explicit.get("payload"), dict) else {}
                prepared_recap_reason = (
                    _sanitize_text(str(ep.get("reason") or ""), max_tokens=16)[:32]
                    or "idle_disconnected"
                )
            prepared_recap = self.brain.prepare_session_recap(reason=prepared_recap_reason)
            self.brain.on_disconnect()
        exp_type = ""
        if isinstance(explicit, dict) and explicit.get("event_type"):
            imp_raw = explicit.get("importance", "normal")
            imp: Literal["low", "normal", "high"] = (
                imp_raw if imp_raw in ("low", "normal", "high") else "normal"
            )
            exp_type = _sanitize_text(str(explicit["event_type"]), max_tokens=16) or str(
                explicit["event_type"]
            )
            exp_payload = dict(explicit.get("payload") or {})
            if exp_type in {"mc_health_alert", "mc_death"}:
                self._last_health_alert_at = float(self.clock())
            await self._emit_milestone(
                exp_type,
                exp_payload,
                importance=imp,
                business_key=explicit.get("event_id"),
            )
            if exp_type == "mc_idle_disconnected":
                await self.brain.emit_prepared_session_recap(
                    prepared_recap, reason=prepared_recap_reason
                )
                prepared_recap = None
                await self._handle_idle_disconnected_milestone(
                    exp_payload, had_players=bool(prev_players)
                )
            elif exp_type in _BRAIN_MILESTONE_EVENTS:
                self.brain.on_milestone(exp_type, exp_payload)

        if (
            not effective_prev_connected
            and curr.connected
            and not resumed_from_grace
            and exp_type != "mc_connected"
        ):
            await self._emit_milestone(
                "mc_connected",
                {"dimension": curr.dimension, "activity": curr.activity},
                importance="normal",
            )
        elif is_disconnect_drop and exp_type not in ("mc_disconnected", "mc_idle_disconnected"):
            await self._emit_milestone(
                "mc_disconnected",
                {"activity": curr.activity},
                importance="normal",
            )
        elif (
            prev.connected
            and curr.connected
            and prev.dimension
            and curr.dimension
            and prev.dimension != curr.dimension
            and exp_type != "dimension_changed"
        ):
            await self._emit_milestone(
                "dimension_changed",
                {"from": prev.dimension, "to": curr.dimension},
                importance="normal",
            )

        if (
            curr.connected
            and curr.health is not None
            and prev.health is not None
            and ((prev.health > 0 and curr.health <= 0) or (prev.health > 4 and curr.health <= 4))
        ):
            now = float(self.clock())
            if now - self._last_health_alert_at >= _HEALTH_ALERT_COOLDOWN_SECONDS:
                self._last_health_alert_at = now
                alert_payload = {"health": curr.health, "dimension": curr.dimension}
                await self._emit_milestone(
                    "mc_health_alert",
                    alert_payload,
                    importance="normal",
                )
                self.brain.on_milestone("mc_health_alert", alert_payload)
        if prepared_recap is not None:
            await self.brain.emit_prepared_session_recap(
                prepared_recap, reason=prepared_recap_reason
            )
        if not is_disconnect_drop:
            self.brain.on_snapshot(curr, already_observed=True)
        await self.brain.flush_progression_milestones()
        return curr

    def compute_planning_fingerprint(self) -> str:
        """Compute compact plugin-owned state fingerprint for macro planner silence breaking."""
        snap = self.snapshot
        parts: list[str] = [
            f"connected={int(bool(snap.connected))}",
            f"paused={int(bool(self.paused))}",
            f"bridge_ready={int(bool(self.bridge_ready))}",
        ]
        stage = _sanitize_text(self.brain.current_progression_stage(snap), max_tokens=6)[
            :24
        ].strip()
        if stage:
            parts.append(f"stage={stage}")
        parts.append(f"players={int(bool(snap.nearby_players))}")
        ideas = [
            str(item).strip()
            for item in self.brain._progression.pending_build_ideas[:10]
            if str(item or "").strip()
        ]
        if ideas:
            digest = hashlib.sha256("\x1f".join(ideas).encode("utf-8")).hexdigest()[:6]
            parts.append(f"ideas={len(ideas)}:{digest}")
        else:
            parts.append("ideas=0")
        return ",".join(parts)

    def status_dict(self) -> dict[str, Any]:
        """Return a strictly sanitized status dictionary with nested ``brain`` telemetry."""
        snap = self.snapshot
        out: dict[str, Any] = {
            "bridge_ready": bool(self.bridge_ready),
            "mc_enabled": bool(self.mc_enabled),
            "mc_configured": bool(self.mc_configured),
            "connected": bool(snap.connected),
            "paused": bool(self.paused),
            "dimension": _sanitize_text(snap.dimension, max_tokens=12),
            "pos": serialize_pos(snap.pos),
            "health": snap.health,
            "food": snap.food,
            "activity": _sanitize_text(snap.activity, max_tokens=20),
            "active_task": _sanitize_text(snap.active_task, max_tokens=12)[:24],
            "nearby_entities": [
                clean
                for item in snap.nearby_entities[:5]
                if (clean := _sanitize_text(item, max_tokens=20))
            ],
            "nearby_players": [
                clean
                for item in snap.nearby_players[:6]
                if (clean := _sanitize_text(item, max_tokens=10))
            ],
            "recent_chat_or_sign": _sanitize_text(snap.recent_chat_or_sign, max_tokens=20),
            "equipment": dict(snap.equipment),
            "inventory_summary": list(snap.inventory_summary[:16]),
            "free_slots": snap.free_slots,
            "safe_food_count": snap.safe_food_count,
            "in_water": bool(snap.in_water),
            "in_shelter": bool(snap.in_shelter),
            "sky_exposed": snap.sky_exposed,
            "combat_mode": snap.combat_mode,
            "time_of_day": snap.time_of_day,
            "nearby_resources": list(snap.nearby_resources[:12]),
            "reflex_modes": list(snap.reflex_modes[:8]),
            "updated_at": float(snap.updated_at),
            "planning_fingerprint": self.compute_planning_fingerprint(),
            "brain": self.brain.telemetry(),
        }
        if snap.sky_light is not None:
            out["sky_light"] = snap.sky_light
        if snap.guard_target:
            out["guard_target"] = snap.guard_target
        if snap.wearing_gold_armor:
            out["wearing_gold_armor"] = True
        if snap.has_water_bucket:
            out["has_water_bucket"] = True
        if isinstance(snap.cave_entry_pos, tuple):
            out["cave_entry_pos"] = [float(v) for v in snap.cave_entry_pos]
        if isinstance(snap.last_death_pos, tuple):
            out["last_death_pos"] = [float(v) for v in snap.last_death_pos]
        if snap.last_death_dimension:
            out["last_death_dimension"] = snap.last_death_dimension
        if snap.last_death_at is not None:
            out["last_death_at"] = snap.last_death_at
        return out

    def format_sensor_summary(self) -> str:
        """Format rich macro-visible sensor text for both offline and online Minecraft states."""
        snap = self.snapshot
        if not snap.connected:
            cached_stage = (
                self.brain._progression.progression_stage or self.brain._progression.highest_stage
            )
            camp_keys = list(self.brain.camp_landmarks_summary(limit=3).keys())
            last_brief = self.brain._progression.last_session_summary
            pending_ideas = self.brain._progression.pending_build_ideas
            extra: list[str] = []
            if cached_stage:
                extra.append(f"阶段:{cached_stage}")
            if camp_keys:
                extra.append(f"营地:{','.join(camp_keys)}")
            if last_brief:
                extra.append(f"上次:{last_brief[:36]}")
            if pending_ideas:
                extra.append(f"待建:{pending_ideas[-1][:24]}")
            if self.bridge_ready:
                if not extra:
                    if not snap.activity or snap.activity == "待机":
                        return "MC躯干就绪(待机)"
                    return f"MC待机 {snap.activity}".strip()
                base = (
                    "MC待机"
                    if (not snap.activity or snap.activity == "待机")
                    else f"MC待机 {snap.activity}".strip()
                )
                return _sanitize_text(" ".join([base, *extra]), max_tokens=90)
            if extra:
                base = (
                    "MC离线"
                    if (not snap.activity or snap.activity == "离线")
                    else f"MC离线 {snap.activity}".strip()
                )
                return _sanitize_text(" ".join([base, *extra]), max_tokens=90)
            if snap.activity:
                return "MC离线" if snap.activity == "离线" else f"MC离线 {snap.activity}".strip()
            return "MC离线" if self._has_snapshot else ""

        parts = ["MC在线"]
        stage = self.brain.current_progression_stage(snap)
        if stage:
            parts.append(f"阶段:{stage}")
        if snap.dimension:
            parts.append(f"维度:{snap.dimension}")
        if snap.pos is not None:
            if isinstance(snap.pos, tuple):
                x, y, z = snap.pos
                parts.append(f"坐标:({_fmt_num(x)}, {_fmt_num(y)}, {_fmt_num(z)})")
            else:
                parts.append(f"坐标:{snap.pos}")
        if snap.health is not None:
            parts.append(f"生命:{_fmt_num(snap.health)}/20")
        if snap.activity:
            parts.append(f"正在:{snap.activity}")
        if snap.food is not None:
            parts.append(f"饱食:{_fmt_num(snap.food)}/20")
        if snap.nearby_players:
            parts.append(f"玩家:{','.join(snap.nearby_players[:3])}")
        if self.session_intent:
            clean_intent = _sanitize_text(self.session_intent, max_tokens=16)[:24]
            if clean_intent:
                parts.append(f"意图:{clean_intent}")
        if self.brain._active_plan:
            clean_plan = _sanitize_text(self.brain._active_plan, max_tokens=16)[:24]
            if clean_plan:
                parts.append(f"计划:{clean_plan}")
        if snap.nearby_entities:
            parts.append(f"附近:{','.join(snap.nearby_entities)}")
        if snap.recent_chat_or_sign:
            parts.append(f"见闻:{snap.recent_chat_or_sign}")
        if snap.combat_mode == "guard":
            parts.append(f"模式:护卫({snap.guard_target})" if snap.guard_target else "模式:护卫")
        if snap.time_of_day:
            parts.append(f"时段:{snap.time_of_day}")
        return _sanitize_text(" ".join(parts), max_tokens=90)

    async def _sensor_summary(self, _params: dict[str, Any] | None = None) -> str:
        return self.format_sensor_summary()

    def build_context_data(self, *, limit: int = 4) -> dict[str, Any]:
        """Return compact, privacy-safe MC state for planner and chat context (online/offline)."""
        if not self.enabled:
            return {}
        try:
            lim = max(1, min(5, int(limit)))
        except (TypeError, ValueError):
            lim = 4
        snap = self.snapshot
        ctx: dict[str, Any] = {
            "connected": bool(snap.connected),
            "progression_stage": self.brain.current_progression_stage(snap),
            "gear_summary": self.brain._progression.gear_summary,
            "last_session_summary": self.brain._progression.last_session_summary,
            "pending_build_ideas": list(self.brain._progression.pending_build_ideas[-lim:]),
            "camp_waypoints": self.brain.camp_landmarks_summary(limit=min(lim, 4)),
            "nearby_players": list(snap.nearby_players[:6]) if snap.connected else [],
        }
        if self.brain._progression.highest_stage:
            ctx["highest_stage"] = self.brain._progression.highest_stage
        if snap.connected:
            if snap.dimension:
                ctx["dimension"] = _sanitize_text(snap.dimension, max_tokens=12)
            if snap.activity:
                ctx["activity"] = _sanitize_text(snap.activity, max_tokens=16)[:32]
            if self.session_intent:
                ctx["session_intent"] = _sanitize_text(self.session_intent, max_tokens=20)[:40]
            if self.brain._active_plan:
                ctx["active_plan"] = _sanitize_text(self.brain._active_plan, max_tokens=20)[:40]
        return ctx

    async def _rpc_context_read(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        raw_limit = params.get("limit", 4) if isinstance(params, dict) else 4
        return self.build_context_data(limit=raw_limit)

    def compute_unavailable_actions(self) -> dict[str, str | None]:
        """Compute macro-visible session availability for `PluginBus` `unavailable_actions`."""
        if not self.node_online:
            connect_reason: str | None = "node_disconnected"
        elif not self.bridge_ready:
            connect_reason = "mc_bridge_disconnected"
        elif self.paused:
            connect_reason = "mc_paused"
        elif self.snapshot.connected:
            connect_reason = "mc_already_connected"
        else:
            connect_reason = None

        if not self.snapshot.connected:
            disconnect_reason: str | None = "mc_server_not_connected"
        elif not self.node_online:
            disconnect_reason = "node_disconnected"
        else:
            disconnect_reason = None

        if not self.enabled:
            build_plan_reason: str | None = "module_disabled"
        elif self._has_bridge_config_flags and not self.mc_enabled:
            build_plan_reason = "mc_disabled"
        elif self._has_bridge_config_flags and not self.mc_configured:
            build_plan_reason = "mc_unconfigured"
        else:
            build_plan_reason = None

        return {
            "mc.connect": connect_reason,
            "mc.disconnect": disconnect_reason,
            "mc.build_plan": build_plan_reason,
        }

    async def _push_client_status(self) -> None:
        if not self.client.connected:
            return
        status = self.status_dict()
        push_fn = self.client.push_status
        kwargs: dict[str, Any] = {}
        try:
            sig = inspect.signature(push_fn)
        except (TypeError, ValueError):
            sig = None
        if sig is not None and (
            "unavailable_actions" in sig.parameters
            or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        ):
            kwargs["unavailable_actions"] = self.compute_unavailable_actions()
        await push_fn(status, **kwargs)

    async def _push_status_and_activity(self) -> None:
        if not self.client.connected:
            return
        await self._push_client_status()
        snap = self.snapshot
        if snap.connected and not self.paused and self.bridge_ready:
            task = snap.active_task or "online"
            disconnected = False
        else:
            task = ""
            disconnected = not snap.connected
        await self.client.report_activity(
            task, updated_at=snap.updated_at, disconnected=disconnected
        )

    async def _apply_status_data(
        self,
        data: dict[str, Any],
        *,
        allow_snapshot: bool = True,
        clear_wake_intent: bool = True,
    ) -> None:
        if allow_snapshot:
            has_nested = isinstance(data.get("snapshot"), dict)
            if has_nested:
                snap = dict(data["snapshot"])
                for flag in _BRIDGE_FLAG_KEYS:
                    if flag in data:
                        snap[flag] = data[flag]
                await self.update_snapshot(snap, clear_wake_intent=clear_wake_intent)
            else:
                prev_connected = self.snapshot.connected
                had_grace = self._grace_prev_connected
                had_pending_drop = self._pending_disconnect_drop
                self._pending_disconnect_drop = False
                self._pending_disconnect_players = ()
                effective_prev_connected = prev_connected or had_grace or had_pending_drop
                self.apply_status(data)
                if self.snapshot.connected:
                    self._in_node_disconnect_grace = False
                    self._grace_prev_connected = False
                    self._wake_pending = False
                    self._cancel_node_disconnect_grace()
                    self.brain.note_session_connected()
                    self.brain.note_players(self.snapshot.nearby_players)
                    await self.brain.flush_progression_milestones()
                elif effective_prev_connected and not self.snapshot.connected:
                    self._in_node_disconnect_grace = False
                    self._grace_prev_connected = False
                    self._wake_pending = False
                    self._cancel_node_disconnect_grace()
                    await self._execute_disconnect_teardown(reason="disconnected")
                    self.brain.on_snapshot(self.snapshot, already_observed=True)
                elif clear_wake_intent and "activity" in data:
                    self._clear_stale_wake_intent_if_idle(self.snapshot.activity)
        else:
            self._update_bridge_flags(data)
        self.brain.on_state_change()
        await self._push_status_and_activity()

    async def _call_bridge(self, action: str, params: dict[str, Any]) -> dict[str, Any]:
        rpc_timeout = _DISPATCH_GOAL_RPC_TIMEOUT if action == "mc.dispatch_goal" else 15.0
        if self.bridge_transport is not None:
            call_fn = self.bridge_transport.call
            call_kwargs: dict[str, Any] = {}
            try:
                sig = inspect.signature(call_fn)
            except (TypeError, ValueError):
                sig = None
            if sig is not None and (
                "timeout" in sig.parameters
                or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            ):
                call_kwargs["timeout"] = rpc_timeout
            data = await call_fn(action, params, **call_kwargs)
            if not isinstance(data, dict):
                raise PluginRpcError("mc_bridge_invalid_response", "invalid bridge shape")
            self.node_online = True
            return data

        if self.mc_bridge_url:
            endpoint = self.mc_bridge_url.rstrip("/")
            if not endpoint.endswith("/rpc"):
                endpoint = f"{endpoint}/rpc"
            post_kwargs: dict[str, Any] = {
                "json": {"action": action, "params": params},
                "timeout": rpc_timeout,
                "follow_redirects": False,
            }
            if self._mc_bridge_token:
                post_kwargs["headers"] = {"Authorization": f"Bearer {self._mc_bridge_token}"}
            try:
                resp = await self.http.post(endpoint, **post_kwargs)
                resp.raise_for_status()
                data = resp.json()
            except httpx.TimeoutException as exc:
                raise PluginRpcError("mc_bridge_timeout", "mc bridge timed out") from exc
            except httpx.HTTPError as exc:
                raise PluginRpcError("mc_bridge_disconnected", "mc bridge unavailable") from exc
            except ValueError as exc:
                raise PluginRpcError("mc_bridge_invalid_response", "invalid bridge json") from exc
            if not isinstance(data, dict):
                raise PluginRpcError("mc_bridge_invalid_response", "invalid bridge shape")
            return data

        call_kwargs = {}
        try:
            sig = inspect.signature(self.client.node_call)
        except (TypeError, ValueError):
            sig = None
        if sig is not None and (
            "timeout" in sig.parameters
            or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        ):
            call_kwargs["timeout"] = rpc_timeout
        data = await self.client.node_call(action, params, **call_kwargs)
        self.node_online = True
        return data

    async def sync_status(self) -> bool:
        """Best-effort sync of mc.status; returns True when an authoritative snapshot applied."""
        if not self.enabled:
            return False
        seq = self._snapshot_seq
        async with self._sync_lock:
            if not self.enabled:
                return False
            try:
                data = await self._call_bridge("mc.status", {})
            except PluginRpcError as exc:
                if exc.code in {"node_disconnected", "node_not_dispatched"}:
                    self.node_online = False
                return False
            if isinstance(data, dict) and self.enabled:
                bare_stale = (
                    self._has_snapshot and "snapshot" not in data and "updated_at" not in data
                )
                allow_snapshot = (self._snapshot_seq == seq) and not bare_stale
                await self._apply_status_data(data, allow_snapshot=allow_snapshot)
                return bool(allow_snapshot and ("snapshot" in data or "connected" in data))
        return False

    async def _on_connect(self, welcome: dict[str, Any]) -> None:
        if "enabled" in welcome:
            self.enabled = bool(welcome["enabled"])
        await self.brain.load_waypoints()
        if self.enable_brain:
            self.brain.start()
        await self._push_client_status()
        await self.sync_status()
        await self.brain.flush_progression_milestones()
        await self.brain.flush_pending_ledger_consumes()

    async def _on_node_event(self, frame: dict[str, Any]) -> None:
        if not self.enabled or not isinstance(frame, dict):
            return
        self.node_online = True
        event_name = frame.get("event")
        payload = frame.get("payload") if isinstance(frame.get("payload"), dict) else {}
        if event_name == "mc.snapshot":
            await self.update_snapshot(payload)
            await self._push_status_and_activity()
        elif event_name == "mc.milestone":
            raw_type = payload.get("event_type") or payload.get("type") or "mc_milestone"
            clean_type = _sanitize_text(str(raw_type), max_tokens=16) or "mc_milestone"
            raw_imp = payload.get("importance", "normal")
            importance: Literal["low", "normal", "high"] = (
                raw_imp if raw_imp in ("low", "normal", "high") else "normal"
            )
            event_data = (
                dict(payload["payload"])
                if isinstance(payload.get("payload"), dict)
                else {
                    k: v
                    for k, v in payload.items()
                    if k not in {"event_type", "type", "importance", "event_id"}
                }
            )
            business_key = payload.get("event_id") or frame.get("id")
            if clean_type in {"mc_health_alert", "mc_death"}:
                self._last_health_alert_at = float(self.clock())
            await self._emit_milestone(
                clean_type,
                event_data,
                importance=importance,
                business_key=str(business_key) if business_key else None,
            )
            if clean_type == "mc_idle_disconnected":
                await self._handle_idle_disconnected_milestone(
                    event_data, had_players=bool(self.snapshot.nearby_players)
                )
            elif clean_type in _BRAIN_MILESTONE_EVENTS:
                self.brain.on_milestone(clean_type, event_data)

    async def _execute_disconnect_teardown(self, *, reason: str) -> None:
        self.session_intent = ""
        await self._emit_milestone(
            "mc_disconnected",
            {"activity": self.snapshot.activity},
            importance="normal",
        )
        await self.brain.flush_session_recap(reason=reason)
        self.brain.on_disconnect()
        if self.client.connected:
            await self._push_client_status()

    async def _finalize_node_disconnect_after_grace(self, grace_seconds: float) -> None:
        try:
            if grace_seconds > 0.0:
                await asyncio.sleep(grace_seconds)
            if self.node_online and self.snapshot.connected:
                self._in_node_disconnect_grace = False
                self._grace_prev_connected = False
                return
            self._in_node_disconnect_grace = False
            self._grace_prev_connected = False
            await self._execute_disconnect_teardown(reason="node_disconnected")
        except asyncio.CancelledError:
            raise
        finally:
            if self._node_disconnect_grace_task is asyncio.current_task():
                self._node_disconnect_grace_task = None

    async def _on_node_state(self, connected: bool) -> None:
        if connected:
            self._cancel_node_disconnect_grace()
            self._in_node_disconnect_grace = False
            self.node_online = True
            if self.enabled:
                authoritative = await self.sync_status()
                if self._grace_prev_connected and not self.snapshot.connected:
                    if authoritative:
                        self._grace_prev_connected = False
                        await self._execute_disconnect_teardown(reason="node_disconnected")
                    else:
                        grace = max(0.0, float(self.brain.config.node_disconnect_grace_seconds))
                        if grace > 0.0:
                            self._in_node_disconnect_grace = True
                            self._node_disconnect_grace_task = asyncio.create_task(
                                self._finalize_node_disconnect_after_grace(grace),
                                name="mc-node-disconnect-grace",
                            )
                        else:
                            self._grace_prev_connected = False
                            await self._execute_disconnect_teardown(reason="node_disconnected")
            else:
                if self._grace_prev_connected:
                    self._grace_prev_connected = False
                    await self._execute_disconnect_teardown(reason="node_disconnected")
                await self._stop_remote_goal_best_effort()
            return
        self.node_online = False
        self.bridge_ready = False
        was_connected = self.snapshot.connected or self._grace_prev_connected
        if was_connected:
            grace = max(0.0, float(self.brain.config.node_disconnect_grace_seconds))
            if grace > 0.0:
                self._cancel_node_disconnect_grace()
                self._grace_prev_connected = True
                self._in_node_disconnect_grace = True
                self.apply_snapshot(
                    {"connected": False, "bridge_ready": False, "activity": "节点连接断开"}
                )
                self._node_disconnect_grace_task = asyncio.create_task(
                    self._finalize_node_disconnect_after_grace(grace),
                    name="mc-node-disconnect-grace",
                )
            else:
                self._in_node_disconnect_grace = False
                self._grace_prev_connected = False
                await self.update_snapshot(
                    {"connected": False, "bridge_ready": False, "activity": "节点连接断开"}
                )
        self.brain.on_state_change()
        if self.client.connected:
            await self._push_client_status()
            await self.client.report_activity("", disconnected=True)

    async def _stop_remote_goal_best_effort(self) -> None:
        try:
            res = await self._call_bridge("mc.dispatch_goal", {"action_type": "stop"})
            if not isinstance(res, dict) or not res.get("ok"):
                log.warning("event=mc_module_stop_not_confirmed")
        except PluginRpcError:
            log.warning("event=mc_module_stop_not_confirmed")

    async def _on_switch(self, enabled: bool) -> None:
        self.enabled = bool(enabled)
        self.brain.on_state_change()
        if not self.enabled:
            if self.client.connected:
                await self.client.report_activity("", disconnected=True)
            await self._stop_remote_goal_best_effort()
        else:
            await self.sync_status()

    async def _on_world_event(self, event: dict[str, Any]) -> None:
        if not self.enabled or not isinstance(event, dict):
            return
        payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
        if payload.get("private_first"):
            return
        source_module = str(event.get("source_module") or "")
        event_type = str(event.get("event_type") or "")
        if payload.get("activity_kind") != "video_learning" and (
            source_module != "bilibili_surf"
            or event_type not in {"bili_video_watched", "bili_mc_inspiration"}
        ):
            return
        topic = str(payload.get("title", ""))
        summary = str(payload.get("summary", ""))
        if event_type == "bili_mc_inspiration" or _MC_THEME.search(f"{topic} {summary}"):
            await self.client.enqueue_reaction(
                "mc.build_plan",
                "刚刷到对胃口的 MC 视频，顺手记下想搭的建造灵感",
                ttl=7200,
                arguments={"topic": topic[:80]},
                legacy_module="minecraft",
                legacy_verb="build_plan",
                source_event_id=str(event.get("id") or ""),
            )

    def _goal_result(
        self,
        *,
        ok: bool,
        summary: str | None = None,
        artifacts: dict[str, Any] | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        return {
            "ok": bool(ok),
            "module_id": "minecraft",
            "summary": _sanitize_text(summary or "", max_tokens=90)
            if summary
            else self.format_sensor_summary(),
            "artifacts": dict(artifacts or {}),
            "reason": _sanitize_text(reason, max_tokens=20) if reason is not None else None,
        }

    async def _handle_build_plan(
        self,
        validated: BuildArgs,
        clean_ticket: dict[str, Any],
    ) -> dict[str, Any]:
        """Persist a build idea to KV/EventLedger and best-effort forward once to CN bridge."""
        clean_topic = self.brain.record_build_idea(validated.topic)
        if clean_topic:
            clean_ticket["topic"] = clean_topic
        if self.client.connected and clean_topic:
            persisted_kv = await self.brain.save_progression_state()
            await self.brain.flush_pending_ledger_consumes()
            persisted_ledger = False
            dedupe_key = build_plan_dedupe_key(clean_topic)
            try:
                await self._emit_world_event_safe(
                    "mc_build_plan",
                    {
                        "topic": clean_topic,
                        "pending_build_ideas": list(self.brain._progression.pending_build_ideas),
                        "summary": f"记下MC建造灵感：{clean_topic}",
                        "patrol_summary": f"记下了新的Minecraft建造点子：{clean_topic}",
                    },
                    importance="normal",
                    business_key=dedupe_key,
                    summary=f"MC待建灵感：{clean_topic}",
                    visibility="public",
                    ttl_seconds=3 * 86400.0,
                    write_ledger=True,
                )
                persisted_ledger = True
            except Exception as exc:
                log.warning(
                    "event=mc_build_plan_ledger_emit_failed topic=%r err=%s",
                    clean_topic,
                    exc,
                )
            await self._push_client_status()
            bridge_forwarded = False
            bridge_reason: str | None = None
            can_forward = bool(
                self.node_online
                and (self.bridge_ready or self.mc_bridge_url or self.bridge_transport is not None)
            )
            if can_forward:
                try:
                    bridge_data = await self._call_bridge(
                        "mc.dispatch_goal",
                        {"action_type": "build_plan", "topic": clean_topic},
                    )
                    if isinstance(bridge_data, dict):
                        bridge_forwarded = (
                            bridge_data.get("ok") is True
                            and bridge_data.get("accepted", True) is True
                        )
                        if not bridge_forwarded and bridge_data.get("reason"):
                            bridge_reason = str(bridge_data["reason"])
                        if any(k in bridge_data for k in _STATUS_SYNC_KEYS):
                            await self._apply_status_data(bridge_data)
                except PluginRpcError as exc:
                    bridge_reason = exc.code
                    if exc.code in {"node_disconnected", "node_not_dispatched"}:
                        self.node_online = False
            artifacts_bp: dict[str, Any] = {k: getattr(self, k) for k in _BRIDGE_FLAG_KEYS}
            artifacts_bp.update(
                {
                    "connected": self.snapshot.connected,
                    "topic": clean_topic,
                    "persisted_kv": persisted_kv,
                    "persisted_ledger": persisted_ledger,
                    "bridge_forwarded": bridge_forwarded,
                    "pending_build_ideas": list(self.brain._progression.pending_build_ideas),
                }
            )
            if persisted_kv or persisted_ledger or bridge_forwarded:
                return self._goal_result(
                    ok=True,
                    summary=f"已记下MC建造灵感：{clean_topic}",
                    artifacts=artifacts_bp,
                )
            return self._goal_result(
                ok=False,
                reason=bridge_reason or "build_plan_persist_failed",
                artifacts=artifacts_bp,
            )

        # Standalone / bus-disconnected mode: forward once to configured bridge/node.
        was_node_online = self.node_online
        params: dict[str, Any] = {"action_type": "build_plan"}
        if clean_ticket.get("topic") is not None:
            params["topic"] = clean_ticket["topic"]
        try:
            data = await self._call_bridge("mc.dispatch_goal", params)
        except PluginRpcError as exc:
            code = exc.code
            if code in {"node_disconnected", "node_not_dispatched"}:
                self.node_online = False
                if code == "node_not_dispatched" or not was_node_online:
                    return self._goal_result(
                        ok=False,
                        reason=code,
                        artifacts={"not_dispatched": True},
                    )
            return self._goal_result(ok=False, reason=code)
        if not isinstance(data, dict):
            return self._goal_result(ok=False, reason="mc_invalid_receipt")
        if any(k in data for k in _STATUS_SYNC_KEYS):
            await self._apply_status_data(data)
        ok = (
            (data["ok"] is True and data.get("accepted", True) is True)
            if "ok" in data
            else (data.get("accepted") is True)
        )
        base_flags: dict[str, Any] = {k: getattr(self, k) for k in _BRIDGE_FLAG_KEYS}
        base_flags["connected"] = self.snapshot.connected
        return self._goal_result(
            ok=ok,
            summary=data.get("summary") or self.format_sensor_summary(),
            artifacts=sanitize_goal_artifacts(data, base_flags=base_flags),
            reason=data.get("reason") or (None if ok else "mc_invalid_receipt"),
        )

    @staticmethod
    def _build_dispatch_params(verb: str, clean_ticket: dict[str, Any]) -> dict[str, Any]:
        params = {
            key: clean_ticket[key]
            for key in _MC_ALLOWED_DISPATCH_FIELDS
            if clean_ticket.get(key) is not None
        }
        if verb == "guard" and not params.get("target_player"):
            params.pop("target_player", None)
        if verb == "smelt":
            if not params.get("fuel_name"):
                params.pop("fuel_name", None)
            if not params.get("item_name"):
                params.pop("item_name", None)
        if verb in ("hunt", "attack") and not params.get("target_mob"):
            params.pop("target_mob", None)
        if verb == "farm" and not params.get("crop"):
            params.pop("crop", None)
        if verb == "interact":
            if not params.get("item_name"):
                params.pop("item_name", None)
            if not params.get("station_type"):
                params.pop("station_type", None)
        if verb == "chest" and not params.get("item_name"):
            params.pop("item_name", None)
        if verb == "goto" and not params.get("xz_only"):
            params.pop("xz_only", None)
        for axis in ("x", "y", "z"):
            val = params.pop(axis, None)
            if type(val) in (int, float) and math.isfinite(val):
                params[axis] = float(val)
        return params

    async def dispatch_goal(self, ticket: dict[str, Any]) -> dict[str, Any]:
        """Validate and dispatch a Minecraft goal or control command, returning GoalResult dict."""
        if not self.enabled:
            return self._goal_result(ok=False, reason="module_disabled")
        verb = str(ticket.get("action_type") or "").strip()
        if verb not in _ACTION_SPECS:
            return self._goal_result(ok=False, reason="unknown_action")

        _, _, args_cls = _ACTION_SPECS[verb]
        raw_args = {
            k: ticket[k] for k in args_cls.model_fields if k in ticket and ticket[k] is not None
        }
        try:
            validated = args_cls.model_validate(raw_args)
        except ValidationError:
            return self._goal_result(
                ok=False,
                reason="invalid_action_arguments",
                artifacts={"not_dispatched": True},
            )

        recap_reason = str(ticket.get("recap_reason") or "").strip() or "disconnect"
        exit_reason = str(ticket.get("exit_reason") or "").strip()
        clean_ticket = {**ticket, **validated.model_dump()}
        clean_ticket.pop("recap_reason", None)
        clean_ticket.pop("exit_reason", None)
        if verb == "disconnect" and isinstance(validated, DisconnectArgs):
            effective_sleep = (
                validated.sleep_server
                if validated.sleep_server is not None
                else (exit_reason == "sleeping" and not self.snapshot.nearby_players)
            )
            clean_ticket["sleep_server"] = bool(effective_sleep)

        if verb == "build_plan" and isinstance(validated, BuildArgs):
            return await self._handle_build_plan(validated, clean_ticket)

        was_node_online = self.node_online
        try:
            if verb in _ADMIN_ONLY_VERBS:
                data = await self._call_bridge(f"mc.{verb}", {})
            elif verb == "connect":
                data = await self._call_bridge("mc.dispatch_goal", {"action_type": "connect"})
            else:
                params = self._build_dispatch_params(verb, clean_ticket)
                data = await self._call_bridge("mc.dispatch_goal", params)
        except PluginRpcError as exc:
            code = exc.code
            if code in {"node_disconnected", "node_not_dispatched"}:
                self.node_online = False
                if code == "node_not_dispatched" or not was_node_online:
                    return self._goal_result(
                        ok=False,
                        reason=code,
                        artifacts={"not_dispatched": True},
                    )
            return self._goal_result(ok=False, reason=code)

        if not isinstance(data, dict):
            return self._goal_result(ok=False, reason="mc_invalid_receipt")

        if "ok" in data:
            ok = data["ok"] is True and data.get("accepted", True) is True
        elif verb == "status":
            ok = data.get("bridge_ready") is True
        else:
            ok = data.get("accepted") is True

        if verb == "connect" and ok:
            self.session_intent = _sanitize_text(validated.intent, max_tokens=40)[:80]
            if not self.snapshot.connected:
                self._wake_pending = True
            self.brain.note_session_connected()
        elif verb == "chat" and ok and isinstance(validated, ChatArgs):
            self.brain.record_direct_chat(validated.message)
        elif verb == "disconnect" and (ok or not self.snapshot.connected):
            self._wake_pending = False
            self._pending_disconnect_drop = False
            self._pending_disconnect_players = ()
            await self.brain.flush_session_recap(reason=recap_reason)
            self.session_intent = ""
            self.brain.on_disconnect()

        if any(k in data for k in _STATUS_SYNC_KEYS):
            await self._apply_status_data(data, clear_wake_intent=(verb != "connect"))
        elif verb in ("connect", "disconnect") and self.client.connected:
            await self._push_client_status()

        if verb in ("pause", "resume"):
            self.brain.on_state_change()

        base_flags: dict[str, Any] = {k: getattr(self, k) for k in _BRIDGE_FLAG_KEYS}
        base_flags["connected"] = self.snapshot.connected
        artifacts = sanitize_goal_artifacts(data, base_flags=base_flags)

        return self._goal_result(
            ok=ok,
            summary=data.get("summary") or self.format_sensor_summary(),
            artifacts=artifacts,
            reason=data.get("reason") or (None if ok else "mc_invalid_receipt"),
        )

    async def _handle_action(self, verb: str, params: dict[str, Any]) -> dict[str, Any]:
        raw_args = params.get("arguments")
        args = dict(raw_args) if isinstance(raw_args, dict) else {}
        evidence = params.get("evidence")
        if (
            verb == "build_plan"
            and not args.get("topic")
            and isinstance(evidence, dict)
            and isinstance(evidence.get("payload"), dict)
        ):
            args["topic"] = _sanitize_text(str(evidence["payload"].get("title", "")), max_tokens=20)

        exit_reason = str(params.get("exit_reason") or "").strip()
        if (
            verb == "disconnect"
            and self.snapshot.connected
            and exit_reason in {"sleeping", "day_rest"}
            and self.snapshot.nearby_players
        ):
            goodbye_msg = (
                "时间不早啦，猫猫困了先下线睡觉去咯，晚安喵~"
                if exit_reason == "sleeping"
                else "猫猫有点累了，先下线小憩一会儿，待会儿见喵~"
            )
            try:
                chat_res = await self._call_bridge(
                    "mc.dispatch_goal",
                    {"action_type": "chat", "message": goodbye_msg},
                )
                if isinstance(chat_res, dict) and chat_res.get("ok"):
                    self.brain.record_direct_chat(goodbye_msg)
            except PluginRpcError:
                pass

        recap_reason = exit_reason if (verb == "disconnect" and exit_reason) else "disconnect"
        goal_ticket: dict[str, Any] = {"action_type": verb, **args}
        if verb == "disconnect":
            goal_ticket["recap_reason"] = recap_reason
            if exit_reason:
                goal_ticket["exit_reason"] = exit_reason
        res = await self.dispatch_goal(goal_ticket)
        reason = res.get("reason")
        artifacts = res.get("artifacts") if isinstance(res.get("artifacts"), dict) else {}
        if res.get("ok"):
            status = "done"
            out_reason = "plan_registered" if verb == "build_plan" else "mc_acknowledged"
        elif artifacts.get("not_dispatched") or reason == "node_not_dispatched":
            status = "not_dispatched"
            out_reason = str(reason or "node_not_dispatched")
        elif reason in _UNCERTAIN_REASONS:
            status = "uncertain"
            out_reason = str(reason)
        else:
            status = "gated_skip"
            out_reason = str(reason or "mc_rejected")
        return {
            "status": status,
            "reason": out_reason,
            "details": {"result": res},
        }

    async def _rpc_goal(self, params: dict[str, Any]) -> dict[str, Any]:
        return await self.dispatch_goal(params)


def build_minecraft_plugin_from_env(**overrides: Any) -> MinecraftPlugin:
    """Create a MinecraftPlugin instance from environment variables."""
    ws_url, token = resolve_plugin_connection_env(
        "HAKIMI_PLUGIN_MINECRAFT_TOKEN", overrides=overrides
    )
    kwargs: dict[str, Any] = {
        "ws_url": ws_url,
        "token": token,
        "mc_bridge_url": os.getenv("MC_BRIDGE_URL") or "",
        "mc_bridge_token": os.getenv("MC_BRIDGE_TOKEN") or "",
        "enable_brain": parse_bool_env("MC_BRAIN_ENABLED", default=True),
    }
    kwargs.update(overrides)
    return MinecraftPlugin(**kwargs)


async def main() -> None:
    """Async CLI entrypoint for the Minecraft remote plugin container."""
    await run_plugin_main(build_minecraft_plugin_from_env)


if __name__ == "__main__":
    asyncio.run(main())
