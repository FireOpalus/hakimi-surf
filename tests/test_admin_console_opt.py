"""Regression tests for Admin Console UI & Backend Optimization (Batches 1-3)."""

from __future__ import annotations

import asyncio
import base64
import re
import subprocess
import sys
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from admin.build import (
    _extract_js_id_refs,
    _IdCollector,
    audit_html,
    build_html,
    read_version,
)
from admin.csp import content_security_policy
from hakimi import (
    __version__,
    admin_common,
    admin_dashboard_routes,
    admin_policy_routes,
    admin_routes,
    admin_session_routes,
    life_admin,
    life_companion_admin,
    life_modules_admin,
    life_world_admin,
)
from hakimi.app import create_app
from hakimi.usage_accounting import TokenUsage
from tests.fakes import FakeGateway
from tests.js_runtime import find_js_engine, load_admin_dom_harness, run_js_harness
from tests.test_admin import TOKEN
from tests.test_voice_gateway_admin import GW_TOKEN, _gw_cfg
from voice_gateway.app import create_gateway_app

REPO_ROOT = Path(__file__).resolve().parents[1]
ADMIN_DIR = REPO_ROOT / "admin"
NGINX_CONF = ADMIN_DIR / "nginx.conf"


def test_admin_build_check_and_version_sync(tmp_path):
    assert read_version() == __version__
    proc = subprocess.run(
        [sys.executable, str(ADMIN_DIR / "build.py"), "--check"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    built = build_html()
    assert f"v{__version__}" in built
    assert "{{VERSION}}" not in built

    override = build_html(version_override="9.9.9")
    assert "v9.9.9" in override
    assert audit_html(override, version_override="9.9.9") == []

    out_path = tmp_path / "admin_page.html"
    proc_write = subprocess.run(
        [
            sys.executable,
            str(ADMIN_DIR / "build.py"),
            "--version",
            __version__,
            "--output",
            str(out_path),
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_write.returncode == 0, proc_write.stderr or proc_write.stdout
    assert out_path.read_text(encoding="utf-8") == built
    proc_verify = subprocess.run(
        [
            sys.executable,
            str(ADMIN_DIR / "build.py"),
            "--check",
            "--verify-file",
            "--output",
            str(out_path),
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_verify.returncode == 0, proc_verify.stderr or proc_verify.stdout


def test_admin_html_static_security_and_dom_integrity():
    html = build_html()
    assert audit_html(html) == []

    styles = re.findall(r"<style>(.*?)</style>", html, re.S)
    scripts = re.findall(r"<script>(.*?)</script>", html, re.S)
    assert len(styles) == 1
    assert len(scripts) == 1
    script = scripts[0]

    # Single authoritative DOM ID table: zero duplicates, zero missing JS refs, no life-batteries.
    collector = _IdCollector()
    collector.feed(html)
    assert len(collector.ids) == len(set(collector.ids))
    id_set = set(collector.ids)
    assert "life-batteries" not in html
    missing = sorted({ref for ref in _extract_js_id_refs(script) if ref not in id_set})
    assert missing == []

    # Strict CSP and zero unsafe DOM/dialog primitives.
    policy = content_security_policy(html)
    assert "script-src 'sha256-" in policy
    assert "style-src 'sha256-" in policy
    assert "innerHTML" not in html
    assert "insertAdjacentHTML" not in html
    assert "outerHTML" not in html
    assert "document.write" not in html
    assert not re.search(r"\sstyle\s*=", html)
    assert not re.search(r"\son[a-z]+\s*=", html, re.I)
    assert not re.search(r"(?<![A-Za-z0-9_$.])(?:confirm|prompt|alert)\s*\(", script)

    # Key Batches 1-3 UI upgrades present in assembled document.
    for elem_id in ("notice-text", "notice-close", "modal-dialog", "vc-gw-tts-preview"):
        assert elem_id in id_set
    for marker in ("provider-fold", "card-edit-fold", "song-audio-slot", "page-hidden"):
        assert marker in html
    assert "global/overview" in script
    assert "audio_b64" in script


def test_nginx_conf_enables_gzip_safely_and_preserves_security():
    conf = NGINX_CONF.read_text(encoding="utf-8")
    assert re.search(r"^\s*gzip\s+on;", conf, re.M)
    assert re.search(r"^\s*gzip_static\s+on;", conf, re.M)
    assert re.search(r"^\s*gzip_vary\s+on;", conf, re.M)
    gzip_types_match = re.search(r"^\s*gzip_types\s+([^;]+);", conf, re.M)
    assert gzip_types_match is not None
    gzip_types = gzip_types_match.group(1).split()
    assert "text/html" not in gzip_types
    assert "application/json" in gzip_types

    for required in (
        "server_tokens off;",
        "client_max_body_size 20m;",
        "proxy_buffering off;",
        "auth_request /_admin_access;",
        'if ($args != "") { return 400; }',
        'add_header Cache-Control "no-store" always;',
        "add_header X-Content-Type-Options nosniff always;",
        "add_header X-Frame-Options DENY always;",
        "add_header Referrer-Policy no-referrer always;",
        "include /etc/nginx/admin-csp.conf;",
    ):
        assert required in conf

    assert "colab/drive/inbox" not in conf
    for exact_loc, expected_size in (
        ("location = /admin/api/songs/inbox", "client_max_body_size 100m;"),
        ("location = /admin/api/songs/upload", "client_max_body_size 100m;"),
        ("location = /admin/api/songs/ref-voices", "client_max_body_size 25m;"),
    ):
        m = re.search(
            re.escape(exact_loc) + r"\s*\{([^}]*)\}",
            conf,
            re.S,
        )
        assert m is not None, f"missing {exact_loc} block"
        block = m.group(1)
        assert expected_size in block
        assert "proxy_request_buffering off;" in block
        assert conf.index(exact_loc) < conf.index("location /admin/api/")


async def test_global_overview_is_lightweight_authenticated_and_rejects_query_params(settings):
    settings.admin_token = SecretStr(TOKEN)
    settings.owner_qq_id = "20000"
    app = create_app(settings, gateway_factory=lambda *_: FakeGateway(), start_workers=False)

    async with app.router.lifespan_context(app):
        svc = app.state.service
        # Seed a usage record so full ledger carries heavier detail than lightweight overview.
        reservation = await svc.store.reserve("opt-test", "chat", Decimal(".01"))
        await svc.store.settle(
            reservation,
            Decimal(".0025"),
            usage=TokenUsage(1200, 400, cached_tokens=300, thought_tokens=50),
            discounted_actual=Decimal(".0018"),
        )
        await svc.store.runtime.flush()

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:12141",
            headers={"Authorization": f"Bearer {TOKEN}"},
        ) as client:
            r_unauth = await client.get("/admin/api/global/overview", headers={"Authorization": ""})
            assert r_unauth.status_code == 401

            r_bad_token = await client.get(
                "/admin/api/global/overview", headers={"Authorization": "Bearer wrong"}
            )
            assert r_bad_token.status_code == 401

            r_query = await client.get("/admin/api/global/overview?refresh=1")
            assert r_query.status_code == 400

            r_overview = await client.get("/admin/api/global/overview")
            r_full = await client.get("/admin/api/global/dashboard")
            assert r_overview.status_code == 200
            assert r_full.status_code == 200

            overview_data = r_overview.json()
            full_data = r_full.json()
            assert set(overview_data.keys()) == set(full_data.keys())

            usage = overview_data["usage"]
            for key in (
                "day",
                "day_local",
                "month_local",
                "day_utc",
                "timezone",
                "budget_timezone",
                "lanes",
                "jobs",
            ):
                assert key in usage
            for heavy_key in (
                "token_usage",
                "cost_estimates",
                "history",
                "cache_health",
                "recent_work",
            ):
                assert heavy_key not in usage
                assert heavy_key in full_data["usage"]

            assert len(r_overview.content) < len(r_full.content)

            # Verify safe invalid_field hint surfaced by app.py without changing detail.
            r_bad_budget = await client.put("/admin/api/budget", json={"daily_usd": -5})
            assert r_bad_budget.status_code == 400
            bad_json = r_bad_budget.json()
            assert bad_json["detail"] == "invalid_admin_input"
            assert bad_json.get("invalid_field") == "daily_usd"
            assert r_bad_budget.headers.get("x-invalid-field") == "daily_usd"


async def test_voice_gateway_test_tts_audio_b64_and_lazy_voices_sync(settings, monkeypatch):
    brz_key = "brz_opt_secret_777777"
    fake_mp3 = b"ID3\x03\x00\x00OPT-TEST-MP3-PAYLOAD"
    gw_calls: list[tuple[str, str]] = []

    def upstream_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/voices":
            return httpx.Response(
                200,
                json={
                    "voices": [
                        {"voice_id": "voc_1", "name": "声线一", "voice_type": "personal"},
                    ]
                },
            )
        return httpx.Response(200, content=fake_mp3)

    monkeypatch.setattr(
        "voice_client.providers._make_default_http_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(upstream_handler)),
    )

    s = settings.model_copy(
        update={
            "admin_token": SecretStr(TOKEN),
            "voice_reply_enabled": True,
            "voice_gateway_url": "http://hakimi-voice-gateway:12145",
            "voice_gateway_token": SecretStr(GW_TOKEN),
        }
    )

    gw_app1 = create_gateway_app(_gw_cfg())
    bot_app = create_app(s, gateway_factory=lambda *_: FakeGateway(), start_workers=False)

    async with gw_app1.router.lifespan_context(gw_app1), bot_app.router.lifespan_context(bot_app):
        svc = bot_app.state.service
        gw_holder = {"app": gw_app1}

        async def _dispatch(request: httpx.Request) -> httpx.Response:
            gw_calls.append((request.method, request.url.path))
            if request.url.path == "/v1/tts":
                return httpx.Response(
                    200,
                    content=fake_mp3,
                    headers={
                        "content-type": "audio/mpeg",
                        "x-audio-format": "mp3",
                        "x-audio-duration-ms": "987",
                    },
                )
            transport = httpx.ASGITransport(app=gw_holder["app"])
            async with httpx.AsyncClient(
                transport=transport, base_url="http://hakimi-voice-gateway:12145"
            ) as gw_client:
                return await gw_client.request(
                    request.method,
                    request.url.raw_path.decode("ascii"),
                    headers=dict(request.headers),
                    content=request.content,
                )

        bridge_http = httpx.AsyncClient(transport=httpx.MockTransport(_dispatch))
        svc.voice_gateway_admin.http = bridge_http
        svc.voice_reply.http = bridge_http

        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=bot_app),
                base_url="http://127.0.0.1:12141",
                headers={"Authorization": f"Bearer {TOKEN}"},
            ) as client:
                r_put = await client.put(
                    "/admin/api/life/voice-companion/gateway",
                    json={
                        "stt_provider": "siliconflow",
                        "tts_provider": "breezeblue",
                        "breezeblue_api_key": brz_key,
                        "breezeblue_voice_id": "voc_1",
                    },
                )
                assert r_put.status_code == 200, r_put.text

                # 1. Gateway is already in sync: listing voices must NOT POST /v1/admin/config.
                gw_calls.clear()
                r_voices = await client.get("/admin/api/life/voice-companion/gateway/voices")
                assert r_voices.status_code == 200
                assert [v["voice_id"] for v in r_voices.json()["voices"]] == ["voc_1"]
                assert ("POST", "/v1/admin/config") not in gw_calls
                assert gw_calls == [("GET", "/v1/admin/voices")]

                # 2. After gateway restart (in-memory override lost): lazy resync + retry succeeds.
                gw_app2 = create_gateway_app(_gw_cfg())
                async with gw_app2.router.lifespan_context(gw_app2):
                    gw_holder["app"] = gw_app2
                    gw_calls.clear()
                    r_voices2 = await client.get("/admin/api/life/voice-companion/gateway/voices")
                    assert r_voices2.status_code == 200
                    assert [v["voice_id"] for v in r_voices2.json()["voices"]] == ["voc_1"]
                    assert gw_calls.count(("POST", "/v1/admin/config")) == 1
                    assert gw_calls[0] == ("GET", "/v1/admin/voices")

                # 3. POST /gateway/test returns audio_b64 + mime_type alongside existing fields.
                r_test = await client.post("/admin/api/life/voice-companion/gateway/test")
                assert r_test.status_code == 200
                body = r_test.json()
                assert body["ok"] is True
                assert body["bytes"] == len(fake_mp3)
                assert body["duration_ms"] == 987
                assert isinstance(body["latency_ms"], (int, float))
                assert body["fmt"] == "mp3"
                assert body["mime_type"] == "audio/mpeg"
                assert base64.b64decode(body["audio_b64"]) == fake_mp3
        finally:
            await bridge_http.aclose()


def test_split_routers_preserve_backward_compatible_exports_and_routes():
    for symbol in (
        "ADMIN_PAGE_URL",
        "router",
        "service",
        "body",
        "partial_body",
        "domain_lock",
        "read_binary_upload",
        "dashboard",
        "global_dashboard",
        "global_overview",
        "budget_save",
        "sessions",
    ):
        assert hasattr(admin_routes, symbol), f"admin_routes missing {symbol}"

    for symbol in (
        "router",
        "LifeConfigMirror",
        "WorldStateAdminUpdate",
        "life_status",
        "weather_set_location",
        "life_voice_companion_gateway_test",
    ):
        assert hasattr(life_admin, symbol), f"life_admin missing {symbol}"

    admin_app = FastAPI()
    admin_app.include_router(admin_routes.router)
    admin_paths = set(admin_app.openapi()["paths"].keys())
    for sub in (admin_dashboard_routes, admin_policy_routes, admin_session_routes):
        sub_app = FastAPI()
        sub_app.include_router(sub.router)
        sub_paths = set(sub_app.openapi()["paths"].keys())
        assert sub_paths and sub_paths.issubset(admin_paths)
    assert "/admin/api/global/overview" in admin_paths
    assert "/admin/api/global/dashboard" in admin_paths
    assert "/admin/api/dashboard" in admin_paths

    life_app = FastAPI()
    life_app.include_router(life_admin.router)
    life_paths = set(life_app.openapi()["paths"].keys())
    for sub in (life_world_admin, life_modules_admin, life_companion_admin):
        sub_app = FastAPI()
        sub_app.include_router(sub.router)
        sub_paths = set(sub_app.openapi()["paths"].keys())
        assert sub_paths and sub_paths.issubset(life_paths)
    assert "/admin/api/life/voice-companion/gateway/test" in life_paths


async def test_admin_common_domain_lock_partial_body_and_binary_upload(settings):
    # 1. Per-domain locks isolate distinct domains while reusing the same lock per domain.
    fake_req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))
    lock_a1 = admin_common.domain_lock(fake_req, "budget")
    lock_a2 = admin_common.domain_lock(fake_req, "budget")
    lock_b = admin_common.domain_lock(fake_req, "weather")
    assert isinstance(lock_a1, asyncio.Lock)
    assert lock_a1 is lock_a2
    assert lock_a1 is not lock_b

    async with lock_a1:
        assert lock_a1.locked()
        assert not lock_b.locked()
        async with lock_b:
            assert lock_b.locked()

    # 2. partial_body merges patches, rejects empty payloads, and exposes safe invalid_field hints.
    class SampleCfg(BaseModel):
        model_config = ConfigDict(extra="forbid")
        daily_usd: float = Field(ge=0.0, le=100.0)
        label: str = Field(min_length=1, max_length=20)

    mini = FastAPI()
    mini.state.settings = settings

    @mini.put("/patch")
    async def _patch(request: Request):
        parsed = await admin_common.partial_body(
            request, {"daily_usd": 5.0, "label": "ok"}, SampleCfg
        )
        return parsed.model_dump()

    @mini.post("/upload")
    async def _upload(request: Request):
        data = await admin_common.read_binary_upload(
            request,
            allowed_mimes={"audio/mpeg"},
            max_bytes=16,
            timeout_seconds=1.0,
            compressed_error="upload_compressed",
            mime_error="upload_bad_mime",
            size_error="upload_too_large",
            timeout_error="upload_timeout",
        )
        return {"size": len(data)}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=mini), base_url="http://127.0.0.1"
    ) as client:
        r_ok = await client.put("/patch", json={"daily_usd": 12.5})
        assert r_ok.status_code == 200
        assert r_ok.json() == {"daily_usd": 12.5, "label": "ok"}

        r_empty = await client.put("/patch", json={})
        assert r_empty.status_code == 400
        assert r_empty.json()["detail"] == "invalid_admin_input"

        r_bad_val = await client.put("/patch", json={"daily_usd": -999.0})
        assert r_bad_val.status_code == 400
        assert r_bad_val.json()["detail"] == "invalid_admin_input"
        assert r_bad_val.headers.get("x-invalid-field") == "daily_usd"
        assert "-999" not in r_bad_val.text

        r_extra = await client.put("/patch", json={"secret_leaked_key": "nope"})
        assert r_extra.status_code == 400
        assert r_extra.headers.get("x-invalid-field") == "unknown_field"
        assert "secret_leaked_key" not in r_extra.text

        # 3. read_binary_upload validates compression, MIME, size, and accepts valid bytes.
        r_comp = await client.post(
            "/upload",
            content=b"1234",
            headers={"content-type": "audio/mpeg", "content-encoding": "gzip"},
        )
        assert r_comp.status_code == 415 and r_comp.json()["detail"] == "upload_compressed"

        r_mime = await client.post(
            "/upload", content=b"1234", headers={"content-type": "image/png"}
        )
        assert r_mime.status_code == 415 and r_mime.json()["detail"] == "upload_bad_mime"

        r_big = await client.post(
            "/upload", content=b"x" * 17, headers={"content-type": "audio/mpeg"}
        )
        assert r_big.status_code == 413 and r_big.json()["detail"] == "upload_too_large"

        r_good = await client.post(
            "/upload", content=b"0123456789", headers={"content-type": "audio/mpeg"}
        )
        assert r_good.status_code == 200 and r_good.json() == {"size": 10}

    # Verify timeout path directly via minimal async stream mock.
    class _SlowRequest:
        headers = {"content-type": "audio/mpeg", "content-length": "4"}

        async def stream(self):
            await asyncio.sleep(0.2)
            yield b"late"

    with pytest.raises(HTTPException) as exc_info:
        await admin_common.read_binary_upload(
            _SlowRequest(),  # type: ignore[arg-type]
            allowed_mimes={"audio/mpeg"},
            max_bytes=16,
            timeout_seconds=0.02,
            compressed_error="upload_compressed",
            mime_error="upload_bad_mime",
            size_error="upload_too_large",
            timeout_error="upload_timeout",
        )
    assert exc_info.value.status_code == 408
    assert exc_info.value.detail == "upload_timeout"

    # 4. require_component returns truthy/falsy non-None values and raises 503/custom HTTPException.
    sentinel = object()
    assert admin_common.require_component(sentinel, "x_unavailable") is sentinel
    assert admin_common.require_component(0, "zero_is_present") == 0
    with pytest.raises(HTTPException) as missing_exc:
        admin_common.require_component(None, "life_engine_unavailable")
    assert missing_exc.value.status_code == 503
    assert missing_exc.value.detail == "life_engine_unavailable"
    with pytest.raises(HTTPException) as not_found_exc:
        admin_common.require_component(None, "module_not_registered", status_code=404)
    assert not_found_exc.value.status_code == 404
    assert not_found_exc.value.detail == "module_not_registered"


