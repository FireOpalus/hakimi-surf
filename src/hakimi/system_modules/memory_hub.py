"""Resident system module providing unified privacy-guarded MemoryHub facade."""

from __future__ import annotations

from ..memory_hub import MemoryHub
from ..owner_memory import OwnerMemoryStore
from . import SystemModule


class Module(SystemModule):
    module_id = "memory_hub"
    display_name = "统一记忆中枢"
    description = (
        "统一收口跨模块体验沉淀（短时 recap / 待办账本 / DualMemory 编年史 / Zone 2 Owner 语义库）"
        "与多端上下文召回，强隔离 Owner 隐私与公开边界。"
    )
    requires = ("event_ledger", "identity", "owner_notebook")
    admin_panel = None

    def __init__(self, resources, registry) -> None:
        super().__init__(resources, registry)
        gw = resources.gateway
        if (
            gw is not None
            and getattr(gw, "_owned", True) is False
            and getattr(gw, "_owned_embeddings", False) is True
        ):
            embedder = None
        else:
            embedder = getattr(gw, "embeddings", None) or getattr(gw, "embedder", None)
        mc = getattr(resources.service, "memory_client", None)
        remote_owner = (
            mc.owner_client(system_trusted=True)
            if mc is not None and getattr(mc, "owner_enabled", False)
            else None
        )
        self.owner_memory = OwnerMemoryStore(
            resources.settings,
            vault=resources.store.vault,
            embedder=embedder,
            remote_client=remote_owner,
        )
        self.hub = MemoryHub(
            resources.settings,
            resources.service,
            owner_memory=self.owner_memory,
            memory_client=mc,
            embedder=embedder,
        )

    async def initialize(self) -> None:
        await self.owner_memory.initialize()

    async def status(self) -> dict:
        counts = self.hub.status_counts()
        detail = f"写入 {counts['writes']} 次 · 召回 {counts['recalls']} 次"
        state = "ready"
        if getattr(self.owner_memory, "is_remote", False):
            try:
                om_stats = await self.owner_memory.stats()
                if om_stats.get("healthy", True):
                    active = int(om_stats.get("active_entries", 0) or 0)
                    events_active = int(om_stats.get("events_active", 0) or 0)
                    episodes = int(om_stats.get("episodes_count", 0) or 0)
                    detail = (
                        f"统一记忆中枢已连接 · 事实 {active} 条 · "
                        f"近期事件 {events_active} 条 · 归档 {episodes} 批"
                    )
                else:
                    state = "degraded"
                    detail = f"统一记忆中枢暂不可达（降级运行） · {detail}"
            except Exception:
                state = "degraded"
                detail = f"统一记忆中枢状态探针异常 · {detail}"
        elif getattr(self.owner_memory, "ready", getattr(self.owner_memory, "_initialized", False)):
            try:
                om_stats = await self.owner_memory.stats()
                active = int(om_stats.get("active_entries", 0) or 0)
                detail = f"{detail} · Owner 语义库 {active} 条"
            except Exception:
                pass
        return {
            "state": state,
            "detail": detail,
        }
