"""Deterministic, single-step survival controller for an unattended overworld bot."""

from __future__ import annotations

import math
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

from .play_brain_goto import _ActionExecutionResult
from .play_brain_housing import bedroom_target, shared_home, survey_target
from .play_brain_models import (
    _READY_SAFE_FOODS,
    McBrainDecision,
    _parse_nearby_entity,
    normalize_dimension,
    normalize_item_alias,
)
from .play_brain_objectives import CaveExit, Outcome, Position, Stage, goal_key

_FOOD_RESERVE = 4
_CAMP_RADIUS = 8
_COOKED = {
    "beef": "cooked_beef",
    "porkchop": "cooked_porkchop",
    "mutton": "cooked_mutton",
    "chicken": "cooked_chicken",
    "rabbit": "cooked_rabbit",
}
_WILD = {
    "cow": "cooked_beef",
    "pig": "cooked_porkchop",
    "chicken": "cooked_chicken",
    "rabbit": "cooked_rabbit",
    "sheep": "cooked_mutton",
}
_HARVEST = ("carrots", "potatoes", "beetroots", "wheat")
# Match the inexpensive cap materials accepted in shelter_planning.mjs.
_CAP_MATERIALS = frozenset(
    {
        "dirt",
        "coarse_dirt",
        "rooted_dirt",
        "mud",
        "moss_block",
        "granite",
        "diorite",
        "andesite",
        "tuff",
        "sandstone",
        "netherrack",
        "stone",
        "cobblestone",
        "cobbled_deepslate",
        "oak_planks",
        "spruce_planks",
        "birch_planks",
        "jungle_planks",
        "acacia_planks",
        "dark_oak_planks",
        "mangrove_planks",
        "cherry_planks",
    }
)
_IRON_PICKS = {"iron_pickaxe", "diamond_pickaxe", "netherite_pickaxe"}


@dataclass(frozen=True)
class Step:
    phase: Stage
    decision: McBrainDecision
    chest_pos: Position | None = None
    cave_exit: bool = False


def _step(phase: Stage, action: str, why: str, **args: Any) -> Step:
    return Step(phase, McBrainDecision(action=action, reason=why, next_goal=why, **args))


def _get(phase: Stage, item: str, why: str, count: int = 1) -> Step:
    return _step(phase, "acquire", why, item_name=item, count=count)


def _storage(pos: Position, mode: str, item: str, count: int) -> Step:
    reason = "取营地储粮" if mode == "withdraw" else "保留随身口粮，存下多余熟食"
    return Step(
        "food",
        McBrainDecision(
            action="chest", mode=mode, item_name=item, count=count, reason=reason, next_goal=reason
        ),
        chest_pos=pos,
    )


def _go(phase: Stage, pos: Position, why: str) -> Step:
    return _step(phase, "goto", why, x=pos[0], y=pos[1], z=pos[2])


def _visible(snap: Any) -> set[str]:
    return {
        ent.name for raw in snap.nearby_entities if not (ent := _parse_nearby_entity(raw)).blocked
    }


def _has_pick_materials(inv: dict[str, int], *, table: bool = False) -> bool:
    """Only budget items already in the bag. An unseen log or table is not a reserve."""
    wood = sum(n for i, n in inv.items() if i.endswith("_planks"))
    wood += 4 * sum(n for i, n in inv.items() if i.endswith("_log"))
    need = (0 if table or inv.get("crafting_table") else 4) + (0 if inv.get("stick", 0) >= 2 else 2)
    return wood >= need and max(inv.get("cobblestone", 0), inv.get("cobbled_deepslate", 0)) >= 3