def test_unified_cloud_resource_view_dom_contract_and_csp():
    """Verify Unified Cloud Resource View DOM IDs, #6 Colab schema hooks, SVG chart, and CSP."""
    html = build_html()
    assert audit_html(html) == []

    collector = _IdCollector()
    collector.feed(html)
    id_set = set(collector.ids)
    assert len(collector.ids) == len(id_set)

    required_ids = (
        "cloud-resources-card",
        "cloud-sync-bq",
        "cloud-sync-mon",
        "cloud-refresh",
        "cloud-gcp-pills",
        "cloud-gcp-credit-label",
        "cloud-gcp-credit-bar",
        "cloud-gcp-kpis",
        "cloud-gcp-sync-meta",
        "cloud-trend-14d",
        "cloud-trend-30d",
        "cloud-colab-pills",
        "cloud-colab-kpis",
        "cloud-warm-sessions",
        "cloud-trend-readout",
        "cloud-cu-chart",
        "cloud-cu-chart-note",
        "cloud-gpu-breakdown",
        "cloud-accel-stats",
        "cloud-accel-note",
        "colab-analytics-card",
        "colab-trend-14d",
        "colab-trend-30d",
        "colab-warm-sessions",
        "colab-trend-readout",
        "colab-cu-chart",
        "colab-cu-chart-note",
        "colab-gpu-breakdown",
        "colab-accel-stats",
        "colab-accel-note",
        "overview-go-colab",
    )
    for elem_id in required_ids:
        assert elem_id in id_set, f"Missing unified cloud DOM id: {elem_id}"

    scripts = re.findall(r"<script>(.*?)</script>", html, re.S)
    assert len(scripts) == 1
    script = scripts[0]

    # Verify #6 Colab contract fields & GCP reconciliation fields are consumed without query params.
    for token in (
        "cu_trend",
        "gpu_breakdown",
        "warm_sessions",
        "acceleration_stats",
        "last_14d_cu_used",
        "last_30d_cu_used",
        "remaining_ttl_seconds",
        "drive_direct_jobs",
        "drive_direct_fallbacks",
        "warm_reuse_hits",
        "warm_cold_starts",
        "cache_weight_hits",
        "cache_weight_misses",
        "cache_venv_hits",
        "cache_venv_misses",
        "reconciliation",
        "cost_delta_usd",
        "cost_delta_after_unsettled_usd",
        "createElementNS",
        "http://www.w3.org/2000/svg",
    ):
        assert token in script, f"Expected cloud resource contract token {token!r} in JS"

    # Zero query parameters in API routes, zero external chart CDNs, strict CSP.
    assert not re.search(r"api\(\s*['\"][^'\"\n]*\?", script)
    assert "chart.js" not in html.lower()
    assert "echarts" not in html.lower()
    assert "d3.min.js" not in html.lower()
    policy = content_security_policy(html)
    assert "script-src 'sha256-" in policy
    assert "style-src 'sha256-" in policy


def test_unified_cloud_resource_view_js_runtime_and_degradation():
    """Execute assembled JS renderers in a mock DOM (jsc/node) to verify rendering & fallback."""
    find_js_engine("No local JS engine (node/jsc) available for DOM renderer execution test")

    core_js = (ADMIN_DIR / "src" / "js" / "01-core.js").read_text(encoding="utf-8")
    ledger_js = (ADMIN_DIR / "src" / "js" / "02-overview-ledger.js").read_text(encoding="utf-8")
    colab_js = (ADMIN_DIR / "src" / "js" / "08b-colab.js").read_text(encoding="utf-8")

    # Collect every static HTML ID so the mock document returns a valid MockElement for all of them.
    html = build_html()
    collector = _IdCollector()
    collector.feed(html)

    harness = f"""
    'use strict';
    {load_admin_dom_harness(collector.ids)}

    {core_js}
    {ledger_js}
    {colab_js}
    const {{ $, logout }} = App.core;
    const {{
      colabErrorLabels,
      renderUnifiedCloudColab,
      renderColabAnalyticsOnPage,
      renderUnifiedCloudGcp,
      renderColabOverview,
      renderGcpBilling,
      renderUnifiedBalance,
      renderCuTrendChart
    }} = App.views;

    // 1. Full contract rendering (GCP reconciliation + 30d Colab trend + warm + GPU + accel)
    const trend30 = [];
    for (let i = 1; i <= 30; i++) {{
      trend30.push({{
        date: '2026-11-' + String(i).padStart(2, '0'),
        jobs: i % 3 === 0 ? 2 : (i % 2),
        succeeded: i % 2,
        failed: i % 3 === 0 ? 1 : 0,
        cancelled: 0,
        cu_used: Number((i * 0.12).toFixed(3))
      }});
    }}
    const xss = '<img src=x onerror=alert(1)>';
    const fullColab = {{
      configured: true,
      source: 'sqlite',
      config: {{
        enabled: true, job_timeout_seconds: 1800, auto_terminate_orphan_minutes: 20
      }},
      supported_job_types: ['rvc_cover', 'rvc_train'],
      job_types: [
        {{
          job_type: 'rvc_cover',
          owner_module: 'song_studio',
          default_gpu: 'L4',
          fallback_gpus: ['T4'],
          allowed_gpus: ['L4', 'T4', 'A100', 'H100'],
          timeout_seconds: 1800
        }},
        {{
          job_type: 'rvc_train',
          owner_module: 'song_studio-' + xss,
          default_gpu: 'H100',
          fallback_gpus: ['A100'],
          allowed_gpus: ['H100', 'A100'],
          timeout_seconds: 3600
        }}
      ],
      worker: {{ reachable: true, compute_units: 42.5, active_sessions: 1, running_job_id: null }},
      today: {{ jobs_count: 2, cu_used: 0.85 }},
      jobs: [],
      summary: {{
        total_jobs: 18, succeeded_jobs: 16, failed_jobs: 2, cancelled_jobs: 0,
        running_jobs: 0, queued_jobs: 0, success_rate: 16/18,
        total_cu_used: 12.345, last_14d_cu_used: 6.789, last_30d_cu_used: 12.345,
        last_14d_jobs: 10, last_30d_jobs: 18
      }},
      cu_trend: trend30,
      gpu_breakdown: [
        {{ gpu: 'L4', jobs: 15, succeeded: 14, failed: 1, cu_used: 10.2, cu_share: 0.826 }},
        {{ gpu: 'T4', jobs: 3, succeeded: 2, failed: 1, cu_used: 2.145, cu_share: 0.174 }}
      ],
      warm_sessions: [
        {{
          session_name: 'sess-' + xss,
          gpu: 'L4',
          idle_ttl_seconds: 360,
          remaining_ttl_seconds: 215,
          created_at: 1760000000,
          last_used_at: 1760000100,
          expires_at: 1760000460,
          reuse_count: 3,
          setup_ready: true
        }}
      ],
      acceleration_stats: {{
        warm_pool_enabled: true, warm_allowed_gpus: ['L4', 'T4'],
        warm_idle_ttl_seconds: 360, warm_max_ttl_seconds: 900, warm_active_count: 1,
        drive_direct_jobs: 12, drive_direct_fallbacks: 2,
        warm_reuse_hits: 9, warm_cold_starts: 5,
        cache_weight_hits: 11, cache_weight_misses: 3,
        cache_venv_hits: 8, cache_venv_misses: 6, measured_jobs: 14
      }}
    }};
    App.views.cachedColabOverview = fullColab;
    renderUnifiedCloudColab(fullColab, '');
    renderColabAnalyticsOnPage(fullColab, 'colab');
    assert(
      $('cloud-colab-pills').textContent.includes('调度开启 · 按模块自选 GPU'),
      'cloud-colab-pills per-module GPU pill missing'
    );
    assert(
      $('cloud-colab-kpis').textContent.includes('2 次')
        && !$('cloud-colab-kpis').textContent.includes('日限'),
      'cloud-colab-kpis should show uncapped today job count'
    );

    const chartNodes14 = walk($('cloud-cu-chart'));
    const hits14 = chartNodes14.filter(n => n.className === 'cu-hit');
    assert(hits14.length === 14, '14d chart expected 14 hit targets, got ' + hits14.length);
    assert(chartNodes14.some(n => n.tagName === 'POLYLINE'), '14d chart missing polyline');
    for (const n of chartNodes14) {{
      for (const [k, v] of Object.entries(n.attrs)) {{
        assert(!String(v).includes('NaN'), 'SVG attr NaN: ' + k + '=' + v);
      }}
    }}
    // Hover a day column updates readout text
    hits14[0].dispatch('mouseenter');
    assert(
      $('cloud-trend-readout').textContent.includes('2026-11-17'),
      'hover readout date mismatch'
    );
    hits14[0].dispatch('mouseleave');
    assert(
      $('cloud-trend-readout').textContent.includes('近 14 天合计'),
      'leave readout reset mismatch'
    );

    // Switch to 30d window
    $('cloud-trend-30d').dispatch('click');
    assert(App.views.cloudTrendDays === 30, 'trend toggle did not switch to 30');
    assert($('cloud-trend-30d').getAttribute('aria-pressed') === 'true', '30d aria-pressed');
    assert($('colab-trend-30d').getAttribute('aria-pressed') === 'true', 'colab 30d sync');
    const hits30 = walk($('cloud-cu-chart')).filter(n => n.className === 'cu-hit');
    assert(hits30.length === 30, '30d chart expected 30 hit targets, got ' + hits30.length);

    // Warm session rendered with XSS stored safely as plain textContent (never HTML tag)
    const warmNodes = walk($('cloud-warm-sessions'));
    assert(!warmNodes.some(n => n.tagName === 'IMG'), 'XSS must never create IMG element');
    assert(
      $('cloud-warm-sessions').textContent.includes('热机 L4'),
      'warm session GPU pill missing'
    );
    assert(
      $('cloud-warm-sessions').textContent.includes('3 分 35 秒'),
      'warm TTL formatting missing'
    );

    // GPU breakdown & acceleration stats rendered
    assert($('cloud-gpu-breakdown').textContent.includes('L4'), 'GPU L4 missing');
    assert($('cloud-gpu-breakdown').textContent.includes('82.6%'), 'GPU share missing');
    assert($('cloud-accel-stats').textContent.includes('Drive 直传'), 'Drive direct missing');
    assert($('cloud-accel-stats').textContent.includes('85.7%'), 'Drive direct rate missing');

    // 2. GCP reconciliation rendering (both backend-supplied & legacy fallback)
    const gcpSynced = {{
      config: {{
        bigquery_enabled: true, enforce_credit_hard_stop: true, initial_credits_usd: 300
      }},
      bigquery: {{
        synced: true, initial_credits_usd: 300, credits_used_usd: 45.5,
        settled_remaining_usd: 254.5, unsettled_local_usd: 0.5, realtime_remaining_usd: 254.0,
        gross_cost_usd: 45.5, net_cost_usd: 0,
        latest_usage_end_ts: 1760000000, last_sync_at: 1760000600
      }},
      monitoring: {{ status: 'in_sync', last_sync_at: 1760000600, delta_tokens: 0 }},
      reconciliation: {{
        status: 'in_sync', billing_actual_usd: 45.5, billing_net_usd: 0,
        billing_plus_unsettled_usd: 46.0, local_reference_usd: 45.48,
        local_reference_basis: 'estimated', cost_delta_usd: 0.02,
        cost_delta_after_unsettled_usd: 0.52, cost_delta_ratio: 0.00044,
        credit_utilization_ratio: 45.5/300, monitoring_status: 'in_sync'
      }}
    }};
    renderUnifiedCloudGcp(gcpSynced, {{ mode: 'gcp', exhausted: false }}, null);
    assert($('cloud-gcp-pills').textContent.includes('账单对账已对齐'), 'in_sync pill missing');
    assert($('cloud-gcp-kpis').textContent.includes('+$0.0200'), 'signed delta missing');

    // Legacy GCP without reconciliation key -> falls back cleanly using dashboard usage
    const gcpLegacy = {{
      config: {{ bigquery_enabled: true, initial_credits_usd: 100 }},
      bigquery: {{
        synced: true, initial_credits_usd: 100, credits_used_usd: 10,
        settled_remaining_usd: 90, unsettled_local_usd: 5, realtime_remaining_usd: 85,
        gross_cost_usd: 10, net_cost_usd: 0
      }},
      monitoring: {{ status: 'not_synced' }}
    }};
    renderUnifiedCloudGcp(gcpLegacy, null, {{
      cost_estimates: {{
        lifetime: {{
          charged_microdollars: 15000000, estimated_microdollars: 15000000, complete: true
        }}
      }}
    }});
    assert(
      $('cloud-gcp-pills').textContent.includes('导出延迟正常'),
      'legacy export_lag fallback missing'
    );

    // 3. Legacy Colab payload (none of the #6 fields) & unavailable Colab (null)
    const legacyColab = {{
      configured: true,
      config: {{ enabled: true, preferred_gpu: 'L4', daily_job_limit: 5, daily_cu_budget: 10 }},
      worker: {{ reachable: true, compute_units: 12.0 }},
      today: {{ jobs_count: 1, cu_used: 0.4, daily_job_limit: 5, daily_cu_budget: 10 }},
      jobs: [{{ id: 'j1', status: 'succeeded', cu_used: 0.4 }}]
    }};
    renderUnifiedCloudColab(legacyColab, '');
    const legacyChartTxt = $('cloud-cu-chart').textContent;
    assert(
      legacyChartTxt.includes('暂未返回') || legacyChartTxt.includes('未返回'),
      'legacy trend empty state missing'
    );
    assert($('cloud-gpu-breakdown').textContent.includes('未返回'), 'legacy GPU fallback');
    assert($('cloud-accel-stats').textContent.includes('未上报'), 'legacy accel fallback');

    // Unavailable Colab (503) with empty & non-empty reason + zero-data 30d trend
    renderUnifiedCloudColab(null, '');
    assert($('cloud-colab-pills').textContent.includes('暂不可用'), 'unavail pill missing');
    assert(
      !$('cloud-colab-pills').textContent.includes('null'),
      'empty unavailReason must not render literal null text'
    );
    renderUnifiedCloudColab(null, 'Colab Worker 尚未配置');
    assert($('cloud-colab-pills').textContent.includes('Colab Worker 尚未配置'), 'reason pill');

    // renderColabOverview without warm sessions: no literal "null", uncapped KPIs, policy table
    renderColabOverview({{
      configured: true,
      source: 'default',
      config: {{ enabled: true, job_timeout_seconds: 1800, auto_terminate_orphan_minutes: 20 }},
      supported_job_types: ['rvc_cover', 'rvc_train'],
      job_types: fullColab.job_types,
      worker: {{ reachable: true, compute_units: 10.0, active_sessions: 0, warm_sessions: [] }},
      today: {{ jobs_count: 7, cu_used: 3.45 }},
      jobs: [
        {{
          id: 'job_dual_partial',
          job_type: 'rvc_cover',
          status: 'succeeded',
          preferred_gpu: 'L4',
          assigned_gpu: 'L4',
          cu_used: 0.42,
          created_at: 1763800000,
          finished_at: 1763800400,
          payload: {{ title: '枝垂桜', engine: 'dual', pitch: 0 }},
          result: {{
            engine_requested: 'dual',
            engine_used: 'seed_vc',
            candidates: [
              {{
                key: 'yingmusic_svc',
                engine: 'yingmusic_svc',
                status: 'failed',
                error_code: 'svc_oom'
              }},
              {{ key: 'seed_vc', engine: 'seed_vc', status: 'succeeded' }}
            ]
          }}
        }}
      ],
      warm_sessions: []
    }});
    assert(
      !$('colab-pills').textContent.includes('null'),
      'colab-pills without warm sessions must not render literal null text'
    );
    assert(
      $('colab-pills').textContent.includes('调度开启 · 按模块自选 GPU'),
      'colab-pills per-module GPU pill missing'
    );
    assert(
      $('colab-kpi-strip').textContent.includes('7 次')
        && $('colab-kpi-strip').textContent.includes('不设每日次数上限 · 排队上限 20')
        && $('colab-kpi-strip').textContent.includes('3.45 CU')
        && $('colab-kpi-strip').textContent.includes('不设每日 CU 上限 · 仅实时统计'),
      'colab-kpi-strip uncapped KPI cards mismatch'
    );
    assert(
      $('colab-state').textContent.includes('已注册作业：2 类')
        && $('colab-state').textContent.includes('1800 秒')
        && $('colab-state').textContent.includes('20 分钟'),
      'colab-state summary mismatch'
    );
    const policyTxt = $('colab-job-policies-table').textContent;
    assert(
      policyTxt.includes('翻唱学歌 (SVC/RVC)（rvc_cover）')
        && policyTxt.includes('L4 / T4 / A100 / H100')
        && policyTxt.includes('RVC 音色训练（rvc_train）')
        && policyTxt.includes('H100 / A100')
        && policyTxt.includes('3600 秒'),
      'colab-job-policies-table content mismatch: ' + policyTxt
    );
    const jobsTxt = $('colab-jobs-table').textContent;
    assert(
      jobsTxt.includes('枝垂桜')
        && jobsTxt.includes('双引擎亲挑')
        && jobsTxt.includes('1/2 候选成功 → Seed-VC')
        && jobsTxt.includes('YingMusic-SVC:svc_oom'),
      'colab-jobs-table dual candidate display mismatch: ' + jobsTxt
    );
    assert(
      !walk($('colab-job-policies-table')).some(n => n.tagName === 'IMG'),
      'XSS in job policy owner_module must never create IMG element'
    );
    assert($('colab-enabled').checked === true, 'colab-enabled not synced');
    assert($('colab-job-timeout').value === 1800, 'colab-job-timeout not synced');
    assert($('colab-orphan-minutes').value === 20, 'colab-orphan-minutes not synced');
    assert(
      colabErrorLabels.colab_gpu_not_allowed === '该作业类型不支持所选 GPU 型号',
      'colab_gpu_not_allowed label missing'
    );

    // renderGcpBilling & renderUnifiedBalance without optional pills must not render literal null
    renderGcpBilling(gcpLegacy);
    assert(!$('gcp-mon-pills').textContent.includes('null'), 'gcp-mon-pills literal null');
    renderUnifiedBalance({{ mode: 'none' }}, null, null);
    assert(
      !$('unified-balance-pills').textContent.includes('null'),
      'unified-balance-pills literal null'
    );

    const zeroTrend = trend30.map(d => ({{
      date: d.date, jobs: 0, succeeded: 0, failed: 0, cancelled: 0, cu_used: 0
    }}));
    renderCuTrendChart(
      'cloud-cu-chart', 'cloud-trend-readout', 'cloud-cu-chart-note', zeroTrend, 14
    );
    for (const n of walk($('cloud-cu-chart'))) {{
      for (const [k, v] of Object.entries(n.attrs)) {{
        assert(!String(v).includes('NaN'), 'Zero-trend SVG attr NaN: ' + k + '=' + v);
      }}
    }}

    // 4. Logout clears all cloud view state
    assert(App.views.gcpBillingState && App.views.accountBalanceState
      && $('balance-status').textContent && $('gcp-sa-status').textContent,
      'logout test must start with populated billing data');
    logout();
    assert(!App.views.gcpBillingState && !App.views.accountBalanceState
      && !$('balance-status').textContent && !$('gcp-sa-status').textContent
      && $('save-balance').disabled && $('gcp-save-config').disabled,
      'logout must clear billing data and lock stale controls in strict mode');
    assert(App.views.cloudTrendDays === 14, 'logout should reset trend days to 14');
    assert($('cloud-cu-chart').children.length === 0, 'logout should clear cloud-cu-chart');
    assert($('cloud-sync-bq').disabled === true, 'logout should disable cloud-sync-bq');
    """

    proc = run_js_harness(harness, cwd=REPO_ROOT)
    assert proc.returncode == 0, f"JS runtime test failed:\n{proc.stderr}\n{proc.stdout}"


