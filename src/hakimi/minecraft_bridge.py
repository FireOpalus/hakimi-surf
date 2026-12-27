"""Host-side projection of internal Minecraft state for public consumers."""

from __future__ import annotations

from typing import Any

from hakimi_plugin_sdk.mc_common import fmt_num

from .plugin_bus import DomainHook

_MC_PUBLIC_RECAP_FIELDS = (
    "date",
    "session_count",
    "total_minutes",
    "highest_stage",
    "milestones",
    "duration_minutes",
    "progression_stage",
    "stage_label",
    "chat_count",
    "milestone_count",
    "recap_date",
    "daily_session_count",
    "daily_total_minutes",
)


def public_mc_recap(payload: dict[str, Any]) -> dict[str, Any] | None:
    """The game's internal summary includes chat excerpts. Only its patrol copy is public."""
    if any(
        payload.get(key)
        for key in ("private_first", "owner_private", "audience", "tainted_by_owner")
    ):
        return None
    if payload.get("visibility") == "owner_private":
        return None
    data = {k: payload[k] for k in _MC_PUBLIC_RECAP_FIELDS if k in payload}
    summary = payload.get("patrol_summary") or payload.get("public_summary")
    if isinstance(summary, str) and summary:
        data["patrol_summary"] = summary
    return data


def _project_public_event(
    event_type: str, summary: str, payload: dict[str, Any]
) -> tuple[str, dict[str, Any]] | None:
    if event_type != "mc_session_recap":
        return summary, payload
    public = public_mc_recap(payload)
    if public is None:
        return None
    # Legacy summary-only commitments still need an ID and a due date. Never use
    # the original free text as a fallback for these public consumers.
    summary = public.get("patrol_summary", "Minecraft 活动小结")
    return summary, {**public, "summary": summary}


def _legacy_public_sensor(status: dict[str, Any]) -> str:
    """Older sensor.read replies are free text with chat mixed in. Use typed status instead."""
    online = status.get("connected") is True
    parts = ["MC在线" if online else "MC待机" if status.get("bridge_ready") else "MC离线"]
    brain = status.get("brain")
    if (
        isinstance(brain, dict)
        and isinstance(stage := brain.get("progression_stage"), str)
        and stage
    ):
        parts.append(f"阶段:{stage}")
    if online:
        if isinstance(dimension := status.get("dimension"), str) and dimension:
            parts.append(f"维度:{dimension}")
        pos = status.get("pos")
        if isinstance(pos, list) and len(pos) == 3 and all(type(v) in (int, float) for v in pos):
            parts.append(f"坐标:({', '.join(fmt_num(v) for v in pos)})")
        for field, label in (("health", "生命"), ("food", "饱食")):
            if type(value := status.get(field)) in (int, float):
                parts.append(f"{label}:{fmt_num(value)}/20")
        if isinstance(activity := status.get("activity"), str) and activity:
            parts.append(f"正在:{activity}")
        for field, label, limit in (("nearby_players", "玩家", 3), ("nearby_entities", "附近", 5)):
            items = status.get(field)
            if isinstance(items, list) and items and all(isinstance(item, str) for item in items):
                parts.append(f"{label}:{','.join(items[:limit])}")
        if status.get("combat_mode") == "guard":
            target = status.get("guard_target")
            parts.append(
                f"模式:护卫({target})" if isinstance(target, str) and target else "模式:护卫"
            )
        if isinstance(period := status.get("time_of_day"), str) and period:
            parts.append(f"时段:{period}")
    return " ".join(parts)


def _legacy_public_context(data: dict[str, Any]) -> dict[str, Any]:
    # Old plugins did not record whether the login intent came from a private chat.
    public_fields = (
        "connected",
        "progression_stage",
        "gear_summary",
        "last_session_summary",
        "pending_build_ideas",
        "camp_waypoints",
        "nearby_players",
        "highest_stage",
        "auto_connect_retry_seconds",
        "dimension",
        "activity",
    )
    return {key: data[key] for key in public_fields if key in data}


def register_minecraft_plugin_bus_hooks(bus: Any) -> None:
    bus.register_domain_hook(
        DomainHook(
            plugin_id="minecraft",
            project_public_event=_project_public_event,
            legacy_public_sensor=_legacy_public_sensor,
            legacy_public_context=_legacy_public_context,
        )
    )
