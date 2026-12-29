"""Regression tests for /admin routing, reply, admission, memory, and life-companion fixes."""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

from tests.js_runtime import find_js_engine, load_admin_dom_harness, run_js_harness

REPO_ROOT = Path(__file__).resolve().parents[1]
ADMIN_DIR = REPO_ROOT / "admin"
SRC_DIR = ADMIN_DIR / "src"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_build_mod = _load_module("admin_build_routing_life_test", ADMIN_DIR / "build.py")
_csp_mod = _load_module("admin_csp_routing_life_test", ADMIN_DIR / "csp.py")
build_html = _build_mod.build_html
audit_html = _build_mod.audit_html
_IdCollector = _build_mod._IdCollector
content_security_policy = _csp_mod.content_security_policy


def _all_static_ids() -> list[str]:
    html = build_html()
    assert audit_html(html) == []
    collector = _IdCollector()
    collector.feed(html)
    return sorted(set(collector.ids))


def test_routing_memory_life_markup_and_in_memory_audit() -> None:
    """In-memory assembly passes build.py + CSP audits and satisfies updated view contracts."""
    html = build_html()
    assert audit_html(html) == []
    policy = content_security_policy(html)
    assert "script-src 'sha256-" in policy
    assert "style-src 'sha256-" in policy

    panels = dict(re.findall(r'<section id="([^"]+)" class="tab"[^>]*>(.*?)</section>', html, re.S))

    # memory.html: hardcoded old thresholds removed, legacy fold and 8 inputs preserved.
    memory_html = panels["memory"]
    assert "14000" not in memory_html
    assert "96KB" not in memory_html
    assert 'id="memory-fold-legacy" class="panel-fold"' in memory_html
    for elem_id in (
        "compression-high-tokens",
        "group-messages",
        "group-chars",
        "group-keep",
        "group-min_chars",
        "group-max_messages",
        "private-messages",
        "private-chars",
        "private-keep",
    ):
        assert f'id="{elem_id}"' in memory_html

    # life.html: decoupled owner/group daily caps and resonance toggle exposed inside rhythm form.
    life_html = panels["life"]
    rhythm_form = re.search(r'<form id="life-config-form"[^>]*>(.*?)</form>', life_html, re.S)
    assert rhythm_form is not None
    for elem_id in (
        "life-max-daily",
        "life-max-owner-daily",
        "life-max-group-daily",
        "life-resonance-enabled",
    ):
        assert f'id="{elem_id}"' in rhythm_form.group(1)

    # routing.html: private audit excerpt mask note present and existing IDs intact.
    assert "私聊摘录默认遮罩" in panels["filter"]
    assert 'id="reset-filter"' in panels["filter"]
    assert 'id="sim-text"' in panels["sandbox"]

    # Security audit on owned source files (including new forbidden tokens).
    forbidden_tokens = (
        "innerHTML",
        "insertAdjacentHTML",
        "outerHTML",
        "document.write",
        "createContextualFragment",
        "DOMParser",
        "srcdoc",
        "javascript:",
    )
    for rel in (
        "js/03-routing-reply.js",
        "js/04-admission-memory.js",
        "js/05-life-companion.js",
        "views/routing.html",
        "views/memory.html",
        "views/life.html",
    ):
        src = (SRC_DIR / rel).read_text(encoding="utf-8")
        for token in forbidden_tokens:
            assert token not in src, f"Forbidden token {token!r} found in {rel}"