def test_colab_and_songs_ui_physical_decoupling():
    """Verify #colab-compute and #songs are physically decoupled in HTML, JS, and runtime."""
    html = build_html()
    assert audit_html(html) == []

    collector = _IdCollector()
    collector.feed(html)
    id_set = set(collector.ids)

    # Removed Colab song/Drive coupling IDs, legacy endpoints, and removed daily limit/GPU fields
    for removed_token in (
        "colab/drive/inbox",
        "colab-drive-details",
        "colab-drive-folder-id",
        "colab-inbox-table",
        "colab-refresh-inbox",
        "colab-preferred-gpu",
        "colab-fallback-gpus",
        "colab-daily-job-limit",
        "colab-daily-cu-budget",
        "colab-jobs-progress",
        "colab-jobs-progress-label",
        "colab-cu-progress",
        "colab-cu-progress-label",
    ):
        assert removed_token not in html, f"Residual deprecated token found: {removed_token!r}"

    # Pure Colab GPU & standalone Song Studio Drive DOM IDs
    for required_id in (
        "colab-job-types",
        "colab-job-policies-table",
        "colab-enabled",
        "colab-job-timeout",
        "colab-orphan-minutes",
        "song-storage-source",
        "song-drive-details",
        "song-storage-form",
        "song-drive-folder-id",
        "song-storage-save",
        "song-storage-reset",
        "song-refresh-inbox",
        "song-inbox-table",
        "song-inbox-file",
        "song-inbox-upload",
        "song-learn-heading",
        "song-learn-engine",
        "song-learn-pitch-hint",
        "song-learn-svc-fields",
        "song-learn-refresh-voices",
        "song-learn-ref-voice",
        "song-ref-voice-file",
        "song-ref-voice-upload",
        "song-ref-voice-hint",
        "song-learn-svc-adv",
        "song-learn-svc-steps",
        "song-learn-rvc-fields",
        "song-learn-refresh-rvc-models",
        "song-learn-model",
        "song-learn-rvc-adv",
        "song-learn-rvc-defaults-hint",
        "song-learn-rvc-volume-envelope",
        "song-learn-rvc-index-rate",
        "song-learn-rvc-protect",
        "song-learn-rvc-backing-gain",
        "song-learn-rvc-skip-dereverb",
        "song-learn-rvc-skip-backing",
        "song-learn-inbox",
        "song-learn-gpu",
    ):
        assert required_id in id_set, f"Missing expected decoupled DOM id: {required_id}"

    scripts = re.findall(r"<script>(.*?)</script>", html, re.S)
    assert len(scripts) == 1
    script = scripts[0]
    assert "/admin/api/songs/inbox" in script
    assert "/admin/api/songs/ref-voices" in script
    assert "api('songs/inbox')" in script
    assert "api('songs/storage'" in script
    assert "api('songs/voices')" in script
    assert "/takes/'+" in script and "+'/audio'" in script
    assert "+'/activate'" in script
    assert "supported_job_types" in script
    assert "colab_gpu_not_allowed" in script
    assert "learn_gpu_policy" in script

    find_js_engine("No local JS engine (node/jsc) available for decoupled UI runtime test")

    core_js = (ADMIN_DIR / "src" / "js" / "01-core.js").read_text(encoding="utf-8")
    songs_storage_js = (ADMIN_DIR / "src" / "js" / "07b-songs-storage.js").read_text(
        encoding="utf-8"
    )
    songs_lib_js = (ADMIN_DIR / "src" / "js" / "07c-songs-library.js").read_text(encoding="utf-8")

    harness = f"""
    {load_admin_dom_harness(id_set)}

    {core_js}
    {songs_storage_js}
    {songs_lib_js}
    const {{ $ }} = App.core;
    const {{
      renderSongStorageBar,
      renderSongStorageDetails,
      renderSongInboxSelect,
      renderSongInboxTable,
      songErrorLabels,
      renderSongLearnGpuPolicy,
      showSongLearnResult,
      syncSongLearnEngineFields,
      clearSongLearnForm,
      renderSongVoices,
      renderSongList
    }} = App.views;

    // 1. Song storage bar displays Drive & Colab independently (Drive ready while Colab offline)
    renderSongStorageBar({{
      drive_configured: true,
      colab_configured: false,
      drive_backed_count: 3,
      cache_bytes: 1048576,
      cache_max_bytes: 31457280,
      cached_count: 2
    }});
    assert($('song-storage-pills').textContent.includes('Drive 云盘已配置'), 'Drive ready pill');
    assert(
      $('song-storage-pills').textContent.includes('Colab GPU 算力未配置'),
      'Colab unconfigured pill'
    );
    assert(
      $('song-learn-colab-hint').textContent.includes('仍可正常播放歌单'),
      'independent hint'
    );

    // 2. Drive storage details + folder ID input populate safely (including XSS text escaping)
    const xss = '<img src=x onerror=alert(1)>';
    renderSongStorageDetails({{
      configured: true,
      source: 'sqlite',
      drive_songs_folder_id: 'folder_root_123',
      folders: {{
        root: 'folder_root_123',
        models: 'folder_models_456',
        songs: 'folder_songs_789',
        inbox: 'folder_inbox_' + xss
      }},
      error: ''
    }});
    assert($('song-drive-folder-id').value === 'folder_root_123', 'folder id populated');
    assert(
      $('song-drive-details').textContent.includes('folder_models_456'),
      'models folder shown'
    );
    assert(!walk($('song-drive-details')).some(n => n.tagName === 'IMG'), 'no XSS IMG in details');
    assert($('song-storage-save').disabled === false, 'save enabled');
    assert($('song-storage-reset').disabled === false, 'reset enabled');

    // 3. Inbox table renders safely and 「填入学歌」 prefills & scrolls within #songs
    const inboxItems = [
      {{
        id: 'file_1', name: '晴天 - 周杰伦.mp3', size: 4194304,
        modified_time: '2026-11-22T09:00:00Z'
      }},
      {{ id: 'file_xss', name: xss + '.wav', size: 1024, modified_time: '' }}
    ];
    renderSongInboxSelect(inboxItems, '');
    renderSongInboxTable(inboxItems, '');
    assert(
      !walk($('song-inbox-table')).some(n => n.tagName === 'IMG'),
      'no XSS IMG in inbox table'
    );
    const prefillBtns = walk($('song-inbox-table')).filter(
      n => n.tagName === 'BUTTON' && n.textContent === '填入学歌'
    );
    assert(prefillBtns.length === 2, 'expected 2 prefill buttons');
    prefillBtns[0].dispatch('click');
    assert($('song-learn-title').value.includes('晴天'), 'prefill title failed');
    assert($('song-learn-inbox').value === '晴天 - 周杰伦.mp3', 'prefill select failed');
    assert($('song-learn-auto-search').checked === false, 'prefill unchecks auto search');
    assert($('song-learn-heading')._focused === true, 'prefill focuses learn heading');
    assert($('song-learn-heading')._scrolled === true, 'prefill scrolls learn heading');

    // 4. Song learn GPU policy select rendering, result GPU badge, error map & reset
    assert(
      songErrorLabels.colab_gpu_not_allowed
        === '翻唱作业（SVC/RVC）暂不支持该 GPU 型号（已排除不兼容卡型）',
      'song colab_gpu_not_allowed label missing'
    );
    for (const code of [
      'invalid_song_engine',
      'invalid_song_take',
      'invalid_ref_voice',
      'song_take_not_found',
      'ref_voice_not_found',
      'song_take_unavailable',
      'song_ref_voice_too_large',
      'svc_all_engines_failed'
    ]) {{
      assert(Boolean(songErrorLabels[code]), 'missing songErrorLabels.' + code);
    }}
    renderSongLearnGpuPolicy(null);
    const defOpts = $('song-learn-gpu').options;
    assert(defOpts.length === 6, 'default GPU policy should render 6 options');
    assert(
      defOpts[0].value === ''
        && defOpts[0].textContent === '默认 L4（自动回退 A100 / G4 / H100 / T4）',
      'default opt'
    );
    assert(
      defOpts.slice(1).map(o => o.value).join(',') === 'L4,A100,G4,H100,T4',
      'default allowed GPUs mismatch'
    );
    $('song-learn-gpu').value = 'A100';
    renderSongLearnGpuPolicy({{
      default_gpu: 'L4',
      fallback_gpus: ['T4'],
      allowed_gpus: ['L4', 'T4', 'A100', 'H100']
    }});
    assert($('song-learn-gpu').value === 'A100', 'valid selected GPU should be preserved');
    renderSongLearnGpuPolicy({{
      default_gpu: 'L4',
      fallback_gpus: [],
      allowed_gpus: ['L4', 'T4', xss]
    }});
    assert($('song-learn-gpu').value === '', 'disallowed previous GPU should reset to default');
    assert(
      $('song-learn-gpu').options[0].textContent === '默认 L4（不自动回退）',
      'empty fallback label mismatch'
    );
    assert(
      !walk($('song-learn-gpu')).some(n => n.tagName === 'IMG'),
      'XSS in allowed_gpus must never create IMG element'
    );
    showSongLearnResult(
      {{ id: 'job_abc', status: 'queued', preferred_gpu: 'A100', engine: 'dual' }},
      '晴天',
      '晴天 - 周杰伦.mp3',
      0
    );
    assert(
      $('song-learn-result').textContent.includes('首选 GPU：A100')
        && $('song-learn-result').textContent.includes('双引擎亲挑'),
      'song-learn-result must display preferred_gpu and engine'
    );
    $('song-learn-gpu').value = 'T4';
    $('song-learn-engine').value = 'rvc';
    syncSongLearnEngineFields();
    assert($('song-learn-svc-fields').hidden === true, 'rvc mode must hide SVC fields');
    assert($('song-learn-rvc-fields').hidden === false, 'rvc mode must show RVC fields');
    clearSongLearnForm();
    assert($('song-learn-gpu').value === '', 'clearSongLearnForm must reset song-learn-gpu');
    assert($('song-learn-engine').value === 'dual', 'clearSongLearnForm must reset engine to dual');
    assert($('song-learn-svc-fields').hidden === false, 'dual mode must show SVC fields');
    assert($('song-learn-rvc-fields').hidden === true, 'dual mode must hide RVC fields');
    assert(
      $('song-learn-rvc-volume-envelope').value === '0.25'
        && $('song-learn-rvc-skip-dereverb').checked === false
        && $('song-learn-rvc-index-rate').value === '0.15'
        && $('song-learn-rvc-protect').value === '0.42'
        && $('song-learn-rvc-backing-gain').value === '-14'
        && $('song-learn-rvc-skip-backing').checked === true,
      'rolled-back RVC default values mismatch'
    );

    // 5. Ref voices & RVC models rendering (with XSS guard)
    renderSongVoices({{
      default_ref_voice: 'hakimi_ref_22s.wav',
      ref_voices: [
        {{ id: 'ref_1', name: 'hakimi_ref_22s.wav', size: 1196032, default: true }},
        {{ id: 'ref_xss', name: xss + '.wav', size: 2048, default: false }}
      ],
      rvc_models: [
        {{ name: 'hakimi', has_index: true }},
        {{ name: 'alt_' + xss, has_index: false }}
      ]
    }});
    assert(
      $('song-learn-ref-voice').options.length === 3
        && $('song-learn-ref-voice').options[0].textContent.includes('hakimi_ref_22s.wav'),
      'ref voice select mismatch'
    );
    assert(
      $('song-learn-model').options.length === 2
        && $('song-learn-model').options[1].textContent.includes('缺 .index'),
      'rvc model select mismatch'
    );
    assert(
      !walk($('song-learn-ref-voice')).some(n => n.tagName === 'IMG')
        && !walk($('song-learn-model')).some(n => n.tagName === 'IMG'),
      'XSS in voices/models must never create IMG element'
    );

    // 6. Dual-engine song card rendering: engine badge, review_note, takes list, legacy fallback
    renderSongList([
      {{
        id: 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
        title: '枝垂桜',
        artist: 'Anna',
        tags: '日语 治愈',
        duration_ms: 50000,
        byte_size: 801271,
        drive_backed: true,
        drive_full_backed: true,
        cached_local: true,
        source_origin: 'colab',
        active_engine: 'yingmusic_svc',
        active_take: 'yingmusic_svc',
        audition_status: 'picked',
        audition_selected_engine: 'yingmusic_svc',
        review_note: '这版气息张力很足，听感更真唱喵~ ' + xss,
        takes: [
          {{
            key: 'yingmusic_svc',
            engine: 'yingmusic_svc',
            status: 'succeeded',
            active: true,
            playable: true,
            duration_ms: 50000,
            byte_size: 801271,
            drive_full_backed: true,
            acoustic_metrics: {{
              chorus_mean_db: -11.5,
              chorus_dynamic_range_db: 6.4,
              clipped_peak_flag: false
            }}
          }},
          {{
            key: 'seed_vc',
            engine: 'seed_vc',
            status: 'succeeded',
            active: false,
            playable: true,
            duration_ms: 50000,
            byte_size: 790000,
            drive_full_backed: true,
            acoustic_metrics: {{
              chorus_mean_db: -12.0,
              chorus_dynamic_range_db: 5.1,
              clipped_peak_flag: false
            }}
          }}
        ]
      }},
      {{
        id: 'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb',
        title: '旧歌兼容',
        artist: '',
        tags: '',
        duration_ms: 42000,
        byte_size: 650000,
        drive_backed: false,
        source_origin: 'local'
      }}
    ], App.views.songGeneration);
    const listText = $('song-list').textContent;
    assert(
      listText.includes('YingMusic-SVC')
        && listText.includes('猫猫亲挑')
        && listText.includes('这版气息张力很足')
        && listText.includes('保留候选版本（2）')
        && listText.includes('Seed-VC')
        && listText.includes('高潮 -11.5 dB')
        && listText.includes('动态差 6.4 dB')
        && listText.includes('设为当前')
        && listText.includes('旧歌兼容'),
      'dual-engine song card render mismatch: ' + listText
    );
    assert(
      !walk($('song-list')).some(n => n.tagName === 'IMG'),
      'XSS in review_note or song metadata must never create IMG element'
    );
    """

    proc = run_js_harness(harness, cwd=REPO_ROOT)
    assert proc.returncode == 0, f"Song decoupled JS test failed:\n{proc.stderr}\n{proc.stdout}"


def test_colab_config_and_song_learn_form_submit_payloads():
    """Verify #colab-config-form and #song-learn-form submit payloads via actual JS listeners."""
    find_js_engine("No local JS engine (node/jsc) available for form submit payload test")

    html = build_html()
    collector = _IdCollector()
    collector.feed(html)

    core_js = (ADMIN_DIR / "src" / "js" / "01-core.js").read_text(encoding="utf-8")
    colab_js = (ADMIN_DIR / "src" / "js" / "08b-colab.js").read_text(encoding="utf-8")
    songs_storage_js = (ADMIN_DIR / "src" / "js" / "07b-songs-storage.js").read_text(
        encoding="utf-8"
    )
    songs_lib_js = (ADMIN_DIR / "src" / "js" / "07c-songs-library.js").read_text(encoding="utf-8")

    harness = f"""
    {load_admin_dom_harness(collector.ids)}

    {core_js}
    const {{ $ }} = App.core;

    const calls = [];
    const pendingTasks = [];
    const origBusy = App.core.busy;
    App.core.busy = (btn, fn) => {{
      const p = origBusy(btn, fn);
      pendingTasks.push(p);
      return p;
    }};
    App.core.api = async (path, method='GET', data) => {{
      calls.push({{ path, method, data }});
      if (path === 'colab' && method === 'PUT') return {{ config: data }};
      if (path === 'songs/learn' && method === 'POST') {{
        return {{ id: 'job_99', status: 'queued', preferred_gpu: data.gpu || 'L4' }};
      }}
      return {{}};
    }};

    {colab_js}
    {songs_storage_js}
    {songs_lib_js}
    App.views.renderColabOverview = () => {{}};
    App.views.songs = async () => {{}};

    (async () => {{
      // 1. #colab-config-form submits only enabled, job_timeout_seconds,
      //    auto_terminate_orphan_minutes.
      $('colab-enabled').checked = true;
      $('colab-job-timeout').value = '2400';
      $('colab-orphan-minutes').value = '30';
      $('colab-config-form').dispatch('submit');
      await Promise.all(pendingTasks.splice(0));
      assert(calls.length === 1, 'expected 1 colab PUT call');
      const colabKeys = Object.keys(calls[0].data).sort().join(',');
      assert(
        colabKeys === 'auto_terminate_orphan_minutes,enabled,job_timeout_seconds',
        'unexpected colab PUT payload keys: ' + colabKeys
      );
      assert(calls[0].data.job_timeout_seconds === 2400, 'timeout mismatch');
      assert(calls[0].data.auto_terminate_orphan_minutes === 30, 'orphan mins mismatch');

      // 2. #song-learn-form without explicit GPU omits gpu field and defaults to engine=dual
      $('song-learn-title').value = '晴天';
      $('song-learn-pitch').value = '0';
      $('song-learn-engine').value = '';
      $('song-learn-inbox').value = '';
      $('song-learn-gpu').value = '';
      $('song-learn-auto-search').checked = true;
      $('song-learn-form').dispatch('submit');
      await Promise.all(pendingTasks.splice(0));
      assert(calls.length === 2, 'expected first song learn POST');
      assert(!('gpu' in calls[1].data), 'default GPU selection must omit gpu field');
      assert(calls[1].data.engine === 'dual', 'default engine must be dual');
      assert(!('volume_envelope' in calls[1].data), 'SVC mode must omit RVC params');
      assert(
        $('song-learn-result').textContent.includes('首选 GPU：L4')
          && $('song-learn-result').textContent.includes('双引擎亲挑'),
        'default submit result must show preferred_gpu L4 and engine'
      );

      // 3. #song-learn-form with explicit GPU + seed_vc + ref_voice + svc_steps
      $('song-learn-title').value = '夜曲';
      $('song-learn-pitch').value = '2';
      $('song-learn-engine').value = 'seed_vc';
      $('song-learn-ref-voice').value = 'hakimi_ref_22s.wav';
      $('song-learn-ref-voice').selectedOptions = [{{ dataset: {{ fileId: 'ref_id_1' }} }}];
      $('song-learn-svc-steps').value = '40';
      $('song-learn-inbox').value = '';
      $('song-learn-gpu').value = 'A100';
      $('song-learn-auto-search').checked = true;
      $('song-learn-form').dispatch('submit');
      await Promise.all(pendingTasks.splice(0));
      assert(calls.length === 3, 'expected second song learn POST');
      assert(calls[2].data.gpu === 'A100', 'explicit GPU selection must send gpu=A100');
      assert(calls[2].data.engine === 'seed_vc', 'engine must be seed_vc');
      assert(calls[2].data.ref_voice === 'hakimi_ref_22s.wav', 'ref_voice mismatch');
      assert(calls[2].data.ref_audio_file_id === 'ref_id_1', 'ref_audio_file_id mismatch');
      assert(calls[2].data.svc_steps === 40, 'svc_steps mismatch');
      assert(!('model_name' in calls[2].data), 'seed_vc must omit RVC model_name');
      assert(
        $('song-learn-result').textContent.includes('首选 GPU：A100'),
        'override submit result must show preferred_gpu A100'
      );
      assert($('song-learn-gpu').value === '', 'song-learn-gpu must reset after submit');
      assert($('song-learn-engine').value === 'dual', 'engine must reset to dual after submit');

      // 4. #song-learn-form in rvc mode sends rolled-back RVC defaults and omits SVC fields
      $('song-learn-title').value = '老歌测试';
      $('song-learn-pitch').value = '-2';
      $('song-learn-engine').value = 'rvc';
      $('song-learn-model').value = 'hakimi';
      $('song-learn-rvc-volume-envelope').value = '0.25';
      $('song-learn-rvc-index-rate').value = '0.15';
      $('song-learn-rvc-protect').value = '0.42';
      $('song-learn-rvc-backing-gain').value = '-14';
      $('song-learn-rvc-skip-dereverb').checked = false;
      $('song-learn-rvc-skip-backing').checked = true;
      $('song-learn-inbox').value = '';
      $('song-learn-gpu').value = '';
      $('song-learn-auto-search').checked = true;
      $('song-learn-form').dispatch('submit');
      await Promise.all(pendingTasks.splice(0));
      assert(calls.length === 4, 'expected third song learn POST');
      assert(calls[3].data.engine === 'rvc', 'engine must be rvc');
      assert(calls[3].data.model_name === 'hakimi', 'model_name mismatch');
      assert(calls[3].data.volume_envelope === 0.25, 'volume_envelope mismatch');
      assert(calls[3].data.skip_dereverb === false, 'skip_dereverb mismatch');
      assert(calls[3].data.skip_backing === true, 'skip_backing mismatch');
      assert(calls[3].data.backing_gain_db === -14, 'backing_gain_db mismatch');
      assert(!('ref_voice' in calls[3].data) && !('svc_steps' in calls[3].data), 'rvc omits SVC');

      // 5. Dual-engine song take preview & activate buttons use path-only URLs (zero query params)
      App.core.token = 'test-token';
      const fetchPaths = [];
      const origCreateObjectURL = globalThis.URL?.createObjectURL;
      globalThis.URL = {{
        createObjectURL() {{ return 'blob:take-seed-vc'; }},
        revokeObjectURL() {{}}
      }};
      App.actions.songRequest = async (path) => {{
        fetchPaths.push('/admin/api/songs' + path);
        return {{ blob: async () => ({{}}) }};
      }};
      function walkAll(node, acc=[]) {{
        acc.push(node);
        for (const c of (node.children || [])) walkAll(c, acc);
        return acc;
      }}
      App.views.renderSongList([
        {{
          id: 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
          title: '枝垂桜',
          duration_ms: 50000,
          byte_size: 800000,
          drive_backed: true,
          active_engine: 'yingmusic_svc',
          active_take: 'yingmusic_svc',
          takes: [
            {{
              key: 'yingmusic_svc',
              engine: 'yingmusic_svc',
              status: 'succeeded',
              active: true,
              playable: true
            }},
            {{
              key: 'seed_vc',
              engine: 'seed_vc',
              status: 'succeeded',
              active: false,
              playable: true
            }}
          ]
        }}
      ], App.views.songGeneration);
      const btns = walkAll($('song-list')).filter(n => n.tagName === 'BUTTON');
      const previewAltBtn = btns.find(b => b.textContent === '试听此版');
      const activateAltBtn = btns.find(b => b.textContent === '设为当前');
      assert(Boolean(previewAltBtn) && Boolean(activateAltBtn), 'take action buttons missing');
      previewAltBtn.dispatch('click');
      await Promise.all(pendingTasks.splice(0));
      const expectedTakeUrl =
        '/admin/api/songs/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/takes/seed_vc/audio';
      assert(
        fetchPaths.length === 1
          && fetchPaths[0] === expectedTakeUrl
          && !fetchPaths[0].includes('?'),
        'take preview URL mismatch: ' + JSON.stringify(fetchPaths)
      );
      assert(
        $('song-list').textContent.includes('正在试听备用版：Seed-VC'),
        'playing hint should show non-active take preview'
      );
      activateAltBtn.dispatch('click');
      await Promise.all(pendingTasks.splice(0));
      assert(
        calls.length === 5
          && calls[4].method === 'POST'
          && calls[4].path === 'songs/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/takes/seed_vc/activate'
          && !calls[4].path.includes('?'),
        'take activate API mismatch: ' + JSON.stringify(calls[4])
      );
      if (origCreateObjectURL) globalThis.URL.createObjectURL = origCreateObjectURL;
      if (typeof print === 'function') print('FORM_AND_TAKES_OK');
      else console.log('FORM_AND_TAKES_OK');
    }})().catch(err => {{
      if (typeof process !== 'undefined' && process.exit) {{
        console.error(err);
        process.exit(1);
      }}
      throw err;
    }});
    """

    proc = run_js_harness(harness, cwd=REPO_ROOT)
    assert proc.returncode == 0, f"Form submit JS test failed:\n{proc.stderr}\n{proc.stdout}"
    assert "FORM_AND_TAKES_OK" in proc.stdout, (
        f"Async JS test did not reach completion sentinel:\n{proc.stderr}\n{proc.stdout}"
    )


