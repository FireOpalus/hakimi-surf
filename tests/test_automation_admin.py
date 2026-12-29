"""Authenticated, metadata-only delegation status and form behavior."""

from datetime import datetime
from pathlib import Path

from admin.build import _IdCollector, build_html
from hakimi import bili_automation
from hakimi.bili_bridge import ensure_bili_private_tables
from scripts.automation_local_client import validate_ingest_payload
from tests.js_runtime import load_admin_dom_harness, run_js_harness
from tests.test_admin import admin_api as admin_api

ROOT = Path(__file__).resolve().parents[1]


async def test_documented_batch_via_local_encoder_and_real_routes(admin_api):
    app, client, gateway = admin_api
    text = (ROOT / "docs/automation-bridge.md").read_text()
    example = text.split("#### Valid v1 envelope", 1)[1].split("```json", 1)[1].split("```", 1)[0]
    wire = validate_ingest_payload(example)
    svc = app.state.service
    bridge = svc.automation_bridge
    now = datetime.fromisoformat("2026-12-29T20:30:00+08:00").timestamp()
    bridge.clock = lambda: now
    await bridge.update_config(
        automation_bridge_enabled=True, bili_patrol_delegate_to_automation=True
    )
    await bili_automation.exchange(
        bridge, [{"bvid": "BV1xx411c7mD", "title": "异步调度器"}], now - 3
    )
    path = "/admin/api/automation-bridge/ingest"
    kwargs = {"content": wire, "headers": {"Content-Type": "application/json"}}
    response = await client.post(path, **kwargs)
    assert response.json()["applied"] == 4, response.json()
    assert (await client.post(path, **kwargs)).json()["skipped"] == 4
    assert [call[0] for call in gateway.calls] == ["screen"] * 4
    assert (await bridge.status())["delegation"] == {
        "owner_digest": 1,
        "dream_chapter": 1,
        "world_morning_plan": 1,
        "world_revision_plan": 0,
        "bili_watch_result": 0,
        "needs_native_video": 0,
        "bili_expired": 0,
    }


async def test_admin_queue_counts_only_unconsumed_results_and_no_content(admin_api):
    app, client, gateway = admin_api
    svc = app.state.service
    bridge = svc.automation_bridge
    stamp = "2026-12-29T08:15:00+08:00"
    now = datetime.fromisoformat(stamp).timestamp()
    bridge.clock = lambda: now
    await bridge.update_config(
        automation_bridge_enabled=True, bili_patrol_delegate_to_automation=True
    )
    prefix = "/admin/api/automation-bridge"
    await bili_automation.exchange(
        bridge,
        [{"bvid": bv, "title": "PRIVATE_TEST_MARKER"} for bv in ("BV1xx411c7mA", "BV1xx411c7mB")],
        now,
    )
    items = [
        {"id": "daily-1", "kind": "owner_digest", "body": "REPORT_TEST_MARKER"},
        {
            "id": "video-1",
            "kind": "bili_watch_result",
            "bvid": "BV1xx411c7mA",
            "decision": "needs_native_video",
        },
    ]
    request = {
        "schema_version": 1,
        "items": [dict(i, day=stamp[:10], created_at=stamp) for i in items],
    }
    response = await client.post(prefix + "/ingest", json=request)
    assert response.json()["applied"] == 2, response.json()
    status = await client.get(prefix + "/status")
    assert status.json()["delegation"] == {
        "owner_digest": 1,
        "dream_chapter": 0,
        "world_morning_plan": 0,
        "world_revision_plan": 0,
        "bili_watch_result": 1,
        "needs_native_video": 1,
        "bili_expired": 0,
    }
    for kind in ("owner_digest", "bili_watch_result", "world_morning_plan", "dream_chapter"):
        page = await client.post(prefix + "/receipts/query", json={"kind": kind, "limit": 8})
        assert page.status_code == 200
        assert page.json()["total"] == int(kind in {"owner_digest", "bili_watch_result"})
        assert "TEST_MARKER" not in page.text + status.text
    bridge.clock = lambda: now + 86400
    counts = (await client.get(prefix + "/status")).json()["delegation"]
    assert (
        counts["owner_digest"] == counts["bili_watch_result"] == 0 and counts["bili_expired"] == 1
    )
    async with svc.store.transaction():
        await ensure_bili_private_tables(svc.store.db)
        await svc.store.db.execute(
            "INSERT INTO bili_private_share_priority VALUES (?,?,?)",
            ("BV1xx411c7mB", "private", now + 90000),
        )
    assert (await client.get(prefix + "/status")).json()["delegation"]["bili_expired"] == 0
    assert [x[0] for x in gateway.calls] == ["screen", "screen"]


