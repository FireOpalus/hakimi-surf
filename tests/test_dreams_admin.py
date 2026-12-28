"""Admin authentication, content minimization and real core form-state regressions."""

from __future__ import annotations

import json
import time
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest
from fastapi import FastAPI

from admin.build import _IdCollector, build_html
from hakimi.dreams.composer import compose
from hakimi.dreams.journal import Journal, local_day
from hakimi.dreams.types import DAY, DreamSettings, Image
from hakimi.store import Store
from tests.fakes import FakeGateway
from tests.js_runtime import load_admin_dom_harness, run_js_harness
from tests.test_admin import admin_api as admin_api
from tests.test_dreams import seed

type Admin = tuple[FastAPI, httpx.AsyncClient, FakeGateway]
BASE = "/admin/api/dreams"


async def test_preview_in_memory_only_whitelisted_inputs(
    admin_api: Admin, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client, gw = admin_api
    svc = app.state.service
    trace: list[str] = []
    await svc.store.db.set_trace_callback(trace.append)
    with monkeypatch.context() as patch:
        patch.setattr(svc, "dreams", None)
        patch.setattr(svc, "memory_hub", None)
        patch.setattr(svc, "diary", None)
        patch.setattr(svc, "event_ledger", None)
        options = {"seed": 0, "world": "云端车站", "style": "寻路", "motif": "星星"}
        response = await client.post(BASE + "/preview", json=options)
        assert response.status_code == 200
        assert response.json() == (await client.post(BASE + "/preview", json=options)).json()
        assert response.json()["reality"] == "fiction"
        for bad in (
            {"seed": True},
            {"text": "文字"},
            {"world": "不在清单"},
            {"seed": -1},
            {"mode": "assisted"},
        ):
            assert (await client.post(BASE + "/preview", json=bad)).status_code == 400
    await svc.store.db.set_trace_callback(None)
    assert not trace and not gw.calls


async def test_authorized_overview_policy_cas_and_crud(admin_api: Admin) -> None:
    app, client, gw = admin_api
    for path, method in [
        ("/overview", "GET"),
        ("/entries/query", "POST"),
        ("/galaxy", "GET"),
        ("/settings", "PUT"),
        ("/preview", "POST"),
        ("/entries/fake", "DELETE"),
    ]:
        unauthorized = await client.request(
            method, BASE + path, headers={"Authorization": "Bearer wrong"}
        )
        assert unauthorized.status_code == 401
    response = await client.get(BASE + "/overview")
    assert response.headers["cache-control"] == "no-store"
    data = response.json()
    assert data["settings"] == data["defaults"] == DreamSettings().model_dump()
    saved = {"settings": {**data["settings"], "naps": False}, "revision": data["revision"]}
    assert (await client.put(BASE + "/settings", json=saved)).json() == {"revision": 1}
    assert (await client.put(BASE + "/settings", json=saved)).status_code == 409
    saved["settings"]["naps"] = "false"
    assert (await client.put(BASE + "/settings", json=saved)).status_code == 400
    assert (await client.get(BASE + "/overview")).json()["settings"]["naps"] is False
    now = time.time()
    journal = app.state.service.dreams.journal
    draft = compose(2, [Image(motif="星星", origin="patrol", day=local_day(now), event="patrol")])
    entry = await seed(journal, now - 100, draft=draft)
    path = BASE + "/entries/" + entry
    detail = (await client.get(path)).json()
    assert detail["body"] == draft.body and detail["images"][0]["origin"] == "patrol"
    assert (await client.put(path + "/favorite", json={"favorite": True})).status_code == 200
    page = (await client.post(BASE + "/entries/query", json={"favorite": True})).json()
    assert page["total"] == 1 and "body" not in page["items"][0]
    assert (await client.post(path + "/rewarm", json={})).status_code == 200
    assert (await client.post(path + "/rewarm", json={})).status_code == 409
    assert (await client.delete(path)).status_code == 200
    assert (await client.get(path)).status_code == 404
    assert (await client.get(BASE + "/overview")).json()["stats"]["total"] == 0
    for bad in ({"limit": 49}, {"offset": -1}, {"since": "2027-02-03", "until": "2027-01-01"}):
        assert (await client.post(BASE + "/entries/query", json=bad)).status_code == 400
    assert not gw.calls


async def test_galaxy_is_read_only_pseudonymous_and_rollback_safe(admin_api: Admin) -> None:
    app, client, _ = admin_api
    journal = app.state.service.dreams.journal
    draft = compose(9, [Image(motif="贝壳", origin="ledger", event="mc_strategy_plan")])
    now = time.time()
    ids = [await seed(journal, now + 30 - i, str(i), draft) for i in (0, 1, 2)]
    changes = journal.store.db.total_changes
    response = await client.get(BASE + "/galaxy")
    assert response.status_code == 200
    graph = response.json()
    assert graph["protocol_version"] == "starmap/v1" and graph["tier"] == "galaxy"
    assert graph["counts"] == {"nodes": 3, "edges": 2, "by_kind": {"dream": 3}}
    assert all(n["age_days"] == 0 and n["reality"] == "fiction" for n in graph["nodes"])
    assert len({n["id"] for n in graph["nodes"]}) == 3
    assert not any(
        s in response.text
        for s in (
            draft.title,
            draft.body,
            "ledger",
            "mc_strategy_plan",
            "session",
            "images",
            "payload",
            *ids,
        )
    )
    assert (await client.get(BASE + "/galaxy")).json()["nodes"] == graph["nodes"]
    assert journal.store.db.total_changes == changes
    assert (await client.post(BASE + "/galaxy", json={})).status_code == 405


async def test_only_decrypt_filtered_page_with_thousands_of_rows(
    admin_api: Admin,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, client, _ = admin_api
    store: Store = app.state.service.store
    journal: Journal = app.state.service.dreams.journal
    draft = compose(98)
    now = time.time()
    records = [
        (
            str(i),
            str(i),
            local_day(now),
            "sleep" if i % 2 else "day_rest",
            now - i,
            now - i,
            now + DAY,
            now if i % 3 else None,
            int(i % 5 == 0),
            journal._seal(str(i), str(i), draft),
        )
        for i in range(2100)
    ]
    async with store.transaction():
        await store.db.executemany(
            "INSERT INTO dream_entries(window,id,day,rest_kind,created_at,fresh_at,expires_at,"
            "pinned_at,polished,payload) VALUES(?,?,?,?,?,?,?,?,?,?)",
            records,
        )
    spy = Mock(wraps=store.vault.open)
    monkeypatch.setattr(store.vault, "open", spy)
    result = await client.post(
        BASE + "/entries/query",
        json={
            "since": local_day(now),
            "until": local_day(now),
            "rest_kind": "sleep",
            "polished": True,
            "favorite": False,
            "limit": 5,
            "offset": 50,
        },
    )
    assert result.status_code == 200
    expected = [str(i) for i in range(2100) if i % 2 and i % 5 == 0 and i % 3 == 0]
    assert result.json()["total"] == len(expected)
    assert [i["id"] for i in result.json()["items"]] == expected[50:55]
    assert spy.call_count == 5
    spy.reset_mock()
    assert (await client.get(BASE + "/galaxy")).json()["counts"]["nodes"] == 256
    assert spy.call_count == 256


def test_real_form_capture_busy_default_reset_and_hidden_validation() -> None:
    root = Path(__file__).resolve().parents[1]
    js = root / "admin/src/js"
    collector = _IdCollector()
    collector.feed(build_html())
    script = (
        load_admin_dom_harness(collector.ids)
        + (js / "01-core.js").read_text()
        + "\nconst defaults="
        + json.dumps(DreamSettings().model_dump())
        + ";\n"
        + r"""
const C=App.core, get=C.$, form=get('dream-policy');
const save=get('dream-save'), reset=get('dream-reset');
const panel=get('dreams');
panel.tagName='SECTION';panel.className='tab';panel.append(form);form.tagName='FORM';
for(const [key,value] of Object.entries(defaults)){
  const n=get('dream-'+key);
  if(key==='weights'){
    for(const k of Object.keys(value)){
      const weight=get('dream-weight-'+k);weight.tagName='INPUT';weight.type='number';
      form.append(weight);
    }
    continue;
  }
  n.tagName=typeof value==='string'?'SELECT':'INPUT';
  n.type=typeof value==='string'?'select-one':typeof value==='boolean'?'checkbox':'number';
  form.append(n);
}
save.tagName='BUTTON';save.setAttribute('type','submit');
form.append(save,reset);
C.token='test';C.tab='dreams';
let current=defaults,version=0,submitCount=0,finish,visible=false;
const messages=[];
C.notice=(value,error)=>messages.push([value,error]);
App.actions.revealSectionFor=()=>{visible=true;};
C.api=async (path,method,body)=>{
  if(path==='dreams/overview')return {settings:current,defaults,revision:version,
    stats:{total:0,polished:0,favorites:0,calls:0,daily_usd:0,monthly_usd:0},
    worlds:[],styles:[],motifs:[]};
  if(path==='dreams/entries/query')return {items:[],total:0};
  if(path==='dreams/settings'){
    submitCount++;
    return new Promise(resolve=>{finish=()=>{
      current=body.settings;version++;resolve({revision:version});
    };});
  }
  throw Error('unexpected '+path);
};
"""
        + (js / "08e-dreams.js").read_text()
        + r"""
(async()=>{
  assert(save.disabled&&reset.disabled,'must load settings before enabling writes');
  await App.views.dreams();
  assert(!save.disabled&&!reset.disabled,'policy ready');
  reset.dispatch('click');await flush();
  assert(!C.isFormDirty(form),'no false dirty at defaults');
  const field=get('dream-quiet_minutes');
  for(const k of Object.keys(defaults.weights))get('dream-weight-'+k).value=k==='serial'?'20':'0';
  form.dispatch('submit');await flush();
  assert(submitCount===0&&!get('dream-error').hidden,'serial alone is invalid');
  get('dream-weight-wish').value='34';
  field.value='22';form.dispatch('input',{target:field});
  form.dispatch('submit');
  assert(save.disabled&&reset.disabled,'mutual exclusion while saving');
  form.dispatch('submit');reset.dispatch('click');
  field.value='29';form.dispatch('input',{target:field});
  finish();await flush(30);
  assert(submitCount===1&&current.quiet_minutes===22,'only one submitted snapshot');
  assert(current.sharing==='private'&&current.weights.wish===34,'typed nested policy snapshot');
  assert(field.value==='29'&&C.isFormDirty(form),'concurrent edit survives acknowledgement');
  assert(!save.disabled&&!reset.disabled,'actions unlock');
  visible=false;field.validationMessage='out of range';form.dispatch('invalid',{target:field});
  assert(visible&&!get('dream-error').hidden&&messages.at(-1)[1],'visible cross-group error');
  emitOk('DREAM_FORMS_OK');
})().catch(e=>{throw e;});
"""
    )
    result = run_js_harness(script, cwd=root)
    assert result.returncode == 0 and "DREAM_FORMS_OK" in result.stdout, result.stderr
