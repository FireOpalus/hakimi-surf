"""Comprehensive 3-zone unit & integration tests for unified hakimi-memory integration."""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import unquote

import httpx
import pytest
from pydantic import SecretStr, ValidationError

from hakimi.app import create_app
from hakimi.config import Settings
from hakimi.event_ledger import EventLedger
from hakimi.memory_client import (
    MemoryCircuitOpenError,
    MemoryServiceClient,
    MemoryServiceError,
    canonical_session_scope,
)
from hakimi.memory_hub import capability_for
from hakimi.models import Message
from hakimi.owner_memory import OwnerMemoryStore
from hakimi.public_memory import PublicMemory
from hakimi.security import Rejected, configured_secrets, redact_secrets
from hakimi.service import Service
from hakimi.session_manager import SessionManager
from hakimi.social_policy import _desktop_latest_activity
from tests.fakes import FakeBili, FakeGateway, FakeSender
from tests.test_admin import TOKEN as ADMIN_TOKEN

OWNER_TOK = "tok_surf_owner_secret_9876543210"
SESSION_TOK = "tok_surf_session_secret_1234567890"
WORLD_TOK = "tok_surf_world_secret_5555555555"


def _unified_settings(settings: Settings, **extra: Any) -> Settings:
    return settings.model_copy(
        update={
            "admin_token": SecretStr(ADMIN_TOKEN),
            "owner_qq_id": "20000",
            "onebot_owner_ids": {"20000"},
            "onebot_allowed_users": {"30000"},
            "onebot_allowed_groups": {"40000"},
            "memory_service_url": "http://hakimi-memory:12150",
            "memory_owner_token": SecretStr(OWNER_TOK),
            "memory_session_token": SecretStr(SESSION_TOK),
            "memory_world_token": SecretStr(WORLD_TOK),
            "roaming_enabled": True,
            "enable_antigravity_memory": True,
            "enable_notebook_snapshot": True,
            **extra,
        }
    )


def _msg(
    *,
    user_id: str = "20000",
    kind: str = "private",
    conv_id: str | None = None,
    text: str = "你好",
    event_id: str = "ev-1",
    platform: str = "onebot",
    bot_id: str = "10000",
) -> Message:
    return Message(
        platform=platform,
        bot_id=bot_id,
        user_id=user_id,
        kind=kind,
        conversation_id=conv_id
        if conv_id is not None
        else (user_id if kind == "private" else "40000"),
        event_id=event_id,
        text=text,
        addressed=True,
        created_at=1_796_630_000.0,
    )