def test_overview_ledger_non_blocking_colab_and_panel_fold():
    """Verify non-blocking Colab fetch, one-shot refresh retry, and .panel-fold structure."""
    html = build_html()
    assert audit_html(html) == []
    policy = content_security_policy(html)
    assert "script-src 'sha256-" in policy
    assert "style-src 'sha256-" in policy

    collector = _IdCollector()
    collector.feed(html)
    id_set = set(collector.ids)
    assert len(collector.ids) == len(id_set)

    for required_id in (
        "overview-colab-sync-note",
        "overview-cloud-details",
        "cloud-colab-sync-note",
        "cloud-fold-breakdown",
        "ledger-fold-breakdown",
        "ledger-fold-work-cache",
        "ledger-fold-bq-config",
        "ledger-fold-gcp-sa",
        "ledger-fold-mon-detail",
        "community-fold-tiers",
        "community-fold-history",
        "colab-sync-note",
        "colab-fold-breakdown",
        "colab-fold-policies",
    ):
        assert required_id in id_set, f"Missing panel-fold / sync DOM id: {required_id}"

    # Verify ledger heavy tables/forms sit inside .panel-fold while core summary stays open.
    panels = dict(re.findall(r'<section id="([^"]+)" class="tab"[^>]*>(.*?)</section>', html, re.S))
    ledger_html = panels["ledger"]
    assert "panel-fold" in ledger_html
    assert 'id="token-ledger"' in ledger_html.split('id="ledger-fold-breakdown"')[0]
    breakdown_block = ledger_html.split('id="ledger-fold-breakdown"')[1].split(
        'id="ledger-fold-work-cache"'
    )[0]
    for elem_id in ("provider-ledger", "model-ledger", "thinking-ledger"):
        assert f'id="{elem_id}"' in breakdown_block

    work_cache_block = ledger_html.split('id="ledger-fold-work-cache"')[1].split(
        'data-section-group="billing"'
    )[0]
    for elem_id in ("work-ledger", "cost-ledger", "effective-cache", "cache-alert"):
        assert f'id="{elem_id}"' in work_cache_block

    bq_fold_block = ledger_html.split('id="ledger-fold-bq-config"')[1].split(
        'id="gcp-sync-monitoring"'
    )[0]
    for elem_id in ("gcp-credits-table", "gcp-bq-sql", "gcp-bq-form", "gcp-sa-form"):
        assert f'id="{elem_id}"' in bq_fold_block

    mon_fold_block = ledger_html.split('id="ledger-fold-mon-detail"')[1].split(
        'data-section-group="budget"'
    )[0]
    for elem_id in ("gcp-mon-compare-table", "gcp-mon-models-table", "gcp-mon-form"):
        assert f'id="{elem_id}"' in mon_fold_block

    # Zero query parameters in API calls.
    scripts = re.findall(r"<script>(.*?)</script>", html, re.S)
    assert len(scripts) == 1
    script = scripts[0]
    assert not re.search(r"api\(\s*['\"][^'\"\n]*\?", script)
    assert "api('colab/refresh','POST')" in script

    find_js_engine("No local JS engine (node/jsc) available for non-blocking Colab runtime test")

    core_js = (ADMIN_DIR / "src" / "js" / "01-core.js").read_text(encoding="utf-8")
    ledger_js = (ADMIN_DIR / "src" / "js" / "02-overview-ledger.js").read_text(encoding="utf-8")

    harness = f"""
    'use strict';
    {load_admin_dom_harness(id_set)}
    // Wire gcp-bq-form inside a closed <details> ancestor to verify dirty auto-expand.
    const bqFold = byId.get('ledger-fold-bq-config');
    bqFold.tagName = 'DETAILS';
    bqFold.open = false;
    byId.get('gcp-bq-form').parentElement = bqFold;
    const hardStop = byId.get('gcp-hard-stop');
    hardStop.tagName = 'INPUT';
    hardStop.type = 'checkbox';
    const projectInput = byId.get('gcp-billing-project');
    projectInput.tagName = 'INPUT';
    byId.get('gcp-bq-form').append(hardStop, projectInput, byId.get('gcp-grants-list'));
    const monInput = byId.get('gcp-mon-project');
    monInput.tagName = 'INPUT';
    byId.get('gcp-mon-form').append(monInput);
    const ledgerTab = byId.get('ledger');
    ledgerTab.tagName = 'SECTION';
    ledgerTab.className = 'tab';
    const budgetForm = byId.get('budget-policy');
    ledgerTab.append(budgetForm, bqFold, byId.get('gcp-mon-form'));
    const daily = byId.get('budget-daily'), monthly = byId.get('budget-monthly');
    daily.tagName = monthly.tagName = 'INPUT';
    daily.type = monthly.type = 'number';
    const saveBudget = document.createElement('button');
    saveBudget.setAttribute('type', 'submit');
    budgetForm.append(daily, monthly, saveBudget);
    const balance = byId.get('balance-input'), balanceForm = byId.get('balance-form');
    balance.tagName = 'INPUT';
    balance.type = 'number';
    ledgerTab.append(balanceForm);
    const saveBalance = byId.get('save-balance');
    saveBalance.tagName = 'BUTTON';
    saveBalance.setAttribute('type', 'submit');
    balanceForm.append(balance, saveBalance);

    const scheduledTimers = domHarness.recordTimeouts();

    {core_js}
    const {{ $, markDirty }} = App.core;
    App.core.token = 'test-token';
    App.core.confirmDialog = async () => true;
    const pendingTasks = [];
    const origBusy = App.core.busy;
    App.core.busy = (btn, fn) => {{
      const p = origBusy(btn, fn);
      pendingTasks.push(p);
      return p;
    }};

    const apiCalls = [];
    let colabResolvers = [], monthlyLimit = 50, billingProject = 'initial', monProject = 'first';
    let hardStopEnabled = false, creditGrants = [];
    const sampleOverview = {{
      primary_model: 'hydrogen',
      uptime_seconds: 3720,
      minute_requests: 2,
      minute_limit: 30,
      daily_limit_usd: 5,
      metrics: [],
      pipeline: {{ gate: 0, generating: 0, image_cache_bytes: 0 }},
      usage: {{
        timezone: 'Asia/Shanghai',
        day_local: '2026-11-26',
        lanes: [{{ lane: 'chat', amount: 120000, calls: 4 }}],
        categories: [{{ category: 'chat', amount: 120000, calls: 4 }}],
        token_usage: {{
          today: {{ calls: 4, known_usage_calls: 4, input_tokens: 1000, cached_tokens: 500,
                    output_tokens: 200, thought_tokens: 50, cache_known_calls: 4,
                    interaction_calls: 4, cache_hit_ratio: 0.5, by_provider: [], by_model: [],
                    by_thinking: [], effective_cache_calls: 4, effective_cache_hit_ratio: 0.9 }},
          month: {{ calls: 4, known_usage_calls: 4, input_tokens: 1000, cached_tokens: 500,
                    output_tokens: 200, thought_tokens: 50, cache_known_calls: 4,
                    interaction_calls: 4, cache_hit_ratio: 0.5, by_provider: [], by_model: [],
                    by_thinking: [], effective_cache_calls: 4, effective_cache_hit_ratio: 0.9 }},
          lifetime: {{ calls: 4, known_usage_calls: 4, input_tokens: 1000, cached_tokens: 500,
                       output_tokens: 200, thought_tokens: 50, cache_known_calls: 4,
                       interaction_calls: 4, cache_hit_ratio: 0.5, by_provider: [], by_model: [],
                       by_thinking: [], effective_cache_calls: 4, effective_cache_hit_ratio: 0.9 }}
        }},
        cost_estimates: {{}},
        cache_health: {{ prefix_busts_today: 0 }},
        recent_work: [],
        history: {{ since_utc: '2026-11-01' }}
      }},
      budget_status: {{
        daily: 120000, daily_limit: 5000000, monthly: 120000, monthly_limit: 50000000,
        total: 120000, sub_budgets: {{}}
      }},
      rest_hours: null,
      notebook: {{ enabled: false }}
    }};

    App.core.api = (path, method='GET', data) => {{
      apiCalls.push({{ path, method, data }});
      if (path === 'colab' || path === 'colab/refresh') {{
        return new Promise(resolve => colabResolvers.push({{ path, method, resolve }}));
      }}
      if (path === 'global/overview' || path === 'global/dashboard') {{
        return Promise.resolve(sampleOverview);
      }}
      if (path === 'budget') {{
        if (method === 'PUT') monthlyLimit = data.monthly_usd;
        if (method === 'DELETE') monthlyLimit = '20';
        return Promise.resolve({{
          source: 'env',
          config: {{
            daily_usd: 5, monthly_usd: monthlyLimit, user_daily_usd: 1, patrol_daily_usd: 1,
            memory_daily_usd: 1, proactive_daily_usd: 1, admin_daily_usd: 1
          }}
        }});
      }}
      if (path === 'global/providers') {{
        return Promise.resolve({{ config: {{ vertex_enabled: true }}, credentials: {{}} }});
      }}
      if (path === 'gcp-billing' || path === 'gcp-billing/credentials') {{
        if (method === 'PUT') {{
          billingProject = data.billing_project ?? billingProject;
          monProject = data.monitoring_project ?? monProject;
          hardStopEnabled = data.enforce_credit_hard_stop ?? hardStopEnabled;
          creditGrants = data.credit_grants ?? creditGrants;
        }} else if (method === 'DELETE') {{
          billingProject = 'default-billing';
          monProject = 'default-monitor';
          hardStopEnabled = true;
          creditGrants = [];
        }}
        return Promise.resolve({{
          source: 'env',
          config: {{
            billing_project: billingProject,
            monitoring_project: monProject,
            bigquery_enabled: false, enforce_credit_hard_stop: hardStopEnabled,
            initial_credits_usd: 0,
            bigquery_sync_interval_seconds: 1800, monitoring_enabled: false,
            monitoring_sync_interval_seconds: 300, credit_grants: creditGrants
          }},
          credentials: {{}},
          bigquery: {{ synced: false }},
          monitoring: {{ status: 'not_synced' }}
        }});
      }}
      if (path === 'account-balance') {{
        return Promise.resolve({{ mode: 'none' }});
      }}
      return Promise.resolve({{}});
    }};

    {ledger_js}
    const {{ dashboard, ledger }} = App.views;

    async function flushMicrotasks() {{
      for (let i = 0; i < 6; i++) await Promise.resolve();
    }}

    (async () => {{
      // 1. dashboard() renders immediately WITHOUT waiting for api('colab')
      await dashboard();
      assert(colabResolvers.length === 1 && colabResolvers[0].path === 'colab',
        'colab should be in-flight');
      assert($('stat-calls').textContent === '4',
        'overview must render immediately before colab resolves');

      // Resolve colab with worker_refreshing=true -> shows hint & schedules ONE 3000ms timer
      colabResolvers.shift().resolve({{
        configured: true,
        worker_cached: true,
        worker_refreshing: true,
        config: {{ enabled: true }},
        worker: {{ reachable: true, compute_units: null, refreshing: true }},
        today: {{ jobs_count: 1, cu_used: 0.2 }}
      }});
      await flushMicrotasks();
      assert($('overview-colab-sync-note').hidden === false,
        'overview sync note must be visible when refreshing');
      assert($('overview-colab-sync-note').textContent.includes('正在后台同步最新 CU 余额'),
        'overview sync note text mismatch');
      const retryTimers1 = scheduledTimers.filter(t => t.ms === 3000 && !t.cleared);
      assert(retryTimers1.length === 1, 'must schedule exactly one 3000ms follow-up timer');

      // Fire the one-shot follow-up; even if still refreshing, must NOT schedule a loop timer
      retryTimers1[0].fn();
      assert(colabResolvers.length === 1 && colabResolvers[0].path === 'colab',
        'follow-up should call api(colab)');
      colabResolvers.shift().resolve({{
        configured: true,
        worker_cached: true,
        worker_refreshing: true,
        config: {{ enabled: true }},
        worker: {{ reachable: true, compute_units: 18.5, refreshing: true }},
        today: {{ jobs_count: 1, cu_used: 0.2 }}
      }});
      await flushMicrotasks();
      assert(
        scheduledTimers.filter(t => t.ms === 3000).length === 1,
        'follow-up must NEVER loop-schedule another 3000ms timer'
      );

      // 2. ledger() renders immediately WITHOUT waiting for api('colab')
      App.views.cachedColabOverview = null;
      const workingApi = App.core.api;
      App.core.api = (path, ...args) => path === 'gcp-billing'
        ? Promise.reject(Error('HTTP 503')) : workingApi(path, ...args);
      // After a failed load the user can start editing before the first successful read.
      balance.value = '58.88';
      balanceForm.dispatch('input', {{target: balance}});
      await ledger();
      assert(balance.value === '58.88' && App.core.isFormDirty(balanceForm),
        'the first successful ledger read must preserve an in-progress balance correction');
      App.core.clearTabDirty('ledger');
      const gcpControls = [projectInput, hardStop, monInput, $('gcp-add-grant'),
        $('gcp-save-config'), $('gcp-save-mon'), $('gcp-reset-config')];
      assert(gcpControls.every(c => c.disabled) && !$('refresh-gcp-billing').disabled
        && $('gcp-bq-status').textContent.includes('刷新'),
        'first billing failure must block incomplete edits and offer retry');
      App.core.api = workingApi;
      $('refresh-gcp-billing').dispatch('click');
      await Promise.all(pendingTasks.splice(0));
      assert(gcpControls.every(c => !c.disabled)
        && projectInput.value === billingProject && monInput.value === monProject,
        'billing retry must populate and unlock both configuration forms');
      assert(colabResolvers.length === 1 && colabResolvers[0].path === 'colab',
        'ledger colab should be in-flight');
      assert($('token-ledger').textContent.includes('1000'),
        'ledger must render main tables before colab resolves');
      assert(!$('budget-periods').textContent.includes('累计总上限'),
        'budget-periods must not render removed cumulative total cap row');
      assert($('cloud-colab-pills').textContent.includes('正在同步'),
        'cloud colab card should show non-blocking syncing pill');

      // Resolve ledger colab with fresh cached balance
      colabResolvers.shift().resolve({{
        configured: true,
        worker_cached: true,
        worker_cache_age_seconds: 12,
        worker_refreshing: false,
        config: {{ enabled: true }},
        worker: {{ reachable: true, compute_units: 35.5 }},
        today: {{ jobs_count: 2, cu_used: 0.5 }},
        warm_sessions: []
      }});
      await flushMicrotasks();
      assert($('cloud-colab-kpis').textContent.includes('35.50 CU'),
        'ledger colab card must update locally after async resolve');
      assert($('cloud-colab-sync-note').textContent.includes('12 秒前'),
        'cache age hint mismatch');

      // 3. Manual cloud-refresh triggers POST colab/refresh (zero query params)
      App.core.tab = 'ledger';
      daily.value = '7.55';
      budgetForm.dispatch('input', {{target: daily}});
      assert(App.core.isFormDirty(budgetForm), 'daily change must trigger discard confirmation');
      $('cloud-refresh').dispatch('click');
      await flushMicrotasks();
      assert(
        colabResolvers.length === 1
          && colabResolvers[0].path === 'colab/refresh'
          && colabResolvers[0].method === 'POST',
        'cloud-refresh must POST colab/refresh'
      );
      colabResolvers.shift().resolve({{
        configured: true,
        worker_cached: false,
        worker_cache_age_seconds: 0,
        worker_refreshing: false,
        config: {{ enabled: true }},
        worker: {{ reachable: true, compute_units: 34.25 }},
        today: {{ jobs_count: 2, cu_used: 0.5 }},
        warm_sessions: []
      }});
      await Promise.all(pendingTasks.splice(0));
      assert($('cloud-colab-kpis').textContent.includes('34.25 CU'),
        'manual refresh must render updated live balance');
      assert(String(daily.value) === '5' && !App.core.isFormDirty(budgetForm),
        'cloud-only refresh must restore a discarded budget');
      monthly.value = '77';
      budgetForm.dispatch('input', {{target: monthly}});
      budgetForm.dispatch('submit');
      await Promise.all(pendingTasks.splice(0));
      const put = apiCalls.find(c => c.path === 'budget' && c.method === 'PUT');
      assert(String(put.data.daily_usd) === '5' && put.data.monthly_usd === '77',
        'a later save must not resubmit the discarded daily budget');

      // Editing again while PUT is pending must not be overwritten by the subsequent ledger GET.
      monthly.value = '76';
      budgetForm.dispatch('input', {{target: monthly}});
      budgetForm.dispatch('submit');
      monthly.value = '77';
      budgetForm.dispatch('input', {{target: monthly}});
      await Promise.all(pendingTasks.splice(0));
      assert(monthly.value === '77' && App.core.isFormDirty(budgetForm),
        'returning to the old value during PUT is a new edit relative to the saved amount');
      App.core.clearTabDirty('ledger');
      assert(monthly.value === '76' && !App.core.isFormDirty(budgetForm),
        'discard uses the submitted budget instead of the subsequent edit');

      // A failed worker probe resolves to null. Partial and full failures must both be visible.
      const originalApi = App.core.api;
      const failures = new Set(['colab/refresh']);
      App.core.api = (path, ...args) => failures.has(path)
        ? Promise.reject(Error('HTTP 503')) : originalApi(path, ...args);
      $('cloud-refresh').dispatch('click');
      await Promise.all(pendingTasks.splice(0));
      assert($('notice').getAttribute('role') === 'alert'
        && $('notice-text').textContent.includes('Colab')
        && $('notice-text').textContent.includes('部分'), 'partial failure must identify Colab');
      failures.add('gcp-billing');
      failures.add('account-balance');
      $('cloud-refresh').dispatch('click');
      await Promise.all(pendingTasks.splice(0));
      assert($('notice').getAttribute('role') === 'alert'
        && $('notice-text').textContent.includes('失败')
        && !$('notice-text').textContent.includes('部分'), 'three 503s must report failure');
      failures.clear();

      // A configured worker can fail its live probe and return a cached balance with HTTP 200.
      $('cloud-refresh').dispatch('click');
      await flushMicrotasks();
      colabResolvers.shift().resolve({{
        configured: true, config: {{ enabled: true }},
        worker: {{ reachable: false, compute_units: 22.05, error: 'ReadTimeout' }}
      }});
      await Promise.all(pendingTasks.splice(0));
      assert($('notice').getAttribute('role') === 'alert'
        && $('notice-text').textContent.includes('部分云资源刷新失败：Colab')
        && $('cloud-colab-kpis').textContent.includes('22.05 CU')
        && $('cloud-colab-sync-note').textContent.includes('上次'), 'offline CU is stale');
      $('cloud-refresh').dispatch('click');
      await flushMicrotasks();
      colabResolvers.shift().resolve({{
        configured: false, worker: {{ reachable: false, error: 'colab_unconfigured' }}
      }});
      await Promise.all(pendingTasks.splice(0));
      assert($('notice').getAttribute('role') === 'status'
        && $('notice-text').textContent.includes('Colab 未配置')
        && !$('cloud-colab-kpis').textContent.includes('离线'), 'unconfigured worker is skipped');

      // Reset updates the current ledger without overwriting an outstanding budget edit.
      sampleOverview.budget_circuit_open = true;
      await ledger({{ refreshColab: false }});
      assert(!$('reset-budget-circuit').hidden, 'circuit action should be visible');
      monthly.value = '68';
      budgetForm.dispatch('input', {{target: monthly}});
      sampleOverview.budget_circuit_open = false;
      $('reset-budget-circuit').dispatch('click');
      await Promise.all(pendingTasks.splice(0));
      assert($('reset-budget-circuit').hidden && $('budget-source').textContent.includes('允许'),
        'reset must refresh the current ledger status');
      assert(monthly.value === '68' && App.core.isFormDirty(budgetForm),
        'reset must preserve unsaved budget values');

      // Delay an actual GET snapshot, then save through the normal form before delivering it.
      App.core.api = originalApi;
      function pauseResponse(endpoint, verb='GET') {{
        let release;
        const started = new Promise(ready => {{
          App.core.api = (path, method='GET', data) => {{
            const response = originalApi(path, method, data);
            if (path !== endpoint || method !== verb) return response;
            App.core.api = originalApi;
            return new Promise(resolve => {{
              release = () => resolve(response);
              ready();
            }});
          }};
        }});
        return {{ started, resume: () => release() }};
      }}
      App.core.clearTabDirty('ledger');
      for (const [path, limit] of [['budget', '72'], ['account-balance', '63']]) {{
        const paused = pauseResponse(path);
        $('reset-budget-circuit').dispatch('click');
        const reset = pendingTasks.shift();
        await paused.started;
        monthly.value = limit;
        budgetForm.dispatch('input', {{target: monthly}});
        budgetForm.dispatch('submit');
        await Promise.all(pendingTasks.splice(0));
        paused.resume();
        await reset;
        assert(monthly.value === limit && !App.core.isFormDirty(budgetForm),
          'late circuit reset read must not overwrite saved budget at ' + path);
        daily.value = '6';
        budgetForm.dispatch('input', {{target: daily}});
        budgetForm.dispatch('submit');
        await Promise.all(pendingTasks.splice(0));
        assert(monthlyLimit === limit, 'saving daily budget must not revert the monthly limit');
      }}

      // A newer circuit refresh can supersede the GET following a successful budget reset.
      daily.value = '88';
      budgetForm.dispatch('input', {{target: daily}});
      const budgetRead = pauseResponse('budget');
      $('reset-budget').dispatch('click');
      const resetting = Promise.all(pendingTasks.splice(0));
      await budgetRead.started;
      $('reset-budget-circuit').dispatch('click');
      await Promise.all(pendingTasks.splice(0));
      budgetRead.resume();
      await resetting;
      assert(String(daily.value) === '5' && monthly.value === '20'
        && !App.core.isFormDirty(budgetForm),
        'a newer ledger refresh must not keep the discarded budget');

      // A reset discards the old draft, while edits made during DELETE belong to the next save.
      for (const [path, button, form, input, edit, baseline] of [
        ['budget', 'reset-budget', budgetForm, monthly, '43', '20'],
        ['account-balance', 'clear-balance', balanceForm, balance, '42', '']
      ]) {{
        input.value = '87';
        form.dispatch('input', {{target: input}});
        const paused = pauseResponse(path, 'DELETE');
        $(button).dispatch('click');
        await paused.started;
        assert((path === 'budget' ? saveBudget : saveBalance).disabled,
          'cannot save a stale form while resetting ' + path);
        input.value = edit;
        form.dispatch('input', {{target: input}});
        paused.resume();
        await Promise.all(pendingTasks.splice(0));
        assert(input.value === edit && App.core.isFormDirty(form),
          'keep edits during ' + path + ' reset');
        App.core.clearTabDirty('ledger');
        assert(input.value === baseline, 'use reset baseline on discard at ' + path);
      }}
      for (const path of ['gcp-billing', 'account-balance']) {{
        const paused = pauseResponse(path);
        $('refresh-gcp-billing').dispatch('click');
        const refresh = pendingTasks.shift();
        await paused.started;
        $('gcp-billing-project').value = 'project-' + path;
        $('gcp-bq-form').dispatch('submit');
        await Promise.all(pendingTasks.splice(0));
        paused.resume();
        await refresh;
        assert(billingProject === 'project-' + path
          && $('gcp-billing-project').value === billingProject
          && App.views.gcpBillingState.config.billing_project === billingProject,
          'late billing refresh must not overwrite the saved project at ' + path);
      }}

      // The earlier PUT finishes last and carries a stale copy of the other form.
      for (const [first, second, button] of [
        ['gcp-mon-form', 'gcp-bq-form', 'gcp-save-mon'],
        ['gcp-bq-form', 'gcp-mon-form', 'gcp-save-config']
      ]) {{
        const paused = pauseResponse('gcp-billing', 'PUT');
        const bq = 'billing-' + first, mon = 'monitor-' + first;
        $('gcp-billing-project').value = bq;
        $('gcp-mon-project').value = mon;
        $(first).dispatch('submit');
        const original = pendingTasks.shift();
        await paused.started;
        $(second).dispatch('submit');
        await Promise.all(pendingTasks.splice(0));
        assert($(button).disabled && $('gcp-reset-config').disabled,
          'another save must not unlock reset or pending ' + first);
        paused.resume();
        await original;
        assert(!$('gcp-reset-config').disabled, 'reset should unlock after the last save');
        const config = App.views.gcpBillingState.config;
        assert($('gcp-billing-project').value === bq && $('gcp-mon-project').value === mon
          && config.billing_project === bq && config.monitoring_project === mon,
          'late PUT must preserve the saved project in both forms and cache');
        $('gcp-bq-location').value = 'EU';
        $('gcp-mon-interval').value = '600';
        $(second).dispatch('submit');
        await Promise.all(pendingTasks.splice(0));
        assert(billingProject === bq && monProject === mon, 'next PUT must not roll back projects');
      }}

      // Changing credentials while reset waits for a balance must not leave stale, clean inputs.
      const balanceRead = pauseResponse('account-balance');
      $('gcp-reset-config').dispatch('click');
      const resetConfig = pendingTasks.shift();
      await balanceRead.started;
      $('gcp-sa-json').value = '{{"test":true}}';
      $('gcp-sa-form').dispatch('submit');
      await Promise.all(pendingTasks.splice(0));
      balanceRead.resume();
      await resetConfig;
      assert($('gcp-billing-project').value === 'default-billing'
        && $('gcp-mon-project').value === 'default-monitor' && hardStop.checked
        && App.views.gcpBillingState.config.enforce_credit_hard_stop,
        'credential refresh must display the reset configuration and its hard stop');
      $('gcp-bq-location').value = 'US';
      $('gcp-bq-form').dispatch('submit');
      await Promise.all(pendingTasks.splice(0));
      assert(billingProject === 'default-billing' && hardStopEnabled,
        'changing the location alone must not turn off the reset hard stop');

      // 4. Dirty form inside collapsed <details> automatically opens enclosing <details>
      creditGrants = [{{name_match: 'expired', initial_usd: '85.00'}}];
      await ledger({{refreshColab: false}});
      assert(bqFold.open === false, 'bqFold should start collapsed');
      markDirty('gcp-bq-form');
      assert(bqFold.open === true, 'marking dirty form must auto-open enclosing <details>');

      // During reset, new edits and dynamic grant rows survive. Earlier edits are discarded.
      hardStop.checked = false;
      const deleting = pauseResponse('gcp-billing', 'DELETE');
      $('gcp-reset-config').dispatch('click');
      await deleting.started;
      assert($('gcp-save-config').disabled && $('gcp-save-mon').disabled
        && !projectInput.disabled && !monInput.disabled,
        'cannot save the old billing configuration during reset, but new edits are allowed');
      projectInput.value = 'edit-in-flight';
      $('gcp-bq-form').dispatch('input', {{target: projectInput}});
      $('gcp-add-grant').dispatch('click');
      const [name, amount] = [...$('gcp-grants-list').querySelectorAll('input')].slice(-2);
      name.value = 'trial';
      amount.value = '32';
      deleting.resume();
      await Promise.all(pendingTasks.splice(0));
      assert(!$('gcp-save-config').disabled && !$('gcp-save-mon').disabled,
        'reset must unlock both independent saves');
      assert(hardStop.checked && projectInput.value === 'edit-in-flight'
        && App.core.isFormDirty('gcp-bq-form'), 'reset must reapply only new edits');
      $('gcp-bq-form').dispatch('submit');
      await Promise.all(pendingTasks.splice(0));
      const lastPut = apiCalls.filter(c => c.path === 'gcp-billing' && c.method === 'PUT').pop();
      assert(lastPut.data.credit_grants.length === 1
        && lastPut.data.credit_grants[0]?.name_match === 'trial'
        && lastPut.data.credit_grants[0]?.initial_usd === '32.00',
        'reset must keep only newly added grants, without restoring the expired credit');

      // The credential response carries the pre-reset grant list. The reconciliation GET fails.
      const uploading = pauseResponse('gcp-billing/credentials', 'POST');
      $('gcp-sa-json').value = '{{"test":true}}';
      $('gcp-sa-form').dispatch('submit');
      const upload = pendingTasks.shift();
      await uploading.started;
      assert($('gcp-save-sa').disabled && $('gcp-clear-sa').disabled
        && !$('gcp-reset-config').disabled, 'only credential changes should be mutually exclusive');
      hardStop.checked = false;
      monInput.value = 'discarded-monitor';
      $('gcp-bq-form').dispatch('input', {{target: hardStop}});
      $('gcp-mon-form').dispatch('input', {{target: monInput}});
      const overlappingReset = pauseResponse('gcp-billing', 'DELETE');
      $('gcp-reset-config').dispatch('click');
      await overlappingReset.started;
      projectInput.value = 'after-reset';
      $('gcp-bq-form').dispatch('input', {{target: projectInput}});
      uploading.resume();
      await upload;
      App.core.api = (path, ...args) => path === 'gcp-billing'
        ? Promise.reject(Error('HTTP 503')) : originalApi(path, ...args);
      overlappingReset.resume();
      await Promise.all(pendingTasks.splice(0));
      assert(hardStop.checked && monInput.value === 'default-monitor'
        && projectInput.value === 'after-reset' && App.core.isFormDirty('gcp-bq-form')
        && !App.core.isFormDirty('gcp-mon-form'), 'failed reread retains the committed reset');
      App.core.clearTabDirty('ledger');
      assert(projectInput.value === 'default-billing'
        && !$('gcp-grants-list').querySelector('input'), 'discard must not restore stale grants');
      App.core.api = originalApi;
      $('gcp-bq-location').value = 'US';
      $('gcp-bq-form').dispatch('submit');
      await Promise.all(pendingTasks.splice(0));
      assert(hardStopEnabled && creditGrants.length === 0 && billingProject === 'default-billing',
        'the next save must not undo the reset');

      // Clearing a credential in parallel with a config save must update
      // the badge independently of the subsequent billing refresh.
      let finishClear;
      App.core.api = async (path, method='GET', data) => {{
        if (path === 'gcp-billing' && method === 'GET') throw Error('HTTP 503');
        const result = await originalApi(path, method, data);
        if (path === 'gcp-billing/credentials' && data.clear) {{
          return new Promise(resolve => {{finishClear = () => resolve({{
            ...result, credentials:{{service_account_configured:false}}
          }});}});
        }}
        if (path === 'gcp-billing') result.credentials = {{service_account_configured:true}};
        return result;
      }};
      $('gcp-clear-sa').dispatch('click');
      const clearing = pendingTasks.shift();
      await flushMicrotasks();
      projectInput.value = 'saved-while-clearing';
      $('gcp-bq-form').dispatch('submit');
      await Promise.all(pendingTasks.splice(0));
      finishClear();
      await clearing;
      assert(projectInput.value === 'saved-while-clearing'
        && App.views.gcpBillingState.credentials.service_account_configured === false
        && $('gcp-sa-status').textContent.includes('尚未配置')
        && $('notice-text').textContent.includes('凭据')
        && $('notice-text').textContent.includes('刷新'),
        'failed refresh must not restore a stale GCP credential');
      App.core.api = originalApi;

      let finishSave;
      const oldSave = App.core.busy(saveBalance, () => new Promise(resolve => {{
        finishSave = resolve;
      }}));
      App.core.logout();
      finishSave();
      await oldSave;
      assert(saveBalance.disabled && !saveBalance.hasAttribute('aria-busy'),
        'old request cleanup must not unlock a logged-out control');
      assert(gcpControls.every(c => c.disabled), 'logout must restore initial billing locks');

      if (typeof print === 'function') print('NON_BLOCKING_COLAB_FOLD_OK');
      else console.log('NON_BLOCKING_COLAB_FOLD_OK');
    }})().catch(err => {{
      const detail = String(err) + '\\n' + (err && err.stack ? err.stack : '');
      if (typeof print === 'function') print('ERR: ' + detail);
      else console.error(detail);
      if (typeof process !== 'undefined' && process.exit) process.exit(1);
      throw err;
    }});
    """

    proc = run_js_harness(harness, cwd=REPO_ROOT)
    assert proc.returncode == 0, f"Non-blocking Colab JS test failed:\n{proc.stderr}\n{proc.stdout}"
    assert "NON_BLOCKING_COLAB_FOLD_OK" in proc.stdout, (
        f"Async JS test did not reach completion sentinel:\n{proc.stderr}\n{proc.stdout}"
    )