def test_automation_form_receipt_filter_races_and_logout():
    js = ROOT / "admin/src/js"
    collector = _IdCollector()
    collector.feed(build_html())
    script = (
        load_admin_dom_harness(collector.ids)
        + (js / "01-core.js").read_text()
        + r"""
const C=App.core, get=C.$, form=get('automation-form'), save=get('automation-save');
const hours=get('automation-hours'), master=get('automation-enabled'), bili=get('automation-bili');
const tab=get('drive-sync'), kind=get('automation-kind'), receipts=get('automation-receipts');
tab.tagName='SECTION';tab.className='tab';tab.append(form);form.tagName='FORM';
for (const n of [hours,master,bili]) {
  n.tagName='INPUT';n.type=n===hours?'number':'checkbox';form.append(n);
}
save.tagName='BUTTON';save.setAttribute('type','submit');form.append(save);
C.token='test';C.tab='drive-sync';
const config={automation_bridge_enabled:true,bili_patrol_delegate_to_automation:false,
  bili_patrol_fallback_hours:4,source:'sqlite'};
let resolveOlder, resolveSave, sent=[];
C.notice=()=>{};
C.api=async (path,method,body)=>{
  if(path==='drive-sync')return {status:{detail:'ok'},consumers:[]};
  if(path==='automation-bridge/status')return {enabled:true,config,delegation:{dream_chapter:3}};
  if(path==='automation-bridge/receipts/query'){
    assert(method==='POST'&&body.limit===8,'bounded query without URL parameters');
    if(body.kind==='dream_chapter')return new Promise(resolve=>{resolveOlder=resolve;});
    return {total:1,items:[{processed_at:90,kind:body.kind||'owner_digest',item_id:'demo',
      status:'applied',detail:'staged',summary:'NO_RAW_TEXT'}]};
  }
  if(path==='automation-bridge/config'){
    sent.push(body);
    return new Promise(resolve=>{resolveSave=()=>{Object.assign(config,body);resolve({config});};});
  }
  throw Error('unexpected '+path);
};
"""
        + (js / "04-admission-memory.js").read_text()
        + r"""
(async()=>{
  assert(save.disabled,'no edits before config arrives');
  await App.views.driveSync();
  assert(master.checked&&!bili.checked&&hours.value==='4'&&!save.disabled,'initial values');
  assert(get('automation-queue').textContent.includes('待用梦章 3'),'queue count');
  assert(receipts.textContent.includes('巡逻小报')&&!receipts.textContent.includes('NO_RAW_TEXT'),
    'safe metadata');
  kind.value='dream_chapter';kind.dispatch('change');
  kind.value='world_morning_plan';kind.dispatch('change');await flush();
  resolveOlder({total:0,items:[]});await flush();
  assert(receipts.textContent.includes('晨间排程'),'stale filter must not replace current results');
  hours.value='25';form.dispatch('submit');await flush();assert(!sent.length,'range check');
  hours.value='2';bili.checked=true;form.dispatch('input',{target:hours});
  await App.views.driveSync();assert(hours.value==='2'&&bili.checked,'refresh keeps unsaved edits');
  form.dispatch('submit');form.dispatch('submit');
  hours.value='7';form.dispatch('input',{target:hours});
  resolveSave();await flush(30);
  assert(sent.length===1&&sent[0].bili_patrol_fallback_hours===2&&
    sent[0].bili_patrol_delegate_to_automation,'typed POST once');
  assert(Object.keys(sent[0]).length===3,'preserve unrelated config');
  assert(hours.value==='7'&&C.isFormDirty(form),'edits during save survive');
  C.logout();
  assert(save.disabled&&!receipts.textContent&&!master.checked&&!hours.value,'clear on logout');
  emitOk('AUTOMATION_ADMIN_OK');
})().catch(e=>{throw e;});
"""
    )
    result = run_js_harness(script, cwd=ROOT)
    assert result.returncode == 0 and "AUTOMATION_ADMIN_OK" in result.stdout, result.stderr
