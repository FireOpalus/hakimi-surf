"""Tests for `song_remote` routing Bilibili search through `bilibili_surf` `bili.search` RPC."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import SecretStr

from hakimi.app import create_app
from hakimi.security import Rejected
from hakimi.songs import SongLibrary
from hakimi_plugin_sdk import (
    ActionSpec,
    HakimiPluginClient,
    PluginRpcError,
    PluginRuntimeConfig,
    ToolCallResult,
)
from tests.fakes import FakeGateway


class _DuplexWsEndpoint:
    def __init__(self, rx: asyncio.Queue[str | None], tx: asyncio.Queue[str | None]) -> None:
        self._rx = rx
        self._tx = tx
        self.closed = False

    async def send(self, raw: str) -> None:
        if self.closed:
            raise RuntimeError("ws_closed")
        await self._tx.put(raw)

    async def recv(self) -> str:
        item = await self._rx.get()
        if item is None:
            raise RuntimeError("ws_eof")
        return item

    receive = recv
    send_text = send
    receive_text = recv

    async def close(self, code: int = 1000) -> None:
        del code
        if not self.closed:
            self.closed = True
            await self._tx.put(None)
            await self._rx.put(None)


def _make_duplex_ws() -> tuple[_DuplexWsEndpoint, _DuplexWsEndpoint]:
    q_a_to_b: asyncio.Queue[str | None] = asyncio.Queue()
    q_b_to_a: asyncio.Queue[str | None] = asyncio.Queue()
    return _DuplexWsEndpoint(q_a_to_b, q_b_to_a), _DuplexWsEndpoint(q_b_to_a, q_a_to_b)


class _FakeColabCompute:
    def __init__(self) -> None:
        self.inbox_uploads: list[tuple[str, bytes, str]] = []

    def configured(self) -> bool:
        return True

    async def upload_drive_inbox(
        self, filename: str, raw: bytes, *, mime_type: str = "application/octet-stream"
    ) -> dict[str, Any]:
        self.inbox_uploads.append((filename, raw, mime_type))
        return {"file_id": f"inbox-{len(self.inbox_uploads)}", "name": filename, "size": len(raw)}


class _FakeBiliProxy:
    def __init__(self, handler: Any, *, enabled: bool = True) -> None:
        self.enabled = enabled
        self._handler = handler
        self.calls: list[tuple[str, dict[str, Any], float]] = []

    async def call_raw_rpc(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = 15.0,  # noqa: ASYNC109
    ) -> Any:
        payload = dict(params or {})
        self.calls.append((method, payload, float(timeout)))
        res = self._handler(method, payload)
        if asyncio.iscoroutine(res):
            return await res
        return res


class _FakeDualPluginBus:
    """Stub PluginBus modeling both `bilibili_surf` (RPC) and `song_finder` (invoke_tool)."""

    def __init__(
        self,
        *,
        bili_handler: Any = None,
        bili_online: bool = True,
        bili_enabled: bool = True,
        finder_online: bool = True,
        provider_order: list[str] | None = None,
        finder_search_handler: Any = None,
        finder_fetch_handler: Any = None,
    ) -> None:
        self.bili_online = bili_online
        self.finder_online = finder_online
        self.provider_order = (
            list(provider_order) if provider_order is not None else ["bilibili_public"]
        )
        self.bili_proxy = _FakeBiliProxy(
            bili_handler or (lambda _m, _p: {"items": []}),
            enabled=bili_enabled,
        )
        self._sessions: dict[str, Any] = {
            "bilibili_surf": SimpleNamespace(
                ready=bili_online,
                closed=not bili_online,
                proxy=self.bili_proxy,
            )
        }
        self._finder_search_handler = finder_search_handler
        self._finder_fetch_handler = finder_fetch_handler
        self.finder_calls: list[tuple[str, str, dict[str, Any]]] = []

    def is_plugin_online(self, plugin_id: str, *, require_enabled: bool = True) -> bool:
        if plugin_id == "bilibili_surf":
            if not self.bili_online:
                return False
            return (not require_enabled) or self.bili_proxy.enabled
        if plugin_id == "song_finder":
            return self.finder_online
        return False

    def has_tool(self, plugin_id: str, action_name: str, *, require_enabled: bool = True) -> bool:
        del require_enabled
        return (
            self.finder_online
            and plugin_id == "song_finder"
            and action_name in {"song_finder.search", "song_finder.fetch_source"}
        )

    def get_plugin_runtime_status(
        self, plugin_id: str, *, require_enabled: bool = True
    ) -> dict[str, Any] | None:
        del require_enabled
        if plugin_id != "song_finder" or not self.finder_online:
            return None
        return {
            "online": True,
            "node_region": "CN",
            "status": {
                "node_region": "CN",
                "provider_order": list(self.provider_order),
                "providers": {},
            },
        }

    async def invoke_tool(
        self,
        plugin_id: str,
        action_name: str,
        args: dict[str, Any],
        **_kwargs: Any,
    ) -> ToolCallResult:
        self.finder_calls.append((plugin_id, action_name, dict(args)))
        if action_name == "song_finder.search":
            if self._finder_search_handler is not None:
                res = self._finder_search_handler(dict(args))
                return await res if asyncio.iscoroutine(res) else res
            return ToolCallResult(
                data={
                    "candidates": [
                        {
                            "candidate_id": "youtube:dQw4w9WgXcQ",
                            "provider": "youtube",
                            "title": f"{args.get('title') or args.get('query')} Official Audio",
                            "uploader": "Fallback Topic",
                            "duration_sec": 212.0,
                            "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                            "score": 5.0,
                        }
                    ],
                    "provider_used": "youtube",
                    "skipped_providers": {},
                }
            )
        if action_name == "song_finder.fetch_source":
            if self._finder_fetch_handler is not None:
                res = self._finder_fetch_handler(dict(args))
                return await res if asyncio.iscoroutine(res) else res
            cid = str(args.get("candidate_id") or "fallback")
            raw = f"AUDIO:{cid}".encode()
            provider = "youtube" if cid.startswith("youtube:") else "bilibili_public"
            return ToolCallResult(
                data={
                    "provider": provider,
                    "sha256": hashlib.sha256(raw).hexdigest(),
                    "filename": f"{args.get('title') or 'track'}.m4a",
                },
                blob=raw,
                blob_mime_type="audio/mp4",
                blob_filename=f"{args.get('title') or 'track'}.m4a",
            )
        raise AssertionError(f"unexpected action: {action_name}")


async def test_search_remote_sources_via_bili_rpc_primary_views_and_filtering(store) -> None:
    def _bili_search(_method: str, params: dict[str, Any]) -> dict[str, Any]:
        assert _method == "bili.search"
        assert params == {
            "keyword": "Anna 枝垂樱",
            "search_type": "video",
            "page": 1,
            "limit": 12,
        }
        return {
            "keyword": params["keyword"],
            "search_type": "video",
            "page": 1,
            "items": [
                {
                    "bvid": "BV1aa411c7mA",
                    "title": "【AI suis】枝垂樱",
                    "author": "AI音乐站",
                    "duration": "3:35",
                    "views": 800_000,
                },
                {
                    "bvid": "BV1bb411c7mB",
                    "title": "枝垂樱 翻唱 吉他弹唱",
                    "author": "CoverUp",
                    "duration": "3:40",
                    "views": 200_000,
                },
                {
                    "bvid": "BV1cc411c7mC",
                    "title": "枝垂樱 片段",
                    "author": "ShortClip",
                    "duration": "0:42",
                    "views": 500_000,
                },
                {
                    "bvid": "BV1dd411c7mD",
                    "title": "Anna塔罗：四月运势占卜",
                    "author": "塔罗馆",
                    "duration": "4:05",
                    "views": 50_000,
                },
                {
                    "bvid": "BV1ee411c7mE",
                    "title": "Anna《枝垂桜》Hi-Res无损音质",
                    "author": "LowViewUp",
                    "duration": "3:31",
                    "views": 2_000,
                },
                {
                    "bvid": "BV1ff411c7mF",
                    "title": "Anna《枝垂桜》Hi-Res无损音质",
                    "author": "HighViewUp",
                    "duration": "3:31",
                    "views": 1_500_000,
                },
            ],
        }

    bus = _FakeDualPluginBus(bili_handler=_bili_search, provider_order=["bilibili_public"])
    lib = SongLibrary(store, compute=_FakeColabCompute(), plugin_bus=bus)
    await lib.initialize()

    res = await lib.search_remote_sources("枝垂樱", title="枝垂樱", artist="Anna", limit=6)
    assert len(bus.bili_proxy.calls) == 1
    assert bus.finder_calls == []
    assert res["provider_used"] == "bilibili_public"
    assert res["skipped_providers"] == {}

    cands = res["candidates"]
    cids = [c["candidate_id"] for c in cands]
    assert "bilibili_public:BV1aa411c7mA" not in cids  # AI cover rejected
    assert "bilibili_public:BV1bb411c7mB" not in cids  # human cover rejected
    assert "bilibili_public:BV1cc411c7mC" not in cids  # <60s rejected
    assert cids[0] == "bilibili_public:BV1ff411c7mF"  # 1.5M views tiebreaker wins
    assert cids[1] == "bilibili_public:BV1ee411c7mE"
    assert cands[0]["score"] > cands[1]["score"]
    if "bilibili_public:BV1dd411c7mD" in cids:
        assert cids.index("bilibili_public:BV1dd411c7mD") > 1
        assert cands[-1]["score"] < 0
    assert set(cands[0].keys()) == {
        "candidate_id",
        "provider",
        "title",
        "uploader",
        "duration_sec",
        "url",
        "score",
    }


async def test_search_remote_sources_bili_rpc_artist_to_pure_title_fallback(store) -> None:
    def _bili_search(_method: str, params: dict[str, Any]) -> dict[str, Any]:
        kw = params["keyword"]
        if kw == "Anna 枝垂樱":
            # Only AI/cover noise on primary search -> triggers pure-title fallback
            return {
                "items": [
                    {
                        "bvid": "BV1aa411c7mA",
                        "title": "【AI suis】枝垂樱",
                        "author": "AIUp",
                        "duration": "3:31",
                        "views": 500_000,
                    },
                    {
                        "bvid": "BV1bb411c7mB",
                        "title": "枝垂樱 翻唱",
                        "author": "CoverUp",
                        "duration": "3:30",
                        "views": 100_000,
                    },
                ]
            }
        assert kw == "枝垂樱"
        return {
            "items": [
                {
                    "bvid": "BV1Q541167Qg",
                    "title": "《枝垂桜》无损音质",
                    "author": "OtherSinger",
                    "duration": "3:31",
                    "views": 20_000,
                },
                {
                    "bvid": "BV1cZRXBdERz",
                    "title": "Anna《枝垂桜》无损音质",
                    "author": "MusicStation",
                    "duration": "3:31",
                    "views": 20_000,
                },
            ]
        }

    bus = _FakeDualPluginBus(bili_handler=_bili_search, provider_order=["bilibili_public"])
    lib = SongLibrary(store, compute=_FakeColabCompute(), plugin_bus=bus)
    await lib.initialize()

    res = await lib.search_remote_sources("枝垂樱", title="枝垂樱", artist="Anna", limit=6)
    assert [call[1]["keyword"] for call in bus.bili_proxy.calls] == ["Anna 枝垂樱", "枝垂樱"]
    assert bus.finder_calls == []
    assert res["provider_used"] == "bilibili_public"
    # Artist scoring preserved on fallback -> Anna candidate outranks non-Anna candidate
    assert res["candidates"][0]["candidate_id"] == "bilibili_public:BV1cZRXBdERz"
    assert res["candidates"][1]["candidate_id"] == "bilibili_public:BV1Q541167Qg"
    assert res["candidates"][0]["score"] > res["candidates"][1]["score"]

    # Also verify fallback triggers when primary only returned unrelated negative-score tarot video
    def _tarot_only_then_song(_method: str, params: dict[str, Any]) -> dict[str, Any]:
        if params["keyword"] == "Anna 枝垂樱":
            return {
                "items": [
                    {
                        "bvid": "BV1dd411c7mD",
                        "title": "Anna塔罗：四月运势",
                        "author": "塔罗小屋",
                        "duration": "4:00",
                        "views": 1_000,
                    }
                ]
            }
        return {
            "items": [
                {
                    "bvid": "BV1cZRXBdERz",
                    "title": "Anna《枝垂桜》Hi-Res无损音质双语字幕MV",
                    "author": "MusicUp",
                    "duration": "3:31",
                    "views": 50_000,
                }
            ]
        }

    bus2 = _FakeDualPluginBus(
        bili_handler=_tarot_only_then_song, provider_order=["bilibili_public"]
    )
    lib2 = SongLibrary(store, compute=_FakeColabCompute(), plugin_bus=bus2)
    await lib2.initialize()
    res2 = await lib2.search_remote_sources("Anna 枝垂樱", artist="Anna", limit=6)
    assert [call[1]["keyword"] for call in bus2.bili_proxy.calls] == ["Anna 枝垂樱", "枝垂樱"]
    assert res2["candidates"][0]["candidate_id"] == "bilibili_public:BV1cZRXBdERz"


async def test_search_remote_sources_bili_rpc_empty_respects_provider_order(store) -> None:
    empty_bili = lambda _m, _p: {"items": []}  # noqa: E731

    # 1) Bilibili-only provider_order -> do NOT double-hit song_finder.search
    bus_cn = _FakeDualPluginBus(bili_handler=empty_bili, provider_order=["bilibili_public"])
    lib_cn = SongLibrary(store, compute=_FakeColabCompute(), plugin_bus=bus_cn)
    await lib_cn.initialize()
    res_cn = await lib_cn.search_remote_sources("冷门曲", strategy="auto")
    assert len(bus_cn.bili_proxy.calls) == 1
    assert bus_cn.finder_calls == []
    assert res_cn["candidates"] == []
    assert res_cn["provider_used"] == ""
    assert res_cn["skipped_providers"] == {"bilibili_public": "no_clean_candidates"}

    # 2) Mixed provider_order + strategy="bilibili_public" -> still do NOT hit song_finder.search
    bus_mix = _FakeDualPluginBus(
        bili_handler=empty_bili, provider_order=["bilibili_public", "youtube"]
    )
    lib_mix = SongLibrary(store, compute=_FakeColabCompute(), plugin_bus=bus_mix)
    await lib_mix.initialize()
    res_bili_only = await lib_mix.search_remote_sources("冷门曲", strategy="bilibili_public")
    assert len(bus_mix.bili_proxy.calls) == 1
    assert bus_mix.finder_calls == []
    assert res_bili_only["candidates"] == []

    # 3) Mixed provider_order + strategy="auto" -> falls back to song_finder so YouTube can try
    res_auto = await lib_mix.search_remote_sources("冷门曲", strategy="auto")
    assert len(bus_mix.bili_proxy.calls) == 2
    assert len(bus_mix.finder_calls) == 1
    assert bus_mix.finder_calls[0][1] == "song_finder.search"
    assert res_auto["provider_used"] == "youtube"
    assert res_auto["candidates"][0]["candidate_id"] == "youtube:dQw4w9WgXcQ"


async def test_fetch_remote_song_source_via_bili_rpc_success_failover_and_cooldown(store) -> None:
    def _three_bili_candidates(_method: str, _params: dict[str, Any]) -> dict[str, Any]:
        return {
            "items": [
                {
                    "bvid": "BV1aa411c7mA",
                    "title": "晴天 - 周杰伦 官方无损",
                    "author": "周杰伦",
                    "duration": "4:29",
                    "views": 2_000_000,
                },
                {
                    "bvid": "BV1bb411c7mB",
                    "title": "晴天 - 周杰伦 原版",
                    "author": "音乐搬运",
                    "duration": "4:28",
                    "views": 150_000,
                },
                {
                    "bvid": "BV1cc411c7mC",
                    "title": "晴天 - 周杰伦",
                    "author": "怀旧金曲",
                    "duration": "4:30",
                    "views": 12_000,
                },
            ]
        }

    # 1) Direct success on top candidate, backfilling uploader metadata
    bus_ok = _FakeDualPluginBus(
        bili_handler=_three_bili_candidates, provider_order=["bilibili_public"]
    )
    lib_ok = SongLibrary(store, compute=_FakeColabCompute(), plugin_bus=bus_ok)
    await lib_ok.initialize()
    raw, safe_name, mime_type, provider, meta = await lib_ok._fetch_remote_song_source(
        "晴天", "周杰伦"
    )
    assert raw == b"AUDIO:bilibili_public:BV1aa411c7mA"
    assert safe_name.endswith(".m4a")
    assert mime_type == "audio/mp4"
    assert provider == "bilibili_public"
    assert meta["uploader"] == "周杰伦"
    assert len(bus_ok.bili_proxy.calls) == 1
    assert len(bus_ok.finder_calls) == 1
    assert bus_ok.finder_calls[0][1] == "song_finder.fetch_source"
    assert bus_ok.finder_calls[0][2]["candidate_id"] == "bilibili_public:BV1aa411c7mA"

    # 2) Failover from candidate #1 (duration_out_of_range) -> candidate #2 succeeds
    def _fail_first(args: dict[str, Any]) -> ToolCallResult:
        cid = args.get("candidate_id")
        if cid == "bilibili_public:BV1aa411c7mA":
            raise Rejected("duration_out_of_range")
        payload = f"OK:{cid}".encode()
        return ToolCallResult(
            data={
                "provider": "bilibili_public",
                "sha256": hashlib.sha256(payload).hexdigest(),
                "filename": "晴天.m4a",
            },
            blob=payload,
            blob_mime_type="audio/mp4",
            blob_filename="晴天.m4a",
        )

    bus_failover = _FakeDualPluginBus(
        bili_handler=_three_bili_candidates,
        provider_order=["bilibili_public"],
        finder_fetch_handler=_fail_first,
    )
    lib_failover = SongLibrary(store, compute=_FakeColabCompute(), plugin_bus=bus_failover)
    await lib_failover.initialize()
    raw2, _, _, _, meta2 = await lib_failover._fetch_remote_song_source("晴天", "周杰伦")
    assert raw2 == b"OK:bilibili_public:BV1bb411c7mB"
    assert meta2["uploader"] == "音乐搬运"
    assert [c[2]["candidate_id"] for c in bus_failover.finder_calls] == [
        "bilibili_public:BV1aa411c7mA",
        "bilibili_public:BV1bb411c7mB",
    ]

    # 3) Immediate stop on all_providers_in_cooldown (do NOT try candidate #2)
    def _cooldown(_args: dict[str, Any]) -> ToolCallResult:
        raise Rejected("all_providers_in_cooldown")

    bus_cd = _FakeDualPluginBus(
        bili_handler=_three_bili_candidates,
        provider_order=["bilibili_public"],
        finder_fetch_handler=_cooldown,
    )
    lib_cd = SongLibrary(store, compute=_FakeColabCompute(), plugin_bus=bus_cd)
    await lib_cd.initialize()
    with pytest.raises(Rejected, match="all_providers_in_cooldown"):
        await lib_cd._fetch_remote_song_source("晴天", "周杰伦")
    assert len(bus_cd.finder_calls) == 1

    # 4) Empty clean candidates on bilibili-only node raises source_not_found without double-hit
    bus_empty = _FakeDualPluginBus(
        bili_handler=lambda _m, _p: {"items": []},
        provider_order=["bilibili_public"],
    )
    lib_empty = SongLibrary(store, compute=_FakeColabCompute(), plugin_bus=bus_empty)
    await lib_empty.initialize()
    with pytest.raises(Rejected, match="source_not_found"):
        await lib_empty._fetch_remote_song_source("不存在的歌", "")
    assert len(bus_empty.bili_proxy.calls) == 1
    assert bus_empty.finder_calls == []


@pytest.mark.parametrize(
    ("bili_online", "exc_to_raise", "expected_reason"),
    [
        (False, None, None),
        (True, Rejected("bili_search_disabled"), "bili_search_disabled"),
        (True, Rejected("bili_account_cooling_down"), "bili_account_cooling_down"),
        (True, Rejected("query=枝垂樱 secret=bad_value"), "rpc_rejected"),
    ],
)
async def test_bili_rpc_graceful_fallback_and_sanitized_logs(
    store,
    caplog: pytest.LogCaptureFixture,
    bili_online: bool,
    exc_to_raise: Exception | None,
    expected_reason: str | None,
) -> None:
    def _failing_bili(_method: str, _params: dict[str, Any]) -> dict[str, Any]:
        assert exc_to_raise is not None
        raise exc_to_raise

    bus = _FakeDualPluginBus(
        bili_handler=_failing_bili,
        bili_online=bili_online,
        provider_order=["bilibili_public", "youtube"],
    )
    lib = SongLibrary(store, compute=_FakeColabCompute(), plugin_bus=bus)
    await lib.initialize()

    with caplog.at_level(logging.WARNING, logger="hakimi"):
        search_res = await lib.search_remote_sources("枝垂樱", title="枝垂樱", artist="Anna")
        raw, _, _, _, _ = await lib._fetch_remote_song_source("枝垂樱", "Anna")

    assert search_res["provider_used"] == "youtube"
    assert search_res["candidates"][0]["candidate_id"] == "youtube:dQw4w9WgXcQ"
    assert raw == b"AUDIO:fallback"
    assert [c[1] for c in bus.finder_calls] == ["song_finder.search", "song_finder.fetch_source"]

    if expected_reason is not None:
        assert f"event=song_search_bili_rpc_fallback reason={expected_reason}" in caplog.text
        assert "枝垂樱" not in caplog.text
        assert "bad_value" not in caplog.text


async def test_bili_rpc_propagates_cancelled_error(store) -> None:
    async def _cancel(_method: str, _params: dict[str, Any]) -> dict[str, Any]:
        raise asyncio.CancelledError

    bus = _FakeDualPluginBus(bili_handler=_cancel, provider_order=["bilibili_public"])
    lib = SongLibrary(store, compute=_FakeColabCompute(), plugin_bus=bus)
    await lib.initialize()

    with pytest.raises(asyncio.CancelledError):
        await lib.search_remote_sources("晴天")
    assert bus.finder_calls == []


async def test_direct_candidate_id_and_youtube_strategy_bypass_bili_search(store) -> None:
    bus = _FakeDualPluginBus(
        bili_handler=lambda _m, _p: (_ for _ in ()).throw(AssertionError("bili.search called!")),
        provider_order=["bilibili_public", "youtube"],
    )
    lib = SongLibrary(store, compute=_FakeColabCompute(), plugin_bus=bus)
    await lib.initialize()

    # 1) strategy="youtube" on search bypasses bili.search
    res = await lib.search_remote_sources("晴天", strategy="youtube")
    assert res["provider_used"] == "youtube"
    assert bus.bili_proxy.calls == []
    assert bus.finder_calls[-1][1] == "song_finder.search"

    # 2) strategy="youtube" on fetch bypasses bili.search
    raw_yt, _, _, _, _ = await lib._fetch_remote_song_source("晴天", "周杰伦", strategy="youtube")
    assert raw_yt == b"AUDIO:fallback"
    assert bus.bili_proxy.calls == []
    assert bus.finder_calls[-1][1] == "song_finder.fetch_source"

    # 3) Explicit candidate_id on fetch bypasses bili.search
    raw_cid, _, _, provider, _ = await lib._fetch_remote_song_source(
        "日落大道",
        "梁博",
        candidate_id="bilibili_public:BV1oG4y1U77G",
        strategy="auto",
    )
    assert raw_cid == b"AUDIO:bilibili_public:BV1oG4y1U77G"
    assert provider == "bilibili_public"
    assert bus.bili_proxy.calls == []
    assert bus.finder_calls[-1][2]["candidate_id"] == "bilibili_public:BV1oG4y1U77G"

    # 4) YouTube-only provider_order with strategy="auto" also bypasses bili.search
    bus.provider_order = ["youtube"]
    res_yt_only = await lib.search_remote_sources("晴天", strategy="auto")
    assert res_yt_only["provider_used"] == "youtube"
    assert bus.bili_proxy.calls == []


async def test_real_plugin_bus_e2e_bili_search_rpc_and_disable_fallback(settings) -> None:
    """Verify `_resolve_bili_rpc_caller` works end-to-end against real `PluginBus` + WS RPC."""
    s = settings.model_copy(
        update={
            "admin_token": SecretStr("song-bili-rpc-e2e-token"),
            "plugin_bus_ws_enabled": True,
        }
    )
    app = create_app(s, gateway_factory=lambda *_: FakeGateway(), start_workers=False)

    async with app.router.lifespan_context(app):
        svc = app.state.service
        bus = svc.plugin_bus
        songs: SongLibrary = svc.songs
        songs.plugin_bus = bus
        svc.modules.unregister("bilibili_surf")

        token, _ = await bus.create_plugin(
            "bilibili_surf",
            "B 站巡逻",
            scopes=["actions", "sensors"],
            node_region="CN",
        )
        server_ws, client_ws = _make_duplex_ws()
        rpc_calls: list[dict[str, Any]] = []
        fail_disabled = {"flag": False}

        client = HakimiPluginClient(
            PluginRuntimeConfig(
                ws_url="ws://127.0.0.1:12141/ws/plugin",
                plugin_id="bilibili_surf",
                token=token,
                display_name="B 站巡逻",
                description="Bilibili RPC E2E stub",
                scopes=("actions", "sensors"),
                node_region="CN",
                reconnect_min=0.05,
                reconnect_max=0.1,
            ),
            actions=(
                ActionSpec(
                    name="bili.search",
                    description="search",
                    arguments={},
                    origins=["admin"],
                    handler=lambda _p: {"status": "done"},
                ),
            ),
            connect_factory=lambda _url, **_kw: client_ws,
        )

        @client.rpc("bili.search")
        async def _rpc_bili_search(params: dict[str, Any]) -> dict[str, Any]:
            rpc_calls.append(dict(params))
            if fail_disabled["flag"]:
                raise PluginRpcError("bili_search_disabled", "disabled")
            return {
                "keyword": params.get("keyword", ""),
                "search_type": "video",
                "page": 1,
                "items": [
                    {
                        "bvid": "BV1cZRXBdERz",
                        "title": "Anna《枝垂桜》Hi-Res无损音质双语字幕MV",
                        "author": "MusicUp",
                        "duration": "3:31",
                        "views": 320_000,
                    }
                ],
            }

        serve_task = asyncio.create_task(
            bus.serve(
                server_ws.receive,
                server_ws.send,
                server_ws.close,
                source_ip="127.0.0.1",
                plugin_id="bilibili_surf",
            )
        )
        await client.start()
        try:
            assert await client.wait_connected(timeout=3.0)
            for _ in range(40):
                if bus.is_plugin_online("bilibili_surf", require_enabled=True):
                    break
                await asyncio.sleep(0.02)
            assert bus.is_plugin_online("bilibili_surf", require_enabled=True)

            # 1) Live RPC search succeeds even when song_finder is offline
            res = await songs.search_remote_sources(
                "枝垂樱", title="枝垂樱", artist="Anna", limit=6
            )
            assert len(rpc_calls) == 1
            assert rpc_calls[0] == {
                "keyword": "Anna 枝垂樱",
                "search_type": "video",
                "page": 1,
                "limit": 12,
            }
            assert res["provider_used"] == "bilibili_public"
            assert res["candidates"][0]["candidate_id"] == "bilibili_public:BV1cZRXBdERz"
            assert res["song_finder"]["online"] is False

            # 2) RPC raises bili_search_disabled -> falls back to offline song_finder
            fail_disabled["flag"] = True
            with pytest.raises(Rejected, match="song_finder_remote_unavailable"):
                await songs.search_remote_sources("枝垂樱", title="枝垂樱", artist="Anna")

            # 3) Toggling proxy.enabled = False skips bili.search cleanly
            fail_disabled["flag"] = False
            prev_calls = len(rpc_calls)
            bus._sessions["bilibili_surf"].proxy.enabled = False
            with pytest.raises(Rejected, match="song_finder_remote_unavailable"):
                await songs.search_remote_sources("晴天")
            assert len(rpc_calls) == prev_calls
        finally:
            await client.stop()
            await server_ws.close()
            serve_task.cancel()
            with pytest.raises((asyncio.CancelledError, Exception)):
                await serve_task
