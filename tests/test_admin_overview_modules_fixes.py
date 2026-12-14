"""Regression tests for /admin overview, ledger, modules catalog, and Colab UI fixes."""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

from tests.js_runtime import find_js_engine, load_admin_dom_harness, run_js_harness

REPO_ROOT = Path(__file__).resolve().parent.parent
ADMIN_DIR = REPO_ROOT / "admin"
BUILD_SCRIPT = ADMIN_DIR / "build.py"


def _load_build_module():
    spec = importlib.util.spec_from_file_location("admin_build_overview_test", BUILD_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _assemble_ids() -> tuple[str, set[str]]:
    mod = _load_build_module()
    html = mod.build_html()
    assert mod.audit_html(html) == []
    collector = mod._IdCollector()
    collector.feed(html)
    return html, set(collector.ids)


def test_static_views_and_audit_invariants():
    """Verify in-memory HTML assembly passes all security audits and contains required controls."""
    html, id_set = _assemble_ids()

    for required_id in (
        "overview-health-strip",
        "budget-month",
        "budget-left",
        "budget-label",
        "budget-periods",
        "overview-cloud-details",
        "colab-job-status-filter",
        "colab-refresh-jobs",
        "refresh-colab",
        "module-catalog",
        "system-catalog",
    ):
        assert required_id in id_set, f"Missing expected DOM id: {required_id}"

    modules_html = (ADMIN_DIR / "src" / "views" / "modules.html").read_text(encoding="utf-8")
    patrol_match = re.search(r'<button[^>]*data-action="patrol"[^>]*>', modules_html)
    assert patrol_match is not None, "Manual patrol button missing in modules.html"
    assert 'data-confirm="' in patrol_match.group(0), (
        "Manual patrol action button must declare data-confirm attribute"
    )
    assert "预算" in patrol_match.group(0), "Patrol confirm message should warn about patrol budget"

    for split_name in ("08a-modules.js", "08b-colab.js"):
        lines = (ADMIN_DIR / "src" / "js" / split_name).read_text(encoding="utf-8").splitlines()
        assert len(lines) < 750, f"{split_name} exceeded 750L limit: {len(lines)}L"

    assert 'id="overview-health-strip"' in html
    assert 'id="colab-job-status-filter"' in html


def test_modules_switch_confirm_offline_placeholders_and_system_health():
    """Verify A1 (module switch confirm), C2 (offline plugin cards & eviction), and C3 (states)."""
    find_js_engine("No local JS engine available")
    _, id_set = _assemble_ids()

    core_js = (ADMIN_DIR / "src" / "js" / "01-core.js").read_text(encoding="utf-8")
    modules_js = (ADMIN_DIR / "src" / "js" / "08a-modules.js").read_text(encoding="utf-8")

    harness = f"""
    {load_admin_dom_harness(id_set)}
    const navModules = byId.get('nav-modules');
    const navSvg = new MockNode('svg');
    const navSpan = new MockNode('span');
    navSpan.textContent = '模块';
    navModules.append(navSvg, navSpan);

    const platformNavGroup = byId.get('platform-nav-group');
    const modulesNav = byId.get('modules-nav');
    const makeNavGroup = (modId, tabKey) => {{
      const grp = new MockNode('div');
      grp.dataset.module = modId;
      const btn = new MockNode('button');
      btn.setAttribute('role', 'tab');
      btn.dataset.tab = tabKey;
      grp.append(btn);
      platformNavGroup.append(grp);
      modulesNav.append(grp.cloneNode(true));
      return grp;
    }};
    makeNavGroup('qq_social', 'qq');
    makeNavGroup('telegram', 'telegram');
    makeNavGroup('weather', 'weather');

    const modulesSec = byId.get('modules');
    byId.get('app').append(modulesSec);

    {core_js}
    const {{ $ }} = App.core;
    App.core.token = 'tok-1';
    const mkSec = (module, title) => ({{
      workspace: 'modules', module, title, button: new MockNode('button')
    }});
    App.actions.sections = new Map([
      ['modules', mkSec(undefined, '模块目录')],
      ['qq', mkSec('qq_social', 'QQ 社交')],
      ['telegram', mkSec('telegram', 'Telegram 社交')],
      ['weather', mkSec('weather', '天气查询')]
    ]);
    App.actions.tabButtons = [];
    App.actions.finderEntries = [];
    App.actions.tabLoaders = {{}};
    App.actions.sectionLocation = s => s.group || '功能模块';
    const navCalls = [];
    App.actions.navigate = (k, opts) => {{ navCalls.push({{ k, opts }}); App.core.tab = k; }};
    App.actions.selectTab = k => {{ App.core.tab = k; }};

    const confirmCalls = [];
    let confirmAnswer = false;
    App.core.confirmDialog = async (msg, opts) => {{
      confirmCalls.push({{ msg, opts }});
      return confirmAnswer;
    }};

    const apiCalls = [];
    let modulesResp = [
      {{ id: 'qq_social', title: 'QQ 社交', region: 'KR', action_count: 2, enabled: true }},
      {{ id: 'song_finder', title: '找歌插件', region: 'CN', action_count: 2, enabled: true }}
    ];
    let pluginsResp = {{
      ws_enabled: true,
      plugins: [
        {{
          plugin_id: 'song_finder', display_name: '找歌插件', enabled: true,
          online: true, node_region: 'CN', last_seen_at: 1763800000
        }},
        {{
          plugin_id: 'web_tools', display_name: '联网工具', enabled: true,
          online: false, node_region: 'KR', last_seen_at: 1763790000
        }},
        {{
          plugin_id: 'telegram', display_name: 'Telegram 社交', enabled: true,
          online: false, node_region: 'KR', last_seen_at: 1763780000
        }}
      ]
    }};
    const sysResp = [
      {{ id: 'identity', title: '统一身份', status: {{ state: 'ready', detail: '就绪' }} }},
      {{ id: 'drive_sync', title: 'Drive', status: {{ state: 'unconfigured', detail: '未配' }} }},
      {{ id: 'song_studio', title: '学歌', status: {{ state: 'starting', detail: '启动中' }} }},
      {{ id: 'meme_library', title: '表情包', status: {{ state: 'disabled', detail: '关闭' }} }},
      {{ id: 'gcp_billing', title: 'GCP', status: {{ state: 'error', detail: '读取失败' }} }}
    ];

    App.core.api = async (path, method='GET', data) => {{
      apiCalls.push({{ path, method, data }});
      if (path === 'life/modules') return modulesResp;
      if (path === 'plugins') return pluginsResp;
      if (path === 'system-modules') return sysResp;
      if (path === 'life/modules/qq_social/enabled' && method === 'PUT') {{
        return {{
          id: 'qq_social', title: 'QQ 社交', region: 'KR', enabled: data.enabled,
          actions: [], status: {{ onebot: 'online', onebot_detail: {{}} }},
          scheduling: {{ fields: {{}}, values: {{}}, timers: [] }}
        }};
      }}
      if (path === 'life/modules/weather') {{
        throw Error('模块当前未注册，请刷新目录。');
      }}
      if (path === 'life/modules/demo/privacy' && method === 'PUT') {{
        return [{{
          key: 'g1', kind: 'group', platform: 'telegram', bot_id: 'b1',
          target_id: '-1001', override_privacy: data.privacy
        }}];
      }}
      return {{}};
    }};

    {modules_js}
    const {{ moduleDirectory, systemDirectory, renderPrivacyTable }} = App.views;
    const {{ moduleSwitch, loadModule }} = App.actions;

    (async () => {{
      // 1. A1: moduleSwitch turning OFF requires danger confirm; cancel reverts checked=true
      const swLabel = moduleSwitch({{ id: 'qq_social', title: 'QQ 社交', enabled: true }});
      const swInput = swLabel.querySelector('input');
      confirmAnswer = false;
      swInput.checked = false;
      swInput.dispatch('change');
      await flush();
      assert(confirmCalls.length === 1, 'disabling module must prompt confirmDialog');
      assert(confirmCalls[0].opts?.danger === true, 'confirmDialog must set danger:true');
      assert(confirmCalls[0].opts?.confirmLabel === '确认关闭', 'confirmLabel mismatch');
      assert(confirmCalls[0].msg.includes('QQ 社交'), 'confirm msg must include module title');
      assert(swInput.checked === true, 'cancelled disable must revert checked to true');
      assert(
        !apiCalls.some(c => c.path.includes('/enabled')),
        'cancelled disable must not call PUT enabled'
      );

      // Confirming OFF calls PUT enabled=false
      confirmAnswer = true;
      swInput.checked = false;
      swInput.dispatch('change');
      await flush();
      assert(confirmCalls.length === 2, 'second disable must prompt confirmDialog');
      const offCall = apiCalls.find(c => c.path === 'life/modules/qq_social/enabled');
      assert(offCall && offCall.data.enabled === false, 'confirmed disable must PUT enabled=false');

      // Enabling ON does NOT prompt confirmDialog
      const prevConfirms = confirmCalls.length;
      swInput.checked = true;
      swInput.dispatch('change');
      await flush();
      assert(confirmCalls.length === prevConfirms, 'enabling module must NOT prompt confirmDialog');
      const onCalls = apiCalls.filter(c => c.path === 'life/modules/qq_social/enabled');
      assert(
        onCalls.length === 2 && onCalls[1].data.enabled === true,
        'enable must PUT enabled=true'
      );

      // 2. C2: moduleDirectory renders offline remote plugin placeholder cards
      await moduleDirectory();
      const cards = $('module-catalog').children;
      assert(cards.length === 4, 'expected 2 online + 2 offline cards, got ' + cards.length);
      const offlineCards = cards.filter(c => c.dataset.pluginOffline === '1');
      assert(offlineCards.length === 2, 'expected 2 offline placeholder cards');
      const webCard = offlineCards.find(c => c.dataset.moduleId === 'web_tools');
      assert(webCard && webCard.textContent.includes('远程插件离线'), 'web_tools offline badge');
      assert(webCard.textContent.includes('上次在线'), 'web_tools last_seen_at missing');
      assert(
        walk(webCard).some(n => n.dataset?.openTab === 'plugin-bus'),
        'dynamic offline plugin card must link to plugin-bus'
      );
      const tgCard = offlineCards.find(c => c.dataset.moduleId === 'telegram');
      assert(
        tgCard && walk(tgCard).some(n => n.dataset?.openTab === 'telegram'),
        'telegram offline card should keep opening telegram tab'
      );

      // Viewing a dynamic plugin that goes offline auto-navigates back to modules
      App.core.tab = 'plugin-song_finder';
      modulesResp = [
        {{ id: 'qq_social', title: 'QQ 社交', region: 'KR', action_count: 2, enabled: true }}
      ];
      pluginsResp = {{
        ws_enabled: true,
        plugins: [
          {{
            plugin_id: 'song_finder', display_name: '找歌插件', enabled: true,
            online: false, node_region: 'CN', last_seen_at: 1763800000
          }}
        ]
      }};
      navCalls.length = 0;
      await moduleDirectory();
      assert(
        navCalls.length === 1 && navCalls[0].k === 'modules',
        'evicting active plugin tab must navigate back to modules: ' + JSON.stringify(navCalls)
      );

      // Non-Telegram remote module offline renders offline hint without throwing red error
      App.core.tab = 'weather';
      App.core.hideNotice();
      await loadModule('weather');
      assert($('notice').hidden === true, 'offline loadModule must not show error toast');
      assert(
        $('weather-actions').textContent.includes('前往远程插件总线'),
        'offline weather-actions must show plugin-bus link'
      );

      // Shared renderPrivacyTable helper renders & saves privacy level
      const privHost = new MockNode('div');
      renderPrivacyTable(privHost, [{{
        key: 'g1', kind: 'group', platform: 'telegram', bot_id: 'b1',
        target_id: '-1001', override_privacy: 'default'
      }}], 'life/modules/demo/privacy');
      const privSel = walk(privHost).find(n => n.tagName === 'SELECT');
      assert(privSel && privSel.value === 'default', 'privacy select rendered');
      privSel.value = 'low';
      privSel.dispatch('change');
      await flush();
      assert(
        apiCalls.some(c => c.path === 'life/modules/demo/privacy' && c.data?.privacy === 'low'),
        'renderPrivacyTable must PUT updated privacy'
      );

      // 3. C3: systemDirectory shows state badges and sorts non-ready first (error first)
      await systemDirectory();
      const sysCards = $('system-catalog').children;
      assert(sysCards.length === 5, 'expected 5 system cards');
      assert(
        sysCards[0].dataset.systemModule === 'gcp_billing'
          && sysCards[0].dataset.systemState === 'error',
        'error system module must sort first, got ' + sysCards[0].dataset.systemModule
      );
      assert(
        sysCards[4].dataset.systemModule === 'identity'
          && sysCards[4].dataset.systemState === 'ready',
        'ready system module must sort last, got ' + sysCards[4].dataset.systemModule
      );
      const badgeCls = card => (
        walk(card).find(n => n.className.includes('pill-'))?.className || ''
      );
      assert(badgeCls(sysCards[0]).includes('pill-err'), 'error state must use pill-err');
      assert(badgeCls(sysCards[4]).includes('pill-ok'), 'ready state must use pill-ok');
      const uncfgCard = sysCards.find(c => c.dataset.systemModule === 'drive_sync');
      const disCard = sysCards.find(c => c.dataset.systemModule === 'meme_library');
      assert(badgeCls(uncfgCard).includes('pill-warn'), 'unconfigured must use pill-warn');
      assert(badgeCls(disCard).includes('pill-muted'), 'disabled must use pill-muted');

      emitOk('MODULES_FIXES_OK');
    }})().catch(err => {{
      console.error(err);
      process.exit(1);
    }});
    """

    proc = run_js_harness(harness, cwd=REPO_ROOT)
    assert proc.returncode == 0, f"Modules JS test failed:\n{proc.stderr}\n{proc.stdout}"
    assert "MODULES_FIXES_OK" in proc.stdout


def test_colab_dispatching_errors_dirty_guard_polling_and_table():
    """Verify A5 (Colab dirty guard), C1/D7 (dispatching & error codes), and C6/C7 (poll/table)."""
    find_js_engine("No local JS engine available")
    _, id_set = _assemble_ids()

    core_js = (ADMIN_DIR / "src" / "js" / "01-core.js").read_text(encoding="utf-8")
    ledger_js = (ADMIN_DIR / "src" / "js" / "02-overview-ledger.js").read_text(encoding="utf-8")
    colab_js = (ADMIN_DIR / "src" / "js" / "08b-colab.js").read_text(encoding="utf-8")

    harness = f"""
    {load_admin_dom_harness(id_set)}
    const intervals = [];
    let nextIv = 1;
    domHarness.setIntervalHandlers(
      (fn, ms) => {{
        const id = nextIv++;
        intervals.push({{ id, fn, ms, cleared: false }});
        return id;
      }},
      id => {{ const x = intervals.find(i => i.id === id); if (x) x.cleared = true; }}
    );
    const docListeners = {{}};
    document.addEventListener = (evt, fn) => {{ (docListeners[evt] ||= []).push(fn); }};
    const emitVisibility = hidden => {{
      document.hidden = hidden;
      for (const fn of docListeners.visibilitychange || []) fn();
    }};

    {core_js}
    const {{ $, markDirty }} = App.core;
    App.core.token = 'tok-colab';
    App.core.tab = 'colab-compute';
    App.core.confirmDialog = async () => true;

    const apiCalls = [];
    const colabResp = {{
      configured: true,
      source: 'default',
      config: {{ enabled: true, job_timeout_seconds: 1800, auto_terminate_orphan_minutes: 20 }},
      supported_job_types: ['rvc_cover'],
      job_types: [],
      worker: {{ reachable: true, compute_units: 12.5, active_sessions: 1, running_job_id: null }},
      today: {{ jobs_count: 2, cu_used: 0.75 }},
      warm_sessions: [],
      jobs: [
        {{
          id: 'job_disp_001',
          job_type: 'rvc_cover',
          status: 'dispatching',
          requester: 'song_studio',
          preferred_gpu: 'L4',
          fallback_gpus: ['T4', 'A100'],
          assigned_gpu: null,
          cu_used: 0,
          created_at: 1763800000,
          started_at: 1763800010,
          finished_at: null,
          payload: {{ title: '起风了', engine: 'dual' }}
        }},
        {{
          id: 'job_done_002',
          job_type: 'rvc_train',
          status: 'failed',
          requester: 'admin',
          preferred_gpu: 'H100',
          fallback_gpus: ['A100'],
          assigned_gpu: 'H100',
          cu_used: 1.2,
          created_at: 1763790000,
          started_at: 1763790010,
          finished_at: 1763790410,
          error_code: 'job_timeout',
          payload: {{ model_name: 'hakimi_v2' }}
        }}
      ]
    }};

    const pendingTasks = [];
    const origBusy = App.core.busy;
    App.core.busy = (btn, fn) => {{
      const p = origBusy(btn, fn);
      pendingTasks.push(p);
      return p;
    }};

    App.core.api = async (path, method='GET', data) => {{
      apiCalls.push({{ path, method, data }});
      if (path === 'colab' && method === 'GET') return colabResp;
      if (path === 'colab/refresh' && method === 'POST') return colabResp;
      if (path === 'colab' && method === 'PUT') {{
        return {{ ...colabResp, config: {{ ...colabResp.config, ...data }} }};
      }}
      if (path.endsWith('/cancel') && method === 'POST') return {{ status: 'cancelled' }};
      return {{}};
    }};

    {ledger_js}
    {colab_js}

    const {{
      colabErrorLabels, colabJobStatusLabels, colabJobStatusVariant,
      renderColabOverview
    }} = App.views;

    (async () => {{
      // 1. D7 & C1 labels
      assert(!('colab_daily_job_limit' in colabErrorLabels), 'stale daily job limit removed');
      assert(!('colab_daily_cu_budget' in colabErrorLabels), 'stale daily cu budget removed');
      for (const code of [
        'colab_pre_dispatch_failed', 'job_timeout', 'worker_job_lost',
        'emergency_terminated', 'drive_context_required', 'song_source_required'
      ]) {{
        assert(Boolean(colabErrorLabels[code]), 'missing colabErrorLabels entry: ' + code);
      }}
      assert(colabJobStatusLabels.dispatching === '下发中', 'dispatching label');
      assert(colabJobStatusVariant.dispatching === 'warn', 'dispatching variant');

      // 2. Initial render hydrates form, renders dispatching cancel, requester, fallback, duration
      renderColabOverview(colabResp);
      assert($('colab-job-timeout').value === 1800, 'initial timeout hydrated');
      assert($('colab-pills').textContent.includes('下发中 1'), 'dispatching in active pills');
      assert($('colab-kpi-strip').textContent.includes('下发中 1'), 'dispatching in active KPI');
      const jobsTbl = $('colab-jobs-table');
      const tblText = jobsTbl.textContent;
      assert(
        tblText.includes('学歌工坊') && tblText.includes('管理后台'),
        'requester column missing: ' + tblText
      );
      assert(tblText.includes('T4 → A100'), 'fallback_gpus missing: ' + tblText);
      assert(tblText.includes('耗时 6 分 40 秒'), 'duration from started_at missing: ' + tblText);
      assert(tblText.includes('作业执行超时已中止'), 'job_timeout label missing: ' + tblText);

      // Dispatching job has a cancel button in dedicated action column
      const cancelBtns = walk(jobsTbl).filter(
        n => n.tagName === 'BUTTON' && n.textContent === '取消'
      );
      assert(cancelBtns.length === 1, 'dispatching job must render 1 cancel button');

      // Status filter dropdown filters table locally
      $('colab-job-status-filter').value = 'failed';
      $('colab-job-status-filter').dispatch('change');
      assert(
        $('colab-jobs-table').textContent.includes('hakimi_v2')
          && !$('colab-jobs-table').textContent.includes('起风了'),
        'status filter=failed should hide dispatching job'
      );
      $('colab-job-status-filter').value = 'all';
      $('colab-job-status-filter').dispatch('change');

      // 3. A5: Dirty colab-config-form is NOT overwritten by refresh
      $('colab-job-timeout').value = '3000';
      markDirty('colab-config-form');
      renderColabOverview({{
        ...colabResp,
        config: {{ enabled: false, job_timeout_seconds: 900, auto_terminate_orphan_minutes: 15 }}
      }});
      assert($('colab-job-timeout').value === '3000', 'dirty colab form must NOT be overwritten');

      // Also respects App.core.isFormDirty hook when supplied by fe-shell
      App.core.isFormDirty = id => id === 'colab-config-form';
      renderColabOverview({{
        ...colabResp,
        config: {{ enabled: false, job_timeout_seconds: 1200, auto_terminate_orphan_minutes: 10 }}
      }});
      assert($('colab-job-timeout').value === '3000', 'App.core.isFormDirty(true) must guard form');
      App.core.isFormDirty = () => false;
      renderColabOverview({{
        ...colabResp,
        config: {{ enabled: true, job_timeout_seconds: 2100, auto_terminate_orphan_minutes: 25 }}
      }});
      assert($('colab-job-timeout').value === 2100, 'clean isFormDirty(false) allows hydration');
      delete App.core.isFormDirty;

      // 4. C6: 10s active poll starts with active job, pauses on hidden, stops on leave/terminal
      const activeIntervals = intervals.filter(i => i.ms === 10000 && !i.cleared);
      assert(activeIntervals.length === 1, 'expected one 10s active Colab poll interval');
      apiCalls.length = 0;
      activeIntervals[0].fn();
      await flush();
      assert(
        apiCalls.length === 1 && apiCalls[0].path === 'colab' && apiCalls[0].method === 'GET',
        '10s poll must GET colab'
      );

      // Hide tab -> stops interval
      emitVisibility(true);
      assert(intervals.every(i => i.cleared), 'hiding page must stop 10s Colab poll');
      // Show tab -> resumes interval
      emitVisibility(false);
      assert(
        intervals.filter(i => i.ms === 10000 && !i.cleared).length === 1,
        'unhiding on colab-compute with active job must resume 10s poll'
      );
      // Leave tab -> next tick stops interval
      App.core.tab = 'overview';
      intervals.find(i => i.ms === 10000 && !i.cleared).fn();
      assert(intervals.every(i => i.cleared), 'leaving colab-compute must stop 10s poll');

      // 5. C6: colab-refresh-jobs uses GET colab; refresh-colab uses POST colab/refresh
      App.core.tab = 'colab-compute';
      apiCalls.length = 0;
      $('colab-refresh-jobs').dispatch('click');
      await Promise.all(pendingTasks.splice(0));
      assert(
        apiCalls.length === 1 && apiCalls[0].path === 'colab' && apiCalls[0].method === 'GET',
        'colab-refresh-jobs must default to GET colab, got ' + JSON.stringify(apiCalls)
      );

      apiCalls.length = 0;
      $('refresh-colab').dispatch('click');
      await Promise.all(pendingTasks.splice(0));
      assert(
        apiCalls.length === 1
          && apiCalls[0].path === 'colab/refresh'
          && apiCalls[0].method === 'POST',
        'refresh-colab must explicitly POST colab/refresh, got ' + JSON.stringify(apiCalls)
      );

      // Terminal jobs stop polling
      renderColabOverview({{ ...colabResp, jobs: [colabResp.jobs[1]] }});
      assert(intervals.every(i => i.cleared), 'no active jobs must stop 10s poll');

      emitOk('COLAB_FIXES_OK');
    }})().catch(err => {{
      console.error(err);
      process.exit(1);
    }});
    """

    proc = run_js_harness(harness, cwd=REPO_ROOT)
    assert proc.returncode == 0, f"Colab JS test failed:\n{proc.stderr}\n{proc.stdout}"
    assert "COLAB_FIXES_OK" in proc.stdout


def test_overview_health_budget_reasons_polling_and_gcp_forms():
    """Verify A5/A9 (GCP forms & sync), C4 (health strip), C5 (budget/ledger), and C6 (poll)."""
    find_js_engine("No local JS engine available")
    _, id_set = _assemble_ids()

    core_js = (ADMIN_DIR / "src" / "js" / "01-core.js").read_text(encoding="utf-8")
    ledger_js = (ADMIN_DIR / "src" / "js" / "02-overview-ledger.js").read_text(encoding="utf-8")

    harness = f"""
    {load_admin_dom_harness(id_set)}
    const cloudFold = byId.get('overview-cloud-details');
    cloudFold.tagName = 'DETAILS';
    cloudFold.open = false;

    {core_js}
    const {{ $, markDirty }} = App.core;
    App.core.token = 'tok-ov';
    App.core.confirmDialog = async () => true;

    const pendingTasks = [];
    const origBusy = App.core.busy;
    App.core.busy = (btn, fn) => {{
      const p = origBusy(btn, fn);
      pendingTasks.push(p);
      return p;
    }};

    const apiCalls = [];
    const emptyTok = {{
      calls: 12, known_usage_calls: 12, input_tokens: 100, cached_tokens: 0,
      output_tokens: 50, thought_tokens: 0, cache_known_calls: 0, interaction_calls: 0,
      cache_hit_ratio: null, by_provider: [], by_model: [], by_thinking: []
    }};
    const baseOverview = {{
      primary_model: 'hydrogen',
      uptime_seconds: 9000,
      minute_requests: 3,
      minute_limit: 30,
      daily_limit_usd: 5,
      budget_circuit_open: false,
      metrics: [],
      pipeline: {{ gate: 1, generating: 2, image_cache_bytes: 2097152 }},
      usage: {{
        timezone: 'Asia/Shanghai',
        day_local: '2026-12-03',
        lanes: [{{ lane: 'chat', amount: 1500000, calls: 12 }}],
        categories: [
          {{ category: 'chat', amount: 1400000, calls: 10 }},
          {{ category: 'embedding', amount: 100000, calls: 2 }}
        ],
        jobs: [
          {{ status: 'pending', n: 3 }},
          {{ status: 'running', n: 1 }},
          {{ status: 'failed', n: 2 }},
          {{ status: 'done', n: 18 }}
        ],
        token_usage: {{ today: emptyTok, month: emptyTok, lifetime: emptyTok }},
        cost_estimates: {{}},
        cache_health: {{ prefix_busts_today: 0 }},
        recent_work: [],
        history: {{ since_utc: '2026-11-01' }}
      }},
      budget_status: {{
        day_local: '2026-12-03',
        month_local: '2026-12',
        daily: 1500000,
        daily_limit: 5000000,
        monthly: 12000000,
        monthly_limit: 50000000,
        user_top_daily: 500000,
        user_daily_limit: 1000000,
        sub_budgets: {{
          patrol: {{ used: 100000, limit: 1000000 }},
          memory: {{ used: 200000, limit: 1000000 }},
          proactive: {{ used: 300000, limit: 1000000 }},
          admin: {{ used: 0, limit: 1000000 }}
        }},
        hard_stop: false,
        circuit: false,
        account_balance: {{ mode: 'none' }}
      }},
      rest_hours: null,
      notebook: {{ enabled: false }}
    }};

    const sysModules = [
      {{ id: 'plugin_bus', status: {{ state: 'ready', detail: '在线 5 / 已登记 7 个插件' }} }},
      {{
        id: 'proactive_delivery',
        status: {{
          state: 'ready', detail: '在线 · 待投递 0', platform: 'onebot',
          configured: true, connected: true
        }}
      }},
      {{ id: 'event_ledger', status: {{ state: 'ready', detail: '待办 4 条 · 已到点 1 条' }} }},
      {{
        id: 'colab_compute',
        status: {{ state: 'ready', detail: '排队等待 3 项作业', queued_jobs: 3, active_jobs: 1 }}
      }}
    ];

    const gcpPayload = {{
      source: 'sqlite',
      config: {{
        bigquery_enabled: true,
        billing_project: 'proj-a',
        billing_table: 'proj-a.ds.tbl',
        bigquery_location: 'US',
        initial_credits_usd: '300.00',
        credit_grants: [],
        bigquery_sync_interval_seconds: 1800,
        enforce_credit_hard_stop: true,
        monitoring_enabled: true,
        monitoring_project: 'mon-proj-a',
        monitoring_sync_interval_seconds: 300
      }},
      credentials: {{ service_account_configured: true, service_account_source: 'shared' }},
      bigquery: {{ synced: false, initial_credits_usd: 300, credits_used_usd: 0 }},
      monitoring: {{ status: 'in_sync' }}
    }};
    const gcpEmpty = {{
      ...gcpPayload,
      config: {{ ...gcpPayload.config, bigquery_enabled: false, monitoring_enabled: false }}
    }};
    let currentGcpResp = gcpEmpty;
    let currentColabResp = {{ configured: false, worker: {{ reachable: false }}, jobs: [] }};

    App.core.api = async (path, method='GET', data) => {{
      apiCalls.push({{ path, method, data }});
      if (path === 'global/overview' || path === 'global/dashboard') return baseOverview;
      if (path === 'global/providers') {{
        return {{
          config: {{ vertex_enabled: true }},
          credentials: {{ gcp_service_account_configured: true }}
        }};
      }}
      if (path === 'system-modules') return sysModules;
      if (path === 'colab') return currentColabResp;
      if (path === 'gcp-billing' && method === 'GET') return currentGcpResp;
      if (path === 'gcp-billing' && method === 'PUT') {{
        return {{ ...gcpPayload, config: {{ ...gcpPayload.config, ...data }} }};
      }}
      if (path === 'gcp-billing/sync-bigquery' || path === 'gcp-billing/sync-monitoring') {{
        return {{
          ...gcpPayload,
          config: {{
            ...gcpPayload.config,
            billing_project: 'server-proj',
            monitoring_project: 'server-mon'
          }}
        }};
      }}
      if (path === 'account-balance') {{
        return {{
          mode: 'manual', configured: true, set_usd: '40.00',
          remaining_usd: '38.5000', manual_remaining_usd: '38.5000'
        }};
      }}
      if (path === 'budget') {{
        return {{
          source: 'env',
          config: {{
            daily_usd: 5, monthly_usd: 50, user_daily_usd: 1, patrol_daily_usd: 1,
            memory_daily_usd: 1, proactive_daily_usd: 1, admin_daily_usd: 1
          }}
        }};
      }}
      return {{}};
    }};

    {ledger_js}
    const {{
      dashboard, ledger, categoryNames, resolveBudgetStopReasons,
      renderGcpBilling
    }} = App.views;

    (async () => {{
      // 1. C6: Empty-balance fold auto-opens once, stays collapsed on lightweight polls
      assert(categoryNames.embedding === '向量嵌入', 'categoryNames.embedding missing');
      await dashboard();
      await flush();
      assert(cloudFold.open === true, 'initial empty-balance render must auto-open cloud fold');
      cloudFold.open = false;

      // Switch to active Colab for 4th lightweight poll & health assertions
      currentColabResp = {{
        configured: true,
        config: {{ enabled: true }},
        worker: {{ reachable: true, compute_units: 20 }},
        today: {{ jobs_count: 1, cu_used: 0.3 }},
        jobs: [{{ status: 'queued' }}, {{ status: 'queued' }}, {{ status: 'dispatching' }}],
        warm_sessions: []
      }};
      apiCalls.length = 0;
      for (let i = 1; i <= 3; i++) {{
        await dashboard(undefined, {{ lightweight: true }});
        assert(cloudFold.open === false, 'poll ' + i + ' must not reopen user-collapsed fold');
      }}
      assert(!apiCalls.some(c => c.path === 'colab'), 'first 3 lightweight polls skip colab');
      await dashboard(undefined, {{ lightweight: true }});
      await flush();
      assert(
        apiCalls.some(c => c.path === 'colab' && c.method === 'GET'),
        '4th lightweight poll must gently refresh GET colab'
      );
      assert(
        !apiCalls.some(c => c.path === 'colab/refresh'),
        'lightweight poll must never POST colab/refresh'
      );

      // 2. C4 & C5: Health strip KPIs, month budget, embedding lane
      const healthTxt = $('overview-health-strip').textContent;
      assert(healthTxt.includes('积压 4 / 失败 2'), 'health queue mismatch: ' + healthTxt);
      assert(healthTxt.includes('5 / 7 在线'), 'health plugins mismatch: ' + healthTxt);
      assert(healthTxt.includes('ONEBOT 在线'), 'health platform mismatch: ' + healthTxt);
      assert(healthTxt.includes('4 待办 / 1 到点'), 'health ledger mismatch: ' + healthTxt);
      assert(healthTxt.includes('2 / 20 排队'), 'health colab queue mismatch: ' + healthTxt);
      assert(
        $('budget-month').textContent.includes('$12.00 / $50.00'),
        'month budget mismatch: ' + $('budget-month').textContent
      );
      assert($('lane-stats').textContent.includes('向量嵌入'), 'embedding lane label missing');
      const chart = $('cost-slices');
      assert($('cost-total').textContent === '$1.5000', 'use category totals for the chart');
      assert(chart.children.length === 2, 'one slice per category after repeated polls');
      const firstPct = parseFloat(chart.children[0].getAttribute('stroke-dasharray'));
      const secondOffset = Number(chart.children[1].getAttribute('stroke-dashoffset'));
      assert(Math.abs(firstPct - 100 * 14 / 15) < 0.001, 'incorrect share for chat');
      assert(Math.abs(firstPct + secondOffset) < 0.001, 'second slice must start after chat');
      assert($('lane-stats').textContent.includes('93.3%'), 'text alternative for chart missing');

      // C5: Specific budget stop reasons
      const noBal = {{ mode: 'none', exhausted: false }};
      const rManual = resolveBudgetStopReasons(
        {{ budget_circuit_open: true }},
        {{ daily: 0, daily_limit: 5e6, monthly: 0, monthly_limit: 5e7 }},
        noBal
      );
      assert(rManual.includes('预扣超支熔断'), 'circuit overrun reason missing');
      const rDetail = resolveBudgetStopReasons(
        {{ budget_circuit_open: true }},
        {{
          daily: 0,
          daily_limit: 5e6,
          monthly: 0,
          monthly_limit: 5e7,
          circuit: true,
          circuit_detail: {{ reserved: 10000, amount: 20000, overrun: 10000 }}
        }},
        noBal
      );
      assert(
        rDetail.some(
          s => s.includes('预扣超支熔断') && s.includes('$0.0200') && s.includes('$0.0100')
        ),
        'circuit detail reason missing: ' + JSON.stringify(rDetail)
      );
      const rDay = resolveBudgetStopReasons(
        {{}}, {{ daily: 5e6, daily_limit: 5e6, monthly: 5e6, monthly_limit: 5e7 }}, noBal
      );
      assert(rDay.includes('达到日上限'), 'daily cap reason missing');
      const rMonth = resolveBudgetStopReasons(
        {{}}, {{ daily: 1e6, daily_limit: 5e6, monthly: 5e7, monthly_limit: 5e7 }}, noBal
      );
      assert(rMonth.includes('达到月上限'), 'monthly cap reason missing');
      const rGcp = resolveBudgetStopReasons(
        {{}},
        {{ daily: 1e6, daily_limit: 5e6, monthly: 1e6, monthly_limit: 5e7 }},
        {{ mode: 'gcp', exhausted: true, bq: {{ exhausted: true }} }}
      );
      assert(rGcp.includes('GCP 赠金耗尽'), 'gcp exhausted reason missing');

      // Hard stop re-opens fold & displays specific reasons in #budget-label
      const stoppedDash = {{
        ...baseOverview,
        budget_circuit_open: true,
        budget_status: {{
          ...baseOverview.budget_status, hard_stop: true, circuit: true, daily: 5000000
        }}
      }};
      await dashboard(stoppedDash, {{ lightweight: true }});
      assert(cloudFold.open === true, 'hard_stop must auto-open cloud details fold');
      assert(
        $('budget-label').textContent.includes('预扣超支熔断')
          && $('budget-label').textContent.includes('达到日上限'),
        'budget-label must include specific stop reasons: ' + $('budget-label').textContent
      );
      assert(
        $('overview-budget-circuit-actions').hidden === false,
        'overview circuit reset actions must become visible when circuit is open'
      );

      // 3. C5: ledger() budget-periods includes percentage & end-of-day projection
      currentGcpResp = gcpPayload;
      await ledger({{ refreshColab: false }});
      const bpTxt = $('budget-periods').textContent;
      assert(!bpTxt.includes('累计总上限'), 'must not render removed total cap');
      assert(
        bpTxt.includes('30%') && (bpTxt.includes('日末预计') || bpTxt.includes('样本积累中')),
        'budget-periods missing pct/projection: ' + bpTxt
      );

      // 4. A5 & A9: Dirty guard on BQ/Mon forms, split payloads, cloud-sync-mon refreshes balance
      renderGcpBilling(gcpPayload, {{ forceBqForm: true, forceMonForm: true }});
      $('gcp-billing-project').value = 'edited-bq-proj';
      markDirty('gcp-bq-form');
      $('gcp-mon-project').value = 'edited-mon-proj';
      markDirty('gcp-mon-form');

      // cloud-sync-bq must NOT overwrite dirty BQ or Monitoring forms
      apiCalls.length = 0;
      $('cloud-sync-bq').dispatch('click');
      await Promise.all(pendingTasks.splice(0));
      assert($('gcp-billing-project').value === 'edited-bq-proj', 'sync-bq preserves BQ form');
      assert($('gcp-mon-project').value === 'edited-mon-proj', 'sync-bq preserves Mon form');

      // cloud-sync-mon must refresh account-balance AND not overwrite dirty forms
      apiCalls.length = 0;
      $('cloud-sync-mon').dispatch('click');
      await Promise.all(pendingTasks.splice(0));
      assert(
        apiCalls.some(c => c.path === 'account-balance'),
        'cloud-sync-mon must refresh unified account-balance'
      );
      assert($('gcp-billing-project').value === 'edited-bq-proj', 'sync-mon preserves BQ form');
      assert($('gcp-mon-project').value === 'edited-mon-proj', 'sync-mon preserves Mon form');

      // Submitting Monitoring form sends ONLY monitoring_* keys & preserves dirty BQ form
      apiCalls.length = 0;
      $('gcp-mon-form').dispatch('submit');
      await Promise.all(pendingTasks.splice(0));
      const monPut = apiCalls.find(c => c.path === 'gcp-billing' && c.method === 'PUT');
      assert(monPut, 'expected PUT gcp-billing for Monitoring form');
      const monKeys = Object.keys(monPut.data).sort().join(',');
      assert(
        monKeys === 'monitoring_enabled,monitoring_project,monitoring_sync_interval_seconds',
        'Monitoring submit must only send monitoring_* keys, got: ' + monKeys
      );
      assert($('gcp-billing-project').value === 'edited-bq-proj', 'Mon save preserves BQ form');

      // Submitting BigQuery form sends ONLY BigQuery keys & preserves dirty Monitoring form
      $('gcp-mon-project').value = 'still-dirty-mon';
      markDirty('gcp-mon-form');
      apiCalls.length = 0;
      $('gcp-bq-form').dispatch('submit');
      await Promise.all(pendingTasks.splice(0));
      const bqPut = apiCalls.find(c => c.path === 'gcp-billing' && c.method === 'PUT');
      assert(bqPut, 'expected PUT gcp-billing for BigQuery form');
      assert(
        !('monitoring_enabled' in bqPut.data) && !('monitoring_project' in bqPut.data),
        'BQ submit must not send monitoring_* keys'
      );
      assert(bqPut.data.billing_project === 'edited-bq-proj', 'BQ submit sends edited project');
      assert($('gcp-mon-project').value === 'still-dirty-mon', 'BQ save preserves Mon form');

      // Free calls and no traffic are distinct. A refresh must not leave stale slices.
      const withLanes = lanes => dashboard({{
        ...baseOverview, usage: {{ ...baseOverview.usage, categories: [], lanes }}
      }}, {{ lightweight: true }});
      const many = Array.from({{ length: 8 }}, (_, i) => ({{
        lane: 'lane' + i, amount: 1 + 10000 * i, calls: i + 1
      }}));
      await withLanes(many);
      const toggle = $('toggle-lanes');
      assert(!toggle.hidden && $('lane-stats').children[6].hidden, 'collapse long breakdown');
      assert(chart.children.length === 8, 'collapsed chart includes every category');
      assert($('lane-stats').children[0].textContent.includes('lane7'), 'sort by amount');
      toggle.dispatch('click');
      await withLanes(many);
      assert(!$('lane-stats').children[7].hidden, 'poll must preserve expanded state');
      assert($('lane-stats').children[7].textContent.includes('<0.1%'), 'tiny nonzero share');
      toggle.dispatch('click');
      assert($('lane-stats').children[7].hidden, 'collapse again');
      await withLanes([{{ lane: 'chat', amount: 0, calls: 7 }}]);
      assert(toggle.hidden, 'single category does not need a toggle');
      assert(!$('cost-breakdown').hidden && $('lanes-empty').hidden, 'keep zero-cost calls');
      assert($('lane-stats').textContent.includes('7 次'), 'missing free calls');
      assert(chart.children.length === 1, 'use lanes when categories are empty');
      assert(parseFloat(chart.children[0].getAttribute('stroke-dasharray')) === 0, 'zero cost');
      await withLanes([]);
      assert($('cost-breakdown').hidden && !$('lanes-empty').hidden, 'show no-traffic state');
      assert(!chart.children.length && !$('cost-total').textContent, 'clear previous chart');

      emitOk('OVERVIEW_LEDGER_FIXES_OK');
    }})().catch(err => {{
      console.error(err);
      process.exit(1);
    }});
    """

    proc = run_js_harness(harness, cwd=REPO_ROOT)
    assert proc.returncode == 0, f"Overview/ledger JS test failed:\n{proc.stderr}\n{proc.stdout}"
    assert "OVERVIEW_LEDGER_FIXES_OK" in proc.stdout
