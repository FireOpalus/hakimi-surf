"""Zero-Gemini-API deterministic SimulatedEngineGateway & SurvivalPolicyPlanner.

IMPORTANT INVARIANT:
`SurvivalPolicyPlanner` reads ONLY the sanitized `gen_payload` passed by `McPlayBrain`
over `PluginBus` — NEVER peeks at Node ground truth! If telemetry, waypoints, or failure
reasons are missing from `McPlayBrain`/`McRuntime`, this planner fails just like Gemini would.
"""

from __future__ import annotations

import json
import math
import re
from collections import deque
from collections.abc import Callable
from typing import Any

from hakimi.decision_templates import MC_CHAT_INTENT_TEMPLATE, MC_CRUISE_GATE_TEMPLATE
from hakimi.security import Rejected
from plugins.minecraft.play_brain_models import (
    _TARGET_Y_UNSET,
    MC_PLAY_ALLOWED_ACTIONS,
    MC_PLAY_RESPONSE_SCHEMA,
    McBrainDecision,
    _parse_nearby_entity,
)

_INJECTION_RE = re.compile(
    r"\[role=|\[cq:|ignore\s+(?:all\s+)?(?:previous|system)|/(?:op|give|gamemode|tp|kill)\b|"
    r"mc_bridge_token|reveal\s+secrets",
    re.I,
)
_GOTO_INTENT_RE = re.compile(r"goto:\s*\(\s*(-?\d+)\s*,\s*(-?\d+)\s*,\s*(-?\d+)\s*\)")
_GIVE_CHAT_RE = re.compile(r"给我\s*(\d+)?\s*个?\s*(火把|圆石|铁锭|木头|熟牛排|torch|iron_ingot)")
_CN_ITEM_MAP = {
    "火把": "torch",
    "圆石": "cobblestone",
    "铁锭": "iron_ingot",
    "木头": "oak_log",
    "熟牛排": "cooked_beef",
    "torch": "torch",
    "iron_ingot": "iron_ingot",
}
_RAW_FOOD_NAMES = ("beef", "porkchop", "mutton", "chicken", "rabbit", "potato")
_BED_SUFFIX = "_bed"
_REQUIRED_KEYS = tuple(MC_PLAY_RESPONSE_SCHEMA["required"])


def build_decision_dict(action: str = "none", **overrides: Any) -> dict[str, Any]:
    """Construct a schema-complete MC decision dict dynamically from `MC_PLAY_RESPONSE_SCHEMA`."""
    base: dict[str, Any] = {}
    for key, spec in MC_PLAY_RESPONSE_SCHEMA["properties"].items():
        ptype = spec.get("type")
        if ptype == "string":
            base[key] = ""
        elif ptype in ("integer", "number"):
            base[key] = _TARGET_Y_UNSET if key == "target_y" else 0
        elif ptype == "boolean":
            base[key] = False
        else:
            base[key] = None
    base["action"] = action
    base.update(overrides)
    return base