def test_song_finder_ui_rendering_and_fetch_prefill_runtime():
    """Verify renderSongFinderResults() builds valid DOM nodes and fetchOne() prefills cleanly."""
    media_files = sorted((ADMIN_DIR / "src" / "js").glob("07*.js"))
    assert len(media_files) >= 2, "Expected split 07*.js media/song modules"
    combined_media_js = "\n".join(p.read_text(encoding="utf-8") for p in media_files)
    for stale_fn in ("refreshSongInbox", "guessTitleFromFilename", "setSongLearnInboxValue"):
        assert stale_fn not in combined_media_js, (
            f"Undefined helper {stale_fn!r} still in 07*.js modules"
        )

    find_js_engine("No local JS engine (node/jsc) available for Song Finder JS runtime test")

    html = build_html()
    assert audit_html(html) == []
    collector = _IdCollector()
    collector.feed(html)
    core_js = (ADMIN_DIR / "src" / "js" / "01-core.js").read_text(encoding="utf-8")
    songs_storage_js = (ADMIN_DIR / "src" / "js" / "07b-songs-storage.js").read_text(
        encoding="utf-8"
    )

    harness = f"""
    {load_admin_dom_harness(collector.ids)}

    {core_js}
    const {{ $, el }} = App.core;
    App.core.token = 'test-token';
    const pendingTasks = [];
    const origBusy = App.core.busy;
    App.core.busy = (btn, fn) => {{
      const p = origBusy(btn, fn);
      pendingTasks.push(p);
      return p;
    }};
    const apiCalls = [];
    let inboxItems = [];
    App.core.api = async (path, method='GET', data) => {{
      apiCalls.push({{ path, method, data }});
      if (path === 'songs/fetch-to-inbox' && method === 'POST') {{
        const saved = {{
          id: 'drive_file_88',
          file_id: 'drive_file_88',
          name: (data.title || 'fallback_stem') + ' - ' + (data.artist || 'Artist') + '.mp3',
          size: 3145728,
          song_finder: {{ online: true, node_region: 'CN', provider_order: ['bilibili_public'] }}
        }};
        inboxItems = [{{ id: saved.file_id, name: saved.name, size: saved.size }}];
        return saved;
      }}
      if (path === 'songs/inbox' && method === 'GET') {{
        return {{ items: inboxItems }};
      }}
      return {{}};
    }};

    {songs_storage_js}
    const {{ renderSongFinderResults }} = App.views;

    (async () => {{
      // 1. el() array child support stays XSS-safe
      const xss = '<img src=x onerror=alert(1)>';
      const arrNode = el('div', [el('span', 'safe', 'pill'), xss, null, false], 'wrap');
      assert(arrNode.className === 'wrap', 'el array cls mismatch');
      assert(arrNode.children.length === 2, 'el array should skip null/false');
      assert(!walk(arrNode).some(n => n.tagName === 'IMG'), 'el array must escape strings');
      assert(arrNode.textContent.includes(xss), 'el array text node missing');

      // 2. renderSongFinderResults produces valid pills/buttons with zero [object ...]
      renderSongFinderResults({{
        provider_used: 'bilibili_public',
        song_finder: {{
          online: true,
          node_region: 'CN',
          provider_order: ['bilibili_public', 'youtube'],
          providers: {{ bilibili_public: {{}}, youtube: {{}} }}
        }},
        candidates: [
          {{
            candidate_id: 'bili:BV1xx',
            provider: 'bilibili_public',
            title: '晴天 Official ' + xss,
            uploader: '周杰伦',
            duration_sec: 269,
            score: 9.6
          }},
          {{
            candidate_id: 'yt:abc',
            provider: 'youtube',
            title: '夜曲 MV',
            uploader: 'Jay',
            duration_sec: 226,
            score: 8.8
          }}
        ]
      }}, '晴天', '周杰伦');

      const box = $('song-finder-results');
      assert(!box.textContent.includes('[object '), 'must not stringify DOM nodes');
      assert(!walk(box).some(n => n.tagName === 'IMG'), 'XSS must never create IMG');
      const allNodes = walk(box);
      const buttons = allNodes.filter(n => n.tagName === 'BUTTON');
      const pills = allNodes.filter(
        n => n.tagName === 'SPAN' && n.className && n.className.includes('pill-')
      );
      assert(buttons.length === 4, 'expected 4 action buttons across 2 candidates');
      assert(pills.length === 6, 'expected 6 pills across 2 candidates, got ' + pills.length);
      assert(box.textContent.includes('B 站公开源'), 'provider pill missing');
      assert(box.textContent.includes('时长 4:29'), 'duration pill missing');
      assert(box.textContent.includes('评分 9.6'), 'score pill missing');

      // 3. Click 「下载到收件箱」 (fillAfter=false)
      const dlBtns = buttons.filter(b => b.textContent === '下载到收件箱');
      const fillBtns = buttons.filter(b => b.textContent === '下载并填入学歌');
      assert(dlBtns.length === 2 && fillBtns.length === 2, 'button labels mismatch');
      dlBtns[0].dispatch('click');
      await Promise.all(pendingTasks.splice(0));
      assert(apiCalls[0].path === 'songs/fetch-to-inbox', 'first call must fetch-to-inbox');
      assert(apiCalls[0].data.candidate_id === 'bili:BV1xx', 'candidate_id mismatch');
      assert(apiCalls[1].path === 'songs/inbox', 'must refresh inbox via loadSongInbox');
      assert($('notice-text').textContent.includes('Drive inbox/'), 'download-only notice');

      // 4. Click 「下载并填入学歌」 (fillAfter=true) prefills title/artist/inbox/auto-search
      $('song-learn-auto-search').checked = true;
      $('song-learn-heading')._scrolled = false;
      fillBtns[0].dispatch('click');
      await Promise.all(pendingTasks.splice(0));
      assert($('song-learn-title').value === '晴天', 'prefill title mismatch');
      assert($('song-learn-artist').value === '周杰伦', 'prefill artist mismatch');
      assert(
        $('song-learn-inbox').value === '晴天 - 周杰伦.mp3',
        'prefill inbox select mismatch: ' + $('song-learn-inbox').value
      );
      const chosenOpt = $('song-learn-inbox').options.find(o => o.value === '晴天 - 周杰伦.mp3');
      assert(chosenOpt && chosenOpt.dataset.fileId === 'drive_file_88', 'inbox fileId missing');
      assert($('song-learn-auto-search').checked === false, 'auto-search must uncheck');
      assert($('song-learn-heading')._scrolled === true, 'must scroll to learn heading');

      // 5. Fallback title stem when queryTitle & item.title are empty
      apiCalls.length = 0;
      renderSongFinderResults({{
        candidates: [{{
          candidate_id: 'bili:BV2yy', provider: 'bilibili_public',
          title: '', uploader: '', duration_sec: 180, score: 7.5
        }}]
      }}, '', '');
      const fallbackFill = walk($('song-finder-results')).find(
        n => n.tagName === 'BUTTON' && n.textContent === '下载并填入学歌'
      );
      fallbackFill.dispatch('click');
      await Promise.all(pendingTasks.splice(0));
      assert(
        $('song-learn-title').value === 'fallback_stem - Artist',
        'stem fallback title mismatch: ' + $('song-learn-title').value
      );

      if (typeof print === 'function') print('SONG_FINDER_UI_OK');
      else console.log('SONG_FINDER_UI_OK');
    }})().catch(err => {{
      const detail = String(err) + '\\n' + (err && err.stack ? err.stack : '');
      if (typeof print === 'function') print('ERR: ' + detail);
      else console.error(detail);
      if (typeof process !== 'undefined' && process.exit) process.exit(1);
      throw err;
    }});
    """

    proc = run_js_harness(harness, cwd=REPO_ROOT)
    assert proc.returncode == 0, f"Song Finder JS test failed:\n{proc.stderr}\n{proc.stdout}"
    assert "SONG_FINDER_UI_OK" in proc.stdout, (
        f"Song Finder async JS test did not complete:\n{proc.stderr}\n{proc.stdout}"
    )


