"""One-way public interaction index. Never reads private session databases."""

import logging
import time

from .bot_server import is_persona_owner
from .memory_client import (
    MemoryServiceClient,
    MemoryServiceError,
    Zone0WorldClient,
    Zone2OwnerClient,
)
from .models import Message
from .security import authorize

log = logging.getLogger("hakimi")

SCHEMA = """
CREATE TABLE IF NOT EXISTS public_interactions (
 id TEXT PRIMARY KEY, scope TEXT NOT NULL, created REAL NOT NULL, payload BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS public_interactions_created ON public_interactions(created);
CREATE TABLE IF NOT EXISTS public_session_epochs (
 scope TEXT PRIMARY KEY, epoch INTEGER NOT NULL CHECK(epoch>=0)
);
"""


class PublicMemory:
    def __init__(
        self,
        store,
        *,
        memory_client: MemoryServiceClient | None = None,
        world_client: Zone0WorldClient | None = None,
        owner_client: Zone2OwnerClient | None = None,
    ):
        self.store, self.s = store, store.s
        self._memory_client = memory_client
        self._world_client = world_client
        self._owner_client = owner_client

    def _get_world_client(self) -> Zone0WorldClient | None:
        if self._world_client is not None:
            return self._world_client
        if self._memory_client is not None and self._memory_client.world_enabled:
            return self._memory_client.world_client()
        return None

    def _get_owner_client(self) -> Zone2OwnerClient | None:
        if self._owner_client is not None:
            return self._owner_client
        if self._memory_client is not None and self._memory_client.owner_enabled:
            return self._memory_client.owner_client(system_trusted=True)
        return None

    @property
    def is_remote(self) -> bool:
        return self._get_world_client() is not None

    async def record(self, reply_id, message, members, text, *, expected_epoch):
        if message.kind != "group" or not authorize(message, self.s):
            return False
        scope = self.store.session_scope(message)
        group_name = getattr(message, "group_name", "") or "群 " + message.conversation_id
        speakers = [
            {
                "nickname": m.sender_nickname,
                "platform": m.platform,
                "user_id": m.user_id,
                **({"qq": m.user_id} if m.platform in {"onebot", "qq"} else {}),
                "excerpt": m.text[:240],
            }
            for m in members[:8]
        ]
        bot_reply = text[:400]
        if (world := self._get_world_client()) is not None:
            try:
                return await world.record_public_interaction(
                    reply_id=str(reply_id),
                    scope=scope,
                    expected_epoch=int(expected_epoch),
                    group_name=group_name,
                    platform=message.platform,
                    bot_id=message.bot_id,
                    speakers=speakers,
                    bot_reply=bot_reply,
                    message=message.model_dump(),
                    created_at=time.time(),
                )
            except MemoryServiceError as exc:
                log.debug(
                    "event=public_memory_remote_record_failed code=%s status=%s",
                    exc.code,
                    exc.status_code,
                )
                return False
        data = {
            "message": message.model_dump(),
            "session_epoch": expected_epoch,
            "group_name": group_name,
            "speakers": speakers,
            "bot_reply": bot_reply,
        }
        async with self.store.transaction():
            # The reset tombstone and this insert share one SQLite transaction boundary.
            # An ACK or task that resumes after a reset cannot resurrect the old group.
            await self.store.db.execute(
                "INSERT OR IGNORE INTO public_session_epochs VALUES (?,?)",
                (scope, expected_epoch),
            )
            current = await self.store.one(
                "SELECT epoch FROM public_session_epochs WHERE scope=?", (scope,)
            )
            if current[0] != expected_epoch:
                return False
            await self.store.db.execute(
                "INSERT OR IGNORE INTO public_interactions VALUES (?,?,?,?)",
                (
                    reply_id,
                    scope,
                    time.time(),
                    self.store.vault.seal("public-interaction:" + reply_id, data),
                ),
            )
            await self.store.db.execute(
                "DELETE FROM public_interactions WHERE created<?", (time.time() - 43200,)
            )
            await self.store.db.execute(
                "DELETE FROM public_interactions WHERE id NOT IN "
                "(SELECT id FROM public_interactions ORDER BY created DESC LIMIT 500)"
            )
        return True

    async def recent_for(self, message):
        if message.kind != "private" or not is_persona_owner(message, self.s):
            return []
        reader = self._get_owner_client() or self._get_world_client()
        if reader is not None:
            try:
                rows = await reader.list_public_interactions(
                    platform=message.platform,
                    bot_id=message.bot_id,
                    limit=50,
                    max_age_seconds=43200,
                )
            except MemoryServiceError as exc:
                log.debug(
                    "event=public_memory_remote_recent_failed code=%s status=%s",
                    exc.code,
                    exc.status_code,
                )
                return []
            result = []
            for item in rows:
                if not isinstance(item, dict):
                    continue
                raw_msg = item.get("message")
                if isinstance(raw_msg, dict) and raw_msg:
                    try:
                        origin = Message.model_validate(raw_msg)
                    except Exception:
                        continue
                    if (
                        origin.kind != "group"
                        or (origin.platform, origin.bot_id) != (message.platform, message.bot_id)
                        or not authorize(origin.model_copy(update={"addressed": True}), self.s)
                    ):
                        continue
                elif (item.get("platform"), item.get("bot_id")) != (
                    message.platform,
                    message.bot_id,
                ):
                    continue
                result.append(
                    {
                        "group_name": str(item.get("group_name") or ""),
                        "speakers": list(item.get("speakers") or []),
                        "bot_reply": str(item.get("bot_reply") or ""),
                        "time": float(item.get("time") or 0.0),
                    }
                )
                if len(result) == 15:
                    break
            return result
        async with self.store.lock:
            rows = await self.store.all(
                "SELECT p.id,p.payload,p.created,p.scope,e.epoch FROM public_interactions p "
                "JOIN public_session_epochs e ON e.scope=p.scope WHERE p.created>=? "
                "ORDER BY p.created DESC LIMIT 100",
                (time.time() - 43200,),
            )
        result = []
        for row in rows:
            data = self.store.vault.open("public-interaction:" + row["id"], row["payload"])
            origin = Message.model_validate(data.pop("message"))
            epoch = data.pop("session_epoch", None)
            if (
                origin.kind != "group"
                or (origin.platform, origin.bot_id) != (message.platform, message.bot_id)
                or epoch != row["epoch"]
                or self.store.session_scope(origin) != row["scope"]
                or not authorize(origin.model_copy(update={"addressed": True}), self.s)
            ):
                continue
            data["time"] = row["created"]
            result.append(data)
            if len(result) == 15:
                break
        return result

    async def clear_group_remote(self, message, *, epoch) -> bool:
        if message.kind != "group":
            return False
        world = self._get_world_client()
        if world is None:
            return False
        try:
            await world.clear_public_interactions(
                self.store.session_scope(message), epoch=int(epoch)
            )
            return True
        except MemoryServiceError as exc:
            log.debug(
                "event=public_memory_remote_clear_failed code=%s status=%s",
                exc.code,
                exc.status_code,
            )
            return False

    async def clear_group(self, message, *, epoch):
        if message.kind == "group":
            async with self.store.transaction():
                await self.store.db.execute(
                    "INSERT INTO public_session_epochs VALUES (?,?) "
                    "ON CONFLICT(scope) DO UPDATE SET epoch=MAX(epoch,excluded.epoch)",
                    (self.store.session_scope(message), epoch),
                )
                await self.store.db.execute(
                    "DELETE FROM public_interactions WHERE scope=?",
                    (self.store.session_scope(message),),
                )
            await self.clear_group_remote(message, epoch=epoch)
