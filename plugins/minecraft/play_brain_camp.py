"""Camp landmarks, waypoint CRUD, KV persistence, and station/reclaim tracking."""

from __future__ import annotations

import asyncio
import math
import re
from collections.abc import Sequence
from typing import Any

from .play_brain_models import (
    _CAMP_MEMORY_STATE_KEY,
    _CAMP_STATION_PROTECT_RADIUS,
    _HOME_BED_OVERWRITE_RADIUS,
    _MAX_CHEST_RECORDS,
    _MAX_WAYPOINTS,
    _PINNED_WAYPOINTS,
    _PROGRESSION_STATE_KEY,
    _RARE_DIAMOND_PICK_BLOCKS,
    _RARE_IRON_PICK_BLOCKS,
    _WAYPOINT_NAME_RE,
    _WAYPOINTS_STATE_KEY,
    _sanitize_text,
    normalize_dimension,
    normalize_item_alias,
)

_CAMP_LANDMARK_ORDER: tuple[str, ...] = (
    "home",
    "camp_bed",
    "bedroom",
    "chest",
    "furnace",
    "workbench",
    "farm",
    "cave_entry",
)
_DIM_SCOPED_WAYPOINTS = frozenset({"home", "camp_bed", "furnace", "workbench", "farm"})
_PLACE_WAYPOINT_MAP: dict[str, str] = {
    "chest": "chest",
    "barrel": "chest",
    "furnace": "furnace",
    "smoker": "furnace",
    "blast_furnace": "furnace",
    "crafting_table": "workbench",
}


def _strip_mc_namespace(raw: str) -> str:
    return normalize_item_alias(raw)