def test_routing_reply_fixes_runtime() -> None:
    """Verify A5 reply-settings isolation, D9 serial filter/bot save, and D10 sandbox/audit."""
    find_js_engine("No local JS engine available for routing/reply runtime tests")
    all_ids = _all_static_ids()
    core_js = (SRC_DIR / "js" / "01-core.js").read_text(encoding="utf-8")
    routing_js = (SRC_DIR / "js" / "03-routing-reply.js").read_text(encoding="utf-8")

    harness = f"""
    {load_admin_dom_harness(all_ids)}
    byId.get('app').append(byId.get('debounce-fields'), byId.get('rate-limits-fields'));
    domHarness.setClosestFallback((node, sel) => {{
      if (sel !== 'section.tab') return null;
      if (node.id && node.id.startsWith('prov-')) return {{ id: 'api-routing' }};
      if (node.id === 'filter-policy') return {{ id: 'filter' }};
      return {{ id: 'reply-settings' }};
    }});
    {core_js}
    const {{ $, markDirty }} = App.core;
    assert(typeof App.core.isFormDirty === 'function', 'App.core.isFormDirty missing');
    App.core.token = 'routing-test-token';
    const creds = $('prov-cred-form');
    const policy = $('prov-policy-form'), tokens = $('prov-decision-tokens');
    tokens.tagName = 'INPUT';
    tokens.type = 'number';
    policy.append(tokens);
    for (const id of ['prov-free-key', 'prov-vertex-key', 'prov-clear-free']) {{
      const field = $(id);
      field.tagName = 'INPUT';
      field.type = id === 'prov-clear-free' ? 'checkbox' : 'password';
      creds.append(field);
    }}

    const pendingTasks = [];
    const origBusy = App.core.busy;
    App.core.busy = (btn, fn) => {{
      const p = origBusy(btn, fn);
      pendingTasks.push(p);
      return p;
    }};

    const confirmCalls = [];
    let nextConfirm = true;
    App.core.confirmDialog = async (msg, opts) => {{
      confirmCalls.push({{ msg, opts }});
      return nextConfirm;
    }};

    const apiCalls = [];
    let failRateLimits = false;
    let failFilterPut = false;
    let failBotPut = false;
    let failSandbox = false;
    let auditRows = [];
    App.core.api = async (path, method='GET', data) => {{
      apiCalls.push({{ path, method, data }});
      if (path === 'debounce' && (method === 'GET' || method === 'PUT')) {{
        return {{
          source: 'sqlite',
          config: {{
            group_debounce_seconds: data?.group_debounce_seconds ?? 1.5,
            mention_debounce_seconds: data?.mention_debounce_seconds ?? 0.5,
            ordinary_incomplete_seconds: data?.ordinary_incomplete_seconds ?? 3,
            mention_incomplete_seconds: data?.mention_incomplete_seconds ?? 1.5,
            group_debounce_max_seconds: data?.group_debounce_max_seconds ?? 8
          }}
        }};
      }}
      if (path === 'rate-limits' && method === 'GET') {{
        if (failRateLimits) throw Error('rate_limits_503');
        return {{
          source: 'env',
          config: {{
            user_requests_per_minute: 10, global_requests_per_minute: 60,
            queue_capacity: 100, send_delay_min: 0.2, send_delay_max: 1.0
          }}
        }};
      }}
      if (path === 'image-limits' && method === 'GET') {{
        return {{
          source: 'env',
          config: {{
            image_max_bytes: 5242880, image_max_pixels: 12000000,
            image_standard_max_edge: 1600, image_tall_max_edge: 2560
          }}
        }};
      }}
      if (path === 'content-tools' && method === 'GET') {{
        return {{
          source: 'env',
          config: {{
            file_read_enabled: true, file_max_bytes: 65536,
            file_daily_limit_per_user: 10, text_card_mode: 'rich_auto'
          }}
        }};
      }}
      if (path === 'web-search' && (method === 'GET' || method === 'PUT')) {{
        return {{
          source: 'admin',
          config: {{
            enabled: data?.enabled ?? true,
            daily_limit: data?.daily_limit ?? 20,
            monthly_google_limit: data?.monthly_google_limit ?? 5000
          }},
          today: {{ attempts: 1 }},
          monthly: {{
            google_queries: 3, google_limit: 5000,
            deepseek_attempts: 0, active_provider: 'google'
          }},
          deepseek: {{
            api_key_configured: false, source: 'env',
            base_url: 'https://api.deepseek.com', model: 'deepseek-flash'
          }}
        }};
      }}
      if (path === 'global/providers/credentials' && method === 'POST') {{
        return {{
          source: 'sqlite',
          config: {{ decision_context_tokens: 2500, vertex_enabled: false }},
          credentials: {{
            gemini_paid_configured: true,
            gemini_free_configured: true,
            gemini_free_source: 'sqlite'
          }}
        }};
      }}
      if (path === 'filter' && method === 'GET') {{
        return {{
          source: 'admin',
          config: {{
            injection_threshold: 0.78, unsafe_threshold: 0.80, reply_threshold: 0.42,
            owner_injection_threshold: 0.90, owner_unsafe_threshold: 0.90
          }},
          bot_reply_threshold: 0.85,
          source_thresholds: {{ injection: 0.78, unsafe: 0.80 }}
        }};
      }}
      if (path === 'filter' && method === 'PUT') {{
        if (failFilterPut) throw Error('filter_put_err');
        return {{ status: 'saved' }};
      }}
      if (path === 'filter' && method === 'DELETE') {{
        return {{ status: 'reset' }};
      }}
      if (path === 'bots/thresholds' && method === 'PUT') {{
        if (failBotPut) throw Error('bot_put_err');
        return {{ status: 'saved' }};
      }}
      if (path === 'decision-audit' && method === 'GET') return auditRows;
      if (path === 'sandbox' && method === 'POST') {{
        if (failSandbox) throw Error('sandbox_busy');
        return {{
          decisions: {{ final_result: 'chat', reason: 'explicit_request', answers: {{}} }},
          preview: {{
            persona: 'OWNER', model: 'hydrogen',
            thinking_level: 'medium', text: 'ok'
          }},
          group_policy: 'at_only'
        }};
      }}
      return {{}};
    }};

    {routing_js}

    (async () => {{
      const {{ replySettings, filters, decisionAudit }} = App.views;

      // 1. Promise.allSettled degrades per-card without disabling working cards.
      failRateLimits = true;
      await replySettings();
      assert($('save-debounce').disabled === false, 'debounce enabled on partial fail');
      assert($('save-image-limits').disabled === false, 'image save enabled');
      assert($('save-search').disabled === false, 'search save enabled');
      assert($('rate-limits-source').textContent.includes('加载失败'), 'rate-limits fail shown');
      assert($('notice-text').textContent.includes('请求限流'), 'partial fail notice shown');

      // 2. Saving debounce card must NOT overwrite dirty image-limits-form.
      failRateLimits = false;
      await replySettings({{ force: true }});
      $('img-max-mib').value = '12';
      markDirty('image-limits-form');
      $('deepseek-model').value = 'deepseek-custom';
      markDirty('deepseek-form');

      apiCalls.length = 0;
      $('debounce-form').dispatch('submit');
      await Promise.all(pendingTasks.splice(0));
      assert(
        apiCalls.length === 1
          && apiCalls[0].path === 'debounce'
          && apiCalls[0].method === 'PUT',
        'only debounce PUT: ' + JSON.stringify(apiCalls)
      );
      assert($('img-max-mib').value === '12', 'dirty image-limits preserved');
      assert(App.core.isFormDirty('image-limits-form') === true, 'image-limits stays dirty');
      assert($('deepseek-model').value === 'deepseek-custom', 'dirty deepseek preserved');

      // Saving search-form must NOT overwrite dirty deepseek-form.
      $('search-limit').value = '30';
      $('search-monthly-limit').value = '4000';
      $('search-form').dispatch('submit');
      await Promise.all(pendingTasks.splice(0));
      assert($('deepseek-model').value === 'deepseek-custom', 'deepseek kept on search save');
      assert(App.core.isFormDirty('deepseek-form') === true, 'deepseek stays dirty');

      // Whole-page replySettings() without force skips dirty forms.
      await replySettings();
      assert($('img-max-mib').value === '12', 'replySettings() skips dirty image-limits');
      assert(App.core.isFormDirty('image-limits-form') === true, 'keeps dirty flag');

      // Editing only the token cap on a blank form would disable Vertex and both fallbacks.
      const initialApi = App.core.api;
      const routingControls = [tokens, $('prov-save-policy'), $('prov-reset-policy')];
      App.core.api = () => Promise.reject(Error('HTTP 503'));
      $('refresh-providers').dispatch('click');
      await Promise.all(pendingTasks.splice(0));
      assert(routingControls.every(c => c.disabled) && !$('refresh-providers').disabled,
        'first read failure must leave the routing form locked and offer retry');
      App.core.api = () => Promise.resolve({{config: {{
        decision_context_tokens: 2500, vertex_enabled: true, vertex_project: 'original'
      }}}});
      $('refresh-providers').dispatch('click');
      await Promise.all(pendingTasks.splice(0));
      assert(routingControls.every(c => !c.disabled) && $('prov-vertex-enabled').checked
        && $('prov-vertex-project').value === 'original', 'retry must load the saved policy');
      App.core.api = initialApi;

      // Saving credentials preserves dirty prov-policy-form.
      $('prov-decision-tokens').value = '3100';
      markDirty('prov-policy-form');
      $('prov-free-key').value = 'AIzaTestKey123456';
      $('prov-cred-form').dispatch('submit');
      await Promise.all(pendingTasks.splice(0));
      assert($('prov-decision-tokens').value === '3100', 'cred save keeps dirty policy');
      assert(App.core.isFormDirty('prov-policy-form') === true, 'policy stays dirty');

      // Write-only secrets are absent from the reload response. Discard must remove them locally.
      $('prov-free-key').value = 'discard-this';
      $('prov-clear-free').checked = true;
      $('prov-clear-free').dispatch('change');
      creds.dispatch('input', {{target: $('prov-free-key')}});
      assert($('prov-save-creds').className === 'danger', 'deletion warning must be visible');
      $('refresh-providers').dispatch('click');
      await Promise.all(pendingTasks.splice(0));
      assert(!$('prov-free-key').value && !$('prov-clear-free').checked
        && $('prov-save-creds').className === 'primary' && !App.core.isFormDirty(creds),
        'confirmed discard clears the key, deletion intent and warning');
      $('prov-vertex-key').value = 'keep-this';
      apiCalls.length = 0;
      creds.dispatch('submit');
      await Promise.all(pendingTasks.splice(0));
      const sent = apiCalls.find(c => c.path === 'global/providers/credentials')?.data;
      assert(sent?.vertex_api_key === 'keep-this' && sent.gemini_free_api_key === ''
        && !sent.clear_gemini_free_api_key, 'later credential save must omit discarded changes');

      // A successful write only clears submitted fields. Secrets never become a discard baseline.
      $('prov-free-key').value = 'first';
      $('prov-vertex-key').value = 'submitted';
      creds.dispatch('input', {{target: $('prov-free-key')}});
      creds.dispatch('submit');
      $('prov-free-key').value = 'replacement';
      creds.dispatch('input', {{target: $('prov-free-key')}});
      await Promise.all(pendingTasks.splice(0));
      assert($('prov-free-key').value === 'replacement' && !$('prov-vertex-key').value
        && App.core.isFormDirty(creds), 'a new in-flight key must survive credential save');
      App.core.clearTabDirty('api-routing');
      assert(!$('prov-free-key').value && !$('prov-vertex-key').value
        && !App.core.isFormDirty(creds),
        'discard must not restore the submitted credentials');

      // A refresh started before a successful PUT cannot roll back a clean form or its cache.
      const originalApi = App.core.api;
      let releaseProviders, savedPolicy;
      App.core.api = (path, method='GET', data) => {{
        if (path !== 'global/providers') return originalApi(path, method, data);
        if (method === 'GET') return new Promise(resolve => {{
          releaseProviders = () => resolve({{config: {{decision_context_tokens: 2500}}}});
        }});
        savedPolicy = data;
        return Promise.resolve({{config: data}});
      }};
      const refresh = App.views.providers();
      tokens.value = '3100';
      policy.dispatch('input', {{target: tokens}});
      policy.dispatch('submit');
      await Promise.all(pendingTasks.splice(0));
      releaseProviders();
      await refresh;
      assert(Number(tokens.value) === 3100 && !App.core.isFormDirty(policy)
        && App.views.cachedProvidersOverview.config.decision_context_tokens === 3100,
        'late provider GET must not replace a newer policy');
      $('prov-vertex-project').value = 'another-project';
      policy.dispatch('submit');
      await Promise.all(pendingTasks.splice(0));
      assert(savedPolicy.decision_context_tokens === 3100, 'second PUT must keep the saved limit');

      // A successful clear must remain visible if a concurrent policy write
      // returned older credential flags and the final refresh is unavailable.
      let finishClear;
      App.core.api = (path, method='GET', data) => {{
        if (method === 'GET') return Promise.reject(Error('HTTP 503'));
        if (method === 'PUT') return Promise.resolve({{
          config:data, credentials:{{gemini_free_configured:true,gemini_free_source:'sqlite'}}
        }});
        assert(data.clear_gemini_free_api_key, 'clear request missing');
        return new Promise(resolve => {{finishClear = () => resolve({{
          config:{{decision_context_tokens:2700}}, credentials:{{gemini_free_configured:false}}
        }});}});
      }};
      $('prov-clear-free').checked = true;
      $('prov-clear-free').dispatch('change');
      creds.dispatch('submit');
      const clearing = pendingTasks.shift();
      await flush();
      tokens.value = '3150';
      policy.dispatch('input', {{target:tokens}});
      policy.dispatch('submit');
      await Promise.all(pendingTasks.splice(0));
      finishClear();
      await clearing;
      assert(Number(tokens.value) === 3150 && !$('prov-clear-free').checked
        && App.views.cachedProvidersOverview.credentials.gemini_free_configured === false
        && $('prov-cred-pills').textContent.includes('Free Tier Gemini · 未配置')
        && $('notice-text').textContent.includes('凭据')
        && $('notice-text').textContent.includes('刷新'),
        'failed refresh after credential clear must preserve both confirmed writes');

      // A second client changed the policy. Both refresh and the credential POST see the update.
      let remoteTokens = 3300, finishRead;
      App.core.api = (path, method='GET', data) => {{
        if (method === 'PUT') remoteTokens = data.decision_context_tokens;
        const result = {{config: {{decision_context_tokens: remoteTokens}}, credentials: {{}}}};
        if (method === 'GET' && !finishRead) return new Promise(resolve => {{
          finishRead = () => resolve(result);
        }});
        return Promise.resolve(result);
      }};
      const read = App.views.providers();
      $('prov-free-key').value = 'test-value';
      creds.dispatch('input', {{target: $('prov-free-key')}});
      creds.dispatch('submit');
      await Promise.all(pendingTasks.splice(0));
      finishRead();
      await read;
      assert(Number(tokens.value) === 3300 && !App.core.isFormDirty(policy),
        'credential save must not discard the refreshed server policy');
      $('prov-vertex-project').value = 'new-project';
      policy.dispatch('submit');
      await Promise.all(pendingTasks.splice(0));
      assert(remoteTokens === 3300, 'later project edit must not roll back a refreshed policy');

      // Each endpoint returns an entire snapshot. Delay one successful response at a time.
      for (const credentialsFirst of [true, false]) {{
        let finish, savedTokens = 3100, free = !credentialsFirst;
        App.core.api = (path, method='GET', data) => {{
          const credential = path === 'global/providers/credentials';
          if (credential) free = credentialsFirst;
          else if (method === 'PUT') savedTokens = data.decision_context_tokens;
          const snapshot = {{
            config: {{decision_context_tokens: savedTokens}},
            credentials: {{gemini_free_configured: free}}
          }};
          if (credential !== credentialsFirst || finish) return Promise.resolve(snapshot);
          return new Promise(resolve => {{ finish = () => resolve(snapshot); }});
        }};
        $('prov-free-key').value = 'test-value';
        creds.dispatch('input', {{target: $('prov-free-key')}});
        tokens.value = credentialsFirst ? '3150' : '3200';
        policy.dispatch('input', {{target: tokens}});
        const first = credentialsFirst ? creds : policy;
        const second = credentialsFirst ? policy : creds;
        first.dispatch('submit');
        const pendingFirst = pendingTasks.shift();
        second.dispatch('submit');
        await Promise.all(pendingTasks.splice(0));
        assert($(credentialsFirst ? 'prov-save-creds' : 'prov-save-policy').disabled,
          'render must not re-enable a pending submit button');
        assert($('prov-reset-policy').disabled === !credentialsFirst,
          'only an in-flight policy save should block policy reset');
        finish();
        await pendingFirst;
        const current = App.views.cachedProvidersOverview;
        assert(Number(tokens.value) === savedTokens
          && current.config.decision_context_tokens === savedTokens
          && current.credentials.gemini_free_configured === free,
          'late write must preserve both the policy and credential status');
        const limit = savedTokens;
        $('prov-vertex-project').value = 'project-' + limit;
        policy.dispatch('submit');
        await Promise.all(pendingTasks.splice(0));
        assert(savedTokens === limit, 'subsequent PUT must not undo the limit');
      }}
      let releaseReset;
      App.core.api = (path, method='GET') => {{
        const snapshot = {{config: {{decision_context_tokens: 2000}}, credentials: {{}}}};
        if (method !== 'DELETE') return Promise.resolve(snapshot);
        return new Promise(resolve => {{ releaseReset = () => resolve(snapshot); }});
      }};
      tokens.value = '2800';
      policy.dispatch('input', {{target: tokens}});
      $('prov-reset-policy').dispatch('click');
      const reset = pendingTasks.shift();
      await flush();
      assert($('prov-save-policy').disabled && !$('prov-save-creds').disabled,
        'reset must block resubmitting the old policy but allow credential saves');
      $('prov-free-key').value = 'another-value';
      creds.dispatch('submit');
      await Promise.all(pendingTasks.splice(0));
      assert($('prov-save-policy').disabled, 'credential update must not unlock a pending reset');
      releaseReset();
      await reset;
      assert(!$('prov-save-policy').disabled && Number(tokens.value) === 2000
        && !App.core.isFormDirty(policy), 'reset unlocks the restored policy');
      // The credential POST finishes while the reset response is delayed. Its follow-up GET fails.
      const resetApi = App.core.api;
      App.core.api = (path, method='GET', data) => {{
        if (method === 'GET') return Promise.reject(Error('HTTP 503'));
        if (method === 'PUT') savedPolicy = data;
        return resetApi(path, method);
      }};
      tokens.value = '2950';
      policy.dispatch('input', {{target: tokens}});
      $('prov-reset-policy').dispatch('click');
      const pendingReset = pendingTasks.shift();
      await flush();
      $('prov-free-key').value = 'changed';
      creds.dispatch('submit');
      await Promise.all(pendingTasks.splice(0));
      releaseReset();
      await pendingReset;
      assert(Number(tokens.value) === 2000 && !App.core.isFormDirty(policy)
        && !$('prov-save-policy').disabled, 'a failed GET must not resurrect pre-reset values');
      $('prov-vertex-project').value = 'only-project';
      policy.dispatch('submit');
      await Promise.all(pendingTasks.splice(0));
      assert(savedPolicy.decision_context_tokens === 2000,
        'project edit keeps the reset token cap');
      App.core.api = originalApi;

      // 3. D9: Serial filter + bot threshold save with clear error attribution.
      await filters({{ force: true }});
      apiCalls.length = 0;
      failFilterPut = true;
      $('filter-policy').dispatch('submit');
      await Promise.all(pendingTasks.splice(0));
      assert(
        apiCalls.some(c => c.path === 'filter' && c.method === 'PUT')
          && !apiCalls.some(c => c.path === 'bots/thresholds'),
        'bot threshold must NOT be sent when filter PUT fails'
      );
      assert(
        $('notice-text').textContent.includes('来信阈值保存失败'),
        'must identify filter failure'
      );

      apiCalls.length = 0;
      failFilterPut = false;
      failBotPut = true;
      $('filter-bot-reply').value = '0.92';
      $('filter-policy').dispatch('submit');
      await Promise.all(pendingTasks.splice(0));
      const putPaths = apiCalls.filter(c => c.method === 'PUT').map(c => c.path);
      assert(
        JSON.stringify(putPaths) === JSON.stringify(['filter', 'bots/thresholds']),
        'must run filter PUT before bots/thresholds PUT: ' + JSON.stringify(putPaths)
      );
      assert(
        $('notice-text').textContent.includes('来信阈值已保存，但外部 Bot 回复门槛保存失败'),
        'must identify bot threshold failure: ' + $('notice-text').textContent
      );
      assert($('filter-bot-reply').value === '0.92', 'failed bot edit preserved');
      failBotPut = false;

      // reset-filter confirmation and notice mention Bot threshold is unaffected.
      confirmCalls.length = 0;
      nextConfirm = true;
      $('reset-filter').dispatch('click');
      await Promise.all(pendingTasks.splice(0));
      assert(
        confirmCalls.length === 1 && confirmCalls[0].msg.includes('不会重置外部 Bot'),
        'reset-filter confirm must state Bot threshold is unaffected'
      );
      assert(
        $('notice-text').textContent.includes('外部 Bot 回复门槛保持不变'),
        'reset-filter notice must state Bot threshold is unchanged'
      );

      // 4. D10: Sandbox empty-text precheck and error state reset.
      apiCalls.length = 0;
      $('sim-text').value = '   ';
      $('simulate').dispatch('click');
      await Promise.all(pendingTasks.splice(0));
      assert(apiCalls.length === 0, 'empty sandbox text must not call api');
      assert($('sim-text')._focused === true, 'empty sandbox must focus sim-text');

      failSandbox = true;
      $('sim-text').value = 'hello test';
      $('scores').append(new MockNode('div'));
      $('decision-raw').textContent = 'stale-raw';
      $('simulate').dispatch('click');
      await Promise.all(pendingTasks.splice(0));
      assert($('simulate').disabled === false, 'simulate re-enabled after failure');
      assert(!$('preview-text').textContent.includes('正在筛查与生成'), 'loading cleared');
      assert($('preview-text').textContent.includes('运行失败'), 'error state shown');
      assert(
        $('scores').children.length === 0 && $('decision-raw').textContent === '',
        'stale sandbox cleared'
      );
      assert(
        $('notice-text').textContent.includes('已有沙盒测试正在运行'),
        'sandbox_busy localized'
      );

      // 5. Decision audit: restore open <details>, full lane labels, private excerpt mask.
      auditRows = [
        {{
          id: 'aud-priv-1',
          at: 1795780800,
          source: 'production',
          surface: 'private',
          platform: 'onebot',
          user_id_mask: '…1234',
          excerpt: 'PRIVATE_SECRET_TEXT',
          result: 'chat',
          reason: 'explicit_request',
          thinking_level: 'medium',
          model_lane: 'hydrogen',
          scores: {{}},
          provider_diagnostics: [{{
            stage: 'generation', provider: 'vertex_paid',
            model_lane: 'hydrogen', cause: 'http', http_status: 429
          }}]
        }},
        {{
          id: 'aud-grp-2',
          at: 1795780801,
          source: 'production',
          surface: 'group',
          platform: 'onebot',
          group_id: '40000',
          user_id_mask: '…5678',
          excerpt: 'GROUP_PUBLIC_TEXT',
          result: 'chat',
          reason: 'explicit_request',
          thinking_level: 'high',
          model_lane: 'neon',
          scores: {{}}
        }},
        {{
          id: 'aud-grp-3',
          at: 1795780802,
          source: 'production',
          surface: 'group',
          platform: 'onebot',
          group_id: '40001',
          user_id_mask: '…9999',
          excerpt: 'HELIUM_GROUP_TEXT',
          result: 'chat',
          reason: 'explicit_request',
          thinking_level: 'xhigh',
          model_lane: 'helium',
          scores: {{}}
        }}
      ];
      await decisionAudit();
      const auditTxt1 = $('decision-audit').textContent;
      assert(auditTxt1.includes('Hydrogen/medium'), 'Hydrogen lane missing: ' + auditTxt1);
      assert(auditTxt1.includes('Neon/high'), 'Neon lane missing: ' + auditTxt1);
      assert(auditTxt1.includes('Helium/xhigh'), 'Helium lane missing: ' + auditTxt1);
      assert(!auditTxt1.includes('PRIVATE_SECRET_TEXT'), 'private excerpt masked by default');
      assert(auditTxt1.includes('[私聊摘录已遮罩]'), 'private mask placeholder missing');
      assert(auditTxt1.includes('GROUP_PUBLIC_TEXT'), 'group excerpt remains visible');

      // Expand details + reveal private excerpt, then 15s rebuild -> both persist!
      const det1 = $('decision-audit').querySelector('details[data-audit-key]');
      assert(Boolean(det1), 'details with data-audit-key missing');
      det1.open = true;
      const toggleBtn1 = $('decision-audit').querySelector(
        'button[data-audit-excerpt-toggle]'
      );
      assert(Boolean(toggleBtn1), 'private excerpt toggle button missing');
      toggleBtn1.dispatch('click');
      assert(
        $('decision-audit').textContent.includes('PRIVATE_SECRET_TEXT'),
        'click must reveal private excerpt'
      );

      await decisionAudit();
      const det2 = $('decision-audit').querySelector('details[data-audit-key]');
      assert(det2 && det2.open === true, 'expanded details must persist across rebuild');
      assert(
        $('decision-audit').textContent.includes('PRIVATE_SECRET_TEXT'),
        'revealed excerpt persists across rebuild'
      );

      App.core.logout();
      assert(routingControls.every(c => c.disabled), 'logout must lock the provider controls');
      emitOk('ROUTING_REPLY_FIXES_OK');
    }})().catch(err => {{
      console.error(err && err.stack ? err.stack : err);
      if (typeof process !== 'undefined' && process.exit) process.exit(1);
      throw err;
    }});
    """

    proc = run_js_harness(harness, cwd=REPO_ROOT)
    assert proc.returncode == 0, f"Routing/reply test failed:\n{proc.stderr}\n{proc.stdout}"
    assert "ROUTING_REPLY_FIXES_OK" in proc.stdout


