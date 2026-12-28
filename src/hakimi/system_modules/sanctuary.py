"""Device projection with no worker, model, action, or event handler."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..sanctuary import Sanctuary
from . import SystemModule, SystemResources

if TYPE_CHECKING:
    from ..modules import ModuleRegistry


class Module(SystemModule):
    module_id = "sanctuary"
    display_name = "像素小屋"
    description = "独立配对的 Companion v1 生活窗口与互动回执。"
    requires = ("dreams", "voice_companion", "song_studio")

    def __init__(self, resources: SystemResources, registry: ModuleRegistry) -> None:
        super().__init__(resources, registry)
        self.companion = Sanctuary(resources.service)

    async def initialize(self) -> None:
        await self.companion.initialize()

    async def status(self) -> dict[str, str]:
        return {"state": "ready", "detail": "已配对" if self.companion.paired else "未配对"}
