"""Regression tests for /admin shell, core communication, UX, Nginx, CSP, and build audits."""

from __future__ import annotations

import re
from pathlib import Path

from admin.build import FORBIDDEN_SUBSTRINGS, _IdCollector, audit_html, build_html
from admin.csp import content_security_policy
from tests.js_runtime import find_js_engine, load_admin_dom_harness, run_js_harness

REPO_ROOT = Path(__file__).resolve().parents[1]
ADMIN_DIR = REPO_ROOT / "admin"
NGINX_CONF = ADMIN_DIR / "nginx.conf"


def _relative_luminance(hex_color: str) -> float:
    r, g, b = (int(hex_color[i : i + 2], 16) / 255.0 for i in (1, 3, 5))

    def _lin(c: float) -> float:
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4

    return 0.2126 * _lin(r) + 0.7152 * _lin(g) + 0.0722 * _lin(b)


def _contrast_ratio(fg: str, bg: str) -> float:
    l1, l2 = sorted((_relative_luminance(fg), _relative_luminance(bg)), reverse=True)
    return (l1 + 0.05) / (l2 + 0.05)


def test_nginx_conf_timeouts_and_security_headers():
    conf = NGINX_CONF.read_text(encoding="utf-8")

    # Preserve Cache-Control: no-store strictly.
    assert 'add_header Cache-Control "no-store" always;' in conf

    # Server-level default timeout tightened from 900s to 60s.
    server_header = conf.split("location = /healthz", 1)[0]
    assert "proxy_read_timeout 60s;" in server_header
    assert "proxy_read_timeout 900s;" not in server_header

    # /admin page location adds COOP, CORP, and Permissions-Policy.
    admin_block = conf.split("location ~ ^/admin/?$", 1)[1].split(
        "location @engine_unavailable", 1
    )[0]
    assert 'add_header Cache-Control "no-store" always;' in admin_block
    assert 'add_header Cross-Origin-Opener-Policy "same-origin" always;' in admin_block
    assert 'add_header Cross-Origin-Resource-Policy "same-origin" always;' in admin_block
    assert (
        'add_header Permissions-Policy "camera=(), microphone=(), geolocation=()" always;'
        in admin_block
    )

    api_fallback_idx = conf.index("location /admin/api/ {")
    for loc, extra in (
        ("location = /admin/api/songs/inbox", ("client_max_body_size 100m;",)),
        ("location = /admin/api/songs/upload", ("client_max_body_size 100m;",)),
        ("location = /admin/api/songs/ref-voices", ("client_max_body_size 25m;",)),
        ("location = /admin/api/songs/learn", ()),
        ("location = /admin/api/songs/fetch-to-inbox", ()),
        ("location = /admin/api/songs/search-sources", ()),
        ("location /admin/api/sessions/", ()),
        ("location /admin/api/actions/", ()),
    ):
        m = re.search(re.escape(loc) + r"\s*\{([^}]*)\}", conf, re.S)
        assert m is not None, f"Missing long-task/upload location: {loc}"
        block = m.group(1)
        assert "proxy_read_timeout 900s;" in block, f"Missing 900s timeout in {loc}"
        for needle in extra:
            assert needle in block
        assert conf.index(loc) < api_fallback_idx, f"{loc} must precede location /admin/api/"


def test_build_audit_forbidden_substrings_csp_and_a11y_markup():
    for token in ("createContextualFragment", "DOMParser", "srcdoc", "javascript:"):
        assert token in FORBIDDEN_SUBSTRINGS

    minimal_ok = (
        "<!doctype html>\n"
        "<html><head><style>body{}</style><script>'use strict';</script></head>"
        "<body><span>v9.9.9</span><footer>v9.9.9</footer></body></html>\n"
    )
    assert audit_html(minimal_ok, version_override="9.9.9") == []

    for token in ("createContextualFragment", "DOMParser", "srcdoc", "javascript:"):
        bad = minimal_ok.replace("'use strict';", f"'use strict';/* {token} */")
        issues = audit_html(bad, version_override="9.9.9")
        assert any(token in issue for issue in issues), f"Expected audit_html to flag {token!r}"

    policy = content_security_policy(minimal_ok)
    assert "default-src 'none'" in policy
    assert "object-src 'none'" in policy
    assert "script-src 'sha256-" in policy
    assert "style-src 'sha256-" in policy

    shell_html = (ADMIN_DIR / "src" / "views" / "shell.html").read_text(encoding="utf-8")
    assert '<dialog id="session-dialog" aria-labelledby="session-title">' in shell_html
    finder_match = re.search(r'<input id="finder-query"[^>]+>', shell_html)
    assert finder_match is not None
    assert 'aria-expanded="false"' in finder_match.group(0)

    tokens_css = (ADMIN_DIR / "src" / "css" / "01-tokens.css").read_text(encoding="utf-8")
    side_label_m = re.search(r"--side-label:\s*(#[0-9a-fA-F]{6})\s*;", tokens_css)
    sidebar_m = re.search(r"--sidebar:\s*(#[0-9a-fA-F]{6})\s*;", tokens_css)
    assert side_label_m is not None and sidebar_m is not None
    ratio = _contrast_ratio(side_label_m.group(1), sidebar_m.group(1))
    assert ratio >= 4.5, f"--side-label contrast ratio {ratio:.2f} is below WCAG AA 4.5:1"