def test_admission_memory_notebook_fixes_runtime() -> None:
    """Verify admission A5/A12, session A10/A11/retry_failed, D3/D4/D5, and notebook privacy."""
    find_js_engine("No local JS engine available for admission/memory runtime tests")
    all_ids = _all_static_ids()
    core_js = (SRC_DIR / "js" / "01-core.js").read_text(encoding="utf-8")
    adm_js = (SRC_DIR / "js" / "04-admission-memory.js").read_text(encoding="utf-8")

    harness = f"""
    {load_admin_dom_harness(all_ids)}
    domHarness.setClosestFallback((node, sel) => {{
      if (sel !== 'section.tab') return null;
      if (node.id && node.id.startsWith('admission-')) return {{ id: 'admission' }};
      return {{ id: 'memory' }};
    }});
    {core_js}
    const {{ $, markDirty }} = App.core;
    assert(typeof App.core.isFormDirty === 'function', 'App.core.isFormDirty missing');
    App.core.token = 'adm-mem-token';

    const pendingTasks = [];
    const origBusy = App.core.busy;
    App.core.busy = (btn, fn) => {{
      const p = origBusy(btn, fn);
      pendingTasks.push(p);
      return p;
    }};

    const confirmCalls = [];
    let nextConfirm = true;
    App.core.confirmDialog = async (msg, opts) => {{
      confirmCalls.push({{ msg, opts }});
      return nextConfirm;
    }};

    const promptCalls = [];
    let promptQueue = [];
    App.core.promptDialog = async (title, opts) => {{
      promptCalls.push({{
        title,
        opts,
        modalMaxLength: $('modal-textarea').getAttribute('maxlength')
      }});
      return promptQueue.length ? promptQueue.shift() : null;
    }};

    const apiCalls = [];
    let failAdmissionPut = false;
    let currentPrivateMode = 'owner_only';
    let currentJobs = {{ failed: 0, done: 2 }};
    let currentEntries = [];
    let notebookResp = {{
      enabled: false, source: 'drive', text: 'STALE_TEXT', antigravity_memory: {{}}
    }};

    App.core.api = async (path, method='GET', data) => {{
      apiCalls.push({{ path, method, data }});
      if (path === 'admission' && method === 'GET') {{
        return {{
          source: 'admin',
          owner_qq_id: '20000',
          onebot_self_id: '10000',
          config: {{
            allowed_groups: ['40000'],
            allowed_users: [],
            ignored_bot_ids: [],
            private_mode: currentPrivateMode,
            bot_reply_threshold: 0.85,
            bot_reply_thresholds: {{}}
          }},
          environment: {{}}
        }};
      }}
      if (path === 'admission' && method === 'PUT') {{
        if (failAdmissionPut) throw Error('admission_put_fail');
        currentPrivateMode = data.private_mode;
        return {{ status: 'saved' }};
      }}
      if (path === 'admission/change' && method === 'POST') return {{ status: 'saved' }};
      if (path === 'bots' && method === 'GET') return [];
      if (path === 'sessions' && method === 'GET') return [];
      if (path === 'sessions/s1' && method === 'GET') {{
        return {{
          version: 3, recent_count: 4, enabled: true,
          dual_ready: true, rolling_summary: ''
        }};
      }}
      if (path === 'sessions/s1/memory/search' && method === 'POST') {{
        return {{
          ready: true, version: 3, jobs: currentJobs, entries: currentEntries,
          mirror_enabled: true, mirror: {{ last_success: 1795780800 }}
        }};
      }}
      if (path === 'sessions/s1/compress' && method === 'POST') {{
        return {{ status: 'compressed', requeued_failed: data?.retry_failed ? 3 : 0 }};
      }}
      if (path === 'sessions/s1/reset' && method === 'POST') return {{ status: 'reset' }};
      if (path === 'sessions/s1/memory/pull' && method === 'POST') return {{ status: 'pulled' }};
      if (path === 'sessions/s1/memory/push' && method === 'POST') return {{ status: 'pushed' }};
      if (path === 'sessions/s1/memory' && method === 'PUT') return {{ status: 'saved' }};
      if (path === 'compression' && method === 'GET') {{
        return {{
          source: 'env',
          history_strategy: 'prefix_half',
          history_high_tokens_estimate: 14000,
          history_max_bytes: 98304,
          config: {{
            enabled: true,
            history_high_tokens: 14000,
            group: {{ messages: 60, chars: 6000, keep: 25, min_chars: 1200, max_messages: 90 }},
            private: {{ messages: 40, chars: 6000, keep: 16 }}
          }}
        }};
      }}
      if (path === 'compression' && method === 'PUT') return {{ status: 'saved' }};
      if (path === 'notebook' && method === 'GET') return notebookResp;
      return {{}};
    }};

    {adm_js}

    (async () => {{
      const {{ admission, openSession, compression, notebook }} = App.views;

      // 1. A5: Adding an allowlist group skips dirty admission-bot-threshold-form.
      await admission({{ forceThreshold: true }});
      $('admission-bot-threshold').value = '0.77';
      markDirty('admission-bot-threshold-form');
      $('admission-group-id').value = '55555';
      $('admission-groups-form').dispatch('submit');
      await Promise.all(pendingTasks.splice(0));
      assert($('admission-bot-threshold').value === '0.77', 'dirty bot threshold kept');
      assert(App.core.isFormDirty('admission-bot-threshold-form') === true, 'stays dirty');

      // 2. A12: Private mode relax requires confirm & rolls back on cancel or error.
      apiCalls.length = 0;
      confirmCalls.length = 0;
      nextConfirm = false;
      $('admission-private-mode').value = 'owner_and_allowlist';
      $('admission-private-mode').dispatch('change');
      await Promise.all(pendingTasks.splice(0));
      assert(
        confirmCalls.length === 1 && confirmCalls[0].opts.danger === true,
        'relax requires danger confirm'
      );
      assert($('admission-private-mode').value === 'owner_only', 'cancel rolls back');
      assert(apiCalls.length === 0, 'cancelled relax must not call api');

      nextConfirm = true;
      failAdmissionPut = true;
      $('admission-private-mode').value = 'owner_and_allowlist';
      $('admission-private-mode').dispatch('change');
      await Promise.all(pendingTasks.splice(0));
      assert($('admission-private-mode').value === 'owner_only', 'PUT error rolls back');
      failAdmissionPut = false;

      // 3. D3: Telegram 1-24 digit group & user ID alignment.
      const g24 = '-' + '1'.repeat(24);
      const g25 = '-' + '1'.repeat(25);
      $('tg-group-input').value = g24;
      $('tg-add-group').dispatch('click');
      assert(App.views.tgSocialDraft.allowed_groups.includes(g24), '24-digit TG group ok');
      $('tg-group-input').value = g25;
      $('tg-add-group').dispatch('click');
      assert(!App.views.tgSocialDraft.allowed_groups.includes(g25), '25-digit TG group bad');

      const u24 = '9'.repeat(24);
      const u25 = '9'.repeat(25);
      $('tg-user-input').value = u24;
      $('tg-add-user').dispatch('click');
      assert(App.views.tgSocialDraft.allowed_users.includes(u24), '24-digit TG user ok');
      $('tg-user-input').value = '-12345';
      $('tg-add-user').dispatch('click');
      assert(!App.views.tgSocialDraft.allowed_users.includes('-12345'), 'neg TG user bad');
      $('tg-user-input').value = u25;
      $('tg-add-user').dispatch('click');
      assert(!App.views.tgSocialDraft.allowed_users.includes(u25), '25-digit TG user bad');

      // 4. Session dialogs: A10 reset copy, A11 compress/pull, #5 retry_failed, D4 edit.
      const nowSec = Date.now() / 1000;
      currentJobs = {{ failed: 3, done: 5 }};
      currentEntries = [{{
        id: 'p:123:state', kind: 'state', slot: 'state',
        text: '正在备考', locked: false, deleted: false,
        expires: nowSec + 7 * 86400
      }}];
      await openSession({{
        id: 's1', platform: 'onebot', kind: 'group', conversation_id: '40000'
      }});

      const retryBtn = $('memory-state').querySelector('button[data-retry-failed-slices]');
      assert(
        Boolean(retryBtn) && retryBtn.textContent.includes('重试失败切片'),
        'retry failed button missing'
      );
      apiCalls.length = 0;
      confirmCalls.length = 0;
      nextConfirm = true;
      retryBtn.dispatch('click');
      await Promise.all(pendingTasks.splice(0));
      const retryCall = apiCalls.find(
        c => c.path === 'sessions/s1/compress' && c.method === 'POST'
      );
      assert(retryCall && retryCall.data?.retry_failed === true, 'must send retry_failed');
      assert(
        $('notice-text').textContent.includes('已重新排队 3 个失败切片'),
        'must report requeued_failed count'
      );

      // A10 reset-session copy & cancel safety.
      apiCalls.length = 0;
      confirmCalls.length = 0;
      nextConfirm = false;
      $('reset-session').dispatch('click');
      await Promise.all(pendingTasks.splice(0));
      assert(apiCalls.length === 0, 'cancelled reset-session must not POST');
      const resetMsg = confirmCalls[0].msg;
      for (const kw of [
        '双轨成员画像', '编年史', '冷史归档切片',
        '云端镜像开关', '私聊还会关闭记忆开关'
      ]) {{
        assert(resetMsg.includes(kw), 'reset-session confirm missing: ' + kw);
      }}
      assert(confirmCalls[0].opts.danger === true, 'reset-session must be danger dialog');

      // A11 compress-session & memory-pull confirm.
      apiCalls.length = 0;
      nextConfirm = false;
      $('compress-session').dispatch('click');
      $('memory-pull').dispatch('click');
      await Promise.all(pendingTasks.splice(0));
      assert(apiCalls.length === 0, 'cancelled compress & memory-pull must not POST');

      // D4: Edit > 500 chars blocked + maxlength cleaned up; state keeps remaining ~7 days.
      const editBtn = walk($('memory-entries')).find(
        n => n.tagName === 'BUTTON' && n.textContent === '编辑'
      );
      assert(Boolean(editBtn), 'edit button missing');
      promptCalls.length = 0;
      apiCalls.length = 0;
      promptQueue = ['x'.repeat(501)];
      editBtn.dispatch('click');
      await Promise.all(pendingTasks.splice(0));
      assert(promptCalls[0].modalMaxLength === '500', 'modal maxlength=500 during edit');
      assert($('modal-textarea').getAttribute('maxlength') === null, 'maxlength cleaned');
      assert(apiCalls.length === 0, '>500 char edit must be rejected client-side');
      assert($('notice-text').textContent.includes('500'), 'notice mentions 500 limit');

      promptCalls.length = 0;
      apiCalls.length = 0;
      promptQueue = ['更新状态', '7'];
      editBtn.dispatch('click');
      await Promise.all(pendingTasks.splice(0));
      assert(promptCalls.length === 2, 'state edit opens text + days prompts');
      assert(
        promptCalls[1].opts.defaultValue === '7',
        'state days must keep ~7d, got: ' + promptCalls[1].opts.defaultValue
      );
      assert(
        apiCalls.some(c => c.path === 'sessions/s1/memory' && c.method === 'PUT'),
        'valid edit must PUT'
      );

      // 5. D5: Compression cross-field validation opens fold & focuses offending input.
      const checkCrossFail = async (setupFn, expectedFocusId) => {{
        await compression({{ force: true }});
        $('memory-fold-legacy').open = false;
        $(expectedFocusId)._focused = false;
        apiCalls.length = 0;
        setupFn();
        $('compression-form').dispatch('submit');
        await Promise.all(pendingTasks.splice(0));
        assert(apiCalls.length === 0, 'invalid compression blocked for ' + expectedFocusId);
        assert($('memory-fold-legacy').open === true, 'fold opens for ' + expectedFocusId);
        assert($(expectedFocusId)._focused === true, 'focuses ' + expectedFocusId);
      }};
      await checkCrossFail(() => {{ $('group-keep').value = '60'; }}, 'group-keep');
      await checkCrossFail(() => {{ $('group-max_messages').value = '50'; }}, 'group-max_messages');
      await checkCrossFail(() => {{ $('group-min_chars').value = '7000'; }}, 'group-min_chars');
      await checkCrossFail(() => {{ $('private-keep').value = '40'; }}, 'private-keep');

      // 6. Owner Notebook privacy: pinned_text folded & masked when disabled.
      notebookResp = {{
        enabled: false,
        source: 'drive',
        text: 'OLD_TEXT',
        antigravity_memory: {{
          enabled: true, pinned_chars: 16, indexed_chunks: 4,
          pinned_text: 'OWNER_PRIVATE_PIN'
        }}
      }};
      await notebook();
      assert($('notebook-text').hidden === true, 'notebook-text folded when disabled');
      assert($('notebook-text').value === '', 'pinned_text not in DOM before reveal');
      const revealBtn = $('notebook-state').querySelector('button[data-notebook-reveal]');
      assert(Boolean(revealBtn), 'notebook reveal button missing');
      revealBtn.dispatch('click');
      assert(
        $('notebook-text').hidden === false
          && $('notebook-text').value === 'OWNER_PRIVATE_PIN',
        'click reveals pinned_text'
      );
      revealBtn.dispatch('click');
      assert(
        $('notebook-text').hidden === true && $('notebook-text').value === '',
        'second click re-masks pinned_text'
      );

      notebookResp = {{
        enabled: false, source: 'local', text: 'SHOULD_NOT_SHOW',
        antigravity_memory: {{ enabled: false }}
      }};
      await notebook();
      assert($('notebook-text').value === '', 'disabled notebook must not leak stale text');

      emitOk('ADMISSION_MEMORY_FIXES_OK');
    }})().catch(err => {{
      console.error(err && err.stack ? err.stack : err);
      if (typeof process !== 'undefined' && process.exit) process.exit(1);
      throw err;
    }});
    """

    proc = run_js_harness(harness, cwd=REPO_ROOT)
    assert proc.returncode == 0, f"Admission/memory test failed:\n{proc.stderr}\n{proc.stdout}"
    assert "ADMISSION_MEMORY_FIXES_OK" in proc.stdout