def test_views_polish_markup_and_css_contracts():
    """Verify #songs grouping, folds, #bili-policy button order, multi-platform copy & CSS."""
    html = build_html()
    assert audit_html(html) == []
    policy = content_security_policy(html)
    assert "script-src 'sha256-" in policy and "style-src 'sha256-" in policy

    panels = dict(re.findall(r'<section id="([^"]+)" class="tab"[^>]*>(.*?)</section>', html, re.S))

    # 1. #songs 4 top-level section groups, Drive config fold, and .song-finder-list container
    songs_html = panels["songs"]
    groups = re.findall(r'<div class="card" data-section-group="([^"]+)">', songs_html)
    assert groups == ["song_list", "song_inbox", "song_learn", "song_upload"]
    assert 'id="song-fold-drive-config" class="panel-fold"' in songs_html
    fold_body = songs_html.split('id="song-fold-drive-config"')[1].split("</details>")[0]
    for elem_id in ("song-storage-source", "song-drive-details", "song-storage-form"):
        assert f'id="{elem_id}"' in fold_body
    assert '<div id="song-finder-results" class="song-finder-list"></div>' in songs_html
    assert "QQ / Telegram 私聊发送音频" in songs_html
    assert "兼容 QQ / Telegram 语音条与各平台" in songs_html
    assert "Telegram 自动匹配贴纸 / 动图 / 图片通道发送" in panels["memes"]

    # 2. #bili-policy button order: primary save -> secondary run -> secondary reset (far right)
    bili_html = panels["bili-account"]
    bili_policy_block = bili_html.split('id="bili-policy"')[1].split("</form>")[0]
    btn_row = bili_policy_block.rsplit('<div class="row">', 1)[1].split("</div>")[0]
    assert btn_row.index("保存并立即生效") < btn_row.index('id="bili-run"')
    assert btn_row.index('id="bili-run"') < btn_row.index('id="bili-reset"')
    assert 'id="bili-run" class="secondary"' in btn_row
    assert btn_row.count('class="primary"') == 1

    # 3. #memory legacy compression parameters folded + neutral account isolation copy
    memory_html = panels["memory"]
    assert 'id="memory-fold-legacy" class="panel-fold"' in memory_html
    legacy_block = memory_html.split('id="memory-fold-legacy"')[1].split("</details>")[0]
    for elem_id in (
        "group-messages",
        "group-chars",
        "group-keep",
        "group-min_chars",
        "group-max_messages",
        "private-messages",
        "private-chars",
        "private-keep",
    ):
        assert f'id="{elem_id}"' in legacy_block
    assert "画像按平台账号隔离" in memory_html
    assert "画像按数字账号隔离" not in memory_html

    # 4. #life / #voice-companion / #screen-watch / #community multi-platform copy
    assert 'id="social-schedule-card"' in panels["life"]
    assert "社交语音条（QQ / Telegram）与实时连麦" in panels["voice-companion"]
    assert 'id="sw-qq-fallback"' in panels["screen-watch"]
    assert "私聊至 Owner 主通道" in panels["screen-watch"]
    assert "用户 ID（QQ / Telegram / OpenID）" in panels["community"]

    # 5. CSS rules for song finder list, TG inline controls, and MC control bar
    styles = re.findall(r"<style>(.*?)</style>", html, re.S)
    assert len(styles) == 1
    css = styles[0]
    for selector in (
        ".song-finder-list",
        ".song-finder-item",
        ".tg-item-controls",
        ".mc-control-bar",
    ):
        assert selector in css, f"Missing CSS selector: {selector}"


def test_views_polish_js_runtime_behaviors():
    """Verify proactive TG fallback, logout cleanup, plugin-bus fold, badges, & song/bili UX."""
    find_js_engine("No local JS engine (node/jsc) available for views-polish JS runtime test")

    html = build_html()
    assert audit_html(html) == []
    collector = _IdCollector()
    collector.feed(html)

    core_js = (ADMIN_DIR / "src" / "js" / "01-core.js").read_text(encoding="utf-8")
    life_js = (ADMIN_DIR / "src" / "js" / "05-life-companion.js").read_text(encoding="utf-8")
    comm_js = (ADMIN_DIR / "src" / "js" / "06-identity-community.js").read_text(encoding="utf-8")
    bili_js = (ADMIN_DIR / "src" / "js" / "07a-bili-memes.js").read_text(encoding="utf-8")
    songs_storage_js = (ADMIN_DIR / "src" / "js" / "07b-songs-storage.js").read_text(
        encoding="utf-8"
    )
    songs_lib_js = (ADMIN_DIR / "src" / "js" / "07c-songs-library.js").read_text(encoding="utf-8")

    harness = f"""
    {load_admin_dom_harness(collector.ids)}
    domHarness.setClosestFallback(
      (node, sel) => sel === 'section.tab' ? {{ id: node._tabId || 'bili-account' }} : null
    );
    const biliSave = document.createElement('button');
    biliSave.setAttribute('type','submit');
    const credentials = byId.get('bili-credentials');
    for (const id of ['bili-sessdata','bili-jct']) {{
      const field = byId.get(id);
      field.tagName = 'INPUT';
      field.type = 'password';
      credentials.append(field);
    }}
    credentials.append(biliSave,byId.get('bili-clear'));
    const revealedTargets = [];

    {core_js}
    const {{ $, dirtyRegistry, logoutHooks }} = App.core;
    App.actions.revealSectionFor = target => revealedTargets.push(target?.id || null);
    App.core.token = 'polish-token';
    App.core.confirmDialog = async () => true;
    const pendingTasks = [];
    const origBusy = App.core.busy;
    App.core.busy = (btn, fn) => {{
      const p = origBusy(btn, fn);
      pendingTasks.push(p);
      return p;
    }};

    const apiCalls = [];
    let modulesResp = [{{ id: 'telegram', owner_delivery: true }}];
    let tgDeliveryResp = {{
      platform: 'telegram',
      connected: true,
      configured: true,
      delivery_enabled: true,
      day: '2026-11-27',
      timezone: 'Asia/Shanghai',
      next_digest_at: 1795780800,
      proactive_daily_limit_usd: 1.5,
      budget: {{ total: 250000, hard_stop: false }},
      queue: [{{ kind: 'digest', status: 'queued', n: 1 }}],
      alerts: []
    }};
    let inboxItems = [];
    App.core.api = async (path, method='GET', data) => {{
      apiCalls.push({{ path, method, data }});
      if (path === 'proactive' && method === 'GET') return {{ assigned: false }};
      if (path === 'life/modules' && method === 'GET') return modulesResp;
      if (path === 'life/modules/telegram/owner-delivery' && method === 'GET') {{
        return tgDeliveryResp;
      }}
      if (path.startsWith('life/modules/telegram/owner-delivery/') && method === 'POST') {{
        return {{ status: 'sent', delivery: 'sent' }};
      }}
      if (path === 'songs/fetch-to-inbox' && method === 'POST') {{
        const saved = {{
          id: 'df_1', file_id: 'df_1', name: '晴天 - 周杰伦.mp3', size: 2048000
        }};
        inboxItems = [{{ id: 'df_1', name: saved.name, size: saved.size }}];
        return saved;
      }}
      if (path === 'songs/inbox' && method === 'GET') return {{ items: inboxItems }};
      if (path === 'bili-account' && method === 'GET') {{
        return {{
          config: {{
            enabled: false, allow_like: false, allow_favorite: false,
            favorite_folder_id: '', daily_action_limit: 1
          }},
          watch_history_counts: {{
            done: 0, processing: 0, retryable: 0, exhausted: 0, uncertain: 0
          }},
          credentials: {{ sessdata: false }},
          recent_runs: [],
          source: 'env',
          credential_source: 'env',
          timezone: 'Asia/Shanghai',
          actions_today: 0
        }};
      }}
      if (path === 'bili-account/video-watch' && method === 'GET') {{
        return {{
          config: {{ enabled: false, max_seconds: 180, daily_limit: 3 }},
          source: 'env', attempts_today: 0, remaining_today: 3, recent_attempts: []
        }};
      }}
      return {{ ok: true }};
    }};

    {life_js}
    {comm_js}
    {bili_js}
    {songs_storage_js}
    {songs_lib_js}

    const {{
      proactive,
      renderScreenWatch,
      renderMinecraft,
      renderPluginBus,
      renderIdentityCenter,
      renderAffection,
      renderAffectionHistory,
      renderSongInboxTable,
      renderSongFinderResults
    }} = App.views;

    (async () => {{
      // 1. proactive() falls back to telegram owner-delivery when proactive returns assigned=false
      await proactive();
      assert(
        App.views.activeProactiveBase === 'life/modules/telegram/owner-delivery',
        'base mismatch'
      );
      assert($('dm-test').disabled === false && $('dm-now').disabled === false, 'buttons enabled');
      assert($('proactive-stats').textContent.includes('Telegram (telegram)'), 'TG label missing');
      assert(!$('proactive-stats').textContent.includes('NapCat'), 'NapCat leaked');
      assert($('proactive-state').textContent.includes('允许投递'), 'delivery state missing');
      assert(
        $('proactive-budget').textContent.includes('本地累计 $0.2500')
        && !$('proactive-budget').textContent.includes('未设累计上限'),
        'proactive budget must omit removed cumulative total cap'
      );
      assert($('proactive-queue').textContent.includes('每日汇报'), 'queue row missing');

      apiCalls.length = 0;
      $('dm-test').dispatch('click');
      await Promise.all(pendingTasks.splice(0));
      assert(
        apiCalls.some(
          c => c.method === 'POST' && c.path === 'life/modules/telegram/owner-delivery/test'
        ),
        'dm-test must POST to telegram owner-delivery/test: ' + JSON.stringify(apiCalls)
      );

      apiCalls.length = 0;
      $('dm-now').dispatch('click');
      await Promise.all(pendingTasks.splice(0));
      assert(
        apiCalls.some(
          c => c.method === 'POST' && c.path === 'life/modules/telegram/owner-delivery/digest'
        ),
        'dm-now must POST to telegram owner-delivery/digest: ' + JSON.stringify(apiCalls)
      );

      // Graceful unassigned fallback when life/modules returns non-array
      modulesResp = {{}};
      await proactive();
      assert(App.views.activeProactiveBase === 'proactive', 'unassigned must reset base');
      assert($('dm-test').disabled === true, 'dm-test must disable when unassigned');
      assert(
        $('proactive-state').textContent.includes('Owner 投递已分配给其他社交模块'),
        'fallback message missing'
      );

      // 2. renderScreenWatch neutral channel label + onLogout cleans MC fields & proactive base
      renderScreenWatch({{
        timezone: 'Asia/Shanghai',
        config: {{ enabled: true }},
        buffered_frames: 0,
        frames_received: 0,
        routed_voice_count: 0,
        standalone_commentary_count: 0,
        recent_commentaries: [{{ at: 1795780800, channel: 'qq_dm', game_title: 'MC', text: 'hi' }}]
      }});
      assert(
        $('sw-commentary-table').textContent.includes('Owner 私聊 + 气泡')
          && !$('sw-commentary-table').textContent.includes('Owner QQ'),
        'screen-watch qq_dm label must be platform-neutral'
      );

      renderMinecraft({{
        active_plan: '去挖铁矿',
        waypoints: [{{ name: 'home', pos: [1, 64, 2] }}],
        action_log: [{{ ts: 1795780800, trigger: 'plan', action: 'mine', outcome: 'ok' }}]
      }});
      App.views.activeProactiveBase = 'life/modules/telegram/owner-delivery';
      for (const fn of logoutHooks) fn();
      assert(
        App.views.activeProactiveBase === 'proactive',
        'logout must reset activeProactiveBase'
      );
      assert($('mc-waypoints-list').children.length === 0, 'logout must clear mc-waypoints-list');
      assert($('mc-action-log').children.length === 0, 'logout must clear mc-action-log');
      assert(
        $('mc-plan-summary').textContent === '暂无连贯计划或路标记录。',
        'logout must reset mc-plan-summary'
      );
      App.core.token = 'polish-token';

      // 3. #plugin-bus card edit form folded + unified Telegram platform badge across tables
      renderPluginBus({{
        ws_enabled: true,
        ws_path: '/ws/plugin',
        allowed_scopes_catalog: ['actions', 'chat'],
        plugins: [{{
          plugin_id: 'telegram', display_name: 'Telegram', online: true,
          enabled: true, node_region: 'KR', scopes: ['chat'], actions_count: 1
        }}]
      }});
      const pbFolds = walk($('pb-plugins-list')).filter(
        n => n.tagName === 'DETAILS' && n.className === 'card-edit-fold'
      );
      assert(pbFolds.length === 1 && pbFolds[0].open === false, 'plugin card fold missing');
      assert(
        pbFolds[0].textContent.includes('编辑插件配置 / Scope')
          && walk(pbFolds[0]).some(n => n.tagName === 'FORM'),
        'plugin fold must wrap inline edit form'
      );

      renderIdentityCenter({{
        persons: [{{
          person_id: 'p_tg1', display_name: 'TG 友', is_owner: false, muted: false,
          accounts: [{{ platform: 'telegram', user_id: '777', nickname: 'tgu', source: 'auto' }}]
        }}]
      }});
      assert(
        walk($('identity-persons-list')).some(
          n => n.className.includes('pill-tg') && n.textContent === 'Telegram'
        ),
        'identity table must use unified Telegram pill-tg badge'
      );

      renderAffection({{
        source: 'env',
        config: {{ enabled: true }},
        users: [{{
          user_id: '777', platform: 'telegram', nickname: 'tgu',
          score: 65, level: 4, tier: 'familiar'
        }}]
      }});
      assert(
        walk($('aff-users-table')).some(
          n => n.className.includes('pill-tg') && n.textContent === 'Telegram'
        ),
        'aff-users-table must use unified Telegram pill-tg badge'
      );

      renderAffectionHistory([{{
        user_id: '777', platform: 'telegram', prev_score: 60, new_score: 65, delta: 5, kind: 'chat'
      }}]);
      assert(
        walk($('aff-history-table')).some(
          n => n.className.includes('pill-tg') && n.textContent === 'Telegram'
        ),
        'aff-history-table must use unified Telegram pill-tg badge'
      );

      // 4. Song Finder item class + revealSectionFor on both prefill paths
      renderSongInboxTable([{{ id: 'df_1', name: '晴天.mp3', size: 1024 }}], '');
      revealedTargets.length = 0;
      const inboxFillBtn = walk($('song-inbox-table')).find(
        n => n.tagName === 'BUTTON' && n.textContent === '填入学歌'
      );
      inboxFillBtn.dispatch('click');
      assert(
        revealedTargets.includes('song-learn-heading'),
        'inbox prefill must call revealSectionFor(song-learn-heading)'
      );

      renderSongFinderResults({{
        provider_used: 'bilibili_public',
        candidates: [{{
          candidate_id: 'bili:BV1', provider: 'bilibili_public',
          title: '晴天', uploader: '周杰伦', duration_sec: 260, score: 9.5
        }}]
      }}, '晴天', '周杰伦');
      const finderItems = $('song-finder-results').children.filter(
        n => n.className === 'song-finder-item'
      );
      assert(finderItems.length === 1, 'finder row must use class song-finder-item');
      revealedTargets.length = 0;
      const finderFillBtn = walk(finderItems[0]).find(
        n => n.tagName === 'BUTTON' && n.textContent === '下载并填入学歌'
      );
      finderFillBtn.dispatch('click');
      await Promise.all(pendingTasks.splice(0));
      assert(
        revealedTargets.includes('song-learn-heading'),
        'finder download+fill must call revealSectionFor(song-learn-heading)'
      );

      // 5. #bili-credentials dirty tracking marks dirty and clears on save & clear
      const biliCredForm = $('bili-credentials');
      assert(dirtyRegistry.has(biliCredForm), 'bili-credentials must be tracked by trackDirty');
      $('bili-sessdata').value = 'synthetic-session';
      biliCredForm.dispatch('input', {{ target: $('bili-sessdata') }});
      assert(
        dirtyRegistry.get(biliCredForm).dirty === true,
        'input must mark bili-credentials dirty'
      );
      biliCredForm.dispatch('submit', {{ submitter: null }});
      assert(biliSave.disabled && $('bili-clear').disabled, 'writes must exclude each other');
      await Promise.all(pendingTasks.splice(0));
      assert(!biliSave.disabled && !$('bili-clear').disabled, 'credential actions must recover');
      assert($('bili-sessdata').value === '', 'saved write-only field must be cleared');
      assert(
        dirtyRegistry.get(biliCredForm).dirty === false,
        'save must clear bili-credentials dirty'
      );

      $('bili-jct').value = 'synthetic-cookie';
      biliCredForm.dispatch('input', {{ target: $('bili-jct') }});
      assert(dirtyRegistry.get(biliCredForm).dirty === true, 're-edit must mark dirty');
      $('bili-clear').dispatch('click');
      await Promise.all(pendingTasks.splice(0));
      assert(
        dirtyRegistry.get(biliCredForm).dirty === false,
        'clear must clear bili-credentials dirty'
      );

      if (typeof print === 'function') print('VIEWS_POLISH_JS_OK');
      else console.log('VIEWS_POLISH_JS_OK');
    }})().catch(err => {{
      const detail = String(err) + '\\n' + (err && err.stack ? err.stack : '');
      if (typeof print === 'function') print('ERR: ' + detail);
      else console.error(detail);
      if (typeof process !== 'undefined' && process.exit) process.exit(1);
      throw err;
    }});
    """

    proc = run_js_harness(harness, cwd=REPO_ROOT)
    assert proc.returncode == 0, f"Views polish JS test failed:\n{proc.stderr}\n{proc.stdout}"
    assert "VIEWS_POLISH_JS_OK" in proc.stdout, (
        f"Views polish async JS test did not complete:\n{proc.stderr}\n{proc.stdout}"
    )