def test_core_dirty_snapshot_is_form_dirty_beforeunload_and_toast_a11y_js_runtime():
    find_js_engine("No local JS engine available for core dirty/a11y runtime test")
    collector = _IdCollector()
    collector.feed(build_html())
    core_js = (ADMIN_DIR / "src" / "js" / "01-core.js").read_text(encoding="utf-8")

    harness = f"""
    {load_admin_dom_harness(collector.ids)}
    const winListeners = {{}};
    window.addEventListener = (evt, fn) => {{ (winListeners[evt] ||= []).push(fn); }};
    function dispatchWindow(evt) {{
      let prevented = false;
      const e = {{
        returnValue: undefined,
        preventDefault() {{ prevented = true; }}
      }};
      for (const fn of winListeners[evt] || []) fn(e);
      return {{ prevented, returnValue: e.returnValue }};
    }}

    // Build a realistic form under a section.tab with input, checkbox, select, and textarea.
    const tabSec = new MockNode('section');
    tabSec.id = 'overview';
    tabSec.className = 'tab';
    byId.set('overview', tabSec);

    const form = new MockNode('form');
    form.id = 'snap-form';
    byId.set('snap-form', form);

    const txt = new MockNode('input');
    txt.id = 'snap-txt';
    txt.type = 'text';
    txt.value = 'alpha';

    const chk = new MockNode('input');
    chk.id = 'snap-chk';
    chk.type = 'checkbox';
    chk.checked = true;

    const sel = new MockNode('select');
    sel.id = 'snap-sel';
    sel.value = 'low';

    const area = new MockNode('textarea');
    area.id = 'snap-area';
    area.value = 'note';

    const row = new MockNode('div');
    row.className = 'row';
    form.append(txt, chk, sel, area, row);
    tabSec.append(form);

    {core_js}
    const {{ $, trackDirty, clearDirty, isFormDirty, notice }} = App.core;
    App.core.token = 'tok-1';
    App.core.tab = 'overview';
    trackDirty('snap-form', '快照表单');

    assert(isFormDirty('snap-form') === false, 'fresh tracked form is not dirty');
    assert(isFormDirty(form) === false, 'isFormDirty accepts DOM node');
    assert(isFormDirty('nonexistent-form-id') === false, 'missing form returns false');

    // Beforeunload does NOT trigger when clean.
    let unloadRes = dispatchWindow('beforeunload');
    assert(unloadRes.prevented === false, 'clean form must not block beforeunload');

    // Edit text -> dirty -> beforeunload blocks.
    txt.value = 'beta';
    form.dispatch('input', {{ target: txt }});
    assert(isFormDirty('snap-form') === true, 'text edit marks dirty');
    unloadRes = dispatchWindow('beforeunload');
    assert(
      unloadRes.prevented === true && unloadRes.returnValue === '',
      'dirty form while logged in must block beforeunload'
    );

    // Revert text back to baseline -> automatically clears dirty!
    txt.value = 'alpha';
    form.dispatch('input', {{ target: txt }});
    assert(isFormDirty('snap-form') === false, 'reverting text to baseline clears dirty');
    unloadRes = dispatchWindow('beforeunload');
    assert(unloadRes.prevented === false, 'reverted form must not block beforeunload');

    // Checkbox, select, textarea edit & revert.
    chk.checked = false;
    form.dispatch('change', {{ target: chk }});
    assert(isFormDirty('snap-form') === true, 'checkbox edit marks dirty');
    chk.checked = true;
    form.dispatch('change', {{ target: chk }});
    assert(isFormDirty('snap-form') === false, 'checkbox revert clears dirty');

    sel.value = 'high';
    form.dispatch('change', {{ target: sel }});
    assert(isFormDirty('snap-form') === true, 'select edit marks dirty');
    sel.value = 'low';
    form.dispatch('change', {{ target: sel }});
    assert(isFormDirty('snap-form') === false, 'select revert clears dirty');

    area.value = 'edited';
    form.dispatch('input', {{ target: area }});
    assert(isFormDirty('snap-form') === true, 'textarea edit marks dirty');
    // clearDirty captures the new baseline!
    clearDirty('snap-form');
    assert(isFormDirty('snap-form') === false, 'clearDirty resets dirty flag');
    area.value = 'note';
    form.dispatch('input', {{ target: area }});
    assert(isFormDirty('snap-form') === true, 'changing back to old pre-save value marks dirty');
    area.value = 'edited';
    form.dispatch('input', {{ target: area }});
    assert(isFormDirty('snap-form') === false, 'reverting to new baseline clears dirty');

    // Discard restores values from the last save, including write-only inputs and checkboxes.
    let discarded = 0;
    App.core.registerDiscardHandler(form, () => {{ discarded++; }});
    txt.value = 'unsaved';
    chk.checked = false;
    sel.value = 'high';
    area.value = 'discarded';
    form.dispatch('input', {{ target: area }});
    App.core.clearTabDirty('overview');
    assert(txt.value === 'alpha' && chk.checked && sel.value === 'low' && area.value === 'edited',
      'discard must restore the saved baseline without waiting for a reload');
    assert(discarded === 1 && !isFormDirty(form), 'single discard hook and clean form');
    txt.value = 'unsaved';
    form.dispatch('input', {{ target: txt }});
    assert(isFormDirty(form), 'a discarded value must never become the new baseline');

    // Logged out -> beforeunload never blocks even if dirty somehow.
    area.value = 'dirty-again';
    form.dispatch('input', {{ target: area }});
    assert(isFormDirty('snap-form') === true, 'dirty again');
    App.core.token = '';
    unloadRes = dispatchWindow('beforeunload');
    assert(unloadRes.prevented === false, 'logged-out session must not block beforeunload');

    // Error toast switches role/aria-live to alert/assertive; normal toast restores status/polite.
    notice('保存失败', true);
    assert($('notice').getAttribute('role') === 'alert', 'error toast role=alert');
    assert($('notice').getAttribute('aria-live') === 'assertive', 'error toast assertive');
    notice('保存成功', false);
    assert($('notice').getAttribute('role') === 'status', 'normal toast role=status');
    assert($('notice').getAttribute('aria-live') === 'polite', 'normal toast polite');

    emitOk('CORE_DIRTY_A11Y_OK');
    """

    proc = run_js_harness(harness, cwd=REPO_ROOT)
    assert proc.returncode == 0, f"Core dirty/a11y test failed:\n{proc.stderr}\n{proc.stdout}"
    assert "CORE_DIRTY_A11Y_OK" in proc.stdout


