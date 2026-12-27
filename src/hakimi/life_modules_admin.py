"""Authenticated control plane for registered life modules, schedules, and sensors."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Mapping
from types import MappingProxyType
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict

from .admin_common import (
    body,
    domain_lock,
    partial_body,
    publish_admin_change,
    require_component,
    service,
)
from .modules.actions import HourlyAction
from .modules.base import BaseModule
from .modules.platforms.weather.weather_admin import (
    WeatherCityQuery,
    _raise_weather_rpc_http_error,
    _weather_module,
    current_weather,
    weather_cities,
    weather_detect_location,
    weather_set_location,
)

router = APIRouter(prefix="/admin/api/life")
_MODULE_SENSOR_TIMEOUT_SECONDS = 3.0


class _ModuleStatusAppState:
    __slots__ = ("service", "onebot")

    def __init__(self, *, service_obj: Any, onebot: Any) -> None:
        self.service = service_obj
        self.onebot = onebot


class _ModuleStatusApp:
    __slots__ = ("state",)

    def __init__(self, state: _ModuleStatusAppState) -> None:
        self.state = state


class _SanitizedModuleStatusRequest:
    """Narrowed request view for module.admin_status() without Authorization/Cookie headers."""

    __slots__ = ("app", "headers", "cookies", "query_params", "method")

    def __init__(self, request: Request) -> None:
        raw_state = getattr(getattr(request, "app", None), "state", None)
        app_state = _ModuleStatusAppState(
            service_obj=getattr(raw_state, "service", None),
            onebot=getattr(raw_state, "onebot", None),
        )
        self.app = _ModuleStatusApp(app_state)
        self.headers: Mapping[str, str] = MappingProxyType({})
        self.cookies: Mapping[str, str] = MappingProxyType({})
        self.query_params: Mapping[str, str] = MappingProxyType({})
        self.method = str(getattr(request, "method", "GET") or "GET")


class ModuleSwitch(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    enabled: bool


@router.get("/modules")
async def module_directory(request: Request):
    """Read the local registry without polling sensors or loading conversation data."""
    svc = service(request)
    registry = svc.modules
    counts = Counter(registry.catalog.owners.values())
    return [
        {
            "id": module.module_id,
            "title": module.display_name or module.module_id,
            "description": module.description,
            "region": module.node_region,
            "panel": module.admin_panel,
            "chat_platforms": list(module.chat_platforms),
            "owner_delivery": registry.chat_platforms.get(svc.proactive.platform) is module,
            "action_count": counts[module.module_id],
            "enabled": module.enabled,
            "configuration_issue": module.configuration_issue,
        }
        for module in registry.all()
    ]


@router.get("/modules/{module_id}")
async def module_detail(request: Request, module_id: str):
    svc = service(request)
    module = require_component(svc.modules.get(module_id), "module_not_registered", status_code=404)
    return await _describe_module(request, module)


async def _describe_module(request: Request, module: BaseModule):
    svc = service(request)
    module_id = module.module_id
    engine = getattr(svc, "life_engine", None)
    modes = engine.config.action_modes if engine else {}
    actions = svc.modules.catalog.view(modes, module_id=module_id)
    options = module.scheduling(engine.config)
    fields = module.schedule_options.model_json_schema()["properties"]
    slots = list(svc.modules.schedules_for(module))
    now = engine.clock() if engine is not None and slots else 0.0
    next_times = (
        await asyncio.gather(*(engine.next_slot_at(module, slot, now) for slot in slots))
        if slots
        else []
    )
    return {
        "id": module_id,
        "title": module.display_name or module_id,
        "description": module.description,
        "enabled": module.enabled,
        "configuration_issue": module.configuration_issue,
        "region": module.node_region,
        "panel": module.admin_panel,
        "chat_platforms": list(module.chat_platforms),
        "proactive_paused": module.proactive_paused,
        "actions": actions,
        "status": module.admin_status(_SanitizedModuleStatusRequest(request)),
        "scheduling": {
            "fields": fields,
            "values": options.model_dump(),
            **(
                {
                    "source": (
                        ("admin" if getattr(engine, "overridden", False) else "env")
                        if engine
                        else "env"
                    )
                }
                if fields
                else {}
            ),
            "timers": [
                {
                    "action": slot.name,
                    "label": slot.label or slot.name,
                    "at": slot.effective_time(options),
                    **({"cadence": "hourly"} if isinstance(slot, HourlyAction) else {}),
                    "next_at": next_at,
                }
                for slot, next_at in zip(slots, next_times, strict=True)
            ],
        },
    }


@router.put("/modules/{module_id}/enabled")
async def set_module_switch(request: Request, module_id: str):
    svc = service(request)
    module = require_component(svc.modules.get(module_id), "module_not_registered", status_code=404)
    value = await body(request, ModuleSwitch)

    async def apply_switch():
        updated = await svc.life_engine.set_module_enabled(module, value.enabled)
        # A broken socket may detach the proxy while publishing the saved
        # switch. Report the saved state and its offline status in that case.
        return await _describe_module(request, svc.modules.get(module_id) or updated)

    return await publish_admin_change(request, "life", apply_switch)


@router.put("/modules/{module_id}/schedule")
@router.delete("/modules/{module_id}/schedule")
async def module_schedule(request: Request, module_id: str):
    svc = service(request)
    module = require_component(svc.modules.get(module_id), "module_not_registered", status_code=404)
    async with domain_lock(request, "life"):
        engine = svc.life_engine
        await engine.initialize()
        if request.method == "PUT":
            options = await partial_body(
                request,
                module.scheduling(engine.config).model_dump(),
                module.schedule_options,
                error_detail="invalid_module_settings",
            )
        else:
            options = module.schedule_options.from_settings(svc.s)
        try:
            config = engine.config.model_dump()
            config["module_settings"][module_id] = options.model_dump()
            await engine.set_config(config)
        except ValueError:
            raise HTTPException(400, "invalid_module_settings") from None
        return await module_detail(request, module_id)


@router.get("/modules/{module_id}/sensor")
async def module_sensor(request: Request, module_id: str):
    module = require_component(
        service(request).modules.get(module_id), "module_not_registered", status_code=404
    )
    if module.inactive_reason:
        raise HTTPException(409, module.inactive_reason)
    try:
        summary = await asyncio.wait_for(
            module.get_sensor_summary(), timeout=_MODULE_SENSOR_TIMEOUT_SECONDS
        )
    except Exception:
        raise HTTPException(503, "module_sensor_unavailable") from None
    return {"summary": summary}


__all__ = [
    "ModuleSwitch",
    "WeatherCityQuery",
    "_raise_weather_rpc_http_error",
    "_weather_module",
    "current_weather",
    "module_detail",
    "module_directory",
    "module_schedule",
    "module_sensor",
    "router",
    "set_module_switch",
    "weather_cities",
    "weather_detect_location",
    "weather_set_location",
]
