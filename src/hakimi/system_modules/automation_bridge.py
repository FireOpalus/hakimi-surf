from functools import partial

from ..automation_bridge import AutomationBridge
from . import SystemModule


class Module(SystemModule):
    module_id = "automation_bridge"
    display_name = "自动化交换桥"
    description = "通过 Google Drive 隔离文件夹进行零 LLM 状态导出与安全审核入站派发。"
    requires = ("drive_sync", "event_ledger", "patrol_diary")
    drive_accepts_files = False
    drive_usage = "自动化双向交换桥"

    def __init__(self, resources, registry):
        super().__init__(resources, registry)
        self.provider = registry.systems["drive_sync"]
        self.bridge = AutomationBridge(
            resources.service,
            drive=self.provider.drive,
            transfer=partial(self.provider.transfer, self),
            diary=registry.systems["patrol_diary"].diary,
            event_ledger=registry.systems["event_ledger"].ledger,
        )

    async def initialize(self):
        await self.bridge.initialize()

    def workers(self):
        return (self.bridge.run,) if self.provider.drive is not None else ()

    async def status(self):
        if self.provider.drive is None:
            return {"state": "ready", "detail": "等待配置 Drive"}
        if not self.bridge.enabled:
            return {"state": "ready", "detail": "已暂停（未启用）"}
        return {"state": "ready", "detail": "已启用双向交换"}