def test_core_api_status_first_timeout_and_401_session_lock_js_runtime():
    find_js_engine("No local JS engine available for core API/reauth runtime test")
    collector = _IdCollector()
    collector.feed(build_html())
    core_js = (ADMIN_DIR / "src" / "js" / "01-core.js").read_text(encoding="utf-8")

    harness = f"""
    {load_admin_dom_harness(collector.ids)}
    const timers = domHarness.recordTimeouts();

    const tabSec = new MockNode('section');
    tabSec.id = 'overview';
    tabSec.className = 'tab';
    byId.set('overview', tabSec);
    const form = new MockNode('form');
    form.id = 'draft-form';
    byId.set('draft-form', form);
    const input = new MockNode('input');
    input.id = 'draft-input';
    input.type = 'text';
    input.value = 'initial';
    form.append(input);
    tabSec.append(form);

    let fetchHandler = async () => ({{ ok: true, status: 200, json: async () => ({{}}) }});
    const fetchLog = [];
    globalThis.fetch = async (url, init) => {{
      fetchLog.push({{ url, init }});
      return fetchHandler(url, init);
    }};

    {core_js}
    const {{ $, api, trackDirty, isFormDirty }} = App.core;

    (async () => {{
      App.core.token = 'tok-old';
      $('login').hidden = true;
      $('app').hidden = false;
      document.body.classList.add('authenticated');
      trackDirty('draft-form', '草稿表单');
      input.value = 'unsaved-important-edit';
      form.dispatch('input', {{ target: input }});
      assert(isFormDirty('draft-form') === true, 'draft form must be dirty');

      // 1. Status-first error handling for non-JSON Nginx HTML 502/503/504 and 413.
      for (const code of [502, 503, 504]) {{
        fetchHandler = async () => ({{
          ok: false, status: code,
          json: async () => {{ throw new SyntaxError('Unexpected token <'); }}
        }});
        let errMsg = '';
        try {{ await api('budget'); }} catch (e) {{ errMsg = e.message; }}
        assert(
          errMsg === '引擎正在重启或不可用，请稍后重试',
          'HTTP ' + code + ' HTML must map cleanly, got: ' + errMsg
        );
      }}
      fetchHandler = async () => ({{
        ok: false, status: 413,
        json: async () => {{ throw new SyntaxError('Unexpected token <'); }}
      }});
      let err413 = '';
      try {{ await api('songs/upload', 'POST', {{}}); }} catch (e) {{ err413 = e.message; }}
      assert(err413 === '请求体超过上限', 'HTTP 413 HTML must map cleanly, got: ' + err413);

      // JSON detail on 503 is still preserved via hints.
      fetchHandler = async () => ({{
        ok: false, status: 503,
        json: async () => ({{ detail: 'identity_unavailable' }})
      }});
      let errHint = '';
      try {{ await api('identity'); }} catch (e) {{ errHint = e.message; }}
      assert(errHint === '统一身份服务暂未就绪。', 'JSON hint preserved on 503, got: ' + errHint);

      // 2. Client timeout: default 30000ms, custom timeout, and 0 disables timeout.
      timers.length = 0;
      let pendingResolve = null;
      fetchHandler = (url, init) => new Promise((resolve, reject) => {{
        pendingResolve = {{ resolve, reject, signal: init.signal }};
      }});
      const pDefaultTimeout = api('slow-default');
      assert(timers.length === 1 && timers[0].ms === 30000, 'default timeout must be 30000ms');
      timers[0].fn();
      assert(pendingResolve.signal.aborted === true, 'timeout must abort fetch signal');
      pendingResolve.reject(new DOMException('aborted', 'AbortError'));
      let timeoutErr = '';
      try {{ await pDefaultTimeout; }} catch (e) {{ timeoutErr = e.message; }}
      assert(timeoutErr === '请求超时，请稍后重试', 'timeout throws Chinese error: ' + timeoutErr);

      // opts.timeout = 0 disables client timer and uses passed signal directly.
      timers.length = 0;
      const extCtrl = new AbortController();
      fetchHandler = async (url, init) => {{
        assert(init.signal === extCtrl.signal, 'timeout:0 must pass signal directly');
        return {{ ok: true, status: 200, json: async () => ({{ ok: true }}) }};
      }};
      const noTimeoutRes = await api('no-timeout', 'GET', undefined, {{
        timeout: 0, signal: extCtrl.signal
      }});
      assert(noTimeoutRes.ok === true && timers.length === 0, 'timeout:0 must not set timer');

      // 3. Concurrent 401 triggers ONE password lock modal, preserves dirty form,
      //    retries invalid password, updates token, and replays BOTH requests!
      timers.length = 0;
      let modalOpenCount = 0;
      const origShowModal = $('modal-dialog').showModal.bind($('modal-dialog'));
      $('modal-dialog').showModal = () => {{ modalOpenCount++; origShowModal(); }};

      fetchLog.length = 0;
      let finishVerification;
      fetchHandler = async (url, init) => {{
        const auth = init.headers.Authorization;
        const unauth = {{
          ok: false, status: 401,
          json: async () => ({{ detail: 'authentication_required' }})
        }};
        if (url === '/admin/api/global/overview') {{
          if (auth === 'Bearer tok-new') {{
            return {{ ok: true, status: 200, json: async () => ({{ ok: true }}) }};
          }}
          await new Promise(resolve => {{ finishVerification = resolve; }});
          return unauth;
        }}
        if (auth === 'Bearer tok-new') {{
          return {{ ok: true, status: 200, json: async () => ({{ url, replayed: true }}) }};
        }}
        return unauth;
      }};

      const pA = api('budget');
      const pB = api('logs');
      await flush();

      assert(
        modalOpenCount === 1,
        'concurrent 401 must open ONLY 1 lock modal, got ' + modalOpenCount
      );
      assert($('modal-dialog').open === true, 'lock modal must be open');
      assert($('modal-input').type === 'password', 'lock modal must use password mode');
      assert(input.value === 'unsaved-important-edit', '401 lock must NOT wipe form input');
      assert(isFormDirty('draft-form') === true, '401 lock must NOT clear dirty flag');
      $('modal-dialog').dispatch('cancel');
      $('modal-close').dispatch('click');
      await flush();
      assert($('modal-dialog').open && $('modal-close').hidden && App.core.reauthPending,
        'Escape and close must keep the lock open until explicit logout or unlock');
      assert(App.core.token && isFormDirty('draft-form'), 'Escape must preserve the draft');

      // Typing a wrong password in the lock modal keeps the form intact and re-prompts with hint!
      $('modal-input').value = 'tok-wrong';
      $('modal-form').dispatch('submit');
      await flush();
      assert($('modal-dialog').open && $('modal-confirm').disabled && $('modal-input').disabled
        && !$('modal-input').value && !$('modal-cancel').disabled, 'verification stays locked');
      $('modal-dialog').dispatch('cancel');
      $('modal-form').dispatch('submit');
      assert($('modal-dialog').open
        && fetchLog.filter(c => c.url.endsWith('overview')).length === 1,
        'Escape or a second submit cannot release the lock or repeat verification');
      finishVerification();
      await flush();
      assert(modalOpenCount === 1 && $('modal-dialog').open && !$('modal-input').disabled
        && !$('modal-confirm').disabled, 'invalid password must allow retry in the same modal');
      assert($('modal-hint').textContent.includes('口令无效'), 'invalid lock password shows hint');
      assert(input.value === 'unsaved-important-edit', 'wrong reauth still preserves form');
      assert(isFormDirty('draft-form') === true, 'wrong reauth still preserves dirty state');

      // Typing the valid new password unlocks and replays BOTH requests!
      $('modal-input').value = 'tok-new';
      $('modal-form').dispatch('submit');
      const [resA, resB] = await Promise.all([pA, pB]);
      assert(App.core.token === 'tok-new', 'token updated after reauth');
      assert($('modal-input').type === 'text', 'modal-input type restored after close');
      assert(resA.replayed === true && resA.url === '/admin/api/budget', 'request A replayed');
      assert(resB.replayed === true && resB.url === '/admin/api/logs', 'request B replayed');
      assert(input.value === 'unsaved-important-edit', 'form value preserved after replay');
      assert(isFormDirty('draft-form') === true, 'dirty flag preserved after replay');

      // 4. Canceling the 401 lock modal performs logout.
      fetchHandler = async url => {{
        if (url.endsWith('overview')) {{
          await new Promise(resolve => {{ finishVerification = resolve; }});
          return {{ ok: true, status: 200 }};
        }}
        return {{ ok: false, status: 401, json: async () => ({{}}) }};
      }};
      const pCancel = api('budget');
      await flush();
      assert($('modal-dialog').open === true, 'lock modal reopened on new 401');
      $('modal-input').value = 'candidate';
      $('modal-form').dispatch('submit');
      await flush();
      $('modal-cancel').dispatch('click');
      let cancelErrName = '';
      try {{ await pCancel; }} catch (e) {{ cancelErrName = e.name; }}
      assert(cancelErrName === 'AbortError', 'cancel lock rejects cleanly with AbortError');
      assert(App.core.token === '' && !$('modal-dialog').open && !App.core.reauthPending,
        'cancel during verification logs out without waiting for the response');
      finishVerification();
      await flush();
      assert(App.core.token === '' && !$('modal-dialog').open,
        'late verification success must not restore a logged-out session');

      // 5. Unauthenticated login screen 401 does NOT clear location.hash (#songs).
      fetchHandler = async () => ({{
        ok: false, status: 401, json: async () => ({{ detail: 'authentication_required' }})
      }});
      location.hash = '#songs';
      let replaceCalls = 0;
      history.replaceState = () => {{ replaceCalls++; }};
      $('login').hidden = false;
      $('app').hidden = true;
      App.core.token = 'typo-token';
      modalOpenCount = 0;
      let loginErr = '';
      try {{ await api('global/overview'); }} catch (e) {{ loginErr = e.message; }}
      assert(loginErr.includes('口令无效'), 'login 401 returns Chinese auth error');
      assert(modalOpenCount === 0, 'login screen 401 must NOT open session lock modal');
      assert(
        location.hash === '#songs' && replaceCalls === 0,
        'login 401 must preserve #songs hash'
      );

      // 6. 403 admin_disabled while logged in still executes hard logout!
      App.core.token = 'tok-live';
      $('login').hidden = true;
      $('app').hidden = false;
      document.body.classList.add('authenticated');
      fetchHandler = async () => ({{
        ok: false, status: 403, json: async () => ({{ detail: 'admin_disabled' }})
      }});
      let err403 = '';
      try {{ await api('budget'); }} catch (e) {{ err403 = e.message; }}
      assert(err403 === '管理入口已关闭。', '403 admin_disabled message');
      assert(App.core.token === '', '403 admin_disabled must perform hard logout');

      emitOk('CORE_API_REAUTH_OK');
    }})().catch(err => {{
      const detail = String(err) + '\\n' + (err && err.stack ? err.stack : '');
      if (typeof print === 'function') print('ERR: ' + detail);
      else console.error(detail);
      if (typeof process !== 'undefined' && process.exit) process.exit(1);
      throw err;
    }});
    """

    proc = run_js_harness(harness, cwd=REPO_ROOT)
    assert proc.returncode == 0, f"Core API/reauth test failed:\n{proc.stderr}\n{proc.stdout}"
    assert "CORE_API_REAUTH_OK" in proc.stdout