def test_admin_app_namespace_and_split_modules():
    """Verify P1-7 App namespace convergence, split module manifest, and full bundle smoke."""
    js_dir = ADMIN_DIR / "src" / "js"
    js_files = sorted(js_dir.glob("*.js"))
    names = [p.name for p in js_files]

    assert "07-media-bili.js" not in names
    assert "08-modules-shell.js" not in names
    assert names == [
        "01-core.js",
        "02-overview-ledger.js",
        "03-routing-reply.js",
        "04-admission-memory.js",
        "05-life-companion.js",
        "06-identity-community.js",
        "07a-bili-memes.js",
        "07b-songs-storage.js",
        "07c-songs-library.js",
        "08a-modules.js",
        "08b-colab.js",
        "08c-shell.js",
        "08d-hands.js",
        "08e-dreams.js",
        "09-ux.js",
    ]
    for split_name in (
        "07a-bili-memes.js",
        "07b-songs-storage.js",
        "07c-songs-library.js",
        "08a-modules.js",
        "08b-colab.js",
        "08c-shell.js",
        "08d-hands.js",
        "08e-dreams.js",
    ):
        line_count = len((js_dir / split_name).read_text(encoding="utf-8").splitlines())
        assert line_count < 750, f"{split_name} should stay focused (<750L), got {line_count}L"

    # Only `const App = ...` is declared in the shared top-level script scope;
    # every JS module wraps its body inside an `((App)=>{ ... })(App);` IIFE.
    top_level_decls: list[str] = []
    for path in js_files:
        # Strip leading single-line banner comments before checking the IIFE boundary.
        lines = path.read_text(encoding="utf-8").splitlines()
        while lines and (not lines[0].strip() or lines[0].lstrip().startswith("//")):
            lines.pop(0)
        src = "\n".join(lines).strip()
        if path.name == "01-core.js":
            assert src.startswith("const App={core:{},views:{},actions:{}};")
            rest = src.split("\n", 1)[1].strip()
            assert rest.startswith("((App)=>{") and rest.endswith("})(App);")
            top_level_decls.append("App")
        else:
            assert src.startswith("((App)=>{") and src.endswith("})(App);"), (
                f"{path.name} must wrap its implementation in ((App)=>{{...}})(App);"
            )
    assert top_level_decls == ["App"]

    html = build_html()
    assert audit_html(html) == []
    scripts = re.findall(r"<script>(.*?)</script>", html, re.S)
    assert len(scripts) == 1
    full_script = scripts[0]
    combined_modules_js = "\n".join(p.read_text(encoding="utf-8") for p in js_files)

    find_js_engine("No local JS engine (node/jsc) available for App namespace runtime test")
    collector = _IdCollector()
    collector.feed(html)

    # 1. Production wrapped <script> runs cleanly and keeps `App` encapsulated inside its IIFE.
    prod_harness = f"""
    {load_admin_dom_harness(collector.ids)}
    {full_script}
    assert(typeof App === 'undefined', 'production bundle IIFE must not leak App to globalThis');
    if (typeof print === 'function') print('PROD_BUNDLE_OK');
    else console.log('PROD_BUNDLE_OK');
    """
    prod_proc = run_js_harness(prod_harness, cwd=REPO_ROOT)
    assert prod_proc.returncode == 0, (
        f"Prod bundle JS smoke failed:\n{prod_proc.stderr}\n{prod_proc.stdout}"
    )
    assert "PROD_BUNDLE_OK" in prod_proc.stdout

    # 2. All JS modules loaded in order populate App.core / App.views / App.actions cleanly.
    harness = f"""
    {load_admin_dom_harness(collector.ids)}
    {combined_modules_js}

    assert(typeof App === 'object' && App !== null, 'App namespace missing');
    assert(typeof App.core === 'object' && Object.keys(App.core).length >= 30, 'App.core sparse');
    assert(
      typeof App.views === 'object' && Object.keys(App.views).length >= 50,
      'App.views sparse'
    );
    assert(
      typeof App.actions === 'object' && Object.keys(App.actions).length >= 25,
      'App.actions sparse'
    );
    assert(typeof App.core.bindFormSubmit === 'function', 'App.core.bindFormSubmit missing');

    // Live state accessors on App.core reflect mutations and reset cleanly on logout().
    App.core.token = 'ns-test-token';
    App.core.tab = 'songs';
    App.core.displayZone = 'UTC';
    App.core.session = 'sess-123';
    assert(App.core.token === 'ns-test-token', 'token getter/setter');
    assert(App.core.tab === 'songs', 'tab getter/setter');
    assert(App.core.displayZone === 'UTC', 'displayZone getter/setter');
    assert(App.core.session === 'sess-123', 'session getter/setter');

    App.core.logout();
    assert(App.core.token === '', 'logout must clear App.core.token');
    assert(App.core.session === null, 'logout must clear App.core.session');

    if (typeof print === 'function') print('APP_NAMESPACE_OK');
    else console.log('APP_NAMESPACE_OK');
    """
    proc = run_js_harness(harness, cwd=REPO_ROOT)
    assert proc.returncode == 0, f"App namespace JS test failed:\n{proc.stderr}\n{proc.stdout}"
    assert "APP_NAMESPACE_OK" in proc.stdout


def test_admin_bind_form_submit_runtime_and_audit():
    """Verify bindFormSubmit adoption, runtime behavior, and build.py static DOM/query audits."""
    js_dir = ADMIN_DIR / "src" / "js"
    bind_calls = 0
    raw_submit_hits: list[str] = []
    for path in sorted(js_dir.glob("*.js")):
        src = path.read_text(encoding="utf-8")
        # Exclude the helper definition itself (`function bindFormSubmit(`)
        bind_calls += len(re.findall(r"(?<!function )bindFormSubmit\(", src))
        for lineno, line in enumerate(src.splitlines(), start=1):
            if "addEventListener('submit'" in line or 'addEventListener("submit"' in line:
                raw_submit_hits.append(f"{path.name}:{lineno}")

    assert bind_calls >= 50, f"Expected >=50 bindFormSubmit call sites, got {bind_calls}"
    # Only modalForm and bindFormSubmit itself (both in 01-core.js) may bind raw submit listeners.
    assert all(hit.startswith("01-core.js:") for hit in raw_submit_hits), (
        f"Unexpected raw submit listeners outside 01-core.js: {raw_submit_hits}"
    )
    assert len(raw_submit_hits) == 2

    # Static build.py audit catches nonexistent form/button IDs passed to bindFormSubmit
    # as well as query parameters on App.core.api(...).
    base_html = build_html()
    assert audit_html(base_html) == []

    bad_form_html = base_html.replace(
        "</script>",
        "\nApp.core.bindFormSubmit('missing-form-id-xyz',async()=>{});\n</script>",
        1,
    )
    bad_form_issues = audit_html(bad_form_html)
    assert any("missing-form-id-xyz" in issue for issue in bad_form_issues), bad_form_issues

    bad_btn_html = base_html.replace(
        "</script>",
        "\nApp.core.bindFormSubmit('login-form','missing-btn-id-xyz',async()=>{});\n</script>",
        1,
    )
    bad_btn_issues = audit_html(bad_btn_html)
    assert any("missing-btn-id-xyz" in issue for issue in bad_btn_issues), bad_btn_issues

    bad_api_query_html = base_html.replace(
        "</script>",
        "\nApp.core.api('status?foo=1');\n</script>",
        1,
    )
    bad_api_issues = audit_html(bad_api_query_html)
    assert any("query parameter" in issue for issue in bad_api_issues), bad_api_issues

    # Runtime execution of App.core.bindFormSubmit across all call signatures and error paths.
    find_js_engine("No local JS engine (node/jsc) available for bindFormSubmit runtime test")
    collector = _IdCollector()
    collector.feed(base_html)
    core_js = (js_dir / "01-core.js").read_text(encoding="utf-8")

    harness = f"""
    {load_admin_dom_harness(collector.ids)}
    {core_js}
    const {{ $, el, bindFormSubmit }} = App.core;

    const pending = [];
    const origBusy = App.core.busy;
    App.core.busy = (btn, fn) => {{
      const p = origBusy(btn, fn);
      pending.push(p);
      return p;
    }};

    (async () => {{
      // 1. Missing form or non-function handler returns null without throwing
      assert(bindFormSubmit('nonexistent-form-id', async () => {{}}) === null, 'missing form');
      assert(bindFormSubmit('login-form', 'not-a-fn') === null, 'missing handler');

      // 2. 3-arg (formId, btnId, handler): prevents default, disables/re-enables button
      let prevented = false;
      let busyObserved = false;
      let receivedForm = null;
      let receivedBtn = null;
      const listener1 = bindFormSubmit('colab-config-form', 'colab-save', async (e, form, btn) => {{
        busyObserved = btn.disabled === true && btn.getAttribute('aria-busy') === 'true';
        receivedForm = form;
        receivedBtn = btn;
      }});
      assert(typeof listener1 === 'function', '3-arg bindFormSubmit returns listener');
      $('colab-config-form').dispatch('submit', {{ preventDefault() {{ prevented = true; }} }});
      await Promise.all(pending.splice(0));
      assert(prevented === true, 'must call e.preventDefault()');
      assert(busyObserved === true, 'button must be disabled + aria-busy during handler');
      assert($('colab-save').disabled === false, 'button must re-enable after completion');
      assert(
        receivedForm === $('colab-config-form') && receivedBtn === $('colab-save'),
        'handler args'
      );

      // 3. 2-arg (formId, handler): falls back to e.submitter
      const submitterBtn = el('button', 'Go');
      let usedSubmitter = null;
      bindFormSubmit('login-form', async (e, form, btn) => {{
        usedSubmitter = btn;
        assert(btn.disabled === true, 'submitter must be disabled during handler');
      }});
      $('login-form').dispatch('submit', {{ submitter: submitterBtn }});
      await Promise.all(pending.splice(0));
      assert(usedSubmitter === submitterBtn, '2-arg form must pass e.submitter as btn');
      assert(submitterBtn.disabled === false, 'submitter must re-enable');

      // 4. Direct DOM node target (dynamic form + dynamic button)
      const dynForm = el('form');
      const dynBtn = el('button', 'Save');
      let dynRan = false;
      bindFormSubmit(dynForm, dynBtn, async () => {{
        dynRan = true;
        assert(dynBtn.disabled === true, 'dynamic button disabled');
      }});
      dynForm.dispatch('submit');
      await Promise.all(pending.splice(0));
      assert(dynRan === true && dynBtn.disabled === false, 'dynamic form submit');

      // 5. Rejected handler reports notice(err.message, true) and still re-enables button
      const errForm = el('form');
      const errBtn = el('button', 'Fail');
      bindFormSubmit(errForm, errBtn, async () => {{
        throw new Error('boom-submit-error');
      }});
      errForm.dispatch('submit');
      await Promise.all(pending.splice(0));
      assert(errBtn.disabled === false, 'button must re-enable after error');
      assert(
        $('notice-text').textContent.includes('boom-submit-error'),
        'error must surface via notice'
      );

      // 6. AbortError is swallowed silently without overwriting notice
      $('notice-text').textContent = 'untouched';
      const abortForm = el('form');
      const abortBtn = el('button', 'Abort');
      bindFormSubmit(abortForm, abortBtn, async () => {{
        throw new DOMException('aborted', 'AbortError');
      }});
      abortForm.dispatch('submit');
      await Promise.all(pending.splice(0));
      assert(abortBtn.disabled === false, 'button must re-enable after AbortError');
      assert($('notice-text').textContent === 'untouched', 'AbortError must not overwrite notice');

      if (typeof print === 'function') print('BIND_FORM_SUBMIT_OK');
      else console.log('BIND_FORM_SUBMIT_OK');
    }})().catch(err => {{
      const detail = String(err) + '\\n' + (err && err.stack ? err.stack : '');
      if (typeof print === 'function') print('ERR: ' + detail);
      else console.error(detail);
      if (typeof process !== 'undefined' && process.exit) process.exit(1);
      throw err;
    }});
    """
    proc = run_js_harness(harness, cwd=REPO_ROOT)
    assert proc.returncode == 0, f"bindFormSubmit JS test failed:\n{proc.stderr}\n{proc.stdout}"
    assert "BIND_FORM_SUBMIT_OK" in proc.stdout