def test_life_companion_fixes_runtime() -> None:
    """Verify A2 schedule, A5 dirty isolation, A11 confirms, rest-off, quotas, & errors."""
    find_js_engine("No local JS engine available for life-companion runtime tests")
    all_ids = _all_static_ids()
    core_js = (SRC_DIR / "js" / "01-core.js").read_text(encoding="utf-8")
    life_js = (SRC_DIR / "js" / "05-life-companion.js").read_text(encoding="utf-8")

    harness = f"""
    {load_admin_dom_harness(all_ids)}
    domHarness.setClosestFallback((node, sel) => {{
      if (sel !== 'section.tab') return null;
      if (node.id && node.id.startsWith('vc-')) return {{ id: 'voice-companion' }};
      if (node.id && node.id.startsWith('sw-')) return {{ id: 'screen-watch' }};
      return {{ id: 'life' }};
    }});
    {core_js}
    const {{ $, markDirty, clearDirty }} = App.core;
    assert(typeof App.core.isFormDirty === 'function', 'App.core.isFormDirty missing');
    App.core.token = 'life-test-token';

    // Stub App.views.renderRestHours matching 02-overview-ledger.js behavior.
    App.views.renderRestHours = (r) => {{
      if (!r || !r.config) return;
      $('rest-enabled').checked = Boolean(r.config.enabled);
      const parts = String(r.config.rest_hours || '23:00-08:00').split('-');
      $('rest-start').value = parts[0];
      $('rest-end').value = parts[1];
      clearDirty('life-config-form');
    }};

    const pendingTasks = [];
    const origBusy = App.core.busy;
    App.core.busy = (btn, fn) => {{
      const p = origBusy(btn, fn);
      pendingTasks.push(p);
      return p;
    }};

    const confirmCalls = [];
    let nextConfirm = true;
    App.core.confirmDialog = async (msg, opts) => {{
      confirmCalls.push({{ msg, opts }});
      return nextConfirm;
    }};

    const apiCalls = [];
    let failWorldMcTask = false;
    const socialFallbackResp = {{
      id: 'social_presence',
      enabled: true,
      scheduling: {{
        source: 'env',
        values: {{
          owner_delivery_enabled: false,
          owner_dms_unlimited: false,
          group_cooldown_seconds: 1500,
          group_active_window_seconds: 1800,
          group_min_recent_messages: 2,
          desktop_active_suppress_seconds: 7200
        }}
      }}
    }};
    const baseOverview = () => ({{
      source: 'env',
      timezone: 'Asia/Shanghai',
      config: {{
        enabled: true,
        quiet_hours: '23:30-08:30',
        max_proactive_per_day: 6,
        max_owner_proactive_per_day: 4,
        max_group_proactive_per_day: 2,
        resonance_enabled: false,
        planner_min_minutes: 90,
        planner_max_minutes: 120,
        active_session_review_minutes: 360,
        sleep_min_minutes: 360,
        sleep_max_minutes: 480,
        module_settings: {{}}
      }},
      social_schedule: {{
        owner_delivery_enabled: false,
        owner_dms_unlimited: true,
        group_cooldown_seconds: 1800,
        group_active_window_seconds: 900,
        group_min_recent_messages: 3,
        desktop_active_suppress_seconds: 5400
      }},
      resonance: {{ enabled: false, pending_count: 2 }},
      world_state: {{
        current_module: 'idle',
        focus_level: 'LOW',
        mood: 'calm',
        energy: 80,
        boredom: 20,
        modules: [{{ module_id: 'social_presence', enabled: true, proactive_paused: false }}],
        experience: {{ actual: {{ state: 'idle' }}, changes: [], news: [] }}
      }},
      engine: {{ running: true }},
      nodes: {{}},
      desktop_memory: {{}},
      digest_history: [],
      intents: [{{
        id: 'abcdef1234567890', action_name: 'social.speak', status: 'pending',
        execute_after: 1795780800, expire_at: 1795784400
      }}],
      rule_receipts: [],
      events: [],
      ledger_events: []
    }});

    App.core.api = async (path, method='GET', data) => {{
      apiCalls.push({{ path, method, data }});
      if (path === 'life/overview' && method === 'GET') return baseOverview();
      if (path === 'life/rest-hours' && method === 'GET') {{
        return {{
          source: 'env',
          rest_kind: 'awake',
          local_time: '14:00',
          timezone: 'Asia/Shanghai',
          config: {{
            enabled: true, rest_hours: '23:30-08:30',
            day_rest_enabled: true, allow_owner_private: false
          }}
        }};
      }}
      if (path === 'life/modules/social_presence' && method === 'GET') {{
        return socialFallbackResp;
      }}
      if (path === 'life/world' && method === 'PUT') {{
        if (failWorldMcTask) throw Error('mc_task_required');
        const ov = baseOverview();
        ov.world_state.mood = data.mood;
        return ov;
      }}
      if (path === 'life/rhythm' && (method === 'PUT' || method === 'DELETE')) {{
        return {{
          world: baseOverview(),
          rest: {{
            source: 'admin',
            rest_kind: 'awake',
            local_time: '14:00',
            timezone: 'Asia/Shanghai',
            config: data?.rest || {{
              enabled: true, rest_hours: '23:30-08:30',
              day_rest_enabled: true, allow_owner_private: false
            }}
          }}
        }};
      }}
      if (path.startsWith('life/intents/') && method === 'DELETE') return baseOverview();
      if (path === 'life/plan' && method === 'POST') return {{ status: 'planned' }};
      if (path === 'life/gatekeeper' && method === 'POST') return {{ status: 'ok' }};
      if (path === 'life/ledger' && method === 'GET') {{
        return {{
          timezone: 'Asia/Shanghai',
          counts: {{ pending: 1, due: 0, consumed: 0, expired: 0 }},
          modules: ['minecraft'],
          ledger_events: [{{
            id: 'todo-1', source_module: 'owner_admin', event_type: 'manual_todo',
            summary: '收草莓', status: 'pending',
            due_at: 1795780800, expires_at: 1795867200
          }}]
        }};
      }}
      if (path.startsWith('life/ledger/') && method === 'DELETE') {{
        return {{
          timezone: 'Asia/Shanghai',
          counts: {{ pending: 0, due: 0, consumed: 1, expired: 0 }},
          modules: [],
          ledger_events: []
        }};
      }}
      if (path === 'life/screen-watch/clear' && method === 'POST') {{
        return {{
          timezone: 'Asia/Shanghai', config: {{ enabled: true }},
          buffered_frames: 0, frames_received: 0,
          routed_voice_count: 0, standalone_commentary_count: 0,
          recent_commentaries: []
        }};
      }}
      if (path === 'life/voice-companion/gateway' && method === 'PUT') {{
        return {{
          configured: true, reachable: true, source: 'sqlite',
          gateway: {{
            stt_provider: data.stt_provider,
            tts_provider: data.tts_provider,
            tts_speed: data.tts_speed
          }},
          saved_keys: {{}}
        }};
      }}
      if (path === 'proactive' && method === 'GET') {{
        return {{
          assigned: true, platform: 'onebot', connected: true,
          configured: true, delivery_enabled: true,
          day: '2026-12-03', timezone: 'Asia/Shanghai',
          proactive_daily_limit_usd: 1.0,
          budget: {{ total: 0, hard_stop: false }},
          queue: [], alerts: []
        }};
      }}
      if (path === 'proactive/digest' && method === 'POST') {{
        return {{ status: 'sent', delivery: 'sent' }};
      }}
      return {{}};
    }};

    {life_js}

    (async () => {{
      const {{
        renderLife, renderSocialSchedule, life,
        proactive, eventLedger, renderScreenWatch
      }} = App.views;

      // 1. A2: Uses d.social_schedule directly (owner_delivery_enabled=false).
      apiCalls.length = 0;
      renderLife(baseOverview());
      assert($('social-owner-delivery').checked === false, 'honors social_schedule false');
      assert($('social-owner-unlimited').checked === true, 'honors owner_dms_unlimited');
      assert($('social-schedule-save').disabled === false, 'save enabled');
      assert($('life-max-owner-daily').value === '4', 'max_owner_proactive_per_day set');
      assert($('life-max-group-daily').value === '2', 'max_group_proactive_per_day set');
      assert(Number($('life-session-review').value) === 360, 'session limit loaded');
      assert($('life-resonance-enabled').checked === false, 'resonance_enabled set');
      assert($('life-stats').textContent.includes('语义共鸣'), 'resonance KPI shown');

      // Missing d.social_schedule & empty module_settings -> disables save & fetches fallback!
      apiCalls.length = 0;
      const ovMissing = baseOverview();
      delete ovMissing.social_schedule;
      $('social-owner-delivery').checked = false;
      renderLife(ovMissing, {{ forceSocial: true }});
      assert($('social-schedule-save').disabled === true, 'save disabled until loaded');
      assert($('social-owner-delivery').checked === false, 'no hardcoded true fallback');
      await flush(16);
      assert(
        apiCalls.some(c => c.path === 'life/modules/social_presence' && c.method === 'GET'),
        'missing social_schedule auto-fetches life/modules/social_presence'
      );
      assert($('social-owner-delivery').checked === false, 'fallback applies real env false');
      assert($('social-schedule-save').disabled === false, 'save re-enabled after fallback');

      // Direct incomplete renderSocialSchedule keeps save disabled and blocks submit.
      renderSocialSchedule({{ group_cooldown_seconds: 1200 }}, {{}});
      assert($('social-schedule-save').disabled === true, 'incomplete keeps save disabled');
      apiCalls.length = 0;
      $('social-schedule-form').dispatch('submit');
      await Promise.all(pendingTasks.splice(0));
      assert(apiCalls.length === 0, 'submit blocked when social schedule not ready');

      // 2. A5: Dirty isolation across the 3 forms on #life tab.
      await life({{ force: true }});
      $('life-max-daily').value = '11';
      $('life-session-review').value = '480';
      $('rest-start').value = '22:00';
      markDirty('life-config-form');
      $('social-group-cooldown').value = '2222';
      markDirty('social-schedule-form');

      // Saving life-world-form must NOT overwrite dirty config or social forms.
      $('life-world-mood').value = 'playful';
      $('life-world-form').dispatch('submit');
      await Promise.all(pendingTasks.splice(0));
      assert($('life-max-daily').value === '11', 'config kept after world save');
      assert($('life-session-review').value === '480', 'dirty session limit kept');
      assert($('rest-start').value === '22:00', 'rest-start kept after world save');
      assert($('social-group-cooldown').value === '2222', 'social kept after world save');
      assert(App.core.isFormDirty('life-config-form') === true, 'config remains dirty');
      assert(App.core.isFormDirty('social-schedule-form') === true, 'social remains dirty');

      // Gatekeeper refresh must NOT overwrite dirty life-config-form.
      nextConfirm = true;
      $('life-gatekeeper-now').dispatch('click');
      await Promise.all(pendingTasks.splice(0));
      assert(
        $('life-max-daily').value === '11' && $('rest-start').value === '22:00',
        'gatekeeper preserves dirty config'
      );

      // 3. Disabled timed sleep allows equal times & sends new quotas + resonance.
      clearDirty('life-config-form');
      $('rest-enabled').checked = false;
      $('rest-start').value = '00:00';
      $('rest-end').value = '00:00';
      $('life-max-daily').value = '8';
      $('life-max-owner-daily').value = '5';
      $('life-max-group-daily').value = '';
      $('life-resonance-enabled').checked = true;
      apiCalls.length = 0;
      $('life-config-form').dispatch('submit');
      await Promise.all(pendingTasks.splice(0));
      const rhythmPut = apiCalls.find(c => c.path === 'life/rhythm' && c.method === 'PUT');
      assert(Boolean(rhythmPut), 'disabled timed sleep with equal times must PUT rhythm');
      assert(
        rhythmPut.data.rest.rest_hours === '23:30-08:30',
        'falls back to lastValidRestHours: ' + rhythmPut.data.rest.rest_hours
      );
      assert(rhythmPut.data.schedule.max_owner_proactive_per_day === 5, 'owner cap sent');
      assert(rhythmPut.data.schedule.active_session_review_minutes === 480, 'session limit sent');
      assert(rhythmPut.data.schedule.max_group_proactive_per_day === null, 'blank -> null');
      assert(rhythmPut.data.schedule.resonance_enabled === true, 'resonance sent');

      // Enabled timed sleep with equal times still rejects!
      $('rest-enabled').checked = true;
      $('rest-start').value = '08:00';
      $('rest-end').value = '08:00';
      apiCalls.length = 0;
      $('life-config-form').dispatch('submit');
      await Promise.all(pendingTasks.splice(0));
      assert(
        apiCalls.length === 0 && $('notice-text').textContent.includes('起床与入睡时间须不同'),
        'enabled equal times must reject'
      );

      // DELETE /rhythm confirm mentions owner/group caps & resonance_enabled.
      confirmCalls.length = 0;
      nextConfirm = false;
      $('life-reset-config').dispatch('click');
      await Promise.all(pendingTasks.splice(0));
      assert(
        confirmCalls[0].msg.includes('max_owner_proactive_per_day')
          && confirmCalls[0].msg.includes('max_group_proactive_per_day')
          && confirmCalls[0].msg.includes('resonance_enabled'),
        'DELETE /rhythm confirm must list reset fields'
      );

      // 4. mc_task_required error code localized to Chinese.
      failWorldMcTask = true;
      $('life-world-module').value = 'minecraft';
      $('life-world-focus').value = 'HIGH';
      $('life-world-form').dispatch('submit');
      await Promise.all(pendingTasks.splice(0));
      assert(
        $('notice-text').textContent.includes('Minecraft')
          && !$('notice-text').textContent.includes('mc_task_required'),
        'mc_task_required must map to Chinese: ' + $('notice-text').textContent
      );
      failWorldMcTask = false;

      // 5. A11 confirms: dm-now, life-plan-now, intent cancel, ledger consume, sw-clear, vc-gw.
      await proactive();
      apiCalls.length = 0;
      confirmCalls.length = 0;
      nextConfirm = false;
      $('dm-now').dispatch('click');
      await Promise.all(pendingTasks.splice(0));
      assert(apiCalls.length === 0 && confirmCalls[0].msg.includes('当天 1 份'), 'dm-now');

      apiCalls.length = 0;
      confirmCalls.length = 0;
      nextConfirm = false;
      $('life-plan-now').dispatch('click');
      await Promise.all(pendingTasks.splice(0));
      assert(apiCalls.length === 0 && confirmCalls[0].msg.includes('付费'), 'life-plan-now');

      const cancelIntentBtn = walk($('life-intents-table')).find(
        n => n.tagName === 'BUTTON' && n.textContent === '取消'
      );
      assert(Boolean(cancelIntentBtn), 'pending intent cancel button missing');
      apiCalls.length = 0;
      confirmCalls.length = 0;
      nextConfirm = false;
      cancelIntentBtn.dispatch('click');
      await Promise.all(pendingTasks.splice(0));
      assert(
        apiCalls.length === 0 && confirmCalls[0].opts.danger === true,
        'cancel intent danger confirm required'
      );

      await eventLedger();
      const consumeBtn = walk($('life-ledger-table')).find(
        n => n.tagName === 'BUTTON' && n.textContent === '核销'
      );
      assert(Boolean(consumeBtn), 'ledger consume button missing');
      apiCalls.length = 0;
      confirmCalls.length = 0;
      nextConfirm = false;
      consumeBtn.dispatch('click');
      await Promise.all(pendingTasks.splice(0));
      assert(
        apiCalls.length === 0 && confirmCalls[0].opts.danger === true,
        'ledger consume danger confirm required'
      );

      renderScreenWatch({{
        timezone: 'Asia/Shanghai', config: {{ enabled: true }},
        buffered_frames: 2, frames_received: 2,
        routed_voice_count: 0, standalone_commentary_count: 0,
        recent_commentaries: []
      }});
      apiCalls.length = 0;
      confirmCalls.length = 0;
      nextConfirm = false;
      $('sw-clear').dispatch('click');
      await Promise.all(pendingTasks.splice(0));
      assert(
        apiCalls.length === 0 && confirmCalls[0].opts.danger === true,
        'sw-clear danger confirm required'
      );

      $('vc-gw-stt-provider').value = 'fish';
      $('vc-gw-tts-provider').value = 'breezeblue';
      $('vc-gw-tts-speed').value = '1.05';
      $('vc-gw-brz-clear').checked = true;
      $('vc-gw-brz-clear').dispatch('change');
      assert($('vc-gw-save').className === 'danger', 'vc-gw-save turns danger on clear');
      apiCalls.length = 0;
      confirmCalls.length = 0;
      nextConfirm = false;
      $('vc-gw-form').dispatch('submit');
      await Promise.all(pendingTasks.splice(0));
      assert(
        apiCalls.length === 0
          && confirmCalls[0].opts.danger === true
          && confirmCalls[0].msg.includes('BreezeBlue API Key'),
        'vc-gw clear key danger confirm required'
      );

      nextConfirm = true;
      $('vc-gw-form').dispatch('submit');
      await Promise.all(pendingTasks.splice(0));
      assert(
        apiCalls.some(c => c.path === 'life/voice-companion/gateway' && c.method === 'PUT'),
        'confirmed vc-gw clear must PUT'
      );
      assert($('vc-gw-save').className === 'primary', 'vc-gw-save resets after save');

      emitOk('LIFE_COMPANION_FIXES_OK');
    }})().catch(err => {{
      console.error(err && err.stack ? err.stack : err);
      if (typeof process !== 'undefined' && process.exit) process.exit(1);
      throw err;
    }});
    """

    proc = run_js_harness(harness, cwd=REPO_ROOT)
    assert proc.returncode == 0, f"Life companion test failed:\n{proc.stderr}\n{proc.stdout}"
    assert "LIFE_COMPANION_FIXES_OK" in proc.stdout


