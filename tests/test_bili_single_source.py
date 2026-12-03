"""Single-source-of-truth & drift-prevention tests for `hakimi_plugin_sdk.bili_common`."""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from hakimi import (
    admin_session_routes,
    bili_account_admin,
    bili_bridge,
    gemini,
    rich_message_parser,
    video_downloader,
)
from hakimi.modules import bili_watcher as builtin_watcher
from hakimi.modules import bilibili as builtin_bili
from hakimi.security import Rejected
from hakimi_plugin_sdk import bili_common, bili_http, bili_wbi
from plugins.bilibili import client as plugin_client
from plugins.bilibili import patrol as plugin_patrol

ROOT = Path(__file__).resolve().parents[1]
BV1 = "BV1xx411c7mD"
BV2 = "BV1Q541167Qg"
NAV_OK = {
    "wbi_img": {
        "img_url": "https://i0.hdslb.com/bfs/wbi/" + "a" * 32 + ".png",
        "sub_url": "https://i0.hdslb.com/bfs/wbi/" + "b" * 32 + ".png",
    }
}


def _imported_modules(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            prefix = "." * node.level
            found.append(prefix + (node.module or ""))
    return found


def test_bili_wbi_is_strictly_stdlib_only_and_reexported_by_bili_common() -> None:
    wbi_path = ROOT / "src" / "hakimi_plugin_sdk" / "bili_wbi.py"
    stdlib_names = getattr(sys, "stdlib_module_names", frozenset())
    tree = ast.parse(wbi_path.read_text(encoding="utf-8"), filename=str(wbi_path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".", 1)[0]
                assert top != "hakimi"
                assert top in stdlib_names, f"Non-stdlib import in bili_wbi.py: {alias.name}"
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "bili_wbi.py should not use relative imports"
            top = (node.module or "").split(".", 1)[0]
            assert top != "hakimi"
            assert top in stdlib_names, f"Non-stdlib import in bili_wbi.py: {node.module}"

    assert bili_common.MIXIN_KEY_ENC_TAB is bili_wbi.MIXIN_KEY_ENC_TAB
    assert bili_common.wbi_keys is bili_wbi.wbi_keys
    assert bili_common.wbi_sign is bili_wbi.wbi_sign
    assert bili_common.extract_wbi_keys is bili_wbi.extract_wbi_keys
    assert bili_common.derive_mixin_key is bili_wbi.derive_mixin_key
    assert bili_common.filter_wbi_value is bili_wbi.filter_wbi_value


def test_bili_danmaku_is_strictly_stdlib_only() -> None:
    dm_path = ROOT / "src" / "hakimi_plugin_sdk" / "bili_danmaku.py"
    stdlib_names = getattr(sys, "stdlib_module_names", frozenset())
    tree = ast.parse(dm_path.read_text(encoding="utf-8"), filename=str(dm_path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".", 1)[0]
                assert top != "hakimi"
                assert top in stdlib_names, f"Non-stdlib import in bili_danmaku.py: {alias.name}"
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "bili_danmaku.py should not use relative imports"
            top = (node.module or "").split(".", 1)[0]
            assert top != "hakimi"
            assert top in stdlib_names, f"Non-stdlib import in bili_danmaku.py: {node.module}"


def test_bili_common_has_only_stdlib_and_pydantic_and_is_packaged_in_plugins_dockerfile() -> None:
    common_path = ROOT / "src" / "hakimi_plugin_sdk" / "bili_common.py"
    stdlib_names = getattr(sys, "stdlib_module_names", frozenset())
    allowed_top = stdlib_names | {"pydantic", "hakimi_plugin_sdk"}
    tree = ast.parse(common_path.read_text(encoding="utf-8"), filename=str(common_path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".", 1)[0]
                assert top != "hakimi"
                assert top in allowed_top, f"Unexpected import: {alias.name}"
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "bili_common.py should not use relative imports"
            top = (node.module or "").split(".", 1)[0]
            assert top != "hakimi"
            assert top in allowed_top, f"Unexpected import: {node.module}"

    dockerfile = (ROOT / "plugins" / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY src/hakimi_plugin_sdk ./src/hakimi_plugin_sdk" in dockerfile
    assert "pydantic" in dockerfile


def test_client_and_builtin_bilibili_share_identical_single_source_objects() -> None:
    for name in (
        "BVID",
        "BVID_RE",
        "BV_RE",
        "MID_RE",
        "URL_RE",
        "API_ORIGIN",
        "LIVE_API_ORIGIN",
        "extract_bvid",
        "extract_video_ref",
    ):
        canonical = getattr(bili_common, name)
        assert getattr(plugin_client, name) is canonical, f"plugin_client.{name} drifted"
        assert getattr(builtin_bili, name) is canonical, f"builtin_bili.{name} drifted"

    assert plugin_client.CANONICAL_VIDEO_HOSTS is bili_common.CANONICAL_VIDEO_HOSTS
    assert plugin_client.SHORT_LINK_HOSTS is bili_common.SHORT_LINK_HOSTS
    assert plugin_client.clean_text is bili_common.clean_bili_text
    assert plugin_client._extract_url_video_ref is bili_common.extract_url_video_ref
    assert plugin_client._extract_url_bvid is bili_common.extract_url_bvid
    assert plugin_client._is_valid_short_link is bili_common.validate_short_link


def test_patrol_and_builtin_watcher_share_identical_models_helpers_and_constants() -> None:
    for name in (
        "BVID",
        "API_ORIGIN",
        "CREDENTIAL_KEYS",
        "COOKIE_NAMES",
        "COVER_URL_RE",
        "MAX_COVER_THUMB_BYTES",
        "GET_PATHS",
        "POST_PATHS",
        "LIVE_AUTH_GET_PATHS",
        "VC_API_ORIGIN",
        "VC_GET_PATHS",
        "VC_POST_PATHS",
        "RANKING_ALLOWED_RIDS",
        "PUBLIC_READ_PATHS",
        "SUBTITLE_HOSTS",
        "USER_AGENT",
        "SPI_PATH",
        "PRIVATE_SHARE_PRIORITY_SECONDS",
        "RISK_COOLDOWN_SECONDS",
        "RISK_CODES",
        "PUBLIC_DEGRADE_ERRORS",
        "BiliPolicy",
        "CredentialUpdate",
        "Pick",
        "Selection",
        "validate_cookie",
        "has_voucher",
        "video_duration",
        "subtitle_timestamp",
        "subtitle_text",
    ):
        canonical = getattr(bili_common, name)
        assert getattr(plugin_patrol, name) is canonical, f"plugin_patrol.{name} drifted"
        assert getattr(builtin_watcher, name) is canonical, f"builtin_watcher.{name} drifted"

    assert plugin_patrol.MIXIN is bili_common.MIXIN_KEY_ENC_TAB
    assert builtin_watcher.MIXIN is bili_common.MIXIN_KEY_ENC_TAB
    assert plugin_patrol._PUBLIC_DEGRADE_ERRORS is bili_common.PUBLIC_DEGRADE_ERRORS
    assert plugin_patrol.wbi_sign.__wrapped__ is bili_common.wbi_sign
    assert builtin_watcher.wbi_sign.__wrapped__ is bili_common.wbi_sign
    assert plugin_patrol.wbi_keys.__wrapped__ is bili_common.wbi_keys
    assert builtin_watcher.wbi_keys.__wrapped__ is bili_common.wbi_keys
    assert plugin_patrol._validate_subtitle_url.__wrapped__ is bili_common.validate_subtitle_url


def test_kernel_modules_use_bili_common_directly_with_zero_reverse_imports() -> None:
    assert bili_bridge.BVID is bili_common.BVID
    assert bili_bridge.BVID_RE is bili_common.BVID_RE
    assert bili_bridge.MID_RE is bili_common.MID_RE
    assert bili_bridge.COVER_URL_RE is bili_common.COVER_URL_RE
    assert bili_bridge.MAX_COVER_THUMB_BYTES is bili_common.MAX_COVER_THUMB_BYTES
    assert bili_bridge.CREDENTIAL_KEYS is bili_common.CREDENTIAL_KEYS
    assert bili_bridge.RISK_COOLDOWN_SECONDS is bili_common.RISK_COOLDOWN_SECONDS
    assert bili_bridge._RISK_CODES is bili_common.RISK_CODES
    assert bili_bridge._validate_cookie_str is bili_common.validate_cookie
    assert bili_common.PUBLIC_DEGRADE_ERRORS.issubset(bili_bridge._PUBLIC_DEGRADE_ERRORS)

    assert video_downloader.BVID is bili_common.BVID
    assert video_downloader.COOKIE_NAMES is bili_common.COOKIE_NAMES
    assert video_downloader.validate_cookie is bili_common.validate_cookie

    assert rich_message_parser.BV is bili_common.BV_RE
    assert rich_message_parser._extract_bili_url_bvid is bili_common.extract_url_bvid

    assert admin_session_routes.extract_bvid is bili_common.extract_bvid
    assert gemini.extract_bvid is bili_common.extract_bvid
    assert bili_account_admin.BiliPolicy is bili_common.BiliPolicy
    assert bili_account_admin.CredentialUpdate is bili_common.CredentialUpdate

    kernel_files = (
        ROOT / "src" / "hakimi" / "bili_bridge.py",
        ROOT / "src" / "hakimi" / "video_downloader.py",
        ROOT / "src" / "hakimi" / "rich_message_parser.py",
        ROOT / "src" / "hakimi" / "admin_session_routes.py",
        ROOT / "src" / "hakimi" / "gemini.py",
        ROOT / "src" / "hakimi" / "bili_account_admin.py",
    )
    for path in kernel_files:
        for mod in _imported_modules(path):
            assert "modules.bilibili" not in mod, f"{path.name} reverse-imports {mod}"
            assert "modules.bili_watcher" not in mod, f"{path.name} reverse-imports {mod}"


def test_no_duplicate_model_or_helper_definitions_in_consumers() -> None:
    forbidden_defs = {
        "BiliPolicy",
        "CredentialUpdate",
        "Pick",
        "Selection",
        "validate_cookie",
        "has_voucher",
        "video_duration",
        "subtitle_timestamp",
        "subtitle_text",
        "extract_bvid",
        "extract_video_ref",
    }
    consumer_files = (
        ROOT / "plugins" / "bilibili" / "client.py",
        ROOT / "plugins" / "bilibili" / "patrol.py",
        ROOT / "src" / "hakimi" / "modules" / "platforms" / "bilibili" / "bilibili.py",
        ROOT / "src" / "hakimi" / "modules" / "platforms" / "bilibili" / "bili_watcher.py",
        ROOT / "src" / "hakimi" / "bili_bridge.py",
        ROOT / "src" / "hakimi" / "rich_message_parser.py",
    )
    for path in consumer_files:
        src = path.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(path))
        defined = {
            node.name
            for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        }
        overlap = forbidden_defs & defined
        assert not overlap, f"{path} redefines single-source symbols: {sorted(overlap)}"
        assert "hashlib.md5" not in src, f"{path} duplicates WBI md5 signing"


def test_wave1_url_port_page_festival_wbi_and_cookie_hardening_parity() -> None:
    # Wave 1 URL parsing: ?p=N, legacy http:// (port 80/None), festival?bvid=, invalid .port
    assert bili_common.extract_video_ref(f"http://www.bilibili.com/video/{BV1}?p=3") == (BV1, 3)
    assert bili_common.extract_video_ref(f"http://m.bilibili.com:80/video/{BV2}/?p=999") == (
        BV2,
        999,
    )
    assert bili_common.extract_video_ref(
        f"https://www.bilibili.com/festival/2026bnj?bvid={BV1}&p=4"
    ) == (BV1, 4)
    assert bili_common.extract_video_ref(f"https://www.bilibili.com/video/{BV1}?p=1000") == (BV1, 1)

    for bad in (
        f"http://www.bilibili.com:99999/video/{BV1}?p=2",
        f"https://www.bilibili.com:abc/festival/2026?bvid={BV1}&p=3",
        f"http://www.bilibili.com:443/video/{BV1}",
        f"https://www.bilibili.com:80/video/{BV1}",
        f"https://www.bilibili.com/festival/../admin?bvid={BV1}",
        f"https://evil.test/video/{BV1}",
    ):
        assert bili_common.extract_bvid(bad) is None
        assert builtin_bili.extract_bvid(bad) is None
        assert plugin_client.extract_bvid(bad) is None

    assert bili_common.validate_short_link("https://b23.tv:99999/AbCd12") is None
    assert bili_common.validate_short_link("https://b23.tv:abc/AbCd12") is None
    assert bili_common.validate_short_link("https://b23.tv:443/AbCd12") == "b23.tv"

    # WBI signing parity & domain-appropriate error types
    params = {"foo": "114", "bar": "514", "zab": 1919810}
    keys = ("7cd084941338484aae1ad9425b84077c", "4932caff0ff746eab6f01bf08b70ac45")
    expected = bili_common.wbi_sign(params, keys, 1702204169)
    assert expected["w_rid"] == "8f6f2b5b3d485fe1886cec6a0be8c5d4"
    assert plugin_patrol.wbi_sign(params, keys, 1702204169) == expected
    assert builtin_watcher.wbi_sign(params, keys, 1702204169) == expected
    assert bili_common.wbi_keys(NAV_OK) == ("a" * 32, "b" * 32)
    assert plugin_patrol.wbi_keys(NAV_OK) == ("a" * 32, "b" * 32)
    assert builtin_watcher.wbi_keys(NAV_OK) == ("a" * 32, "b" * 32)

    with pytest.raises(ValueError, match="bili_wbi_unavailable"):
        bili_common.wbi_sign({}, ("short", "key"), 1702204169)
    with pytest.raises(plugin_client.BiliClientError, match="bili_wbi_unavailable"):
        plugin_patrol.wbi_sign({}, ("short", "key"), 1702204169)
    with pytest.raises(Rejected, match="bili_wbi_unavailable"):
        builtin_watcher.wbi_sign({}, ("short", "key"), 1702204169)
    with pytest.raises(Rejected, match="bili_wbi_unavailable"):
        builtin_watcher.wbi_keys({})

    # Subtitle URL validation protects against invalid .port and traversal
    for bad_sub in (
        "https://aisubtitle.hdslb.com:99999/bfs/ai_subtitle/demo.json",
        "https://aisubtitle.hdslb.com/bfs/../secret.json",
        "http://aisubtitle.hdslb.com/bfs/ai_subtitle/demo.json",
    ):
        with pytest.raises(ValueError, match="bili_subtitle_host_forbidden"):
            bili_common.validate_subtitle_url(bad_sub)
        with pytest.raises(plugin_client.BiliClientError, match="bili_subtitle_host_forbidden"):
            plugin_patrol._validate_subtitle_url(bad_sub)

    # Cookie & model validation
    for bad_cookie in ("a; b=1", "a\nb", "a\rb", "a b", "中文", "x" * 4097):
        with pytest.raises(ValueError):
            bili_common.validate_cookie(bad_cookie)
        with pytest.raises(ValidationError):
            bili_common.CredentialUpdate(sessdata=bad_cookie)


def test_bili_http_has_zero_hakimi_imports_and_clean_sdk_deps() -> None:
    http_path = ROOT / "src" / "hakimi_plugin_sdk" / "bili_http.py"
    stdlib_names = getattr(sys, "stdlib_module_names", frozenset())
    allowed_top = stdlib_names | {"httpx", "pydantic", "hakimi_plugin_sdk"}
    tree = ast.parse(http_path.read_text(encoding="utf-8"), filename=str(http_path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".", 1)[0]
                assert top != "hakimi"
                assert top in allowed_top, f"Unexpected import: {alias.name}"
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "bili_http.py should not use relative imports"
            top = (node.module or "").split(".", 1)[0]
            assert top != "hakimi"
            assert top in allowed_top, f"Unexpected import: {node.module}"


def test_public_and_account_classes_share_bili_http_protocol_mixins() -> None:
    assert issubclass(plugin_client.BiliPublicClient, bili_http.BiliPublicProtocolMixin)
    assert issubclass(builtin_bili.Bilibili, bili_http.BiliPublicProtocolMixin)
    assert plugin_client.PublicVideo is bili_http.PublicVideo
    for method in ("_get", "_resolve_short_locked", "live_info", "live_status"):
        assert getattr(plugin_client.BiliPublicClient, method) is getattr(
            bili_http.BiliPublicProtocolMixin, method
        )
        assert getattr(builtin_bili.Bilibili, method) is getattr(
            bili_http.BiliPublicProtocolMixin, method
        )

    assert issubclass(plugin_patrol.BiliPatrolEngine, bili_http.BiliAccountProtocolMixin)
    assert issubclass(builtin_watcher.BiliWatcher, bili_http.BiliAccountProtocolMixin)
    for method in (
        "local",
        "_ensure_current",
        "_ensure_request_current",
        "_headers",
        "_pace_request",
        "_delegated_bili_request",
        "_fetch_spi_buvid4",
        "_guarded_credentials_snapshot",
        "_request",
        "fetch_cover_thumbnail",
        "_fetch_nav_identity",
        "candidates",
        "material",
        "public_material",
        "search",
        "trending",
        "browse",
        "_bounded",
        "_ensure_patrol_preflight",
        "_interaction",
    ):
        assert getattr(plugin_patrol.BiliPatrolEngine, method) is getattr(
            bili_http.BiliAccountProtocolMixin, method
        )
        assert getattr(builtin_watcher.BiliWatcher, method) is getattr(
            bili_http.BiliAccountProtocolMixin, method
        )


def test_bili_http_pure_parsers_and_risk_classifiers() -> None:
    # Unhashable malformed JSON codes (dict/list) and booleans must not crash risk classifiers.
    assert bili_http.classify_envelope_risk({"code": {}, "data": {}}) is None
    assert bili_http.classify_envelope_risk({"code": False, "data": {}}) is None
    assert bili_http.classify_envelope_risk({"code": -101}) == "bili_cookie_expired"
    assert bili_http.classify_envelope_risk({"code": -412}) == "bili_account_risk"
    assert bili_http.classify_envelope_risk({"code": 0, "data": {"v_voucher": "x"}}) == (
        "bili_account_risk"
    )
    assert bili_http.parse_spi_buvid4_response({"code": {}, "data": {"b_4": "x"}}) == (
        None,
        "unavailable",
        "",
    )
    assert bili_http.parse_spi_buvid4_response({"code": 0, "data": {"b_4": "good-b4"}}) == (
        None,
        "ready",
        "good-b4",
    )
    assert bili_http.validate_public_envelope({"code": {}, "data": {}}) == (None, False)
    assert bili_http.validate_public_envelope({"code": -412, "data": None}) == (None, True)

    # HTTP status risk policies: plugin decouples CDN/403/567; built-in keeps {401,403,412,429}.
    assert (
        bili_http.classify_http_status_risk(
            403, policy=bili_http.PLUGIN_ACCOUNT_POLICY, subtitle=False, has_session_cookie=True
        )
        is None
    )
    assert (
        bili_http.classify_http_status_risk(
            401, policy=bili_http.PLUGIN_ACCOUNT_POLICY, subtitle=False, has_session_cookie=True
        )
        == "bili_cookie_expired"
    )
    assert (
        bili_http.classify_http_status_risk(
            412, policy=bili_http.PLUGIN_ACCOUNT_POLICY, subtitle=True, has_session_cookie=True
        )
        is None
    )
    assert (
        bili_http.classify_http_status_risk(
            403, policy=bili_http.BUILTIN_ACCOUNT_POLICY, subtitle=False, has_session_cookie=True
        )
        == "bili_account_risk"
    )

    # Feed/dynamic/comment/cover helpers
    rcmd = bili_http.parse_rcmd_feed_candidates(
        {"item": [{"goto": "av", "bvid": BV1, "title": "  标题  ", "owner": {"name": "UP"}}]}
    )
    assert list(rcmd) == [BV1] and rcmd[BV1]["title"] == "标题"
    dyn = bili_http.parse_dynamic_feed_candidates(
        {
            "items": [
                {
                    "type": "DYNAMIC_TYPE_AV",
                    "modules": {
                        "module_author": {"name": "UP2"},
                        "module_dynamic": {
                            "major": {"archive": {"bvid": BV2, "title": "动态视频"}}
                        },
                    },
                }
            ]
        }
    )
    assert list(dyn) == [BV2] and dyn[BV2]["category"] == "关注动态"
    comments = bili_http.parse_hot_comments(
        {
            "upper": {"top": {"content": {"message": "置顶"}}},
            "hots": [{"content": {"message": "置顶"}}, {"content": {"message": "热评1"}}],
        }
    )
    assert comments == ["置顶", "热评1"]
    assert (
        bili_http.normalize_cover_url("//i0.hdslb.com/bfs/archive/x.jpg")
        == "https://i0.hdslb.com/bfs/archive/x.jpg"
    )
    assert bili_http.normalize_cover_url("http://evil.test/bfs/x.jpg") is None


async def test_plugin_client_bounded_json_delegates_to_sdk_http_utils() -> None:
    import httpx

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(302, headers={"Location": "https://evil.test"})
        )
    ) as http:
        with pytest.raises(plugin_client.BiliClientError, match="redirect_not_allowed"):
            await plugin_client.bounded_json(http, "GET", "https://api.bilibili.com/test")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"k": "x" * 200}))
    ) as http:
        with pytest.raises(plugin_client.BiliClientError, match="upstream_body_too_large"):
            await plugin_client.bounded_json(
                http, "GET", "https://api.bilibili.com/test", max_bytes=32
            )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=[1, 2, 3]))
    ) as http:
        with pytest.raises(plugin_client.BiliClientError, match="upstream_invalid_shape"):
            await plugin_client.bounded_json(http, "GET", "https://api.bilibili.com/test")