def test_shell_navigation_data_action_polling_finder_and_save_bar_js_runtime():
    find_js_engine("No local JS engine available for shell/UX fixes runtime test")
    collector = _IdCollector()
    collector.feed(build_html())
    core_js = (ADMIN_DIR / "src" / "js" / "01-core.js").read_text(encoding="utf-8")
    shell_js = (ADMIN_DIR / "src" / "js" / "08c-shell.js").read_text(encoding="utf-8")
    ux_js = (ADMIN_DIR / "src" / "js" / "09-ux.js").read_text(encoding="utf-8")

    harness = f"""
    {load_admin_dom_harness(collector.ids)}
    let intervalFn = null;
    domHarness.setIntervalHandlers(
      fn => {{ intervalFn = fn; return 88; }},
      () => {{ intervalFn = null; }}
    );
    const docListeners = {{}};
    document.addEventListener = (evt, fn) => {{ (docListeners[evt] ||= []).push(fn); }};
    function dispatchDoc(evt) {{
      for (const fn of docListeners[evt] || []) fn({{ target: document }});
    }}

    // Set up tabs, a grouped section with a hidden form card, and [data-action] buttons.
    const overviewSec = new MockNode('section');
    overviewSec.id = 'overview';
    overviewSec.className = 'tab';
    byId.set('overview', overviewSec);
    const ovForm = new MockNode('form');
    ovForm.id = 'ov-form';
    const ovInput = new MockNode('input');
    ovInput.type = 'text';
    ovInput.value = 'orig';
    ovForm.append(ovInput);
    const ovDetails = new MockNode('details');
    const ovHeading = new MockNode('h2');
    ovHeading.textContent = '运行状态';
    ovDetails.append(ovHeading);
    overviewSec.append(ovForm, ovDetails);

    const ledgerSec = new MockNode('section');
    ledgerSec.id = 'ledger';
    ledgerSec.className = 'tab';
    byId.set('ledger', ledgerSec);
    const cardA = new MockNode('div');
    cardA.className = 'card';
    cardA.dataset.sectionGroup = 'cloud';
    const cardAH2 = new MockNode('h2');
    cardAH2.textContent = '云资源';
    cardA.append(cardAH2);
    const cardB = new MockNode('div');
    cardB.className = 'card';
    cardB.dataset.sectionGroup = 'budget';
    const cardBH2 = new MockNode('h2');
    cardBH2.textContent = '预算策略';
    const budgetForm = new MockNode('form');
    budgetForm.id = 'grouped-budget-form';
    byId.set('grouped-budget-form', budgetForm);
    const bInput = new MockNode('input');
    bInput.type = 'text';
    bInput.value = '10';
    const bSubmit = new MockNode('button');
    bSubmit.type = 'submit';
    bSubmit.setAttribute('type', 'submit');
    let submittedGroupedForm = false;
    budgetForm.requestSubmit = () => {{ submittedGroupedForm = true; }};
    budgetForm.append(bInput, bSubmit);
    cardB.append(cardBH2, budgetForm);
    ledgerSec.append(cardA, cardB);

    const logsSec = new MockNode('section');
    logsSec.id = 'logs';
    logsSec.className = 'tab';
    byId.set('logs', logsSec);

    const appEl = byId.get('app');
    appEl.append(overviewSec, ledgerSec, logsSec);

    // Action button with data-confirm and data-confirm-danger="1".
    const patrolBtn = new MockNode('button');
    patrolBtn.dataset.action = 'patrol';
    patrolBtn.dataset.confirm = '确认立即执行巡逻？';
    patrolBtn.dataset.confirmDanger = '1';

    const origDocQsa = document.querySelectorAll.bind(document);
    document.querySelectorAll = (sel) => {{
      if (sel === '[data-action]') return [patrolBtn];
      if (sel === '#app section.tab') return [overviewSec, ledgerSec, logsSec];
      if (sel === '#app form') return [ovForm, budgetForm];
      return origDocQsa(sel);
    }};

    const historyOps = [];
    history.pushState = (s, t, u) => {{
      historyOps.push({{ op: 'push', u }});
      location.hash = u;
    }};
    history.replaceState = (s, t, u) => {{
      historyOps.push({{ op: 'replace', u }});
      location.hash = u;
    }};

    {core_js}
    const {{ $, trackDirty, isFormDirty }} = App.core;
    const notices = [];
    const origNotice = App.core.notice;
    App.core.notice = (msg, err=false) => {{
      notices.push({{ msg, err }});
      return origNotice(msg, err);
    }};
    const confirmCalls = [];
    let nextConfirm = true;
    App.core.confirmDialog = async (msg, opts={{}}) => {{
      confirmCalls.push({{ msg, opts }});
      return nextConfirm;
    }};

    const apiCalls = [];
    let pendingAction = null;
    App.core.api = (path, method='GET', data, opts={{}}) => {{
      apiCalls.push({{ path, method, data, opts }});
      if (path === 'actions/patrol') {{
        return new Promise(resolve => {{ pendingAction = resolve; }});
      }}
      return Promise.resolve({{}});
    }};
    App.actions.fetchOverviewPayload = async () => ({{ ok: true }});
    let dashCalls = 0;
    App.views.dashboard = async () => {{ dashCalls++; }};
    let logsMode = 'ok';
    let logsCalls = 0;
    let pendingLogs = null;
    App.views.logs = () => {{
      logsCalls++;
      if (logsMode === 'pending') {{
        return new Promise(resolve => {{ pendingLogs = resolve; }});
      }}
      if (logsMode === 'failA') return Promise.reject(Error('网络抖动'));
      if (logsMode === 'failB') return Promise.reject(Error('引擎重启中'));
      return Promise.resolve();
    }};
    App.views.ledger = async () => {{}};

    {shell_js}
    {ux_js}

    // Seed sections so shell navigate/finder can exercise them cleanly.
    const makeTabBtn = (key, title) => {{
      const b = new MockNode('button');
      b.dataset.tab = key;
      b.dataset.description = title;
      const sp = new MockNode('span');
      sp.textContent = title;
      b.append(sp);
      return b;
    }};
    App.actions.sections.set('overview', {{
      workspace: 'core', title: '运行概览', button: makeTabBtn('overview', '运行概览')
    }});
    App.actions.sections.set('ledger', {{
      workspace: 'core', title: '账本与预算', button: makeTabBtn('ledger', '账本与预算')
    }});
    App.actions.sections.set('logs', {{
      workspace: 'core', title: '安全日志', button: makeTabBtn('logs', '安全日志')
    }});
    App.actions.finderEntries.push(
      {{ key: 'overview', label: '运行概览', context: '主控台' }},
      {{ key: 'logs', label: '安全日志', context: '主控台' }}
    );
    App.actions.closeNavigation = () => {{}};
    App.actions.selectTab = k => {{ App.core.tab = k; App.core.updatePageDirtyBadge(); }};

    trackDirty('ov-form', '概览测试表单');
    trackDirty('grouped-budget-form', '预算策略表单');

    (async () => {{
      // Login to start polling and populate loadedPanels('overview').
      $('token').value = 'shell-tok';
      $('login-form').dispatch('submit');
      await flush();
      assert(App.core.tab === 'overview', 'logged into overview');
      assert(typeof intervalFn === 'function', 'polling timer registered');

      // 1. A6: Same-tab navigate with heading does NOT reload or prompt even when dirty!
      ovInput.value = 'modified';
      ovForm.dispatch('input', {{ target: ovInput }});
      assert(isFormDirty('ov-form') === true, 'ov-form dirty');
      const dashBeforeHeading = dashCalls;
      confirmCalls.length = 0;
      await App.actions.navigate('overview', {{ heading: ovHeading }});
      assert(dashCalls === dashBeforeHeading, 'same-tab heading jump must NOT reload tab');
      assert(confirmCalls.length === 0, 'same-tab heading jump must NOT prompt discard');
      assert(ovDetails.open === true, 'same-tab heading jump opens enclosing details');
      assert(
        ovHeading._focused === true && ovHeading._scrolled === true,
        'heading focused & scrolled'
      );

      // 2. A6: Same-tab navigate WITHOUT heading prompts when dirty; cancel aborts reload!
      nextConfirm = false;
      await App.actions.navigate('overview');
      assert(confirmCalls.length === 1, 'same-tab reload when dirty must prompt');
      assert(dashCalls === dashBeforeHeading, 'canceled same-tab reload must NOT refresh');
      assert(isFormDirty('ov-form') === true, 'canceled same-tab reload keeps dirty state');
      assert(ovInput.value === 'modified', 'cancel must keep edits');

      // 3. popstate/fromHash cancel uses pushState (NOT replaceState) so history is preserved!
      historyOps.length = 0;
      location.hash = '#logs';
      nextConfirm = false;
      await App.actions.navigate('logs', {{ fromHash: true }});
      assert(App.core.tab === 'overview', 'canceled fromHash stays on overview');
      assert(
        historyOps.some(h => h.op === 'push' && h.u === '#overview'),
        'canceled fromHash must restore hash via pushState: ' + JSON.stringify(historyOps)
      );
      assert(
        !historyOps.some(h => h.op === 'replace'),
        'canceled fromHash must NEVER overwrite history with replaceState'
      );

      // Confirm discard allows switching to ledger.
      nextConfirm = true;
      await App.actions.navigate('ledger');
      assert(App.core.tab === 'ledger', 'switched to ledger');
      assert(isFormDirty('ov-form') === false, 'confirmed switch cleared ov-form dirty');
      assert(ovInput.value !== 'modified', 'confirmed switch must restore the previous tab');

      // 4. 09-ux.js save bar reveals hidden grouped section before submitting!
      assert(cardB.classList.contains('section-off') === true, 'budget group initially hidden');
      bInput.value = '99';
      budgetForm.dispatch('input', {{ target: bInput }});
      assert(isFormDirty('grouped-budget-form') === true, 'grouped budget form dirty');
      assert($('save-bar').hidden === false, 'save bar visible');
      const saveBtn = walk($('save-bar-actions')).find(
        n => n.tagName === 'BUTTON' && n.textContent.includes('保存')
      );
      assert(Boolean(saveBtn), 'save button rendered in save-bar');
      saveBtn.dispatch('click');
      assert(
        cardB.classList.contains('section-off') === false,
        'save bar revealed hidden section group'
      );
      assert(submittedGroupedForm === true, 'save bar triggered form requestSubmit');

      // 5. data-action supports data-confirm & data-confirm-danger, and guards tab refresh!
      App.core.clearTabDirty('ledger');
      confirmCalls.length = 0;
      apiCalls.length = 0;
      nextConfirm = false;
      patrolBtn.dispatch('click');
      await flush();
      assert(
        confirmCalls.length === 1 && confirmCalls[0].opts.danger === true,
        'data-confirm danger passed'
      );
      assert(apiCalls.length === 0, 'canceling data-confirm aborts POST');

      // Confirm action, then navigate away before POST completes -> must NOT refresh new tab!
      nextConfirm = true;
      patrolBtn.dispatch('click');
      await flush();
      assert(
        apiCalls.length === 1 && apiCalls[0].path === 'actions/patrol',
        'POST actions/patrol sent'
      );
      assert(apiCalls[0].opts.timeout === 0, 'data-action POST disables 30s client timeout');
      let refreshCount = 0;
      const origRefreshTab = App.actions.refreshTab;
      App.actions.refreshTab = async (k) => {{ refreshCount++; return origRefreshTab(k); }};
      App.core.tab = 'logs';
      pendingAction({{ status: 'ok' }});
      await flush();
      assert(refreshCount === 0, 'switching tab mid-action must NOT refresh new tab');

      // Stay on same tab -> refreshes captured tab!
      patrolBtn.dispatch('click');
      await flush();
      pendingAction({{ status: 'ok' }});
      await flush();
      assert(refreshCount === 1, 'staying on same tab refreshes tab after data-action');
      App.actions.refreshTab = origRefreshTab;

      // 6. Polling: skips panelLoads, backs off exponentially, dedupes errors,
      //    and refreshes immediately on visibilitychange!
      logsMode = 'pending';
      logsCalls = 0;
      App.core.tab = 'overview';
      const pNavLogs = App.actions.navigate('logs');
      assert(logsCalls === 1, 'navigate started logs load');
      intervalFn();
      assert(logsCalls === 1, 'poll must skip tab currently in panelLoads');
      pendingLogs();
      await pNavLogs;

      // Failure 1 -> backoff 30s (skips 1 tick), toast shown once.
      logsMode = 'failA';
      logsCalls = 0;
      notices.length = 0;
      intervalFn();
      await flush();
      assert(logsCalls === 1, 'poll fail #1 ran');
      assert(notices.filter(n => n.err).length === 1, 'fail #1 showed 1 error toast');

      intervalFn(); // skipped (15s)
      await flush();
      assert(logsCalls === 1, 'backoff 30s must skip 1 tick');

      // Runs at 30s -> fail #2 -> backoff 60s (skips 3 ticks), SAME error deduplicated!
      intervalFn();
      await flush();
      assert(logsCalls === 2, 'poll fail #2 ran after 30s');
      assert(notices.filter(n => n.err).length === 1, 'identical poll error must be deduplicated');

      intervalFn(); intervalFn(); intervalFn(); // 3 skipped ticks
      await flush();
      assert(logsCalls === 2, 'backoff 60s must skip 3 ticks');

      // Failure 3 with DIFFERENT error message -> shows new toast!
      logsMode = 'failB';
      intervalFn();
      await flush();
      assert(logsCalls === 3, 'poll fail #3 ran after 60s');
      assert(notices.filter(n => n.err).length === 2, 'distinct poll error shows new toast');

      // Visibilitychange back to visible triggers immediate refresh regardless of skip ticks!
      logsMode = 'ok';
      document.hidden = true;
      dispatchDoc('visibilitychange');
      await flush();
      assert(logsCalls === 3, 'hidden visibilitychange does not poll');
      document.hidden = false;
      dispatchDoc('visibilitychange');
      await flush();
      assert(logsCalls === 4, 'visible visibilitychange triggers immediate refresh');

      // Success reset backoff so next tick runs immediately.
      intervalFn();
      await flush();
      assert(logsCalls === 5, 'backoff reset after successful refresh');

      // 7. Finder aria-expanded updates dynamically with match count and close!
      App.actions.openFinder();
      assert(
        $('finder-query').getAttribute('aria-expanded') === 'true',
        'finder expanded with matches'
      );
      $('finder-query').value = 'zzz-no-match-anywhere';
      $('finder-query').dispatch('input');
      assert(
        $('finder-query').getAttribute('aria-expanded') === 'false',
        'finder collapsed on 0 matches'
      );
      $('finder-query').value = '日志';
      $('finder-query').dispatch('input');
      assert(
        $('finder-query').getAttribute('aria-expanded') === 'true',
        'finder expanded again on match'
      );
      $('module-finder').close();
      $('module-finder').dispatch('close');
      assert(
        $('finder-query').getAttribute('aria-expanded') === 'false',
        'finder collapsed on close'
      );

      emitOk('SHELL_UX_FIXES_OK');
    }})().catch(err => {{
      const detail = String(err) + '\\n' + (err && err.stack ? err.stack : '');
      if (typeof print === 'function') print('ERR: ' + detail);
      else console.error(detail);
      if (typeof process !== 'undefined' && process.exit) process.exit(1);
      throw err;
    }});
    """

    proc = run_js_harness(harness, cwd=REPO_ROOT)
    assert proc.returncode == 0, f"Shell/UX fixes test failed:\n{proc.stderr}\n{proc.stdout}"
    assert "SHELL_UX_FIXES_OK" in proc.stdout