class _PlayBrainTasksMixin:
    """Re-evaluate supplies, camp and hazards before every step, including after a restart."""

    def _local_survival_enabled(self, snap: Any) -> bool:
        # A summary alone can hide equipment and cause infinite re-crafting on v2.
        return (
            self.config.survival_tasks
            and snap.connected
            and isinstance(snap.inventory_counts, dict)
            and normalize_dimension(snap.dimension) == "overworld"
            and isinstance(snap.pos, tuple)
            and -64 <= snap.pos[1] <= 320
            and max(abs(snap.pos[0]), abs(snap.pos[2])) <= 30_000_000
            and snap.health is not None
            and snap.health > 0
            and snap.food is not None
            and bool(snap.time_of_day)
            and not snap.nearby_players
            and not snap.guard_target
            and "manual_hold" not in snap.reflex_modes
            and snap.combat_mode == "evade"
            and "跟随" not in snap.activity
        )

    def _has_manual_objective(self) -> bool:
        return bool(self.plugin.session_intent) and not self.plugin.planner_session

    def _needs_early_retreat(self, snap: Any) -> bool:
        if self._has_immediate_hostile(snap):
            return True
        if snap.in_water and any(
            ent.name == "drowned" and not ent.blocked and (ent.dist_m is None or ent.dist_m <= 20)
            for ent in map(_parse_nearby_entity, snap.nearby_entities)
        ):
            return True
        if snap.health > 10 and not self._is_night_time(snap):
            return False
        # Stay strictly inside the agent's 14.0m float retreat margin because
        # perception rounds distances to integers (14m covers up to 14.49m).
        # Do not flee from cave mobs behind walls or neutral endermen.
        return any(
            ent.is_hostile
            and not ent.blocked
            and ent.dist_m is not None
            and ent.dist_m < 14
            and (ent.dy is None or abs(ent.dy) < 4)
            for ent in map(_parse_nearby_entity, snap.nearby_entities)
        )

    def _camp_pos(self, name: str) -> Position | None:
        wp = self._waypoints.get(name)
        if not wp or normalize_dimension(wp.get("dimension")) != "overworld":
            return None
        pos = self._extract_pos_tuple(wp.get("pos"))
        return pos if pos and -64 <= pos[1] <= 320 else None

    def _camp_sites(self, name: str, anchor: Position) -> list[str]:
        return [
            key
            for key in self._waypoints
            if (key == name or (name == "chest" and key.startswith("chest_")))
            and (pos := self._camp_pos(key)) is not None
            and math.dist(pos, anchor) <= _CAMP_RADIUS
        ]

    def _nearest_farm(self, snap: Any, *, productive: bool = False) -> Position | None:
        plots = (self._camp_pos("farm"), self._camp_pos("farm_outpost"))
        return min(
            (
                pos
                for pos in plots
                if pos and (not productive or not self._field_unavailable(snap, pos))
            ),
            key=lambda pos: math.dist(snap.pos, pos),
            default=None,
        )

    def _field_unavailable(self, snap: Any, pos: Position) -> bool:
        if math.dist(snap.pos, pos) <= 10 and snap.ripe_crops is not None:
            return not snap.ripe_crops
        return self._objective.field_empty(pos, self.plugin.clock())

    def _remember_field_scan(self, snap: Any, *, empty: bool) -> None:
        if snap.dimension != "overworld" or not isinstance(snap.pos, tuple):
            return
        plot = self._nearest_farm(snap)
        if not plot or math.dist(snap.pos, plot) > 10:
            return
        if self._objective.check_field(plot, self.plugin.clock(), empty=empty):
            if not empty:
                # New evidence supersedes a prior failed scan of this field.
                self._objective.stalled = [
                    s
                    for s in self._objective.stalled
                    if not (
                        s.dimension == "overworld"
                        and s.key.startswith("farm:harvest:")
                        and math.dist(s.pos, plot) <= 12
                    )
                ]
            self._schedule_progression_save()

    def _dry_field_retry(self, snap: Any, decision: McBrainDecision) -> bool:
        """Apply the same field cooldown to model proposals and automatic relays."""
        if (
            not self._local_survival_enabled(snap)
            or self._has_manual_objective()
            or self._objective.recovering
            or self._is_night_time(snap)
            or snap.in_water
        ):
            return False
        if decision.action == "goto":
            dest = (decision.x, decision.y, decision.z)
            if any(
                (site := self._camp_pos(name)) and math.dist(site, dest) <= 1
                for name in ("home", "camp_bed", "bedroom", "cave_entry")
            ):
                return False
            return any(
                (plot := self._camp_pos(name))
                and math.dist(plot, dest) <= 3
                and self._field_unavailable(snap, plot)
                for name in ("farm", "farm_outpost")
            )
        if decision.action == "farm" and decision.mode == "harvest":
            crop = normalize_item_alias(decision.item_name or decision.block_type)
            return crop in _HARVEST and snap.ripe_crops is not None and crop not in snap.ripe_crops
        if decision.action == "acquire" and decision.item_name in ("bread", "wheat"):
            inv = snap.inventory_counts
            return (
                snap.ripe_crops == []
                and inv.get("wheat", 0) < 3
                and not inv.get("hay_block")
                and "hay_block" not in snap.nearby_resources
                and "wheat" in snap.nearby_resources
            )
        return False

    def _task_steps_for_food(self, snap: Any, *, urgent: bool) -> Iterator[Step]:
        inv = snap.inventory_counts
        ready = sum(inv.get(name, 0) for name in _READY_SAFE_FOODS)
        need = max(0, _FOOD_RESERVE - ready)
        anchor = self._objective.anchor
        if (
            shared_home(self)
            and (camp := self._camp_pos("camp_bed"))
            and math.dist(camp, snap.pos) <= 48
        ):
            anchor = camp
        stores = self._camp_sites("chest", anchor) if anchor else []
        if not need:
            if ready > _FOOD_RESERVE and stores:
                chest = self._camp_pos(stores[0])
                if chest and math.dist(snap.pos, chest) <= _CAMP_RADIUS:
                    kind = max(sorted(_READY_SAFE_FOODS), key=lambda i: inv.get(i, 0))
                    yield _storage(chest, "deposit", kind, min(inv[kind], ready - _FOOD_RESERVE, 8))
            return
        low = snap.health <= 10 or snap.food <= 8
        wheat = inv.get("wheat", 0) + 9 * inv.get("hay_block", 0)
        if wheat >= 3:
            qty = min(need, wheat // 3)
            yield _get("food", "bread", "用随身小麦补充口粮", inv.get("bread", 0) + qty)
        if anchor:
            for name in stores:
                pos = self._camp_pos(name)
                if not pos:
                    continue
                for item in self._camp.chest_contents.get(name, ()):
                    kind, _, count = item.partition(":")
                    if kind not in _READY_SAFE_FOODS or not count.isdecimal() or int(count) <= 0:
                        continue
                    distance = math.dist(snap.pos, pos)
                    if distance <= 4:
                        yield _storage(pos, "withdraw", kind, min(need, int(count)))
                    elif distance <= (12 if low else 48):
                        yield _go("food", pos, "返回储粮箱")
        for raw, cooked in _COOKED.items():
            if inv.get(raw):
                if low and "furnace" not in snap.nearby_resources and "furnace" not in inv:
                    continue
                reserve = (
                    2
                    if stores and not urgent and not self._camp.chest_contents.get(stores[0])
                    else 0
                )
                yield _get(
                    "food",
                    cooked,
                    "烤熟随身食材",
                    inv.get(cooked, 0) + min(need + reserve, inv[raw]),
                )
        if "hay_block" in snap.nearby_resources:
            yield _get("food", "bread", "收集干草制作面包", inv.get("bread", 0) + need)
        harvestable = snap.ripe_crops if snap.ripe_crops is not None else snap.nearby_resources
        for crop in _HARVEST:
            if crop in harvestable:
                yield _step(
                    "food",
                    "farm",
                    "只收割成熟作物并原地补种",
                    mode="harvest",
                    item_name=crop,
                    count=4 if low else 8,
                )
        if "melon" in snap.nearby_resources:
            yield _step("food", "gather", "收集可直接食用的西瓜片", block_type="melon", count=1)
        if (
            low
            and urgent
            and snap.health > 6
            and snap.food > 6
            and snap.sky_exposed is True
            and not self._has_nearby_hostile(snap)
            and ("furnace" in snap.nearby_resources or "furnace" in inv)
        ):
            # No distant pursuit when injured. L0 also excludes animal pens
            # and rechecks the live mob, line of sight and nearby threats.
            nearby = sorted(
                (
                    e
                    for e in map(_parse_nearby_entity, snap.nearby_entities)
                    if e.name in _WILD
                    and not e.blocked
                    and e.dist_m is not None
                    and e.dist_m <= 7
                    and abs(e.dy or 0) < 3
                ),
                key=lambda e: e.dist_m,
            )
            if nearby:
                yield _get("food", _WILD[nearby[0].name], "就近获取一份熟食")
        farm = self._nearest_farm(snap, productive=True)
        farm_dist = math.dist(farm, snap.pos) if farm else math.inf
        if farm and 5 < farm_dist <= (12 if low else 48):
            yield _go("food", farm, "去已知农田补给")
        if not low and not self._has_nearby_hostile(snap):
            visible = _visible(snap)
            for mob, cooked in _WILD.items():
                if mob in visible:
                    yield _get("food", cooked, "就近补充熟食", inv.get(cooked, 0) + min(need, 2))
            # Do not roam indefinitely to top up a partial reserve. An equipped
            # solo bot can start a small plot on a safe bank. Leave a growing
            # field alone, and keep the original camp waypoint on distant trips.
            if (
                not urgent
                and ready
                and (farm_dist <= 5 or farm_dist > 48)
                and snap.sky_exposed is True
                and not any(crop in snap.nearby_resources for crop in _HARVEST)
                and inv.get("wheat_seeds", 0) >= 3
                and any(name.endswith("_hoe") and count for name, count in inv.items())
            ):
                yield _step(
                    "food", "farm", "在水边播种补充口粮", mode="auto", item_name="wheat", count=3
                )
        if urgent and not self._objective.food_walks and snap.ripe_crops is None:
            yield _get("food", "bread", "在附近查找可用粮食", inv.get("bread", 0) + 1)

    def _camp_steps(self, snap: Any, anchor: Position) -> Iterator[Step]:
        inv = snap.inventory_counts
        gear = set(inv) | set(snap.equipment.values())
        near = math.dist(snap.pos, anchor) <= 4
        has_pick = bool(gear & (_IRON_PICKS | {"stone_pickaxe"}))
        has_sword = bool(gear & {"stone_sword", "iron_sword", "diamond_sword", "netherite_sword"})
        home = self._camp_pos("home")
        bed = next((i for i in inv if i.endswith("_bed")), "")
        saw_sheep = "sheep" in _visible(snap)
        enough_wool = any(n >= 3 and i.endswith("_wool") for i, n in inv.items())

        def install(item: str, why: str) -> Step:
            if item not in inv:
                return _get("camp", item, why)
            if not near:
                return _go("camp", anchor, "把营地设施带回同一地点")
            return _step("camp", "place", why, item_name=item)

        # A logging trip can leave the table outside the client's search radius.
        # Return to the last dry approach rather than looking for another log
        # just to build a duplicate table or walking to a buried station.
        origin = self._objective.tool_origin
        table_near = "crafting_table" in snap.nearby_resources
        if (
            not has_pick
            and not table_near
            and origin
            and 5 < math.dist(snap.pos, origin) <= 64
            and _has_pick_materials(inv, table=True)
            and not _has_pick_materials(inv)
        ):
            yield _go("tools", origin, "带着木料返回刚才的工作台")
        borrowed = bool(shared_home(self))
        if not borrowed and not self._camp_sites("workbench", anchor) and not table_near:
            yield install("crafting_table", "在营地安放工作台")
        if not has_pick:
            yield _get("tools", "stone_pickaxe", "取得石镐")
        if not has_sword:
            yield _get("tools", "stone_sword", "准备防身武器")
        if inv.get("torch", 0) < 4:
            yield _get("tools", "torch", "备好照明", 4)
        if not home and (bed or enough_wool or saw_sheep):
            if bed:
                yield install(bed, "在营地固定床位")
            else:
                yield _get("camp", "bed", "备齐同色羊毛制作床")
        if not borrowed and not self._camp_sites("chest", anchor):
            yield install("chest", "在营地安放储物箱")
        if not borrowed and has_pick and not self._camp_sites("furnace", anchor):
            yield install("furnace", "在营地安放熔炉")
        yield from self._task_steps_for_food(snap, urgent=False)
        if not has_pick or (snap.safe_food_count or 0) < _FOOD_RESERVE:
            return
        iron_need = (
            3
            if not gear & _IRON_PICKS
            else 1
            if "shield" not in gear
            else 8
            if not gear & {"iron_chestplate", "diamond_chestplate", "netherite_chestplate"}
            else 0
        )
        if (
            iron_need > 0
            and inv.get("raw_iron", 0) + inv.get("iron_ingot", 0) >= iron_need
            and self._camp_sites("furnace", anchor)
            and self._camp_sites("workbench", anchor)
            and 4 < math.dist(snap.pos, anchor) <= 64
        ):
            yield _go("iron", anchor, "带着铁矿返回营地熔炉冶炼")
        if not gear & _IRON_PICKS:
            yield _get("iron", "iron_pickaxe", "采集并熔炼铁矿制作铁镐")
        if "shield" not in gear:
            yield _get("iron", "shield", "备好盾牌")
        if not gear & {"iron_chestplate", "diamond_chestplate", "netherite_chestplate"}:
            yield _get("iron", "iron_chestplate", "制作铁胸甲")

    def _prepare_mining(self, snap: Any, decision: McBrainDecision) -> McBrainDecision:
        """Before an autonomous descent, budget the next cut AND an upward staircase."""
        y = math.floor(snap.pos[1])
        stairs = decision.action == "mine" and decision.mode == "staircase"
        if stairs and decision.target_y > y:
            return decision
        # An omitted or unrelated mode falls back to vein in the dispatcher.
        # The walk to the ore and collection of its drops can both lose height.
        vein = not stairs and (decision.action != "mine" or decision.mode != "branch")
        inv = snap.inventory_counts
        steps = min(decision.count or 1, 8) if vein else min(decision.count or 6, 16)
        depth = max(0, (snap.cave_entry_pos[1] if snap.cave_entry_pos else 63) - y)
        if stairs or vein:
            depth += steps
        picks = sum(n for i, n in inv.items() if i.endswith("_pickaxe"))
        if picks and snap.pickaxe_uses is None:
            return _step("recover", "stay", "无法确认返程镐耐久，暂停下矿").decision
        if (
            not picks
            or (snap.pickaxe_uses or 0) <= 3 * steps + max(24, 3 * depth + 6)
            or (picks < 2 and not _has_pick_materials(inv))
        ):
            if self._is_underground_overworld(snap) and not _has_pick_materials(
                inv, table="crafting_table" in snap.nearby_resources
            ):
                return _step("recover", "stay", "缺少返程工具，暂停向深处挖掘").decision
            return _get(
                "tools", "stone_pickaxe", "下矿前留足返程镐", inv.get("stone_pickaxe", 0) + 1
            ).decision
        if (snap.safe_food_count or 0) < _FOOD_RESERVE:
            return _get("food", "bread", "下矿前先备好口粮", inv.get("bread", 0) + 1).decision
        if inv.get("torch", 0) < 4:
            return _get("tools", "torch", "下矿前备好照明", 4).decision
        return decision

    def _update_cave_exit(self, snap: Any) -> None:
        task = self._objective
        cave = task.cave
        if (
            (snap.sky_exposed is True or snap.inside_home)
            and not snap.in_water
            and not self._is_sheltered(snap)
        ):
            if cave:
                task.cave = None
                self._goto_relay = None
                self._schedule_progression_save()
            return
        if (
            not self._is_underground_overworld(snap)
            or snap.in_water
            or snap.pos is None
            or snap.inventory_counts is None
            or snap.exit_terrain is None
            or self._has_manual_objective()
        ):
            return
        pos = tuple(math.floor(v) for v in snap.pos)
        entry = snap.cave_entry_pos or self._camp_pos("cave_entry")
        if entry and (math.dist(entry, pos) > 128 or not -64 <= entry[1] <= 320):
            entry = None
        can_craft = _has_pick_materials(
            snap.inventory_counts, table="crafting_table" in snap.nearby_resources
        )
        tools = snap.pickaxe_uses
        if not cave:
            # Require both a deep, dark location and a real risk of losing the
            # return route. Never infer a cave merely from a roof or nightfall.
            depth = max(0, (entry[1] if entry else 63) - pos[1])
            if (
                snap.sky_light is None
                or snap.sky_light > 4
                or (pos[1] > 50 and (not entry or depth < 6))
                or (
                    not self._is_underground_stalled(snap)
                    and (tools is None or tools > max(24, 3 * depth + 6))
                )
            ):
                return
            task.cave = CaveExit(
                entry=entry,
                pos=pos,
                terrain=snap.exit_terrain,
                tools=tools or 0,
                can_craft=can_craft,
            )
            self._goto_relay = None
            self._schedule_progression_save()
            return
        if (
            cave.pos != pos
            or cave.terrain != snap.exit_terrain
            or cave.tools != (tools or 0)
            or cave.can_craft != can_craft
        ):
            if pos[1] > cave.pos[1]:
                cave.tried_move = False
            if cave.can_craft != can_craft or (tools or 0) > cave.tools:
                cave.tried_craft = False
            cave.pos, cave.terrain = pos, snap.exit_terrain
            cave.tools, cave.can_craft = tools or 0, can_craft
            cave.blocked_steps = 0
            cave.recheck_at = 0
            cave.backoff = 0
            self._schedule_progression_save()

    def _cave_exit_steps(self, snap: Any, cave: CaveExit) -> Iterator[Step]:
        if snap.exit_terrain is None:
            return
        if cave.entry and not cave.tried_walk and math.dist(snap.pos, cave.entry) > 3:
            yield _go("recover", cave.entry, "先沿已有通道步行返回洞口")
        if not cave.tried_craft and cave.can_craft and not cave.tools:
            yield _get("recover", "stone_pickaxe", "用现有材料补一把返程石镐")
        recheck = cave.blocked_steps >= 2 and cave.recheck_due(self.plugin.clock())
        if (cave.blocked_steps < 2 or recheck) and snap.health > 10 and snap.food > 8:
            yield _step(
                "recover",
                "mine",
                "重新勘察安全上行路线" if recheck else "确认安全落脚点后向上走一层",
                mode="staircase",
                target_y=min(320, math.floor(snap.pos[1]) + 12),
                count=1,
            )
        if not cave.tried_move:
            yield _step("recover", "explore", "沿现有通道短距离寻找另一个出口")

    def _survival_steps(self, snap: Any, *, urgent: bool) -> Iterator[Step]:
        task = self._objective
        inv = snap.inventory_counts
        home = self._camp_pos("home")
        if home and (not task.anchor or shared_home(self)):
            task.anchor = home
        anchor = task.anchor
        if snap.in_water:
            yield _step("safe", "explore", "优先寻找干燥的上岸点")
            return
        if self._is_sheltered(snap):
            if not self._is_night_time(snap) and not self._has_immediate_hostile(snap):
                yield _step("safe", "shelter", "白天确认安全后离开掩体", mode="exit")
            return
        if self._needs_early_retreat(snap):
            yield _step("safe", "evade", "先脱离眼前威胁")
            return
        if task.cave and not self._has_manual_objective() and self._is_underground_overworld(snap):
            if urgent and self._has_any_safe_food(snap):
                return
            if urgent:
                wheat = inv.get("wheat", 0) + 9 * inv.get("hay_block", 0)
                if wheat >= 3:
                    yield _get("food", "bread", "用随身小麦补充口粮", inv.get("bread", 0) + 1)
                elif "furnace" in snap.nearby_resources or "furnace" in inv:
                    for raw, cooked in _COOKED.items():
                        if inv.get(raw):
                            yield _get("food", cooked, "烤熟随身食材", inv.get(cooked, 0) + 1)
                            break
            for step in self._cave_exit_steps(snap, task.cave):
                yield Step(step.phase, step.decision, cave_exit=True)
            return
        if self._is_night_time(snap):
            bedroom = bedroom_target(self, snap)
            sunset = snap.time_of_day == "sunset"
            distance = math.dist(snap.pos, bedroom) if bedroom else math.inf
            # Sunset starts before the server allows sleeping. Enter while
            # there is light, without spending both sleep retries too early.
            if sunset and snap.inside_home:
                return
            if (
                bedroom
                and not snap.inside_home
                and not self._has_manual_objective()
                and not self._has_nearby_hostile(snap)
                and ((snap.health >= 12 and snap.food >= 9) or distance <= 8)
                and ((sunset and distance <= 64) or 14 < distance <= 24)
            ):
                yield _go("survey", bedroom, "趁天色尚可，步行返回室内床")
            if not self._has_nearby_hostile(snap) and (
                snap.nearby_bed_pos or any(i.endswith("_bed") for i in inv) or distance <= 16
            ):
                yield _step("safe", "sleep", "附近安全，先用床过夜")
            if snap.inside_home:
                return
            if (
                home
                and not shared_home(self)
                and 4 < math.dist(snap.pos, home) <= 16
                and snap.health >= 12
                and not self._has_nearby_hostile(snap)
            ):
                yield _go("safe", home, "就近返营过夜")
            if not _CAP_MATERIALS.intersection(inv):
                for log in inv:
                    planks = log.removesuffix("_log") + "_planks"
                    if log.endswith("_log") and planks in _CAP_MATERIALS:
                        yield _step(
                            "safe", "craft", "用随身原木制作封顶木板", item_name=planks, count=1
                        )
                for block in ("grass_block", "dirt"):
                    yield _step(
                        "safe", "gather", "在身旁取一块泥土用于封顶", block_type=block, count=1
                    )
                yield _step("relocate", "explore", "身旁缺少封顶材料，短程步行寻找安全地面")
                return
            yield _step("safe", "shelter", "入夜避险并检查掩体", mode="enter")
            return
        if urgent and self._has_any_safe_food(snap):
            # Mineflayer owns eating; do not start a long movement while it is healing.
            return
        if snap.inside_home and not self._has_manual_objective():
            if urgent and inv.get("wheat", 0) >= 3:
                yield _get("food", "bread", "用随身小麦补充口粮", inv.get("bread", 0) + 1)
            yield _step("safe", "explore", "白天从门口离开住宅，去室外活动")
            return
        # A batch may outlive a goal or a Surf restart. The client verifies
        # ownership and the exact furnace, and never reloads on this command.
        pending = snap.pending_smelt
        if pending and not task.recovering and not self._has_manual_objective():
            meal = pending.item_name in _COOKED
            distance = math.dist(snap.pos, pending.pos)
            if (not urgent and distance <= 128) or (meal and distance <= 6):
                if distance > 20:
                    yield _go("recover", pending.pos, "返回上次装料的熔炉")
                elif pending.needs_fuel:
                    # Keep the batch in place. Making charcoal would require
                    # another furnace and could recurse into this same batch.
                    if snap.health > 10 and not self._has_nearby_hostile(snap):
                        for resource in snap.nearby_resources:
                            if resource.endswith("_log"):
                                planks = resource.removesuffix("_log") + "_planks"
                                yield _get(
                                    "tools",
                                    planks,
                                    "制作木板给原炉补充燃料",
                                    math.ceil(pending.count / 1.5),
                                )
                else:
                    yield _step(
                        "food" if meal else "tools",
                        "smelt",
                        "继续收取上一批炉料",
                        mode="smelt",
                        item_name=pending.item_name,
                        count=pending.count,
                    )
                # If a pending batch is blocked, let the planner re-evaluate
                # instead of starting a different recipe in the same furnace.
                if not urgent:
                    return
        if urgent:
            yield from self._task_steps_for_food(snap, urgent=True)
            if snap.health <= 10:
                if snap.sky_exposed is True:
                    # The client restricts injured exploration to short no-dig walks.
                    # A daytime shelter would be automatically unsealed by the dawn reflex.
                    yield _step("relocate", "explore", "重伤时在附近短距离寻找食物")
                elif self._is_underground_overworld(snap):
                    entry = self._camp_pos("cave_entry") or snap.cave_entry_pos
                    if entry and 3 < math.dist(snap.pos, entry) <= 12:
                        yield _go("recover", entry, "重伤时沿已知洞口回到地表")
                    yield _step("relocate", "explore", "沿可步行的洞道寻找出口")
                return
        if task.recovering and anchor and math.dist(snap.pos, anchor) > 4:
            yield _go("recover", anchor, "复活后先返回营地")
        if task.recovering and (not anchor or math.dist(snap.pos, anchor) <= 4):
            task.recovering = False
            self._post_death_recovery_pending = False
        if self._is_underground_overworld(snap):
            if self._is_underground_stalled(snap) or urgent or task.recovering:
                entry = self._camp_pos("cave_entry") or snap.cave_entry_pos
                if entry and math.dist(snap.pos, entry) > 3:
                    yield _go("recover", entry, "沿已知洞口返回地表")
                yield _step(
                    "recover",
                    "mine",
                    "逐层确认上行高度",
                    mode="staircase",
                    target_y=min(320, math.floor(snap.pos[1]) + 12),
                    count=12,
                )
                yield _step("relocate", "explore", "原地上行受阻，换一个安全落脚点")
                return
            shallow_overhang = (
                not self._active_plan
                and snap.sky_light is not None
                and snap.sky_light >= 8
                and snap.pos[1] > 50
                and (not snap.cave_entry_pos or snap.cave_entry_pos[1] - snap.pos[1] < 6)
            )
            if not shallow_overhang:
                return
        if urgent:
            yield _step("relocate", "explore", "附近没有口粮，换一片区域找食物")
            return
        if self._has_manual_objective() or self._has_active_goto_relay(snap) or task.recovering:
            return
        if target := survey_target(self, snap):
            yield _go("survey", target, "步行查看已发现的卧室或旧地标附近的住处")
        if not anchor and snap.sky_exposed is True:
            anchor = task.anchor = snap.pos
        if anchor:
            yield from self._camp_steps(snap, anchor)
        if (snap.safe_food_count or 0) < _FOOD_RESERVE:
            farm = self._nearest_farm(snap)
            if (
                not farm
                or math.dist(farm, snap.pos) > 16
                or not self._has_any_safe_food(snap)
                or "wheat" not in snap.nearby_resources
            ):
                yield _step("food", "explore", "安全食物不足，寻找新的补给点")
        elif any(
            s.failures >= 2 and s.key.startswith("acquire:")
            for s in task.local(snap, self.plugin.clock())
        ):
            yield _step("relocate", "explore", "附近材料不足，换一片区域采集")

    def _observe_task_result(
        self,
        decision: McBrainDecision,
        key: str,
        snap: Any,
        result: _ActionExecutionResult,
        interrupted: bool,
        cave_exit: bool = False,
    ) -> None:
        task = self._objective
        current = self.plugin.snapshot
        raw = result.last_res or {}
        outcome: Outcome = "blocked"
        if interrupted:
            outcome = "interrupted"
            task.interrupt()
        elif result.action_ok:
            outcome = "completed"
        elif result.partial_progress:
            outcome = "progressed"
        if key and outcome in ("completed", "progressed") and current.inventory_counts is not None:
            if decision.action == "acquire" and result.action_ok:
                item = normalize_item_alias(decision.item_name)
                # Match only recipe substitutions the agent itself supports.
                resolved = raw.get("item_name")
                if (item, resolved) in (("coal", "charcoal"), ("cobblestone", "cobbled_deepslate")):
                    item = resolved
                if item == "bed":
                    owned = sum(
                        n for i, n in current.inventory_counts.items() if i.endswith("_bed")
                    )
                else:
                    owned = current.inventory_counts.get(item, 0) + sum(
                        value == item and slot != "main_hand"
                        for slot, value in current.equipment.items()
                    )
                if owned < max(1, decision.count) and not (
                    item in _READY_SAFE_FOODS and (current.food or 0) > (snap.food or 0)
                ):
                    outcome = "blocked"
            elif (
                decision.action == "acquire"
                and result.partial_progress
                and (
                    snap.inventory_counts == current.inventory_counts
                    and snap.equipment == current.equipment
                    and (current.food or 0) <= (snap.food or 0)
                    and not raw.get("placed_stations")
                )
            ):
                outcome = "blocked"
            elif decision.action == "place" and not raw.get("placed_pos"):
                outcome = "blocked"
            elif (
                decision.action == "farm"
                and task.phase == "food"
                and not raw.get("harvested_count")
                # Auto wheat receipts are checked before recording the plot.
                and decision.mode != "auto"
            ):
                outcome = "blocked"
            elif decision.action == "shelter" and (
                decision.mode == "enter"
                and not self._is_sheltered(current)
                or decision.mode == "exit"
                and self._is_sheltered(current)
            ):
                outcome = "blocked"
            if outcome == "blocked":
                result.action_ok = result.partial_progress = False
                result.outcome_note = f"{decision.action}:unverified"
        if task.target == key and key:
            if (
                decision.action == "acquire"
                and decision.item_name == "stone_pickaxe"
                and not interrupted
                and task.phase == "tools"
            ):
                if outcome == "completed":
                    task.tool_origin = None
                elif (
                    snap.sky_exposed is True
                    and not snap.in_water
                    and snap.pos
                    and current.pos
                    and "crafting_table" in snap.nearby_resources
                    and math.dist(snap.pos, current.pos) > 5
                ):
                    task.tool_origin = snap.pos
            if (
                decision.action == "explore"
                and outcome in ("completed", "progressed")
                and (
                    (
                        task.phase == "food"
                        and (current.safe_food_count or 0) <= (snap.safe_food_count or 0)
                    )
                    or (
                        task.phase == "relocate"
                        and self._survival_urgent(snap)
                        and not self._has_any_safe_food(current)
                    )
                )
            ):
                task.last_food_walk = self.plugin.clock()
                task.food_walks = min(2, task.food_walks + 1)
            task.outcome = outcome
            if outcome == "completed" and task.suspended == key:
                task.suspended = ""
        # No RPC reply is a transport failure, not evidence that this site is unusable.
        if (
            key
            and result.last_res is not None
            and not (
                decision.action == "smelt"
                and current.pending_smelt
                and current.pending_smelt.needs_fuel
            )
            and raw.get("reason")
            not in (
                "mc_rpc_timeout",
                "mc_bridge_timeout",
                "mc_bridge_disconnected",
                "node_disconnected",
                "node_not_dispatched",
                "mc_paused",
                "mc_goal_busy",
                "drop_junk_busy",
                "not_night_or_thunder",
            )
        ):
            if not interrupted and decision.action == "farm":
                if raw.get("reason") == "no_ripe_crops" and not current.ripe_crops:
                    self._remember_field_scan(snap, empty=True)
                elif raw.get("harvested_count"):
                    self._remember_field_scan(snap, empty=False)
            if task.phase == "survey" and decision.action == "goto" and task.target == key:
                # Inspect the next snapshot before every leg. A sighting, dusk
                # or a threat can replace the rest of the route immediately.
                self._goto_relay = None
                target = (decision.x, decision.y, decision.z)
                room = current.sheltered_bed_pos or snap.sheltered_bed_pos
                visiting_room = room and math.dist(room, target) <= 1
                now = self.plugin.clock()
                if not interrupted and (
                    (outcome == "blocked" and task.failed_here(key, snap, now))
                    or (visiting_room and current.inside_home)
                    or (not visiting_room and current.pos and math.dist(current.pos, target) <= 10)
                ):
                    task.mark_surveyed(target, now)
            if cave_exit and task.cave and not interrupted:
                cave = task.cave
                if decision.action == "goto":
                    cave.tried_walk = True
                    self._goto_relay = None
                elif decision.action == "acquire":
                    cave.tried_craft = True
                elif decision.action == "mine":
                    cave.blocked_steps = (
                        min(2, cave.blocked_steps + 1) if outcome == "blocked" else 0
                    )
                elif decision.action == "explore":
                    cave.tried_move = True
                self._update_cave_exit(current)
                if task.cave is cave and cave.blocked_steps >= 2 and cave.tried_move:
                    cave.defer_survey(self.plugin.clock())
            else:
                task.record(key, snap, self.plugin.clock(), outcome)
            self._schedule_progression_save()

    def _survival_urgent(self, snap: Any) -> bool:
        # Match the eating thresholds in the client. A healthy bot at hunger 15
        # with food on hand will not eat yet and must not wait for a non-event.
        return (
            snap.health <= 10
            or snap.food <= 14
            or (snap.food < 18 and snap.health <= 14)
            or (
                (snap.food < 16 or (snap.health < 18 and snap.food < 18))
                and not self._has_any_safe_food(snap)
            )
        )

    async def _try_survival_task(
        self,
        *,
        snap: Any,
        now: float,
        event_batch: list[dict[str, Any]] | None = None,
    ) -> bool:
        if not self._local_survival_enabled(snap):
            return False
        urgent = self._survival_urgent(snap)
        if (
            event_batch
            and not snap.in_water
            and (
                not urgent
                or any(
                    ev.get("event_type") not in ("mc_low_food", "mc_health_alert")
                    for ev in event_batch
                )
            )
        ):
            return False
        task = self._objective
        if self._has_manual_objective() and not (urgent or task.recovering or snap.in_water):
            return False
        if (
            snap.is_sleeping
            or snap.active_task
            # A stranded bot cannot heal without food. With no active escape
            # or immediate threat, a stale combat flag must not block supplies.
            or self._retreat_in_progress(snap, urgent_supplies=urgent)
            or any(mode.startswith("hazard_") for mode in snap.reflex_modes)
        ):
            self._last_decision_at = now
            return True
        # A healthy river crossing can end a segment in water. Keep the
        # destination while the relay makes progress. Without a usable route
        # (or in danger) the local shore search still takes priority.
        if (
            snap.in_water
            and not urgent
            and not task.recovering
            and not self._needs_early_retreat(snap)
            and await self._try_fast_goto_relay_continue(
                snap=snap, now=now, threat_recheck=self._threat_interrupt_pending
            )
        ):
            self._last_decision_at = now
            self._first_cruise_pending = False
            return True
        self._update_cave_exit(snap)
        if (
            not urgent
            and not task.cave
            and not snap.in_water
            and not self._is_night_time(snap)
            and not snap.inside_home
            and not task.recovering
            and snap.free_slots is not None
            and snap.free_slots <= 3
        ):
            return False
        if not urgent and self._is_sheltered(snap) and self._is_night_time(snap):
            return False
        self._unavailable_backoff_until = 0.0
        self._first_cruise_pending = False
        # A healthy meal and natural regeneration run in the client. Give them
        # time to work, but never wait indefinitely on a disabled or stalled reflex.
        healing = snap.health <= 10 and snap.food >= 18
        eating = self._has_any_safe_food(snap) and "auto_eat" in snap.reflex_modes
        if (
            urgent
            and (healing or eating)
            and not (self._needs_early_retreat(snap) or snap.in_water or self._is_night_time(snap))
        ):
            vitals = (snap.health, snap.food, snap.safe_food_count)
            if not self._vital_wait or self._vital_wait[0] != vitals:
                self._vital_wait = (vitals, now)
            if now - self._vital_wait[1] < (30.0 if healing else 12.0):
                self._last_reason = "等待饱食恢复生命" if healing else "让自动进食完成补给"
                self._last_decision_at = now
                return True
            return False
        self._vital_wait = None
        task.prune(self.plugin.clock())
        if snap.ripe_crops is not None and not snap.in_water and snap.sky_exposed is True:
            self._remember_field_scan(snap, empty=not snap.ripe_crops)
        if task.food_walks and (
            (snap.safe_food_count or 0) >= _FOOD_RESERVE
            or (urgent and self._has_any_safe_food(snap))
        ):
            task.food_walks = 0
            task.last_food_walk = 0.0
            self._schedule_progression_save()
        for candidate in self._survival_steps(snap, urgent=urgent):
            if (
                task.food_walks >= 2
                and candidate.decision.action == "explore"
                and (candidate.phase == "food" or (candidate.phase == "relocate" and urgent))
            ):
                continue
            decision = candidate.decision
            if self._dry_field_retry(snap, decision):
                continue
            key = goal_key(decision, snap)
            if not candidate.cave_exit and task.blocked(key, snap, self.plugin.clock()):
                if snap.in_water:
                    self._last_reason = "等待下一次短距离上岸尝试"
                    self._last_decision_at = now
                    return True
                continue
            if candidate.phase in ("recover", "safe") or urgent:
                if (
                    task.phase not in ("recover", "safe", "food")
                    and task.target
                    and task.outcome not in ("completed", "blocked")
                ):
                    task.suspended = task.suspended or task.target
            task.phase = candidate.phase
            task.target = key
            task.count = decision.count
            task.outcome = ""
            self._last_decision_at = now
            self._schedule_progression_save()
            await self._apply_decision(
                decision,
                snap=snap,
                speaking_player="",
                trigger="milestone_event" if event_batch else "cruise",
                input_summary=f"survival:{candidate.phase}",
                event_batch=event_batch,
                chest_pos=candidate.chest_pos,
                survival_step=True,
                cave_exit=candidate.cave_exit,
            )
            self._last_decision_at = self._now()
            return True
        if snap.inside_home and self._is_night_time(snap):
            self._last_reason = "屋内等候，保留原有陈设"
            self._last_decision_at = now
            return True
        if task.cave and not urgent and not snap.in_water and self._is_underground_overworld(snap):
            remaining = max(0, task.cave.recheck_at - self.plugin.clock())
            self._last_reason = (
                f"安全出口受阻，{math.ceil(remaining / 60)} 分钟后重新勘察"
                if remaining
                else "安全出口受阻，等待安全勘察条件"
            )
            self._last_decision_at = now
            return True
        if task.food_walks >= 2 and (snap.safe_food_count or 0) < _FOOD_RESERVE:
            return False
        if (
            not urgent
            and not task.recovering
            and task.phase not in ("ready", "plan")
            and not (
                self._is_sheltered(snap)
                or self._is_night_time(snap)
                or snap.in_water
                or self._has_immediate_hostile(snap)
                or self._has_active_goto_relay(snap)
                or self._is_underground_overworld(snap)
            )
            and not task.local(snap, self.plugin.clock())
        ):
            task.phase = "ready"
            task.target = ""
            task.count = 0
            task.outcome = ""
            self._active_plan = ""
            self._schedule_progression_save()
        return False