def test_minecraft_v211_telemetry_localization_and_controls():
    """Verify MC v2.11 24-task localization, rich telemetry, defensive rendering, and controls."""
    import json

    from hakimi.world_experience import MC_TASKS

    html = build_html()
    assert audit_html(html) == []
    collector = _IdCollector()
    collector.feed(html)
    id_set = set(collector.ids)
    for req_id in (
        "mc-status-pills",
        "mc-guard-pills",
        "mc-brain-stats",
        "mc-telemetry-details",
        "mc-build-ideas",
        "life-mc-intent",
    ):
        assert req_id in id_set, f"Missing MC v2.11 DOM id: {req_id}"
    assert "life-mc-sleep-server" not in id_set

    find_js_engine("No local JS engine (node/jsc) available for MC v2.11 UI test")
    core_js = (ADMIN_DIR / "src" / "js" / "01-core.js").read_text(encoding="utf-8")
    life_js = (ADMIN_DIR / "src" / "js" / "05-life-companion.js").read_text(encoding="utf-8")
    modules_js = (ADMIN_DIR / "src" / "js" / "08a-modules.js").read_text(encoding="utf-8")
    expected_tasks_json = json.dumps(sorted(MC_TASKS))

    harness = f"""
    {load_admin_dom_harness(collector.ids)}
    {core_js}
    const {{ $, logoutHooks }} = App.core;
    App.core.token = 'mc-v211-token';
    const pendingTasks = [];
    const origBusy = App.core.busy;
    App.core.busy = (btn, fn) => {{
      const p = origBusy(btn, fn);
      pendingTasks.push(p);
      return p;
    }};
    const apiCalls = [];
    let apiResponder = () => Promise.resolve({{
      status: 'ok', result: {{ ok: true, summary: 'done' }}
    }});
    App.core.api = (path, method='GET', data) => {{
      apiCalls.push({{ path, method, data }});
      return apiResponder(path, method, data);
    }};
    {life_js}
    {modules_js}

    const {{ renderLife, renderMinecraft, mcTaskLabels, mcTriggerLabels, mcControls }} = App.views;
    const {{ applyModuleDetail }} = App.actions;
    const expectedTasks = {expected_tasks_json};
    function assert(cond, msg) {{ if (!cond) throw new Error('ASSERT FAILED: ' + msg); }}

    (async () => {{
      // 1. All 24 MC_TASKS are present in mcTaskLabels and localized in renderLife()
      const actualKeys = Object.keys(mcTaskLabels).sort();
      assert(
        JSON.stringify(actualKeys) === JSON.stringify(expectedTasks),
        'mcTaskLabels keys mismatch: ' + JSON.stringify(actualKeys)
      );
      for (const task of expectedTasks) {{
        const taskState = (task === 'online' || task === 'companion') ? 'mc_play' : 'mc_work';
        renderLife({{
          timezone: 'Asia/Shanghai',
          config: {{ enabled: true }},
          world_state: {{
            current_module: 'minecraft',
            experience: {{
              actual: {{ state: taskState, mc_task: task }},
              changes: [],
              news: []
            }}
          }},
          nodes: {{
            shanghai_mc_agent: {{
              connected: true,
              dimension: 'minecraft:the_nether',
              progression_stage: 'nether_prep',
              active_task: task
            }}
          }},
          engine: {{ running: true }},
          desktop_memory: {{}},
          intents: [],
          rule_receipts: [],
          events: [],
          ledger_events: []
        }});
        const expectedZh = mcTaskLabels[task];
        assert(
          $('life-stats').textContent.includes(expectedZh),
          'renderLife failed to localize mc_task=' + task + ' -> ' + expectedZh
        );
        assert(
          $('life-node-pills').textContent.includes('下界')
            && $('life-node-pills').textContent.includes('下界筹备')
            && $('life-node-pills').textContent.includes(expectedZh),
          'life-node-pills missing localized MC metadata for ' + task
        );
      }}
      // World scheduled sleep stays 定时睡眠 while MC sleep task is 入睡
      renderLife({{
        timezone: 'Asia/Shanghai',
        config: {{ enabled: true }},
        world_state: {{
          current_module: 'idle',
          experience: {{ actual: {{ state: 'sleep' }}, changes: [], news: [] }}
        }},
        nodes: {{}},
        engine: {{ running: true }},
        desktop_memory: {{}},
        intents: [],
        rule_receipts: [],
        events: [],
        ledger_events: []
      }});
      assert($('life-stats').textContent.includes('定时睡眠'), 'world sleep label regressed');

      // 2. All 9 progression stages & full v2.11 telemetry render cleanly (XSS-safe)
      const stageExpect = [
        ['wood', '木器'], ['stone', '石器'], ['iron', '铁器'], ['shelter_camp', '营地'],
        ['diamond', '钻石'], ['nether_prep', '下界筹备'], ['nether', '下界探索'],
        ['end_prep', '末地筹备'], ['end_boss', '末地决战']
      ];
      for (const [st, zh] of stageExpect) {{
        renderMinecraft({{ progression_stage: st }});
        assert(
          $('mc-status-pills').textContent.includes('阶段 · ' + zh),
          'stage badge mismatch for ' + st
        );
      }}

      renderMinecraft({{
        bridge_ready: true,
        mc_enabled: true,
        mc_configured: true,
        connected: true,
        paused: false,
        progression_stage: 'diamond',
        dimension: 'minecraft:overworld',
        pos: [12.0, 64.5, -30.0],
        health: 18,
        food: 16,
        active_task: 'acquire',
        activity: '筹料合成',
        nearby_players: ['BOISER', '<img src=x onerror=alert(1)>'],
        equipment: {{ main_hand: 'diamond_pickaxe', off_hand: 'shield' }},
        free_slots: 14,
        safe_food_count: 24,
        in_water: true,
        in_shelter: true,
        sky_exposed: false,
        sky_light: 12,
        wearing_gold_armor: true,
        has_water_bucket: true,
        reflex_modes: ['shield_raised', 'hazard_lava'],
        cave_entry_pos: [10, 63, -28],
        last_death_pos: [-42, 11, 88],
        last_death_dimension: 'the_nether',
        last_death_at: 1795780800,
        chest_contents: {{ home: ['iron_ingot:12', 'coal:32'], mine: ['diamond:3'] }},
        session_intent: '探索深板岩矿洞',
        active_plan: '凑齐钻石甲',
        pending_build_ideas: ['自动甘蔗机', '星空小屋'],
        last_session_summary: '挖到 6 颗钻石并安全回营',
        brain_enabled: true,
        brain_active: true,
        brain_busy: true,
        brain_calls_recent: 5,
        brain_cruise_skipped_count: 19,
        brain_layer1_routed_count: 7,
        brain_screen_blocked_count: 2,
        brain_last_reason: 'goal_step',
        waypoints: [{{ name: 'portal', pos: [5, 64, 5], dimension: 'the_nether' }}],
        action_log: [
          {{
            ts: 1795780800, trigger: 'cruise', action: 'mc.drop_junk',
            outcome: 'ok', reason: 'bag'
          }},
          {{ ts: 1795780801, trigger: 'player_chat', action: 'mc.chat', outcome: 'ok' }},
          {{ ts: 1795780802, trigger: 'milestone_event', action: 'mc.observe', outcome: 'ok' }},
          {{ ts: 1795780803, trigger: 'threat', action: 'mc.evade', outcome: 'ok' }},
          {{ ts: 1795780804, trigger: 'recovery', action: 'mc.goto', outcome: 'ok' }},
          {{ ts: 1795780805, trigger: 'chain', action: 'mc.mine', outcome: 'ok' }},
          {{ ts: 1795780806, trigger: 'intent', action: 'mc.gather', outcome: 'ok' }},
          {{ ts: 1795780807, trigger: 'urgent', action: 'mc.shelter', outcome: 'ok' }},
          {{ ts: 1795780808, trigger: 'idle', action: 'mc.stay', outcome: 'ok' }}
        ]
      }});

      assert($('mc-status-pills').textContent.includes('阶段 · 钻石'), 'stage missing');
      assert($('mc-status-pills').textContent.includes('维度 · 主世界'), 'dim missing');
      assert($('mc-status-pills').textContent.includes('任务 · 筹料合成'), 'active_task missing');
      assert($('mc-overview').textContent.includes('BOISER'), 'nearby_players missing');
      assert($('life-mc-status').textContent.includes('安全食物 24'), 'safe_food missing');
      assert($('life-mc-status').textContent.includes('空槽 14'), 'free_slots missing');
      const guardTxt = $('mc-guard-pills').textContent;
      const guardKeywords = [
        '涉水', '掩体内', '地下', '天光 12', '金甲护身', '水桶就绪', '举盾格挡', '避岩浆'
      ];
      for (const kw of guardKeywords) {{
        assert(guardTxt.includes(kw), 'guard pill missing: ' + kw);
      }}
      const brainTxt = $('mc-brain-stats').textContent;
      for (const kw of ['思考中', '5', '19', '7', '2', '24 / 14']) {{
        assert(brainTxt.includes(kw), 'brain stat missing: ' + kw);
      }}
      const detailTxt = $('mc-telemetry-details').textContent;
      const detailChecks = [
        '10, 63, -28', '-42, 11, 88', '下界', 'home：iron_ingot:12, coal:32', '挖到 6 颗钻石'
      ];
      for (const kw of detailChecks) {{
        assert(detailTxt.includes(kw), 'telemetry detail missing: ' + kw);
      }}
      assert($('mc-plan-summary').textContent.includes('探索深板岩矿洞'), 'session_intent missing');
      assert($('mc-plan-summary').textContent.includes('凑齐钻石甲'), 'active_plan missing');
      assert($('mc-build-ideas').textContent.includes('自动甘蔗机'), 'pending_build_ideas missing');
      assert($('mc-waypoints-list').textContent.includes('[下界]'), 'waypoint dim missing');
      const logTxt = $('mc-action-log').textContent;
      assert(logTxt.includes('清理杂物'), 'action_log task localization missing');
      const triggerZh = [
        '巡航', '玩家对话', '里程碑', '威胁', '恢复', '续步', '目标', '紧急', '空闲'
      ];
      for (const zh of triggerZh) {{
        assert(logTxt.includes(zh), 'action_log trigger localization missing: ' + zh);
      }}
      assert(mcTriggerLabels.cruise === '巡航', 'mcTriggerLabels exported');

      // 2b. Nested mc.brain.* + offline gear_summary fallback + brain_active vs brain_busy
      renderMinecraft({{
        bridge_ready: true,
        mc_enabled: true,
        mc_configured: true,
        connected: false,
        equipment: {{}},
        sky_light: 0,
        brain: {{
          progression_stage: 'iron',
          gear_summary: '铁镐 · 铁胸甲 · 盾牌',
          brain_enabled: true,
          brain_active: true,
          brain_busy: false,
          brain_calls_recent: 3,
          brain_cruise_skipped_count: 11,
          brain_layer1_routed_count: 4,
          brain_screen_blocked_count: 0,
          brain_last_reason: 'cruise_idle',
          session_intent: '离线待机测试',
          active_plan: '准备下矿',
          last_session_summary: '收集了一箱铁锭',
          pending_build_ideas: ['自动熔炉'],
          chest_contents: {{ base: ['coal:16'] }},
          waypoints: [{{ name: 'home', pos: [0, 64, 0] }}],
          action_log: [{{ ts: 1795780810, trigger: 'milestone', action: 'mc.mine', outcome: 'ok' }}]
        }}
      }});
      assert(
        $('mc-status-pills').textContent.includes('阶段 · 铁器'),
        'nested brain stage missing'
      );
      const gearRow = $('mc-overview').children.find(
        r => r.children[0]?.textContent === '装备 / 背包'
      );
      assert(
        gearRow && gearRow.children[1]?.textContent === '铁镐 · 铁胸甲 · 盾牌',
        'empty equipment must fall back to gear_summary, got: ' + gearRow?.children[1]?.textContent
      );
      assert($('mc-guard-pills').textContent.includes('天光 0'), 'sky_light=0 pill missing');
      assert(
        $('mc-brain-stats').textContent.includes('巡航运行中')
          && !$('mc-brain-stats').textContent.includes('思考中'),
        'brain_active && !brain_busy must show 巡航运行中 instead of 思考中'
      );
      assert($('mc-brain-stats').textContent.includes('11'), 'nested brain_cruise_skipped_count');
      assert($('mc-telemetry-details').textContent.includes('收集了一箱铁锭'), 'nested summary');
      assert($('mc-telemetry-details').textContent.includes('base：coal:16'), 'nested chest');
      assert($('mc-plan-summary').textContent.includes('离线待机测试'), 'nested session_intent');
      assert($('mc-build-ideas').textContent.includes('自动熔炉'), 'nested pending_build_ideas');
      assert($('mc-waypoints-list').textContent.includes('home'), 'nested waypoints');
      assert($('mc-action-log').textContent.includes('里程碑'), 'nested action_log trigger');

      // Standby brain (brain_active: false, brain_busy: false) -> 待机; sky_light null omitted
      renderMinecraft({{
        sky_light: null,
        brain: {{ brain_enabled: true, brain_active: false, brain_busy: false }}
      }});
      assert($('mc-brain-stats').textContent.includes('待机'), 'idle brain must show 待机');
      assert(!$('mc-guard-pills').textContent.includes('天光'), 'null sky_light must not render');

      // renderLife reads nested mc.brain.progression_stage cleanly
      renderLife({{
        timezone: 'Asia/Shanghai',
        config: {{ enabled: true }},
        world_state: {{
          current_module: 'idle',
          experience: {{ actual: {{ state: 'idle' }}, changes: [], news: [] }}
        }},
        nodes: {{
          shanghai_mc_agent: {{
            bridge_ready: true,
            brain: {{ progression_stage: 'shelter_camp' }}
          }}
        }},
        engine: {{ running: true }},
        desktop_memory: {{}},
        intents: [],
        rule_receipts: [],
        events: [],
        ledger_events: []
      }});
      assert($('life-node-pills').textContent.includes('营地'), 'renderLife nested stage missing');

      // Defensive minimal render (null / empty object never throws)
      renderMinecraft(null);
      renderMinecraft({{}});
      const emptyGearRow = $('mc-overview').children.find(
        r => r.children[0]?.textContent === '装备 / 背包'
      );
      assert(
        emptyGearRow && emptyGearRow.children[1]?.textContent === '无装备',
        'empty equipment + no summary -> 无装备'
      );
      assert(
        $('mc-telemetry-details').textContent.includes('暂无营地箱子记录'),
        'empty chest fallback'
      );
      assert($('mc-build-ideas').textContent.includes('暂无待建灵感'), 'empty ideas fallback');

      // 2c. mcControls includes topic & chat-msg; enabled offline if module on, disabled if off
      assert(mcControls.includes('life-mc-topic'), 'mcControls missing life-mc-topic');
      assert(mcControls.includes('life-mc-chat-msg'), 'mcControls missing life-mc-chat-msg');
      applyModuleDetail({{
        id: 'minecraft',
        enabled: true,
        region: 'CN',
        actions: [],
        status: {{ connected: false, bridge_ready: true }}
      }});
      assert(
        $('life-mc-topic').disabled === false,
        'life-mc-topic stays enabled when module enabled offline'
      );
      assert(
        $('life-mc-chat-msg').disabled === false,
        'life-mc-chat-msg enabled when module enabled'
      );
      applyModuleDetail({{
        id: 'minecraft',
        enabled: false,
        region: 'CN',
        actions: [],
        status: {{ connected: false, bridge_ready: false }}
      }});
      assert(
        $('life-mc-topic').disabled === true,
        'life-mc-topic must be disabled when module disabled'
      );
      assert(
        $('life-mc-chat-msg').disabled === true,
        'life-mc-chat-msg must be disabled when module disabled'
      );
      applyModuleDetail({{
        id: 'minecraft',
        enabled: true,
        region: 'CN',
        actions: [],
        status: {{ connected: true, bridge_ready: true }}
      }});

      // 3. sendMcGoal failure preserves user inputs; success clears them
      apiResponder = () => Promise.resolve({{
        status: 'unavailable', result: {{ ok: false, reason: 'offline' }}
      }});
      $('life-mc-topic').value = '自动农田';
      $('life-mc-form').dispatch('submit');
      await Promise.all(pendingTasks.splice(0));
      assert(
        $('life-mc-topic').value === '自动农田',
        'failed build_plan must NOT clear life-mc-topic'
      );

      $('life-mc-chat-msg').value = '大家好呀';
      $('life-mc-chat-form').dispatch('submit');
      await Promise.all(pendingTasks.splice(0));
      assert(
        $('life-mc-chat-msg').value === '大家好呀',
        'failed chat must NOT clear life-mc-chat-msg'
      );

      $('life-mc-intent').value = '去挖铁矿';
      $('life-mc-connect').dispatch('click');
      await Promise.all(pendingTasks.splice(0));
      assert(
        $('life-mc-intent').value === '去挖铁矿',
        'failed connect must NOT clear life-mc-intent'
      );

      apiResponder = () => Promise.resolve({{
        status: 'ok', ok: false, result: {{ summary: 'soft_fail' }}
      }});
      $('life-mc-topic').value = '温室花园';
      $('life-mc-form').dispatch('submit');
      await Promise.all(pendingTasks.splice(0));
      assert(
        $('life-mc-topic').value === '温室花园',
        'res.ok===false must NOT clear life-mc-topic'
      );

      apiResponder = () => Promise.resolve({{
        status: 'ok', result: {{ ok: true, summary: 'done' }}
      }});
      $('life-mc-topic').value = '温室花园';
      $('life-mc-form').dispatch('submit');
      await Promise.all(pendingTasks.splice(0));
      assert($('life-mc-topic').value === '', 'succeeded build_plan must clear life-mc-topic');

      $('life-mc-chat-msg').value = '上线啦';
      $('life-mc-chat-form').dispatch('submit');
      await Promise.all(pendingTasks.splice(0));
      assert($('life-mc-chat-msg').value === '', 'succeeded chat must clear life-mc-chat-msg');

      // 3b. Connect optional intent & plain Disconnect controls
      apiCalls.length = 0;
      $('life-mc-intent').value = '   ';
      $('life-mc-connect').dispatch('click');
      await Promise.all(pendingTasks.splice(0));
      assert(apiCalls.length === 1, 'default connect call count');
      assert(!('intent' in apiCalls[0].data), 'blank intent must not be sent');

      apiCalls.length = 0;
      $('life-mc-intent').value = '  一起挖铁矿  ';
      $('life-mc-connect').dispatch('click');
      await Promise.all(pendingTasks.splice(0));
      assert(apiCalls[0].data.action_type === 'connect', 'connect action_type');
      assert(apiCalls[0].data.intent === '一起挖铁矿', 'trimmed intent must be sent');
      assert($('life-mc-intent').value === '', 'intent input cleared after connect');

      apiCalls.length = 0;
      $('life-mc-disconnect').dispatch('click');
      await Promise.all(pendingTasks.splice(0));
      assert(apiCalls[0].data.action_type === 'disconnect', 'disconnect action_type');
      assert(!('sleep_server' in apiCalls[0].data), 'disconnect must not send sleep_server');

      // 4. Logout clears all new MC telemetry panels & inputs
      $('life-mc-intent').value = 'unsent';
      $('life-mc-topic').value = 'unsent-topic';
      $('life-mc-chat-msg').value = 'unsent-chat';
      for (const fn of logoutHooks) fn();
      const clearedIds = [
        'mc-status-pills', 'mc-guard-pills', 'mc-brain-stats',
        'mc-telemetry-details', 'mc-build-ideas'
      ];
      for (const cid of clearedIds) {{
        assert($(cid).children.length === 0, 'logout must clear ' + cid);
      }}
      assert(
        $('life-mc-intent').value === '' && $('life-mc-intent').disabled === true,
        'logout resets intent'
      );
      assert(
        $('life-mc-topic').value === '' && $('life-mc-topic').disabled === true,
        'logout resets & disables topic'
      );
      assert(
        $('life-mc-chat-msg').value === '' && $('life-mc-chat-msg').disabled === true,
        'logout resets & disables chat-msg'
      );

      if (typeof print === 'function') print('MC_V211_UI_OK');
      else console.log('MC_V211_UI_OK');
    }})().catch(err => {{
      const detail = String(err) + '\\n' + (err && err.stack ? err.stack : '');
      if (typeof print === 'function') print('ERR: ' + detail);
      else console.error(detail);
      if (typeof process !== 'undefined' && process.exit) process.exit(1);
      throw err;
    }});
    """
    proc = run_js_harness(harness, cwd=REPO_ROOT)
    assert proc.returncode == 0, f"MC v2.11 UI JS test failed:\n{proc.stderr}\n{proc.stdout}"
    assert "MC_V211_UI_OK" in proc.stdout


def test_affection_form_rejects_blank_numeric_inputs():
    """Verify blank numeric inputs in affection forms are rejected instead of coercing to 0."""
    html = build_html()
    assert audit_html(html) == []
    collector = _IdCollector()
    collector.feed(html)

    find_js_engine("No local JS engine (node/jsc) available for affection validation test")
    core_js = (ADMIN_DIR / "src" / "js" / "01-core.js").read_text(encoding="utf-8")
    comm_js = (ADMIN_DIR / "src" / "js" / "06-identity-community.js").read_text(encoding="utf-8")

    harness = f"""
    {load_admin_dom_harness(collector.ids)}
    {core_js}
    const {{ $ }} = App.core;
    App.core.token = 'aff-val-token';
    const pendingTasks = [];
    const origBusy = App.core.busy;
    App.core.busy = (btn, fn) => {{
      const p = origBusy(btn, fn);
      pendingTasks.push(p);
      return p;
    }};
    const apiCalls = [];
    App.core.api = (path, method='GET', data) => {{
      apiCalls.push({{ path, method, data }});
      if (path === 'moderation') return Promise.resolve({{ muted_users: [], proposals: [] }});
      return Promise.resolve({{ config: {{ enabled: true }}, source: 'sqlite', users: [] }});
    }};
    {comm_js}

    function assert(cond, msg) {{ if (!cond) throw new Error('ASSERT FAILED: ' + msg); }}
    function seedValidConfig() {{
      $('aff-enabled').checked = true;
      $('aff-initial-score').value = '50';
      $('aff-daily-cap').value = '8';
      $('aff-unmute-score').value = '25';
      $('aff-farewell').value = '再见。';
      $('aff-cooldown-days').value = '7';
      $('aff-cooldown-target').value = '40';
      $('aff-viol-inj').value = '-8';
      $('aff-viol-blk').value = '-10';
      $('aff-viol-floor').value = '15';
      $('aff-silent-poke-ignore-after').value = '3';
      $('aff-silent-poke-reset-min').value = '60';
      $('aff-silent-poke-default').value = '1,2,3';
      $('aff-silent-poke-lv4').value = '0,1,2';
      $('aff-silent-poke-lv5').value = '0,0,1';
    }}

    (async () => {{
      // 1. Blank aff-daily-cap must NOT coerce to 0
      seedValidConfig();
      $('aff-daily-cap').value = '   ';
      $('aff-config-form').dispatch('submit');
      await Promise.all(pendingTasks.splice(0));
      assert(apiCalls.length === 0, 'blank aff-daily-cap must be rejected without API call');
      assert(
        $('notice-text').textContent.includes('每日正向加分上限'),
        'expected aff-daily-cap error notice, got: ' + $('notice-text').textContent
      );

      // 2. Blank aff-initial-score and aff-unmute-score rejected too
      seedValidConfig();
      $('aff-initial-score').value = '';
      $('aff-config-form').dispatch('submit');
      await Promise.all(pendingTasks.splice(0));
      assert(apiCalls.length === 0, 'blank aff-initial-score must be rejected');

      seedValidConfig();
      $('aff-unmute-score').value = ' ';
      $('aff-config-form').dispatch('submit');
      await Promise.all(pendingTasks.splice(0));
      assert(apiCalls.length === 0, 'blank aff-unmute-score must be rejected');

      // 3. Explicit "0" for aff-daily-cap IS accepted
      seedValidConfig();
      $('aff-daily-cap').value = '0';
      $('aff-config-form').dispatch('submit');
      await Promise.all(pendingTasks.splice(0));
      assert(
        apiCalls.length === 1 && apiCalls[0].data.daily_positive_cap === 0,
        'explicit 0 accepted'
      );

      // 4. Blank aff-set-score must NOT silently coerce to 0 (blacklist!)
      apiCalls.length = 0;
      $('aff-set-platform').value = 'onebot';
      $('aff-set-uid').value = '123456';
      $('aff-set-score').value = '   ';
      $('aff-user-form').dispatch('submit');
      await Promise.all(pendingTasks.splice(0));
      assert(apiCalls.length === 0, 'blank aff-set-score must NOT submit 0');
      assert(
        $('notice-text').textContent.includes('目标好感度'),
        'expected aff-set-score error notice'
      );

      if (typeof print === 'function') print('AFF_VALIDATION_OK');
      else console.log('AFF_VALIDATION_OK');
    }})().catch(err => {{
      const detail = String(err) + '\\n' + (err && err.stack ? err.stack : '');
      if (typeof print === 'function') print('ERR: ' + detail);
      else console.error(detail);
      if (typeof process !== 'undefined' && process.exit) process.exit(1);
      throw err;
    }});
    """
    proc = run_js_harness(harness, cwd=REPO_ROOT)
    assert proc.returncode == 0, (
        f"Affection validation JS test failed:\n{proc.stderr}\n{proc.stdout}"
    )
    assert "AFF_VALIDATION_OK" in proc.stdout
