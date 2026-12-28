"""Register the local sleep journal without actions or event observers."""

from __future__ import annotations

from collections.abc import Callable, Coroutine
from typing import TYPE_CHECKING, Any

from ..dreams.engine import DreamEngine
from ..dreams.types import SCENE
from ..thinking_policy import ThinkingScene
from . import SystemModule, SystemResources

if TYPE_CHECKING:
    from ..modules import ModuleRegistry


class Module(SystemModule):
    module_id = "dreams"
    display_name = "梦境日记"
    description = "睡眠时本地创作虚构短篇，醒后仅提供短时心情与抽象创意主题。"
    requires = ("patrol_diary", "event_ledger", "memory_hub")
    admin_panel = "dreams"
    thinking_scenes = (
        ThinkingScene(SCENE, "梦境润色", default="low", levels=("low",), output_tokens=640),
    )

    def __init__(self, resources: SystemResources, registry: ModuleRegistry) -> None:
        super().__init__(resources, registry)
        self.engine = DreamEngine(resources.service)

    async def initialize(self) -> None:
        await self.engine.journal.initialize()

    def workers(self) -> tuple[Callable[[], Coroutine[Any, Any, None]], ...]:
        return (self.engine.run,)

    async def status(self) -> dict[str, str]:
        async with self.resources.store.lock:
            policy, _ = await self.engine.journal.settings_tx()
        mode = "本地创作" if policy.mode == "local" else "本地创作，按预算润色"
        return {"state": "ready", "detail": mode if policy.enabled else "已暂停"}