class _PlayBrainCampMixin:
    """Mixin managing camp waypoints, chests, KV persistence, and station/reclaim tracking."""

    def camp_landmarks_summary(self, *, limit: int = 4) -> dict[str, list[int]]:
        """Return compact map of key camp landmarks (name -> [x, y, z])."""
        out: dict[str, list[int]] = {}
        cap = max(1, min(6, int(limit)))
        for name in _CAMP_LANDMARK_ORDER:
            if len(out) >= cap:
                break
            wp = self._waypoints.get(name)
            if isinstance(wp, dict) and isinstance(wp.get("pos"), list) and len(wp["pos"]) == 3:
                out[name] = [int(v) for v in wp["pos"]]
        return out

    @staticmethod
    def _coerce_waypoint_pos(raw: Any) -> list[int] | None:
        if isinstance(raw, dict) and all(k in raw for k in ("x", "y", "z")):
            raw = (raw["x"], raw["y"], raw["z"])
        if isinstance(raw, (list, tuple)) and len(raw) == 3:
            coords: list[int] = []
            for v in raw:
                if isinstance(v, bool) or not isinstance(v, (int, float)):
                    return None
                fv = float(v)
                if not math.isfinite(fv) or abs(fv) > 30_000_000:
                    return None
                coords.append(int(round(fv)))
            return coords
        return None

    @staticmethod
    def _scope_waypoint_name(clean_name: str, dim: str) -> str:
        if clean_name in _DIM_SCOPED_WAYPOINTS:
            if dim == "the_nether":
                return f"nether_{clean_name}"
            if dim == "the_end":
                return f"end_{clean_name}"
        return clean_name

    @staticmethod
    def _unscope_waypoint_name(wp_name: str) -> str:
        if wp_name.startswith("nether_"):
            return wp_name[7:]
        if wp_name.startswith("end_"):
            return wp_name[4:]
        return wp_name

    def record_waypoint(
        self,
        name: str,
        pos: Any,
        *,
        dimension: str = "",
        entry_pos: Any = None,
        via: str = "",
        despawn_at: float | None = None,
        updated_at: float | None = None,
    ) -> bool:
        """Record or update a named spatial landmark in bounded memory."""
        clean_name = re.sub(r"[^a-z0-9_]", "_", str(name or "").strip().lower()).strip("_")[:32]
        if not clean_name or not _WAYPOINT_NAME_RE.fullmatch(clean_name):
            return False
        coords = self._coerce_waypoint_pos(pos)
        if coords is None:
            return False
        dim = (
            normalize_dimension(dimension or getattr(self.plugin.snapshot, "dimension", ""))
            or "overworld"
        )
        clean_name = self._scope_waypoint_name(clean_name, dim)
        if (
            isinstance(updated_at, (int, float))
            and not isinstance(updated_at, bool)
            and math.isfinite(float(updated_at))
            and float(updated_at) >= 0.0
        ):
            ts_val = round(float(updated_at), 1)
        else:
            ts_val = round(float(self.plugin.clock()), 1)
        entry: dict[str, Any] = {
            "name": clean_name,
            "dimension": dim,
            "pos": coords,
            "updated_at": ts_val,
        }
        coerced_entry = self._coerce_waypoint_pos(entry_pos) if entry_pos is not None else None
        if coerced_entry is not None:
            entry["entry_pos"] = coerced_entry
        clean_via = re.sub(r"[^a-z0-9_]", "_", str(via or "").strip().lower()).strip("_")[:32]
        if clean_via and _WAYPOINT_NAME_RE.fullmatch(clean_via):
            entry["via"] = clean_via
        elif coerced_entry is not None:
            entry["via"] = "cave_entry"
        if (
            isinstance(despawn_at, (int, float))
            and not isinstance(despawn_at, bool)
            and math.isfinite(float(despawn_at))
            and float(despawn_at) > 0
        ):
            entry["despawn_at"] = round(float(despawn_at), 1)
        self._waypoints[clean_name] = entry
        if len(self._waypoints) > _MAX_WAYPOINTS:
            removable = [
                (k, float(v.get("updated_at") or 0.0))
                for k, v in self._waypoints.items()
                if self._unscope_waypoint_name(k) not in _PINNED_WAYPOINTS
            ]
            if not removable:
                removable = [
                    (k, float(v.get("updated_at") or 0.0)) for k, v in self._waypoints.items()
                ]
            removable.sort(key=lambda pair: pair[1])
            while len(self._waypoints) > _MAX_WAYPOINTS and removable:
                evict_key, _ = removable.pop(0)
                if evict_key != clean_name:
                    self._waypoints.pop(evict_key, None)
                    self._camp.chest_contents.pop(evict_key, None)
        return True

    def record_chest_waypoint(
        self,
        pos: Any,
        *,
        dimension: str = "",
        items: Sequence[str] | None = None,
    ) -> tuple[str, bool]:
        """Record/update a camp chest waypoint (supporting multiple chests) & optional contents."""
        coords = self._coerce_waypoint_pos(pos)
        if coords is None:
            return "", False
        dim = (
            normalize_dimension(dimension or getattr(self.plugin.snapshot, "dimension", ""))
            or "overworld"
        )
        matched_name = ""
        existing_chests: list[str] = []
        for wp_name, wp in self._waypoints.items():
            if not (wp_name == "chest" or wp_name.startswith("chest_")):
                continue
            existing_chests.append(wp_name)
            wdim = normalize_dimension(wp.get("dimension") or "overworld") or "overworld"
            wpos = wp.get("pos")
            if (
                wdim == dim
                and isinstance(wpos, list)
                and len(wpos) == 3
                and math.dist(
                    (float(coords[0]), float(coords[1]), float(coords[2])),
                    (float(wpos[0]), float(wpos[1]), float(wpos[2])),
                )
                <= 4.5
            ):
                matched_name = wp_name
                break
        if not matched_name:
            if "chest" not in self._waypoints:
                matched_name = "chest"
            else:
                for idx in range(2, _MAX_CHEST_RECORDS + 1):
                    cand = f"chest_{idx}"
                    if cand not in self._waypoints:
                        matched_name = cand
                        break
                if not matched_name:
                    oldest = min(
                        existing_chests or ["chest"],
                        key=lambda k: float(self._waypoints.get(k, {}).get("updated_at") or 0.0),
                    )
                    matched_name = oldest
        dirty = self.record_waypoint(matched_name, coords, dimension=dim)
        if items is not None:
            clean_items = [
                _sanitize_text(str(it), max_tokens=8)[:32]
                for it in list(items)[:16]
                if isinstance(it, str) and ":" in it and it.strip()
            ]
            self._camp.chest_contents[matched_name] = clean_items
            dirty = True
        return matched_name, dirty

    def _remember_bedroom(self, snap: Any) -> bool:
        """A room in loaded chunks is a lead, never proof of a successful night."""
        bedroom = self._coerce_waypoint_pos(getattr(snap, "sheltered_bed_pos", None))
        if not bedroom or not getattr(snap, "shared_homes", False):
            return False
        if self._waypoints.get("home", {}).get("via") == "shared_home":
            return False
        previous = self._waypoints.get("bedroom", {})
        if previous.get("pos") == bedroom and (
            0 <= self.plugin.clock() - previous.get("updated_at", 0) < 600
        ):
            return False
        return self.record_waypoint("bedroom", bedroom, dimension="overworld")

    def _record_slept_bed(self, bed: Any, snap: Any) -> tuple[str, bool]:
        """Only a sleep receipt or actual sleeping state may promote an indoor bed."""
        foot = self._coerce_waypoint_pos(getattr(snap, "sheltered_bed_pos", None))
        used = self._coerce_waypoint_pos(bed)
        origin = self._extract_pos_tuple(getattr(snap, "pos", None))
        if not used:
            return "", False
        if foot and math.dist(foot, used) <= 1:
            if not (
                snap.connected
                and snap.dimension == "overworld"
                and snap.shared_homes
                and snap.inside_home
                and origin
                and math.dist(foot, origin) <= 4.5
            ):
                return "", False
            old = self._camp_pos("home")
            if old and math.dist(old, foot) > 1:
                self.record_waypoint("camp_bed", old, dimension="overworld")
            if not old or list(old) != foot or self._waypoints["home"].get("via") != "shared_home":
                self.record_waypoint("home", foot, dimension="overworld", via="shared_home")
                self._waypoints.pop("bedroom", None)
                self._objective.anchor = tuple(foot)
                self._objective.cave = None
                self._schedule_progression_save()
                return "home", True
            return "home", False
        return self.record_bed_waypoint(used, dimension="overworld")

    def record_bed_waypoint(self, pos: Any, *, dimension: str = "") -> tuple[str, bool]:
        """A newly placed or outdoor bed cannot displace a confirmed indoor home."""
        coords = self._coerce_waypoint_pos(pos)
        if coords is None:
            return "", False
        dim = (
            normalize_dimension(dimension or getattr(self.plugin.snapshot, "dimension", ""))
            or "overworld"
        )
        existing_home = self._waypoints.get("home")
        if (
            isinstance(existing_home, dict)
            and (normalize_dimension(existing_home.get("dimension") or "overworld") or "overworld")
            == dim
            and isinstance(existing_home.get("pos"), list)
            and len(existing_home["pos"]) == 3
        ):
            hpos = existing_home["pos"]
            dist = math.dist(
                (float(coords[0]), float(coords[1]), float(coords[2])),
                (float(hpos[0]), float(hpos[1]), float(hpos[2])),
            )
            if existing_home.get("via") == "shared_home" and dist <= 1:
                return "home", False
            if dist > _HOME_BED_OVERWRITE_RADIUS or existing_home.get("via") == "shared_home":
                return "camp_bed", self.record_waypoint("camp_bed", coords, dimension=dim)
        return "home", self.record_waypoint("home", coords, dimension=dim)

    def record_station_waypoint(
        self,
        station_wp: str,
        pos: Any,
        *,
        dimension: str = "",
        explicit_place: bool = False,
    ) -> tuple[bool, bool]:
        """Record camp station (`workbench`/`furnace`) without overwriting home with field ones.

        Returns `(dirty, is_distant_temp)`.
        """
        coords = self._coerce_waypoint_pos(pos)
        if coords is None or not station_wp:
            return False, False
        dim = (
            normalize_dimension(dimension or getattr(self.plugin.snapshot, "dimension", ""))
            or "overworld"
        )
        dim_prefix = "nether_" if dim == "the_nether" else "end_" if dim == "the_end" else ""
        target_key = (
            f"{dim_prefix}{station_wp}" if station_wp in _DIM_SCOPED_WAYPOINTS else station_wp
        )
        home_key = f"{dim_prefix}home" if dim_prefix else "home"

        def _wp_dist(wp_key: str) -> float | None:
            wp = self._waypoints.get(wp_key)
            if not isinstance(wp, dict):
                return None
            if (normalize_dimension(wp.get("dimension") or "overworld") or "overworld") != dim:
                return None
            wpos = wp.get("pos")
            if not (isinstance(wpos, list) and len(wpos) == 3):
                return None
            return math.dist(
                (float(coords[0]), float(coords[1]), float(coords[2])),
                (float(wpos[0]), float(wpos[1]), float(wpos[2])),
            )

        home_dist = _wp_dist(home_key)
        existing_dist = _wp_dist(target_key)
        if home_dist is not None and home_dist > _CAMP_STATION_PROTECT_RADIUS:
            existing_near_home = False
            ex_wp = self._waypoints.get(target_key)
            hm_wp = self._waypoints.get(home_key)
            if (
                isinstance(ex_wp, dict)
                and isinstance(hm_wp, dict)
                and isinstance(ex_wp.get("pos"), list)
                and isinstance(hm_wp.get("pos"), list)
                and len(ex_wp["pos"]) == 3
                and len(hm_wp["pos"]) == 3
            ):
                existing_near_home = (
                    math.dist(
                        (float(ex_wp["pos"][0]), float(ex_wp["pos"][1]), float(ex_wp["pos"][2])),
                        (float(hm_wp["pos"][0]), float(hm_wp["pos"][1]), float(hm_wp["pos"][2])),
                    )
                    <= _CAMP_STATION_PROTECT_RADIUS
                )
            if existing_near_home or not explicit_place:
                return False, True
        elif (
            existing_dist is not None
            and existing_dist > _CAMP_STATION_PROTECT_RADIUS
            and not explicit_place
        ):
            return False, True

        dirty = self.record_waypoint(station_wp, coords, dimension=dim)
        return dirty, False

    async def load_waypoints(self) -> None:
        """Best-effort load and merge persisted waypoints, chests, and progression from KV."""
        state_get = getattr(self.plugin.client, "state_get", None)
        if not callable(state_get) or not getattr(self.plugin.client, "connected", False):
            return
        try:
            raw = await state_get(_WAYPOINTS_STATE_KEY)
        except Exception:
            raw = None
        if isinstance(raw, list):
            for entry in raw[:_MAX_WAYPOINTS]:
                if not isinstance(entry, dict):
                    continue
                clean_name = re.sub(
                    r"[^a-z0-9_]", "_", str(entry.get("name") or "").strip().lower()
                ).strip("_")[:32]
                entry_dim = (
                    normalize_dimension(
                        entry.get("dimension") or getattr(self.plugin.snapshot, "dimension", "")
                    )
                    or "overworld"
                )
                scoped_name = self._scope_waypoint_name(clean_name, entry_dim)
                raw_ts = entry.get("updated_at")
                loaded_ts = (
                    float(raw_ts)
                    if isinstance(raw_ts, (int, float))
                    and not isinstance(raw_ts, bool)
                    and math.isfinite(float(raw_ts))
                    and float(raw_ts) >= 0.0
                    else None
                )
                existing_wp = self._waypoints.get(scoped_name)
                if isinstance(existing_wp, dict):
                    existing_ts = float(existing_wp.get("updated_at") or 0.0)
                    if loaded_ts is None or existing_ts >= loaded_ts:
                        continue
                self.record_waypoint(
                    scoped_name,
                    entry.get("pos"),
                    dimension=entry_dim,
                    entry_pos=entry.get("entry_pos"),
                    via=str(entry.get("via") or ""),
                    despawn_at=entry.get("despawn_at"),
                    updated_at=loaded_ts,
                )
        try:
            raw_camp = await state_get(_CAMP_MEMORY_STATE_KEY)
        except Exception:
            raw_camp = None
        if isinstance(raw_camp, dict):
            raw_chests = raw_camp.get("chest_contents")
            if isinstance(raw_chests, dict):
                for cname, clist in list(raw_chests.items())[:_MAX_CHEST_RECORDS]:
                    if (
                        isinstance(cname, str)
                        and _WAYPOINT_NAME_RE.fullmatch(cname)
                        and cname not in self._camp.chest_contents
                        and isinstance(clist, list)
                    ):
                        self._camp.chest_contents[cname] = [
                            _sanitize_text(str(it), max_tokens=8)[:32]
                            for it in clist[:16]
                            if isinstance(it, str) and ":" in it
                        ]
        try:
            raw_prog = await state_get(_PROGRESSION_STATE_KEY)
        except Exception:
            raw_prog = None
        if isinstance(raw_prog, dict):
            self._apply_loaded_progression(raw_prog)
        load_strategy = getattr(self, "load_macro_strategy", None)
        if callable(load_strategy):
            await load_strategy(force=True)

    async def _save_waypoints_safe(self) -> None:
        state_set = getattr(self.plugin.client, "state_set", None)
        if not callable(state_set) or not getattr(self.plugin.client, "connected", False):
            return
        try:
            await state_set(_WAYPOINTS_STATE_KEY, list(self._waypoints.values())[:_MAX_WAYPOINTS])
            await state_set(
                _CAMP_MEMORY_STATE_KEY,
                {
                    "chest_contents": dict(
                        list(self._camp.chest_contents.items())[:_MAX_CHEST_RECORDS]
                    )
                },
            )
            if self._has_progression_data():
                await self.save_progression_state()
        except Exception:
            pass

    def _schedule_waypoints_save(self) -> None:
        if not getattr(self.plugin.client, "connected", False):
            return
        if not callable(getattr(self.plugin.client, "state_set", None)):
            return
        try:
            loop = asyncio.get_running_loop()
            task = loop.create_task(self._save_waypoints_safe(), name="mc-save-waypoints")
        except RuntimeError:
            return
        self._waypoint_save_tasks.add(task)
        task.add_done_callback(self._waypoint_save_tasks.discard)

    def _telemetry_waypoints(self) -> list[dict[str, Any]]:
        ordered = sorted(
            self._waypoints.values(),
            key=lambda w: (
                0 if w["name"] in _PINNED_WAYPOINTS else 1,
                -float(w.get("updated_at") or 0.0),
            ),
        )
        out: list[dict[str, Any]] = []
        for w in ordered[:12]:
            item: dict[str, Any] = {
                "name": str(w["name"]),
                "dimension": str(w.get("dimension") or "overworld"),
                "pos": list(w["pos"]),
                "updated_at": float(w.get("updated_at") or 0.0),
            }
            if isinstance(w.get("entry_pos"), list) and len(w["entry_pos"]) == 3:
                item["entry_pos"] = list(w["entry_pos"])
            if w.get("via"):
                item["via"] = str(w["via"])
            out.append(item)
        return out

    def _nearby_waypoints_for_state(self, snap: Any) -> list[dict[str, Any]]:
        if not self._waypoints:
            return []
        cur_dim = normalize_dimension(getattr(snap, "dimension", ""))
        cur_pos = getattr(snap, "pos", None)
        has_pos = (
            isinstance(cur_pos, tuple)
            and len(cur_pos) == 3
            and all(isinstance(v, (int, float)) and math.isfinite(float(v)) for v in cur_pos)
        )
        now_clk = float(self.plugin.clock())
        owned = self._owned_item_ids(snap)
        has_iron_pick_or_better = bool(
            owned & {"iron_pickaxe", "diamond_pickaxe", "netherite_pickaxe"}
        )
        has_diamond_pick_or_better = bool(owned & {"diamond_pickaxe", "netherite_pickaxe"})
        last_death_wp = self._waypoints.get("last_death")
        active_cave_death = (
            isinstance(last_death_wp, dict)
            and last_death_wp.get("via") == "cave_entry"
            and (
                not isinstance(last_death_wp.get("despawn_at"), (int, float))
                or float(last_death_wp["despawn_at"]) > now_clk
            )
        )
        pin_cave_entry = bool(self._underground_active or active_cave_death)
        ranked: list[tuple[int, float, dict[str, Any]]] = []
        for wp in self._waypoints.values():
            wdim = normalize_dimension(wp.get("dimension") or "overworld") or "overworld"
            if cur_dim and cur_dim != "unknown" and wdim != cur_dim:
                continue
            wpos = wp["pos"]
            wp_name = str(wp["name"])
            item: dict[str, Any] = {"name": wp_name, "pos": list(wpos)}
            if isinstance(wp.get("entry_pos"), list) and len(wp["entry_pos"]) == 3:
                item["entry_pos"] = list(wp["entry_pos"])
            if wp.get("via"):
                item["via"] = str(wp["via"])
            if wp_name == "last_death" and isinstance(wp.get("despawn_at"), (int, float)):
                rem = int(round(float(wp["despawn_at"]) - now_clk))
                item["despawn_in_sec"] = max(0, rem)
            dist = 999999.0
            if has_pos:
                dist = math.dist(
                    (float(cur_pos[0]), float(cur_pos[1]), float(cur_pos[2])),
                    (float(wpos[0]), float(wpos[1]), float(wpos[2])),
                )
                item["dist"] = round(dist, 1)
            base_name = self._unscope_waypoint_name(wp_name)
            if wp_name.startswith("rare_"):
                ore_id = wp_name[5:]
                if ore_id in _RARE_DIAMOND_PICK_BLOCKS and not has_diamond_pick_or_better:
                    item["requires_tool"] = "diamond_pickaxe"
                    priority = 2
                elif ore_id in _RARE_IRON_PICK_BLOCKS and not has_iron_pick_or_better:
                    item["requires_tool"] = "iron_pickaxe"
                    priority = 2
                else:
                    priority = 1
            elif base_name in _PINNED_WAYPOINTS or (wp_name == "cave_entry" and pin_cave_entry):
                priority = 0
            else:
                priority = 1
            ranked.append((priority, dist, item))
        ranked.sort(key=lambda entry: (entry[0], entry[1]))
        return [entry[2] for entry in ranked[:8]]

    def _record_station_pos_from_res(
        self,
        res: dict[str, Any] | None,
        cur_dim: str,
        *,
        default_wp_name: str = "",
        action_ok: bool = True,
        explicit_place: bool = False,
    ) -> bool:
        if not isinstance(res, dict) or not action_ok:
            return False
        dirty = False
        temp_station = ""
        if res.get("furnace_pos") is not None:
            st_dirty, is_temp = self.record_station_waypoint(
                "furnace", res.get("furnace_pos"), dimension=cur_dim, explicit_place=explicit_place
            )
            if st_dirty:
                dirty = True
            if is_temp:
                temp_station = "furnace"
        if res.get("workbench_pos") is not None:
            st_dirty, is_temp = self.record_station_waypoint(
                "workbench",
                res.get("workbench_pos"),
                dimension=cur_dim,
                explicit_place=explicit_place,
            )
            if st_dirty:
                dirty = True
            if is_temp:
                temp_station = "crafting_table"
        if res.get("station_pos") is not None:
            raw_type = _strip_mc_namespace(str(res.get("station_type") or "").strip().lower())
            wp_name = _PLACE_WAYPOINT_MAP.get(raw_type, default_wp_name)
            if wp_name in ("workbench", "furnace"):
                st_dirty, is_temp = self.record_station_waypoint(
                    wp_name,
                    res.get("station_pos"),
                    dimension=cur_dim,
                    explicit_place=explicit_place,
                )
                if st_dirty:
                    dirty = True
                if is_temp:
                    temp_station = raw_type or (
                        "crafting_table" if wp_name == "workbench" else "furnace"
                    )
            elif wp_name and self.record_waypoint(
                wp_name, res.get("station_pos"), dimension=cur_dim
            ):
                dirty = True
        if temp_station:
            self._camp.recent_temp_station = temp_station
        return dirty

    def _evict_reclaimed_waypoint(
        self,
        *,
        mode: str,
        raw_item: str,
        res: dict[str, Any] | None,
        snap: Any,
        cur_dim: str,
    ) -> bool:
        if not isinstance(res, dict):
            return False
        ref_pos = self._coerce_waypoint_pos(
            res.get("station_pos") or res.get("bed_pos") or res.get("pos")
        )
        cur_pos = self._extract_pos_tuple(getattr(snap, "pos", None))
        anchor = (
            (float(ref_pos[0]), float(ref_pos[1]), float(ref_pos[2]))
            if ref_pos is not None
            else cur_pos
        )
        dim_prefix = (
            "nether_" if cur_dim == "the_nether" else "end_" if cur_dim == "the_end" else ""
        )
        if mode == "reclaim_bed":
            candidates = (f"{dim_prefix}camp_bed", f"{dim_prefix}home", "camp_bed", "home")
        else:
            st_type = _strip_mc_namespace(str(res.get("station_type") or raw_item or "").lower())
            mapped = _PLACE_WAYPOINT_MAP.get(st_type, "")
            if mapped == "chest":
                candidates = tuple(
                    k for k in self._waypoints if k == "chest" or k.startswith("chest_")
                )
            elif mapped:
                candidates = (f"{dim_prefix}{mapped}", mapped) if dim_prefix else (mapped,)
            else:
                candidates = (
                    (f"{dim_prefix}workbench", f"{dim_prefix}furnace", "workbench", "furnace")
                    if dim_prefix
                    else ("workbench", "furnace")
                )

        best_key = ""
        best_dist = float("inf")
        for key in candidates:
            entry = self._waypoints.get(key)
            if not isinstance(entry, dict):
                continue
            edim = normalize_dimension(entry.get("dimension")) or "overworld"
            if edim != cur_dim:
                continue
            epos = self._extract_pos_tuple(entry.get("pos"))
            if anchor is not None and epos is not None:
                dist = math.dist(anchor, epos)
                if dist <= 12.0 and dist < best_dist:
                    best_dist = dist
                    best_key = key
            elif not best_key:
                best_key = key
        if not best_key:
            return False
        self._waypoints.pop(best_key, None)
        self._camp.chest_contents.pop(best_key, None)
        return True


__all__ = [
    "_CAMP_LANDMARK_ORDER",
    "_DIM_SCOPED_WAYPOINTS",
    "_PLACE_WAYPOINT_MAP",
    "_PlayBrainCampMixin",
]