def test_life_rhythm_reset_and_save_force_form_with_real_overview_render_rest_hours() -> None:
    """Cross-module check: dirty life-config-form resets/saves rest-start with real 02-overview."""
    find_js_engine("No local JS engine available for cross-module rest-hours test")
    all_ids = _all_static_ids()
    core_js = (SRC_DIR / "js" / "01-core.js").read_text(encoding="utf-8")
    overview_js = (SRC_DIR / "js" / "02-overview-ledger.js").read_text(encoding="utf-8")
    life_js = (SRC_DIR / "js" / "05-life-companion.js").read_text(encoding="utf-8")

    harness = f"""
    {load_admin_dom_harness(all_ids)}
    domHarness.setClosestFallback((_node, sel) => sel === 'section.tab' ? {{ id: 'life' }} : null);
    {core_js}
    const {{ $, markDirty }} = App.core;
    App.core.token = 'cross-mod-token';
    App.core.confirmDialog = async () => true;
    const pendingTasks = [];
    const origBusy = App.core.busy;
    App.core.busy = (btn, fn) => {{
      const p = origBusy(btn, fn);
      pendingTasks.push(p);
      return p;
    }};

    const mkWorld = (quietHours='23:30-08:30') => ({{
      source: 'env',
      timezone: 'Asia/Shanghai',
      config: {{
        enabled: true,
        quiet_hours: quietHours,
        max_proactive_per_day: 6,
        max_owner_proactive_per_day: null,
        max_group_proactive_per_day: null,
        resonance_enabled: true,
        planner_min_minutes: 90,
        planner_max_minutes: 120,
        sleep_min_minutes: 360,
        sleep_max_minutes: 480,
        module_settings: {{}}
      }},
      social_schedule: {{
        owner_delivery_enabled: false,
        owner_dms_unlimited: false,
        group_cooldown_seconds: 1500,
        group_active_window_seconds: 1800,
        group_min_recent_messages: 2,
        desktop_active_suppress_seconds: 7200
      }},
      world_state: {{
        current_module: 'idle',
        focus_level: 'LOW',
        mood: 'calm',
        energy: 80,
        boredom: 20,
        modules: [],
        experience: {{ actual: {{ state: 'idle' }}, changes: [], news: [] }}
      }},
      engine: {{ running: true }},
      nodes: {{}},
      desktop_memory: {{}},
      digest_history: [],
      intents: [],
      rule_receipts: [],
      events: [],
      ledger_events: []
    }});
    const mkRest = (restHours='23:30-08:30') => ({{
      source: 'env',
      rest_kind: 'awake',
      local_time: '14:00',
      timezone: 'Asia/Shanghai',
      config: {{
        enabled: true, rest_hours: restHours,
        day_rest_enabled: true, allow_owner_private: false
      }}
    }});

    App.core.api = async (path, method='GET', data) => {{
      if (path === 'life/overview' && method === 'GET') return mkWorld('23:30-08:30');
      if (path === 'life/rest-hours' && method === 'GET') return mkRest('23:30-08:30');
      if (path === 'life/rhythm' && method === 'DELETE') {{
        return {{ world: mkWorld('23:30-08:30'), rest: mkRest('23:30-08:30') }};
      }}
      if (path === 'life/rhythm' && method === 'PUT') {{
        return {{
          world: mkWorld(data.rest.rest_hours),
          rest: mkRest(data.rest.rest_hours)
        }};
      }}
      if (path === 'life/gatekeeper' && method === 'POST') return {{ status: 'ok' }};
      return {{}};
    }};

    {overview_js}
    {life_js}

    (async () => {{
      await App.views.life({{ force: true }});
      assert($('rest-start').value === '23:30', 'initial rest-start loaded');

      // User edits rest-start so life-config-form is dirty, then gatekeeper preserves it.
      $('rest-start').value = '21:15';
      markDirty('life-config-form');
      $('life-gatekeeper-now').dispatch('click');
      await Promise.all(pendingTasks.splice(0));
      assert($('rest-start').value === '21:15', 'gatekeeper keeps dirty rest-start');
      assert(App.core.isFormDirty('life-config-form') === true, 'form stays dirty');

      // Clicking DELETE life/rhythm while dirty MUST pass forceForm:true and reset rest-start!
      $('life-reset-config').dispatch('click');
      await Promise.all(pendingTasks.splice(0));
      assert(
        $('rest-start').value === '23:30' && $('rest-end').value === '08:30',
        'DELETE /rhythm must restore rest-start/end even when dirty, got: '
          + $('rest-start').value + '-' + $('rest-end').value
      );
      assert(App.core.isFormDirty('life-config-form') === false, 'dirty cleared after reset');

      // Saving PUT life/rhythm while dirty also passes forceForm:true cleanly.
      $('rest-start').value = '22:45';
      $('rest-end').value = '07:15';
      markDirty('life-config-form');
      $('life-config-form').dispatch('submit');
      await Promise.all(pendingTasks.splice(0));
      assert(
        $('rest-start').value === '22:45' && $('rest-end').value === '07:15',
        'PUT /rhythm updates rest-start/end cleanly'
      );
      assert(App.core.isFormDirty('life-config-form') === false, 'dirty cleared after save');

      emitOk('CROSS_MOD_REST_HOURS_OK');
    }})().catch(err => {{
      console.error(err && err.stack ? err.stack : err);
      if (typeof process !== 'undefined' && process.exit) process.exit(1);
      throw err;
    }});
    """

    proc = run_js_harness(harness, cwd=REPO_ROOT)
    assert proc.returncode == 0, f"Cross-module rest test failed:\n{proc.stderr}\n{proc.stdout}"
    assert "CROSS_MOD_REST_HOURS_OK" in proc.stdout