class _RecordingMemoryServer:
    """In-memory mock of hakimi-memory validating zone tokens & headers strictly."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.fail_next: int = 0
        self.fail_status: int = 503
        self.session_version: int = 3
        self.ledger_items: dict[str, dict[str, Any]] = {}
        self.public_interactions: list[dict[str, Any]] = []
        self.pending_shares: dict[str, dict[str, Any]] = {}
        self.world_events: list[dict[str, Any]] = []
        self.slices: list[dict[str, Any]] = []
        self.owner_events: list[dict[str, Any]] = []
        self.owner_facts: list[dict[str, Any]] = []

    def _auth_zone(self, req: httpx.Request) -> str | None:
        auth = req.headers.get("authorization", "")
        if auth == f"Bearer {OWNER_TOK}":
            return "owner"
        if auth == f"Bearer {SESSION_TOK}":
            return "session"
        if auth == f"Bearer {WORLD_TOK}":
            return "world"
        return None

    def handler(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path
        zone = self._auth_zone(req)
        raw_body = req.content.decode("utf-8") if req.content else ""
        parsed_body = json.loads(raw_body) if raw_body else None
        self.calls.append(
            {
                "method": req.method,
                "path": path,
                "query": dict(req.url.params),
                "zone": zone,
                "scope_header": req.headers.get("x-hakimi-session-scope"),
                "body": parsed_body,
            }
        )

        if path == "/v1/healthz":
            return httpx.Response(
                200,
                json={
                    "status": "ok",
                    "service": "hakimi-memory",
                    "version": "1.0.0",
                    "uptime_seconds": 42.0,
                },
            )

        if self.fail_next > 0:
            self.fail_next -= 1
            return httpx.Response(
                self.fail_status,
                json={"error": {"code": "store_busy", "message": "transient"}},
            )

        if zone is None:
            return httpx.Response(401, json={"error": {"code": "invalid_token", "message": "bad"}})

        if path == "/v1/status":
            if zone == "owner":
                return httpx.Response(
                    200,
                    json={
                        "status": "ok",
                        "principal": "hakimi_surf_owner",
                        "zone": "owner",
                        "owner": {
                            "events_total": 1611,
                            "events_active": 72,
                            "episodes_count": 77,
                            "total_entries": 120,
                            "active_entries": 108,
                            "superseded_entries": 12,
                            "semantic_entries": 108,
                            "entities_count": 260,
                            "links_count": 48,
                            "notebook_entries": 18,
                            "notes_docs": 4,
                            "vector_coverage": {"events": 0.99, "episodes": 1.0, "facts": 1.0},
                        },
                        "client_activity": {
                            "antigravity_mac": {
                                "latest_timestamp": 1_796_630_400.0,
                                "latest_iso": "2026-12-07T16:00:00+08:00",
                                "latest_tag": "architecture",
                            },
                            "antigravity_cloud": {
                                "latest_timestamp": 1_796_620_000.0,
                                "latest_iso": "2026-12-07T13:06:40+08:00",
                                "latest_tag": "cloud",
                            },
                        },
                        "pipeline": {"summarizer_backend": "openclaw", "openclaw_healthy": True},
                    },
                )
            return httpx.Response(200, json={"status": "ok", "zone": zone})

        # Zone 2 routes strictly reject non-owner tokens
        if path in {
            "/v1/session-context",
            "/v1/events",
            "/v1/facts",
            "/v1/recall",
            "/v1/resonance/probe",
            "/v1/notebook",
        }:
            if zone != "owner":
                return httpx.Response(
                    403, json={"error": {"code": "zone_forbidden", "message": "owner only"}}
                )
            if path == "/v1/session-context":
                return httpx.Response(
                    200,
                    json={
                        "storage": "hakimi-memory",
                        "client": req.url.params.get("client", "qq_private"),
                        "cursor": 1612,
                        "notebook": "## 🌟 灵魂契约\n称呼 BOISER 为主人仅限独占。",
                        "notebook_truncated": False,
                        "recent": [
                            {
                                "id": "mem_agy_1",
                                "timestamp": "2026-12-07 15:50:00",
                                "source_client": "antigravity_mac",
                                "source_badge": "[AGY]",
                                "tag": "thesis",
                                "dialogue": {"user": "写完第三章了", "assistant": "太棒了喵~"},
                            },
                            {
                                "id": "mem_qq_dup",
                                "timestamp": "2026-12-07 15:55:00",
                                "source_client": "qq_private",
                                "source_badge": "[QQ]",
                                "tag": "onebot",
                                "dialogue": {"user": "刚在QQ聊过", "assistant": "嗯嗯"},
                            },
                        ],
                        "resonance": [
                            {
                                "id": "sh_1",
                                "source": "minecraft",
                                "title": "挖到钻石",
                                "summary": "在深层矿洞挖到 8 颗钻石",
                                "score": 0.88,
                            }
                        ],
                        "recalled_facts": [
                            {
                                "id": "om_1",
                                "layer": "episodes",
                                "source": "antigravity_mac",
                                "topic": "stronghold",
                                "text": "之前一起优化过 stronghold-solver",
                            }
                        ],
                    },
                )
            if path == "/v1/events":
                self.owner_events.append(parsed_body)
                return httpx.Response(
                    200,
                    json={
                        "recorded": True,
                        "duplicate": False,
                        "id": f"mem_{len(self.owner_events)}",
                        "dedupe_key": parsed_body["dedupe_key"],
                        "archive_state": "active",
                        "active_event_count": len(self.owner_events),
                        "cursor": 1612 + len(self.owner_events),
                    },
                )
            if path == "/v1/facts":
                fid = f"om_{len(self.owner_facts) + 1}"
                self.owner_facts.append({"id": fid, **parsed_body})
                return httpx.Response(
                    200,
                    json={
                        "id": fid,
                        "superseded_ids": [],
                        "created": True,
                        "heat": 1,
                        "vector_kind": "semantic",
                    },
                )
            if path == "/v1/recall":
                return httpx.Response(
                    200,
                    json={
                        "query": parsed_body["query"],
                        "used_semantic_vector": True,
                        "items": [
                            {
                                "id": "om_99",
                                "layer": "facts",
                                "source": "antigravity_mac",
                                "category": "fact",
                                "topic": "Sefa",
                                "text": "《Sefa》轻小说连载设定",
                                "tags": ["novel"],
                                "entities": ["Sefa"],
                                "score": 0.91,
                                "heat": 4,
                                "created_at": 1_796_000_000.0,
                                "updated_at": 1_796_100_000.0,
                                "valid_from": 1_796_000_000.0,
                                "valid_until": None,
                                "superseded_by": None,
                                "is_active": True,
                                "via_hop": 0,
                            }
                        ],
                    },
                )
            if path == "/v1/resonance/probe":
                return httpx.Response(
                    200,
                    json={
                        "items": [
                            {
                                "id": "om_99",
                                "layer": "facts",
                                "source": "antigravity_mac",
                                "topic": "Sefa",
                                "text": "《Sefa》轻小说世界观",
                                "score": 0.84,
                                "entities": ["Sefa"],
                            }
                        ]
                    },
                )
            if path == "/v1/notebook":
                return httpx.Response(
                    200,
                    json={
                        "entries": [],
                        "evergreen_markdown": "## 🌟 灵魂契约\n统一中枢常青备忘",
                        "pinned_chars": 16,
                        "indexed_chunks": 77,
                    },
                )

        # Zone 1 routes strictly require session token + matching scope header
        if path.startswith("/v1/sessions/"):
            if zone != "session":
                return httpx.Response(
                    403, json={"error": {"code": "zone_forbidden", "message": "session only"}}
                )
            rest = path[len("/v1/sessions/") :]
            scope_seg, _, op = rest.partition("/")
            decoded_scope = unquote(scope_seg)
            if req.headers.get("x-hakimi-session-scope") != decoded_scope:
                return httpx.Response(
                    403, json={"error": {"code": "scope_mismatch", "message": "header mismatch"}}
                )
            if op == "prefetch":
                return httpx.Response(
                    200,
                    json={
                        "enabled": True,
                        "speaker_profile": {"alias": "阿明"},
                        "mentioned_profiles": {"30001": {"alias": "小红"}},
                        "chronicle_recall": ["群友约定周末开黑"],
                    },
                )
            if op == "probe-resonance":
                return httpx.Response(
                    200,
                    json={
                        "items": [
                            {
                                "id": "e:abc123",
                                "source": "dual_memory",
                                "topic": "开黑",
                                "text": "群友约定周末开黑",
                                "score": 0.77,
                                "entities": ["开黑"],
                            }
                        ]
                    },
                )
            if op == "chronicles":
                return httpx.Response(
                    200, json={"recorded": True, "id": "e:11223344556677889900aabb"}
                )
            if op == "slices":
                self.slices.append({"scope": decoded_scope, **parsed_body})
                return httpx.Response(
                    200,
                    json={
                        "slice_id": parsed_body.get("id", "sl-1"),
                        "status": "pending",
                        "duplicate": False,
                    },
                )
            if op == "compress":
                return httpx.Response(
                    200,
                    json={
                        "status": "compressed",
                        "compressed_messages": 6,
                        "profiles_written": 1,
                        "chronicles_written": 1,
                        "requeued_failed": 2 if parsed_body.get("retry_failed") else 0,
                    },
                )
            if op == "view":
                return httpx.Response(
                    200,
                    json={
                        "epoch": 2,
                        "version": self.session_version,
                        "ready": True,
                        "enabled": True,
                        "entries": [
                            {
                                "id": "e:11223344556677889900aabb",
                                "kind": "chronicle",
                                "text": "群友约定周末开黑",
                                "locked": False,
                                "deleted": False,
                                "expires": 0,
                            }
                        ],
                        "jobs": {"done": 2, "failed": 0},
                        "flex_retry": None,
                        "mirror_enabled": False,
                        "mirror": {"last_success": None, "last_error": None, "digest": None},
                    },
                )
            if op == "stats":
                return httpx.Response(
                    200,
                    json={
                        "enabled": True,
                        "epoch": 2,
                        "version": self.session_version,
                        "ready": True,
                        "dual_entries_count": 3,
                        "dual_chars": 95,
                        "archive_failed_slices": 0,
                        "archive_unconfirmed_slices": 0,
                        "flex_retry": None,
                    },
                )
            if op == "entries":
                if parsed_body.get("version") != self.session_version:
                    return httpx.Response(
                        409, json={"error": {"code": "session_changed", "message": "stale"}}
                    )
                self.session_version += 1
                return httpx.Response(
                    200, json={"status": "saved", "version": self.session_version}
                )
            if op == "enable":
                return httpx.Response(200, json={"enabled": bool(parsed_body.get("enabled"))})
            if op == "clear":
                return httpx.Response(
                    200,
                    json={
                        "status": "reset",
                        "epoch": int(parsed_body.get("epoch", 1)),
                        "version": 0,
                    },
                )
            if op == "prune":
                return httpx.Response(
                    200,
                    json={"cold_history_slices": 1, "member_profiles": 0, "chronicle_events": 0},
                )

        # Zone 0 / World routes
        if path == "/v1/world/ledger":
            if req.method == "POST":
                vis = parsed_body.get("visibility", "public")
                if vis == "owner_private" and zone != "owner":
                    return httpx.Response(
                        403, json={"error": {"code": "owner_private_forbidden", "message": "nope"}}
                    )
                eid = f"led_{len(self.ledger_items) + 1}"
                ts = float(parsed_body.get("now") or 1_796_630_000.0)
                due = float(parsed_body.get("due_at") or ts)
                ttl = float(parsed_body.get("ttl_seconds") or 86400.0)
                ev = {
                    "id": eid,
                    "dedupe_key": parsed_body.get("dedupe_key"),
                    "source_module": parsed_body["source_module"],
                    "target_module": parsed_body.get("target_module", ""),
                    "event_type": parsed_body["event_type"],
                    "visibility": vis,
                    "status": "pending",
                    "created_at": ts,
                    "due_at": due,
                    "expires_at": max(ts, due) + ttl,
                    "updated_at": ts,
                    "consumed_at": None,
                    "consumed_by": "",
                    "summary": parsed_body["summary"],
                    "payload": parsed_body.get("payload", {}),
                }
                self.ledger_items[eid] = ev
                return httpx.Response(200, json=ev)
            if req.method == "GET":
                inc_priv = req.url.params.get("include_owner_private", "false") == "true"
                if inc_priv and zone != "owner":
                    return httpx.Response(
                        403, json={"error": {"code": "owner_private_forbidden", "message": "nope"}}
                    )
                lim = max(1, min(int(req.url.params.get("limit", "20")), 50))
                items = [
                    it
                    for it in self.ledger_items.values()
                    if it["status"] == "pending" and (inc_priv or it["visibility"] == "public")
                ][:lim]
                return httpx.Response(
                    200,
                    json={
                        "items": items,
                        "pending_count": len(items),
                        "due_count": len(items),
                        "due_digest": "dig123" if items else "",
                        "next_upcoming": None,
                    },
                )

        if path.startswith("/v1/world/ledger/") and path.endswith("/consume"):
            allow_priv = bool(parsed_body.get("allow_owner_private", False))
            if allow_priv and zone != "owner":
                return httpx.Response(
                    403, json={"error": {"code": "owner_private_forbidden", "message": "nope"}}
                )
            key = unquote(path[len("/v1/world/ledger/") : -len("/consume")])
            for it in self.ledger_items.values():
                if it["status"] == "pending" and (it["id"] == key or it.get("dedupe_key") == key):
                    if it["visibility"] == "owner_private" and not allow_priv:
                        return httpx.Response(200, json={"consumed": False})
                    it["status"] = "consumed"
                    return httpx.Response(200, json={"consumed": True})
            return httpx.Response(200, json={"consumed": False})

        if path == "/v1/world/public-interactions":
            if req.method == "POST":
                if zone != "world":
                    return httpx.Response(
                        403, json={"error": {"code": "zone_forbidden", "message": "world only"}}
                    )
                self.public_interactions.append(parsed_body)
                return httpx.Response(200, json={"recorded": True})
            if req.method == "GET":
                return httpx.Response(
                    200,
                    json={
                        "items": [
                            {
                                "id": it["reply_id"],
                                "scope": it["scope"],
                                "group_name": it["group_name"],
                                "platform": it["platform"],
                                "bot_id": it["bot_id"],
                                "speakers": it["speakers"],
                                "bot_reply": it["bot_reply"],
                                "message": it.get("message", {}),
                                "time": it.get("created_at", 1_796_630_000.0),
                            }
                            for it in self.public_interactions
                        ]
                    },
                )

        if path.startswith("/v1/world/public-interactions/") and req.method == "DELETE":
            if zone != "world":
                return httpx.Response(
                    403, json={"error": {"code": "zone_forbidden", "message": "world only"}}
                )
            scope = unquote(path[len("/v1/world/public-interactions/") :])
            self.public_interactions = [i for i in self.public_interactions if i["scope"] != scope]
            return httpx.Response(
                200, json={"cleared": True, "scope": scope, "epoch": int(req.url.params["epoch"])}
            )

        if path == "/v1/world/pending-shares" and req.method == "POST":
            is_owner = bool(parsed_body.get("is_owner", False))
            if is_owner and zone != "owner":
                return httpx.Response(
                    403, json={"error": {"code": "owner_private_forbidden", "message": "nope"}}
                )
            sid = parsed_body.get("id") or f"sh_{len(self.pending_shares) + 1}"
            self.pending_shares[sid] = {"zone": zone, **parsed_body}
            return httpx.Response(200, json={"id": sid, "status": "pending", "is_owner": is_owner})

        if path.startswith("/v1/world/pending-shares/") and req.method == "PATCH":
            sid = unquote(path[len("/v1/world/pending-shares/") :])
            is_owner = bool(parsed_body.get("is_owner", False))
            if is_owner and zone != "owner":
                return httpx.Response(
                    403, json={"error": {"code": "owner_private_forbidden", "message": "nope"}}
                )
            if sid in self.pending_shares:
                self.pending_shares[sid]["status"] = parsed_body["status"]
            return httpx.Response(
                200, json={"updated": True, "id": sid, "status": parsed_body["status"]}
            )

        if path == "/v1/world/events" and req.method == "POST":
            self.world_events.append({"zone": zone, **parsed_body})
            return httpx.Response(200, json={"id": "we_1", "recorded": True, "duplicate": False})

        if path.startswith("/v1/world/engagement/") and req.method == "POST":
            is_owner = bool(parsed_body.get("is_owner", False))
            if is_owner and zone != "owner":
                return httpx.Response(
                    403, json={"error": {"code": "owner_private_forbidden", "message": "nope"}}
                )
            return httpx.Response(
                200, json={"ok": True, "zone": zone, "is_owner": is_owner, **parsed_body}
            )

        return httpx.Response(404, json={"error": {"code": "not_found", "message": path}})


def test_config_memory_url_validation_and_secret_redaction(settings):
    s = _unified_settings(settings)
    assert s.unified_memory_enabled is True
    assert s.memory_service_url == "http://hakimi-memory:12150"
    secrets = configured_secrets(s)
    assert OWNER_TOK in secrets
    assert SESSION_TOK in secrets
    assert WORLD_TOK in secrets
    redacted = redact_secrets(f"leak {OWNER_TOK} {SESSION_TOK} {WORLD_TOK}", s)
    assert OWNER_TOK not in redacted
    assert SESSION_TOK not in redacted
    assert WORLD_TOK not in redacted

    # Remote plain HTTP must be rejected; HTTPS and internal private IPv4/Docker host allowed.
    for valid_url in (
        "http://172.27.0.10:12150/",
        "http://127.0.0.1:12150",
        "https://memory.boiser-tech.cloud",
    ):
        ok = Settings.model_validate({**settings.model_dump(), "memory_service_url": valid_url})
        assert ok.memory_service_url == valid_url.rstrip("/")

    for bad_url in (
        "http://memory.boiser-tech.cloud",
        "http://hakimi-memory:12150/?token=abc",
        "http://user:pass@hakimi-memory:12150",
    ):
        with pytest.raises(ValidationError):
            Settings.model_validate({**settings.model_dump(), "memory_service_url": bad_url})


async def test_strict_capability_and_token_isolation(settings, store):
    server = _RecordingMemoryServer()
    s = _unified_settings(settings)
    mc = MemoryServiceClient(s, transport=httpx.MockTransport(server.handler))
    try:
        # 1. Group owner, non-owner DM, sandbox, and untrusted None MUST NOT get owner_client.
        owner_group_msg = _msg(user_id="20000", kind="group", conv_id="40000")
        friend_dm_msg = _msg(user_id="30000", kind="private", conv_id="30000")
        owner_dm_msg = _msg(user_id="20000", kind="private", conv_id="20000")

        for forbidden_cap in (
            capability_for(owner_group_msg, s),
            capability_for(friend_dm_msg, s),
            capability_for(owner_dm_msg, s, sandbox=True),
        ):
            with pytest.raises(PermissionError, match="owner_zone_forbidden"):
                mc.owner_client(forbidden_cap)

        with pytest.raises(PermissionError, match="owner_zone_capability_required"):
            mc.owner_client(None)

        # Verified private Owner capability succeeds.
        owner_cap = capability_for(owner_dm_msg, s)
        assert mc.owner_client(owner_cap) is not None

        # 2. Zone 1 & Zone 0 clients physically never hold owner_token.
        sess_client = mc.session_client()
        world_client = mc.world_client()
        assert sess_client is not None and world_client is not None
        sess_slots = [getattr(sess_client._http, slot) for slot in sess_client._http.__slots__]
        world_slots = [getattr(world_client._http, slot) for slot in world_client._http.__slots__]
        assert OWNER_TOK not in repr(vars(sess_client))
        assert OWNER_TOK not in repr(sess_slots)
        assert OWNER_TOK not in repr(vars(world_client))
        assert OWNER_TOK not in repr(world_slots)

        # SessionManager & DualMemory never accept/hold MemoryServiceClient or owner_token.
        sm = SessionManager(s, store, session_client=sess_client, world_client=world_client)
        assert not hasattr(sm, "memory_client")
        assert OWNER_TOK not in repr(vars(sm.dual))

        # 3. Zone0WorldClient refuses owner_private ledger and is_owner=True shares locally.
        with pytest.raises(PermissionError, match="world_client_owner_private_forbidden"):
            await world_client.post_ledger(
                source_module="test",
                event_type="note",
                summary="secret",
                visibility="owner_private",
            )
        with pytest.raises(PermissionError, match="world_client_owner_share_forbidden"):
            await world_client.upsert_pending_share(
                {"target_scope": "owner:20000", "is_owner": True, "expires_at": 9999999999.0}
            )
        # Path traversal segments are rejected before any HTTP call.
        with pytest.raises(ValueError, match="invalid_path_segment"):
            await world_client.consume_ledger("..")
        assert server.calls == []

        # Engagement updates carry explicit is_owner matching their physical zone.
        owner_client = mc.owner_client(owner_cap)
        assert owner_client is not None
        owner_eng = await owner_client.post_engagement("owner:20000", action="shared", now=100.0)
        world_eng = await world_client.post_engagement("onebot:40000", action="shared", now=100.0)
        assert owner_eng["is_owner"] is True and owner_eng["zone"] == "owner"
        assert world_eng["is_owner"] is False and world_eng["zone"] == "world"
    finally:
        await mc.close()


async def test_zone2_owner_hub_recall_writes_and_desktop_activity(settings, store, tmp_path):
    server = _RecordingMemoryServer()
    s = _unified_settings(settings)
    mc = MemoryServiceClient(s, transport=httpx.MockTransport(server.handler))
    svc = Service(s, store, FakeGateway(), FakeBili(), FakeSender(), memory_client=mc)
    hub = svc.memory_hub
    await svc.owner_memory.initialize()

    try:
        owner_dm = _msg(
            user_id="20000", kind="private", text="论文第三章怎么改？", event_id="dm-42"
        )
        owner_group = _msg(user_id="20000", kind="group", conv_id="40000", text="群里聊聊天")

        # Group turn (even by BOISER!) MUST ONLY call Zone 1/Zone 0, NEVER Zone 2 or Self.
        group_ctx = await hub.recall_context(owner_group, "开黑", mode="chat", recall=True)
        assert "dual_memory_data" in group_ctx
        assert "owner_core_memory" not in group_ctx
        assert "owner_memories" not in group_ctx
        assert all(c["zone"] in {"session", "world"} for c in server.calls)
        assert not any(c["zone"] in {"owner", "self"} for c in server.calls)
        assert server.calls[0]["scope_header"] == canonical_session_scope(owner_group, s.namespace)

        # Private Owner turn writes full scrubbed event to Layer 0 /v1/events with owner_token.
        server.calls.clear()
        assert hub.record_turn_recap(owner_dm, "我们可以先润色摘要~") is True
        assert (
            hub.record_quick_recap("voice_companion", "喝点水 -> 好哒喵", private_owner=True)
            is True
        )
        assert (
            hub.record_quick_recap("screen_watch", "刚才在看论文排版", private_owner=True) is True
        )
        await hub.drain_background_writes(max_wait=3.0)
        assert len(server.owner_events) == 3
        assert server.owner_events[0]["source_client"] == "qq_private"
        assert "论文第三章怎么改" in server.owner_events[0]["dialogue"]["user"]
        assert server.owner_events[1]["source_client"] == "voice"
        assert server.owner_events[1]["dialogue"] == {"user": "喝点水", "assistant": "好哒喵"}
        assert server.owner_events[2]["dialogue"]["user"].strip() != ""
        assert "论文排版" in server.owner_events[2]["dialogue"]["assistant"]

        # Private Owner chat recall hits /v1/session-context via owner_token (skipping the
        # redundant /v1/recall RPC) and filters duplicate same-platform turns.
        server.calls.clear()
        chat_ctx = await hub.recall_context(owner_dm, "Sefa", mode="chat", recall=True)
        assert "owner_core_memory" in chat_ctx
        assert "灵魂契约" in chat_ctx["owner_core_memory"]["pinned_vows_and_memos"]
        cross_turns = chat_ctx["owner_core_memory"]["recent_computer_chats"]
        assert len(cross_turns) == 1
        assert cross_turns[0]["badge"] == "[AGY]"
        assert chat_ctx["owner_resonance_hints"][0]["title"] == "挖到钻石"
        assert chat_ctx["owner_recalled_memories"][0]["title"] == "stronghold"
        assert "owner_memories" not in chat_ctx
        assert not any(c["path"] == "/v1/recall" for c in server.calls)

        # Desktop activity uses Zone 2 /v1/status instead of Antigravity_Memory filesystem.
        act = await _desktop_latest_activity(svc)
        assert act["enabled"] is True
        assert act["latest_timestamp"] == 1_796_630_400.0
        assert act["latest_tag"] == "architecture"

        # Experience write routes owner_private fact to /v1/facts with owner_token.
        exp_res = await hub.record_experience(
            "voice_companion",
            "讨论了开题答辩路线图",
            visibility="owner_private",
            event_type="companion_recap",
            dedupe_key="vc-1",
            entities=("开题答辩",),
            owner_message=owner_dm,
        )
        assert exp_res.owner_memory_id == "om_1"
        assert server.owner_facts[0]["entities"] == ["开题答辩"]
    finally:
        await hub.close()
        await mc.close()


async def test_zone1_dual_memory_compressor_and_clear(settings, store):
    server = _RecordingMemoryServer()
    s = _unified_settings(settings)
    mc = MemoryServiceClient(s, transport=httpx.MockTransport(server.handler))
    svc = Service(s, store, FakeGateway(), FakeBili(), FakeSender(), memory_client=mc)

    try:
        group_msg = _msg(user_id="30000", kind="group", conv_id="40000", text="周末开黑吗")
        expected_scope = canonical_session_scope(group_msg, s.namespace)
        assert expected_scope == f"{s.namespace}:onebot:10000:group:40000"

        # Prefetch & resonance probe use Zone 1 session_token + X-Hakimi-Session-Scope.
        pre = await svc.sessions.dual.prefetch(
            group_msg, "开黑", recall=True, related_user_ids=("30001",)
        )
        assert pre["speaker_profile"] == {"alias": "阿明"}
        assert pre["mentioned_profiles"] == {"30001": {"alias": "小红"}}
        assert pre["chronicle_recall"] == ["群友约定周末开黑"]

        res_hits = await svc.sessions.dual.probe_resonance(group_msg, "开黑", limit=2)
        assert res_hits[0]["id"] == "e:abc123"

        # Chronicle write, view, stats, edit (including 409 version conflict -> Rejected).
        assert await svc.sessions.dual.record_chronicle(
            group_msg, topic="开黑", text="周六晚上集合", tags=("游戏",)
        )
        view = await svc.sessions.dual.view(group_msg)
        assert view["ready"] is True and view["version"] == 3
        stats = await svc.sessions.dual.stats(group_msg)
        assert stats["dual_entries_count"] == 3

        with pytest.raises(Rejected, match="session_changed"):
            await svc.sessions.dual.edit(
                group_msg, "e:11223344556677889900aabb", version=1, action="edit", text="改"
            )
        saved = await svc.sessions.dual.edit_many(
            group_msg,
            [
                {
                    "id": "e:11223344556677889900aabb",
                    "action": "edit",
                    "text": "周日晚上集合",
                    "expires": None,
                    "unexpected_extra": "dropped",
                }
            ],
            version=3,
        )
        assert saved == {"status": "saved", "version": 4}
        put_call = [c for c in server.calls if c["method"] == "PUT"][-1]
        assert put_call["body"]["edits"] == [
            {
                "id": "e:11223344556677889900aabb",
                "action": "edit",
                "text": "周日晚上集合",
                "expires": 0.0,
            }
        ]

        # Local cold slice pushes idempotently to /v1/sessions/{scope}/slices & compress delegates
        # (both forced and background extraction trigger POST /compress).
        await svc.sessions.remember(group_msg, "第一条消息", "收到喵")
        comp_res = await svc.compressor.compress(group_msg, force=True, retry_failed=True)
        assert comp_res["status"] == "compressed"
        assert comp_res["requeued_failed"] == 2
        assert len(server.slices) == 1
        assert server.slices[0]["scope"] == expected_scope

        await svc.sessions.remember(group_msg, "第二条消息", "好哒喵")
        await svc.sessions.dual.snapshot_cold(group_msg, force=True)
        bg_res = await svc.compressor.extract(group_msg, force=False, background=True)
        assert bg_res["status"] == "compressed"
        compress_calls = [c for c in server.calls if c["path"].endswith("/compress")]
        assert len(compress_calls) == 2
        assert compress_calls[1]["body"]["force"] is False

        # Clear resets Zone 1 session AND clears Zone 0 public-interactions with world_token.
        await svc.sessions.clear(group_msg)
        clear_calls = [c for c in server.calls if c["path"].endswith("/clear")]
        pub_del_calls = [c for c in server.calls if c["method"] == "DELETE"]
        assert len(clear_calls) == 1 and clear_calls[0]["zone"] == "session"
        assert len(pub_del_calls) == 1 and pub_del_calls[0]["zone"] == "world"
        # ZERO owner_token calls happened anywhere in Zone 1 workflow!
        assert not any(c["zone"] == "owner" for c in server.calls)
    finally:
        await mc.close()


async def test_zone0_ledger_public_memory_and_resonance_sync(settings, store):
    server = _RecordingMemoryServer()
    s = _unified_settings(settings)
    mc = MemoryServiceClient(s, transport=httpx.MockTransport(server.handler))
    try:
        # 1. EventLedger splits public (world_token) vs owner_private (owner_token) strictly.
        ledger = EventLedger(s, store, memory_client=mc)
        await ledger.initialize()

        pub_ev = await ledger.post("farm", "crop_ready", "草莓成熟了", visibility="public")
        priv_ev = await ledger.post(
            "owner_chat", "owner_commitment", "私密提醒", visibility="owner_private"
        )
        assert pub_ev.visibility == "public"
        assert priv_ev.visibility == "owner_private"

        public_only = await ledger.read(include_owner_private=False)
        assert [e.id for e in public_only] == [pub_ev.id]
        pending_cnt, due_cnt = await ledger.status_counts(1_796_630_100.0)
        assert (pending_cnt, due_cnt) == (2, 2)
        all_items, digest, _ = await ledger.planner_state(1_796_630_100.0)
        assert len(all_items) == 2 and digest == "dig123"

        # Public consume uses world_token; cannot consume owner_private!
        assert await ledger.consume(priv_ev.id, consumer="farm", allow_owner_private=False) is False
        assert (
            await ledger.consume(priv_ev.id, consumer="planner", allow_owner_private=True) is True
        )
        assert await ledger.consume(pub_ev.id, consumer="farm", allow_owner_private=False) is True

        # Verify exact token routing for public vs owner_private ledger posts.
        post_calls = [
            c for c in server.calls if c["path"] == "/v1/world/ledger" and c["method"] == "POST"
        ]
        assert post_calls[0]["zone"] == "world"
        assert post_calls[1]["zone"] == "owner"

        # 2. PublicMemory uses world_token for group ops & enforces owner DM for recent_for.
        pub_mem = PublicMemory(store, memory_client=mc)
        g_msg = _msg(user_id="30000", kind="group", conv_id="40000", text="群里好热闹")
        o_dm = _msg(user_id="20000", kind="private", conv_id="20000")
        f_dm = _msg(user_id="30000", kind="private", conv_id="30000")

        assert (
            await pub_mem.record("rep-1", g_msg, [g_msg], "哈哈我也来凑热闹", expected_epoch=1)
            is True
        )
        assert await pub_mem.recent_for(f_dm) == []
        recent = await pub_mem.recent_for(o_dm)
        assert len(recent) == 1 and recent[0]["bot_reply"] == "哈哈我也来凑热闹"
        await pub_mem.clear_group(g_msg, epoch=2)
        assert server.public_interactions == []
    finally:
        await mc.close()


async def test_circuit_breaker_safe_degradation_and_recovery(settings):
    server = _RecordingMemoryServer()
    server.fail_next = 3
    now_mono = [100.0]
    s = _unified_settings(settings)
    mc = MemoryServiceClient(
        s,
        transport=httpx.MockTransport(server.handler),
        clock=lambda: now_mono[0],
        failure_threshold=3,
        base_cooldown=15.0,
    )
    try:
        owner = mc.owner_client(system_trusted=True)
        assert owner is not None
        for _ in range(3):
            with pytest.raises(MemoryServiceError):
                await owner.recall("test")

        # 4th call fails fast via circuit breaker without sending HTTP!
        before = len(server.calls)
        with pytest.raises(MemoryCircuitOpenError):
            await owner.recall("test")
        assert len(server.calls) == before
        assert mc.diagnostics()["circuit_open"] is True

        # OwnerMemoryStore degrades gracefully to empty list when circuit is open.
        om = OwnerMemoryStore(s, remote_client=owner)
        assert await om.recall("test") == []

        # Advance clock past cooldown -> half-open probe succeeds and closes circuit.
        now_mono[0] += 20.0
        hits = await om.recall("Sefa")
        assert len(hits) == 1 and hits[0]["topic"] == "Sefa"
        assert mc.diagnostics()["circuit_open"] is False

        # HTTP 503 provider_unavailable (upstream LLM hiccup) must NOT trip the shared breaker.
        def llm_blip_handler(_req: httpx.Request) -> httpx.Response:
            return httpx.Response(
                503, json={"error": {"code": "provider_unavailable", "message": "llm busy"}}
            )

        mc_blip = MemoryServiceClient(
            s,
            transport=httpx.MockTransport(llm_blip_handler),
            failure_threshold=2,
        )
        try:
            sess = mc_blip.session_client()
            assert sess is not None
            for _ in range(4):
                with pytest.raises(MemoryServiceError, match="provider_unavailable"):
                    await sess.compress("home:onebot:10000:group:40000", force=True)
            assert mc_blip.diagnostics()["circuit_open"] is False
            assert mc_blip.diagnostics()["consecutive_failures"] == 0
        finally:
            await mc_blip.close()
    finally:
        await mc.close()


async def test_legacy_drive_retirement_and_admin_unified_endpoints(settings):
    server = _RecordingMemoryServer()
    s = _unified_settings(settings)
    app = create_app(s, gateway_factory=lambda *_: FakeGateway(), start_workers=False)

    async with app.router.lifespan_context(app):
        svc = app.state.service
        await svc.memory_client.close()
        mc = MemoryServiceClient(s, transport=httpx.MockTransport(server.handler))
        svc.memory_client = mc
        svc.owner_memory._remote_client = mc.owner_client(system_trusted=True)

        # SurfMirror and owner_notebook legacy Drive workers are cleanly retired.
        surf_mod = svc.modules.systems["surf_mirror"]
        nb_mod = svc.modules.systems["owner_notebook"]
        assert surf_mod.drive_permitted is False
        assert surf_mod.workers() == ()
        assert nb_mod.workers() == ()
        assert "统一记忆中枢" in (await surf_mod.status())["detail"]
        assert "统一记忆中枢" in (await nb_mod.status())["detail"]

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:12141",
            headers={"Authorization": "Bearer " + ADMIN_TOKEN},
        ) as client:
            # /admin/api/memory/unified exposes non-secret status across all 3 zones.
            resp = await client.get("/admin/api/memory/unified")
            assert resp.status_code == 200
            raw_text = resp.text
            assert OWNER_TOK not in raw_text
            assert SESSION_TOK not in raw_text
            assert WORLD_TOK not in raw_text
            data = resp.json()
            assert data["enabled"] is True
            assert data["healthy"] is True
            assert data["zones"]["owner"]["configured"] is True
            assert data["zones"]["session"]["configured"] is True
            assert data["zones"]["world"]["configured"] is True
            assert data["owner"]["events_total"] == 1611
            assert data["pipeline"]["summarizer_backend"] == "openclaw"
            assert data["legacy_retired"]["owner_cloud_memory"] is True
            assert data["legacy_retired"]["surf_mirror"] is True

            # /admin/api/notebook surfaces unified_memory preview instead of Drive bridge.
            nb_resp = await client.get("/admin/api/notebook")
            assert nb_resp.status_code == 200
            nb_json = nb_resp.json()
            assert nb_json["unified_memory"]["enabled"] is True
            assert "统一中枢常青备忘" in nb_json["unified_memory"]["pinned_text"]
            assert "antigravity_memory" not in nb_json


async def test_share_resonance_mirrors_owner_and_group_shares_with_zone_tokens(settings, store):
    server = _RecordingMemoryServer()
    s = _unified_settings(settings)
    mc = MemoryServiceClient(s, transport=httpx.MockTransport(server.handler))
    svc = Service(s, store, FakeGateway(), FakeBili(), FakeSender(), memory_client=mc)
    await svc.owner_memory.initialize()
    await svc.share_resonance.initialize()

    try:
        now = 1_796_630_000.0
        owner_sid, _, owner_created, _ = await svc.share_resonance._persist_pending_share(
            target_scope="owner:20000",
            is_owner=True,
            impulse=0.88,
            novelty=0.8,
            resolved_topic_key="sefa_update",
            source_event_id="ev-sefa-1",
            experience={
                "source": "bilibili",
                "event_type": "bili_video_watched",
                "title": "Sefa 设定解析",
                "summary": "发现一个和 Sefa 很像的世界观设定",
                "ref": "BV1xx",
            },
            memories=[{"id": "om_99", "topic": "Sefa", "text": "《Sefa》", "score": 0.84}],
            now=now,
        )
        group_sid, _, group_created, _ = await svc.share_resonance._persist_pending_share(
            target_scope="onebot:40000",
            is_owner=False,
            impulse=0.72,
            novelty=0.6,
            resolved_topic_key="group_game",
            source_event_id="ev-game-1",
            experience={
                "source": "minecraft",
                "event_type": "mc_rare_find",
                "title": "发现钻石矿脉",
                "summary": "在深板岩层发现 12 颗钻石",
                "ref": "mc-1",
            },
            memories=[{"id": "e:abc123", "topic": "开黑", "text": "周末开黑", "score": 0.77}],
            now=now,
        )
        assert owner_created is True
        assert group_created is True
        assert server.pending_shares[owner_sid]["zone"] == "owner"
        assert server.pending_shares[owner_sid]["is_owner"] is True
        assert server.pending_shares[group_sid]["zone"] == "world"
        assert server.pending_shares[group_sid]["is_owner"] is False

        assert await svc.share_resonance.mark_delivered(owner_sid, now=now + 10) is True
        assert await svc.share_resonance.mark_delivered(group_sid, now=now + 15) is True
        assert server.pending_shares[owner_sid]["status"] == "delivered"
        assert server.pending_shares[group_sid]["status"] == "delivered"
    finally:
        await mc.close()


async def test_zone1_remote_prefetch_forwards_raw_recall_and_prune_default(settings, store):
    calls: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8")) if req.content else {}
        calls.append({"path": req.url.path, "body": body})
        if req.url.path.endswith("/prefetch"):
            return httpx.Response(
                200,
                json={
                    "enabled": True,
                    "speaker_profile": {"alias": "阿明"},
                    "chronicle_recall": ["群友约定周末开黑"],
                    "raw_recall": ["[12-15 21:30] 群友甲: 路由开源库叫 LiteLLM"],
                },
            )
        if req.url.path.endswith("/prune"):
            return httpx.Response(
                200,
                json={"cold_history_slices": 0, "member_profiles": 0, "chronicle_events": 0},
            )
        return httpx.Response(404, json={"error": {"code": "not_found", "message": "404"}})

    s = _unified_settings(settings)
    mc = MemoryServiceClient(s, transport=httpx.MockTransport(handler))
    try:
        sessions = SessionManager(s, store, session_client=mc.session_client())
        grp_msg = _msg(user_id="30000", kind="group", conv_id="40000", text="LiteLLM")
        pre = await sessions.dual.prefetch(grp_msg, "LiteLLM", recall=True)
        assert pre["chronicle_recall"] == ["群友约定周末开黑"]
        assert pre["raw_recall"] == ["[12-15 21:30] 群友甲: 路由开源库叫 LiteLLM"]

        res = await sessions.dual.prune_remote(grp_msg, now=1_797_000_000.0)
        assert res == {"cold_history_slices": 0, "member_profiles": 0, "chronicle_events": 0}
        prune_call = next(c for c in calls if c["path"].endswith("/prune"))
        assert "cold_slice_days" not in prune_call["body"]
    finally:
        await mc.close()