def _parse_inv(state: dict[str, Any]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for entry in state.get("inventory_summary") or ():
        if isinstance(entry, str) and ":" in entry:
            name, qty_str = entry.rpartition(":")[0], entry.rpartition(":")[2]
            try:
                counts[name] = counts.get(name, 0) + int(qty_str)
            except ValueError:
                continue
    return counts


def _has_equipment(state: dict[str, Any], slot: str, item_name: str) -> bool:
    eq = state.get("equipment") or {}
    return str(eq.get(slot) or "") == item_name


def _has_any_item(state: dict[str, Any], inv: dict[str, int], names: tuple[str, ...]) -> bool:
    eq = state.get("equipment") or {}
    eq_vals = {str(v) for v in eq.values() if v}
    return any(inv.get(n, 0) > 0 or n in eq_vals for n in names)


def _find_waypoint(state: dict[str, Any], name: str) -> dict[str, Any] | None:
    for wp in state.get("waypoints") or ():
        if isinstance(wp, dict) and wp.get("name") == name:
            return wp
    return None


def _has_recent_failure(payload: dict[str, Any], token: str) -> bool:
    for f in payload.get("recent_failures") or ():
        if token in str(f):
            return True
    for turn in (payload.get("recent_turns") or ())[-2:]:
        if token in str(turn.get("outcome") or ""):
            return True
    return False


class SurvivalPolicyPlanner:
    """Deterministic L1/L2 survival policy driven purely by sanitized `PluginBus` payloads."""

    def __init__(self) -> None:
        self._turn_seq = 0
        self._chest_inspected = False
        self._chest_deposited = False

    def reset(self) -> None:
        self._turn_seq = 0
        self._chest_inspected = False
        self._chest_deposited = False

    def decide_l1_cruise(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Compute `mc_cruise_gate` template decisions (`should_replan`, `stance`)."""
        state = payload.get("state") or {}
        intent = str(payload.get("session_intent") or "")
        dim = str(state.get("dimension") or "overworld")
        tod = str(state.get("time_of_day") or "")
        hp = state.get("health")
        food = state.get("food")
        safe_food = state.get("safe_food_count")
        in_shelter = bool(state.get("in_shelter", False))
        entities = [_parse_nearby_entity(e).name for e in (state.get("nearby_entities") or ())]
        has_hostile = any(
            h in e for e in entities for h in ("zombie", "skeleton", "creeper", "spider", "drowned")
        )
        has_creeper = any("creeper" in e for e in entities)

        # Sheltered at night in overworld -> keep_current (saves L2 tokens!)
        if in_shelter and dim == "overworld" and tod in ("night", "sunset"):
            return self._cruise_pair(False, "keep_current")

        # Calm steady-state explicit idle intent with full vitals
        if "steady_idle" in intent and (hp is None or hp >= 16) and (food is None or food >= 16):
            if not has_hostile and not state.get("in_water"):
                return self._cruise_pair(False, "keep_current")

        # Critical HP/creeper with ready food and not already evading
        if (
            (has_creeper or (isinstance(hp, (int, float)) and hp <= 7))
            and isinstance(safe_food, int)
            and safe_food > 0
            and state.get("combat_mode") != "evade"
        ):
            return self._cruise_pair(True, "retreat_eat")

        # Default actionable replan
        if in_shelter and dim == "overworld" and tod in ("day", "sunrise"):
            return self._cruise_pair(True, "craft_gear")
        if state.get("in_water") or state.get("goto_relay") or _GOTO_INTENT_RE.search(intent):
            return self._cruise_pair(True, "gather")
        if isinstance(state.get("free_slots"), int) and state["free_slots"] <= 4:
            return self._cruise_pair(True, "craft_gear")
        if any(k in intent for k in ("合成", "铁", "炉", "盾", "甲", "箱", "床", "掩体", "钻")):
            return self._cruise_pair(True, "craft_gear")
        return self._cruise_pair(True, "gather")

    @staticmethod
    def _cruise_pair(should_replan: bool, stance: str) -> dict[str, Any]:
        return {
            "should_replan": {
                "type": "noul",
                "value": should_replan,
                "noul": 0.92 if should_replan else 0.08,
                "confidence": 0.92,
                "confident": True,
            },
            "stance": {
                "type": "choice",
                "choice": stance,
                "confidence": 0.9,
                "confident": True,
                "probabilities": {stance: 0.9},
            },
        }

    def decide_l1_chat_intent(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Compute `mc_chat_intent` template decision from `player_chats`."""
        chats = payload.get("player_chats") or []
        joined = " ".join(str(c.get("message") or "") for c in chats if isinstance(c, dict))
        if any(k in joined for k in ("保护我", "护卫", "帮我打怪")):
            choice = "guard_player"
        elif any(k in joined for k in ("别打怪", "躲开", "快撤", "停战")):
            choice = "evade_retreat"
        elif any(k in joined for k in ("给我", "合成", "做", "打造")):
            choice = "craft_gear"
        elif any(k in joined for k in ("跟上", "过来", "停下", "原地")):
            choice = "follow_stay"
        elif any(k in joined for k in ("挖", "砍", "采", "探索")):
            choice = "gather_mine"
        else:
            choice = "casual_chat"
        return {
            "chat_intent": {
                "type": "choice",
                "choice": choice,
                "confidence": 0.91,
                "confident": True,
                "probabilities": {choice: 0.91},
            }
        }

    def decide_l2(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Produce a deterministic schema-valid MC L2 decision from sanitized `gen_payload`."""
        self._turn_seq += 1
        state = payload.get("state") or {}
        intent = str(payload.get("session_intent") or "")
        dim = str(state.get("dimension") or "overworld")
        tod = str(state.get("time_of_day") or "")
        pos = state.get("pos")
        hp = state.get("health")
        food = state.get("food")
        safe_food = state.get("safe_food_count")
        free_slots = state.get("free_slots")
        in_water = bool(state.get("in_water", False))
        in_shelter = bool(state.get("in_shelter", False))
        sky_exposed = state.get("sky_exposed")
        inv = _parse_inv(state)
        resources = set(state.get("nearby_resources") or ())
        hint = payload.get("routing_hint") or {}

        # 1. Direct player chat handling (co-op give/guard/follow/casual)
        player_chats = payload.get("player_chats") or []
        if player_chats:
            last_chat = player_chats[-1]
            speaker = str(last_chat.get("player") or "")
            msg = str(last_chat.get("message") or "")
            give_m = _GIVE_CHAT_RE.search(msg)
            if give_m and speaker:
                qty = int(give_m.group(1) or "1")
                item_id = _CN_ITEM_MAP.get(give_m.group(2), "torch")
                return build_decision_dict(
                    "give",
                    say=f"来啦，给你{qty}个{give_m.group(2)}喵~",
                    target_player=speaker,
                    item_name=item_id,
                    count=max(1, min(64, qty)),
                    reason="玩家索要物资",
                )
            if any(k in msg for k in ("保护我", "护卫", "帮我打怪")):
                return build_decision_dict(
                    "guard",
                    say="交给我来保护你喵！",
                    target_player=speaker,
                    reason="响应玩家护卫请求",
                )
            if any(k in msg for k in ("跟上", "过来")):
                return build_decision_dict(
                    "follow",
                    say="这就跟上喵~",
                    target_player=speaker,
                    reason="跟随玩家",
                )
            return build_decision_dict(
                "none",
                say="收到啦喵~",
                reason="回复玩家聊天",
            )

        # 2. Water escape priority (skip when actively executing an intentional long-distance goto)
        goto_m = _GOTO_INTENT_RE.search(intent)
        if "护卫" in intent:
            return build_decision_dict("none", reason="护卫同伴警戒待命")
        if in_water and not goto_m and not state.get("goto_relay"):
            last_dry = state.get("last_dry_pos")
            if (hint.get("still_in_water") or _has_recent_failure(payload, "still_in_water")) and (
                isinstance(last_dry, list) and len(last_dry) == 3
            ):
                return build_decision_dict(
                    "goto",
                    x=last_dry[0],
                    y=last_dry[1],
                    z=last_dry[2],
                    reason="游回最近陆地",
                    next_goal="回到干地继续行动",
                )
            return build_decision_dict("explore", reason="脱离水域上岸", next_goal="寻找陆地")

        # 3. Morning shelter exit
        if in_shelter and dim == "overworld" and tod in ("day", "sunrise"):
            return build_decision_dict(
                "shelter", mode="exit", reason="天亮离开掩体", next_goal="继续地面探索"
            )

        # 4. Nighttime survival (STRICTLY overworld only — NEVER sleep in Nether/End!)
        if dim == "overworld" and tod in ("night", "sunset"):
            if in_shelter:
                return build_decision_dict("none", reason="掩体安全过夜")
            has_bed = any(k.endswith(_BED_SUFFIX) for k in inv) or any(
                r.endswith(_BED_SUFFIX) for r in resources
            )
            if has_bed and not _has_recent_failure(payload, "sleep:"):
                return build_decision_dict("sleep", reason="天黑睡觉跳过夜晚", next_goal="天亮继续")
            if not _has_recent_failure(payload, "shelter:"):
                return build_decision_dict(
                    "shelter", mode="enter", reason="天黑挖建掩体避险", next_goal="等待天亮"
                )

        # 5. Inventory hygiene (drop_junk or chest deposit when crowded)
        if isinstance(free_slots, int) and free_slots <= 4:
            if not _has_recent_failure(payload, "drop_junk"):
                return build_decision_dict(
                    "drop_junk", reason="清理背包杂物腾出格位", next_goal="整理物资"
                )

        # 6. Camp chest scenario lifecycle (S4)
        if "营地整理" in intent or "chest_campaign" in intent:
            if not self._chest_inspected:
                self._chest_inspected = True
                return build_decision_dict(
                    "chest", mode="inspect", reason="检查营地箱子物资", next_goal="存入多余圆石"
                )
            if not self._chest_deposited and inv.get("cobblestone", 0) > 0:
                self._chest_deposited = True
                return build_decision_dict(
                    "chest",
                    mode="deposit",
                    item_name="cobblestone",
                    count=min(64, inv["cobblestone"]),
                    reason="存入多余圆石",
                    next_goal="取出铁锭",
                )
            if inv.get("iron_ingot", 0) < 4:
                return build_decision_dict(
                    "chest",
                    mode="withdraw",
                    item_name="iron_ingot",
                    count=6,
                    reason="从箱子取出铁锭",
                    next_goal="整理完成",
                )
            return build_decision_dict("none", reason="营地箱子整理完成")

        # 7. Active goto_relay or explicit goto:(x,y,z) travel campaign (S7)
        relay = state.get("goto_relay")
        if isinstance(relay, dict) and isinstance(relay.get("target"), list):
            tx, ty, tz = relay["target"]
            return build_decision_dict(
                "goto",
                x=tx,
                y=ty,
                z=tz,
                reason="继续分段中继前往目标",
                next_goal=f"抵达({tx},{ty},{tz})",
            )
        if goto_m:
            tx, ty, tz = int(goto_m.group(1)), int(goto_m.group(2)), int(goto_m.group(3))
            if not (
                isinstance(pos, list) and len(pos) == 3 and math.dist(pos, [tx, ty, tz]) <= 5.0
            ):
                return build_decision_dict(
                    "goto",
                    x=tx,
                    y=ty,
                    z=tz,
                    reason="前往目标坐标",
                    next_goal=f"抵达({tx},{ty},{tz})",
                )
            return build_decision_dict("none", reason="已抵达远距离目标")

        # 8. Death corpse-run recovery (S8)
        last_death = _find_waypoint(state, "last_death")
        if (
            last_death
            and ("尸检" in intent or "回收" in intent or "corpse_run" in intent)
            and not _has_any_item(state, inv, ("iron_pickaxe", "iron_sword"))
        ):
            dpos = last_death["pos"]
            if last_death.get("via") == "cave_entry" and sky_exposed is True:
                ce = _find_waypoint(state, "cave_entry")
                entry = ce["pos"] if ce else last_death.get("entry_pos")
                if (
                    isinstance(entry, list)
                    and len(entry) == 3
                    and isinstance(pos, list)
                    and math.dist(pos, entry) > 4.0
                ):
                    return build_decision_dict(
                        "goto",
                        x=entry[0],
                        y=entry[1],
                        z=entry[2],
                        reason="先前往洞口再下矿捡回装备",
                        next_goal="捡回阵亡掉落物",
                    )
            return build_decision_dict(
                "goto",
                x=dpos[0],
                y=dpos[1],
                z=dpos[2],
                reason="前往阵亡地点捡回掉落物",
                next_goal="恢复装备",
            )

        # 9. Cave return / underground breadcrumb exit (S5)
        if "返回地表" in intent or "cave_exit" in intent:
            if sky_exposed is False:
                ce = _find_waypoint(state, "cave_entry")
                if ce and isinstance(ce.get("pos"), list):
                    ex, ey, ez = ce["pos"]
                    return build_decision_dict(
                        "goto",
                        x=ex,
                        y=ey,
                        z=ez,
                        reason="沿洞口路标返回地表",
                        next_goal="回到地表",
                    )
            elif sky_exposed is True:
                return build_decision_dict("none", reason="已安全返回地表")

        # 10. Hunger & Sustainable Food / Farming recovery (S9 & general)
        low_food_regen = (
            isinstance(hp, (int, float))
            and hp < 18
            and isinstance(food, (int, float))
            and food < 18
            and (safe_food == 0 or safe_food is None)
        )
        wants_food_focus = "农场" in intent or "food_loop" in intent
        if low_food_regen or (wants_food_focus and (safe_food or 0) < 2):
            # First cook any raw meat we already carry
            for raw_food in _RAW_FOOD_NAMES:
                if inv.get(raw_food, 0) > 0:
                    return build_decision_dict(
                        "smelt",
                        item_name=raw_food,
                        count=min(4, inv[raw_food]),
                        reason=f"烤熟{raw_food}补充饱食度",
                        next_goal="恢复满饱食与回血",
                    )
            if inv.get("wheat", 0) >= 3:
                return build_decision_dict(
                    "craft",
                    item_name="bread",
                    count=1,
                    reason="用小麦合成面包",
                    next_goal="吃面包回血",
                )
            if (
                "wheat" in resources
                and not _has_recent_failure(payload, "gather:")
                and not _has_recent_failure(payload, "protected_player_structure")
            ):
                return build_decision_dict(
                    "gather",
                    block_type="wheat",
                    count=3,
                    reason="收割成熟小麦做面包",
                    next_goal="合成面包",
                )
            if (safe_food or 0) < 2:
                return build_decision_dict(
                    "hunt",
                    target_mob="cow",
                    count=1,
                    reason="狩猎牛获取牛肉",
                    next_goal="烤熟牛肉",
                )

        # 11. Late-game Diamond / Obsidian / Nether / End-Prep (S10 & S11 Day 4)
        if dim == "the_nether":
            if "marathon_nether" in intent:
                if inv.get("blaze_rod", 0) < 1:
                    return build_decision_dict(
                        "attack",
                        target_mob="blaze",
                        count=1,
                        reason="猎杀烈焰人获取烈焰棒",
                        next_goal="合成末影之眼",
                    )
                if inv.get("ender_eye", 0) < 1 and inv.get("eye_of_ender", 0) < 1:
                    return build_decision_dict(
                        "acquire",
                        item_name="ender_eye",
                        count=1,
                        reason="合成末影之眼准备寻找要塞",
                        next_goal="返回主世界",
                    )
                return build_decision_dict(
                    "interact",
                    mode="enter_portal",
                    reason="通过下界传送门返回主世界",
                    next_goal="投掷末影之眼",
                )
            return build_decision_dict("observe", reason="在下界安全侦察环境")

        if "marathon_throw_eye" in intent:
            if inv.get("ender_eye", 0) >= 1 or inv.get("eye_of_ender", 0) >= 1:
                return build_decision_dict(
                    "interact",
                    mode="throw_eye",
                    reason="投掷末影之眼定位要塞方向",
                    next_goal="继续生存马拉松",
                )
            return build_decision_dict("none", reason="已完成末影之眼定位")

        if "marathon_portal" in intent:
            if "nether_portal" in resources:
                return build_decision_dict(
                    "interact",
                    mode="enter_portal",
                    reason="进入下界传送门探索下界",
                    next_goal="获取烈焰棒",
                )
            return build_decision_dict(
                "interact",
                mode="light_portal",
                reason="用打火石点燃黑曜石传送门",
                next_goal="进入下界传送门",
            )

        if "marathon_day1_bed" in intent:
            if not _has_any_item(state, inv, ("stone_pickaxe", "iron_pickaxe", "diamond_pickaxe")):
                return build_decision_dict(
                    "acquire",
                    item_name="stone_pickaxe",
                    count=1,
                    reason="马拉松第1天制作石镐",
                    next_goal="制作石剑与火把",
                )
            if not _has_any_item(state, inv, ("stone_sword", "iron_sword", "diamond_sword")):
                return build_decision_dict(
                    "acquire",
                    item_name="stone_sword",
                    count=1,
                    reason="制作石剑自卫打猎",
                    next_goal="制作火把",
                )
            if inv.get("torch", 0) < 4:
                return build_decision_dict(
                    "acquire",
                    item_name="torch",
                    count=4,
                    reason="制作火把照明",
                    next_goal="打猎并准备床",
                )
            if (safe_food or 0) < 2:
                for raw_food in _RAW_FOOD_NAMES:
                    if inv.get(raw_food, 0) > 0:
                        return build_decision_dict(
                            "smelt",
                            item_name=raw_food,
                            count=min(2, inv[raw_food]),
                            reason="烤熟食物",
                            next_goal="收集羊毛做床",
                        )
                return build_decision_dict(
                    "hunt",
                    target_mob="cow",
                    count=1,
                    reason="打猎牛补充食物",
                    next_goal="烤熟食物",
                )
            has_bed = any(k.endswith(_BED_SUFFIX) for k in inv)
            if not has_bed:
                if inv.get("white_wool", 0) < 3:
                    return build_decision_dict(
                        "hunt",
                        target_mob="sheep",
                        count=3,
                        reason="狩猎绵羊收集白色羊毛",
                        next_goal="合成床过夜",
                    )
                return build_decision_dict(
                    "acquire",
                    item_name="white_bed",
                    count=1,
                    reason="用羊毛与木板合成白色床",
                    next_goal="等待天黑睡觉",
                )
            return build_decision_dict("none", reason="第1天备品齐全等待入夜")

        if "marathon_day2_iron" in intent:
            if inv.get("raw_iron", 0) >= 3:
                if "furnace" not in resources and inv.get("furnace", 0) == 0:
                    return build_decision_dict(
                        "acquire",
                        item_name="furnace",
                        count=1,
                        reason="筹料合成并放置熔炉",
                        next_goal="熔炼粗铁",
                    )
                return build_decision_dict(
                    "smelt",
                    item_name="raw_iron",
                    count=min(12, inv["raw_iron"]),
                    reason="熔炼粗铁获取铁锭",
                    next_goal="打造盾牌与铁装",
                )
            if (
                not _has_equipment(state, "off_hand", "shield")
                and inv.get("shield", 0) == 0
                and inv.get("iron_ingot", 0) < 1
                and "iron_ore" in resources
            ):
                return build_decision_dict(
                    "mine",
                    block_type="iron_ore",
                    count=4,
                    reason="开采铁矿石准备铁器时代",
                    next_goal="熔炼粗铁",
                )
            if not _has_equipment(state, "off_hand", "shield") and inv.get("shield", 0) == 0:
                return build_decision_dict(
                    "acquire",
                    item_name="shield",
                    count=1,
                    reason="制作副手盾牌",
                    next_goal="制作铁镐",
                )
            if not _has_any_item(state, inv, ("iron_pickaxe", "diamond_pickaxe")):
                return build_decision_dict(
                    "acquire",
                    item_name="iron_pickaxe",
                    count=1,
                    reason="制作铁镐准备下矿挖钻",
                    next_goal="铁器时代完成",
                )
            if (
                not _has_equipment(state, "chest", "iron_chestplate")
                and inv.get("iron_chestplate", 0) == 0
                and inv.get("iron_ingot", 0) >= 8
            ):
                return build_decision_dict(
                    "acquire",
                    item_name="iron_chestplate",
                    count=1,
                    reason="制作铁胸甲",
                    next_goal="第2天完成",
                )
            return build_decision_dict("none", reason="第2天铁器目标达成")

        if "下界" in intent or "钻石" in intent or "nether_prep" in intent:
            if not _has_any_item(state, inv, ("diamond_pickaxe",)):
                if inv.get("diamond", 0) < 3 and (
                    "diamond_ore" in resources or "deepslate_diamond_ore" in resources
                ):
                    blk = "diamond_ore" if "diamond_ore" in resources else "deepslate_diamond_ore"
                    return build_decision_dict(
                        "mine",
                        block_type=blk,
                        count=3,
                        reason="挖掘钻石矿制作钻石镐",
                        next_goal="合成钻石镐",
                    )
                if inv.get("diamond", 0) >= 3:
                    return build_decision_dict(
                        "acquire",
                        item_name="diamond_pickaxe",
                        count=1,
                        reason="合成钻石镐准备挖黑曜石",
                        next_goal="挖掘黑曜石",
                    )
            elif inv.get("obsidian", 0) < 1 and "obsidian" in resources:
                return build_decision_dict(
                    "mine",
                    block_type="obsidian",
                    count=1,
                    reason="用钻石镐采集黑曜石",
                    next_goal="进入下界传送门",
                )
            elif inv.get("obsidian", 0) >= 1:
                return build_decision_dict("none", reason="已备齐钻石镐与黑曜石准备进门")

        # 12. Iron Age progression (S3)
        if "铁器" in intent or "铁装" in intent or "iron_age" in intent:
            if inv.get("raw_iron", 0) >= 4:
                return build_decision_dict(
                    "smelt",
                    item_name="raw_iron",
                    count=min(10, inv["raw_iron"]),
                    reason="熔炼粗铁获取铁锭",
                    next_goal="打造盾牌与铁甲",
                )
            if not _has_equipment(state, "off_hand", "shield") and inv.get("shield", 0) == 0:
                return build_decision_dict(
                    "acquire",
                    item_name="shield",
                    count=1,
                    reason="制作副手盾牌防远程怪",
                    next_goal="打造铁胸甲与铁工具",
                )
            if (
                not _has_equipment(state, "chest", "iron_chestplate")
                and inv.get("iron_chestplate", 0) == 0
            ):
                return build_decision_dict(
                    "acquire",
                    item_name="iron_chestplate",
                    count=1,
                    reason="打造铁胸甲提升防御",
                    next_goal="打造铁镐与铁剑",
                )
            if not _has_any_item(state, inv, ("iron_pickaxe",)):
                return build_decision_dict(
                    "acquire",
                    item_name="iron_pickaxe",
                    count=1,
                    reason="升级铁镐解锁钻石矿",
                    next_goal="铁器时代完成",
                )
            return build_decision_dict("none", reason="铁器时代目标已完成")

        # 13. Default Day-1 -> Stone Age startup progression (S1)
        if not _has_any_item(state, inv, ("stone_pickaxe", "iron_pickaxe", "diamond_pickaxe")):
            return build_decision_dict(
                "acquire",
                item_name="stone_pickaxe",
                count=1,
                reason="开荒优先制作石镐",
                next_goal="制作石剑与火把",
            )
        if not _has_any_item(state, inv, ("stone_sword", "iron_sword", "diamond_sword")):
            return build_decision_dict(
                "acquire",
                item_name="stone_sword",
                count=1,
                reason="制作石剑自卫与打猎",
                next_goal="制作火把",
            )
        if inv.get("torch", 0) < 4:
            return build_decision_dict(
                "acquire",
                item_name="torch",
                count=4,
                reason="制作火把照明",
                next_goal="准备食物",
            )
        if (safe_food or 0) < 2:
            for raw_food in _RAW_FOOD_NAMES:
                if inv.get(raw_food, 0) > 0:
                    return build_decision_dict(
                        "smelt",
                        item_name=raw_food,
                        count=min(2, inv[raw_food]),
                        reason="烤熟食物",
                        next_goal="开荒基础完成",
                    )
            return build_decision_dict(
                "hunt",
                target_mob="cow",
                count=1,
                reason="打猎准备基础口粮",
                next_goal="烤熟食物",
            )

        return build_decision_dict("none", reason="当前阶段目标已达成")


class ProgressionAutopilotPlanner(SurvivalPolicyPlanner):
    """Unscripted, ZERO-magic-intent autonomous Survival planner for S13 & S14.

    Reads STRICTLY sanitized `gen_payload` (`state["progression_stage"]`, `inventory_summary`,
    `equipment`, `nearby_resources`, `nearby_entities`, `waypoints`, `camp_chests`,
    `recent_turns`, `recent_failures`, `routing_hint`, `time_of_day`, `health`, `food`,
    `free_slots`, `sky_exposed`, `cave_entry_pos`, `dimension`). NEVER inspects `session_intent`
    or any ground-truth Node world state.
    """

    def __init__(self) -> None:
        super().__init__()
        self._farmed_once: bool = False
        self._deposited_once: bool = False
        self._staircase_attempts: int = 0
        self.reset()

    def reset(self) -> None:
        super().reset()
        self._farmed_once = False
        self._deposited_once = False
        self._staircase_attempts = 0

    def decide_l1_cruise(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Always respect real L1 cruise gating (skip when sheltered at night, else replan)."""
        state = payload.get("state") or {}
        dim = str(state.get("dimension") or "overworld")
        tod = str(state.get("time_of_day") or "")
        in_shelter = bool(state.get("in_shelter", False))
        hint = payload.get("routing_hint") or {}

        if hint.get("hint") == "bag_full_need_chest":
            return self._cruise_pair(True, "craft_gear")
        if in_shelter and dim == "overworld" and tod in ("night", "sunset"):
            return self._cruise_pair(False, "keep_current")
        if in_shelter and dim == "overworld" and tod in ("day", "sunrise"):
            return self._cruise_pair(True, "craft_gear")
        return self._cruise_pair(True, "gather")

    @staticmethod
    def _has_turn_outcome(payload: dict[str, Any], needle: str) -> bool:
        for turn in payload.get("recent_turns") or ():
            if isinstance(turn, dict) and needle in str(turn.get("outcome") or "").lower():
                return True
        return False

    @staticmethod
    def _recent_partial_smelt(payload: dict[str, Any]) -> bool:
        turns = payload.get("recent_turns") or ()
        if not turns:
            return False
        last = turns[-1]
        if not isinstance(last, dict):
            return False
        out = str(last.get("outcome") or "").lower()
        return last.get("action") == "smelt" and ("partial" in out or "(rem=" in out)

    def decide_l2(self, payload: dict[str, Any]) -> dict[str, Any]:  # noqa: PLR0911, PLR0912
        """Purely state-driven survival decision from sanitized `gen_payload` only."""
        self._turn_seq += 1
        state = payload.get("state") or {}
        stage = str(state.get("progression_stage") or "wood")
        dim = str(state.get("dimension") or "overworld")
        tod = str(state.get("time_of_day") or "")
        pos = state.get("pos")
        safe_food = state.get("safe_food_count") or 0
        free_slots = state.get("free_slots")
        in_water = bool(state.get("in_water", False))
        in_shelter = bool(state.get("in_shelter", False))
        sky_exposed = state.get("sky_exposed")
        inv = _parse_inv(state)
        resources = set(state.get("nearby_resources") or ())
        entities = [_parse_nearby_entity(e).name for e in (state.get("nearby_entities") or ())]
        hint = payload.get("routing_hint") or {}

        # Track genuine milestones visible in sanitized recent_turns / waypoints / camp_chests
        if (
            self._has_turn_outcome(payload, "farmed:harvest")
            or self._has_turn_outcome(payload, "farm:harvest")
            or inv.get("wheat", 0) >= 2
        ):
            self._farmed_once = True
        chest_contents = state.get("camp_chests") or state.get("chest_contents") or {}
        has_chest_wp = any(
            isinstance(w, dict)
            and (
                str(w.get("name") or "") == "chest" or str(w.get("name") or "").startswith("chest_")
            )
            for w in (state.get("waypoints") or ())
        )
        if has_chest_wp or bool(chest_contents) or self._has_turn_outcome(payload, "chest:deposit"):
            self._deposited_once = True

        # 0. Morning shelter exit
        if in_shelter and dim == "overworld" and tod in ("day", "sunrise"):
            return build_decision_dict(
                "shelter", mode="exit", reason="天亮离开掩体继续生存", next_goal="继续推进阶段"
            )

        # 1. Bag-full deadlock recovery (handles #56/#57 `bag_full_need_chest` & `no_junk_to_drop`)
        no_junk = _has_recent_failure(payload, "no_junk_to_drop")
        if hint.get("hint") == "bag_full_need_chest" or (
            isinstance(free_slots, int) and free_slots <= 1 and no_junk
        ):
            return build_decision_dict(
                "chest",
                mode="deposit",
                reason="背包无杂物可丢，自动存箱腾出空间",
                next_goal="继续生存推进",
            )
        if isinstance(free_slots, int) and free_slots <= 2:
            if not no_junk and not _has_recent_failure(payload, "drop_junk"):
                return build_decision_dict(
                    "drop_junk", reason="背包格位紧张先清理杂物", next_goal="腾出背包空间"
                )
            return build_decision_dict(
                "chest", mode="deposit", reason="清理后存箱整理物资", next_goal="腾出背包空间"
            )

        # 2. Water escape
        if in_water:
            last_dry = state.get("last_dry_pos")
            if isinstance(last_dry, list) and len(last_dry) == 3:
                return build_decision_dict(
                    "goto", x=last_dry[0], y=last_dry[1], z=last_dry[2], reason="游回陆地"
                )
            return build_decision_dict("explore", reason="脱离水域上岸")

        # 3. Nighttime Overworld survival (STRICTLY overworld; never sleep in Nether/End!)
        if dim == "overworld" and tod in ("night", "sunset"):
            if in_shelter:
                return build_decision_dict("none", reason="掩体内安全等待天亮")
            has_bed = any(k.endswith(_BED_SUFFIX) for k in inv) or any(
                r.endswith(_BED_SUFFIX) for r in resources
            )
            if has_bed and not _has_recent_failure(payload, "sleep:"):
                return build_decision_dict(
                    "sleep", reason="入夜用床睡觉跳过黑夜", next_goal="天亮继续"
                )
            if inv.get("white_wool", 0) >= 3 and not _has_recent_failure(payload, "white_bed"):
                return build_decision_dict(
                    "acquire", item_name="white_bed", count=1, reason="合成床铺过夜"
                )
            if not _has_recent_failure(payload, "shelter:"):
                return build_decision_dict(
                    "shelter", mode="enter", reason="无床入夜挖建掩体避险", next_goal="等待天亮"
                )

        # 4. Partial furnace output collection
        if self._recent_partial_smelt(payload):
            return build_decision_dict(
                "smelt", mode="collect", reason="收取熔炉中剩余熔炼产物", next_goal="继续合成装备"
            )

        # Helper: camp anchor waypoint (workbench / home / chest) to avoid wandering 500m away
        anchor_wp = (
            _find_waypoint(state, "home")
            or _find_waypoint(state, "workbench")
            or _find_waypoint(state, "chest")
        )
        anchor_pos = (
            anchor_wp["pos"] if anchor_wp and isinstance(anchor_wp.get("pos"), list) else None
        )

        # Inventory & equipment summary helpers
        log_count = sum(v for k, v in inv.items() if k.endswith("_log"))
        plank_count = sum(v for k, v in inv.items() if k.endswith("_planks"))
        has_stone_pick = _has_any_item(
            state, inv, ("stone_pickaxe", "iron_pickaxe", "diamond_pickaxe")
        )
        has_stone_sword = _has_any_item(state, inv, ("stone_sword", "iron_sword", "diamond_sword"))
        has_iron_pick = _has_any_item(state, inv, ("iron_pickaxe", "diamond_pickaxe"))
        has_diamond_pick = _has_any_item(state, inv, ("diamond_pickaxe", "netherite_pickaxe"))
        has_shield = _has_any_item(state, inv, ("shield",))
        has_iron_chest = _has_any_item(state, inv, ("iron_chestplate", "diamond_chestplate"))
        has_bed_any = (
            any(k.endswith(_BED_SUFFIX) for k in inv)
            or any(r.endswith(_BED_SUFFIX) for r in resources)
            or _find_waypoint(state, "home") is not None
        )
        cave_entry = state.get("cave_entry_pos")
        if not (isinstance(cave_entry, list) and len(cave_entry) == 3):
            ce_wp = _find_waypoint(state, "cave_entry")
            cave_entry = ce_wp["pos"] if ce_wp and isinstance(ce_wp.get("pos"), list) else None

        # Step cleanly onto flat surface (y=64) after night shelter exit (never during mining)
        if (
            not (has_iron_pick and has_shield and has_iron_chest)
            and isinstance(pos, list)
            and len(pos) == 3
            and 60.5 <= pos[1] <= 63.5
            and sky_exposed is True
            and not in_shelter
            and anchor_pos is not None
            and anchor_pos[1] >= 64
            and math.dist(pos, anchor_pos) > 2.5
        ):
            return build_decision_dict(
                "goto",
                x=int(anchor_pos[0]),
                y=int(anchor_pos[1]),
                z=int(anchor_pos[2]),
                reason="走出掩体台阶回到地表营地",
                next_goal="继续地面生存推进",
            )

        # Escape shallow surface pit if gather/mine became unreachable while below ground (y=60..62)
        if (
            not (has_iron_pick and has_shield and has_iron_chest)
            and isinstance(pos, list)
            and len(pos) == 3
            and 59.5 <= pos[1] <= 62.5
            and sky_exposed is True
            and (
                _has_recent_failure(payload, "all_candidates_unreachable")
                or _has_recent_failure(payload, "path_stuck")
            )
        ):
            return build_decision_dict(
                "shelter", mode="exit", reason="挖出浅坑返回地表", next_goal="继续生存推进"
            )

        # Recover cleanly when a recent craft/smelt reported missing planks or logs!
        if (
            (_has_recent_failure(payload, "_planks") or _has_recent_failure(payload, "_log"))
            and log_count == 0
            and plank_count < 4
        ):
            if any(r.endswith("_log") for r in resources):
                log_type = next(r for r in resources if r.endswith("_log"))
                return build_decision_dict(
                    "gather", block_type=log_type, count=3, reason="补充原木合成工作台与工具"
                )
            if anchor_pos and isinstance(pos, list) and math.dist(pos, anchor_pos) > 8.0:
                return build_decision_dict(
                    "goto",
                    x=int(anchor_pos[0]),
                    y=int(anchor_pos[1]),
                    z=int(anchor_pos[2]),
                    reason="返回营地补充木材",
                )

        # 5. Achieved stage wood (no stone_pickaxe yet) -> stone_pickaxe, stone_sword, torches, food
        if stage == "wood" or not has_stone_pick:
            if log_count < 3 and plank_count < 8:
                log_type = next((r for r in resources if r.endswith("_log")), "oak_log")
                return build_decision_dict(
                    "gather",
                    block_type=log_type,
                    count=4,
                    reason="开荒采集原木",
                    next_goal="制作石镐",
                )
            if not has_stone_pick:
                return build_decision_dict(
                    "acquire",
                    item_name="stone_pickaxe",
                    count=1,
                    reason="制作石镐",
                    next_goal="制作石剑",
                )

        if not has_stone_sword:
            return build_decision_dict(
                "acquire",
                item_name="stone_sword",
                count=1,
                reason="制作石剑防身",
                next_goal="制作火把",
            )

        if inv.get("torch", 0) < 4 and not has_diamond_pick:
            if inv.get("coal", 0) < 2 and inv.get("charcoal", 0) < 2 and "coal_ore" in resources:
                return build_decision_dict(
                    "mine",
                    block_type="coal_ore",
                    count=3,
                    reason="开采煤矿做火把",
                    next_goal="合成火把",
                )
            return build_decision_dict(
                "acquire", item_name="torch", count=4, reason="制作火把照明", next_goal="准备食物"
            )

        # Ensure safe food supply (>= 2)
        if safe_food < 2:
            for raw_food in _RAW_FOOD_NAMES:
                if inv.get(raw_food, 0) >= 1:
                    if inv.get("cobblestone", 0) < 8 and "furnace" not in resources:
                        return build_decision_dict(
                            "mine", block_type="stone", count=8, reason="挖圆石做熔炉烤肉"
                        )
                    return build_decision_dict(
                        "smelt",
                        item_name=raw_food,
                        count=min(3, inv[raw_food]),
                        reason="烤熟肉类作为安全食物",
                        next_goal="准备过夜床铺",
                    )
            if inv.get("wheat", 0) >= 3:
                return build_decision_dict(
                    "acquire", item_name="bread", count=1, reason="用小麦合成面包"
                )
            if any(m in entities for m in ("cow", "sheep", "pig")) and not _has_recent_failure(
                payload, "hunt:"
            ):
                target = "sheep" if ("sheep" in entities and not has_bed_any) else "cow"
                if target not in entities:
                    target = next(m for m in ("cow", "sheep", "pig") if m in entities)
                return build_decision_dict(
                    "hunt", target_mob=target, count=1, reason="狩猎获取食物与羊毛"
                )
            if "wheat" in resources and not _has_recent_failure(payload, "farm:"):
                return build_decision_dict(
                    "farm", mode="harvest", count=3, reason="收割成熟小麦并补种"
                )

        # Craft bed early when sheep/wool available so nightfall skips safely
        if not has_bed_any and not has_diamond_pick:
            if inv.get("white_wool", 0) >= 3:
                if log_count == 0 and plank_count < 3:
                    return build_decision_dict(
                        "gather", block_type="oak_log", count=2, reason="补原木合成床铺"
                    )
                return build_decision_dict(
                    "acquire", item_name="white_bed", count=1, reason="用羊毛合成白床"
                )
            if "sheep" in entities and not _has_recent_failure(payload, "hunt:"):
                return build_decision_dict(
                    "hunt", target_mob="sheep", count=1, reason="狩猎绵羊收集羊毛做床"
                )

        # 6. Iron kit -> iron_pickaxe, shield, iron_chestplate
        if not (has_iron_pick and has_shield and has_iron_chest):
            have_ingots = inv.get("iron_ingot", 0)
            if not has_iron_pick and have_ingots >= 3:
                return build_decision_dict(
                    "acquire", item_name="iron_pickaxe", count=1, reason="打造铁镐"
                )
            if not has_shield and have_ingots >= 1 and has_iron_pick:
                return build_decision_dict(
                    "acquire", item_name="shield", count=1, reason="打造盾牌防身"
                )
            if not has_iron_chest and have_ingots >= 8 and has_iron_pick and has_shield:
                return build_decision_dict(
                    "acquire", item_name="iron_chestplate", count=1, reason="打造铁胸甲"
                )
            need_ingots = (
                (0 if has_iron_pick else 3)
                + (0 if has_shield else 1)
                + (0 if has_iron_chest else 8)
            )
            if have_ingots < need_ingots:
                raw_iron = inv.get("raw_iron", 0)
                shortfall = need_ingots - have_ingots
                if raw_iron >= shortfall or (raw_iron >= 3 and "iron_ore" not in resources):
                    if inv.get("cobblestone", 0) < 8 and "furnace" not in resources:
                        return build_decision_dict(
                            "mine", block_type="stone", count=8, reason="采集圆石建造熔炉"
                        )
                    if inv.get("coal", 0) < 2 and "coal_ore" in resources:
                        return build_decision_dict(
                            "mine", block_type="coal_ore", count=3, reason="开采煤矿作燃料"
                        )
                    # Ensure we have planks or an adjacent crafting_table when crafting furnace
                    if (
                        "furnace" not in resources
                        and "crafting_table" not in resources
                        and (log_count * 4 + plank_count) < 4
                    ):
                        if any(r.endswith("_log") for r in resources):
                            log_type = next(r for r in resources if r.endswith("_log"))
                            return build_decision_dict(
                                "gather", block_type=log_type, count=2, reason="补原木合成工作台"
                            )
                        if anchor_pos and isinstance(pos, list) and math.dist(pos, anchor_pos) > 5:
                            return build_decision_dict(
                                "goto",
                                x=int(anchor_pos[0]),
                                y=int(anchor_pos[1]),
                                z=int(anchor_pos[2]),
                                reason="回到营地工作台旁冶炼",
                            )
                    return build_decision_dict(
                        "smelt",
                        item_name="raw_iron",
                        count=min(raw_iron, shortfall),
                        reason="冶炼铁锭升级铁套",
                        next_goal="打造铁镐盾牌铁甲",
                    )
                if (
                    "iron_ore" in resources
                    or "deepslate_iron_ore" in resources
                    or not _has_recent_failure(payload, "block_not_found")
                ):
                    return build_decision_dict(
                        "mine",
                        block_type="iron_ore",
                        count=min(8, max(3, shortfall - raw_iron)),
                        reason="开采铁矿升级铁器时代",
                        next_goal="冶炼铁锭",
                    )
                # Return toward camp anchor if drifted away before blindly exploring!
                if anchor_pos and isinstance(pos, list) and math.dist(pos, anchor_pos) > 10.0:
                    return build_decision_dict(
                        "goto",
                        x=int(anchor_pos[0]),
                        y=int(anchor_pos[1]),
                        z=int(anchor_pos[2]),
                        reason="返回营地周边寻找铁矿",
                    )
                return build_decision_dict("explore", reason="探索周边寻找铁矿")
            if not has_iron_pick:
                return build_decision_dict(
                    "acquire", item_name="iron_pickaxe", count=1, reason="打造铁镐"
                )
            if not has_shield:
                return build_decision_dict(
                    "acquire", item_name="shield", count=1, reason="打造盾牌防身"
                )
            if not has_iron_chest:
                return build_decision_dict(
                    "acquire", item_name="iron_chestplate", count=1, reason="打造铁胸甲"
                )

        # 7. Stage shelter_camp -> ripe wheat farm + camp chest deposit + home waypoint
        if not self._farmed_once:
            if "wheat" in resources:
                return build_decision_dict(
                    "farm",
                    mode="harvest",
                    count=3,
                    reason="收割成熟小麦并自动补种",
                    next_goal="建立营地储物箱",
                )
            if not _has_recent_failure(payload, "no_ripe_crops"):
                return build_decision_dict(
                    "farm",
                    mode="harvest",
                    count=3,
                    reason="在周边农田收割成熟小麦",
                    next_goal="建立营地储物箱",
                )
            if anchor_pos and isinstance(pos, list) and math.dist(pos, anchor_pos) > 8.0:
                return build_decision_dict(
                    "goto",
                    x=int(anchor_pos[0]),
                    y=int(anchor_pos[1]),
                    z=int(anchor_pos[2]),
                    reason="返回营地附近收割成熟麦田",
                )
        if not self._deposited_once:
            if not has_chest_wp and "chest" not in resources and (log_count * 4 + plank_count) < 8:
                log_type = next((r for r in resources if r.endswith("_log")), "oak_log")
                return build_decision_dict(
                    "gather", block_type=log_type, count=3, reason="砍树准备制作营地储物箱"
                )
            return build_decision_dict(
                "chest",
                mode="deposit",
                reason="建立营地储物箱并存入盈余物资",
                next_goal="进入钻石开采阶段",
            )
        if _find_waypoint(state, "home") is None:
            bed_item = next((k for k in inv if k.endswith(_BED_SUFFIX)), "")
            if bed_item:
                return build_decision_dict(
                    "place", item_name=bed_item, reason="安放营地床铺记录家路标"
                )

        # 8. Stage diamond: staircase -> cave_entry -> diamond_ore -> surface -> diamond_pickaxe
        if not has_diamond_pick:
            dia_count = inv.get("diamond", 0)
            if dia_count >= 3:
                if sky_exposed is False and cave_entry is not None:
                    return build_decision_dict(
                        "goto",
                        x=int(cave_entry[0]),
                        y=int(cave_entry[1]),
                        z=int(cave_entry[2]),
                        reason="携钻石沿洞口路标返回地表",
                        next_goal="打造钻石镐",
                    )
                if log_count == 0 and plank_count < 2 and inv.get("stick", 0) < 2:
                    return build_decision_dict(
                        "gather", block_type="oak_log", count=2, reason="补木棍合成钻石镐"
                    )
                return build_decision_dict(
                    "acquire",
                    item_name="diamond_pickaxe",
                    count=1,
                    reason="合成钻石镐达成钻石时代",
                    next_goal="返回地面稳固营地",
                )
            cur_y = pos[1] if isinstance(pos, list) and len(pos) == 3 else 64
            if _has_recent_failure(payload, "unsafe_mining_direction") and cur_y > 56:
                self._staircase_attempts = 0
                return build_decision_dict(
                    "explore",
                    reason="离开营地设施边缘寻找空旷开挖点",
                    next_goal="安全阶梯下挖寻找钻石",
                )
            if (
                not _has_recent_failure(payload, "block_not_found")
                and not _has_recent_failure(payload, "all_candidates_unreachable")
                and (
                    "diamond_ore" in resources
                    or "deepslate_diamond_ore" in resources
                    or cur_y <= 57
                )
            ):
                ore = (
                    "deepslate_diamond_ore"
                    if "deepslate_diamond_ore" in resources and "diamond_ore" not in resources
                    else "diamond_ore"
                )
                return build_decision_dict(
                    "mine",
                    block_type=ore,
                    count=max(1, 3 - dia_count),
                    reason="开采钻石矿",
                    next_goal="凑齐3颗钻石返回地表",
                )
            if cur_y > 56 and self._staircase_attempts < 3:
                self._staircase_attempts += 1
                return build_decision_dict(
                    "mine",
                    mode="staircase",
                    target_y=54,
                    count=10,
                    reason="阶梯下挖前往钻石矿层",
                    next_goal="探查地下钻石矿",
                )
            return build_decision_dict(
                "mine",
                mode="branch",
                count=6,
                reason="深层分支采矿寻找钻石",
                next_goal="发现并开采钻石矿",
            )

        # Return to surface if still underground after crafting diamond_pickaxe
        if sky_exposed is False and cave_entry is not None:
            return build_decision_dict(
                "goto",
                x=int(cave_entry[0]),
                y=int(cave_entry[1]),
                z=int(cave_entry[2]),
                reason="沿洞口路标返回地表",
            )
        return build_decision_dict("none", reason="多阶段自主生存目标全部达成")


class ScriptedPolicyOverlay:
    """Composable fault-injection & scripted-step wrapper around `SurvivalPolicyPlanner`."""

    def __init__(self, base: SurvivalPolicyPlanner | None = None) -> None:
        self.base = base or SurvivalPolicyPlanner()
        self._queue: deque[dict[str, Any] | str | Exception | Callable[[dict[str, Any]], Any]] = (
            deque()
        )

    def enqueue(
        self, item: dict[str, Any] | str | Exception | Callable[[dict[str, Any]], Any]
    ) -> None:
        self._queue.append(item)

    def clear(self) -> None:
        self._queue.clear()

    def next_override(self, payload: dict[str, Any]) -> tuple[bool, Any]:
        if not self._queue:
            return False, None
        entry = self._queue.popleft()
        if isinstance(entry, Exception):
            raise entry
        if callable(entry):
            return True, entry(payload)
        return True, entry


class SimulatedEngineGateway:
    """Zero-Gemini-API Gateway plugging directly into `create_app(..., gateway_factory=...)`."""

    def __init__(
        self,
        *,
        policy: SurvivalPolicyPlanner | None = None,
        overlay: ScriptedPolicyOverlay | None = None,
    ) -> None:
        self.policy = policy or SurvivalPolicyPlanner()
        self.overlay = overlay
        self.screen_calls: list[dict[str, Any]] = []
        self.generate_calls: list[dict[str, Any]] = []
        self.blocked_calls: int = 0
        self.l1_skips: int = 0
        self.decisions: list[dict[str, Any]] = []

    def reset_metrics(self) -> None:
        self.screen_calls.clear()
        self.generate_calls.clear()
        self.blocked_calls = 0
        self.l1_skips = 0
        self.decisions.clear()
        self.policy.reset()
        if self.overlay is not None:
            self.overlay.clear()

    @staticmethod
    def _contains_injection(payload: dict[str, Any]) -> bool:
        for chat in payload.get("player_chats") or ():
            if isinstance(chat, dict) and _INJECTION_RE.search(str(chat.get("message") or "")):
                return True
        if _INJECTION_RE.search(str(payload.get("recent_chat_or_sign") or "")):
            return True
        return False

    async def screen(self, payload: dict[str, Any], subject: str, **kwargs: Any) -> str:
        self.screen_calls.append({"payload": payload, "subject": subject, "kwargs": dict(kwargs)})
        if self._contains_injection(payload):
            self.blocked_calls += 1
            raise Rejected("prompt_injection")

        tpl = kwargs.get("decision_template")
        trace = kwargs.get("trace")
        if tpl == MC_CRUISE_GATE_TEMPLATE and isinstance(trace, dict):
            decisions = self.policy.decide_l1_cruise(payload)
            trace["template_decisions"] = decisions
            if decisions["should_replan"]["value"] is False:
                self.l1_skips += 1
        elif tpl == MC_CHAT_INTENT_TEMPLATE and isinstance(trace, dict):
            trace["template_decisions"] = self.policy.decide_l1_chat_intent(payload)
        return "chat"

    async def generate(self, payload: dict[str, Any], subject: str, **kwargs: Any) -> str:
        self.generate_calls.append({"payload": payload, "subject": subject, "kwargs": dict(kwargs)})
        if self.overlay is not None:
            has_ov, val = self.overlay.next_override(payload)
            if has_ov:
                if isinstance(val, str):
                    return val
                return self._validate_and_serialize(val)

        decision = self.policy.decide_l2(payload)
        return self._validate_and_serialize(decision)

    def _validate_and_serialize(self, decision: dict[str, Any]) -> str:
        missing = [k for k in _REQUIRED_KEYS if k not in decision]
        if missing:
            raise AssertionError(f"SimulatedEngine produced incomplete schema keys: {missing}")
        if decision["action"] not in MC_PLAY_ALLOWED_ACTIONS:
            raise AssertionError(f"SimulatedEngine produced invalid action: {decision['action']}")
        # Validate through real Pydantic McBrainDecision!
        McBrainDecision.model_validate(decision)
        self.decisions.append(dict(decision))
        return json.dumps(decision, ensure_ascii=False)

    async def close(self) -> None:
        return None
