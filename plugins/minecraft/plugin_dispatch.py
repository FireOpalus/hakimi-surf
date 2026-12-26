"""Action catalog specifications, build-plan handling, and goal dispatch for `MinecraftPlugin`."""

from __future__ import annotations

import logging
import math
from typing import Any

from pydantic import BaseModel, ValidationError

from hakimi_plugin_sdk import ActionSpec, PluginRpcError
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
    MICRO_GAME_VERBS as _MICRO_GAME_VERBS,
)
from hakimi_plugin_sdk.mc_common import (
    OWNER_CHAT_VERBS as _OWNER_CHAT_VERBS,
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
    PlaceArgs,
    PositionArgs,
    ShelterArgs,
    SmeltArgs,
    build_plan_dedupe_key,
    mc_args_json_schema,
    sanitize_goal_artifacts,
)
from hakimi_plugin_sdk.mc_common import (
    McNoArgs as NoArgs,
)

from .play_brain_models import _sanitize_text

log = logging.getLogger("hakimi_plugin_minecraft")

_ACTION_SPECS: dict[str, tuple[str, dict[str, Any], type[BaseModel]]] = {
    verb: (desc, mc_args_json_schema(args_cls), args_cls)
    for verb, (desc, args_cls) in {
        "connect": (
            "登录进入 Minecraft 服务器上线游玩（白天精力充沛、想自己挖矿盖房探索或"
            "陪玩家玩时均可安排）",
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


class _MinecraftPluginDispatchMixin:
    """Mixin providing action-spec construction, build-plan persistence, and goal dispatch."""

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

    async def dispatch_goal(
        self,
        ticket: dict[str, Any],
        *,
        planner_session: bool = False,
    ) -> dict[str, Any]:
        """Validate and dispatch a Minecraft goal or control command, returning GoalResult dict."""
        if not self.enabled:
            return self._goal_result(ok=False, reason="module_disabled")
        verb = str(ticket.get("action_type") or "").strip()
        if verb not in _ACTION_SPECS:
            return self._goal_result(ok=False, reason="unknown_action")
        # Only the trusted envelope identifies the planner. A player or admin
        # can still connect to help, even during a stalled-session cooldown.
        if verb == "connect" and planner_session and not self.snapshot.connected:
            delay = self.brain.watch.delay(self.clock())
            if delay:
                return self._goal_result(
                    ok=False,
                    reason="mc_stalled_backoff",
                    artifacts={"not_dispatched": True, "retry_after_seconds": delay},
                )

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
        clean_ticket = {**ticket, **validated.model_dump()}
        clean_ticket.pop("recap_reason", None)
        clean_ticket.pop("exit_reason", None)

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
            # Only the bus envelope supplies origin. Never infer autonomy from intent text.
            self.planner_session = planner_session
            self.session_intent = _sanitize_text(validated.intent, max_tokens=40)[:80]
            if not self.snapshot.connected:
                self._connect_pending = True
            self.brain.note_session_connected()
        elif verb == "chat" and ok and isinstance(validated, ChatArgs):
            self.brain.record_direct_chat(validated.message)
        elif verb == "disconnect" and (ok or not self.snapshot.connected):
            self._connect_pending = False
            self._pending_disconnect_drop = False
            await self.brain.flush_session_recap(reason=recap_reason)
            self.session_intent = ""
            self.planner_session = False
            self.brain.on_disconnect()
            await self.brain.flush_stall_alert()

        if any(k in data for k in _STATUS_SYNC_KEYS):
            await self._apply_status_data(data, clear_connect_intent=(verb != "connect"))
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
        res = await self.dispatch_goal(
            goal_ticket,
            planner_session=params.get("origin") == "planner",
        )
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
